# 评测规范

本文件定义 wenshu 的测试与评测口径。目标是让“准确率”“通过率”“已验证”这些词有明确含义，避免把离线回放的通过率误当成真实模型能力。

## 1. 测试与评测的区别

- **测试**：验证某个函数、模块或契约在特定输入下是否按预期工作。
- **评测**：在一组有代表性的问题上，衡量系统整体表现，并给出可比较的指标。
- **黄金集**：人工编写的标准 SQL，用于判断编译器产物是否符合预期形状。
- **回放**：用固定 cassette 代替真实模型，验证契约和确定性。
- **真实模型评测**：现场调用模型，衡量理解、澄清、编译和执行的端到端表现。

测试通过不等于评测通过；离线评测通过不等于真实模型可用。

## 2. 评测层次

| 层次 | 验证什么 | 是否需要模型 | 是否需要数据库 |
|---|---|---|---|
| 单元测试 | 函数、数据结构、错误码 | 通常不需要 | 通常不需要 |
| 契约测试 | 抽取/澄清的输入输出契约 | fake/replay | 不需要 |
| 黄金集 | 编译产物与手写 SQL 的结构等价 | 不需要 | 不需要 |
| 结果集测试 | SQL 在 SQLite 上的实际计算结果 | 不需要 | SQLite |
| 端到端 | 问题到 rows 的完整链路 | replay | SQLite |
| 真实模型评测 | 真实模型理解与端到端准确率 | real | 视场景而定 |

## 3. 黄金集纪律

- 黄金 SQL 必须人工编写和评审。
- 不提供“一键用引擎产出刷新黄金 SQL”的命令。
- 测试失败时修实现，不修改黄金答案。
- 新增黄金用例必须说明覆盖的形状、口径陷阱和失败方式。
- `expected_compile_error` 用于预期编译拒绝的用例，不能伪造可执行 SQL。
- 黄金 SQL、评测集和 cassette 是不同资产，不能混用。
- 任何黄金答案变更都必须在提交信息中单独说明并给出业务理由。

## 4. 离线评测

运行：

```powershell
uv run python -m scripts.evaluate
```

默认覆盖：

- Intent 抽取。
- 澄清。
- 黄金 SQL。
- 本地 SQLite 端到端样本。

输出：

```text
eval/report.json
eval/report.md
```

两个文件都是机器产物，不提交；每次运行都会重新生成并带耗时，最新数字只记录在 `docs/CONTEXT.md`。

报告必须明确：

- 模型模式是 `replay`。
- 未使用真实模型。
- 未使用外部数据库。
- 每个套件的通过数、失败数、模型调用数和耗时。
- 失败样本的阶段、错误码和说明。

离线评测的 100% 只表示固定回放样本符合手写预期，不表示任意自然语言问题的真实准确率。

## 5. 指标定义

### 5.1 理解层

- Intent 字段准确率：指标、时间、维度、过滤、对比等字段是否与人工预期一致。
- 结构合法率：模型输出是否通过 schema、日期和字段白名单校验。
- 未知概念误识别率：模型是否把不存在的指标或维度映射成已有概念。
- 澄清状态准确率：`needs_clarification` / `slots_complete` 是否符合预期。
- 模型调用次数：每个问题实际调用了多少次模型。

### 5.2 编译层

- 编译成功率：能从 Intent 产出 SQL 的比例。
- 黄金结构一致率：编译产物与手写黄金 SQL 结构等价的比例。
- 校验通过率：SQL 通过 L4 的比例。
- 错误码分布：失败发生在哪个 stage 和 code。

### 5.3 执行层

- 结果准确率：返回 rows 与人工结果集一致的比例。
- 行数截断率：是否触发返回上限。
- 超时率：是否触发查询预算。
- 只读违例率：是否出现写操作或危险操作。
- 权限越界率：是否返回 Scope 之外的数据。

### 5.4 系统层

- 端到端通过率：从问题到正确结果的比例。
- 拒答准确率：不可答/无权限的问题是否正确拒绝。
- P50/P95 延迟。
- 模型调用成本。
- 路由准确率：引入双路由后，是否选择了预期执行路径。

