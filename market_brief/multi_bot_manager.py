"""Unified Multi-Bot Interaction Router & Dynamic Asyncio Lifecycle Manager (v2.0).

Supports:
1. Menu Hub Bot (`bot_type='MENU'`):
   - Displays all active Info Bots with titles, descriptions, categories, and subscription badges.
   - Provides deep links (`https://t.me/<bot_username>?start=menu`) and inline self-service controls.
   - Displays user's current Tier (WHITE=1, GREEN=3, RED=5, BLACK=Unlimited) and quota usage.
2. Info Content Bots (`bot_type='INFO'`, e.g., 시황, 트렌드, 노래, 여행):
   - Automatically verifies user tier quota when a user initiates a chat (`/start`, etc.).
   - Subscribes immediately if within quota; blocks politely if over quota and offers
     atomic one-click swap buttons (`[🔄 기존봇 탈퇴 후 즉시 교체]`).
   - Supports `/stop`, `/탈퇴`, `/해지` and inline unsubscribe buttons to free up quota slots.
3. DynamicBotManager:
   - Manages background polling tasks for N bots inside a single FastAPI process without server restarts (Hot-Reload).
   - Fault-isolated per bot: an invalid token or network glitch on one bot never affects others.
"""
from __future__ import annotations

from market_brief.channels.tg_ui_style import (
    NAV_CANCEL,
    NAV_HOME,
    NAV_LIST,
    NAV_PORTAL,
    NAV_UNSUB,
    TG_DIVIDER,
    tg_btn,
    tg_confirm_row,
    tg_fit_rows,
    tg_footer,
    tg_url_btn,
)
import asyncio
from datetime import datetime
import functools
import html
import io
import json
import logging
import os
from pathlib import Path
import random
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from typing import Any, Callable

from market_brief.channels import http_keepalive
from market_brief.channels.http_keepalive import answer_callback_once, callback_ack_scope
from market_brief.link_gate import GATE_REGISTRY, LinkGateRouter, build_gate_button
from market_brief.storage.models import BotRecord, BotType
from market_brief.bot_visibility import BOT_WIP_CODE, BOT_WIP_MESSAGE, is_wip_bot_id
from market_brief.subscription_engine import SubscriptionEngine, normalize_bot_id
from admission_brief.channels.telegram import admission_bot_commands as _admission_bot_commands

logger = logging.getLogger(__name__)


def run_kids_timer_tick_once(
    bot_token: str,
    *,
    db_path: str | Path | None = None,
    opener=None,
    now: datetime | None = None,
    startup_cutoff: str | None = None,
) -> dict[str, Any]:
    """Run one complete Kids timer tick on the calling worker thread.

    The caller owns the thread boundary.  Keeping DB construction, dispatch,
    Telegram I/O, and close in this function ensures sqlite's default
    ``check_same_thread=True`` connection never crosses that boundary.
    ``db_path=None`` is an explicit no-op so an automatic loop cannot create a
    default database by accident.
    """
    if db_path is None:
        return {"skipped": True, "reason": "missing_db_path"}

    from kids_compass.channels.telegram import KidsTelegramChannel
    from kids_compass.interactive_bot import dispatch_due_dose_timers
    from kids_compass.storage.db import KidsCompassDatabase, resolve_kids_db_path

    kc_db = KidsCompassDatabase(resolve_kids_db_path(db_path))
    try:
        return dispatch_due_dose_timers(
            kc_db,
            KidsTelegramChannel(bot_token, opener=opener),
            now=now,
            startup_cutoff=startup_cutoff,
        )
    finally:
        kc_db.close()

TIER_ICONS = {
    "WHITE": "⚪",
    "GREEN": "🟢",
    "RED": "🔴",
    "BLACK": "⚫",
}


def format_slot_usage(used: int, max_slots: int | None, is_unlimited: bool = False) -> str:
    if is_unlimited or max_slots is None:
        return f"{used}개 사용 중 (무제한 · 모든 서비스 이용 가능)"
    return f"{used} / {max_slots}개 사용 중"


_ORIG_URLOPEN = http_keepalive._ORIGINAL_URLOPEN  # identity check: a patched urlopen keeps the legacy urllib path


def _import_requests():
    try:
        import requests  # noqa: WPS433 (optional dependency; urllib fallback below)
        from requests.adapters import HTTPAdapter
    except ImportError:
        return None, None
    return requests, HTTPAdapter


class TelegramApiError(RuntimeError):
    """Telegram `ok=false` response. Stays a `RuntimeError` (message text unchanged) so existing
    `webhook is active` / `conflict` / `409` string handling is untouched; additionally carries
    Telegram's `parameters.retry_after` (seconds) when present."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _coerce_retry_after(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if num != num or num < 0 or num == float("inf"):  # NaN / negative / inf
        return None
    return num


def _retry_after_from_payload(data: Any) -> float | None:
    if not isinstance(data, dict):
        return None
    params = data.get("parameters")
    if not isinstance(params, dict):
        return None
    return _coerce_retry_after(params.get("retry_after"))


def _read_http_error_body(exc: urllib.error.HTTPError) -> bytes:
    """Reads the HTTPError body, rewinding seekable streams so later readers still see it."""
    fp = getattr(exc, "fp", None)
    if fp is None:
        return b""
    try:
        pos = fp.tell() if hasattr(fp, "tell") else None
        body = fp.read() or b""
        if pos is not None and hasattr(fp, "seek"):
            fp.seek(pos)
        return body if isinstance(body, bytes) else str(body).encode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - best effort; never mask the original error
        return b""


def _extract_retry_after(exc: BaseException) -> float | None:
    """Retry-After seconds from a Telegram failure (pure; never raises).

    Sources, max wins: `TelegramApiError.retry_after` (HTTP 200 `ok=false`), the numeric HTTP
    `Retry-After` header, and the JSON body `{"parameters": {"retry_after": N}}` of an `HTTPError`."""
    candidates: list[float] = []
    attr = _coerce_retry_after(getattr(exc, "retry_after", None))
    if attr is not None:
        candidates.append(attr)
    if isinstance(exc, urllib.error.HTTPError):
        headers = getattr(exc, "headers", None)
        if headers is not None:
            raw = None
            try:
                raw = headers.get("Retry-After")
                if raw is None:
                    raw = headers.get("retry-after")
            except Exception:  # noqa: BLE001
                raw = None
            hdr = _coerce_retry_after(raw)
            if hdr is not None:
                candidates.append(hdr)
        body = _read_http_error_body(exc)
        if body:
            try:
                parsed = json.loads(body.decode("utf-8", "replace"))
            except (ValueError, TypeError):
                parsed = None
            js = _retry_after_from_payload(parsed)
            if js is not None:
                candidates.append(js)
    return max(candidates) if candidates else None


POLL_ERROR_BACKOFF_CAP_SECONDS = 30.0


def compute_poll_error_delay(
    streak: int,
    retry_after: float | None = None,
    jitter_fn: Callable[[float, float], float] = random.uniform,
) -> float:
    """Exponential poll back-off: 2, 4, 8, 16, 30 (cap) seconds by consecutive error streak, never
    earlier than Telegram's Retry-After, plus a 0.2~1.5s jitter to de-synchronise bots."""
    exp = min(max(1, int(streak)) - 1, 4)
    base = min(POLL_ERROR_BACKOFF_CAP_SECONDS, 2.0 * (2 ** exp))
    return max(base, float(retry_after or 0.0)) + float(jitter_fn(0.2, 1.5))


