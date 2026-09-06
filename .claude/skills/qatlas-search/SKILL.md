---
name: qatlas-search
description: Search academic papers (quantum computing and adjacent fields) via the qatlas-search API. Use when asked to find papers, literature, references, or surveys on a topic, or when testing the search service. Lexical-first retrieval — query phrasing matters, see the template below.
---

# qatlas-search 学术检索

多源（arXiv / OpenAlex / Semantic Scholar / Crossref / catalog / rag）词法优先的
论文检索微服务。返回**带评分且可解释**（`score` + `score_detail` 五分量账单）的论文列表。

## 调用方式

### 第一步：先问用户用哪条路

调用前**先反询问用户**："用 CLI 还是 HTTP？"——除非上下文已明确（比如用户
提到 curl / 接口 / 服务，或已经在测排序）。用户未表态时，按此规则自选并向
用户说明：

| 场景 | 选择 |
|---|---|
| 验证搜出来的结果 / 排序 / 打分 / score_detail | **CLI**（快，免起服务） |
| 测 HTTP 接口契约、鉴权、参数校验 | **HTTP** |
| 要 LLM 结论（`conclusion`，仅 HTTP 有） | **HTTP** |
| 给其它程序/agent 持续调用 | **HTTP** |
| 随手查文献、不确定 | **CLI** |

两条路走同一套核心管线（同配置同查询结果一致）；区别在外围——CLI 测"搜得
准不准"，HTTP 测"接口对不对"。

### 路径 A：CLI（--direct 直连各学术源，**无需启动任何服务**）

```bash
cd /home/lxy/workspace/Qatlas/qatlas_search开发/qatlas-search

.venv/bin/qatlas-search --direct "surface code threshold" --json      # JSON 输出
.venv/bin/qatlas-search --direct '"magic state distillation" overhead' -v   # 人读 + 每源命中/错误
.venv/bin/qatlas-search --direct "error correction 最新" --ranking auto --json   # LLM 抽取排序意图
```

| 常用 flag | 作用 |
|---|---|
| `--tools arxiv,openalex` | 限定数据源（缺省用配置默认源） |
| `--ranking auto` | LLM 从查询语句抽取排序权重 θ（需在 `~/.qatlas/config.yaml` 配置 `agent:` 段） |
| `--max-results N` / `--top N` | 每源抓取量 / 展示条数 |
| `--json` / `-v` | JSON 输出 / 每源命中数与错误 |
| `--list-tools` | 查看哪些源当前就绪 |

注意：**必须带 `--direct`**——不带时 CLI 默认走 qatlasd（server 模式，需要完整
qatlas 栈）。`--direct` 连 qatlas-search 自己的 HTTP 服务都不需要，只读
`~/.qatlas/config.yaml` 这一个配置文件（未配置也能搜，只是 LLM 相关功能不可用）。

### 路径 B：HTTP（打 qatlas-search 自己的接口）

需要先在本机起这个 FastAPI 服务：`uv run uvicorn qatlas_search.service.app:app --port 8600`

```bash
curl -s -X POST http://localhost:8600/v1/search \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer <service_token>' \        # 未配置 service_token 时省略此行
  -d '{"query": "<查询语句>", "max_results": 10, "ranking": "auto"}' | python3 -m json.tool
```

`sources: null` 用服务端默认源；`agent: true` 附 LLM 结论（同样需要在
`~/.qatlas/config.yaml` 配置 `agent:` 段）。

### 输出结构（两种方式字段一致）

命中含 title/authors/year/doi/arxiv_id/url/venue/citations/source/`score`/
`score_detail`（五分量账单 lexical/phrase/citation/recency/agreement，之和恒等于
`score`）；`ranking` 标明实际生效的权重来源；`errors` 按源给出、不致命。

## 查询语句怎么写（10–100 字符）

这是**词法检索**，不是聊天：精准词项命中决定分数。写成检索式，不要写成句子或问题。

**模板**：

```
[2–6 个领域关键词] + [0–2 个引号短语] + [可选：1 个意图词]
```

**例句**（可直接套用）：

| 查询语句 | 说明 |
|---|---|
| `surface code threshold` | 3 关键词，22 字符——最典型形态 |
| `"magic state distillation" overhead` | 引号短语 = 逐字匹配标题/摘要 |
| `VQE ansatz comparison` | 缩写全大写，原样匹配 |
| `quantum error correction 综述` | 意图词"综述"配合 `ranking:"auto"` 提高引用权重 |

**规则**：

1. **英文关键词为主**——论文语料是英文，中文词匹配不到
2. **多词概念加引号**：`"surface code"` 逐字匹配；不加引号则拆词后各自命中
3. **不要整句/疑问句**：如 "请问有哪些关于表面码阈值的最新工作？"——虚词全部
   拖累词法命中，且 arXiv 后端把每个词 AND 起来，长查询容易 0 结果
4. **超长就删词**：只保留区分度最高的 2–6 个词；"quantum"这类领域 ubiquitous
   的词价值低，"transmon""distillation"这类稀有词才是得分点
5. **想影响排序**：在语句尾部加一个意图词（`最新` / `综述` / `奠基`），并配
   `ranking:"auto"`；仅此而已，不要为此堆长句
