# memsearch-with-rg

[English](README.md) | 简体中文

`dsh-memsearch-with-rg` 是面向 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)（DSH）的共享 Markdown 记忆插件。它基于上游 [`@zilliz/memsearch-dsh`](https://github.com/zilliztech/memsearch) 0.1.13 定制，保留原有捕获、摘要、维护、技能审核与 `memory-recall` 流程，并增强了召回能力。

## 特性

- **两路相互独立的召回**
  - **向量召回**：沿用原有的 `memsearch search` 查询项目 Milvus collection。
  - **文本召回**：借助 [ripgrep](https://github.com/BurntSushi/ripgrep) 对原始 memory Markdown 文件做大小写不敏感的模糊关键词检索。
- **原始 Markdown 检索范围**
  - 当前工作目录下递归查找，包括嵌套的 `.memsearch/memory` 目录以及子目录中的 `memory` 目录；
  - 当前工作目录父目录下的 `.memsearch/memory` 与 `memory` 目录；
  - 同时支持 `MEMSEARCH_DIR` 指定的记忆目录。
- **合并去重输出**：两路结果按源文件章节/行范围合并去重；每条结果的 `retrieval` 字段标明来源为 `["vector"]`、`["text"]` 或 `["vector", "text"]`。
- **独立降级**：向量库为空、未及时更新、`memsearch` CLI 缺失或报错时，文本召回仍可独立返回结果；ripgrep 不可用时，文本召回回退到纯 Python 实现，插件本身仍能正常加载。
- **自动准备 ripgrep**：插件加载时依次检查 `MEMSEARCH_RG`、插件目录下的 `bin/rg`、`PATH` 上的 `rg`；若都不存在，会自动下载当前平台对应的官方 ripgrep release 到插件自己的 `bin/` 目录，并校验官方 SHA-256。
- **可直接替换上游插件**：沿用相同的 `memsearch` 插件行 id 与 `.memsearch/memory/YYYY-MM-DD.md` 记忆格式。

## 召回流程

```text
问题
   ├── 向量通道：memsearch search --json-output --default-collection ...
   │        └── Milvus 索引（可能落后于新写入的 Markdown）
   └── 文本通道：rg -i --fixed-strings <关键词> <memory markdown 文件>
            └── cwd（递归）与父目录中的原始 memory Markdown
                    └── rg 不可用时回退到 Python 关键词检索
                         ↓
                    按源文件章节合并去重
```

`memory-recall` 技能调用 `scripts/recall.py`，该脚本会：

1. 从查询中提取关键词（英文 token、中文短语与二元组兜底）；
2. 通过 `memsearch` 执行原有向量召回；
3. 使用 ripgrep 检索原始 memory Markdown；
4. 合并命中章节，并输出两路通道的状态、错误与警告。

```bash
python3 scripts/recall.py \
  --query "记忆 索引 修复" \
  --cwd /path/to/project \
  --top-k 5 \
  --text-top-k 5 \
  --format json
```

常用参数：`--no-vector`、`--no-text`、`--collection`、`--milvus-uri`、`--memsearch-cmd`、`--format text`。

## 环境要求

- DSH（web / headless / tui profile）
- [MemSearch CLI](https://github.com/zilliztech/memsearch)：`uv tool install "memsearch[onnx]"`
- Node.js >= 22.19（DSH 的运行要求）
- profile 的 `PATH` 上有 Python 3（`python3`、`python` 或 Windows 的 `py -3`）
- ripgrep 可选：未安装时插件会自动下载一份到自己的目录

## 安装

### 从 GitHub 安装

```bash
# 如已安装上游插件，先禁用或移除：
dsh plugin --profile web remove @zilliz/memsearch-dsh

# 安装本插件：
dsh plugin --profile web add github:wangzk/memsearch-with-rg
```

将 `web` 替换为你的 profile 名称（`headless`、`tui` 等），随后重启对应 profile 的 DSH 或开启新会话，使插件与技能挂载生效。

### 从本地仓库安装

```bash
git clone https://github.com/wangzk/memsearch-with-rg.git
dsh plugin --profile web add /path/to/memsearch-with-rg
```

插件在 `package.json` 中声明了 `dsh.bundle.patch`，通过 `cordis.patch.yml` 插入 `memsearch` 行；无需构建步骤，也没有 npm 外部依赖。

### 手动插入 patch

如果自行维护 profile patch，可加入：

```yaml
- insert:
    - id: memsearch
      name: dsh-memsearch-with-rg
```

并确保 profile 的 `node_modules` 能解析到 `dsh-memsearch-with-rg`。

## ripgrep 自动下载

插件加载时按以下顺序解析 ripgrep：

1. `MEMSEARCH_RG`：显式指定的可执行文件路径；
2. `<插件目录>/bin/rg`（Windows 为 `rg.exe`）：插件之前下载到本地的副本；
3. `PATH` 上的 `rg`。

若都不存在，插件会下载当前平台/架构对应的官方 BurntSushi/ripgrep release，校验发布页提供的 `.sha256`，将 `rg` 解压到 `<插件目录>/bin/` 并记录日志。并发加载会复用同一次下载。下载失败只记录警告，不影响插件运行，召回会使用 Python 回退实现。

环境变量：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `MEMSEARCH_RG` | 未设置 | 显式指定使用的 ripgrep 可执行文件。 |
| `MEMSEARCH_RG_VERSION` | `16.0.0` | 要下载的 ripgrep release 版本。 |
| `MEMSEARCH_RG_RELEASE_BASE` | `https://github.com/BurntSushi/ripgrep/releases/download` | release 下载基础地址，可改为镜像。 |

下载的二进制位于插件自己的 `bin/` 目录，该目录已加入 `.gitignore`。

## 配置

插件级开关位于 profile 的 `cordis.patch.yml` 中 `memsearch` 行的 `config`，均为可选：

| 配置项 | 类型 | 默认值 | 含义 |
| --- | --- | --- | --- |
| `captureEnabled` | bool | `true` | 是否捕获已完成轮次写入记忆。 |
| `injectEnabled` | bool | `true` | 是否提醒 agent 使用 `memory-recall`。 |
| `summarizeEnabled` | bool | `true` | 写入前是否对轮次做摘要。 |
| `summarizeTimeoutMs` | integer | `30000` | 单轮摘要超时时间。 |
| `summarizeMode` | string | `auto` | `auto`、`dsh-headless` 或 `custom-llm`。 |

其余配置（摘要 provider/model、Milvus URI、collection、记忆目录）继续来自 MemSearch 配置（`~/.memsearch/config.toml` / `.memsearch.toml`）或环境变量，与上游插件完全一致。完整配置方式参见[上游 DSH 文档](https://zilliztech.github.io/memsearch/platforms/dsh/installation/)。

## 其余原有功能

- 捕获已完成轮次并摘要写入 `.memsearch/memory/YYYY-MM-DD.md`。
- 在每轮开始前提醒 agent 使用 `memory-recall` 技能。
- `memory-config` 与 `memory-to-skill` 技能。
- 可选后台维护任务（`PROJECT.md`、`USER.md`、技能候选）。
- Web 页面中用于审核与安装技能候选的面板。
- `dsh-headless` 与 `custom-llm` 两种摘要后端。

## 开发与测试

```bash
# JavaScript 单元测试（使用 Node 内置测试运行器）
npm test

# 手动测试文本召回（仅文本通道）
python3 scripts/recall.py --query "关键词" --cwd /path/to/project --no-vector --format text
```

插件为纯 ESM，无构建步骤。浏览器端 `client.js` 是预构建的客户端模块，其模块 id 必须与包名一致（`dsh-memsearch-with-rg`）。`cross-spawn` 及其依赖已内置在 `vendor/` 中并保留各自许可证文件，因此插件完全自包含。

## 许可证

MIT，详见 [LICENSE](LICENSE)。

本项目基于 [`zilliztech/memsearch`](https://github.com/zilliztech/memsearch)（`plugins/dsh`，MIT，Copyright (c) 2025 Zilliz Inc.）。内置的 `cross-spawn` 依赖树保留其在 `vendor/` 中各自的 MIT 许可证文件。
