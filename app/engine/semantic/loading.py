"""运行时目录加载：从治理层取已发布版本，而不是硬编码 fixture。

``bank_mini`` 是演示与测试用的假数据，它保持纯内存定义不变（23 个测试文件因此
零改动、仍自包含）。真实运行路径走这里：目录库读语义、物理目录读名字、治理层
读当前版本号。

**一次取齐三份。** ``revision`` / ``semantic`` / ``physical`` 必须来自同一次加载：
分开取会出现"版本号说是 v2、目录其实是 v1"的错配，而审计里绑定的版本号就失去
意义了。

ADR-0020 第 6 条仍然成立：编译器和校验器不查持久化表，它们只读这里返回的
内存对象。加载发生在构造服务时，不在编译过程中。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.engine.semantic.catalog import SemanticCatalog
from app.engine.semantic.governance import GovernanceError, SemanticGovernance
from app.engine.semantic.physical import PhysicalCatalogError, SqlitePhysicalRepository
from app.engine.semantic.repository import RepositoryError, SqliteSemanticRepository
from app.engine.validation.catalog import Catalog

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
) -> RuntimeCatalogs:
    """加载目录。``revision`` 为 ``None`` 时取治理层的当前发布版本。

    没有当前发布版本时报错，不退回 fixture：静默降级会让"以为在查已发布口径、
    其实在查硬编码演示数据"成为可能。
    """
    path = Path(db)
    repository = SqliteSemanticRepository(path)
    physical = SqlitePhysicalRepository(path)
    governance = SemanticGovernance(repository, physical, source_id=source_id)
    try:
        target = revision if revision is not None else governance.current_revision()
        if target is None:
            raise LoadingError(
                "NO_CURRENT_REVISION",
                "目录库里没有当前发布版本；先跑 build_catalog_db 与 build_physical_catalog，"
                "再经 catalog_yaml import 或治理流程发布。",
            )
        semantic = repository.load(target)
        names = physical.load_catalog(source_id)
    except (GovernanceError, RepositoryError, PhysicalCatalogError) as exc:
        # 三种底层错误统一包成 LoadingError：调用方（如 demo_query）只接一种，
        # 否则未知 revision 会裸逃出去变成 traceback。
        raise LoadingError(exc.code, str(exc)) from exc
    return RuntimeCatalogs(revision=target, semantic=semantic, physical=names)
