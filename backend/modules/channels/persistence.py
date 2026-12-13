"""频道消息持久化与上下文构建。"""

import json
import uuid
from typing import Dict, List, Optional

from loguru import logger

from backend.models.message import Message
from backend.modules.compression import build_engine
from backend.modules.channels.base import InboundMessage
from backend.modules.channels.inbound_utils import (
    _build_history_message,
    _encode_message_context,
    _is_group_message,
    _resolve_session_route,
)
from backend.modules.channels.media_utils import promote_inbound_media


class ChannelPersistenceMixin:
    """频道消息持久化与上下文构建方法集合。"""

    # 群聊共享时间线

    def _group_context_config(self, channel: str, account_id: Optional[str]):
        """读取该账号的群聊共享上下文配置；缺失时回退默认值。"""
        try:
            from backend.modules.channels.peers import resolve_channel_account_config

            cfg = resolve_channel_account_config(channel, account_id)
        except Exception:
            cfg = None
        enabled = bool(getattr(cfg, "group_context_enabled", True))
        limit = int(getattr(cfg, "group_context_max_messages", 100) or 100)
        window = int(getattr(cfg, "group_context_window_hours", 72) or 72)
        return enabled, max(10, limit), max(1, window)

    async def _record_inbound_group_message(
        self,
        msg: InboundMessage,
        session_route: Optional[Dict[str, object]] = None,
    ) -> Optional[str]:
        """写入群消息时间线，返回条目 ID（供构建历史时排除当前消息）。"""
        if (msg.metadata or {}).get("_timeline_recorded"):
            return str((msg.metadata or {}).get("_timeline_message_id") or "") or None
        session_route = session_route or _resolve_session_route(msg)
        if not bool(session_route.get("is_group")):
            return None

        account_id = str(session_route.get("source_account_id") or "default")
        enabled, _, _ = self._group_context_config(msg.channel, account_id)
        if not enabled:
            return None

        from backend.modules.channels.group_timeline import (
            LOCAL_MESSAGE_PREFIX,
            record_entry,
        )

        metadata = msg.metadata or {}
        external_id = str(
            metadata.get("message_id") or metadata.get("msgid") or ""
        ).strip()
        message_id = external_id or f"{LOCAL_MESSAGE_PREFIX}{uuid.uuid4().hex}"
        handoff = metadata.get("_handoff") or {}
        content = str(msg.content or "").strip()
        if not content:
            return None

        sender_id = str(session_route.get("sender_id") or msg.sender_id or "")
        sender_type = str(session_route.get("sender_type") or "user")
        sender_account_id = None
        if sender_type == "bot" and sender_id.startswith("bot:"):
            # bot:<account> 形式的 sender_id 还原成账号，避免渲染成「外部机器人」。
            sender_account_id = sender_id[len("bot:"):] or None

        ok = await record_entry(
            channel=msg.channel,
            chat_id=str(session_route.get("group_chat_id") or msg.chat_id),
            thread_id=str(session_route.get("thread_id") or "") or None,
            message_id=message_id,
            sender_id=sender_id,
            sender_name=str(session_route.get("sender_name") or ""),
            sender_type=sender_type,
            sender_account_id=sender_account_id,
            target_account_ids=str(session_route.get("source_account_id") or ""),
            content=content,
            kind="handoff" if handoff else "message",
            chain_id=str(handoff.get("chain_id") or "") or None,
            meta={"mentions": metadata.get("mentions") or []},
            session_factory=self.db_session_factory,
        )
        msg.metadata["_timeline_message_id"] = message_id
        if ok:
            msg.metadata["_timeline_recorded"] = True
        return message_id

    async def _record_group_session_reset(
        self,
        msg: InboundMessage,
        session_route: Optional[Dict[str, object]] = None,
    ) -> bool:
        """写一条会话重置边界（/new、/clear），只对本机器人账号生效。"""
        session_route = session_route or _resolve_session_route(msg)
        if not bool(session_route.get("is_group")):
            return False

        account_id = str(session_route.get("source_account_id") or "default")
        enabled, _, _ = self._group_context_config(msg.channel, account_id)
        if not enabled:
            return False

        from backend.modules.channels.group_timeline import LOCAL_MESSAGE_PREFIX, record_entry

        await record_entry(
            channel=msg.channel,
            chat_id=str(session_route.get("group_chat_id") or msg.chat_id),
            thread_id=str(session_route.get("thread_id") or "") or None,
            message_id=f"{LOCAL_MESSAGE_PREFIX}reset:{uuid.uuid4().hex}",
            sender_id=account_id,
            sender_name=f"机器人[{account_id}]",
            sender_type="bot",
            sender_account_id=account_id,
            content="[会话已重置]",
            kind="reset",
            dedupe=False,
            session_factory=self.db_session_factory,
        )
        return True

    async def _record_group_bot_reply(
        self,
        msg: InboundMessage,
        session_route: Dict[str, object],
        content: str,
    ) -> None:
        """把本机器人发出的群回复写入共享时间线，供其他机器人接上上下文。"""
        if not bool(session_route.get("is_group")):
            return
        if not str(content or "").strip():
            return
        if (msg.metadata or {}).get("_reply_recorded"):
            return

        account_id = str(session_route.get("source_account_id") or "default")
        enabled, _, _ = self._group_context_config(msg.channel, account_id)
        if not enabled:
            return

        from backend.modules.channels.group_timeline import record_entry

        handoff = (msg.metadata or {}).get("_handoff") or {}
        ok = await record_entry(
            channel=msg.channel,
            chat_id=str(session_route.get("group_chat_id") or msg.chat_id),
            thread_id=str(session_route.get("thread_id") or "") or None,
            sender_id=str(account_id),
            sender_name=f"机器人[{account_id}]",
            sender_type="bot",
            sender_account_id=account_id,
            target_account_ids=None,
            content=content,
            kind="message",
            chain_id=str(handoff.get("chain_id") or "") or None,
            dedupe=False,
            session_factory=self.db_session_factory,
        )
        # 写库失败不标记，留给渠道层重试。
        if ok:
            msg.metadata["_reply_recorded"] = True

    async def _group_history_scope(self, session_id: str) -> Optional[Dict[str, object]]:
        """判断该会话是否走群聊共享时间线；返回渲染所需的群信息。"""
        from backend.models.session import Session
        from sqlalchemy import select

        async with self.db_session_factory() as db:
            result = await db.execute(select(Session).where(Session.id == session_id))
            session = result.scalar_one_or_none()
        if session is None:
            return None

        raw_context = getattr(session, "channel_context", None)
        if not raw_context:
            return None
        try:
            context = json.loads(raw_context)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(context, dict) or not context.get("is_group"):
            return None

        channel = str(context.get("channel") or "").strip()
        chat_id = str(context.get("group_chat_id") or context.get("chat_id") or "").strip()
        account_id = str(
            context.get("context_owner_account_id")
            or context.get("account_id")
            or "default"
        )
        if not channel or not chat_id:
            return None

        enabled, limit, window = self._group_context_config(channel, account_id)
        if not enabled:
            return None

        thread_id = str(context.get("thread_id") or "") or None
        # 话题群按话题隔离。
        thread_only_null = False
        if channel == "feishu" and not thread_id:
            try:
                from backend.modules.channels.peers import resolve_channel_account_config

                cfg = resolve_channel_account_config(channel, account_id)
                thread_only_null = bool(getattr(cfg, "group_topic_enabled", True))
            except Exception:
                thread_only_null = False

        return {
            "channel": channel,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "thread_only_null": thread_only_null,
            "me_account_id": account_id,
            "limit": limit,
            "window_hours": window,
        }

    async def _uses_group_history(self, session_id: str) -> bool:
        """会话是否使用群聊共享时间线构建历史。"""
        return await self._group_history_scope(session_id) is not None

    async def _promote_inbound_media(self, msg: InboundMessage, content: str) -> str:
        """把渠道临时媒体转存到工作空间持久目录，并回填附件元信息。"""
        if not msg.media or (msg.metadata or {}).get("_media_promoted"):
            return content

        try:
            promotion = await promote_inbound_media(
                msg.channel,
                msg.media,
                account_id=str((msg.metadata or {}).get("account_id") or "default"),
            )
        except Exception as exc:
            logger.warning(f"[{msg.channel}] Failed to promote inbound media: {exc}")
            return content

        if not promotion.entries:
            return content

        for entry in promotion.entries:
            if entry.stored_path == entry.original_path:
                continue
            content = content.replace(entry.original_path, entry.stored_path)
            windows_path = entry.original_path.replace("/", "\\")
            if windows_path != entry.original_path:
                content = content.replace(windows_path, entry.stored_path)

        msg.media = promotion.media_paths or msg.media
        if promotion.attachment_items:
            msg.metadata["attachment_items"] = promotion.attachment_items
        msg.metadata["_media_promoted"] = True
        return content


    def _build_user_message_context(
        self,
        msg: InboundMessage,
        session_route: Optional[Dict[str, object]] = None,
    ) -> dict:
        session_route = session_route or _resolve_session_route(msg)
        context = {
            "channel": msg.channel,
            "role": "user",
            "sender_id": str(session_route["sender_id"]),
            "sender_name": str(session_route["sender_name"]),
            "source_account_id": str(session_route["source_account_id"]),
            "reply_account_id": str(session_route["reply_account_id"]),
            "context_owner_account_id": str(session_route["context_owner_account_id"]),
            "primary_account_id": str(session_route["primary_account_id"]),
            "session_scope": str(session_route["session_scope"]),
            "is_group": bool(session_route["is_group"]),
            "group_chat_id": (
                str(session_route["group_chat_id"])
                if session_route["is_group"]
                else None
            ),
            "thread_id": session_route.get("thread_id"),
            "sender_type": str(session_route.get("sender_type") or "user"),
            "target_bot_label": str(session_route["target_bot_label"]),
            "reply_bot_label": str(session_route["reply_bot_label"]),
        }
        attachment_items = (msg.metadata or {}).get("attachment_items")
        if isinstance(attachment_items, list) and attachment_items:
            context["attachment_items"] = attachment_items
        return context


    def _build_assistant_message_context(
        self,
        msg: InboundMessage,
        session_route: Optional[Dict[str, object]] = None,
        *,
        assistant_bot_label: Optional[str] = None,
    ) -> dict:
        session_route = session_route or _resolve_session_route(msg)
        context = {
            "channel": msg.channel,
            "role": "assistant",
            "source_account_id": str(session_route["source_account_id"]),
            "reply_account_id": str(session_route["reply_account_id"]),
            "context_owner_account_id": str(session_route["context_owner_account_id"]),
            "primary_account_id": str(session_route["primary_account_id"]),
            "session_scope": str(session_route["session_scope"]),
            "is_group": bool(session_route["is_group"]),
            "group_chat_id": (
                str(session_route["group_chat_id"])
                if session_route["is_group"]
                else None
            ),
            "reply_bot_label": str(session_route["reply_bot_label"]),
            "target_bot_label": str(session_route["target_bot_label"]),
        }
        if assistant_bot_label:
            context["assistant_bot_label"] = str(assistant_bot_label)
        return context


    async def _save_message(
        self,
        session_id: str,
        role: str,
        content: str,
        message_context: Optional[dict] = None,
    ) -> None:
        """保存消息到数据库。"""
        async with self.db_session_factory() as db:
            db.add(
                Message(
                    session_id=session_id,
                    role=role,
                    content=content,
                    message_context=_encode_message_context(message_context),
                )
            )
            await db.commit()


    async def _get_session_history(
        self,
        session_id: str,
        *,
        max_history_messages: Optional[int] = None,
        summary_provider=None,
        exclude_message_id: Optional[str] = None,
        exclude_content: Optional[str] = None,
    ) -> List[dict]:
        """获取会话历史；群会话从共享时间线重建，老会话首轮回退消息表。"""
        from sqlalchemy import select

        if max_history_messages is None:
            max_history_messages = self.max_history_messages
        if summary_provider is None:
            summary_provider = self.agent_loop.provider

        # 每次取历史都用独立引擎实例：摘要随请求生命周期结束、不跨会话累积（跨会话复用会把 A 会话摘要注入 B 会话）
        engine = build_engine(
            provider=summary_provider,
            model=getattr(self.agent_loop, "model", "") or "",
            config=getattr(self.agent_loop, "config", None),
        )

        limit = max_history_messages if max_history_messages != -1 else None

        message_dicts: List[dict] = []
        group_scope = await self._group_history_scope(session_id)
        if group_scope is not None:
            from backend.modules.channels.group_timeline import (
                build_group_history,
                has_entries_other_than,
            )

            message_dicts = await build_group_history(
                channel=str(group_scope["channel"]),
                chat_id=str(group_scope["chat_id"]),
                thread_id=group_scope.get("thread_id"),
                thread_only_null=bool(group_scope.get("thread_only_null")),
                me_account_id=str(group_scope["me_account_id"]),
                limit=int(group_scope["limit"]),
                window_hours=int(group_scope["window_hours"]),
                exclude_message_id=exclude_message_id,
                session_factory=self.db_session_factory,
            )
            if message_dicts and limit is not None:
                message_dicts = message_dicts[-int(limit):]
            elif not message_dicts:
                # 时间线里只有当前这条时不能回退，否则当前消息会重复注入。
                if exclude_message_id and await has_entries_other_than(
                    channel=str(group_scope["channel"]),
                    chat_id=str(group_scope["chat_id"]),
                    message_id=str(exclude_message_id),
                    thread_id=group_scope.get("thread_id"),
                    thread_only_null=bool(group_scope.get("thread_only_null")),
                    session_factory=self.db_session_factory,
                ):
                    return []

        if not message_dicts:
            async with self.db_session_factory() as db:
                if limit is not None:
                    query = (
                        select(Message)
                        .where(Message.session_id == session_id)
                        .order_by(Message.created_at.desc())
                        .limit(limit)
                    )
                    result = await db.execute(query)
                    messages = list(result.scalars().all())
                    message_dicts = [
                        _build_history_message(m) for m in reversed(messages)
                    ]
                else:
                    query = (
                        select(Message)
                        .where(Message.session_id == session_id)
                        .order_by(Message.created_at.asc())
                    )
                    result = await db.execute(query)
                    message_dicts = [
                        _build_history_message(m) for m in result.scalars().all()
                    ]
            # 仅当最后一条确实是当前消息时才剥离，避免误删他人发言。
            if (
                exclude_content
                and message_dicts
                and message_dicts[-1].get("role") == "user"
                and str(exclude_content).strip() in message_dicts[-1].get("content", "")
            ):
                message_dicts = message_dicts[:-1]

        if not summary_provider or not engine.should_compress(message_dicts):
            return message_dicts

        try:
            outcome = await engine.compress(message_dicts)
            if not outcome.ok:
                # 记录未压缩原因：静默降级会让「压缩早已失效」长期不可见
                logger.info(
                    f"[history] Compression skipped for session {session_id}: "
                    f"{outcome.reason} ({outcome.before_tokens} tokens, "
                    f"{len(message_dicts)} messages)"
                )
                return message_dicts

            logger.info(
                f"[history] Compressed session {session_id}: "
                f"{len(message_dicts)} -> {len(outcome.messages)} messages, "
                f"{outcome.before_tokens} -> {outcome.after_tokens} tokens "
                f"(saved {outcome.saved_tokens})"
            )
            return outcome.messages
        except Exception as exc:
            logger.warning(f"Failed to summarize channel history for {session_id}: {exc}")
            return message_dicts


