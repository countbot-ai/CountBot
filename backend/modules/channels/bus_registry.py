"""消息总线全局访问点。

``handoff_to_bot`` 工具需要把任务投递给同渠道的另一个机器人，但工具注册
可能发生在用户运行时（拿不到 ``ChannelManager``）之前。这里保存一个进程内
的总线引用，让工具在任何装配路径下都能找到 ``EnterpriseMessageQueue``。
"""

from __future__ import annotations

from typing import Any, Optional

_message_bus: Optional[Any] = None


def set_message_bus(bus: Any) -> None:
    """注册进程内消息总线。"""
    global _message_bus
    _message_bus = bus


def get_message_bus() -> Optional[Any]:
    """返回进程内消息总线；未装配时返回 ``None``。"""
    return _message_bus
