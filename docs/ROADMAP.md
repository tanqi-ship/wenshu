# 路线图

每个里程碑必须有**可运行的验收物**。没有验收物的里程碑不是里程碑，是愿望。

---

## M0 · 骨架与护栏 ✅ 已完成

| 交付 | 状态 |
|---|---|
| 工程骨架 + pyproject + ruff 分圈 + pre-commit | ✅ |
| LLM 访问边界（Protocol + fake / replay / real） | ✅ |
| 校验层：只读 / 名字 / 范围 / 6 条业务规则 | ✅ |
| 澄清层：槽位清单 + 追问预算 | ✅ |
| 假银行 fixture（D-01 ~ D-11 缺陷） | ✅ |
| 评测集 10 条（`why_hard` + `covers` 强制） | ✅ |
| 黄金集回归门禁（原为双引擎，M1.5 改造完成） | ✅ 见 M1.5 |

**验收**：`uv run pytest` 全绿，不需要数据库 / 模型 / 网络。

> ~~待改造：双引擎对照门禁~~ → **M1.5 已完成改造**：因只做单条主链路、不做双引擎对照（ADR-0003），baseline 永远产不出来。
> 改为"黄金集门禁"：引擎产出 vs `eval/golden/*.sql` 手写黄金 SQL，**比 SQL 结构**（不是结果集；
> 比结果集要真库，属于 M3.4/M4）。

---

## M1 · 编译器最小闭环 ✅ 已完成

**目标**：第一次让 `Intent` 变成一条**合规 SQL**，并且打通"编译 → 校验"。

| 小步 | 内容 | 状态 | 落地位置 |
|---|---|---|---|
| 1.1 | `DimensionDef` + `LevelDef` 数据模型 | ✅ | `semantic/dimension.py` |
| 1.2 | `compile()` 第一路：单指标 + `month_end` + 无维度 | ✅ | `compiler/__init__.py`；黄金集 `eval/golden/G-001.sql` |
| 1.3 | 维度分组（GROUP BY 编号列 + `MAX(名称列)`） | ✅ | `compiler/__init__.py::_dimension_items`；`R-NAME-001` 不触发 |
| 1.4 | `Scope` 三注入点（表 / 列 / 行级 WHERE） | ✅ 表/列/行；列白名单于 M2.3 补齐 | `engine/scope.py` + `compiler/conditions.py` |
| 1.5 | 黄金集门禁（替代双引擎） | ✅ | `scripts/golden.py` + `scripts/check_golden.py` + `eval/golden/cases.yaml` |
| — | 语义层容器 `SemanticCatalog` | ✅ 额外完成 | `semantic/catalog.py` |
| — | 编译错误五分类（stage + 稳定 code） | ✅ 额外完成 | `compiler/errors.py` |
| — | 演示/测试共用的语义层（消除三份手写副本） | ✅ 额外完成 | `semantic/bank_mini.py` |
| — | 配置 → `Intent` 加载器 | ✅ 额外完成 | `semantic/models.py::intent_from_mapping` |

**验收结果**：`tests/engine/test_compiler_minimal.py` 14 个测试全过；原有测试无回归。
三种反例分别落在三个 stage：`symbol_table`（指标不存在）、`intent`（时间没解析出来）、
`scope`（指标来源表越权）。

**M1 踩到并修掉的两个坑（写进测试防复发）**：

1. `sqlglot` 的 `Select` arg key 是 **`from_`**（带下划线）。写 `from` 不报错，静默丢掉整个 FROM 子句。
2. 由此发现：**L4 的规则校验抓不到"缺 FROM"**（`SELECT 1` 也是合法 SQL），
   必须靠黄金集结构比对和 `test_from_clause_present` 这类结构断言兜底。

**M1 完成的标志**：
```python
sql = compile_intent(intent, catalog, scope)
result = validate(sql, policy)
assert result.problems == []
```

**这一步之前，项目只有壳；这一步之后，项目有了发动机。**

---

## M1.5 · 黄金集门禁 ✅ 已完成

**目标**：一条命令回答"引擎现在算得对不对"，并且**加新形状时不用手写新测试**。

| 交付 | 落地位置 | 说明 |
|---|---|---|
| 归一化 + 比对 | `scripts/golden.py::canonical_sql / compare` | 解析 → 去注释 → 未加引号标识符小写 → 单行渲染；出 unified diff |
| 用例加载 | `scripts/golden.py::load_cases / cases_from_payload` | 缺字段 / 未知键 / id 重复 / 孤儿 `.sql` / `covers` 格式 → 全部 fail-closed |
| 门禁 CLI | `scripts/check_golden.py` | `--golden/--cases/--output`（照 `ci.yml` 已有契约）；退出码 0/1/2 |
| 用例数据 | `eval/golden/cases.yaml` + `G-001`~`G-007.sql` | 黄金 SQL **手写**，与编译器形状对齐（别名 `t1`、字符串日期） |
| 形状覆盖 | `month_end_single_point` / `dimension_grouping` / `business_filter_eq` / `range_between` / `row_policy_injection` / `row_policy_fail_closed` | 起初只钉了单时点；**补票**后覆盖编译器已实现的 6 类形状（共 7 条用例） |
| pytest 接线 | `tests/engine/test_golden_gate.py`（35） | 参数化跑门禁 + 元数据纪律 + **门禁自己会不会红** |
| 权限形状 | `eval/golden/G-006.sql` + `G-007.sql` | 编译器的第三个输入 `Scope` 首次进黄金集；含 fail-closed（`1 = 0`） |
| 比对器单测 | `tests/engine/test_golden_compare.py`（21） | 该忽略什么（排版/大小写/注释）与**不该忽略什么**（字面量大小写/IN 顺序/缺 FROM） |

**三条刻意的设计**：

1. **不提供 `--update` / `--bless`**。黄金 SQL 一旦能一键刷新，门禁就退化成"引擎没变"的自证。
2. **退出码三档**：`0` 全过 / `1` 引擎算错了 / `2` 用例配置或黄金 SQL 坏了 —— 三档对应三个不同的人。
3. **编号分家**：黄金集 `G-xxx`，评测集 `AQ-xxx`。此前两边都叫 `AQ-001` 但内容不同。

**四种失败已实测会红**：改错日期（1）/ 指标不存在（1）/ 孤儿 `.sql`（2）/ 黄金 SQL 语法错（2）。

**一个反直觉的结论**：**L4 对编译器产出几乎永远不会红** —— 编译器在设计上写不出违规形状。
所以 L4 在编译路径上是兜底防 bug，真正会红的是黄金集。

---

## M2 · 形状扩展 ✅ 已完成（6/6）

按"出错代价从高到低"排序，先做最容易算错的。

| 小步 | 形状 | 对应规则 | 用例 | 状态 |
|---|---|---|---|---|
| 2.1 | 双时点对比 `delta`（同一 SELECT + `CASE WHEN` 分段聚合） | `R-COMP-001` | AQ-004 | ✅ **完成** |
| 2.2 | 每月 Top N（窗口函数 + 外层过滤） | `R-TOPN-001` | AQ-008 | ✅ **完成** |
| 2.3 | 受限双表 JOIN（`RelationDef` 驱动，≤2 表） | `R-TBL-001` | G-011~G-014（AQ-007 为单表反例） | ✅ **完成** |
| 2.4 | 显式报表分支（禁 JOIN、多月 `UNION ALL`） | `R-JOIN-001` | AQ-006 / G-015~G-018 | ✅ **完成** |
| 2.5 | 同口径整体占比（展示过滤不缩小分母） | `R-RATIO-001` | G-019~G-022 | ✅ **完成** |
| 2.6 | 严格机构值登记与独立等值检查 | `R-ORG-001` | G-023~G-026 | ✅ **完成** |

**验收**：M2.1~M2.6 各有手写黄金 SQL 和正反例；M2 验收时为 26/26 黄金用例（25 个形状标签）、991 项测试通过，8 条业务规则均有单测。

**规模纪律**：以完整的配置边界、黄金 SQL 和正反例验收为准，不为满足早期行数估计省略权限或失败检查。

### M2.1 落地记录（2026-11-20）

| 交付 | 位置 |
|---|---|
| 投影构造器 | `compiler/comparison.py::build_metric_projections`（接收已解析的指标 + 已校验时点，不接收 `Intent`） |
| 意图校验 | `compiler/comparison.py::resolve_comparison_points`（4 条显式报错，见下） |
| 新增错误码 | `COMPARISON_UNSUPPORTED` / `COMPARISON_POINT_COUNT` / `MULTI_POINT_WITHOUT_COMPARISON`（`intent`）+ `DELTA_NOT_ADDITIVE`（`type_check`） |
| 黄金 SQL | `eval/golden/G-008.sql`（贷款余额）/ `G-009.sql`（不良余额，两层嵌套 CASE） |
| 单测 | `tests/engine/test_compiler_comparison.py`（17） |
| 决策记录 | `DECISIONS.md` **ADR-0007** |

**四条越界都显式报错，一条都不许静默放过**：
`yoy`/`mom`/`rate` → `COMPARISON_UNSUPPORTED`；点数 ≠ 2 → `COMPARISON_POINT_COUNT`；
两个时点但 `comparison` 为空 → `MULTI_POINT_WITHOUT_COMPARISON`；
比率型指标（顶层不是 `SUM`）→ `DELTA_NOT_ADDITIVE`。

最后一条最值得记：**两个时点却没说怎么比，如果放过去，产出的 SQL 是把两个时点的余额加在一起**
—— 跑得通、不报错、数字还挺像。这类错没有任何一层会喊。

