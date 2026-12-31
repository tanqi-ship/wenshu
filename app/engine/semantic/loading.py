"""运行时目录加载：从治理层取已发布版本，而不是硬编码 fixture。

``bank_mini`` 是演示与测试用的假数据，它保持纯内存定义不变。真实运行路径走这里：
平台 PG ``catalog`` schema 读语义、物理目录读名字、治理层读当前版本号。

**一次取齐三份。** ``revision`` / ``semantic`` / ``physical`` 必须来自同一次加载：
分开取会出现"版本号说是 v2、目录其实是 v1"的错配，而审计里绑定的版本号就失去意义了。

``db`` 参数在 S-1.4 后是**逻辑目录定位符**（沿用原 ``catalog_db`` 标识字符串以派生
``namespace``，不再打开 SQLite 文件）；``target`` 指定平台 PG `Engine` 或 URL（缺省读
``WENSHU_DATABASE_URL``），也可显式传 ``namespace`` 覆盖默认命名空间。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import Engine

from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.physical import PgPhysicalRepository, PhysicalCatalogError
from app.engine.semantic.repository import PgSemanticRepository, RepositoryError
from app.engine.validation.catalog import Catalog
from app.platform_db.namespace import namespace_for_locator

DEFAULT_SOURCE_ID = "demo-domain"


class LoadingError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


@dataclass(frozen=True, slots=True)
class RuntimeCatalogs:
    """一次问数所需的三份输入，绑定同一个版本。"""

    revision: str
    semantic: SemanticCatalog
    physical: Catalog


def load_runtime_catalogs(
    db: Path | str,
    *,
    source_id: str = DEFAULT_SOURCE_ID,
    revision: str | None = None,
    target: Engine | str | None = None,
    namespace: str | None = None,
) -> RuntimeCatalogs:
    """从平台 PG 加载目录。``revision`` 为 ``None`` 时取治理层的当前发布版本。

    没有当前发布版本时报错，不退回 fixture：静默降级会让"以为在查已发布口径、
    其实在查硬编码演示数据"成为可能。
    """
    ns = namespace if namespace is not None else namespace_for_locator(db)
    repository: PgSemanticRepository | None = None
    try:
        repository = PgSemanticRepository(target, namespace=ns)
        physical = PgPhysicalRepository(repository.engine, namespace=ns)
        governance = SemanticGovernance(repository, physical, source_id=source_id)
        target_revision = revision if revision is not None else governance.current_revision()
        if target_revision is None:
            raise LoadingError(
                "NO_CURRENT_REVISION",
                "平台目录库里没有当前发布版本；先运行 bootstrap_demo（或导入物理目录并发布）。",
            )
        semantic = repository.load(target_revision)
        names = physical.load_catalog(source_id)
    except (GovernanceError, RepositoryError, PhysicalCatalogError) as exc:
        raise LoadingError(exc.code, str(exc)) from exc
    finally:
        if repository is not None:
            repository.close()
    return RuntimeCatalogs(revision=target_revision, semantic=semantic, physical=names)
