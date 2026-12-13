"""Dedicated `message_reaction_count` poller for the Group A channel bot (`CHANNEL_BOT_TOKEN` only).

- Calls `getUpdates` with `allowed_updates=["message_reaction_count"]` ONLY and an explicit offset cursor kept in
  `channel_hub_poll_state`.
- NEVER calls `deleteWebhook` and is NEVER registered in `DynamicBotManager`.
- HTTP 409 (webhook set / another poller) -> `CONFLICT_BACKOFF` without advancing the cursor.
- Never sends messages. Tests / demo inject a fake `transport`.
"""
from __future__ import annotations

import os
from typing import Any, Mapping

from channel_hub.storage import ChannelHubDatabase
from channel_hub.telegram import TELEGRAM_API_BASE, Transport, _default_transport

POLLER_NAME = "channel_reaction_poller"
ALLOWED_UPDATES: tuple[str, ...] = ("message_reaction_count",)
TOKEN_ENV = "CHANNEL_BOT_TOKEN"


def reaction_key(reaction_type: Any) -> str | None:
    """Telegram ReactionType -> stable emoji key (`👍`, `custom:<id>`, `paid`)."""
    if isinstance(reaction_type, str):
        return reaction_type or None
    if not isinstance(reaction_type, Mapping):
        return None
    kind = str(reaction_type.get("type") or "")
    if kind == "emoji" and reaction_type.get("emoji"):
        return str(reaction_type["emoji"])
    if kind == "custom_emoji" and reaction_type.get("custom_emoji_id"):
        return f"custom:{reaction_type['custom_emoji_id']}"
    return kind or None


def reaction_counts(reactions: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in reactions or []:
        if not isinstance(r, Mapping):
            continue
        key = reaction_key(r.get("type"))
        if not key:
            continue
        try:
            total = max(0, int(r.get("total_count") or 0))
        except (TypeError, ValueError):
            continue
        counts[key] = counts.get(key, 0) + total
    return counts


class ReactionPoller:
    def __init__(self, hub: ChannelHubDatabase, transport: Transport | None = None,
                 env: Mapping[str, str] | None = None, channel_chat_map: Mapping[str, str] | None = None,
                 timeout: float = 15) -> None:
        self.hub = hub
        self.transport = transport
        self.env = env if env is not None else os.environ
        self.channel_chat_map = dict(channel_chat_map) if channel_chat_map else None
        self.timeout = float(timeout)

    def chat_map(self) -> dict[str, str]:
        """`str(chat.id) -> channel_key` from the explicit map or the configured `CHANNEL_ID_*` env values."""
        if self.channel_chat_map is not None:
            return {str(k).strip(): str(v) for k, v in self.channel_chat_map.items() if str(k).strip()}
        out: dict[str, str] = {}
        for ch in self.hub.list_channels():
            chat_id = str(self.env.get(str(ch.get("channel_id_env") or ""), "") or "").strip()
            if chat_id:
                out[chat_id] = str(ch["channel_key"])
        return out

    def build_request(self, token: str, limit: int = 100) -> tuple[str, dict[str, Any]]:
        offset = self.hub.get_poll_offset(POLLER_NAME)
        payload: dict[str, Any] = {"allowed_updates": list(ALLOWED_UPDATES), "timeout": 0,
                                   "limit": max(1, min(int(limit), 100))}
        if offset > 0:
            payload["offset"] = offset + 1
        return f"{TELEGRAM_API_BASE}/bot{token}/getUpdates", payload

    def poll_once(self, limit: int = 100) -> dict[str, Any]:
        token = str(self.env.get(TOKEN_ENV, "") or "").strip()
        if not token:
            return {"status": "BLOCKED", "reason": "MISSING_CHANNEL_BOT_TOKEN", "advanced": False}
        start_offset = self.hub.get_poll_offset(POLLER_NAME)
        url, payload = self.build_request(token, limit)
        send = self.transport or _default_transport
        try:
            status, body = send(url, payload, self.timeout)
        except Exception as exc:  # network/timeout: nothing processed, cursor untouched
            return {"status": "ERROR", "reason": "TRANSPORT_ERROR", "detail": type(exc).__name__, "advanced": False}
        if int(status) == 409:
            return {"status": "CONFLICT_BACKOFF", "reason": "WEBHOOK_OR_POLLER_CONFLICT", "advanced": False}
        body = body if isinstance(body, dict) else {}
        if int(status) != 200 or body.get("ok") is not True:
            return {"status": "ERROR", "reason": f"HTTP_{int(status)}", "advanced": False}
        updates = body.get("result") if isinstance(body.get("result"), list) else []

        chat_map = self.chat_map()
        max_update_id = start_offset
        recorded = ignored = 0
        for upd in updates:
            if not isinstance(upd, Mapping):
                continue
            try:
                uid = int(upd.get("update_id"))
            except (TypeError, ValueError):
                continue
            max_update_id = max(max_update_id, uid)
            mrc = upd.get("message_reaction_count")
            if not isinstance(mrc, Mapping):
                ignored += 1
                continue
            chat = mrc.get("chat") if isinstance(mrc.get("chat"), Mapping) else {}
            channel_key = chat_map.get(str(chat.get("id", "")).strip())
            try:
                message_id = int(mrc.get("message_id"))
            except (TypeError, ValueError):
                message_id = None
            if not channel_key or message_id is None:
                ignored += 1
                continue
            self.hub.record_reaction_snapshot(channel_key, message_id, reaction_counts(mrc.get("reactions")))
            recorded += 1
        advanced = max_update_id > start_offset
        if advanced:
            self.hub.set_poll_offset(POLLER_NAME, max_update_id)
        return {"status": "OK", "reason": "POLLED", "advanced": advanced, "updates": len(updates),
                "recorded": recorded, "ignored": ignored, "last_update_id": max_update_id}
