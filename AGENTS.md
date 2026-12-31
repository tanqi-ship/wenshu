# AGENTS.md

本文件是 AI 编码代理和新会话进入仓库的统一入口。目标是让任何模型在不依赖聊天记录的情况下，快速恢复正确上下文并按同一边界工作。

> 最后更新：2026-12-31

## 1. 读取顺序

新会话必读：

1. `AGENTS.md`（本文件）：硬边界与会话协议。
2. `docs/CONTEXT.md`：当前状态、能做什么、下一步、已知坑。
3. `git status` 和最近提交。

按任务需要再读：

- 开发流程、提交 → `docs/DEVELOPMENT.md`
- 架构、路由与语义契约 → `docs/ARCHITECTURE.md`、`docs/DECISIONS.md`
- 里程碑与验收 → `docs/ROADMAP.md`
- 评测、黄金集、报告、真实模型验收 → `docs/EVALUATION.md`
- 想知道某个功能当初为什么这样设计 → `docs/superpowers/`（历史设计和实施记录，平时不用读，新任务也不要求往里写）

不要依赖聊天记录、模型记忆或 README 中的测试数量推断当前状态。当前状态只以 `docs/CONTEXT.md` 为准。

## 2. 项目一句话

`wenshu` 是一个可配置、多领域、受权限控制的语义问数平台工程项目，由一个人开发；银行演示域和 Chinook 是两个验证领域：

```text
语义建模/发布 -> 问题 -> Intent -> L2 路由 -> 编译器或 ReAct -> 独立校验 -> 只读执行
```

核心目标是亲自实现一条可运行、可验证的语义问数闭环，验证把 SQL 生成从模型手里拿走后，准确率、权限可控性和可解释性如何变化。

长期目标由 ADR-0017、ADR-0019 及最新方向修订 ADR-0053～0057 共同定义（平台自身库统一收归一个 PostgreSQL 17 + pgvector 实例，按 `control`/`catalog`/`runtime`/`vector` 四个 schema 分区，SQLAlchemy Core + Alembic 管理，详见 ADR-0057）。2026-12-31 起：不做多租户 tenant；引入参考 Auto Ontology 的 `OntologyGraph` 本体层并与 `MetricDef` 共存，发布强制校验映射一致性；模型生成 SQL 正式成为引擎 B，配 AST Scope 安全重写与独立 L4；引入 LangGraph/LangChain、pgvector 云端向量/重排检索与 React 前端框架。wenshu 自己实现本体与语义治理核心、React 聊天与管理工作台、确定性编译器（引擎 A）、本体增强模型 SQL 引擎（引擎 B）与 Tools/MCP。两条引擎共享同一份已发布的语义/本体版本，由确定性门禁约束边界。

## 3. 硬边界

- L1 理解层和引擎 B 的 LangGraph 模型节点可以调用模型。L2 路由与条件边、L3 编译、AST Scope 重写、L4 独立校验、L5 只读执行、本体/MetricDef 发布一致性校验和语义治理校验必须有确定性边界（ADR-0054/0055：引擎层纯函数不 import LangChain/LangGraph 类型）。
- 引擎 A（标准口径主路径）SQL 只在 L3 一处生成，权限只通过 `Scope` 注入。引擎 B（模型生成 SQL，ADR-0054）仅允许模型产出 SQL 候选，**必须经独立的 AST Scope 安全重写器重写行/列权限，再交独立的 L4 校验器重新解析 SQL 文本验证**；重写器与 L4 代码独立，遇到不支持或无法证明安全的 SQL 必须 fail-closed，并配权限绕过对抗测试。PostgreSQL RLS 不作主路径。
- L4 以 SQL 文本为被校验产物，使用独立目录和当次策略重新解析与校验。
- 默认运行、演示和回归使用 wenshu 自己的语义配置与业务数据。`auto-ontology` 用于技术架构、UI 和实现参考。
- 目标是交付完整的端到端产品闭环：数据源接入、物理目录、语义治理、问数、答案、会话、审计、运维和部署。优先做可验证的最小产品，不把“完整”解释为任意数据库、任意问题或商业级组织套件；通用本体平台和无限制 BI 仍不在范围内。
- 可以选择性复用局部代码。逐文件确认许可证、版权、依赖和耦合，记录来源、保留适用声明并覆盖本项目的测试。语义治理、路由和执行边界由 wenshu 控制。
- 不把真实生产数据库、真实密钥、敏感数据或公共模型密钥提交到仓库。
- 不修改黄金 SQL 来迁就实现。黄金答案只能人工评审后修改。
- 不把 replay/fake 的通过率说成真实模型准确率。
- 不静默扩大任务范围。发现需要改架构、权限、评测口径、许可证或外部代码归属时，先停下并说明。
- 不在未验证的情况下声称“测试通过”“准确率提升”“可以上生产”。
- 数据库改动必须覆盖初始化、重复执行、升级和失败恢复；语义治理必须覆盖发布失败、版本切换和回滚。

## 4. 开发流程（单人学习项目）

这是一个人做、以学习为目的的项目，默认流程很短：

```text
说清楚要改什么 -> 直接在 main 上改 -> 跑相关检查 -> 更新 docs/CONTEXT.md -> commit 并 push
```

