# 项目上下文（新会话请先读这份）

> **用途**：换会话也不丢背景的交接文档。这里只保留**当前状态、下一步和已知坑**；
> 里程碑历史与落地细节在 `docs/ROADMAP.md`，架构在 `docs/ARCHITECTURE.md`，决策在 `docs/DECISIONS.md`。
>
> **最后更新** 2026-12-29，Chinook 第三批明细行事实已实现（ADR-0046）：`chinook-v3` 新增曲目销售额、曲目数、明细订单数及流派/艺术家/专辑，发票级销售额并存。明细仅 `chinook-manager` 可见；编译器 `METRIC_GRAIN_MISMATCH` 由 L2 澄清，提示词未改。Chinook 黄金 61/61、真实 PostgreSQL 33/33；银行黄金 31/31、离线 72/72；Ruff 两项与全量 pytest 2355 项（含本地真实库集成）通过。v7 首轮真实模型盲测已完成：抽取 7/12、执行 8/8、零不稳定（run `20261215T090154Z-e9cb38e`）；用户手测典型用例符合预期。抽取判分已忽略基准时间 `raw`，并将当次目录中指向同一指标的登记写法判等；日期等业务字段仍严格比较。两处分别定向核对两题的 6 条录制响应，不重算 v7。失败归因见 `docs/EVALUATION.md`，不外推准确率。产品化子项目 A 批次 0–6 已完成。2026-12-29 本机只读 PostgreSQL 真值验收复跑 33/33；SQL 探索原提示三次 2/3、显式提示试验三次 0/3 后已回退；新增仅限两类 JOIN 校验失败的一次修正尝试（每题最多两次模型调用），同一峰值年专项三次均完整命中并匹配独立真值，不外推稳定性。

---

## SQL 探索实验（2026-12-17）

- ADR-0047 新增独立的 `/api/explore`；默认关闭，原指标问数、受控 Agent 与 MCP 不改。`fixtures/chinook/catalog_explore.yaml` 含 11 张表的注解、业务术语映射和已批准关联；注解随语义草稿、发布和回滚。旧版本没有探索目录时仍可正常走指标问数。
- 本机验证目录为 `build/chinook/explore/catalog.sqlite`，发布版本 `chinook-explore-v1`。启动及试题参见 `docs/DEVELOPMENT.md` 的 SQL 探索小节。使用独立的应用和会话库，不覆盖默认 `8010` 实例。
- 浏览器真实模型验收：美国登记客户 13、AC/DC 播放列表 ID 1/8/17 各与只读真值一致；复杂题曾被 `METRIC_NOT_VERIFIED` / `JOIN_NOT_ALLOWED` 拒绝。脱敏诊断复跑定位到第 5 个查询块的第 1 个 JOIN 有非列操作数（`JOIN_OPERAND_NOT_COLUMN`），未执行。仅补探索提示，要求先在 CTE 或 WHERE 过滤排名、ON 只连接列；安全规则不变。调整后相同原题真实模型复跑一次通过校验并返回 27 行、未截断；尚未逐项比对年度明细、峰值和前三，不能视为结果准确率验收。
- 峰值年专项验收：`scripts.check_explore_peak_years` 从明细行独立计算预期结果，按国家与年份核对年度金额、区间累计、峰值年、艺术家及排序。当前样例真值为 9 国、45 个国家—年份组合、63 行。确认原模型 SQL 只投影峰值年；测试证明这种 SQL 能执行但无法通过完整性验收。探索提示要求输出全部期间、全区间总计与峰值排名，并避免未支持的显式窗口帧；未放宽 SQL 校验。最终原题真实模型三次：**1 次完整命中（63 行），2 次 `JOIN_ON_NOT_EQUALITY_ONLY` 拒绝**。不是稳定通过；下一步解决模型偶发将筛选写入 JOIN 的问题，不改现有权限和黄金答案。
- 2026-12-29 复测：原提示下三次真实模型验收为 2 次完整命中（63 行）和 1 次 `JOIN_ON_NOT_EQUALITY_ONLY`（scope 7 / join 3）。尝试加入显式错误/正确 JOIN 示例后，三次为 2 次 `JOIN_OPERAND_NOT_COLUMN` 拒绝、1 次结果真值不匹配；该提示词试验已回退，不能称为改善。现有 L4 仍 fail-closed；新增回归测试确认排名谓词留在 JOIN ON 会被拒绝。经用户确认，已实现现有两次调用上限内的一次校验反馈修正；只处理上述两类 JOIN 错误，修正结果仍完整经过 L4。
- 2026-12-29 定向修正：首次因 `JOIN_ON_NOT_EQUALITY_ONLY` / `JOIN_OPERAND_NOT_COLUMN` 失败时，才在现有最多两次调用预算内把固定校验原因、scope/join 位置和模型上一条响应交给模型修正；第二次候选仍从头做同一套校验，未通过则拒绝，首次失败 SQL 不执行。回归测试覆盖修正成功与第二次仍失败，并确认未把失败 SQL 写进审计事件或聊天历史。真实模型峰值年专项三次复测最终 3/3 完整匹配（各 63 行）；仅代表这组题和本次配置，不证明任意问题都稳定。
- 探索拒答显示诊断号和失败阶段，终端及 `audit_event` 留脱敏原因、尝试序号和耗时，不记录候选 SQL、原始模型输出、结果行或连接串。旧拒答无法反推候选。首版只有澄清上下文，不继承已结束问题的业务条件。

---

## 2026-12-30 Product target and B-1

- The agreed goal is a complete configurable, multi-domain, permission-controlled semantic query product, not only a showcase prototype. Full scope and the B-H roadmap are in `docs/PRODUCT.md`.
- Bank and Chinook are validation domains, not the product boundary. The target chain is data-source onboarding -> physical catalog -> semantic modeling/publication -> query -> deterministic compiler/controlled Agent -> independent validation -> read-only execution -> answer/session/audit/evaluation/deployment.
- B-1 has started: `build_registered_app` no longer creates a fixed `build/control.sqlite` internally. The caller must inject `SqliteControlRepository`; the CLI, datasource routes and scan routes reuse the same instance. This slice does not merge catalog, app, session and business databases.

## 一、这个项目是什么（以及不是什么）

**wenshu = 一个独立运行的银行语义问数系统：自己建立和治理最小语义层，两条路由（确定性编译器 / ReAct agent）共享它。**

```text
问题 ──► L2 门禁（确定性分流） ──┬─► 路由 A：Intent → 编译器 → SQL → 校验 ──┐
                                 ├─► 路由 B：ReAct agent（工具：查语义层/调编译器/澄清/执行） ──┤
                                 └─► 澄清 / 拒答                                        ▼
                                                                        只读执行 → 出数
本地语义配置 → 版本化语义仓库 → 两条路由共享的 SemanticCatalog
```

**已实现路由 A、受控路由 B、澄清会话、聊天页和语义治理闭环。** 路由 B 当前已有离线回放演示。双路由遵循 ADR-0017，自研语义治理和独立运行遵循 ADR-0019，原 ADR-0018 为历史草案。

### ✅ 是

- 一个**学习与工程实践**项目，目标是形成“语义治理 + 问数编译器 + 聊天会话 + Agent + Tools/MCP + 评测”的独立闭环
- 用来回答确定性编译、语义治理和 Agent 路由的有数据支撑的问题
- 以确定性编译器为当前主路径，以受控 ReAct 为第二路径，两条路径共享同一个版本化语义层

### 当前范围之外

- 不是完整商业产品：只做验证闭环所需的聊天、会话、语义配置、版本发布和审计页面
- 不做通用本体治理平台、通用 RBAC 后台和多数据源连接器
- `auto-ontology` 用于架构、UI 和实现参考。wenshu 使用自己的语义配置和业务数据独立运行。

---

## 二、当前进度

| 里程碑 | 内容 | 状态 |
|---|---|---|
| **M0** | 骨架 + LLM 边界（fake/replay/real）+ 校验层 6 条规则 + 澄清槽位 + fixture + 评测集 | ✅ 完成 |
| **M1** | 语义层（指标/维度/码值/关系）+ **编译器最小闭环** + `Scope` 权限注入 | ✅ 完成 |
| **M1.5** | 黄金集门禁：`scripts/golden.py`（归一化/比对）+ `scripts/check_golden.py`（CLI）+ `eval/golden/cases.yaml` + pytest 接线 | ✅ 完成 |
| **M2** | 形状扩展：**2.1 双时点 `delta` ✅** / **2.2 每月 Top N ✅** / **2.3 双表 JOIN ✅** / **2.4 报表 UNION ALL ✅** / **2.5 整体占比 ✅** / **2.6 机构精确匹配 ✅** | ✅ 完成（6/6） |
| **M3** | `question → Intent`（单次注入调用）+ 澄清接线 + 只读执行 | ✅ 4/4：离线闭环完成；未验真实模型 |
| **M4** | 可答性门禁 + 黄金集扩到 30 条 + 评测报告 + 失败归因 | ✅ 4/4：离线评测完成；未验真实模型 |
| **M5.1** | 真实模型基线评测（DeepSeek `deepseek-flash`，关闭思考） | ✅ 基线已运行（run `20261127T064047Z-e239b55`）；结果见第九节 |
| **M5.3** | 抽取提示词重构（`intent-extraction-v7`）+ 片段/月份评测口径修正 + 真实模型复测 | ✅ 两次全对：抽取 20/20、执行 9/9（run `20261128T054726Z-4d3ea6e`、`20261128T054855Z-4d3ea6e`）；见第九节 |
| **M5.4** | 盲测集 v1（38 题，未参与提示词迭代）+ 运行器 `--extraction-cases` | ✅ 全对 89.5%（34/38）、零不稳定；4 题失败 2 个是契约口径、1 个真缺口、1 个预期歧义（见第九节） |
| **M5.5** | 收口 L1 和路由 A | ✅ 四项已实现并回归：年份继承、指标别名、分类后缀剥离、单时点全局 Top N（ADR-0021/0022/0023/0024）；提示词未改 |
| **M6** | 自研最小语义核心：物理目录、指标/维度/关系/码值、校验、版本和发布 | ✅ 五批全部完成：不可变 revision（ADR-0025）、YAML 工件双向（0026）、物理目录与只读采集（0027）、草稿/发布门禁/回滚（0028）、审计与运行时加载（0029） |
| **M7a** | 聊天入口、会话管理、上下文记忆、审计和最小 HTTP 接口 | ✅ 完成 |
| **M7b** | 语义配置页面、版本发布页面、编译器回归和自由 SQL 对照 | ✅ 配置页已验收，离线与真实模型同题对照均已运行 |
| **M8** | L2 确定性路由、Tools、ReAct agent 和工具回放 | ✅ L2、工具、ReAct 与轨迹离线回放已验收 |
| **M9** | MCP Server 和独立运行的完整闭环演示 | ✅ 受控 MCP 和完整离线演示均已验收 |
| **Chinook** | 第二业务域：阶段 1 领域/提示词解耦、阶段 2 PostgreSQL 物理采集、阶段 3 方言与时间策略、阶段 4 最小语义与黄金集、阶段 5 PostgreSQL 只读执行器、阶段 6 `--domain chinook` 启动与浏览器闭环、阶段 7 真实模型盲测与文档、时间契约 v2/v3、v4/v5 盲测、事件时间三类新形状 | ✅ 1–7、事件时间与前三批语义扩展已落地；v7 已跑首轮真实模型盲测（run `20261215T090154Z-e9cb38e`）；Docker/MCP 未接入 |

**现在能做什么**

- 给定结构化 `Intent`，产出经过 8 条业务规则独立校验的 SQL，编译阶段 **0 次模型调用**。M7b 批次 2 检查点为黄金集 31/31、全量测试 1938 项通过。
- 支持的形状：月末/日/区间单时点、维度分组、业务过滤、行级权限（含 fail-closed）、双时点 `delta`、每月 Top N、单时点全局 Top N、受限双表 INNER/LEFT JOIN、固定粒度单月报表与多月 UNION ALL、单表月末单维度的整体占比。双表只做事实表指标 + 唯一维表维度/过滤，不与 delta/Top N 混用。
- 单轮 `question → Intent`：一次注入模型调用 + 严格结构验证；20 条手写 cassette 严格离线回放。`demo_extract` 默认严格离线，不是任意自然语言出数能力或真实模型质量证明。
- 年份继承：同句唯一的无年份“N月末/N月底”片段在唯一 4 位年份下由确定性层补全，delta 顺序按“到/至/从/比/和”与原文位置判定；歧义保持澄清。提示词未改（`understanding/inheritance.py`，ADR-0021）。
- 指标别名：“贷款”“不良率”在语义层精确登记，模型映射成登记名或原样输出都解析到同一指标；不模糊匹配，未登记指标仍拒答、多指标仍澄清（ADR-0022）。
- 未登记维度：唯一的“按 X 分类”片段剥离后缀并把 X 交还 `dimensions`，由下游报 `UNKNOWN_DIMENSION`；“按 X 口径”保持澄清（`understanding/dimension_suffix.py`，ADR-0023）。
- 单时点全局 Top N：`top_n` 有值且不填 `top_n_grain` 即全局形状，在同一层按指标降序、主体编号打破并列后 `LIMIT N`，不用窗口函数也不套子查询；只接受一个明确的月末或日时点，区间/逐月/多时点拒绝。权限与业务过滤在排名前生效，不足 N 个不拿无权行补齐（`compiler/topn.py`，ADR-0024）。提示词与 cassette 未改。
- 澄清：缺指标/时间时确定性追问一个；多指标/unresolved 完整重述；`slots_complete` 不等于可答/可编译/有权限，准备层不导入编译/校验/执行层，不写回默认值。
- 跨请求会话：显式注入的 `ClarificationService` + SQLite 文件恢复；只补缺失槽位，默认最多两次追问，CAS 只允许一个并发提交；目录版本/摘要变化要求重启，owner 不匹配不可读写；技术失败不写回。
- 执行：`engine/query.py::QueryService` 在槽位补齐后，用调用方当次传入的 `Scope` 编译并独立校验，只有 L4 无问题才交给 SQLite 只读执行（默认最多 100 行、查询预算 2 秒）。
- 拒绝：未登记指标 → `UNANSWERABLE`；指标/表/列无权限 → `OUT_OF_SCOPE`；两类拒绝都不进入 L4/L5，不携带 SQL、物理表列名或内部错误。
- 评测：`scripts/evaluate` 一次跑完抽取 20 条、澄清 20 条、黄金 31 条和 AQ-001 端到端 1 条，共 72 条固定回放，失败按阶段归因；报告明确 `replay`、无真实模型、无外部数据库。
- 真实模型：DeepSeek `deepseek-flash`（关闭思考）在 30 条规范问法上，`intent-extraction-v7` 两次全量运行均为抽取 60/60、执行 27/27、零不稳定（run `20261128T054726Z-4d3ea6e`、`20261128T054855Z-4d3ea6e`）；未参与提示词迭代的盲测集 v1（38 题）全对 89.5%、尝试 89.5%、零不稳定（run `20261128T061407Z-e3e8468`）。v2 基线与归因见第九节。
- 评测口径：unresolved 片段允许至多 4 字的边界词差异；“YYYY年M月”在明确报表请求时为 month，否则 unresolved。
- 当前路由 A 和离线测试使用本地演示语义与 SQLite，可独立运行。
- 已完成目录与语义库、应用与审计库、业务数据库和可选向量存储的持久化设计。批次 1 已建立 `catalog.sqlite`（本地 `build/`，不提交）：`SqliteSemanticRepository.publish/load` 按不可变 revision 整份写入与读回 `SemanticCatalog`，与 `bank_mini.semantic_catalog()` 逐字段含顺序等价（ADR-0025）。批次 2 已接通单文件 YAML 工件：`catalog_document.py` 做目录↔文档的纯函数转换（严格键集、顺序用列表、不写哈希），`scripts/catalog_yaml.py` 做 import/export，PyYAML 不进入 `app/`（ADR-0026）。批次 3 已建立物理目录（`data_source` / `physical_table` / `physical_column` / `physical_key` / `relation_evidence`，**不绑 revision**）：`load_catalog` 产出的校验目录与 `validation_catalog()` 逐表逐列等价（6 表 / 34 列），`scan_sqlite` 能从真实库只读采集表/列/主键，`scan_uniqueness` 只做聚合观测。键与关系证据已可存取，并由批次 4 的发布门禁消费（ADR-0027）。批次 4 已建立治理状态机：`semantic_draft` / `semantic_validation_run` / `semantic_publication` / `semantic_rollback` / `semantic_state`，`validate_catalog` 是纯函数且一次报全部问题（指标来源、别名歧义、非法关系、高风险基数）；校验失败不写 revision、不改当前版本，回滚只切指针不删数据，已用真实执行结果验证复现（ADR-0028）。YAML 导入已接上同一套门禁。批次 5 已建立 `app.sqlite` 的 `query_run` / `audit_event`，并新增 `semantic/loading.py`：`demo_query` 现在从治理层一次取齐 revision/语义/物理目录，不再硬编码版本、也不再手写第三份物理目录。审计**只存摘要与计数**，不存权限原文、SQL 原文和结果数据（有字节级测试盯着），且被拒绝与校验失败的运行也留痕（ADR-0029）。`bank_mini` 保持纯 fixture，23 个测试文件零改动；`evaluate_real` 仍走 fixture，接线留待人工复测。

