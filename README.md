# wenshu · 语义驱动的业务问数系统（银行 + Chinook）

wenshu 是一个独立运行的学习与工程实践项目。目标是从业务库的表、字段和关系开始，在本地配置指标、维度、码值和报表口径。语义版本通过校验后发布，用户可以在聊天页提问、管理会话、补充澄清信息并查看查询结果和轨迹。

目标架构由 L2 门禁根据语义覆盖、意图和权限确定性分流。路由 A 将结构化 `Intent` 交给编译器。路由 B 的 ReAct Agent 在预算内探索同一语义版本并通过工具提交候选 `Intent`。两条路由使用当次 `Scope`，SQL 经过独立校验后只读执行。MCP 通过适配器复用内部工具。

`auto-ontology` 用于架构、UI 和实现参考。可以在核对许可证、归属和依赖后复用局部代码。wenshu 自己建立、发布和加载语义版本，使用本地配置和业务数据独立运行。项目范围见 [AGENTS.md](AGENTS.md)，当前进度见 [CONTEXT.md](docs/CONTEXT.md)。

## 快速开始

```powershell
uv sync --locked --group dev
uv run pytest
uv run python -m scripts.check_golden
uv run python -m scripts.evaluate
```

### Docker 一键启动

```powershell
# 回放模式：零密钥，首次启动自动建库并发布 bank-mini-v1
docker compose up --build
```

打开 `http://127.0.0.1:8000`。真实模型模式只需在 `.env` 里填好 `WENSHU_LLM_BASE_URL`、`WENSHU_LLM_MODEL`、`WENSHU_LLM_API_KEY`，启动脚本检测到三项齐全会自动切到真实模型；也可以用 `WENSHU_SERVE_MODE=replay|real` 显式覆盖，写错会直接启动失败。若 8000 已被占用，改 `docker-compose.yml` 里的端口映射。

数据写在命名卷 `wenshu_build` 里，重启保留；`docker compose down -v` 会连同业务库和已发布语义版本一起删除。`docker compose up` 默认只启动应用，PostgreSQL / Oracle fixture 仍按 `--profile pg` / `--profile oracle` 启用。

离线问数演示使用本地 SQLite 和严格回放，无需模型密钥。初始化命令只用于新建演示库。

```powershell
uv run python -m scripts.seed_sqlite_business
uv run python -m scripts.demo_query start --case AQ-001
uv run python -m scripts.demo_query start --case AQ-001 --scope B001
uv run python -m scripts.demo_query start --case SS-002 --scope B002
```

将最后一条命令返回的会话 ID 填入补答命令，执行权限取自补答当次的 `--scope`。

```powershell
uv run python -m scripts.demo_query reply --session-id '<会话ID>' --expected-version 1 --scope B001
```

单独查看意图抽取、澄清判断或编译过程。

```powershell
uv run python -m scripts.demo_extract --case EX-001
uv run python -m scripts.demo_prepare --case EX-008
uv run python -m scripts.demo_session start --case SS-001
uv run python -m scripts.trace_compile
```

完整离线演示会初始化临时演示库，在同一聊天线程运行编译器和 Agent，读取审计记录。发布新语义版本后，聊天和独立 MCP 客户端会返回同一新口径的结果。

```powershell
uv run python -m scripts.demo_full
```

本地 MCP 演示使用临时演示库，独立客户端会列出工具、查找语义、读取 B001 分行数据并验证权限拒绝。

```powershell
uv run python -m scripts.demo_mcp
```