- 小改动（改提示词、改数据、改文档、补测试、修小 bug）不写 Spec，不开分支，不开 PR。
- 需要用户决定的事，用几句话当面问清楚再动手，不默认写成文档等确认。
- 只有用户明确要求时，才写 Spec、开分支或开 PR。没有任何一类任务“必须”走这些步骤。
- AI 会话不主动新建分支或 worktree。桌面应用自动创建的 worktree 用完即可删除，里面不要留未提交的内容。
- 没有用户同意，不合并 PR，不删除远端分支。
- 一次只做一个可独立验证的改动，提交信息写清楚改了什么。

第 10 节列的情况仍然要先停下来问，因为那些改动代价高、回头困难。

## 5. 常用命令

> **平台库说明（ADR-0057 S-1 已全部落地）**：平台自身的 `control`/`catalog`/`runtime` 全部存储统一在平台 PostgreSQL 17 + pgvector（`platform-db` 容器，宿主端口 `5435`），DDL 由 Alembic 管理（当前 head `20261231_0004`），应用启动与仓储 `initialize()` 只读校验版本、绝不自动建表，测试直接连真 PG 进默认 `pytest`（不 skip）。`catalog_db`/`app_db`/`session_db` 参数与 `--catalog-db` 等 CLI 选项现在只是映射 PG `namespace` 的**逻辑定位符**，平台不再创建 `catalog/app/session/control` SQLite 文件；只有 `business_db` 是真实业务 SQLite fixture（业务库只读查询）。跑全量 `pytest` 前必须先启动平台容器（`docker compose up -d platform-db`）并执行 `alembic upgrade head`。

```powershell
docker compose up -d platform-db          # 启动平台 PostgreSQL 17 + pgvector 容器（端口 5435）
uv run alembic upgrade head               # 显式升级平台表结构（应用启动只读校验版本，绝不自动迁移）
uv sync --locked --group dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run python -m scripts.check_golden
uv run python -m scripts.evaluate
uv run python -m scripts.evaluate_real   # 真实模型基线：人工步骤，需要密钥，不在 CI
```

日常 Python、pytest、ruff 和项目脚本优先使用 `uv run`。不要提交 `.venv`、`.env`、`build/`、缓存或数据库文件。

## 6. 验证门禁

改动完成后至少运行与改动相关的检查：

- Python 代码：`uv run ruff check .`、`uv run ruff format --check .`、`uv run pytest`
- SQL 编译/校验：`uv run python -m scripts.check_golden`
- 评测/报告：`uv run python -m scripts.evaluate`
- 真实模型基线：`uv run python -m scripts.evaluate_real`（人工步骤，需要密钥，不在 CI；输出 `eval/real/` 不提交）
- 端到端：运行相关 `demo_query` 或专项测试
- 文档：检查链接、状态和术语是否一致

测试失败时修代码，不修改预期答案来让测试通过。任何跳过、屏蔽或放宽检查都必须在提交信息里说明理由。

## 7. 文档规则

- 当前状态只写 `docs/CONTEXT.md`。
- 计划和历史写 `docs/ROADMAP.md`。
- 稳定架构写 `docs/ARCHITECTURE.md`。
- 重要决策写 `docs/DECISIONS.md` 的 ADR。
- 术语写 `docs/GLOSSARY.md`。
- README 只保留稳定概述、快速开始和文档索引，不维护易变的测试数量和进度。
- `docs/superpowers/` 是过去功能的设计和实施记录，只作历史查阅，新任务不要求更新它。
- 文档只写本项目自己的内容，不放对其他项目的调研笔记或对照表。

## 8. 会话协议

开始工作前：

```text
1. 读本文件和 docs/CONTEXT.md
2. 确认要改什么、怎么验证
3. git status，确认在 main 上（用户另有要求时除外）；必要时 git pull --ff-only
4. 跑最小冒烟测试（纯文档改动可跳过）
5. 复述任务和验证方式后再动手
```

结束工作前：

```text
1. 跑相关测试和静态检查
2. 更新 docs/CONTEXT.md 的当前状态和下一步
3. 检查 git diff 只包含本任务
4. commit 并 push（用户说先不要提交时除外）
5. 输出改动文件、验证命令、测试结果、未解决问题和下一步
```

## 9. 完成标准

一个任务只有同时满足以下条件才算完成：

- 用户要的结果达到了，并且验证过。
- 代码改动有对应的测试（纯文档改动除外）。
- 相关测试通过，没有静默跳过。
- 没有修改黄金答案来迁就实现。
- 涉及权限或失败路径时有测试覆盖。
- 文档和状态已同步。
- 没有未说明的生成物、临时文件或密钥。
- 用户要求提交时，已 commit 并 push。
- 留下了可继续的下一步。

详细规则见 `docs/DEVELOPMENT.md`。

## 10. 必须停下来问的情况

- 需求与用户已经确认的设计冲突。
- 需要改变架构不变量、权限语义或评测口径。
- 需要引入新的模型调用、外部服务或生产数据。
- 测试失败原因不明确，或需要修改黄金答案。
- 发现现有文档与代码严重不一致。
- 任务范围明显超出用户交代的范围。

先说明冲突和可选方案，不要自行猜测并继续。
