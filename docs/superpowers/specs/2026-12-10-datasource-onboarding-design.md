# 数据源接入与语义配置闭环（产品化子项目 A）设计

- 日期：2026-12-10
- 状态：设计已评审确认，**未实施**
- 范围：产品化四个子项目中的 A。B（控制平面存储统一）、C（会话与上下文记忆）、D（回答层 AnswerComposer）不在本设计内。
- 相关：ADR-0027（物理目录独立演进）、ADR-0028（治理状态机与发布门禁）、ADR-0033（治理端点与权限分离）、ADR-0038（Chinook 显式启动与独立状态库）

---

## 1. 背景与目标

### 1.1 现状（已核对代码）

| 能力 | 现状 |
|---|---|
| 域与系统库 | 银行 `build/{catalog,app,session}.sqlite`；Chinook `build/chinook/{catalog,app,session}.sqlite`。域靠 `scripts/serve.py` 里的硬编码分支装配 |
| 数据源 | 物理目录库已有 `data_source(source_id, name, kind, dialect, default_schema, readonly)`；DSN 不入库，只从环境变量进执行器；没有注册与测试连接的入口 |
| 扫描 | 只有库函数与 CLI（`scan_sqlite`、`scan_postgres`、`probe_database`、`scripts/scan_chinook.py`）；没有 HTTP 端点、没有任务状态、没有结构差异 |
| 语义编辑 | 治理端点已齐（`/api/catalog`、`/api/revisions`、`/api/diff`、`/api/drafts` CRUD、`/api/drafts/{id}/validate`、`/api/drafts/{id}/publish`、`/api/rollback`），但草稿是**整份 JSON 文档**，没有结构化表单 |
| 身份 | `X-Principal` → `PrincipalRegistry` 硬编码映射（`demo_principals` / `chinook_principals`），无认证 |
| 前端 | 两个单文件 HTML（`app/api/static/index.html`、`governance.html`），原生 `fetch`，无构建链；由 `scripts/serve.py` 读文件返回 |

### 1.2 目标

把"接一个新业务库"变成页面操作：

```text
注册数据源 → 测试连接 → 扫描 → 人工确认结构差异 → 应用到物理目录
        → 结构化编辑语义草稿 → 校验 → 发布 → 提问 → 回滚
```

并且新增域**不需要改装配代码**（`serve.py` 与 API 层）。

### 1.3 关于"新增域不改代码"的准确边界

本次只覆盖**装配与接入**。以下三项仍由代码定义，注册表只引用其标识：

- prompt profile（`app/engine/understanding/profile.py`）
- 校验与时间策略（`ValidationPolicy`，经 `DomainSpec`）
- principal 与行策略映射（`app/engine/principals.py`）

理由：这三者属于确定性边界与权限语义。把它们存库会改变权限语义与评测口径，按 `AGENTS.md` 第 10 节必须单独决策，不在本次范围内。因此新增一个域仍需新增一个 `DomainSpec` 与一个 principals 工厂函数，但不需要改 `serve.py`、API 层和页面。

---

## 2. 不做什么

- 登录、认证、通用 RBAC 后台；principal 与行策略保持代码里的演示映射，页面**只读展示**并标注"非生产身份边界"。
- 通用连接器框架：只支持已实现的 `sqlite` 与 `postgresql` 扫描与执行器。
- 单进程多域同时在线：仍然 `--domain` 一次启动一个域。
- 控制平面存储统一、单库多域（子项目 B）。
- 会话摘要与长期记忆（子项目 C）、模型回答层（子项目 D）。
- DSN 加密与密钥管理：本次本地明文 + 护栏（见第 8 节）。
- 后台任务队列：扫描同步执行（见第 6 节）。

---

## 3. 架构

### 3.1 新增

| 位置 | 职责 |
|---|---|
| `app/engine/control/` | 控制注册表仓储：`domain`、`datasource_connection`、`scan_job`、`scan_diff` |
| `app/engine/datasource/` | 连接测试与扫描编排；差异计算；应用到物理目录 |
| `app/api/datasources.py`、`app/api/scans.py` | HTTP 端点，沿用 `create_app` 的显式注入风格 |
| `frontend/` | 页面与静态资源（见第 9 节） |
| `scripts/control.py` | 注册表 CLI：`init` / `list` / `show` |