客户端启动配置见 [ARCHITECTURE.md](docs/ARCHITECTURE.md#本地-mcp-适配器m9)。

### 聊天页

```powershell
# 真实模型聊天，读取本地 .env
uv run --env-file .env python -m scripts.serve --llm-mode real

# 离线回放，包含编译器和 Agent 的演示题目
uv run python -m scripts.serve
```

打开 `http://127.0.0.1:8000`。真实模式用配置的模型处理新问题和补答，结果取决于已发布的语义目录、权限和演示数据。结果下方显示实际路由和可用的工具步骤。要稳定复现路由 B，在初始回放版本 `bank-mini-v1` 下选择「总行」，点击左侧的机构排名题。

### Chinook 第二业务域

Chinook 复用同一套语义治理、编译器、独立校验和只读执行链路，但业务数据只来自本地只读 PostgreSQL，聊天/会话/审计状态与银行库隔离。先在 `.env` 配置 `WENSHU_CHINOOK_DATABASE_URL`。

```powershell
# 只读扫描实际 schema -> build/chinook/catalog.sqlite
uv run --env-file .env python -m scripts.scan_chinook

# 按 fixtures/chinook/catalog.yaml 发布 chinook-v1（需先扫描）
uv run python -m scripts.bootstrap_chinook

# 用已评审黄金 SQL 和人工真值验证真实 PostgreSQL
uv run --env-file .env python -m scripts.check_chinook

# 启动 Chinook 聊天页（默认回放 5 条演示题；真实模型加 --llm-mode real）
uv run --env-file .env python -m scripts.serve --domain chinook --port 8010
```

`--domain bank-mini` 是默认值，银行路径和默认行为不变。Chinook 缺 DSN、未发布语义、PostgreSQL 不可用或回放 cassette 缺失时直接启动失败，不回退银行。真实模型盲测的运行方式与失败边界见 [EVALUATION.md](docs/EVALUATION.md)；当前进度见 [CONTEXT.md](docs/CONTEXT.md)。

### 控制平面与页面入口（产品化子项目 A）

控制注册表（本地 `build/control.sqlite`，不提交）登记域装配参数、数据源连接和扫描任务。不建控制库时一切行为与之前一致。

```powershell
# 建控制库并登记 bank-mini / chinook 两个域与数据源（chinook 需 .env 里有只读 DSN）
uv run --env-file .env python -m scripts.control init --with-defaults
uv run python -m scripts.control list          # 列出域与数据源（不含 DSN）
uv run python -m scripts.control show chinook  # 查看一个域的装配与最近扫描
```

各页与聊天页同源，均在 `http://127.0.0.1:8000`：

| 页面 | 作用 |
|---|---|
| `/` | 聊天问数（默认总行身份） |
| `/semantics` | 语义配置：分区表单编辑草稿、校验定位到字段、发布/回滚、物理目录漂移提示 |
| `/governance` | 整份 JSON 草稿编辑（高级） |
| `/datasources` | 数据源注册、删除、连接测试 |
| `/scans` | 触发只读扫描、查看结构差异、人工确认后应用到物理目录 |

`--domain <domain_id>` 先查控制库：命中则按记录装配（库路径、方言/策略、principal、cassette 都来自注册表）；显式给了 `--catalog-db` 等路径参数时仍走旧的硬编码装配。控制库里的域启动失败（未发布语义、缺 DSN、库不可用、cassette 缺失）直接失败，不回退银行。

## 文档索引

| 文档 | 内容 |
|---|---|
| [AGENTS.md](AGENTS.md) | AI 开发入口、读取顺序、项目边界和交付规范 |
| [CONTEXT.md](docs/CONTEXT.md) | 当前进度、验收证据、下一步与已知问题 |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | 目标架构、语义治理、会话、双路由及查询链路 |
| [DECISIONS.md](docs/DECISIONS.md) | 架构取舍、历史决定和复审条件 |
| [ROADMAP.md](docs/ROADMAP.md) | 里程碑顺序与可运行的验收标准 |
| [DEVELOPMENT.md](docs/DEVELOPMENT.md) | 开发、提交、双机切换与测试门禁 |
| [EVALUATION.md](docs/EVALUATION.md) | 黄金集、回放、模型评测及证据边界 |
| [GLOSSARY.md](docs/GLOSSARY.md) | 领域与工程术语 |
| [docs/superpowers/](docs/superpowers/) | 历史设计和实施记录 |
