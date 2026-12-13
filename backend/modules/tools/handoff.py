"""跨机器人任务移交：走进程内总线，可选同步等待对方回复。"""

from __future__ import annotations

import asyncio
import time
import uuid
from contextvars import ContextVar
from typing import Any, Dict, List, Optional

from loguru import logger

from backend.modules.channels.base import InboundMessage, OutboundMessage
from backend.modules.channels.bus_registry import get_message_bus
from backend.modules.channels.peers import (
    list_channel_peers,
    resolve_bot_target,
    resolve_channel_account_config,
)
from backend.modules.tools.base import Tool
from backend.modules.tools.execution import (
    ErrorCategory,
    RetrySafety,
    SideEffectState,
    ToolResult,
)

_message_context: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "handoff_message_context", default=None
)

MAX_WAIT_SECONDS = 120
POLL_INTERVAL_SECONDS = 1.0


class HandoffToBotTool(Tool):
    """把任务移交给同一渠道的其他机器人，并可选等待对方回复。"""

    def __init__(self, channel_manager: Any = None):
        self.channel_manager = channel_manager

    # Tool 协议

    def set_message_context(self, message_context: Optional[Dict[str, Any]]) -> None:
        _message_context.set(message_context)

    @property
    def name(self) -> str:
        return "handoff_to_bot"

    @property
    def description(self) -> str:
        return (
            "把任务移交给同一渠道（同一个群）里的另一个机器人同事，可附带群聊上下文。"
            "适合职责分工明确的场景：你负责汇总，同事负责查数据/写代码/复核。"
            "移交会写进群共享时间线，对方下一轮能看到；wait_seconds>0 时会同步等待对方回复。"
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "目标机器人账号或显示名，例如 bot2、机器人[分析师]",
                },
                "task": {
                    "type": "string",
                    "description": "要交给对方的任务描述，写清楚背景、要求和期望产出",
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": "等待对方回复的秒数；0 表示异步移交（默认 0，最多 120）",
                },
            },
            "required": ["target", "task"],
        }

    # 执行

    async def execute_outcome(
        self,
        target: str,
        task: str,
        wait_seconds: int = 0,
        **kwargs: Any,
    ) -> ToolResult:
        context = _message_context.get() or {}
        metadata: Dict[str, Any] = dict(context.get("metadata") or {})
        channel = str(context.get("channel") or metadata.get("channel") or "").strip()
        chat_id = str(context.get("chat_id") or "").strip()
        me_account = str(metadata.get("account_id") or "default").strip() or "default"

        if not channel or not chat_id:
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                "当前消息没有可用的渠道/群信息，无法移交。",
            )
        if str(metadata.get("chat_type") or "").lower() != "group":
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                "只能在群聊里移交任务；私聊没有「同事机器人」概念。",
            )
        if not str(task or "").strip():
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                "task 不能为空：请写清楚要对方做什么。",
            )

        source_config = resolve_channel_account_config(channel, me_account)
        if not bool(getattr(source_config, "handoff_enabled", True)):
            return ToolResult.failure(
                ErrorCategory.PERMISSION,
                "当前机器人未开启任务移交（handoff_enabled=false）。",
            )

        target_bot = resolve_bot_target(channel, me_account, target)
        if target_bot is None:
            peers = list_channel_peers(channel, me_account)
            available = "、".join(
                f"{item['display_name']}({item['account_id']})" for item in peers
            ) or "（没有其他机器人）"
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                f"找不到目标机器人「{target}」。可用的同事机器人：{available}",
            )
        if not target_bot.get("enabled"):
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                f"目标机器人 {target_bot['account_id']} 当前未启用，无法接收任务。",
            )

        bus = get_message_bus()
        if bus is None and self.channel_manager is not None:
            bus = getattr(self.channel_manager, "bus", None)
        if bus is None:
            return ToolResult.failure(
                ErrorCategory.DEPENDENCY,
                "消息总线尚未就绪，无法移交任务。",
            )

        # 同一条链路最多移交 handoff_max_hops 次，避免 A→B→A。
        handoff_meta = metadata.get("_handoff") or {}
        chain_id = str(handoff_meta.get("chain_id") or "") or f"chain-{uuid.uuid4().hex[:12]}"
        hop = int(handoff_meta.get("hop") or 0) + 1
        max_hops = int(getattr(source_config, "handoff_max_hops", 3) or 3)
        if hop > max_hops:
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                f"本次协作链路已移交 {hop - 1} 次，超过上限 {max_hops} 次，停止继续移交以避免死循环。",
            )

        start_entry_id = 0
        try:
            from backend.modules.channels.group_timeline import latest_entry_id

            start_entry_id = await latest_entry_id(channel=channel, chat_id=chat_id)
        except Exception as exc:
            logger.debug(f"[handoff] Failed to read timeline head: {exc}")

        target_account = target_bot["account_id"]
        if str(target_account) == me_account:
            return ToolResult.failure(
                ErrorCategory.VALIDATION,
                "不能把任务移交给当前机器人自己。",
            )
        handoff_id = f"handoff:{uuid.uuid4().hex}"
        inbound_metadata: Dict[str, Any] = {
            "account_id": target_account,
            "chat_type": "group",
            "is_group": True,
            "chatid": chat_id,
            "from": {"userid": f"bot:{me_account}"},
            "sender_name": f"机器人[{me_account}]",
            "sender_type": "bot",
            "message_id": handoff_id,
            "thread_id": metadata.get("thread_id"),
            "thread_reply_message_id": metadata.get("thread_reply_message_id"),
            "_handoff": {
                "chain_id": chain_id,
                "hop": hop,
                "from_account": me_account,
            },
        }
        inbound = InboundMessage(
            channel=channel,
            sender_id=f"bot:{me_account}",
            chat_id=chat_id,
            content=str(task).strip(),
            metadata=inbound_metadata,
        )

        try:
            await bus.publish_inbound(inbound)
        except Exception as exc:
            logger.warning(f"[handoff] Failed to publish inbound: {exc}")
            return ToolResult.failure(
                ErrorCategory.DEPENDENCY,
                f"移交失败：{exc}",
            )

        await self._announce(source_channel=channel, me_account=me_account, chat_id=chat_id, metadata=metadata, target_account=target_account, task=str(task))
        logger.info(
            f"[handoff] {me_account} → {target_account} (chain={chain_id}, hop={hop})"
        )

        reply_text = ""
        wait = max(0, min(MAX_WAIT_SECONDS, int(wait_seconds or 0)))
        if wait > 0:
            # 等待不能超过工具超时预算。
            wait = min(wait, self._wait_budget_seconds())
            reply_text = await self._wait_for_reply(
                channel=channel,
                chat_id=chat_id,
                chain_id=chain_id,
                target_account=target_account,
                start_entry_id=start_entry_id,
                wait_seconds=wait,
            )

        target_label = f"机器人[{target_account}]"
        if reply_text:
            output = (
                f"已移交给 {target_label}，并收到回复：\n{reply_text}\n\n"
                "请在最终回复里转述同事的结论，并注明是谁给的。"
            )
        elif wait > 0:
            output = (
                f"已移交给 {target_label}（协作链路 {chain_id}），"
                f"等待 {wait} 秒未收到回复。对方会在群里异步回复，下一轮你能在群聊上下文里看到。"
            )
        else:
            output = (
                f"已移交给 {target_label}（协作链路 {chain_id}）。"
                "对方会在群里回复；下一轮你的群聊上下文里会出现它的发言，标注为「同事机器人」。"
            )

        return ToolResult.success(
            output,
            retry_safety=RetrySafety.UNSAFE,
            side_effect_state=SideEffectState.COMMITTED,
        )

    # 内部实现

    def _wait_budget_seconds(self) -> int:
        """同步等待的安全上限：留出工具超时的余量。"""
        try:
            from backend.modules.config.loader import config_loader

            budget = int(config_loader.config.agent.tool_timeout_seconds) - 8
        except Exception:
            budget = 30
        return max(10, min(MAX_WAIT_SECONDS, budget))

    async def _announce(
        self,
        *,
        source_channel: str,
        me_account: str,
        chat_id: str,
        metadata: Dict[str, Any],
        target_account: str,
        task: str,
    ) -> None:
        """在群里发一条可见的移交播报，让人知道「谁把什么交给了谁」。"""
        bus = get_message_bus()
        if bus is None and self.channel_manager is not None:
            bus = getattr(self.channel_manager, "bus", None)
        if bus is None:
            return

        brief = " ".join(str(task or "").split())
        if len(brief) > 120:
            brief = brief[:120] + "…"
        content = f"🔁 已把任务移交给 机器人[{target_account}]：{brief}"
        outbound = OutboundMessage(
            channel=source_channel,
            chat_id=chat_id,
            content=content,
            metadata={
                "account_id": me_account,
                "chat_type": "group",
                "is_group": True,
                "thread_reply_message_id": metadata.get("thread_reply_message_id"),
                # 播报不进模型上下文。
                "_skip_timeline": True,
            },
        )
        try:
            await bus.publish_outbound(outbound)
        except Exception as exc:
            logger.debug(f"[handoff] Announce failed: {exc}")

    async def _wait_for_reply(
        self,
        *,
        channel: str,
        chat_id: str,
        chain_id: str,
        target_account: str,
        start_entry_id: int,
        wait_seconds: int,
    ) -> str:
        """轮询群时间线，等待目标机器人针对本链路的最新回复。"""
        from backend.modules.channels.group_timeline import latest_chain_reply

        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            try:
                reply = await latest_chain_reply(
                    chain_id=chain_id,
                    channel=channel,
                    chat_id=chat_id,
                    from_account_id=target_account,
                    after_entry_id=start_entry_id,
                )
            except Exception as exc:
                logger.debug(f"[handoff] Poll failed: {exc}")
                continue
            if reply and str(reply.get("content") or "").strip():
                return str(reply["content"]).strip()
        return ""
