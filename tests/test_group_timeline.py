"""群聊共享时间线与多机器人协同单测。

覆盖四件事：
1. 群历史按时间线重建，且「谁说的」归属正确（同事机器人不会被当成自己）；
2. 连续同角色消息合并，保证 role 交替（Anthropic 兼容）；
3. 同一条消息不会重复入库、当前消息会被排除；
4. 机器人目标解析、私聊拒绝、移交跳数上限。
"""

import asyncio
import types

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.database import Base
from backend.modules.channels import group_timeline
from backend.modules.channels.base import InboundMessage
from backend.modules.channels.persistence import ChannelPersistenceMixin
from backend.modules.tools.handoff import HandoffToBotTool


def run(coro):
    return asyncio.run(coro)


async def _make_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path/'timeline.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return factory, engine


def test_group_history_keeps_ownership(tmp_path):
    """主机器人看到同事机器人的发言时，不能把它当成自己说过的话。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="m1",
                sender_id="ou_zhangsan",
                sender_name="张三",
                sender_type="user",
                target_account_ids=["bot2"],
                content="帮我看下这个季度财报",
                session_factory=factory,
            )
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="m2",
                sender_id="ou_bot3",
                sender_name="机器人[bot3]",
                sender_type="bot",
                sender_account_id="bot3",
                content="毛利率 42%，环比 +3pt",
                session_factory=factory,
            )
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="m3",
                sender_id="bot2",
                sender_name="机器人[bot2]",
                sender_type="bot",
                sender_account_id="bot2",
                content="收到，我来汇总",
                session_factory=factory,
            )

            history = await group_timeline.build_group_history(
                channel="feishu",
                chat_id="oc_group",
                me_account_id="bot2",
                session_factory=factory,
            )
        finally:
            await engine.dispose()

        # 连续两条 user（人 + 同事机器人）会合并为一块，保证 role 交替；
        # 关键是同事的发言留在 user 侧，而不是被伪装成自己的 assistant 发言。
        assert [item["role"] for item in history] == ["user", "assistant"]
        assert "张三" in history[0]["content"]
        assert "机器人[bot3]" in history[0]["content"]
        assert "同事机器人" in history[0]["content"]
        assert history[1]["content"] == "收到，我来汇总"

    run(case())


def test_group_history_merges_consecutive_user_roles(tmp_path):
    """多条用户消息必须合并，否则 Anthropic 会因 role 不交替而报错。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            for index in range(3):
                await group_timeline.record_entry(
                    channel="feishu",
                    chat_id="oc_group",
                    message_id=f"u{index}",
                    sender_id=f"ou_{index}",
                    sender_name=f"成员{index}",
                    sender_type="user",
                    content=f"第{index}条",
                    session_factory=factory,
                )
            history = await group_timeline.build_group_history(
                channel="feishu",
                chat_id="oc_group",
                me_account_id="bot2",
                session_factory=factory,
            )
        finally:
            await engine.dispose()

        assert len(history) == 1
        assert "第0条" in history[0]["content"]
        assert "第2条" in history[0]["content"]

    run(case())


def test_record_dedupes_and_excludes_current_message(tmp_path):
    """同一条消息重复投递只入库一次；构建历史时能排除当前这条。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            first = await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="dup",
                sender_id="ou_a",
                sender_name="A",
                content="你好",
                session_factory=factory,
            )
            second = await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="dup",
                sender_id="ou_a",
                sender_name="A",
                content="你好",
                session_factory=factory,
            )
            history = await group_timeline.build_group_history(
                channel="feishu",
                chat_id="oc_group",
                me_account_id="bot2",
                exclude_message_id="dup",
                session_factory=factory,
            )
        finally:
            await engine.dispose()

        assert first is True
        assert second is False
        assert history == []

    run(case())


def test_handoff_chain_reply_is_addressable(tmp_path):
    """同步移交依赖链路上能取到目标机器人的最新回复。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="handoff-1",
                sender_id="bot:bot2",
                sender_name="机器人[bot2]",
                sender_type="bot",
                sender_account_id="bot2",
                target_account_ids=["bot3"],
                content="帮我查一下留存",
                kind="handoff",
                chain_id="chain-abc",
                session_factory=factory,
            )
            head = await group_timeline.latest_entry_id(
                channel="feishu", chat_id="oc_group", session_factory=factory
            )
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="reply-1",
                sender_id="bot3",
                sender_name="机器人[bot3]",
                sender_type="bot",
                sender_account_id="bot3",
                content="次日留存 31%",
                chain_id="chain-abc",
                session_factory=factory,
                dedupe=False,
            )
            reply = await group_timeline.latest_chain_reply(
                chain_id="chain-abc",
                channel="feishu",
                chat_id="oc_group",
                from_account_id="bot3",
                after_entry_id=head,
                session_factory=factory,
            )
        finally:
            await engine.dispose()

        assert reply is not None
        assert reply["content"] == "次日留存 31%"

    run(case())