### 3.2 保持不变

- 语义治理内核（`semantic/repository.py`、`governance.py`、`diff.py`、`catalog_document.py`）、编译器、L4 校验、执行器。
- 聊天、会话、审计三套存储。
- 银行默认启动路径：控制库不存在时，`serve.py` 行为与今天完全一致。

---

## 4. 数据模型（`build/control.sqlite`，本地不提交）

`build/` 已在 `.gitignore` 与 `.dockerignore` 中。

```text
meta(key PK, value)

domain(
  domain_id      TEXT PK,
  name           TEXT NOT NULL,
  domain_code    TEXT NOT NULL,   -- 指向代码里的 DomainSpec（dialect/policy/prompt profile 由它决定）
  catalog_db     TEXT NOT NULL,
  app_db         TEXT NOT NULL,
  session_db     TEXT NOT NULL,
  source_id      TEXT NOT NULL,   -- 关联 datasource_connection
  principal_set  TEXT NOT NULL,   -- 枚举：demo-bank / chinook（代码工厂）
  cassettes_json TEXT NOT NULL DEFAULT '[]',
  enabled        INTEGER NOT NULL DEFAULT 1,
  created_at     TEXT NOT NULL
)

datasource_connection(
  source_id            TEXT PK,
  domain_id            TEXT NOT NULL REFERENCES domain(domain_id),
  kind                 TEXT NOT NULL,   -- sqlite | postgresql
  dsn                  TEXT NOT NULL,   -- sqlite 时是文件路径；postgresql 时是连接串
  default_schema       TEXT NOT NULL DEFAULT '',
  allowed_schemas_json TEXT NOT NULL DEFAULT '[]',
  allowed_tables_json  TEXT NOT NULL DEFAULT '[]',
  created_at           TEXT NOT NULL,
  updated_at           TEXT NOT NULL
)

scan_job(
  job_id         INTEGER PK AUTOINCREMENT,
  source_id      TEXT NOT NULL REFERENCES datasource_connection(source_id),
  status         TEXT NOT NULL,   -- succeeded | failed
  started_at     TEXT NOT NULL,
  finished_at    TEXT NOT NULL DEFAULT '',
  fingerprint    TEXT NOT NULL DEFAULT '',
  structure_json TEXT NOT NULL DEFAULT '{}',  -- 表/列/键/证据的结构快照，不含 DSN、不含数据行
  error_code     TEXT NOT NULL DEFAULT '',
  error_message  TEXT NOT NULL DEFAULT '',
  applied_at     TEXT NOT NULL DEFAULT ''
)

scan_diff(
  job_id      INTEGER NOT NULL REFERENCES scan_job(job_id),
  seq         INTEGER NOT NULL,
  kind        TEXT NOT NULL,
  schema_name TEXT NOT NULL DEFAULT '',
  table_name  TEXT NOT NULL DEFAULT '',
  column_name TEXT NOT NULL DEFAULT '',
  detail      TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (job_id, seq)
)
```

### 4.1 与物理目录库 `data_source` 的分工

- 控制库的 `datasource_connection` 是**连接配置**（含 DSN、允许清单）。
- 物理目录库的 `data_source` 是**扫描快照元信息**（kind、dialect、default_schema、readonly）。
- 应用扫描时：先 `register_source` 同步元信息，再 `save_scan` 原子写入表/键/证据。

### 4.2 迁移与幂等

- `meta` 里存 schema 版本；`initialize()` 可重复执行；版本不匹配直接拒绝，不静默升级。
- 控制库是**新增文件**，不改动现有 `catalog.sqlite`、`app.sqlite`、`session.sqlite` 的任何表结构。

---

## 5. HTTP 端点