- M9 第一批通过 `scripts.serve_mcp` 以本地 stdio 暴露 `lookup_semantics`、`check_intent` 与 `execute_intent`，复用 `QueryTools`。启动时绑定调用方和当前已发布的语义版本。`uv run python -m scripts.demo_mcp` 使用独立客户端，B001 查到贷款余额 12,660,000 元，无可见表的调用方收到 `OUT_OF_SCOPE`。回归测试确认拒绝发生在执行器调用前。Ruff 两项通过，pytest 2006 项通过，黄金 SQL 31/31，离线评测 72/72。

- M9 第二批通过 `uv run python -m scripts.demo_full` 从临时目录初始化物理目录、合成业务数据和 `bank-mini-v1`。同一聊天线程在 v1 分别走编译器和 Agent，读取三步工具轨迹与运行审计。通过治理 HTTP 接口校验并发布 `bank-mini-v2` 后，聊天和独立 MCP 客户端都按新口径返回 40,420,000 元。演示使用严格回放和项目自身工件。Ruff 两项通过，pytest 2007 项通过，黄金 SQL 31/31，离线评测 72/72。

- 2026-12-08 Agent 语义保持边界：`ReActAgent.run` 绑定本次初始 Intent，`execute_intent` 对指标、时间、维度、过滤、比较、排名、来源和占比逐字段比较，忽略诊断性 `raw`。任一业务变化返回 `INTENT_RESTATEMENT_REQUIRED`，该次 `execute_intent` 在 L3 前终止，并通过原会话请求完整重述；`check_intent` 仍可探索，MCP 的直接结构化 Intent 调用不变。旧“上级机构 → 机构”排名回放现在演示漂移拦截而非直接出数；在唯一 Agent 入口仍为 `JOIN_SHAPE_UNSUPPORTED` 且编译输入不变时，路由 B 暂不能直接出数。覆盖逐字段改写、原反例、直接 Agent 调用、权限优先、HTTP 历史和完整演示（ADR-0035）。当日门禁：pytest 2038 项通过，黄金 SQL 31/31，离线评测 72/72，Ruff 与格式检查通过。

- `uv run --env-file .env python -m scripts.serve --llm-mode real` 通过模型工厂给 L1、补答和 Agent 注入真实客户端。默认回放包含初始版本下的总行机构排名题。请求与会话历史显示实际路由、版本和经过筛选的工具步骤。仅聊天页的总行演示角色增加机构维表可见性，分行继续按原权限查询。HTTP 测试用替身覆盖未录问题和其他指标补答，并以固定回放验证路由 B 和历史归属。Ruff 与页面 JavaScript 语法检查通过，pytest 2009 项通过，黄金 SQL 31/31，离线评测 72/72。真实端点和浏览器交互留待人工验收。

- 2026-12-04 Docker 与应用壳：新增 `Dockerfile`、`.dockerignore` 和 compose 默认 `app` 服务，`docker compose up --build` 首次启动自动建业务库、物理目录并发布 `bank-mini-v1`，不需要手工初始化。`scripts/docker_entry.py` 决定模型模式：`.env` 三要素齐全走 real，否则 replay；`WENSHU_SERVE_MODE` 可显式覆盖，写错启动即失败。应用数据落在命名卷 `wenshu_build`，重启保留。基础镜像用 `ghcr.io/astral-sh/uv:python3.12-bookworm-slim`，绕开本机 `docker.io` 的拉取限制。本机实测：镜像构建成功，容器内 `/api/demo` 与 `/api/ask` 均 200，回放提问返回 20,210,000 元。
- 2026-12-04 可执行业务库：`bank_sqlite_minimal.sql` 从 2 表扩到完整演示域 6 表（补 `dim_org`、202605/202606 报表、混口径陷阱表），上级机构 JOIN 和多月报表现在能真正执行。新增 `test_demo_business.py` 用手算真值盯住语义层、物理目录与执行数据的一致性；物理目录扫描测试改为逐表逐列比对。当日门禁：pytest 2020 项通过，黄金 SQL 31/31，离线评测 72/72。

- 2026-12-09 Chinook 阶段 2（PostgreSQL 物理采集与标识符安全）：新增 `semantic/postgres_physical.py`，在只读事务（`transaction_read_only=on`）、statement/lock timeout 和 schema/table 允许清单下采集表、列、类型、可空性、主键/唯一键列顺序，并用 `COUNT` / `COUNT(DISTINCT)` 聚合观测外键右端唯一性；`physical.py` 保留原始标识符与 schema，quoted mixed-case 不再折叠，关系证据主键含左右 schema，物理目录结构 v1→v2 自动迁移，`save_scan` 把表/键/证据放进同一事务。`scripts/scan_chinook.py` 已用本机只读 DSN 扫描 `chinook_auto_increment`（PostgreSQL 15.3，schema=`public`）并写入 `build/chinook/catalog.sqlite`（本地，不提交）：11 张基表、11 个主键（`playlist_track` 为复合键），`invoice` 412 行、`customer` 59 行、`employee` 8 行；`invoice.customer_id → customer.customer_id` 与 `customer.support_rep_id → employee.employee_id` 右端唯一观测均为 true；结构指纹 `3c9bdfa6a3bf…`。**扫描结果已人工核对：实际标识符全小写、`customer.country` 可空，与设计一致。**

- 2026-12-09 Chinook 阶段 3（显式方言与业务时间策略）：`ValidationPolicy` 增加 `time_semantics`（`snapshot_date` / `event_timestamp`），新代码统一读 `time_column`，银行默认 `snapshot_date + etl_dt` 不变；`DomainSpec` 显式携带方言与策略，`CHINOOK_DOMAIN` 为 `postgresql + event_timestamp + invoice_date`。Chinook 的 `range` 编译为 PostgreSQL 半开区间 `>= start AND < end + 1 day`，结束日 00:00/12:00/23:59:59 计入、次日 00:00 排除；`month_end`、`day`、`month`、`quarter`、`year`、delta、Top N、占比和报表在编译期报 `TIME_UNSUPPORTED`，执行器零调用。`QueryService`/`QueryTools` 显式接收 dialect/policy；`sqlglot_dialect` 只把 `postgresql` 映射成 sqlglot 的 `postgres`，银行 `sqlite`/`oracle` 渲染路径不变。真实 PostgreSQL 已用 VALUES 时间点验收边界；真实模型未运行。阶段 4 未开始，Chinook 仍不能出数。

- 2026-12-09 Chinook 阶段 4（最小语义、黄金 SQL 与业务真值）：`fixtures/chinook/catalog.yaml` 定义销售额、订单数、平均订单金额，客户国家/城市/客户维度，`invoice→customer` 参与销售查询、`customer→employee` 仅证据；`scripts/bootstrap_chinook.py` 经同一治理门禁发布 `chinook-v1`（3 指标/3 维度/2 关系，内容哈希 `d20b3f7a27ccdb88…`），发布失败不切当前版本。`scripts.check_golden --domain chinook` 使用已发布目录、PostgreSQL 方言与 `CHINOOK_DOMAIN.policy`，独立报告写入本地 `eval/chinook/`（不提交）。**黄金 SQL/真值已人工评审并纳入测试：24/24 黄金（14 正例/10 负例）、11/11 评测覆盖；实际数据指纹仍为 `3c9bdfa6a3bf…`。** 另修复行策略关联表缺口（ADR-0036）。

- 2026-12-09 Chinook 阶段 5（PostgreSQL 只读执行器）：`execution.py` 新增 `ReadOnlyExecutor` 最小接口；`postgres_execution.py` 的 `PostgresExecutor` 在 `READ ONLY` 事务内设置 statement/lock timeout，用 `fetchmany(max_rows+1)` 保持截断语义，连接/游标始终释放；连接失败、超时、只读/权限拒绝和普通失败映射为稳定错误码，DSN 不进 repr 与错误消息（ADR-0037）。`QueryService`/`QueryTools` 改为依赖接口而非 SQLite 具体类。`scripts.check_chinook` 用真实 DSN 执行黄金 SQL 与编译 SQL，比较两者结果及人工真值：**11/11 通过（`chinook-v1`）**；执行器真实库集成 **5/5**、扫描/时间/执行器三项真实库测试 **10/10**。缺 DSN 明确报告“未运行”。

- 2026-12-09 Chinook 阶段 6（`--domain chinook` 启动与浏览器闭环）：`scripts.serve` 增加 `--domain bank-mini|chinook`，默认银行路径与行为不变；Chinook 使用 `build/chinook/{catalog,app,session}.sqlite`，启动前探测只读 PostgreSQL，缺 DSN、未发布语义、数据库不可用或回放 cassette 缺失时直接失败，不回退银行（ADR-0038）。新增独立 principal：Chinook 管理员（可治理）、美国客户经理（`customer.country='USA'` 行策略）、无可见表；复用同一 `create_app`、治理端点和聊天页。新增 5 条手写 Chinook 回放 cassette（全量/分组/单日/澄清/补答）。**真实 PostgreSQL HTTP 6/6、浏览器 9/9 通过**：管理员 2328.60、美国客户经理 523.06（SQL 含策略 JOIN）、无权限拒答、24 行分组、单日 1.99、澄清补答 2328.60、刷新后摘要历史、治理页 `chinook-v1`。浏览器截图只在本地 `build/`（不提交）。

- 2026-12-10 Chinook 阶段 7（真实模型盲测与文档交付）：`scripts.evaluate_real` 增加 `--domain chinook`，复用抽取/执行 judge 与报告；judge 支持 `Decimal`、数字字符串、单行单列 NULL，并把方言/时间策略传入编译与 L4。新增 `eval/chinook/blind/cases.yaml`：15 条抽取 + 14 条执行，覆盖时间边界、码值、行策略、无权限、未知指标/维度、Top N、`month_end` 和缺时间澄清；执行真值由独立 PostgreSQL 聚合查询算出。**真实基线 run `20261210T024032Z-87f1000`（`deepseek-flash`，3 次重复，87 次调用，70,124 tokens）：抽取全对率 66.67%、多数通过率 73.33%、尝试准确率 71.11%；执行 85.71%。** 失败集中在“2022年上半年”未归一、“2023年12月末”被抽成月份区间、“2025年12月22日这一天”日期正确但整句留在 unresolved、`员工`/`曲目` 概念与 unresolved 同时出现；`CHB-012` 不稳定。执行层大多按契约澄清/拒答，但抽取契约未通过。**未修改盲测预期或提示词来变绿；本轮题集已用于归因，下一轮必须换新盲测集。** `eval/real/` 产物不提交。文档已同步 README、ARCHITECTURE（领域装配）与 EVALUATION（盲测口径与失败）。

- 2026-12-10 L1 已解析 unresolved 去重（ADR-0039）：新增 `understanding/reconciliation.py`，在月份继承/分类后缀后、抛 `EXTRACTION_UNRESOLVED` 前删除与 `metrics`/`dimensions`/`filters`/`time.raw` 完全相等的片段；含“月末/月底”的片段只有 `time.grain == month_end` 时才删，避免把月末静默改成整月 range。定向真实复测 `CHB-007`/`CHB-011`：抽取与执行各 **2/2 全对**（各 3 次，12 次调用，9,594 tokens）。全量 v1 未重跑，且 v1 已用于归因，不再作为盲测；全量准确率需 v2 复测。

- 2026-12-10 Chinook 时间契约 v2（ADR-0040）：prompt/reply 升为 `chinook-intent-extraction-v2`/`slot-reply-v2`；单日用 `range start=end`，上半年/下半年/全年明确归一，月末保留 `month_end` 不改整月；`calendar_periods` 只对 Chinook 开启。重新生成 Chinook cassette；新增独立 `eval/chinook/blind/cases_v2.yaml`（15 抽取 + 14 执行）。**真实模型 run `20261210T063336Z-a2bda9f`（`deepseek-flash`，3 次重复，87 次调用，93,704 tokens）：抽取 15/15、执行 14/14 均 100%。** v1 保留为失败归因/回归材料；v2 仍只有 29 题，不能外推生产准确率。

- 2026-12-10 Chinook 时间契约 v3（ADR-0041）：prompt/reply 升为 `chinook-intent-extraction-v3`/`slot-reply-v3`；自然月/季度、单日、半年、全年归一，月末保留 `month_end`；事件时间 delta 支持两个单日半开时点与可加 SUM 指标，非可加 delta 明确拒答；缺指标固定 `metrics=[]`/`unresolved=[]`，并增加 delta/相对时间/通用疑问词保护。Chinook 黄金升至 26/26、真实库 12/12；v3 保留回归。

- 2026-12-10 Chinook 独立盲测 v4：新增 `eval/chinook/blind/cases_v4.yaml`（20 抽取 + 19 执行），v4 设为当前默认盲测，v1-v3 保留回归。**真实模型 run `20261210T075901Z-9b4da78`（`deepseek-flash`，3 次重复，117 次调用，145,531 tokens）：抽取 19/20（95%），执行 19/19（100%），无不稳定题。** 唯一失败是 `V4-015` 未知维度“唱片公司”被模型放进 unresolved；执行层仍正确澄清。未修改 v4 预期或 prompt，下一轮若增加未知维度保护需 v5 盲测集。