### M2.2 落地记录（2026-11-23）

| 交付 | 位置 |
|---|---|
| Top N 意图与月末解析、排名包装 | `compiler/topn.py::resolve_monthly_topn / wrap_monthly_topn` |
| 编译接线 | `compiler/__init__.py`：复用指标、维度、业务过滤与权限注入，再包装排名查询 |
| 黄金 SQL | `eval/golden/G-010.sql`，对应 AQ-008；共 10 条黄金用例、9 类形状 |
| 结果与边界验证 | `tests/engine/test_compiler_topn.py`：结构断言 + SQLite 内存执行 + 越界报错 |
| 门禁接线 | `scripts/golden.py` 向校验器传 `Intent`；反例验证遗漏排名时门禁会失败 |
| 决策记录 | `DECISIONS.md` **ADR-0008** |

**口径**：先按月末与主体编号聚合，再 `ROW_NUMBER() OVER (PARTITION BY 月末 ORDER BY 指标 DESC, 主体编号 ASC)`，
最后外层 `rn <= N`。只读区间内月末快照，不混入月中记录，不回退或补齐缺失月份；
业务与权限过滤在聚合、排名前生效。多维度时按维度组合排名，指标 NULL 排在有效值后。

**显式边界**：N 必须为正整数、必须指定排名维度与已解析时间；
与 comparison 或 report/union 分支混用均拒绝。当时把单时点全局 Top N 一并拒绝，
M5.5 才作为独立形状补上（ADR-0024）；配置加载不再把小数或布尔 N 静默转成整数。
`TOPN_INVALID_N / TOPN_UNSUPPORTED / TOPN_DIMENSION_REQUIRED / TOPN_TIME_UNSUPPORTED` 属于 `intent`；
输出列冲突报 `type_check/TOPN_OUTPUT_COLLISION`，时间缺失沿用 `TIME_UNRESOLVED`。

**验收结果**：281 项测试通过；黄金集 10/10；Ruff 检查通过。下一步是 **M2.3 多表 JOIN**。

### M2.3 落地记录（2026-11-23）

| 交付 | 位置 |
|---|---|
| 关系与来源绑定 | `compiler/sources.py`：有效依赖、两表上限、唯一关系、方向/基数与别名 |
| 物理列权限 | `compiler/permissions.py`：在外层包装前检查全部实际列引用 |
| 语义配置 | `LevelDef.table`（默认主表）、`RelationDef.cardinality`（默认 unknown） |
| 条件/公式接线 | `conditions.py` 按表绑定业务/行级策略；`metrics.py` 严格表达式解析与主表指标绑定 |
| 黄金 SQL | `G-011` INNER / `G-012` LEFT / `G-013` 两表过滤与权限 / `G-014` LEFT 右表空权限 |
| 黄金集配置 | 可选 `relations` 是用例级 L0 配置，严格加载、不可污染共用语义层 |
| 单测 | `test_compiler_join.py`（92 项）：结构、SQLite 结果与稳定错误码 |
| 决策 | ADR-0009；已确认设计和实施计划位于 `docs/superpowers/` |

**边界**：只支持从主事实表到唯一维表的一对一/多对一 INNER/LEFT，关联表只提供维度和过滤。
关系缺失、歧义、未知/不安全基数、三表、反向 LEFT、跨表度量及 delta/Top N/report/union 组合均显式拒绝。
基数是语义层声明，不等于检查过真实数据；测试用主键约束，并用无约束重复数据反例揭示金额放大。

**权限契约补齐**：未传 Scope 不限制，显式空 Scope 在 L3/L4 都拒绝。
列白名单约束指标、时间、维度、名称、过滤、JOIN 键与行策略列，单表也适用；
行策略按物理表绑定，未参与表的策略不引入额外表。LEFT 右表权限放 WHERE，不把无权金额重归为 NULL 分组。

**纠正用例对应**：AQ-007 是单表核销查询，不是 JOIN 正例，本次保持其语义不变。
**验收**：398 项测试通过，14/14 黄金用例通过（13 类形状），原 G-001~G-010 不变；Ruff 检查通过。
M2.3 验收时完成 3/6；其后的 M2.4 已完成，见下节。

---

### M2.4 落地记录（2026-11-23）

| 产出 | 位置与说明 |
|---|---|
| 来源元数据 | `semantic/report.py`：ReportDef 固定粒度、值列/月份列、显式分表；Catalog 可选 reports，不改明细公式 |
| 月份解析 | `compiler/report_time.py`：整月锚点/真实月末/完整区间，支持跨年闰年、排序去重，缺月不猜表 |
| 编译路径 | `compiler/reports.py`：直接投影，单月 SELECT、多月 UNION ALL、最终统一排序，Query 返回类型 |
| 条件与权限 | 共用精确码值谓词；逐分区表/列/行权限，不要求底层明细可见；独立别名保护 L4 |
| 黄金 SQL | G-015 AQ-006 单月；G-016 三个月 ALL；G-017 业务过滤与不同权限；G-018 保留空行策略分支 |
| 单测 | 元数据 30 项 + 时间 24 项 + 编译/SQLite 结果 98 项；原有报表路由负例更新为报表错误码 |
| 决策 | ADR-0010；已确认设计、实施计划在 `docs/superpowers/` |

**守住的边界**：请求维度必须等于报表粒度，预计算值不再次聚合、不乘 100；禁 JOIN、对比和 Top N。
任一分区缺配置、表不可见或引用列不可见整条失败，不回退明细、不丢月。
空行权限只使所属合法分支恒假且保留分支，不承诺每月有数据。

**验收**：562 项测试通过，18/18 黄金用例通过（17 类形状），原 G-001~G-014 SQL 不变；
10 条评测用例纪律、Ruff、变更文件格式、diff 与原演示/跟踪脚本通过。
SQLite 结果确认标准 LP03 = 0.140700（非逾期口径 0.128300）；三方言仅做 AST 渲染/回解析，不冒称外部数据库验收。
M2.4 验收时完成 4/6；其后的 M2.5 已完成，见下节。
L1 自然语言抽取和 L5 生产执行链未因此完成；本轮不自动提交实现。

---

### M2.5 落地记录（2026-11-23）

| 产出 | 位置与说明 |
|---|---|
| 意图 | `ShareSpec` / `Intent.share`，独立于 rate，严格加载且保留旧字段顺序 |
| 编译 | `compiler/share.py`：单表月末单维度 SUM，分组/整体/展示三层，别名隔离与物理列权限复用 |
| 分母边界 | 上下文与行策略在底层，业务拆分过滤在外层；整体只含可见数据，不随展示重新归一化 |
| 独立校验 | `validation/ratio.py`：R-RATIO-001，验证三层、空窗口、金额/NULLIF/时点、底层策略与提前过滤 |
| 黄金 SQL | G-019 普通占比、G-020 机构上下文+单产品、G-021 同列产品权限、G-022 空策略 |
| 专项测试 | 意图 17 + 编译/SQLite 104 + 独立手写 SQL 篡改 57 = 178 项 |
| 决策 | ADR-0011；已确认设计与实施计划在 `docs/superpowers/` |

**明确边界**：不与 JOIN、report/union、Top N、时点对比组合；已有比例、SUM DISTINCT、嵌套聚合拒绝。
分母 0/NULL 保留 NULL，空源/空权限/缺组不补行；非空 org 不能静默忽略，机构条件须明确放入 filters。
L4 不读取 L3 中间结果，不自动证明业务公式和码值映射正确，相关语义由独立黄金及 SQLite 真值验证。

**验收**：752 项测试、22/22 黄金用例（21 类形状）、10 条评测纪律、Ruff/格式/diff 和演示脚本通过；
G-001~G-018 SQL 保持不变。整数样本验证 300/1000=0.3，产品行权限收缩后为 300/400=0.75。
PostgreSQL/Oracle 仅 AST 渲染/回解析，不宣称外部数据库验收；没有调用模型或联网。
M2.5 验收时为 5/6；其后的 M2.6 已完成，见下节。L1/L5 不因此完成。

---

### M2.6 落地记录（2026-11-23）

| 产出 | 位置与说明 |
|---|---|
| 严格登记 | semantic/exact_values.py；标记、格式、候选冲突检查，别名/编码同空间，只 trim；普通 coded 不变 |
| 共用编译 | conditions.py 仅严格 eq/in，稳定原因错误；None/空 IN 不强制查登记，IN 不允许部分成功 |
| 上下文/权限 | 普通/报表不再静默丢弃 Intent.org；share 旧错误不变，Scope 不重译，默认机构口径不变 |
| 独立 L4 | policy.org_columns 冻结配置；org.py + org_sources.py 按物理身份与查询作用域追踪并检查所有匹配条件 |
| 来源边界 | 投影/CTE/UNION/星号保留保护，变形拒绝，歧义/相关/递归机构匹配保守拒绝；排名/数值统计不误报 |
| 黄金 SQL | G-023 简称；G-024 全称/编码 IN；G-025 上级 JOIN 与 Scope；G-026 别名、整体分母与两类行策略 |
| 专项测试 | 严格登记 46、编译/SQLite/方言 58、独立 L4 攻击/策略 123，共 227 项；另随黄金集增加 12 项门禁测试 |
| 决策 | ADR-0012；已确认设计与实施计划在 docs/superpowers/ |

