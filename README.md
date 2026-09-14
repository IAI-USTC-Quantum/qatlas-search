# qatlas-search — QuantumAtlas 的多源学术检索微服务

独立的学术检索微服务：并行查询多种学术与网页来源，融合结果并按词项和引用量排序，支持可编程 Scorer、规则化 survey 和可选 LLM 总结。服务由 qatlasd 代理，不需要 GPU 或向量库。

## 本地安装

本仓不发布 PyPI 包；从源码安装开发环境（Python 3.11+，CI 使用 3.12）：

```bash
uv sync --locked --extra dev
uv run --no-sync qatlas-search --help
```

完整接口、配置、CLI、测试、镜像部署与版本发布边界见 [完整项目概览](docs/overview.md)。
专题指南：[Scorer](docs/scorers.md) · [Survey](docs/survey-search.md)。
Scorer JSON 只维护在 `docs/examples/scorers/`，命令示例均从仓库根目录执行。

## 文档

[文档目录](docs/index.rst)使用原生 Sphinx + MyST + Furo；完整正文只维护在 `docs/`，不在 README 重复维护。
文档构建独立于 `pyproject.toml` / `uv.lock`，不安装应用或 GPU 依赖，也不访问检索服务。

从仓库根目录执行（Python 3.12、uv 0.11.30）：

```bash
uv venv --python 3.12 .venv-docs
uv pip sync --no-config --python .venv-docs/bin/python --require-hashes docs/requirements.txt
source .venv-docs/bin/activate
sphinx-build -W --keep-going -n -b html docs build/docs
python docs/check_build.py build/docs
```

产物为 `build/docs/index.html`，只在本地生成，不自动发布。
独立的 `.github/workflows/docs.yml` 对默认分支 push/PR 的 README、docs 和该 workflow 变更执行同样的严格构建与校验，也支持手动运行；不发布网站、镜像或应用版本，不上传私有文档到公共服务。

文档依赖在 `docs/requirements.in` 指定，`docs/requirements.txt` 锁定全部依赖的版本和哈希。
Sphinx 暂固定 8.2.3，以避开 9.1.0 已确认的中文搜索回归；不对搜索实现打补丁。
有意更新文档依赖时，用同一 uv 版本重新生成锁并完整验证：

```bash
uv pip compile --no-config --python-version 3.12 --generate-hashes docs/requirements.in -o docs/requirements.txt
```

## 开发与发版

本地开发、接口与完整发版步骤见 [项目概览](docs/overview.md)。版本由 Commitizen 同步 `pyproject.toml` / `VERSION`（PEP 440）；授权后 `cz bump` 并推送 tag，CI 发 GHCR 镜像与 GitHub Release，不发 PyPI。本仓不用 GoReleaser。
