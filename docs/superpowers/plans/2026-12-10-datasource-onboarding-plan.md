# 数据源接入与语义配置闭环 实施计划（产品化子项目 A）

- 日期：2026-12-10
- 设计：`docs/superpowers/specs/2026-12-10-datasource-onboarding-design.md`
- 状态：**未实施**。每批单独提交、单独验证、可单独回滚。
- 纪律：银行回归是保护线；不改黄金答案与评测预期；不静默扩大范围。

---

## 批次总览

| 批次 | 内容 | 依赖 | 风险 |
|---|---|---|---|
| 0 | 前端目录分离（纯移动 + 装配 + Docker） | 无 | 低 |
| 1 | 控制注册表仓储与 CLI | 无 | 低 |
| 2 | 数据源端点与页面 | 1 | 中（DSN 不回显） |
| 3 | 扫描任务、结构差异与应用 | 1、2 | 中（原子写入、漂移） |
| 4 | 语义结构化编辑页与漂移提示 | 3 | 中（表单与校验定位） |
| 5 | 域装配读注册表 | 1–4 | 中（银行默认路径不能变） |
| 6 | 文档、全量门禁与浏览器验收 | 全部 | 低 |

---

## 批次 0：前端目录分离

**目标**：页面代码离开 `app/api/static/`，落到根目录 `frontend/`，后端同源托管；不改页面内容。

**改动**

- 新建 `frontend/`，把 `app/api/static/index.html`、`governance.html` **原样**移入（内容不改）。
- `scripts/serve.py`：`_STATIC` 指向 `frontend/`；`/` 与 `/governance` 改为返回对应文件；新增 `app.mount("/assets", StaticFiles(directory=frontend/assets))`（目录可先为空或后补）。
- 删除空掉的 `app/api/static/`。
- `Dockerfile`：新增 `COPY frontend ./frontend`。
- `.dockerignore`：确认未排除 `frontend/`（当前未排除，无需改）。

**验收**

- `git diff --stat` 显示两个 HTML 为纯移动（`git mv`），无内容改动。
- 银行与 Chinook 两种 `--domain` 启动后，聊天页与治理页正常加载，行为与迁移前一致。

**验证**

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
uv run python -m scripts.serve            # 浏览器人工走查聊天页与治理页
```

**回滚**：`git revert` 本批提交即可，页面与装配同时回到原状。

---

## 批次 1：控制注册表仓储与 CLI

**目标**：建立 `build/control.sqlite` 的域、数据源、扫描任务与差异四类记录，**不接 HTTP、不改任何现有库**。

**改动**

- 新增 `app/engine/control/`：
  - `models.py`：`DomainRecord`、`DataSourceConnection`、`ScanJob`、`ScanDiff`（冻结 dataclass）。
  - `repository.py`：`SqliteControlRepository`，含 `initialize()`（可重复执行、schema 版本不匹配即拒绝）、域与数据源的 CRUD、扫描任务与差异的写入与读回。
  - `errors.py`：`ControlError(code, message)`。
- 新增 `scripts/control.py`：`init`、`list`、`show` 三个子命令；`init` 可选写入 `bank-mini` 与 `chinook` 两条默认域记录（指向现有路径），**不迁移任何数据**。
- 单测 `tests/engine/test_control_repository.py`：CRUD、重复初始化、版本拒绝、DSN 字段不被其他读回接口带出、扫描任务与差异读写。

**验收**

- 新库建在 `build/control.sqlite`；现有 `catalog.sqlite`、`app.sqlite`、`session.sqlite` 字节不变。
- `uv run python -m scripts.control init` 后 `list` 能看到域与数据源（数据源 DSN 由命令行或环境变量提供，不写进版本库）。

**验证**

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest tests/engine/test_control_repository.py
uv run python -m scripts.control init; uv run python -m scripts.control list
```

**回滚**：删除新增文件与 `build/control.sqlite`。

---

## 批次 2：数据源端点与页面