def test_reset_boundary_clears_group_history(tmp_path):
    """/new、/clear 之后，共享时间线不能继续把旧对话喂给模型。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="old-1",
                sender_id="ou_a",
                sender_name="A",
                content="旧对话：预算 100 万",
                session_factory=factory,
            )
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                sender_id="bot2",
                sender_name="机器人[bot2]",
                sender_type="bot",
                sender_account_id="bot2",
                content="[会话已重置]",
                kind="reset",
                dedupe=False,
                session_factory=factory,
            )
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="new-1",
                sender_id="ou_a",
                sender_name="A",
                content="新对话：预算 50 万",
                session_factory=factory,
            )
            history = await group_timeline.build_group_history(
                channel="feishu",
                chat_id="oc_group",
                me_account_id="bot2",
                session_factory=factory,
            )
        finally:
            await engine.dispose()

        assert len(history) == 1
        assert "新对话" in history[0]["content"]
        assert "旧对话" not in history[0]["content"]

    run(case())


def test_reset_boundary_is_per_bot(tmp_path):
    """A 重置会话不应抹掉 B 的上下文。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                message_id="m1",
                sender_id="ou_a",
                sender_name="A",
                content="群里说过的事",
                session_factory=factory,
            )
            await group_timeline.record_entry(
                channel="feishu",
                chat_id="oc_group",
                sender_id="bot1",
                sender_name="机器人[bot1]",
                sender_type="bot",
                sender_account_id="bot1",
                content="[会话已重置]",
                kind="reset",
                dedupe=False,
                session_factory=factory,
            )
            for me in ("bot1", "bot2"):
                history = await group_timeline.build_group_history(
                    channel="feishu",
                    chat_id="oc_group",
                    me_account_id=me,
                    session_factory=factory,
                )
                if me == "bot1":
                    assert history == []
                else:
                    assert history and "群里说过的事" in history[0]["content"]
        finally:
            await engine.dispose()

    run(case())


class _StubHandler(ChannelPersistenceMixin):
    """只挂持久化 mixin 的最小处理器，用于验证写入/读取走同一个库。"""

    def __init__(self, factory):
        self.db_session_factory = factory
        self.max_history_messages = 50
        self.agent_loop = types.SimpleNamespace(provider=None, model="", config=None)

    def _group_context_config(self, channel, account_id):
        return True, 100, 72


def _group_session_context(chat_id: str, account_id: str = "bot2") -> dict:
    return {
        "channel": "feishu",
        "account_id": account_id,
        "context_owner_account_id": account_id,
        "group_chat_id": chat_id,
        "thread_id": None,
        "is_group": True,
    }