**验收**：991 项测试、26/26 黄金用例（25 个形状标签）、10 条评测纪律、Ruff/变更格式/diff 通过；
demo_ask 与 trace_compile 可运行。独立样本 B001=100，代码前缀误得 300、名称前缀误得 600；
精确查询不得包含 B0019 或下辖 O001，AQ-002 与旧 G-001~G-022 原 SQL 不变。
新增四条黄金 SQL 在独立 SQLite 数据上验结果；PostgreSQL/Oracle 只验 AST 渲染/回解析及 L4。
本轮无模型、网络或外部数据库调用，不自动提交实现。M2 为 **6/6**，独立业务规则 **8 条**。
**后续**：M3.1～M3.4 离线闭环已交付，见下。

---

## M3 · Intent 抽取、澄清与只读执行 ✅ 已完成（4/4）

到这里才正式接入 question → Intent 的模型调用；编译与校验保持 0 次模型调用，CI 使用回放。

| 小步 | 内容 | 验收物 |
|---|---|---|
| 3.1 ✅ | 严格单轮 `question → Intent` 抽取（离线契约完成） | 20 条固定手写 cassette → 独立 Intent/明确错误；prompt ≤300 字精简目标未达 |
| 3.2 ✅ | 单轮槽位接线：缺时间/指标、多指标与 unresolved 受控请求明确 | 只问一个；技术错误透传；slots_complete 不代表可答，无真实候选歧义消解 |
| 3.3 ✅ | 存储接口/SQLite跨请求状态 + 单槽补答合并/重述/预算/CAS | 10组固定会话与独立进程恢复；续轮只补当前槽位，技术失败不推进 |
| 3.4 ✅ | L5 执行（SQLite 只读 + 行数上限 + 查询预算） | AQ-001 原题和跨进程补答均可离线返回数据 |

### M3.1 落地记录（2026-11-23）

- `understanding/`：稳定最小目录、严格 JSON/schema/日历与可表示性边界、单次注入调用；未知和缺失不补全。
- `tests/fixtures/intent_extraction/cases.yaml` + 20 份固定手写 cassette，分别编写响应/预期；
  provenance=handwritten_fixture，synthetic/handwritten-fixture，tokens=0；真实录制另放 recorded/intent_extraction。
- `demo_extract` 永远严格离线；`record_cassette` 接同一入口，坏响应落盘并返回失败；旧 demo_ask 保持固定桩。
- 新增 228 项，全量 1219 tests、26/26 黄金、10 条评测纪律、8 条业务规则；旧 G-001～G-026 与 AQ 原文件不改。
- 静态 system 1093 字符、业务目录 JSON 373 字符，20 条样本完整消息合计 1541～1558 字符（EX-001：1550）；
  **未达 ≤300 字精简目标**，不通过拆消息伪称达标，不作为 token 统计或真实模型质量/成本/延迟证据。
- ADR-0013 记录边界；当时 M3 为 1/4。后续 M3.2 见下，仍未接状态/执行/M4。

### M3.2 落地记录（2026-11-23）

- `clarify/preparation.py` 单次复用抽取，再调用两项显式必需槽位检查；新 PreparationResult/Clarification 冻结，集合为 tuple。
- 缺指标/时间仅问首项；unresolved 引用首片段且保留全部片段，不猜分类；多指标要求指定一个，不返回部分 Intent。
- slots_complete 只表示必需槽位不缺，未知名称/不支持形状/无权限仍由旧 L3/L4 处理；不写回任何默认值。
- `tests/fixtures/clarification/cases.yaml` 20 条独立手写预期，引用旧 cassette 不改键或响应；`demo_prepare` 严格离线。
- 新 CLI 的澄清正常退出 0，技术错误非零；旧 demo_extract/demo_ask/trace_compile/record_cassette 契约不改。
- 新增 95 项（核心 37、回放/集成 29、CLI 29），全量 1314 tests、26/26 黄金、10 条评测纪律、8 条业务规则保持。
- M3.1 prompt/协议与 20 份 cassette、旧黄金 SQL/AQ 原文件不改；原 prompt ≤300 字目标仍未达，不声称真实模型质量/成本/延迟验证。
- ADR-0014；当时M3为2/4，后续M3.3见下，尚未实现M3.4执行或M4。

### M3.3 落地记录（2026-11-24）

- `clarify/session/`：冻结快照/响应、严格JSON codec、SessionStore协议、内存/SQLite适配器、单槽补答协议与状态机。
- 只补缺失metric/time_range，其余条件保持；多指标/unresolved完整重述；默认最多两次追问，技术错误不推进、预算耗尽不猜值。
- owner/会话ID隔离，目录版本与摘要变化零模型调用要求重启；CAS保护版本更新，模型调用不承诺并发exactly-once。
- `demo_session start/reply/show`固定离线，可在不同进程恢复；SQLite仅存应用状态，不能标记L5业务执行完成。
- 10组独立手写会话清单、14份新固定cassette，旧20份EX/黄金SQL/AQ不改；新增161项，全量1475 tests、黄金26/26、10条评测纪律、8条规则保持。
- 新补答静态prompt717字符，9次固定补答的完整消息1398～1490字符；不是token测量，旧≤300字目标仍未达，不声称真实模型评测。
- ADR-0015；M3为3/4，下一步M3.4业务只读执行/行数上限；无真实模型、联网或外部数据库访问。

### M3.4 落地记录（2026-11-25）

- `query.py` 使用当次 Scope 将 M3.3 接到 L3/L4/L5；仅无校验问题的 SQL 放行，不修改旧校验契约。
- `execution.py` 按只读模式打开独立业务 SQLite，默认返回 100 行、查询预算 2 秒；不建库、不自动重试。
- `seed_sqlite_business` 保存 3 个账期、2 个机构的快照。`demo_query` 严格回放，AQ-001 返回 20210000 元，B001 仅返回 12660000 元；跨进程补答使用新的 Scope。
- 新增 32 项测试，全量 1507、黄金 26/26；未调用真实模型或外部数据库。M3 的离线验收完成。

### M4.1 落地记录（2026-11-25）

- `query.py` 仅将 `symbol_table/UNKNOWN_METRIC` 映射为 `UNANSWERABLE`，将 L3 的 `METRIC_OUT_OF_SCOPE`、`TABLE_NOT_IN_SCOPE`、`COLUMN_NOT_IN_SCOPE` 映射为 `OUT_OF_SCOPE`。
- 两类业务拒绝均返回固定中文消息、会话 ID 和版本，不携带 SQL、物理表列名或内部错误；拒绝不进入 L4/L5。澄清、空结果、校验失败和执行失败保留原契约。
- `demo_query --case EX-009` 可严格离线验证未知指标；新增 4 项测试，全量 1511、黄金 26/26、Ruff 通过。

### M4.2 落地记录（2026-11-25）

- 新增手写黄金 `G-027`～`G-029`，分别覆盖明细不良率、业务过滤与行策略下的不良率、报表单月产品过滤；`AQ-003` 获得黄金对照，`AQ-006` 继续由 `G-015` 覆盖。
- 新增 `G-030` 预期编译拒绝，黄金加载器严格支持 `expected_compile_error`，断言列权限缺失为 `scope/COLUMN_NOT_IN_SCOPE`，不伪造可执行 SQL。
- 黄金门禁从 26 条扩展到 30 条，覆盖 28 种形状标签；评测集交叉覆盖为 8/10。新增 14 项测试，全量 1525、黄金 30/30、Ruff 通过；未调用真实模型或外部数据库。

### M4.3/M4.4 落地记录（2026-11-25）

- 新增 `scripts/evaluate.py`，统一运行抽取 20 条、澄清 20 条、黄金 30 条和 AQ-001 本地 SQLite 端到端样本，共 71 条固定回放评测。
- 输出 `eval/report.json` 与 `eval/report.md`，记录每套通过率、模型回放调用数、耗时、最终状态和覆盖率；报告明确 `replay`、无真实模型、无外部数据库。
- 失败按 `understanding`、`clarification`、`semantic`、`scope`、`compiler`、`validation`、`execution` 等稳定阶段归因；本次 71/71 通过，失败归因表为空。
- 新增 3 项报告测试，全量 1528、黄金 30/30、Ruff 通过。M4 离线门禁、报告和归因完成；真实模型质量评测仍未完成。

---

## M4 · 门禁 + 评测 + 结论 ✅ 离线部分已完成（4/4）

各小步的落地记录在上文 M3.4 之后；真实模型质量评测未做，M0～M4 的离线里程碑到此全部完成。

| 小步 | 内容 | 验收物 |
|---|---|---|
| 4.1 ✅ | 可答性判定（语义层显式存在性，不用向量距离） | 未登记指标 → `UNANSWERABLE`；无权限 → `OUT_OF_SCOPE` |
| 4.2 ✅ | 黄金集扩到 30 条（覆盖 7 种形状 × 口径陷阱） | `eval/golden` 30 条，30/30；评测集覆盖 8/10 |
| 4.3 ✅ | 评测脚本 + 报告（通过率 / 模型调用数 / 回放耗时 / 覆盖率） | `scripts.evaluate` 生成 `eval/report.json` 与 `eval/report.md`（机器产物，不提交），71/71 |
| 4.4 ✅ | **失败归因**：每条错答标注属于哪一类 | 报告中的稳定阶段/错误码归因表 |

**4.4 是项目的核心产出。** 没做这一步，前面所有代码都只是 demo。

---

## M5 · 真实模型基线 ✅ 基线已运行（2026-11-27，M5.1）

