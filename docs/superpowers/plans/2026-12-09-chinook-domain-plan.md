# Chinook PostgreSQL 第二业务域实施计划

依据：[Chinook PostgreSQL 第二业务域最小闭环设计](../specs/2026-12-09-chinook-domain-design.md)。
状态：阶段 1 完成，待实施阶段 2。实施按阶段顺序进行，每个阶段单独验证、单独提交；默认直接在 `main` 小步提交，不开长期分支。

## 总体原则

- 一次只做一个可独立验证的改动，银行回归是每个阶段的保护线。
- 不在阶段 1 同时接 PostgreSQL，不在扫描前猜 Chinook 物理映射。
- 不修改银行黄金答案、回放响应或评测预期来迁就领域解耦。
- 不提交 DSN、密码、`.env`、数据库文件、扫描出的业务数据行或真实模型原始输出。
- 真实 PostgreSQL 和真实模型验收均为显式人工步骤；未运行就记录未运行。

## 阶段 1：领域与提示词解耦，不接 Chinook 数据库

### 改动

- 新增 `app/engine/understanding/profile.py`：定义最小 `PromptProfile`，承载通用核心、领域附加规则、领域示例、时间澄清示例和 Agent 提示词。
- 调整 `understanding/context.py`、`extractor.py`：业务目录仍由 `SemanticCatalog` 动态生成，prompt profile 由调用方显式传入。
- 调整 `clarify/preparation.py`、`clarify/session/service.py`：澄清时间与指标示例来自当次 profile；指标示例仍从目录动态选取。
- 调整 `agent.py`：Agent 提示词由领域装配显式提供，不在通用循环里写死“银行业务问题”。
- 新增 `app/engine/domain.py`：只定义 `bank-mini` 与 `chinook` 所需的最小 `DomainSpec`，不做插件发现或通用注册中心。
- 将现有银行系统提示词、贷款产品附加规则、演示题和 Agent 文案放入银行 profile；Chinook profile 使用“明确日期范围内销售额”和“按客户国家分组销售额”两个业务示例，不加载银行附加规则。此阶段只完成配置，不宣称可查询。
- 更新银行评测和演示调用点，显式传银行 profile。

### 验证

- 对银行 start、reply、Agent 的消息做逐字段兼容比较；能保持一致时不改 cassette。
- 若 Agent 文案必须变化，单独记录回放键迁移，响应正文保持不变，并说明原因。
- 证明 Chinook profile 不含“贷款”“不良”“支行”等银行规则。
- 运行全量 pytest、Ruff、格式、银行黄金 31/31 和离线评测 72/72。

### 阶段门禁

银行消息、SQL、回放响应和结果不变；Chinook 尚不能启动出数，CONTEXT 明确写“仅完成解耦”。

## 阶段 2：PostgreSQL 物理采集与标识符安全

### 改动

- 新增 `app/engine/semantic/postgres_physical.py`，使用现有 `psycopg` 依赖实现只读扫描：
  - information_schema/pg_catalog 表、列、类型、可空性和顺序。
  - 主键、唯一键及复合键列顺序。
  - 指定关系的聚合唯一性观测，不读取业务数据行。
- 调整 `semantic/physical.py` 的存储与读取，保留原始标识符大小写和 schema；不再用统一 lowercase 作为 SQL 与权限事实。
- 为需要引号的 PostgreSQL 标识符保留安全渲染信息；参数值与 Identifier 分开处理。
- 新增 `scripts/scan_chinook.py`：从 `WENSHU_CHINOOK_DATABASE_URL` 读取 DSN，把扫描结果写入 `build/chinook/catalog.sqlite`，不修改 PostgreSQL。
- 增加实际 schema 允许清单，默认不扫描整个数据库实例。

### 测试

- `tests/engine/test_postgres_physical.py`：元数据映射、键顺序、重复执行、失败不留半份目录。
- quoted mixed-case、跨 schema 同名表、`"Foo"` 与 `"foo"` 冲突、未知列、非法标识符和只读事务负例。
- 银行 SQLite 扫描、物理目录等价和发布回滚测试不变。
- 元数据查询中的值全部参数化；动态 Identifier 负例不能变成可执行 SQL 片段。

### 人工门禁

