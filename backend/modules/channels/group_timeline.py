"""群聊共享时间线：一个群一条记录，所有机器人共享读写。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

from loguru import logger
from sqlalchemy import delete, func, select

from backend.database import get_db_session_factory
from backend.models.group_timeline import ChannelBotIdentity, GroupTimelineEntry, utc_now

LOCAL_MESSAGE_PREFIX = "local:"
# 单群条目上限，超出后按批裁剪。
MAX_ENTRIES_PER_CHAT = 1200
TRIM_BATCH = 200
_MAX_CONTENT_CHARS = 6000
# 单轮注入模型的历史字符上限，防止长消息撑爆上下文。
MAX_HISTORY_CHARS = 24000
# 单条消息渲染前缀的粗略开销。
_LABEL_OVERHEAD = 60


def _new_local_message_id() -> str:
    return f"{LOCAL_MESSAGE_PREFIX}{uuid.uuid4().hex}"


def _json_list(values: Optional[Iterable[str]]) -> Optional[str]:
    if isinstance(values, str):
        values = [values]
    cleaned = [str(v).strip() for v in (values or []) if str(v).strip()]
    return json.dumps(cleaned, ensure_ascii=False) if cleaned else None


def _load_json_list(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data if str(item)]


def _format_ts(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime("%m-%d %H:%M")


def _bot_label(account_id: str) -> str:
    return f"机器人[{account_id}]" if account_id else "机器人"


def _target_label(targets: Sequence[str]) -> str:
    if not targets:
        return "全群"
    return "、".join(_bot_label(item) for item in targets)


def _speaker_label(
    *,
    sender_type: str,
    sender_name: str,
    sender_id: str,
    sender_account_id: Optional[str],
    known_accounts: Dict[str, str],
) -> str:
    """把一条时间线条目渲染成「谁在说话」。"""
    if sender_type == "system":
        return "系统"
    if sender_type == "bot":
        account_id = str(sender_account_id or "").strip()
        if not account_id and sender_id:
            account_id = known_accounts.get(sender_id, "")
        if account_id:
            return f"{_bot_label(account_id)}（同事机器人）"
        short = sender_id[:10] if sender_id else "未知"
        return f"外部机器人({short})"
    return sender_name or sender_id or "未知成员"


def _render_group_entry(
    entry: GroupTimelineEntry,
    *,
    known_accounts: Dict[str, str],
) -> Dict[str, str]:
    """把时间线条目渲染成模型可读的一条消息。"""
    speaker = _speaker_label(
        sender_type=entry.sender_type or "user",
        sender_name=entry.sender_name or "",
        sender_id=entry.sender_id or "",
        sender_account_id=entry.sender_account_id,
        known_accounts=known_accounts,
    )
    targets = _load_json_list(entry.target_account_ids)
    prefix = (
        f"[群聊消息][{_format_ts(entry.created_at)}]"
        f"[发送者:{speaker}][目标:{_target_label(targets)}]"
    )
    if entry.kind == "handoff":
        prefix += "[机器人任务移交]"
    return {"role": "user", "content": f"{prefix}\n{entry.content}"}


def _merge_consecutive_roles(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """合并连续同角色消息，保证 role 交替（Anthropic 等供应商的硬要求）。"""
    merged: List[Dict[str, str]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = str(message.get("content") or "")
        if merged and merged[-1]["role"] == role:
            previous = merged[-1]["content"].rstrip()
            merged[-1]["content"] = f"{previous}\n\n{content}".strip()
            continue
        merged.append({"role": role, "content": content})
    return merged


async def resolve_account_ids_for_open_ids(
    channel: str,
    open_ids: Sequence[str],
    *,
    session_factory=None,
) -> Dict[str, str]:
    """批量把渠道 open_id 映射为本地 account_id（公开接口，供渠道层复用）。"""
    normalized = [item for item in {str(o).strip() for o in open_ids} if item]
    if not normalized:
        return {}
    factory = session_factory or get_db_session_factory()
    try:
        async with factory() as db:
            result = await db.execute(
                select(ChannelBotIdentity).where(
                    ChannelBotIdentity.channel == channel,
                    ChannelBotIdentity.open_id.in_(normalized),
                )
            )
            return {
                str(row.open_id): str(row.account_id)
                for row in result.scalars().all()
                if row.open_id and row.account_id
            }
    except Exception as exc:
        logger.debug(f"[timeline] Failed to load bot identities: {exc}")
        return {}


# 兼容内部旧调用名
_known_bot_accounts = resolve_account_ids_for_open_ids


async def register_bot_identity(
    *,
    channel: str,
    account_id: str,
    open_id: str,
    name: str = "",
    session_factory=None,
) -> None:
    """登记机器人自身身份，供共享上下文识别「哪个机器人说的」。"""
    account_id = str(account_id or "").strip()
    if not channel or not account_id:
        return
    factory = session_factory or get_db_session_factory()
    try:
        async with factory() as db:
            result = await db.execute(
                select(ChannelBotIdentity).where(
                    ChannelBotIdentity.channel == channel,
                    ChannelBotIdentity.account_id == account_id,
                )
            )
            row = result.scalar_one_or_none()
            if row is None:
                row = ChannelBotIdentity(
                    channel=channel,
                    account_id=account_id,
                    open_id=str(open_id or ""),
                    name=str(name or ""),
                )
                db.add(row)
            else:
                row.open_id = str(open_id or row.open_id or "")
                row.name = str(name or row.name or "")
            await db.commit()
    except Exception as exc:
        logger.debug(f"[timeline] Failed to register bot identity: {exc}")


async def record_entry(
    *,
    channel: str,
    chat_id: str,
    content: str,
    sender_id: str = "",
    sender_name: str = "",
    sender_type: str = "user",
    sender_account_id: Optional[str] = None,
    target_account_ids: Optional[Sequence[str]] = None,
    thread_id: Optional[str] = None,
    message_id: Optional[str] = None,
    kind: str = "message",
    chain_id: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
    created_at: Optional[datetime] = None,
    session_factory=None,
    dedupe: bool = True,
) -> bool:
    """写入一条群时间线；重复消息返回 False。"""
    channel = str(channel or "").strip()
    chat_id = str(chat_id or "").strip()
    content = str(content or "")
    if not channel or not chat_id or not content.strip():
        return False

    message_id = str(message_id or "").strip() or _new_local_message_id()
    factory = session_factory or get_db_session_factory()

    try:
        async with factory() as db:
            if dedupe:
                result = await db.execute(
                    select(GroupTimelineEntry.id).where(
                        GroupTimelineEntry.channel == channel,
                        GroupTimelineEntry.chat_id == chat_id,
                        GroupTimelineEntry.message_id == message_id,
                    )
                )
                if result.scalar_one_or_none() is not None:
                    return False
            db.add(
                GroupTimelineEntry(
                    channel=channel,
                    chat_id=chat_id,
                    thread_id=str(thread_id or "").strip() or None,
                    message_id=message_id,
                    sender_id=str(sender_id or ""),
                    sender_name=str(sender_name or ""),
                    sender_type=str(sender_type or "user"),
                    sender_account_id=str(sender_account_id or "").strip() or None,
                    target_account_ids=_json_list(target_account_ids),
                    kind=str(kind or "message"),
                    chain_id=str(chain_id or "").strip() or None,
                    content=content[:_MAX_CONTENT_CHARS],
                    meta=(
                        json.dumps(meta, ensure_ascii=False) if meta else None
                    ),
                    created_at=created_at or utc_now(),
                )
            )
            await db.commit()
    except Exception as exc:
        logger.warning(f"[timeline] Failed to record group message: {exc}")
        return False

    await _trim_if_needed(channel, chat_id, factory)
    return True


async def _trim_if_needed(channel: str, chat_id: str, factory) -> None:
    """超过上限时按 created_at 裁剪最旧条目（回填消息的 ID 更大）。"""
    try:
        async with factory() as db:
            count = await db.execute(
                select(func.count(GroupTimelineEntry.id)).where(
                    GroupTimelineEntry.channel == channel,
                    GroupTimelineEntry.chat_id == chat_id,
                )
            )
            total = int(count.scalar() or 0)
            if total <= MAX_ENTRIES_PER_CHAT:
                return
            cutoff_row = await db.execute(
                select(GroupTimelineEntry.created_at)
                .where(
                    GroupTimelineEntry.channel == channel,
                    GroupTimelineEntry.chat_id == chat_id,
                )
                .order_by(GroupTimelineEntry.created_at.desc())
                .offset(MAX_ENTRIES_PER_CHAT - TRIM_BATCH)
                .limit(1)
            )
            cutoff = cutoff_row.scalar_one_or_none()
            if cutoff is None:
                return
            await db.execute(
                delete(GroupTimelineEntry).where(
                    GroupTimelineEntry.channel == channel,
                    GroupTimelineEntry.chat_id == chat_id,
                    GroupTimelineEntry.created_at < cutoff,
                )
            )
            await db.commit()
    except Exception as exc:
        logger.debug(f"[timeline] Trim skipped: {exc}")


async def has_entries_other_than(
    *,
    channel: str,
    chat_id: str,
    message_id: str,
    thread_id: Optional[str] = None,
    thread_only_null: bool = False,
    session_factory=None,
) -> bool:
    """是否存在除指定消息外的条目（用于判断该不该回退到会话消息表）。"""
    factory = session_factory or get_db_session_factory()
    conditions = [
        GroupTimelineEntry.channel == channel,
        GroupTimelineEntry.chat_id == chat_id,
        GroupTimelineEntry.message_id != str(message_id or ""),
    ]
    if str(thread_id or "").strip():
        conditions.append(GroupTimelineEntry.thread_id == str(thread_id).strip())
    elif thread_only_null:
        conditions.append(GroupTimelineEntry.thread_id.is_(None))
    async with factory() as db:
        result = await db.execute(
            select(GroupTimelineEntry.id).where(*conditions).limit(1)
        )
        return result.scalar_one_or_none() is not None


async def latest_reset_entry_id(
    *,
    channel: str,
    chat_id: str,
    account_id: str,
    thread_id: Optional[str] = None,
    thread_only_null: bool = False,
    session_factory=None,
) -> int:
    """本机器人在该群最近一次会话重置的条目 ID。"""
    factory = session_factory or get_db_session_factory()
    conditions = [
        GroupTimelineEntry.channel == channel,
        GroupTimelineEntry.chat_id == chat_id,
        GroupTimelineEntry.kind == "reset",
        GroupTimelineEntry.sender_account_id == account_id,
    ]
    if str(thread_id or "").strip():
        conditions.append(GroupTimelineEntry.thread_id == str(thread_id).strip())
    elif thread_only_null:
        conditions.append(GroupTimelineEntry.thread_id.is_(None))

    async with factory() as db:
        result = await db.execute(
            select(func.max(GroupTimelineEntry.id)).where(*conditions)
        )
        return int(result.scalar() or 0)


async def fetch_entries(
    *,
    channel: str,
    chat_id: str,
    thread_id: Optional[str] = None,
    thread_only_null: bool = False,
    limit: int = 100,
    window_hours: int = 72,
    session_factory=None,
) -> List[GroupTimelineEntry]:
    """读取最近的群消息（按创建时间升序返回）。"""
    factory = session_factory or get_db_session_factory()
    limit = max(1, int(limit or 1))
    conditions = [
        GroupTimelineEntry.channel == channel,
        GroupTimelineEntry.chat_id == chat_id,
    ]
    if str(thread_id or "").strip():
        conditions.append(GroupTimelineEntry.thread_id == str(thread_id).strip())
    elif thread_only_null:
        # 话题群按话题隔离：不属于任何话题的会话只看群主楼消息，避免串话题。
        conditions.append(GroupTimelineEntry.thread_id.is_(None))
    if int(window_hours or 0) > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=int(window_hours))
        conditions.append(GroupTimelineEntry.created_at >= cutoff)

    async with factory() as db:
        result = await db.execute(
            select(GroupTimelineEntry)
            .where(*conditions)
            # 回填消息的 ID 更大，必须按创建时间排序。
            .order_by(GroupTimelineEntry.created_at.desc(), GroupTimelineEntry.id.desc())
            .limit(limit)
        )
        return list(reversed(result.scalars().all()))


async def build_group_history(
    *,
    channel: str,
    chat_id: str,
    me_account_id: str,
    thread_id: Optional[str] = None,
    thread_only_null: bool = False,
    limit: int = 100,
    window_hours: int = 72,
    exclude_message_id: Optional[str] = None,
    session_factory=None,
) -> List[Dict[str, str]]:
    """把群时间线渲染成 Agent 历史（自己的话为 assistant，其余带发送者标签）。"""
    rows = await fetch_entries(
        channel=channel,
        chat_id=chat_id,
        thread_id=thread_id,
        thread_only_null=thread_only_null,
        limit=limit,
        window_hours=window_hours,
        session_factory=session_factory,
    )
    if not rows:
        return []

    excluded = str(exclude_message_id or "").strip()
    # /new、/clear 之后只保留重置边界后的消息。
    reset_id = await latest_reset_entry_id(
        channel=channel,
        chat_id=chat_id,
        account_id=me_account_id,
        thread_id=thread_id,
        thread_only_null=thread_only_null,
        session_factory=session_factory,
    )

    known = await resolve_account_ids_for_open_ids(
        channel,
        [row.sender_id for row in rows if row.sender_type == "bot" and row.sender_id],
        session_factory=session_factory,
    )

    candidates: List[GroupTimelineEntry] = []
    for row in rows:
        if reset_id and row.id <= reset_id:
            continue
        if excluded and row.message_id == excluded:
            continue
        if row.kind in {"announcement", "reset"}:
            # 播报与重置边界是给人看的，不进模型上下文。
            continue
        candidates.append(row)

    # 先按预算挑选条目再合并；顺序反过来会把整段历史一起丢掉。
    budget = MAX_HISTORY_CHARS
    selected: List[GroupTimelineEntry] = []
    for row in reversed(candidates):
        cost = len(row.content or "") + _LABEL_OVERHEAD
        if selected and budget - cost < 0:
            break
        selected.append(row)
        budget -= cost
    selected.reverse()

    rendered: List[Dict[str, str]] = []
    for row in selected:
        is_self = (
            str(row.sender_type or "") == "bot"
            and str(row.sender_account_id or "").strip() == me_account_id
        )
        if is_self:
            rendered.append({"role": "assistant", "content": row.content})
        else:
            rendered.append(
                _render_group_entry(row, known_accounts=known)
            )

    merged = _merge_consecutive_roles(rendered)
    while merged and merged[0]["role"] != "user":
        merged.pop(0)

    # 合并后仍超限时截掉最旧文字的开头，保留最新结尾。
    total_chars = sum(len(item["content"]) for item in merged)
    if merged and total_chars > MAX_HISTORY_CHARS:
        overflow = total_chars - MAX_HISTORY_CHARS
        first = merged[0]["content"]
        merged[0]["content"] = first[overflow:] if overflow < len(first) else ""
        while merged and not merged[0]["content"]:
            merged.pop(0)
    while merged and merged[0]["role"] != "user":
        merged.pop(0)
    return merged


async def latest_chain_reply(
    *,
    chain_id: str,
    channel: str,
    chat_id: str,
    from_account_id: str,
    after_entry_id: int = 0,
    session_factory=None,
) -> Optional[Dict[str, Any]]:
    """取指定协作链路中某个机器人的最新回复，用于同步移交等待。"""
    if not chain_id:
        return None
    factory = session_factory or get_db_session_factory()
    async with factory() as db:
        result = await db.execute(
            select(GroupTimelineEntry)
            .where(
                GroupTimelineEntry.chain_id == chain_id,
                GroupTimelineEntry.channel == channel,
                GroupTimelineEntry.chat_id == chat_id,
                GroupTimelineEntry.id > int(after_entry_id or 0),
                GroupTimelineEntry.sender_type == "bot",
                GroupTimelineEntry.sender_account_id == from_account_id,
                GroupTimelineEntry.kind == "message",
            )
            .order_by(GroupTimelineEntry.id.desc())
            .limit(1)
        )
        row = result.scalar_one_or_none()
    if row is None:
        return None
    return {"id": row.id, "content": row.content, "created_at": row.created_at}


async def latest_entry_id(
    *,
    channel: str,
    chat_id: str,
    session_factory=None,
) -> int:
    """返回当前群时间线的最大条目 ID（用于同步移交定位起点）。"""
    factory = session_factory or get_db_session_factory()
    async with factory() as db:
        result = await db.execute(
            select(func.max(GroupTimelineEntry.id)).where(
                GroupTimelineEntry.channel == channel,
                GroupTimelineEntry.chat_id == chat_id,
            )
        )
        return int(result.scalar() or 0)