| 小步 | 内容 | 验收物 |
|---|---|---|
| 5.1 | 真实模型基线：DeepSeek `deepseek-flash`、关闭思考、20 抽取 + 10 AQ、每题 3 次 | `scripts/evaluate_real.py` + `scripts/call_recorder.py` + `scripts/judging.py`；`eval/real/<run_id>/` 四份报告 |

**M5.1 落地记录（2026-11-27）**

| 交付 | 位置 |
|---|---|
| T0 关闭思考模式 | `app/config.py`、`app/llm/real.py`、`app/llm/factory.py`、`.env.example`；7 项测试 |
| T1 共享判定 | `scripts/judging.py`、`scripts/evaluate.py`；26 项测试，离线 71/71 |
| T2 记录器与预算 | `scripts/call_recorder.py`；7 项测试 |
| T3 运行器与报告 | `scripts/evaluate_real.py`；11 项测试，输出 `report.json`、`report.md`、`calls.jsonl`、`review.md` |
| T4 文档与 PR | 本节、`EVALUATION.md`、`GLOSSARY.md`、`README.md`、`AGENTS.md`、`CONTEXT.md`；PR #1 已 squash 合并为 `5aded78` |
| T5 冒烟 | 2026-11-27：EX-001 单次；接口和格式正常，模型把“截至2026年4月末”放进了 `unresolved`；未改 prompt |
| T6 全量 | 正式基线 run_id `20261127T064047Z-e239b55`：30 题 × 3 次，90 次调用、67,764 token |
| T7 归因 | 61 次失败全部在抽取/澄清；42 次 unresolved 格式、19 次时间/指标缺失；无 compiler/validation/execution/transport 失败 |
| M5.2 测量口径 | 2026-11-27：AQ-006 显式报表、AQ-008 显式 1–4 月、AQ-007 标为 excluded；SQLite 补 202604 报表表；运行器单列排除题 |

**验收状态**：运行器实现完成；前置检查、预算/连续 `transport` 中止、黄金对照、密钥不落盘与 `eval/real/` 忽略已验证。
正式基线（run `20261127T064047Z-e239b55`）抽取全对 30%、多数 35%、尝试 35%；执行全对 20%、多数 30%、尝试 26.67%；
不稳定题 EX-007、EX-010、AQ-005。T6 暴露的两个判定 bug 已由 PR #2（`e239b55`）修正。
**M5.2 测量口径修正**：全量 1587 项测试、离线 71/71；round 1 基线中 AQ-006/007/008 不可直接与后续轮次比较，round 2 未运行。
**EX-004 测量修正记录（2026-11-27）**：经人工确认，将抽取预期与手写 cassette 的 delta 时点统一为当前五月末、基准四月末，消息键和生产逻辑不变；新增独立候选正反判定及严格回放到 SQLite 的数值断言，4 项测试先失败再通过。保留 round 1 的原始报告与当时汇总；EX-004 的旧通过不能证明差值方向正确，无 compiler 阶段失败也不保证全部 SQL 业务语义正确。后续直接跨轮比较除 AQ-006/007/008 外再排除 EX-004，仍保留它参与 round 2。设计与实施见 [Spec](superpowers/specs/2026-11-27-ex004-delta-measurement-design.md) / [Plan](superpowers/plans/2026-11-27-ex004-delta-measurement-plan.md)，当前交付状态与验证结果见 `CONTEXT.md`。

**未完成/下一步**：收口 L1 契约，建设自研语义治理核心和最小 UI，再接入会话、双路由、ReAct、Tools、MCP；真实用户准确率和自由 SQL 对照仍未验证。

---

## M5.5 · 收口路由 A 与项目边界

- 记录已确认的独立运行方向（ADR-0019）和业务口径（见 `CONTEXT.md`）。保留 v7 和既有报告作为历史基线。
- ✅ 同句年份继承（2026-12-01，ADR-0021）：确定性后处理，提示词未改；单测 + `eval/blind/year_inheritance_v1.yaml` 10 条独立用例。真实模型复测仍待人工执行。
- ✅ 指标别名（2026-12-01，ADR-0022）：“贷款”→“贷款余额”、“不良率”→“不良贷款率”在语义层精确登记；编译等价测试 + `eval/blind/metric_alias_v1.yaml` 5 条独立用例。
- ✅ 带后缀的未知维度（2026-12-01，ADR-0023）：“按 X 分类”的 X 由确定性层交还 dimensions；“按 X 口径”保持澄清；`eval/blind/unknown_dimension_v1.yaml` 6 条独立用例。
- ✅ 单时点全局 Top N（2026-12-01，ADR-0024）：`top_n_grain` 为空即全局形状，同层排序截断（无窗口/无子查询）；
  只接受单一月末或日时点，权限与业务过滤在排名前生效。交付 `eval/golden/G-031.sql`（含行级权限）、
  结果测试、权限负例和 L4 新增的 `TOPN_MISSING_LIMIT / TOPN_MISSING_ORDER`；提示词与 cassette 未改。
- 报表仍遵循 ADR-0010 的固定粒度契约；报表请求不带 `产品` 维度的 `REPORT_GRAIN_MISMATCH` 尚未处理。

**验收**：既有黄金与离线回归无退化。真实模型验证区分既有可比子集和新增用例，已用于迭代的盲测题转为回归参考。

---

## M6 · 自研最小语义治理核心

1. 建立目录与语义数据库。开发阶段使用 `catalog.sqlite`，保存数据源、物理表/列/键、关系证据、指标、维度、码值、关系、报表、草稿、校验运行和发布版本。
2. 建立应用与审计数据库边界。开发阶段使用 `app.sqlite`，为会话、消息、状态、上下文、工具调用和查询运行预留持久化契约。现有澄清 SQLite 存储迁移时保留 CAS 和版本检查行为。
3. 将 `bank_mini` 导入为等价数据库 fixture，并提供严格 YAML import/export。YAML 用于 fixture、离线回归、审查、备份和回滚，不作为聊天和发布的主存储。
4. 在单一演示业务库上建立物理目录。登记指标公式、来源、单位、粒度和可加总性，维度和口径，精确别名和码值，单跳关系和报表粒度。
5. 实现草稿、确定性语义校验、发布和回滚。校验检查来源绑定、同名歧义、关系方向、基数、JOIN 扩行风险和影响范围。

### 实施批次与检查点（2026-12-01 确认）

原则：批次 1–3 是**搬迁**，唯一判据是与现有硬编码目录等价；批次 4–5 才是**治理**。
先搬迁后治理，因为等价性红了容易归因，而状态机的错很难。

| 批 | 内容 | 检查点（红了就是做错了） | 状态 |
|---|---|---|---|
| 1 | `catalog.sqlite` 语义资产表 + `SqliteSemanticRepository.publish/load` | 建库幂等可重跑；`load(revision)` 与 `bank_mini.semantic_catalog()` 整份相等**且逐命名空间比顺序**；同一 Intent 编译出同一 SQL；写入中途失败不留半份 revision；篡改行被内容哈希抓住 | ✅ 2026-12-01，ADR-0025 |
| 2 | 严格 YAML import/export | DB→YAML→DB 往返后目录仍等价；未知键/坏类型拒绝（沿用 `_reject_unknown_keys` 纪律） | ✅ 2026-12-01，ADR-0026 |
| 3 | 物理目录（data_source / table / column / key / relation_evidence），校验 `Catalog` 由它构建 | 现有全部 L4 测试无退化；`catalog_from_db` 与 `validation_catalog()` 等价；两份目录保持逻辑分离 | ✅ 2026-12-01，ADR-0027 |
| 4 | 草稿 + 确定性语义校验 + 发布/回滚状态机 | 无效草稿发布失败**且当前版本不变**；回滚后同业务库同 Scope 复现旧结果；指定 revision 可重建同一 catalog | ✅ 2026-12-01，ADR-0028 |
| 5 | `catalog_revision` 接线到 `QueryService`，`app.sqlite` 的 query_run / audit_event | 会话重启可恢复；查询绑定版本；版本或内容摘要变化仍触发 `restart_required`（既有测试保持）；`bank_mini` 改为薄封装且 33 个调用点签名不变 | ✅ 2026-12-01，ADR-0029 |

**M6 五批全部完成。** `bank_mini` 的处理方式经用户确认调整为“保持纯内存 fixture + 新增 `loading.py` 运行时路径”，
23 个测试文件零改动；运行时目录由 `load_runtime_catalogs` 一次取齐并绑定同一版本。`evaluate_real` 仍走 fixture，接线留待人工复测。

关键约束：编译器与校验器不直接查持久化表，只读内存中的不可变 `SemanticCatalog`（ADR-0020 第 6 条）——
所以 M6 换的是**来源**，L1–L5 一行不用改（已验证：`app/` 内部零依赖 `bank_mini`）。

**验收**：等价迁移保持既有黄金与离线用例通过。新增一项指标或关系可用本地配置完成发布并在路由 A 出数。无效草稿发布失败且保持原版本。回滚后能在同一业务库和 Scope 下复现旧查询结果。指定 `catalog_revision` 可重建相同 `SemanticCatalog`。

---

## M7a · HTTP、聊天与会话

- 提供 `POST /ask` 和聊天页，支持新建、列表、切换、恢复会话，展示澄清、结果和语义版本。
- 复用现有澄清状态和 CAS，扩展消息存储与结构化上下文。审计记录当次版本、路由和结果摘要，按权限展示可公开信息。
- `Scope` 来自可信调用方的当次请求。业务查询走只读执行层。单一目标方言的额外验证见 ADR-0006。

**验收**：浏览器中完成一次提问、跨请求补答和出数，重开会话可恢复。隔离和权限负例有测试。

