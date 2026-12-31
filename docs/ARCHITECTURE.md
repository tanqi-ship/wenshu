# 架构

本文描述 wenshu 的目标架构和已实现的查询链路。各模块的交付状态见 [CONTEXT.md](CONTEXT.md)。

决策理由见 `DECISIONS.md`；里程碑见 `ROADMAP.md`。

## 系统目标（M6–M9）

```text
业务库物理目录 → 语义配置 → 草稿校验 / 回归 → 发布 catalog_revision
                                                   │
聊天 / HTTP / MCP → 问数服务 → L1 Intent → L2 读取同一语义快照和当次 Scope
                                         ├─ A → L3 编译
                                         ├─ B → ReAct 探索 → 工具提交 Intent → L3 编译
                                         └─ 澄清 / 拒答
                                              L3 SQL → L4 校验 → L5 只读执行
                                                               → 结果、会话与审计
```

- **语义治理**。从业务库已有表列建立物理目录，配置指标公式、单位与粒度、维度、精确码值及关系。发布前核对连接键、方向、基数与 JOIN 扩行风险。失败的草稿保留在编辑态，回滚通过切回已发布快照完成。`SemanticRepository` 为两条路由提供同一版本的 `SemanticCatalog`。物理表结构的校验目录继续为 L4 提供独立依据。
- **聊天与会话**。聊天页通过服务层管理会话、补答、结果展示和查询轨迹。在现有澄清状态上保存已确认的业务槽位与语义版本。每次请求从可信调用方取得当次 `Scope`，会话历史和工具输出只作为上下文。SQL 与轨迹的展示按调用方权限控制；**默认响应与留存只给摘要，不给 SQL 原文**（ADR-0031/0032）；本地聊天页可显式请求当次 SQL 与流水线步骤，默认关闭且不落库（ADR-0034）。已落地：`app/api/` 提供 HTTP 边界与单文件聊天页，`app/engine/chat.py` 存线程与消息（与澄清会话分两层），`app/engine/principals.py` 把调用方标识映射成当次 Scope。
- **Agent 与 Tools**。L2 固定路由，路由 B 在预算内通过白名单工具查语义、尝试候选 Intent 或澄清。可执行的 Intent 进入 L3–L5，工具参数与权限由服务端校验。MCP 复用内部工具边界。Agent 直接写 SQL 已由 ADR-0054 立项为引擎 B（须过独立 AST Scope 重写与独立 L4 fail-closed）。
- **运行边界**。本地配置和演示数据足以独立运行与回归。`auto-ontology` 用于设计参考和经审查的局部代码复用。语义建模、版本治理和查询闭环由 wenshu 提供（ADR-0019）。

---

## 平台存储统一目标（S-1，ADR-0057）

平台自身数据不再散落在多个 SQLite 文件，统一存入**一个 PostgreSQL 17 + pgvector 数据库（`wenshu`，镜像 `pgvector/pgvector:pg17`）**，内部用四个 schema 表达逻辑隔离：`control`（工作区/成员/域登记/行权限配置/控制面审计）、`catalog`（数据源连接登记、物理目录、扫描任务与差异、`OntologyGraph` 本体图谱、`MetricDef` 快照与发布版本指针）、`runtime`（聊天线程/消息、会话状态、`query_run` 运行审计、LangGraph checkpoint）、`vector`（pgvector 向量索引，可重建）。存储访问用 **SQLAlchemy Core**，DDL 用 **Alembic**（显式 `alembic upgrade head`，应用启动只读校验版本并 fail-closed）。

被查询的**业务数据**独立放在业务库（不同 database/实例或本地 SQLite fixture），由**只读账号**访问。一句话区分：**平台配置与运行账在平台 PG；被问的业务数据在业务库**。S-1 批次在 N-1 本体代码之前完成（只搬存储不改业务逻辑），随后本体新表直接建在平台 PG 的 `catalog` schema 下。

S-1.1 已落地底座：`platform-db` 默认 Compose 服务（端口 5435）、`alembic==1.20.1` 依赖、`app/platform_db/tables.py`（33 张基线表 Core 定义，含 `catalog`→`control.domain` 跨 schema 外键）、Alembic 基线 `20261231_0001`（迁移脚本自包含不引用运行时 metadata，SQLite 的 `meta`/`schema_migration`/`component_migration` 账本不迁入 PG，由 `public.alembic_version` 统一接管）以及 `check_platform_schema_ready`（`postgresql_readonly=True` 只读会话核对 `public.alembic_version` 与代码 heads 一致，缺失或不符一律抛 `PlatformSchemaNotReadyError`，绝不自动 DDL）。时间戳列在过渡期保留 ISO-8601 文本类型以维持既有排序/比较语义；布尔列改用 PG `BOOLEAN`（仓储迁移时转换旧 0/1）。

S-1.2 已将控制面切到 PG：`ControlRepository`（SQLAlchemy Core 显式事务 + PG upsert，业务错误整体回滚）接管 `control` 五表与 `catalog` 下的数据源连接、扫描任务和扫描差异（含控制审计同事务提交），退役平台控制库的 `meta`/`schema_migration`/`component_migration` 账本；默认工作区 `default` 由独立数据迁移 `20261231_0002` 播种。装配入口改收 `control_url` / `control: ControlRepository`，启动仅做只读 Alembic 版本校验（`CONTROL_STORAGE_ERROR` / `SCHEMA_VERSION_UNSUPPORTED` fail-closed）；`/api/ready` 的 `control_store` 探针也改查 PG `alembic_version`。

S-1.3 与 S-1.4 已完成 `runtime` 与 `catalog` 切换，**S-1 平台存储统一全部落地**（当前 Alembic head 为 `20261231_0004`）：聊天/审计/澄清会话/`query_run` 仓储（S-1.3）与 `PgSemanticRepository`/`PgPhysicalRepository`/`SemanticGovernance`（S-1.4）均用 SQLAlchemy Core 读写平台 PG 并共享 `control.engine` 连接池。`runtime` 的 `chat_thread`/`query_run`/`clarification_sessions` 与 `catalog` 的 20 张语义/物理表均带 `namespace` 列（复合主外键含 `namespace`），由 `namespace_for_locator`（`ns_<sha256[:24]>`）把过渡期路径/存储标识映射为稳定逻辑命名空间——`catalog_db`/`--catalog-db` 自此只是逻辑定位符，不再创建或打开目录 SQLite 文件。治理 `publish_draft`（快照+发布记录+`semantic_state.current_revision` 指针）与 `rollback`（回滚日志+指针）、以及扫描 `apply`（物理快照+`mark_scan_applied`）都在单个 PG 事务内提交。`/api/ready` 的六个检查项全部查 PG；MCP（`serve_mcp --url`）从 PG 加载运行时目录。平台侧 `app/engine/migration.py`、`component_migration`/`meta`/`schema_migration` 账本退役，统一由 `public.alembic_version` 接管；旧 SQLite 平台数据通过一次性脚本 `scripts/import_legacy_sqlite.py`（只读源、单事务幂等插入、重置 Identity 序列、失败整体回滚）导入。

---

## 本体图谱与双引擎目标架构（2026-12-31 定调，ADR-0053～0057）

项目定位为个人作品项目，**不做多租户 tenant 模型**，保留工作区/成员角色作轻量归属与权限载体。在原有语义治理与 `Scope` 权限底座之上，新增参考 NVIDIA Auto Ontology（Apache-2.0）概念模型的本体图谱层，并将模型直写 SQL 从受限实验升级为正式的引擎 B：

```text
                   不可变 catalog_revision（同一版本快照，共同发布/回滚）
        ┌──────────────────────────────────┬───────────────────────────┐
        │ OntologyGraph（新增独立本体层）     │ SemanticCatalog（现有指标层） │
        │ Term / ColumnAttribute /         │ MetricDef / DimensionDef /   │
        │ SQLAttribute / SemanticFK / 认证  │ RelationDef / ReportDef      │
        └───────────────┬──────────────────┴──────────────┬────────────┘
                        │ 显式映射 + 发布一致性门禁（强制）  │
                        ▼                                 ▼
   混合检索：关键词/同义词 + pgvector 向量召回 → 云端 Reranker 精排 → SemanticFK BFS Join 路径
                        │
              问题（含追问改写）→ 确定性路由/分流
             ┌──────────┴───────────┐
             ▼                      ▼
   引擎 A：L3 确定性编译         引擎 B：LangGraph StateGraph 工具循环（retrieve/run_sql/submit）
   Scope 由编译器注入            候选 SQL → 独立 AST Scope 重写器（行子查询/列裁剪）
             │                      │ → 独立 L4（重解析 SQL 文本，fail-closed）+ fanout/0行核对
             │                      │ → Scope 与预算门禁；assumptions 口径假设披露
             └──────────┬───────────┘
                        ▼
                L5 只读执行 + 脱敏审计 + 来源引擎标记
                        ▼
     React 19 SPA：普通用户聊天工作台（答案结论、ECharts、口径卡、上下文标签）
                   / 管理端三区（数据接入、本体图谱工作台、发布与权限运行治理）
```

