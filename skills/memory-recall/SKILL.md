<!--
  memsearch-dsh memory-recall skill body.
  Registered by plugins/dsh/index.js via ctx.skills.registerProvider()
  with metadata (name: memory-recall, description, whenToUse) supplied in code.
  {{PLACEHOLDER}} tokens are substituted for the calling workspace when loaded.
-->

# Memory Recall

Search memsearch's persistent memory for context relevant to the user's question. The memory store is shared across agents (Claude Code, Codex, OpenClaw, OpenCode, DeepSeek Harness), so it can surface past work, decisions, and conversation fragments from any of them.

## When to use

Use this skill when the user's question could benefit from historical context: they reference past work, ask what was done before, or the current task could reuse earlier decisions or findings. A search is cheap (one vector index query plus a raw-markdown keyword search), so when in doubt, run it.

## Steps

### 1. Run the combined recall (vector + raw-markdown keyword search)

Run the local recall script with the project context substituted below. It runs **two independent channels** and merges/de-duplicates their results:

```bash
{{PYTHON_CMD}} "{{PLUGIN_DIR}}/scripts/recall.py" --query "{{QUERY}}" --cwd "{{PROJECT_DIR}}" --top-k 5 --text-top-k 5 --collection "{{COLLECTION}}" --milvus-uri "{{MILVUS_URI}}"
```

Replace `{{QUERY}}` with a concise natural-language summary of what the user needs (escape any double quotes for the shell).

- **Vector channel**: the original `memsearch search --top-k 5 --json-output` query against the project's collection (derived from the working directory). The script auto-detects `memsearch` / `MEMSEARCH_CMD` and adds `--provider onnx` when no MemSearch config exists.
- **Text channel**: a fuzzy keyword search (ripgrep when available — `MEMSEARCH_RG`, the plugin-local `bin/rg` auto-downloaded on load, or `rg` on PATH — with a Python fallback) over the raw memory Markdown files — recursively under the current working directory (including nested `.memsearch/memory` stores) and under the current working directory's parent directory. Newly written memory files are found even when the vector index is empty or stale.
- **Merge/de-duplicate**: results for the same source section are merged, with `retrieval` showing `["vector"]`, `["text"]`, or `["vector", "text"]`. Both channels are isolated: a vector error or empty collection never blocks text results, and a missing `rg` never blocks vector results.

The script prints JSON containing:

- `channels.vector` (`status`, `count`, `collection`, `error`) and `channels.text` (`status`, `count`, `tool`, `warnings`);
- `memory_dirs` and `files_searched`;
- `results[]` with `source`, `heading`, `start_line`/`end_line`, `content`, `snippet`, `matches`, `matched_keywords`, `chunk_hash`, `retrieval`, `vector_score`, `text_score`, and fused `score`.

Inspect `channels.*.error` / `warnings` when a channel degrades, but still use the results returned by the other channel. If the script itself cannot run, fall back to the original single-channel command:

```bash
{{MEMSEARCH_CMD}} search "{{QUERY}}" --top-k 5 --json-output {{MILVUS_FLAG}}--default-collection "{{COLLECTION}}"
```

### 2. Expand promising results

For the most promising **vector** results (those with `chunk_hash`), expand the full markdown section to see surrounding context:

```bash
{{MEMSEARCH_CMD}} expand <chunk_hash> {{MILVUS_FLAG}}--default-collection "{{COLLECTION}}"
```

For **text-only** results (no `chunk_hash`), read the raw Markdown at `source` (or use the returned `content` / `snippet` / `matches` line numbers directly). Results marked `["vector", "text"]` can use either path.

### 3. Drill into the original conversation (optional)

When an expanded result contains an anchor comment like

```
<!-- session:<id> turn:<N> db:<path> -->
```

you can render the original conversation around that turn:

```bash
{{PYTHON_CMD}} "{{PLUGIN_DIR}}/scripts/parse-transcript.py" --db "<path>" --turn <N> --context 3
```

Pass `--context 0` for just the target turn, or omit `--turn` to see the most recent turns.

If the script reports a missing decompressor, use its declared dependencies in an isolated environment:

```bash
uv run --script "{{PLUGIN_DIR}}/scripts/parse-transcript.py" --db "<path>" --turn <N> --context 3
```

### 4. Report a curated summary

Return a concise summary of the relevant context to the user, citing the memory source files where useful. Mention if one recall channel was unavailable and the answer relies on the other. If the search finds nothing relevant, say so plainly in one line and proceed without it. Do not fabricate memories.

## Notes

- The memory store is plain markdown under `<project>/.memsearch/memory/YYYY-MM-DD.md`. Milvus is a derived search index; a chunk may be indexed slightly behind the markdown source, which is why the text channel searches the raw Markdown directly.
- The text channel searches the current working directory recursively and the parent directory's `.memsearch/memory` (and `memory`) folders. It uses literal, case-insensitive keyword matching with query-derived terms (Latin tokens and Chinese phrase/bigram keywords).
- If `memsearch` is not on PATH, prefix with the detected command `{{MEMSEARCH_CMD}}` (which may be `uvx --from 'memsearch[onnx]' memsearch`).
- Prefer the final, user-facing outcome over raw transcript detail.
