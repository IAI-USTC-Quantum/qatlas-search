# 可编程 Scorer 使用指南

> 本能力供本微服务 HTTP 与 CLI `--direct` 使用；不提供服务端 LLM 程序生成、独立 `/v1/rank` 或候选导出。qatlasd/网页的端到端接入需另行验证。

## 1. 三种排序入口

| ranking | 行为 |
|---|---|
| 缺省或 null | 当前固定公式和默认权重 |
| `"auto"` | 原线：服务调用配置的 LLM 选择三个权重；失败仍回退默认并记 intent 错误 |
| `"scorer"` | 执行调用方提交的评分程序，不调用意图 LLM |

`ranking` 是模式，`scorer` 是程序，不是一个权重参数。外部 Agent 可以阅读能力说明后编写程序；服务不会在 scorer 缺省时替它生成程序。

`agent: true` 仍只表示对最终结果生成总结；可以与 scorer 模式并用。

## 2. 快速使用

### HTTP

以下命令假设微服务已经部署且可达；将地址和令牌替换为自己的值。配置了服务令牌时，搜索与能力接口都要求 Bearer 鉴权。

```bash
curl -s http://localhost:8600/v1/scoring/capabilities \
  -H 'Authorization: Bearer <service_token>'

curl -s http://localhost:8600/v1/search \
  -H 'Authorization: Bearer <service_token>' \
  -H 'Content-Type: application/json' \
  -d '{
    "query": "surface code threshold",
    "sources": ["arxiv", "openalex", "semantic_scholar"],
    "ranking": "scorer",
    "scorer": {
      "language": "qatlas-expr-v1",
      "filter": "lexical >= 0.6",
      "score": "log1p(coalesce(citations, 0))"
    },
    "explain": true,
    "max_results": 10
  }'
```

### CLI

从项目根目录执行：

```bash
# 仅显示本地语法、特征和限额，不需要查询、配置或网络
qatlas-search --list-scoring-capabilities

# 实际检索：读取本地 JSON 程序，直连已选数据源
qatlas-search --direct "surface code threshold" \
  --ranking scorer --scorer-file docs/examples/scorers/classic.json --json

qatlas-search --direct "surface code threshold" \
  --ranking scorer --scorer-file docs/examples/scorers/recent.json --explain --json

# 原有 LLM 配权重模式仍可使用；需服务 YAML 中配置 agent
qatlas-search --direct "surface code threshold 最新进展" --ranking auto --json
```

- `--max-results` 仍为 CLI direct 的每源预算；`--top` 为展示条数。scorer 模式要求二者为正数。
- scorer 文件必须是 UTF-8 JSON，整个文件最多 4 KiB（含空白）；读取在 JSON 解析前受限。
- scorer 模式的 `--json` 使用非缩进格式，防止美化输出扩大解释字节预算；旧默认/auto 输出格式不变。
- CLI 默认的 server 路径走 qatlasd，其 scorer/file/explain 参数在请求及鉴权解析前明确报不支持。不要用 `--server` 指向本微服务来绕过这一点，两者协议不同。
- CLI direct 的 `--agent` 不生成总结，沿用旧语义；需要总结用微服务 HTTP。

## 3. 程序格式

```json
{
  "language": "qatlas-expr-v1",
  "filter": "lexical >= 0.5",
  "score": "lexical * exp(-coalesce(age_years, 10) / 2)"
}
```

- language、score 必填；filter 可选，默认 `true`。
- 字段必须是字符串，不接受未知字段或额外配置。
- filter 必须返回布尔值，score 必须返回非空有限数值。
- 先过滤，再评分；false 候选的 score 不执行。
- 服务对完整的合并候选集评分，不先按默认分数截断；按 score 降序，同分保持合并顺序，最后截取 max_results。
- 平台不强制词法优先、不限制权重、不强制归一化；但不会替程序补充不存在的特征。

参数冲突返回 400：

- ranking=scorer 却缺少 scorer；
- 提交了非 null scorer，却未选择 ranking=scorer；
- ranking=scorer 与 mode=multi 同时使用。