关键约束：① `OntologyGraph` 与 `MetricDef` 通过显式映射绑定，发布前必须过表达式规范化等价、物理列存在和关系一致性校验，**不一致整笔拒发，不允许静默分叉**；本体草稿的 `certified` 标记保护人工修改不被自动重生成覆盖。② 引擎 B 的 AST 重写器与 L4 校验器代码独立，L4 只接收 SQL 字符串并自行重新解析；遇到递归 CTE 等无法证明权限安全的结构直接拒绝；PG RLS 仅作未来可选增强。③ 引擎层纯函数（编译、重写、L4、Scope）不 import LangChain/LangGraph 类型；pgvector 只是按 `catalog_revision` 隔离、可从平台 PG `catalog` schema 快照重建的索引，不是权威事实源。④ 向量检索只用于概念召回，码值/机构编码值级映射仍走精确匹配与登记别名（ADR-0002）。


S-1.3 已将 `runtime` 仓储与探针切到 PG：`ChatStore`、`AuditStore` 与 `PgSessionStore` 分别读写 `runtime.chat_thread`/`chat_message`、`runtime.query_run`/`audit_event` 与 `runtime.clarification_sessions`，连接池复用 `control.engine`；`initialize()` 只读校验 Alembic 版本。由于基线表主键不带域维度，迁移 `20261231_0003` 为运行表增加 `namespace` 列并扩大会话表主键，过渡期用 `namespace_for_locator(存储标识)` 派生稳定命名空间，使同一 `StorageLayout` 重启后命中同一命名空间、不同域/测试实例互不串数据。`summarize_query_runs` 与 `/api/control/query-runs` 按 `layout.application_store`（缺省回落 `domain.app_db`）的命名空间聚合，`/api/control/runtime-migrations` 与各运行探针在 `postgresql_readonly=True` 会话中核对 `alembic_version` 与 `to_regclass`，不建库建表也不自动自愈。平台应用/会话 SQLite 文件与 `session/sqlite_store.py` 已退役（`catalog` 语义治理与物理目录 SQLite 留待 S-1.4）。
---

## 运行时持久化

> **存储演进提示**：本节下方保留的是 M6–M7 时期按物理文件（`catalog.sqlite`/`app.sqlite` 等）拆分的逻辑模型描述。逻辑上的三类职责（目录与语义、应用与审计、业务数据）仍然成立；物理载体在 **S-1 批次起按 ADR-0057 统一收归平台 PostgreSQL 的 `catalog`/`runtime` schema**（不再按多个 SQLite 文件拆分）。

YAML 只承担语义模型的导入导出、fixture、离线回归、审查、备份和回滚工件。聊天、版本发布和查询轨迹由数据库持久化。

```text
┌──────────────────────────┐
│ 业务数据库                │
│ 业务表 / 维表 / 报表表    │  ← wenshu 只读
└─────────────┬────────────┘
              │ 物理目录扫描和关系证据
┌─────────────▼────────────┐
│ catalog database          │
│ data_source               │
│ physical_table/column     │
│ keys / relation_evidence  │
│ semantic draft/revision   │
│ metric/dimension/relation │
│ validation/publication    │
└─────────────┬────────────┘
              │ load(revision)
              ▼
       immutable SemanticCatalog

┌──────────────────────────┐
│ application database      │
│ conversation/message      │
│ state/context             │
│ tool_call/query_run       │
│ answer/audit_event        │
└──────────────────────────┘
```

### 业务数据库

业务数据库保存被查询的物理表、维表、报表表和桥接表。wenshu 通过只读连接访问它。wenshu 不在语义库里复制业务行，也不替业务库创建关系表。缺少桥接表时，需要先由业务数据治理流程创建，再由物理目录扫描和语义配置登记。

### 目录与语义库

目录库回答“业务数据库有什么”。语义库回答“这些表和列在问数中代表什么”。两者可以落在同一个 SQLite 文件的不同表集合中，逻辑边界保持分开。

物理目录至少保存数据源、schema、table、column、主键、候选外键、唯一性和空值统计、扫描批次以及关系证据。语义模型至少保存指标来源和公式、单位、行粒度、时间粒度、可加总性、维度口径、精确码值、别名、关系基数和报表固定粒度。

语义修改先写入草稿版本。确定性语义校验和黄金/结果回归通过后，创建不可变的 `semantic_revision`。发布记录当前版本和变更哈希。回滚通过切换到已有版本完成，不覆盖历史记录。

`SemanticRepository.load(revision)` 可以从 SQLite 或 PostgreSQL 读取指定版本，再构造内存中的 `SemanticCatalog`。编译器只接收这个快照，不在生成 SQL 的过程中查询目录库。

**已落地（M6 批次 1，ADR-0025）**：`semantic/repository.py` 的 `SqliteSemanticRepository` 已实现这一步——
按不可变 `revision` 整份写入与读回指标、维度（含 level 与码值）、关系和报表，
与当时的硬编码目录逐字段含顺序等价，编译产物不变。
两个实现细节：外键**不用** `ON DELETE CASCADE`（被引用的实体删不掉，才能从存储层杜绝半份 revision）；
这里的内容哈希覆盖遍历顺序，与 `clarify/session` 里那个基于 `business_context` 的会话摘要哈希不是同一回事。

**YAML 工件（批次 2，ADR-0026）**：`semantic/catalog_document.py` 负责目录↔文档的纯函数转换，
`scripts/catalog_yaml.py` 负责序列化与 CLI。一个工件装整份目录，顶层固定带 `schema_version` / `revision` / `source` / `note`；
键集必须完全匹配（少字段不按默认值补）、顺序用列表表达、不写内容哈希。
PyYAML 不进入 `app/`，因此运行时依赖未变。

**物理目录（批次 3，ADR-0027）**：`semantic/physical.py` 保存 `data_source`、`physical_table`、
`physical_column`、`physical_key`、`relation_evidence`，**不绑 revision**：它描述业务库当前的客观结构，
而语义 revision 描述对它的解释。`load_catalog(source_id)` 产出校验用的 `Catalog`，与 `validation_catalog()` 等价；
`scan_sqlite` 从真实库只读采集表/列/主键，`scan_uniqueness` 只做聚合观测连接列是否唯一。
键与关系证据由批次 4 的发布门禁消费（核对 `cardinality` 声明与扩行风险）。
注意一个既有事实：minimal SQLite 只有 2 张表，而校验目录覆盖演示域 6 张；黄金集与离线评测只编译+校验、不执行，
所以演示域装载与语义层同源，真实采集另用 minimal 库验证。

**治理状态机（批次 4，ADR-0028）**：`semantic/governance.py` 保存 `semantic_draft`、
`semantic_validation_run`、`semantic_publication`、`semantic_rollback`、`semantic_state`（当前版本指针）。
草稿复用批次 2 的文档格式；`validate_catalog` 是**纯函数**，一次报出全部问题，四类检查对应
指标来源、别名歧义、非法关系、高风险基数。公式用编译器的 `parse_metric_formula` 展开后核对列，
基数核对靠批次 3 的观测证据与单列唯一键，两者都没就拒绝发布。
发布先写不可变 revision 再切指针（顺序就是失败安全保证）；回滚只切指针、不删数据，
且目标必须是曾经发布过的版本。YAML 导入已接上同一套门禁。
`QueryService` 读 `current_revision` 的接线属于批次 5。

### 应用与审计库

应用库保存会话、消息、待澄清 Intent、已确认槽位、工具调用、查询运行、答案摘要和审计事件。每次查询运行绑定 `catalog_revision`、路由、当次 `Scope` 摘要、**SQL 摘要**、L4 结果码、执行耗时和行数。
敏感的权限原文、模型密钥和不必要的完整结果不进入审计日志；**SQL 原文也不存**——`WHERE` 里带权限谓词，存它等于把权限原文抄进审计库（ADR-0029）。
已落地部分：`app/engine/audit.py` 的 `query_run` / `audit_event`（`app.sqlite`），以及 `semantic/loading.py` 的运行时目录加载；`tool_call` / `answer` 属 M8。

会话恢复依赖持久化的消息和结构化状态。上下文记忆只保存可验证的业务事实和运行轨迹，不把未经确认的模型猜测写成长期事实。

### 向量存储

向量存储是可选组件。向量记录必须关联实体、`catalog_revision`、embedding 模型、内容哈希和时间。向量召回只能为 Agent 提供候选，不能替代精确的指标、维度、码值、关系和权限检查。第一版可以使用精确查找和全文检索，暂不引入向量数据库。

### 运行模式

```text
开发与离线回归：catalog.sqlite + app.sqlite + business_fixture.sqlite
集成部署：PostgreSQL catalog/app/audit schema + 独立只读业务数据库
语义交换：YAML import/export，不作为聊天和发布的主存储
```

详细表边界和验收条件见 ADR-0020。

### HTTP 入口与聊天（M7a 已实现）

`app/api/` 是最小 HTTP 边界，`create_app` 工厂显式注入依赖，无全局单例与 lifespan 副作用：