由用户提供本地 Chinook 的专用只读 DSN。首次扫描后人工核对实际 schema、表名、字段类型、行数和发票/客户/员工关系；扫描报告只提交结构摘要与数据指纹，不提交业务数据行。

## 阶段 3：显式方言与业务时间策略

### 改动

- 泛化 `validation/policy.py` 的快照时间配置，使时间列与时间语义显式分离；银行保持 `snapshot_date + etl_dt`。
- 调整 `compiler/time.py`：
  - 银行现有 `= / IN / BETWEEN` 分支保持不变。
  - Chinook 使用 `event_timestamp`，首批只接受 `range`。
  - 将用户闭区间编译为 PostgreSQL `>= start AND < end + 1 day`。
  - 其他 Chinook 时间粒度明确报 `TIME_UNSUPPORTED`。
- 调整 `QueryService`、`QueryTools` 及必要 L4 接口，显式传递当次 dialect 和 policy，不再在查询路径固定 `sqlite`。
- 保持 Intent JSON 不新增数据库字段；用户仍只提供业务时间，不提供 timestamp 写法。

### 测试

- 银行全部黄金 SQL 逐字语义不变。
- Chinook 结束日期 00:00、中午、23:59:59 均计入；下一日 00:00 排除。
- 跨月、跨年、闰年和无效日期；不猜时区。
- Chinook 的 month_end、delta、Top N 等未支持组合在执行器零调用。
- PostgreSQL AST 渲染与 L4 重解析一致；方言不是仅替换连接字符串。

## 阶段 4：Chinook 最小语义、黄金 SQL 与业务真值

### 改动

- 新增严格目录工件 `fixtures/chinook/catalog.yaml`，定义：
  - 销售额、订单数、平均订单金额。
  - 客户国家、客户城市、客户。
  - `Invoice → Customer` 多对一关系。
  - `Customer → Employee` 只用于证据验证，不进入首批可答路径。
- 新增 `scripts/bootstrap_chinook.py`：先装载真实物理目录和关系证据，再经同一治理门禁校验、发布 `chinook-v1`；失败不切当前版本。
- 新增 `eval/chinook/golden/cases.yaml` 及人工黄金 SQL、`eval/chinook/cases.yaml` 自然语言与结果题集；复用 `scripts/golden.py` 的归一化和独立校验，不复制一套黄金引擎。
- 扩展现有黄金 CLI：`scripts.check_golden --domain chinook` 使用 Chinook 目录与方言；默认仍运行银行集，两份报告分开。

### 首批黄金覆盖

- 三个指标的全局聚合。
- 国家、城市、客户分组。
- 国家 `eq/in` 过滤与 JOIN。
- 平均订单金额分母为零。
- 国家行权限、空行策略、表/列权限拒绝。
- 日期边界、quoted identifiers、跨 schema 名字。
- 三表员工姓名、InvoiceLine、Top N、delta 和不支持时间粒度的负例。

### 人工门禁

- 记录实际数据指纹、相关表行数和独立计算过程。
- 人工评审每条黄金 SQL 与标准结果后才能纳入测试。
- 不提供从编译产物刷新黄金 SQL 的命令。
- 数据版本变化时重新评审，不能只更新预期让测试通过。

## 阶段 5：PostgreSQL 只读执行器

### 改动

- 在 `execution.py` 定义 QueryService/QueryTools 所需的最小只读执行接口，复用 `QueryRows` 和稳定错误码。
- 新增 `app/engine/postgres_execution.py`：只读事务、statement timeout、lock timeout、连接/游标释放、`max_rows + 1` 和截断语义。
- 新增 `scripts/check_chinook.py`：要求显式 DSN，执行已评审黄金 SQL 对应的真实服务查询并核对人工结果；任何一步失败都返回非零，缺 DSN 时明确报告未运行。
- DSN 只从可信配置进入执行器；异常映射不泄露 DSN、驱动原文或 SQL 细节。
- 保持 SQLiteExecutor 行为与现有错误契约不变。

### 测试

- 新增 `tests/engine/test_postgres_execution.py`：零行、聚合 NULL、恰好上限、超限、超时无部分结果、只读拒绝和资源释放。
- 服务层替身证明澄清、编译失败、L4 失败、Agent 改写和权限拒绝均零执行。
- 使用显式 DSN 运行真实 PostgreSQL 集成套件；缺少 DSN 时报告未运行，不把 skip 写成通过。
- 对同一 SQL 比较人工真值、编译结果和实际 PostgreSQL 返回结果。

