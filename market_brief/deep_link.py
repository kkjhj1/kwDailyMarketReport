"""Group A `/start <payload>` deep-link parser + channel funnel attribution (Phase C).

Channel posts (see `channel_hub/formatters.py`) carry one CTA that deep-links into the owning 1:1 bot as
`/start from_ch_<brief|travel|chungyak>_<slug>`. This module:

- parses `/start`, `/start@bot`, `/start <payload>`, `/start@bot <payload>` strictly (never raises);
- maps a Group A payload to `(channel_key, bot_id, slug)`;
- resolves the channel item context from the sidecar `channel_hub.sqlite3` and increments the per-day funnel
  counter at most once per call. The sidecar DB is NEVER created here (missing file -> context without lookup),
  and no `chat_id` / `user_id` is ever passed to or stored in the sidecar;
- renders an HTML-escaped context banner from whitelisted item-context fields only (never raw JSON, never
  fabricated fields).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import html
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

logger = logging.getLogger(__name__)

PAYLOAD_MAX_LEN = 64
_START_TOKEN_RE = re.compile(r"/start(?:@([A-Za-z0-9_]{1,64}))?", re.IGNORECASE)
_PAYLOAD_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

# payload prefix -> (channel_key, bot_id)
GROUP_A_PREFIXES: tuple[tuple[str, str, str], ...] = (
    ("from_ch_brief_", "brief_ch", "brief_bot"),
    ("from_ch_travel_", "travel_ch", "travel_bot"),
    ("from_ch_chungyak_", "chungyak_ch", "chungyak_bot"),
)

# Whitelisted item-context fields per channel (everything else in item_context_json is dropped).
CONTEXT_WHITELIST: dict[str, tuple[str, ...]] = {
    "brief_ch": ("slot", "date_kst"),
    "travel_ch": ("route", "price_krw", "airline"),
    "chungyak_ch": ("notice_key", "kind", "receipt_start", "receipt_end"),
}
_MAX_FIELD_LEN = 40


@dataclass(frozen=True)
class StartCommand:
    command: str
    bot_username: str | None
    payload: str | None
    is_valid_payload: bool


@dataclass
class GroupAContext:
    channel_key: str
    bot_id: str
    slug: str
    payload: str
    item_id: str | None = None
    title: str = ""
    context: dict[str, Any] = field(default_factory=dict)
    attributed: bool = False


def parse_start_command(text: str | None) -> StartCommand | None:
    """Parses a `/start` command. Returns None when `text` is not a `/start` command (or has a malformed
    bot mention). An invalid / multi-token / overlong argument yields `payload=None, is_valid_payload=False`."""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    parts = raw.split(maxsplit=1)
    m = _START_TOKEN_RE.fullmatch(parts[0])
    if m is None:
        return None
    bot_username = m.group(1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    if not rest:
        return StartCommand("/start", bot_username, None, False)
    if len(rest) <= PAYLOAD_MAX_LEN and _PAYLOAD_RE.fullmatch(rest):
        return StartCommand("/start", bot_username, rest, True)
    return StartCommand("/start", bot_username, None, False)


def parse_group_a_payload(payload: str | None) -> tuple[str, str, str] | None:
    """`from_ch_<brief|travel|chungyak>_<slug>` -> `(channel_key, bot_id, slug)`; anything else -> None."""
    if not isinstance(payload, str) or not payload or len(payload) > PAYLOAD_MAX_LEN:
        return None
    if not _PAYLOAD_RE.fullmatch(payload):
        return None
    for prefix, channel_key, bot_id in GROUP_A_PREFIXES:
        if payload.startswith(prefix):
            slug = payload[len(prefix):]
            if not slug:
                return None
            return channel_key, bot_id, slug
    return None


def _clip(value: Any) -> str:
    text = " ".join(str(value).split())
    return text[:_MAX_FIELD_LEN]


def _safe_context(channel_key: str, raw_json: Any) -> dict[str, Any]:
    """Parses `item_context_json` and keeps only whitelisted, type-checked scalar fields."""
    try:
        data = json.loads(raw_json) if isinstance(raw_json, str) and raw_json else {}
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for key in CONTEXT_WHITELIST.get(channel_key, ()):
        value = data.get(key)
        if value is None or isinstance(value, (dict, list, tuple, bool)):
            continue
        if key == "price_krw":
            try:
                price = int(value)
            except (TypeError, ValueError):
                continue
            if price > 0:
                out[key] = price
            continue
        text = _clip(value)
        if text:
            out[key] = text
    return out


def _resolve_db_path(db_path: str | Path | None) -> Path:
    if db_path is None:
        db_path = os.environ.get("CHANNEL_HUB_DB_PATH") or "channel_hub.sqlite3"
    return Path(db_path)


def resolve_group_a_context(
    parsed: StartCommand | str | None,
    *,
    db_path: str | Path | None = None,
    now_kst: datetime | None = None,
    record_attribution: bool = True,
) -> GroupAContext | None:
    """Resolves a Group A context for a `/start` command (StartCommand or raw text). Fail-open: DB errors are
    logged without PII and never break `/start`. The sidecar DB file is never created here."""
    try:
        cmd = parse_start_command(parsed) if isinstance(parsed, str) else parsed
    except Exception:  # defensive: parsing never breaks /start
        return None
    if not isinstance(cmd, StartCommand) or not cmd.is_valid_payload or not cmd.payload:
        return None
    mapped = parse_group_a_payload(cmd.payload)
    if mapped is None:
        return None
    channel_key, bot_id, slug = mapped
    ctx = GroupAContext(channel_key=channel_key, bot_id=bot_id, slug=slug, payload=cmd.payload)

    path = _resolve_db_path(db_path)
    try:
        if not path.is_file():
            return ctx  # never create the sidecar DB from the /start path
        from channel_hub.storage import ChannelHubDatabase

        hub = ChannelHubDatabase(path)
        item = hub.get_item_by_slug(channel_key, slug)
        if item is None:
            return ctx
        ctx.item_id = str(item.get("item_id") or "") or None
        ctx.context = _safe_context(channel_key, item.get("item_context_json"))
        if record_attribution:
            # Aggregate counter only: (channel_key, slug, KST date) -> count. No chat_id / user_id.
            hub.increment_funnel_count(channel_key, slug, item_id=ctx.item_id, now_kst=now_kst)
            ctx.attributed = True
    except Exception as exc:  # fail-open: /start must keep working
        logger.warning("Group A deep-link lookup skipped (%s, channel=%s)", type(exc).__name__, channel_key)
    return ctx


def resolve_start_context_for_bot(
    text: str | None,
    bot_id: str,
    *,
    db_path: str | Path | None = None,
    now_kst: datetime | None = None,
    record_attribution: bool = True,
) -> GroupAContext | None:
    """Resolves (and attributes, at most once) a Group A context only when the payload targets `bot_id`.
    A payload for another bot is ignored without touching the sidecar DB."""
    try:
        cmd = parse_start_command(text)
        if cmd is None or not cmd.is_valid_payload:
            return None
        mapped = parse_group_a_payload(cmd.payload)
        if mapped is None or mapped[1] != str(bot_id or ""):
            return None
    except Exception:
        return None
    return resolve_group_a_context(
        cmd, db_path=db_path, now_kst=now_kst, record_attribution=record_attribution
    )


_BRIEF_SLOT_LABELS = {"am": "모닝 시황", "pm": "마감 시황"}
_CHUNGYAK_KIND_LABELS = {"chungyak_new": "신규 공고", "chungyak_d1": "접수 D-1"}


def render_group_a_context_banner(ctx: GroupAContext | None) -> str:
    """Escaped HTML banner from whitelisted fields only. Missing fields are omitted (never fabricated)."""
    if ctx is None:
        return ""
    c = ctx.context if isinstance(ctx.context, dict) else {}
    esc = lambda v: html.escape(str(v), quote=True)  # noqa: E731
    lines = ["📣 <b>채널에서 바로 오셨네요!</b>"]
    if ctx.channel_key == "brief_ch":
        parts = []
        if c.get("date_kst"):
            parts.append(f"🗓 {esc(c['date_kst'])}")
        slot = str(c.get("slot") or "")
        if slot:
            parts.append(esc(_BRIEF_SLOT_LABELS.get(slot, slot)))
        if parts:
            lines.append("📊 " + " · ".join(parts))
    elif ctx.channel_key == "travel_ch":
        parts = []
        if c.get("route"):
            parts.append(f"<b>{esc(str(c['route']).replace('-', '→'))}</b>")
        if isinstance(c.get("price_krw"), int) and c["price_krw"] > 0:
            parts.append(esc(f"{c['price_krw']:,}원~"))
        if c.get("airline"):
            parts.append(esc(c["airline"]))
        if parts:
            lines.append("✈️ " + " · ".join(parts))
    elif ctx.channel_key == "chungyak_ch":
        parts = []
        if c.get("notice_key"):
            parts.append(f"공고번호 <code>{esc(c['notice_key'])}</code>")
        kind = str(c.get("kind") or "")
        if kind:
            parts.append(esc(_CHUNGYAK_KIND_LABELS.get(kind, kind)))
        if parts:
            lines.append("🏠 " + " · ".join(parts))
        if c.get("receipt_start") or c.get("receipt_end"):
            lines.append(
                f"🗓 접수 {esc(c.get('receipt_start') or '미정')} ~ {esc(c.get('receipt_end') or '미정')}"
            )
    if len(lines) == 1:
        lines.append("<i>아래 메뉴에서 이어서 확인해 보세요.</i>")
    return "\n".join(lines)


__all__ = [
    "GROUP_A_PREFIXES",
    "GroupAContext",
    "StartCommand",
    "parse_group_a_payload",
    "parse_start_command",
    "render_group_a_context_banner",
    "resolve_group_a_context",
    "resolve_start_context_for_bot",
]
