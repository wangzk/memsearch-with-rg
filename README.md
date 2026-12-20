# memsearch-with-rg

English | [简体中文](README.zh-CN.md)

`dsh-memsearch-with-rg` is a [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (DSH) plugin for shared Markdown memory. It is a fork of [`@zilliz/memsearch-dsh`](https://github.com/zilliztech/memsearch) 0.1.13 that keeps the original capture, summarization, maintenance, skill-review, and `memory-recall` workflows, and improves recall with a second retrieval path.

## Highlights

- **Two independent recall channels**
  - **Vector recall** — the original `memsearch search` query against the project's Milvus collection.
  - **Text recall** — case-insensitive, fuzzy keyword search with [ripgrep](https://github.com/BurntSushi/ripgrep) over the raw memory Markdown files.
- **Raw Markdown scope**
  - Recursively under the current working directory, including nested `.memsearch/memory` stores and a `memory` folder in any subdirectory.
  - Under the current working directory's parent directory (`.memsearch/memory` and `memory`).
  - Also honors `MEMSEARCH_DIR` when set.
- **Merged and de-duplicated output** — results from both channels are merged by source section/line range; every item records `retrieval` as `["vector"]`, `["text"]`, or `["vector", "text"]`.
- **Graceful isolation** — an empty collection, missing `memsearch` CLI, or vector error never blocks text recall. If ripgrep is unavailable, the text channel falls back to a pure-Python implementation and the plugin still loads.
- **Automatic ripgrep provisioning** — on plugin load, DSH checks `MEMSEARCH_RG`, the plugin-local `bin/rg`, and `rg` on `PATH`. If none exists, the plugin downloads the official ripgrep release for the current platform into `<plugin>/bin/` and verifies its SHA-256 checksum.
- **Drop-in replacement** — uses the same `memsearch` plugin row id and `.memsearch/memory/YYYY-MM-DD.md` memory format as the upstream plugin.

## How recall works

```text
question
   ├── vector channel: memsearch search --json-output --default-collection ...
   │        └── Milvus index (may lag behind newly written Markdown)
   └── text channel: rg -i --fixed-strings <keywords> <memory markdown files>
            └── raw memory Markdown in cwd (recursive) + parent directory
                    └── Python keyword-search fallback if rg is unavailable
                         ↓
                    merge + de-duplicate by source section
```

The `memory-recall` skill runs `scripts/recall.py`, which:

1. derives keywords from the query (Latin tokens, Chinese phrases and bigram fallbacks);
2. runs the original vector search through `memsearch`;
3. searches raw memory Markdown files with ripgrep;
4. merges matching sections and reports both channels' status, errors, and warnings.

```bash
python3 scripts/recall.py \
  --query "memory index repair" \
  --cwd /path/to/project \
  --top-k 5 \
  --text-top-k 5 \
  --format json
```

Useful flags: `--no-vector`, `--no-text`, `--collection`, `--milvus-uri`, `--memsearch-cmd`, `--format text`.

## Requirements

- DSH (web / headless / tui profile)
- [MemSearch CLI](https://github.com/zilliztech/memsearch): `uv tool install "memsearch[onnx]"`
- Node.js >= 22.19 (DSH requirement)
- Python 3 on the profile's `PATH` (`python3`, `python`, or Windows `py -3`)
- ripgrep is optional: the plugin obtains a copy automatically if it is not installed

## Installation

### From GitHub

```bash
# If the upstream plugin is installed, disable/remove it first:
dsh plugin --profile web remove @zilliz/memsearch-dsh

# Install this fork:
dsh plugin --profile web add github:wangzk/memsearch-with-rg
```

Use your profile name in place of `web` (`headless`, `tui`, ...), then restart DSH for that profile or start a new session so the plugin and its skills mount.

### From a local checkout

```bash
git clone https://github.com/wangzk/memsearch-with-rg.git
dsh plugin --profile web add /path/to/memsearch-with-rg
```

The package declares `dsh.bundle.patch` and inserts the `memsearch` row through `cordis.patch.yml`. It requires no build step and has no npm dependencies.

### Manual patch insertion

If you manage profile patches yourself, add:

```yaml
- insert:
    - id: memsearch
      name: dsh-memsearch-with-rg
```

Make sure `dsh-memsearch-with-rg` is resolvable from the profile's `node_modules`.

## Ripgrep auto-download

At plugin load, ripgrep is resolved in this order:

1. `MEMSEARCH_RG` — explicit executable path;
2. `<plugin>/bin/rg` (or `rg.exe` on Windows) — a copy downloaded by the plugin;
3. `rg` on `PATH`.

If none is available, the plugin downloads the official BurntSushi/ripgrep release for the current platform/architecture, verifies the `.sha256` asset published with the release, extracts `rg` to `<plugin>/bin/`, and logs the result. Concurrent loads share one download. A failed download only logs a warning; recall continues with the Python fallback and the plugin remains usable.

Environment overrides:

| Variable | Default | Meaning |
| --- | --- | --- |
| `MEMSEARCH_RG` | unset | Explicit ripgrep executable to use. |
| `MEMSEARCH_RG_VERSION` | `16.0.0` | Ripgrep release version to download. |
| `MEMSEARCH_RG_RELEASE_BASE` | `https://github.com/BurntSushi/ripgrep/releases/download` | Mirror/base URL for release assets. |

The downloaded binary lives under the plugin directory (`bin/`), which is ignored by git.

## Configuration

Plugin-level switches live in the profile's `cordis.patch.yml` under the `memsearch` row; all are optional:

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `captureEnabled` | bool | `true` | Capture completed turns into memory. |
| `injectEnabled` | bool | `true` | Remind the agent to use `memory-recall`. |
| `summarizeEnabled` | bool | `true` | Summarize turns before writing. |
| `summarizeTimeoutMs` | integer | `30000` | Per-turn summary timeout. |
| `summarizeMode` | string | `auto` | `auto`, `dsh-headless`, or `custom-llm`. |

Everything else — summarize provider/model, Milvus URI, collection, memory directory — comes from MemSearch config (`~/.memsearch/config.toml` / `.memsearch.toml`) or environment variables, exactly as in the upstream plugin. See the upstream [DSH docs](https://zilliztech.github.io/memsearch/platforms/dsh/installation/) for the full config model.

## Other features (unchanged from upstream)

- Capture completed turns and summarize them into `.memsearch/memory/YYYY-MM-DD.md`.
- Pre-step hint reminding the agent to use the `memory-recall` skill.
- `memory-config` and `memory-to-skill` skills.
- Optional background maintenance (`PROJECT.md`, `USER.md`, skill candidates).
- Web dock panel for reviewing and installing distilled skill candidates.
- `dsh-headless` and `custom-llm` summarizer backends.

## Development

```bash
# JavaScript unit tests (Node's built-in test runner)
npm test

# Manual recall smoke test (text channel only)
python3 scripts/recall.py --query "keyword" --cwd /path/to/project --no-vector --format text
```

The plugin is plain ESM with no build step. The browser half (`client.js`) is a prebuilt client-module bundle whose factory id must equal the package name (`dsh-memsearch-with-rg`). Vendored copies of `cross-spawn` and its dependencies live in `vendor/` with their license files, so the plugin is self-contained.

## License

MIT. See [LICENSE](LICENSE).

This project is based on [`zilliztech/memsearch`](https://github.com/zilliztech/memsearch) (`plugins/dsh`, MIT, Copyright (c) 2025 Zilliz Inc.). The vendored `cross-spawn` dependency tree retains its own MIT license files under `vendor/`.