**目标**：页面能注册数据源、测试连接、删除；DSN 永不回显。

**改动**

- 新增 `app/engine/datasource/connection.py`：按 kind 选择探测方式（`postgresql` → `probe_database`；`sqlite` → 校验文件存在与可读），统一返回不含 DSN 的探测结果。
- 新增 `app/api/datasources.py`：四个端点（列表、注册/更新、删除、测试连接）。
- `app/api/governance.py::_GOVERNED` 增加 `/api/datasources` 前缀，权限在中间件前置拦截。
- `app/api/__init__.py::create_app` 显式注入控制仓储与数据源服务；沿用现有错误翻译。
- 新增 `frontend/datasources.html` + `assets/` 下对应脚本；页面标注"身份与行策略为演示配置，非生产身份边界"。
- 单测 `tests/engine/test_api_datasources.py`：DSN 不出现在任何响应体与错误消息（字节级断言）、无治理权限返回 403（含非法 body 场景）、删除被引用数据源被拒。

**验收**

- 注册一个 PostgreSQL 数据源 → 测试连接返回库名、schema、版本、只读状态，响应中不含连接串。
- 列表只显示 `dsn_present`。

**验证**

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
uv run --env-file .env python -m scripts.serve --domain chinook --port 8010   # 浏览器走查数据源页
```

**回滚**：`git revert`；控制库中的记录可保留或手工清理。

---

## 批次 3：扫描任务、结构差异与应用

**目标**：扫描不覆盖物理目录，先出差异，人工确认后才原子写入。

**改动**

- 新增 `app/engine/datasource/scan.py`：编排扫描（复用 `scan_postgres` / `scan_sqlite`、允许清单、timeout），把结构快照写入 `scan_job.structure_json`，计算与当前物理目录的差异写入 `scan_diff`。
- 新增 `app/engine/datasource/structure.py`：把 `scripts/scan_chinook.py` 里的 `_structure_payload` / `_fingerprint` 移到这里，脚本改为引用，保证两处指纹口径一致。
- 新增 `app/engine/datasource/diff.py`：纯函数差异计算，覆盖十类差异；该 source 尚无物理目录记录时全部记为新增。
- 新增 `app/engine/datasource/apply.py`：把 `scan_job` 的结构快照还原为 `PhysicalTable` / `PhysicalKey` / `RelationEvidence`，先 `register_source` 再 `save_scan`（同一连接事务）；已应用的任务重复应用直接拒绝。
- 新增 `app/api/scans.py`：四个端点（触发、列表、详情、应用）。
- 新增 `frontend/scans.html`：任务列表、差异展示、"应用"按钮（需二次确认）。
- 单测 `tests/engine/test_datasource_scan.py`：每类差异至少一例、失败不留半份目录、重复应用被拒、扫描失败只回稳定错误码且不含 DSN。
- 真实库集成 `tests/engine/test_datasource_scan_db.py`（`-m db`）：对 Chinook 真实扫描 → 差异为空或与预期一致 → 应用后 `load_catalog` 与扫描结果一致。

**验收**

- 扫描后物理目录**未变化**；应用后变化，且 `check_chinook` 仍 12/12。
- 结构指纹与 `scripts/scan_chinook.py` 报告一致。

**验证**

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
uv run --env-file .env pytest tests/engine/test_datasource_scan_db.py -m db -q
uv run --env-file .env python -m scripts.check_chinook
```

**回滚**：`git revert`；已应用的物理目录可用 `scripts/scan_chinook.py` 重新扫描恢复。

---

## 批次 4：语义结构化编辑页与漂移提示

**目标**：把整份 JSON 草稿变成可用的分区表单，校验问题能定位到字段。

**改动**