class TelegramBotTransport:
    """Lightweight Telegram Bot API helper supporting inline keyboards and callback queries.

    Production default path (no injected `opener`, `urllib.request.urlopen` unpatched, `requests` importable):
    each thread reuses its own keep-alive `requests.Session` (TLS to api.telegram.org survives across poll
    iterations). HTTP >= 400 is re-raised as `urllib.error.HTTPError`, so 409/502 handling and callers'
    contracts are identical to the urllib path. Injected openers / patched urlopen keep the urllib path.
    """

    def __init__(self, token: str, opener=None):
        self.token = token.strip()
        self._has_custom_opener = opener is not None
        self._opener = opener or urllib.request.urlopen
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._sessions: list[Any] = []
        self._closed = False

    def _use_session_path(self) -> bool:
        return (not self._has_custom_opener) and (urllib.request.urlopen is _ORIG_URLOPEN) and not self._closed

    def _new_session(self) -> Any:
        """Session factory (patch point for tests); None when `requests` is unavailable.
        Shared config SSOT: `http_keepalive.new_session` (process-wide shared adapter 8/24, max_retries=0):
        every bot's poll / lane / ack thread reuses the same warm TLS sockets to api.telegram.org."""
        if _import_requests()[0] is None:
            return None
        return http_keepalive.new_session("MultiBotPlatform/2.0")

    def _get_session(self) -> Any:
        """Thread-local keep-alive session (None when `requests` is unavailable or the transport is closed)."""
        if self._closed:
            return None
        sess = getattr(self._local, "session", None)
        if sess is not None:
            return sess
        with self._sessions_lock:
            if self._closed:
                return None
            sess = self._new_session()
            if sess is None:
                return None
            self._sessions.append(sess)
        self._local.session = sess
        return sess

    def close(self) -> None:
        """Closes every keep-alive session created by this transport (idempotent)."""
        with self._sessions_lock:
            self._closed = True
            sessions, self._sessions = self._sessions, []
        for sess in sessions:
            try:
                sess.close()
            except Exception as exc:
                logger.debug("Telegram transport session close skipped: %s", exc)
        self._local = threading.local()

    def _session_call(self, sess: Any, url: str, payload: dict[str, Any] | None, timeout: int) -> dict[str, Any]:
        requests_mod, _ = _import_requests()

        def _send() -> Any:
            if payload is None:
                return sess.get(url, timeout=timeout)
            return sess.post(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                timeout=timeout,
            )

        try:
            # A keep-alive socket dropped by Telegram's edge after idling is retried exactly once
            # (timeouts are never retried -> no duplicate delivery on an ambiguous send).
            resp = http_keepalive.call_with_stale_retry(_send, label=url.rsplit("/", 1)[-1])
        except Exception as exc:
            # Keep the urllib error taxonomy: a timeout stays an ambiguous delivery (`TimeoutError` ->
            # dispatcher UNKNOWN, never a duplicate resend); connection failures surface as `URLError`.
            if requests_mod is not None and isinstance(exc, requests_mod.exceptions.Timeout):
                raise TimeoutError(f"timed out: {exc}") from exc
            if requests_mod is not None and isinstance(exc, requests_mod.exceptions.ConnectionError):
                raise urllib.error.URLError(exc) from exc
            raise
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                resp.status_code,
                getattr(resp, "reason", "") or "",
                getattr(resp, "headers", None) or {},
                io.BytesIO(resp.content or b""),
            )
        return json.loads((resp.content or b"").decode("utf-8"))

    def api_call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 10) -> dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        sess = self._get_session() if self._use_session_path() else None
        if sess is not None:
            data = self._session_call(sess, url, payload, timeout)
            if not data.get("ok"):
                raise TelegramApiError(
                    f"Telegram API error ({method}): {data.get('description', 'unknown')}",
                    retry_after=_retry_after_from_payload(data),
                )
            return data
        if payload is None:
            req = urllib.request.Request(url, method="GET", headers={"User-Agent": "MultiBotPlatform/2.0"})
        else:
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "MultiBotPlatform/2.0"},
                method="POST",
            )
        # Resolve urlopen at call time: a long-lived (reused) transport still honours a later monkeypatch.
        if self._has_custom_opener:
            opener = self._opener
        elif self._use_session_path():
            # production without `requests`: stdlib keep-alive pool instead of a one-shot TLS handshake
            opener = http_keepalive.stdlib_open
        else:
            opener = urllib.request.urlopen
        with opener(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not data.get("ok"):
            raise TelegramApiError(
                f"Telegram API error ({method}): {data.get('description', 'unknown')}",
                retry_after=_retry_after_from_payload(data),
            )
        return data

    def get_me(self) -> dict[str, Any]:
        return self.api_call("getMe", timeout=6).get("result", {})

    def delete_webhook(self, drop_pending_updates: bool = False) -> bool:
        """Deletes any active webhook so long-polling getUpdates can function without 409 conflict."""
        res = self.api_call("deleteWebhook", {"drop_pending_updates": drop_pending_updates}, timeout=8)
        return bool(res.get("ok"))

    def get_updates(self, offset: int = 0, timeout: int = 25) -> list[dict[str, Any]]:
        try:
            res = self.api_call(
                "getUpdates",
                {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
                timeout=timeout + 6,
            )
            return res.get("result", [])
        except RuntimeError as err:
            err_msg = str(err).lower()
            if "webhook is active" in err_msg:
                logger.info(f"Active webhook detected on bot. Auto-deleting webhook to enable polling...")
                self.delete_webhook(drop_pending_updates=False)
                res = self.api_call(
                    "getUpdates",
                    {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
                    timeout=timeout + 6,
                )
                return res.get("result", [])
            elif "conflict" in err_msg or "409" in err_msg:
                # 409 Conflict: another poller instance is active on this bot token.
                # Do NOT auto-delete webhook; log warning and back off gracefully to avoid race condition.
                logger.warning("Telegram getUpdates conflict (409): another poller is active on this bot token. Backing off.")
                return []
            raise

    def send_html(
        self,
        chat_id: str,
        html_text: str,
        inline_keyboard: list[list[dict[str, Any]]] | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": str(chat_id).strip(),
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        elif inline_keyboard:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}
        return self.api_call("sendMessage", payload, timeout=10)

    def edit_message_text(
        self,
        chat_id: str,
        message_id: int,
        html_text: str,
        inline_keyboard: list[list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Edits existing message text in-place ([TG-04]). Falls back to send_html if editing fails."""
        payload: dict[str, Any] = {
            "chat_id": str(chat_id).strip(),
            "message_id": int(message_id),
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if inline_keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": inline_keyboard}
        try:
            return self.api_call("editMessageText", payload, timeout=10)
        except Exception as exc:
            err_str = str(exc).lower()
            if "message is not modified" in err_str:
                return {"ok": True, "result": {"message_id": message_id}}
            logger.debug(f"editMessageText failed ({exc}), falling back to send_html")
            return self.send_html(chat_id, html_text, inline_keyboard=inline_keyboard)

    def answer_callback(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> None:
        """Single-ack guarded: inside a `callback_ack_scope` only the first acknowledgement is sent."""

        def _send() -> None:
            try:
                self.api_call(
                    "answerCallbackQuery",
                    {"callback_query_id": callback_query_id, "text": text[:190], "show_alert": show_alert},
                    timeout=5,
                )
            except Exception as exc:
                logger.debug(f"answerCallbackQuery ignored error: {exc}")

        answer_callback_once(callback_query_id, _send, suppressed_result=None)

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        try:
            res = self.api_call("setMyCommands", {"commands": commands}, timeout=8)
            return bool(res.get("ok"))
        except Exception as exc:
            logger.warning(f"Failed to setMyCommands: {exc}")
            return False

    def set_chat_menu_button(self, menu_button: dict[str, Any] | None = None) -> bool:
        try:
            payload = {"menu_button": menu_button or {"type": "commands"}}
            res = self.api_call("setChatMenuButton", payload, timeout=8)
            return bool(res.get("ok"))
        except Exception as exc:
            logger.warning(f"Failed to setChatMenuButton: {exc}")
            return False


COMMON_BRIEFING_BOTS: set[str] = {"brief_bot"}

# [BOT-STD-02] Phase A command contract: <= 7 per bot, `start`/`menu`/`settings`/`help` mandatory on every bot.
# Commands dropped from the blue [/] menu (`/tiers`, `/alert`, `/curation`, `/yolo`, `/glossary`, `/regular`,
# `/child`, `/preg`, `/food`, `/dday`, `/cancel`, ...) remain hidden working aliases in each runtime handler.
OFFICIAL_BOT_COMMANDS: dict[str, list[dict[str, str]]] = {
    # SSOT literal mirror: portal_bot_runner.PORTAL_BOT_COMMANDS
    "menu_bot": [
        {"command": "start", "description": "🏠 메인 포털 홈"},
        {"command": "menu", "description": "🧭 통합 메뉴 열기"},
        {"command": "subs", "description": "📋 내 구독 센터"},
        {"command": "category", "description": "📂 카테고리 둘러보기"},
        {"command": "support", "description": "💬 고객센터 / 문의"},
        {"command": "settings", "description": "⚙️ 내 설정·등급"},
        {"command": "help", "description": "❓ 이용 도움말"},
    ],
    "brief_bot": [
        {"command": "start", "description": "🏠 시황 브리핑 시작"},
        {"command": "menu", "description": "🧭 메인 메뉴"},
        {"command": "briefing", "description": "📈 모닝/마감 시황 요약"},
        {"command": "market", "description": "📊 글로벌 증시 현황"},
        {"command": "watch", "description": "🔔 내 변동성 타겟 설정"},
        {"command": "settings", "description": "⚙️ 알림 설정"},
        {"command": "help", "description": "❓ 이용 안내"},
    ],
    "travel_bot": [
        {"command": "start", "description": "🏠 여행 구독 시작·온보딩"},
        {"command": "menu", "description": "🧭 메인 메뉴"},
        {"command": "search", "description": "🔍 국가·도시 검색"},
        {"command": "watch", "description": "🔔 내 알림 관리"},
        {"command": "settings", "description": "⚙️ 발송 설정"},
        {"command": "help", "description": "❓ 도움말"},
    ],
    # SSOT: admission_brief.channels.telegram.ADMISSION_BOT_COMMANDS
    "admission_bot": _admission_bot_commands(),
    # SSOT literal mirror: silver_care.channels.telegram.SILVER_COMMANDS
    "silver_bot": [
        {"command": "start", "description": "🏠 실버케어 시작"},
        {"command": "menu", "description": "🧭 메인 메뉴"},
        {"command": "parents", "description": "📋 부모님 등록·혜택 찾기"},
        {"command": "bookmarks", "description": "⭐️ 찜한 혜택 모아보기"},
        {"command": "settings", "description": "⚙️ 내 설정"},
        {"command": "help", "description": "❓ 이용 가이드"},
    ],
    # SSOT literal mirror: kids_compass.channels.telegram.KIDS_COMMANDS
    "kids_bot": [
        {"command": "start", "description": "🏠 자녀 안심 시작"},
        {"command": "menu", "description": "🧭 메인 메뉴"},
        {"command": "fever", "description": "🌡️ 열나요 응급 가이드"},
        {"command": "hospital", "description": "🏥 달빛어린이병원 찾기"},
        {"command": "weekend", "description": "🎪 주말 체험/나들이"},
        {"command": "settings", "description": "⚙️ 아이 프로필·알림 설정"},
        {"command": "help", "description": "❓ 이용 가이드"},
    ],
    # SSOT literal mirror: yolo_brief.channels.telegram_card.YOLO_COMMANDS
    "yolo_bot": [
        {"command": "start", "description": "🏠 여가 시작"},
        {"command": "menu", "description": "🧭 메인 메뉴"},
        {"command": "weekend", "description": "🏄 이번 주말 핫플레이스"},
        {"command": "plan", "description": "🗓️ 1인 플랜 짜기"},
        {"command": "ott", "description": "🍿 집콕·OTT 추천"},
        {"command": "settings", "description": "⚙️ 성향·알림 설정"},
        {"command": "help", "description": "❓ 이용 가이드"},
    ],
    "chungyak_bot": [
        {"command": "start", "description": "🏠 청약 알림 시작"},
        {"command": "menu", "description": "🧭 메인 메뉴"},
        {"command": "custom", "description": "🎯 내 맞춤 청약 조건"},
        {"command": "today", "description": "📋 오늘 진행중 공고"},
        {"command": "cal", "description": "📅 청약 캘린더"},
        {"command": "settings", "description": "⚙️ 알림 설정"},
        {"command": "help", "description": "❓ 이용 가이드"},
    ],
}

_ZERO_WIDTH_CODEPOINTS = frozenset({0xFE0F, 0xFE0E, 0x200D, 0x200B})
PREVIEW_BUTTON_TEXT = "📋 직전 발송 정보 보기"
FULL_WIDTH_BUTTON_UNITS = 34  # 360px mobile, 1-column row


def _button_units(text: str) -> int:
    """Approximate rendered width of a Telegram button label (Hangul/emoji = 2, ASCII = 1)."""
    import unicodedata

    units = 0
    for ch in text:
        code = ord(ch)
        if code in _ZERO_WIDTH_CODEPOINTS or unicodedata.combining(ch):
            continue
        units += 2 if code > 0x2600 or unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return units


def _preview_button_text(short_label: str) -> str:
    """`📋 [대상] 직전 발송 정보 보기` when it fits one 360px row, else the generic label."""
    text = f"📋 [{short_label}] 직전 발송 정보 보기"
    return text if _button_units(text) <= FULL_WIDTH_BUTTON_UNITS else PREVIEW_BUTTON_TEXT


HALF_WIDTH_BUTTON_UNITS = 16


def _fit_button_units(text: str, limit: int = HALF_WIDTH_BUTTON_UNITS) -> str:
    """Shortens a label to `limit` display units with a trailing `…` (callback data is never touched)."""
    if _button_units(text) <= limit:
        return text
    out = text
    while out and _button_units(out + "…") > limit:
        out = out[:-1]
    return out.rstrip() + "…"


def _menu_compact_label(icon: str, name: str, is_sub: bool) -> str:
    """2-column menu chip: `📈 시황` / `✅ 📈 시황` (<= 16u)."""
    return _fit_button_units(f"{'✅ ' if is_sub else ''}{icon} {name}")


def _swap_button_text(active: dict[str, Any], target: dict[str, Any]) -> str:
    """`🔄 📈 시황 → 🎓 입시` (<= 34u); drops the icons first if the names are long."""
    text = f"🔄 {active['icon_emoji']} {active['bot_name']} → {target['icon_emoji']} {target['name']}"
    if _button_units(text) <= FULL_WIDTH_BUTTON_UNITS:
        return text
    return f"🔄 {active['bot_name']} → {target['name']}"


TARGET_SELECTION_CONFIG: dict[str, dict[str, Any]] = {
    "admission_bot": {
        "prompt": "🎯 <b>[자녀 학년 선택]</b> 아래에서 대상을 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
        "options": [
            [
                {"code": "MIDDLE", "label": "🌱 초·중등 (특목/자사고)", "button_label": "🌱 초·중등", "short": "초·중등"},
                {"code": "HIGH_1_2", "label": "🌿 고1·고2 (내신/학종)", "button_label": "🌿 고1·고2", "short": "고1·고2"},
            ],
            [
                {"code": "HIGH_3_N", "label": "🔥 고3·N수 (대입 실전)", "button_label": "🔥 고3·N수", "short": "고3·N수"},
                {"code": "ALL", "label": "🎓 전체 학년 공통", "button_label": "🎓 전체 학년", "short": "전체 학년"},
            ],
        ],
    },
    "edu_bot": {
        "prompt": "🎯 <b>[자녀 학년 선택]</b> 아래에서 대상을 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
        "options": [
            [
                {"code": "MIDDLE", "label": "🌱 초·중등 (특목/자사고)", "button_label": "🌱 초·중등", "short": "초·중등"},
                {"code": "HIGH_1_2", "label": "🌿 고1·고2 (내신/학종)", "button_label": "🌿 고1·고2", "short": "고1·고2"},
            ],
            [
                {"code": "HIGH_3_N", "label": "🔥 고3·N수 (대입 실전)", "button_label": "🔥 고3·N수", "short": "고3·N수"},
                {"code": "ALL", "label": "🎓 전체 학년 공통", "button_label": "🎓 전체 학년", "short": "전체 학년"},
            ],
        ],
    },
    "travel_bot": {
        "prompt": "🎯 <b>[관심 여행지 선택]</b> 아래에서 여행지를 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
        "options": [
            # 360px: flag labels (11~13u) only fit 2 columns.
            [
                {"code": "NRT", "label": "🇯🇵 도쿄", "short": "도쿄"},
                {"code": "KIX", "label": "🇯🇵 오사카", "short": "오사카"},
            ],
            [
                {"code": "FUK", "label": "🇯🇵 후쿠오카", "short": "후쿠오카"},
                {"code": "TPE", "label": "🇹🇼 타이베이", "short": "타이베이"},
            ],
            [
                {"code": "DAD", "label": "🇻🇳 다낭", "short": "다낭"},
                {"code": "BKK", "label": "🇹🇭 방콕", "short": "방콕"},
            ],
            [
                {"code": "ALL", "label": "✈️ 전체 주말 특가 TOP 3", "short": "전체 특가 TOP 3"},
            ],
        ],
    },
    "silver_bot": {
        "prompt": "🎯 <b>[부모님 연령대 선택]</b> 아래에서 연령대를 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
        # 실버케어 3.1: 1-클릭 연령대 단일 미션. Legacy ALONE/COUPLE/FAM/ALL codes are aliased in Case 4.
        # One option per row: "✅ 🟢 만 65세 이상" (18u) overflows the 2-col 16u budget at 360px.
        "options": [
            [
                {"code": "AGE_65", "label": "🟢 만 65세 이상 (1961년 이전 출생) · 핵심 85%", "button_label": "🟢 만 65세 이상", "short": "만 65세 이상"},
            ],
            [
                {"code": "AGE_60_64", "label": "🟡 만 60~64세 (1962~1966년생)", "button_label": "🟡 만 60~64세", "short": "만 60~64세"},
            ],
        ],
    },
    "kids_bot": {
        "prompt": "🎯 <b>[자녀 연령대 선택]</b> 아래에서 아이 연령대를 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
        "options": [
            [
                {"code": "INFANT", "label": "🍼 영아 (0~3세)", "button_label": "🍼 영아 0~3세", "short": "0~3세 영아"},
                {"code": "PRESCHOOL", "label": "🎈 유아 (4~7세)", "button_label": "🎈 유아 4~7세", "short": "4~7세 유아"},
            ],
            [
                {"code": "ELEMENTARY_LOW", "label": "🎒 초등 저학년 (8~10세)", "button_label": "🎒 초1~3학년", "short": "초등 저학년"},
                {"code": "ALL", "label": "⏰ 예약 오픈 D-Day 전체", "button_label": "⏰ D-Day 전체", "short": "예약 D-Day"},
            ],
        ],
    },
    "yolo_bot": {
        "prompt": "🎯 <b>[1인 라이프 성향 선택]</b> 아래에서 성향을 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
        "options": [
            [
                {"code": "ACTIVE_CHALLENGER", "label": "🏃 액티브 챌린저", "button_label": "🏃 액티브", "short": "액티브 챌린저"},
                {"code": "URBAN_HIPSTER", "label": "🎨 어반 힙스터", "button_label": "🎨 힙스터", "short": "어반 힙스터"},
            ],
            [
                {"code": "ROAD_NOMAD", "label": "✈️ 로드 노마드", "button_label": "✈️ 노마드", "short": "로드 노마드"},
                {"code": "WELLNESS_DEEPDIVER", "label": "🛋️ 웰니스 딥다이버", "button_label": "🛋️ 웰니스", "short": "웰니스 딥다이버"},
            ],
        ],
    },
}

# Legacy yolo_bot target codes (pre-Phase D) -> canonical `SoloArchetype` values.
_YOLO_LEGACY_ARCHETYPE_ALIASES: dict[str, str] = {
    "GOURMET_NOMAD": "ROAD_NOMAD",
    "COZY_HEALER": "WELLNESS_DEEPDIVER",
}


def _normalize_yolo_archetype(raw: Any) -> "SoloArchetype | None":
    """Maps a router target code (canonical or legacy alias) to a `SoloArchetype`; None if unknown/ALL."""
    from yolo_brief.models import SoloArchetype

    code = str(raw or "").strip().upper()
    code = _YOLO_LEGACY_ARCHETYPE_ALIASES.get(code, code)
    try:
        return SoloArchetype(code)
    except ValueError:
        return None


# Menu-bot callbacks that cancel the travel subscription -> travel price watches are switched off too.
TRAVEL_MENU_UNSUB_CALLBACKS = ("menu:unsub:travel_bot", "info:unsub:travel_bot", "sub:do_unsub:travel_bot")

# Menu-bot callbacks that cancel brief_bot -> intraday market target watches are switched off too.
BRIEF_MENU_UNSUB_CALLBACKS = ("menu:unsub:brief_bot", "info:unsub:brief_bot", "sub:do_unsub:brief_bot")
# Menu-bot swap-outs of brief_bot: watches are switched off only if the swap actually cancelled brief_bot.
BRIEF_MENU_SWAP_CALLBACKS = ("menu:swap:brief_bot:", "sub:swap:brief_bot:")

WATCH_COMMANDS = {"/watch", "/alert", "/알림", "/타겟"}

# [BOT-STD-02] brief_bot core screens. Home/settings/help are reachable by un-subscribed callers too (guest
# variants with a subscribe CTA only: no data, never auto-subscribe); `/briefing`/`/market` stay subscriber-only.
BRIEF_PUBLIC_SCREEN_COMMANDS: dict[str, str] = {"/menu": "home", "/settings": "settings", "/help": "help"}
BRIEF_PUBLIC_SCREEN_CALLBACKS: dict[str, str] = {
    "info:home:brief_bot": "home",
    "info:settings:brief_bot": "settings",
    "info:help:brief_bot": "help",
}
BRIEF_BRIEFING_COMMANDS = {"/briefing"}
BRIEF_MARKET_COMMANDS = {"/market"}


def brief_public_screen(bot_id: str, text: str | None, callback_data: str | None) -> str | None:
    """`home` / `settings` / `help` when a brief_bot update targets a public core screen, else None."""
    if bot_id != "brief_bot":
        return None
    cb = (callback_data or "").strip()
    if cb:
        return BRIEF_PUBLIC_SCREEN_CALLBACKS.get(cb)
    clean = (text or "").strip().lower()
    cmd = clean.split()[0].split("@")[0] if clean else ""
    return BRIEF_PUBLIC_SCREEN_COMMANDS.get(cmd)


# [BOT-STD-02] Slash commands each domain dispatcher hands to its interactive bot (official + hidden aliases).
YOLO_DISPATCH_COMMANDS = frozenset(
    {"/start", "/menu", "/settings", "/help", "/weekend", "/plan", "/ott", "/yolo", "/curation"}
)
SILVER_DISPATCH_COMMANDS = frozenset({"/start", "/menu", "/settings", "/help", "/parents", "/bookmarks"})
# `/start` & `/menu` are handled separately (only for an ACTIVE subscriber or an existing kids profile).
KIDS_DISPATCH_COMMANDS = frozenset(
    {"/settings", "/help", "/fever", "/hospital", "/weekend", "/dday", "/child", "/preg", "/food", "/cancel"}
)

# [Subscription Access Gate] What an un-subscribed user may still do on an INFO bot.
INFO_STOP_TEXTS = {"/stop", "/탈퇴", "/해지", "/구독취소", "/unsubscribe", "탈퇴", "구독취소"}
INFO_SUBSCRIBE_COMMANDS = {"/start", "/구독"}
INFO_SUBSCRIBE_CALLBACK_PREFIXES = ("info:sub:", "info:swap:")
LOCKED_CALLBACK_ALERT = "🔒 현재 구독 중인 서비스가 아닙니다. 구독 메뉴에서 신청 후 이용해 주세요."


def classify_info_access(text: str | None, callback_data: str | None) -> str:
    """Classifies an INFO-bot update for the un-subscribed gate: GATE / STOP / SUBSCRIBE / BLOCK."""
    cb = (callback_data or "").strip()
    if cb:
        if cb.startswith("gate:"):
            return "GATE"
        if cb.startswith("info:unsub:"):
            return "STOP"
        if cb.startswith(INFO_SUBSCRIBE_CALLBACK_PREFIXES):
            return "SUBSCRIBE"
        return "BLOCK"
    clean_text = (text or "").strip().lower()
    if clean_text in INFO_STOP_TEXTS:
        return "STOP"
    cmd = clean_text.split()[0].split("@")[0] if clean_text else ""
    if cmd in INFO_SUBSCRIBE_COMMANDS:
        return "SUBSCRIBE"
    return "BLOCK"
BRIEF_WATCH_CTA_ROW: list[dict[str, Any]] = [
    {"text": "🔔 변동성 타겟", "callback_data": "mbw:m"},
    {"text": "⚡ ±3% 기본 알림", "callback_data": "mbw:q3"},
]


def parse_travel_text_chat(item: dict[str, Any]) -> str:
    msg = item.get("message") or {}
    chat = msg.get("chat", {}) or msg.get("from", {}) or {}
    return str(chat.get("id") or "")


class MultiBotInteractionRouter:
    """Pure, deterministic interaction router shared by live Telegram bots and the Admin Simulator."""

    def __init__(self, engine: SubscriptionEngine):
        self.engine = engine
        self._delivered_initial_briefing: set[tuple[str, str]] = set()
        self._user_targets: dict[tuple[str, str], str] = {}
        # (bot_id, target_code, preset, live_mode, menu_username) -> (monotonic_ts, frozen snapshot)
        self._briefing_cache: dict[tuple[str, str, str, bool, str], tuple[float, dict[str, Any]]] = {}
        self._briefing_cache_lock = threading.RLock()
        self._market_watch_service = None

    # -------------------------------------------------------------------------
    # brief_bot intraday volatility target watches
    # -------------------------------------------------------------------------

    @property
    def market_watch(self):
        from market_brief.market_watch import MarketWatchService

        db = getattr(self.engine, "db", None)
        svc = self._market_watch_service
        if svc is None or svc.db is not db:
            svc = self._market_watch_service = MarketWatchService(db)
        return svc

    def deactivate_brief_watches(self, uid: str, reason: str) -> int:
        try:
            n = self.market_watch.deactivate_all(uid, reason=reason)
            if n:
                logger.info("[brief_bot] deactivated %d market watch(es) for %s (%s)", n, uid, reason)
            return n
        except Exception as exc:
            logger.warning("[brief_bot] market watch deactivation failed for %s: %s", uid, exc)
            return 0

    def _is_brief_subscriber(self, uid: str) -> bool:
        profile = self.engine.get_user_profile(uid) or {}
        return any(s.get("bot_id") == "brief_bot" for s in profile.get("active_subscriptions", []))

    def handle_market_watch(self, uid: str, chat_id: str, callback_data: str | None = None, text: str | None = None) -> dict[str, Any]:
        """`/watch`, `/alert`, `mbw:*` and pending manual-level input. `uid` MUST be the caller's `from.id`."""
        uid = str(uid).strip()
        user = self.engine.get_user_profile(uid)
        if not self._is_brief_subscriber(uid) or not self.engine.is_user_subscribed(uid, "brief_bot"):
            return self._watch_requires_subscription(uid, user)
        svc = self.market_watch
        if callback_data:
            res = svc.handle_callback(uid, chat_id, callback_data)
        elif text is not None and svc.has_pending_input(uid) and not text.strip().startswith("/"):
            res = svc.handle_level_text(uid, text)
        else:
            res = svc.render_home(uid)
        return {
            "bot_id": "brief_bot",
            "reply_html": self._enforce_tg01_limits(res["html"]),
            "inline_keyboard": res["inline_keyboard"],
            "callback_toast": res.get("toast") or None,
            "result_code": res["code"],
            "user_profile": user,
        }

    def _watch_requires_subscription(self, uid: str, user: dict[str, Any] | None = None) -> dict[str, Any]:
        """Fail-closed watch denial (un-subscribed or non-ACTIVE user): subscribe CTA only, no watch data."""
        return {
            "bot_id": "brief_bot",
            "reply_html": "🔔 <b>장중 변동성 타겟</b>은 시황 브리핑 구독자 전용 기능입니다.\n먼저 /start 로 구독해 주세요.",
            "inline_keyboard": [[{"text": "📈 시황 브리핑 구독하기", "callback_data": "info:sub:brief_bot"}]],
            "callback_toast": "구독 후 이용할 수 있습니다.",
            "result_code": "WATCH_REQUIRES_SUBSCRIPTION",
            "user_profile": user if user is not None else self.engine.get_user_profile(str(uid)),
        }

    def _brief_home_payload(self, bot: BotRecord, uid: str, menu_uname: str, subscribed: bool) -> dict[str, Any]:
        """`brief_home` renderer input from the read-only user profile (no attempt_subscribe)."""
        from market_brief.market_watch import render_brief_home

        tier_line, slot_str = "", ""
        user = self.engine.get_user_profile(uid) if subscribed else None
        if user:
            tier_icon = TIER_ICONS.get(str(user.get("tier") or ""), "⚪")
            tier_line = f"{tier_icon} <b>{html.escape(str(user.get('tier_name') or ''))}</b>"
            slot_str = format_slot_usage(
                int(user.get("used_slots") or 0), user.get("max_slots"), bool(user.get("is_unlimited"))
            )
        return render_brief_home(
            bot_label=f"{bot.icon_emoji} {bot.name}",
            bot_name=bot.name,
            subscribed=subscribed,
            tier_line=tier_line,
            slot_str=slot_str,
            menu_uname=menu_uname,
        )

    def render_brief_screen(
        self, bot: BotRecord, uid: str, screen: str, menu_uname: str = "", is_callback: bool = False
    ) -> dict[str, Any]:
        """brief_bot `home` / `settings` / `help` (dedicated screens; guests get a subscribe CTA, no data)."""
        from market_brief.market_watch import (
            BRIEF_SCREEN_HELP,
            BRIEF_SCREEN_HOME,
            BRIEF_SCREEN_SETTINGS,
            render_brief_help,
            render_brief_settings,
        )

        subscribed = bool(self.engine.is_user_subscribed(uid, bot.bot_id))
        if screen == "settings":
            count = limit = 0
            if subscribed:
                svc = self.market_watch
                count, limit = len(svc.db.list_market_watches(uid)), svc._limit(uid)
            res = render_brief_settings(
                subscribed=subscribed, watch_count=count, watch_limit=limit, menu_uname=menu_uname, bot_name=bot.name
            )
            screen_id = BRIEF_SCREEN_SETTINGS
        elif screen == "help":
            res, screen_id = render_brief_help(subscribed=subscribed, menu_uname=menu_uname), BRIEF_SCREEN_HELP
        else:
            res, screen_id = self._brief_home_payload(bot, uid, menu_uname, subscribed), BRIEF_SCREEN_HOME
        return {
            "bot_id": bot.bot_id,
            "reply_html": self._enforce_tg01_limits(res["html"]),
            "inline_keyboard": res["inline_keyboard"],
            "callback_toast": None,
            "result_code": res["code"],
            "screen": screen_id,
            "user_profile": self.engine.get_user_profile(uid) if subscribed else None,
        }

    def _render_brief_briefing(self, bot: BotRecord, uid: str, menu_uname: str, market: bool = False) -> dict[str, Any]:
        """Subscriber-only `/briefing` (latest scheduled briefing) and `/market` (global market snapshot of the
        latest briefing). Never auto-subscribes; the access gate already locked un-subscribed callers."""
        payload = self._build_target_briefing(bot, target_code="ALL", uid=uid, menu_uname=menu_uname)
        body = payload["html"]
        if market:
            body = "📊 <b>[글로벌 증시 현황]</b> <i>직전 발송 브리핑 기준</i>\n" + body
        return {
            "bot_id": bot.bot_id,
            "reply_html": self._enforce_tg01_limits(body),
            "inline_keyboard": payload["inline_keyboard"],
            "callback_toast": None,
            "result_code": "BRIEF_MARKET" if market else "BRIEF_BRIEFING",
            "screen": "brief_market" if market else "brief_briefing",
            "user_profile": self.engine.get_user_profile(uid),
        }

    @staticmethod
    def is_common_briefing_bot(bot_id: str) -> bool:
        """Returns True if `bot_id` is a common broadcast bot (no target selection required)."""
        return bot_id in COMMON_BRIEFING_BOTS

    @staticmethod
    def get_quick_callback_toast(callback_data: str | None) -> str:
        """Computes immediate <0.1s callback acknowledgement text ([TG-04]) before DB/Briefing work."""
        cb = (callback_data or "").strip()
        if cb.startswith("mbw:"):
            return "🔔 변동성 타겟 설정을 불러옵니다..."
        if cb.startswith("info:target:"):
            return "🎯 맞춤 대상이 선택되었습니다. [정보보기] 버튼을 눌러주세요!"
        if cb.startswith("info:preview:"):
            return "📋 직전 발송 최신 브리핑을 불러오는 중입니다..."
        if cb.startswith("info:retarget:"):
            return "🔄 대상 선택 메뉴를 불러옵니다."
        if cb.startswith("info:sub:"):
            return "🎉 구독 상태를 확인합니다..."
        if cb.startswith("info:unsub:"):
            return "👋 구독 해지 처리를 진행합니다..."
        if cb.startswith("info:swap:"):
            return "🔄 서비스 변경을 진행합니다..."
        return ""

    def handle_interaction(
        self,
        bot_id: str,
        telegram_user_id: str,
        full_name: str = "",
        username: str = "",
        text: str | None = None,
        callback_data: str | None = None,
        start_context: Any = None,
    ) -> dict[str, Any]:
        """Processes either a text message or an inline button callback on `bot_id`.
        `start_context` (Group A deep link, already resolved/attributed by the caller) only prepends an escaped
        context banner to an INFO-bot text reply; result codes and the single `attempt_subscribe()` are unchanged.
        Returns: {
            "bot_id": str,
            "reply_html": str,
            "inline_keyboard": list[list[dict]],
            "callback_toast": str | None,
            "result_code": str,
            "user_profile": dict | None,
        }
        """
        bot = self.engine.get_bot(bot_id)
        if not bot:
            return {
                "bot_id": bot_id,
                "reply_html": "⚠️ 등록되지 않은 서비스입니다.",
                "inline_keyboard": [],
                "callback_toast": None,
                "result_code": "BOT_NOT_FOUND",
                "user_profile": None,
            }

        uid = str(telegram_user_id).strip()
        if bot.bot_type == BotType.MENU.value:
            return self._handle_menu_bot(bot, uid, full_name, username, text, callback_data)
        out = self._handle_info_bot(bot, uid, full_name, username, text, callback_data)
        if start_context is not None and not callback_data:
            out = self._apply_start_context_banner(out, start_context)
        return out

    def _apply_start_context_banner(self, out: dict[str, Any], start_context: Any) -> dict[str, Any]:
        """Prepends the escaped Group A banner (never on WIP cards). Fail-open: original reply on any error."""
        try:
            if out.get("result_code") == BOT_WIP_CODE or not out.get("reply_html"):
                return out
            from market_brief.deep_link import render_group_a_context_banner

            banner = render_group_a_context_banner(start_context)
            if not banner:
                return out
            out["reply_html"] = self._enforce_tg01_limits(f"{banner}\n\n{out['reply_html']}")
            out["start_context_slug"] = str(getattr(start_context, "slug", "") or "")
        except Exception as exc:
            logger.warning("Group A banner skipped: %s", type(exc).__name__)
        return out

    # -------------------------------------------------------------------------
    # Menu Hub Bot Handler (Requirement #3)
    # -------------------------------------------------------------------------

    def _handle_menu_bot(
        self,
        menu_bot: BotRecord,
        uid: str,
        full_name: str,
        username: str,
        text: str | None,
        callback_data: str | None,
    ) -> dict[str, Any]:
        user = self.engine.ensure_user(uid, full_name=full_name, username=username)
        cb = (callback_data or "").strip()
        clean_text = (text or "").strip().lower()

        toast: str | None = None
        banner_notice = ""

        # Execute action callbacks first if requested inside Menu Bot
        if cb.startswith("menu:sub:"):
            target_bot_id = cb.split(":", 2)[2]
            res = self.engine.attempt_subscribe(uid, target_bot_id, full_name=full_name, username=username)
            if res["success"]:
                toast = f"🎉 {res['bot']['name']} 구독 완료!"
                return self._render_menu_bot_detail(menu_bot, uid, target_bot_id, notice=res["message"], toast=toast)
            if res["code"] == "QUOTA_EXCEEDED":
                return self._render_quota_exceeded_prompt(
                    uid=uid,
                    current_bot=menu_bot,
                    target_bot_info=res["bot"],
                    res=res,
                    prefix="menu",
                    toast="⚠️ 등급 구독 한도를 초과했습니다.",
                )
            banner_notice = f"⚠️ {res['message']}\n\n"

        elif cb.startswith("menu:unsub:ask:"):
            # 2-step destructive confirm ([TG-04]): render only, no DB change.
            target_bot_id = cb.split(":", 3)[3]
            return self._render_menu_unsub_confirm(menu_bot, uid, target_bot_id)

        elif cb.startswith("menu:unsub:"):
            target_bot_id = cb.split(":", 2)[2]
            res = self.engine.unsubscribe_bot(uid, target_bot_id, actor="USER", reason="MENU_BOT_UNSUB")
            if target_bot_id == "brief_bot":
                self.deactivate_brief_watches(uid, "MENU_BOT_UNSUB")
            toast = res["message"]
            banner_notice = f"{res['message']}\n\n"

        elif cb.startswith("menu:swap:"):
            parts = cb.split(":")
            if len(parts) == 4:
                old_id, new_id = parts[2], parts[3]
                try:
                    res = self.engine.atomic_swap_subscription(uid, old_id, new_id, actor="USER")
                    if res.get("success") and old_id == "brief_bot":
                        self.deactivate_brief_watches(uid, "BRIEF_SWAPPED_OUT")
                    toast = "✅ 서비스 변경 완료!" if res["success"] else res["message"]
                    banner_notice = f"{res['message']}\n\n"
                except ValueError as err:
                    toast = str(err)
                    banner_notice = f"⚠️ {html.escape(str(err))}\n\n"

        elif cb.startswith("menu:bot:"):
            target_bot_id = cb.split(":", 2)[2]
            return self._render_menu_bot_detail(menu_bot, uid, target_bot_id)

        elif cb == "menu:my_subs" or clean_text in {"/mysubs", "/내구독", "내구독"}:
            return self._render_menu_my_subscriptions(menu_bot, uid, banner_notice=banner_notice, toast=toast)

        elif cb == "menu:tiers" or clean_text in {"/tiers", "/등급", "등급"}:
            return self._render_menu_tier_guide(menu_bot, uid)

        # Default: Render Menu Catalog Home (`menu:home` or `/start`)
        user = self.engine.get_user_profile(uid) or user
        info_bots = [b for b in self.engine.list_bots() if b["bot_type"] == BotType.INFO.value and b["is_active"]]
        active_ids = {s["bot_id"] for s in user.get("active_subscriptions", [])}
        tier_icon = TIER_ICONS.get(user["tier"], "⚪")
        slot_str = format_slot_usage(user["used_slots"], user["max_slots"], user["is_unlimited"])

        lines = []
        if banner_notice:
            lines.append(banner_notice.strip())
            lines.append(TG_DIVIDER)
        lines.extend(
            [
                f"{menu_bot.icon_emoji} <b>[{html.escape(menu_bot.name)}]</b>",
                f"{html.escape(menu_bot.description)}" if menu_bot.description else "원하시는 서비스를 선택하여 구독하실 수 있습니다.",
                "",
                f"👤 <b>회원님 등급:</b> {tier_icon} <b>{html.escape(user['tier_name'])}</b>",
                f"📊 <b>구독 슬롯:</b> <code>{html.escape(slot_str)}</code>",
            ]
        )
        if user.get("tier_expires_at"):
            lines.append(f"⏳ <b>등급 유효기한:</b> <code>{html.escape(user['tier_expires_at'][:10])}</code>")
        if user.get("status") == "GRACE_PERIOD":
            lines.append("⚠️ <i>등급 변경으로 인해 초과 구독 정리 대기 중입니다. [내 구독 관리]에서 유지할 서비스를 정리해 주세요.</i>")

        lines.append(TG_DIVIDER)
        lines.append("📡 <b>[구독 가능한 서비스 목록]</b>")

        bot_buttons: list[dict[str, Any]] = []
        for b in info_bots:
            is_sub = b["bot_id"] in active_ids
            status_tag = "✅ 구독중" if is_sub else "➕ 선택가능"
            lines.append(f"• {b['icon_emoji']} <b>{html.escape(b['name'])}</b> ({html.escape(b['category'])}) — <i>{status_tag}</i>")
            bot_buttons.append(
                tg_btn(_menu_compact_label(b["icon_emoji"], b["name"], is_sub), f"menu:bot:{b['bot_id']}")
            )
        keyboard: list[list[dict[str, Any]]] = tg_fit_rows(bot_buttons, cols=2)

        lines.append("")
        lines.append("💡 <i>아래 버튼을 눌러 각 서비스 상세 안내 확인, 구독 이동 및 구독/탈퇴를 진행하세요.</i>")

        keyboard.append([tg_btn("📦 구독·탈퇴", "menu:my_subs"), tg_btn("👑 등급 혜택", "menu:tiers")])

        return {
            "bot_id": menu_bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": keyboard,
            "callback_toast": toast,
            "result_code": "MENU_HOME",
            "user_profile": user,
        }

    def _render_menu_bot_detail(
        self,
        menu_bot: BotRecord,
        uid: str,
        target_bot_id: str,
        notice: str = "",
        toast: str | None = None,
    ) -> dict[str, Any]:
        user = self.engine.get_user_profile(uid)
        target = self.engine.get_bot(target_bot_id)
        if not target or not user:
            return self._handle_menu_bot(menu_bot, uid, "", "", "/start", "menu:home")

        active_ids = {s["bot_id"] for s in user.get("active_subscriptions", [])}
        is_sub = target.bot_id in active_ids
        uname = (target.telegram_username or "").lstrip("@").strip()
        slot_str = format_slot_usage(user["used_slots"], user["max_slots"], user["is_unlimited"])

        lines = []
        if notice:
            lines.append(f"<b>{html.escape(notice)}</b>")
            lines.append(TG_DIVIDER)
        lines.extend(
            [
                f"{target.icon_emoji} <b>[{html.escape(target.name)}]</b>",
                f"🏷️ 카테고리: <code>{html.escape(target.category)}</code>",
                f"📌 상태: <b>{'✅ 현재 구독 중' if is_sub else '⚪ 미구독'}</b>",
                "",
                f"{html.escape(target.description or '유익한 최신 정보를 발송해 드리는 정보 서비스입니다.')}",
                "",
                f"👤 내 슬롯 현황: <code>{html.escape(slot_str)}</code>",
            ]
        )

        keyboard: list[list[dict[str, Any]]] = []
        if uname:
            keyboard.append(
                [tg_url_btn(f"🚀 {target.icon_emoji} {target.name} 바로가기", f"https://t.me/{uname}?start=menu")]
            )
            lines.append(f"\n🔗 직접 접속: @{html.escape(uname)} 에 들어가서 대화를 걸면 등급 검증 후 즉시 구독됩니다.")

        if is_sub:
            keyboard.append([tg_btn(NAV_UNSUB, f"menu:unsub:ask:{target.bot_id}")])
        else:
            keyboard.append([tg_btn(f"✅ {target.name} 구독 신청", f"menu:sub:{target.bot_id}")])

        keyboard.append([tg_btn(NAV_LIST, "menu:home")])

        return {
            "bot_id": menu_bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": keyboard,
            "callback_toast": toast,
            "result_code": "MENU_BOT_DETAIL",
            "user_profile": user,
        }

    def _render_menu_my_subscriptions(
        self,
        menu_bot: BotRecord,
        uid: str,
        banner_notice: str = "",
        toast: str | None = None,
    ) -> dict[str, Any]:
        user = self.engine.get_user_profile(uid) or {}
        active_subs = user.get("active_subscriptions", [])
        tier_icon = TIER_ICONS.get(user.get("tier", "WHITE"), "⚪")
        slot_str = format_slot_usage(user.get("used_slots", 0), user.get("max_slots", 1), user.get("is_unlimited", False))

        lines = []
        if banner_notice:
            lines.append(banner_notice.strip())
            lines.append(TG_DIVIDER)
        lines.extend(
            [
                "📦 <b>[내 구독 현황 및 탈퇴 관리]</b>",
                f"👤 등급: {tier_icon} <b>{html.escape(user.get('tier_name', '화이트'))}</b> ({html.escape(slot_str)})",
                TG_DIVIDER,
            ]
        )

        keyboard: list[list[dict[str, Any]]] = []
        if not active_subs:
            lines.append("현재 구독 중인 서비스가 없습니다. 전체 목록에서 원하는 서비스를 선택해 보세요!")
        else:
            lines.append("다른 서비스로 변경하려면 아래에서 기존 서비스의 <b>[탈퇴]</b> 버튼을 눌러 슬롯을 비워주세요:")
            for s in active_subs:
                lines.append(f"• {s['icon_emoji']} <b>{html.escape(s['bot_name'])}</b> (구독일: <code>{(s['subscribed_at'] or '')[:10]}</code>)")
                keyboard.append(
                    [tg_btn(_fit_button_units(f"{NAV_UNSUB} · {s['bot_name']}", FULL_WIDTH_BUTTON_UNITS),
                            f"menu:unsub:ask:{s['bot_id']}")]
                )

        keyboard.append([tg_btn(NAV_LIST, "menu:home")])
        return {
            "bot_id": menu_bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": keyboard,
            "callback_toast": toast,
            "result_code": "MENU_MY_SUBS",
            "user_profile": user,
        }

    def _render_menu_tier_guide(self, menu_bot: BotRecord, uid: str) -> dict[str, Any]:
        user = self.engine.get_user_profile(uid) or {}
        tiers = self.engine.get_tiers()
        lines = [
            "👑 <b>[회원 등급별 구독 가능 개수 안내]</b>",
            f"현재 회원님 등급: <b>{TIER_ICONS.get(user.get('tier', 'WHITE'), '⚪')} {html.escape(user.get('tier_name', '화이트'))}</b>",
            TG_DIVIDER,
        ]
        for t in tiers:
            icon = TIER_ICONS.get(t["tier_code"], "⚪")
            limit_txt = "모든 서비스 무제한 사용 가능" if t["is_unlimited"] else f"최대 {t['max_bots']}개 서비스 동시 사용 가능"
            lines.append(f"{icon} <b>{html.escape(t['name'])}</b> : {limit_txt}")
        lines.extend(
            [
                TG_DIVIDER,
                "💡 <i>예시: 화이트(무료) 등급에서 [시황 구독]을 선택 중일 때 [여행 구독]을 이용하시려면, 기존 [시황 구독]을 탈퇴하거나 원클릭 교체 버튼을 통해 전환하실 수 있습니다.</i>",
            ]
        )
        keyboard = [[tg_btn(NAV_LIST, "menu:home")]]
        return {
            "bot_id": menu_bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": keyboard,
            "callback_toast": None,
            "result_code": "MENU_TIERS",
            "user_profile": user,
        }

    def _render_menu_unsub_confirm(self, menu_bot: BotRecord, uid: str, target_bot_id: str) -> dict[str, Any]:
        """Step 1 of unsubscribe: confirm card only (no DB write). Confirm -> legacy `menu:unsub:<id>`."""
        user = self.engine.get_user_profile(uid)
        target = self.engine.get_bot(target_bot_id)
        if not target or not user:
            return self._handle_menu_bot(menu_bot, uid, "", "", "/start", "menu:home")
        label = html.escape(f"{target.icon_emoji} {target.name}")
        lines = [
            f"⚠️ <b>[{label}] 구독을 정말 해지하시겠습니까?</b>",
            TG_DIVIDER,
            f"<i>[{NAV_UNSUB}]를 누르면 즉시 해지되고, [{NAV_CANCEL}]를 누르면 구독이 유지됩니다.</i>",
        ]
        keyboard = [
            tg_confirm_row(
                f"menu:unsub:{target.bot_id}",
                f"menu:bot:{target.bot_id}",
                confirm_label=NAV_UNSUB,
            ),
            [tg_btn(NAV_LIST, "menu:home")],
        ]
        return {
            "bot_id": menu_bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": keyboard,
            "callback_toast": None,
            "result_code": "MENU_UNSUB_CONFIRM",
            "user_profile": user,
        }

    # -------------------------------------------------------------------------
    # Info Content Bot Handler (Requirements #2 & #4)
    # -------------------------------------------------------------------------

    def _get_target_selection_config(self, bot: BotRecord) -> dict[str, Any]:
        """Returns target selection configuration for Target-Selection Bots (Type B)."""
        if bot.bot_id in TARGET_SELECTION_CONFIG:
            return TARGET_SELECTION_CONFIG[bot.bot_id]
        return {
            "prompt": f"🎯 <b>[{html.escape(bot.name)} 맞춤 대상 선택]</b> 대상을 먼저 선택하시면 <b>[📋 직전 발송 정보 보기]</b> 버튼이 활성화됩니다.",
            "options": [
                [
                    {"code": "ALL", "label": f"🎯 {bot.icon_emoji} {bot.name} 전체 대상 선택", "short": "전체 대상"},
                ]
            ],
        }

    def _build_target_selection_keyboard(
        self, bot: BotRecord, uid: str, menu_uname: str
    ) -> list[list[dict[str, Any]]]:
        """Constructs Step 1 target-selection keyboard for Target-Selection Bots (Type B)."""
        cfg = self._get_target_selection_config(bot)
        kb: list[list[dict[str, Any]]] = []
        selected_code = self._user_targets.get((uid, bot.bot_id))

        for row in cfg["options"]:
            btn_row: list[dict[str, Any]] = []
            for opt in row:
                code = opt["code"]
                label = opt.get("button_label") or opt["label"]
                prefix_mark = "✅ " if selected_code == code else ""
                btn_row.append(tg_btn(f"{prefix_mark}{label}", f"info:target:{bot.bot_id}:{code}"))
            kb.append(btn_row)

        if selected_code:
            short_lbl = self._resolve_target_short_label(bot, selected_code)
            kb.append([tg_btn(_preview_button_text(short_lbl), f"info:preview:{bot.bot_id}:{selected_code}")])

        kb.append([tg_btn(f"❌ {bot.name} 구독 탈퇴(해지)", f"info:unsub:{bot.bot_id}")])
        menu_handle = menu_uname or os.environ.get("PORTAL_BOT_USERNAME") or "KwMenu_bot"
        kb.extend(tg_footer(portal_url=f"https://t.me/{menu_handle}?start=from_sub"))
        return kb

    def _resolve_target_short_label(self, bot: BotRecord, target_code: str) -> str:
        cfg = self._get_target_selection_config(bot)
        for row in cfg["options"]:
            for opt in row:
                if opt["code"] == target_code:
                    return str(opt.get("short") or opt["label"])
        return target_code or "맞춤"

    def _resolve_target_full_label(self, bot: BotRecord, target_code: str) -> str:
        cfg = self._get_target_selection_config(bot)
        for row in cfg["options"]:
            for opt in row:
                if opt["code"] == target_code:
                    return str(opt["label"])
        return target_code or "전체 대상"

    @staticmethod
    def _enforce_tg01_limits(html_text: str) -> str:
        """Strictly enforces [TG-01] limits: visible <= 1800 chars, HTML <= 3500 chars."""
        import re

        text_out = (html_text or "").strip()
        if len(text_out) > 3450:
            text_out = text_out[:3400].rsplit("\n", 1)[0] + "\n\n<i>... (상세 내용은 웹 리포트 참조)</i>"
        visible = re.sub(r"<[^>]+>", "", text_out)
        if len(visible) > 1780:
            lines = text_out.splitlines()
            kept: list[str] = []
            vis_count = 0
            for ln in lines:
                ln_vis = len(re.sub(r"<[^>]+>", "", ln)) + 1
                if vis_count + ln_vis > 1720:
                    kept.append("<i>... (상세 내용은 하단 리포트 링크 참조)</i>")
                    break
                kept.append(ln)
                vis_count += ln_vis
            text_out = "\n".join(kept)
        return text_out

    BRIEFING_CACHE_TTL_SEC = 30.0

    @staticmethod
    def _briefing_live_mode(bot_id: str) -> bool:
        """Live/fixture data mode for the cache key (a mode flip never serves the other mode's snapshot)."""
        if bot_id == "brief_bot":
            from market_brief.report_engine import brief_live_enabled

            return brief_live_enabled()
        if os.environ.get("PYTEST_CURRENT_TEST") is not None:
            return False
        if bot_id == "travel_bot":
            return os.environ.get("TRAVEL_LIVE_NAVER", "1").strip() != "0"
        return False

    @staticmethod
    def _copy_briefing(payload: dict[str, Any]) -> dict[str, Any]:
        """Immutable-snapshot semantics: callers get a private copy (keyboard rows get appended downstream)."""
        return {
            "html": payload.get("html", ""),
            "inline_keyboard": [[dict(btn) for btn in row] for row in (payload.get("inline_keyboard") or [])],
        }

    def clear_briefing_cache(self) -> None:
        with self._briefing_cache_lock:
            self._briefing_cache.clear()

    def _build_target_briefing(
        self,
        bot: BotRecord,
        target_code: str = "ALL",
        uid: str = "",
        menu_uname: str = "",
        preset: str | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Generates the most recently dispatched / current domain briefing for `bot` and `target_code`.

        Thread-safe 30s cache keyed by `(bot_id, target_code, preset, live_mode, menu_username)`; `refresh=True`
        bypasses the lookup (the fresh result replaces the snapshot). Every return value is a private copy."""
        import time

        norm_target = (target_code or "ALL").strip().upper()
        cache_key = (
            bot.bot_id,
            norm_target,
            (preset or "").strip(),
            self._briefing_live_mode(bot.bot_id),
            (menu_uname or "").lstrip("@").strip(),
        )
        if not refresh:
            with self._briefing_cache_lock:
                cached = self._briefing_cache.get(cache_key)
                if cached and (time.monotonic() - cached[0]) < self.BRIEFING_CACHE_TTL_SEC:
                    return self._copy_briefing(cached[1])
        return self._copy_briefing(self._render_and_store_briefing(bot, norm_target, uid, menu_uname, cache_key))

    def _render_and_store_briefing(
        self, bot: BotRecord, norm_target: str, uid: str, menu_uname: str, cache_key: tuple
    ) -> dict[str, Any]:
        import time

        now_mono = time.monotonic()

        content_html = ""
        kb: list[list[dict[str, Any]]] = []

        # Case 1: Common Broadcast Bot (brief_bot / 시황 브리핑)
        if bot.bot_id == "brief_bot":
            from market_brief.web_report import resolve_latest_brief_report_url

            report_url = resolve_latest_brief_report_url(os.environ.get("REPORT_BASE_URL", "http://161.33.196.211:8002"))
            try:
                from pathlib import Path
                from zoneinfo import ZoneInfo
                from market_brief import market_data as _md
                from market_brief.market_data import naver_provider as _np
                from market_brief.market_data.naver_provider import NewsItem
                from market_brief.calendar_manager import MarketCalendar
                from market_brief.pipeline import DEFAULT_SYMBOLS
                from market_brief import report_engine as _re
                from market_brief.report_engine import BriefingBuilder, format_brief_as_of_label
                from market_brief.channels.telegram import format_telegram_html

                root_dir = Path(__file__).resolve().parent.parent
                use_live = self._briefing_live_mode("brief_bot")
                now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
                kind = "closing" if now_kst.hour >= 15 else "morning"
                news: list[NewsItem] = []
                extras: dict[str, Any] = {}
                if use_live:
                    # [DATA-01] live only: no silent FixtureProvider / fixtures/market_news.json fallback.
                    quotes = _md.NaverFinanceProvider().fetch(DEFAULT_SYMBOLS)
                    if not quotes:
                        raise RuntimeError("실시간 시세를 불러오지 못했습니다.")
                    try:
                        news = list(_np.fetch_naver_market_news(5) or [])
                    except Exception as news_exc:
                        logger.debug("brief_bot live news fetch skipped: %s", news_exc)
                        news = []
                    try:
                        extras = _re.collect_briefing_extras(kind, now_kst.date(), MarketCalendar())
                    except Exception as extras_exc:
                        logger.debug("brief_bot live extras skipped: %s", extras_exc)
                        extras = {}
                else:
                    quotes = _md.FixtureProvider(str(root_dir / "fixtures/market_snapshot.json")).fetch(DEFAULT_SYMBOLS)
                    try:
                        raw_news = json.loads((root_dir / "fixtures/market_news.json").read_text(encoding="utf-8"))
                        news = [NewsItem(**item) for item in raw_news[:5]]
                    except Exception:
                        news = []

                as_of_label = format_brief_as_of_label(quotes, now_kst)
                briefing = BriefingBuilder().build(
                    quotes,
                    kind=kind,
                    as_of_label=as_of_label,
                    report_url=report_url,
                    news=news,
                    **extras,
                )
                body_html = format_telegram_html(briefing)
                header_banner = "📢 <b>[직전 발송 최신 시황 브리핑]</b>\n──────────────\n"
                content_html = self._enforce_tg01_limits(header_banner + body_html)
                from market_brief.channels.telegram import _is_public_button_url

                GATE_REGISTRY.update_preset_url("bf_rep", report_url)
                kb = []
                if _is_public_button_url(report_url):
                    kb.append([{"text": "📊 웹 리포트 상세 분석 보기", "url": report_url}])
                kb.append([{"text": "🔄 최신 시황 브리핑 다시 보기", "callback_data": "info:preview:brief_bot"}])
            except Exception as exc:
                logger.warning("brief_bot onboarding preview fallback: %s", exc)
                content_html = (
                    "📢 <b>[직전 발송 최신 시황 브리핑]</b>\n"
                    f"{TG_DIVIDER}\n"
                    "📈 <b>주요 지수 및 환율 요약</b>\n"
                    "• <b>KOSPI</b> / <b>S&amp;P 500</b> / <b>USD/KRW</b> 최신 장전·마감 시황 브리핑이 제공됩니다.\n"
                    "• 매일 <b>07:50 모닝 시황</b>, <b>15:40 마감 시황</b> 및 장중 급등락 알림이 발송됩니다."
                )
                from market_brief.channels.telegram import _is_public_button_url

                GATE_REGISTRY.update_preset_url("bf_rep", report_url)
                kb = [[{"text": "📊 웹 리포트 상세 분석 보기", "url": report_url}]] if _is_public_button_url(report_url) else []

        # Case 2: Target-Selection Bot — Admission Bot (입시)
        elif bot.bot_id in ("admission_bot", "edu_bot"):
            admission_url = os.environ.get(
                "ADMISSION_REPORT_URL",
                "https://www.adiga.kr",
            )
            try:
                from admission_brief.ai_curator import AICurator
                from admission_brief.models import TargetGrade
                from admission_brief.channels.telegram import format_admission_html

                try:
                    grade = TargetGrade(norm_target)
                except ValueError:
                    grade = TargetGrade.ALL

                curator = AICurator()
                briefing = curator.generate_weekly_todo_briefing(grade)
                body_html = format_admission_html(briefing)
                header_banner = (
                    f"📋 <b>[직전 발송 맞춤 입시 브리핑 — {html.escape(grade.label)}]</b>\n"
                    f"{TG_DIVIDER}\n"
                )
                content_html = self._enforce_tg01_limits(header_banner + body_html)
                btn_url = briefing.booking_url or admission_url
                btn_lbl = briefing.booking_button_text or "🌐 상세 입시 리포트 보기"
                tok_adm = GATE_REGISTRY.register_dynamic(btn_url, btn_lbl, "선착순 티켓팅 및 설명회 공식 접수 사이트로 이동합니다.", "admission:home")
                kb = [
                    [build_gate_button(tok_adm, btn_lbl)],
                    [
                        {"text": "⚡ 핫 행사 TOP 3", "callback_data": "adm:hot"},
                        {"text": "🎪 설명회·박람회", "callback_data": "adm:menu"},
                    ],
                    [{"text": "🔄 자녀 학년 다시 선택하기", "callback_data": f"info:retarget:{bot.bot_id}"}],
                ]
            except Exception as exc:
                logger.warning("admission_bot onboarding preview fallback: %s", exc)
                content_html = (
                    f"📋 <b>[직전 발송 맞춤 입시 브리핑 ({html.escape(norm_target)})]</b>\n"
                    f"{TG_DIVIDER}\n"
                    "🎓 선택한 학년에 맞춘 이번 주 필수 입시 체크리스트(To-Do) 및 주요 설명회 일정입니다."
                )
                GATE_REGISTRY.update_preset_url("adm_rep", admission_url)
                kb = [
                    [build_gate_button("adm_rep", "📅 입시 캘린더 확인")],
                    [{"text": "🔄 자녀 학년 다시 선택하기", "callback_data": f"info:retarget:{bot.bot_id}"}],
                ]

        # Case 3: Target-Selection Bot — Travel Pathfinder (트래블 패스파인더)
        elif bot.bot_id == "travel_bot":
            travel_report_url = "http://161.33.196.211:8002/reports/travel_latest.html"
            try:
                from travel_brief.flight_engine import FlightEngine
                from travel_brief.budget_calculator import BudgetCalculator
                from travel_bot_runner import format_telegram_briefing, resolve_travel_report_url

                travel_report_url = resolve_travel_report_url()
                is_testing = os.environ.get("PYTEST_CURRENT_TEST") is not None
                live_flag = (not is_testing) and (os.environ.get("TRAVEL_LIVE_NAVER", "1").strip() != "0")
                engine = FlightEngine(live_naver=live_flag)
                dest_filter = None if norm_target == "ALL" else norm_target
                deals = engine.search_deals(dest_code=dest_filter, months_ahead=6)
                if not deals and dest_filter is not None:
                    deals = engine.search_deals(dest_code=None, months_ahead=6)
                recs = BudgetCalculator.rank_recommendations(
                    destinations=engine.destinations,
                    deals=deals,
                    top_n=3,
                )
                if live_flag and recs:
                    # Verify only the top deal with SSE to ensure <1.5s snappy response
                    engine.ensure_deals_sse_verified([recs[0].best_deal])
                    deals = engine.search_deals(dest_code=dest_filter, months_ahead=6)
                    recs = BudgetCalculator.rank_recommendations(
                        destinations=engine.destinations,
                        deals=deals,
                        top_n=3,
                    )
                body_html = format_telegram_briefing(recs[:3], web_report_url=travel_report_url, engine=engine)
                short_lbl = self._resolve_target_short_label(bot, norm_target)
                header_banner = (
                    f"✈️ <b>[직전 발송 맞춤 여행 특가 — {html.escape(short_lbl)}]</b>\n"
                    f"{TG_DIVIDER}\n"
                )
                content_html = self._enforce_tg01_limits(header_banner + body_html)
                GATE_REGISTRY.update_preset_url("trv_rep", travel_report_url)
                kb = [
                    [build_gate_button("trv_rep", "📊 6개월 특가 웹 리포트 ↗")],
                    [{"text": "🔄 관심 여행지 다시 선택하기", "callback_data": "info:retarget:travel_bot"}],
                ]
            except Exception as exc:
                logger.warning("travel_bot onboarding preview fallback: %s", exc)
                content_html = (
                    f"✈️ <b>[직전 발송 맞춤 여행 특가 ({html.escape(norm_target)})]</b>\n"
                    f"{TG_DIVIDER}\n"
                    "선택하신 여행지의 주말 3박 4일 왕복 항공권 및 숙박 가성비 특가 브리핑입니다."
                )
                kb = [[{"text": "🔄 관심 여행지 다시 선택하기", "callback_data": "info:retarget:travel_bot"}]]

        # Case 4: Target-Selection Bot — SilverCare Bot (실버케어 3.1 · 1-클릭 연령대 단일 미션)
        elif bot.bot_id == "silver_bot":
            # Legacy target aliases: ALONE/COUPLE/FAM/ALL/AGE_65 -> 65세 이상, AGE_60_64 -> 60~64세.
            age_band = 60 if norm_target == "AGE_60_64" else 65
            age_cb = "SC:age:60" if age_band == 60 else "SC:age:65"
            short_lbl = "만 60~64세" if age_band == 60 else "만 65세 이상"
            kb = [
                [{"text": "👵 실버케어 복지 미션 시작하기", "callback_data": age_cb}],
                [{"text": "🔄 부모님 연령대 다시 선택하기", "callback_data": "info:retarget:silver_bot"}],
            ]
            try:
                from silver_care.storage.db import SilverCareDatabase
                from silver_care.fixtures.seed_benefits import SEED_BENEFITS
                from silver_care.models import ParentProfile, age_band_birth_year
                from silver_care.matching import MAX_MISSIONS, rank_missions
                from silver_care.channels.telegram_card import format_single_mission_card

                ref_year = datetime.now().year
                mem_db = SilverCareDatabase(":memory:")
                try:
                    mem_db.upsert_benefits(SEED_BENEFITS)
                    # Age-only virtual profile (호칭 없음 · 전국 공통) — same shape as the SC:age 1-click flow.
                    sample_parent = ParentProfile(
                        id=0,
                        chat_id=0,
                        alias="",
                        birth_year=age_band_birth_year(age_band, ref_year),
                        sido_code="ALL",
                    )
                    matches = mem_db.match_for_parent(sample_parent, ref_year)
                finally:
                    mem_db.close()
                missions = rank_missions(matches, sample_parent, MAX_MISSIONS)
                if not missions:
                    raise LookupError(f"no silver missions for age band {age_band}")
                body_html = format_single_mission_card(
                    sample_parent, missions[0], None, 1, len(missions), len(matches), ref_year
                )
                header_banner = (
                    f"👵 <b>[직전 발송 실버케어 브리핑 — {html.escape(short_lbl)}]</b>\n"
                    f"{TG_DIVIDER}\n"
                )
                content_html = self._enforce_tg01_limits(header_banner + body_html)
            except Exception as exc:
                logger.warning("silver_bot onboarding preview fallback: %s", exc)
                content_html = (
                    f"👵 <b>[직전 발송 실버케어 브리핑 — {html.escape(short_lbl)}]</b>\n"
                    f"{TG_DIVIDER}\n"
                    "선택하신 부모님 연령대에 맞춰 자녀가 대신 신청할 1순위 복지 미션을 안내합니다."
                )

        # Case 5: Target-Selection Bot — Kids Compass Bot (키즈)
        elif bot.bot_id == "kids_bot":
            try:
                from datetime import timedelta
                from kids_compass.storage.db import KidsCompassDatabase
                from kids_compass.collector import seed_all, recommend_weekend_picks
                from kids_compass.models import AgeGroup
                from kids_compass.channels.telegram import format_weekend_briefing_html, format_dday_alert_html

                mem_db = KidsCompassDatabase(":memory:")
                seed_all(mem_db)
                short_lbl = self._resolve_target_short_label(bot, norm_target)
                now_dt = datetime.now()
                if norm_target == "ALL":
                    events = mem_db.list_upcoming_bookings(
                        now_dt.strftime("%Y-%m-%d %H:%M"),
                        (now_dt + timedelta(days=14)).strftime("%Y-%m-%d %H:%M"),
                    )
                    body_html = format_dday_alert_html(events, now_dt)
                else:
                    try:
                        age_target = AgeGroup.ELEMENTARY if norm_target == "ELEMENTARY_LOW" else norm_target
                        age_grp = AgeGroup(age_target)
                    except ValueError:
                        age_grp = AgeGroup.PRESCHOOL
                    picks = recommend_weekend_picks(mem_db, age_grp, "서울", weather_rain=False)
                    body_html = format_weekend_briefing_html(
                        picks, age_grp, "☀️ 맑음 기준 · 야외+실내 균형 추천"
                    )
                mem_db.close()
                header_banner = (
                    f"👶 <b>[직전 발송 키즈 브리핑 — {html.escape(short_lbl)}]</b>\n"
                    f"{TG_DIVIDER}\n"
                )
                content_html = self._enforce_tg01_limits(header_banner + body_html)
                kb = [
                    [
                        {"text": "🌡️ 해열제 계산기", "callback_data": "k:fvr"},
                        {"text": "🏥 야간 소아과", "callback_data": "k:hsp"},
                    ],
                    [
                        {"text": "🍼 키즈 메뉴", "callback_data": "k:home"},
                        {"text": "🔄 연령대 변경", "callback_data": "info:retarget:kids_bot"},
                    ],
                ]
            except Exception as exc:
                logger.warning("kids_bot onboarding preview fallback: %s", exc)
                content_html = (
                    f"👶 <b>[직전 발송 키즈 브리핑 ({html.escape(norm_target)})]</b>\n"
                    f"{TG_DIVIDER}\n"
                    "선택하신 자녀 연령대에 맞춘 이번 주말 나들이 추천 및 예약 오픈 D-Day 안내입니다."
                )
                kb = [
                    [{"text": "🍼 키즈 메뉴", "callback_data": "k:home"}],
                    [{"text": "🔄 자녀 연령대 다시 선택하기", "callback_data": "info:retarget:kids_bot"}],
                ]

        # Case 6: Target-Selection Bot — YOLO Bot (여가)
        elif bot.bot_id == "yolo_bot":
            try:
                from yolo_brief.storage.db import YoloDatabase
                from yolo_brief.fixtures.seed_curations import SEED_CURATIONS
                from yolo_brief.models import SoloArchetype, ProfileState, YoloUserProfile
                from yolo_brief.matching import match_curations
                from yolo_brief.channels.telegram_card import render_curation_card

                mem_db = YoloDatabase(":memory:")
                mem_db.seed_curations(SEED_CURATIONS)
                curations = mem_db.list_active_curations()
                arc = _normalize_yolo_archetype(norm_target) or SoloArchetype.URBAN_HIPSTER
                sample_user = YoloUserProfile(
                    chat_id=uid or "preview_user",
                    profile_state=ProfileState.ACTIVE,
                    archetype=arc,
                )
                from yolo_brief.weather_engine import fetch_live_weather_snapshot

                # Live Seoul snapshot (short timeout); failure => UNKNOWN, never a fabricated 20.0°C CLEAR.
                snap = fetch_live_weather_snapshot("1100000000")
                match = match_curations(sample_user, curations, snapshot=snap, ref_date=datetime.now().date())
                body_html, _ = render_curation_card(sample_user, match)
                mem_db.close()
                short_lbl = self._resolve_target_short_label(bot, norm_target)
                header_banner = (
                    f"🏄 <b>[직전 발송 여가 구독 큐레이션 — {html.escape(short_lbl)}]</b>\n"
                    f"{TG_DIVIDER}\n"
                )
                content_html = self._enforce_tg01_limits(header_banner + body_html)
                kb = [
                    [
                        {"text": "☔ 우천 실내대안", "callback_data": "yolo:view:rain"},
                        {"text": "⚙️ 여가 설정", "callback_data": "yolo:menu"},
                    ],
                    [{"text": "🔄 1인 라이프 성향 다시 선택하기", "callback_data": "info:retarget:yolo_bot"}],
                ]
            except Exception as exc:
                logger.warning("yolo_bot onboarding preview fallback: %s", exc)
                content_html = (
                    f"🏄 <b>[직전 발송 여가 구독 큐레이션 ({html.escape(norm_target)})]</b>\n"
                    f"{TG_DIVIDER}\n"
                    "선택하신 1인 라이프 성향에 맞춘 이번 주 솔로 인증 액티비티·전시·미식 큐레이션입니다."
                )
                kb = [
                    [{"text": "⚙️ 여가 설정", "callback_data": "yolo:menu"}],
                    [{"text": "🔄 1인 라이프 성향 다시 선택하기", "callback_data": "info:retarget:yolo_bot"}],
                ]

        # Case 7: Other Info Bots
        else:
            try:
                from market_brief.briefing_service import generate_bot_briefing

                gen = generate_bot_briefing(bot.bot_id, db=self.engine)
                content_html = self._enforce_tg01_limits(gen.get("content_html") or "")
                kb = list(gen.get("inline_keyboard") or [])
            except Exception:
                content_html = (
                    f"📋 <b>[{html.escape(bot.icon_emoji + ' ' + bot.name)}] 직전 발송 브리핑</b>\n"
                    f"{TG_DIVIDER}\n"
                    f"{html.escape(bot.description or '최신 맞춤 브리핑 정보입니다.')}"
                )
                kb = []
            kb.append([tg_btn("🔄 대상 다시 선택하기", f"info:retarget:{bot.bot_id}")])

        if menu_uname:
            kb.append([{"text": "🧭 통합 구독(다른 서비스 보기)", "url": f"https://t.me/{menu_uname}"}])

        result = self._copy_briefing({"html": content_html, "inline_keyboard": kb})
        with self._briefing_cache_lock:
            self._briefing_cache[cache_key] = (now_mono, result)
        return result

    def _handle_info_bot(
        self,
        bot: BotRecord,
        uid: str,
        full_name: str,
        username: str,
        text: str | None,
        callback_data: str | None,
    ) -> dict[str, Any]:
        cb = (callback_data or "").strip()
        clean_text = (text or "").strip().lower()
        menu_bot = self.engine.get_menu_bot()
        menu_uname = (menu_bot.telegram_username or "").lstrip("@").strip() if menu_bot else ""

        # 0-W. [WIP Bot Gate] Un-subscribed callers of a WIP bot (서비스 준비 중) are stopped before any
        #      gate/target/preview/subscribe handling. STOP always passes; ACTIVE subscribers are grandfathered.
        if (
            is_wip_bot_id(bot.bot_id)
            and classify_info_access(text, cb) != "STOP"
            and not self.engine.is_user_subscribed(uid, bot.bot_id)
        ):
            return self.render_wip_response(bot, uid, menu_uname=menu_uname)

        # 0. Link Confirmation Gate Callback
        if cb.startswith("gate:"):
            gate_router = LinkGateRouter(GATE_REGISTRY)
            gate_res = gate_router.handle_callback(cb, bot.bot_id, uid, 0)
            if gate_res.get("handled"):
                if gate_res.get("action") == "CONFIRM_CARD":
                    return {
                        "bot_id": bot.bot_id,
                        "reply_html": gate_res["html"],
                        "inline_keyboard": gate_res["inline_keyboard"],
                        "callback_toast": gate_res.get("toast", ""),
                        "result_code": "GATE_CARD",
                        "user_profile": self.engine.get_user_profile(uid),
                    }
                elif gate_res.get("action") == "CANCEL":
                    if not self.engine.is_user_subscribed(uid, bot.bot_id):
                        # Gate action stays GATE_CANCEL, but an un-subscribed caller gets the locked card
                        locked = self.render_locked_response(bot, uid, menu_uname=menu_uname)
                        locked.update({"result_code": "GATE_CANCEL", "access": "LOCKED"})
                        return locked
                    from market_brief.briefing_service import generate_bot_briefing
                    try:
                        gen = generate_bot_briefing(bot.bot_id, db=self.engine)
                        reply_html = gen.get("content_html") or "이동이 취소되었습니다."
                        kb = gen.get("inline_keyboard") or []
                    except Exception:
                        reply_html = "이동이 취소되었습니다."
                        kb = [[{"text": "🔄 최신 브리핑 확인", "callback_data": f"info:preview:{bot.bot_id}"}]]
                    return {
                        "bot_id": bot.bot_id,
                        "reply_html": reply_html,
                        "inline_keyboard": kb,
                        "callback_toast": gate_res.get("toast", "이동을 취소했습니다."),
                        "result_code": "GATE_CANCEL",
                        "user_profile": self.engine.get_user_profile(uid),
                    }

        # 1. Explicit Unsubscribe via command or inline button
        if clean_text in {"/stop", "/탈퇴", "/해지", "/구독취소", "/unsubscribe", "탈퇴", "구독취소"} or cb == f"info:unsub:{bot.bot_id}":
            res = self.engine.unsubscribe_bot(uid, bot.bot_id, actor="USER", reason="INFO_BOT_STOP")
            if bot.bot_id == "brief_bot":
                self.deactivate_brief_watches(uid, "BRIEF_STOP")
            self._delivered_initial_briefing.discard((uid, bot.bot_id))
            user = self.engine.get_user_profile(uid)
            slot_str = format_slot_usage(
                res.get("used_slots", 0),
                res.get("max_slots"),
                res.get("tier", {}).get("is_unlimited", False),
            )
            lines = [
                f"👋 <b>[{html.escape(bot.icon_emoji + ' ' + bot.name)}] 구독 탈퇴 완료</b>"
                if res["success"]
                else f"ℹ️ {html.escape(res['message'])}",
                "",
                html.escape(res["message"]),
                f"📊 현재 구독 슬롯: <code>{html.escape(slot_str)}</code>",
                "이제 다른 서비스를 이용하거나 구독 메뉴에서 새로운 서비스를 구독하실 수 있습니다.",
            ]
            kb: list[list[dict[str, Any]]] = []
            if not is_wip_bot_id(bot.bot_id):
                kb.append(
                    [{"text": f"🔄 {bot.icon_emoji} {bot.name} 다시 구독하기", "callback_data": f"info:sub:{bot.bot_id}"}]
                )
            if menu_uname:
                kb.append([{"text": "🧭 통합 구독(전체 목록)으로 이동", "url": f"https://t.me/{menu_uname}"}])
            return {
                "bot_id": bot.bot_id,
                "reply_html": "\n".join(lines),
                "inline_keyboard": kb,
                "callback_toast": res["message"] if cb else None,
                "result_code": res["code"],
                "user_profile": user,
            }

        # 1-P. brief_bot core screens (`/menu`, `/settings`, `/help` + their `info:*:brief_bot` buttons): dedicated
        #      renderers for subscribers AND guests. Read-only: never subscribes, never shows watch data to guests.
        screen = brief_public_screen(bot.bot_id, text, cb)
        if screen is not None:
            return self.render_brief_screen(bot, uid, screen, menu_uname=menu_uname, is_callback=bool(cb))

        # 1-0. [Subscription Access Gate] Fail-closed: only `/start`, `/구독`, `info:sub:`, `info:swap:` may
        #      (re-)subscribe. Plain text, previews, target selection, watches etc. never auto-subscribe.
        if classify_info_access(text, cb) != "SUBSCRIBE" and not self.engine.is_user_subscribed(uid, bot.bot_id):
            if bot.bot_id == "brief_bot":
                watch_cmd = clean_text.split()[0].split("@")[0] if clean_text else ""
                if cb.startswith("mbw:") or (not cb and watch_cmd in WATCH_COMMANDS):
                    return self._watch_requires_subscription(uid)
            return self.render_locked_response(bot, uid, menu_uname=menu_uname)

        # 1-1. brief_bot intraday volatility target watches (`/watch`, `/alert`, `mbw:*`, pending level input)
        if bot.bot_id == "brief_bot":
            cmd = clean_text.split()[0].split("@")[0] if clean_text else ""
            if cb.startswith("mbw:"):
                return self.handle_market_watch(uid, uid, callback_data=cb)
            if cmd in WATCH_COMMANDS:  # `/watch` (official) and `/alert` (hidden alias) -> same market_watch entry
                return self.handle_market_watch(uid, uid)
            if not cb and (cmd in BRIEF_BRIEFING_COMMANDS or cmd in BRIEF_MARKET_COMMANDS):
                return self._render_brief_briefing(bot, uid, menu_uname, market=cmd in BRIEF_MARKET_COMMANDS)
            if text and not cb and not clean_text.startswith("/") and self.market_watch.has_pending_input(uid):
                return self.handle_market_watch(uid, uid, text=text)

        # 2. Target Selection Callback (`info:target:<bot_id>:<target_code>`) for Target-Selection Bots (Type B)
        if cb.startswith("info:target:"):
            parts = cb.split(":")
            target_code = parts[3] if len(parts) >= 4 else "ALL"
            self._user_targets[(uid, bot.bot_id)] = target_code

            full_label = self._resolve_target_full_label(bot, target_code)
            short_label = self._resolve_target_short_label(bot, target_code)
            user = self.engine.get_user_profile(uid)
            lines = [
                f"✅ <b>[{html.escape(bot.icon_emoji + ' ' + bot.name)}] 맞춤 대상 선택 완료!</b>",
                TG_DIVIDER,
                f"🎯 <b>선택하신 대상:</b> <b>{html.escape(full_label)}</b>",
                "",
                "👇 아래 <b>[📋 직전 발송 정보 보기]</b> 버튼을 누르시면 구독 직전에 발송되었던 최신 맞춤 브리핑을 즉시 확인하실 수 있습니다!",
            ]
            kb = [
                [tg_btn(_preview_button_text(short_label), f"info:preview:{bot.bot_id}:{target_code}")],
                [tg_btn("🔄 대상 다시 선택하기", f"info:retarget:{bot.bot_id}")],
                [{"text": f"❌ {bot.name} 구독 탈퇴(해지)", "callback_data": f"info:unsub:{bot.bot_id}"}],
            ]
            if menu_uname:
                kb.append([{"text": "🧭 통합 구독(다른 서비스 보기)", "url": f"https://t.me/{menu_uname}"}])
            return {
                "bot_id": bot.bot_id,
                "reply_html": "\n".join(lines),
                "inline_keyboard": kb,
                "callback_toast": f"🎯 [{short_label}] 선택 완료! 정보보기를 눌러주세요.",
                "result_code": "TARGET_SELECTED",
                "selected_target": target_code,
                "user_profile": user,
            }

        # 3. Briefing Preview Callback (`info:preview:<bot_id>[:<target_code>]`)
        if cb.startswith("info:preview:"):
            parts = cb.split(":")
            target_code = parts[3] if len(parts) >= 4 else self._user_targets.get((uid, bot.bot_id), "ALL")
            user = self.engine.get_user_profile(uid)
            brief_payload = self._build_target_briefing(
                bot, target_code=target_code, uid=uid, menu_uname=menu_uname
            )
            return {
                "bot_id": bot.bot_id,
                "reply_html": brief_payload["html"],
                "inline_keyboard": brief_payload["inline_keyboard"],
                "callback_toast": "📋 직전 발송 최신 브리핑입니다!",
                "result_code": "BRIEFING_PREVIEW",
                "selected_target": target_code,
                "user_profile": user,
            }

        # 4. Atomic One-Click Swap callback inside Info Bot (`info:swap:<old_bot>:<this_bot>`)
        if cb.startswith("info:swap:"):
            parts = cb.split(":")
            if len(parts) == 4:
                old_id, new_id = parts[2], parts[3]
                try:
                    res = self.engine.atomic_swap_subscription(uid, old_id, new_id, actor="USER")
                except ValueError as err:
                    res = {"success": False, "code": "STILL_OVER_QUOTA", "message": str(err)}
                user = self.engine.get_user_profile(uid)
                if res["success"]:
                    if old_id == "brief_bot":
                        self.deactivate_brief_watches(uid, "BRIEF_SWAPPED_OUT")
                    self._delivered_initial_briefing.discard((uid, old_id))
                    slot_str = format_slot_usage(
                        res["used_slots"], res["max_slots"], res["tier"]["is_unlimited"]
                    )
                    lines = [
                        f"🎉 <b>[{html.escape(bot.icon_emoji + ' ' + bot.name)}] 교체 구독 완료!</b>",
                        "",
                        html.escape(res["message"]),
                        f"👤 회원 등급: <b>{html.escape(res['tier']['name'])}</b> (<code>{html.escape(slot_str)}</code>)",
                        "",
                        f"앞으로 <b>{html.escape(bot.name)}</b>의 핵심 정보를 빠르게 받아보실 수 있습니다.",
                    ]
                    extra_messages: list[dict[str, Any]] = []
                    if self.is_common_briefing_bot(bot.bot_id):
                        lines.append("📢 <b>공통 브리핑 안내:</b> 직전에 발송되었던 최신 브리핑을 함께 보내드립니다.")
                        brief_payload = self._build_target_briefing(bot, target_code="ALL", uid=uid, menu_uname=menu_uname)
                        extra_messages.append(brief_payload)
                        self._delivered_initial_briefing.add((uid, bot.bot_id))
                        kb = [
                            [{"text": "📊 직전 발송 최신 시황 브리핑 보기", "callback_data": f"info:preview:{bot.bot_id}"}],
                        ]
                        if bot.bot_id == "brief_bot":
                            kb.append(list(BRIEF_WATCH_CTA_ROW))
                        kb.append([{"text": f"❌ {bot.name} 구독 탈퇴(해지)", "callback_data": f"info:unsub:{bot.bot_id}"}])
                        if menu_uname:
                            kb.append([{"text": "🧭 통합 구독(전체 목록) 열기", "url": f"https://t.me/{menu_uname}"}])
                    else:
                        cfg = self._get_target_selection_config(bot)
                        lines.append("")
                        lines.append(cfg["prompt"])
                        kb = self._build_target_selection_keyboard(bot, uid, menu_uname)

                    return {
                        "bot_id": bot.bot_id,
                        "reply_html": "\n".join(lines),
                        "inline_keyboard": kb,
                        "extra_messages": extra_messages,
                        "callback_toast": "✅ 기존 구독 해지 및 신규 구독 전환 완료!",
                        "result_code": "SWAPPED",
                        "user_profile": user,
                    }
                return {
                    "bot_id": bot.bot_id,
                    "reply_html": f"⚠️ <b>교체 실패:</b> {html.escape(res['message'])}",
                    "inline_keyboard": [[{"text": "🧭 통합 구독에서 정리하기", "url": f"https://t.me/{menu_uname}"}]] if menu_uname else [],
                    "callback_toast": res["message"],
                    "result_code": res["code"],
                    "user_profile": user,
                }

        # 5. Default on Info Bot (`/start`, `/구독`, `info:sub:...`, `info:retarget:...`, or any direct greeting/message):
        #    Verify tier quota & auto-subscribe if eligible! (Requirement #4)
        res = self.engine.attempt_subscribe(uid, bot.bot_id, full_name=full_name, username=username, actor="USER")
        user = self.engine.get_user_profile(uid)

        if res["code"] == "QUOTA_EXCEEDED":
            return self._render_quota_exceeded_prompt(
                uid=uid,
                current_bot=bot,
                target_bot_info=res["bot"],
                res=res,
                prefix="info",
                toast="⚠️ 회원 등급별 최대 구독 개수를 초과했습니다.",
            )

        if not res["success"]:
            return {
                "bot_id": bot.bot_id,
                "reply_html": f"⚠️ <b>안내:</b> {html.escape(res['message'])}",
                "inline_keyboard": [],
                "callback_toast": res["message"] if cb else None,
                "result_code": res["code"],
                "user_profile": user,
            }

        tier_info = res["tier"]
        tier_icon = TIER_ICONS.get(tier_info["tier_code"], "⚪")
        slot_str = format_slot_usage(res["used_slots"], res["max_slots"], tier_info["is_unlimited"])

        if res["code"] == "SUBSCRIBED":
            header = f"🎉 <b>[{html.escape(bot.icon_emoji + ' ' + bot.name)}] 구독이 시작되었습니다!</b>"
            sub_note = f"{html.escape(bot.description)}" if bot.description else "유익한 콘텐츠를 전해드리겠습니다."
        else:
            header = f"✅ <b>[{html.escape(bot.icon_emoji + ' ' + bot.name)}] 구독 유지 중</b>"
            sub_note = "이미 정상적으로 구독 중인 서비스입니다."

        lines = [
            header,
            sub_note,
            TG_DIVIDER,
            f"👤 <b>회원 등급:</b> {tier_icon} <b>{html.escape(tier_info['name'])}</b>",
            f"📊 <b>구독 현황:</b> <code>{html.escape(slot_str)}</code>",
        ]

        extra_messages: list[dict[str, Any]] = []
        if self.is_common_briefing_bot(bot.bot_id):
            # Type A (Common Bot, e.g. brief_bot):
            # Immediately deliver the most recent briefing upon entering (idempotent per session/subscription)
            should_auto_send = (
                res["code"] == "SUBSCRIBED"
                or (uid, bot.bot_id) not in self._delivered_initial_briefing
            )
            lines.append("")
            lines.append("📢 <b>공통 브리핑 안내:</b> 구독 직전에 발송되었던 최신 시황 브리핑을 즉시 확인하실 수 있습니다.")
            lines.append("💡 <i>구독을 해지(탈퇴)하시려면 언제든 <code>/stop</code>을 입력하거나 아래 버튼을 눌러주세요.</i>")
            if should_auto_send:
                brief_payload = self._build_target_briefing(bot, target_code="ALL", uid=uid, menu_uname=menu_uname)
                extra_messages.append(brief_payload)
                self._delivered_initial_briefing.add((uid, bot.bot_id))

            kb = [
                [{"text": "📊 직전 발송 최신 시황 브리핑 보기", "callback_data": f"info:preview:{bot.bot_id}"}],
            ]
            if bot.bot_id == "brief_bot":
                # Opt-in only: existing users are never auto-enrolled into intraday watches.
                lines.append("🔔 <i>장중 급등락 알림은 <code>/watch</code>로 원하는 자산·조건을 직접 설정할 때만 발송됩니다.</i>")
                kb.append(list(BRIEF_WATCH_CTA_ROW))
            kb.append([{"text": f"❌ {bot.name} 구독 탈퇴(해지)", "callback_data": f"info:unsub:{bot.bot_id}"}])
            if menu_uname:
                kb.append([{"text": "🧭 통합 구독(다른 서비스 보기)", "url": f"https://t.me/{menu_uname}"}])
        else:
            # Type B (Target-Selection Bot, e.g. admission_bot, travel_bot):
            # Prompt target selection first -> once selected, user taps [직전 발송 정보 보기] button!
            cfg = self._get_target_selection_config(bot)
            lines.append("")
            lines.append(cfg["prompt"])
            lines.append("💡 <i>구독을 해지(탈퇴)하시려면 언제든 <code>/stop</code>을 입력하거나 아래 버튼을 눌러주세요.</i>")
            kb = self._build_target_selection_keyboard(bot, uid, menu_uname)

        if bot.bot_id == "brief_bot" and res["code"] == "ALREADY_SUBSCRIBED":
            # [BOT-STD-02] configured `/start` lands on brief_home (identical to `/menu`); the once-per-session
            # latest-briefing extra above is kept. A first `/start` (SUBSCRIBED) keeps the onboarding card.
            home = self._brief_home_payload(bot, uid, menu_uname, subscribed=True)
            return {
                "bot_id": bot.bot_id,
                "reply_html": self._enforce_tg01_limits(home["html"]),
                "inline_keyboard": home["inline_keyboard"],
                "extra_messages": extra_messages,
                "callback_toast": None,
                "result_code": res["code"],
                "screen": "brief_home",
                "user_profile": user,
            }

        return {
            "bot_id": bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": kb,
            "extra_messages": extra_messages,
            "callback_toast": "🎉 구독이 완료되었습니다!" if (cb and res["code"] == "SUBSCRIBED") else None,
            "result_code": res["code"],
            "user_profile": user,
        }

    def render_wip_response(
        self, bot: BotRecord, uid: str, menu_uname: str | None = None
    ) -> dict[str, Any]:
        """`BOT_WIP` notice for a WIP (서비스 준비 중) INFO bot: menu-bot URL button only, no `info:sub:` retry."""
        if menu_uname is None:
            menu_bot = self.engine.get_menu_bot()
            menu_uname = (menu_bot.telegram_username or "").lstrip("@").strip() if menu_bot else ""
        label = html.escape(f"{bot.icon_emoji} {bot.name}")
        lines = [
            html.escape(BOT_WIP_MESSAGE),
            TG_DIVIDER,
            f"<b>[{label}]</b>은(는) 아직 신규 구독을 받지 않습니다.",
            "👇 통합 구독에서 현재 이용 가능한 서비스를 확인해 주세요.",
        ]
        kb: list[list[dict[str, Any]]] = []
        if menu_uname:
            kb.append([{"text": "🧭 통합 구독으로 이동", "url": f"https://t.me/{menu_uname}"}])
        return {
            "bot_id": bot.bot_id,
            "reply_html": self._enforce_tg01_limits("\n".join(lines)),
            "inline_keyboard": kb,
            "callback_toast": BOT_WIP_MESSAGE,
            "show_alert": True,
            "result_code": BOT_WIP_CODE,
            "user_profile": None,
        }

    def render_locked_response(
        self, bot: BotRecord, uid: str, menu_uname: str | None = None
    ) -> dict[str, Any]:
        """Locked notice for an INFO bot the caller is not (or no longer) actively subscribed to."""
        if menu_uname is None:
            menu_bot = self.engine.get_menu_bot()
            menu_uname = (menu_bot.telegram_username or "").lstrip("@").strip() if menu_bot else ""
        label = html.escape(f"{bot.icon_emoji} {bot.name}")
        lines = [
            f"🔒 <b>[{label}] 구독 중인 서비스가 아닙니다</b>",
            TG_DIVIDER,
            "이 서비스의 브리핑·알림·메뉴는 <b>구독 중인 회원</b>만 이용할 수 있습니다.",
            "👇 통합 구독에서 신청하거나 아래 버튼으로 이 서비스를 다시 구독해 주세요.",
        ]
        kb: list[list[dict[str, Any]]] = []
        if menu_uname:
            kb.append([{"text": "🧭 통합 구독에서 신청하기", "url": f"https://t.me/{menu_uname}"}])
        kb.append([tg_btn("🔄 이 서비스 다시 구독하기", f"info:sub:{normalize_bot_id(bot.bot_id)}")])
        return {
            "bot_id": bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": kb,
            "callback_toast": LOCKED_CALLBACK_ALERT,
            "show_alert": True,
            "result_code": "NOT_SUBSCRIBED_LOCKED",
            "user_profile": None,
        }

    def _render_quota_exceeded_prompt(
        self,
        uid: str,
        current_bot: BotRecord,
        target_bot_info: dict[str, Any],
        res: dict[str, Any],
        prefix: str,
        toast: str | None = None,
    ) -> dict[str, Any]:
        tier_info = res["tier"]
        tier_icon = TIER_ICONS.get(tier_info["tier_code"], "⚪")
        active_subs = res.get("active_subscriptions", [])
        active_list_txt = ", ".join([f"<b>{html.escape(s['icon_emoji'] + ' ' + s['bot_name'])}</b>" for s in active_subs])
        target_label = f"{target_bot_info['icon_emoji']} {target_bot_info['name']}"

        lines = [
            "🚫 <b>[구독 가능 서비스 개수 초과 안내]</b>",
            "",
            f"회원님은 현재 {tier_icon} <b>{html.escape(tier_info['name'])}</b> 등급으로 동시에 최대 <b>{res['max_slots']}개</b>의 서비스만 사용할 수 있습니다.",
            f"📌 <b>현재 구독 중인 서비스 ({res['used_slots']}/{res['max_slots']}):</b> {active_list_txt}",
            "",
            f"<b>[{html.escape(target_label)}]</b>을 사용하시려면 기존에 구독 중인 서비스를 먼저 해지하셔야 합니다.",
            "👇 아래 버튼을 누르시면 <b>기존 구독 해지와 동시에 이 서비스로 즉시 전환</b>됩니다!",
        ]

        keyboard: list[list[dict[str, Any]]] = []
        for s in active_subs:
            keyboard.append(
                [tg_btn(_swap_button_text(s, target_bot_info), f"{prefix}:swap:{s['bot_id']}:{target_bot_info['bot_id']}")]
            )

        if prefix == "menu":
            keyboard.append([tg_btn(NAV_LIST, "menu:home")])
        else:
            menu_meta = res.get("menu_bot")
            if menu_meta and menu_meta.get("telegram_username"):
                keyboard.append(
                    [
                        {
                            "text": "🧭 통합 구독에서 전체·등급 확인",
                            "url": f"https://t.me/{menu_meta['telegram_username']}",
                        }
                    ]
                )

        user = self.engine.get_user_profile(uid)
        return {
            "bot_id": current_bot.bot_id,
            "reply_html": "\n".join(lines),
            "inline_keyboard": keyboard,
            "callback_toast": toast,
            "result_code": "QUOTA_EXCEEDED",
            "user_profile": user,
        }


DR_BOT_ALLOWLIST_ENV_VAR = "DR_BOT_ALLOWLIST"


def parse_dr_bot_allowlist(raw: str | None) -> tuple[str, ...] | None:
    """[DR] ``None`` -> start every active bot (unset / blank / ``*``); else ordered, de-duplicated bot_ids."""
    text = str(raw or "").strip()
    if not text or text == "*":
        return None
    out: list[str] = []
    for part in text.split(","):
        bid = part.strip()
        if bid and bid not in out:
            out.append(bid)
    if not out or "*" in out:
        return None
    return tuple(out)


def apply_dr_bot_allowlist(
    desired: dict[str, str],
    bots: list[dict[str, Any]],
    raw_allowlist: str | None,
) -> dict[str, str]:
    """Filters ``desired`` (active bot_id -> token) by ``DR_BOT_ALLOWLIST``. Unknown/inactive ids are logged only."""
    allow = parse_dr_bot_allowlist(raw_allowlist)
    if allow is None:
        return desired
    known = {str(b.get("bot_id")) for b in bots}
    for bid in allow:
        if bid not in known:
            logger.warning("[DR_BOT_ALLOWLIST] unknown bot_id ignored: %s", bid)
        elif bid not in desired:
            logger.warning("[DR_BOT_ALLOWLIST] inactive (or token-less) bot_id not started: %s", bid)
    return {bid: tok for bid, tok in desired.items() if bid in allow}


class DynamicBotManager:
    """Centralized Hot-Reloadable Asyncio Polling Manager for Menu & Info Bots."""

    def __init__(self, engine: SubscriptionEngine, router: MultiBotInteractionRouter | None = None):
        self.engine = engine
        self.router = router or MultiBotInteractionRouter(engine)
        self._tasks: dict[str, tuple[str, asyncio.Task]] = {}  # bot_id -> (token, task)
        self._running = False
        self._kids_timer_task: asyncio.Task | None = None
        self._kids_timer_token: str = ""
        self._kids_timer_startup_cutoff: str | None = None
        # bot_id -> (token, transport): one keep-alive transport per (bot_id, token) across poll iterations.
        self._transports: dict[str, tuple[str, TelegramBotTransport]] = {}
        self._transports_lock = threading.Lock()
        # Per-bot polling lock: never two concurrent `sync_bot_updates_once()` on the same bot_id.
        self._poll_locks: dict[str, threading.Lock] = {}
        self._poll_locks_guard = threading.Lock()
        # Worker pools (lazy). Callback lanes run on `_worker_pool`; acks on the bounded `_ack_pool`.
        self._pools_lock = threading.Lock()
        self._worker_pool: ThreadPoolExecutor | None = None
        self._ack_pool: ThreadPoolExecutor | None = None
        # Dedicated long-poll pool: every bot blocks ~25s in getUpdates, so the loop's default executor
        # (min(32, cpu+4) = 6 on a 2-vCPU VM) would starve the 7th+ bot. Never shared with other work.
        self._poll_pool: ThreadPoolExecutor | None = None
        self._ack_slots = threading.BoundedSemaphore(self.ACK_POOL_CAPACITY)
        # bot_ids whose `getUpdates(offset=-1)` backlog prime already ran (idle bots never re-prime per poll).
        self._offset_primed: set[str] = set()
        # (db class, normalized physical path) -> domain DB wrapper (schema/DDL runs once per process).
        self._domain_dbs: dict[tuple[Any, str], Any] = {}
        # Seed-once registry: (bot_id, normalized db path) whose fixtures were already seeded.
        self._seeded: set[tuple[str, str]] = set()
        self._seed_lock = threading.Lock()
        self._domain_lock = threading.RLock()  # lazily-shared domain objects (travel handler / travel DB)
        # Offset bookkeeping for parallel batches.
        self._completed_ahead: dict[str, set[int]] = {}  # bot_id -> update_ids done above the committed offset
        self._update_failures: dict[tuple[str, int], int] = {}  # (bot_id, update_id) -> failed attempts
        self._answered_cq: "OrderedDict[str, None]" = OrderedDict()  # recently acked callback ids (replays)
        self._answered_cq_lock = threading.Lock()

    # Bounded pools: ack pool saturation -> the ack runs inline BEFORE any DB/render work ([TG-04]).
    CALLBACK_WORKERS = 8
    ACK_WORKERS = 4
    POLL_WORKERS = 16  # >= active bots (7 today) with headroom; long-poll threads are mostly idle-waiting
    ACK_POOL_CAPACITY = 16  # in-flight + queued acks
    ACK_WAIT_SEC = 10.0
    MAX_UPDATE_ATTEMPTS = 3  # a deterministically failing update is quarantined after this many tries
    ANSWERED_CQ_MEMORY = 2048

    # ------------------------------------------------------------------
    # Pools / locks / seeds
    # ------------------------------------------------------------------
    def _poll_lock_for(self, bot_id: str) -> threading.Lock:
        with self._poll_locks_guard:
            lock = self._poll_locks.get(bot_id)
            if lock is None:
                lock = self._poll_locks[bot_id] = threading.Lock()
            return lock

    def _get_worker_pool(self) -> ThreadPoolExecutor:
        with self._pools_lock:
            if self._worker_pool is None:
                self._worker_pool = ThreadPoolExecutor(max_workers=self.CALLBACK_WORKERS, thread_name_prefix="tg-lane")
            return self._worker_pool

    def _get_ack_pool(self) -> ThreadPoolExecutor:
        with self._pools_lock:
            if self._ack_pool is None:
                self._ack_pool = ThreadPoolExecutor(max_workers=self.ACK_WORKERS, thread_name_prefix="tg-ack")
            return self._ack_pool

    def _get_poll_pool(self) -> ThreadPoolExecutor:
        with self._pools_lock:
            if self._poll_pool is None:
                self._poll_pool = ThreadPoolExecutor(max_workers=self.POLL_WORKERS, thread_name_prefix="tg-poll")
            return self._poll_pool

    def _offload_ack(self, send) -> Any:
        """Hands `send` to the bounded ack pool; returns its Future, or None when saturated/closed so the
        caller acknowledges inline (still before DB/render work)."""
        if not self._ack_slots.acquire(blocking=False):
            return None

        def _run() -> None:
            try:
                send()
            finally:
                self._ack_slots.release()

        try:
            return self._get_ack_pool().submit(_run)
        except RuntimeError:  # pool shut down
            self._ack_slots.release()
            return None

    def _shutdown_pools(self) -> None:
        """Releases the long-poll pool (poll tasks are already cancelled; an in-flight getUpdates is not
        waited for), then drains lane workers (they may still enqueue acks), then the ack pool."""
        with self._pools_lock:
            poll, self._poll_pool = self._poll_pool, None
        if poll is not None:
            poll.shutdown(wait=False, cancel_futures=True)
        with self._pools_lock:
            worker, self._worker_pool = self._worker_pool, None
        if worker is not None:
            worker.shutdown(wait=True)
        with self._pools_lock:
            ack, self._ack_pool = self._ack_pool, None
        if ack is not None:
            ack.shutdown(wait=True)

    @staticmethod
    def _normalize_db_path(db_path: Any) -> str:
        raw = str(db_path or ":memory:")
        if raw == ":memory:":
            return raw
        return os.path.normcase(os.path.abspath(raw))

    def _seed_once(self, bot_id: str, db_path: Any, seed_fn, epoch: str = "") -> bool:
        """Runs `seed_fn()` once per (bot_id, normalized db path[, epoch]). `:memory:` databases are always
        fresh instances, so they are seeded every time. `epoch` (e.g. today's date) re-arms date-relative
        seeds in the 24/7 process. Returns True when the seed actually ran."""
        norm = self._normalize_db_path(db_path)
        if norm == ":memory:":
            seed_fn()
            return True
        key = (bot_id, f"{norm}|{epoch}" if epoch else norm)
        if key in self._seeded:
            return False
        with self._seed_lock:
            if key in self._seeded:
                return False
            seed_fn()
            self._seeded.add(key)
        return True

    def _domain_db(self, cls: Any, db_path: Any, factory=None) -> tuple[Any, bool]:
        """Returns `(db, cached)`. Physical-path wrappers that open an independent connection per call
        (`PortalDatabase` / `AdmissionDatabase` / `YoloDatabase`) are built once per (class, normalized path),
        so `CREATE TABLE IF NOT EXISTS` / `PRAGMA table_info` / default seeding no longer run on every click.
        `:memory:` wrappers are never cached (each call stays a fresh, isolated instance); a cached wrapper
        whose file disappeared is rebuilt so its schema is recreated."""
        build = factory or (lambda: cls(db_path))
        norm = self._normalize_db_path(db_path)
        if norm == ":memory:":
            return build(), False
        key = (cls, norm)
        with self._domain_lock:
            db = self._domain_dbs.get(key)
            if db is not None and os.path.exists(norm):
                return db, True
            db = build()
            self._domain_dbs[key] = db
        return db, True

    def _remember_answered(self, cq_id: str) -> None:
        with self._answered_cq_lock:
            self._answered_cq[cq_id] = None
            self._answered_cq.move_to_end(cq_id)
            while len(self._answered_cq) > self.ANSWERED_CQ_MEMORY:
                self._answered_cq.popitem(last=False)

    def _was_answered(self, cq_id: str) -> bool:
        with self._answered_cq_lock:
            return cq_id in self._answered_cq

    def _transport_for(self, bot_id: str, token: str, opener=None) -> TelegramBotTransport:
        """Reused per-(bot_id, token) transport; an injected `opener` (tests/tools) gets a fresh one-off
        transport so the injected path is never cached. A token change closes the previous transport."""
        if opener is not None:
            return TelegramBotTransport(token, opener=opener)
        tok = (token or "").strip()
        stale: TelegramBotTransport | None = None
        with self._transports_lock:
            cur = self._transports.get(bot_id)
            if cur is not None and cur[0] == tok and not cur[1]._closed:
                return cur[1]
            if cur is not None:
                stale = cur[1]
            transport = TelegramBotTransport(tok)
            self._transports[bot_id] = (tok, transport)
        if stale is not None:
            stale.close()
        return transport

    def _close_transports(self, keep: dict[str, str] | None = None) -> None:
        """Closes cached transports whose bot is gone / token changed (`keep` = bot_id -> token), or all."""
        to_close: list[TelegramBotTransport] = []
        with self._transports_lock:
            for bid in list(self._transports):
                tok, transport = self._transports[bid]
                if keep is None or keep.get(bid) != tok:
                    to_close.append(transport)
                    self._transports.pop(bid, None)
                    self._offset_primed.discard(bid)  # new token / re-activated bot -> prime its backlog again
            if keep is not None:
                for bid in list(self._offset_primed):
                    if bid not in keep:
                        self._offset_primed.discard(bid)
            else:
                self._offset_primed.clear()
        for transport in to_close:
            transport.close()

    def get_worker_statuses(self) -> dict[str, dict[str, Any]]:
        statuses: dict[str, dict[str, Any]] = {}
        for bid, (_, task) in self._tasks.items():
            statuses[bid] = {
                "worker_running": not task.done(),
            }
        return statuses

    def _dispatch_portal_menu_update(self, bot_token: str, item: dict[str, Any]) -> tuple[bool, str]:
        """Dispatches update to portal_hub's full-featured interactive engine."""
        try:
            from portal_hub import PortalDatabase, TelegramPortalClient, handle_callback_query
            from portal_hub.interactive import (
                USER_STATES,
                send_admin_new_user_alert,
                render_main_menu,
                render_subscription_view,
                render_category_home_view,
                render_tier_benefits_view,
            )
            from portal_bot_runner import (
                MENU_START_COMMANDS,
                MENU_SUBS_COMMANDS,
                MENU_CAT_COMMANDS,
                MENU_TIER_COMMANDS,
                MENU_HELP_COMMANDS,
                MENU_SUPPORT_COMMANDS,
                match_menu_action,
            )
        except ImportError:
            return False, "portal_hub_not_available"

        portal_client = TelegramPortalClient(bot_token)
        try:
            from portal_hub.db import DEFAULT_DB_PATH as _portal_db_path
        except ImportError:
            _portal_db_path = ":memory:"  # unknown default -> never cached
        portal_db, _ = self._domain_db(PortalDatabase, _portal_db_path)

        if "callback_query" in item:
            cq = item["callback_query"]
            handle_callback_query(cq, portal_db, portal_client)
            return True, "portal_callback_handled"

        if "message" in item:
            msg = item["message"]
            chat = msg.get("chat", {}) or {}
            chat_id = chat.get("id")
            text = (msg.get("text") or "").strip()
            user_info = msg.get("from", {}) or chat
            user_id = user_info.get("id", chat_id)
            if not chat_id or not text:
                return True, "empty_message"

            user = portal_db.get_or_create_user(
                user_id=user_id,
                chat_id=chat_id,
                username=user_info.get("username"),
                first_name=user_info.get("first_name"),
                last_name=user_info.get("last_name"),
            )
            if getattr(user, "is_new", False) is True:
                send_admin_new_user_alert(portal_client, user)

            action = match_menu_action(text)
            is_menu_action = action is not None

            if USER_STATES.get(user_id) == "AWAITING_INQUIRY":
                if not is_menu_action:
                    USER_STATES.pop(user_id, None)
                    admin_chat = os.environ.get("PORTAL_TELEGRAM_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    u_name = html.escape(user.first_name or user.username or "회원")
                    u_handle = f"@{user.username}" if user.username else "없음"

                    if admin_chat:
                        admin_forward = (
                            f"📩 <b>[1:1 고객 문의 접수]</b>\n"
                            f"{TG_DIVIDER}\n"
                            f"• 문의자: <b>{u_name}</b> (ID: <code>{user_id}</code>)\n"
                            f"• 핸들: {u_handle}\n"
                            f"• 회원 등급: {user.tier.display_name}\n"
                            f"• 접수 시각: <code>{now_str}</code>\n"
                            f"{TG_DIVIDER}\n"
                            f"<b>【문의 내용】</b>\n"
                            f"<i>{html.escape(text)}</i>\n"
                            f"{TG_DIVIDER}"
                        )
                        try:
                            portal_client.send_message(admin_chat, admin_forward)
                        except Exception:
                            pass

                    ack_text = (
                        f"✅ <b>문의사항이 운영팀에 정상 전달되었습니다!</b>\n"
                        f"{TG_DIVIDER}\n"
                        f"작성하신 내용:\n"
                        f"<i>\"{html.escape(text)}\"</i>\n\n"
                        f"운영팀에서 확인 후 빠르게 조치 및 안내해 드리겠습니다. 감사합니다. 🙏"
                    )
                    portal_client.send_message(
                        chat_id, ack_text,
                        reply_markup={"inline_keyboard": [[{"text": NAV_HOME, "callback_data": "nav:main"}]]}
                    )
                    return True, "inquiry_forwarded"
                else:
                    USER_STATES.pop(user_id, None)

            # Auto-register official bot commands menu (blue [/] button)
            if not getattr(self, "_menu_commands_registered", False):
                try:
                    portal_client.set_my_commands([dict(c) for c in OFFICIAL_BOT_COMMANDS["menu_bot"]])
                    self._menu_commands_registered = True
                except Exception as exc:
                    logger.debug("set_my_commands fallback: %s", exc)

            if action == "START":
                from portal_hub.interactive import build_remove_reply_keyboard
                from portal_bot_runner import render_start_or_home
                try:
                    portal_client.send_message(chat_id, "🏠 메인 메뉴를 불러옵니다.", reply_markup=build_remove_reply_keyboard())
                except Exception:
                    pass
                subs = portal_db.get_user_subscriptions(user_id)
                # `/start` first visit -> onboarding; `/menu` & re-visits -> Home (render_main_menu)
                t_out, m_out = render_start_or_home(text, user, subs)
                # Group A `/start from_ch_*`: escaped context banner + one-tap `info:sub:<bot_id>` (quota-aware).
                portal_start_ctx = self._resolve_group_a_start_context(text, None)
                if portal_start_ctx is not None:
                    from portal_hub.interactive import apply_group_a_start_context
                    t_out, m_out = apply_group_a_start_context(portal_start_ctx, t_out, m_out, subs)
            elif action == "SETTINGS":
                from portal_hub.interactive import render_settings_view
                subs = portal_db.get_user_subscriptions(user_id)
                t_out, m_out = render_settings_view(user, subs)
            elif action == "SUBS":
                subs = portal_db.get_user_subscriptions(user_id)
                t_out, m_out = render_subscription_view(user, subs)
            elif action == "CAT":
                from portal_hub.interactive import render_catalog_all_view
                subs = portal_db.get_user_subscriptions(user_id)
                t_out, m_out = render_catalog_all_view(user, subs)
            elif action == "TIER":
                t_out, m_out = render_tier_benefits_view(user)
            elif action == "SUPPORT":
                from portal_hub.interactive import render_support_center_view
                t_out, m_out = render_support_center_view(user)
            elif action == "HELP":
                from portal_hub.interactive import render_help_view
                t_out, m_out = render_help_view()
            else:
                from portal_hub.interactive import render_search_results_view
                clean_text = text.lower()
                matched_bots = portal_db.search_bots(clean_text)
                subs = portal_db.get_user_subscriptions(user_id)
                t_out, m_out = render_search_results_view(text, matched_bots, user, subs)

            portal_client.send_message(chat_id, t_out, reply_markup=m_out)
            return True, "portal_message_handled"

        return False, "unsupported_update_type"

    def _dispatch_travel_bot_update(
        self, bot_token: str, item: dict[str, Any], start_context: Any = None
    ) -> tuple[bool, str]:
        """Dispatches update to travel_brief's interactive on-demand handler."""
        try:
            from travel_brief.interactive import TravelInteractiveHandler, dispatch_travel_update
        except ImportError:
            return False, "travel_interactive_not_available"

        is_testing = os.environ.get("PYTEST_CURRENT_TEST") is not None
        live_flag = (not is_testing) and (os.environ.get("TRAVEL_LIVE_NAVER", "1").strip() != "0")
        with self._domain_lock:  # parallel lanes: build the shared handler exactly once
            handler = getattr(self, "_travel_handler", None)
            travel_db = self._get_travel_db()
            if handler is None or getattr(handler, "bot_token", "") != bot_token or getattr(handler, "db", None) is not travel_db:
                from travel_brief.flight_engine import FlightEngine
                handler = TravelInteractiveHandler(
                    bot_token=bot_token, engine=FlightEngine(live_naver=live_flag), db=travel_db
                )
                self._travel_handler = handler

        # Same single entry as `travel_bot_runner --poll` (handler.handle_text_message / handle_callback_query).
        # /stop is delegated back (handled=False) so the router performs the real unsubscribe; the travel
        # recipient topic + every price watch is deactivated first (never revived by /start).
        travel_kwargs: dict[str, Any] = {"start_context": start_context} if start_context is not None else {}
        handled, reason = dispatch_travel_update(
            handler, item, on_subscribe=self._travel_subscribe_hook, **travel_kwargs
        )
        if not handled:
            stop_chat = None
            if reason == "travel_stop_delegated":
                stop_chat = parse_travel_text_chat(item)
            elif reason == "not_travel_callback":
                cq = item.get("callback_query") or {}
                if str(cq.get("data") or "") == "info:unsub:travel_bot":
                    msg = cq.get("message", {}) or {}
                    chat = msg.get("chat", {}) or cq.get("from", {}) or {}
                    stop_chat = str(chat.get("id") or "")
            if stop_chat:
                self._deactivate_travel_for_stop(stop_chat, recipient=True)
        return handled, reason

    def _brief_subscription_active(self, uid: str) -> bool:
        """Fail-closed: ACTIVE user + ACTIVE brief_bot subscription; unknown / DB error -> False."""
        try:
            return bool(self.engine.is_user_subscribed(str(uid), "brief_bot"))
        except Exception:
            return False

    def _resolve_group_a_start_context(self, text: str | None, target_bot_id: str | None) -> Any:
        """Group A `/start from_ch_*` context (funnel attributed at most once per call); None for anything else.
        `target_bot_id=None` (portal) accepts any Group A payload; otherwise the payload must target that bot.
        Fail-open: never raises, never creates `channel_hub.sqlite3`."""
        if not text or not str(text).lstrip().lower().startswith("/start"):
            return None
        try:
            from market_brief.deep_link import (
                parse_start_command,
                resolve_group_a_context,
                resolve_start_context_for_bot,
            )

            db_path = getattr(self, "channel_hub_db_path", None)
            if target_bot_id is None:
                parsed = parse_start_command(text)
                if parsed is None or not parsed.is_valid_payload:
                    return None
                return resolve_group_a_context(parsed, db_path=db_path)
            return resolve_start_context_for_bot(text, target_bot_id, db_path=db_path)
        except Exception as exc:
            logger.warning("Group A start context skipped: %s", type(exc).__name__)
            return None

    def _inbound_start_context(self, bot: BotRecord, item: dict[str, Any]) -> Any:
        """Resolves the Group A context ONCE for an inbound private `/start <payload>` message on an INFO bot."""
        if bot.bot_type != BotType.INFO.value or "message" not in item:
            return None
        msg = item.get("message") or {}
        if (msg.get("chat") or {}).get("type", "private") != "private":
            return None
        return self._resolve_group_a_start_context(str(msg.get("text") or ""), bot.bot_id)

    @staticmethod
    def _extract_update_context(item: dict[str, Any]) -> dict[str, Any] | None:
        """Caller identity + payload of a callback / message update (None for other update types)."""
        if "callback_query" in item:
            cq = item["callback_query"] or {}
            sender = cq.get("from", {}) or {}
            msg = cq.get("message", {}) or {}
            chat = msg.get("chat", {}) or sender
            chat_id = str(chat.get("id") or sender.get("id") or "")
            return {
                "kind": "callback",
                "uid": str(sender.get("id") or chat_id),
                "chat_id": chat_id,
                "chat_type": chat.get("type", "private"),
                "cq_id": str(cq.get("id", "")),
                "msg_id": int(msg.get("message_id") or 0),
                "cb_data": str(cq.get("data") or ""),
                "text": "",
                "full_name": " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])).strip(),
                "username": sender.get("username") or "",
            }
        if "message" in item:
            msg = item["message"] or {}
            chat = msg.get("chat", {}) or {}
            sender = msg.get("from", {}) or chat
            chat_id = str(chat.get("id") or "")
            full_name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])).strip()
            return {
                "kind": "message",
                "uid": str(sender.get("id") or chat_id),
                "chat_id": chat_id,
                "chat_type": chat.get("type", "private"),
                "cq_id": "",
                "msg_id": int(msg.get("message_id") or 0),
                "cb_data": "",
                "text": (msg.get("text") or "").strip(),
                "full_name": full_name or (chat.get("first_name") or ""),
                "username": sender.get("username") or chat.get("username") or "",
            }
        return None

    def _send_router_output(self, transport: "TelegramBotTransport", chat_id: str, out: dict[str, Any]) -> None:
        transport.send_html(chat_id, out["reply_html"], out.get("inline_keyboard"))
        for extra in out.get("extra_messages") or []:
            if extra.get("html"):
                transport.send_html(chat_id, extra["html"], extra.get("inline_keyboard"))

    def _enforce_info_access_gate(
        self, bot: BotRecord, transport: "TelegramBotTransport", item: dict[str, Any], start_context: Any = None
    ) -> dict[str, Any] | None:
        """[Subscription Access Gate] Runs BEFORE `mbw:` and every domain dispatcher on INFO bots.
        Returns None to continue normal routing (subscribed caller, `gate:` callback, other update types),
        or an event dict when the update was fully handled here (un-subscribed caller)."""
        ctx = self._extract_update_context(item)
        if ctx is None:
            return None
        access = classify_info_access(ctx["text"], ctx["cb_data"])
        is_callback = ctx["kind"] == "callback"
        if (
            access != "STOP"
            and is_wip_bot_id(bot.bot_id)
            and not (ctx["uid"] and self.engine.is_user_subscribed(ctx["uid"], bot.bot_id))
        ):
            # [WIP Bot Gate] answerCallbackQuery FIRST ([TG-04]), then the WIP card; never reaches a domain dispatcher.
            if is_callback and ctx["cq_id"]:
                transport.answer_callback(ctx["cq_id"], text=BOT_WIP_MESSAGE, show_alert=True)
            chat_id = ctx["chat_id"]
            if not chat_id or (not is_callback and (ctx["chat_type"] != "private" or not ctx["text"])):
                return {"user_id": chat_id, "type": "wip", "code": "BOT_WIP_SILENT"}
            out = self.router.render_wip_response(bot, ctx["uid"])
            transport.send_html(chat_id, out["reply_html"], out.get("inline_keyboard"))
            return {"user_id": chat_id, "type": "wip", "code": out["result_code"]}
        if access == "GATE":
            return None  # link gate; its CANCEL branch re-checks the subscription
        if ctx["uid"] and self.engine.is_user_subscribed(ctx["uid"], bot.bot_id):
            return None

        chat_id = ctx["chat_id"]
        is_callback = ctx["kind"] == "callback"
        # brief_bot `/menu`·`/settings`·`/help` (+ their nav buttons) render read-only guest screens instead of the
        # generic locked card; the router never subscribes on them.
        public_screen = brief_public_screen(bot.bot_id, ctx["text"], ctx["cb_data"]) is not None
        if access in ("STOP", "SUBSCRIBE") or public_screen:
            # Route straight to the platform router: skips domain onboarding so QUOTA_EXCEEDED shows the swap prompt.
            if not chat_id or (not is_callback and (ctx["chat_type"] != "private" or not ctx["text"])):
                return {"user_id": chat_id, "type": "gate_skipped", "code": "IGNORED"}
            if is_callback and ctx["cq_id"]:
                transport.answer_callback(ctx["cq_id"], text=self.router.get_quick_callback_toast(ctx["cb_data"]))
            if access == "STOP" and bot.bot_id == "travel_bot":
                self._deactivate_travel_for_stop(chat_id, recipient=True)
            route_kwargs: dict[str, Any] = {}
            if start_context is not None and not is_callback:
                route_kwargs["start_context"] = start_context  # single attempt_subscribe; banner prepended
            out = self.router.handle_interaction(
                bot_id=bot.bot_id,
                telegram_user_id=chat_id,
                full_name=ctx["full_name"],
                username=ctx["username"],
                text=None if is_callback else ctx["text"],
                callback_data=ctx["cb_data"] if is_callback else None,
                **route_kwargs,
            )
            self._send_router_output(transport, chat_id, out)
            return {"user_id": chat_id, "type": "callback" if is_callback else "message", "code": out["result_code"]}

        # BLOCK: answerCallbackQuery FIRST ([TG-04]), then the locked card.
        if is_callback and ctx["cq_id"]:
            transport.answer_callback(ctx["cq_id"], text=LOCKED_CALLBACK_ALERT, show_alert=True)
        if not chat_id or (not is_callback and (ctx["chat_type"] != "private" or not ctx["text"])):
            return {"user_id": chat_id, "type": "locked", "code": "NOT_SUBSCRIBED_SILENT"}
        out = self.router.render_locked_response(bot, ctx["uid"])
        transport.send_html(chat_id, out["reply_html"], out.get("inline_keyboard"))
        return {"user_id": chat_id, "type": "locked", "code": out["result_code"]}

    def _dispatch_brief_watch_callback(self, transport: "TelegramBotTransport", cq: dict[str, Any]) -> str:
        """`mbw:*` on brief_bot: answerCallbackQuery FIRST, private chat only, caller `from.id` owns the chat."""
        cq_id = str(cq.get("id", ""))
        cb_data = str(cq.get("data") or "")
        if cq_id:
            transport.answer_callback(cq_id, text=self.router.get_quick_callback_toast(cb_data))
        sender = cq.get("from", {}) or {}
        msg = cq.get("message", {}) or {}
        chat = msg.get("chat", {}) or {}
        from_id = str(sender.get("id") or "")
        chat_id = str(chat.get("id") or "")
        if not from_id or chat.get("type", "private") != "private" or chat_id != from_id:
            logger.info("[brief_bot] rejected mbw callback outside caller's private chat (from=%s chat=%s)", from_id, chat_id)
            return "WATCH_REJECTED_NON_PRIVATE"
        if len(cb_data.encode("utf-8")) > 64 or not cb_data.isascii():
            return "WATCH_REJECTED_BAD_CALLBACK"
        out = self.router.handle_market_watch(from_id, chat_id, callback_data=cb_data)
        msg_id = msg.get("message_id")
        if msg_id:
            transport.edit_message_text(chat_id, int(msg_id), out["reply_html"], out.get("inline_keyboard"))
        else:
            transport.send_html(chat_id, out["reply_html"], out.get("inline_keyboard"))
        return out["result_code"]

    def _travel_subscribe_hook(self, chat_id: str, sender_name: str = "") -> None:
        """Direct /start (or first use) on travel_bot re-activates `subscriptions` + TRAVEL recipient via the
        tier-quota-aware engine. Previously deactivated price watches stay inactive."""
        engine = getattr(self, "engine", None)
        if engine is None or not hasattr(engine, "attempt_subscribe"):
            return
        try:
            res = engine.attempt_subscribe(str(chat_id), "travel_bot", full_name=sender_name or "")
            if not (res or {}).get("success"):
                logger.warning("travel_bot re-subscribe not applied for %s: %s", chat_id, (res or {}).get("code"))
        except Exception as exc:
            logger.warning("travel_bot re-subscribe failed for %s: %s", chat_id, exc)

    def _get_travel_db(self):
        """Travel watch tables live in the shared platform DB (same file as `subscriptions` / `recipients`)."""
        from travel_brief.storage.db import TravelBriefDatabase

        base_path = str(getattr(self.engine.db, "db_path", None) or ":memory:")
        with self._domain_lock:
            travel_db = getattr(self, "_travel_db", None)
            if travel_db is None or getattr(travel_db, "db_path", None) != base_path:
                travel_db = TravelBriefDatabase(db_path=base_path)
                self._travel_db = travel_db
        return travel_db

    def _deactivate_travel_for_stop(self, chat_id: str, recipient: bool = True) -> None:
        try:
            travel_db = self._get_travel_db()
            if recipient:
                res = travel_db.deactivate_recipient_and_watches(chat_id, reason="TRAVEL_STOP")
                logger.info("[travel_bot] /stop deactivated travel recipient/watches for %s: %s", chat_id, res)
            else:
                n = travel_db.deactivate_all_watches_for_chat(chat_id)
                logger.info("[travel_bot] menu unsubscribe deactivated %d watches for %s", n, chat_id)
        except Exception as exc:
            logger.warning("[travel_bot] watch deactivation failed for %s: %s", chat_id, exc)

    def _dispatch_admission_bot_update(self, bot_token: str, item: dict[str, Any], opener=None) -> tuple[bool, str]:
        """Dispatches domain-specific admission callbacks and messages to AdmissionInteractiveBot."""
        try:
            from admission_brief.channels.telegram import TelegramChannel as AdmTelegramChannel
            from admission_brief.interactive_bot import AdmissionInteractiveBot
            from admission_brief.storage.db import AdmissionDatabase
        except ImportError:
            return False, "admission_interactive_not_available"

        adm_db_path = getattr(self.engine.db, "db_path", None) or ":memory:"
        adm_db, _ = self._domain_db(
            AdmissionDatabase, adm_db_path, factory=lambda: AdmissionDatabase(db_path=str(adm_db_path))
        )

        if "callback_query" in item:
            cq = item["callback_query"]
            cb_data = str(cq.get("data") or "")
            if cb_data.startswith(("adm:", "grade:", "region:", "menu:", "info:retarget")):
                adm_channel = AdmTelegramChannel(bot_token=bot_token, opener=opener)
                adm_bot = AdmissionInteractiveBot(channel=adm_channel, db=adm_db)
                adm_bot.handle_update(item)
                return True, "admission_callback_handled"

        if "message" in item:
            msg = item["message"]
            text = (msg.get("text") or "").strip()
            if text in {"/stop", "구독해지", "해지"}:
                return False, "stop_to_manager"
            if text:
                adm_channel = AdmTelegramChannel(bot_token=bot_token, opener=opener)
                adm_bot = AdmissionInteractiveBot(channel=adm_channel, db=adm_db)
                adm_bot.handle_update(item)
                return True, "admission_message_handled"

        return False, "not_admission_event"

    def _dispatch_silver_bot_update(self, bot_token: str, item: dict[str, Any], opener=None) -> tuple[bool, str]:
        """Dispatches domain-specific SilverCare callbacks (`SC:`) and commands to SilverCareInteractiveBot."""
        try:
            from pathlib import Path
            from silver_care.channels.telegram import SilverTelegramChannel
            from silver_care.fixtures.seed_benefits import SEED_BENEFITS
            from silver_care.interactive import SilverCareInteractiveBot
            from silver_care.storage.db import SilverCareDatabase
        except ImportError:
            return False, "silver_interactive_not_available"

        base_path = getattr(self.engine.db, "db_path", None)
        sc_db_path = ":memory:" if (not base_path or str(base_path) == ":memory:") else str(Path(str(base_path)).with_name("silver_care.sqlite3"))
        sc_db = SilverCareDatabase(sc_db_path)
        try:
            def _seed_silver() -> None:
                if sc_db.count_benefits() == 0:
                    sc_db.upsert_benefits(SEED_BENEFITS)

            self._seed_once("silver_bot", sc_db_path, _seed_silver)

            if "callback_query" in item:
                cq = item["callback_query"]
                cb_data = str(cq.get("data") or "")
                if cb_data.startswith("SC:"):
                    sc_channel = SilverTelegramChannel(bot_token=bot_token, opener=opener)
                    sc_bot = SilverCareInteractiveBot(channel=sc_channel, db=sc_db)
                    sc_bot.handle_update(item)
                    return True, "silver_callback_handled"
                return False, "not_silver_domain_callback"

            if "message" in item:
                msg = item["message"]
                text = (msg.get("text") or "").strip()
                chat_id_raw = (msg.get("chat") or {}).get("id")
                cmd = text.split()[0].lower().split("@")[0] if text else ""
                draft = sc_db.get_draft(int(chat_id_raw)) if str(chat_id_raw or "").lstrip("-").isdigit() else {}
                if cmd in SILVER_DISPATCH_COMMANDS or (draft.get("step") == "sigungu" and text and not text.startswith("/")):
                    sc_channel = SilverTelegramChannel(bot_token=bot_token, opener=opener)
                    sc_bot = SilverCareInteractiveBot(channel=sc_channel, db=sc_db)
                    sc_bot.handle_update(item)
                    return True, "silver_message_handled"
            return False, "not_silver_interactive_event"
        finally:
            if sc_db_path != ":memory:":
                sc_db.close()

    def _dispatch_kids_bot_update(self, bot_token: str, item: dict[str, Any], opener=None) -> tuple[bool, str]:
        """Dispatches domain-specific Kids Compass callbacks (`k:`) and commands to KidsCompassInteractiveBot."""
        try:
            from pathlib import Path
            from kids_compass.channels.telegram import KidsTelegramChannel
            from kids_compass.collector import seed_all
            from kids_compass.interactive_bot import KidsCompassInteractiveBot
            from kids_compass.storage.db import KidsCompassDatabase, resolve_kids_db_path
        except ImportError:
            return False, "kids_interactive_not_available"

        base_path = getattr(self.engine.db, "db_path", None)
        kc_db_path = resolve_kids_db_path(base_path) if base_path else ":memory:"
        kc_db = KidsCompassDatabase(kc_db_path)
        try:
            # booking events are relative to today -> re-seed once per day (not once per update)
            from datetime import date as _date
            from kids_compass.food_safety import FOOD_CATALOG_VERSION, FOOD_ITEMS
            catalog_epoch = f"{_date.today().isoformat()}|{FOOD_CATALOG_VERSION}|{len(FOOD_ITEMS)}"
            self._seed_once("kids_bot", kc_db_path, lambda: seed_all(kc_db), epoch=catalog_epoch)
            if "callback_query" in item:
                cq = item["callback_query"]
                cb_data = str(cq.get("data") or "")
                if cb_data.startswith("k:"):
                    kc_channel = KidsTelegramChannel(bot_token=bot_token, opener=opener)
                    kc_bot = KidsCompassInteractiveBot(channel=kc_channel, db=kc_db)
                    kc_bot.handle_update(item)
                    return True, "kids_callback_handled"
                return False, "not_kids_domain_callback"

            if "message" in item:
                msg = item["message"]
                text = (msg.get("text") or "").strip()
                chat_id = (msg.get("chat") or {}).get("id")
                cmd = text.split()[0].lower().split("@")[0] if text else ""
                if cmd in ("/start", "/menu") and chat_id is not None:
                    is_active = self.engine.is_user_subscribed(str(chat_id), "kids_bot")
                    if is_active or kc_db.has_active_profile(chat_id):
                        kc_channel = KidsTelegramChannel(bot_token=bot_token, opener=opener)
                        kc_bot = KidsCompassInteractiveBot(channel=kc_channel, db=kc_db)
                        kc_bot.handle_update(item)
                        return True, "kids_home_handled"
                if cmd in KIDS_DISPATCH_COMMANDS:
                    kc_channel = KidsTelegramChannel(bot_token=bot_token, opener=opener)
                    kc_bot = KidsCompassInteractiveBot(channel=kc_channel, db=kc_db)
                    kc_bot.handle_update(item)
                    return True, "kids_message_handled"
                # Conversational onboarding: plain-text replies while a flow is open.
                chat_id = (msg.get("chat") or {}).get("id")
                if chat_id and text and not text.startswith("/"):
                    try:
                        state = kc_db.get_onboarding_state(chat_id)
                    except Exception:  # noqa: BLE001 - missing table/corrupt row must not break routing
                        logger.exception("Kids onboarding state lookup failed")
                        state = None
                    if state is not None:
                        kc_channel = KidsTelegramChannel(bot_token=bot_token, opener=opener)
                        kc_bot = KidsCompassInteractiveBot(channel=kc_channel, db=kc_db)
                        kc_bot.handle_update(item)
                        return True, "kids_onboarding_message_handled"
            return False, "not_kids_interactive_event"
        finally:
            if kc_db_path != ":memory:":
                kc_db.close()

    def _build_yolo_interactive_bot(self, bot_cls: Any, yolo_db: Any, yolo_channel: Any) -> Any:
        """YoloInteractiveBot wired to the platform SSOT (router target cache + subscription engine)."""

        def _on_archetype_changed(cid: str, arc: Any) -> None:
            user_targets = getattr(self.router, "_user_targets", None)
            if isinstance(user_targets, dict):
                user_targets[(str(cid), "yolo_bot")] = getattr(arc, "value", str(arc))

        def _on_unsubscribe(cid: str) -> bool:
            try:
                res = self.engine.unsubscribe_bot(str(cid), "yolo_bot", actor="USER", reason="YOLO_MENU_UNSUB")
            except Exception as exc:
                logger.warning("yolo_bot platform unsubscribe failed for %s: %s", cid, exc)
                return False
            return bool(res.get("success")) or res.get("code") == "NOT_SUBSCRIBED"

        return bot_cls(
            db=yolo_db,
            channel=yolo_channel,
            on_archetype_changed=_on_archetype_changed,
            on_unsubscribe=_on_unsubscribe,
        )

    def _dispatch_yolo_bot_update(self, bot_token: str, item: dict[str, Any], opener=None) -> tuple[bool, str]:
        """Dispatches domain-specific YOLO Bot callbacks (`yolo:` / 집콕·OTT `yo:`) and commands to YoloInteractiveBot."""
        try:
            from pathlib import Path
            from yolo_brief.channels.telegram import YoloTelegramChannel
            from yolo_brief.fixtures.seed_curations import SEED_CURATIONS
            from yolo_brief.interactive import YoloInteractiveBot
            from yolo_brief.models import SoloArchetype
            from yolo_brief.storage.db import YoloDatabase
        except ImportError:
            return False, "yolo_interactive_not_available"

        base_path = getattr(self.engine.db, "db_path", None)
        yolo_db_path = ":memory:" if (not base_path or str(base_path) == ":memory:") else str(Path(str(base_path)).with_name("yolo_brief.sqlite3"))
        yolo_db, yolo_cached = self._domain_db(YoloDatabase, yolo_db_path)
        try:
            self._seed_once("yolo_bot", yolo_db_path, lambda: yolo_db.seed_curations(SEED_CURATIONS))
            if "callback_query" in item:
                cq = item["callback_query"]
                cb_data = str(cq.get("data") or "")
                if cb_data.startswith(("yolo:", "yo:")):
                    sender = cq.get("from", {}) or {}
                    msg = cq.get("message", {}) or {}
                    chat = msg.get("chat", {}) or sender
                    chat_id = str(chat.get("id") or sender.get("id") or "")
                    # `yo:*` (집콕·OTT) works without an archetype: never auto-assign one for it.
                    if chat_id and not cb_data.startswith(("yolo:set:", "yo:")):
                        yolo_user = yolo_db.get_user(chat_id)
                        if yolo_user is None or yolo_user.archetype is None:
                            user_targets = getattr(self.router, "_user_targets", None) or {}
                            sel_arc = _normalize_yolo_archetype(user_targets.get((chat_id, "yolo_bot")))
                            yolo_db.set_user_archetype(chat_id, sel_arc or SoloArchetype.URBAN_HIPSTER)
                    yolo_channel = YoloTelegramChannel(token=bot_token, opener=opener)
                    yolo_bot = self._build_yolo_interactive_bot(YoloInteractiveBot, yolo_db, yolo_channel)
                    yolo_bot.handle_update(item)
                    return True, "yolo_callback_handled"
                return False, "not_yolo_domain_callback"

            if "message" in item:
                msg = item["message"]
                text = (msg.get("text") or "").strip()
                cmd = text.split()[0].lower().split("@")[0] if text else ""
                # [BOT-STD-02] core 4 (`/start`, `/menu`, `/settings`, `/help`) + domain shortcuts; `/curation`,
                # `/yolo` are hidden `/weekend` aliases. Un-subscribed callers never get here (access gate).
                if cmd in YOLO_DISPATCH_COMMANDS:
                    yolo_channel = YoloTelegramChannel(token=bot_token, opener=opener)
                    yolo_bot = self._build_yolo_interactive_bot(YoloInteractiveBot, yolo_db, yolo_channel)
                    yolo_bot.handle_update(item)
                    return True, "yolo_message_handled"
            return False, "not_yolo_interactive_event"
        finally:
            # cached physical-path wrapper stays open for reuse (its connections are per-call anyway)
            if yolo_db_path != ":memory:" and not yolo_cached:
                yolo_db.close()

    def _dispatch_chungyak_bot_update(
        self, bot_token: str, item: dict[str, Any], opener=None, start_context: Any = None
    ) -> tuple[bool, str]:
        """Dispatches Chungyak Bot callbacks (`cy:`), domain commands and one-line condition text to
        ChungyakInteractiveBot.

        The subscription access gate has already run upstream; ChungyakInteractiveBot ACKs every callback
        first (once) per [TG-04]. Free text is routed only for private chats whose text the pure parser
        recognizes (>= 1 condition); it only produces an unsaved draft preview. Live alert dispatch is NOT
        triggered here ([PROD-LIVE]: cron runner only)."""
        try:
            from pathlib import Path
            from chungyak_brief import DB_FILENAME as CHUNGYAK_DB_FILENAME
            from chungyak_brief.channels.telegram import ChungyakTelegramChannel
            from chungyak_brief.interactive_bot import (
                COMMANDS_ALL,
                ChungyakInteractiveBot,
                is_private_chat,
                parse_condition_text,
            )
            from chungyak_brief.storage.db import ChungyakDatabase
        except ImportError:
            return False, "chungyak_interactive_not_available"

        is_callback = "callback_query" in item
        if is_callback:
            if not str((item["callback_query"] or {}).get("data") or "").startswith("cy:"):
                return False, "not_chungyak_domain_callback"
        elif "message" in item:
            message = item.get("message") or {}
            text = str(message.get("text") or "").strip()
            if not text:
                return False, "not_chungyak_interactive_event"
            if text.startswith("/"):
                cmd = text.split()[0].lower().split("@")[0]
                if cmd not in COMMANDS_ALL:
                    return False, "not_chungyak_interactive_event"
                # `/start` & `/menu` (COMMANDS_HUB) -> ChungyakInteractiveBot.render_home(); un-subscribed
                # callers were already sent to the shared onboarding/subscribe flow by the access gate.
            elif not is_private_chat(message.get("chat") or {}) or not parse_condition_text(text):
                return False, "not_chungyak_interactive_event"
        else:
            return False, "not_chungyak_interactive_event"

        base_path = getattr(self.engine.db, "db_path", None)
        cy_db_path = (
            ":memory:" if (not base_path or str(base_path) == ":memory:")
            else str(Path(str(base_path)).with_name(CHUNGYAK_DB_FILENAME))
        )
        cy_db, cy_cached = self._domain_db(ChungyakDatabase, cy_db_path)
        try:
            channel = ChungyakTelegramChannel(token=bot_token, opener=opener)
            cy_bot = ChungyakInteractiveBot(db=cy_db, channel=channel)
            if start_context is not None:
                cy_bot.handle_update(item, start_context=start_context)
            else:
                cy_bot.handle_update(item)
            return True, "chungyak_callback_handled" if is_callback else "chungyak_message_handled"
        finally:
            if not cy_cached:  # :memory: or uncached wrapper; cached physical-path wrappers stay for reuse
                cy_db.close()

    def sync_bot_updates_once(
        self, bot_id: str, opener=None, timeout: int = 1, parallel_callbacks: bool = False
    ) -> dict[str, Any]:
        """Synchronously fetches pending Telegram updates for `bot_id`, routes them, and replies.

        - Per-bot polling lock: concurrent calls for the same bot are serialized (never double-fetch).
        - `parallel_callbacks=False` (default: tests/direct callers): updates run one by one on this thread.
        - `parallel_callbacks=True` (production poll loop): updates are grouped into per-`(bot_id, chat_id)`
          FIFO lanes; different chats run concurrently, the same chat strictly in `update_id` order. The call
          still waits for every lane (and offloaded ack) before returning.
        - `events` are returned in `update_id` order; `last_offset` is persisted only up to the highest
          contiguous successfully completed `update_id` (never past a failure; failures -> `failed_update_ids`).
        """
        with self._poll_lock_for(bot_id):
            return self._sync_bot_updates_locked(bot_id, opener, timeout, parallel_callbacks)

    def _sync_bot_updates_locked(
        self, bot_id: str, opener, timeout: int, parallel_callbacks: bool
    ) -> dict[str, Any]:
        bot = self.engine.get_bot(bot_id)
        if not bot:
            raise KeyError(f"봇을 찾을 수 없습니다: {bot_id}")
        if not bot.token or not bot.token.strip():
            return {"bot_id": bot_id, "processed": 0, "status": "NO_TOKEN"}

        transport = self._transport_for(bot.bot_id, bot.token, opener=opener)
        last_offset = bot.last_offset or 0
        persisted_offset = last_offset

        if last_offset > 0:
            self._offset_primed.add(bot.bot_id)
        elif bot.bot_id not in self._offset_primed:
            # Prime once per bot per process: an idle bot (no backlog -> offset stays 0) must not repeat
            # `getUpdates(offset=-1)` before every 25s long-poll. Failures leave it un-primed (retried).
            try:
                stale = transport.get_updates(offset=-1, timeout=1)
                self._offset_primed.add(bot.bot_id)
                if stale:
                    last_offset = int(stale[-1]["update_id"])
                    self.engine.update_bot_offset(bot.bot_id, last_offset)
                    persisted_offset = last_offset
                    logger.info("⏩ [초기화] 과거 대기 업데이트 %d건 소거 (offset: %d)", len(stale), last_offset)
            except Exception as exc:
                logger.warning("초기 offset 소거 실패 on %s: %s", bot_id, exc)

        updates = transport.get_updates(offset=last_offset + 1, timeout=timeout)
        ordered = sorted(
            ((int(item.get("update_id", 0) or 0), idx, item) for idx, item in enumerate(updates or [])),
            key=lambda t: (t[0], t[1]),
        )
        done_ahead = self._completed_ahead.setdefault(bot.bot_id, set())
        # idx -> ("ok", event | None) | ("failed", exc) | ("deferred", None)
        outcomes: dict[int, tuple[str, Any]] = {}
        first_exc: BaseException | None = None

        if parallel_callbacks and len(ordered) > 1:
            lanes: "OrderedDict[tuple[str, str], list[tuple[int, int, dict[str, Any]]]]" = OrderedDict()
            for entry in ordered:
                ctx = self._extract_update_context(entry[2]) or {}
                lanes.setdefault((bot.bot_id, str(ctx.get("chat_id") or "")), []).append(entry)
            futures = []
            for lane in lanes.values():
                try:
                    futures.append(
                        self._get_worker_pool().submit(
                            self._run_lane, bot, transport, lane, opener, True, done_ahead, outcomes
                        )
                    )
                except RuntimeError:  # pool shut down (stop() in progress) -> run inline
                    self._run_lane(bot, transport, lane, opener, True, done_ahead, outcomes)
            wait_futures(futures)
            for fut in futures:
                exc = fut.exception()
                if exc is not None:  # lane bookkeeping bug: never swallow silently
                    logger.error("[DynamicBotManager] lane crashed on %s: %s", bot.bot_id, exc)
        else:
            self._run_lane(bot, transport, ordered, opener, parallel_callbacks, done_ahead, outcomes)

        # Contiguous commit: advance through ok / replay-skipped / quarantined updates, stop at the first failure.
        commit = last_offset
        failed_ids: list[int] = []
        quarantined_ids: list[int] = []
        blocked = False
        events: list[dict[str, Any]] = []
        for up_id, idx, _item in ordered:
            status, payload = outcomes.get(idx, ("deferred", None))
            if status == "ok":
                if payload is not None:
                    events.append(payload)
                if blocked:
                    done_ahead.add(up_id)
                else:
                    commit = max(commit, up_id)
                continue
            if status == "failed":
                failed_ids.append(up_id)
                if first_exc is None:
                    first_exc = payload
                key = (bot.bot_id, up_id)
                attempts = self._update_failures.get(key, 0) + 1
                self._update_failures[key] = attempts
                if not blocked and attempts >= self.MAX_UPDATE_ATTEMPTS:
                    logger.error(
                        "[DynamicBotManager] update %s on %s failed %d times -> quarantined (offset advances): %s",
                        up_id, bot.bot_id, attempts, payload,
                    )
                    quarantined_ids.append(up_id)
                    self._update_failures.pop(key, None)
                    commit = max(commit, up_id)
                    continue
            blocked = True  # failed or deferred: nothing after it may be committed
        for up_id in [u for u in done_ahead if u <= commit]:
            done_ahead.discard(up_id)
        if not blocked:
            for key in [k for k in self._update_failures if k[0] == bot.bot_id and k[1] <= commit]:
                self._update_failures.pop(key, None)

        if commit != persisted_offset:
            self.engine.update_bot_offset(bot.bot_id, commit)

        if first_exc is not None and not parallel_callbacks:
            # Sequential mode keeps the legacy contract (the exception surfaces to the caller) — but only after
            # the contiguous offset was persisted, so the successful prefix is never replayed.
            raise first_exc

        result: dict[str, Any] = {"bot_id": bot.bot_id, "processed": len(events), "last_offset": commit, "events": events}
        if failed_ids:
            result["failed_update_ids"] = failed_ids
        if quarantined_ids:
            result["quarantined_update_ids"] = quarantined_ids
        return result

    def _run_lane(
        self,
        bot: BotRecord,
        transport: "TelegramBotTransport",
        lane: list[tuple[int, int, dict[str, Any]]],
        opener,
        parallel: bool,
        done_ahead: set[int],
        outcomes: dict[int, tuple[str, Any]],
    ) -> None:
        """Processes one FIFO lane in order. After a failure, the rest of the lane is deferred (replayed next
        poll in order) so a later update of the same chat never overtakes an earlier one."""
        failed = False
        for up_id, idx, item in lane:
            if failed:
                outcomes[idx] = ("deferred", None)
                continue
            if up_id in done_ahead:
                outcomes[idx] = ("ok", None)  # already completed in an earlier batch (replay after a failure)
                continue
            try:
                outcomes[idx] = ("ok", self._process_update_with_ack(bot, transport, item, opener, parallel))
            except Exception as exc:
                logger.warning("[DynamicBotManager] update %s on %s failed: %s", up_id, bot.bot_id, exc)
                outcomes[idx] = ("failed", exc)
                failed = True

    def _process_update_with_ack(
        self, bot: BotRecord, transport: "TelegramBotTransport", item: dict[str, Any], opener, parallel: bool
    ) -> dict[str, Any] | None:
        """Runs one update inside its single-ack scope (`1 callback_query_id -> exactly 1 answerCallbackQuery`).
        Parallel mode: acks are offloaded to the bounded ack pool (inline when saturated), an un-acked
        successful callback gets a blank ack, and the offloaded ack is awaited before the lane moves on."""
        cq_id = str((item.get("callback_query") or {}).get("id") or "")
        if not cq_id:
            return self._process_update(bot, transport, item, opener)
        with callback_ack_scope(
            cq_id,
            offload=self._offload_ack if parallel else None,
            already_answered=self._was_answered(cq_id),
        ) as ack:
            ok = False
            try:
                event = self._process_update(bot, transport, item, opener)
                if parallel and ack is not None and not ack.claimed:
                    transport.answer_callback(cq_id)  # spinner never left hanging
                ok = True
                return event
            finally:
                if ack is not None:
                    ack.wait(self.ACK_WAIT_SEC)
                    if not ok and ack.claimed:
                        # a failed update is replayed next poll: its callback must not be answered twice
                        self._remember_answered(cq_id)

    def _process_update(
        self, bot: BotRecord, transport: "TelegramBotTransport", item: dict[str, Any], opener
    ) -> dict[str, Any] | None:
        """Routes ONE update. Returns its event dict, or None when the update was skipped."""
        # [Group A deep link] `/start from_ch_<kind>_<slug>`: resolved (and funnel-attributed) ONCE per update,
        # before the access gate. None for every other update -> routing below is unchanged.
        start_context = self._inbound_start_context(bot, item)
        start_kwargs: dict[str, Any] = {"start_context": start_context} if start_context is not None else {}

        # [Subscription Access Gate] Un-subscribed callers never reach `mbw:` or the 5 domain dispatchers.
        if bot.bot_type == BotType.INFO.value:
            gate_event = self._enforce_info_access_gate(bot, transport, item, **start_kwargs)
            if gate_event is not None:
                return gate_event

        # [TG-04 & INV-01] Link Confirmation Gate intercepts before any domain bot
        if "callback_query" in item:
            cq = item["callback_query"]
            cb_data = str(cq.get("data") or "")
            if cb_data.startswith("gate:"):
                cq_id = str(cq.get("id", ""))
                msg = cq.get("message", {}) or {}
                chat = msg.get("chat", {}) or cq.get("from", {}) or {}
                chat_id = str(chat.get("id") or "")
                msg_id = int(msg.get("message_id") or 0)
                gate_router = LinkGateRouter(GATE_REGISTRY)
                gate_res = gate_router.handle_callback(cb_data, bot.bot_id, chat_id, msg_id)
                if gate_res.get("handled"):
                    if cq_id:
                        transport.answer_callback(cq_id, text=gate_res.get("toast", ""))
                    if gate_res.get("action") == "CONFIRM_CARD":
                        transport.edit_message_text(chat_id, msg_id, gate_res["html"], gate_res["inline_keyboard"])
                    elif gate_res.get("action") == "CANCEL" and bot.bot_type == BotType.INFO.value and not (
                        self.engine.is_user_subscribed(
                            str((cq.get("from", {}) or {}).get("id") or chat_id), bot.bot_id
                        )
                    ):
                        locked = self.router.render_locked_response(bot, chat_id)
                        transport.edit_message_text(chat_id, msg_id, locked["reply_html"], locked["inline_keyboard"])
                    elif gate_res.get("action") == "CANCEL":
                        from market_brief.briefing_service import generate_bot_briefing
                        try:
                            gen = generate_bot_briefing(bot.bot_id, db=self.engine, cache_ttl=30.0)
                            transport.edit_message_text(
                                chat_id,
                                msg_id,
                                gen.get("content_html") or "이동이 취소되었습니다.",
                                gen.get("inline_keyboard"),
                            )
                        except Exception:
                            transport.edit_message_text(
                                chat_id,
                                msg_id,
                                "이동이 취소되었습니다.\n아래 버튼을 눌러 최신 화면을 확인하세요.",
                                [[{"text": "🔄 최신 브리핑 확인", "callback_data": f"info:preview:{bot.bot_id}"}]],
                            )
                    return {"user_id": chat_id, "type": "gate_callback", "code": gate_res.get("action")}

        if bot.bot_id == "menu_bot":
            cq_menu = item.get("callback_query") or {}
            if str(cq_menu.get("data") or "").startswith(TRAVEL_MENU_UNSUB_CALLBACKS):
                menu_chat = (cq_menu.get("message", {}) or {}).get("chat", {}) or cq_menu.get("from", {}) or {}
                if menu_chat.get("id"):
                    self._deactivate_travel_for_stop(str(menu_chat["id"]), recipient=False)
            menu_cb = str(cq_menu.get("data") or "")
            menu_uid = str((cq_menu.get("from", {}) or {}).get("id") or "")
            if menu_uid and menu_cb.startswith(BRIEF_MENU_UNSUB_CALLBACKS):
                self.router.deactivate_brief_watches(menu_uid, "MENU_BOT_UNSUB")
            handled, reason = self._dispatch_portal_menu_update(bot.token, item)
            if menu_uid and menu_cb.startswith(BRIEF_MENU_SWAP_CALLBACKS) and not self._brief_subscription_active(menu_uid):
                self.router.deactivate_brief_watches(menu_uid, "BRIEF_SWAPPED_OUT")
            if handled:
                return {"user_id": "portal", "type": "portal_integrated", "code": reason}

        if bot.bot_id == "brief_bot" and "callback_query" in item:
            cq_w = item["callback_query"]
            cb_w = str(cq_w.get("data") or "")
            if cb_w.startswith("mbw:"):
                self._dispatch_brief_watch_callback(transport, cq_w)
                return {"user_id": str((cq_w.get("from") or {}).get("id") or ""), "type": "watch_callback", "code": cb_w[:16]}

        if bot.bot_id == "travel_bot":
            handled, reason = self._dispatch_travel_bot_update(bot.token, item, **start_kwargs)
            if handled:
                return {"user_id": "travel", "type": "travel_integrated", "code": reason}

        if bot.bot_id in ("admission_bot", "edu_bot"):
            handled, reason = self._dispatch_admission_bot_update(bot.token, item, opener=opener)
            if handled:
                return {"user_id": "admission", "type": "admission_integrated", "code": reason}

        if bot.bot_id == "silver_bot":
            handled, reason = self._dispatch_silver_bot_update(bot.token, item, opener=opener)
            if handled:
                return {"user_id": "silver", "type": "silver_integrated", "code": reason}

        if bot.bot_id == "kids_bot":
            handled, reason = self._dispatch_kids_bot_update(bot.token, item, opener=opener)
            if handled:
                return {"user_id": "kids", "type": "kids_integrated", "code": reason}

        if bot.bot_id == "yolo_bot":
            handled, reason = self._dispatch_yolo_bot_update(bot.token, item, opener=opener)
            if handled:
                return {"user_id": "yolo", "type": "yolo_integrated", "code": reason}

        if bot.bot_id == "chungyak_bot":
            handled, reason = self._dispatch_chungyak_bot_update(bot.token, item, opener=opener, **start_kwargs)
            if handled:
                return {"user_id": "chungyak", "type": "chungyak_integrated", "code": reason}

        if "callback_query" in item:
            cq = item["callback_query"]
            cq_id = str(cq.get("id", ""))
            sender = cq.get("from", {}) or {}
            msg = cq.get("message", {}) or {}
            chat = msg.get("chat", {}) or sender
            chat_id = str(chat.get("id") or sender.get("id") or "")
            if not chat_id:
                return None
            full_name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])).strip()
            uname = sender.get("username") or ""
            cb_data = cq.get("data") or ""

            # [TG-04] Pre-emptive callback acknowledgement (<0.1s) before DB/Briefing work
            if cq_id:
                quick_toast = self.router.get_quick_callback_toast(cb_data)
                transport.answer_callback(cq_id, text=quick_toast)

            out = self.router.handle_interaction(
                bot_id=bot.bot_id,
                telegram_user_id=chat_id,
                full_name=full_name,
                username=uname,
                callback_data=cb_data,
            )
            transport.send_html(chat_id, out["reply_html"], out.get("inline_keyboard"))
            for extra in out.get("extra_messages") or []:
                if extra.get("html"):
                    transport.send_html(chat_id, extra["html"], extra.get("inline_keyboard"))
            return {"user_id": chat_id, "type": "callback", "code": out["result_code"]}

        elif "message" in item:
            msg = item["message"]
            chat = msg.get("chat", {}) or {}
            if chat.get("type", "private") != "private":
                # Only enforce personal tier subscriptions on 1:1 private chats
                return None
            sender = msg.get("from", {}) or chat
            chat_id = str(chat.get("id") or "")
            text = (msg.get("text") or "").strip()
            if not chat_id or not text:
                return None
            full_name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])).strip()
            if not full_name:
                full_name = chat.get("first_name") or ""
            uname = sender.get("username") or chat.get("username") or ""

            out = self.router.handle_interaction(
                bot_id=bot.bot_id,
                telegram_user_id=chat_id,
                full_name=full_name,
                username=uname,
                text=text,
                **start_kwargs,
            )
            transport.send_html(chat_id, out["reply_html"], out.get("inline_keyboard"))
            for extra in out.get("extra_messages") or []:
                if extra.get("html"):
                    transport.send_html(chat_id, extra["html"], extra.get("inline_keyboard"))
            return {"user_id": chat_id, "type": "message", "code": out["result_code"]}
        return None

    async def _poll_loop_for_bot(self, bot_id: str) -> None:
        # Per-bot consecutive poll-error streak -> exponential back-off honouring Telegram Retry-After.
        # Scope: only exceptions escaping `sync_bot_updates_once` (getUpdates 429/5xx/network);
        # callback sendMessage 429s absorbed into `failed_update_ids` keep the 1s retry path.
        err_streak = 0
        while self._running:
            try:
                loop = asyncio.get_running_loop()
                res = await loop.run_in_executor(
                    self._get_poll_pool(),
                    functools.partial(self.sync_bot_updates_once, bot_id, timeout=25, parallel_callbacks=True),
                )
                err_streak = 0
                # failed updates are retried (bounded by MAX_UPDATE_ATTEMPTS) after a short back-off
                await asyncio.sleep(1.0 if (res or {}).get("failed_update_ids") else 0.05)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                err_streak += 1
                retry_after = _extract_retry_after(exc)
                delay = compute_poll_error_delay(err_streak, retry_after)
                logger.warning(
                    f"[DynamicBotManager] Poll warning on {bot_id} (streak={err_streak}, "
                    f"retry_after={retry_after}, sleep={delay:.1f}s): {exc}"
                )
                await asyncio.sleep(delay)
                continue

    async def _kids_timer_loop(self, bot_token: str) -> None:
        """Independent 30-second Kids Compass timer sweep with a fresh DB per tick."""
        startup_cutoff = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        self._kids_timer_startup_cutoff = startup_cutoff
        while self._running and self._kids_timer_token == bot_token:
            try:
                base_path = getattr(self.engine.db, "db_path", None)
                if not base_path or str(base_path) == ":memory:":
                    kc_db_path = None
                else:
                    from kids_compass.storage.db import resolve_kids_db_path
                    candidate = Path(resolve_kids_db_path(base_path))
                    kc_db_path = str(candidate) if candidate.is_file() else None
                if kc_db_path is not None:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(
                        self._get_poll_pool(),
                        functools.partial(
                            run_kids_timer_tick_once,
                            bot_token,
                            db_path=kc_db_path,
                            startup_cutoff=startup_cutoff,
                        ),
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:  # noqa: BLE001 - timer delivery must not affect polling
                logger.warning("[DynamicBotManager] Kids timer warning: %s", exc)
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                break

    async def start(self) -> None:
        self._running = True
        await self.reload_bots()

    async def stop(self) -> None:
        self._running = False
        for _, (_, task) in list(self._tasks.items()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*(t for _, t in self._tasks.values()), return_exceptions=True)
        self._tasks.clear()
        if self._kids_timer_task is not None:
            self._kids_timer_task.cancel()
            await asyncio.gather(self._kids_timer_task, return_exceptions=True)
            self._kids_timer_task = None
            self._kids_timer_token = ""
        # Drain callback lanes + offloaded acks BEFORE closing the sessions they use.
        await asyncio.to_thread(self._shutdown_pools)
        self._close_transports()
        http_keepalive.close_all_sessions()

    async def reload_bots(self) -> dict[str, Any]:
        """Hot-reloads active bot polling tasks without restarting FastAPI."""
        if not self._running:
            return {"active_workers": []}

        bots = self.engine.list_bots(include_raw_token=True)
        desired: dict[str, str] = {
            b["bot_id"]: b["token"].strip()
            for b in bots
            if b["is_active"] and b.get("token") and b["token"].strip()
        }
        # [DR] Optional allowlist (unset / "*" -> every active row, so newly added bots auto-start).
        desired = apply_dr_bot_allowlist(desired, bots, os.environ.get(DR_BOT_ALLOWLIST_ENV_VAR, ""))

        # Stop removed, deactivated, or token-changed workers
        for bid in list(self._tasks.keys()):
            old_token, old_task = self._tasks[bid]
            if bid not in desired or desired[bid] != old_token or old_task.done():
                old_task.cancel()
                self._tasks.pop(bid, None)
                if bid == "kids_bot" and self._kids_timer_task is not None:
                    self._kids_timer_task.cancel()
                    await asyncio.gather(self._kids_timer_task, return_exceptions=True)
                    self._kids_timer_task = None
                    self._kids_timer_token = ""
        # Removed / deactivated / token-changed bots release their keep-alive sessions.
        self._close_transports(keep=desired)

        # Start newly added or updated workers
        for bid, tok in desired.items():
            if bid not in self._tasks:
                cmds = OFFICIAL_BOT_COMMANDS.get(bid)
                if cmds:
                    try:
                        trans = self._transport_for(bid, tok)  # cached keep-alive transport (closed on stop/reload)
                        trans.set_my_commands(cmds)
                        trans.set_chat_menu_button({"type": "commands"})
                    except Exception as exc:
                        logger.debug("set_my_commands failed on %s: %s", bid, exc)
                task = asyncio.create_task(self._poll_loop_for_bot(bid), name=f"bot_worker_{bid}")
                self._tasks[bid] = (tok, task)
                if bid == "kids_bot":
                    self._kids_timer_token = tok
                    self._kids_timer_task = asyncio.create_task(
                        self._kids_timer_loop(tok), name="_kids_timer_loop"
                    )

        if "kids_bot" in desired and (
            self._kids_timer_task is None or self._kids_timer_task.done()
        ):
            if self._kids_timer_task is not None:
                await asyncio.gather(self._kids_timer_task, return_exceptions=True)
            self._kids_timer_token = desired["kids_bot"]
            self._kids_timer_task = asyncio.create_task(
                self._kids_timer_loop(self._kids_timer_token), name="_kids_timer_loop"
            )

        if "kids_bot" not in desired and self._kids_timer_task is not None:
            self._kids_timer_task.cancel()
            await asyncio.gather(self._kids_timer_task, return_exceptions=True)
            self._kids_timer_task = None
            self._kids_timer_token = ""

        return {"active_workers": list(self._tasks.keys())}