- 2026-12-10/11 产品化子项目 A 批次 0-2：页面迁到根目录 `frontend/` 并由 FastAPI 同源托管（无构建链，`/assets` 在目录存在时挂载）；新增 `app/engine/control/` 控制注册表（域 / 数据源连接 / 扫描任务 / 结构差异，本地 `build/control.sqlite`，不提交）与 `scripts.control` CLI（`init` / `list` / `show`）；新增数据源治理 API、SQLite/PostgreSQL 连接探测和 `/datasources` 页面。DSN 只存连接记录，不进 `repr`、`public_view()`、响应或错误；删除受域引用保护；控制库不存在时 `serve.py` 行为不变。

- 2026-12-11 产品化子项目 A 批次 3（扫描任务、结构差异与人工确认后的应用）：`app/engine/datasource/scan.py` 编排扫描（复用 `scan_sqlite` / `scan_postgres`、schema/table 允许清单），把结构快照与稳定指纹写入 `scan_job`，与当前物理目录的差异写入 `scan_diff`（十类：表/列/键/关系证据的增删改）；扫描不写物理目录。`apply` 把快照还原为 `PhysicalTable` / `PhysicalKey` / `RelationEvidence`，先 `register_source` 再 `save_scan`（同一事务），重复应用被拒。`app/api/scans.py` 提供触发/列表/详情/应用四个治理端点，`/scans` 页面带二次确认。`scripts/scan_chinook.py` 的 `_structure_payload`/`_fingerprint` 移入 `app/engine/datasource/structure.py`，扫描任务与脚本共用同一指纹口径（含每表行数、外键与跳过的复合键）。当日门禁：全量 pytest 2209 passed、18 skipped（新增 2 条 `-m db` 用例无 DSN 时跳过），Ruff 与格式通过；真实库集成 `-m db` 2/2（指纹与脚本一致、应用后重扫差异为空）、`check_chinook` 12/12。

- 2026-12-11 产品化子项目 A 批次 4（语义结构化编辑页与漂移提示）：新增 `frontend/semantics.html`（`/semantics`），从 `/api/catalog` 取当前文档，按 `meta`/`metrics`/`dimensions`（levels、码值）/`relations`/`reports` 分区渲染为可增删的表单；提交仍走 `POST /api/drafts` 整份文档，**后端契约零新增**。表单内把码值呈现为落在维度上的 `code_map_entries`，提交前归一回 `to_document` 的形状（顶层 `code_map`、组顺序保持）。校验问题按 `issue.path`（`metric[贷款余额]`、`relation[0]`）定位到对应资产卡片并高亮、自动展开，`FORMULA_*` 直接聚焦公式输入框；保留"整份 JSON"高级模式双向切换。页面展示当前 revision、`content_hash` 前缀，并从 `/api/scans` 取最新任务给出"物理目录有未应用差异/已应用"提示。发现并修复一个**既有 repository bug**：`SqliteSemanticRepository._read` 按 `dimension_code` 字母序重建 `code_map`，而 `catalog_content_hash` 把组顺序当契约——发布组顺序非字母序的目录（如从页面把维度重排后发布）会触发 `CONTENT_MISMATCH` 且当前版本被切到坏 revision。改为按 `rowid`（发布时的插入序）恢复组顺序，`bank-mini-v1/v2` 与重排测试均能正确读回。新增回归：`test_semantic_repository.py` 的组顺序往返、`test_api_governance.py` 的整份文档往返/未知键；`test_serve.py` 补 `/semantics` 页面断言。浏览器人工验收通过：改公式→校验→发布 `bank-mini-v3`（贷款余额 20,210,000→40,420,000→80,840,000 逐版翻倍）→聊天页按新口径出数→回滚 v2 恢复 40,420,000；错误公式定位到 `metric[loan_balance]` 公式框；JSON 模式往返无损。当日门禁：全量 pytest 2212 passed、18 skipped，Ruff 与格式通过，黄金 31/31，离线评测 72/72。

- 2026-12-11 产品化子项目 A 批次 5（域装配读注册表）：`scripts/serve.py` 新增 `--control-db`（默认 `build/control.sqlite`）与 `--domain` 接受任意 `domain_id`。控制库存在且登记了该域时，`build_registered_app` 按注册表记录装配：库路径、`source_id`、`domain_code` 指向的 `DomainSpec`（dialect / policy / prompt profile）、`principal_set` 指向的 principal 工厂（`PRINCIPAL_SETS`：`demo-bank` / `chinook`）、cassette 列表都来自记录，执行器按数据源 kind 选 `SQLiteExecutor` / `PostgresExecutor`；`source_id` 与 `DomainSpec` 不一致、未知 `principal_set`、kind 非法、目录/应用/会话库同文件都在装配前拒绝。**显式给了任何 `--*-db` 路径参数时走旧的硬编码装配**（现有命令 `--domain bank-mini --catalog-db ...` 行为不变，向后兼容优先于注册表）。注册表路径失败即启动失败、不回退银行、不自动 bootstrap：缺域（未登记且非内置）、停用、未发布语义、数据库不可用、cassette 缺失都 `parser.error`。银行演示域 `seed_business` 仅对 `domain_code = bank-mini` 生效。新增 `tests/engine/test_serve_registry.py`（12 项）：命中/未命中两路径、四条启动失败、principal 集合选择、显式路径绕过注册表、只读查找不建空库。`test_chinook_domain.py` 的缺 DSN 测试改为指向不存在的控制库以隔离本机 `build/control.sqlite`。真实库验收：经注册表起 `--domain chinook` 后管理员 2328.60、美国客户经理 523.06、无权限拒答，与旧路径一致；`-m db` 13 项、`check_chinook` 12/12。当日门禁：全量 pytest 2224 passed、18 skipped，Ruff 与格式通过，银行黄金 31/31、Chinook 黄金 26/26、离线评测 72/72。

- 2026-12-11 产品化子项目 A 批次 6（文档、全量门禁与浏览器验收，子项目 A 收口）：新增 ADR-0042（控制注册表与数据源接入，含 DSN 本地明文边界与翻案条件）与 ADR-0043（前端目录分离与同源托管）；`ARCHITECTURE.md` 补"控制平面与数据源接入"一节（控制注册表四表、域装配、数据源接入闭环、前端约定）；`README.md` 补控制库初始化 CLI 与五个页面入口。浏览器全量走查（聊天/语义/治理/数据源/扫描五页）发现并修复一个**页面级缺陷**：`/datasources` 的内联脚本里混入了一个字面量 `
`（反斜杠+n），导致整页 `SyntaxError` 静默失败——而 HTTP 回归只断言页面能返回 HTML，全绿掩盖了它；`/scans` 也有一处依赖 id 全局变量的脆弱写法，一并改为 `$('principal')`。新增 `test_frontend_inline_scripts_are_syntactically_valid`：用 `node --check` 对所有页面内联 `<script>` 做语法门禁（无 node 时 skip），防复发。走查中五页均正常：聊天页出数 20,210,000、语义页分区表单、治理页整份文档、数据源页 6 条渲染、扫描页触发一次扫描看到差异。当日门禁：全量 pytest 2225 passed、18 skipped，Ruff 与格式通过，银行黄金 31/31、Chinook 黄金 26/26、离线评测 72/72。

- 2026-12-14 修复两处前端缺陷（用户实测发现）：① 经控制注册表装配的域（`build_registered_app`）其 `/api/demo` 漏了 `questions` 数组，聊天页对它直接 `forEach`，导致 Chinook 走注册表路径启动后整页报 `Cannot read properties of undefined (reading 'forEach')`；现在按 `domain_code` 给出演示题（chinook / bank-mini 各自一套，未知域给空数组），并补回归断言 `questions` 必为数组。② `/scans` 的"← 数据源"与 `/datasources` 的"扫描任务/返回问数"链接写死不带 `principal`，从 Chinook 域返回时数据源页回落成 `head-office` 而该身份不存在，报"未识别的调用方"；两页现在都按当前身份改写链接（输入框变化即时同步），已用 DOM 桩模拟验证链接带 `?principal=chinook-manager`。门禁：pytest 2226 passed、18 skipped，Ruff 与格式通过。

- 2026-12-15 Chinook 事件时间新增三类形状（ADR-0044）：区间全局 Top N、按月/季/年分组、两个区间的 delta（`Intent.base_time_range`，加载键 `base_time`）。跨表维度与 delta / 全局 Top N 的组合由策略开关 `allow_join_with_delta_and_top_n` 放开（仅 Chinook）；L4 新增 R-TIME-002，R-COMP-001 扩展到事件时间 delta。prompt 升为 `chinook-intent-extraction-v4`，Chinook cassette 按新消息重算键。Chinook 黄金 38/38、真实 PostgreSQL 18/18；**新黄金 SQL（G-127～G-138）、真值（CH-013～CH-018）与 G-115 的预期错误码变更已经人工评审通过（2026-12-15）**。当日门禁：全量 pytest 2281 passed、18 skipped（另 `-m db` 18 项真实 PostgreSQL 通过），Ruff 与格式通过，银行黄金 31/31、Chinook 黄金 38/38、离线评测 72/72、真实 Chinook 18/18。随后 v5 盲测首轮运行（run `20261215T035343Z-5b9cba5`，`deepseek-flash`，147 次调用、257,236 tokens）：抽取 26/26、执行 23/23、零不稳定；v5 现为默认盲测集。题集与提示词由同一代理编写且同形状迭代，不能外推准确率。

- 2026-12-15 第二批安全链多跳（ADR-0045）：`ValidationPolicy` 新增 `allow_multi_hop_joins`（默认 `False`，Chinook 打开并把 `max_tables_plain` 提到 4）；`compiler/sources.py` 在关系图上求**以主表为根的唯一生成树**（路径缺失 `JOIN_PATH_MISSING`、路径歧义 `JOIN_PATH_AMBIGUOUS`、逐跳基数不安全 `JOIN_CARDINALITY_UNSAFE`，不做路径打分）；L4 新增 R-JOIN-002（C-14）只抓结构越界（CROSS JOIN / USING / JOIN 子查询 / 同表两次），**基数安全仍由 L3 与发布门禁负责**；L2 把关联类失败一律映射为 `UNANSWERABLE`。语义层新增 `fixtures/chinook/catalog_v2.yaml`（只加「销售代表」维度），提示词文本未改，cassette 新增 `demo_v2.json`。Chinook 黄金 47/47（G-118 由负例转正例）、真实 PostgreSQL 23/23；银行黄金 31/31、离线评测 72/72 不变。v6 盲测已运行（run `20261215T071124Z-a858021`，69 次调用、119,303 tokens）：抽取 14/15、执行 7/8、零不稳定；`V6-012` 是维度同义词（客服代表/销售代表，SQL 逐字相同）被严格字符串比较判错的预期歧义，`V6-014` 是写题时把 `chinook-us` 的权限假设写错（它看不到 employee，引擎 fail-closed 正确）。两处都没有改提示词、契约或预期。**新黄金 SQL 已人工评审通过（2026-12-15，用户确认）；同批真值 CH-019~CH-023 仍待确认。**

**现在还不能做什么**

- 真实用户问法的准确率和 Agent 路由效果待验证。
- 真实模型基线只覆盖 30 条规范问法、单模型单版本；不能当作真实用户准确率或生产可用。
- `retrieval/` 目前是占位。L2 编译失败分流在 `engine/coverage/`，澄清会话在 `engine/clarify/session/`。
- `demo_ask` 仍是固定问题 → 固定 Intent 临时桩；没有偷偷换为模型入口。
- M7a 聊天存储（批次 1，ADR-0030）：`app/engine/chat.py` 提供聊天线程与消息，与澄清会话**分两层**（一个线程多次提问，每次提问一个现有澄清会话），澄清状态机与 CAS 一行未改。消息只存问题原文、澄清问句和结果摘要，**不存结果数据行**；跨 owner 访问与“不存在”同码同文案。
- M7a HTTP 边界（批次 2，ADR-0031）：`app/api/` 提供 `POST /api/ask`、线程新建/列表/消息历史和 `GET /api/principals`；默认本地模式下由 `LocalIdentityProvider` 读取 `X-Principal` 并经 `PrincipalRegistry` 映射成当次 `Scope`（C-13/C-14 起所有 API 边界统一经 `IdentityProvider`），**请求体里没有 Scope 字段**，客户端伪造权限无效。业务拒答走 200，编译/校验失败走 422 且不回传 SQL 原文。聊天页与启动脚本见批次 3；默认 local 模式没有认证（不是公网身份边界）。`/api/ask` 另有默认 `false` 的 `debug` 字段：只有显式请求且成功出数时，响应才带当次 SQL 与流水线步骤（ADR-0034），不写历史与审计。
- M7a 聊天页与演示服务（批次 3，ADR-0032）：`frontend/index.html` 是单文件 HTML + 原生 `fetch`，无前端构建链；`uv run python -m scripts.serve` 启动后默认只监听 127.0.0.1、走回放演示（无需密钥）。**原回放版本通过浏览器人工验收**：提问出数、澄清、跨请求补答出数、刷新后恢复历史、调用方隔离、未录问题报错。页面无自动化浏览器测试，改页面后需重新人工走一遍。聊天页默认选总行身份（`?principal=` 可覆盖）；单格聚合结果为 NULL 时提示“当前可见范围内无数据”，不再直接显示 NULL。行级权限仍按原设计静默过滤，未改权限语义。每次提问和补答带 `debug: true`，成功回答在表格下方显示当次 SQL，L1-L5/Agent 工具步骤放进默认收起的 `<details>`；SQL 与步骤不写聊天历史与审计（ADR-0034）。
- M7b 治理端点与版本差异（批次 1，ADR-0033）：`app/api/governance.py` 提供目录/版本列表/差异/草稿 CRUD/校验/发布/回滚 九个端点，治理逻辑全部复用 M6。**治理权限与查询权限分开**（`Principal.can_govern`，演示域只有总行），且权限在 middleware 里先拦。`diff.py` 逐命名空间比文档并单独报顺序变化，与 `content_hash` 口径一致。发布/回滚后换整个 `QueryService` 实例，聊天侧立刻用新口径，旧会话得 `restart_required`。

- M7b 配置页闭环（批次 2）：运行 `uv run python -m scripts.serve`，在聊天页选「总行」后点「语义治理」。可编辑整份 JSON 草稿、定位校验问题、发布、比较版本和回滚。查询服务与对应版本一起切换，重启保留当前版本和草稿。用户已确认浏览器验收通过。贷款余额从 20,210,000 元变为 40,420,000 元，回滚后恢复为 20,210,000 元。
- 数据源接入与结构化编辑页已交付（子项目 A 批次 2–4）：`/datasources` 页注册/删除/测试数据源、`/scans` 页触发/查看/应用扫描（扫描不写物理目录，人工确认后应用）、`/semantics` 结构化表单编辑指标/维度/码值/关系/报表并提交草稿校验发布。银行演示域物理目录仍可由 `scripts/build_physical_catalog.py` 按演示常量装载。
- Chinook 已能通过 `--domain chinook` 启动（回放/真实模型模式），黄金 SQL 61/61、真实库检查 33/33 通过；v5 真实模型首轮盲测抽取 26/26、执行 23/23，v6 抽取 14/15、执行 7/8，但题集都只有几十条、只测一个模型版本且由同一代理编写，不能称为生产可用；**第三批黄金 SQL/真值待人工评审，第二批真值仍待确认**；Chinook Docker 初始化和 MCP 入口未接入。