## 6. 真实模型评测

当前状态：round 1 基线 run_id `20261127T064047Z-e239b55`（2026-11-27）；2026-11-28 用 `intent-extraction-v7` 复测两次全对（run `20261128T054726Z-4d3ea6e`、`20261128T054855Z-4d3ea6e`）。结果与归因见 `docs/CONTEXT.md`；30 条规范问法、单模型单版本，且题集参与了提示词迭代，不能当作真实用户准确率。

运行方式（人工步骤，需要密钥，不在 CI）：

```powershell
$env:WENSHU_LLM_MODE = 'real'
$env:WENSHU_LLM_BASE_URL = 'https://api.deepseek.com/v1'
$env:WENSHU_LLM_MODEL = 'deepseek-flash'
$env:WENSHU_LLM_API_KEY = Read-Host 'DeepSeek API Key'
$env:WENSHU_LLM_THINKING = 'disabled'
uv run python -m scripts.evaluate_real --case EX-001 --repeats 1   # 冒烟
uv run python -m scripts.evaluate_real                            # 全量
```

- `--repeats` 默认 3；`--case` 可重复，用于冒烟；`--max-calls` 默认 200。
- 前置条件：模式为 `real`、密钥非空、思考模式为 `disabled`、输出目录不存在；否则退出码 2，不发起调用。
- 输出写到 `eval/real/<run_id>/`：`report.json`、`report.md`、`calls.jsonl`、`review.md`。该目录已忽略，**任何一次运行的产物都不提交**；原始输出只留在运行它的电脑。
- 退出码：0 全部通过；1 有失败或未完成；2 前置检查失败；3 预算用完或连续 `transport` 失败中止。
- 运行结束后把 run_id、所在电脑、两套指标、不稳定题和归因结论写回 `docs/CONTEXT.md`，措辞遵守第 9 节。

进行时必须遵守：

1. 明确模型名称、版本、温度、超时、prompt 版本和数据集版本。
2. 使用固定问题集和固定验收标准。
3. 保存原始模型输出、解析后的 Intent、编译 SQL、校验结果和执行结果。
4. 不把敏感数据发送到公共模型；使用私有部署或脱敏数据。
5. 不自动刷新黄金答案或评测预期。
6. 失败样本必须人工归因，不能只看总数。
7. 报告必须区分“模型理解错误”“编译错误”“校验错误”“执行错误”“评测数据错误”。
8. 未完成真实模型评测前，不得声称真实准确率或生产可用。

### 6.1 round 1 与后续轮次的比较边界

- round 1 的 run_id `20261127T064047Z-e239b55`、原始产物与当时口径下的汇总数字保持不变，不覆盖或追溯改写。
- EX-004 原预期及手写响应把 delta 的当前/基准顺序写反；经人工确认修正为 `[2026-05-31, 2026-04-30]`。旧“通过”不能证明差值方向正确；无 compiler 阶段失败也不等于所有 SQL 业务语义正确。
- 直接跨轮比较不包含 EX-004（预期变化）、AQ-006/AQ-008（题面变化）和 AQ-007（排除）。可比子集为 19 条抽取、7 条执行，两个套件分别汇总。
- 完整轮次指标与可比子集指标分开说明，记录代码版本、题集 SHA256、prompt 版本及比较范围；沿用既有评分算法和第 7 节的 transport/未完成口径，不修改运行器重算旧报告。
- 修正后的 EX-004 仍参加 round 2，不标为 excluded；预计 20 条抽取 + 9 条执行，各 3 次，共 87 次正式调用。排除跨轮比较不等于排除当轮测量。
- 当前真实运行状态只见 `docs/CONTEXT.md`；修正离线预期不代表已运行 round 2 或真实模型准确率提升。
- unresolved 片段判定（2026-11-28 起）：错误码一致且片段逐一对应；模型片段允许比预期多出至多 4 个字的边界词（如“按管户口径”对“管户口径”），片段数量必须一致，整句塞入不得通过。旧轮次按当时的精确比对口径记录，不追溯重算。

### 6.2 盲测集

