"""Interactive state-machine & callback router for YOLO Bot (욜로 구독).
Enforces:
- [TG-04] Immediate `answer_callback` BEFORE any DB or weather lookups.
- Strict callback_data allowlist validation (<= 64 bytes).
- State transitions: ONBOARDING -> ACTIVE -> UNSUBSCRIBED.
- Weekly regular & weather-aware briefing dispatch via `SafeTelegramDispatcher` ([TG-05]).
"""
from __future__ import annotations

from datetime import date, datetime
import html
import logging
from typing import Any, Callable, Optional

from market_brief.channels.http_keepalive import answer_callback_once, callback_ack_scope
from market_brief.channels.tg_ui_style import NAV_BACK, NAV_REFRESH, tg_btn

from yolo_brief.channels.telegram import YoloTelegramChannel
from yolo_brief.channels.telegram_card import (
    render_area_menu_card,
    render_curation_card,
    render_guide_card,
    render_help_card,
    render_more_card,
    render_onboarding_card,
    render_ott_anchor_card,
    render_ott_card,
    render_ott_dislike_reason_card,
    render_ott_mood_card,
    render_ott_platform_card,
    render_ott_why_card,
    render_plan_card,
    render_profile_card,
    render_saved_locker_card,
    render_unsub_confirm_card,
    render_unsubscribed_card,
    validate_callback_data,
)
from yolo_brief.channels.telegram_limiter import SafeTelegramDispatcher
from yolo_brief.matching import MatchResult, match_curations
from yolo_brief.planner import (
    BudgetTier,
    PlanQuery,
    SettingFilter,
    parse_plan_command,
    plan_curations,
)
from yolo_brief.models import (
    AREA_SHORT_CODES,
    KST,
    SoloArchetype,
    TRANSPORT_MODE_LABELS,
    TRANSPORT_MODES,
    TimeSlot,
    VALID_MBTI_TYPES,
    WEEKLY_LIMIT_CHOICES,
    WeatherClass,
    WeatherSnapshot,
    YoloUserProfile,
)
from yolo_brief.ott import (
    DISLIKE_REASON_LABELS,
    DISLIKE_REASONS,
    MOOD_CODES,
    PLATFORM_CODES,
    RUNTIME_CODES,
    OttCatalog,
    format_platforms,
    get_default_catalog,
    parse_platforms,
    recommend_ott_3slots,
)
from yolo_brief.storage.db import USER_BUDGET_TIERS, YoloDatabase
from yolo_brief.weather_client import get_default_weather_client, unknown_snapshot
from yolo_brief.weather_engine import get_iso_week_key, get_kst_season

logger = logging.getLogger(__name__)

ALLOWED_STATIC_CALLBACKS = {
    "yolo:menu",
    "yolo:more",
    "yolo:help",
    "yolo:profile",
    "yolo:view:weekend",
    "yolo:view:rain",
    "yolo:view:next",
    "yolo:view:saved",
    "yolo:area:menu",
    "yolo:cfg:fb:0",
    "yolo:cfg:fb:1",
    "yolo:unsub:ask",
    "yolo:unsub:ok",
    "yolo:unsub:no",
    "yolo:plan:all",
    "yolo:plan:home",
    "yolo:plan:out",
    "yolo:plan:0",
    "yolo:plan:10k",
    "yolo:plan:30k",
}
ALLOWED_ARCHETYPE_CALLBACKS = {
    f"yolo:set:{arc.value}": arc for arc in SoloArchetype
}
ALLOWED_SLOT_CALLBACKS = {
    f"yolo:slot:{slot.callback_code}": slot for slot in TimeSlot
}
ALLOWED_AREA_CALLBACKS = {
    f"yolo:area:{short}": code for short, code in AREA_SHORT_CODES.items()
}
ALLOWED_MBTI_CALLBACKS = {
    f"yolo:mbti:{code}": code for code in VALID_MBTI_TYPES
}
ALLOWED_LEVEL_CALLBACKS = {
    f"yolo:lvl:{lvl}": lvl for lvl in range(1, 6)
}
_LOG_ACTION_MAP = {
    "sav": "SAVED",
    "done": "DONE",
    "skip": "SKIP",
}
ALLOWED_PLAN_CALLBACKS = {
    "yolo:plan:all": PlanQuery(),
    "yolo:plan:home": PlanQuery(setting=SettingFilter.HOME_ONLY),
    "yolo:plan:out": PlanQuery(setting=SettingFilter.OUT_ONLY),
    "yolo:plan:0": PlanQuery(budget_tier=BudgetTier.FREE, budget_cap_krw=0),
    "yolo:plan:10k": PlanQuery(budget_tier=BudgetTier.FREE_OR_10K, budget_cap_krw=10_000),
    "yolo:plan:30k": PlanQuery(budget_tier=BudgetTier.UNDER_30K, budget_cap_krw=30_000),
}