**批次 1：聊天线程与消息存储（✅ 已完成，见 ADR-0030）**

- ✅ 两层模型：`app/engine/chat.py` 新增 `chat_thread` 与 `chat_message`，一个线程容纳多次提问，每次提问在线程下创建一个现有澄清会话。**澄清状态机、codec、CAS 和 23 个测试文件一行未改**。
- ✅ 线程列表、标题、消息顺序与关联（`session_id` / `run_id`），把“对话 - 澄清 - 出数”串成可查的链。
- ✅ **消息不存结果数据行**，只存问题原文、澄清问句和结果摘要；理由与审计库相同（ADR-0029）。
- ✅ owner 隔离：跨 owner 的读/写/改名与“真的不存在”**同码同文案**，有参数化测试断言两者不可区分。
- ✅ 活跃排序用全局单调的 `message_id` 而不是时间戳（Windows 时钟精度约 1ms，微秒位不可靠）。
- ✅ 顺手修了一个跨批次缺陷：审计与聊天共用 `app.sqlite` 的 `meta` 表，原本两边都写 `schema_version`，现改为带模块前缀的 key 并有共存测试。
- 检查点：✅ 新增 25 项（`test_chat.py`）；全量 1837 passed，既有 1812 项零退化。本批只交付存储层，HTTP 与聊天页在批次 2/3。

**批次 2：principal → Scope 与 HTTP 边界（✅ 已完成，见 ADR-0031）**

- ✅ `app/engine/principals.py`：服务端固定 principal 映射，请求只带 `X-Principal` 头，`AskRequest` 里**没有 Scope 字段**。owner_key 唯一性在构造时校验；`public_view()` 不含 Scope。不做登录/RBAC，**不是公网身份边界**。
- ✅ `app/api/`：`create_app` 工厂（依赖显式注入、无全局单例）+ `POST /api/ask`、线程新建/列表/消息历史、`GET /api/principals`。新提问与补答共用一个入口，补答走现有 `QueryService.reply` 与 CAS。
- ✅ 统一错误契约：401/404/409/400/422/503/504/500 按各层**实际抛出的码**映射；业务拒答走 200；422 不回传 SQL 原文与 `problem.render()`；未识别异常一律 500 + 通用文案。
- ✅ 权限负例：未知/缺失 principal、跨 principal 拿他人线程（与不存在同码同体）、无可见表 principal 被拒、**客户端在请求体里伪造 Scope 无效**、分行行策略真的改变金额。
- ✅ 最小留存字节级断言：`app.sqlite` 里不含物理列名、权限值和 SELECT；列名与数据行只在当次响应里返回。
- ✅ 补答隔离：`session_id` 必须属于该线程，否则可以把 A 线程的补答写进 B 线程；不属于时报 404。
- 检查点：✅ 新增 34 项（`test_api.py`）；全量 1871 passed，既有 1837 项零退化。
- ✅ 跨请求补答正例已补（批次 3）：选 SS-002（问“2026年4月末”缺指标 → 补答“贷款余额”），它无机构过滤，不碰 minimal 库没有的 dim_org；SS-001 带渝北过滤会 JOIN 维表，执行不了。
- ✅ `intent` 类编译失败只透传 422，映射成澄清/拒答属 M8，本批未改。

**批次 3：最小聊天页与浏览器验收（✅ 已完成，见 ADR-0032）**

- ✅ `app/api/static/index.html`：单文件 HTML + 原生 `fetch`，FastAPI 直接返回，**不引入 node、构建步骤或 CDN**。消息与表格用 DOM API + `textContent` 构建，不拼 `innerHTML`。
- ✅ `scripts/serve.py`：`build_app` 装配四个分文件的库 + `uvicorn` 启动，默认只监听 127.0.0.1。默认**回放演示**，不调真实模型、不需密钥。
- ✅ `CassetteChain` 组合多份严格回放（start 与 reply 分录在不同文件），不用 `strict=False` 回落以免写脏 cassette；有测试断言三份 cassette 字节不变。
- ✅ 新增 `GET /api/sessions/{id}`（走已有 `show`，零模型调用，不返回 Intent），让重开线程后能取回 `version` **继续补答**，而不只是看历史。
- ✅ `LLMError` → 503 `MODEL_UNAVAILABLE` + 固定文案；`ReplayMiss` 带着 prompt 与业务目录，有测试断言响应里不含 cassette、dimensions 与堆栈。
- ✅ **浏览器人工验收通过**：用户在预览里走完七步（加载、直接出数、澄清、跨请求补答出数、刷新后恢复历史、切换调用方后会话隔离、未录问题报错），全部符合预期。
- 检查点：✅ 新增 15 项（`test_serve.py`）+ 批次 2 补答正例 2 项；全量 1886 passed，ruff 全绿。
- 边界：页面没有自动化浏览器测试（不引入浏览器驱动依赖），人工验收不进 CI，**改页面后需重新人工走一遍**；回放只答固定题目，接真实模型是需要密钥的人工步骤。

**M7a 三批全部完成**：聊天存储（两层线程/消息）→ principal → Scope 与 HTTP 边界 → 单文件聊天页与浏览器验收。澄清状态机、codec、CAS、编译器与校验器全程一行未改；L2–L5 的确定性边界与“SQL 只在 L3 生成”保持不变。下一步进 M7b（语义配置页面与实验基线）。

---

## M7b · 语义配置页面与实验基线

- 语义配置页覆盖指标、维度、表关系、别名和码值。接入 M6 的草稿校验、版本差异、发布和回滚。
- 自由 SQL 对照单独交付。使用隔离的合成数据、同题和人工结果预期，冻结语义版本、数据和评测配置。盲测抽取集只有在另有人工结果或拒答预期时才适合执行对照。

**验收**：从页面提交、校验、发布一项语义改动，聊天页以新版本出数，回滚可复现旧结果。对照报告分别记录正确性、覆盖和权限结果，作为 ADR-0017 后续决策的证据。

本轮只做**配置页闭环**（已定）；自由 SQL 对照实验基线另开一轮，不与配置页混在一批。

**批次 1：治理权限、版本差异与治理端点（✅ 已完成，见 ADR-0033）**

- ✅ `Principal.can_govern`：治理权限与查询权限分开，演示域只有总行能治理。已识别但无权 403，未识别 401；读侧（目录/版本/差异/草稿）同样要治理权限。
- ✅ **权限在 middleware 里先拦**：FastAPI 先校验 body 再进路由，只在路由查权限会让未授权者用非法 body 得到 400 而非 403（泄露参数形状）。参数化测试盖住九个端点。
- ✅ `app/engine/semantic/diff.py`：逐命名空间比文档，**顺序变化单独报**；relations 用连接四元组标识；重复标识一律报错。**交叉验证：diff 说语义相同当且仅当 content_hash 相同**。
- ✅ `app/api/governance.py`：目录/版本列表/差异/草稿 CRUD/校验/发布/回滚 九个端点，治理逻辑全部复用 M6，只新增 `load_draft_document`。
- ✅ **发布/回滚后换整个 `QueryService` 实例**（只换 semantic），查询侧读 `app.state`；旧会话由澄清层自己给 `restart_required`，治理端点不改会话。
- ✅ 错误契约补全：`REVISION_IMMUTABLE` 409、`CONTENT_MISMATCH` 500（库损坏）、`VALIDATION_FAILED` 422 带问题清单、`ApiError.path` 供页面定位。
- ✅ **端到端验收（HTTP 层）**：提交草稿 → 校验 → 发布后聊天侧金额真的翻倍 → 回滚复现旧值 → 旧会话续轮得 restart_required；发布失败时当前版本不动。
- 检查点：✅ 新增 49 项（`test_diff.py` 17 + `test_api_governance.py` 30 + principal 2）；全量 1935 passed，ruff 全绿。

**批次 2 · 语义配置页与浏览器验收（✅ 已完成）**

- `app/api/static/governance.html` 提供整份 JSON 文档编辑、草稿保存与读取、问题定位、版本差异、发布和回滚。聊天页按 `can_govern` 显示入口，治理接口继续由服务端门禁校验。
- 页面发布请求带上已校验的内容哈希，草稿内容变化时返回 `DRAFT_CHANGED`，当前发布版本保持原值。单进程内草稿和版本写入串行，问数服务和版本号同步切换。
- Chrome 验收通过，用户于 2026-12-02 在浏览器手动复验通过。将贷款余额公式乘 2 后，聊天页结果由 20,210,000 元变为 40,420,000 元，回滚后恢复为 20,210,000 元。同时核验了无效公式定位和分行调用方的入口隐藏与访问拒绝。HTTP 回归也覆盖了重启后保留发布或回滚版本与用户草稿。
- 检查点为 1938 项测试通过，黄金集 31/31，Ruff 检查与格式检查通过。

**自由 SQL 对照实验**

- 离线评测器以同一批 6 个样本比较编译器回放和手写 SQL 候选。样本包含金额、分行范围、无权限、缺时点和未知指标。使用每个调用方各自的合成 SQLite 数据副本。
- 离线与真实模型同题对照均已验收。2026-12-02 的 `deepseek-flash` 真实运行完成 12 次调用，两组各匹配 6/6。逐题归因与实验范围见 `CONTEXT.md` 的真实模型评测记录。

---

## M8 · 确定性分流、Tools 与 ReAct

- 由 L2 确定性选择编译、受控 ReAct、澄清或拒答。为两条路由固定同一语义版本和当次 Scope。
- 实现结构化工具和有预算的 ReAct 循环。首版探索已发布语义和候选 Intent，由编译器生成 SQL，经 L4 和 L5 出数。
- 保存可回放的工具轨迹，分别评测各路由的结果、拒答和工具行为。