| 端点 | 作用 |
|---|---|
| `POST /api/ask` | 新提问或补答（同一入口，两种模式互斥） |
| `GET`/`POST /api/threads` | 本人线程列表 / 新建 |
| `GET /api/threads/{id}/messages` | 历史消息（只有摘要） |
| `GET /api/sessions/{id}` | 只读会话状态，零模型调用，供重开后取回 version 继续补答 |
| `GET /api/principals` | 调用方标识与显示名，不含 Scope |
| `GET /` | 单文件聊天页（原生 `fetch`，无前端构建链） |

**权限**：默认调用方只带 `X-Principal` 头，身份由 `IdentityProvider`（`app/engine/identity.py`）解析，输出 `subject_id`、工作区成员与角色、查询用 principal（含当次 Scope）；请求体没有 Scope 字段。当前默认实现是本地开发适配器 `LocalIdentityProvider`，内部查服务端固定的 `PrincipalRegistry`，不是认证，也不列可用标识。所有 HTTP 边界（含治理、控制面、数据源、扫描与本地 SQL 探索）都经 `IdentityProvider` 解析身份，不再直查注册表。

可选成员绑定模式（C-14，ADR-0049）：`JwtIdentityProvider`（`app/engine/identity_jwt.py`）只做 JWT 离线验签（本地密钥，`principal` 恒为空，不读 token 角色声明），由 `MemberBoundIdentityProvider` + `MemberScopeBinder` 按绑定工作区的实时成员关系推导治理权限（角色映射）与查询 Scope（服务端逐主体 Scope profile，角色不直接决定行范围）。`scripts.serve --identity-mode jwt-member` 显式启用；密钥缺失或无效直接启动失败，JWT 模式下不接受 `X-Principal`。MCP（`scripts/serve_mcp.py`）为本地 stdio 入口，经 `LocalIdentityProvider` 绑定启动参数指定的 principal。

前端身份入口：`IdentityProvider` 实现通过 `frontend_auth_mode`（`local`/`jwt`）经 `/api/demo` 暴露给页面。`local` 模式聊天页使用 `X-Principal` 下拉框；`jwt` 模式聊天页隐藏下拉框并显示密码型令牌输入框，先经 `/api/control/me/identity` 与 `/api/threads` 验证后写入 `sessionStorage`（固定键 `wenshu.jwtToken`，不进 URL/localStorage/日志，可一键清除）。`buildAuthHeaders` 保证 jwt 模式只带 `Authorization: Bearer`、local 模式只带 `X-Principal`（即使会话里残留旧 token 也不混入）；其他同源页面（`semantics`/`datasources`/`scans`/`governance`）在 `sessionStorage` 有 token 时附带 Bearer 头，最终信任哪个头仍由服务端 `IdentityProvider` 裁决。
principal 是服务端固定的本地演示映射。`scripts.serve` 默认监听 127.0.0.1 并使用回放，通过 `--llm-mode real` 可由模型工厂注入真实客户端。该客户端供 L1 初始理解、澄清补答和受控 Agent 共用。

聊天响应可从查询审计读取路由、语义版本与工具步骤；显式 debug 的成功回答另带当次 SQL 与流水线步骤（ADR-0034）。历史消息只显示路由与工具步骤，通过 `run_id` 关联对应运行。

**错误契约**：业务拒答 200；输入无效 400；未识别调用方 401；不存在或跨 owner 404（同码同体）；
版本/线程冲突 409；编译或校验失败 422；模型或业务库不可用 503；执行超时 504；其余技术失败 500。
默认响应不回传 SQL 原文、权限值、prompt 片段或 `problem.render()`；仅显式 `debug: true` 的成功回答返回当次 SQL 与步骤，且不进入历史与审计（ADR-0034）。

**留存**：聊天消息与审计只存摘要（状态、行数、耗时、摘要哈希），数据行只在当次响应返回。
聊天线程与澄清会话分两层：一个线程容纳多次提问，每次提问一个现有澄清会话。详见 ADR-0029～0034。

### 第二业务域装配（Chinook 已实现）

第二业务域不复制主链路，而是把领域差异收进显式 `DomainSpec`：

- `BANK_MINI_DOMAIN`：SQLite、`snapshot_date` 时间语义、银行提示词 profile。
- `CHINOOK_DOMAIN`：PostgreSQL、`event_timestamp` 半开区间、Chinook 提示词 profile、空机构列策略。

`scripts.serve --domain bank-mini|chinook` 显式选择装配；默认仍是银行，路径与行为不变。Chinook 使用独立的 `build/chinook/{catalog,app,session}.sqlite`，业务数据只来自 `WENSHU_CHINOOK_DATABASE_URL` 指向的只读 PostgreSQL。启动时先加载已发布语义、探测只读连接并检查回放 cassette；缺 DSN、未发布语义、数据库不可用或 cassette 缺失直接失败，不回退银行（ADR-0038）。

Chinook 的 `PrincipalRegistry` 与银行完全分开：管理员可治理；美国客户经理带 `customer.country = 'USA'` 行策略；无可见表用于权限负例。查询仍走同一 `create_app`、`QueryService`、L4 和聊天页；L5 换成 `PostgresExecutor`（READ ONLY、statement/lock timeout、`max_rows+1` 截断和稳定错误码，ADR-0037）。发布/回滚只替换 `QueryService.semantic`，执行器与领域策略保持不变。行策略表可见但无法安全关联时 fail-closed（ADR-0036）。

事件时间另支持三类形状（ADR-0044）：区间全局 Top N、按月/季/年分组（`DATE_TRUNC` 截断后分组，投影 `period`）、两个区间的 delta（`time` + `base_time`）。跨表维度与 delta / 全局 Top N 的组合由 `ValidationPolicy.allow_join_with_delta_and_top_n` 控制，Chinook 开启、银行关闭；关联的多对一/右端唯一约束不变。

第二批起 Chinook 还打开 `allow_multi_hop_joins` 并把 `max_tables_plain` 提到 4（ADR-0045），
销售代表这类只能经桥接表到达的维度才问得出来。第三批将 Chinook 上限提高到 6、配置 `time_table="invoice"`；银行仍是受限双表（ADR-0046）。

真实模型盲测与回放分离：回放 cassette 只替代模型，不替代 PostgreSQL；盲测结果见 `docs/EVALUATION.md`，不能当作生产准确率。

### 语义治理端点（M7b 批次 1 已实现）

`app/api/governance.py` 把 M6 的治理层暴露成 HTTP，不新写治理逻辑：

| 端点 | 作用 |
|---|---|
| `GET /api/catalog?revision=` | 读一个版本的整份文档（缺省为当前版本） |
| `GET /api/revisions` | 已发布版本列表与元信息，标出当前版本 |
| `GET /api/diff?before=&after=` | 逐命名空间差异，顺序变化单独报 |
| `GET`/`POST /api/drafts`、`GET /api/drafts/{id}` | 草稿列表 / 提交 / 读回原始文档 |
| `POST /api/drafts/{id}/validate` | 确定性校验，返回问题清单（不抛异常） |
| `POST /api/drafts/{id}/publish` | 校验通过才发布并切当前版本 |
| `POST /api/rollback` | 切回一个曾经发布过的版本 |

**治理权限与查询权限分开**：`Principal.can_govern` 默认 False。上表全部端点（含读侧）
都要求治理权限，已识别但无权返 403，未识别返 401。**权限在 middleware 里先拦**：
FastAPI 先校验请求体再进路由，只在路由里查权限会让未授权者用非法 body 得到 400，
把参数形状泄出去。

**版本差异**：`semantic/diff.py` 比文档而不比对象，`relations` 用连接四元组作标识。
顺序变化单独报 `reordered`，因为遍历顺序决定别名命中与列排布；元信息不算语义变化。
判据与 `content_hash` 一致：语义相同当且仅当哈希相同。

**换版机制**：发布/回滚后用 `dataclasses.replace` 换掉整个 `QueryService` 实例（只换
`semantic`），查询侧读 `app.state`。换的是实例，不是让编译器查库，ADR-0020 第 6 条不变；
物理目录不随 revision 换（ADR-0027）。旧会话续轮时由澄清层自己给出 `restart_required`，
治理端点不改会话。详见 ADR-0033。

### 控制平面与数据源接入（产品化批次 0-5，ADR-0042/0043）

控制注册表回答"有哪些域、每个域连哪个库、扫描过没有"，是装配参数的登记处，**不存语义与权限**：

| 表 | 内容 |
|---|---|
| `domain` | 域装配记录：`domain_code`（指向 `DomainSpec`）、`principal_set`（指向 principal 工厂）、catalog/app/session 路径、`source_id`、cassette 列表、启用位 |
| `datasource_connection` | 数据源连接：kind（`sqlite`/`postgresql`）、DSN、允许 schema/table |
| `scan_job` / `scan_diff` | 扫描任务（结构快照 + 稳定指纹）与十类结构差异 |

本地文件 `build/control.sqlite`（不提交）。CLI `uv run python -m scripts.control init --with-defaults|list|show`。DSN 明文存本地控制库，不出现于 `repr`、`public_view()`、响应和错误消息；只支持 sqlite/postgresql。