### 5.1 数据源

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/datasources` | 列表；**不回 DSN**，只回 `dsn_present` |
| POST | `/api/datasources` | 注册或更新连接配置 |
| DELETE | `/api/datasources/{source_id}` | 删除；已有发布语义引用该 source 时拒绝 |
| POST | `/api/datasources/{source_id}/test` | 只读探测，返回 database、current_schema、server_version、read_only |

### 5.2 扫描

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/scans` | 对指定 source 同步扫描，落 `scan_job` 与 `scan_diff`，**不写物理目录** |
| GET | `/api/scans` | 任务列表 |
| GET | `/api/scans/{job_id}` | 任务详情与差异 |
| POST | `/api/scans/{job_id}/apply` | 人工确认后写入物理目录；重复应用拒绝 |

### 5.3 语义

**不改契约**。继续使用现有 `/api/catalog`、`/api/revisions`、`/api/diff`、`/api/drafts`（含 `validate` / `publish`）、`/api/rollback`。前端负责分区渲染与提交整份文档。

### 5.4 权限

- 全部新增端点要求 `principal.can_govern`。
- 路径前缀加入 `app/api/governance.py::_GOVERNED`，在**中间件**里先拦（沿用 ADR-0033 的做法，避免非法 body 抢先返回 400）。

---

## 6. 扫描与结构漂移

- 只读事务、schema/table 允许清单、statement/lock timeout：全部复用 `semantic/postgres_physical.py` 与 `semantic/physical.py::scan_sqlite`。默认扫描超时 15 秒，与 `scripts/scan_chinook.py` 一致；HTTP 端点不额外延长。
- 结构快照与结构指纹的口径必须与 `scripts/scan_chinook.py` 一致：把该脚本里的 `_structure_payload` / `_fingerprint` 移到 `app/engine/datasource/structure.py`，脚本改为引用，避免两处各算一套指纹。
- **同步执行**，不引入后台队列。翻案条件：单次扫描超过 HTTP 超时，或表数量大到需要进度反馈。
- 扫描结果先落 `scan_job.structure_json` 并计算与当前物理目录的差异，**不直接覆盖**。该 source 在物理目录里还没有记录时（首次扫描），差异全部记为新增。
- 差异类别：`table_added` / `table_removed` / `column_added` / `column_removed` / `column_changed` / `key_added` / `key_removed` / `evidence_added` / `evidence_removed` / `evidence_changed`。
- 应用扫描是原子的：复用 `save_scan` 的同一连接事务（教训：子写入必须复用同一连接）。
- 应用后**不自动修改语义**。若已发布语义引用了被删除的表或列，下次发布校验按既有 fail-closed 行为失败；草稿页给出"物理目录已变化"提示。

---

## 7. 语义结构化编辑

- 后端契约不变：读整份文档 → 前端按分区渲染表单 → 提交整份文档 → `from_document` 严格校验（拒绝未知键与坏类型）。
- 分区：`meta` / `metrics` / `dimensions`（含 levels 与 code_map）/ `relations` / `reports`。
- 校验问题按 `issue.path` 定位到分区与字段；保留"整份 JSON"高级模式。
- 页面同时展示当前 revision、`content_hash` 与物理目录漂移提示。
- 不做局部 patch 端点：局部补丁会绕开"整份严格校验"，引入一致性风险。

---

## 8. DSN 护栏与失败路径

- DSN 只存 `datasource_connection.dsn`。
- **任何 API 响应、日志、审计记录、错误消息都不含 DSN**；列表只回 `dsn_present`。
- 连接与扫描失败只回稳定错误码（复用 `postgres_physical` 与 `PostgresExecutor` 的映射），不回显连接串或 SQL 细节。
- 删除保护：满足任一条件即拒绝删除——仍有 `domain.source_id` 指向它，或物理目录里该 source 仍有表清单。允许删除时，在同一事务内连带删除它的 `scan_job` 与 `scan_diff`。
- 错误响应沿用统一 `{error: {code, message}}`。
- 控制库在 `build/` 下，不提交；`.env` 不提交。

