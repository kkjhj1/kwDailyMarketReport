"""chungyak_bot interactive UX + alert service.

Interactive ([TG-04]): every callback is ACKed first (once), `callback_data` is ASCII `cy:...` <= 64 bytes,
screens are edited in place, and the destructive profile reset uses an in-place 2-step confirm.

Alert service ([PROD-LIVE]):
- CUSTOM_MATCH: profile x open notice -> 3-state eligibility -> `should_notify`; sent immediately, except
  in quiet hours (22:00~07:30 KST) where it is ledgered as QUEUED_MORNING (scheduled 08:00 KST).
- REGULAR_DAILY: pure market digest filtered only by `RegularSubPrefs` (지역·유형·금액·평형·D-1); it never
  consults `UserProfile` / `EligibilityEngine`. CUSTOM_MATCH SENT/UNKNOWN still suppresses the same revision.
- QUEUED_MORNING bundle + REGULAR_DAILY digest are sent only by CRON_TICK inside 08:00 <= now < 08:15 KST.
- STARTUP_INIT never sends (no compensatory redelivery); due QUEUED_MORNING rows whose window passed are
  closed as FAILED(WINDOW_MISSED).
- Every live send requires the alerts.sqlite3 active-subscription cross-check; failure -> BLOCKED (0 sends).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
import os
import re
import secrets
import threading
import time as _time
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

from chungyak_brief.channels.telegram import (
    MAX_HTML_CHARS,
    MAX_VISIBLE_CHARS,
    _clip,
    callback_ok,
    esc,
    measure_message,
    render_lh_sources_block,
    render_market_block,
    render_notice_block,
    split_blocks,
)
from market_brief.channels.tg_ui_style import (
    NAV_BACK,
    NAV_DELETE,
    NAV_HOME,
    NAV_LIST,
    NAV_NEXT,
    NAV_PORTAL,
    NAV_REFRESH,
    NAV_SETTINGS,
    tg_btn,
    tg_confirm_row,
    tg_fit_rows,
    tg_footer,
    tg_pager,
    tg_url_btn,
)
from chungyak_brief.channels.telegram_limiter import SafeTelegramDispatcher, TelegramRateLimiter
from chungyak_brief.channels.watch_telegram import COMMANDS_RADAR, WatchRadarUI
from chungyak_brief.eligibility import EligibilityEngine, should_notify
from chungyak_brief.models import (
    _SIDO_ALIASES,
    AREA_BUCKET_LABELS,
    AREA_BUCKETS,
    BIRTH_YEAR_MAX,
    BIRTH_YEAR_MIN,
    CHUNGYAK_SCORE_MAX,
    CHUNGYAK_SCORE_MIN,
    SIDO_CODES,
    SIDO_NAME_TO_CODE,
    SPECIAL_SUPPLY_TYPES,
    AccountType,
    ChannelType,
    ChungyakNotice,
    DeliveryStatus,
    EligibilityStatus,
    HouseType,
    RegularSubPrefs,
    TriggerContext,
    UserProfile,
    decimal_text,
    to_decimal,
)
from chungyak_brief.storage.db import ChungyakDatabase, SubscriptionGateBlocked
from chungyak_brief.watch_radar import WatchRadar

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
PORTAL_MENU_URL = "https://t.me/KwMenu_bot?start=from_sub"
QUIET_START = time(22, 0)
QUIET_END = time(7, 30)
MORNING_SLOT = time(8, 0)
MORNING_WINDOW_MINUTES = 15
KST_FMT = "%Y-%m-%d %H:%M:%S"
DISCLAIMER = "ℹ️ 최종 자격은 입주자모집공고 원문으로 확인하세요."
DAILY_DIGEST_LIMIT = 8
CUSTOM_MATCH_LIMIT = 8  # per-chat cap for one CUSTOM_MATCH bundle; overflow stays undelivered (next tick)
LIST_VIEW_LIMIT = 5  # legacy constant (pre-pagination); `/today` now pages LIST_PAGE_SIZE slim cards
LIST_PAGE_SIZE = 3
LIST_PAGE_MAX_DIGITS = 4


# =========================================================================================================
# Time policy helpers
# =========================================================================================================
def to_kst(now: Optional[datetime] = None) -> datetime:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(KST)


def is_quiet_hours(now_kst: datetime) -> bool:
    t = now_kst.timetz().replace(tzinfo=None)
    return t >= QUIET_START or t < QUIET_END


def next_morning_slot(now_kst: datetime) -> datetime:
    t = now_kst.timetz().replace(tzinfo=None)
    day = now_kst.date() + (timedelta(days=1) if t >= QUIET_START else timedelta(days=0))
    return datetime.combine(day, MORNING_SLOT, tzinfo=KST)


def in_morning_window(now_kst: datetime) -> bool:
    start = datetime.combine(now_kst.date(), MORNING_SLOT, tzinfo=KST)
    return start <= now_kst < start + timedelta(minutes=MORNING_WINDOW_MINUTES)


def is_deadline_d1(notice: ChungyakNotice, today: date) -> bool:
    return notice.receipt_end is not None and notice.receipt_end == today + timedelta(days=1)


REGULAR_EXCLUDED_HOUSE_TYPES: frozenset[HouseType] = frozenset({HouseType.OFFICETEL, HouseType.URBAN_LIFE})


def filter_regular_notices(
    notices: list[ChungyakNotice], prefs: RegularSubPrefs, today: date
) -> list[ChungyakNotice]:
    """REGULAR_DAILY pure market filter — decoupled from `UserProfile` / `EligibilityEngine`.

    - Category: MOOSUNWI -> `moosunwi`, PUBLIC -> `public`, APT_GENERAL/IMUI/CANCEL_RE -> `general`.
    - Region: `regions=None` -> 전국; otherwise notice `region_sido` must be selected (unknown region kept).
    - Price: `max_price_eok=None` -> 제한없음; otherwise notice `min_price_eok <= max` (unpublished price kept).
    - Area: `areas=None` -> all; otherwise the notice's min~max area span must touch a selected bucket
      (~59: <60, 84: 60~85, 85+: >85). Unknown area is never excluded (unknown != false).
    - D-1 (`deadline_d1`) is additive, never a narrowing filter on top of categories:
        * with >= 1 category ON  -> category AND area match; D-1 notices are moved to the front.
        * with every category OFF -> only notices whose receipt ends tomorrow (any category) AND area match.
        * every category OFF and D-1 OFF -> nothing.
    """
    any_category = prefs.moosunwi or prefs.public or prefs.general
    picked = []
    for n in notices:
        if n.house_type in REGULAR_EXCLUDED_HOUSE_TYPES:
            continue  # 정기 다이제스트는 아파트 공고만 (오피스텔·도시형은 맞춤 옵트인 전용)
        if not (prefs.wants_area(n) and prefs.wants_region(n) and prefs.wants_price(n)):
            continue
        if any_category:
            if prefs.wants_type(n.notice_type):
                picked.append(n)
        elif prefs.deadline_d1 and is_deadline_d1(n, today):
            picked.append(n)
    if prefs.deadline_d1:
        picked.sort(key=lambda n: 0 if is_deadline_d1(n, today) else 1)  # stable: keeps receipt order otherwise
    return picked


# =========================================================================================================
# One-line condition parser (pure; never touches the DB)
# =========================================================================================================
_SIDO_TERMS: tuple[tuple[str, str], ...] = tuple(sorted(
    [(name, name) for name in SIDO_NAME_TO_CODE] + list(_SIDO_ALIASES.items()),
    key=lambda kv: -len(kv[0]),
))
_SPECIAL_TERMS: tuple[tuple[str, str], ...] = (
    ("신혼", "NEWLYWED"), ("생애최초", "FIRST_LIFE"), ("생초", "FIRST_LIFE"), ("다자녀", "MULTI_CHILD"),
    ("신생아", "NEWBORN"), ("청년", "YOUTH"), ("노부모", "ELDERLY_PARENT"),
)
_RE_PRICE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,2})?)\s*억")
_RE_MONTHS = re.compile(r"(?<![\d.])(\d{1,3})\s*개월")
_RE_YEARS = re.compile(r"(?<![\d.])(\d{1,2})\s*년")
_RE_PYEONG = re.compile(r"(?<![\d.])(\d{1,3})\s*평")
_RE_AREA = re.compile(r"(?<![\d.])(\d{2,3})(?:\.\d+)?\s*(?:㎡|m²|m2|제곱미터|형|타입)?\s*(\+|이상|초과)?(?![\d.])")
# 맞춤 프로필 전용 항목 (면적/기간 패턴보다 먼저 추출해 숫자가 오인되지 않게 한다)
_RE_BIRTH = re.compile(r"(?<![\d.])(\d{4}|\d{2})\s*년\s*생")
_RE_SCORE = re.compile(r"가점\s*(\d{1,2})(?![\d.])\s*점?")
_RE_RAMT = re.compile(r"인정\s*금액\s*(\d{1,6})(?![\d.])\s*만?\s*원?")
# 민영 예치금(만원; 인정금액과 별개) / 공공 납입 횟수 / 거주기간(년) — "N년"이 통장기간으로 오인되지 않게 먼저 추출
_RE_DEPOSIT = re.compile(r"예치\s*금?\s*(\d{1,3}(?:,\d{3})+|\d{1,5})(?![\d.,])\s*만?\s*원?")
_RE_PAYMENT = re.compile(r"(?:납입\s*)?(?<![\d.])(\d{1,3})\s*회")
_RE_RESIDENCE = re.compile(r"거주\s*(\d{1,2})(?![\d.])\s*년|(?<![\d.])(\d{1,2})\s*년\s*거주")
DEPOSIT_PARSE_MAX_MANWON = 10000
PAYMENT_PARSE_MAX = 600
RESIDENCE_PARSE_MAX_YEARS = 80
_ACCOUNT_TERMS: tuple[tuple[str, str], ...] = (
    ("주택청약종합저축", "COMPREHENSIVE"), ("종합저축", "COMPREHENSIVE"), ("종합통장", "COMPREHENSIVE"),
    ("청약저축", "SAVINGS"), ("청약예금", "DEPOSIT"), ("청약부금", "INSTALLMENT"),
)


def _area_to_bucket(value: int, plus: bool = False) -> Optional[str]:
    if not 20 <= value <= 300:
        return None
    if plus and value >= 85:
        return "85+"
    if value < 60:
        return "59"
    return "84" if value <= 85 else "85+"


def _pyeong_to_bucket(value: int) -> Optional[str]:
    """Market convention (공급면적 평형): 24평형≈59㎡, 34평형≈84㎡, 그 이상 = 85㎡+."""
    if not 5 <= value <= 100:
        return None
    if value <= 28:
        return "59"
    return "84" if value <= 36 else "85+"


def parse_condition_text(text: str) -> dict[str, Any]:
    """Free text ("서울 84 9억 무주택 24개월 신혼") -> recognized conditions. Pure function, no DB access.

    Keys (present only when recognized): preferred_regions (list[str], [] = 전국), areas (list[str] buckets),
    max_price_eok (Decimal), is_homeless, is_household_head (bool), account_months (int),
    special_types (list[str]), moosunwi_only (True), birth_year (int, "1990년생"), chungyak_score (int, "가점 65"),
    recognized_amount_manwon (int, "인정금액 1200만"), account_type (str enum value, "청약예금"),
    deposit_manwon (int, "예치금 1000만"; 인정금액과 별개), payment_count (int, "24회"/"납입 12회"),
    residence_years (int, "거주 2년"/"2년거주").
    Unrecognized text -> {}.
    """
    raw = str(text or "").strip()
    if not raw or raw.startswith("/") or len(raw) > 300:
        return {}
    work = raw.lower()
    out: dict[str, Any] = {}

    regions: list[str] = []
    for term, sido in _SIDO_TERMS:
        if term in work:
            if sido not in regions:
                regions.append(sido)
            work = work.replace(term, " ")
    if regions:
        out["preferred_regions"] = sorted(regions, key=lambda s: list(SIDO_NAME_TO_CODE).index(s))
    elif "전국" in work:
        out["preferred_regions"] = []

    def _take(pattern: re.Pattern[str], fn: Callable[[re.Match[str]], None]) -> None:
        nonlocal work
        for m in list(pattern.finditer(work)):
            fn(m)
        work = pattern.sub(" ", work)

    def _price(m: re.Match[str]) -> None:
        dec = to_decimal(m.group(1))
        if dec is not None and Decimal("0") < dec <= Decimal("100"):
            out["max_price_eok"] = dec

    def _months(m: re.Match[str]) -> None:
        v = int(m.group(1))
        if 1 <= v <= 600:
            out["account_months"] = v

    def _years(m: re.Match[str]) -> None:
        v = int(m.group(1))
        if 1 <= v <= 30 and "account_months" not in out:
            out["account_months"] = v * 12

    def _birth(m: re.Match[str]) -> None:
        raw_year = m.group(1)
        year = int(raw_year)
        if len(raw_year) == 2:
            year += 2000 if year <= 25 else 1900
        if BIRTH_YEAR_MIN <= year <= BIRTH_YEAR_MAX:
            out["birth_year"] = year

    def _score(m: re.Match[str]) -> None:
        v = int(m.group(1))
        if CHUNGYAK_SCORE_MIN <= v <= CHUNGYAK_SCORE_MAX:
            out["chungyak_score"] = v

    def _ramt(m: re.Match[str]) -> None:
        out["recognized_amount_manwon"] = int(m.group(1))

    def _deposit(m: re.Match[str]) -> None:
        v = int(m.group(1).replace(",", ""))
        if 1 <= v <= DEPOSIT_PARSE_MAX_MANWON:
            out["deposit_manwon"] = v

    def _payment(m: re.Match[str]) -> None:
        v = int(m.group(1))
        if 1 <= v <= PAYMENT_PARSE_MAX:
            out["payment_count"] = v

    def _residence(m: re.Match[str]) -> None:
        v = int(m.group(1) or m.group(2))
        if 0 <= v <= RESIDENCE_PARSE_MAX_YEARS:
            out["residence_years"] = v

    for term, code in _ACCOUNT_TERMS:  # longest/most specific first ("주택청약종합저축" before "청약저축")
        if term in work:
            out.setdefault("account_type", code)
            work = work.replace(term, " ")

    _take(_RE_BIRTH, _birth)
    _take(_RE_SCORE, _score)
    _take(_RE_RAMT, _ramt)
    _take(_RE_DEPOSIT, _deposit)
    _take(_RE_PAYMENT, _payment)
    _take(_RE_RESIDENCE, _residence)

    areas: set[str] = set()

    def _pyeong(m: re.Match[str]) -> None:
        b = _pyeong_to_bucket(int(m.group(1)))
        if b:
            areas.add(b)

    def _area(m: re.Match[str]) -> None:
        b = _area_to_bucket(int(m.group(1)), plus=bool(m.group(2)))
        if b:
            areas.add(b)

    _take(_RE_PRICE, _price)
    _take(_RE_MONTHS, _months)
    _take(_RE_YEARS, _years)
    _take(_RE_PYEONG, _pyeong)
    _take(_RE_AREA, _area)
    if areas:
        out["areas"] = [b for b in AREA_BUCKETS if b in areas]

    if "무주택" in work:
        out["is_homeless"] = True
    elif "유주택" in work:
        out["is_homeless"] = False
    if "세대주" in work:
        out["is_household_head"] = True
    elif "세대원" in work:
        out["is_household_head"] = False
    specials = sorted({code for term, code in _SPECIAL_TERMS if term in work})
    if specials:
        out["special_types"] = specials
    if "줍줍" in work or "무순위" in work:
        out["moosunwi_only"] = True
    return out


# In-memory draft store for the one-line parser. Module-level because the platform manager builds a fresh
# ChungyakInteractiveBot per update. Drafts are never persisted; they expire after DRAFT_TTL_SECONDS.
DRAFT_TTL_SECONDS = 600
DRAFT_MAX_ENTRIES = 2000
_DRAFTS: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_DRAFTS_LOCK = threading.Lock()


def is_private_chat(chat: dict[str, Any]) -> bool:
    """`chat.type == "private"`; when the type is absent (tests/legacy), a non-negative chat id counts as private.
    Groups / supergroups / channels never reach the free-text parser."""
    ctype = str((chat or {}).get("type") or "").strip().lower()
    if ctype:
        return ctype == "private"
    cid = str((chat or {}).get("id") or "").strip()
    return bool(cid) and not cid.startswith("-")


def _draft_put(chat_id: str, parsed: dict[str, Any], now: float) -> str:
    nonce = secrets.token_hex(4)  # 8 ASCII chars
    with _DRAFTS_LOCK:
        for key in [k for k, (exp, _) in _DRAFTS.items() if exp <= now or k[0] == chat_id]:
            _DRAFTS.pop(key, None)  # expired, or superseded by this chat's newer draft
        while len(_DRAFTS) >= DRAFT_MAX_ENTRIES:
            _DRAFTS.pop(next(iter(_DRAFTS)))
        _DRAFTS[(chat_id, nonce)] = (now + DRAFT_TTL_SECONDS, dict(parsed))
    return nonce


def _draft_pop(chat_id: str, nonce: str, now: float) -> Optional[dict[str, Any]]:
    """Single-use: removes the draft; returns None for unknown/foreign/expired nonces."""
    with _DRAFTS_LOCK:
        entry = _DRAFTS.pop((chat_id, nonce), None)
    if entry is None or entry[0] <= now:
        return None
    return entry[1]


# =========================================================================================================
# Alert service
# =========================================================================================================
class ChungyakAlertService:
    def __init__(
        self,
        db: ChungyakDatabase,
        channel: Any,
        dispatcher: Optional[SafeTelegramDispatcher] = None,
        engine: Optional[EligibilityEngine] = None,
        active_chat_ids_provider: Optional[Callable[[], set[str]]] = None,
        include_samples: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.db = db
        self.channel = channel
        self.dispatcher = dispatcher or SafeTelegramDispatcher()
        self.engine = engine or EligibilityEngine()
        self.active_chat_ids_provider = active_chat_ids_provider
        self.include_samples = include_samples
        self.dry_run = dry_run

    # ------------------------------------------------------------------ public entry
    def run_tick(self, trigger: TriggerContext | str = TriggerContext.CRON_TICK, now: Optional[datetime] = None) -> dict[str, Any]:
        trig = TriggerContext(trigger)
        now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_kst = to_kst(now_utc)
        stats: dict[str, Any] = {
            "trigger": trig.value,
            "now_kst": now_kst.strftime(KST_FMT),
            "dry_run": self.dry_run,
            "blocked": False,
            "blocked_reason": None,
            "lease_expired_to_unknown": 0,
            "window_missed": 0,
            "morning_bundle": {"chats": 0, "sent": 0, "unknown": 0, "failed": 0},
            "regular_daily": {"chats": 0, "sent": 0, "unknown": 0, "failed": 0, "notices": 0},
            "custom": {"matched": 0, "queued_morning": 0, "sent": 0, "unknown": 0, "failed": 0},
            "planned": [],
        }

        if not self.dry_run:
            stats["lease_expired_to_unknown"] = self.db.sweep_expired_leases(now=now_utc)
            cutoff = (now_kst - timedelta(minutes=MORNING_WINDOW_MINUTES)).strftime(KST_FMT)
            stats["window_missed"] = self.db.expire_missed_morning(cutoff, now=now_utc)

        if trig == TriggerContext.STARTUP_INIT:
            return stats  # [PROD-LIVE] §2: restart/deploy never triggers sends.

        try:
            active = self._active_chat_ids()
        except SubscriptionGateBlocked as exc:
            stats["blocked"] = True
            stats["blocked_reason"] = str(exc)
            logger.warning("[PROD-LIVE] chungyak dispatch BLOCKED: %s", exc)
            return stats

        if trig == TriggerContext.CRON_TICK and in_morning_window(now_kst):
            self._send_morning_bundles(active, now_utc, now_kst, stats)
            self._send_regular_daily(active, now_utc, now_kst, stats)

        self._process_custom_matches(active, trig, now_utc, now_kst, stats)
        return stats

    # ------------------------------------------------------------------ internals
    def _active_chat_ids(self) -> set[str]:
        if self.active_chat_ids_provider is None:
            raise SubscriptionGateBlocked("active subscription provider not configured")
        return {str(c) for c in self.active_chat_ids_provider()}

    def _open_notices(self, today: date) -> list[ChungyakNotice]:
        return self.db.list_open_notices(today, include_samples=self.include_samples)

    def _keyboard(self, profile: Optional[UserProfile] = None) -> dict[str, Any]:
        rows: list[list[dict[str, Any]]] = [[
            _btn("⚙️ 내 조건", "cy:home"),
            _btn("📋 진행중 공고", "cy:list"),
        ]]
        web = portal_web_url(profile)
        if web:
            rows.append([tg_url_btn("🌐 웹에서 크게 보기", web)])
        return {"inline_keyboard": rows}

    def _send_bundle(
        self,
        chat_id: str,
        header: str,
        items: list[tuple[ChungyakNotice, Any, dict[str, Any]]],
        now_utc: datetime,
        bucket: dict[str, Any],
        profile: Optional[UserProfile] = None,
    ) -> None:
        """items: [(notice, eligibility_result|None, ledger_row{delivery_key, lease_token})].

        1건 = full detail block, 2건 이상 = 3-line slim cards (TG_DIVIDER 구분). `profile` (CUSTOM_MATCH only)
        personalizes the `🌐 웹에서 크게 보기` URL with non-PII filters; REGULAR_DAILY passes None (base URL)."""
        today = to_kst(now_utc).date()
        compact = len(items) >= 2
        blocks = [render_notice_block(n, r, compact=compact, today=today) for n, r, _ in items]
        keyboard = self._keyboard(profile)
        for html_text, idxs in split_blocks(header, blocks, DISCLAIMER):
            status, msg_id, err = self.dispatcher.send_one(self.channel, chat_id, html_text, reply_markup=keyboard)
            for i in idxs:
                row = items[i][2]
                self.db.finalize_delivery(
                    row["delivery_key"], row["lease_token"], status,
                    provider_msg_id=msg_id, error_detail=err, now=now_utc,
                )
            key = {"SENT": "sent", "UNKNOWN": "unknown"}.get(status, "failed")
            bucket[key] += 1

    def _send_morning_bundles(self, active: set[str], now_utc: datetime, now_kst: datetime, stats: dict[str, Any]) -> None:
        bucket = stats["morning_bundle"]
        if self.dry_run:
            for row in self.db.list_deliveries(status=DeliveryStatus.QUEUED_MORNING.value):
                if str(row.get("scheduled_at_kst") or "") <= now_kst.strftime(KST_FMT):
                    stats["planned"].append(("QUEUED_MORNING", row["chat_id"], row["notice_key"]))
            return
        claimed = self.db.claim_queued_morning(now_kst.strftime(KST_FMT), now=now_utc, trigger_context="CRON_TICK")
        by_chat: dict[str, list[dict[str, Any]]] = {}
        for row in claimed:
            by_chat.setdefault(str(row["chat_id"]), []).append(row)
        for chat_id, rows in by_chat.items():
            if chat_id not in active:
                for row in rows:
                    self.db.finalize_delivery(
                        row["delivery_key"], row["lease_token"], DeliveryStatus.FAILED,
                        error_detail="SUBSCRIPTION_INACTIVE: 구독 해지/비활성", now=now_utc,
                    )
                continue
            profile = self.db.get_profile(chat_id) or UserProfile(chat_id=chat_id)
            items = []
            for row in rows:
                notice = self.db.get_notice(row["notice_key"])
                if notice is None:
                    self.db.finalize_delivery(
                        row["delivery_key"], row["lease_token"], DeliveryStatus.FAILED,
                        error_detail="NOTICE_MISSING", now=now_utc,
                    )
                    continue
                items.append((notice, self.engine.evaluate(notice, profile), row))
            if not items:
                continue
            bucket["chats"] += 1
            header = f"🌅 <b>밤사이 맞춤 청약 알림</b> · <b>{len(items)}</b>건"
            rationale = custom_match_rationale_lines(profile, [r for _, r, _ in items])
            if rationale:
                header += "\n" + "\n".join(rationale)
            self._send_bundle(chat_id, header, items, now_utc, bucket, profile=profile)

    def _send_regular_daily(self, active: set[str], now_utc: datetime, now_kst: datetime, stats: dict[str, Any]) -> None:
        bucket = stats["regular_daily"]
        today = now_kst.date()
        notices = self._open_notices(today)
        for chat_id in self.db.list_regular_sub_chat_ids():
            if chat_id not in active:
                continue
            # 정기알림 = 순수 시장 다이제스트: RegularSubPrefs 만으로 거른다. UserProfile 자격 판정(INELIGIBLE 제외)이나
            # 관심지역·예산으로 거르지 않는다 (맞춤알림과 역할 분리). 자격 배지도 붙이지 않는다 (result=None).
            # 단, 프로필 관심지역/거주지는 '정렬 우선순위'로만 쓴다 (D-1 > 내 지역 > 원래 순서, 타 지역 제외 없음).
            prefs = self.db.get_regular_prefs(chat_id)
            candidates = filter_regular_notices(notices, prefs, today)
            unseen = [
                n for n in candidates
                # CUSTOM_MATCH (or earlier digest) already SENT/UNKNOWN/queued -> suppress
                if not self.db.is_notice_delivered(chat_id, n.notice_key, n.content_hash)
            ]
            profile = self.db.get_profile(chat_id)
            my_regions: set[str] = set()
            if profile is not None:
                my_regions.update(profile.preferred_regions or [])
                if profile.residence_sido:
                    my_regions.add(profile.residence_sido)
            if my_regions:
                unseen.sort(key=lambda n: (
                    0 if (prefs.deadline_d1 and is_deadline_d1(n, today)) else 1,
                    0 if n.region_sido in my_regions else 1,
                ))  # stable: keeps original order within each bucket
            picked: list[tuple[ChungyakNotice, Any]] = [(n, None) for n in unseen[:DAILY_DIGEST_LIMIT]]
            extra_count = len(unseen) - len(picked)
            if not picked:
                continue
            if self.dry_run:
                stats["planned"].extend(("REGULAR_DAILY", chat_id, n.notice_key) for n, _ in picked)
                continue
            items = []
            for notice, result in picked:
                lease = self.db.reserve_delivery(
                    chat_id=chat_id, notice_key=notice.notice_key, content_hash=notice.content_hash,
                    channel=ChannelType.REGULAR_DAILY, trigger_context="CRON_TICK", now=now_utc,
                )
                if lease is not None:
                    items.append((notice, result, lease))
            if not items:
                continue
            bucket["chats"] += 1
            bucket["notices"] += len(items)
            header = f"📰 <b>오늘의 청약 공고</b> · {now_kst.strftime('%m.%d')} · <b>{len(items)}</b>건"
            d1_count = sum(1 for n, _, _ in items if is_deadline_d1(n, today))
            if prefs.deadline_d1 and d1_count:
                header += f"\n⏰ 내일 마감 <b>{d1_count}</b>건 먼저 보여드려요"
            if extra_count > 0:
                header += f"\n📌 외 <b>{extra_count}</b>건 더 있음 · /calendar 에서 전체 확인"
            self._send_bundle(chat_id, header, items, now_utc, bucket)

    def _process_custom_matches(
        self, active: set[str], trig: TriggerContext, now_utc: datetime, now_kst: datetime, stats: dict[str, Any]
    ) -> None:
        bucket = stats["custom"]
        notices = self._open_notices(now_kst.date())
        if not notices:
            return
        quiet = is_quiet_hours(now_kst)
        queue_until = next_morning_slot(now_kst).strftime(KST_FMT) if quiet else None
        for profile in self.db.list_profiles():
            chat_id = profile.chat_id
            if chat_id not in active or not profile.alerts_on:
                continue
            matched_pairs = []
            for notice in notices:
                result = self.engine.evaluate(notice, profile)
                if not should_notify(result, profile):
                    continue
                if self.db.is_notice_delivered(chat_id, notice.notice_key, notice.content_hash):
                    continue
                matched_pairs.append((notice, result))
            # Reserve ONLY the capped slice: overflow notices stay undelivered (never falsely marked delivered).
            selected_pairs = matched_pairs[:CUSTOM_MATCH_LIMIT]
            extra_count = len(matched_pairs) - len(selected_pairs)
            items = []
            for notice, result in selected_pairs:
                bucket["matched"] += 1
                if self.dry_run:
                    stats["planned"].append(("QUEUE" if quiet else "CUSTOM_MATCH", chat_id, notice.notice_key))
                    continue
                lease = self.db.reserve_delivery(
                    chat_id=chat_id, notice_key=notice.notice_key, content_hash=notice.content_hash,
                    channel=ChannelType.CUSTOM_MATCH, trigger_context=trig.value, now=now_utc,
                    queue_until_kst=queue_until,
                )
                if lease is None:
                    continue
                if lease["status"] == DeliveryStatus.QUEUED_MORNING.value:
                    bucket["queued_morning"] += 1
                    continue
                items.append((notice, result, lease))
            if items:
                header = f"🔔 <b>맞춤 청약 알림</b> · <b>{len(items)}</b>건"
                if extra_count > 0:
                    header += f"\n📌 외 <b>{extra_count}</b>건 더 있음 · /calendar 에서 전체 확인"
                rationale = custom_match_rationale_lines(profile, [r for _, r, _ in items])
                if rationale:
                    header += "\n" + "\n".join(rationale)
                self._send_bundle(chat_id, header, items, now_utc, bucket, profile=profile)


NATIONWIDE_HINT = "📍 관심지역 미설정(전국) · /custom 에서 지역·면적·예산 설정 추천"


def custom_match_rationale_lines(profile: Optional[UserProfile], results: list[Any]) -> list[str]:
    """CUSTOM_MATCH header lines (HTML-escaped): applied-filter summary + 확인필요 caution + 전국 nudge.

    Line 1 `🧭 적용 조건: 지역 … · 예산 …억↓ · 면적 …㎡ · 자격확정만|확인필요 포함` (only filters actually set).
    Line 2 (optional) `🟡 확인필요 N건 …` when any result is PARTIAL_UNKNOWN.
    Line 3 (optional) NATIONWIDE_HINT when no preferred region AND not confirmed_only."""
    if profile is None:
        return []
    regions = [r for r in (profile.preferred_regions or []) if r]
    region_txt = "·".join(regions[:3]) + (f" 외 {len(regions) - 3}" if len(regions) > 3 else "") if regions else "전국"
    parts = [f"지역 {region_txt}"]
    price = to_decimal(profile.max_price_eok)
    if price is not None and price > 0:
        parts.append(f"예산 {decimal_text(price)}억↓")
    area = to_decimal(profile.desired_area_m2)
    if area is not None and area > 0:
        parts.append(f"면적 {decimal_text(area)}㎡")
    parts.append("자격확정만" if profile.confirmed_only is True else "확인필요 포함")
    lines = ["🧭 적용 조건: " + esc(" · ".join(parts))]
    unknown = sum(
        1 for r in results if r is not None and getattr(r, "status", None) == EligibilityStatus.PARTIAL_UNKNOWN
    )
    if unknown:
        lines.append(f"🟡 확인필요 <b>{unknown}</b>건 · 미입력 조건이 있어 공고문으로 최종 확인하세요")
    if not regions and profile.confirmed_only is not True:
        lines.append(esc(NATIONWIDE_HINT))
    return lines


# =========================================================================================================
# Interactive bot
# =========================================================================================================
SPECIAL_LABELS = {
    "NEWLYWED": "신혼부부", "FIRST_LIFE": "생애최초", "MULTI_CHILD": "다자녀",
    "ELDERLY_PARENT": "노부모부양", "NEWBORN": "신생아", "YOUTH": "청년",
}
SPECIAL_CODES = {"NW": "NEWLYWED", "FL": "FIRST_LIFE", "MC": "MULTI_CHILD", "EP": "ELDERLY_PARENT", "NB": "NEWBORN", "YT": "YOUTH"}
SPECIAL_CODES_REV = {v: k for k, v in SPECIAL_CODES.items()}
ACCOUNT_CHOICES = [("6개월 미만", "0"), ("6~11개월", "6"), ("12~23개월", "12"), ("24개월+", "24")]
DEPOSIT_CHOICES = [("200만", "200"), ("300만", "300"), ("600만", "600"), ("1000만", "1000"), ("1500만+", "1500")]
PAYMENT_CHOICES = [("6회 미만", "0"), ("6~11회", "6"), ("12~23회", "12"), ("24회+", "24")]
PRICE_CHOICES = [("3억", "3"), ("5억", "5"), ("7억", "7"), ("10억", "10"), ("15억", "15")]
YEARS_CHOICES = [("1년 미만", "0"), ("1~2년", "1"), ("2년+", "2")]
# 통장 종류: 1글자 ASCII 코드 (callback `cy:at:<C|S|D|I|U>`)
ACCOUNT_TYPE_CODES: dict[str, AccountType] = {
    "C": AccountType.COMPREHENSIVE, "S": AccountType.SAVINGS, "D": AccountType.DEPOSIT, "I": AccountType.INSTALLMENT,
}
ACCOUNT_TYPE_HINTS: dict[AccountType, str] = {
    AccountType.COMPREHENSIVE: "공공·민영 모두",
    AccountType.SAVINGS: "공공분양만",
    AccountType.DEPOSIT: "민영만",
    AccountType.INSTALLMENT: "민영 85㎡ 이하만",
}
SCORE_BANDS = (10, 20, 30, 40, 50, 60, 70, 80)         # `cy:sc:<n>` (정확한 점수는 ± 버튼 / 채팅 "가점 65")
BIRTH_DECADES = (1960, 1970, 1980, 1990, 2000)          # `cy:by:<yyyy>` (± 버튼 / 채팅 "1990년생")
RAMT_CHOICES = [("300만", "300"), ("600만", "600"), ("1000만", "1000"), ("1500만", "1500"), ("2000만", "2000"),
                ("3000만+", "3000")]                    # `cy:ram:<n>` (채팅 "인정금액 1200만")
REGULAR_PRICE_CHOICES = PRICE_CHOICES                   # `cy:rp:<n|U>`
PRESETS: dict[str, tuple[str, str]] = {
    "mo": ("🎰 줍줍·무순위만", "08:00 정기 알림을 무순위(줍줍)만 받도록 켜요."),
    "nw": ("💍 신혼·생애최초", "무주택 + 신혼부부·생애최초 특공을 추가해요."),
    "g1": ("🥇 무주택 1순위", "무주택·세대주·통장 24개월+로 맞춰요."),
}
REGULAR_TYPE_TOGGLES: dict[str, str] = {"m": "moosunwi", "p": "public", "g": "general", "d": "deadline_d1"}
HELP_TEXT = (
    "🏠 <b>청약 알림 구독 안내</b>\n"
    "🏠 /menu — 홈 (정기·맞춤 알림 선택)\n"
    "📰 /regular — 정기알림: 08:00 시장 공고 다이제스트 (지역·유형·금액·평형)\n"
    "🎯 /custom — 맞춤알림: 내 자격(통장·가점·거주지 등) 기준 즉시 알림\n"
    "📋 /today — 오늘 진행중 공고\n"
    "📅 /cal — 청약 캘린더 (접수·마감·발표)\n"
    "🔔 /settings — 알림 설정\n"
    "🛰 /radar — 주거 레이더: 관심 단지·지역 실거래 (예산 이하·신고가·급락, 하루 3건)\n"
    "🌙 22:00~07:30 맞춤 알림은 08:00에 모아 보내요.\n"
    + DISCLAIMER
)
LOCKED_TEXT = "🔒 청약 알림 구독 후 이용할 수 있어요. 구독 메뉴에서 신청해 주세요."
# [BOT-STD-02] `/start` and `/menu` both land on render_home() (`/regular` & `/radar` stay hidden aliases).
COMMANDS_HUB = ("/start", "/menu")
COMMANDS_CUSTOM = ("/custom", "/profile", "/프로필", "/조건", "/맞춤")
COMMANDS_HOME = COMMANDS_HUB + COMMANDS_CUSTOM  # backward-compat alias (all "home-ish" commands)
COMMANDS_TODAY = ("/today", "/list", "/공고", "/오늘")
COMMANDS_REGULAR = ("/regular", "/정기")
COMMANDS_CAL = ("/cal", "/일정", "/캘린더")
COMMANDS_ALL = (
    COMMANDS_HOME + COMMANDS_TODAY + COMMANDS_REGULAR + COMMANDS_CAL + ("/settings", "/설정", "/help", "/도움말")
    + COMMANDS_RADAR
)

# ---------------------------------------------------------------------------------------------------------
# Calendar (/cal): state-preserving callback `cy:cal:<week>:<filter>:<kind>:<page>`
#   week   "0" = today..today+6d, "1" = today+7d..today+13d (KST)
#   filter "a" = all notices, "m" = matched only (EligibilityEngine, INELIGIBLE excluded)
#   kind   "r" = 접수 일정 (receipt period overlaps the window), "w" = 당첨 발표 (winner date in the window)
#   page   0-based, clamped to [0, total_pages - 1]
# Legacy `cy:cal:<week>:<filter>` (or malformed kind/page) normalizes to kind "r", page 0.
# ---------------------------------------------------------------------------------------------------------
CAL_WEEKS = ("0", "1")
CAL_FILTERS = ("a", "m")
CAL_KINDS = ("r", "w")
CAL_PAGE_MAX_DIGITS = 4
CAL_NAME_CLIP = 30
CAL_REGION_CLIP = 12
CAL_TYPE_CLIP = 10
CAL_PRICE_CLIP = 12
CAL_WEB_PATH = "/chungyak/calendar"
PORTAL_WEB_PATH = "/chungyak"
_WEEKDAYS_KO = ("월", "화", "수", "목", "금", "토", "일")
_MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


PORTAL_URL_MAX_CHARS = 256


def portal_web_url(
    profile: Optional[UserProfile] = None, environ: Optional[dict[str, str]] = None
) -> Optional[str]:
    """Public mobile card-view portal URL (`{REPORT_BASE_URL origin}/chungyak`), else None.

    Same host policy as `calendar_web_url`: only an explicitly configured public http(s) origin is used.
    Personalized pre-selection uses an allowlist of NON-PII profile fields only:
    `region` (1 관심 시·도) / `regions` (2+ 시·도, comma-joined) / `max_price` (Decimal text, 억).
    `chat_id`, `birth_year`, `chungyak_score`, 통장·예치금 등은 절대 URL에 싣지 않는다.
    URL length is capped at PORTAL_URL_MAX_CHARS (regions dropped first, then max_price)."""
    cal = calendar_web_url(None, environ)
    if not cal:
        return None
    base = cal[: -len(CAL_WEB_PATH)] + PORTAL_WEB_PATH
    if profile is None:
        return base
    params: list[tuple[str, str]] = []
    regions = [r for r in (profile.preferred_regions or []) if r in SIDO_NAME_TO_CODE]
    regions = list(dict.fromkeys(regions))
    if len(regions) == 1:
        params.append(("region", regions[0]))
    elif len(regions) >= 2:
        params.append(("regions", ",".join(regions)))
    price = to_decimal(profile.max_price_eok)
    if price is not None and price > 0:
        params.append(("max_price", decimal_text(price) or ""))
    while params:
        url = f"{base}?{urlencode(params)}"
        if len(url) <= PORTAL_URL_MAX_CHARS:
            return url
        params.pop(0)  # region(s) first, then max_price
    return base


def calendar_web_url(month: Optional[str] = None, environ: Optional[dict[str, str]] = None) -> Optional[str]:
    """Public web calendar URL from an explicitly configured `REPORT_BASE_URL` (origin only), else None.

    No default/fallback host is ever used: unset, non-http(s), credentialed or non-public bases -> None."""
    env = os.environ if environ is None else environ
    base = str(env.get("REPORT_BASE_URL", "") or "").strip()
    if not base or not base.lower().startswith(("https://", "http://")):
        return None
    try:
        parsed = urlparse(base)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.username or parsed.password:
            return None
    except ValueError:
        return None
    if (not host or "." not in host or host in {"127.0.0.1", "0.0.0.0"}
            or host.endswith((".localhost", ".local", ".invalid"))):
        return None
    url = f"{parsed.scheme.lower()}://{parsed.netloc}{CAL_WEB_PATH}"
    if month and _MONTH_RE.fullmatch(month):
        url += f"?month={month}"
    return url


def _cal_day_label(d: date) -> str:
    return f"{d.strftime('%m.%d')} ({_WEEKDAYS_KO[d.weekday()]})"


def _btn(text: str, data: str) -> dict[str, str]:
    """Thin adapter: keep the chungyak ASCII guard, then build via the shared ``tg_btn``."""
    if not callback_ok(data):
        raise ValueError(f"callback_data must be ASCII <= 64 bytes: {data!r}")
    return tg_btn(text, data)


def _edge_pager(callback_prefix: str, page: int, total_pages: int) -> list[dict[str, str]]:
    """``tg_pager`` projection with only the ◀/▶ edge buttons (drops the current-page button)."""
    current = f"{callback_prefix}:{min(max(0, int(page)), max(1, int(total_pages)) - 1)}"
    return [b for b in tg_pager(callback_prefix, page, total_pages) if b["callback_data"] != current]


def _yn(value: Optional[bool], yes: str = "예", no: str = "아니오") -> str:
    return "미입력" if value is None else (yes if value else no)


class ChungyakInteractiveBot:
    def __init__(
        self,
        db: ChungyakDatabase,
        channel: Any,
        engine: Optional[EligibilityEngine] = None,
        access_checker: Optional[Callable[[str], bool]] = None,
        include_samples: bool = False,
        today_provider: Optional[Callable[[], date]] = None,
        draft_clock: Optional[Callable[[], float]] = None,
        watch_ui: Optional[WatchRadarUI] = None,
    ) -> None:
        self.db = db
        self.channel = channel
        self.engine = engine or EligibilityEngine()
        self.access_checker = access_checker
        self.include_samples = include_samples
        self.today_provider = today_provider or (lambda: to_kst().date())
        self.draft_clock = draft_clock or _time.monotonic
        # 주거 레이더 sub-tab (`/radar`, `cy:wr:*`): UI only, never fetches or sends from the interactive path.
        self.watch_ui = watch_ui or WatchRadarUI(WatchRadar(db))

    # ------------------------------------------------------------------ routing
    def handle_update(self, update: dict[str, Any], start_context: Any = None) -> Optional[str]:
        """`start_context` (Group A deep link resolved by the caller) only decorates the `/start` home card,
        AFTER the unchanged access check; return values and callback ACK ordering are unaffected."""
        if "callback_query" in update:
            return self._handle_callback(update["callback_query"])
        msg = update.get("message") or {}
        text = str(msg.get("text") or "").strip()
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        if not chat_id or not text:
            return None
        if not text.startswith("/"):
            # One-line condition parser: private chats only, and only when >= 1 condition is recognized.
            if not is_private_chat(chat):
                return None
            parsed = parse_condition_text(text)
            if not parsed:
                return None
            if self.access_checker is not None and not self.access_checker(chat_id):
                self.channel.send_message(chat_id, esc(LOCKED_TEXT))
                return "locked"
            nonce = _draft_put(chat_id, parsed, self.draft_clock())  # no DB write until "이대로 저장"
            html_text, markup = self.render_draft_preview(text, parsed, nonce)
            self.channel.send_message(chat_id, html_text, reply_markup=markup)
            return "draft"
        if self.access_checker is not None and not self.access_checker(chat_id):
            self.channel.send_message(chat_id, esc(LOCKED_TEXT))
            return "locked"
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in COMMANDS_HUB:
            profile = self.db.ensure_profile(chat_id)
            html_text, markup = self.render_home(profile)
            if cmd == "/start" and start_context is not None:
                html_text = self._with_start_banner(html_text, start_context)
        elif cmd in COMMANDS_CUSTOM:
            profile = self.db.ensure_profile(chat_id)
            html_text, markup = self.render_custom(profile)
        elif cmd in COMMANDS_TODAY:
            html_text, markup = self.render_list(self.db.get_profile(chat_id) or UserProfile(chat_id=chat_id))
        elif cmd in COMMANDS_REGULAR:
            html_text, markup = self.render_regular(self.db.ensure_profile(chat_id))
        elif cmd in COMMANDS_CAL:
            html_text, markup = self.render_calendar(self.db.get_profile(chat_id) or UserProfile(chat_id=chat_id))
        elif cmd in ("/settings", "/설정"):
            html_text, markup = self.render_settings(self.db.ensure_profile(chat_id))
        elif cmd in COMMANDS_RADAR:
            html_text, markup = self.watch_ui.handle_command(chat_id, text)
        elif cmd in ("/help", "/도움말"):
            html_text, markup = self.render_help()
        else:
            return None
        self.channel.send_message(chat_id, html_text, reply_markup=markup)
        return cmd

    @staticmethod
    def _with_start_banner(html_text: str, start_context: Any) -> str:
        """Prepends the escaped Group A banner (whitelisted notice_key/kind/receipt dates only; house_name/region
        are never fabricated). Fail-open: the plain home card on any error."""
        try:
            from market_brief.deep_link import render_group_a_context_banner

            banner = render_group_a_context_banner(start_context)
        except Exception as exc:
            logger.warning("Chungyak start banner skipped: %s", type(exc).__name__)
            return html_text
        return f"{banner}\n\n{html_text}" if banner else html_text

    def _handle_callback(self, cq: dict[str, Any]) -> Optional[str]:
        cq_id = str(cq.get("id") or "")
        data = str(cq.get("data") or "")
        msg = cq.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or (cq.get("from") or {}).get("id") or "")
        message_id = msg.get("message_id")
        # [TG-04] ACK first (unconditionally, exactly once) before any DB / rendering work.
        if cq_id:
            self.channel.answer_callback(cq_id)
        if not chat_id or not data.startswith("cy:"):
            return None
        if self.access_checker is not None and not self.access_checker(chat_id):
            self.channel.send_message(chat_id, esc(LOCKED_TEXT))
            return "locked"
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else "home"
        arg = parts[2] if len(parts) > 2 else ""
        profile = self.db.ensure_profile(chat_id)
        view: Optional[tuple[str, dict[str, Any]]] = None

        if action == "home":
            view = self.render_home(profile)
        elif action == "custom":
            view = self.render_custom(profile)
        elif action == "regular":
            view = self.render_regular(profile)
        elif action == "at":
            atype = ACCOUNT_TYPE_CODES.get(arg)
            if atype is not None or arg == "U":
                profile = self.db.update_profile(chat_id, account_type=atype)
            view = self.render_advanced(profile)
        elif action == "sc":
            score = self._ranged_int_or_none(arg, CHUNGYAK_SCORE_MIN, CHUNGYAK_SCORE_MAX)
            if score is not None or arg == "U":
                profile = self.db.update_profile(chat_id, chungyak_score=score)
            view = self.render_question(profile, "score")  # ± 미세 조정을 위해 같은 화면 유지
        elif action == "by":
            year = self._ranged_int_or_none(arg, BIRTH_YEAR_MIN, BIRTH_YEAR_MAX)
            if year is not None or arg == "U":
                profile = self.db.update_profile(chat_id, birth_year=year)
            view = self.render_question(profile, "birth")
        elif action == "ram":
            if arg == "U" or arg in {v for _, v in RAMT_CHOICES}:
                profile = self.db.update_profile(chat_id, recognized_amount_manwon=self._int_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "rr":
            if arg == "X":
                self.db.update_regular_prefs(chat_id, regions=None)
            elif arg in SIDO_CODES:
                cur_regions = set(self.db.get_regular_prefs(chat_id).regions or [])
                cur_regions.symmetric_difference_update({SIDO_CODES[arg]})
                self.db.update_regular_prefs(chat_id, regions=sorted(cur_regions) or None)
            view = self.render_regular_regions(chat_id)  # 여러 지역 토글을 위해 같은 화면 유지
        elif action == "rp":
            if arg == "U" or arg in {v for _, v in REGULAR_PRICE_CHOICES}:
                self.db.update_regular_prefs(chat_id, max_price_eok=None if arg == "U" else to_decimal(arg))
                view = self.render_regular(profile)
            else:
                view = self.render_regular_price(chat_id)
        elif action == "adv":
            view = self.render_advanced(profile)
        elif action == "ask":
            view = self.render_question(profile, arg)
        elif action == "sido":
            profile = self.db.update_profile(chat_id, residence_sido=SIDO_CODES.get(arg))
            view = self.render_advanced(profile)
        elif action == "ry":
            profile = self.db.update_profile(chat_id, residence_years=self._int_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "hl":
            profile = self.db.update_profile(chat_id, is_homeless=self._bool_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "hh":
            profile = self.db.update_profile(chat_id, is_household_head=self._bool_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "acct":
            profile = self.db.update_profile(chat_id, account_months=self._int_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "dep":
            profile = self.db.update_profile(chat_id, deposit_manwon=self._int_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "pay":
            profile = self.db.update_profile(chat_id, payment_count=self._int_or_none(arg))
            view = self.render_advanced(profile)
        elif action == "price":
            dec = to_decimal(arg) if arg not in ("", "U") else None
            profile = self.db.update_profile(chat_id, max_price_eok=dec)
            view = self.render_advanced(profile)
        elif action == "wiz":
            view = self.render_wizard(profile, arg if arg in ("1", "2", "3") else "1")
        elif action == "w1":
            sido = SIDO_CODES.get(arg)
            if sido:
                cur = set(profile.preferred_regions or [])
                cur.symmetric_difference_update({sido})
                profile = self.db.update_profile(chat_id, preferred_regions=sorted(cur) or None)
            elif arg == "X":
                profile = self.db.update_profile(chat_id, preferred_regions=None)
            view = self.render_wizard(profile, "1")
        elif action == "w2":
            if arg == "U" or arg in {v for _, v in PRICE_CHOICES}:
                dec = None if arg == "U" else to_decimal(arg)
                profile = self.db.update_profile(chat_id, max_price_eok=dec)
                view = self.render_wizard(profile, "3")  # 1-tap auto-advance
            else:
                view = self.render_wizard(profile, "2")
        elif action == "w3":
            if arg == "U" or arg in SIDO_CODES:
                profile = self.db.update_profile(chat_id, residence_sido=SIDO_CODES.get(arg))
                home_text, home_kb = self.render_custom(profile)
                view = ("✅ <b>빠른 설정 완료!</b> 맞는 공고가 나오면 알려드릴게요.\n\n" + home_text, home_kb)
            else:
                view = self.render_wizard(profile, "3")
        elif action == "pre":
            if arg in PRESETS:
                profile = self._apply_preset(chat_id, profile, arg)
                home_text, home_kb = self.render_custom(profile)
                view = (f"✅ <b>{esc(PRESETS[arg][0])}</b> 프리셋을 적용했어요.\n\n" + home_text, home_kb)
            else:
                view = self.render_presets()
        elif action in ("save", "savr"):
            parsed = _draft_pop(chat_id, arg, self.draft_clock())
            if parsed is None:
                home_text, home_kb = self.render_custom(profile)
                view = ("⌛ <b>저장할 수 없는 요청이에요.</b> (만료되었거나 이미 처리됨) 다시 입력해 주세요.\n\n"
                        + home_text, home_kb)
            else:
                # `save` = 맞춤 프로필만, `savr` = 사용자가 명시적으로 "정기알림에도 적용"을 고른 경우에만 정기 필터 변경
                profile = self._apply_parsed(chat_id, profile, parsed, apply_regular=(action == "savr"))
                home_text, home_kb = self.render_custom(profile)
                done = "✅ <b>조건을 저장했어요.</b>" + (" 📰 정기알림에도 적용했어요." if action == "savr" else "")
                view = (done + "\n\n" + home_text, home_kb)
        elif action == "cancel":
            _draft_pop(chat_id, arg, self.draft_clock())
            home_text, home_kb = self.render_custom(profile)
            view = ("↩️ 입력을 취소했어요. 저장된 조건은 그대로예요.\n\n" + home_text, home_kb)
        elif action == "rt":
            field_name = REGULAR_TYPE_TOGGLES.get(arg)
            if field_name:
                cur = self.db.get_regular_prefs(chat_id)
                self.db.update_regular_prefs(chat_id, **{field_name: not getattr(cur, field_name)})
            view = self.render_regular(profile)
        elif action == "ra":
            if arg == "X":
                self.db.update_regular_prefs(chat_id, areas=None)
            elif arg in AREA_BUCKETS:
                cur_areas = set(self.db.get_regular_prefs(chat_id).areas or [])
                cur_areas.symmetric_difference_update({arg})
                self.db.update_regular_prefs(chat_id, areas=sorted(cur_areas) or None)
            view = self.render_regular(profile)
        elif action == "sp":
            code = SPECIAL_CODES.get(arg)
            if code:
                cur = set(profile.special_types or [])
                cur.symmetric_difference_update({code})
                profile = self.db.update_profile(chat_id, special_types=sorted(cur) or None)
            elif arg == "X":
                profile = self.db.update_profile(chat_id, special_types=None)
            view = self.render_question(profile, "sp")
        elif action == "rg":
            sido = SIDO_CODES.get(arg)
            if sido:
                cur = set(profile.preferred_regions or [])
                cur.symmetric_difference_update({sido})
                profile = self.db.update_profile(chat_id, preferred_regions=sorted(cur) or None)
            elif arg == "X":
                profile = self.db.update_profile(chat_id, preferred_regions=None)
            view = self.render_question(profile, "rg")
        elif action == "list":
            # `cy:list` (legacy, no arg) / malformed page -> page 0; render clamps the upper bound.
            page = self._ranged_int_or_none(arg, 0, 10 ** LIST_PAGE_MAX_DIGITS - 1) or 0
            view = self.render_list(profile, page)
        elif action == "card":
            idx = self._ranged_int_or_none(arg, 0, 10 ** LIST_PAGE_MAX_DIGITS - 1) or 0
            view = self.render_card(profile, idx)
        elif action in ("mk", "lh"):
            idx = self._ranged_int_or_none(arg, 0, 10 ** LIST_PAGE_MAX_DIGITS - 1) or 0
            view = self.render_card_extra(profile, idx, action)
        elif action == "cal":
            week = arg if arg in CAL_WEEKS else "0"
            filt = parts[3] if len(parts) > 3 and parts[3] in CAL_FILTERS else "a"
            kind_ok = len(parts) > 4 and parts[4] in CAL_KINDS
            kind = parts[4] if kind_ok else "r"
            page = 0  # legacy / malformed kind -> r:0; malformed page -> 0 (render clamps the upper bound)
            if kind_ok and len(parts) > 5:
                page = self._ranged_int_or_none(parts[5], 0, 10 ** CAL_PAGE_MAX_DIGITS - 1) or 0
            view = self.render_calendar(profile, week, filt, kind, page)
        elif action == "set":
            view = self.render_settings(profile)
        elif action == "help":
            view = self.render_help()
        elif action == "wr":
            view = self.watch_ui.handle_callback(chat_id, parts[2:])  # ownership checked per chat in the DB
        elif action == "regv":
            view = self.render_regular(profile)
        elif action == "reg":
            if arg == "on":
                self.db.set_regular_sub(chat_id, True)
                view = self.render_settings(profile)
            elif arg == "onv":  # turned on from the regular-digest screen -> stay there
                self.db.set_regular_sub(chat_id, True)
                view = self.render_regular(profile)
            elif arg == "offok":
                self.db.set_regular_sub(chat_id, False)
                view = self.render_settings(profile)
            else:
                # [TG-04] In-place 2-step confirm before cancelling the regular digest (구독 해지류).
                view = (
                    "⚠️ <b>08:00 정기 다이제스트를 끌까요?</b>\n맞춤 조건 알림은 그대로 유지됩니다.",
                    {"inline_keyboard": [tg_confirm_row("cy:reg:offok", "cy:set")]},
                )
        elif action == "alert":
            profile = self.db.update_profile(chat_id, custom_alert_enabled=(arg == "on"))
            view = self.render_settings(profile)
        elif action == "ofc":
            profile = self.db.update_profile(chat_id, include_officetel=(arg == "on"))
            view = self.render_settings(profile)
        elif action == "strict":
            if arg in ("on", "off"):  # anything else: no write, just re-render
                profile = self.db.update_profile(chat_id, confirmed_only=(arg == "on"))
            view = self.render_settings(profile)
        elif action == "reset":
            if arg == "do":
                self.db.delete_profile(chat_id)  # 맞춤 프로필만 삭제 — 정기알림 구독/필터는 유지
                profile = self.db.ensure_profile(chat_id)
                home_text, home_kb = self.render_custom(profile)
                view = ("🧹 <b>맞춤 조건이 초기화되었어요.</b> 📰 정기알림 설정은 그대로예요.\n" + home_text, home_kb)
            else:
                view = (
                    "⚠️ <b>내 맞춤 조건을 모두 삭제할까요?</b>\n"
                    "🎯 맞춤알림 자격 정보만 지워지고, 📰 정기알림 설정은 그대로 유지됩니다.",
                    {"inline_keyboard": [tg_confirm_row("cy:reset:do", "cy:custom", confirm_label=NAV_DELETE)]},
                )
        if view is None:
            view = self.render_home(profile)
        self.channel.safe_edit_or_send(chat_id, message_id, view[0], reply_markup=view[1])
        return action

    def _apply_preset(self, chat_id: str, profile: UserProfile, key: str) -> UserProfile:
        """Merges preset fields into the profile; unrelated answers are never wiped."""
        if key == "mo":
            self.db.update_regular_prefs(chat_id, enabled=True, moosunwi=True, public=False, general=False)
            return self.db.update_profile(chat_id, custom_alert_enabled=True)
        if key == "nw":
            specials = sorted(set(profile.special_types or []) | {"NEWLYWED", "FIRST_LIFE"})
            return self.db.update_profile(chat_id, is_homeless=True, special_types=specials)
        if key == "g1":
            fields: dict[str, Any] = {"is_homeless": True, "is_household_head": True}
            if profile.account_months is None or profile.account_months < 24:
                fields["account_months"] = 24
            return self.db.update_profile(chat_id, **fields)
        return profile

    def _apply_parsed(
        self, chat_id: str, profile: UserProfile, parsed: dict[str, Any], *, apply_regular: bool = False
    ) -> UserProfile:
        """Saves a confirmed one-line draft into the custom `UserProfile` only. Regions replace (전국 clears),
        special types merge. 정기알림 필터(평형·무순위만)는 `apply_regular=True` (사용자가 명시 선택) 일 때만 바뀐다."""
        fields: dict[str, Any] = {}
        if "preferred_regions" in parsed:
            fields["preferred_regions"] = list(parsed["preferred_regions"]) or None
        for key in (
            "max_price_eok", "is_homeless", "is_household_head", "account_months",
            "birth_year", "chungyak_score", "recognized_amount_manwon", "account_type",
            "deposit_manwon", "payment_count", "residence_years",
        ):
            if key in parsed:
                fields[key] = parsed[key]
        if parsed.get("special_types"):
            fields["special_types"] = sorted(set(profile.special_types or []) | set(parsed["special_types"]))
        if apply_regular:
            if "areas" in parsed:
                self.db.update_regular_prefs(chat_id, areas=parsed["areas"])
            if parsed.get("moosunwi_only"):
                self.db.update_regular_prefs(chat_id, enabled=True, moosunwi=True, public=False, general=False)
        return self.db.update_profile(chat_id, **fields) if fields else profile

    @staticmethod
    def _int_or_none(arg: str) -> Optional[int]:
        return int(arg) if arg.isdigit() else None

    @staticmethod
    def _ranged_int_or_none(arg: str, lo: int, hi: int) -> Optional[int]:
        """ASCII digits within [lo, hi] -> int, otherwise None (callback args are never trusted)."""
        if not (arg.isascii() and arg.isdigit()) or len(arg) > 4:
            return None
        value = int(arg)
        return value if lo <= value <= hi else None

    @staticmethod
    def _bool_or_none(arg: str) -> Optional[bool]:
        return {"Y": True, "N": False}.get(arg.upper())

    # ------------------------------------------------------------------ views
    @staticmethod
    def _profile_lines(p: UserProfile) -> list[str]:
        regions = ", ".join(p.preferred_regions) if p.preferred_regions else "전국"
        specials = ", ".join(SPECIAL_LABELS.get(s, s) for s in (p.special_types or [])) or "없음/미입력"
        return [
            f"📍 거주지 <b>{esc(p.residence_sido or '미입력')}</b> · 거주 {esc('미입력' if p.residence_years is None else str(p.residence_years) + '년+')}",
            f"🏚 무주택 <b>{esc(_yn(p.is_homeless))}</b> · 세대주 <b>{esc(_yn(p.is_household_head))}</b>",
            f"📒 통장 <b>{esc('미입력' if p.account_months is None else str(p.account_months) + '개월+')}</b>"
            f" · 예치금 <b>{esc('미입력' if p.deposit_manwon is None else str(p.deposit_manwon) + '만')}</b>",
            f"🧾 납입 <b>{esc('미입력' if p.payment_count is None else str(p.payment_count) + '회+')}</b>"
            f" · 예산 <b>{esc('제한없음' if p.max_price_eok is None else decimal_text(p.max_price_eok) + '억')}</b>",
            f"🎁 특공 <b>{esc(specials)}</b>",
            f"🗺 관심지역 <b>{esc(regions)}</b>",
        ]

    @staticmethod
    def _qualification_lines(p: UserProfile) -> list[str]:
        """맞춤알림 자격 요약: 나이(출생연도)·통장종류·가점·인정금액(공공)·예치금(민영)·거주지·특공."""
        atype = "미입력" if p.account_type is None else p.account_type.label
        birth = "미입력" if p.birth_year is None else f"{p.birth_year}년생"
        score = "미입력" if p.chungyak_score is None else f"{p.chungyak_score}점"
        ramt = "미입력" if p.recognized_amount_manwon is None else f"{p.recognized_amount_manwon}만"
        dep = "미입력" if p.deposit_manwon is None else f"{p.deposit_manwon}만"
        specials = ", ".join(SPECIAL_LABELS.get(s, s) for s in (p.special_types or [])) or "없음/미입력"
        return [
            f"🎂 나이 <b>{esc(birth)}</b> · 📒 통장 <b>{esc(atype)}</b>",
            f"🏅 가점 <b>{esc(score)}</b> · 🏛 인정금액(공공) <b>{esc(ramt)}</b> · 💵 예치금(민영) <b>{esc(dep)}</b>",
            f"📍 거주지 <b>{esc(p.residence_sido or '미입력')}</b> · 🏚 무주택 <b>{esc(_yn(p.is_homeless))}</b>",
            f"🎁 특공 <b>{esc(specials)}</b>",
        ]

    @staticmethod
    def _regular_summary(prefs: RegularSubPrefs) -> str:
        types = [label for label, on in (("무순위", prefs.moosunwi), ("공공", prefs.public), ("일반", prefs.general)) if on]
        regions = ", ".join(prefs.regions) if prefs.regions else "전국"
        price = "제한없음" if prefs.max_price_eok is None else decimal_text(prefs.max_price_eok) + "억 이하"
        return f"{regions} · {'/'.join(types) or '유형 없음'} · {price}"

    def render_home(self, profile: UserProfile) -> tuple[str, dict[str, Any]]:
        """/start · cy:home — Role Hub: 정기알림(시장 다이제스트) vs 맞춤알림(내 자격) 분리 진입."""
        p = profile
        prefs = self.db.get_regular_prefs(p.chat_id)
        lines = [
            "🏠 <b>청약 알림 구독</b> · 두 가지 알림을 따로 설정해요",
            f"📰 <b>정기알림</b> <b>{'ON' if prefs.is_enabled else 'OFF'}</b> — 매일 08:00 시장 공고 모아보기",
            f"   └ {esc(self._regular_summary(prefs))}",
            f"🎯 <b>맞춤알림</b> <b>{'ON' if p.alerts_on else 'OFF'}</b> — 내 자격에 맞는 공고 즉시 알림",
            f"   └ {'조건 미입력' if p.is_empty() else '조건 입력됨'}"
            + (f" · 📒 {esc(p.account_type.label)}" if p.account_type is not None else ""),
        ]
        if p.is_empty():
            lines.append("🟡 맞춤알림은 <b>30초 빠른 설정</b>부터 해보세요.")
        kb = [
            [_btn("📰 정기알림 설정", "cy:regular"), _btn("🎯 맞춤알림 설정", "cy:custom")],
            [_btn("📋 오늘 공고", "cy:list"), _btn("📅 청약 캘린더", "cy:cal:0:a")],
            [_btn("🔔 알림·초기화", "cy:set"), _btn("❓ 도움말", "cy:help")],
            [tg_url_btn(NAV_PORTAL, PORTAL_MENU_URL)],
        ]
        return "\n".join(lines), {"inline_keyboard": kb}

    @staticmethod
    def _nav_footer() -> list[list[dict[str, str]]]:
        """Shared sub-screen footer: ``[⚙️ 설정 | 🏠 홈]`` + ``[🧭 통합 구독]``."""
        return tg_footer(back_callback="cy:set", back_label=NAV_SETTINGS,
                         home_callback="cy:home", portal_url=PORTAL_MENU_URL)

    def render_help(self) -> tuple[str, dict[str, Any]]:
        """/help · cy:help — static HELP_TEXT (verbatim) + settings/home/portal footer."""
        return HELP_TEXT, {"inline_keyboard": self._nav_footer()}

    def render_custom(self, profile: UserProfile) -> tuple[str, dict[str, Any]]:
        """/custom · cy:custom — 맞춤알림: 개인 자격 요약 + 설정 진입."""
        p = profile
        regions = ", ".join(p.preferred_regions) if p.preferred_regions else "전국"
        budget = "제한없음" if p.max_price_eok is None else decimal_text(p.max_price_eok) + "억 이하"
        lines = [
            f"🎯 <b>맞춤알림</b> <b>{'ON' if p.alerts_on else 'OFF'}</b> · 내 자격 기준 즉시 알림",
            *self._qualification_lines(p),
            f"🗺 관심 <b>{esc(regions)}</b> · 💰 <b>{esc(budget)}</b>",
        ]
        if p.is_empty():
            lines.append("🟡 <b>30초 빠른 설정</b>부터 해보세요. 조건이 많을수록 판정이 정확해져요.")
        lines.append("💬 채팅으로 <i>서울 무주택 청약예금 가점 60 1990년생</i> 처럼 보내도 돼요.")
        kb = [
            [_btn("⚡ 30초 설정", "cy:wiz:1"), _btn("🎯 원클릭 프리셋", "cy:pre:menu")],
            [_btn("⚙️ 상세 조건", "cy:adv"), _btn("📋 맞춤 공고", "cy:list")],
            *self._nav_footer(),
        ]
        return "\n".join(lines), {"inline_keyboard": kb}

    def render_advanced(self, profile: UserProfile) -> tuple[str, dict[str, Any]]:
        lines = ["⚙️ <b>상세 조건</b> · 항목을 눌러 바꾸세요"] + self._profile_lines(profile)
        p = profile
        lines.append(
            f"🎂 출생 <b>{esc('미입력' if p.birth_year is None else str(p.birth_year) + '년')}</b>"
            f" · 📒 종류 <b>{esc('미입력' if p.account_type is None else p.account_type.label)}</b>"
        )
        lines.append(
            f"🏅 가점 <b>{esc('미입력' if p.chungyak_score is None else str(p.chungyak_score) + '점')}</b>"
            f" · 🏛 인정금액 <b>{esc('미입력' if p.recognized_amount_manwon is None else str(p.recognized_amount_manwon) + '만')}</b>"
        )
        kb = [
            [_btn("📒 통장종류", "cy:ask:atype"), _btn("🏅 가점", "cy:ask:score")],
            [_btn("🏛 인정금액", "cy:ask:ramt"), _btn("🎂 출생연도", "cy:ask:birth")],
            [_btn("📍 거주지", "cy:ask:sido"), _btn("⏳ 거주기간", "cy:ask:ry")],
            [_btn("🏚 무주택", "cy:ask:hl"), _btn("👤 세대주", "cy:ask:hh")],
            [_btn("📆 통장기간", "cy:ask:acct"), _btn("💵 예치금", "cy:ask:dep")],
            [_btn("🧾 납입횟수", "cy:ask:pay"), _btn("💰 예산", "cy:ask:price")],
            [_btn("🎁 특별공급", "cy:ask:sp"), _btn("🗺 관심지역", "cy:ask:rg")],
            [_btn(NAV_BACK, "cy:custom")],
        ]
        return "\n".join(lines), {"inline_keyboard": kb}

    def render_presets(self) -> tuple[str, dict[str, Any]]:
        lines = ["🎯 <b>원클릭 프리셋</b> · 기존 조건은 지우지 않고 더해요"]
        lines += [f"{esc(label)} — {esc(desc)}" for label, desc in PRESETS.values()]
        kb = [[_btn(label, f"cy:pre:{key}")] for key, (label, _desc) in PRESETS.items()]
        kb.append([_btn(NAV_BACK, "cy:custom")])
        return "\n".join(lines), {"inline_keyboard": kb}

    def render_wizard(self, profile: UserProfile, step: str) -> tuple[str, dict[str, Any]]:
        codes = list(SIDO_CODES.items())
        if step == "2":
            cur = "제한없음" if profile.max_price_eok is None else decimal_text(profile.max_price_eok) + "억"
            opts = PRICE_CHOICES + [("제한없음", "U")]
            rows = tg_fit_rows([_btn(label, f"cy:w2:{val}") for label, val in opts], cols=3)
            rows.append([_btn(NAV_BACK, "cy:wiz:1"), _btn(NAV_NEXT, "cy:wiz:3")])
            return (f"⚡ <b>빠른 설정 2/3</b> · 💰 최대 분양가 예산\n지금: <b>{esc(cur)}</b> · 누르면 다음 단계로 넘어가요.",
                    {"inline_keyboard": rows})
        if step == "3":
            rows = tg_fit_rows([_btn(name, f"cy:w3:{code}") for code, name in codes], cols=4)
            rows.append([_btn("❔ 모름", "cy:w3:U"), _btn(NAV_BACK, "cy:wiz:2")])
            return ("⚡ <b>빠른 설정 3/3</b> · 📍 주민등록상 거주지\n누르면 바로 완료돼요.",
                    {"inline_keyboard": rows})
        chosen = set(profile.preferred_regions or [])
        rows = tg_fit_rows(
            [_btn(("✅" if name in chosen else "") + name, f"cy:w1:{code}") for code, name in codes], cols=4
        )
        rows.append([_btn("🌏 전국", "cy:w1:X"), _btn(NAV_NEXT, "cy:wiz:2")])
        rows.append([_btn(NAV_BACK, "cy:custom")])
        picked = ", ".join(sorted(chosen, key=lambda s: list(SIDO_NAME_TO_CODE).index(s) if s in SIDO_NAME_TO_CODE else 99))
        return (f"⚡ <b>빠른 설정 1/3</b> · 🗺 관심 지역 (여러 개 선택)\n선택: <b>{esc(picked or '전국')}</b>",
                {"inline_keyboard": rows})

    def render_draft_preview(self, text: str, parsed: dict[str, Any], nonce: str) -> tuple[str, dict[str, Any]]:
        lines = ["📝 <b>이렇게 이해했어요</b>", f"💬 {esc(text[:80] + ('…' if len(text) > 80 else ''))}"]
        if "preferred_regions" in parsed:
            lines.append(f"🗺 관심지역 <b>{esc(', '.join(parsed['preferred_regions']) or '전국')}</b>")
        if "areas" in parsed:
            lines.append(f"📐 면적(정기) <b>{esc(', '.join(AREA_BUCKET_LABELS[a] for a in parsed['areas']))}</b>")
        if "max_price_eok" in parsed:
            lines.append(f"💰 예산 <b>{esc(decimal_text(parsed['max_price_eok']))}억</b> 이하")
        if "is_homeless" in parsed:
            lines.append(f"🏚 무주택 <b>{esc(_yn(parsed['is_homeless']))}</b>")
        if "is_household_head" in parsed:
            lines.append(f"👤 세대주 <b>{esc(_yn(parsed['is_household_head']))}</b>")
        if "account_months" in parsed:
            lines.append(f"📒 통장 <b>{esc(parsed['account_months'])}개월+</b>")
        if parsed.get("special_types"):
            lines.append(f"🎁 특공 추가 <b>{esc(', '.join(SPECIAL_LABELS.get(s, s) for s in parsed['special_types']))}</b>")
        if parsed.get("moosunwi_only"):
            lines.append("🎰 정기 알림 <b>무순위(줍줍)만</b> 켜기")
        if "birth_year" in parsed:
            lines.append(f"🎂 출생 <b>{esc(parsed['birth_year'])}년</b>")
        if "account_type" in parsed:
            lines.append(f"📒 통장 종류 <b>{esc(AccountType(parsed['account_type']).label)}</b>")
        if "chungyak_score" in parsed:
            lines.append(f"🏅 가점 <b>{esc(parsed['chungyak_score'])}점</b>")
        if "recognized_amount_manwon" in parsed:
            lines.append(f"🏛 인정금액(공공) <b>{esc(parsed['recognized_amount_manwon'])}만</b>")
        if "deposit_manwon" in parsed:
            lines.append(f"💵 예치금(민영) <b>{esc(parsed['deposit_manwon'])}만</b>")
        if "payment_count" in parsed:
            lines.append(f"🧾 납입 <b>{esc(parsed['payment_count'])}회+</b>")
        if "residence_years" in parsed:
            lines.append(f"📍 거주 <b>{esc(parsed['residence_years'])}년+</b>")
        has_regular = "areas" in parsed or bool(parsed.get("moosunwi_only"))
        if has_regular:
            lines.append("📰 <i>(정기)</i> 항목은 <b>정기알림에도 적용</b>을 눌러야 바뀌어요.")
        lines.append(f"⏳ 아직 저장 전이에요. {DRAFT_TTL_SECONDS // 60}분 안에 눌러주세요.")
        kb = [tg_confirm_row(f"cy:save:{nonce}", f"cy:cancel:{nonce}", confirm_label="✅ 맞춤에 저장")]
        if has_regular:
            kb.insert(1, [_btn("✅ 저장 + 정기알림에도 적용", f"cy:savr:{nonce}")])
        return "\n".join(lines), {"inline_keyboard": kb}

    def render_question(self, profile: UserProfile, field: str) -> tuple[str, dict[str, Any]]:
        back = [_btn(NAV_BACK, "cy:adv")]
        if field == "sido":
            codes = list(SIDO_CODES.items())
            rows = tg_fit_rows([_btn(name, f"cy:sido:{code}") for code, name in codes], cols=3)
            rows.append([_btn("❔ 모름", "cy:sido:U")] + back)
            return "📍 <b>현재 주민등록상 거주지</b>를 골라주세요.", {"inline_keyboard": rows}
        if field == "rg":
            chosen = set(profile.preferred_regions or [])
            codes = list(SIDO_CODES.items())
            rows = tg_fit_rows(
                [_btn(("✅ " if name in chosen else "") + name, f"cy:rg:{code}") for code, name in codes], cols=3
            )
            rows.append([_btn("🌏 전국(해제)", "cy:rg:X")] + back)
            return "🗺 <b>관심 지역</b>을 눌러 켜고 끄세요. (미선택 = 전국)", {"inline_keyboard": rows}
        if field == "sp":
            chosen = set(profile.special_types or [])
            items = [(SPECIAL_LABELS[c], SPECIAL_CODES_REV[c]) for c in SPECIAL_SUPPLY_TYPES]
            rows = tg_fit_rows(
                [_btn(("✅ " if SPECIAL_CODES[k] in chosen else "") + label, f"cy:sp:{k}") for label, k in items], cols=2
            )
            rows.append([_btn("🚫 해당 없음", "cy:sp:X")] + back)
            return "🎁 <b>해당하는 특별공급</b>을 눌러 켜고 끄세요.", {"inline_keyboard": rows}
        if field == "atype":
            cur_at = profile.account_type
            rows = [
                [_btn(("✅ " if cur_at == at else "") + at.label, f"cy:at:{code}")]
                for code, at in ACCOUNT_TYPE_CODES.items()
            ]
            rows.append([_btn("❔ 모름", "cy:at:U")] + back)
            hints = " · ".join(f"{at.label}={ACCOUNT_TYPE_HINTS[at]}" for at in ACCOUNT_TYPE_CODES.values())
            return f"📒 <b>청약통장 종류</b>를 골라주세요.\nℹ️ {esc(hints)}", {"inline_keyboard": rows}
        if field == "score":
            cur = profile.chungyak_score
            bands = [_btn(("✅ " if cur is not None and cur // 10 * 10 == b else "") + f"{b}점대", f"cy:sc:{b}")
                     for b in SCORE_BANDS]
            # 360px: "10점대" (6u) fits 4 columns, "✅ 10점대" (9u) needs 3.
            band_cols = 3 if any(b["text"].startswith("✅") for b in bands) else 4
            rows = tg_fit_rows(bands, cols=band_cols)
            if cur is not None:
                step_row = [
                    _btn(f"{d:+d}", f"cy:sc:{cur + d}") for d in (-5, -1, 1, 5)
                    if CHUNGYAK_SCORE_MIN <= cur + d <= CHUNGYAK_SCORE_MAX
                ]
                if step_row:
                    rows.append(step_row)
            rows.append([_btn("❔ 모름", "cy:sc:U")] + back)
            now_txt = "미입력" if cur is None else f"{cur}점"
            return (f"🏅 <b>청약 가점</b> (0~84점) · 지금 <b>{esc(now_txt)}</b>\n"
                    "점수대를 고른 뒤 ± 버튼으로 맞추거나, 채팅으로 <i>가점 65</i> 라고 보내세요.\n"
                    "ℹ️ 가점은 참고 표시용이며 알림을 거르지 않아요.", {"inline_keyboard": rows})
        if field == "birth":
            cur = profile.birth_year
            # 360px: "✅1990년대" = 10u, the 3-column limit (no space after the mark).
            rows = tg_fit_rows([_btn(("✅" if cur is not None and cur // 10 * 10 == y else "") + f"{y}년대", f"cy:by:{y}")
                                for y in BIRTH_DECADES], cols=3)
            if cur is not None:
                step_row = [
                    _btn(f"{d:+d}", f"cy:by:{cur + d}") for d in (-5, -1, 1, 5)
                    if BIRTH_YEAR_MIN <= cur + d <= BIRTH_YEAR_MAX
                ]
                if step_row:
                    rows.append(step_row)
            rows.append([_btn("❔ 모름", "cy:by:U")] + back)
            now_txt = "미입력" if cur is None else f"{cur}년"
            return (f"🎂 <b>출생연도</b> · 지금 <b>{esc(now_txt)}</b>\n"
                    "연대를 고른 뒤 ± 버튼으로 맞추거나, 채팅으로 <i>1990년생</i> 이라고 보내세요.",
                    {"inline_keyboard": rows})
        if field == "ramt":
            rows = tg_fit_rows([_btn(label, f"cy:ram:{val}") for label, val in RAMT_CHOICES], cols=3)
            rows.append([_btn("❔ 모름", "cy:ram:U")] + back)
            return ("🏛 <b>공공분양 납입 인정금액</b> (예치금과 별개)\n"
                    "정확한 금액은 채팅으로 <i>인정금액 1200만</i> 이라고 보내세요.", {"inline_keyboard": rows})
        choices: dict[str, tuple[str, str, list[tuple[str, str]]]] = {
            "ry": ("⏳ <b>현 거주지 연속 거주기간</b>", "ry", YEARS_CHOICES),
            "hl": ("🏚 <b>세대원 전원 무주택</b>인가요?", "hl", [("예", "Y"), ("아니오", "N")]),
            "hh": ("👤 <b>세대주</b>인가요?", "hh", [("예", "Y"), ("아니오", "N")]),
            "acct": ("📒 <b>청약통장 가입기간</b>", "acct", ACCOUNT_CHOICES),
            "dep": ("💵 <b>청약통장 예치금</b>", "dep", DEPOSIT_CHOICES),
            "pay": ("🧾 <b>청약통장 납입 인정 횟수</b>", "pay", PAYMENT_CHOICES),
            "price": ("💰 <b>최대 분양가 예산</b>", "price", PRICE_CHOICES),
        }
        if field not in choices:
            return self.render_home(profile)
        title, prefix, opts = choices[field]
        rows = tg_fit_rows([_btn(label, f"cy:{prefix}:{val}") for label, val in opts], cols=3)
        unknown_label = "제한없음" if field == "price" else "❔ 모름"
        rows.append([_btn(unknown_label, f"cy:{prefix}:U")] + back)
        return title + " 를 골라주세요.", {"inline_keyboard": rows}

    def list_items(self, profile: UserProfile) -> list[tuple[ChungyakNotice, Any]]:
        """Open notices for `/today` (INELIGIBLE excluded), ELIGIBLE first then by receipt start.
        `cy:list:<page>` and `cy:card:<idx>` both index into this exact order."""
        notices = self.db.list_open_notices(self.today_provider(), include_samples=self.include_samples)
        scored = [(n, self.engine.evaluate(n, profile)) for n in notices]
        order = {EligibilityStatus.ELIGIBLE: 0, EligibilityStatus.PARTIAL_UNKNOWN: 1, EligibilityStatus.INELIGIBLE: 2}
        scored.sort(key=lambda x: (order[x[1].status], x[0].receipt_start or date.max, x[0].notice_key))
        return [x for x in scored if x[1].status != EligibilityStatus.INELIGIBLE]

    def render_list(self, profile: UserProfile, page: int = 0) -> tuple[str, dict[str, Any]]:
        """`/today` · `cy:list:<page>`: LIST_PAGE_SIZE 3-line slim cards per page, separated by TG_DIVIDER."""
        items = self.list_items(profile)
        total = len(items)
        total_pages = max(1, -(-total // LIST_PAGE_SIZE))
        page = page if isinstance(page, int) and page >= 0 else 0
        page = min(page, total_pages - 1)
        kb: list[list[dict[str, str]]] = []
        if total_pages > 1:
            kb.append(tg_pager("cy:list", page, total_pages))
        if total:
            kb.append([_btn("🔍 1건씩 크게 보기", f"cy:card:{page * LIST_PAGE_SIZE}")])
        kb.append([_btn("📅 청약 캘린더", "cy:cal:0:m:r:0")])
        web = portal_web_url(profile)
        if web:
            kb.append([tg_url_btn("🌐 웹에서 크게 보기", web)])
        kb.append([_btn(NAV_HOME, "cy:home"), _btn(NAV_REFRESH, f"cy:list:{page}")])
        markup = {"inline_keyboard": kb}
        if not total:
            return "📋 <b>진행중 공고</b>\n지금 조건에 맞는 공고가 없어요.", markup
        start = page * LIST_PAGE_SIZE
        shown = items[start:start + LIST_PAGE_SIZE]
        today = self.today_provider()
        blocks = [render_notice_block(n, r, compact=True, today=today) for n, r in shown]
        header = f"📋 <b>진행중 공고</b> · <b>{total}</b>건 · {page + 1}/{total_pages}쪽"
        return split_blocks(header, blocks, DISCLAIMER)[0][0], markup

    def render_card(self, profile: UserProfile, idx: int = 0) -> tuple[str, dict[str, Any]]:
        """`cy:card:<idx>`: 1 notice in full detail (compact=False) with ◀/▶ slide navigation."""
        items = self.list_items(profile)
        total = len(items)
        if not total:
            return self.render_list(profile, 0)
        idx = idx if isinstance(idx, int) and idx >= 0 else 0
        idx = min(idx, total - 1)
        notice, result = items[idx]
        header = f"🔍 <b>공고 {idx + 1}/{total}</b>"
        block = render_notice_block(notice, result, today=self.today_provider())
        text = split_blocks(header, [block], DISCLAIMER)[0][0]
        kb: list[list[dict[str, str]]] = []
        # Edge-only projection of the shared pager (no current-index button on the card view).
        nav = _edge_pager("cy:card", idx, total)
        if nav:
            kb.append(nav)
        # V2: 실거래가 / LH 버튼은 관련 데이터가 있을 때만 부착 (없으면 기존 키보드와 동일).
        extra: list[dict[str, str]] = []
        if self._market_stats(notice) is not None:
            extra.append(_btn("📈 실거래가", f"cy:mk:{idx}"))
        if self._lh_sources(notice):
            extra.append(_btn("🏛 LH 공고", f"cy:lh:{idx}"))
        if extra:
            kb.append(extra)
        web = portal_web_url(profile)
        if web:
            kb.append([tg_url_btn("🌐 웹에서 크게 보기", web)])
        kb.append([_btn(NAV_LIST, f"cy:list:{idx // LIST_PAGE_SIZE}"), _btn(NAV_HOME, "cy:home")])
        return text, {"inline_keyboard": kb}

    def _market_stats(self, notice: ChungyakNotice) -> Optional[Any]:
        """Stored 실거래 stats with usable data (FRESH/STALE); None when absent / unavailable / lookup error."""
        getter = getattr(self.db, "get_market_stats", None)
        if getter is None:
            return None
        try:
            stats = getter(notice.notice_key)
        except Exception as exc:  # display-only enrichment must never break the card
            logger.warning("실거래 통계 조회 실패: %s", type(exc).__name__)
            return None
        if stats is None or stats.freshness == "UNAVAILABLE":
            return None
        return stats

    def _lh_sources(self, notice: ChungyakNotice) -> list[dict[str, Any]]:
        getter = getattr(self.db, "list_related_lh_sources", None)
        if getter is None:
            return []
        try:
            return list(getter(notice.notice_key))
        except Exception as exc:
            logger.warning("LH 원천 조회 실패: %s", type(exc).__name__)
            return []

    def render_card_extra(self, profile: UserProfile, idx: int, kind: str) -> tuple[str, dict[str, Any]]:
        """`cy:mk:<idx>` 실거래 요약 / `cy:lh:<idx>` LH 관련 공고 for the same `list_items` order as `cy:card`."""
        items = self.list_items(profile)
        if not items:
            return self.render_list(profile, 0)
        idx = min(max(idx, 0), len(items) - 1)
        notice, _result = items[idx]
        if kind == "mk":
            stats = self._market_stats(notice)
            if stats is None:
                body = f"📈 <b>{esc(_clip(notice.house_name, 30))}</b>\n지금은 표시할 실거래 자료가 없어요."
            else:
                region = " ".join(x for x in (notice.region_sido, notice.region_sigungu) if x)
                body = render_market_block(notice.house_name, stats, region_label=region)
            footer = "ℹ️ 국토교통부 실거래 신고 기준 요약이며 투자 판단의 근거가 아닙니다."
        else:
            sources = self._lh_sources(notice)
            if not sources:
                body = f"🏛 <b>{esc(_clip(notice.house_name, 30))}</b>\n연결된 LH 공고가 없어요."
            else:
                body = render_lh_sources_block(notice.house_name, sources)
            footer = DISCLAIMER
        text = split_blocks(f"🔍 <b>공고 {idx + 1}/{len(items)}</b>", [body], footer)[0][0]
        kb = [[_btn(NAV_BACK, f"cy:card:{idx}"), _btn(NAV_LIST, f"cy:list:{idx // LIST_PAGE_SIZE}")]]
        return text, {"inline_keyboard": kb}

    def calendar_window(self, week: str = "0") -> tuple[date, date]:
        """(start, end) inclusive 7-day KST window: week "0" = today..+6d, "1" = today+7d..+13d."""
        week = week if week in CAL_WEEKS else "0"
        start = self.today_provider() + timedelta(days=7 * int(week))
        return start, start + timedelta(days=6)

    def calendar_items(
        self, profile: UserProfile, week: str = "0", filt: str = "a", kind: str = "r"
    ) -> tuple[date, date, list[ChungyakNotice]]:
        """(start, end, notices) for one tab — exactly 1 item per `notice_key`.

        kind "r": valid receipt period (both dates, end >= start) overlapping [start, end];
                  sorted by (receipt_end, receipt_start, notice_key).
        kind "w": winner_date within [start, end]; sorted by (winner_date, notice_key)."""
        filt = filt if filt in CAL_FILTERS else "a"
        kind = kind if kind in CAL_KINDS else "r"
        start, end = self.calendar_window(week)
        notices = self.db.list_calendar_notices(start, end, include_samples=self.include_samples)
        items: dict[str, ChungyakNotice] = {}
        for n in notices:
            if n.notice_key in items:
                continue
            if kind == "r":
                rs, re_ = n.receipt_start, n.receipt_end
                ok = rs is not None and re_ is not None and re_ >= rs and rs <= end and re_ >= start
            else:
                ok = n.winner_date is not None and start <= n.winner_date <= end
            if not ok:
                continue
            if filt == "m" and self.engine.evaluate(n, profile).status == EligibilityStatus.INELIGIBLE:
                continue
            items[n.notice_key] = n
        if kind == "r":
            ordered = sorted(items.values(), key=lambda n: (n.receipt_end, n.receipt_start, n.notice_key))
        else:
            ordered = sorted(items.values(), key=lambda n: (n.winner_date, n.notice_key))
        return start, end, ordered

    @staticmethod
    def _cal_item(n: ChungyakNotice, kind: str) -> str:
        """2-line compact item; every dynamic string is clipped then escaped."""
        name = esc(_clip(n.house_name, CAL_NAME_CLIP))
        if kind == "w":
            head = f"🎉 <b>{esc(_cal_day_label(n.winner_date))}</b> · <b>{name}</b>"
        else:
            span = f"{n.receipt_start.strftime('%m.%d')}~{n.receipt_end.strftime('%m.%d')}"
            head = f"🗓 <b>{esc(span)}</b> · <b>{name}</b>"
        loc = " ".join(x for x in (n.region_sido, n.region_sigungu) if x) or "지역 미상"
        sub = f"📍 {esc(_clip(loc, CAL_REGION_CLIP))} · {esc(_clip(n.notice_type.label, CAL_TYPE_CLIP))}"
        if kind == "r":
            price = decimal_text(n.min_price_eok)
            if price:
                sub += f" · 최저 <b>{esc(_clip(price, CAL_PRICE_CLIP))}억</b>"
        return f"{head}\n{sub}"

    @staticmethod
    def _cal_compose(header: list[str], body: list[str]) -> str:
        return "\n".join(header + [""] + body + ["", DISCLAIMER])

    @classmethod
    def _cal_paginate(cls, header_for: Callable[[int, int], list[str]], items: list[str]) -> list[list[str]]:
        """Greedy pages so that every page (with its real header) stays within [TG-01] limits.

        Sizing uses a worst-case header (page/total numbers = len(items), which upper-bounds both), so the
        real header — whose numbers are never wider — can only be shorter."""
        if not items:
            return [[]]
        probe = header_for(len(items), len(items))
        pages: list[list[str]] = []
        cur: list[str] = []
        for item in items:
            visible, raw = measure_message(cls._cal_compose(probe, cur + [item]))
            if cur and (visible > MAX_VISIBLE_CHARS or raw > MAX_HTML_CHARS):
                pages.append(cur)
                cur = []
            cur.append(item)
        pages.append(cur)
        return pages

    def render_calendar(
        self, profile: UserProfile, week: str = "0", filt: str = "a", kind: str = "r", page: int = 0
    ) -> tuple[str, dict[str, Any]]:
        """[TG-01] paginated calendar: 접수 일정 / 당첨 발표 tabs, 1 notice = 1 item, every page within
        1800 visible / 3500 HTML chars. No silent truncation: every item lands on exactly one page."""
        week = week if week in CAL_WEEKS else "0"
        filt = filt if filt in CAL_FILTERS else "a"
        kind = kind if kind in CAL_KINDS else "r"
        start, end, notices = self.calendar_items(profile, week, filt, kind)
        total = len(notices)
        period = "이번 주" if week == "0" else "다음 주"
        scope = "🎯 내 조건 맞춤" if filt == "m" else "📋 전체 공고"
        tab = "📝 접수 일정" if kind == "r" else "🎉 당첨 발표"

        def header_for(page_no: int, total_pages: int) -> list[str]:
            return [
                f"📅 <b>청약 캘린더</b> · {period} <b>{start.strftime('%m.%d')}~{end.strftime('%m.%d')}</b>",
                f"{scope} · {tab}",
                f"📄 {page_no}/{total_pages}페이지 · 총 {total}건",
            ]

        pages = self._cal_paginate(header_for, [self._cal_item(n, kind) for n in notices])
        total_pages = len(pages)
        page = page if isinstance(page, int) and page >= 0 else 0
        page = min(page, total_pages - 1)
        if total:
            body = pages[page]
        else:
            body = [f"🗓 이 기간에는 {'접수' if kind == 'r' else '당첨 발표'} 일정이 없어요."]
        text = self._cal_compose(header_for(page + 1, total_pages), body)

        base = f"cy:cal:{week}:{filt}"
        kb: list[list[dict[str, str]]] = [[
            _btn(f"{'✅' if kind == 'r' else '·'} 📝 접수 일정", f"{base}:r:0"),
            _btn(f"{'✅' if kind == 'w' else '·'} 🎉 당첨 발표", f"{base}:w:0"),
        ]]
        if total_pages > 1:
            kb.append(_edge_pager(f"{base}:{kind}", page, total_pages))
        other_week = "1" if week == "0" else "0"
        other_filt = "m" if filt == "a" else "a"
        kb.append([
            _btn("다음 주 ▶" if week == "0" else "◀ 이번 주", f"cy:cal:{other_week}:{filt}:{kind}:0"),
            _btn("🎯 맞춤만" if filt == "a" else "📋 전체", f"cy:cal:{week}:{other_filt}:{kind}:0"),
        ])
        web = calendar_web_url(start.strftime("%Y-%m"))
        if web:
            kb.append([tg_url_btn("🌐 웹 캘린더", web)])
        kb.append([_btn(NAV_HOME, "cy:home"), _btn(NAV_LIST, "cy:list")])
        return text, {"inline_keyboard": kb}

    def render_settings(self, profile: UserProfile) -> tuple[str, dict[str, Any]]:
        reg_on = self.db.get_regular_sub(profile.chat_id) is True
        alert_on = profile.alerts_on
        ofc_on = profile.include_officetel is True
        strict_on = profile.confirmed_only is True
        text = "\n".join([
            "🔔 <b>알림 설정</b>",
            f"📰 08:00 정기 다이제스트 <b>{'ON' if reg_on else 'OFF'}</b>",
            f"🎯 맞춤 조건 알림 <b>{'ON' if alert_on else 'OFF'}</b>",
            f"🎯 맞춤 알림 범위: <b>{'자격확정만' if strict_on else '확인필요 포함'}</b>",
            f"🏢 오피스텔·도시형 포함 <b>{'ON' if ofc_on else 'OFF'}</b>",
            "🌙 22:00~07:30 맞춤 알림은 08:00에 모아 보내요.",
        ])
        # 맞춤 ON + 관심지역 미설정(전국) + 확인필요 포함 -> 지역 설정 유도 (2탭: 버튼 -> 시·도 선택)
        nationwide_hint = alert_on and not profile.preferred_regions and not strict_on
        if nationwide_hint:
            text += "\n" + esc(NATIONWIDE_HINT)
        kb = [
            [_btn(f"📰 정기 {'끄기' if reg_on else '켜기'}", f"cy:reg:{'off' if reg_on else 'on'}")],
            [_btn(f"🎯 맞춤 {'끄기' if alert_on else '켜기'}", f"cy:alert:{'off' if alert_on else 'on'}")],
            *([[_btn("🗺 관심지역 설정", "cy:ask:rg")]] if nationwide_hint else []),
            [_btn("🎯 확인필요도 받기" if strict_on else "🎯 자격확정만 받기",
                  f"cy:strict:{'off' if strict_on else 'on'}")],
            [_btn(f"🏢 오피스텔 {'제외' if ofc_on else '포함'}", f"cy:ofc:{'off' if ofc_on else 'on'}")],
            [_btn("🧹 조건 초기화", "cy:reset:ask"), _btn("❓ 도움말", "cy:help")],
            # Settings is the current screen, so the shared footer's "⚙️ 설정" slot is the Home button only.
            *tg_footer(home_callback="cy:home", portal_url=PORTAL_MENU_URL),
        ]
        return text, {"inline_keyboard": kb}

    def render_regular(self, profile: UserProfile) -> tuple[str, dict[str, Any]]:
        prefs = self.db.get_regular_prefs(profile.chat_id)
        reg_on = prefs.is_enabled
        types = [label for label, on in (("무순위", prefs.moosunwi), ("공공", prefs.public), ("일반APT", prefs.general)) if on]
        areas = ", ".join(AREA_BUCKET_LABELS[a] for a in prefs.areas) if prefs.areas else "전체"
        regions = ", ".join(prefs.regions) if prefs.regions else "전국"
        price = "제한없음" if prefs.max_price_eok is None else decimal_text(prefs.max_price_eok) + "억 이하"
        lines = [
            "📰 <b>정기알림</b> · 08:00 시장 공고 다이제스트",
            f"📬 현재 상태 <b>{'ON' if reg_on else 'OFF'}</b>",
            f"🗺 지역 <b>{esc(regions)}</b> · 💰 금액 <b>{esc(price)}</b>",
            f"🗂 유형 <b>{esc(', '.join(types) or '없음')}</b> · 평형 <b>{esc(areas)}</b>"
            + (" · ⏰ <b>마감 D-1</b>" if prefs.deadline_d1 else ""),
            f"🗓 매일 08:00 최대 <b>{DAILY_DIGEST_LIMIT}</b>건 (내 자격과 무관한 시장 필터, 이미 받은 공고 제외)",
        ]
        if not types:
            lines.append("⏰ 유형을 모두 끄면 <b>내일 마감</b> 공고만 보내요." if prefs.deadline_d1
                         else "⚠️ 유형을 하나 이상 켜거나 마감 D-1을 켜야 받아볼 수 있어요.")
        elif prefs.deadline_d1:
            lines.append("⏰ 내일 마감 공고를 맨 앞에 보여드려요.")

        def mark(on: bool) -> str:
            return "✅" if on else "⬜"

        chosen = set(prefs.areas or [])
        kb = [
            [_btn("🗺 지역 선택", "cy:rr:menu"), _btn("💰 금액 상한", "cy:rp:menu")],
            [_btn(f"{mark(prefs.moosunwi)} 무순위(줍줍)", "cy:rt:m"), _btn(f"{mark(prefs.public)} 공공분양", "cy:rt:p")],
            [_btn(f"{mark(prefs.general)} 일반APT", "cy:rt:g"), _btn(f"{mark(prefs.deadline_d1)} 마감 D-1", "cy:rt:d")],
            [_btn(f"{mark(a in chosen)} {AREA_BUCKET_LABELS[a]}", f"cy:ra:{a}") for a in AREA_BUCKETS],
            [_btn(f"{mark(not chosen)} 전체 면적", "cy:ra:X")],
            [_btn(f"📰 정기 {'끄기' if reg_on else '켜기'}", f"cy:reg:{'off' if reg_on else 'onv'}")],
            [_btn("📋 오늘 공고", "cy:list"), _btn(NAV_HOME, "cy:home")],
        ]
        return "\n".join(lines), {"inline_keyboard": kb}

    def render_regular_regions(self, chat_id: str) -> tuple[str, dict[str, Any]]:
        """정기알림 지역 필터 (`cy:rr:<SIDO>` 토글, `cy:rr:X` = 전국). 맞춤 관심지역과 별개."""
        prefs = self.db.get_regular_prefs(chat_id)
        chosen = set(prefs.regions or [])
        codes = list(SIDO_CODES.items())
        rows = tg_fit_rows(
            [_btn(("✅" if name in chosen else "") + name, f"cy:rr:{code}") for code, name in codes], cols=4
        )
        rows.append([_btn(("✅ " if not chosen else "") + "🌏 전국", "cy:rr:X"), _btn(NAV_BACK, "cy:regular")])
        picked = ", ".join(prefs.regions) if prefs.regions else "전국"
        return (f"🗺 <b>정기알림 지역</b> (여러 개 선택, 미선택 = 전국)\n선택: <b>{esc(picked)}</b>",
                {"inline_keyboard": rows})

    def render_regular_price(self, chat_id: str) -> tuple[str, dict[str, Any]]:
        """정기알림 최저 분양가 상한 (`cy:rp:<억>` / `cy:rp:U` = 제한없음). 맞춤 예산과 별개."""
        prefs = self.db.get_regular_prefs(chat_id)
        cur = "제한없음" if prefs.max_price_eok is None else decimal_text(prefs.max_price_eok) + "억"
        opts = REGULAR_PRICE_CHOICES + [("제한없음", "U")]
        rows = tg_fit_rows([_btn(label, f"cy:rp:{val}") for label, val in opts], cols=3)
        rows.append([_btn(NAV_BACK, "cy:regular")])
        return (f"💰 <b>정기알림 금액 상한</b> (최저 분양가 기준)\n지금: <b>{esc(cur)}</b> · 분양가 미공개 공고는 포함돼요.",
                {"inline_keyboard": rows})


def build_demo_dispatcher() -> SafeTelegramDispatcher:
    limiter = TelegramRateLimiter(max_global_rate=1000.0, min_chat_interval=0.0, sleep=lambda _s: None)
    return SafeTelegramDispatcher(rate_limiter=limiter, sleep=lambda _s: None)


__all__ = [
    "COMMANDS_ALL",
    "COMMANDS_CAL",
    "calendar_web_url",
    "portal_web_url",
    "ChungyakAlertService",
    "ChungyakInteractiveBot",
    "build_demo_dispatcher",
    "filter_regular_notices",
    "in_morning_window",
    "is_private_chat",
    "parse_condition_text",
    "is_quiet_hours",
    "next_morning_slot",
]