- 新增 `frontend/semantics.html` + 脚本：
  - 读 `/api/catalog`（当前版本）与 `/api/drafts/{id}`，按 `meta` / `metrics` / `dimensions`（含 levels、code_map）/ `relations` / `reports` 分区渲染。
  - 提交仍走 `POST /api/drafts`（整份文档），不新增后端契约。
  - 校验问题按 `issue.path` 定位到分区与字段并高亮。
  - 保留"整份 JSON"高级模式切换。
  - 展示当前 revision、`content_hash`，以及"物理目录已变化"提示（来自批次 3 的最新未应用差异或已应用差异）。
- 单测：前端无自动化测试（沿用现状），改为在 `tests/engine/test_api_governance.py` 补一条"整份文档往返一致"的回归；页面靠浏览器人工验收。

**验收**

- 在页面改一个指标公式 → 校验 → 发布 → 聊天页按新口径出数 → 回滚恢复。
- 故意写错公式时，错误能定位到具体字段而不是只给一段 JSON 路径文本。

**验证**

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
uv run --env-file .env python -m scripts.serve --domain chinook --port 8010   # 浏览器走查语义页全流程
```

**回滚**：`git revert`；后端契约未变，回滚只影响页面。

---

## 批次 5：域装配读注册表

**目标**：新增域不改 `serve.py` 与 API；银行默认路径零变化。

**改动**

- `scripts/serve.py`：
  - `--domain <domain_id>` 先查控制库；命中则按注册表装配（catalog/app/session 路径、source_id、`domain_code` 决定 dialect/policy/prompt profile、`principal_set` 决定 principal 工厂、cassette 列表）。
  - `bank-mini` 与 `chinook` 仍是合法 `domain_id`，现有启动命令不用改。
  - 执行器按数据源 kind 选择 `SQLiteExecutor` / `PostgresExecutor`。
  - 控制库不存在或无该域 → **保持现有硬编码默认**（银行行为不变）。
  - 失败即启动失败：缺域、缺 DSN、未发布语义、数据库不可用、cassette 缺失，不回退银行。
  - 银行演示域业务库自动 seed 仅对 `domain_code = bank-mini` 生效。
- 单测 `tests/engine/test_serve_registry.py`：注册表命中与未命中两条路径、四类启动失败、principal 集合按 `principal_set` 选择。

**验收**

- `--domain bank-mini` 在有/无控制库两种情况下行为一致。
- `--domain chinook` 经注册表启动，结果与今天一致（管理员 2328.60、美国客户经理 523.06、无权限拒答）。

**验证**

```powershell
uv run ruff check .; uv run ruff format --check .; uv run pytest
uv run --env-file .env pytest tests/engine/test_chinook_serve.py -m db -q
uv run python -m scripts.check_golden; uv run python -m scripts.check_golden --domain chinook
uv run python -m scripts.evaluate
```

**回滚**：`git revert`；控制库保留即可（未命中时走旧路径）。

---

## 批次 6：文档、全量门禁与浏览器验收

**改动**

- `docs/DECISIONS.md`：新增 ADR-0042（控制注册表与数据源接入，含 DSN 本地明文的边界与翻案条件）、ADR-0043（前端目录分离与同源托管，含升级翻案条件）。
- `docs/ARCHITECTURE.md`：补控制平面与数据源接入一节。
- `docs/CONTEXT.md`：更新当前状态与下一步。
- `README.md`：补控制库初始化与页面入口。

**验收**

- 全量门禁全绿：ruff、pytest、银行黄金 31/31、Chinook 黄金 26/26、离线评测 72/72、`check_chinook` 12/12。
- 浏览器人工走查：数据源页、扫描差异页、语义页、治理页、聊天页；刷新后状态仍在；跨 principal 隔离不变。

---

## 计划外（明确不做）

- 登录/认证/RBAC 后台。
- 通用连接器框架（只支持 sqlite 与 postgresql）。
- 单进程多域同时在线。
- 控制平面存储统一与单库多域（子项目 B）。
- 会话摘要与长期记忆（子项目 C）。
- 模型回答层 AnswerComposer（子项目 D，需新 ADR）。
- prompt profile、校验策略、principal 映射的配置化。
- DSN 加密与密钥管理。
