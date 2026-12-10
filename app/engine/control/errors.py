"""控制注册表的失败类型。``code`` 供调用方分类，不靠匹配消息文本。"""

from __future__ import annotations


class ControlError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