- 盲测集是**未参与提示词迭代**的抽取题，放 `eval/blind/blind_extraction_v1.yaml`，结构与回归抽取题相同（无 cassette）。不进 `tests/fixtures`、不进 CI、不配 cassette。
- 运行前写死；运行后不改题、不改预期、不因结果调提示词。结果无论多少都写进 `docs/CONTEXT.md`。
- 预期按业务含义写；策略类条目沿用现行契约并在 `why_hard` 注明，便于把“契约 vs 常识”的失败和真缺口分开。
- 运行：`uv run python -m scripts.evaluate_real --extraction-cases eval/blind/blind_extraction_v1.yaml --case BL-001 ...`；报告 metadata 记录 `extraction_cases_path` 与 sha256。
- 盲测集一旦被用来改提示词，就不再是盲测；下一轮要换新题。
- 年份继承契约回归集：`eval/blind/year_inheritance_v1.yaml`（10 条，2026-12-01，ADR-0021），结构与盲测集相同；用于真实模型复测年份继承行为，不进 CI。
- 指标别名契约回归集：`eval/blind/metric_alias_v1.yaml`（5 条，2026-12-01，ADR-0022）；正例已用编译器 + L4 离线核对，负例覆盖多候选澄清与未登记拒答。
- 未登记维度契约回归集：`eval/blind/unknown_dimension_v1.yaml`（6 条，2026-12-01，ADR-0023）；正例已用编译器 + L4 离线核对，包含口径澄清与多候选不猜。
- 各轮实际结果见 `docs/CONTEXT.md`。对已用于改进提示词或契约的题保留原始结果，后续作为回归样本使用。

### 6.2.1 Chinook 盲测（2026-12-10）

- 题集：`eval/chinook/blind/cases.yaml`，15 条抽取 + 14 条执行。覆盖全年/半年/单日区间、国家/城市码值、行策略、无可见表、未知指标/维度、Top N、`month_end`、未知码值和缺失时间澄清。执行真值由独立 PostgreSQL 聚合查询算出，不从编译器产物生成。
- 运行：`uv run --env-file .env python -m scripts.evaluate_real --domain chinook --repeats 3`。需要已发布 `chinook-v1`、只读 DSN 和真实模型；输出只写本地 `eval/real/<run_id>/`，不提交。
- 2026-12-10 基线 `run_id=20261210T024032Z-87f1000`（`deepseek-flash`，temperature 0，3 次重复，87 次调用，70,124 tokens）：抽取全对率 66.67%、多数通过率 73.33%、尝试准确率 71.11%；执行全对率 85.71%。
- 失败集中在 L1 时间表达与未支持形状：`2022年上半年` 未归一为闭区间；`2023年12月末` 被抽成月份区间并同时留在 unresolved；`2025年12月22日这一天` 已抽对日期但整句仍留在 unresolved；`员工` 和 `曲目` 被同时抽出概念并留在 unresolved。执行层大多按契约澄清或拒答，但抽取契约不通过。`CHB-012` 在 3 次中 1 次不一致，列为不稳定题。
- 结论边界：这是 `deepseek-flash` 在 15/14 条小题集上的单次基线，不是真实用户准确率、不是 Agent 路由结果，也不代表可以上生产。盲测集不用于调提示词；下一轮若改 prompt/契约，必须换新盲测集。
- 2026-12-10 后续修复：ADR-0039 对已解析字段的重复 `unresolved` 做确定性去重；定向复测 `CHB-007`/`CHB-011`，抽取与执行各 2/2 全对（各 3 次，12 次调用，9,594 tokens）。这不是全量 v1 复测，且 v1 已不再作为盲测；全量准确率需用新的 v2 题集复测。

### 6.2.2 Chinook 盲测 v2（2026-12-10）