# Budget cap toggle (`yolo:bud:<all|30000|50000|100000>`) inside `⚙️ 설정·더보기`
BUDGET_LABELS: dict[Optional[int], str] = {
    None: "제한없음",
    30_000: "3만원 이하",
    50_000: "5만원 이하",
    100_000: "10만원 이하",
}
ALLOWED_BUDGET_CALLBACKS: dict[str, Optional[int]] = {
    f"yolo:bud:{'all' if cap is None else cap}": cap for cap in USER_BUDGET_TIERS
}


def _next_budget_cap(current: Optional[int]) -> Optional[int]:
    try:
        return USER_BUDGET_TIERS[(USER_BUDGET_TIERS.index(current) + 1) % len(USER_BUDGET_TIERS)]
    except ValueError:
        return None


# 이동수단 (`yolo:trn:<all|pub|car>`) / 주간 추천 개수 (`yolo:wk:<1|2|3>`) cycle toggles
TRANSPORT_CB_CODES: dict[str, str] = {"ALL": "all", "PUBLIC": "pub", "CAR": "car"}
ALLOWED_TRANSPORT_CALLBACKS: dict[str, str] = {
    f"yolo:trn:{code}": mode for mode, code in TRANSPORT_CB_CODES.items()
}
ALLOWED_WEEKLY_LIMIT_CALLBACKS: dict[str, int] = {f"yolo:wk:{n}": n for n in WEEKLY_LIMIT_CHOICES}
TRANSPORT_EMOJI: dict[str, str] = {"ALL": "🧭", "PUBLIC": "🚇", "CAR": "🚗"}
EMPTY_CURATION_LINE = "현재 조건에 맞는 1인 큐레이션이 없습니다. 성향을 변경해 보세요."


def _next_transport_mode(current: str) -> str:
    try:
        return TRANSPORT_MODES[(TRANSPORT_MODES.index(current) + 1) % len(TRANSPORT_MODES)]
    except ValueError:
        return TRANSPORT_MODES[1]


def _next_weekly_limit(current: int) -> int:
    """3 → 2 → 1 → 3 (default first, then fewer)."""
    order = tuple(reversed(WEEKLY_LIMIT_CHOICES))
    try:
        return order[(order.index(int(current)) + 1) % len(order)]
    except (TypeError, ValueError):
        return order[0]


def render_curation_card_explained(user: YoloUserProfile, match: MatchResult) -> tuple[str, dict[str, Any]]:
    """`render_curation_card` + the matcher's `empty_reason` instead of a silent generic empty line."""
    card_html, markup = render_curation_card(user, match)
    reason = getattr(match, "empty_reason", "")
    if reason and not match.items and not match.blocked_by_weather_no_fallback:
        explained = f"☔ {html.escape(reason)}"
        if EMPTY_CURATION_LINE in card_html:
            card_html = card_html.replace(EMPTY_CURATION_LINE, explained)
        else:
            card_html = f"{card_html}\n{explained}"
    return card_html, markup


def render_more_card_with_budget(user: YoloUserProfile) -> tuple[str, dict[str, Any]]:
    """`render_more_card` + budget cap / 이동수단 / 주간 추천 개수 summary lines and 1-col cycle buttons."""
    card_html, markup = render_more_card(user)
    label = BUDGET_LABELS.get(user.max_budget_krw, "제한없음")
    nxt = _next_budget_cap(user.max_budget_krw)
    mode = user.transport_mode if user.transport_mode in TRANSPORT_MODES else "ALL"
    mode_label = TRANSPORT_MODE_LABELS[mode]
    nxt_mode = _next_transport_mode(mode)
    weekly = int(user.weekly_limit)
    new_rows = [
        [tg_btn(f"💰 1인 예산: {label} ▸ 변경", f"yolo:bud:{'all' if nxt is None else nxt}")],
        [tg_btn(f"{TRANSPORT_EMOJI[mode]} 이동수단: {mode_label} ▸ 변경", f"yolo:trn:{TRANSPORT_CB_CODES[nxt_mode]}")],
        [tg_btn(f"📅 주간 추천: {weekly}개 ▸ 변경", f"yolo:wk:{_next_weekly_limit(weekly)}")],
    ]
    rows = list(markup.get("inline_keyboard", []))
    # Insert before the trailing `◀ 뒤로` + web magazine rows.
    at = max(0, len(rows) - 2)
    rows[at:at] = new_rows
    summary = [
        f"💰 1인 예산 상한: <b>{label}</b>",
        f"{TRANSPORT_EMOJI[mode]} 이동수단: <b>{mode_label}</b>",
        f"📅 주간 추천: <b>{weekly}개</b>",
    ]
    card_html = card_html + "\n" + "\n".join(summary)
    return card_html, {**markup, "inline_keyboard": rows}