**域装配**：`scripts.serve --domain <domain_id>` 先查控制库。命中则 `build_registered_app` 按记录装配——库路径、`source_id`、`DomainSpec`（方言/策略/prompt profile）、principal 工厂、执行器（按 kind 选 `SQLiteExecutor`/`PostgresExecutor`）都来自注册表；`source_id` 与 `DomainSpec` 不一致、未知 `principal_set`、kind 非法、三库同文件都在装配前拒绝。**显式给了任何 `--*-db` 路径参数时仍走旧硬编码装配**，现有命令不变。注册表路径失败即启动失败、不回退银行、不自动 bootstrap（缺域/停用/未发布语义/库不可用/cassette 缺失）。银行演示域业务库自动 seed 仅对 `domain_code = bank-mini` 生效（ADR-0042）。

**数据源接入闭环**：数据源列表/注册/删除/连接测试（`/api/datasources`，`/datasources` 页）→ 只读扫描出结构快照与差异（`/api/scans`，`/scans` 页，十类表/列/键/关系证据差异，扫描不写物理目录）→ 人工确认后 `apply` 在同一事务写入物理目录，重复应用被拒。扫描失败只回稳定错误码、不含 DSN。

**前端**：页面与静态资源在根目录 `frontend/`，FastAPI 同源托管，无构建链；页面只调用既有 HTTP 契约，语义配置页（`/semantics`）提交整份文档复用 `POST /api/drafts`（ADR-0043）。

---

## 一、六层，以及每层的"确定性与否"

| 层 | 模块 | 输入 | 输出 | 是否调模型 | 失败方式 |
|---|---|---|---|---|---|
| **L0** 输入边界 | `engine/semantic`, `Scope` | 配置数据 | `SemanticCatalog`, `Scope` | ❌ | 配置错误（启动时/加载时暴露） |
| **L1** 理解 | `engine/understanding/` + `llm.protocol` | `question` + 业务目录 | `ExtractionResult(Intent, Completion)` | ✅ **单轮抽取 1 次** | `ExtractionError` / 原模型异常；单轮准备层仅选择性转澄清 |
| **L2** 门禁 | `clarify/preparation.py` + `coverage/` + `query.py` | 已验证抽取结果 + 业务目录 + 当次 Scope + L3 结构化失败 | 澄清 / 拒答 / Agent 候选 / 放行编译 | ❌ | 已登记业务错误按阶段和错误码分流，技术错误继续透传 |
| **L3** 编译 | `engine/compiler/` | `Intent` + 语义层 + `Scope` | `exp.Query`（Select / Union）→ SQL | ❌ | `CompileError`（**确定性失败**） |
| **L4** 校验 | `engine/validation/` | SQL 文本 | `Problem[]` | ❌ | `Problem` 列表非空 |
| **L5** 执行 | `engine/execution.py`（M3.4） | L4 通过的 SQLite SQL | 列名、数据行、截断标记 | ❌ | 固定错误码：不可用、拒绝、超时等 |

模型调用集中在 L1 理解和规划中的路由 B 工具编排。L2 决策、L3 编译、L4 校验和 L5 执行保留确定性的边界。

这带来一个直接结论：**L3/L4 失败时，重试没有意义**——同样的输入永远得到同样的结果。L3 失败要么改配置（L0），要么回归澄清（L2）。详见第五节。

---

## 二、L0：两个输入

### 语义层（知识）

```python
SemanticCatalog:
    metrics:   Mapping[str, MetricDef]      # 指标：code / name / formula / unit / source_tables / synonyms
    relations: tuple[RelationDef, ...]      # 表关系：左右表 / 左右列 / join_type / cardinality
    dimensions: Mapping[str, DimensionDef]  # 维度：编码 → 各口径/粒度的物理列（M1 引入）
    code_map:  Mapping[str, Mapping[str, str]]  # 维度值 → 数据库存储值
    reports:   Mapping[str, ReportDef]       # 指标 → 预计算报表来源、固定维度和显式月份分表
```

当前 `SemanticCatalog` 不持有表结构目录；物理表列名称由独立的校验 `Catalog` 管理。
`LevelDef.table` 留空表示指标主表；非空时明确关联维度的来源物理表。

**`DimensionDef` 是语义层里最容易缺失的一块。** 它的形状：

```python
DimensionDef(
    code="org",
    name="机构",
    # 粒度/口径 → 物理列。缺了这个，模型只能在"财务口径 vs 管户口径"之间猜。
    levels={
        "financial": LevelDef(group_by="org_no", display="org_nm"),
        "customer_management": LevelDef(group_by="belong_org_no", display="belong_org_nm"),
    },
    default_level="financial",  # 当前实际字段；M3.1 不自动切换非默认口径
    value_kind="high_cardinality",  # high_cardinality 值不能靠向量匹配，必须精确等值
)
```

### Scope（权限）

```python
@dataclass(frozen=True, slots=True)
class RowPolicy:
    table: str
    column: str
    operator: Literal["eq", "in"] = "eq"
    values: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Scope:
    tables: frozenset[str]
    columns: Mapping[str, frozenset[str]]
    row_policies: tuple[RowPolicy, ...] = ()
```

**`Scope` 是传进来的，引擎不查 RBAC**（ADR-0004）。测试里直接构造，生产里由调用方填。
`scope=None` 表示不限制；显式 `Scope()` 表示没有可见表，L3/L4 均拒绝。
列白名单未配置某表时不限制该表，显式空集合表示一列都不可见。

---

## 三、L1：Intent 是理解层的结构化产物

`Intent` 定义在 `app/engine/semantic/models.py`，**不含任何 SQL 语法**：

```
metric       : 指标的业务名（不是列名）
time_range   : TimeRange(grain=month_end | month | day | quarter | year | range)
org          : 兼容旧结构保留；M3.1 始终 None，非空编译拒绝
dimensions   : 维度名元组
filters      : Filter(dimension, value, operator)   ← 业务原值或存储码，L3 按登记翻译
comparison   : delta | yoy | mom | rate
share        : ShareSpec(dimension) | None  # 同一指标按一个业务维度占上下文整体的比例
top_n        : int | None
top_n_grain  : "month" 表示"每月 Top N"；空表示单时点全局 Top N
source_mode  : plain | report | union
```

**两个刻意的设计：**

1. `Intent.confidence` 存在但**不参与任何判断**——它只写日志。可答性由 L2 的确定性槽位检查负责。
2. `Filter.value` 可以保留业务原值或存储编码，L3 按语义层精确登记做确定性翻译，不猜值。
   high_cardinality 只 trim 两端空白；未知/歧义/缺配置拒绝。普通 coded 保持既有契约。
   M3.1 仅接受 eq/in 且拒绝 null/空 IN/非字符串，不能借旧的 None 跳过契约删过滤。
   具体机构进 filters；全行不制造过滤，也不改变外部 Scope。非空 Intent.org 普通/报表路径拒绝，share 保持自身拒绝。

### M3.1 单轮抽取边界（已实现）

`understanding/context.py → 一次 llm.complete → schema.py → Intent`；公共入口为
`await extract_intent(question, catalog, llm=client)`，返回 `ExtractionResult(intent, completion)`。
依赖仅到 semantic 与 llm.protocol，不读 env、不构造客户端、不接编译器/校验器/执行层。

模型只见指标名/同义词/单位、维度名/同义词/默认口径键；无公式、物理表列、JOIN、报表分表、code_map 或 Scope。
排序与 JSON 稳定；按实体查找的去空白 + casefold 检查同命名空间的别名/名称/目录键冲突，
目录键参与冲突检查但不发给模型；该规范化不应用于机构过滤值。

严格单一 JSON、所有层级字段白名单、重复键/非有限常量拒绝、嵌套最多 64 层；不剥围栏或修复。
问题/目录/响应分别最多 4096/32768/32768 字符；调用固定 temperature=0、max_tokens=2048、timeout_s=30，失败不重试。
先完整 schema/日期验证，再拒绝多个不同指标，最后拒绝 unresolved；错误有稳定 EXTRACTION_* code 与定位。
根 metrics/unresolved 必填，缺指标/时间可保留；未知名称不替换；含糊/相对时间用原问题片段 unresolved，不读时钟。
在拒绝 unresolved 前，月份继承、分类后缀和已解析片段去重三类确定性收敛会先运行；只处理可判定词法，不放宽其余片段（ADR-0039）。Chinook 另由 `PromptProfile.calendar_periods` 开启单日、半年、全年和月末形状归一化，银行保持原契约（ADR-0040）；v4 起另归一化"每X"系列片段（按月/季/年分组），delta 保护接受两个单日或两个区间两种形状（ADR-0044）。
Intent.raw 只诊断，confidence 不作判断；格式正确不证明语义正确或可答。具体结构见已批准的 M3.1 规格。

20 条固定 handwritten_fixture 的响应与预期分别手写，strict replay 提示词漂移报 ReplayMiss，不联网。
有效样本仅在集成测试串 L3/L4；录制脚本需显式 real，坏响应 finally flush 且失败非零，来源另标 recorded_real。
静态 system 1093 字符，当前业务目录 JSON 373 字符，20 个样本完整消息 1541～1558 字符；
≤300 字目标未达，不把字符数冒称 tokens。未进行真实模型或外部数据库验收。
M3.1 本身不做澄清；M3.2～M3.4 接线见后续小节。M4.1 的可答性分类见 `engine/query.py`。