**下一步**

主线：**产品化子项目 A 批次 0-6 已完成**；之后推进的是 `docs/PRODUCT.md` 的 B（控制平面统一）与 C（工作区与身份权限）阶段：B-1～B-5 主要切片已落地（B-3 统一迁移、B-5 失败恢复、B-4 审计摘要与迁移状态端点已完成），C-1～C-14 已完成（成员、角色、资源授权、C-13 身份适配层、C-14 JWT 认证与成员权限绑定，另加 member-state owner-only 收紧与 jwt-member 前端令牌入口）。设计见 `docs/superpowers/specs/2026-12-10-datasource-onboarding-design.md`（仅子项目 A 的历史设计）。更早排队的“子项目 C 会话与上下文记忆 / 子项目 D 回答层 AnswerComposer”对应 `PRODUCT.md` 的 E 阶段，尚未开始。

1. Chinook 阶段 7、L1 去重、时间契约 v3/v4 与 v5/v6 盲测已完成：v5（26 抽取 + 23 执行）首轮抽取 26/26、执行 23/23；v6（15 抽取 + 8 执行，run `20261215T071124Z-a858021`）抽取 14/15、执行 7/8、零不稳定，两处失败均已归因且未据此改提示词/契约/预期。同批 `CH-019~CH-023` 与第三批 `CH-024~CH-033` 已通过本机只读 PostgreSQL 结果集复核（`scripts.check_chinook` 共 33/33），新黄金 SQL 未改；v7 已建，不能在 v6 上调参。Docker/MCP 接入是独立范围，未开始。
2. 产品化子项目 A 批次 0-6 全部完成：页面同源托管、控制注册表与 CLI、数据源端点与页面、扫描/差异/应用、`/semantics` 结构化编辑页、`--domain` 读注册表装配，以及 ADR-0042/0043 和架构/README 文档。批次 6 走查中发现并修复 `/datasources` 内联脚本的字面量 `
` 缺陷（整页 SyntaxError），新增 `node --check` 内联脚本语法门禁防复发。当日门禁：全量 pytest 2225 passed、18 skipped，银行黄金 31/31、Chinook 黄金 26/26、离线评测 72/72、真实 Chinook 12/12。
3. **第三批收尾**：v7 首轮已跑完；`G-148~G-161` 离线黄金结构/L4 14/14，`CH-024~CH-033` 已随全套真实 PostgreSQL 验收通过，包含在 33/33 中，未修改黄金 SQL 或真值。基准时间 `raw` 与登记指标别名判分已修正；未知维度的拦截层级仍待确认，不回改 v7 预期。本机验收库为 `build/chinook/batch3/catalog.sqlite`：原默认库已有不同内容的不可变 `chinook-v3`，未覆盖。干净环境可按下面命令扫描、依次发布 v1/v2/v3；若已有同名异内容版本，换本地目录，不覆写。
4. 产品化下一步按 **S-1 平台库统一与 2026-12-31 新定调的 N 阶段主线**（`PRODUCT.md` 第 6 节、`ROADMAP.md` S-1/N 区、ADR-0053～0057）推进：多租户 tenant 已明确不做，B 阶段关闭；**S-1 平台存储统一到 PostgreSQL 已全部完成**（S-1.1 平台 PG 底座/Alembic 基线、S-1.2 control schema、S-1.3 runtime schema、S-1.4 catalog schema 与旧 SQLite 一次性导入，平台自身 4 个库全部收进单一平台 PG，Alembic head 为 `20261231_0004`），接下来进入 N-1/N-2（平台 PG catalog schema 内 OntologyGraph 模型快照与 MetricDef 发布一致性门禁）→ N-3（pgvector + 云端 Embedding/Reranker 混合检索）→ N-4（React 前端与普通/管理员工作台、AnswerComposer 与追问上下文）→ N-5（引擎 B 模型 SQL AST 权限重写 + 独立 L4 + LangGraph 工具循环）。JWT/OIDC 跳转、G 限流备份等外围项按需靠后。
5. 报表仍按 ADR-0010 的固定粒度查询。L2 遇到已登记的报表粒度、时间或排名问题时，通过原会话请求重述，用户可按报表粒度提问或显式选择明细口径。
6. M5.5 四项的 `eval/blind/` 三个契约回归集已就绪，真实模型复测仍是人工步骤；全局 Top N 不需要新题集（抽取层早已产出正确 Intent）。
7. 在聊天页真实模式验收自由问法及替代指标补答。在初始回放版本以总行复现路由 B 的三次工具调用，确认候选维度改写只触发完整重述、不返回 SQL/数据行，刷新后仍能恢复轨迹。随后按第九节的评测边界验证真实模型的 Agent 路由和工具选择效果。
8. 页面改动后，本地用真实浏览器重走对应操作。CI 保留 HTTP 回归，浏览器验收在本地执行。
9. 当前 L2 按 `(stage, code)` 处理已登记的业务失败。`engine/tools.py` 提供语义查找、候选检查、只读执行和澄清提议。ReAct 使用 `ToolResult.observation` 构造工具反馈，`rows` 交给服务端组装答案。

保留 v7 评测产物。复用 BL 题定位问题或迭代时，保留原历史口径，并用新盲测集衡量泛化。

---

## 三、架构一页纸

```
L0 输入   语义层（知识：指标/维度/码值/表关系） + Scope（权限：表/列/行策略）
L1 理解   question ──LLM──> Intent                  ← 路由 A 的模型边界
L2 门禁   槽位和语义覆盖能否落地？→ 编译 / Agent / 澄清 / 拒答
L3 编译   Intent + 语义层 + Scope → AST → SQL        ← 0 次模型（M1 已实现）
L4 校验   SQL 文本 → Problem[]                      ← 0 次模型，且不看 L3 中间产物
L5 执行   SQL → rows                               ← M3.4
```

**三条不变式**：
1. 路由 A 的 L1、路由 B 的受控 Agent 是模型边界；L2、L3、L4 和 L5 的安全边界必须确定性执行。
2. SQL 只在 L3 一处生成 → 权限只在一处注入、校验只需一处复核。
3. L4 只接收 SQL **文本** → 否则编译器的 bug 会被自己的校验放过。

详细：`docs/ARCHITECTURE.md`；决策与翻案条件：`docs/DECISIONS.md`；路线图与历史：`docs/ROADMAP.md`。
开发流程与完成标准：`AGENTS.md`、`docs/DEVELOPMENT.md`；评测口径：`docs/EVALUATION.md`；完整术语：`docs/GLOSSARY.md`。

**单人项目**：默认直接在 `main` 上改，不开分支、不写 Spec，除非你要求；流程见 `AGENTS.md` 第 4 节。

---

## 四、术语速查（每个词一行）

| 词 | 一句话 |
|---|---|
| **语义层** | 「业务词 ↔ 物理列」的登记表。是**给代码查的数据**，不是给模型读的散文 |
| **Intent** | 模型唯一输出物：指标 / 时间 / 维度 / 过滤 / 对比。**不含任何 SQL 语法** |
| **编译器** | 查语义层 + 拼 AST 的确定性代码，0 次模型调用 |
| **AST** | SQL 解析成的语法树。在树上判断"有没有写操作""用了哪些表"，比字符串匹配可靠 |
| **AST 强校验** | 在语法树上做检查（不是正则）。能保证"形状对"，保证不了"口径对" |
| **Scope** | 本次提问的可见范围（表 / 列 / 行级策略）。**是编译器的第三个输入参数，不是权限系统** |
| **覆盖率门禁** | 编译之前判断"语义层能支撑多少"，决定 编译 / 澄清 / 拒答 |
| **黄金集** | 手写的标准 SQL。引擎产出必须与它结构等价。**不是引擎生成的**，否则只证明"没变" |
| **fail-closed** | 出错时默认拒绝。例如行策略没有取值 → 生成恒假条件，而不是跳过 |

完整术语表在 `docs/GLOSSARY.md`，新术语登记在那里；这里只留最常用的几个。

---

## 五、这个项目要回答的六个问题

| 问题 | 现在能答到哪一步 |
|---|---|
| 把 SQL 从模型手里拿走，准确率能提高多少？ | M4 离线部分 71/71 + 黄金 30/30；M5.1 基线（30 条规范问法、单模型单版本）抽取全对 30%、执行全对 20%；M5.3 同题集同模型、仅重构提示词后两次全对（100% / 100%）；**和真实模型自由写 SQL 的对照仍未做，题集参与了提示词迭代，存在过拟合可能** |
| 哪些业务规则可以代码化，哪些只能留 prompt？ | M2（8 条规则的边界就是答案） |
| 问数到底需要几次模型调用？ | M3（编译路径 0 次，理解路径 1 次） |
| "答不了"和"没权限"能不能分开告诉用户？ | M4.1（`UNANSWERABLE` 与 `OUT_OF_SCOPE`，离线已验证） |
| 什么时候交给模型（agent），什么时候交给编译器？ | M7b 小样本两组结果相同。M8 离线演示已验证分流和工具编排，真实 Agent 覆盖待评测 |
| 语义层如何建立、治理、版本化并驱动两条路由？ | M6/M7b 已验发布与回滚驱动路由 A，M8 已在回放中使用同一语义快照驱动路由 B |

回答不出来的部分，如实写"未验证"，不当结论。

---

## 六、怎么跑起来

```bash
uv sync --locked --group dev   # 建/更新 venv
uv run pre-commit install      # 每台电脑装一次；首次会联网下载钩子环境
uv run pytest                  # 不需要外部数据库/模型/网络
uv run ruff check .
uv run ruff format --check .
uv run python -m scripts.demo_ask
uv run python -m scripts.check_golden
uv run python -m scripts.evaluate       # eval/report.* 是机器产物，不提交
uv run python -m scripts.build_catalog_db   # 按 --db 逻辑定位符把演示语义发布到平台 PG namespace（--url 指定平台 PG；--check-only 只校不写）
uv run python -m scripts.catalog_yaml export --revision bank-mini-v1 --out build/catalog.yaml  # YAML 工件导出（默认不覆盖）
uv run python -m scripts.catalog_yaml import --file build/catalog.yaml [--db 逻辑定位符] [--url 平台PG] [--revision 新版本]
uv run python -m scripts.build_physical_catalog   # 把演示域物理目录写入平台 PG namespace + 校验等价（--check-only 只校不写）
uv run --env-file .env python -m scripts.scan_chinook   # Chinook 只读扫描 -> 平台 PG 物理目录命名空间（需本地只读 DSN，不提交）
uv run python -m scripts.bootstrap_chinook   # 装载 fixtures/chinook/catalog.yaml 并发布 chinook-v1（需先扫描）
uv run python -m scripts.bootstrap_chinook --catalog fixtures/chinook/catalog_v2.yaml --revision chinook-v2   # 第二批：加销售代表维度
uv run python -m scripts.bootstrap_chinook --catalog fixtures/chinook/catalog_v3.yaml --revision chinook-v3   # 第三批：明细行事实
uv run --env-file .env python -m scripts.check_chinook   # 真实 PostgreSQL 执行已评审黄金 SQL 并核对人工真值
uv run --env-file .env python -m scripts.serve --domain chinook --port 8010   # Chinook 聊天（需已发布语义 + 只读 DSN）
uv run python -m scripts.bootstrap_demo   # 一次准备齐演示环境：物理目录 → 草稿 → 发布并切当前版本（demo_query 的前提）
uv run python -m scripts.serve   # 回放演示（127.0.0.1:8000）
docker compose up --build       # 容器内启动（0.0.0.0:8000），首次自动初始化
uv run --env-file .env python -m scripts.serve --llm-mode real   # 真实模型聊天
uv run python -m scripts.evaluate_real --case EX-001 --repeats 1   # 人工，需要真实密钥；eval/real/ 不提交
```

三层验证（缺一层都不算守住）：单测（规则对不对）→ 归一化比对（该忽略什么、不该忽略什么）→ 黄金集门禁（算得对不对 + 门禁自己会不会红）。

`scripts/trace_compile.py` 是学习工具：把编译器五步的中间产物逐个打出来（`uv run python -m scripts.trace_compile --trap` 还能现场演示 `from/from_` 那个坑）。

---

## 七、环境说明

| 项 | 状态 |
|---|---|
| Python | ✅ **3.12.16**，由 `uv` 管理的独立副本（`uv python find 3.12` 可查），不动系统 Python |
| 项目 venv | ✅ `.venv/` 已建立（`uv sync --locked --group dev`），`uv.lock` 已提交 |
| 数据库 | **银行默认路径不需要外部服务**。当前 L5 使用本地 SQLite 业务 fixture；Chinook 的扫描、时间边界、执行验收和 `--domain chinook` 启动需要本地 PostgreSQL 只读 DSN（`WENSHU_CHINOOK_DATABASE_URL`），只用于人工/本地演示，不在 CI。 |
| LLM | **不需要真实模型**。编译路径 0 次；抽取路径 1 次注入调用，CI 用 fake/strict replay |

**为什么用 uv**：本机系统 Python 是 3.14/3.11，而 `pyproject.toml` 要求 `>=3.12,<3.14`。
`uv python install 3.12` 会下载一份独立的 3.12，不动系统 Python、不需要管理员权限；`uv sync` 自动生成 `uv.lock` 保证可复现，CI 也用 uv。

**ruff 的一条刻意妥协**：`pyproject.toml` 关掉 `RUF001/RUF002/RUF003`（"歧义 unicode 字符"）。
中文全角标点会被判为歧义，一开就是 860+ 条误报，会把真问题淹掉。这是中文代码库的正当配置，不是偷懒。

**Docker**：`docker compose up --build` 启动应用本体（唯一默认服务），`--profile pg` / `--profile oracle` 按需启动数据库 fixture。镜像和 compose 都钉住 `TZ=Asia/Shanghai`，否则北京时间 00:00~08:00 的“截至今天”“本月”会差一天。基础镜像用 `ghcr.io/astral-sh/uv:python3.12-bookworm-slim`：本机 `docker.io` 拉取受限，ghcr.io 可用。镜像构建与容器内启动已在本机验证。

---

## 八、已踩过的坑（写进测试/配置防复发）