multi 无自定义评分，原有合法 auto/agent 参数继续忽略。explain 默认为 false，必须是真正的 JSON 布尔值；默认/auto 不生成新增解释树。

## 4. 六个特征

特征基于两轮检索汇总、身份去重和元数据合并后的论文，按实际执行路径惰性读取。

| 特征 | 类型 | 定义 |
|---|---|---|
| lexical | number | 当前未加权词项命中基础分，标题全权重、摘要半权重，0～1 |
| phrase | number | 当前短语奖励，标题每短语0.5、摘要0.25；可累计超过1 |
| citations | number 或 null | 累计引用数，负哨兵或未知为null，已报告的0保留0 |
| year | number 或 null | 发表年份，缺失或非正值为null |
| age_years | number 或 null | max(本次参考年份-year,0)，无年份为null |
| source_count | number | 合并后不同非空来源数量 |

词法/短语特征复用现有实现，不升级分词规则。空文本身份查询的 lexical、phrase 为0；若设置词法门槛导致身份命中被过滤，服务不擅自放宽。

不提供 raw_score/raw_rank、fame、任意字符串运算或跨候选集合统计。引用量不是“著名程度”的唯一含义，缺少的数据不会由公式凭空生成。

## 5. 语法与类型

支持有限十进制数字（含小数/科学计数）、小写 true/false、特征名称、括号以及：

```text
+ - * /               算术及一元正负
< <= > >= == !=       单次比较
not and or            布尔逻辑
```

优先级从高到低：括号/函数、一元正负、乘除、加减、比较、not、and、or。二元算术左结合。禁止链式比较，写成 `a < b and b < c`。

| 函数 | 约束 |
|---|---|
| min(a,b), max(a,b), abs(x) | 非空有限数值 |
| clamp(x,lo,hi) | lo <= hi |
| log1p(x) | ln(1+x)，x > -1 |
| sqrt(x) | x >= 0 |
| exp(x) | 结果必须有限，溢出报错 |
| coalesce(x,fallback) | fallback是非空同类值，只在x为空时执行 |
| is_missing(x) | 返回是否为null；也允许传非空值 |
| where(condition,a,b) | condition必须布尔；分支基类型一致，只执行选中分支 |

所有函数只接受固定数量的位置参数。and/or 短路执行，布尔不隐式转数字。没有循环、赋值、导入、属性、下标、自定义函数、幂、容器、反射、网络或文件访问。没有字符串、null字面量、注释、Unicode标识符、下划线数字或十六进制数字。

### 缺失值要显式处理

```text
log1p(citations)                 # 422：citations可能为空
log1p(coalesce(citations, 0))    # 合法：作者明确选择缺失按0处理
```

编译器不做filter/分支的非空推导：即使filter已经检查引用非空，score中仍要写coalesce。where任一分支可能为空，则整个表达式也可能为空。

## 6. 结果与解释

自定义 score 可以为负或大于1，保留浮点精度，不可当作概率，也不能自动跨程序比较。

响应 ranking 记录：

- source=scorer，weights=null；
- language、feature_version、scorer_hash；
- 固定的 as_of_year；
- score_scale=custom；
- 实际生效的 scorer 程序（外侧空白已规范化，filter缺省补true）。

哈希由带语言/特征版本的规范化类型计划生成：空白、冗余括号、等价数字拼写不改变哈希；年份、查询和候选数据不在哈希内。

同程序、同版本、同查询、同合并记录和同参考年份才应得到相同结果。线上引用数、来源或年份变化可以改变分数。

### explain=true

自定义 hit 的 score_detail=null；不伪造五分量账单。score_explanation来自同一次真实执行，包含参与特征、中间值、分支、缺失替代、候选序号和最终分数。