### M3.2 单轮准备与澄清（已实现）

`await prepare_question(question, catalog, llm=client)` 复用一次 extract_intent，返回冻结的 PreparationResult：
status、原 ExtractionResult 或 None、missing_slots 元组、Clarification 或 None。
判断只把 Intent.metric/time_range 显式映射给 check_slots 的两项专用 SlotSpec，
不传 raw/confidence，不使用旧默认清单、默认说明或 ClarifyState 预算接口。

- 缺指标/时间：status=needs_clarification，保留原抽取结果，按 metric → time_range 只问首项。
  指标示例按稳定目录键取至多 3 个已登记业务名；时间示例只含固定绝对日期/范围，不读当前日期。
- 必需槽位不缺：status=slots_complete，保留原 Intent/Completion，不表示可答、可编译、已授权或有数据。
- EXTRACTION_UNRESOLVED：仅在片段契约完整时，引用首片段、保留全部片段、slot=None；不按词语猜类别。
- EXTRACTION_MULTI_METRIC_UNSUPPORTED：请求指定一个指标，不选第一项、不重新解析被拒绝响应。
- 后两种分支 extraction=None，missing_slots=() 表示未运行槽位检查，不伪造部分 Intent、Completion 或统计。
- 非目标错误（包括未来未知 ExtractionError）和模型/ReplayMiss 原对象透传，不增加修复或追问生成调用。

slots_complete 分支可由调用方继续尝试 L3/L4；needs_clarification 不编译。
未知指标/维度/机构、yoy/mom/rate 和空 Scope 在独立集成测试中仍由原编译器拒绝；单时点全局 Top N 已于 M5.5 支持（ADR-0024）。
准备层不接收 Scope、不写回 org/日期/过滤/来源/对比/排名/占比默认值，不导入编译、校验、coverage、factory 或执行模块。
旧槽位/预算接口只保留兼容，旧“按最可能口径处理”文案不是新路径的回退授权。

`tests/fixtures/clarification/cases.yaml` 独立手写准备层预期，引用未改的 20 条旧 EX 回放；
测试不刷新消息键或响应。demo_prepare 即使 real 环境也只 strict replay，不执行 SQL。
新 CLI 的澄清属于正常协议结果（退出 0），技术错误非零；demo_extract 旧错误退出码保持。
M3.2验收时新增95项测试、全量1314、黄金26/26；当时只完成单轮接线，跨请求状态见下。
单轮prepare_question仍独立；跨请求续轮由M3.3显式服务处理，见下。

### M3.3 跨请求会话（已实现）

`ClarificationService(store=..., llm=..., max_rounds=2)`提供start/reply/show；
首轮复用prepare_question，续轮awaiting_slot只走slot-reply-v1与受限字段替换，不重新抽取完整原问题。
M3.2纯确定性检查抽出内部函数供共享，公开行为/结果、M3.1消息/协议/旧cassette保持。

状态为awaiting_slot、awaiting_question、slots_complete、budget_exhausted、restart_required。
缺指标/时间保存安全Intent，只补当前缺失槽位；多指标/unresolved没有部分Intent，answer必须完整重述，
单次调用一次prepare_question，仍缺信息沿用原总预算。要求变更已确认条件时终止，调用方另发完整新问题。
预算统计已发出的追问；最后一次补答仍可成功，预算耗尽且缺信息则停止，不用旧默认值兜底。

owner_key/catalog_revision由可信调用方传入，UUID不授权；目录业务摘要只能发现模型可见目录变化，
物理语义变化依赖调用方正确更新revision。每次续轮验证owner/版本/状态/目录，再允许最多一次模型调用。
会话不存Scope、密钥、连接或完整Completion；补答只见白名单业务上下文，不见物理结构、code_map或身份字段。
结构限制不能证明模型没有漏掉条件变更；真实语义准确率仍需独立评测。

SessionStore的create/get/CAS有内存与本地SQLite实现；JSON v1最多262144字符，
恢复时严格验证字段/日期/计数/状态关系，显式Intent字段是权威，raw只诊断；损坏/未知版本不重置会话。
SQLite固定SQL与绑定参数、独立短连接；不跨模型IO持有事务，按expected_version原子CAS提交version+1。
过期请求零调用；并发请求可能已各自调用一次模型，但只允许一个状态提交，冲突不自动重试。
技术或写入失败不返回虚假成功、不推进状态。当时无分布式幂等表、TTL/后台清理、HTTP或认证服务
（HTTP 边界已在 M7a 补上，幂等表、TTL 与认证仍无）。

10组固定手写会话、14份新cassette，CLI独立进程start/reply验证真实文件恢复；show零模型调用，
协议澄清/停止正常退出0，版本/技术错误非零。新增161项，全量1475、黄金26/26。
新补答静态指令717字符，9次固定补答完整消息1398～1490字符；旧精简目标仍未达，不冒称tokens或真实模型质量。
**本地会话 SQLite 读写不是 L5 业务查询执行**。

### M3.4 业务只读执行（已实现）

`engine/query.py` 在会话产出完整 Intent 后，使用调用方当次传入的 `Scope` 编译并校验。同一条 SQLite SQL
只有在 L4 的 `Problem` 列表为空时才交给 L5。等待澄清、停止、编译错误或校验问题都不打开业务库。

`engine/execution.py` 只打开已经存在的业务库，使用 `mode=ro`、`query_only` 和 SQLite 授权回调。
默认最多保留 100 行，额外取一行判断是否截断；使用 SQLite progress handler 检查默认 2 秒的查询预算。
超时不返回部分行，连接和游标退出时关闭。读取上限不是扫描量或字节上限，查询预算不是硬实时保证。
执行失败不回滚已完成的澄清状态，不自动修 SQL 或重试。

### L2 可答性分流（M8 第一批）

槽位补齐后，`engine/query.py` 用当次版本和 `Scope` 调用 L3 一次。编译成功交给 L4。编译失败由 `engine/coverage/` 按 `(stage, code)` 确定性分类。

- 典型澄清包括缺少统计时间、排名主体、报表粒度不匹配。通过原会话的 CAS 写入重述状态，用户提交完整问题后重新走 L1，共用现有追问预算。
- 未登记指标和已明确不支持的查询组合返回 `UNANSWERABLE`。已登记的权限失败返回 `OUT_OF_SCOPE`。
- `JOIN_SHAPE_UNSUPPORTED` 是 Agent 候选。配置了 `ReActAgent` 的服务调用路由 B。未配置时返回 `UNANSWERABLE`。

L2 对外使用固定文案。内部审计记录编译失败原因以及同次语义版本和 `Scope` 摘要。

### 结构化问数工具（M8 第二批）

`engine/tools.py::QueryTools` 绑定服务端提供的 `RuntimeCatalogs`、当次 `Scope`、原问题及只读执行器。`call(name, arguments_json)` 通过白名单调度，各工具使用严格 JSON 参数。

| 工具 | 参数 | 返回 |
|---|---|---|
| `lookup_semantics` | `kind` 为 `metric` 或 `dimension`，可选精确业务名称、编码或别名 `name` | 业务标签，最多 50 项，按编码排序 |
| `check_intent` | `{"intent": {...}}`，沿用 L1 的候选 Intent 字段契约 | 可探索候选，执行 L3 编译与 L4 校验，不出数 |
| `execute_intent` | 同 `check_intent` | 路由 B 中只允许执行与初始 Intent 业务字段一致的候选，再经 L3–L5 出数 |
| `request_clarification` | `topic` 为 `metric`、`time_range`、`dimension`、`filter` 或 `query_shape` | 服务端文案，由会话层在后续接入时提交追问 |

路由 B 的工具实例绑定进入本次循环的初始 Intent。`execute_intent` 在编译前比较指标、时间、维度、过滤、
比较、排名、来源和占比；`raw` 诊断文本不参与比较。任一业务字段变化返回
`INTENT_RESTATEMENT_REQUIRED`，该次执行调用在 L3 前终止，并通过原会话请求完整重述。`ReActAgent.run`
自身完成绑定，直接调用也不能绕过。MCP 的直接结构化 Intent 调用没有上游自然语言意图，保持既有契约。

语义查找按可见来源与列范围投影业务标签。配置了部分列权限时，指标标签采用保守投影，具体候选仍可交给 `check_intent` 判断可执行性。`ToolResult.observation` 提供给模型，包含语义版本、结果码、业务标签或行数摘要。数据行通过 `ToolResult.rows` 留给服务端生成最终响应。

### 受控 ReAct 循环（M8 第三批）

`engine/agent.py::ReActAgent` 每轮从同一个模型客户端取得一个 JSON 工具动作，以 `ToolResult.observation` 为下一轮输入。进入循环时绑定初始 Intent；执行候选的业务字段变化按 ADR-0035 转为完整重述。默认最多 6 次 Agent 模型调用，每次输出上限 1024 tokens，整个循环共用 20 秒。执行成功、提出澄清、权限拒绝、动作协议错误或预算耗尽时终止。SQLite 执行保留自身的只读查询超时。

