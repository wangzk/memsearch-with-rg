#!/usr/bin/env python3
"""Combined memory recall for the local DSH MemSearch plugin.

The recall has two independent channels:

1. Vector recall: the original ``memsearch search --json-output`` query
   against the project's Milvus collection.
2. Text recall: a fuzzy keyword search (ripgrep when available) over the raw
   memory Markdown files:
     - under the current working directory recursively (every
       ``.memsearch/memory`` store, including nested subdirectories), and
     - under the current working directory's parent directory.

Both channels are best-effort and isolated from each other: a missing CLI,
empty index, or vector error never prevents the text channel from returning
results. Matching sections are merged and de-duplicated, with the final
``retrieval`` field recording which channel(s) found each result.

Usage:
    recall.py --query "..." --cwd /path/to/project [--top-k 5]
              [--collection ms_...] [--milvus-uri ...]

Output is JSON on stdout. Diagnostics are embedded in the JSON (plus concise
warnings on stderr) so the calling agent can always inspect partial results.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Keyword extraction (fuzzy keyword matching)
# ---------------------------------------------------------------------------

# Common English/Chinese function words that would otherwise match almost
# every memory section. Deliberately conservative: only clearly non-topical
# words are removed.
EN_STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "of", "to",
    "in", "on", "at", "by", "for", "from", "with", "about", "into", "over",
    "after", "before", "under", "between", "is", "are", "was", "were", "be",
    "been", "being", "am", "do", "does", "did", "done", "have", "has", "had",
    "i", "me", "my", "we", "our", "you", "your", "he", "she", "it", "its",
    "they", "them", "their", "this", "that", "these", "those", "here", "there",
    "what", "which", "who", "whom", "when", "where", "why", "how", "can",
    "could", "should", "would", "will", "shall", "may", "might", "must",
    "please", "help", "find", "search", "look", "show", "tell", "give", "get",
    "any", "some", "all", "not", "no", "yes", "so", "as", "than", "too",
    "very", "just", "also", "more", "most", "such", "per", "via",
}

# Split long Chinese runs on common question / function phrases so that a
# natural-language query becomes topical keywords. Long phrases first.
ZH_STOP_PHRASES = [
    "什么时候", "什么时间", "为什么", "怎么样", "怎么", "如何", "什么", "哪些",
    "哪个", "哪里", "请问", "帮我", "帮忙", "查找", "查询", "搜索", "检索",
    "一下", "关于", "相关", "之前的", "之前", "上次", "以前", "有没有", "是否",
    "怎么样", "以及", "或者", "并且", "还有", "然后", "可以", "能否", "是不是",
    "告诉我", "我想", "我要", "需要", "的", "了", "吗", "呢", "吧", "啊", "呀",
]

TOKEN_RE = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.\-/+]*"
    r"|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"
)
CJK_RE = re.compile(r"^[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+$")


def _split_zh_run(run: str) -> list[str]:
    """Split a long Chinese run on common function phrases."""
    parts = [run]
    for phrase in ZH_STOP_PHRASES:
        next_parts: list[str] = []
        for part in parts:
            if CJK_RE.match(part) and phrase in part:
                next_parts.extend(part.split(phrase))
            else:
                next_parts.append(part)
        parts = next_parts
    return [part for part in parts if part]


def extract_keywords(query: str, max_terms: int = 32) -> list[str]:
    """Extract fuzzy search keywords from a natural-language query.

    Latin words become case-insensitive substrings; Chinese runs are split on
    common question phrases and, when still long, expanded into overlapping
    bigrams so partial wording still matches.
    """
    keywords: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        term = term.strip().lower()
        if not term or term in seen:
            return
        if CJK_RE.match(term):
            if len(term) < 2:
                return
        else:
            if len(term) < 2 or term in EN_STOPWORDS:
                return
        seen.add(term)
        keywords.append(term)

    for token in TOKEN_RE.findall(query or ""):
        if CJK_RE.match(token):
            for part in _split_zh_run(token):
                add(part)
                if len(part) > 4:
                    # Add overlapping bigrams for fuzzy partial matches.
                    for index in range(len(part) - 1):
                        add(part[index:index + 2])
                elif len(part) == 4:
                    # Keep the whole phrase and its halves as fallbacks.
                    add(part[:2])
                    add(part[2:])
        else:
            add(token.strip(".,;:!?()[]{}<>\"'`"))

    if not keywords:
        fallback = (query or "").strip().lower()
        if fallback:
            keywords.append(fallback)
    return keywords[:max_terms]


# ---------------------------------------------------------------------------
# Memory file discovery
# ---------------------------------------------------------------------------

PRUNE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    ".venv", "venv", "site-packages",
}


def _memory_markdown_files(directory: Path) -> list[Path]:
    """Return all Markdown files under a memory directory (recursive)."""
    found: list[Path] = []
    try:
        if not directory.is_dir():
            return found
        for path in directory.rglob("*.md"):
            try:
                if path.is_file():
                    found.append(path.resolve())
            except OSError:
                continue
    except OSError:
        pass
    return found


def discover_memory_files(cwd: Path) -> tuple[list[Path], list[Path]]:
    """Discover raw memory Markdown files for the two requested scopes.

    Scope 1 (cwd + all subdirectories, recursive):
      - ``MEMSEARCH_DIR/memory`` when the environment overrides the store,
      - ``<cwd>/.memsearch/memory`` and every nested
        ``.memsearch/memory`` directory under ``<cwd>``,
      - ``<cwd>/memory`` when that conventional folder exists.
    Scope 2 (parent of cwd):
      - ``<parent>/.memsearch/memory`` and ``<parent>/memory``.

    Heavy dependency/VCS directories are pruned while walking, but no memory
    store directory is skipped and symlinked trees are not followed.
    """
    try:
        cwd = cwd.resolve()
    except OSError:
        cwd = cwd.absolute()

    files: list[Path] = []
    seen_files: set[Path] = set()
    memory_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def add_dir(directory: Path) -> None:
        try:
            key = directory.resolve()
        except OSError:
            key = directory.absolute()
        if key in seen_dirs:
            return
        if not key.is_dir():
            return
        seen_dirs.add(key)
        memory_dirs.append(key)
        for path in _memory_markdown_files(key):
            if path not in seen_files:
                seen_files.add(path)
                files.append(path)

    env_dir = os.environ.get("MEMSEARCH_DIR")
    if env_dir:
        base = Path(env_dir).expanduser()
        add_dir(base / "memory")
        if base.name == "memory":
            add_dir(base)

    # Current working directory and nested project stores.
    add_dir(cwd / ".memsearch" / "memory")
    add_dir(cwd / "memory")
    try:
        for root, dirnames, _filenames in os.walk(cwd, followlinks=False):
            dirnames[:] = [
                name for name in dirnames
                if name not in PRUNE_DIRS
            ]
            if ".memsearch" in dirnames:
                add_dir(Path(root) / ".memsearch" / "memory")
                # The memory files themselves were picked up above; continue
                # walking other subdirectories for nested project stores.
                dirnames.remove(".memsearch")
    except OSError:
        pass

    # Parent directory's memory store (global scope when cwd is a project).
    parent = cwd.parent
    if parent != cwd:
        add_dir(parent / ".memsearch" / "memory")
        add_dir(parent / "memory")

    return files, memory_dirs


# ---------------------------------------------------------------------------
# Vector recall channel
# ---------------------------------------------------------------------------

def resolve_memsearch_cmd(override: str | None = None) -> list[str]:
    """Resolve the memsearch CLI command the same way the plugin does."""
    value = override or os.environ.get("MEMSEARCH_CMD")
    if value:
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list) and parsed and all(isinstance(x, str) for x in parsed):
                    return parsed
            except json.JSONDecodeError:
                pass
        try:
            return shlex.split(text)
        except ValueError:
            return [text]
    executable = shutil.which("memsearch")
    if executable:
        return [executable]
    uvx = shutil.which("uvx")
    if not uvx:
        candidate = Path.home() / ".local" / "bin" / "uvx"
        uvx = str(candidate) if candidate.exists() else None
    if uvx:
        return [uvx, "--from", "memsearch[onnx]", "memsearch"]
    return ["memsearch"]


def derive_collection(cwd: Path) -> str:
    """Mirror scripts/derive-collection.sh collection naming."""
    try:
        project = str(cwd.resolve())
    except OSError:
        project = str(cwd.absolute())
    if os.name == "nt":
        project = project.replace("\\", "/")
    base = Path(project).name.lower()
    sanitized = re.sub(r"[^a-z0-9]", "_", base)
    sanitized = re.sub(r"_+", "_", sanitized).strip("_")[:40]
    digest = hashlib.sha256(project.encode("utf-8")).hexdigest()[:8]
    return f"ms_{sanitized}_{digest}"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def vector_search(
    query: str,
    cwd: Path,
    top_k: int,
    collection: str | None,
    milvus_uri: str | None,
    memsearch_cmd_override: str | None,
    timeout: float,
    no_provider_flag: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the original vector search; never raises for recall failures."""
    command = resolve_memsearch_cmd(memsearch_cmd_override)
    derived = collection or derive_collection(cwd)
    args = list(command) + [
        "search", query,
        "--top-k", str(top_k),
        "--json-output",
        "--default-collection", derived,
    ]
    if milvus_uri:
        uri = milvus_uri
        if uri.startswith("~"):
            uri = str(Path(uri).expanduser())
        args += ["--milvus-uri", uri]

    # Matches the original skill note: with no MemSearch config, select the
    # local ONNX provider explicitly so a fresh install works out of the box.
    if not no_provider_flag:
        home_config = Path.home() / ".memsearch" / "config.toml"
        project_config = cwd / ".memsearch.toml"
        if not home_config.exists() and not project_config.exists():
            args += ["--provider", "onnx"]

    status: dict[str, Any] = {
        "status": "ok",
        "count": 0,
        "collection": derived,
        "command": command[0] if command else "",
        "error": None,
    }
    try:
        completed = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except FileNotFoundError as error:
        status["status"] = "unavailable"
        status["error"] = f"memsearch CLI not found: {error}"
        return [], status
    except subprocess.TimeoutExpired:
        status["status"] = "error"
        status["error"] = f"memsearch search timed out after {timeout}s"
        return [], status
    except Exception as error:  # noqa: BLE001 - recall must degrade gracefully
        status["status"] = "error"
        status["error"] = f"memsearch search failed: {error}"
        return [], status

    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        stdout = (completed.stdout or "").strip()
        detail = stderr or stdout or f"exit code {completed.returncode}"
        status["status"] = "error"
        status["error"] = _truncate(detail, 600)
        return [], status

    payload = (completed.stdout or "").strip()
    results: list[dict[str, Any]] = []
    if payload:
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            # Be tolerant of any leading warnings printed before the JSON.
            start = payload.find("[")
            end = payload.rfind("]")
            if start != -1 and end > start:
                try:
                    parsed = json.loads(payload[start:end + 1])
                except json.JSONDecodeError as error:
                    status["status"] = "error"
                    status["error"] = f"could not parse memsearch JSON output: {error}"
                    return [], status
            else:
                status["status"] = "error"
                status["error"] = "could not parse memsearch JSON output"
                return [], status
        if isinstance(parsed, dict):
            parsed = parsed.get("results") or parsed.get("hits") or []
        if isinstance(parsed, list):
            results = [item for item in parsed if isinstance(item, dict)]

    normalized: list[dict[str, Any]] = []
    for item in results:
        source = item.get("source") or item.get("path") or ""
        try:
            source = str(Path(source).expanduser().resolve()) if source else ""
        except OSError:
            source = str(source)
        normalized.append({
            "source": source,
            "heading": item.get("heading") or "",
            "heading_level": item.get("heading_level") or 0,
            "start_line": item.get("start_line"),
            "end_line": item.get("end_line"),
            "content": item.get("content") or "",
            "chunk_hash": item.get("chunk_hash"),
            "vector_score": float(item.get("score") or 0.0),
        })
    status["count"] = len(normalized)
    return normalized, status


