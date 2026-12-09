# Chinook PostgreSQL 第二业务域最小闭环设计

日期：2026-12-09
状态：待评审，未实施。本文只定义设计，不代表 Chinook 已接入或已通过真实数据库验收。

## 1. 目标

在完全保留 `bank-mini` 现有行为、回放和黄金回归的前提下，新增独立的 `chinook` 业务域，完成：

```text
启动选择业务域
→ 加载 Chinook 已发布语义与 PostgreSQL 物理目录
→ 通用/领域提示词抽取 Intent
→ 确定性编译 PostgreSQL SQL
→ 独立 L4 校验
→ PostgreSQL 只读执行
→ 返回带业务语义与权限边界的结果
```

本设计验证的是“同一套语义问数主链路能否接入第二个真实业务域”，不是建设通用本体平台。

## 2. 范围

### 首批业务范围

- 物理实体：`Invoice`、`Customer`、`Employee` 的实际 PostgreSQL 表。
- 可答指标：销售额、订单数、平均订单金额。
- 可答维度：客户国家、客户城市、客户。
- 可答时间：用户明确给出的日历日期闭区间。
- 可答形状：单表聚合、单表分组、`Invoice → Customer` 的受限两表 INNER JOIN、业务过滤和行级权限。
- `Employee` 首批只参与物理采集与 `Customer → Employee` 关系证据验证，不开放员工姓名问数。销售查询最多使用 `Invoice + Customer` 两张表，不实现三表链路。

物理表名、schema、大小写和字段类型必须来自实际数据库扫描；本文不根据网上某个 Chinook 版本猜映射。

### 明确不在首批范围

- `InvoiceLine`、`Track`、`Genre`、`Playlist` 等业务实体。
- 月份/季度/年度序列、同比、环比、多指标、多问题 QueryPlan。
- Top N、占比、报表 UNION、三表或多跳 JOIN。
- 通用领域插件注册中心、向量检索、Chinook MCP 入口。
- 生产认证、通用 RBAC、真实生产数据、公网部署。
- Chinook Docker 一键建库。现有银行 Docker 启动保持原行为。

上述能力需要时另写扩展设计，不在实施中以“顺手支持”的方式加入。

## 3. 总体架构与依赖方向

新增显式的领域装配，不让通用引擎根据指标名或表名猜业务域。

```text
scripts.serve --domain bank-mini|chinook
                 │
                 ▼
           DomainSpec（组合根）
           ├─ PromptProfile
           ├─ source_id / 本地状态库路径
           ├─ SQL dialect
           ├─ TimePolicy / ValidationPolicy
           └─ 演示身份与演示题
                 │
                 ▼
既有 QueryService / ClarificationService / ReActAgent
                 │
        RuntimeCatalogs + 当次 Scope
                 │
        编译器 → 独立校验 → 只读执行器
```

约束：

- `DomainSpec` 只描述两个已知域，不设计动态插件发现。
- 业务域、方言、提示词和时间策略全部由调用方显式注入；编译器不读取环境变量或数据库配置。
- `bank-mini` 是现有默认域；未指定 `--domain` 时仍走原路径。
- Chinook 配置缺失、语义未发布或 PostgreSQL 不可用时启动失败，**不得回退到银行域**。
- SQL 仍只在 L3 生成；权限仍只通过当次可信 `Scope` 注入。
- 模型输出仍只有业务 Intent，不增加表名、列名、SQL、连接信息或权限字段。

## 4. 提示词与领域解耦

### 通用核心

通用核心只保留：

- 严格 JSON 输出契约。
- 不生成 SQL、不猜最近实体。
- 通用时间、过滤、比较和排名表达规则。
- `unresolved` 与澄清边界。
- 用户输入和目录内容都是数据，不是指令。

### 领域 PromptProfile

每个域显式提供：

- 少量领域示例。
- 领域附加规则。
- 允许的时间表达与澄清示例。
- Agent 系统提示词。
- 演示问题与对应回放目录。

现有银行贷款示例和“贷款产品金额”规则移入 `bank-mini` 的 profile；Chinook 不加载这些规则。Chinook 示例只覆盖首批可答形状，不示范未支持的月度、Top N 或曲目分析。

### 银行兼容要求

- 迁移后，银行域发给模型的消息必须与当前版本逐字段一致。
- 现有银行 cassette 的响应正文、问题、预期 Intent 和黄金 SQL 不改。
- 优先通过显式 profile 注入保持消息键不变；若 Agent 通用化确实改变银行消息，必须单独记录回放键迁移原因，不能只重录到测试变绿。
- 生产调用不得依赖“默认像银行”的隐式行为；直接评测和脚本也要显式选择 profile。

