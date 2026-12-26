# gkm-tl

《学园偶像大师》(Gakuen iDOLM@STER / 学マス) 游戏文本自动化翻译与增量构建工具。

`gkm-tl` 同步官方资源、社区 Release 与可选 Nightly，按文件提取剧情、Master、通用文本和界面词条。增量状态保存在 `cache/state.db`，最终产物为 `output/GakumasTranslationData.zip`。

## 流水线

```mermaid
flowchart LR
    S[资源同步] --> E[按文件和表比较内容]
    E --> D[(SQLite)]
    D --> T[待译条目与翻译记忆]
    T --> D
    D --> B[增量构建]
    B --> V[差分检查]
    V -->|可归因的译文错误| R[定向修复]
    R --> V
    V -->|通过| P[按清单打包]
```

- **提取**：跟踪原脚本、两层译文、角色配置与 Master 表指纹。只重新解析有变化的输入。ADV 通过序列对齐延续条目标识，行号只用于定位；Master 保留复合主键、重复键次序和字符串数组位置。
- **效果说明**：对照官方 `*ProduceDescriptions` 数组，保留上游已匹配的片段，按整组语境翻译缺失文本，不把助词单独送译。审校时 `¦` 分隔待译片段；数字、标签、换行留在原片段，省略助词也要保留分隔符。构建时核对描述长度、顺序和匹配键。
- **翻译**：优先采用上游译文，Nightly 补缺。机器译文按条目标识和原文指纹恢复，按批提交。术语和翻译记忆用于减少重复请求，连续剧情按顺序传递上下文。没有待译条目也会处理人工更新、删除和检查规则变化。
- **验收**：官方脚本或上游译文本身可能包含大量报错。流水线对比官方原文、仅回填已有译文的基线和本轮产物；原有问题只记账，不发送给模型。新增可归因错误才阻断。只有定位到机器译文字段的错误才会自动修复，结构损坏、缺少验收记录和产物被改写直接阻断打包。
- **发布**：仅打包通过验收的索引文件，保留插件要求的 `local-files/` 目录项。未变化的产物复用原 ZIP。失败不会覆盖上次成功的 ZIP；构建中的目录不是发布凭据。

## 🚀 快速开始

### 1. 环境准备