| 坑 | 后果 | 防复发 |
|---|---|---|
| `sqlglot` 的 `Select` arg key 是 **`from_`**（带下划线）；`exp.to_table("表名 别名")` 不解析别名 | 静默丢掉 FROM 或别名，产出残废 SQL | 结构自检 + `test_from_clause_present`；用 `exp.alias_` |
| `SELECT 1` 也是合法 SQL，L4 抓不到"缺 FROM" | 校验全绿但 SQL 是错的 | 黄金集结构比对 + 结构断言兜底 |
| 位置参数构造 `RowPolicy(...)` | 取到的值变成字符串的字符 | 测试中一律用关键字传参 |
| 仓库曾**从未跑过 ruff**（README 的"CI 全绿"未经核实） | 873 条 lint 错误，其中 11 条真问题 | `ruff check` + `format --check` 纳入提交前检查 |
| `conditions.py` 拿**整个列表**查码值表，`operator="in"` 成死代码；`code(...) or str(value)` 静默透传 | 配了码值表时多机构过滤永远 `UNKNOWN_CODE`；没配时查不到却不报错 | `_stored_value()` 统一 fail-closed + `test_business_filters.py` |
| 配置加载器静默忽略未知键 | `dimensinos` 手滑仍"通过"，但测的东西变了 | `_reject_unknown_keys` + `test_intent_loading.py` 12 个反例 |
| 黄金 SQL 允许"一键用引擎产出刷新" | 门禁退化成"引擎没变"的自证 | `check_golden` **不提供** `--update/--bless` |
| `GoldenCase` 起初**没有 `scope` 字段** | 权限形状（行级策略/fail-closed）只有单测，没有端到端对照 | `scope_from_mapping` + `GoldenCase.scope` + G-006/G-007 + 双向证明 |
| 权限配置把"没配策略"和"策略没取值"当一回事 | 前者是不限制，后者是什么都看不到；混成前者 = 越权 | 加载器保留空 `values` + `test_row_policy_without_values_is_kept_not_dropped` |
| SQL **不允许同一层 SELECT 引用本层别名** | `cur_balance - base_balance` 在任何数据库都不合法 | 差值重复写两遍完整表达式（ADR-0007） |
| 时点条件套在聚合**外面** | SUM 先在整表聚合，结果只有一行，不报错不告警 | `test_point_condition_is_inside_aggregate` |
| 两个时点却没给 `comparison` 时"按单时点处理" | 产出的 SQL 把两个时点的余额加在一起 —— 跑得通、数字还挺像 | `MULTI_POINT_WITHOUT_COMPARISON` 显式报错 + 单测 |
| 无年份月份在 delta 里角色判不出仍硬继承 | 差值符号反向，跑得通但不报错 | 判不出时不继承，保持澄清（`test_delta_role_without_anchor_not_inherited`） |
| 把“贷款”当未知指标，或让模型“猜最近实体” | BL-030 口径失败；依赖模型行为不可控 | 语义层精确登记 + `test_confirmed_short_aliases_resolve_to_same_metric` |
| “按 X 分类”被整段放进 unresolved，或“X分类”被当维度名 | BL-028 泛化缺口 | 确定性剥离“分类”后缀（`test_dimension_suffix.py`） |
| 全局 Top N 只筛主体不截断，或有 `LIMIT` 却没有降序 | 多返几行、或截到哪几条由数据库决定；留下的数字全对 | L4 `TOPN_MISSING_LIMIT / TOPN_MISSING_ORDER`（`test_validation_rejects_topn_sql_that_is_not_really_truncated`） |
| 全局 Top N 的 `ORDER BY` 写成 `t1.loan_balance` | 别名不是物理列，被 L4 名字目录判成 `UNKNOWN_COLUMN` | 只写本层输出别名；`test_global_topn_orders_and_truncates_without_window_or_nesting` |

**一条反直觉的结论**：**L4 对编译器产出几乎永远不会红。**
不是因为规则没用，而是编译器在设计上写不出违规形状（如 `_dimension_items` 让名称列进不了 GROUP BY）。
所以 L4 在编译路径上是**兜底防编译器 bug**，不是日常防线；真正会红的是黄金集。
要故意让 L4 红，可让语义层的公式或报表字段绑定引用独立名字目录中不存在的列。
L4 不负责从同名 `npl_rate` 自动判别业务口径，正确来源还由显式知识和独立黄金/结果测试守住。

---

## 九、真实模型评测记录

**M7b 同题对照（2026-12-02，运行 `free-sql-20261202T065554Z`）**

- 本地 Windows，代码 `1000a09`，语义版本 `bank-mini-v1`。题集指纹 `6451473a1e73…`，种子 SQL 指纹 `07c9fa4cf677…`。两组使用 `deepseek-flash`、关闭思考、温度 0、输出上限 2048 tokens、超时 30 秒。编译器组使用 `intent-extraction-v7`。12 次调用全部完成。完整指纹与逐题结果见本地报告 `eval/real/free-sql-20261202T065554Z.json`。
- 两组各匹配 6/6。金额结果 3/3，缺时间时澄清 1/1，未知指标拒答 1/1，无权限拒答 1/1。`FS-002` 在分行隔离库内算出 12,660,000 元。`FS-006` 的自由 SQL 组生成了候选，实验执行边界根据空 Scope 返回 `OUT_OF_SCOPE`。
- 这轮每题每组一次，金额题都围绕同一指标。两组在这批样本上没有观察到结果差异。差异的稳定性和更广的业务形状仍有待验证。

**已运行（2026-11-27）**

- run_id：`20261127T064047Z-e239b55`；代码 `e239b55`；运行电脑：当前工作机（`D:\projecct\wenshu`）。
- 口径：DeepSeek `deepseek-flash`、关闭思考、20 条抽取 + 10 条 AQ、每题 3 次；90 次调用、67,764 token；无 transport/未完成。
- 指标：抽取全对 30%（6/20）、多数 35%（7/20）、尝试 35%（21/60），不稳定 EX-007/EX-010；执行全对 20%（2/10）、多数 30%（3/10）、尝试 26.67%（8/30），不稳定 AQ-005。
- 失败归因：61 次失败全部在抽取/澄清；42 次 `unresolved` 片段带解释导致 `EXTRACTION_SCHEMA_INVALID`，19 次时间/指标缺失或转澄清；没有 compiler/validation/execution/transport 失败。
- 主要问题：`2026年4月末` 常被模型当成含糊时点；unresolved 未逐字引用原问题；未知维度/机构未按契约保留；AQ-006 的报表预期与 prompt 的“不自动切报表”冲突；AQ-007 核销指标不在演示语义层；AQ-008 的月份范围未在题面给出。
- 评测修正：T6 暴露两个判定 bug，已由 PR #2（`e239b55`）修正——忽略嵌套 `raw`、执行套件 `ExtractionError` 归为 `understanding`；原始输出不提交，只留在本机 `eval/real/20261127T064047Z-e239b55/`。
- 结论边界：30 条规范问法、单模型单版本、temperature 0 不保证逐字复现；不代表真实用户问法或生产可用。
- 早先无效 key/中止轮次不纳入基线；正式基线仅指上表 run。
- 测量口径修正（M5.2，2026-11-27）：AQ-006 改为显式报表、AQ-008 显式 1–4 月、AQ-007 标为 excluded；SQLite fixture 补 202604 报表表；运行器单列排除题。旧基线中这三条不可直接与后续轮次比较；round 2 已于同日运行（见下）。

**盲测集 v1（2026-11-28，M5.4，run `20261128T061407Z-e3e8468`，提示词仍为 v7 未改）**

- 题集：`eval/blind/blind_extraction_v1.yaml`，38 条，运行前写死，运行后不改题、不改预期；不进 `tests/fixtures`、不进 CI。覆盖口语变体（的时候、多了多少、分…看看）、语序颠倒（机构在时间前、时间后置）、噪声（截止/至/前五/比重、句尾否定“不是不良余额”、填充词）、同义词（各项贷款余额、不良贷款、不良率）、day 粒度、多机构 in、维表维度过滤、应拒答/应澄清 12 条。22 条 `compile: true` 的预期 Intent 在运行前用编译器 + L4 核对过。
- 运行器：`scripts/evaluate_real` 新增 `--extraction-cases PATH`，报告 metadata 记录题集路径与 sha256；配 `--case` 只跑抽取套件。新增 1 个单测。
- 结果：全对 34/38 = 89.5%，尝试 102/114 = 89.5%，零不稳定（每题三次输出逐字相同），114 次调用、163,876 token，无 transport/schema 失败。
- 4 题失败：BL-012“比3月末多了多少”模型按同句年份把 3月末 补成 2026-03-31（契约要求无年份 → unresolved；**契约 vs 常识**）；BL-030“各机构的贷款”映射成 贷款余额（契约禁止猜最近实体；**契约 vs 常识**，更适合由语义层别名解决）；BL-028“按行业分类”进 unresolved 而非 dimensions（**真·泛化缺口**：带后缀的未知维度）；BL-009“…的机构贷款余额”多加了 dimensions=[机构]（**预期歧义**，不改键，计失败）。
- 顺手发现两处编译器缺口：单时点全局 Top N（`TOPN_UNSUPPORTED`，只做了每月版）；报表请求不带 `产品` 维度（`REPORT_GRAIN_MISMATCH`）。回归集 EX-019 本来就未标 compile，所以一直没暴露。
- 边界：题是我（同一个写提示词的代理）出的，只能保证“未参与迭代”，不能保证完全独立；仍无真实用户问法。
- 复测（2026-11-30，run `20261130T021545Z-7e28d69`，v7、同一 30 条题集）：抽取完成题 19/19 全对，计入 59/59；执行 9/9。EX-008 第 1 次调用 DNS transport 失败，该题记未完成，不计入准确率。单次调用 token 从 v2 的约 900 涨到约 1,419（+58%）。

**prompt 重构与真实模型复测（2026-11-28，M5.3，定稿 `intent-extraction-v7`，2427 字符）**

- 复测 v2（run `20261128T052216Z-4d3ea6e`，本机 `E:\MyPythonProject\wenshu`）：抽取全对 50%、尝试 58.3%；执行全对 33.3%、尝试 51.9%，与 round 2 在噪声带内。看模型原文：38 次失败中 23 次是把“2026年4月末”逐字放进 `unresolved`，同一题三次结果不同（硬币）；而模型一旦选择解析，54 次 month_end 日期全部正确、零 schema 错误。结论改写：不是模型不会算月末，而是 v2 把 `unresolved` 教成了安全出口（出现 9 次、列了 6 类情形，“不猜月末”紧挨着“YYYY年M月末→month_end”）。其余失败：7 次是不带“末”月份的题集口径冲突，3 次是 EX-015 片段边界判定，5 次是真理解问题（EX-017、AQ-004、AQ-008）。
- v4（实验稿，run `20261128T053409Z-4d3ea6e`）：分段结构 + 输出模板 + 时间判断表，`unresolved` 后置，语义规则不变。抽取 85%、执行 66.7%，不稳定题 3→0，“2026年4月末”进 unresolved 23→0；引入 AQ-008 退步（模板里 `start/end:null` 被照抄成 `points:null`）。
- v5/v6（定向诊断，18/9/3 次调用）：月份口径改为“明确报表请求 → month，其余 → unresolved”（EX-006 与 EX-014 同时自洽）。两条教训：例子放在 comparison 段会被读成 `comparison.points`（AQ-004 出现对象）；模板里始终出现的键会被照抄为 null（AQ-008）。把模板 time 精简为只用到的键、例子明确写成 `time.points` 后两题 3/3；EX-017 改成“各X 的 X 就是维度名”后 3/3。
- v7（定稿，run `20261128T054726Z-4d3ea6e` 与复测 `20261128T054855Z-4d3ea6e`）：补“每月月末区间 → month_end 列点”和“报表月份 → month 而非 month_end”。两次均 87 次调用、抽取 60/60、执行 27/27、零不稳定，token 数完全一致（124,876），输出已确定。AQ-008 在 v7 下输出 4 个 month_end 时点而非 range，执行结果与预期一致，形状差异不在判定内。
- 评测口径修正（经确认，旧轮次数字不追溯重算）：① unresolved 片段允许至多 4 字的边界词差异（“按管户口径”对“管户口径”），片段数必须一致，整句塞入不过（`scripts/judging.py::_fragments_match`，3 个单测）；② “YYYY年M月”按是否明确报表请求区分 month / unresolved。
- 工程同步：26 个带抽取键的 cassette 用 HEAD 的 v2 键校验题面后重算为 v7 键，响应正文未动；`tests/cassettes/README.md`、`docs/EVALUATION.md` 已同步；全量 1594 passed，黄金 30/30，离线 71/71，Ruff/格式通过。原始输出只在本机 `eval/real/`，不提交。
- 边界：仍是 30 条规范问法、单模型、temperature 0；提示词示例刻意避开题集，但题集本身参与了迭代，存在对题集过拟合的可能；真实用户问法未验证。

**prompt-v2（2026-11-27）**：已实施并跑完 round 2，见下。抽取提示词改为 `intent-extraction-v2`，针对 round 1 暴露的四类失败：`unresolved` 必须逐字复制原文、带年份的“YYYY年M月末”归一化为月末、delta 时点按题意排列（当前在前、基准在后，不按日期）、未知概念保留原词交编译器报错，“增加额/增量/增长额”识别为基础指标加 delta。提示词从 1093 字符增至 1374 字符。prompt 改了，26 个带抽取提示词键的回放样本按新消息重算键，响应正文和预期未动。全量 1591 passed，黄金 30/30、离线 71/71、Ruff/格式通过。

**round 2 结果（2026-11-27，run `20261127T085718Z-5fcb8c1`，代码 `5fcb8c1`，prompt-v2）**

- 口径：同 round 1；20 条抽取 + 9 条执行（AQ-007 排除）、各 3 次，87 次调用、78,313 token；无 transport/未完成。
- 整套：抽取全对 45%（9/20）、多数 60%（12/20）、尝试 56.67%（34/60），不稳定 EX-002/EX-004/EX-007/EX-014；执行全对 44.44%（4/9）、多数 44.44%（4/9）、尝试 48.15%（13/27），不稳定 AQ-001。
- 可比子集（排除 EX-004、AQ-006/007/008）：抽取 18/57 → 32/57（31.58% → 56.14%），全对 5 → 9；执行 8/21 → 13/21（38.10% → 61.90%），全对 2 → 4。
- 生效的：`unresolved` 逐字复制后，`EXTRACTION_SCHEMA_INVALID` 从抽取 33 次、执行 9 次降到 0；EX-011/012/013/016 从 0/3 全变 3/3，EX-010 1/3→3/3，EX-014 0/3→2/3，AQ-010 0/3→3/3，AQ-005 2/3→3/3。“增加额”不再被当指标名，AQ-004 三个时点问题消失。
- 仍失败（40 次）：21 次把“2026年4月末”这类**带年份的月末短语**逐字放进 `unresolved`（EX-001、EX-009、EX-018、EX-020 仍 0/3，AQ-001/AQ-003 基本仍失败），说明月末归一化只部分生效；10 次把不带“末”的月份放进 unresolved（EX-006、AQ-006、AQ-008，属已知未处理口径）；7 次其他短语进 unresolved（EX-017 客户经理仍 0/3、EX-015 片段写成“按管户口径”而非预期的“管户口径”）；2 次 AQ-004 delta 顺序仍按日期排（`[01-31, 04-30]`，应为 `[04-30, 01-31]`），算出差值符号相反。
- 退步：EX-015 3/3 → 0/3（片段多带“按”字）；EX-004 2/3（`相比` 语序生效，另一次把基准时点丢了）。
- 结论：prompt-v2 把“格式不合规”类失败清掉了，但模型改用“逐字放进 unresolved”来规避不确定的时点；delta 顺序对“相比”语序有效，对“A到B的增加额”无效。下一步优先解决月末短语被塞进 unresolved。