**验收**：分别演示确定性查询和有工具调用的长尾查询。覆盖歧义、越权、超时和预算用尽，模型无法绕过服务端边界。

**第一批 · L2 确定性分流（✅ 已完成）**

- 已登记的编译失败按阶段和错误码进入重述、拒答或 Agent 候选。重述通过原会话的 CAS 写入，耗用现有预算，续问可回到正常出数链路。
- `JOIN_SHAPE_UNSUPPORTED` 是首个 Agent 候选，当前拒答并审计原因。专项回归覆盖缺排名主体、HTTP 重述后出数、追问耗尽及跨表无权限。

**第二批 · 结构化工具（✅ 已完成）**

- `QueryTools` 提供语义查找、候选 Intent 检查、只读执行和澄清提议，绑定同一次语义快照及 `Scope`。
- 验证分行和总行在同一个合成业务库中查得各自口径，列和表权限能阻止执行，独立校验失败时执行器未被调用。工具观察值可供下一批 ReAct 循环使用。

**第三批 · ReAct 循环与轨迹回放（✅ 离线已验收）**

- Python 循环接入已登记的 Agent 路由，默认预算为 6 次模型调用和 20 秒。工具成功出数后立即返回，澄清进入原会话的预算与 CAS 流程。
- `uv run python -m scripts.demo_agent` 回放一次抽取误判后的查询。工具依次查找机构维度、检查候选、执行并返回两条排名结果。测试覆盖重复回放、越权、澄清、超时和预算耗尽。

---

## M9 · MCP 与完整演示

将稳定 Tools 通过受控 MCP 适配器暴露给外部客户端，复用服务端参数校验、权限和执行链。保留本地可重复的演示配置。

**验收**：从业务目录和语义配置开始，完成发布、聊天会话、双路由出数、结果审计和一次 MCP 调用。整条链路可在没有 `auto-ontology` 服务、库或导出物的环境运行。

`uv run python -m scripts.demo_full` 用临时 SQLite 演示库跑通上述流程。两条聊天路由共享初始版本，通过治理接口发布新版本后，聊天与独立 MCP 客户端读取同一新口径。输出保留查询结果和相应的审计摘要。

---

## 里程碑与项目问题的对应

| 问题 | 什么时候能答 |
|---|---|
| 把 SQL 从模型手里拿走，准确率能提高多少？ | **M7b 对照**，M4 和 M5 提供路由 A 的历史证据 |
| 哪些规则可以代码化，哪些只能留 prompt？ | **M2**（8 条规则的边界就是答案） |
| 问数需要几次模型调用？ | **M3**（编译路径 0 次，理解路径 1 次） |
| "答不了"和"没权限"能分开告诉用户吗？ | **M4.1** |
| 什么时候该把问题交给模型（agent），什么时候交给编译器？ | **M7b 基线 + M8 路由**（ADR-0017） |
| 如何建立、发布并共享语义层？ | **M6 / M7b / M8**（ADR-0019） |

---

## 明确挂起（不在任何里程碑里）

当前项目范围见 `AGENTS.md`。以下能力需要单独决定：

- 面向商业产品的完整前端与复杂交互
- 用户 / 角色 / 认证系统 / RBAC 表（身份 → `Scope` 映射除外）
- 通用本体平台、场景管理与知识库管理
- 多数据源连接器（目标库单一方言除外）
- 归因分析、图表、指标卡、导出
- 向量检索与重排（ADR-0002 已论证：先量出纯规则能到多少，再决定）

## B · 控制平面统一（✅ 已关闭：B-1～B-5 落地，多租户 tenant 模型经用户决策不做）

**目标**：让控制面成为平台装配、资源归属、发布元数据和运行索引的唯一事实入口，同时保留业务数据与高敏感/高频运行数据的适当存储边界。

### B-1 · 显式装配边界（✅ 已完成）

- `build_registered_app` 必须显式注入 `SqliteControlRepository`。
- `scripts.serve.main` 从 `--control-db` 创建并传入同一控制仓储；数据源和扫描路由继续复用它。
- 缺少控制仓储会立即失败，不会偷偷创建或使用 `build/control.sqlite`。
- 回归覆盖控制库隔离和注册表启动路径。

**验收**：`tests/engine/test_serve_registry.py` 全部通过；注册域启动、数据源注册和扫描使用同一控制库。

### B-2 · 控制面资源模型（✅ 已关闭：workspace/成员归属已落地；多租户 tenant 模型经用户 2026-12-31 明确决策不做，运行与审计索引按 `StorageLayout` 只读访问各域库）

定义租户、工作区、资源归属、数据源、语义资产、发布版本、查询运行和审计索引之间的稳定 ID 与外键，不先引入登录系统。覆盖初始化、重复执行、升级和失败恢复。

### B-3 · 统一迁移与存储配置（✅ 已完成）

把控制库 schema 从“启动时建表”升级为可记录版本的 migration runner；应用、语义、会话存储明确由控制面记录的 storage layout 装配，保留逐步迁移兼容层。

**完成说明**：控制库 migration runner 已落地（B-5 改为单事务 DDL）；运行库组件级迁移账本 `component_migration` 与共享 runner 覆盖目录库（语义/物理/治理）、应用库（chat/audit）和会话库，保留原 `meta` 版本键并兼容旧库回填；`GET /api/control/runtime-migrations` 按 `StorageLayout` 只读汇报迁移状态（ADR-0052）。按 ADR-0048 不合并各数据库文件。

### B-4 · 控制面 HTTP 契约（✅ 已完成）

为工作区、资源、运行状态和迁移状态提供最小 API，所有读取和变更都做服务端归属校验并留审计摘要。

**完成说明**：工作区、成员、成员启停、布局、迁移、数据源、控制面审计摘要与运行库迁移状态端点均已落地（写变更同事务留审计摘要，ADR-0051）；跨域查询运行状态由 `GET /api/control/query-runs` 按 `StorageLayout` 以 `mode=ro` 只读聚合各域 `app.sqlite` 的 `query_run`（`domain_id` 可选、`limit` 1..200、`govern` + middleware 先拦，只返回脱敏统计与非敏感最近运行字段），刻意采用只读汇总而非向控制库双写，不给问数热路径加写放大。

### B-5 · 失败恢复验收（✅ 已完成）

模拟中途失败、重复执行、旧版本升级、控制库损坏和回滚，验证服务不会切换到错误资源或静默回退。

**验收**：`tests/engine/test_control_recovery.py` 覆盖真实 v1 结构升级中途失败后 DDL/版本记录整体回滚并可重试、重复初始化幂等、非控制库与未知 schema 版本在 DDL 前拒绝、控制库字节损坏或行内容损坏时拒绝回退默认银行库、扫描任务与差异单事务写入且 apply 写入 layout 指定目录库并可在标记失败后重试、语义发布/回滚中途失败不切指针且恢复重试成功。修复了 fresh/v1/v2 初始化漏记 migration 4、`_registered_domain` 吞掉存储错误静默回退、扫描孤儿成功任务等问题。


## B-2 - Workspace ownership (first slice complete)

The control store now has a workspace resource and DomainRecord.workspace_id. Control schema v1 migrates to v2; legacy domains are assigned to the default workspace. Unknown workspaces are rejected on domain write. Authentication and membership remain in phase C.

Acceptance: initialization is idempotent, v1-to-v2 migration is covered, default workspace compatibility is covered, and unknown workspace writes fail closed.

## B-3 - Control migration runner (first slice complete)

The control repository now records applied schema migrations in schema_migration. Initialization and the v1-to-v2 workspace upgrade are idempotent; repeated startup does not duplicate migration records.

The next B-3 slice is storage layout configuration for catalog, application and session stores.


## B-3 - Storage layout contract (second slice complete)

Added `StorageLayout` as the explicit control-plane contract for catalog, application, session and business stores. Registered-domain assembly validates and uses this layout; collisions fail closed.

The next slice is to persist layout snapshots and add a control-plane HTTP read contract.


## B-3 - Persisted storage layout (third slice complete)

StorageLayout is now persisted in the control store. Registered-domain startup reads the layout snapshot, creates a compatibility snapshot for legacy domains, and rejects collisions before runtime assembly.

The next slice is a minimal control-plane HTTP read/write contract for workspaces, layouts and migrations.


## B-4 - Control-plane HTTP contract (first slice complete)

Added minimal HTTP reads/writes for migration history and workspaces, reusing the existing governance permission boundary. Layout reads are available through the same control-plane namespace.

Next: C workspace membership and trusted identity authorization.


## C-1 - Workspace members (first slice complete)

Added persisted workspace members and role validation, plus minimal control-plane HTTP list/create endpoints. Existing query Scope behavior is unchanged.

Next: trusted identity to workspace membership binding and resource authorization.


## C-2 - Deterministic workspace authorization (first slice complete)

Added reusable repository authorization for workspace members and minimum roles. Disabled members and insufficient roles fail closed with stable control errors.

Next: trusted identity binding at the API boundary.


## C-3 - Workspace authorization API (first slice complete)

Added a deterministic API entry point for minimum workspace roles, reusing persisted members and stable 403 errors.

Next: trusted identity binding and resource-level authorization.


## C-4 - Domain resource authorization (first slice complete)

Added deterministic authorization linking workspace members to domain resources, with cross-workspace access denied as NOT_FOUND.