- 仅返回top hits的解释；不重新求值以生成解释。
- 解释列表JSON编码预算64KiB，采用无缩进序列化口径；这是解释数据预算，不是整个响应体预算。
- 执行器按候选/请求的top预算分配轨迹容量，有界保留top轨迹。
- 裁剪明确标记truncated；极紧预算时可能仅返回 `{"truncated": true}`，不影响分数。
- 默认/auto的score_detail及四位小数账单保持原样。

## 7. 错误和资源限制

| 情况 | HTTP结果 |
|---|---|
| 缺少/错误服务令牌 | 401，搜索在读取请求体前鉴权 |
| 模式冲突 | 400 |
| 非UTF-8搜索JSON或字面NUL字节 | 400 |
| 搜索请求体超过64KiB | 413，按实际收到的字节数检查，包括分块请求 |
| scorer对象超过4KiB | 413 |
| JSON容器嵌套超过64 | 422，在JSON完整解析前拒绝 |
| 程序语法/类型/未知名称/节点深度超限 | 422，在任何数据源和LLM调用前拒绝 |
| 合并后候选超过1000 | 422，不静默截断 |
| 实际执行节点除零、定义域错误、非有限结果 | 422，带表达式位置和candidate_index，不返回半套排名 |
| 全部被合法过滤 | 200，空hits，不自动放宽规则 |

filter+score合计最多256个AST节点，深度最多32（包含表达式根、操作符及名称上下文）；解析前另检查括号/容器语法嵌套32。具体计数口径可查询capabilities。

HTTP的scorer大小按所提交字段的紧凑UTF-8 JSON（不ASCII转义、表达式外空白规范化前）计算；CLI文件限制按实际文件字节。候选限额按真实合并集合计算，不能仅因各源预算之和超过1000就推断唯一候选必然超限。

scorer错误返回安全detail对象（code/message/field/可选position/candidate_index），不回显原始对象或配置。位置采用1起始、对应返回的有效表达式，结束位置不包含在范围内。

显式scorer错误不回退默认、不跳过坏候选、不调用后续总结。backend失败仍按原有errors按源报告；scorer和数据源错误是两套不同契约。

程序只在本次请求编译一次，无全局无界编译缓存。执行器解释不可变的白名单计划，不使用eval/exec或Python字节码执行。

## 8. 离线测试与性能复测

从仓库根目录使用锁内开发依赖：

```bash
uv sync --locked --extra dev
uv run --no-sync --offline python -m pytest -q
uv run --no-sync --offline python scripts/benchmark_scorers.py --repeats 5
```

测试使用固定论文和模拟数据源，不需要服务配置或外网。覆盖原有路径、自定义语言攻击输入、
CLI/HTTP结果一致性、短路/缺失、程序与请求预算、解释、身份查询和reinject。

性能脚本使用已经合并的100/1,000个候选，固定参考年份2026及explain_top=100；记录重复运行中位数、
独立编译成本和另一次执行的Python分配峰值。它不测上游网络、去重、HTTP链路或真实检索质量，
也不是延迟SLA。实际运行结果应随环境重新测量。

## 9. 接入边界

`/v1/survey-search` 与本功能共存，但它不是 scorer 入口。该端点显式拒绝
顶层 ranking/scorer/explain（含null/false），不自动执行或生成评分程序。它与 `/v1/search`
共享请求体及预鉴权保护，其他规划/过滤/输出仍是独立协议，详见 [Survey 整合指南](survey-search.md)。

- 默认离线测试覆盖微服务HTTP（进程内TestClient）与CLI direct；不代表真实服务或第三方API已通过集成验证。
- 接入qatlasd/前端链路前需检查请求透传、ranking.source、自定义负分/大于1的分数和解释字段；发布本服务不自动保证该链路兼容。
- default_tools、服务令牌配置与部署网络假设不变；本功能不是对项目已有配置鉴权风险的全面整改。
- scorer只能重排已召回候选，不能改变源内召回和二轮白名单。
- 本服务不提供独立/rank、候选导出或自动优化程序循环。

版本、预发布和失败恢复统一遵循 [项目概览：版本与发布开发流程](overview.md#版本与发布开发流程)，不在功能指南中单独维护另一套发版步骤。
