"""SQL 方言名的唯一映射点。

外部配置（``DomainSpec``、``QueryService``、数据源登记）统一使用
``postgresql``；sqlglot 的方言名是 ``postgres``。只在进入 sqlglot 的边界做
这一层别名映射，避免配置层出现两套拼写，也避免把方言当成只换连接串。

这里**不做方言白名单**：编译器历史上支持用 ``postgres`` / ``oracle`` 等
sqlglot 名字做渲染回归；未登记的别名原样交给 sqlglot 判断。
"""

from __future__ import annotations

_ALIASES = {"postgresql": "postgres"}


def sqlglot_dialect(dialect: str) -> str:
    """把业务配置里的方言别名映射成 sqlglot 名字。"""
    if not isinstance(dialect, str) or not dialect.strip():
        raise ValueError("SQL 方言名不能为空。")
    return _ALIASES.get(dialect, dialect)