## 阶段 6：`--domain chinook` 启动与浏览器闭环

### 改动

- 调整 `scripts/serve.py`：增加 `--domain bank-mini|chinook`，默认 `bank-mini`。
- Chinook 使用：
  - `build/chinook/catalog.sqlite`
  - `build/chinook/app.sqlite`
  - `build/chinook/session.sqlite`
  - `WENSHU_CHINOOK_DATABASE_URL`
- 新增 Chinook 独立演示 principal：管理者、国家受限用户和无权限用户；不与银行身份混用。
- 根据 profile 加载演示问题与 cassette；缺语义、缺 DSN 或数据库不可用时启动失败，不回退银行。
- 复用同一个 create_app、QueryService、治理端点和聊天页面，不复制 HTTP 主链路。
- 保持现有银行 Docker 默认行为；本阶段不新增 Chinook Docker 初始化或 MCP 入口。

### 测试

- 新增 `tests/engine/test_chinook_domain.py`、`test_chinook_serve.py`。
- 验证默认启动仍等于显式 `--domain bank-mini`。
- 验证 Chinook 不加载银行 prompt、principal、SQLite 业务库和演示题。
- 验证两个域的聊天、会话、审计和治理版本互不串用。
- 验证国家受限用户、无权限用户、发布/回滚和服务重启恢复。
- 浏览器人工走通：提问、日期边界、分组、澄清、权限拒绝、历史和语义版本展示。

### 阶段门禁

只有真实 PostgreSQL 端到端查询和权限验收通过，才可把 Chinook 标为“最小闭环完成”；离线回放不算真实数据库验收。

## 阶段 7：真实模型评测、文档与交付

### 改动

- 让真实模型评测运行器显式接收领域运行配置，复用现有 judge 和报告格式；银行历史产物不改写。
- 建立 `eval/chinook/blind/cases.yaml`：未参与 Chinook 提示词迭代的独立题集，覆盖可答、应澄清、应拒答、权限和时间边界。
- 每题重复运行，记录模型、profile、语义 revision、代码提交、数据指纹、稳定性、延迟、token 和失败归因。
- 更新 README 启动说明、ARCHITECTURE 的领域装配与执行边界、DECISIONS 的领域/PostgreSQL 决策及 CONTEXT 当前状态。
- 真实输出只保留在本地 `eval/real/`；提交的报告不包含 DSN、密钥或业务敏感数据。

### 最终回归

依次执行并在提交信息或 CONTEXT 记录实际结果：

```powershell
uv run ruff check .
```

```powershell
uv run ruff format --check .
```

```powershell
uv run pytest -o addopts='' -q
```

```powershell
uv run python -m scripts.check_golden
```

```powershell
uv run python -m scripts.evaluate
```

```powershell
uv run python -m scripts.check_golden --domain chinook
```

```powershell
uv run --env-file .env python -m scripts.check_chinook
```

```powershell
uv run --env-file .env python -m scripts.evaluate_real --domain chinook --extraction-cases eval/chinook/blind/cases.yaml --repeats 3
```

每类结果单独列出，不合并成一个容易误解的“全部通过”；真实 PostgreSQL 或真实模型未运行时明确写“未验收”。

## 依赖与暂停点

- 阶段 1 无需外部资源，可直接实施。
- 阶段 2 的真实扫描需要用户提供 `WENSHU_CHINOOK_DATABASE_URL`；未提供前只能完成离线实现，不得生成假验收结论。
- 阶段 4 的标准结果必须人工评审；发现实际 schema 或时间语义与本文冲突时暂停并修订设计。
- 阶段 5、6 的真实完成以 PostgreSQL 实际执行为准。
- 阶段 7 需要真实模型密钥，不在默认 CI 运行。

## 完成后的下一步候选

这些不属于本计划完成条件：InvoiceLine 明细指标、流派/曲目分析、固定三表员工链路、月份序列、Top N、QueryPlan、多域检索和 Chinook MCP。根据首批真实问题与失败归因另立小设计，不在本计划中提前铺开。