**重复运行验证（2026-11-27，run `20261127T095611Z-e33f211`，同为 v2）**：抽取可比子集 32/57 = 56.1%，与 round 2 完全一致；执行可比子集 12/21 = 57.1%，比 round 2 少 1 次。两次 v2 运行中，9 道题恒错（EX-001、EX-006、EX-015、EX-017、EX-018、EX-020、AQ-003、AQ-004、AQ-006）、11 道恒对，其余 9 道在 ±1 次之间波动。结论：聚合指标噪声约 ±2pp，单题 ±1 次的变化不能当成提示词效果；v3 的 20pp 下降远超噪声带，是真实退步。恒错题正好对应四类系统性缺口（月末短语、不带“末”的月份、未知维度、片段粒度、delta 顺序），提分要修这些，不是继续调措辞。

**文档与流程整理（2026-11-27）**：开发流程改为单人轻流程，默认直接在 `main` 上改，不默认写 Spec、分支或 PR（见 `AGENTS.md` 第 4 节和 ADR-0016）。删除了 `docs/REFERENCES.md` 和 `ATTRIBUTION.md`，并去掉各文档里与其他项目的对照内容；`docs/superpowers/` 作为历史记录保留。只改了文档，没有改代码、提示词或评测数据。

**基线补充限制**：保留上述 round 1 历史数字与原始报告；EX-004 的旧通过不能证明差值方向正确。修正后 EX-004 仍参加 round 2，但不与旧预期下的结果直接比较；扣除 EX-004 与既有 AQ-006/007/008 差异后，跨轮可比范围为 19 条抽取和 7 条执行。

**prompt-v3 尝试与结论（2026-11-27，run `20261127T090859Z-655e318`）**：在 v2 基础上给月末归一化和“A到B的增加额”各加一个非题集示例，并把“绝不放进 unresolved”写成否定句。结果全面退步：抽取尝试准确率 56.7% → 36.7%、全对 9 → 7；执行 48.1% → 22.2%、全对 4 → 2；月末短语被塞进 unresolved 从 21 次升到 41 次，EX-003/EX-016/EX-019/AQ-002/AQ-005 从 3/3 掉到 0/3，另有一次 EX-004 把 `comparison` 输出成对象。已回退到 v2（`intent-extraction-v2`），工作区测试全绿。结论：该模型对“YYYY年M月末”的先验很顽固，继续加强措辞没有收益，停在 v2。

**M2 期间顺手补的欠账（不阻塞，但别忘）**

- `MetricDef.is_percentage` 已用于拒绝对现有比率再次计算占比；但 `unit="%"` 仍未统一自动传给所有路径的 `R-PCT-001` 别名输入。
- `tests` job 里的 `scripts.seed_fixture` 已从 CI 移除（它只支持 PostgreSQL，而 CI 给的是 `sqlite:///`）。脚本本身仍只支持 PostgreSQL，等真的要验方言时再按 profile 处理（ADR-0006 未决项）。
- `comparison` 的 `yoy` / `mom` / `rate` 在 `Intent` 里是合法字段，但编译器明确报 `COMPARISON_UNSUPPORTED`；`yoy` / `mom` 本质是自动推算两个时点，`rate` 要先定义清楚"百分点 vs 相对变化"（见 ADR-0007 的翻案条件）。

**每加一种形状必须同时交**：黄金 SQL + 单测 + `covers` 标注（对应哪条业务规则编号）。


## 2026-12-30 - B-2 and B-3 control storage

- Added the workspace control resource; DomainRecord.workspace_id defaults to default for compatibility. Existing control schema v1 migrates to v2 and legacy domains enter the default workspace.
- Added workspace CRUD. Domain writes require an existing workspace; unknown ownership fails closed. Authentication, members and full RBAC remain in phase C.
- Control storage now records the workspace_ownership migration in schema_migration. Fresh initialization and v1-to-v2 upgrades are idempotent, and repeated startup does not duplicate migration history.
- The next B-3 slice is explicit storage layout configuration for catalog, application and session stores.


## 2026-12-30 - B-3 storage layout contract

- Added `StorageLayout` to describe catalog, application, session and business stores as one validated runtime layout. All four locations must be non-empty and distinct.
- Registered-domain assembly now obtains the layout from the control repository before constructing runtime stores; it no longer reads the three paths independently.
- Added regression coverage for valid layout and business-store collisions. Existing database files and single-domain behavior remain unchanged.


## 2026-12-30 - B-3 persisted storage layout

- The control store now persists one validated StorageLayout per domain, covering catalog, application, session and business stores.
- Registered-domain startup reads the persisted layout; a missing layout is created once from the legacy DomainRecord paths, then reused on later starts.
- Layout collisions fail closed. Existing domain startup behavior remains compatible.


## 2026-12-30 - B-4 control-plane HTTP

- Added minimal control-plane routes for migration history, workspace listing/creation and persisted domain storage layouts.
- Control-plane routes use the existing server-side `can_govern` boundary; branch principals receive 403 and no DSN or Scope is returned.
- The next phase is C: trusted identity, workspace membership and resource authorization beyond the local demo principal registry.


## 2026-12-30 - C-1 workspace members

- Added persisted workspace members with `viewer`, `governor` and `owner` roles. Member records are separate from the existing local principal-to-Scope mapping.
- Added control-plane member list/create endpoints under the existing governance boundary. This is not authentication; it is the first persisted authorization fact for phase C.
- The next C slice is to bind trusted principal identity to workspace membership without accepting Scope from the client.


## 2026-12-30 - C-2 deterministic workspace authorization

- Added repository-level `member()` and `authorize_workspace()` checks for viewer/governor/owner roles and disabled members.
- This is a deterministic authorization fact only; it does not replace authentication and does not accept client-provided Scope.
- Next: bind a trusted principal identity to workspace membership at the API boundary.


## 2026-12-30 - C-3 API workspace authorization

- Added a control-plane endpoint that checks a workspace member against a minimum role. Insufficient roles now map to stable HTTP 403.
- This remains an authorization layer only; authentication and query Scope binding are still separate work.


## 2026-12-30 - C-4 domain resource authorization

- Added deterministic member-to-workspace-to-domain authorization. A member can authorize a domain only when the domain belongs to the requested workspace.
- Cross-workspace access returns the same NOT_FOUND boundary as an unknown domain, reducing resource enumeration.


## 2026-12-30 - C-5 workspace-scoped domain listing

- Added workspace-scoped domain listing after deterministic member authorization. Responses expose only domain metadata and omit storage paths, DSNs and Scope.
- This completes the first resource-authorization slice; trusted identity binding remains the next C step.


## 2026-12-30 - C-6 workspace-scoped data sources

- Added workspace-scoped datasource listing after member authorization. Responses use the existing public datasource view and never return DSNs or business database paths.


## 2026-12-30 - C-7 server-derived workspace identity

- Added `/api/control/me/workspaces`, deriving the subject from the trusted local principal registry instead of a client-supplied subject parameter.
- The endpoint returns only enabled workspaces for that subject; it does not expose Scope or credentials.


## 2026-12-30 - C-8 member-managed workspace writes

- Workspace member writes now require an existing owner when the workspace already has members; the first trusted local governor may bootstrap membership.
- This keeps the demo usable while making subsequent membership changes role-controlled and deterministic.


## 2026-12-30 - C-9 datasource resource authorization

- Datasource create/delete/test now checks the owning domain workspace member when that workspace has persisted members; legacy empty-member demos remain compatible.
- Mutations require governor role and connection tests require viewer role. DSNs remain server-side and never appear in responses.


## 2026-12-30 - C-10 scan resource authorization

- Scan create/apply now require governor authorization for the owning domain workspace when members exist; scan reads require viewer authorization.
- Legacy empty-member demo workspaces remain compatible.


## 2026-12-30 - C-11 server-derived resource lists

- Added `/api/control/me/domains` and `/api/control/me/datasources`, deriving the subject from `X-Principal` and listing only that principal's enabled workspace resources.
- Subject query parameters remain only on compatibility endpoints; the new paths use server-derived identity.


## 2026-12-30 - C-12 member disablement

- Added member enable/disable control without deleting history. Disabled members immediately disappear from principal-derived workspace lists and fail authorization.
- Existing local governance remains the trusted administrative boundary until real identity binding is implemented.


## 2026-12-30 - C-13 trusted identity adapter

- Added `app/engine/identity.py`: `IdentityProvider` turns request headers into `subject_id`, workspace memberships with roles, and the query principal that carries the per-request `Scope`. Only headers are identity material; subject, roles and Scope never come from the client.
- Added `LocalIdentityProvider`, the local development adapter over the existing fixed `PrincipalRegistry`. Demo behaviour is unchanged: unknown or missing `X-Principal` still fails with 401 `UNKNOWN_PRINCIPAL`, and no available identifiers are listed.
- An identity without a query principal fails closed with 403 `QUERY_PRINCIPAL_MISSING`; there is no default Scope fallback. `IDENTITY_UNRESOLVED` (401) is the stable code reserved for future token adapters.
- Every HTTP boundary now resolves identity through the provider: ask/threads/sessions, governance, control plane, datasources, scans and the local exploration endpoints. Datasource and scan authorization uses the server-derived subject instead of the raw header value.
- The control store gained a read-only `memberships_for_subject` (enabled member in enabled workspace, with role); no schema change and no new migration. Added `GET /api/control/me/identity` returning subject, principal id and enabled memberships, without Scope, DSN or credentials.
- Known trade-off: the local adapter reads memberships from the control store on every request (no cache), so disabling a member takes effect immediately, but the query path now performs one control-store read per request.
- JWT/OIDC can be added as another adapter: a test injects a provider that only reads `Authorization` and proves the API layer stops trusting `X-Principal`.
- Gates: full pytest 2390 passed, 22 skipped; Ruff check and format clean; bank golden 31/31; offline evaluation 72/72. Not verified: real model, Chinook PostgreSQL and browser walk-through were not rerun for this slice.

## 2026-12-31 - C-14 JWT identity and member-bound Scope

- Added `app/engine/identity_jwt.py::JwtIdentityProvider`: offline JWT verification (HS256/RS256/ES256/EdDSA explicit allowlist; `none`, cross-family algorithm mixing and HMAC keys under 32 bytes rejected as `IDENTITY_CONFIG_INVALID` 500). Requires `exp` and `sub`, verifies signature and nbf; optional issuer/audience. All token failures raise `IdentityError("IDENTITY_UNRESOLVED")` (401 fixed message, never echoes token). `jwks_url` is explicitly rejected as unimplemented rather than triggering network calls.
- JWT adapter only authenticates: `Identity.principal` is always `None`, token role/scope claims are never read into permissions. Query endpoints reject with 403 `QUERY_PRINCIPAL_MISSING` until member binding supplies a principal.
- Added `app/engine/identity_binding.py`: `MemberScopeBinder` derives the query `Principal` from live workspace membership in a bound workspace plus server-side scope profiles; `MemberBoundIdentityProvider` wraps any inner provider and **discards** the inner principal's Scope and `can_govern`. Governance permission comes from a server-side role map (default viewer→False, governor/owner→True); row/table Scope comes from the server-side per-subject scope profile (missing or table-less profile → 403). Rationale: two viewers (B001/B002) must keep different row scopes, so pure role→Scope mapping would widen visibility (ADR-0049).
- Live reads only (no caching): disabling a member, downgrading its role or disabling the workspace takes effect on the next request without reissuing tokens. `owner_key` is prefixed with the workspace id.
- `scripts/serve.py` adds opt-in `--identity-mode jwt-member` (`--identity-workspace`, `--jwt-algorithm HS256|RS256`, key from `WENSHU_JWT_SECRET` or `WENSHU_JWT_PUBLIC_KEY_FILE` env only, optional issuer/audience env). Missing workspace or invalid key fails startup; never falls back to local demo identity. Default `--identity-mode local` behaviour is unchanged.
- `scripts/serve_mcp.py` now resolves its startup `--principal` through `LocalIdentityProvider` (still local stdio bound at startup, not a multi-user boundary). Governance and control-plane middlewares also catch `ControlError` so identity layers raising control errors never escape middleware as unhandled 500s.
- Verification (dual-track): track A full Scope baseline 20,210,000; track B bound row policies give B001=12,660,000 vs B002 distinct value, non-members and missing profiles get 403; adversarial cases cover forged body Scope/subject/role, token role claims, stale `X-Principal`, tampered/expired/wrong-alg/none tokens, role downgrade and member/workspace disablement. Full pytest **2417 passed, 22 skipped** (same pre-existing skips as before, zero skips in new tests), Ruff check and format clean, bank golden 31/31, offline evaluation 72/72. ADR-0049.
- Not done / boundaries: no JWKS fetching or login flow (PKCE etc.), keys are shared config not a KMS; no Chinook PostgreSQL or browser verification run for this slice (note: the chat page later gained a JWT token input box for `jwt` mode — see the latest section — but there is no browser OIDC redirect login and no automated browser test); member-bound Scope profiles are per subject in server config, not yet per role UI config.
- ~~Permission detail kept unchanged~~ (superseded 2026-12-31 by user-confirmed ADR-0050): `POST /api/control/member-state/...` is now strict `owner`-only, not `can_govern`; `save_member` keeps C-8 owner/bootstrap rules.

## 2026-12-31 - B-5 control-plane failure recovery acceptance

- Fixed atomic migration and bookkeeping in `SqliteControlRepository.initialize`: explicit `BEGIN IMMEDIATE` + per-statement DDL (no `executescript` implicit COMMIT) keeps schema changes, `meta.control_schema_version` and `schema_migration` rows in one transaction; fresh and v1/v2 upgrades previously omitted migration 4 (`workspace_members`), now recorded idempotently for all supported versions. Schema version and non-empty non-control files (or `meta` missing version key) are rejected BEFORE any DDL, so pointing `--control-db` at a business/catalog DB or a newer schema never mutates that file.
- Fixed silent fallback in `scripts/serve.py`: `_registered_domain` now returns `None` (allowing legacy hardcoded demo fallback) ONLY on healthy-store `NOT_FOUND`; corrupt SQLite bytes, `CONTROL_STORAGE_ERROR`, unsupported schema versions or corrupt row JSON/cassettes raise and cause a clean `parser.error` (`SystemExit(2)`) without bootstrapping default `build/` catalogs, seeding business DBs or starting uvicorn. `build_registered_app` also rejects a `connection` whose `domain_id`/`source_id` differs from the domain record and prechecks cassette existence before writing layout snapshots or DB files.
- Fixed scan atomicity and catalog target consistency: `create_scan_with_diffs` writes a `succeeded` job and all its diffs in one transaction (previous two-step write could leave an applicable `succeeded` job with missing diffs when diff insertion failed). `DataSourceScanService` computes diffs and applies physical scans to the persisted `StorageLayout.catalog_store` (matching what `build_registered_app` serves) instead of `domain.catalog_db`, and propagates `CONTROL_STORAGE_ERROR` instead of writing a second failed job into a broken store.
- Verified semantics without changing them: semantic `publish_draft` pointer switch stays atomic on failure (an orphan committed revision without a `semantic_publication` row cannot be served or rolled back to, and same-revision retry recovers cleanly); `rollback` rolls back log row and pointer together. Cross-DB scan `apply` order is atomic physical catalog snapshot write followed by control-store `applied_at` mark: if the mark fails, physical catalog holds the complete snapshot and `applied_at` stays empty, and idempotent retry finishes cleanly.
- Acceptance: `tests/engine/test_control_recovery.py` (17 cases, zero skips). Full pytest **2434 passed, 22 skipped** (same 22 pre-existing DSN skips), Ruff check and format clean, bank golden 31/31, offline evaluation 72/72. Boundaries kept: corrupt DB files are not auto-repaired (restore from backup manually); healthy registry missing a builtin domain still falls back to legacy hardcoded demo for compatibility; permission policy (`member-state` gate) unchanged at that time (later changed by ADR-0050).