翻案条件：一旦部署形态从"本机单用户"变成多用户或非本机访问，明文 DSN 不再可接受，必须改为加密入库或外部密钥管理，并新开 ADR。

---

## 9. 前端

- 目录：根目录 `frontend/`，含 `index.html`（聊天）、`governance.html`（治理）、`datasources.html`、`scans.html`、`semantics.html` 与 `assets/`。
- 托管：FastAPI 显式页面路由返回对应 HTML，`/assets` 用 `StaticFiles` 挂载；同源，无 CORS。
- **不引入构建链**（无 npm、无打包）。当前两个页面先原样迁移（批次 0），后续按需拆成原生 ES 模块。
- 升级到独立前端工程（Vite + 框架）的翻案条件：语义表单出现复杂联动（跨字段校验、码值表批量编辑、撤销重做）；页面规模超出纯静态可维护范围；需要把前端自动化测试纳入 CI。届时需新 ADR，并处理 CORS 与 `X-Principal` 放行。

---

## 10. 域装配

- `scripts/serve.py --domain <domain_id>`：
  - 控制库存在且有该域 → 读注册表装配。
  - 控制库不存在或无该域 → **保持现有硬编码默认**（银行路径与行为不变）。
  - `bank-mini` 与 `chinook` 仍是合法 `domain_id`（`scripts.control init` 写入这两条），所以现有启动命令不用改。
- 执行器按数据源 kind 选择：`sqlite` → `SQLiteExecutor(path)`；`postgresql` → `PostgresExecutor(dsn)`。
- 启动失败即失败：缺域、缺 DSN、未发布语义、数据库不可用、回放 cassette 缺失；**不回退银行**。
- 银行演示域"业务库不存在时自动 seed"的行为保持，仅对 `domain_code = bank-mini` 生效。

---

## 11. 验收

### 11.1 单测

- 注册表 CRUD、schema 版本拒绝、重复初始化。
- DSN 不出现在任何响应体、错误消息与审计记录中（字节级断言）。
- 扫描任务状态机、差异计算（每类差异至少一例）、应用扫描的原子性（失败不留半份目录）。
- 重复应用被拒绝；删除被引用的数据源被拒绝。
- 权限：无 `can_govern` 的调用方访问新增端点返回 403，且带非法 body 时也返回 403。
- 域装配失败路径：缺域、缺 DSN、未发布语义、数据库不可用。

### 11.2 真实库集成（`-m db`，需本地只读 DSN）

```text
注册 Chinook 数据源 → 测试连接 → 扫描 → 查看差异 → 应用
→ 表单改草稿 → 校验 → 发布 → 提问 → 回滚
```

### 11.3 浏览器人工验收

数据源页、扫描差异页、语义表单页、治理页、聊天页；刷新后状态仍在；跨 principal 隔离不变。

### 11.4 回归门禁（不得回退）

`uv run ruff check .`、`uv run ruff format --check .`、`uv run pytest`、银行黄金 31/31、Chinook 黄金 26/26、离线评测 72/72、`check_chinook` 12/12。

---

## 12. 风险

| 风险 | 缓解 |
|---|---|
| 明文 DSN 落盘 | 本机单用户前提 + 不回显 + 不入日志/审计 + 不提交；翻案条件见第 8 节 |
| 注册表与后续 B 的迁移成本 | 注册表只存路径与连接配置，不改现有表结构；B 迁移时只需改指向 |
| 结构漂移误应用 | 扫描不覆盖，必须人工确认；应用后不改语义，发布校验 fail-closed |
| 前端目录迁移破坏现有页面 | 批次 0 只移动文件与改装配，不改页面内容，可单独回滚 |
| 误把 prompt/策略/权限做成可配置 | 第 1.3 节明确排除；需要时单独决策 |

---

## 13. 后续子项目（不在本设计内）

- **B**：控制平面存储统一（存储抽象、`domain_id`、单库多域迁移）。
- **C**：会话摘要、显式长期记忆、保留策略。
- **D**：回答层 AnswerComposer（结果 → 受约束自然语言解释 + 忠实度评测）；需要新 ADR 批准第四处模型调用。
