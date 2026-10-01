# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions use canonical [PEP 440](https://packaging.python.org/en/latest/specifications/version-specifiers/), including prerelease identifiers.

## v0.9.3rc2 (2026-10-01)

### Fix

- **cli**: preserve search diagnostics and canonical paper ids (#2)

## v0.9.3rc1 (2026-09-22)

### Fix

- **search**: bound retrieval retries and return partial results

## v0.9.2 (2026-09-16)

### Fix

- **scoring**: clarify bound features with executable generation examples

## v0.9.1 (2026-09-16)

### Fix

- **scoring**: avoid DeepSeek thinking overhead in scorer generation

## v0.9.0 (2026-09-16)

### Feat

- **scoring**: generate bounded scorers from natural-language requirements

## v0.8.2rc1 (2026-09-14)

### Fix

- **ci**: align Search version metadata and guard image releases

## v0.8.1 (2026-09-12)

### Docs

- **CLI help 增强**：`qatlas search`（及 `survey` / `multi` 子命令）的 `--help` 增加 epilog——四种调用形态（agentic / `--direct` / `survey` / `multi`）、示例、认证说明与文档站链接（此前 `--help` 完全不提示 survey / multi 子命令）；`prog` 随挂载方式自适应（插件 `qatlas search` vs 独立 `qatlas-search`）。

### Fix

- `__version__` 与根 `VERSION` 文件同步（0.8.0 bump 时漏改，`test_version_exposed` 失败）。

## v0.8.0 (2026-09-12)

### Feat

- **CLI `survey` 子命令**：`qatlas search survey GOAL [--query …×6] [--author/--venue/--year-from/--year-to/--min-citations/--sort] [--sources] [--no-agent]`——经 qatlasd 的 `POST /api/search/survey` 做规则化综述检索，人类输出显式标注 post-filter bounded 覆盖声明与 agentic 用量。
- **CLI `multi` 子命令**：`qatlas search multi QUERY [--sources a,b]`——经 qatlasd 的 `POST /api/search/multi` 取逐平台原始命中（无融合），个人 backend key 由服务端注入。
- **插件协议 v2 迁移**：`qatlas search` 挂载 handler 改用 `(ctx, argv)` 签名；server 模式的 URL/token 解析与 HTTP 调用优先走 qatlas 客户端的 `pluginsupport` 公共层（PAT 注入、版本协商头、TLS 选项），qatlas 包缺席时保留原有独立解析回退。搜索为查询语义，版本不匹配只警告不硬失败。

## v0.7.0 (2026-09-09)

### Feat

- **可编程 Scorer 首版**：`ranking: "scorer"` + 严格 `scorer: {language, filter?, score}`；以 `qatlas-expr-v1` 提供白名单表达式、六个版本化特征、显式缺失值处理、过滤/条件/非线性函数、稳定排名。程序在合并后的完整候选集执行，不先用默认 scorer 截断；错误不静默回退。默认与 `ranking: "auto"` 语义保持不变。
- **能力发现与解释**：新增鉴权 `GET /v1/scoring/capabilities`；自定义 ranking 返回实际程序、哈希、特征版本、参考年份和 custom 分数尺度。`explain: true` 返回同次执行的有界轨迹，custom 的 score_detail=null，不伪造五分量账单。
- **CLI direct**：新增 `--ranking scorer --scorer-file`、`--explain`、本地 `--list-scoring-capabilities`；自定义 JSON 不缩进，保留分数精度和解释预算。未接通 qatlasd 的 server 路径在请求前明确拒绝新参数。

### Safety / Limits

- scorer 编译仅解析 AST 为受限不可变计划，不使用 eval/exec 或执行 Python 字节码；限制字节、节点、深度、候选与解释体积，检查有限数值和定义域，所有短路只执行选中路径。
- 搜索在读请求体前校验服务令牌，实际流字节限 64 KiB；检查 UTF-8 编码和 JSON 嵌套，覆盖 ASGI root_path。新增 explain 验证不回显原始输入。
- **Survey 整合保护**：`/v1/survey-search` 同样进入上述预鉴权和请求体保护；该端点的验证错误只返回静态字段路径和错误类型（最多20项），不回显原始输入、验证器上下文或 api_keys 动态键名。其他路由的原验证协议不变。

### Fix

- 修复 CLI `--direct --ranking auto` 将权重 provider 错传为 api_keys 的参数错位，改用关键字参数并增加真实 provider 调用回归测试。
- Survey 顶层 `ranking` / `scorer` / `explain`（包括 null/false）明确返回400，指引使用 `/v1/search`，不再静默丢弃调用方的自定义排序。保留原有 survey 规划、规则过滤和 S2 节流行为。

### Scope

- 本版在0.6.0基础上纳入Scorer及整合安全补丁，版本文件同步为0.7.0，不覆盖已有发布物。不修改 qatlasd/网页，不包含独立 `/v1/rank`、候选导出或服务端 LLM 评分程序生成。详见 `docs/scorers.md` 和 `docs/survey-search.md`。

## v0.6.0 (2026-09-08)

### Feat

- **有界规则化 survey 检索**（`POST /v1/survey-search`，qatlas-search#1）：接受 `goal`、可选 `queries`（≤6）、`rules`（`authors` / `venues` / `year_from` / `year_to` / `min_citations` / `sort`）、`sources`、`max_results`、`agentic`。规则是对有界取回集合的硬过滤——缺失元数据不满足过滤条件；`agentic` 下配置的 LLM 只做查询扩展与有界打分权重建议，不能放宽显式规则或虚构论文。响应回传生效 plan、逐查询计数/错误、真实 LLM token 用量与 `coverage.filter_mode="post_filter_bounded", exhaustive=false`，空结果不再被呈现为穷尽式作者检索。`api_keys` 仅可信 qatlasd 网关注入，plan 不回显凭据。
- **Semantic Scholar 请求节流**：`api.semanticscholar.org` 的请求发起（含重试）按 key 维度在单进程内至少间隔 1 秒（`RequestSlots`，进程级、跨线程共享；身份查询与关键词搜索共用同一闸门，key 以 sha256 指纹入槽不外泄）。多副本部署需共享限流或粘性路由，README 已注明。

## v0.5.0 (2026-09-08)

### Feat

- **reinject 二轮检索**（预期流程图 NL/URL → 论文引擎的回边）：fused 模式下勾选同时含网页引擎与学术源时，网页命中不再进融合排名，而是派生 ≤3 条二轮查询——URL 通道（arxiv.org / doi.org / nature.com / springer 链接抽取标识符）经 v0.4.0 身份端点精确取回，NL 通道把网页标题做成引号短语——**只打一轮勾选的学术源**（sources 白名单从构造上不被超出；标识符无可解析目标时丢弃且不占派生名额）；纯网页勾选回退为网页直接参与排名。`REINJECT_ENABLED` 代码常量开关；`SearchOutcome.reinject_counts` 纯观测字段；二轮失败记 `errors["reinject"]`。Semantic Scholar 随统一身份模型成为二轮 id 目标（含引用数）。
- **backend 失败契约迁移为 `(papers, error)` 元组**：`search()` 不再写实例 `last_error`（字段全仓删除），错误与论文走同一返回值——注册表单例在并发请求下的错误归属竞态由构造根治（丢失/张冠李戴不再可能）。`_collect_errors` 删除；`_fan_out` 与 reinject 逐查询聚合错误；契约违反（非元组返回/抛异常）失败进 errors 不外抛。**对外 wire 契约不变**；对内**新增 backend 需按新签名**（见 `base.py` docstring 与 merge 提交 e172702 的逐文件交代）。

### Refactor

- 测试：既有套件适配元组契约（含 21 处成功路径 `assert err is None`）；新增 `tests/test_reinject.py`（混合门控 / 白名单 / 路由 / 错误聚合 / 契约守卫）。
- 版本号对齐：pyproject / `__init__.__version__` 随 VERSION 一并升级（v0.4.0 时两者遗留 0.3.0）。
- `.claude/skills/qatlas-search/SKILL.md` 同步：23 源清单、multi / api_keys / 身份查询用法、reinject 语义。

## v0.4.0 (2026-09-07)

### Feat

- **身份感知查询**：`/v1/search` 接受可选 `arxiv_id` / `doi` / `title`（qatlasd 自 v0.30.0 起透传）。query 为空而身份在场时走精确查询而非空搜索 fan-out——arXiv backend 用 `id_list`（老式 ID 如 `quant-ph/9508027` 原样可用），OpenAlex 用 `filter=doi:`，Semantic Scholar 用 `paper/arXiv:<id>` / `paper/DOI:<doi>` 单对象端点（两者都有取 DOI）。Backend 新增 `supports_identity` 能力位，不支持身份的后端在 identity-only 查询下静默跳过（不发 HTTP、不记 error）。
- **空请求守卫**：query / title / arxiv_id / doi 全空返回 400（此前空 query 会 fan-out 出 `search_query=all:` 等 400 噪音）。pydantic 继续忽略未知字段，新旧 qatlasd 双向兼容（升级顺序：先本服务后 qatlasd）。

## v0.3.0 (2026-09-06)

### Refactor

- **scoring 拆分**：新增 `src/qatlas_search/scoring.py`，score 相关的一切收拢到这一个文件：`ScoringWeights` 权重模型、词法/引用/时效分量、复合打分 `score_papers`。此后 `paper.score` 只由该文件计算；`ranking.py` 只保留去重合并（`merge`）与编排，`rank()` 签名改为 `rank(query, papers, weights=None)`。**破坏性**：排序权重改为代码级配置（`scoring.py`）——YAML `search:` 段里的 `weight_*` key 被静默忽略；`/v1/admin/manifest` 不再返回 ranking 分组；`PUT /v1/admin/config` 更新 `weight_*` 返回 400。改权重只能改代码。

### Feat

- **分数可解释**：`/v1/search` 每条命中新增 `score_detail`——五个加权分量（lexical / phrase / citation / recency / agreement），与 `score` 在同一处代码生成，分量之和恒等于总分（线上 JSON 按各自 4 位小数舍入后亦然）。未打分的记录（如 server 模式转发的命中）为 `null`。
- **逐请求排序意图（L1）**：`/v1/search` 新增可选请求字段 `ranking: "auto"`——服务端用一次 LLM 调用（复用 `agent:*` 端点配置，temperature=0）从查询文本抽取权重 θ，经夹紧（每权重 ∈ [0,2]，`weight_lexical ≥ 0.3`，垃圾输入回退默认）后供本次打分使用；与 backend fan-out 并行执行，正常情况零串行延迟。响应新增 `ranking: {source: "llm"|"default", weights}` 审计块；未配置 LLM 或抽取失败时静默回退代码默认权重并记 `errors["intent"]`。CLI 对应 `--ranking auto`（仅 `--direct` 模式，server 模式会提示忽略）。无可编程面：θ 只是参数。
- **绝对化打分**：所有分量改为 (查询, 论文, 日历年) 的绝对函数——同一篇论文在任何查询、任何会话中分数恒定，可跨查询比较与存储复用。引用分量改为**年均引用率** `citations / max(今年−发表年, 1)` 经 log1p 饱和（100 引/年封顶 1.0）；无引用数、负哨兵值或无年份 → 中性 0.5，有年份的 0 引 → 0.0（"未报告"≠"零引用"契约保持）。时效分量改为 5 年半衰期指数衰减，无年份 → 中性 0.5（catalog 命中不再被系统性压低）。词法分量接入固定参考语料词频表 `_TERM_DF`（当前为空表 = 与均匀权重逐位等价；查不到的词永不抬权，空表/半表均安全）。`score_papers` 新增 `now` 参数供测试注入年份。
- **分数校准**：复合分及其分量账单除以随 θ 变化的常数上限，`score` 进入 ~[0,1]，与 qatlasd 本地 provider 的分数刻度可比（结果内排序不变）。已知边界：引用 2 个以上引号短语的查询仍可能略超 1.0（短语 boost 封顶为独立的未批准变更）。
- **稳健性**：`ScoringWeights` 字段加 `ge=0` 约束（手工构造的负权重此前可使校准分母为零/为负）；负引用数（部分源用作"未知"哨兵）不再使 `log1p` 抛错拖垮整次搜索。

### 注意

- qatlasd 侧 `RemoteHit`/`RemoteResponse`（Go）尚未声明 `score_detail`/`ranking` 字段：加法式新增键会被 Go 静默丢弃，**不破坏**现有链路，但端到端不可见，需主仓补字段后生效。

### Feat

- **multi 模式与逐平台结果**：`/v1/search` 新增 `"mode": "multi"` —— 不做跨源合并与融合排序，每个被选中的 backend 返回自己的原始命中列表（保持该源自身排序），响应为 `{"results": {backend: [hit, ...]}, "errors": {...}}`。fused 模式（默认）行为不变。hit 对象新增 `raw_rank` / `raw_score`（可空，additive）。
- **per-request API keys**：`/v1/search` 请求新增 `"api_keys": {backend: key}`，qatlasd 把当前用户在网页端配置的第三方 key 解密后注入；请求级 key 只覆盖对应 backend（engine 为每个 backend 生成 Settings 副本），服务端 YAML 里的同名 key 作为兜底。请求了但无 key/配置不可用的 backend 会记入 `errors`（不再静默丢弃）。
- **新增 backend（17 个）**：学术免 key —— PubMed（esearch+efetch 两步，可选 key 提速）、Europe PMC、DBLP、DOAJ、OpenAIRE；学术需 key（用户 key 或服务端兜底）—— CORE、NASA ADS、Springer Nature、IEEE Xplore、Scopus；网页引擎 —— Wikipedia（免 key）、SearXNG（自托管 `searxng_url`）、Tavily、Exa、Serper（Google SERP）、Brave、Kagi。OpenAlex 新增可选 `openalex_api_key`（免费账号 key，2025 年起匿名额度收紧）。`label` / `category`（academic|web）/ `key_setting` 成为 Backend 类属性。
- **`GET /v1/backends`**：backend 目录端点（bearer 鉴权），返回 `[{name, label, category, requires_key, user_key, available}]`，供 qatlasd 的 `/api/search/backends` 与前端复选框使用。
- admin manifest 补齐全部新 key 字段的分组与说明（`*_api_key` 自动打码）。

### Fix

- 修正 `__version__` 长期停留在 0.1.0 的漂移（此前 VERSION 已是 0.2.1）。

## v0.2.1 (2026-08-30)

### Fix

- **API**: `/v1/search` hit objects now include the normalized `abstract` field so qatlasd can render real paper summaries on both classic and Agentic search cards. The field is additive and may be `null` when a backend has no abstract.

## v0.2.0 (2026-08-30)

### Feat

- **rag backend**: 新增 `rag` 检索后端（`src/qatlas_search/backends/rag.py`），经独立部署的 qatlas-rag 微服务提供本地论文语料的语义检索。通过 `search.rag {enabled, url, token}` 配置启用（默认关闭），token 需与 qatlas-rag 的 `rag.service_token` 一致；启用后还需把 `rag` 加入 `default_tools` 或在请求的 `sources` 中显式指定。接口协议见 README"对 qatlas-rag 的依赖"。

### Docs

- 措辞统一（"wire 契约"→"接口协议"等），README 补充对 qatlas-rag 的依赖说明。

## v0.1.0 (2026-08-27)

### Feat

- 首个发布版本：agentic 多源学术检索微服务，fan-out 到 arXiv / OpenAlex / Semantic Scholar / Crossref / qatlasd 论文目录（catalog），可选 LLM 总结；提供 admin manifest 与配置回写端点，对接 qatlasd 的 admin UI。
