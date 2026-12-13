"""群聊共享时间线与机器人身份映射。"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from backend.database import Base


def utc_now() -> datetime:
    """返回带时区的 UTC 时间。"""
    return datetime.now(timezone.utc)


class GroupTimelineEntry(Base):
    """群聊时间线条目（一个群/话题一条时间线，所有机器人共享）。"""

    __tablename__ = "group_timeline"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String, nullable=False)
    # 群聊容器 ID：飞书为 oc_xxx，企业微信为 chatid，钉钉为 conversation_id
    chat_id: Mapped[str] = mapped_column(String, nullable=False)
    # 话题群的话题 ID；普通群为空
    thread_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # 平台消息 ID；本地合成的条目（如机器人工具移交）使用 local: 前缀
    message_id: Mapped[str | None] = mapped_column(String, nullable=True)

    sender_id: Mapped[str] = mapped_column(String, nullable=False, default="")
    sender_name: Mapped[str] = mapped_column(String, nullable=False, default="")
    # user / bot / system
    sender_type: Mapped[str] = mapped_column(String, nullable=False, default="user")
    # 发送者是本地配置的机器人时，记录对应的 account_id
    sender_account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # 本条消息 @ 到的本地机器人账号（JSON 数组字符串）
    target_account_ids: Mapped[str | None] = mapped_column(Text, nullable=True)

    # message（普通群消息）/ handoff（机器人间移交）/ announcement（系统播报）
    kind: Mapped[str] = mapped_column(String, nullable=False, default="message")
    # 机器人协作链路 ID：用于防止 A→B→A 无限循环，也用于同步移交等待回信
    chain_id: Mapped[str | None] = mapped_column(String, nullable=True)

    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    meta: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)

    __table_args__ = (
        UniqueConstraint(
            "channel", "chat_id", "message_id", name="uq_group_timeline_message"
        ),
        Index("idx_group_timeline_chat", "channel", "chat_id", "id"),
        Index("idx_group_timeline_thread", "channel", "chat_id", "thread_id", "id"),
        Index("idx_group_timeline_chain", "chain_id", "id"),
    )


class ChannelBotIdentity(Base):
    """渠道机器人身份映射：open_id → 本地 account_id。"""

    __tablename__ = "channel_bot_identities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String, nullable=False)
    account_id: Mapped[str] = mapped_column(String, nullable=False)
    open_id: Mapped[str] = mapped_column(String, nullable=False, default="")
    name: Mapped[str] = mapped_column(String, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        UniqueConstraint(
            "channel", "account_id", name="uq_channel_bot_identity_account"
        ),
        Index("idx_channel_bot_identity_open", "channel", "open_id"),
    )