- 题集：`eval/chinook/blind/cases_v2.yaml`，15 条抽取 + 14 条执行；问题是独立新写，不复用 v1 或回放演示题。覆盖全年/半年/单日、国家/城市码值、行策略、无可见表、未知指标/维度、Top N、`month_end` 和缺时间澄清。
- 运行：`uv run --env-file .env python -m scripts.evaluate_real --domain chinook --repeats 3`。需要 Chinook prompt/reply v2、已发布 `chinook-v1`、只读 DSN 和真实模型。
- 2026-12-10 基线 `run_id=20261210T063336Z-a2bda9f`（`deepseek-flash`，temperature 0，3 次重复，87 次调用，93,704 tokens）：抽取 **15/15、100%**；执行 **14/14、100%**；无不稳定题、无未完成题、无 transport 失败。
- v2 结论只覆盖这 29 条小题和一个模型版本；不能外推真实用户准确率、Agent 路由效果或生产可用性。v1 保留为失败归因/回归材料，不再作为盲测。

### 6.2.3 Chinook 盲测 v3（2026-12-10）

- 题集：`eval/chinook/blind/cases_v3.yaml`，20 条抽取 + 19 条执行；独立于 v1/v2，新增相对时间、只有月份、季度、delta、多指标、缺指标、闰日 NULL、权限组合和更多未知形状。
- 运行：`uv run --env-file .env python -m scripts.evaluate_real --domain chinook --repeats 3`。v3 现为 Chinook 默认盲测集；v2 保留为回归材料。
- 2026-12-10 基线 `run_id=20261210T072242Z-868024e`（`deepseek-flash`，temperature 0，3 次重复，117 次调用，125,874 tokens）：抽取 **16/20、80%**；执行 **18/19、94.74%**，执行尝试准确率 96.49%；不稳定题为 `V3-017`，无 transport 失败。
- 失败归因：
  - `V3-012`“2024年12月”与 `V3-013`“2024年第一季度”：模型自行补成整月/整季 range，违反“只有月份/未支持季度保持 unresolved”的契约。
  - `V3-017` delta：模型忽略 comparison，或输出非法 comparison 对象；执行层因此不稳定。
  - `V3-019` 缺指标：模型把“是多少”放进 unresolved，而不是保留 `metrics=[]` 并走缺指标澄清。
- v3 没有修改 prompt 或预期来变绿；这些是下一轮契约/提示词迭代的输入。若继续修改，必须建立 v4 盲测集，不能在 v3 上调参。

### 6.2.4 Chinook 盲测 v4（2026-12-10）

- 题集：`eval/chinook/blind/cases_v4.yaml`，20 条抽取 + 19 条执行；独立于 v1/v2/v3，覆盖自然月/自然季度、delta、非可加 delta、缺指标、相对时间、权限和未知形状。
- 运行：`uv run --env-file .env python -m scripts.evaluate_real --domain chinook --repeats 3`。v4 保留为归因/回归材料；v5 现为 Chinook 默认盲测集。
- 2026-12-10 基线 `run_id=20261210T075901Z-9b4da78`（`deepseek-flash`，temperature 0，3 次重复，117 次调用，145,531 tokens）：抽取 **19/20、95%**；执行 **19/19、100%**；无不稳定题、无未完成题、无 transport 失败。
- 唯一失败是 `V4-015`“按唱片公司看销售额”：模型把未知维度放进 unresolved，而不是填入 dimensions；执行层仍按契约澄清。未修改 v4 预期或 prompt；若要增加未知维度保护，下一轮必须建立 v5 盲测集。
- v4 结论只覆盖这 39 条小题和一个模型版本；不能外推真实用户准确率、Agent 路由效果或生产可用性。

### 6.2.5 Chinook 盲测 v5（已评审，2026-12-15）