路由 B 审计复用 `query_run` 和 `audit_event`，同一事务保存运行与工具名、提示消息回放键、结果状态和错误码。`scripts.demo_agent` 使用 `tests/cassettes/agent/ranking.json` 重放合成用例，演示候选维度改写被拦截并进入完整重述；它不是 Agent 自动纠正后出数的证据。真实运行的审计摘要可用于定位工具动作，回放以对应的 cassette 为输入。

### 本地 MCP 适配器（M9）

`app/mcp_server.py` 将 `lookup_semantics`、`check_intent` 与 `execute_intent` 映射到 `QueryTools`。同一实例复用工具参数校验、权限注入、编译、独立校验和只读执行。结果包含语义版本、状态和错误码，`execute_intent` 成功时附上列、数据行与截断标记。权限拒绝用 MCP 的 `isError` 和 `OUT_OF_SCOPE` 返回。

`scripts.serve_mcp` 以 stdio 运行。可信本地启动配置用 `--principal` 选择演示调用方，服务端从 `demo_principals` 取得 `Scope`，并加载当前已发布的目录快照。工具参数只接收语义查找条件或结构化 Intent。发布后重启 MCP 进程即可加载新版本。这个入口面向同一受信本地环境，信任边界是启动进程的配置。

客户端以项目根目录为工作目录，启动 `uv run python -m scripts.serve_mcp --principal branch-b001`。默认以 `build/catalog.sqlite` 作为逻辑目录定位符（映射 PG `catalog` namespace，需已用引导脚本向平台 PG 发布版本）并读取业务库 `build/business.sqlite`；可用 `--catalog-db`（逻辑定位符）、`--business-db`（真实业务 SQLite 文件）和 `--url`（平台 PG URL，或设环境变量 `WENSHU_DATABASE_URL`）指定目标。`uv run python -m scripts.demo_mcp` 与 `demo_full` 会向 stdio MCP 子进程传入 `WENSHU_DATABASE_URL` 运行独立客户端。

### M4.3 / M4.4 离线评测与失败归因（已实现）

`scripts/evaluate.py` 用固定回放跑四套：抽取 20 条、澄清 20 条、黄金 30 条、AQ-001 本地 SQLite 端到端 1 条，共 71 条。
输出 `eval/report.json` 与 `eval/report.md`，每条记录是否通过、失败阶段与错误码、模型回放调用数、耗时。
失败阶段固定为 `understanding` / `clarification` / `semantic` / `scope` / `compiler` / `validation` / `execution`，
另有 `data` 表示 SQL 执行成功但结果与预期不符。
报告标注 `replay` 模式、无真实模型、无外部数据库；71/71 说明手写契约没有被破坏，不是真实模型准确率。

---

## 四、L3：编译器内部五步

以下展开无 share 的明细 plain 路径；占比和报表在业务指标解析后、普通来源解析前分流，见 M2.4/M2.5 小节。

```
compile_intent(intent, semantic, scope) -> exp.Query
│
├─ ① resolve   符号表查找
│     metric = semantic.metric(intent.metric)          # 查不到 → UNKNOWN_METRIC
│     dims   = [semantic.dimension(d) for d in intent.dimensions]   # → UNKNOWN_DIMENSION
│     values = resolve_code_map(dim, intent.filters)    # → UNKNOWN_CODE
│
├─ ② check     类型检查
│     for dim in dims: assert dim.code in metric.dimensions   # → DIMENSION_NOT_ALLOWED
│     assert metric.source_tables ⊆ scope.tables              # → METRIC_OUT_OF_SCOPE
│     resolve_comparison_points(intent)                       # M2.1：多时点意图的 4 条显式校验
│
├─ ③ build     造节点
│     metric_projs = build_metric_projections(metric, points)  # 1 列（M1）或 3 列 delta（M2.1）
│     time_where  = build_time_where(intent.time_range)   # 3 种时间形态
│     dim_projs   = [Column(gb), Max(Column(display))]    # ★ 名称字段永远只做 MAX
│     policy_where= [Condition(p) for p in scope.row_policies]
│
└─ ④ assemble  填 4 个空
      select = exp.Select(
          expressions = dim_projs + metric_projs + derived_projs,
          from_       = From(Table(metric.source_tables[0], alias)),
          where       = And(time_where, business_filters, policy_where),
      ).group_by(*group_cols)
  ⑤ render    select.sql(dialect=...)
```

> **"填 4 个空"这件事**：SELECT 投影 / FROM / WHERE / GROUP BY。
> 代码写死的是这 4 个空的结构，填进去的内容 100% 来自 L0 的数据。
>
> **③ 的投影构造器（M2.1）**：`build_metric_projections` 收的是**已解析的指标定义**与
> **已校验的时点**，不接收 `Intent` —— "哪些形状合法"的判断留在 ② 一处（`comparison.py`），
> 这里只负责造节点。单时点输出 1 列；双时点 `delta` 输出 `cur_balance` / `base_balance` /
> `delta` 三列，时点条件注入到聚合**参数内部**（见 ADR-0007）。

### Top N 的两种形状（M2.2 每月 / M5.5 全局）

`compiler/topn.py::resolve_topn_shape` 先看形状归属，再进 `resolve_monthly_topn` 或 `resolve_global_topn` 做各自的校验。
归属只看 `top_n_grain`，不从时间粒度或维度倒推。

`compiler/topn.py` 在 check 阶段校验 N、排名维度、时间与形状组合，
将闭区间展开为具体月末列表；显式 points 必须全部是月末且不能与区间混用。
这些时点用于逐月分组，与 M2.1 的对比分段聚合分开处理。

装配复用原有指标投影、维度口径、业务过滤、行级权限，随后构造三层查询：

```text
月末快照 + 业务条件 + 权限条件
  → 按完整月末日期与主体编号聚合（名称只做 MAX）
  → ROW_NUMBER：按月分区、指标降序、所有主体编号升序
  → 外层 rn <= N，输出月末/主体/名称/指标，按月末与排名排序
```

使用完整日期分区可区分不同年份；NULL 指标排在有效值后。
缺失月份保持缺失，区间内没有月末时生成恒假时间条件。
多个维度表示对维度组合排名；目前仅支持 plain 分支，每月 Top N 不能与 comparison 混用。
输出列重名或占用内部排名列 `rn` 时显式报错。
具体取舍见 ADR-0008，手写黄金 SQL 见 `eval/golden/G-010.sql`。

**单时点全局 Top N**（M5.5，ADR-0024）走另一条装配：复用普通单时点查询的投影与分组，
只在同一层追加 `ORDER BY <指标输出别名> DESC, <主体编号> ASC` 和 `LIMIT N`，
不引入窗口函数也不引入子查询。时点必须是**一个**明确的月末或日；
区间、逐月和多个时点均 `TOPN_TIME_UNSUPPORTED`，避免把多个快照日的存量余额求成一个数。
指标别名不带表前缀（带前缀会被 L4 名字目录判成未知列），并列由主体编号升序打破。
L4 侧 `global_topn_not_truncated` 独立重判截断是否真正生效：数量不符报 `TOPN_MISSING_LIMIT`，
有 LIMIT 但没有降序报 `TOPN_MISSING_ORDER`。黄金 SQL 见 `eval/golden/G-031.sql`（含行级权限）。

### 受限双表关联（M2.3）

`compiler/sources.py` 收集指标来源与实际使用的维度/非空值过滤来源，
最多两表；主表固定为指标第一来源，默认别名 t1/t2（自定义主表别名不与关联别名冲突）。
两表之间必须恰好一条关系，不能用 `relation_between` 取第一条来掩盖歧义。
INNER 可规范化方向并同步反转基数；LEFT 只允许主表为声明左侧。
有效方向须为 many_to_one/one_to_one；未知、一对多、多对多均拒绝。

指标只读主表；分组和业务过滤按 `LevelDef.table` 绑定，名称只 MAX。
只用于过滤的关联维度也会引入 JOIN，值为 None 的过滤不引入多余表。
时间仍约束主表快照；本轮不支持双表与 delta/Top N/report/union 组合。
公式必须是单个表达式，不能夹带 FROM/WHERE/第二条语句；双表公式不能引用关联表度量或未知限定名。

表权限检查覆盖所有实际参与表；`compiler/permissions.py` 在聚合查询装配完成、Top N 包装之前，
检查指标、维度、名称、时间、业务过滤、JOIN 键与行策略引用的物理列。显式列限制下不接受通配符指标。
行策略根据 RowPolicy.table 绑定别名；未使用表的策略不生效也不引入表，原策略顺序保持不变。

**LEFT 的安全语义**：ON 只放关系键；业务过滤和行级权限都在 WHERE。
无右表限制时保留未匹配主表行到 NULL 分组；有右表筛选或权限时，这些行会被排除。
右表空策略生成 WHERE 1 = 0，不能只放 ON 后继续汇总无权主表金额。

### 多跳关联：唯一生成树（第二批，ADR-0045）

`ValidationPolicy.allow_multi_hop_joins` 打开后，`compiler/sources.py` 不再受两表上限约束，
改为**以指标主表为根求唯一生成树**：