def test_inbound_group_message_uses_injected_session_factory(tmp_path):
    """写入必须落在注入的库：否则会出现「写 A 库、读 B 库，历史永远为空」。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            handler = _StubHandler(factory)
            msg = InboundMessage(
                channel="feishu",
                sender_id="ou_a",
                chat_id="oc_g",
                content="大家好",
                metadata={
                    "chat_type": "group",
                    "account_id": "bot2",
                    "message_id": "g1",
                    "sender_name": "张三",
                },
            )
            await handler._record_inbound_group_message(msg)
            rows = await group_timeline.fetch_entries(
                channel="feishu", chat_id="oc_g", session_factory=factory
            )
            assert [row.message_id for row in rows] == ["g1"]
        finally:
            await engine.dispose()

    run(case())


def test_legacy_group_session_falls_back_exactly_once(tmp_path):
    """老会话升级后的第一轮要能接上旧历史，第二轮起必须只信时间线。"""

    async def case():
        import json

        from backend.models.message import Message
        from backend.models.session import Session

        factory, engine = await _make_factory(tmp_path)
        try:
            handler = _StubHandler(factory)
            sid = "legacy-session"
            async with factory() as db:
                db.add(
                    Session(
                        id=sid,
                        name="feishu:bot2:oc_legacy",
                        channel_context=json.dumps(_group_session_context("oc_legacy")),
                    )
                )
                db.add(
                    Message(session_id=sid, role="user", content="升级前的历史消息")
                )
                await db.commit()

            first = InboundMessage(
                channel="feishu",
                sender_id="ou_a",
                chat_id="oc_legacy",
                content="升级后的第一条",
                metadata={
                    "chat_type": "group",
                    "account_id": "bot2",
                    "message_id": "l1",
                },
            )
            await handler._record_inbound_group_message(first)
            history = await handler._get_session_history(
                sid, exclude_message_id="l1", exclude_content="升级后的第一条"
            )
            assert history and "升级前的历史消息" in history[-1]["content"]
            assert all("升级后的第一条" not in item["content"] for item in history)

            second = InboundMessage(
                channel="feishu",
                sender_id="ou_a",
                chat_id="oc_legacy",
                content="升级后的第二条",
                metadata={
                    "chat_type": "group",
                    "account_id": "bot2",
                    "message_id": "l2",
                },
            )
            await handler._record_inbound_group_message(second)
            history2 = await handler._get_session_history(
                sid, exclude_message_id="l2", exclude_content="升级后的第二条"
            )
            assert all("升级前的历史消息" not in item["content"] for item in history2)
            assert "升级后的第一条" in history2[-1]["content"]
        finally:
            await engine.dispose()

    run(case())


def test_group_history_is_capped_by_chars(tmp_path):
    """超长群历史要按字符截断，但不能把整段历史一起丢掉。"""

    async def case():
        factory, engine = await _make_factory(tmp_path)
        try:
            for index in range(8):
                await group_timeline.record_entry(
                    channel="feishu",
                    chat_id="oc_long",
                    message_id=f"long-{index}",
                    sender_id=f"ou_{index}",
                    sender_name=f"成员{index}",
                    sender_type="user",
                    content=f"第{index}条：" + ("资料" * 2500),
                    session_factory=factory,
                )
            history = await group_timeline.build_group_history(
                channel="feishu",
                chat_id="oc_long",
                me_account_id="bot2",
                session_factory=factory,
            )
            assert history, "不能因为超长就把历史清空"
            assert sum(len(item["content"]) for item in history) <= (
                group_timeline.MAX_HISTORY_CHARS
            )
            assert "第7条" in history[-1]["content"]
        finally:
            await engine.dispose()

    run(case())


def test_format_message_for_model_marks_assistant_bot():
    """镜像进主会话的同事发言必须带归属，不能被当成自己的话。"""
    from backend.modules.channels.inbound_utils import _format_message_for_model

    ctx = {
        "is_group": True,
        "sender_name": "张三",
        "target_bot_label": "机器人[bot1]",
        "session_scope": "group_shared_primary",
    }
    assert _format_message_for_model("assistant", "结论 A", ctx) == "结论 A"
    assert (
        _format_message_for_model(
            "assistant",
            "结论 A",
            {**ctx, "assistant_bot_label": "机器人[bot2]"},
        )
        == "[由机器人[bot2]发言]\n结论 A"
    )


def test_peers_context_block_lists_teammates(monkeypatch):
    """系统上下文要告诉模型「群里还有哪些同事」。"""
    from backend.modules.channels import peers
    from backend.modules.config import loader

    fake_channel = types.SimpleNamespace(
        account_id="bot1",
        display_name="主控",
        enabled=True,
        accounts={
            "bot2": types.SimpleNamespace(account_id="bot2", display_name="分析师", enabled=True),
            "bot3": types.SimpleNamespace(account_id="bot3", display_name="文档", enabled=False),
        },
    )
    monkeypatch.setattr(
        loader.config_loader,
        "config",
        types.SimpleNamespace(channels=types.SimpleNamespace(feishu=fake_channel)),
        raising=False,
    )

    block = peers.peers_context_block("feishu", "bot1")
    assert "分析师(bot2)" in block
    assert "文档(bot3)" in block
    assert "handoff_to_bot" in block
    assert peers.peers_context_block("feishu", "bot2").count("主控(bot1)") == 1


def test_resolve_bot_target(monkeypatch):
    """支持 account_id、显示名和「机器人[x]」等写法。"""
    from backend.modules.channels import peers
    from backend.modules.config import loader

    fake_channel = types.SimpleNamespace(
        account_id="bot1",
        display_name="主控",
        enabled=True,
        accounts={
            "bot2": types.SimpleNamespace(account_id="bot2", display_name="分析师", enabled=True),
            "bot3": types.SimpleNamespace(account_id="bot3", display_name="PRD助手", enabled=True),
        },
    )
    fake_config = types.SimpleNamespace(
        channels=types.SimpleNamespace(feishu=fake_channel)
    )
    monkeypatch.setattr(loader.config_loader, "config", fake_config, raising=False)

    assert peers.resolve_bot_target("feishu", "bot1", "bot3")["account_id"] == "bot3"
    assert peers.resolve_bot_target("feishu", "bot1", "机器人[bot2]")["account_id"] == "bot2"
    assert peers.resolve_bot_target("feishu", "bot1", "PRD助手")["account_id"] == "bot3"
    assert peers.resolve_bot_target("feishu", "bot1", "不存在的") is None


def _set_tool_context(channel: str, chat_id: str, chat_type: str, account_id: str, handoff: dict | None = None):
    from backend.modules.tools import handoff as handoff_module

    handoff_module._message_context.set(
        {
            "channel": channel,
            "chat_id": chat_id,
            "sender_id": "ou_user",
            "metadata": {
                "account_id": account_id,
                "chat_type": chat_type,
                "_handoff": handoff or {},
            },
        }
    )


def test_handoff_refuses_private_chat(monkeypatch):
    from backend.modules.channels import bus_registry

    bus = types.SimpleNamespace(publish_inbound=None, publish_outbound=None)
    monkeypatch.setattr(bus_registry, "_message_bus", bus, raising=False)
    _set_tool_context("feishu", "ou_user", "p2p", "bot1")

    result = run(HandoffToBotTool().execute_outcome(target="bot2", task="查数据"))
    assert result.state.name == "FAILED"
    assert "群聊" in result.display_text


def test_handoff_blocks_hop_overflow(tmp_path, monkeypatch):
    """A→B→A 的链路必须在跳数上限处停住。"""
    from backend.modules.channels import bus_registry, peers
    from backend.modules.config import loader

    published = []

    class FakeBus:
        async def publish_inbound(self, message):
            published.append(message)

        async def publish_outbound(self, message):
            return None

    fake_channel = types.SimpleNamespace(
        account_id="bot1",
        display_name="主控",
        enabled=True,
        handoff_enabled=True,
        handoff_max_hops=1,
        accounts={
            "bot2": types.SimpleNamespace(account_id="bot2", display_name="分析师", enabled=True),
        },
    )
    fake_config = types.SimpleNamespace(
        channels=types.SimpleNamespace(feishu=fake_channel)
    )
    monkeypatch.setattr(loader.config_loader, "config", fake_config, raising=False)
    monkeypatch.setattr(bus_registry, "_message_bus", FakeBus(), raising=False)
    _set_tool_context(
        "feishu", "oc_group", "group", "bot1", handoff={"chain_id": "c1", "hop": 1}
    )

    result = run(HandoffToBotTool().execute_outcome(target="bot2", task="查数据"))
    assert result.state.name == "FAILED"
    assert "上限" in result.display_text
    assert published == []


def test_handoff_publishes_group_inbound(tmp_path, monkeypatch):
    """正常移交会把任务以机器人身份投递到同一个群。"""
    from backend.modules.channels import bus_registry
    from backend.modules.config import loader

    published = []

    class FakeBus:
        async def publish_inbound(self, message):
            published.append(message)

        async def publish_outbound(self, message):
            return None

    fake_channel = types.SimpleNamespace(
        account_id="bot1",
        display_name="主控",
        enabled=True,
        handoff_enabled=True,
        handoff_max_hops=3,
        accounts={
            "bot2": types.SimpleNamespace(account_id="bot2", display_name="分析师", enabled=True),
        },
    )
    fake_config = types.SimpleNamespace(channels=types.SimpleNamespace(feishu=fake_channel))
    monkeypatch.setattr(loader.config_loader, "config", fake_config, raising=False)
    monkeypatch.setattr(bus_registry, "_message_bus", FakeBus(), raising=False)
    _set_tool_context("feishu", "oc_group", "group", "bot1")

    result = run(
        HandoffToBotTool().execute_outcome(target="分析师", task="查一下本周留存")
    )

    assert result.state.name == "SUCCEEDED"
    assert len(published) == 1
    message: InboundMessage = published[0]
    assert message.chat_id == "oc_group"
    assert message.metadata["account_id"] == "bot2"
    assert message.metadata["sender_type"] == "bot"
    assert message.metadata["_handoff"]["from_account"] == "bot1"
    assert message.metadata["_handoff"]["hop"] == 1