Next: trusted identity binding and query/resource authorization integration.


## C-5 - Workspace-scoped resource listing (first slice complete)

Added a workspace member-scoped domain listing endpoint with non-enumerable cross-workspace boundaries and metadata-only responses.

Next: trusted identity binding and applying workspace authorization to all control-plane resources.


## C-6 - Workspace-scoped datasource listing (first slice complete)

Added member-authorized datasource metadata listing with secret-safe public responses.


## C-7 - Server-derived workspace identity (first slice complete)

Added a control-plane endpoint that derives workspace membership from the server-side principal identity, avoiding client-declared subject ownership.


## C-8 - Member-managed workspace writes (first slice complete)

Added owner enforcement for workspace member writes, with a narrowly scoped first-member bootstrap for the trusted local demo principal.


## C-9 - Datasource resource authorization (first slice complete)

Connected datasource resource operations to workspace membership and minimum roles while preserving the local demo compatibility path.


## C-10 - Scan resource authorization (first slice complete)

Connected scan job creation, reading and application to workspace member roles while preserving the local demo compatibility path.


## C-11 - Server-derived resource lists (first slice complete)

Added principal-derived domain and datasource listing endpoints to reduce client-declared ownership.


## C-12 - Member disablement (first slice complete)

Added persisted member enable/disable control and immediate access revocation without deleting membership history.


## C-13 - Trusted identity adapter (first slice complete)

Extracted the fixed `X-Principal` lookup into an `IdentityProvider` that outputs subject id, workspace memberships with roles and the query principal carrying the per-request Scope. The local development adapter keeps the existing demo behaviour; identities without a query principal fail closed. All HTTP boundaries, including datasources, scans and local exploration, resolve identity through the provider, and the subject used for authorization is server-derived.

Next: a real token-backed adapter (JWT/OIDC) behind the same protocol, and binding query Scope to workspace membership instead of the local principal set.

## C-14 - JWT identity and member-bound Scope (first slice complete)

Added `JwtIdentityProvider` (offline JWT verification only; never grants Scope, never trusts token roles, `jwks_url` explicitly unsupported) and `MemberBoundIdentityProvider` / `MemberScopeBinder`, which bind query Scope and governance permission to live workspace membership plus server-side role and scope-profile mappings. `scripts.serve` supports opt-in `--identity-mode jwt-member` (default remains `local`). See ADR-0049.

## B-5 - Failure recovery acceptance (complete)

Control-store initialization/migration now runs inside an explicit `BEGIN IMMEDIATE` transaction (no `executescript` implicit commit), checks schema version and non-empty non-control files before any DDL, and consistently records migrations 2/3/4 idempotently. `scripts.serve` falls back to built-in hardcoded paths only when a healthy control store has no matching domain (`NOT_FOUND`); storage errors, unsupported versions or corrupt rows fail startup cleanly without seeding default files. Scan job + diffs are committed atomically via `create_scan_with_diffs`, and scan diff/apply use the persisted `StorageLayout.catalog_store`. Cross-database scan apply remains two ordered transactions (atomic physical snapshot write, then `applied_at` marker), recoverable by idempotent retry. Acceptance in `tests/engine/test_control_recovery.py`. Control schema later advanced to v5 with migration 5 recorded by the same runner.

## B-3 / B-4 / C-14 follow-up - Component migrations, control audit, owner-only member-state and JWT UI

- B-3 closed: shared `app/engine/migration.py` runner (`component_migration` per-component ledger in each runtime DB, explicit transaction DDL, legacy `meta` keys preserved and backfilled) plus read-only `GET /api/control/runtime-migrations` backed by `StorageLayout`. Database files are not merged. See ADR-0052.
- B-4 audit slice: control schema v5 adds `control_audit_log` written in the same transaction as workspace/member/member-state/layout/datasource repository mutations (optional `audit=` parameter). `NewControlAudit` enforces a non-sensitive whitelist (no DSN/Scope/SQL/token keys); actor is always server-derived `subject_id`. Read via governed `GET /api/control/audit-summaries`. See ADR-0051.
- `POST /api/control/member-state/...` tightened to strict workspace `owner` membership (no empty-workspace bootstrap on member-state, guarded by middleware before `enabled` bool validation). Local `head-office` must be an owner member of the workspace to toggle member state. See ADR-0050.
- JWT frontend entry: identity adapters expose `frontend_auth_mode` (`local` / `jwt`) surfaced on `/api/demo`. Chat page shows a masked token input in `jwt` mode (stored only in `sessionStorage` key `wenshu.jwtToken`, verified via `/api/control/me/identity` and `/api/threads` before persisting, clearable) and sends `Authorization: Bearer` via pure `buildAuthHeaders` (never mixes `X-Principal` in jwt mode, never leaks token in local mode). Other pages attach Bearer from `sessionStorage` when present; server `IdentityProvider` still decides which header to trust. Browser redirect login flow and real browser walk-through were not performed (node syntax and pure-function behavior tests only).

## N · 本体图谱与双引擎升级（2026-12-31 定调的新主线，顺序优先于旧 D/E/F 收尾）

**方向定调**：不做多租户 tenant；本体参考 NVIDIA Auto Ontology（Apache-2.0）的 `OntologyGraph` 建模并与 `MetricDef` 共存但发布强制校验一致性（ADR-0053）；模型生成 SQL 正式成为引擎 B，采用独立 AST Scope 安全重写与独立 L4 fail-closed（ADR-0054）；引入 LangGraph/LangChain 编排引擎 B、pgvector 向量存储与云端 Embedding/Reranker 混合检索（ADR-0055）；前端迁移 React 19 + Vite + Tailwind/shadcn/ui（ADR-0056）。

### S-1 · 平台存储统一到 PostgreSQL（优先于 N-1 执行，已完成：S-1.1～S-1.4 全部落地）

**S-1.1（已完成，平台 PG 底座）**：`docker-compose.yml` 新增默认服务 `platform-db`（`pgvector/pgvector:pg17`，宿主端口 `5435`，`app` 声明健康依赖）；`pyproject.toml`/`uv.lock` 增加 `alembic==1.20.1`；新增 `app/platform_db/`（四 schema 共 33 张表的 SQLAlchemy Core 定义、URL 归一化与 `postgresql+psycopg` 强校验、只读 Alembic 版本门禁 `check_platform_schema_ready`）与自包含 Alembic 基线迁移 `20261231_0001`（事务内建四 schema、`public.vector` 扩展与全部基线表，downgrade 逆序删表不 CASCADE）。表归属严格按 ADR-0057：`control`（workspace、workspace_member、domain、storage_layout、control_audit_log 共 5 张）与 `catalog`（datasource_connection、scan_job、scan_diff + 物理目录 5 张 + 语义 10 张 + 治理 5 张，共 23 张）、`runtime`（5 张）、`vector`（预留）。默认 `pytest` 新增 4 例真 PG 测试（独立临时 database 隔离，0 skip），CI `tests` job 配 `pgvector/pgvector:pg17` service 与 `WENSHU_DATABASE_URL`。S-1.3～S-1.4 依次切 `runtime` → `catalog` 仓储与探针/导入脚本。

**S-1.2（已完成，control 仓储与数据源/扫描状态切 PG）**：`ControlRepository`（SQLAlchemy Core 显式事务、PG `ON CONFLICT` upsert、布尔列 PG `BOOLEAN`、`scan_job` `RETURNING` 取自增主键、`control_audit_log` 与业务变更同事务提交）替代 `SqliteControlRepository`，覆盖 `control` 五表及 `catalog` 下的 `datasource_connection`/`scan_job`/`scan_diff`；`initialize()` 只读校验 Alembic 版本（库不可达报 `CONTROL_STORAGE_ERROR`、版本不符报 `SCHEMA_VERSION_UNSUPPORTED`），绝不自动 DDL。`scripts/serve.py` 改 `--control-url`（`build_app`/`build_chinook_app` 参数 `control_url`、`build_registered_app` 参数 `control`），`scripts/control.py` 改 `--url`；身份适配层与数据源/扫描 API 同步切换。新增独立数据迁移 `20261231_0002_default_workspace.py` 播种 `default` 工作区（当前 head `20261231_0002`，不改动已推送的 `0001`）。`/api/ready` 的 `control_store` 检查改查 PG `alembic_version` 与 `control.control_audit_log`。测试通过 `tests/conftest.py` 模板库 + 每用例 `CREATE DATABASE ... TEMPLATE` 克隆隔离（结束 `DROP DATABASE ... WITH (FORCE)`），不带 `db` 标记直接进入默认零跳过门禁。过渡期 `DataSourceScanService.apply` 写物理目录到 SQLite 留待 S-1.4，`runtime` 仓储与相关探针留待 S-1.3。门禁：Ruff 两项通过、CI 口径全量 pytest **2457 passed / 0 skipped**、银行黄金 31/31、离线评测 72/72。
**S-1.3（已完成，runtime 仓储与探针切 PG）**：`ChatStore`/`AuditStore`/`PgSessionStore` 以 SQLAlchemy Core 接管 `runtime` 的聊天线程/消息、`query_run`/`audit_event` 与澄清会话（删除 `session/sqlite_store.py`，`initialize()` 仅只读校验 Alembic 版本）。迁移 `20261231_0003_runtime_namespace.py` 为 `chat_thread`/`query_run` 增加 `namespace` 列并将会话表主键扩为 `(namespace, owner_key, session_id)`；`namespace_for_locator` 把过渡期 `StorageLayout`/`app_db` 等存储标识映射为稳定命名空间，保证同标识重启复用、跨域与跨实例隔离。`summarize_query_runs`、`/api/control/query-runs`、`/api/control/runtime-migrations`、`/api/ready` 的 `chat_store`/`audit_store`/`session_store` 及 `serve.py` 与演示脚本全部改读平台 PG，应用与会话不再创建平台 SQLite 文件。全量 pytest 2457 项通过、0 skipped。