- 必需表 = 指标来源表 + 配置的时间表 + 维度/非空过滤的 `LevelDef.table` + 可见的行策略表。
- 对每个必需表枚举**全部**简单路径：0 条 → `JOIN_PATH_MISSING`，≥2 条 → `JOIN_PATH_AMBIGUOUS`。
  不做路径打分，不在多条里挑一条"看起来安全的"。
- 每一跳沿用上面的安全判据（单列等值、INNER/LEFT、右端唯一、LEFT 不反转保留侧）。
- 自关联关系不参与路径搜索；每张表只有一个父表，因此结构上写不出环与自连接。
- 权限覆盖**所有实际参与的表，含桥接表**；行策略表可达且安全才加入，否则 fail-closed。
- 别名按依赖顺序分配 t1/t2/t3…，JOIN 按父表先于子表的顺序装配；指标仍只读主表。

L4 侧新增 `join_chain_invalid`（R-JOIN-002 / C-14）：plain 分支每个 JOIN 必须是物理表 + 单列等值 ON，
不得 CROSS JOIN、USING、JOIN 子查询或同表两次。**基数安全 L4 判断不了**（没有语义关系），
由 L3 与发布门禁（`relation_evidence` / `physical_key`）负责。
L2 把路径缺失/歧义、基数不安全、类型不支持、超表数映射为 `UNANSWERABLE`；可换口径的粒度冲突是下面的单独分支。

**基数不是数据检查**：编译器不读库；many_to_one 声明必须由维表键唯一约束或独立数据验证保证。
不能靠 DISTINCT/任意 MAX 掩盖重复。见 ADR-0009 与 G-011~G-014；L4 仍只解析最终 SQL 文本。

### 明细事实与关联表时间列（Chinook 第三批，ADR-0046）

`chinook-v3` 按指标确定主表：发票级「销售额」仍以 `invoice` 为根，明细指标以 `invoice_line` 为根。后者沿多对一关联读取 `invoice.invoice_date`。区间筛选、期间分组和事件 delta 使用同一个时间表别名；指标公式仍只引用主表。流派、艺术家和专辑按键分组，名称只用于展示。

「销售额 + 流派」不能经反向 `invoice_line` 扇出求和。当另有已登记的指标能安全到达所请求的维度时，L3 报 `METRIC_GRAIN_MISMATCH`，L2 请求用户确认是否换明细口径；没有替代指标时保留基数拒绝。表权限优先于该澄清，只有 `chinook-manager` 能查询明细。

明细订单数是 `COUNT(DISTINCT invoice_id)`。总计直接在明细事实重新去重，各分组的结果不可累加，也不可用于 delta 或占比。L4 仍只用 SQL 文本、独立物理目录与策略校验，不重新推断指标粒度。

### 显式报表来源与多月合并（M2.4）

`ReportDef(metric_code, value_column, month_column, dimensions, partitions)` 独立于明细公式。
`SemanticCatalog.build(reports=...)` 在 L0 验证指标、维度、合法年月/标识符、无外部维度来源及输出名冲突；
L3 再验证手工构造的目录，配置错误转 `REPORT_CONFIG_INVALID`。不保存 SQL，也不扫描/猜测表名。

- `source_mode=report/union` 均进 `compiler/reports.py`；plain 完全沿用原路径。
- `report_time.py` 将 month 日期锚点、真实 month_end 或月初到月末完整区间规范成排序、去重的 YYYYMM。
  不混用点与区间，不接受日/季度/年度或部分月份；任一月份未登记即 `REPORT_PARTITION_MISSING`。
- 请求维度按业务 code 去重后必须与报表粒度完全一致；即使已有过滤也不能省略维度或聚合预计算比例。
  过滤只支持该粒度的 eq/in，共用码值转换；None 不过滤、空 IN 恒假，不借用明细列绑定。