# ---------------------------------------------------------------------------
# Text recall channel (ripgrep with Python fallback)
# ---------------------------------------------------------------------------

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def parse_sections(lines: list[str]) -> list[dict[str, Any]]:
    """Split Markdown into heading-delimited sections (1-based line ranges)."""
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for number, line in enumerate(lines, 1):
        match = HEADING_RE.match(line)
        if match:
            current = {
                "heading": match.group(2).strip(),
                "heading_level": len(match.group(1)),
                "start_line": number,
                "end_line": number,
                "lines": [line],
            }
            sections.append(current)
        else:
            if current is None:
                current = {
                    "heading": "",
                    "heading_level": 0,
                    "start_line": 1,
                    "end_line": number,
                    "lines": [],
                }
                sections.append(current)
            current["lines"].append(line)
            current["end_line"] = number
    return sections


def _section_for_line(sections: list[dict[str, Any]], line_number: int) -> dict[str, Any] | None:
    for section in sections:
        if section["start_line"] <= line_number <= section["end_line"]:
            return section
    return None


def _run_rg_batch(
    rg_path: str,
    keywords: list[str],
    files: list[Path],
    timeout: float,
) -> tuple[list[dict[str, Any]], str | None]:
    """Run one ripgrep batch and parse its JSON match stream."""
    command = [
        rg_path,
        "--json",
        "--no-messages",
        "--color", "never",
        "--ignore-case",
        "--fixed-strings",
        "--no-ignore",
    ]
    for keyword in keywords:
        command += ["-e", keyword]
    command += ["--", *[str(path) for path in files]]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired:
        return [], f"ripgrep timed out after {timeout}s"
    except Exception as error:  # noqa: BLE001
        return [], f"ripgrep failed: {error}"

    matches: list[dict[str, Any]] = []
    for line in (completed.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        data = event.get("data") or {}
        path_text = (data.get("path") or {}).get("text") or ""
        line_text = (data.get("lines") or {}).get("text") or ""
        line_number = data.get("line_number")
        if not path_text or not isinstance(line_number, int):
            continue
        try:
            path = str(Path(path_text).resolve())
        except OSError:
            path = path_text
        matched_terms = []
        for sub in data.get("submatches") or []:
            term = ((sub.get("match") or {}).get("text") or "").lower()
            if term and term not in matched_terms:
                matched_terms.append(term)
        matches.append({
            "path": path,
            "line_number": line_number,
            "text": line_text.rstrip("\r\n"),
            "terms": matched_terms,
        })

    # Exit code 1 means "no match" and is normal. A non-zero exit with no
    # parsed matches is reported so the caller can fall back.
    if completed.returncode not in (0, 1):
        stderr = (completed.stderr or "").strip()
        if not matches:
            return [], _truncate(stderr or f"ripgrep exited {completed.returncode}", 300)
        return matches, _truncate(stderr or f"ripgrep exited {completed.returncode}", 300)
    return matches, None


def resolve_ripgrep_path() -> str | None:
    """Resolve ripgrep in the same order as the plugin's loader.

    Order: explicit ``MEMSEARCH_RG`` -> plugin-local ``bin/rg`` (auto-downloaded
    by the plugin when missing) -> ``rg`` on PATH. Returns ``None`` when none
    is usable, in which case the pure-Python fallback takes over.
    """
    plugin_root = Path(__file__).resolve().parent.parent
    explicit = os.environ.get("MEMSEARCH_RG")
    if explicit:
        try:
            parts = shlex.split(explicit)
        except ValueError:
            parts = [explicit]
        if parts:
            candidate = Path(parts[0]).expanduser()
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)

    local = plugin_root / "bin" / ("rg.exe" if os.name == "nt" else "rg")
    try:
        if local.is_file() and (os.name == "nt" or os.access(local, os.X_OK)):
            return str(local)
    except OSError:
        pass
    return shutil.which("rg")