class YoloInteractiveBot:
    """Handles Telegram `/start`, inline button callbacks, and weekly dispatches."""

    def __init__(
        self,
        db: YoloDatabase,
        channel: YoloTelegramChannel,
        dispatcher: Optional[SafeTelegramDispatcher] = None,
        default_weather: Optional[WeatherSnapshot] = None,
        weather_client: Optional[Any] = None,
        on_archetype_changed: Optional[Callable[[str, SoloArchetype], None]] = None,
        on_unsubscribe: Optional[Callable[[str], bool]] = None,
        ott_catalog: Optional[OttCatalog] = None,
        ott_clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.db = db
        # 집콕·OTT: offline curated catalog by default (zero network); clock injectable for TTL tests.
        self._ott_catalog_value = ott_catalog
        self._ott_clock = ott_clock
        # Phase D platform hooks (None in the standalone `yolo_bot_runner.py`):
        # - on_archetype_changed: keeps the platform router's target cache in sync.
        # - on_unsubscribe: cancels the platform subscription (SSOT); returns True on
        #   success / already-cancelled, False on failure.
        self.on_archetype_changed = on_archetype_changed
        self.on_unsubscribe = on_unsubscribe
        self.channel = channel
        self.dispatcher = dispatcher or SafeTelegramDispatcher()
        # [INV-02] Fail-Safe: never default to an optimistic CLEAR snapshot.
        self.default_weather = default_weather
        self.weather_client = weather_client

    def _resolve_weather(
        self,
        area_code: str,
        weather_override: Optional[WeatherSnapshot] = None,
    ) -> WeatherSnapshot:
        if weather_override is not None:
            return weather_override
        if self.default_weather is not None:
            return self.default_weather
        client = self.weather_client
        if client is None:
            # [TG-06] In dry_run / unit tests without an injected client, never hit the live network.
            if getattr(self.channel, "dry_run", False):
                return unknown_snapshot(area_code)
            client = get_default_weather_client()
        try:
            return client.get_weather(area_code)
        except Exception as exc:
            logger.warning("[YOLO weather] client lookup failed for %s: %s", area_code, exc)
            return unknown_snapshot(area_code)

    def _match_for_user(
        self,
        user: YoloUserProfile,
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> MatchResult:
        curations = self.db.list_active_curations()
        snap = self._resolve_weather(user.weather_area_code, weather_override=weather_override)
        user_stats = self.db.get_user_curation_stats(user.chat_id)
        return match_curations(
            user,
            curations,
            snapshot=snap,
            target_season=get_kst_season(ref_date),
            ref_date=ref_date,
            user_stats=user_stats,
        )

    def _record_seen_items(self, chat_id: str, match: MatchResult) -> None:
        if not match.items or match.blocked_by_weather_no_fallback:
            return
        batch_now = datetime.now(KST)
        for item in match.items[:3]:
            self.db.log_curation_action(chat_id, item.id, "SEEN", now=batch_now)

    def handle_update(
        self,
        update: dict[str, Any],
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        """Routes incoming Telegram update (message or callback_query)."""
        if "callback_query" in update:
            return self._handle_callback(
                update["callback_query"],
                weather_override=weather_override,
                ref_date=ref_date,
            )
        if "message" in update:
            return self._handle_message(
                update["message"],
                weather_override=weather_override,
                ref_date=ref_date,
            )
        return None

    def _handle_message(
        self,
        message: dict[str, Any],
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", "")).strip()
        if not chat_id:
            return None
        text = str(message.get("text", "")).strip()

        plan_query, plan_error = parse_plan_command(text)
        if plan_query is not None or plan_error is not None:
            if plan_error:
                # The parser returns a fixed, normalised error; never echo the
                # original command into HTML.
                return self.channel.send_message(chat_id, plan_error)
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            result = plan_curations(
                user,
                self.db.list_active_curations(),
                plan_query or PlanQuery(),
                snapshot=self._resolve_weather(user.weather_area_code, weather_override=weather_override),
                ref_date=ref_date,
                user_stats=self.db.get_user_curation_stats(chat_id),
            )
            card_html, markup = render_plan_card(user, result)
            return self.channel.send_message(chat_id, card_html, reply_markup=markup)

        command = text.split()[0].lower().split("@")[0] if text else ""
        if command == "/help":
            user = self.db.get_user(chat_id)
            card_html, markup = render_help_card(user)
            return self.channel.send_message(chat_id, card_html, reply_markup=markup)

        if command == "/ott":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            return self._ott_entry(user, message_id=None)

        if command == "/settings":
            # [BOT-STD-02] dedicated settings screen (`⚙️ 설정·더보기`), never the Home/onboarding fallback.
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            card_html, markup = render_more_card_with_budget(user)
            return self.channel.send_message(chat_id, card_html, reply_markup=markup)

        if command in ("/start", "/menu"):
            # `/start` re-opens an unsubscribed profile; a configured archetype lands on the Home
            # curation card, an unconfigured one on onboarding. `/menu` never resets anything.
            if command == "/start":
                user = self.db.upsert_onboarding_user(chat_id)
            else:
                user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.send_message(chat_id, card_html, reply_markup=markup)
            return self._send_home_curation(user, weather_override=weather_override, ref_date=ref_date)

        if command in ("/weekend", "/yolo", "/curation"):
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.send_message(chat_id, card_html, reply_markup=markup)
            return self._send_home_curation(user, weather_override=weather_override, ref_date=ref_date)

        # Default response: guide user to onboarding/menu
        user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
        card_html, markup = render_onboarding_card(user)
        return self.channel.send_message(chat_id, card_html, reply_markup=markup)

    def _send_home_curation(
        self,
        user: YoloUserProfile,
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        """Home = this week's curation card for a configured archetype (sent as a new message)."""
        match = self._match_for_user(user, weather_override=weather_override, ref_date=ref_date)
        card_html, markup = render_curation_card_explained(user, match)
        resp = self.channel.send_message(user.chat_id, card_html, reply_markup=markup)
        if resp is not None and resp.get("ok", True):
            self._record_seen_items(user.chat_id, match)
        return resp

    def _edit_curation_card(
        self,
        user: YoloUserProfile,
        message_id: Any,
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        match = self._match_for_user(user, weather_override=weather_override, ref_date=ref_date)
        card_html, markup = render_curation_card_explained(user, match)
        resp = self.channel.safe_edit_or_send(
            user.chat_id, message_id, card_html, reply_markup=markup
        )
        if resp is not None and resp.get("ok", True):
            self._record_seen_items(user.chat_id, match)
        return resp

    def _handle_callback(
        self,
        cb: dict[str, Any],
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        # Single-ack scope: joins the manager's scope when dispatched by `DynamicBotManager`.
        with callback_ack_scope(str(cb.get("id", "")).strip()):
            return self._handle_callback_scoped(cb, weather_override=weather_override, ref_date=ref_date)

    def _handle_callback_scoped(
        self,
        cb: dict[str, Any],
        weather_override: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
    ) -> Optional[dict[str, Any]]:
        cb_id = str(cb.get("id", "")).strip()
        data = str(cb.get("data", "")).strip()
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", "")).strip()
        message_id = msg.get("message_id")

        # [TG-04] MANDATORY FIRST ACTION: answerCallbackQuery before any DB or weather work!
        if cb_id:
            answer_callback_once(cb_id, lambda: self.channel.answer_callback(cb_id))

        if not chat_id or not data:
            return None

        try:
            validate_callback_data(data)
        except ValueError:
            logger.warning("Rejected oversized callback_data: %r", data)
            return None

        # 0. 집콕·OTT 3-slot recommender (`yo:*`); the ACK above already ran before any DB work.
        if data.startswith("yo:"):
            return self._handle_ott_callback(chat_id, message_id, data)

        # 1. Archetype selection (`yolo:set:<ARCHETYPE>`)
        if data in ALLOWED_ARCHETYPE_CALLBACKS:
            target_arc = ALLOWED_ARCHETYPE_CALLBACKS[data]
            user = self.db.set_user_archetype(chat_id, target_arc)
            if self.on_archetype_changed is not None:
                try:
                    self.on_archetype_changed(chat_id, target_arc)
                except Exception as exc:  # the local choice is already saved; never break the card
                    logger.warning("[YOLO] on_archetype_changed hook failed for %s: %s", chat_id, exc)
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 1b. TimeSlot selection (`yolo:slot:<all|q2|half|full>`)
        if data in ALLOWED_SLOT_CALLBACKS:
            target_slot = ALLOWED_SLOT_CALLBACKS[data]
            user = self.db.set_preferred_time_slot(chat_id, target_slot)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 1c. Area selection (`yolo:area:<SEO..GWN>`)
        if data in ALLOWED_AREA_CALLBACKS:
            area_code = ALLOWED_AREA_CALLBACKS[data]
            user = self.db.set_weather_area_code(chat_id, area_code)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 1d. Per-curation activity log (`yolo:log:<sav|done|skip>:<curation_id>`)
        if data.startswith("yolo:log:"):
            parts = data.split(":", 3)
            if len(parts) != 4 or parts[2] not in _LOG_ACTION_MAP or not parts[3].strip():
                logger.warning("Rejected malformed log callback_data: %r", data)
                return None
            action = _LOG_ACTION_MAP[parts[2]]
            curation_id = parts[3].strip()
            known_ids = {c.id for c in self.db.list_active_curations()}
            if curation_id not in known_ids:
                logger.warning("Rejected log callback for unknown curation_id: %r", curation_id)
                return None
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            event_key = f"cb:{cb_id}" if cb_id else None
            self.db.log_curation_action(chat_id, curation_id, action, event_key=event_key)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 1e. MBTI selection (`yolo:mbti:<ISTJ..ENTJ>`)
        if data in ALLOWED_MBTI_CALLBACKS:
            target_mbti = ALLOWED_MBTI_CALLBACKS[data]
            user = self.db.set_user_mbti(chat_id, target_mbti)
            card_html, markup = render_profile_card(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 1f. Solo level selection (`yolo:lvl:<1..5>`)
        if data in ALLOWED_LEVEL_CALLBACKS:
            target_lvl = ALLOWED_LEVEL_CALLBACKS[data]
            user = self.db.set_user_solo_level(chat_id, target_lvl)
            card_html, markup = render_profile_card(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 1g. 1-Person Execution Coach Guide (`yolo:guide:<curation_id>`)
        if data.startswith("yolo:guide:"):
            curation_id = data.split("yolo:guide:", 1)[1].strip()
            if not curation_id:
                return None
            curation = self.db.get_curation(curation_id)
            if curation is None:
                logger.warning("Rejected guide callback for unknown curation_id: %r", curation_id)
                return None
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            snap = self._resolve_weather(user.weather_area_code, weather_override=weather_override)
            card_html, markup = render_guide_card(user, curation, snapshot=snap)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # Phase C plan filters are a strict allowlist.  This branch is below
        # the mandatory callback ACK and above the generic unknown callback
        # rejection, so malformed `yolo:plan:*` values never reach the DB.
        if data in ALLOWED_PLAN_CALLBACKS:
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            query = ALLOWED_PLAN_CALLBACKS[data]
            result = plan_curations(
                user,
                self.db.list_active_curations(),
                query,
                snapshot=self._resolve_weather(user.weather_area_code, weather_override=weather_override),
                ref_date=ref_date,
                user_stats=self.db.get_user_curation_stats(chat_id),
            )
            card_html, markup = render_plan_card(user, result)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 1g. Budget cap toggle (exact whitelist, above unknown rejection) (`yolo:bud:<all|30000|50000|100000>`)
        if data in ALLOWED_BUDGET_CALLBACKS:
            user = self.db.set_user_max_budget(chat_id, ALLOWED_BUDGET_CALLBACKS[data])
            card_html, markup = render_more_card_with_budget(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 1h. 이동수단 / 주간 추천 개수 toggles (exact whitelist, above unknown rejection)
        if data in ALLOWED_TRANSPORT_CALLBACKS:
            user = self.db.set_user_transport_mode(chat_id, ALLOWED_TRANSPORT_CALLBACKS[data])
            card_html, markup = render_more_card_with_budget(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )
        if data in ALLOWED_WEEKLY_LIMIT_CALLBACKS:
            user = self.db.set_user_weekly_limit(chat_id, ALLOWED_WEEKLY_LIMIT_CALLBACKS[data])
            card_html, markup = render_more_card_with_budget(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        if data not in ALLOWED_STATIC_CALLBACKS:
            logger.warning("Rejected unknown callback_data: %r", data)
            return None

        # 2. Menu / Archetype switcher (`yolo:menu`)
        if data == "yolo:menu":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            card_html, markup = render_onboarding_card(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 2a. Settings & more (`yolo:more`)
        if data == "yolo:more":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            card_html, markup = render_more_card_with_budget(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 2a-2. Help (`yolo:help`) — same dedicated card as `/help`
        if data == "yolo:help":
            card_html, markup = render_help_card(self.db.get_user(chat_id))
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 2b. Area menu (`yolo:area:menu`)
        if data == "yolo:area:menu":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            card_html, markup = render_area_menu_card(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 2c. Profile / MBTI / Solo Level menu (`yolo:profile`)
        if data == "yolo:profile":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            card_html, markup = render_profile_card(user)
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 2d. Saved & Done Locker (`yolo:view:saved`)
        if data == "yolo:view:saved":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            locker = self.db.get_user_locker(chat_id)
            by_id = {c.id: c for c in self.db.list_active_curations()}
            saved_items = [by_id[cid] for cid in locker["saved"] if cid in by_id]
            done_items = [by_id[cid] for cid in locker["done"] if cid in by_id]
            snap = self._resolve_weather(user.weather_area_code, weather_override=weather_override)
            card_html, markup = render_saved_locker_card(
                user, saved_items, done_items, snapshot=snap
            )
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        # 3. View Weekend Curations (`yolo:view:weekend`)
        if data == "yolo:view:weekend":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 3b. Rotate to Next Curations (`yolo:view:next`)
        if data == "yolo:view:next":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            _, last_ids = self.db.get_last_seen_batch(chat_id)
            skip_now = datetime.now(KST)
            for idx, cur_id in enumerate(last_ids):
                ev = f"cb:{cb_id}:skip:{idx}:{cur_id}" if cb_id else None
                self.db.log_curation_action(chat_id, cur_id, "SKIP", event_key=ev, now=skip_now)
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 4. Preview Rainy/Severe Weather Fallback (`yolo:view:rain`)
        if data == "yolo:view:rain":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            rain_snap = WeatherSnapshot(
                area_code=user.weather_area_code,
                weather_class=WeatherClass.RAIN,
                pop_percent=80,
                precip_mm=12.0,
                feels_like_c=16.0,
            )
            return self._edit_curation_card(
                user, message_id, weather_override=rain_snap, ref_date=ref_date
            )

        # 5. Toggle Weather Fallback (`yolo:cfg:fb:0` or `yolo:cfg:fb:1`)
        if data in ("yolo:cfg:fb:0", "yolo:cfg:fb:1"):
            enable = data.endswith(":1")
            user = self.db.set_weather_fallback(chat_id, enable)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        # 6. Unsubscribe 2-Step In-Place Confirmation (`yolo:unsub:ask`, `ok`, `no`)
        if data == "yolo:unsub:ask":
            card_html, markup = render_unsub_confirm_card()
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        if data == "yolo:unsub:ok":
            if self.on_unsubscribe is not None:
                # Platform SSOT first: never mark the local profile cancelled while
                # the platform subscription is still active.
                try:
                    platform_ok = bool(self.on_unsubscribe(chat_id))
                except Exception as exc:
                    logger.warning("[YOLO] on_unsubscribe hook failed for %s: %s", chat_id, exc)
                    platform_ok = False
                if not platform_ok:
                    return self.channel.safe_edit_or_send(
                        chat_id,
                        message_id,
                        "⚠️ <b>구독 해지를 처리하지 못했어요.</b>\n잠시 후 다시 시도해 주세요.",
                        reply_markup={
                            "inline_keyboard": [
                                [
                                    tg_btn(NAV_REFRESH, "yolo:unsub:ask"),
                                    tg_btn(NAV_BACK, "yolo:view:weekend"),
                                ]
                            ]
                        },
                    )
            self.db.unsubscribe_user(chat_id)
            card_html, markup = render_unsubscribed_card()
            return self.channel.safe_edit_or_send(
                chat_id, message_id, card_html, reply_markup=markup
            )

        if data == "yolo:unsub:no":
            user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)
            if user.archetype is None:
                card_html, markup = render_onboarding_card(user)
                return self.channel.safe_edit_or_send(
                    chat_id, message_id, card_html, reply_markup=markup
                )
            return self._edit_curation_card(
                user, message_id, weather_override=weather_override, ref_date=ref_date
            )

        return None

    # ------------------------------------------------------------------
    # 집콕·OTT 3-slot recommender (`/ott`, `yo:*`)
    # ------------------------------------------------------------------
    def _ott_catalog(self) -> OttCatalog:
        if self._ott_catalog_value is None:
            self._ott_catalog_value = get_default_catalog()
        return self._ott_catalog_value

    def _ott_now(self) -> datetime:
        return self._ott_clock() if self._ott_clock is not None else datetime.now(KST)

    def _ott_reply(
        self,
        chat_id: str,
        message_id: Any,
        card_html: str,
        markup: dict[str, Any],
        shown_ids: Optional[list[str]] = None,
    ) -> Optional[dict[str, Any]]:
        if message_id is None:
            resp = self.channel.send_message(chat_id, card_html, reply_markup=markup)
        else:
            resp = self.channel.safe_edit_or_send(chat_id, message_id, card_html, reply_markup=markup)
        if shown_ids and resp is not None and resp.get("ok", True):
            self.db.log_ott_shown(chat_id, shown_ids)
        return resp

    def _ott_recommendation(
        self,
        user: YoloUserProfile,
        message_id: Any,
        rotate: bool = False,
        notice: str = "",
    ) -> Optional[dict[str, Any]]:
        if not parse_platforms(user.ott_platforms):
            card_html, markup = render_ott_platform_card((), warn_empty=True)
            return self._ott_reply(user.chat_id, message_id, card_html, markup)
        stats = self.db.get_user_ott_stats(user.chat_id)
        soft = [cid for batch in stats.get("recent_shown", []) for cid in batch] if rotate else []
        rec = recommend_ott_3slots(
            user.ott_platforms,
            mood=user.ott_mood,
            runtime=user.ott_runtime,
            anchor_id=user.ott_anchor_id,
            stats=stats,
            soft_exclude_ids=soft,
            catalog=self._ott_catalog(),
        )
        card_html, markup = render_ott_card(user, rec, now=self._ott_now(), notice=notice)
        return self._ott_reply(
            user.chat_id, message_id, card_html, markup, shown_ids=[p.content.id for p in rec.picks]
        )

    def _ott_entry(self, user: YoloUserProfile, message_id: Any) -> Optional[dict[str, Any]]:
        """Configured -> 3-slot card directly (with `⚙️ 취향 수정`); otherwise step 1 platform picker."""
        if parse_platforms(user.ott_platforms):
            return self._ott_recommendation(user, message_id)
        card_html, markup = render_ott_platform_card(())
        return self._ott_reply(user.chat_id, message_id, card_html, markup)

    def _handle_ott_callback(
        self, chat_id: str, message_id: Any, data: str
    ) -> Optional[dict[str, Any]]:
        """`yo:*` router. Every value is allowlist-validated before the first DB call."""
        parts = data.split(":")
        head = parts[1] if len(parts) > 1 else ""
        catalog = self._ott_catalog()

        # --- validation (no DB) -------------------------------------------------
        if data in ("yo:menu", "yo:cfg", "yo:go", "yo:next", "yo:p:go", "yo:a:skip"):
            pass
        elif head == "p" and len(parts) == 3 and parts[2] in PLATFORM_CODES:
            pass
        elif head == "a" and len(parts) == 3 and parts[2] in {a.id for a in catalog.anchors()}:
            pass
        elif head == "m" and len(parts) == 3 and parts[2] in MOOD_CODES:
            pass
        elif head == "t" and len(parts) == 3 and parts[2] in RUNTIME_CODES:
            pass
        elif head == "f" and len(parts) == 4 and catalog.get(parts[2]) and parts[3] in ("ok", "sn", "bd"):
            pass
        elif head == "r" and len(parts) == 4 and catalog.get(parts[2]) and parts[3] in DISLIKE_REASONS:
            pass
        elif head == "why" and len(parts) == 3 and catalog.get(parts[2]):
            pass
        else:
            logger.warning("Rejected unknown OTT callback_data: %r", data)
            return None

        user = self.db.get_user(chat_id) or self.db.upsert_onboarding_user(chat_id)

        if data == "yo:menu":
            return self._ott_entry(user, message_id)

        if data == "yo:cfg":
            card_html, markup = render_ott_platform_card(parse_platforms(user.ott_platforms))
            return self._ott_reply(chat_id, message_id, card_html, markup)

        if data == "yo:p:go":
            if not parse_platforms(user.ott_platforms):
                card_html, markup = render_ott_platform_card((), warn_empty=True)
                return self._ott_reply(chat_id, message_id, card_html, markup)
            card_html, markup = render_ott_anchor_card(user, catalog.anchors())
            return self._ott_reply(chat_id, message_id, card_html, markup)

        if head == "p":
            current = set(parse_platforms(user.ott_platforms))
            current ^= {parts[2]}
            user = self.db.set_user_ott_prefs(chat_id, platforms=format_platforms(current))
            card_html, markup = render_ott_platform_card(parse_platforms(user.ott_platforms))
            return self._ott_reply(chat_id, message_id, card_html, markup)

        if head == "a":
            anchor_id = "" if parts[2] == "skip" else parts[2]
            user = self.db.set_user_ott_prefs(chat_id, anchor_id=anchor_id)
            card_html, markup = render_ott_mood_card(user)
            return self._ott_reply(chat_id, message_id, card_html, markup)

        if head == "m":
            user = self.db.set_user_ott_prefs(chat_id, mood=parts[2])
            card_html, markup = render_ott_mood_card(user)
            return self._ott_reply(chat_id, message_id, card_html, markup)

        if head == "t":
            user = self.db.set_user_ott_prefs(chat_id, runtime=parts[2])
            card_html, markup = render_ott_mood_card(user)
            return self._ott_reply(chat_id, message_id, card_html, markup)

        if data == "yo:go":
            return self._ott_recommendation(user, message_id)

        if data == "yo:next":
            return self._ott_recommendation(user, message_id, rotate=True)

        if head == "f":
            content = catalog.get(parts[2])
            if content is None:  # validated above; defensive only
                return None
            verdict = parts[3]
            if verdict == "bd":
                self.db.log_ott_feedback(chat_id, content.id, "DISLIKED")
                card_html, markup = render_ott_dislike_reason_card(content)
                return self._ott_reply(chat_id, message_id, card_html, markup)
            if verdict == "ok":
                self.db.log_ott_feedback(chat_id, content.id, "LIKED")
                notice = "좋아요를 취향에 반영했어요."
            else:
                self.db.log_ott_feedback(chat_id, content.id, "SEEN")
                notice = "이미 본 작품은 빼고 다시 골랐어요."
            return self._ott_recommendation(user, message_id, notice=notice)

        if head == "r":
            content = catalog.get(parts[2])
            if content is None:
                return None
            reason = DISLIKE_REASONS[parts[3]]
            self.db.log_ott_feedback(chat_id, content.id, "DISLIKED", reason=reason)
            notice = f"'{DISLIKE_REASON_LABELS[reason]}' 이유를 반영했어요."
            return self._ott_recommendation(user, message_id, notice=notice)

        if head == "why":
            content = catalog.get(parts[2])
            if content is None:
                return None
            anchor =catalog.get(user.ott_anchor_id) if user.ott_anchor_id else None
            card_html, markup = render_ott_why_card(
                content,
                catalog.availability.get(content.id),
                anchor=anchor,
                selected_platforms=parse_platforms(user.ott_platforms),
                now=self._ott_now(),
            )
            return self._ott_reply(chat_id, message_id, card_html, markup)

        return None

    def dispatch_weekly_briefings(
        self,
        snapshot: Optional[WeatherSnapshot] = None,
        ref_date: Optional[date] = None,
        dispatch_type: str = "WEEKLY_REGULAR",
    ) -> dict[str, Any]:
        """Dispatches weekly briefings to all ACTIVE users with `UNIQUE(chat_id, week_key, dispatch_type)` safety.
        Looks up weather per user `weather_area_code` when `snapshot` is not overridden."""
        week_key = get_iso_week_key(ref_date)
        season = get_kst_season(ref_date)
        curations = self.db.list_active_curations()
        users = self.db.list_active_users()

        area_snapshots: dict[str, WeatherSnapshot] = {}
        user_matches: dict[str, MatchResult] = {}
        payloads: list[tuple[str, str, str, Optional[dict[str, Any]]]] = []
        for user in users:
            if user.archetype is None:
                continue
            area = user.weather_area_code
            if snapshot is not None:
                snap = snapshot
            else:
                if area not in area_snapshots:
                    area_snapshots[area] = self._resolve_weather(area)
                snap = area_snapshots[area]
            user_stats = self.db.get_user_curation_stats(user.chat_id)
            match = match_curations(
                user,
                curations,
                snapshot=snap,
                target_season=season,
                ref_date=ref_date,
                user_stats=user_stats,
            )
            user_matches[user.chat_id] = match
            card_html, markup = render_curation_card_explained(user, match)
            payloads.append((user.chat_id, user.archetype.value, card_html, markup))

        before_sent = {
            uid for uid in user_matches
            if self.db.get_dispatch_status(uid, week_key, dispatch_type) == "SENT"
        }
        stats = self.dispatcher.dispatch_batch(
            channel=self.channel,
            db=self.db,
            week_key=week_key,
            dispatch_type=dispatch_type,
            payloads=payloads,
        )
        for uid, match in user_matches.items():
            if uid not in before_sent and self.db.get_dispatch_status(uid, week_key, dispatch_type) == "SENT":
                self._record_seen_items(uid, match)
        stats["week_key"] = week_key
        stats["season"] = season.value
        return stats
