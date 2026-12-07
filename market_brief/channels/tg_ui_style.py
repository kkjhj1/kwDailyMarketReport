"""Shared Telegram UI style constants & safe formatters ([TG-02], [TG-03]).

Stdlib-only, no project imports (safe to import from any bot package without
circular-import risk). ``auto_factory`` deliberately keeps its own copy of
these constants inside ``auto_factory/dev_bot.py`` to stay independent of
``market_brief``.
"""
from __future__ import annotations

import html

__all__ = [
    "TG_DIVIDER",
    "TG_BULLET",
    "NAV_HOME",
    "NAV_BACK",
    "NAV_PORTAL",
    "BADGE_ACTIVE",
    "BADGE_WARN",
    "BADGE_PAUSED",
    "BADGE_OFF",
    "BADGE_MUTED",
    "BADGE_DONE",
    "NAV_LIST",
    "NAV_CANCEL",
    "NAV_CONFIRM",
    "NAV_REFRESH",
    "NAV_NEXT",
    "NAV_SETTINGS",
    "NAV_DELETE",
    "NAV_UNSUB",
    "CALLBACK_DATA_MAX_BYTES",
    "tg_quote",
    "tg_quote_html",
    "tg_num",
    "tg_hint",
    "validate_callback_data",
    "tg_btn",
    "tg_url_btn",
    "tg_footer",
    "tg_pager",
    "tg_confirm_row",
    "tg_fit_rows",
]

# Telegram Bot API hard limit for ``callback_data`` (UTF-8 bytes).
CALLBACK_DATA_MAX_BYTES = 64

# 14-char divider: fits a 360px mobile bubble without wrapping.
TG_DIVIDER = "──────────────"
TG_BULLET = "•"

# Standard navigation button labels.
NAV_HOME = "🏠 홈"
NAV_BACK = "◀ 이전"
NAV_PORTAL = "🧭 통합 메뉴봇"
# Canonical action labels (each <= 16u so any two fit one 360px row).
NAV_LIST = "📋 목록"
NAV_CANCEL = "✖ 취소"
NAV_CONFIRM = "✅ 확인"
NAV_REFRESH = "🔄 새로고침"
NAV_NEXT = "▶ 다음"
NAV_SETTINGS = "⚙️ 설정"
NAV_DELETE = "🗑 삭제"
NAV_UNSUB = "❌ 구독 해지"

# Standard status badges.
BADGE_ACTIVE = "🟢"
BADGE_WARN = "🟡"
BADGE_PAUSED = "⏸️"
BADGE_OFF = "🔴"
BADGE_MUTED = "🔕"
BADGE_DONE = "✅"


def tg_quote(text: object) -> str:
    """Wrap *plain text* in a plain ``<blockquote>`` (escaped by default)."""
    return f"<blockquote>{html.escape(str(text), quote=False)}</blockquote>"


def tg_quote_html(inner_html: str) -> str:
    """Wrap an already-trusted, already-escaped HTML fragment in ``<blockquote>``.

    Callers are responsible for having escaped every dynamic value inside
    ``inner_html`` ([TG-02]). Use :func:`tg_quote` for plain text.
    """
    return f"<blockquote>{inner_html}</blockquote>"


def tg_num(val: object) -> str:
    """Render a number/value as ``<code>`` (escaped)."""
    return f"<code>{html.escape(str(val), quote=False)}</code>"


def tg_hint(text: object) -> str:
    """Render a muted hint line as ``<i>`` (escaped)."""
    return f"<i>{html.escape(str(text), quote=False)}</i>"


# ── inline keyboard builders ([TG-04] / [TG-07]) ──────────────────────────
def validate_callback_data(callback_data: str) -> str:
    """Return ``callback_data`` unchanged if it is 1..64 UTF-8 bytes; never truncates.

    Raises ``TypeError`` for non-str input and ``ValueError`` for empty or oversize data.
    """
    if not isinstance(callback_data, str):
        raise TypeError(f"callback_data must be str, got {type(callback_data).__name__}")
    size = len(callback_data.encode("utf-8"))
    if size == 0:
        raise ValueError("callback_data must not be empty")
    if size > CALLBACK_DATA_MAX_BYTES:
        raise ValueError(
            f"callback_data is {size} bytes (> {CALLBACK_DATA_MAX_BYTES}): {callback_data!r}"
        )
    return callback_data


def tg_btn(text: str, callback_data: str) -> dict[str, str]:
    """Inline callback button with fail-fast ``callback_data`` validation."""
    return {"text": text, "callback_data": validate_callback_data(callback_data)}


def tg_url_btn(text: str, url: str) -> dict[str, str]:
    """Inline URL button (no ``callback_data``)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty string")
    return {"text": text, "url": url}


def tg_footer(
    *,
    back_callback: str | None = None,
    home_callback: str | None = None,
    portal_url: str | None = None,
    back_label: str = NAV_BACK,
    home_label: str = NAV_HOME,
) -> list[list[dict[str, str]]]:
    """Standard footer rows: ``[back | home]`` (one row, 1–2 cols) then ``[portal]`` URL row."""
    rows: list[list[dict[str, str]]] = []
    nav: list[dict[str, str]] = []
    if back_callback:
        nav.append(tg_btn(back_label, back_callback))
    if home_callback:
        nav.append(tg_btn(home_label, home_callback))
    if nav:
        rows.append(nav)
    if portal_url:
        rows.append([tg_url_btn(NAV_PORTAL, portal_url)])
    return rows


def tg_pager(callback_prefix: str, page: int, total_pages: int) -> list[dict[str, str]]:
    """0-based pager row: ``[◀ 이전] [n/N] [▶ 다음]`` (edge buttons omitted on first/last page)."""
    total = max(1, int(total_pages))
    page = min(max(0, int(page)), total - 1)
    row: list[dict[str, str]] = []
    if page > 0:
        row.append(tg_btn(NAV_BACK, f"{callback_prefix}:{page - 1}"))
    row.append(tg_btn(f"{page + 1}/{total}", f"{callback_prefix}:{page}"))
    if page < total - 1:
        row.append(tg_btn(NAV_NEXT, f"{callback_prefix}:{page + 1}"))
    return row


def tg_confirm_row(
    confirm_callback: str,
    cancel_callback: str,
    *,
    confirm_label: str = NAV_CONFIRM,
    cancel_label: str = NAV_CANCEL,
) -> list[dict[str, str]]:
    """2-column ``[confirm | cancel]`` row for destructive 2-step actions."""
    return [tg_btn(confirm_label, confirm_callback), tg_btn(cancel_label, cancel_callback)]


def tg_fit_rows(buttons: list[dict[str, str]], cols: int = 2) -> list[list[dict[str, str]]]:
    """Pack a flat button list into rows of ``cols`` (1..5). Copies dicts; never edits text/callback."""
    if isinstance(cols, bool) or not isinstance(cols, int) or not 1 <= cols <= 5:
        raise ValueError(f"cols must be an int in 1..5, got {cols!r}")
    packed: list[dict[str, str]] = []
    for btn in buttons:
        copy = dict(btn)
        if "callback_data" in copy:
            validate_callback_data(copy["callback_data"])
        packed.append(copy)
    return [packed[i:i + cols] for i in range(0, len(packed), cols)]
