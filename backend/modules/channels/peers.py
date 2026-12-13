"""渠道机器人同事：列出同渠道账号并解析移交目标。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from backend.modules.config.loader import config_loader

# 昵称包装前缀，如 "机器人[bot2]"、"@bot2"。
_ACCOUNT_WRAPPERS = ("机器人", "bot", "Bot", "BOT", "@", "＠")


def _safe_str(value: Any) -> str:
    return str(value or "").strip()


def resolve_channel_account_config(channel: str, account_id: Optional[str]) -> Any:
    """按渠道 + 账号拿到具体账号配置；找不到时回退到渠道级配置。"""
    channel_config = getattr(config_loader.config.channels, channel, None)
    if channel_config is None:
        return None

    target = _safe_str(account_id) or "default"
    top_id = _safe_str(getattr(channel_config, "account_id", "default")) or "default"
    if target == top_id:
        return channel_config

    accounts = getattr(channel_config, "accounts", {}) or {}
    return accounts.get(target) or channel_config


def list_channel_accounts(channel: str, *, include_disabled: bool = True) -> List[Dict[str, Any]]:
    """列出该渠道配置里的所有机器人账号。"""
    channel_config = getattr(config_loader.config.channels, channel, None)
    if channel_config is None:
        return []

    entries: List[Dict[str, Any]] = []

    def _append(account_id: str, cfg: Any) -> None:
        if cfg is None:
            return
        enabled = bool(getattr(cfg, "enabled", False))
        if not enabled and not include_disabled:
            return
        entries.append(
            {
                "account_id": account_id,
                "display_name": _safe_str(getattr(cfg, "display_name", "")) or account_id,
                "enabled": enabled,
                "owner_id": getattr(cfg, "owner_id", None),
            }
        )

    top_id = _safe_str(getattr(channel_config, "account_id", "default")) or "default"
    _append(top_id, channel_config)

    for raw_account_id, account_cfg in (getattr(channel_config, "accounts", {}) or {}).items():
        account_id = _safe_str(raw_account_id) or _safe_str(
            getattr(account_cfg, "account_id", "default")
        )
        if not account_id or any(item["account_id"] == account_id for item in entries):
            continue
        _append(account_id, account_cfg)

    return entries


def list_channel_peers(channel: str, account_id: Optional[str]) -> List[Dict[str, Any]]:
    """返回同渠道里除自己以外的机器人同事。"""
    me = _safe_str(account_id) or "default"
    peers = [
        item
        for item in list_channel_accounts(channel)
        if item["account_id"] != me
    ]
    return sorted(peers, key=lambda item: item["account_id"])


def _normalize_target(text: str) -> str:
    value = _safe_str(text)
    for wrapper in _ACCOUNT_WRAPPERS:
        if value.startswith(wrapper):
            value = value[len(wrapper):]
    return value.strip("[]()（） <>\"'").strip()


def resolve_bot_target(
    channel: str,
    account_id: Optional[str],
    target: str,
) -> Optional[Dict[str, Any]]:
    """把用户/模型写的目标解析成具体机器人账号。

    支持 account_id、display_name、"机器人[bot2]" 等写法；先精确匹配，
    再退化为大小写不敏感的包含匹配。
    """
    me = _safe_str(account_id) or "default"
    wanted = _normalize_target(target)
    if not wanted:
        return None

    peers = [
        item for item in list_channel_accounts(channel) if item["account_id"] != me
    ]
    if not peers:
        return None

    lowered = wanted.lower()
    for item in peers:
        if lowered in {
            item["account_id"].lower(),
            _safe_str(item["display_name"]).lower(),
        }:
            return item

    for item in peers:
        haystack = f"{item['account_id']} {item['display_name']}".lower()
        if lowered and lowered in haystack:
            return item
    return None


def format_peer_hint(peers: List[Dict[str, Any]]) -> str:
    """把同事机器人列表压成一句给模型看的说明。"""
    if not peers:
        return ""
    parts = [
        f"{item['display_name']}({item['account_id']})"
        for item in peers
    ]
    return "、".join(parts)


def peers_context_block(channel: str, account_id: Optional[str]) -> str:
    """构造注入用的「群内机器人同事」段落；没有同事时返回空串。"""
    peers = list_channel_peers(channel, account_id)
    if not peers:
        return ""

    names = format_peer_hint(peers)
    return (
        "## Group Peers\n"
        f"同一渠道下还有这些机器人同事：{names}。\n"
        "需要把任务交给同事时调用 handoff_to_bot（会在群内可见地移交并带上群聊上下文）；"
        "同事的发言会出现在群聊上下文里，标注为「同事机器人」。"
        "不要假装自己完成了同事的职责，也不要把同事说过的话当成自己说过的。"
    )