def _python_fallback_search(
    keywords: list[str],
    files: list[Path],
) -> list[dict[str, Any]]:
    """Pure-Python literal keyword search used when ripgrep is unavailable."""
    matches: list[dict[str, Any]] = []
    lowered = [keyword.lower() for keyword in keywords]
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            line_lower = line.lower()
            terms = [keyword for keyword, raw in zip(lowered, keywords) if keyword in line_lower]
            if terms:
                matches.append({
                    "path": str(path),
                    "line_number": number,
                    "text": line,
                    "terms": terms,
                })
    return matches


def text_search(
    keywords: list[str],
    files: list[Path],
    text_top_k: int,
    timeout: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Search raw memory Markdown files with fuzzy keywords."""
    status: dict[str, Any] = {
        "status": "ok",
        "count": 0,
        "tool": "rg",
        "error": None,
        "warnings": [],
    }
    if not files:
        status["tool"] = "none"
        return [], status
    if not keywords:
        return [], status

    rg_path = resolve_ripgrep_path()
    status["rg_path"] = rg_path or ""
    raw_matches: list[dict[str, Any]] = []
    if rg_path:
        # Keep argv below platform limits for huge memory stores.
        batch_size = 200
        deadline = time.monotonic() + timeout
        fallback = False
        for start in range(0, len(files), batch_size):
            batch = files[start:start + batch_size]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                status["warnings"].append(f"ripgrep deadline exceeded after {timeout}s; used partial results")
                break
            batch_matches, error = _run_rg_batch(rg_path, keywords, batch, min(remaining, 20.0))
            if error:
                status["warnings"].append(error)
                if not batch_matches:
                    fallback = True
                    break
            raw_matches.extend(batch_matches)
        if fallback:
            raw_matches = _python_fallback_search(keywords, files)
            status["tool"] = "python-fallback"
    else:
        raw_matches = _python_fallback_search(keywords, files)
        status["tool"] = "python-fallback"

    if not raw_matches:
        status["count"] = 0
        return [], status

    # Group matches into Markdown sections and rank by keyword coverage.
    file_cache: dict[str, list[str]] = {}
    sections_cache: dict[str, list[dict[str, Any]]] = {}
    grouped: dict[tuple[str, int], dict[str, Any]] = {}

    for match in raw_matches:
        path = match["path"]
        if path not in file_cache:
            try:
                file_cache[path] = Path(path).read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            except OSError:
                file_cache[path] = []
            sections_cache[path] = parse_sections(file_cache[path])
        lines = file_cache[path]
        sections = sections_cache[path]
        line_number = match["line_number"]
        if line_number < 1 or line_number > len(lines):
            continue
        section = _section_for_line(sections, line_number)
        if section is None:
            continue
        key = (path, section["start_line"])
        entry = grouped.get(key)
        if entry is None:
            mtime = 0.0
            try:
                mtime = Path(path).stat().st_mtime
            except OSError:
                pass
            entry = {
                "source": path,
                "heading": section["heading"],
                "heading_level": section["heading_level"],
                "start_line": section["start_line"],
                "end_line": section["end_line"],
                "content": "\n".join(section["lines"]),
                "matches": [],
                "_line_set": set(),
                "_mtime": mtime,
            }
            grouped[key] = entry
        line_key = (line_number, match["text"][:500])
        if line_key not in entry["_line_set"]:
            entry["_line_set"].add(line_key)
            entry["matches"].append({
                "line": line_number,
                "text": _truncate(match["text"].strip(), 500),
                "keywords": sorted(set(match["terms"])),
            })

    results: list[dict[str, Any]] = []
    total_terms = max(1, len(keywords))
    for entry in grouped.values():
        content_lower = entry["content"].lower()
        per_keyword = {
            keyword: content_lower.count(keyword.lower())
            for keyword in keywords
        }
        matched_keywords = [
            keyword for keyword, count in per_keyword.items() if count > 0
        ]
        occurrences = sum(per_keyword.values())
        coverage = len(matched_keywords) / total_terms
        frequency = min(1.0, occurrences / 5.0)
        heading_hit = 1.0 if any(
            keyword.lower() in entry["heading"].lower() for keyword in matched_keywords
        ) else 0.0
        # Text scores live in 0..1 so they can be fused with vector scores.
        text_score = min(1.0, 0.55 * coverage + 0.30 * frequency + 0.15 * heading_hit)
        if not matched_keywords:
            # Matching only in the heading still counts, but guard against
            # empty matches from odd encodings.
            text_score = 0.1
        matches = sorted(entry["matches"], key=lambda item: item["line"])
        snippet_lines = [
            f"L{item['line']}: {item['text']}" for item in matches[:4]
        ]
        results.append({
            "source": entry["source"],
            "heading": entry["heading"],
            "heading_level": entry["heading_level"],
            "start_line": entry["start_line"],
            "end_line": entry["end_line"],
            "content": _truncate(entry["content"], 8000),
            "snippet": _truncate("\n".join(snippet_lines), 2000),
            "matches": matches,
            "matched_keywords": matched_keywords,
            "text_score": round(text_score, 6),
            "_mtime": entry["_mtime"],
            "_distinct": len(matched_keywords),
            "_occurrences": occurrences,
        })

    results.sort(
        key=lambda item: (
            -item["_distinct"],
            -item["_occurrences"],
            -item["_mtime"],
        )
    )
    trimmed = results[:max(1, text_top_k)]
    for item in trimmed:
        item.pop("_mtime", None)
        item.pop("_distinct", None)
        item.pop("_occurrences", None)
    status["count"] = len(trimmed)
    return trimmed, status


# ---------------------------------------------------------------------------
# Merge + de-duplicate
# ---------------------------------------------------------------------------

def _content_fingerprint(source: str, heading: str, content: str) -> str:
    normalized = re.sub(r"\s+", " ", content or "").strip().lower()
    payload = f"{source}\n{heading.strip().lower()}\n{normalized}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ranges_overlap(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left.get("source") != right.get("source"):
        return False
    l_start, l_end = left.get("start_line"), left.get("end_line")
    r_start, r_end = right.get("start_line"), right.get("end_line")
    if not all(isinstance(value, int) for value in (l_start, l_end, r_start, r_end)):
        return False
    return max(l_start, r_start) <= min(l_end, r_end)


def _same_section(vector_item: dict[str, Any], text_item: dict[str, Any]) -> bool:
    if vector_item.get("source") != text_item.get("source"):
        return False
    if _ranges_overlap(vector_item, text_item):
        return True
    if (
        vector_item.get("heading")
        and vector_item.get("heading").strip().lower()
        == str(text_item.get("heading") or "").strip().lower()
    ):
        # A heading match in the same file is the same section even if line
        # metadata is missing on one side.
        return True
    v_content = re.sub(r"\s+", " ", str(vector_item.get("content") or "")).strip().lower()
    t_content = re.sub(r"\s+", " ", str(text_item.get("content") or "")).strip().lower()
    if len(v_content) >= 80 and len(t_content) >= 80:
        shorter, longer = (v_content, t_content) if len(v_content) <= len(t_content) else (t_content, v_content)
        if shorter in longer:
            return True
    return False


def merge_results(
    vector_results: list[dict[str, Any]],
    text_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge the two channels and de-duplicate by source section/content."""
    merged: list[dict[str, Any]] = []
    seen_fingerprints: dict[str, int] = {}
    used_text: set[int] = set()

    def add_or_merge(channel: str, item: dict[str, Any], text_index: int | None = None) -> dict[str, Any]:
        fingerprint = _content_fingerprint(
            item.get("source", ""), str(item.get("heading") or ""), str(item.get("content") or "")
        )
        # Look for an existing vector result for the same section.
        target_index: int | None = None
        if fingerprint in seen_fingerprints:
            target_index = seen_fingerprints[fingerprint]
        if target_index is None and channel == "text":
            for index, existing in enumerate(merged):
                if _same_section(existing, item):
                    target_index = index
                    break
        if target_index is None and channel == "vector":
            for index, existing in enumerate(merged):
                if existing.get("source") == item.get("source") and (
                    _ranges_overlap(existing, item)
                    or (
                        existing.get("heading") == item.get("heading")
                        and existing.get("content") == item.get("content")
                    )
                ):
                    target_index = index
                    break

        if target_index is None:
            if channel == "vector":
                entry = {
                    "source": item.get("source", ""),
                    "heading": item.get("heading", ""),
                    "heading_level": item.get("heading_level", 0),
                    "start_line": item.get("start_line"),
                    "end_line": item.get("end_line"),
                    "content": item.get("content", ""),
                    "chunk_hash": item.get("chunk_hash"),
                    "retrieval": ["vector"],
                    "vector_score": round(float(item.get("vector_score") or 0.0), 6),
                    "text_score": None,
                    "score": round(float(item.get("vector_score") or 0.0), 6),
                }
            else:
                entry = {
                    "source": item.get("source", ""),
                    "heading": item.get("heading", ""),
                    "heading_level": item.get("heading_level", 0),
                    "start_line": item.get("start_line"),
                    "end_line": item.get("end_line"),
                    "content": item.get("content", ""),
                    "chunk_hash": None,
                    "retrieval": ["text"],
                    "vector_score": None,
                    "text_score": round(float(item.get("text_score") or 0.0), 6),
                    "score": round(float(item.get("text_score") or 0.0), 6),
                }
            merged.append(entry)
            seen_fingerprints[fingerprint] = len(merged) - 1
            target = entry
        else:
            target = merged[target_index]
            if channel not in target["retrieval"]:
                target["retrieval"].append(channel)
            if channel == "vector" and target.get("vector_score") is None:
                target["vector_score"] = round(float(item.get("vector_score") or 0.0), 6)
            if channel == "vector" and item.get("chunk_hash") and not target.get("chunk_hash"):
                target["chunk_hash"] = item.get("chunk_hash")
            # Prefer the longer/more complete Markdown content for the section.
            if len(str(item.get("content") or "")) > len(str(target.get("content") or "")):
                target["content"] = item.get("content", "")
                target["start_line"] = item.get("start_line")
                target["end_line"] = item.get("end_line")
                if item.get("heading"):
                    target["heading"] = item.get("heading")
                    target["heading_level"] = item.get("heading_level", 0)

        if channel == "text":
            target["text_score"] = round(float(item.get("text_score") or 0.0), 6)
            target["snippet"] = item.get("snippet", "")
            target["matches"] = item.get("matches", [])
            target["matched_keywords"] = item.get("matched_keywords", [])
            if text_index is not None:
                used_text.add(text_index)

        v_score = target.get("vector_score")
        t_score = target.get("text_score")
        scores = [score for score in (v_score, t_score) if score is not None]
        target["score"] = round(min(1.0, max(scores) + (0.05 if len(target["retrieval"]) > 1 else 0.0)), 6) if scores else 0.0
        target["retrieval"] = sorted(set(target["retrieval"]), key=lambda value: (value != "vector", value))
        seen_fingerprints[
            _content_fingerprint(
                target.get("source", ""), str(target.get("heading") or ""), str(target.get("content") or "")
            )
        ] = merged.index(target)
        return target

    for item in vector_results:
        add_or_merge("vector", item)
    for index, item in enumerate(text_results):
        if index not in used_text:
            add_or_merge("text", item, text_index=index)

    merged.sort(
        key=lambda item: (
            -float(item.get("score") or 0.0),
            "text" not in item.get("retrieval", []),
        )
    )
    return merged


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Combined MemSearch recall: vector search + raw memory Markdown keyword search."
    )
    parser.add_argument("--query", required=True, help="Natural-language memory query.")
    parser.add_argument("--cwd", default=os.getcwd(), help="Current working/project directory.")
    parser.add_argument("--top-k", type=int, default=5, help="Vector recall result count (default 5).")
    parser.add_argument(
        "--text-top-k", type=int, default=0,
        help="Text recall result count (default max(top-k, 5)).",
    )
    parser.add_argument("--collection", default="", help="Milvus collection (derived when omitted).")
    parser.add_argument("--milvus-uri", default="", help="Milvus URI override.")
    parser.add_argument("--memsearch-cmd", default="", help="Explicit memsearch command line.")
    parser.add_argument("--vector-timeout", type=float, default=120.0)
    parser.add_argument("--text-timeout", type=float, default=20.0)
    parser.add_argument("--no-vector", action="store_true", help="Disable the vector channel.")
    parser.add_argument("--no-text", action="store_true", help="Disable the text channel.")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cwd = Path(args.cwd).expanduser().resolve()
    except OSError:
        cwd = Path(args.cwd).expanduser().absolute()

    top_k = max(1, int(args.top_k))
    text_top_k = int(args.text_top_k) if args.text_top_k and args.text_top_k > 0 else max(top_k, 5)
    keywords = extract_keywords(args.query or "")

    files, memory_dirs = discover_memory_files(cwd)

    vector_results: list[dict[str, Any]] = []
    vector_status: dict[str, Any] = {
        "status": "disabled",
        "count": 0,
        "collection": args.collection or derive_collection(cwd),
        "error": None,
    }
    if not args.no_vector:
        vector_results, vector_status = vector_search(
            query=args.query,
            cwd=cwd,
            top_k=top_k,
            collection=args.collection or None,
            milvus_uri=args.milvus_uri or None,
            memsearch_cmd_override=args.memsearch_cmd or None,
            timeout=args.vector_timeout,
            no_provider_flag=False,
        )

    text_results: list[dict[str, Any]] = []
    text_status: dict[str, Any] = {
        "status": "disabled",
        "count": 0,
        "tool": "rg",
        "error": None,
        "warnings": [],
    }
    if not args.no_text:
        text_results, text_status = text_search(
            keywords=keywords,
            files=files,
            text_top_k=text_top_k,
            timeout=args.text_timeout,
        )

    merged = merge_results(vector_results, text_results)
    payload = {
        "query": args.query,
        "cwd": str(cwd),
        "keywords": keywords,
        "memory_dirs": [str(directory) for directory in memory_dirs],
        "files_searched": len(files),
        "channels": {
            "vector": vector_status,
            "text": text_status,
        },
        "results": merged,
    }

    if vector_status.get("error"):
        print(f"[memsearch recall] vector channel warning: {vector_status['error']}", file=sys.stderr)
    for warning in text_status.get("warnings") or []:
        print(f"[memsearch recall] text channel warning: {warning}", file=sys.stderr)

    if args.format == "text":
        print(f"Query: {args.query}")
        print(f"Vector: {vector_status.get('status')} ({vector_status.get('count')} hits)")
        print(f"Text:   {text_status.get('status')} ({text_status.get('count')} hits, tool={text_status.get('tool')})")
        for index, item in enumerate(merged, 1):
            channels = "+".join(item.get("retrieval") or [])
            print(f"\n[{index}] {item.get('source')} ({channels})")
            if item.get("heading"):
                print(f"    heading: {item['heading']}")
            if item.get("start_line"):
                print(f"    lines: {item.get('start_line')}-{item.get('end_line')}")
            if item.get("snippet"):
                for line in str(item["snippet"]).splitlines():
                    print(f"    {line}")
            elif item.get("content"):
                print("    " + _truncate(str(item["content"]).replace("\n", " "), 300))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