- **Python** $\ge$ 3.12
- **[uv](https://docs.astral.sh/uv/)**

### 2. 安装依赖

```bash
git clone https://github.com/huochai67/gkm_tl.git
cd gkm_tl
uv sync
```

### 3. 配置

```bash
cp config.yaml.example config.yaml
```

编辑 `config.yaml`，选择支持 `reasoning_effort` 和结构化输出的 OpenAI 兼容接口与模型。翻译和定向修复都显式指定思考强度；省略或填写 `null` 时使用 `medium`。例如使用 Gemini 官方兼容接口：

```yaml
llm:
  base_url: "https://generativelanguage.googleapis.com/v1beta/openai"
  api_key: "your-gemini-api-key"
  model: "gemini-4-hydrogen"
  max_tokens: 4096
  batch_size: 20
  max_batch_chars: 6000
  max_concurrent: 5
  max_retries: 3
  timeout: 180
  reasoning_effort: medium
  skip_changed: true
```

Master 拉取需要游戏账号的 Firebase Refresh Token（不是 Octo API Key）。推荐使用环境变量，或填入本地 `config.yaml` 的 `master.refresh_token`：

```bash
read -rs -p 'Firebase Refresh Token: ' MASTER_REFRESH_TOKEN; echo
export MASTER_REFRESH_TOKEN
```

每次运行都会使用配置的 `refresh_token` 实时向 Firebase 兑换最新鉴权凭证（不在本地磁盘缓存令牌）。游戏版本默认从 Google Play 探测，也可通过 `MASTER_APP_VERSION` 显式指定。

GitHub Actions 需设置 Secret `MASTER_REFRESH_TOKEN`；可选设置 Variable `MASTER_APP_VERSION`。Master 认证或下载失败会终止流水线，保留已发布的表缓存。

### 翻译和检查策略

```yaml
translation:
  changed_policy: review
  terms:
    - {jp: プロデューサー, cn: 制作人, scope: resource, locked: true}
  character_profiles:
    hski: "对制作人的称呼统一为「制作人」"
validation:
  repair_attempts: 1
```

`changed_policy`：`keep` 沿用变更前的已有译文，`review` 按原文差异决定保留或重译，`retranslate` 重新翻译。未设置时沿用 `llm.skip_changed`。术语按需注入，可按 `scope`、`field`、`speaker`、`file` 限定。`repair_attempts` 是构建期额外修复轮数，取值 0–3；设为 0 仍会检查并报告新增问题。

### 4. 运行流水线

```bash
# 完整同步、翻译、差分验收和打包
uv run python run.py
# 已有完整输入时跳过同步；待译条目仍可能调用 LLM
uv run python run.py --cached-sources

# 或单独运行任意阶段
uv run python stages/download.py
# 仅拉取 Master，不下载 ADV 或翻译包，不调用 LLM
uv run python stages/download.py --master-only
uv run python stages/download.py --master-only --export-yaml output/master-yaml
uv run python stages/extract.py
uv run python stages/translate.py
uv run python stages/build.py
uv run python stages/validate.py
uv run python stages/package.py
```

---

## ⚙️ 配置与环境变量说明

环境变量优先级高于 `config.yaml`（无 `config.yaml` 时自动回退内置默认配置）：

| 环境变量 | 覆盖配置项 | 说明 |
| :--- | :--- | :--- |
| `CONFIG_PATH` | *(配置文件路径)* | 自定义配置文件路径（默认 `config.yaml`） |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | `llm.*` | OpenAI-compatible 接口地址、密钥与模型名 |
| `LLM_MAX_TOKENS` | `llm.max_tokens` | 单次请求最大生成 Token 数（默认 `4096`） |
| `LLM_BATCH_SIZE` | `llm.batch_size` | 单批最大条目数（默认 `20`） |
| `LLM_MAX_BATCH_CHARS` | `llm.max_batch_chars` | 单批最大日文源字符数预算（默认 `6000`） |
| `LLM_MAX_CONCURRENT` | `llm.max_concurrent` | 并发翻译线程数（默认 `5`） |
| `LLM_MAX_RETRIES` | `llm.max_retries` | 网络超时与 `429/5xx` 自动退避重试次数（默认 `3`） |
| `LLM_MAX_FALLBACK_ITEMS` | `llm.max_fallback_items` | 单次构建最多临时回退的条目数（0–10；本地默认 `0`，Nightly 默认 `1`） |
| `LLM_TIMEOUT` | `llm.timeout` | 请求超时秒数（默认 `180`） |
| `LLM_REASONING_EFFORT` | `llm.reasoning_effort` | 思考强度（`minimal` / `low` / `medium` / `high`，默认 `medium`，按模型支持选择） |
| `LLM_SKIP_CHANGED` | `llm.skip_changed` | 是否跳过原文变更但已有旧译文的条目（默认 `true`） |
| `PATHS_CACHE_DIR` | `paths.cache_dir` | 状态与中间产物缓存根目录（默认 `cache`） |
| `PATHS_SERVER_CACHE` / `PATHS_MOD_CACHE` / `PATHS_NIGHTLY_MOD_CACHE` / `PATHS_OUTPUT` | `paths.*` | 各子缓存与产物输出路径 |
| `GITHUB_OWNER` / `GITHUB_REPO` | `github.owner` / `repo` | 上游汉化模版仓库（默认 `chinosk6/GakumasTranslationData`） |
| `GITHUB_USE_NIGHTLY` / `GITHUB_NIGHTLY_URL` | `github.use_nightly` / `nightly_url` | Nightly 补充包开关与下载地址 |
| `MASTER_REFRESH_TOKEN` | `master.refresh_token` | 游戏账号 Firebase Refresh Token；每次运行时实时兑换鉴权凭证 |
| `MASTER_APP_VERSION` | `master.app_version` | 游戏客户端版本；默认从 Google Play 自动探测 |
| `GITHUB_TOKEN` / `GH_TOKEN` | — | GitHub API 认证 Token（提升配额避免匿名 403 限流） |
| `OCTO_*` (`APP_ID`, `CLIENT_SECRET`, `VERSION`, `URL`, `API_KEY_SEED`, `CACHE_KEY`, `CACHE_IV`, `DATA_PATH`, `VERIFY_SSL`) | `octo.*` | Octo 资源服接入参数与证书校验开关 |
| `PREVIOUS_OCTO_REVISION` / `PREVIOUS_MOD_VERSION` / `PREVIOUS_MASTER_VERSION` | — | CI 上次完成构建的三源指纹；旧 SHA 清单会触发一次重新同步 |
| `BUILD_VERSION` | `version.txt` | 构建版本号（默认 `auto-YYYY-MM-DD`） |

首次打开状态库会读取旧版 `translated.json` 或 `extract.json`，不改写旧文件。只有 UID 没有原文的旧断点无法证明译文归属，不自动套用。旧 Master YAML 仍可读取，下一次 Master 版本更新会原子发布 `cache/server/master/master.sqlite3`。`--export-yaml` 仅用于查看数据，选择独立的导出目录。升级前建议保留原缓存备份。同一缓存目录只运行一条流水线。

---

## 🛠️ 辅助工具与测试

```bash
# 导出新增 / 原文变更待审校条目
uv run tools/export_pending.py
uv run tools/export_pending.py --status new
# 查看上次运行统计并交互式审校，每次保存后立即提交
uv run tools/review.py
# 待审条目、全部脚本诊断、短名称和标签的双语候选
uv run tools/export_pending.py --status review
uv run tools/export_pending.py --status issues
uv run tools/export_pending.py --status terms
# 仅保留已确认的行，编辑 cn，保留 segment_id 和 source_hash
uv run tools/export_pending.py --apply cache/review.json

# ADV .txt 脚本语法、时间轴与源脚本差分对账检查
uv run tools/check_txt.py
uv run tools/check_txt.py --summary output/GakumasTranslationData/local-files/resource
uv run tools/check_txt.py --source cache/server/res_raw --regressions-only \
  --baseline cache/mod/local-files/resource output/GakumasTranslationData/local-files/resource

# 运行单元与端到端回归测试套件
uv run python -m unittest discover -s tests
```

---

`cache/reports/run.json` 提供阶段耗时、增量文件数、模型请求与构建统计。`cache/reports/quality.json` 汇总官方、继承、新增、已解决和阻断问题。完整诊断可通过 `--status issues` 导出，人工修正后重新构建。`check_txt.py` 默认是独立诊断工具，原始错误总数不等于发布失败数；不要把 `--strict` 直接用于全量发布。

### 排查 Nightly 翻译失败

Actions 的 `translation-reports` 附件包含 `translation_failures.json`。`failures` 列出未通过的 UID、原文、拒绝的译文、原因和回退方式；`first_pass_errors` 按条目统计首次失败，`request_errors` 按请求统计接口、截断、JSON 和 ID 问题。`by_strategy` 和 `by_master_table` 可用于定位首次通过率低的文本类型。日志只展示前 10 条摘要，不输出 HTTP 响应正文或凭据。

Nightly 默认最多允许 1 条内容校验失败。仅空白变化且旧译文通过校验时沿用旧译文，否则保留原文或原始描述节点。临时回退只用于本次构建，不写入翻译记忆，下次仍会重试。超限、固定术语冲突、接口故障、不可解析的响应及新增结构错误仍阻止发布。连续 3 批接口失败或完全无法解析时停止分发新任务，保留已通过的批次。

在仓库 Actions Variables 设置 `LLM_MAX_FALLBACK_ITEMS=0` 可禁止回退。Nightly 的 `LLM_MAX_TOKENS` 默认为 `16384`，可按提供商上限调整。回退条目数会写入新发布包的说明。

## 🙏 致谢与参考

- [chinosk6/GakumasTranslationData](https://github.com/chinosk6/GakumasTranslationData) — 《学园偶像大师》社区汉化数据仓库与规范参考。
- [campus](https://github.com/vertesan/campus) — Master 登录协议、数据库解密流程与 Protobuf 定义参考；AGPL-3.0 许可见仓库根目录 [LICENSE](LICENSE)。
- [gakumasu-diff](https://github.com/vertesan/gakumasu-diff) — 原 Master YAML 数据源与格式参考（现已改为直接拉取游戏服）。
- [GakumasLocalify](https://github.com/chinosk6/GakumasLocalify) — 学园偶像大师本地化补丁插件。