- 题集：`eval/chinook/blind/cases_v5.yaml`，26 条抽取 + 23 条执行；覆盖区间 Top N、按月/季/年分组、两区间 delta 和既有契约。题目不与 v1-v4 重复。
- 状态：**已人工评审并完成首轮运行**。v5 现为 Chinook 默认盲测集（`scripts.evaluate_real` 的 `CHINOOK_BLIND_CASES`）；v1-v4 保留为回归/归因材料。
- 结果（run `20261215T035343Z-5b9cba5`，`deepseek-flash`，3 次重复，147 次调用，257,236 tokens）：抽取 26/26 全对、执行 23/23 全对、零不稳定、无未完成题。v4 唯一的失败点（未知维度进 unresolved）在 `V5-020` 上没有复现。
- 结论边界：题集与提示词由同一代理编写，且 v4 提示词正是为同样三类形状迭代的；单模型单版本 49 题全对**不能外推为真实用户准确率**，也不能当作生产可用的证据。若再改 prompt 或契约，必须建立 v6 盲测集，不在 v5 上调参。
- 评审记录：`V5-021`（未知指标）的行为预期由 `clarify_or_disclose` 改为 `refuse_with_alternative`，与 v4 未知指标口径一致；补了 `V5-011`（跨表维度 + 两区间 delta）的执行题，真值由独立 SQL 重算。评审发现按维度的两区间 delta 没有确定输出顺序，编译器改为按分组列升序输出（G-132 同步加上 `ORDER BY`）；`前年` 纳入相对时间确定性保护（`contract_guards.py`），避免用未保护的相对时间词做盲测。
- 执行题真值由独立 PostgreSQL 聚合查询算出，不从编译器产物生成；行为题沿用 `clarify_or_disclose` / `refuse_with_alternative`。
- 运行：`uv run --env-file .env python -m scripts.evaluate_real --domain chinook --extraction-cases eval/chinook/blind/cases_v5.yaml --execution-cases eval/chinook/blind/cases_v5.yaml --repeats 3`。
- 为支持期间列，`scripts/judging.py::match_rows` 对日期单元格按 ISO 字符串比较；数值仍用容差，其余非数值单元格仍要求精确相等。

### 6.2.6 Chinook 盲测 v6（已运行，2026-12-15）

- 题集：`eval/chinook/blind/cases_v6.yaml`，15 条抽取 + 8 条执行；覆盖第二批多跳关联（销售代表分组 / Top N / 两区间 delta / 按月分组 / 与客户国家同树）、行策略落在桥接表与末端表、无可见表，以及既有契约回归。题目不与 v1-v5 重复。
- 状态：**已运行，现保留为回归/归因材料**。两处失败已归因，没有据此改提示词、契约或预期；第三批启用 v7。
- 结果（run `20261215T071124Z-a858021`，`deepseek-flash`，3 次重复，69 次调用，119,303 tokens，语义版本 `chinook-v5`）：抽取 **14/15、93.33%**；执行 **7/8、87.50%**；零不稳定、无未完成题、无 transport 失败。报告里的 `status: failed` 只是因为有失败题，**不是运行崩溃**。
- 多跳本身全部通过：分组、区间 Top N、两区间 delta、按月分组、行策略落在桥接表与末端表、无可见表拒答。
- 失败归因（未修改题集或预期来变绿）：
  - `V6-012`（抽取 3/3）：问“客服代表”，模型输出登记名“销售代表”。**两者编译出的 SQL 逐字相同**（同义词解析到同一维度），但 `judging` 严格比较 Intent 原始字符串，记 `INTENT_MISMATCH`。按盲测 v1 `BL-009` 的先例归为**预期歧义**：不改键、计失败。指标侧已有 ADR-0022（别名等价），维度侧没有对应规则；若要把维度同义词也算等价，属于评测口径变更，需新 ADR。
  - `V6-014`（执行 3/3）：`chinook-us` 的 Scope 只有 `invoice` / `customer`，**看不到 `employee`**；按销售代表问数必须读 employee，编译器 fail-closed 报 `scope/TABLE_NOT_IN_SCOPE`，L2 映射为 `OUT_OF_SCOPE`。**引擎行为正确**，错的是本题预期——写题时假设美国客户经理能看销售代表。已确认权限语义不变（不加 employee 可见性）；下一轮题集按实际可见性写 `refuse_with_alternative`。
- 为什么提示词没改也要换题集：新增「销售代表」维度会改变 L1 消息里的业务目录 JSON，输入变了就不再是同一道题。
- 执行题只取**输出顺序确定**的形状（Top N、delta、按期间分组）；普通分组没有 ORDER BY，只做抽取题，避免把数据库返回顺序当成契约。
- 真值由独立 PostgreSQL 聚合查询算出，不从编译器产物生成；行为题沿用 `clarify_or_disclose` / `refuse_with_alternative`。
- 结论边界：单模型单版本、题集由同一代理编写、共 23 题；**不能外推为真实用户准确率**，也不能当作生产可用的证据。

