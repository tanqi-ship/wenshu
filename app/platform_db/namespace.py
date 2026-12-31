"""平台库逻辑存储命名空间（ADR-0057 S-1）：同一固定 schema 内隔离不同域/逻辑存储标识。"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

DEFAULT_NAMESPACE = "default"


def namespace_for_locator(locator: str | Path | None) -> str:
    """把过渡期存储标识（原 SQLite 路径或逻辑 store 标识）稳定映射为命名空间字符串。

    相同标识映射到相同命名空间（保证重启/重开持久化），不同标识映射到不同命名空间。
    不读取也不创建本地文件。
    """
    if locator is None or not str(locator).strip():
        return DEFAULT_NAMESPACE
    return "ns_" + sha256(str(locator).encode("utf-8")).hexdigest()[:24]
