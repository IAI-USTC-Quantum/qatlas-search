# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) during pre-1.0 development.

## Unreleased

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