### 6.2.7 Chinook 盲测 v7（已运行，2026-12-15）

- 默认题集 `eval/chinook/blind/cases_v7.yaml`：12 条抽取 + 8 条执行，覆盖明细口径、关联表时间列、区间排名、两区间差值、粒度澄清、权限拒答与发票级回归。保持既有评测判定口径；精确的 `METRIC_GRAIN_MISMATCH` / `OUT_OF_SCOPE` 路由另由确定性测试验证。
- 对照：`G-148~G-161` 新增 10 个正例、4 个负例；`CH-024~CH-033` 真值来自独立只读 PostgreSQL 聚合。`G-119` 固定在 `chinook-v1`，继续验证首批目录未登记曲目销售额，原预期不动。跑全量结构验收前先依次发布 v1、v2、v3。
- 确定性对照：黄金 61/61、真实 PostgreSQL 33/33；用户手测的典型出数、澄清与权限用例符合预期。手测不代替整套黄金 SQL 和真值人工审阅。
- 真实模型首轮：run `20261215T090154Z-e9cb38e`，`chinook-v3` / `deepseek-flash`（关闭思考，temperature=0，每题 3 次）。60 次调用、111,030 tokens；抽取 **7/12 题三次全对（21/36 次，58.33%）**；执行 **8/8 题三次全对（24/24 次）**。无不稳定、未完成、排除或 transport 失败。报告 `failed` 表示有抽取题未通过，不是任务中断。
- 抽取失败归因（以下各题三次都失败；不改本轮分数）：
  - `V7-003` / `V7-009`：起止日期及比较方向正确；严格比较没有剥掉 `base_time_range.raw`，实际保留了「同年10月」/「2月」，与预期空值不同。回放后前者 SQL 相同，后者仍为 `DELTA_NOT_ADDITIVE`。
  - `V7-005` / `V7-008`：模型输出已登记同义词「曲目收入」，预期是「曲目销售额」。严格 Intent 比较判错；回放证实经理视角 SQL 相同，`V7-008` 的美国客户经理执行仍拒答 `OUT_OF_SCOPE`。
  - `V7-011`：模型把「唱片公司」同时写到 `dimensions` 和 `unresolved`，归一化去掉重复的 `unresolved` 后，L1 没有发出题目要求的 `EXTRACTION_UNRESOLVED`。本题不在执行套件内；离线回放确认 L3 报 `UNKNOWN_DIMENSION`、L2 会澄清，不会出数。
- 后续修正：抽取比较和主时间一样忽略 `base_time_range.raw`，仍严格检查日期、粒度及比较方向。仅离线核对 `V7-003` / `V7-009` 的 6 条已记录响应，均通过修正后的判定；不是重跑或重算 v7，原报告及题目、提示词、预期均未修改。
- 后续修正（ADR-0022 补充）：抽取判分用当次目录解析指标写法，仅当两个写法都解析到同一指标 code 才判等；其他业务字段和维度别名仍按原规则。`V7-005` / `V7-008` 的 6 条录制响应在定向离线核对中通过。未重跑模型、未重算 v7 历史分数。
- 执行题覆盖明细真值、发票口径、粒度澄清、权限拒答和不可加差值拒绝。未知维度应在哪一层拦截仍待确认。小样本、单模型单版本，不外推生产准确率。
- 人工复测：确认运行库当前发布的是 `chinook-v3` 后运行 `uv run --env-file .env python -m scripts.evaluate_real --domain chinook --catalog-db <catalog.sqlite> --repeats 3`。不提交 `eval/real/` 产物，不根据结果修改已冻结的题或预期。

### 6.3 双路由与语义发布验收（规划）

- 发布验收使用固定业务库与人工预期，覆盖草稿校验失败、版本切换、关系扩行和回滚后的结果复现。
- 自由 SQL 对照使用隔离的合成业务库。记录题集、语义版本、数据、权限和模型配置，按人工预期比较结果或拒答。仅有 Intent 预期的抽取题不能直接计入执行对照。
- 编译器、自由 SQL 对照和 ReAct 分别报告业务结果、拒答、权限和失败阶段。Agent 另记录工具轨迹、调用预算和回放结果。对照和回放用于支持架构判断，端到端准确率以相应真实运行证据为准。