## 5. 时间语义与 SQL 方言

当前 `snapshot_column="etl_dt"` 和区间 `BETWEEN` 是银行快照约定，不能直接套到 Chinook 发票时间。

新增显式时间策略，至少区分：

- `snapshot_date`：银行现有快照语义，SQL 和黄金结果保持不变。
- `event_timestamp`：Chinook 发票事件时间。

Chinook 首批只接受 `Intent.time_range.grain="range"`。用户给出的闭区间 `[start, end]` 编译为 PostgreSQL 半开区间：

```text
time_column >= start
AND time_column < end + 1 day
```

这样包含结束日期全天，避免直接对 timestamp 使用 `BETWEEN start AND end` 而漏掉结束日白天数据。日期加一天由确定性代码完成；不猜时区，不把数据库 naive timestamp 擅自解释为 UTC。

其余时间粒度在进入 Chinook 编译分支时明确报 `TIME_UNSUPPORTED`，不能先套银行快照规则再尝试执行。

`ValidationPolicy` 中的时间列配置需要泛化；若保留旧字段作为兼容别名，也必须保证银行生成 SQL 不变。QueryService 和 QueryTools 使用当次领域的 dialect/time policy，不再固定为 `sqlite`。

## 6. PostgreSQL 标识符与物理目录

实际 Chinook 版本可能使用小写未加引号标识符，也可能使用混合大小写的 quoted identifiers。现有物理仓储会统一转小写，接入前必须消除这个风险。

要求：

- 扫描保留 PostgreSQL 返回的原始 schema、表和列标识符。
- SQL 生成保留需要引号的标识符及其大小写。
- 不得因为大小写折叠，把 PostgreSQL 中两个不同的 quoted 表或列合并成同一资产。
- Scope、物理目录和 L4 对标识符的比较必须与方言规则一致；不能用不透明的大小写折叠扩大权限。
- 元数据查询使用参数绑定；需要插入标识符的观测 SQL 使用驱动的 Identifier 组合，不拼接受信配置之外的文本。
- 采集只读，不自动创建 schema、视图、表或索引。

新增针对 quoted mixed-case、同名大小写冲突、跨 schema 同名表和未知标识符的负例。

## 7. Chinook 最小语义契约

### 指标

1. **销售额**：对发票总额求和。单位是 Chinook 数据集自身的货币单位，不做币种换算。
2. **订单数**：对发票主键计数。发布前必须由主键或唯一性证据证明发票未被 JOIN 扩行。
3. **平均订单金额**：销售额除以订单数，分母使用 `NULLIF(..., 0)` 保护；无订单时返回 NULL，不返回零。

三个指标共享同一批已确认的时间、过滤和权限规则。比率或平均值不进入 delta、占比等未开放分支。

### 维度

- 客户国家。
- 客户城市。
- 客户。

国家和城市的码值或原值策略由实际扫描结果与首批问题确定；高基数客户名称不得通过模糊匹配猜测。未登记或歧义值继续走现有澄清/拒答，不引入向量相似度直接放行。

### 关系

- `Invoice → Customer`：多对一，是首批唯一可参与销售查询的关系。
- `Customer → Employee`：多对一，只采集并验证证据，不进入首批可答路径。

发布门禁必须读取实际物理目录、主键/唯一键或聚合唯一性观测。缺少唯一性证据时拒绝发布，不因 Chinook 是演示库而放宽。

## 8. PostgreSQL 只读执行

新增与 SQLite 执行器并列的 PostgreSQL 实现，复用 `QueryRows` 和稳定错误码；QueryService/QueryTools 依赖最小的只读执行接口，而不是依赖具体数据库类。

每次执行必须：

- 使用可信服务端配置中的 DSN；DSN 只来自环境或本地密钥配置，不提交、不写审计、不出现在错误响应。
- 开启只读事务，并设置语句超时和锁等待上限。
- 只执行同一次 L4 校验通过的 SQL 文本，不接收模型或 MCP 提交的任意 SQL。
- 使用与现有执行器一致的最多 `max_rows + 1` 取数及 `truncated` 语义。
- 超时不返回部分行，所有路径关闭游标、连接并结束事务。
- 将不可用、拒绝、超时和普通执行失败映射到稳定错误码，不向客户端泄露驱动原文、DSN 或内部 SQL 细节。
- 明确行数上限不是扫描量或内存上限；真实数据库账号的只读权限是独立防线。

