"""Telegram helpers for the 1:N Channel Hub (HTML escaping, length guard, 1-button CTA, sendMessage).

Network is touched ONLY by `send_channel_message` when called with a non-empty token and no `transport`
override. Tests / DEMO / DRY_RUN / ADMIN_PREVIEW must inject a fake transport or never call it.

Outcome classification (see `.agents/rules/telegram-safety.md`):
- HTTP 200 + ok            -> SENT (message_id)
- HTTP 429                 -> FAILED + retry_after (definite non-delivery; safe to retry after back-off)
- HTTP 4xx (other)         -> FAILED (definite rejection)
- HTTP 5xx / timeout / network error / unparsable body -> UNKNOWN (ambiguous; terminal, never auto-resent)
"""
from __future__ import annotations

from dataclasses import dataclass
import html
import json
import re
import socket
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from channel_hub.models import MAX_HTML_CHARS, MAX_VISIBLE_CHARS

TELEGRAM_API_BASE = "https://api.telegram.org"

# transport(url, payload_dict, timeout) -> (http_status, parsed_json_body)
Transport = Callable[[str, dict[str, Any], float], "tuple[int, dict[str, Any]]"]

_TAG_RE = re.compile(r"<[^>]+>")
_START_PARAM_RE = re.compile(r"[^A-Za-z0-9_-]")


def escape_html(text: Any) -> str:
    """Telegram HTML parse_mode escaping (&, <, >, and quotes)."""
    return html.escape("" if text is None else str(text), quote=True)


def visible_text(text_html: str) -> str:
    """Approximate user-visible text of a Telegram HTML message (tags stripped, entities decoded)."""
    return html.unescape(_TAG_RE.sub("", str(text_html or "")))


def visible_length(text_html: str) -> int:
    return len(visible_text(text_html))


def validate_channel_html(text_html: str, max_visible: int = MAX_VISIBLE_CHARS) -> tuple[bool, str]:
    """Return (ok, reason). Guards visible length and the raw Telegram 4096-char limit."""
    raw = str(text_html or "")
    if not raw.strip():
        return False, "EMPTY_TEXT"
    if len(raw) > MAX_HTML_CHARS:
        return False, "HTML_TOO_LONG"
    if visible_length(raw) > int(max_visible):
        return False, "VISIBLE_TOO_LONG"
    return True, "OK"


def truncate_plain(text: Any, limit: int = MAX_VISIBLE_CHARS, suffix: str = "…") -> str:
    """Truncate PLAIN (unescaped) text to `limit` chars. Escape AFTER truncation so entities are never split."""
    s = "" if text is None else str(text)
    limit = max(1, int(limit))
    if len(s) <= limit:
        return s
    return s[: max(0, limit - len(suffix))] + suffix


def safe_start_param(slug: str, prefix: str = "ch_") -> str:
    """Telegram /start payload: [A-Za-z0-9_-], max 64 chars."""
    cleaned = _START_PARAM_RE.sub("_", str(slug or ""))
    return (prefix + cleaned)[:64]


def build_cta_url(bot_username: str, slug: str, prefix: str = "ch_") -> str | None:
    username = str(bot_username or "").strip().lstrip("@")
    if not username or not re.fullmatch(r"[A-Za-z0-9_]{3,64}", username):
        return None
    clean_prefix = _START_PARAM_RE.sub("_", str(prefix if prefix is not None else "ch_"))
    return f"https://t.me/{username}?start={urllib.parse.quote(safe_start_param(slug, prefix=clean_prefix))}"


def build_url_button_markup(text: str, url: str) -> dict[str, Any]:
    """Exactly one inline URL button."""
    label = str(text or "").strip()
    link = str(url or "").strip()
    if not label:
        raise ValueError("button text is required")
    if not (link.startswith("https://") or link.startswith("tg://")):
        raise ValueError("button url must be https:// or tg://")
    return {"inline_keyboard": [[{"text": label[:64], "url": link}]]}


@dataclass(frozen=True)
class ChannelSendResult:
    status: str  # SENT / FAILED / UNKNOWN
    message_id: int | None = None
    retry_after: int | None = None
    error_code: str | None = None
    error_detail: str | None = None
    http_status: int | None = None


def _default_transport(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https Telegram endpoint
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        body = exc.read().decode("utf-8", errors="replace") if exc.fp is not None else ""
    try:
        parsed = json.loads(body) if body else {}
    except ValueError:
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}


def send_channel_message(
    token: str,
    chat_id: str | int,
    text_html: str,
    reply_markup: dict[str, Any] | None = None,
    transport: Transport | None = None,
    timeout: float = 15,
) -> ChannelSendResult:
    token = str(token or "").strip()
    chat = str(chat_id or "").strip()
    if not token or not chat:
        return ChannelSendResult(status="FAILED", error_code="MISSING_CHANNEL_CREDENTIALS",
                                 error_detail="token or chat_id is empty; nothing was sent")
    ok, reason = validate_channel_html(text_html)
    if not ok:
        return ChannelSendResult(status="FAILED", error_code=reason, error_detail="message failed length guard")
    payload: dict[str, Any] = {
        "chat_id": chat,
        "text": str(text_html),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    send = transport or _default_transport
    try:
        status, body = send(url, payload, float(timeout))
    except (TimeoutError, socket.timeout) as exc:
        return ChannelSendResult(status="UNKNOWN", error_code="TIMEOUT", error_detail=type(exc).__name__)
    except (urllib.error.URLError, OSError, ConnectionError) as exc:
        return ChannelSendResult(status="UNKNOWN", error_code="NETWORK_ERROR", error_detail=type(exc).__name__)
    except Exception as exc:  # any other transport failure is ambiguous, never retried
        return ChannelSendResult(status="UNKNOWN", error_code="TRANSPORT_ERROR", error_detail=type(exc).__name__)

    body = body if isinstance(body, dict) else {}
    description = str(body.get("description") or "")[:300] or None
    if status == 200 and body.get("ok") is True:
        result = body.get("result") or {}
        mid = result.get("message_id") if isinstance(result, dict) else None
        try:
            mid = int(mid) if mid is not None else None
        except (TypeError, ValueError):
            mid = None
        return ChannelSendResult(status="SENT", message_id=mid, http_status=status)
    if status == 429:
        params = body.get("parameters") or {}
        retry_after = None
        if isinstance(params, dict) and params.get("retry_after") is not None:
            try:
                retry_after = max(1, int(params["retry_after"]))
            except (TypeError, ValueError):
                retry_after = None
        return ChannelSendResult(status="FAILED", retry_after=retry_after if retry_after is not None else 30,
                                 error_code="RATE_LIMITED", error_detail=description, http_status=status)
    if 400 <= status < 500:
        return ChannelSendResult(status="FAILED", error_code=f"HTTP_{status}", error_detail=description,
                                 http_status=status)
    return ChannelSendResult(status="UNKNOWN", error_code=f"HTTP_{status}", error_detail=description,
                             http_status=status)