#### M7b 自由 SQL 对照

```powershell
uv run python -m scripts.evaluate_free_sql --candidates eval/free_sql/candidates.example.json
```

`eval/free_sql/cases.yaml` 固定 6 个样本和人工预期。编译器组重放已有 cassette。自由 SQL 组读取按题号索引的候选 JSON，支持 `{"kind": "sql", "sql": "…"}`、`{"kind": "clarify"}` 和 `{"kind": "refuse", "code": "UNANSWERABLE"}`。命令向标准输出写 JSON 报告，记录执行版本、样本、数据、Scope 和候选文件指纹，以及出数、拒答、缺失候选和失败阶段。

两组共用同一调用方的合成 SQLite 副本。分行副本在执行前已裁剪到该机构，空 Scope 在执行前拒绝 SQL。这个实验中的权限结果衡量隔离后的查询行为。手写样例用于验证评测器。

沿用第 6 节的 DeepSeek 环境变量后，运行同题真实模型对照。报告写到标准输出，可保存到 Git 忽略的 `eval/real/`。

```powershell
New-Item -ItemType Directory -Force eval/real | Out-Null
$pairedReport = "eval/real/free-sql-$(Get-Date -Format yyyyMMdd-HHmmss).json"
uv run python -m scripts.evaluate_free_sql --real | Out-File -Encoding utf8 $pairedReport
```

编译器组运行现有 Intent 抽取和问数链路，自由 SQL 组按同一发布版本的指标与表结构生成候选。两组共用模型和输入问题，每题每组一次，温度 0、输出上限 2048 tokens、超时 30 秒，总预算 12 次。报告的 `paired` 仅统计两组都完成的样本，传输失败和预算中止单独留痕。报告保存模型配置、提示词标识和数据指纹。6 个样本用于检查对照流程与具体失败模式。

## 7. 失败归因

每条失败至少记录：

```text
sample_id
stage: understanding | clarification | semantic | scope | compiler | validation | execution | data | transport
code
message
expected
actual
```

`transport` 指超时、网络错误或非 2xx 响应；它单独归因，**不计入准确率分母**，受影响题标记为未完成。

归因表比单一准确率更重要。它决定下一步应该改 prompt、语义层、编译器、校验器还是数据。

## 8. 新增评测用例

新增用例必须回答：

- 它覆盖哪个业务形状或口径陷阱？
- 为什么现有用例覆盖不了？
- 预期 Intent、SQL 或结果是什么？
- 失败时应该落在哪个 stage/code？
- 是否需要真实模型或外部数据库？
- 是否包含必要的负例？

评测集不能只加“能答”的样本，也要包含：

- 指标不存在。
- 维度不存在。
- 机构值未登记。
- 权限不足。
- 时间缺失或歧义。
- 不支持的 SQL 形状。
- 空结果和零分母。

无法公平测量的用例（语义层缺口、题面与 prompt 冲突）必须用 `measurement.status: excluded` 标记并写明原因；
运行器单列排除题，不进入准确率分母，也不得静默跳过或计入模型失败。

## 9. 结论边界

当前可以说：

- 离线契约、黄金 SQL 和固定端到端样本通过。
- 编译器在已覆盖形状上行为确定。
- 校验器与编译器独立。
- SQLite 只读执行和权限过滤已验证。

当前不能说：

- 真实模型准确率已达标。
- 任意自然语言问题都能正确出数。
- 已连接真实业务数据库。
- 已验证 Oracle/PostgreSQL 生产方言。
- 双路由或 ReAct 能提高准确率。

## 10. 常用命令

```powershell
uv run pytest
uv run python -m scripts.check_golden
uv run python -m scripts.evaluate
uv run python -m scripts.evaluate_real --case EX-001 --repeats 1   # 人工步骤，需要真实密钥
uv run python -m scripts.demo_query start --case AQ-001
```

修改评测口径、黄金集或报告格式时，必须同步更新本文件。
