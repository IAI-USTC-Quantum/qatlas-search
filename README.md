# qatlas-search — QuantumAtlas 的多源学术检索微服务

[QuantumAtlas](https://github.com/IAI-USTC-Quantum/QuantumAtlas) · [CLI](https://github.com/IAI-USTC-Quantum/qatlas-cli) · [Discovery 客户端](https://github.com/IAI-USTC-Quantum/qatlas-discovery) · [Match 匹配](https://github.com/IAI-USTC-Quantum/qatlas-match) · [Apache-2.0](LICENSE)

独立的学术检索微服务：并行查询多种学术与网页来源，融合结果并按词项和引用量排序，支持可编程 Scorer、规则化 survey 和可选 LLM 总结。服务由 qatlasd 代理，不需要 GPU 或向量库。

## 本地安装

本仓不发布 PyPI 包；从源码安装开发环境（Python 3.11+，CI 使用 3.12）：

```bash
git clone https://github.com/IAI-USTC-Quantum/qatlas-search.git
cd qatlas-search
uv sync --locked --extra dev
uv run --no-sync qatlas-search --help
```

本地开发可运行 `uv run --no-sync pytest -q` 做离线验证。需要直接查询公开来源时运行
`uv run --no-sync qatlas-search --direct "quantum phase estimation" --tools arxiv --top 3`，这一步会访问 arXiv。
自托管可在仓库根目录运行 `docker build -t qatlas-search:local .`。请为内部服务配置独立的共享令牌，用户请求经主服务转发。

完整接口、配置、CLI、测试、镜像部署与版本发布边界见 [完整项目概览](docs/overview.md)。
专题指南：[Scorer](docs/scorers.md) · [Survey](docs/survey-search.md)。
第一阶段提供显式 `POST /v1/scoring/generate`：默认关闭，将自然语言要求生成并编译为受限 Scorer；不检索或执行，调用方确认后提交现有 `/v1/search`。详见 [生成契约与资源边界](docs/scorers.md#自然语言生成第一阶段)。
Scorer JSON 只维护在 `docs/examples/scorers/`，命令示例均从仓库根目录执行。

## 文档

[文档目录](docs/index.rst)使用原生 Sphinx + MyST + Furo；完整正文只维护在 `docs/`，不在 README 重复维护。
文档构建独立于 `pyproject.toml` / `uv.lock`，不安装应用或 GPU 依赖，也不访问检索服务。

从仓库根目录执行（Python 3.12、uv 0.11.30）：

```bash
uv run --locked --script docs/build.py
```

产物为 `build/docs/index.html`，只在本地生成，不自动发布。
独立的 `.github/workflows/docs.yml` 对默认分支 push/PR 的 README、docs 和该 workflow 变更执行同样的严格构建与校验，也支持手动运行。该工作流仅构建和校验文档。

文档依赖写在 `docs/build.py` 的 PEP 723 头，锁为 `docs/build.py.lock`。
Sphinx 暂固定 8.2.3，以避开 9.1.0 已确认的中文搜索回归；不对搜索实现打补丁。
有意更新文档依赖时，改脚本头并用同一 uv 版本重新锁：

```bash
uv lock --script docs/build.py
```

## 开发与发版

本地开发、接口与完整发版步骤见 [项目概览](docs/overview.md)。版本由 Commitizen 同步 `pyproject.toml` / `VERSION`（PEP 440）；发版时用 `cz bump` 创建版本提交和 tag。推送本次 tag 后，CI 发布 GHCR 镜像和 GitHub Release。本仓不用 GoReleaser。

## 参与开发

欢迎通过 [Issues](https://github.com/IAI-USTC-Quantum/qatlas-search/issues) 提交可复现的问题，或用 Pull Request 贡献改进。
涉及行为变化时请附离线测试，使用合成样例或模拟响应。请先移除凭据、内部地址和用户数据。

源码按 [Apache License 2.0](LICENSE) 许可。外部数据源、论文全文及托管服务各自的访问条件仍然适用。
