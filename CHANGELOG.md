# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) during pre-1.0 development.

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