- 每个分支投影 `月份 AS stat_month`、请求顺序的维度编号/可选名称、`值列 AS metric.code`。
  直接读取，不 SUM/AVG/MAX/GROUP BY/DISTINCT/COALESCE/*100，也不与 JOIN/对比/Top N 混用。
- 逐表限定真实月份列；一月 Select，多月 `exp.Union(distinct=False)`，统一外层按 stat_month 和维度编号排序。
  分支分别校验 FROM，不能要求 Union 根具有 FROM。返回类型拓宽到 Query，SQL 文本接口不变。

**权限**：先解析全部物理来源并检查表权限，逐分支复用 `SourcePlan` 的单表字段接口、行策略和列白名单；
不进入 JOIN 规划器，因此合法三个月 UNION 不受明细双表上限影响。只要求实际报表权限，不要求底层明细权限。
任一表/列拒绝令整条失败；未用表策略忽略。空行策略保留分支的 `WHERE 1=0`，其他合法月份可返回数据。
每个分支别名独立（默认 t1、t1_2、t1_3），防止独立 L4 的列名目录被后续分支覆盖。

**知识/数据责任**：源表唯一键/外部数据检查保证每月每组只有一行，编译器不连接数据库证明唯一性或行数。
同名列不是同一口径的证据；产品标准 npl_rate 的来源显式登记，不能替换为逾期口径表。
G-015~G-018 以及 SQLite 结果验证这些边界；既有 G-001~G-014 不变。详见 ADR-0010。

### 同口径整体占比（M2.5）

`Intent.share=ShareSpec(dimension="产品")` 是独立业务意图，不复用 comparison=rate。
字段追加到 Intent 末尾，严格加载 share.dimension；未给 share 的旧输入不改变 SQL 或错误码。
先派发到 `compiler/share.py`，保证 report/union/Top N 等分支不会默默忽略占比请求。
首版只接受唯一明细来源、真实单个月末、一个拆分维度和普通可加 SUM（含条件 SUM）。
拒绝已有比例、DISTINCT/嵌套聚合、外部列、子查询公式和形状混用，不放宽旧 JOIN 规则。

三层职责固定：

1. **分组**：物理 WHERE 为时间 → 非拆分维度上下文 → 当前表全部行策略；按编号分组、名称只 MAX。
2. **整体**：原样传递各组金额，`SUM(分组金额) OVER () AS total_value`；不分区、不累计、不提前筛选或 LIMIT。
3. **展示**：占比维度的业务 eq/in 过滤在这一层；输出编号/可选名称/原金额/整体/share，按编号排序。
   占比使用小数提升和 `NULLIF(total_value, 0)`，不乘 100、不取整、不填补 NULL。

同一 prd_no 列可能同时出现在行权限和展示过滤；按输入来源区分，不能按列名全部外移。
最内层构造后检查所有实际物理列权限；无关表策略不引入 JOIN，空行权限在分组前恒假、结果零行。
内层/中层/外层别名避开实际来源与调用者别名，防止派生目录掩盖物理未知列。
Scope=None 不限制、显式空 Scope 拒绝；整体只来自可见数据，不承诺全库分母。
占比的非空 Intent.org 必须先规范到 filters；M2.6 同时为普通/报表入口补齐显式拒绝，不猜测口径。

**数值**：整数 300/1000 必须是 0.3；若产品行权限只允许总额 400 的产品，比例为 0.75。
零/NULL 整体返回 NULL；缺组、缺时点、无权限不补行。原数据的 NULL、零、负值不被钳制；负金额比例未必在 0~1。

**独立 L4**：`validation/ratio.py` 的 R-RATIO-001 从 SQL 文本重新识别三层链、同一金额、空窗口、
除法保护和统计时点；用原始 Scope 独立识别必须保留在底层 AND 中的行策略。
拆分列的非权限取值条件进入底层时报 RATIO_DENOMINATOR_FILTERED；丢权限报 RATIO_SCOPE_POLICY_MISSING；
其他不合法规范形状报 RATIO_SHAPE_INVALID。不 import 编译器或语义目录，不接收拆分计划。
只在 share 存在时触发，继续运行现有规则；业务维度/公式是否选对和非拆分上下文是否完整，仍靠知识、黄金及结果测试。
见 ADR-0011、G-019~G-022；这不是通用 SQL 等价证明或完整生产权限系统。

### 机构值精确解析（M2.6）

`DimensionDef.value_kind="high_cardinality"` 显式启用严格登记，普通 coded 不变。
`semantic/exact_values.py` 提供中立配置检查、候选索引和原因异常，不 import L3 或 SQL；
`SemanticCatalog.build` 验证标记及已提供映射，允许暂缺/空映射，仅实际解析业务值时报告缺失。
别名与存储编码共享 token 空间，收集全部候选，不能优先返回键命中；只 trim，不删内部空白或 casefold。
已登记简称与编码等幂解析；未知/歧义/非法配置拒绝，手工 replace 目录也重新检查，不静默返回零结果。

`compiler/conditions.py` 为各形状复用严格 eq/in，IN 任一项失败整条拒绝；None 不过滤、空 IN 恒假。
外部 Scope 是授权存储值，不进业务别名翻译；财务/管户默认列不变，不推导下辖机构。
普通/报表未规范 Intent.org 报 ORG_CONTEXT_UNRESOLVED，share 保留 SHARE_CONTEXT_UNRESOLVED。
演示目录仅显式登记 fixture 全称、示例简称和 JOIN 样本编码，旧“两江分行 → O003”保留为历史演示别名。

新增稳定错误：UNKNOWN_CODE / AMBIGUOUS_CODE（symbol_table）、EXACT_VALUE_MAP_MISSING /
EXACT_VALUE_MAP_INVALID（type_check）、EXACT_FILTER_UNSUPPORTED / ORG_CONTEXT_UNRESOLVED（intent）。
缺配置不透传、歧义不打分裁决、不从名称前缀回退。见 ADR-0012 与 G-023~G-026。

### 错误分类（决定给谁看）

| stage | code 示例 | 谁的问题 | 用户可见文案 |
|---|---|---|---|
| `symbol_table` | `UNKNOWN_METRIC` / `UNKNOWN_DIMENSION` / `UNKNOWN_CODE` | 语义层没覆盖 | "暂不支持「X」这个指标" |
| `type_check` | `DIMENSION_NOT_ALLOWED` / `EXACT_VALUE_MAP_MISSING` | 语义层配置 | "指标/维度组合或严格值登记尚未配置" |
| `intent` | `ORG_CONTEXT_UNRESOLVED` / `EXACT_FILTER_UNSUPPORTED` | 输入尚未规范或能力不支持 | "请先明确机构口径并规范到过滤条件" |
| `scope` | `METRIC_OUT_OF_SCOPE` / `TABLE_NOT_IN_SCOPE` | **权限** | "您没有「X」的查询权限" |
| `internal` | `AST_INVALID` | **编译器 bug** | "系统内部错误" + 告警 |

**这个分类本身就是产出**：它把"为什么答不了"从一句模糊的失败，变成五个可统计、可归因的口径。

---

## 五、为什么不循环

| | 有循环 | 本项目 |
|---|---|---|
| 谁生成 SQL | 模型，每次可能不同 | 编译器，纯函数 |
| 失败后 | 再试一次（可能偶然对） | **不重试**——同样输入同样结果 |
| 唯一能动结果的是 | 重试次数 | 改 `Intent`（回 L2）或改配置（回 L0） |

**编译失败的三种正确响应**（互斥）：

| 失败原因 | 响应 | 触发条件 |
|---|---|---|
| 覆盖不足（指标/维度不存在） | 当前澄清或拒答。未来由 L2 判定是否适合 Agent 探索 | 对应 `symbol_table` 类错误，且满足路由准入规则 |
| 意图不完整（用户没说清） | **澄清**，只问缺的那一个槽位 | L2 槽位检查 |
| 配置有 bug | **报错给维护者，不重试、不降级** | `type_check` / `internal` |

> 把"重试"从"缩短失败率的手段"降级为"只在长尾路径使用"，是这个架构最大的一处简化。

---

## 六、L4：校验层

校验器只接收 **SQL 文本**，不接收编译器的任何中间产物。这条是硬的：

> 否则编译器把自己的中间结果传给校验器，编译器的 bug 会被自己的校验放过。

规则清单见 `app/engine/validation/rules.py`；R-RATIO-001 位于 `ratio.py`，R-ORG-001 位于 `org.py`。每条规则：

- 稳定 `code`（如 `NAME_FIELD_IN_GROUP_BY`）→ 评测按 code 聚合，定位退化
- 业务规则编号（如 `C-11`）→ 业务方能对着《规则汇编》复核
- 纯函数 + 单测（输入 SQL 字符串，断言 `Problem[]`）

**目前 8 条**：原 6 条加 `R-RATIO-001` 与 `R-ORG-001`。
Scope 的表范围和 L3 列/行策略已实现，但不把这些现存检查另算作已交付的独立 R-SCOPE-001 规则。

**R-ORG-001 独立边界**：`ValidationPolicy.org_columns` 是复制冻结的 schema.table → 列集合，
默认保护演示明细及 dim_org 的机构列；其他 schema、改名字段、报表列须显式配置，空映射是可信方明确退出。
规则不 import L3/语义目录、不接收 code_map，无 Intent 也检查；不按列名片段或字符串“支行”猜机构。
`org_sources.py` 以独立 Catalog 和查询作用域传递“普通/精确/已变换/无法确认”状态，
覆盖直接投影/重命名、CTE、派生列、UNION 按位置合并及单源星号；保护不能经函数或混合分支洗掉。
仅允许原始机构列与字符串 EQ（双向）/IN，或直接列等值 JOIN；真实 %/_ 字符在等值中不禁。
WHERE/HAVING/JOIN ON/CASE/FILTER 等条件均检查；窗口控制不当标识符来源，COUNT/SUM/AVG 不误标。
递归机构输出、相关作用域、LATERAL 表值参数和多源歧义不能确认时 fail-closed；不建设通用血缘平台。
非精确匹配报 ORG_MATCH_NOT_EXACT，来源不明报 ORG_MATCH_SOURCE_UNRESOLVED。
独立规则证明匹配形状，不证明编码登记、业务唯一性、默认口径正确或完整权限无遗漏；这些仍需知识及结果测试。
# 统一控制平面目标架构

控制平面不是把所有数据塞进一个文件，而是统一管理资源身份、归属、装配和生命周期：

```text
control plane
  tenant / workspace / member / datasource / catalog binding
  semantic publication / query run index / audit index / storage layout
        │
        ├── catalog store：物理目录、语义草稿、不可变 revision
        ├── application store：聊天线程、消息、答案摘要、审计明细
        ├── session store：澄清状态、CAS、上下文
        └── business store：业务表，只读
```

控制面记录各资源的稳定 ID、所属工作区、当前发布版本、存储位置和状态；运行时必须从显式注入的控制仓储加载这些事实，不能按工作目录猜路径或静默回退到默认域。不同存储可以保持物理分离，但必须由同一控制面配置装配，并有可重复的初始化、迁移、升级和恢复流程。

B-5 失败恢复边界：控制库的初始化与版本迁移在单个显式写事务内完成（建表 DDL、版本号与迁移记录同生共死），并在执行任何 DDL 前拒绝未知 schema 版本与非控制库的 SQLite 文件。注册装配只在健康控制库确实未登记目标域（`NOT_FOUND`）时兼容旧的硬编码演示路径；控制库损坏、版本不受支持或行内容损坏一律启动失败，不回退默认库。扫描成功任务与差异同事务落库，扫描差异计算与应用都写 `StorageLayout` 指定的目录库；跨目录库与控制库的 `apply` 按“物理快照原子替换 → 控制库标记 applied_at”顺序执行，后者失败可安全重试。

控制面审计与成员启停权限（ADR-0050/0051）：`member-state` 要求目标工作区实时 `owner` 成员角色（非 owner 403、非成员/跨工作区拒绝，middleware 先拦参数校验），与 `save_member` 的 owner 边界对齐（C-8 首次成员引导仅限 `save_member` 且仍受 `govern`/`can_govern` 门禁限制）。控制面 HTTP 变更（工作区保存、成员保存、成员启停、数据源保存/删除）在控制库 `control_audit_log` 中留摘要，资源写入与审计行共用同一事务；摘要只含服务端 `actor_subject_id`、动作、资源/工作区标识与白名单内的非敏感字段，不写 DSN、Scope 或 SQL。

运行库版本账本（ADR-0052 已被 ADR-0057 取代）：原 SQLite 时代的 `component_migration` 账本与 `app/engine/migration.py` 在 S-1.4 已退役，平台四组存储统一由 `public.alembic_version` 记录版本。控制面 `GET /api/control/runtime-migrations?domain_id=...` 只读返回 Alembic 当前版本与 `control`/`catalog`/`runtime` 各组件表在 PG 中的存在性（`to_regclass`），GET 不建库建表、不自动迁移。

跨域运行状态只读契约（B-4 收尾，S-1.3 起改读 PG）：`GET /api/control/query-runs`（`domain_id` 可选，`limit` 1..200，需 `govern` 且 middleware 先拦）按已保存的 `StorageLayout.application_store`（未保存时回落 `domain.app_db`）映射 `namespace_for_locator`，以 `postgresql_readonly=True` 只读聚合平台 PG `runtime.query_run` 对应命名空间的状态、路由、版本计数与最近运行摘要，不创建表，不输出 `owner_key`、`scope_digest` 或 SQL/哈希原文，也不把运行记录双写进控制审计表。

健康与就绪探针（G 阶段起步，S-1.4 起全部查 PG）：`GET /api/health` 是进程存活探针（不查库，返回 `{"status": "ok"}`，避免短暂锁库触发重启）；`GET /api/ready` 是就绪探针（匿名可读、不泄露路径/版本号/异常文本，只返回各检查项布尔值），检查 Alembic 版本与 PG `control`/`catalog`/`runtime` 表存在性，并核对 `catalog.semantic_state` 的 `current_revision` 指针等于进程内 `active_query` 版本；任一检查失败返回 HTTP 503 `not_ready`，探针绝不调用 `initialize()`、不自动迁移也不修改目录指针。Dockerfile `HEALTHCHECK` 与 `docker-compose.yml` 健康检查均以 `/api/ready` 为准。

B 阶段先完成装配边界，再定义资源模型和迁移器；不在没有 ADR 和失败恢复测试的情况下把现有 catalog/app/session 表合并。