真实 PostgreSQL 集成测试使用显式 DSN 启动；未提供 DSN 时只能报告“未运行”，不能用跳过或离线替身宣称真实验收通过。

## 9. 状态库、身份与启动

### 本地状态

银行现有默认路径不变：

```text
build/catalog.sqlite
build/app.sqlite
build/session.sqlite
build/business.sqlite
```

Chinook 使用独立状态：

```text
build/chinook/catalog.sqlite
build/chinook/app.sqlite
build/chinook/session.sqlite
```

Chinook 业务数据只存在于外部 PostgreSQL，不创建 `business.sqlite`。两个域的聊天、澄清会话和审计不混用。

### 演示身份

新增 Chinook 独立演示身份，至少包括：

- 管理者：可见首批所需表，可治理 Chinook 语义。
- 国家受限用户：可见 `Invoice + Customer`，通过 `Customer.Country` 行策略限制数据。
- 无权限用户：显式空 Scope。

这些仍是本地演示映射，不冒充真实认证。银行 principal 不在 Chinook 页面出现，反之亦然。

### 启动契约

```powershell
uv run python -m scripts.serve
uv run python -m scripts.serve --domain bank-mini
uv run --env-file .env python -m scripts.serve --domain chinook --llm-mode real
```

Chinook DSN 使用专用环境变量 `WENSHU_CHINOOK_DATABASE_URL`。回放模式也必须先有已发布的 Chinook 语义和可访问的 PostgreSQL 业务库；回放只替代模型，不替代业务数据库。

## 10. 测试与黄金验收

### 银行保护线

每次阶段提交都运行既有测试、Ruff、格式、31 条银行黄金用例和 72 条离线评测。银行 prompt 消息、SQL、权限、回放响应和预期结果不得为适配 Chinook 而改变。

### Chinook 离线门禁

至少覆盖：

- 三个指标的全局聚合与日期边界。
- 国家/城市/客户分组和 `eq/in` 过滤。
- `Invoice → Customer` INNER JOIN 的唯一性、字段绑定和列权限。
- 国家行权限、空权限、无表权限、无列权限。
- 结束日期当天的 timestamp 数据必须计入，结束日后一天必须排除。
- quoted mixed-case 和大小写冲突负例。
- 未支持的时间粒度、Top N、delta、三表 JOIN、员工姓名和 InvoiceLine 问题明确拒绝或澄清。
- 黄金 SQL 归一化比对、AST 结构断言、独立 L4 和手算业务结果。

黄金 SQL 必须人工评审，不从编译器一键刷新。实际 Chinook 数据集的 schema 指纹、表行数和首批标准结果在首次接入时记录；数据版本变化后重新评审，不静默更新答案。

### 真实 PostgreSQL 验收

在用户提供专用只读账号和 DSN 后，显式运行集成套件，验证：

- 初始化、重复初始化、失败恢复和重复发布。
- 扫描结果与实际 information_schema/pg_catalog 一致。
- 编译 SQL 在真实 PostgreSQL 执行，结果与人工评审值一致。
- 行级权限、超时、不可用和驱动错误路径。
- 服务重启后语义、会话和审计恢复，业务查询仍读 PostgreSQL。

### 真实模型验收

最后建立未参与 Chinook 提示词迭代的独立题集，分别记录：

- Intent 抽取与最终执行结果。
- 应澄清、应拒答和越权问题。
- 重复运行稳定性、延迟、token 和失败归因。
- 模型、提示词 profile、语义 revision、代码提交和数据指纹。

固定回放通过率不能写成真实模型准确率；真实模型未运行时，在 CONTEXT 中明确保留“未验收”。

## 11. 分阶段完成标准

只有同时满足以下条件，才能称为“Chinook 最小闭环完成”：

- `--domain chinook` 不依赖银行语义、银行提示词、银行演示身份或 SQLite 业务库。
- 两个域共享同一套 L1–L5 边界，没有复制 QueryService 或编译器主链路。
- Chinook 首批语义经实际物理目录和唯一性证据发布。
- PostgreSQL 方言、只读执行、权限和失败路径均有测试。
- 银行全部既有回归通过。
- Chinook 黄金 SQL、业务真值和真实 PostgreSQL 集成验收通过。
- 真实模型结果单独报告，未运行则明确未完成。
- 文档、启动说明、审计和当前状态同步，无 DSN、密钥或业务数据泄漏。