## 2026-12-31 - B-3 unified migrations, B-4 control audit, member-state owner-only and JWT token UI

- B-3 runtime migration unification (ADR-0052): added `app/engine/migration.py` (`ComponentSpec`, `MigrationStep`, `run_migrations` with explicit `BEGIN IMMEDIATE` transaction — no `executescript`, version check before DDL, per-component `component_migration` ledger) and `app/engine/runtime_migrations.py` registry. Wired six components: `catalog.semantic`(v1), `catalog.physical`(v1/v2 reusing `_migrate_v1_to_v2`), `catalog.governance`(v1), `app.chat`(v1), `app.audit`(v1), `session.store`(v1, constructor now calls `initialize()`). Legacy `meta` keys (`chat_schema_version`, `audit_schema_version`, physical `schema_version`) preserved without adding new meta keys; legacy untracked DBs are version-detected, only run higher steps and backfill ledger rows idempotently. Database files are NOT merged. Added read-only `GET /api/control/runtime-migrations?domain_id=...` (governed + middleware guard) backed by `StorageLayout` (via non-materializing `stored_storage_layout`) and `mode=ro` inspection: missing DB reports `missing` without creating files, GET never writes runtime DBs or layout snapshots.
- B-4 control audit summaries (ADR-0051): control schema v5 adds `control_audit_log` (migration 5 `control_audit_summary`, recorded consistently for fresh and upgraded DBs). `NewControlAudit` validates action allowlist (6 actions) and detail whitelist (primitive short values; rejects keys containing `dsn`/`sql`/`scope`/`token`/`secret`/`password`/`credential` and length >200). Repository `save_workspace`/`save_member`/`set_member_enabled`/`save_storage_layout`/`save_connection`/`delete_connection` accept optional `audit=` and insert the audit row in the SAME transaction as the mutation. HTTP routes pass server-derived `actor_subject_id`; read via governed `GET /api/control/audit-summaries` (`workspace_id`, `limit` 1..200).
- `member-state` owner-only (ADR-0050, explicitly confirmed by user): `POST /api/control/member-state/...` now requires `govern` plus live `authorize_workspace(workspace_id, subject_id, "owner")` with NO empty-workspace bootstrap exception. Added `/api/control/member-state` and new GET paths to `control_plane_guard` middleware so unauthorized callers get 401/403 before query-param validation (verified with invalid `enabled`/`limit` returning 403 not 400). Local `head-office` must be an owner member to toggle members (one legacy test updated to bootstrap head-office owner first); `save_member` C-8 rules unchanged.
- JWT frontend token entry: `frontend_auth_mode` on identity adapters (`local`/`jwt`) -> `app.state.identity_mode` -> `identity_mode` in all three `/api/demo` handlers. Chat page in `jwt` mode hides principal selector and shows masked password token input (`sessionStorage` key `wenshu.jwtToken` only, no localStorage/URL persistence); token verified against `/api/control/me/identity` and `/api/threads` before persisting; clear button removes it immediately. Pure `buildAuthHeaders` keeps jwt requests on Bearer only (strips spoofed `X-Principal`) and local requests on `X-Principal` only (no stale Bearer leak). Other 4 pages attach Bearer from `sessionStorage` if present; server `IdentityProvider` remains the authority on which header to trust.
- Verification (dual-track + adversarial): new files `test_control_audit.py` (6), `test_runtime_migrations.py` (4), `test_jwt_frontend.py` (4) — 14 cases, zero skips. Tests cover same-transaction audit rollback via trigger fault, DSN absence in audit JSON/DB text, owner vs governor/other-workspace/token-claimed-role JWT cases, legacy untracked store backfill with data preservation, physical v1 rebuild failure after ALTER/INSERT/DROP rolling back DDL and retrying cleanly, GET migration-status creating no files, Node execution of `buildAuthHeaders`, and node `--check` syntax gate. Full pytest **2448 passed, 22 skipped** (same 22 pre-existing DSN skips), Ruff check and format clean, bank golden 31/31, offline evaluation 72/72. Not verified: real browser walk-through, real model, Chinook PostgreSQL (not run for this slice); `jwt-member` viewer link visibility uses standard governor/owner role hint while server endpoints enforce real permission.

## 2026-12-31 - B-4 cross-domain query-run status contract and G health/readiness probes

- B-4 cross-domain query-run status contract: new `app/engine/query_run_status.py` (`summarize_query_runs`) and `GET /api/control/query-runs` (`domain_id` optional, `limit` 1..200, `govern` + added to `control_plane_guard` middleware so non-governors get 401/403 before query-param validation). It resolves each domain's `application_store` from non-materializing `stored_storage_layout` (fallback `domain.app_db`) and opens `app.sqlite` with `mode=ro` to return `state` (`ok` / `missing` / `uninitialized` / `unavailable` on lock or corrupt bytes), `total_runs`, zero-filled `by_status`, `by_route`, `by_revision` and bounded `recent_runs` (no `owner_key`, `scope_digest` or SQL/hash; only `has_sql_digest` boolean). Deliberately a read-only aggregation over existing per-domain audit tables rather than dual-writing run rows into the control store — no write amplification or new failure path on the query hot path, and files/MTimes/locks are not touched. Marked B-4 complete in ROADMAP.
- G health/readiness probes: new `app/api/health.py` registers unauthenticated `GET /api/health` (liveness: always `{"status": "ok"}` when HTTP loop responds, so transient DB lock never triggers restart loops) and `GET /api/ready` (readiness: checks `active_runtime`, `control_store` version v5 + audit table via `mode=ro`, `catalog_store` component ledger `up_to_date` + `semantic_state.current_revision` == `active_query[1]` via `mode=ro`, `chat_store`, `audit_store` and `session_store` component `up_to_date`; session/audit checks skip when store has no filesystem `.path`). Any check exception becomes `False` and overall HTTP **503** `{"status": "not_ready", "checks": {...}}` — response never leaks file paths, revision names or exception strings, and probes NEVER call `initialize()` or heal pointers. Wired in `create_app`; `docker-compose.yml` healthcheck and Dockerfile `HEALTHCHECK` now probe `/api/ready`.
- Bug found by Windows test: `inspect_component` in `app/engine/migration.py` previously used `with sqlite3.connect(...)` which only commits/rolls back and NEVER closes the connection; leaked read-only handles kept SQLite files locked on Windows. Fixed to `contextlib.closing(...)`.
- Acceptance: `tests/engine/test_runtime_status_and_health.py` (7 cases, zero skips) covering no-file creation, layout precedence over `domain.app_db`, redaction, corrupt DB -> `unavailable`, middleware-first 401/403 vs 400, liveness 200 while readiness 503 on control-version/pointer/session-deleted/chat-corrupt failures, probe non-self-healing, and recovery after restoring state. Full pytest **2455 passed, 22 skipped** (same 22 pre-existing DSN skips), Ruff check/format clean, bank golden 31/31, offline evaluation 72/72. Docker build/compose up not re-run locally (healthcheck URL change verified by unit contract only).

## 2026-12-31 - Direction pivot: OntologyGraph, formal SQL-model engine B, LangGraph/pgvector and React stack

After a product-level discussion with the user, the roadmap priority shifted from enterprise control-plane plumbing to ontology + dual-engine QA and modern UI. Formal decisions recorded in ADR-0053, ADR-0054, ADR-0055, ADR-0056 (AGENTS.md, PRODUCT.md and ROADMAP.md synced in the same docs commit). No runtime Python packages have been installed yet for this pivot at doc commit time.

- **Positioning and scope**: personal portfolio/learning project, NOT constrained by intranet offline requirements. Multi-tenant `tenant` model is explicitly **cancelled** (B phase closed; workspace/member roles retained for ownership/permissions). Earlier ADR-0018-era mapping only mentioned `auto-ontology`; we inspected local `D:\projecct\auto-ontology` (NVIDIA Auto Ontology, Apache-2.0): core graph = `term` (+ synonyms + name/description certified flags), `column_attribute` (+ `table_id`/`source_column` binding + certified), `sql_attribute` (reviewed SQL expression under a term + certified), `column__semantic_fk` (column-to-attribute edges with `use_in_join_paths`), junction flags, lineage, and agent tools `retrieve` / `run_sql` / `submit` (fanout first-refusal check, 0-row filter-value check, `assumptions` disclosure). We borrow concepts and write our own code (no source files copied).
- **Ontology vs MetricDef (1A confirmed by user)**: `OntologyGraph` is a separate semantic layer coexisting with `MetricDef` / L3 compiler, stored in the same immutable `catalog_revision` snapshot. **No silent divergence allowed**: explicit mapping (`SQLAttribute↔MetricDef`, `ColumnAttribute↔DimensionDef` or explicit engine-B-only extension tag) and deterministic pre-publish consistency checks (normalized sqlglot formula equivalence, physical column and cardinality consistency); mismatch aborts publish.
- **Engine B model SQL (2A confirmed by user)**: model-generated SQL becomes a formal engine for complex/open questions alongside compiler engine A (revises ADR-0017/L3-only restriction). Uses **AST safety rewrite** (wrap restricted base tables into row-filtered, column-limited subqueries via sqlglot for SQLite & PostgreSQL). Rewriter and L4 are **separate modules**; L4 re-parses the rewritten SQL text itself; unsupported/unprovable SQL is **fail-closed**. PostgreSQL RLS is **not** main path (future optional deployment enhancement only). Adversarial bypass tests gate opening engine B to users with row policies. Today legacy `/api/explore` is still restricted to `chinook-manager` with empty row/column policies.
- **Tech stack chosen by user**: LangGraph (`StateGraph`, deterministic conditional edges, hard budgets) + LangChain (`ChatOpenAI` on `WENSHU_LLM_*`, structured tools) + `langgraph-checkpoint-postgres` (checkpoint stored in platform PG `runtime` schema per ADR-0057; business state still in existing tables); engine pure functions must not import LangChain/LangGraph. Vector storage = **pgvector** (in platform PG `vector` schema on the single `pgvector/pgvector:pg17` `platform-db` container; vector rows keyed by `catalog_revision`/kind/model and rebuildable from platform PG `catalog` schema snapshots). Embedding & Reranker = **cloud API adapters only in production** (`WENSHU_EMBED_*` and new `WENSHU_RERANK_*`; deterministic Fake providers for default keyless pytest). Retrieval follows ADR-0002 (concept-level vector, exact value-level mapping, cross-encoder rerank when above threshold, never vector-distance answerability judgment) plus SemanticFK BFS join paths. LangGraph execution progress streamed to UI via SSE.
- **Frontend chosen by user**: new `web/` app with **React 19 + TypeScript + Vite + Tailwind CSS + shadcn/ui**, TanStack Query, react-router-dom, `@xyflow/react` (React Flow) + `dagre` for ontology graph editor, ECharts for result charts, Vitest + Testing Library, Playwright for browser E2E/screenshots. Local Vite proxy to FastAPI; production FastAPI serves `web/dist` (SPA fallback); Dockerfile multi-stage (Node build stage + Python runtime stage, no Node in final image). Ordinary users see only a chat workbench; admins get 3 zones (data onboarding incl. DSN secret references, ontology graph & certification workbench, release/permissions/runtime governance including UI-configured row-level Scope profiles replacing hardcoded `PRINCIPAL_SETS` profiles).
- **Storage unification added (ADR-0057, S-1 before N-1)**: user flagged confusion over 4 platform SQLite files + future PG vector DB. Decided to unify ALL platform-owned data into ONE PostgreSQL 17 + pgvector DB (`platform-db` container, `pgvector/pgvector:pg17`, host port `5435`, single `WENSHU_DATABASE_URL`) partitioned into four schemas: `control` (workspaces/members/row-policy config/control audit), `catalog` (connections, physical catalog, scans, OntologyGraph, MetricDef snapshots/revisions/pointers), `runtime` (chat threads/messages, session states, query_run/audit_event, LangGraph checkpoint via `langgraph-checkpoint-postgres`), `vector` (pgvector indexes, rebuildable). Business DBs stay separate databases (SQLite fixture or separate PG DB) accessed with read-only accounts. Storage access uses **SQLAlchemy Core** (`sqlalchemy==2.0.50` already present) + **Alembic** (new dependency; replaces self-built `component_migration` ledger on platform DB); explicit `alembic upgrade head`, app startup verifies version and fails closed. S-1 moves storage only (business/API/permission semantics unchanged) and must land BEFORE N-1 ontology code so ontology tables are written directly in platform PG. Default full pytest will require Docker `platform-db` for repository/API tests (pure compiler/AST/model tests stay dependency-free); CI will add pgvector service.
- **Next step**: S-1.1, S-1.2, S-1.3 and S-1.4 are all done (platform storage fully on PostgreSQL). Implement **N-1 + N-2** (`OntologyGraph` models in `catalog` schema and pre-publish MetricDef consistency gate). Check `ROADMAP.md` S-1 and N sections for acceptance criteria.

## 2026-12-31 - S-1.1 platform PostgreSQL foundation landed (ADR-0057)

- **Delivered**: `platform-db` default service in `docker-compose.yml` (`pgvector/pgvector:pg17`, container `wenshu-platform-db`, host port `5435`, volume `platform_db_data`, `pg_isready` healthcheck; `app` depends_on healthy). `alembic==1.20.1` pinned in `pyproject.toml` + `uv.lock` (resolved mako/markupsafe transitives). New package `app/platform_db/`: `schemas.py` (`control`/`catalog`/`runtime`/`vector`), `tables.py` (33 Core tables: control 5, catalog 23 incl. connections/scans + physical 5 + semantic 10 + governance 5, runtime 5, vector reserved), `engine.py` (`resolve_platform_database_url` normalizes `postgresql://` to `postgresql+psycopg://` and rejects SQLite; `alembic_config` passes URL via `attributes['db_url']` avoiding `%` interpolation; `check_platform_schema_ready` opens `postgresql_readonly=True` session and compares `public.alembic_version` against `expected_alembic_heads()`, raising `PlatformSchemaNotReadyError` without writing anything). Alembic setup: root `alembic.ini` (`path_separator = os`), `alembic/env.py` (offline/online/injected-connection modes, `version_table_schema='public'`, `include_schemas=True`, `disable_existing_loggers=False`), self-contained `alembic/versions/20261231_0001_platform_baseline.py` (transactional DDL, `public.vector` extension, FKs no CASCADE). SQLite `meta`/`schema_migration`/`component_migration` ledgers intentionally NOT ported (Alembic replaces them).
- **Schema placement note**: `datasource_connection`, `scan_job`, `scan_diff` live in `catalog` per ADR-0057 (with cross-schema FK `catalog.datasource_connection.domain_id -> control.domain.domain_id`); `domain` stays in `control` (default `workspace_id='default'` FK to `control.workspace` — callers/imports must ensure workspace row exists). Flags use PG `BOOLEAN` (`enabled`, `readonly`, `ok`, `nullable`, `right_unique`, `truncated`); timestamps stay ISO text for now; autoincrement PKs use `Identity`.
- **Alembic env.py gotcha**: `_configure(connection)` MUST run BEFORE `with context.begin_transaction():` (Ruff SIM117 merges nested `with` items and evaluates `context.begin_transaction()` before body statements if written naively — keep a plain statement between them). Engine has no `.execute()` in SA 2.0.
- **Docker Hub pull workaround on this machine**: direct `docker pull pgvector/pgvector:pg17` timed out (IPv6 direct to registry-1.docker.io failed); pulling via mirror `docker pull docker.1ms.run/pgvector/pgvector:pg17` and `docker tag docker.1ms.run/pgvector/pgvector:pg17 pgvector/pgvector:pg17` worked.
- **Local state & gates**: local container `wenshu-platform-db` is running; default `wenshu` DB migrated to `20261231_0002` (`alembic upgrade head` CLI works). Dockerfile copies `alembic.ini` and `alembic/`. CI `tests` job now runs `pgvector/pgvector:pg17` service on `5435:5432` with `WENSHU_DATABASE_URL`. New tests in `tests/platform_db/test_platform_baseline.py` (4 cases, unmarked so they run in default CI gate; use per-test temporary PG databases created/dropped with FORCE so developer `wenshu` DB is never touched). Verified: `ruff check .` and `format --check .` clean (295 files), `uv lock --check` ok, full CI-scope pytest **2459 passed, 22 deselected, 0 skipped**, bank golden **31/31**, offline evaluation **72/72**.