**S-1.4（已完成，catalog 仓储/治理事务与旧 SQLite 导入切 PG，S-1 收官）**：`PgSemanticRepository`/`PgPhysicalRepository`/`SemanticGovernance` 接管 `catalog` 下语义、物理目录与治理表；Alembic `20261231_0004` 为 20 张语义/物理表加 `namespace` 并重建含 `namespace` 的复合 PK/FK（`semantic_revision`/`dimension_value` 加 `row_order` 保序），当前 head 为 `20261231_0004`。`catalog_db`/`--catalog-db` 改为逻辑定位符（`namespace_for_locator` 映射 namespace），不再创建或打开目录 SQLite 文件。`publish_draft`（快照+发布记录+`current_revision` 指针）与 `rollback`（回滚日志+指针）在单 PG 事务内提交；扫描 `apply`（物理快照+`mark_scan_applied`）也在同一 `control.engine` 事务内提交。`load_runtime_catalogs`、`/api/ready` 的 `catalog_store`、`/api/control/runtime-migrations` 和 MCP（`serve_mcp --url`，子进程经 `WENSHU_DATABASE_URL` 读取 PG）全部切 PG；删除 `app/engine/migration.py` 与平台 `component_migration` 账本。新增一次性旧 SQLite 导入脚本 `scripts/import_legacy_sqlite.py`（只读源文件不改哈希、跳过旧账本、单事务幂等插入、重置 Identity 序列、失败整体回滚）。门禁：Ruff 两项通过、CI 口径全量 pytest **2460 passed / 0 skipped**、银行黄金 31/31、离线评测 72/72、`demo_full`（含 MCP 子进程）通过。


按 ADR-0057 将平台自身的 4 个 SQLite 文件（`catalog`/`app`/`session`/`control`）统一迁移到一个 PostgreSQL 17 + pgvector 数据库（`platform-db` 容器，`pgvector/pgvector:pg17` 镜像，端口 `5435`），按 `control`/`catalog`/`runtime`/`vector` 四个 schema 分区；仓储从裸 `sqlite3` 改为 SQLAlchemy Core 连接池与显式事务，DDL 交给 Alembic 基线及版本脚本（应用启动只读校验版本并 fail-closed）；退役平台侧 `component_migration` 账本，提供一次性旧 SQLite 平台数据导入脚本；跨模块写（发布快照+切指针、扫描+任务状态、成员/数据源+审计）改为同库单事务提交。**只搬存储，不改业务与权限语义。**

**验收**：Alembic 基线初始化/重复执行/降级升级与版本拒绝测试通过；全部现有仓储与 API 契约测试在测试 PG 上通过（含旧 SQLite 导入测试）；跨模块事务故障注入整体回滚测试通过；`pytest` 平台集成测试默认连 Docker 测试 PG，CI 配置 pgvector service 全量真跑；应用代码无残留平台库 `sqlite3` 连接。

### N-1 · OntologyGraph 数据模型与版本快照存储（待开始，基于 S-1 的 PG 平台库）

实现 `Term`、`ColumnAttribute`、`SQLAttribute`、`SemanticFK` 及认证/血缘元数据的 frozen dataclass 模型、严格 `from_mapping`（未知键拒绝）与内容哈希；在平台 PG `catalog` schema 下新建本体草稿与不可变 `revision` 快照表（Alembic 版本迁移）；与现有 `SemanticCatalog` 在同一 `catalog_revision` 下加载与发布/回滚，未配置本体的历史版本按显式空本体或迁移初始化规则处理（规则写入实现说明，不静默伪造映射）。

**验收**：模型单元测试、Alembic 迁移升级/重复执行/失败回滚测试、同一 revision 快照本体读回逐字段等价、历史无本体版本兼容测试全过。

### N-2 · MetricDef 显式映射与发布一致性门禁（待开始）

定义 `OntologyGraph` 到 `MetricDef` / `DimensionDef` 的显式映射及“纯引擎 B 扩展”显式标签；在发布事务切指针前强制校验映射唯一性、`SQLAttribute.expression` 与 `MetricDef.formula` 经 `sqlglot` 规范化后结构等价、引用物理列与维度层级/关系基数一致、已认证字段不被自动重生成覆盖。不一致返回稳定错误码并整笔拒绝。

**验收**：注入分叉表达式、错误列映射、未映射指标、篡改认证内容等对抗测试均拒绝发布且线上版本不变；银行演示域本体初始草稿 + 现有 MetricDef 映射可通过发布与黄金 31/31 回归。

### N-3 · pgvector 与云端向量/重排混合检索（待开始）

向量表建在 S-1 平台 PG 的 `vector` schema（复用同一个 `pgvector/pgvector:pg17` 容器与 `WENSHU_DATABASE_URL`），向量按 `catalog_revision`、实体类型、模型名与内容哈希隔离且可从 `catalog` schema 快照重建；实现云端 OpenAI 兼容 Embedding 与 `/rerank` Reranker 适配器（测试用确定性 Fake，真实 DSN 走 `db` marker）；实现 `retrieve`：关键词/同义词召回 + 向量召回 → Reranker 精排（已认证精确命中保底）→ SemanticFK BFS Join 路径扩展；落实 ADR-0002 码值精确匹配与不用向量距离判可答原则。

**验收**：Fake 模式离线单测覆盖召回合并/精排/保底/图扩展与可重建性；本机真实 pgvector 容器集成测试通过。

### N-4 · React 前端工程与双角色工作台（待开始）

新建 `web/`（React 19 + TS + Vite + Tailwind/shadcn + React Query + Router），FastAPI 托管 `web/dist` 并配 SPA fallback，Dockerfile 改多阶段构建，CI 加前端构建/Vitest，引入 Playwright 做本地浏览器自动验收。普通用户聊天工作台：AnswerComposer 确定性口径说明与假设卡、ECharts 图表切换、上下文条件标签、追问改写（快模型角色）、SSE 节点进度、CSV 导出与反馈。管理端三区：数据接入（含 DSN 改安全引用）、React Flow 本体图谱工作台（编辑/映射/认证/关系路径高亮/自动草稿辅助）、发布治理与运行（成员角色与行级 Scope 配置页面化替代代码写死 profile、运行与拒答分析看板）。

**验收**：Vitest 与 Playwright 关键流程（登录/提问出数与口径卡/导出、本体节点编辑与认证保存、发布成功与分叉拒绝提示）通过；Docker 镜像多阶段构建并健康检查通过。

### N-5 · 引擎 B 模型 SQL 正式化与双引擎统一问数（待开始）

独立 AST Scope 安全重写器（SQLite/PostgreSQL，基表安全子查询重写，不支持结构 fail-closed）+ 独立 L4 文本重解析校验器 + 权限绕过对抗集；LangGraph 固定拓扑 StateGraph（retrieve / run_sql / submit 工具、预算硬上限、fanout 首拒拦截、0 行值域核对、`assumptions` 披露、`langgraph-checkpoint-postgres` checkpoint 存平台 PG `runtime` schema）与 L2/统一问数分流接线；审计与运行状态标记来源引擎。

**验收**：全部权限绕过对抗用例零越权通过、Fake ChatModel 离线图测试覆盖重试预算与失败路径、真实模型在 SQLite 与 PostgreSQL 复杂问题上跑通对照验收并如实报告准确率。

---

## 旧字母阶段（D/E/F/H 中尚未完成的部分，按上面 N 主线之后按需拾取）

以下旧字母块保留作背景索引；`PRODUCT.md` 第 5 节描述的是早期阶段划分，最新执行顺序以上方 **N 阶段** 和第 6 节当前切片为准。B-3/B-4/B-5 与 B-2 已完成/关闭状态以上方 B 区小节为准。

## B-4 closure and G probe starter - Cross-domain query-run status contract and health/readiness endpoints

- `GET /api/control/query-runs` (`app/engine/query_run_status.py`) provides the B-4 run-status read contract by aggregating each target domain's `app.sqlite` `query_run` table in `mode=ro` using non-materializing `StorageLayout` (`application_store`), without creating missing DBs/tables and without adding any write path to query execution. Returns `state` (`ok`/`missing`/`uninitialized`/`unavailable`), zero-filled `by_status`, `by_route`, `by_revision` and bounded non-sensitive `recent_runs` (omits `owner_key`, `scope_digest`, SQL and hashes). Governed + middleware-protected.
- G starter: `GET /api/health` (liveness, no DB checks) and `GET /api/ready` (readiness via read-only component migration `up_to_date` checks, control schema v5 check, catalog `current_revision` == active runtime revision, and chat/audit/session store checks). Failures isolate to `False` per check and return HTTP 503 with boolean-only `checks` (no paths/revisions/exception text, never auto-migrates or heals). Docker Compose healthcheck and Dockerfile `HEALTHCHECK` target `/api/ready`.
- Fixed leaked read-only SQLite handles in `inspect_component` by wrapping connections with `contextlib.closing` (Windows file locks proved it). Acceptance: `tests/engine/test_runtime_status_and_health.py` (7 cases); full pytest 2455 passed / 22 skipped, Ruff clean, bank golden 31/31, offline evaluation 72/72. Docker image build/compose run not executed locally.