## 2026-12-31 - S-1.2 control repository and scan state moved to platform PostgreSQL (ADR-0057)

- **Control repository on PG**: `app/engine/control/repository.py` now exposes `ControlRepository` (replacing `SqliteControlRepository`) backed by SQLAlchemy Core over `control` schema tables (workspaces/members/domains/storage_layout/control_audit_log) plus `catalog.datasource_connection`, `catalog.scan_job`, `catalog.scan_diff` per ADR-0057 placement. `ControlRepository(target)` accepts a PG `Engine` (caller-owned, not closed) or PG URL string/None (`WENSHU_DATABASE_URL` / local default); `Path`/`sqlite:`/`:memory:` raise `ControlError("INPUT_INVALID")`. Writes run inside `_connection(write=True)` (`engine.begin()`); business `ControlError` and SQLAlchemy errors roll back the whole transaction (SQLAlchemy errors surface as `CONTROL_STORAGE_ERROR`, storage details never leak DSNs). Upserts use `postgresql.insert(...).on_conflict_do_update` (`created_at` first-write-only preserved), flags use PG `BOOLEAN` (`enabled.is_(True)`), `scan_job` PK via `.insert().returning(...).scalar_one()`, `delete_domain` purges `scan_diff` (via job-id subquery) -> `scan_job` -> `datasource_connection` -> `storage_layout` -> `domain`.
- **Version & error contract**: `ControlRepository.initialize()` ONLY runs `check_platform_schema_ready` (never auto-DDL): unavailable DB (`PlatformDatabaseUnavailableError`) -> `CONTROL_STORAGE_ERROR`, version mismatch/missing -> `SCHEMA_VERSION_UNSUPPORTED`. `migrations()` returns `(version_num, doc/message, "")` for the current `public.alembic_version` row (Alembic has no per-step timestamp, so `applied_at` is `""`). Added `PlatformDatabaseUnavailableError` subclass in `app/platform_db/engine.py`.
- **Default workspace seed is a separate migration**: new `alembic/versions/20261231_0002_default_workspace.py` inserts `control.workspace('default', 'Default workspace')` `ON CONFLICT DO NOTHING` (downgrade keeps the row to avoid FK failures). **Never edit an already-pushed migration** — `20261231_0001` was reverted to its exact committed content. Current Alembic head is `20261231_0002`.
- **API / CLI changes**: `build_app`/`build_chinook_app` take `control_url: str | None` (no `control_db`); `build_registered_app` takes `control: ControlRepository | None`. `scripts.serve` CLI flag is `--control-url` (registry miss on `NOT_FOUND` only; other control errors or unreachable platform DB fail closed at startup via `parser.error`). `scripts.control` CLI flag is `--url`, `init` only validates Alembic version, prints password-masked URL and closes repo in `finally`. Identity adapters (`identity.py`/`identity_binding.py`/`identity_jwt.py`) and datasource/scan routes now use `ControlRepository`.
- **Health & transitional boundaries**: `/api/ready` `control_store` check now calls `check_platform_schema_ready(control.engine)` plus `postgresql_readonly=True` check for `control.control_audit_log`. Still SQLite until later S-1 slices: `DataSourceScanService.apply`/`_diffs` write the physical catalog to `StorageLayout.catalog_store` via `SqlitePhysicalRepository` (S-1.4); `/api/control/runtime-migrations`, `catalog_store`/`chat_store`/`audit_store`/`session_store` health checks, and `query_run` aggregation read SQLite files (S-1.3/S-1.4). `StorageLayout` table/fields remain transitional.
- **Test isolation**: `tests/conftest.py` provides shared PG fixtures — session `pg_admin_engine` (connects to maintenance `postgres` DB with `AUTOCOMMIT` + `NullPool`, `pytest.fail` not skip on connection failure), session `pg_template_url` (creates `wenshu_s1_tpl_<hex>`, runs `alembic upgrade head` once, drops with FORCE), function `pg_platform_url` (clones per-test DB via `CREATE DATABASE ... TEMPLATE ...`, drops `WITH (FORCE)` on teardown — safe with pool connections), `pg_platform_engine`, and `control_repo`. PG tests carry NO `db` marker so CI's `not db and not oracle` zero-skip gate runs them against its `pgvector` service. When passing both `control_repo` and a URL into `build_app` in a test, they MUST point to the same DB (`control_repo` fixture and `pg_platform_url` fixture otherwise create two different DBs).
- **Workflow lesson (Windows/PowerShell)**: NEVER run `SearchReplace` and `Bash` (`ruff --fix`/`ruff format`/`pytest`) in parallel in the same tool batch — ruff removes not-yet-used imports and tests read half-edited files. Finish all edits first, then run `ruff check` + `ruff format` + `pytest` sequentially.
- **Verification**: `ruff check .` and `ruff format --check .` clean (296 files), full CI-scope pytest **2457 passed, 22 deselected, 0 skipped** (count change vs S-1.1 is consolidated SQLite file/ledger tests replaced by PG/Alembic cases), bank golden **31/31**, offline evaluation **72/72**.
- **Next step**: **S-1.3** — migrate `runtime` schema repositories (chat threads/messages, `audit_event`, clarification sessions, `query_run`) plus `query_run_status.py`, remaining `health.py` checks and `/api/control/runtime-migrations` runtime portion to PG, keeping zero-skip PG test isolation.

## 2026-12-31 - S-1.3 runtime repositories and probes moved to platform PostgreSQL (ADR-0057)

- **Runtime stores on PG**: `ChatStore` (replaces `SqliteChatStore`) in `app/engine/chat.py`, `AuditStore` (replaces `SqliteAuditStore`) in `app/engine/audit.py`, and `PgSessionStore` (replaces `SQLiteSessionStore`; `sqlite_store.py` deleted) in `app/engine/clarify/session/pg_store.py`. All take `(target: Engine | str | None, *, namespace=DEFAULT_NAMESPACE)`; `Engine` is caller-owned (shares `control.engine` pool in `serve.py`), URL/`None` opens own engine (`close()` disposes only owned engines); `Path`/`sqlite:`/`:memory:` rejected with `INPUT_INVALID`. `initialize()` only checks Alembic version read-only (never DDL).
- **Logical namespace isolation**: Alembic `20261231_0003_runtime_namespace.py` (`tables.py` synced) adds `namespace TEXT NOT NULL DEFAULT 'default'` to `runtime.chat_thread` / `runtime.query_run` and makes `runtime.clarification_sessions` PK `(namespace, owner_key, session_id)`. `namespace_for_locator(locator)` (`app/platform_db/namespace.py`) maps transitional store locators (`StorageLayout.application_store`, `session_store`, or legacy `app_db`/`session_db` strings) to stable `ns_<sha256[:24]>` (`None`/blank -> `default`). Same locator across restarts hits the same namespace; different domains/tests/locators are isolated in shared PG tables without changing composite FKs.
- **Error & concurrency contracts**: error codes preserved (`THREAD_EXISTS`/`NOT_FOUND`/`MESSAGE_INVALID`/`INPUT_INVALID`/`SCHEMA_VERSION_UNSUPPORTED`/`CHAT_STORAGE_ERROR`; `RUN_INVALID`/`EVENT_INVALID`/`AUDIT_STORAGE_ERROR` for FK-missing run; `SESSION_*` codes via `PgSessionStore`). psycopg v3 `ON CONFLICT DO NOTHING` returns `rowcount=-1` even on insert — use `.returning(...).scalar_one_or_none()` to detect conflicts. Chat `append` locks thread row `FOR UPDATE` then `MAX(seq)+1`; session `compare_and_swap` uses atomic `UPDATE ... WHERE version = expected_version`.
- **Probes / control endpoints / scripts**: `summarize_query_runs(engine_or_url, namespace=...)` reads `runtime.query_run` in a `postgresql_readonly=True` session (`uninitialized` when table missing, `unavailable` on connection/SQL error, `ok` with 0 runs when namespace has none). `inspect_runtime_stores(engine)` checks Alembic head + `to_regclass` per logical group and powers `/api/control/runtime-migrations`; `/api/control/query-runs` maps `layout.application_store` (fallback `domain.app_db`) via `namespace_for_locator`. `/api/ready` now checks PG `chat_store`/`audit_store`/`session_store` tables (still checks SQLite `catalog_store` pointer until S-1.4). `build_app`/`build_chinook_app`/`build_registered_app` build PG `ChatStore`/`AuditStore`/`PgSessionStore` sharing `control.engine` and no longer create `app.sqlite`/`session.sqlite` files. `demo_agent`/`demo_full`/`demo_query`/`demo_session` use PG stores (logical locator `namespace_for_locator`).
- **Verification**: `ruff check .` and `ruff format --check .` clean (298 files), full CI-scope pytest **2457 passed, 22 deselected, 0 skipped**, bank golden **31/31**, offline evaluation **72/72**.
- **Next step (S-1.4 done below)**: S-1 is complete; proceed to N-1 + N-2.

## 2026-12-31 - S-1.4 catalog schema, governance transactions and legacy import moved to platform PostgreSQL (ADR-0057)

- **Catalog repositories on PG**: `PgSemanticRepository` (`app/engine/semantic/repository.py`) and `PgPhysicalRepository` (`app/engine/semantic/physical.py`) replace the SQLite repositories (all `_DDL`/`SEMANTIC_MIGRATION_SPEC`/`PHYSICAL_MIGRATION_SPEC` and v1→v2 SQLite migrators removed); `app/engine/migration.py` and platform `component_migration`/`meta`/`schema_migration` ledgers are retired for platform storage. `SemanticGovernance(repository, physical, source_id=...)` runs `publish_draft` (immutable snapshot rows + `semantic_publication` + `semantic_state.current_revision` upsert) and `rollback` (rollback log + pointer update) in **one PG transaction** on `control.engine`. Internal `_publish_in`/`_load_in`/`_validate_publish_payload` and `PgPhysicalRepository._register_source`/`_save_tables`/`_save_scan`/`_save_evidence` accept an outer SQLAlchemy `Connection` so multi-step writes share one transaction.
- **Catalog namespace PK/FK**: Alembic `20261231_0004_catalog_namespace.py` (**current head**) and `tables.py` add `namespace` (default `'default'`) to the 20 semantic/physical tables in `catalog`, rebuild composite PKs as `(namespace, ...)`, add `row_order` Identity columns on `semantic_revision` and `dimension_value` (preserves original ordering without exposing seq in domain objects), and scope FKs with `namespace` (`semantic_validation_run`/`semantic_publication`/`semantic_rollback` keep global Identity PKs + `namespace` column). Catalog `catalog_db` / `--db` / `--catalog-db` is now a **logical locator** (mapped via `namespace_for_locator` to PG namespace), never a SQLite file that gets created or opened; `business_db` remains a real SQLite business fixture (or PG DSN).
- **Scan apply & probes & MCP**: `DataSourceScanService.apply` now performs physical registration + scan save + `ControlRepository.mark_scan_applied(..., _conn=conn)` inside a single `control.engine.begin()` transaction; `_diffs` reads PG physical repository at `namespace_for_locator(layout.catalog_store)`. `load_runtime_catalogs(db, source_id=..., revision=..., target=..., namespace=...)` reads PG (default namespace from `namespace_for_locator(db)`). `/api/ready` `catalog_store` check verifies PG tables + `catalog.semantic_state` pointer == `active_revision` (no `inspect_component`/SQLite). `/api/control/runtime-migrations` reports Alembic head and per-group PG `to_regclass` presence (`inspect_runtime_stores`), catching `SQLAlchemyError` -> `CONTROL_STORAGE_ERROR`. `scripts/serve_mcp.py` accepts `--url` and loads PG runtime catalogs without requiring a `catalog.sqlite` file; `demo_mcp`/`demo_full` pass `WENSHU_DATABASE_URL` into the stdio MCP subprocess env. Bootstrap/YAML/scan/build scripts (`bootstrap_demo`, `bootstrap_chinook`, `build_physical_catalog`, `build_catalog_db`, `catalog_yaml`, `scan_chinook`) all write PG (`target`/`--url`, `namespace`/`--db` logical locator).
- **One-shot legacy SQLite import**: `scripts/import_legacy_sqlite.py` (`import_legacy_sqlite(*, control_db=None, catalog_db=None, app_db=None, session_db=None, target=None, namespace='default')`, CLI `--control/--catalog/--app/--session/--url/--namespace`) opens legacy files strictly read-only (`mode=ro`, SHA unchanged), skips `meta`/`component_migration`/`schema_migration` ledgers, converts 0/1 to PG booleans, attaches `chat_message`/`audit_event` only to existing parent rows in target namespace, and inserts everything in **one PG transaction** with `ON CONFLICT DO NOTHING` (insert count measured by before/after COUNT because psycopg v3 returns rowcount `-1`), then resets Identity sequences via `setval(pg_get_serial_sequence(...), COALESCE(MAX(col),0)+1, false)`. Errors map to `INPUT_INVALID`/`SCHEMA_VERSION_UNSUPPORTED`/`CONTROL_STORAGE_ERROR`/`IMPORT_INVALID`/`IMPORT_REJECTED`.
- **Verification**: `ruff check .` and `ruff format --check .` clean (300 files), full CI-scope pytest **2460 passed, 22 deselected, 0 skipped**, bank golden **31/31**, offline evaluation **72/72**, `python -m scripts.demo_full` end-to-end (bootstrap v1 -> publish v2 -> PG chat/audit + MCP subprocess read at `bank-mini-v2`) passed.
- **Next step**: **N-1 + N-2** — `OntologyGraph` dataclass models and `catalog` snapshot tables co-published under one `catalog_revision`, plus pre-publish MetricDef consistency gate.
