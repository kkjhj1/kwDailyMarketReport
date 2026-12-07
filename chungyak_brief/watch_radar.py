"""주거 통합 레이더 (Watch Radar) V1 — 실거래 감시 규칙 · 관측 SSOT · 이상거래 이벤트 · 전용 발송 원장.

Single facade: `WatchRadar(db, fetch_xml=None)` (used by `chungyak_bot_runner.py --watch-collect/--watch-dispatch`,
the `/radar` Telegram sub-tab and the tests). Design: scratch/gpt_radar_architecture.md (CONDITIONAL-GO).

- Rules (`chungyak_watch_rules`): APT (공식 `aptSeq`) / REGION (LAWD_CD). A rule without `apt_seq` is REGION and may
  only use BUDGET_BELOW (신고가·급락은 단지명만으로 판정하지 않는다 — flags are forced off).
- Observations (`chungyak_market_observations`): one row per concrete 국토부 매매 source row (`source_row_key` UNIQUE).
  REVOKED only on an official 해제 표식 (cdealType / cdealDay). A row that merely disappears from the API is never
  revoked. An amount change for the same unit / date (same identity) is stored with `supersedes_observation_id` and
  never alerts (ambiguous revision).
- Collection runs (`chungyak_market_collection_runs`): one manifest row per LAWD_CD scope. FRESH only when every page
  of every month succeeded and the scope returned >= 1 row. HTTP / resultCode / network error / 0 rows / page cap ->
  UNAVAILABLE with nothing upserted (Silence Rule). The first FRESH run of a scope (or one after a > 7 day gap) is the
  initial backfill: observations are stored, no event is created.
- Events (`chungyak_watch_events`): created only for observations first seen in a FRESH non-backfill batch, so a new
  rule / rule version never fires on already-known trades (backfill_policy NONE). One event per (rule version, type,
  observation): idempotency key `cywr:{rule_id}:v{rule_version}:{type}:{observation_id}`. History (baseline) excludes
  the current trade and every trade first seen in the same batch. All events are QUEUED_MORNING for the next 08:00
  KST slot.
- Deliveries (`chungyak_watch_deliveries`): own ledger (`channel_type = WATCH_RADAR`), never summed with
  `chungyak_deliveries`. Per chat <= 3 per KST day, reserved atomically in BEGIN IMMEDIATE
  (`UNIQUE(chat_id, quota_date_kst, quota_slot)`). Lease fencing; an expired lease becomes UNKNOWN (never retried).
- Dispatch: only CRON_TICK inside 08:00 <= now < 08:15 KST sends. STARTUP_INIT / MANUAL never send. Events whose
  window passed become WINDOW_MISSED (보상 발송 금지). Rule edited / switched off -> SUPPRESSED_RULE.
- Money / area are Decimal only (TEXT in SQLite).

The DDL below is executed by `ChungyakDatabase._init_schema` and registered in `market_brief/admin_sync_registry.py`
(SCHEMA_SOURCES) — `[ADMIN-SYNC]`.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time as _time
from typing import Any, Callable, Iterator, Optional
import uuid
from zoneinfo import ZoneInfo

from chungyak_brief.market_data import (
    TRADE_ENDPOINT,
    FetchXml,
    MarketApiError,
    TradeRow,
    default_fetch_xml,
    get_market_service_key,
    median,
    parse_rtms_trade_rows,
    window_months,
)
from chungyak_brief.models import decimal_text, to_decimal

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
TS_FMT = "%Y-%m-%d %H:%M:%S"
SLOT_FMT = "%Y-%m-%d %H:%M"
PROVIDER = "MOLIT_RTMS"
CHANNEL_TYPE = "WATCH_RADAR"

TARGET_KINDS: tuple[str, ...] = ("APT", "REGION")
EVENT_TYPES: tuple[str, ...] = ("NEW_HIGH", "SHARP_DROP", "BUDGET_BELOW")
EVENT_TYPE_LABELS: dict[str, str] = {
    "BUDGET_BELOW": "예산 이하",
    "NEW_HIGH": "신고가",
    "SHARP_DROP": "급락",
}
EVENT_STATES: tuple[str, ...] = (
    "DETECTED", "QUEUED_MORNING", "PENDING", "SENT", "UNKNOWN", "FAILED", "WINDOW_MISSED",
    "SUPPRESSED_QUOTA", "SUPPRESSED_REVOKED", "SUPPRESSED_RULE",
)
QUEUED_STATES: tuple[str, ...] = ("DETECTED", "QUEUED_MORNING")
DELIVERY_STATUSES: tuple[str, ...] = ("PENDING", "SENT", "UNKNOWN", "FAILED")
RUN_STATUSES: tuple[str, ...] = ("RUNNING", "FRESH", "STALE", "UNAVAILABLE", "ERROR")
OBS_STATUSES: tuple[str, ...] = ("ACTIVE", "REVOKED")

MIN_HISTORY_SAMPLE = 5
NEW_HIGH_MIN_PCT = Decimal("0.03")
NEW_HIGH_MIN_MANWON = Decimal("1000")
SHARP_DROP_PCT = Decimal("0.10")
SHARP_DROP_MIN_MANWON = Decimal("1000")
DEFAULT_AREA_TOLERANCE_M2 = Decimal("2")
DEFAULT_HISTORY_MONTHS = 12
MAX_HISTORY_MONTHS = 24
INCREMENTAL_MONTHS = 2                 # 신고기한 30일 -> 이번 달 + 지난 달이면 지연 신고까지 포함
REBASELINE_AFTER = timedelta(days=7)   # 마지막 FRESH 가 오래되면 재기준선(이벤트 없음) — 대량 백필 방지
RUNNING_GUARD = timedelta(minutes=30)
DAILY_QUOTA = 3
MAX_RULES_PER_CHAT = 5
LEASE_SECONDS = 120
MAX_BUDGET_MANWON = Decimal("10000000")
AREA_MIN_BOUND = Decimal("10")
AREA_MAX_BOUND = Decimal("400")
MAX_APT_NAME_CHARS = 100

MORNING_SLOT = time(8, 0)
MORNING_WINDOW_MINUTES = 15

SEND_LOCK_FILENAME = "chungyak_brief.telegram.lock"
SEND_LOCK_STALE_SECONDS = 15 * 60

_LAWD_RE = re.compile(r"^\d{5}$")
_APT_SEQ_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z\-]{2,29}$")

WATCH_SCHEMA_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS chungyak_watch_rules (
        rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat_id TEXT NOT NULL,
        target_kind TEXT NOT NULL CHECK (target_kind IN ('APT', 'REGION')),
        apt_seq TEXT,
        official_apt_id TEXT,
        apt_name TEXT,
        lawd_cd TEXT NOT NULL,
        region_sido TEXT,
        region_sigungu TEXT,
        area_basis TEXT NOT NULL DEFAULT 'EXCLUSIVE_M2',
        area_min_m2 TEXT,
        area_max_m2 TEXT,
        area_tolerance_m2 TEXT NOT NULL DEFAULT '2',
        budget_manwon TEXT,
        notify_budget INTEGER NOT NULL DEFAULT 1,
        notify_new_high INTEGER NOT NULL DEFAULT 0,
        notify_sharp_drop INTEGER NOT NULL DEFAULT 0,
        history_months INTEGER NOT NULL DEFAULT 12,
        rule_version INTEGER NOT NULL DEFAULT 1,
        effective_at_utc TEXT NOT NULL,
        backfill_policy TEXT NOT NULL DEFAULT 'NONE',
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK ((apt_seq IS NOT NULL AND apt_seq <> '') OR (notify_new_high = 0 AND notify_sharp_drop = 0))
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_wrules_chat ON chungyak_watch_rules(chat_id, is_active)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_wrules_lawd ON chungyak_watch_rules(lawd_cd, is_active)",
    """CREATE TABLE IF NOT EXISTS chungyak_market_observations (
        observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
        provider TEXT NOT NULL,
        source_row_key TEXT NOT NULL UNIQUE,
        source_identity_key TEXT NOT NULL,
        source_revision INTEGER NOT NULL DEFAULT 1,
        apt_seq TEXT,
        official_apt_id TEXT,
        apt_name TEXT,
        lawd_cd TEXT NOT NULL,
        umd_name TEXT,
        jibun TEXT,
        floor TEXT,
        deal_date TEXT NOT NULL,
        area_m2 TEXT NOT NULL,
        amount_manwon TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'REVOKED')),
        first_observed_at_utc TEXT NOT NULL,
        last_observed_at_utc TEXT NOT NULL,
        first_batch_id TEXT NOT NULL,
        last_batch_id TEXT NOT NULL,
        source_fetched_at_utc TEXT,
        source_as_of_kst TEXT,
        payload_hash TEXT,
        supersedes_observation_id INTEGER,
        revoked_at_utc TEXT,
        revocation_source_key TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_mobs_apt ON chungyak_market_observations(apt_seq, status, deal_date)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_mobs_lawd ON chungyak_market_observations(lawd_cd, deal_date)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_mobs_ident ON chungyak_market_observations(source_identity_key)",
    """CREATE TABLE IF NOT EXISTS chungyak_watch_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id INTEGER NOT NULL,
        rule_version INTEGER NOT NULL,
        chat_id TEXT NOT NULL,
        observation_id INTEGER NOT NULL,
        event_type TEXT NOT NULL CHECK (event_type IN ('BUDGET_BELOW', 'NEW_HIGH', 'SHARP_DROP')),
        state TEXT NOT NULL DEFAULT 'QUEUED_MORNING',
        idempotency_key TEXT NOT NULL UNIQUE,
        collection_batch_id TEXT NOT NULL,
        source_freshness TEXT NOT NULL CHECK (source_freshness = 'FRESH'),
        source_as_of_kst TEXT,
        metric_value TEXT,
        baseline_value TEXT,
        delta_value TEXT,
        delta_pct TEXT,
        sample_count INTEGER,
        threshold_snapshot TEXT,
        scheduled_at_kst TEXT,
        detected_at_utc TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_wevents_state ON chungyak_watch_events(state, scheduled_at_kst)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_wevents_chat ON chungyak_watch_events(chat_id, event_id)",
    """CREATE TABLE IF NOT EXISTS chungyak_watch_deliveries (
        delivery_key TEXT PRIMARY KEY,
        event_id INTEGER NOT NULL,
        rule_id INTEGER NOT NULL,
        chat_id TEXT NOT NULL,
        channel_type TEXT NOT NULL DEFAULT 'WATCH_RADAR' CHECK (channel_type = 'WATCH_RADAR'),
        quota_date_kst TEXT NOT NULL,
        quota_slot INTEGER NOT NULL CHECK (quota_slot BETWEEN 1 AND 3),
        status TEXT NOT NULL CHECK (status IN ('PENDING', 'SENT', 'UNKNOWN', 'FAILED')),
        attempt_no INTEGER NOT NULL DEFAULT 1,
        lease_token TEXT,
        lease_expires_at_utc TEXT,
        provider_msg_id TEXT,
        scheduled_at_kst TEXT,
        trigger_context TEXT,
        error_detail TEXT,
        created_at_utc TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL,
        UNIQUE (event_id, channel_type),
        UNIQUE (chat_id, quota_date_kst, quota_slot)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_wdeliv_status ON chungyak_watch_deliveries(status, lease_expires_at_utc)",
    """CREATE TABLE IF NOT EXISTS chungyak_market_collection_runs (
        batch_id TEXT PRIMARY KEY,
        scope_key TEXT NOT NULL,
        scope_hash TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('RUNNING', 'FRESH', 'STALE', 'UNAVAILABLE', 'ERROR')),
        months TEXT,
        initial_backfill INTEGER NOT NULL DEFAULT 0,
        required_pages INTEGER NOT NULL DEFAULT 0,
        successful_pages INTEGER NOT NULL DEFAULT 0,
        row_count INTEGER NOT NULL DEFAULT 0,
        new_observations INTEGER NOT NULL DEFAULT 0,
        revoked_observations INTEGER NOT NULL DEFAULT 0,
        events_created INTEGER NOT NULL DEFAULT 0,
        as_of_kst TEXT,
        trigger_context TEXT,
        started_at_utc TEXT NOT NULL,
        finished_at_utc TEXT,
        error_detail TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_mruns_scope ON chungyak_market_collection_runs(scope_key, status, started_at_utc)",
)


class WatchRuleError(ValueError):
    """Invalid rule input (message is user-facing Korean)."""


# ================================================================================================ time helpers
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(moment: Optional[datetime]) -> datetime:
    m = moment or utc_now()
    return m if m.tzinfo is not None else m.replace(tzinfo=timezone.utc)


def _utc_text(moment: Optional[datetime]) -> str:
    return _aware(moment).astimezone(timezone.utc).strftime(TS_FMT)


def _parse_utc(text: Any) -> Optional[datetime]:
    try:
        return datetime.strptime(str(text), TS_FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def to_kst(now: Optional[datetime] = None) -> datetime:
    return _aware(now).astimezone(KST)


def in_morning_window(now: datetime) -> bool:
    """08:00 <= now < 08:15 KST."""
    now_kst = to_kst(now)
    start = datetime.combine(now_kst.date(), MORNING_SLOT, tzinfo=KST)
    return start <= now_kst < start + timedelta(minutes=MORNING_WINDOW_MINUTES)


def next_morning_slot(now: datetime) -> datetime:
    """Next 08:00 KST slot: before 08:00 -> today, otherwise tomorrow (V1 never sends immediately)."""
    now_kst = to_kst(now)
    today = datetime.combine(now_kst.date(), MORNING_SLOT, tzinfo=KST)
    return today if now_kst < today else today + timedelta(days=1)


def months_before(day: date, months: int) -> date:
    y, m = day.year, day.month - int(months)
    while m <= 0:
        y, m = y - 1, m + 12
    leap = y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)
    last = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[m - 1]
    return date(y, m, min(day.day, last))


def _month_end(day: date) -> date:
    nxt = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


# ================================================================================================ pure rules
def _pct(delta: Decimal, base: Optional[Decimal]) -> Optional[Decimal]:
    if base is None or base <= 0:
        return None
    return (delta / base * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _hit(event_type: str, amount: Decimal, base: Optional[Decimal], delta: Optional[Decimal],
         sample_count: Optional[int], threshold: dict[str, str]) -> dict[str, Any]:
    return {"event_type": event_type, "metric": amount, "baseline": base, "delta": delta,
            "pct": _pct(delta, base) if delta is not None else None, "sample_count": sample_count,
            "threshold": threshold}


def evaluate_budget(amount: Optional[Decimal], budget: Optional[Decimal]) -> Optional[dict[str, Any]]:
    if amount is None or budget is None or budget <= 0 or amount > budget:
        return None
    return _hit("BUDGET_BELOW", amount, budget, amount - budget, None, {"budget_manwon": decimal_text(budget) or ""})


def evaluate_new_high(amount: Optional[Decimal], history: list[Decimal]) -> Optional[dict[str, Any]]:
    """Past >= 5 valid trades; amount > past max AND (amount - max) >= max(3% of max, 1,000만원)."""
    if amount is None or len(history) < MIN_HISTORY_SAMPLE:
        return None
    peak = max(history)
    delta = amount - peak
    if amount <= peak or delta < max(peak * NEW_HIGH_MIN_PCT, NEW_HIGH_MIN_MANWON):
        return None
    return _hit("NEW_HIGH", amount, peak, delta, len(history), {
        "min_pct": "3", "min_manwon": decimal_text(NEW_HIGH_MIN_MANWON) or "", "min_sample": str(MIN_HISTORY_SAMPLE)})


def evaluate_sharp_drop(amount: Optional[Decimal], history: list[Decimal]) -> Optional[dict[str, Any]]:
    """Past >= 5 valid trades; amount <= median x 0.9 AND (median - amount) >= 1,000만원."""
    if amount is None or len(history) < MIN_HISTORY_SAMPLE:
        return None
    mid = median(history)
    if mid is None or mid <= 0:
        return None
    if amount > mid * (Decimal(1) - SHARP_DROP_PCT) or (mid - amount) < SHARP_DROP_MIN_MANWON:
        return None
    return _hit("SHARP_DROP", amount, mid, amount - mid, len(history), {
        "max_pct": "-10", "min_manwon": decimal_text(SHARP_DROP_MIN_MANWON) or "", "min_sample": str(MIN_HISTORY_SAMPLE)})


def area_in_rule(area: Decimal, rule: dict[str, Any]) -> bool:
    tol = to_decimal(rule.get("area_tolerance_m2"))
    tol = DEFAULT_AREA_TOLERANCE_M2 if tol is None else tol
    lo, hi = to_decimal(rule.get("area_min_m2")), to_decimal(rule.get("area_max_m2"))
    if lo is None and hi is None:
        return True
    lo = lo if lo is not None else hi
    hi = hi if hi is not None else lo
    return (lo - tol) <= area <= (hi + tol)


def rule_matches(obs: dict[str, Any], rule: dict[str, Any]) -> bool:
    if str(obs.get("status") or "ACTIVE") != "ACTIVE":
        return False
    if str(rule.get("lawd_cd") or "") != str(obs.get("lawd_cd") or ""):
        return False
    if rule.get("target_kind") == "APT":
        seq = str(rule.get("apt_seq") or "").strip()
        if not seq or seq != str(obs.get("apt_seq") or ""):
            return False
    area = to_decimal(obs.get("area_m2"))
    return area is not None and area_in_rule(area, rule)


def evaluate_rule(obs: dict[str, Any], rule: dict[str, Any], history: list[Decimal]) -> list[dict[str, Any]]:
    """All detections for one (rule, observation) — at most one per event type. `history` must already exclude the
    observation itself and its batch peers (same apt_seq, ±tolerance ㎡, ACTIVE, rule window)."""
    amount = to_decimal(obs.get("amount_manwon"))
    if amount is None or amount <= 0 or not rule_matches(obs, rule):
        return []
    found: list[dict[str, Any]] = []
    if rule.get("target_kind") == "APT" and rule.get("apt_seq"):
        if int(rule.get("notify_new_high") or 0):
            found.append(evaluate_new_high(amount, history))
        if int(rule.get("notify_sharp_drop") or 0):
            found.append(evaluate_sharp_drop(amount, history))
    if int(rule.get("notify_budget") or 0):
        found.append(evaluate_budget(amount, to_decimal(rule.get("budget_manwon"))))
    return [h for h in found if h is not None]


def make_idempotency_key(rule_id: int, rule_version: int, event_type: str, observation_id: int) -> str:
    return f"cywr:{int(rule_id)}:v{int(rule_version)}:{event_type}:{int(observation_id)}"


def _scope_hash(lawd_cd: str, months: list[str]) -> str:
    return hashlib.sha256(f"{PROVIDER}|TRADE|{lawd_cd}|{','.join(months)}".encode("utf-8")).hexdigest()[:24]


# ================================================================================================ cross-process lock
@contextmanager
def send_lock(lock_dir: str | Path, stale_seconds: int = SEND_LOCK_STALE_SECONDS) -> Iterator[bool]:
    """Advisory lock shared by the chungyak live senders (one sender at a time -> no concurrent 429 bursts).
    `O_CREAT | O_EXCL` lock file in `lock_dir` (portable); a lock older than `stale_seconds` (crashed process) is
    broken once. Yields False when another sender holds it — the caller must then BLOCK (never send)."""
    path = Path(lock_dir) / SEND_LOCK_FILENAME
    acquired = False
    for _attempt in range(2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = _time.time() - os.path.getmtime(str(path))
            except OSError:
                continue
            if age > stale_seconds:
                try:
                    os.remove(str(path))
                except OSError:
                    pass
                continue
            break
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} {_utc_text(None)}\n")
            acquired = True
            break
    try:
        yield acquired
    finally:
        if acquired:
            try:
                os.remove(str(path))
            except OSError:
                pass


# ================================================================================================ facade
class WatchRadar:
    """Watch-radar persistence + collection + dispatch on a `ChungyakDatabase` (`transaction()` = BEGIN IMMEDIATE,
    `reader()` = read handle). `fetch_xml` is injectable (tests / `--demo`); without it the live RTMS endpoint is used
    only when an API key is configured (`CHUNGYAK_API_KEY -> DATA_GO_KR_SERVICE_KEY -> CHUNGYAK_MARKET_API_KEY`)."""

    def __init__(self, db: Any, fetch_xml: Optional[FetchXml] = None, *, num_of_rows: int = 1000,
                 max_pages: int = 10) -> None:
        self.db = db
        self._injected = fetch_xml is not None
        self.fetch_xml: FetchXml = fetch_xml or default_fetch_xml
        self.num_of_rows = max(1, int(num_of_rows))
        self.max_pages = max(1, int(max_pages))
        self.api_calls = 0

    def available(self) -> bool:
        return self._injected or bool(get_market_service_key())

    # ------------------------------------------------------------------ rules
    @staticmethod
    def _validate(target_kind: str, lawd_cd: str, apt_seq: Optional[str], area_min: Optional[Decimal],
                  area_max: Optional[Decimal], budget: Optional[Decimal], nb: bool, nh: bool, sd: bool,
                  history_months: int) -> None:
        if target_kind not in TARGET_KINDS:
            raise WatchRuleError("감시 유형이 올바르지 않아요.")
        if not _LAWD_RE.match(str(lawd_cd or "")):
            raise WatchRuleError("시군구 코드(5자리 숫자)가 필요해요.")
        if target_kind == "APT":
            if not (apt_seq and _APT_SEQ_RE.match(apt_seq)):
                raise WatchRuleError("단지 감시는 공식 단지 코드(aptSeq)가 필요해요.")
            prefix = apt_seq.split("-", 1)[0]
            if "-" in apt_seq and _LAWD_RE.match(prefix) and prefix != str(lawd_cd):
                raise WatchRuleError("단지 코드와 시군구 코드가 서로 달라요.")
        elif nh or sd:
            raise WatchRuleError("신고가·급락 알림은 공식 단지 코드가 있는 단지 감시에서만 가능해요.")
        for v in (area_min, area_max):
            if v is not None and not (AREA_MIN_BOUND <= v <= AREA_MAX_BOUND):
                raise WatchRuleError("전용면적은 10~400㎡ 범위로 입력해 주세요.")
        if area_min is not None and area_max is not None and area_min > area_max:
            raise WatchRuleError("면적 범위가 올바르지 않아요.")
        if budget is not None and not (Decimal(0) < budget <= MAX_BUDGET_MANWON):
            raise WatchRuleError("예산 금액이 올바르지 않아요.")
        if nb and budget is None:
            raise WatchRuleError("예산 이하 알림에는 예산이 필요해요.")
        if not (nb or nh or sd):
            raise WatchRuleError("예산이 필요해요 (지역 감시는 예산 이하 거래만 알려드려요)."
                                 if target_kind == "REGION" else "알림 유형을 하나 이상 선택해 주세요.")
        if not (1 <= int(history_months) <= MAX_HISTORY_MONTHS):
            raise WatchRuleError("비교 기간은 1~24개월이에요.")

    def create_rule(
        self, chat_id: str, *, lawd_cd: str, apt_seq: Optional[str] = None, apt_name: Optional[str] = None,
        area_min_m2: Any = None, area_max_m2: Any = None, budget_manwon: Any = None,
        notify_budget: Optional[bool] = None, notify_new_high: Optional[bool] = None,
        notify_sharp_drop: Optional[bool] = None, history_months: int = DEFAULT_HISTORY_MONTHS,
        region_sido: Optional[str] = None, region_sigungu: Optional[str] = None, now: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """APT when `apt_seq` is given (신고가·급락 default on), otherwise REGION (budget only; 신고가·급락 forced off)."""
        cid = str(chat_id or "").strip()
        if not cid:
            raise WatchRuleError("chat 정보가 없어요.")
        seq = (str(apt_seq).strip() or None) if apt_seq is not None else None
        kind = "APT" if seq else "REGION"
        budget = to_decimal(budget_manwon)
        lo, hi = to_decimal(area_min_m2), to_decimal(area_max_m2)
        nb = (budget is not None) if notify_budget is None else bool(notify_budget)
        if kind == "APT":
            nh = True if notify_new_high is None else bool(notify_new_high)
            sd = True if notify_sharp_drop is None else bool(notify_sharp_drop)
        else:
            nh = sd = False
        self._validate(kind, str(lawd_cd or ""), seq, lo, hi, budget, nb, nh, sd, int(history_months))
        ts = _utc_text(now)
        name = (str(apt_name).strip()[:MAX_APT_NAME_CHARS] or None) if apt_name else None
        with self.db.transaction() as conn:
            n = conn.execute("SELECT COUNT(*) FROM chungyak_watch_rules WHERE chat_id = ? AND is_active = 1",
                             (cid,)).fetchone()[0]
            if int(n) >= MAX_RULES_PER_CHAT:
                raise WatchRuleError(f"감시는 최대 {MAX_RULES_PER_CHAT}개까지 등록할 수 있어요.")
            cur = conn.execute(
                """INSERT INTO chungyak_watch_rules
                   (chat_id, target_kind, apt_seq, apt_name, lawd_cd, region_sido, region_sigungu, area_min_m2,
                    area_max_m2, area_tolerance_m2, budget_manwon, notify_budget, notify_new_high, notify_sharp_drop,
                    history_months, rule_version, effective_at_utc, backfill_policy, is_active, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 'NONE', 1, ?, ?)""",
                (cid, kind, seq, name, str(lawd_cd), region_sido, region_sigungu, decimal_text(lo), decimal_text(hi),
                 decimal_text(DEFAULT_AREA_TOLERANCE_M2), decimal_text(budget), int(nb), int(nh), int(sd),
                 int(history_months), ts, ts, ts),
            )
            return dict(conn.execute("SELECT * FROM chungyak_watch_rules WHERE rule_id = ?",
                                     (int(cur.lastrowid),)).fetchone())

    def update_rule(self, chat_id: str, rule_id: int, now: Optional[datetime] = None,
                    **fields: Any) -> Optional[dict[str, Any]]:
        """Owner-only edit. Bumps `rule_version`, resets `effective_at_utc` and suppresses the old version's queued
        events (SUPPRESSED_RULE) — the new version never backfills already-observed trades."""
        allowed = {"area_min_m2", "area_max_m2", "budget_manwon", "notify_budget", "notify_new_high",
                   "notify_sharp_drop", "history_months", "apt_name"}
        bad = set(fields) - allowed
        if bad:
            raise WatchRuleError(f"수정할 수 없는 항목: {', '.join(sorted(bad))}")
        ts = _utc_text(now)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM chungyak_watch_rules WHERE rule_id = ? AND chat_id = ? AND is_active = 1",
                               (int(rule_id), str(chat_id))).fetchone()
            if row is None:
                return None
            merged = {**dict(row), **fields}
            lo, hi = to_decimal(merged.get("area_min_m2")), to_decimal(merged.get("area_max_m2"))
            budget = to_decimal(merged.get("budget_manwon"))
            nb, nh, sd = (bool(int(merged.get(k) or 0)) for k in ("notify_budget", "notify_new_high",
                                                                   "notify_sharp_drop"))
            self._validate(row["target_kind"], row["lawd_cd"], row["apt_seq"], lo, hi, budget, nb, nh, sd,
                           int(merged["history_months"]))
            name = merged.get("apt_name")
            conn.execute(
                """UPDATE chungyak_watch_rules SET area_min_m2 = ?, area_max_m2 = ?, budget_manwon = ?,
                     notify_budget = ?, notify_new_high = ?, notify_sharp_drop = ?, history_months = ?, apt_name = ?,
                     rule_version = rule_version + 1, effective_at_utc = ?, updated_at = ?
                   WHERE rule_id = ? AND chat_id = ?""",
                (decimal_text(lo), decimal_text(hi), decimal_text(budget), int(nb), int(nh), int(sd),
                 int(merged["history_months"]), (str(name)[:MAX_APT_NAME_CHARS] if name else None), ts, ts,
                 int(rule_id), str(chat_id)))
            self._suppress_rule_queue(conn, int(rule_id), ts)
            return dict(conn.execute("SELECT * FROM chungyak_watch_rules WHERE rule_id = ?",
                                     (int(rule_id),)).fetchone())

    @staticmethod
    def _suppress_rule_queue(conn: sqlite3.Connection, rule_id: int, ts: str) -> None:
        conn.execute(
            "UPDATE chungyak_watch_events SET state = 'SUPPRESSED_RULE', updated_at = ? "
            "WHERE rule_id = ? AND state IN ('DETECTED', 'QUEUED_MORNING')", (ts, int(rule_id)))

    def deactivate_rule(self, chat_id: str, rule_id: int, now: Optional[datetime] = None) -> bool:
        ts = _utc_text(now)
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE chungyak_watch_rules SET is_active = 0, updated_at = ? "
                "WHERE rule_id = ? AND chat_id = ? AND is_active = 1", (ts, int(rule_id), str(chat_id)))
            if cur.rowcount <= 0:
                return False
            self._suppress_rule_queue(conn, int(rule_id), ts)
            return True

    def get_rule(self, chat_id: str, rule_id: int) -> Optional[dict[str, Any]]:
        """Ownership-checked (callback ids are never trusted). Inactive rules are not returned."""
        with self.db.reader() as conn:
            row = conn.execute(
                "SELECT * FROM chungyak_watch_rules WHERE rule_id = ? AND chat_id = ? AND is_active = 1",
                (int(rule_id), str(chat_id))).fetchone()
            return dict(row) if row is not None else None

    def list_rules(self, chat_id: str, include_inactive: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM chungyak_watch_rules WHERE chat_id = ?" + ("" if include_inactive else " AND is_active = 1")
        with self.db.reader() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY rule_id", (str(chat_id),)).fetchall()]

    def active_scopes(self) -> dict[str, int]:
        """lawd_cd -> max history_months across active rules."""
        with self.db.reader() as conn:
            rows = conn.execute("SELECT lawd_cd, MAX(history_months) FROM chungyak_watch_rules WHERE is_active = 1 "
                                "GROUP BY lawd_cd").fetchall()
        return {str(r[0]): max(1, min(int(r[1] or DEFAULT_HISTORY_MONTHS), MAX_HISTORY_MONTHS))
                for r in rows if _LAWD_RE.match(str(r[0] or ""))}

    # ------------------------------------------------------------------ collection
    def _needs_backfill(self, lawd_cd: str, now: datetime) -> bool:
        with self.db.reader() as conn:
            row = conn.execute(
                "SELECT finished_at_utc FROM chungyak_market_collection_runs WHERE scope_key = ? AND status = 'FRESH' "
                "ORDER BY finished_at_utc DESC LIMIT 1", (str(lawd_cd),)).fetchone()
        finished = _parse_utc(row[0]) if row is not None else None
        return finished is None or (_aware(now).astimezone(timezone.utc) - finished) > REBASELINE_AFTER

    def _begin_run(self, lawd_cd: str, months: list[str], trigger: str, backfill: bool,
                   now: datetime) -> Optional[str]:
        """RUNNING manifest row; None when another run for the scope is in flight (single flight)."""
        ts = _utc_text(now)
        batch_id = uuid.uuid4().hex
        with self.db.transaction() as conn:
            conn.execute(  # crashed process -> ERROR, never silently FRESH
                "UPDATE chungyak_market_collection_runs SET status = 'ERROR', error_detail = 'ABANDONED', "
                "finished_at_utc = ? WHERE status = 'RUNNING' AND started_at_utc < ?",
                (ts, _utc_text(_aware(now) - RUNNING_GUARD)))
            if conn.execute("SELECT 1 FROM chungyak_market_collection_runs WHERE scope_key = ? AND status = 'RUNNING'",
                            (str(lawd_cd),)).fetchone() is not None:
                return None
            conn.execute(
                """INSERT INTO chungyak_market_collection_runs
                   (batch_id, scope_key, scope_hash, status, months, initial_backfill, trigger_context, started_at_utc)
                   VALUES (?, ?, ?, 'RUNNING', ?, ?, ?, ?)""",
                (batch_id, str(lawd_cd), _scope_hash(lawd_cd, months), ",".join(months), int(backfill), str(trigger),
                 ts))
        return batch_id

    def _fail_run(self, batch_id: str, reason: str, required: int, ok: int, now: datetime) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE chungyak_market_collection_runs SET status = 'UNAVAILABLE', error_detail = ?, "
                "required_pages = ?, successful_pages = ?, finished_at_utc = ? WHERE batch_id = ? AND status = 'RUNNING'",
                (str(reason)[:120], int(required), int(ok), _utc_text(now), batch_id))

    def _run_row(self, batch_id: str) -> dict[str, Any]:
        with self.db.reader() as conn:
            row = conn.execute("SELECT * FROM chungyak_market_collection_runs WHERE batch_id = ?",
                               (batch_id,)).fetchone()
            return dict(row) if row is not None else {"batch_id": batch_id, "status": "ERROR"}

    def collect(self, *, trigger: str = "CRON_TICK", now: Optional[datetime] = None) -> dict[str, Any]:
        """`--watch-collect`: every active LAWD_CD scope -> FRESH batch (observations + events) or a silenced run.
        Never sends. Scope isolation: one failing scope never blocks the others."""
        moment = _aware(now)
        trig = str(getattr(trigger, "value", trigger))
        stats: dict[str, Any] = {"scopes": 0, "fresh": 0, "silenced": 0, "initial_backfill": 0,
                                 "new_observations": 0, "revoked": 0, "events": 0, "runs": []}
        for lawd, hist in sorted(self.active_scopes().items()):
            stats["scopes"] += 1
            try:
                run = self._collect_scope(lawd, hist, trig, moment)
            except Exception as exc:  # defensive: scope isolation
                logger.warning("watch collect scope %s failed: %s", lawd, type(exc).__name__)
                run = {"scope_key": lawd, "status": "ERROR", "error_detail": type(exc).__name__}
            stats["runs"].append(run)
            if run.get("status") == "FRESH":
                stats["fresh"] += 1
                stats["initial_backfill"] += int(run.get("initial_backfill") or 0)
                stats["new_observations"] += int(run.get("new_observations") or 0)
                stats["revoked"] += int(run.get("revoked_observations") or 0)
                stats["events"] += int(run.get("events_created") or 0)
            else:
                stats["silenced"] += 1
        return stats

    def _collect_scope(self, lawd_cd: str, history_months: int, trigger: str, now: datetime) -> dict[str, Any]:
        as_of = to_kst(now).date()
        backfill = self._needs_backfill(lawd_cd, now)
        months = window_months(as_of, history_months if backfill else INCREMENTAL_MONTHS)
        batch = self._begin_run(lawd_cd, months, trigger, backfill, now)
        if batch is None:
            return {"scope_key": lawd_cd, "status": "SKIPPED_RUNNING", "error_detail": "RUNNING"}
        if not self.available():
            self._fail_run(batch, "NO_API_KEY", 0, 0, now)
            return self._run_row(batch)
        rows: list[TradeRow] = []
        required = ok = 0
        reason: Optional[str] = None
        try:
            for ym in months:
                page = 1
                while True:
                    required += 1
                    self.api_calls += 1
                    status, text = self.fetch_xml(TRADE_ENDPOINT, {"LAWD_CD": lawd_cd, "DEAL_YMD": ym,
                                                                   "pageNo": page, "numOfRows": self.num_of_rows})
                    if int(status) != 200:
                        raise MarketApiError(f"HTTP_{int(status)}")
                    recs, total = parse_rtms_trade_rows(text, lawd_cd=lawd_cd, as_of=_month_end(as_of))
                    ok += 1
                    rows.extend(recs)
                    if page * self.num_of_rows >= total:
                        break
                    if page >= self.max_pages:
                        raise MarketApiError("PAGE_CAP")
                    page += 1
        except MarketApiError as exc:
            reason = exc.code
        except Exception as exc:  # network / timeout -> silenced (no events)
            reason = type(exc).__name__[:60]
        if reason is None and not rows:
            reason = "ZERO_ROWS"
        if reason is not None:
            self._fail_run(batch, reason, required, ok, now)
            return self._run_row(batch)
        self._apply_fresh_batch(batch, lawd_cd, rows, as_of=as_of, required=required, ok=ok, now=now)
        return self._run_row(batch)

    def _apply_fresh_batch(self, batch_id: str, lawd_cd: str, rows: list[TradeRow], *, as_of: date, required: int,
                           ok: int, now: datetime) -> None:
        """Atomic: observation upsert + 해제 REVOKED + event detection + run -> FRESH (one BEGIN IMMEDIATE)."""
        ts = _utc_text(now)
        as_of_text = as_of.isoformat()
        new = revoked = 0
        with self.db.transaction() as conn:
            run = conn.execute("SELECT * FROM chungyak_market_collection_runs WHERE batch_id = ?",
                               (batch_id,)).fetchone()
            if run is None or run["status"] != "RUNNING":
                return
            backfill = bool(int(run["initial_backfill"] or 0))
            alert_ids: list[int] = []
            for r in rows:
                payload_hash = hashlib.sha256(r.row_key.encode("utf-8")).hexdigest()[:16]
                existing = conn.execute(
                    "SELECT observation_id, status FROM chungyak_market_observations WHERE source_row_key = ?",
                    (r.row_key,)).fetchone()
                if r.cancelled:
                    revocation = f"CANCEL:{r.cancel_day or 'Y'}|{r.row_key}"[:300]
                    if existing is None:  # 해제 행만 관측 -> REVOKED 로 기록 (이후 ACTIVE 로 되살아나지 않음)
                        conn.execute(
                            """INSERT INTO chungyak_market_observations
                               (provider, source_row_key, source_identity_key, apt_seq, apt_name, lawd_cd, umd_name,
                                jibun, floor, deal_date, area_m2, amount_manwon, status, first_observed_at_utc,
                                last_observed_at_utc, first_batch_id, last_batch_id, source_fetched_at_utc,
                                source_as_of_kst, payload_hash, revoked_at_utc, revocation_source_key)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'REVOKED', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (PROVIDER, r.row_key, r.identity_key, r.apt_seq or None, r.apt_name, r.lawd_cd,
                             r.umd_name, r.jibun, r.floor, r.deal_date.isoformat(), decimal_text(r.area_m2),
                             decimal_text(r.amount_manwon), ts, ts, batch_id, batch_id, ts, as_of_text, payload_hash,
                             ts, revocation))
                        revoked += 1
                    elif existing["status"] == "ACTIVE":
                        oid = int(existing["observation_id"])
                        conn.execute(
                            """UPDATE chungyak_market_observations SET status = 'REVOKED', revoked_at_utc = ?,
                                 revocation_source_key = ?, last_observed_at_utc = ?, last_batch_id = ?
                               WHERE observation_id = ?""", (ts, revocation, ts, batch_id, oid))
                        # 사후 해제: 미발송 이벤트만 억제 (자동 재발송 / 정정 발송 없음)
                        conn.execute(
                            "UPDATE chungyak_watch_events SET state = 'SUPPRESSED_REVOKED', updated_at = ? "
                            "WHERE observation_id = ? AND state IN ('DETECTED', 'QUEUED_MORNING')", (ts, oid))
                        revoked += 1
                    continue
                if existing is not None:
                    conn.execute("UPDATE chungyak_market_observations SET last_observed_at_utc = ?, last_batch_id = ? "
                                 "WHERE observation_id = ?", (ts, batch_id, existing["observation_id"]))
                    continue
                prior = conn.execute(
                    "SELECT observation_id, source_revision FROM chungyak_market_observations "
                    "WHERE source_identity_key = ? AND status = 'ACTIVE' ORDER BY observation_id DESC LIMIT 1",
                    (r.identity_key,)).fetchone()
                cur = conn.execute(
                    """INSERT INTO chungyak_market_observations
                       (provider, source_row_key, source_identity_key, source_revision, apt_seq, apt_name, lawd_cd,
                        umd_name, jibun, floor, deal_date, area_m2, amount_manwon, status, first_observed_at_utc,
                        last_observed_at_utc, first_batch_id, last_batch_id, source_fetched_at_utc, source_as_of_kst,
                        payload_hash, supersedes_observation_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (PROVIDER, r.row_key, r.identity_key, (int(prior["source_revision"]) + 1) if prior else 1,
                     r.apt_seq or None, r.apt_name, r.lawd_cd, r.umd_name, r.jibun, r.floor, r.deal_date.isoformat(),
                     decimal_text(r.area_m2), decimal_text(r.amount_manwon), ts, ts, batch_id, batch_id, ts,
                     as_of_text, payload_hash, int(prior["observation_id"]) if prior else None))
                new += 1
                if prior is None:  # an ambiguous revision is stored but never alerted
                    alert_ids.append(int(cur.lastrowid))
            events = 0
            if not backfill and alert_ids:
                events = self._detect_events(conn, batch_id, str(lawd_cd), alert_ids, as_of_text, now)
            conn.execute(
                """UPDATE chungyak_market_collection_runs SET status = 'FRESH', required_pages = ?,
                     successful_pages = ?, row_count = ?, new_observations = ?, revoked_observations = ?,
                     events_created = ?, as_of_kst = ?, finished_at_utc = ? WHERE batch_id = ?""",
                (int(required), int(ok), len(rows), new, revoked, events, as_of_text, ts, batch_id))

    @staticmethod
    def _history(conn: sqlite3.Connection, obs: dict[str, Any], batch_id: str, tolerance: Decimal,
                 history_months: int) -> list[Decimal]:
        """Same aptSeq, ACTIVE, |area - obs area| <= tolerance, deal within the rule window — excluding the trade
        itself and every trade first seen in the same batch (no self / peer baseline)."""
        deal = date.fromisoformat(str(obs["deal_date"]))
        area = to_decimal(obs["area_m2"])
        if area is None:
            return []
        out: list[Decimal] = []
        for r in conn.execute(
            """SELECT area_m2, amount_manwon FROM chungyak_market_observations
               WHERE apt_seq = ? AND status = 'ACTIVE' AND observation_id <> ? AND first_batch_id <> ?
                 AND deal_date <= ? AND deal_date >= ?""",
            (obs["apt_seq"], obs["observation_id"], batch_id, deal.isoformat(),
             months_before(deal, history_months).isoformat()),
        ).fetchall():
            a, amt = to_decimal(r["area_m2"]), to_decimal(r["amount_manwon"])
            if a is not None and amt is not None and amt > 0 and abs(a - area) <= tolerance:
                out.append(amt)
        return out

    def _detect_events(self, conn: sqlite3.Connection, batch_id: str, lawd_cd: str, obs_ids: list[int],
                       as_of_text: str, now: datetime) -> int:
        rules = [dict(r) for r in conn.execute(
            "SELECT * FROM chungyak_watch_rules WHERE is_active = 1 AND lawd_cd = ? ORDER BY rule_id",
            (lawd_cd,)).fetchall()]
        if not rules:
            return 0
        ts = _utc_text(now)
        slot = next_morning_slot(now).strftime(SLOT_FMT)
        created = 0
        for oid in obs_ids:
            obs = dict(conn.execute("SELECT * FROM chungyak_market_observations WHERE observation_id = ?",
                                    (oid,)).fetchone())
            for rule in rules:
                if not rule_matches(obs, rule):
                    continue
                history: list[Decimal] = []
                if rule["target_kind"] == "APT" and (int(rule["notify_new_high"] or 0)
                                                     or int(rule["notify_sharp_drop"] or 0)):
                    tol = to_decimal(rule.get("area_tolerance_m2"))
                    history = self._history(conn, obs, batch_id, DEFAULT_AREA_TOLERANCE_M2 if tol is None else tol,
                                            int(rule["history_months"] or DEFAULT_HISTORY_MONTHS))
                for hit in evaluate_rule(obs, rule, history):
                    cur = conn.execute(
                        """INSERT OR IGNORE INTO chungyak_watch_events
                           (rule_id, rule_version, chat_id, observation_id, event_type, state, idempotency_key,
                            collection_batch_id, source_freshness, source_as_of_kst, metric_value, baseline_value,
                            delta_value, delta_pct, sample_count, threshold_snapshot, scheduled_at_kst,
                            detected_at_utc, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, 'QUEUED_MORNING', ?, ?, 'FRESH', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (rule["rule_id"], rule["rule_version"], rule["chat_id"], oid, hit["event_type"],
                         make_idempotency_key(rule["rule_id"], rule["rule_version"], hit["event_type"], oid),
                         batch_id, as_of_text, decimal_text(hit["metric"]), decimal_text(hit["baseline"]),
                         decimal_text(hit["delta"]), decimal_text(hit["pct"]), hit["sample_count"],
                         json.dumps(hit["threshold"], ensure_ascii=False, sort_keys=True), slot, ts, ts, ts))
                    created += int(cur.rowcount > 0)
        return created

    # ------------------------------------------------------------------ read views
    _EVENT_VIEW_SQL = """SELECT e.*, o.apt_seq, o.apt_name, o.lawd_cd, o.umd_name, o.floor, o.deal_date, o.area_m2,
                                o.amount_manwon, o.status AS observation_status, r.target_kind,
                                r.is_active AS rule_active, r.rule_version AS current_rule_version,
                                r.apt_name AS rule_apt_name
                           FROM chungyak_watch_events e
                           JOIN chungyak_market_observations o ON o.observation_id = e.observation_id
                           LEFT JOIN chungyak_watch_rules r ON r.rule_id = e.rule_id"""

    def get_event(self, chat_id: str, event_id: int) -> Optional[dict[str, Any]]:
        with self.db.reader() as conn:
            row = conn.execute(self._EVENT_VIEW_SQL + " WHERE e.event_id = ? AND e.chat_id = ?",
                               (int(event_id), str(chat_id))).fetchone()
            return dict(row) if row is not None else None

    def list_events(self, chat_id: str, limit: int = 5) -> list[dict[str, Any]]:
        with self.db.reader() as conn:
            return [dict(r) for r in conn.execute(
                self._EVENT_VIEW_SQL + " WHERE e.chat_id = ? ORDER BY e.event_id DESC LIMIT ?",
                (str(chat_id), max(1, min(int(limit), 20)))).fetchall()]

    def list_all_events(self) -> list[dict[str, Any]]:
        with self.db.reader() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM chungyak_watch_events ORDER BY event_id").fetchall()]

    def list_observations(self) -> list[dict[str, Any]]:
        with self.db.reader() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM chungyak_market_observations ORDER BY observation_id").fetchall()]

    def list_deliveries(self) -> list[dict[str, Any]]:
        with self.db.reader() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM chungyak_watch_deliveries ORDER BY created_at_utc, delivery_key").fetchall()]

    def quota_used(self, chat_id: str, quota_date_kst: str) -> int:
        with self.db.reader() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM chungyak_watch_deliveries WHERE chat_id = ? AND quota_date_kst = ?",
                (str(chat_id), str(quota_date_kst))).fetchone()[0])

    def latest_fresh_as_of(self) -> Optional[str]:
        with self.db.reader() as conn:
            row = conn.execute(
                "SELECT MAX(as_of_kst) FROM chungyak_market_collection_runs WHERE status = 'FRESH'").fetchone()
            return str(row[0]) if row and row[0] else None

    # ------------------------------------------------------------------ delivery ledger
    def sweep_expired_leases(self, now: Optional[datetime] = None) -> int:
        """PENDING with an expired lease -> UNKNOWN (delivery + event). UNKNOWN is terminal (never retried)."""
        ts = _utc_text(now)
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT delivery_key, event_id FROM chungyak_watch_deliveries "
                "WHERE status = 'PENDING' AND lease_expires_at_utc IS NOT NULL AND lease_expires_at_utc < ?",
                (ts,)).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE chungyak_watch_deliveries SET status = 'UNKNOWN', lease_token = NULL, "
                    "lease_expires_at_utc = NULL, error_detail = 'LEASE_EXPIRED', updated_at_utc = ? "
                    "WHERE delivery_key = ? AND status = 'PENDING'", (ts, r["delivery_key"]))
                conn.execute("UPDATE chungyak_watch_events SET state = 'UNKNOWN', updated_at = ? WHERE event_id = ?",
                             (ts, r["event_id"]))
            return len(rows)

    def expire_missed(self, now: Optional[datetime] = None) -> int:
        """Queued events whose 08:00 window (15 min) passed -> WINDOW_MISSED (no compensatory send)."""
        cutoff = (to_kst(now) - timedelta(minutes=MORNING_WINDOW_MINUTES)).strftime(SLOT_FMT)
        with self.db.transaction() as conn:
            return conn.execute(
                "UPDATE chungyak_watch_events SET state = 'WINDOW_MISSED', updated_at = ? "
                "WHERE state IN ('DETECTED', 'QUEUED_MORNING') AND scheduled_at_kst <= ?",
                (_utc_text(now), cutoff)).rowcount

    def due_events(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """Queued events of today's 08:00 slot (caller checks the window)."""
        slot = datetime.combine(to_kst(now).date(), MORNING_SLOT, tzinfo=KST).strftime(SLOT_FMT)
        with self.db.reader() as conn:
            return [dict(r) for r in conn.execute(
                self._EVENT_VIEW_SQL + " WHERE e.state IN ('DETECTED', 'QUEUED_MORNING') AND e.scheduled_at_kst = ? "
                "ORDER BY e.event_id", (slot,)).fetchall()]

    def reserve_event(self, event_id: int, *, now: Optional[datetime] = None, lease_seconds: int = LEASE_SECONDS,
                      trigger: str = "CRON_TICK") -> dict[str, Any]:
        """Atomic quota slot (1..3 per chat per KST day) + PENDING lease in one BEGIN IMMEDIATE.
        result: RESERVED | QUOTA (daily quota exhausted -> SUPPRESSED_QUOTA) | SKIP (not sendable)."""
        moment = _aware(now)
        ts = _utc_text(moment)
        with self.db.transaction() as conn:
            ev = conn.execute(
                "SELECT e.*, o.status AS obs_status, r.is_active AS rule_active, r.rule_version AS cur_version "
                "FROM chungyak_watch_events e "
                "JOIN chungyak_market_observations o ON o.observation_id = e.observation_id "
                "LEFT JOIN chungyak_watch_rules r ON r.rule_id = e.rule_id WHERE e.event_id = ?",
                (int(event_id),)).fetchone()
            if ev is None or ev["state"] not in QUEUED_STATES:
                return {"result": "SKIP", "reason": "NOT_QUEUED"}
            if ev["obs_status"] != "ACTIVE":
                conn.execute("UPDATE chungyak_watch_events SET state = 'SUPPRESSED_REVOKED', updated_at = ? "
                             "WHERE event_id = ?", (ts, int(event_id)))
                return {"result": "SKIP", "reason": "REVOKED"}
            if not int(ev["rule_active"] or 0) or int(ev["cur_version"] or 0) != int(ev["rule_version"]):
                conn.execute("UPDATE chungyak_watch_events SET state = 'SUPPRESSED_RULE', updated_at = ? "
                             "WHERE event_id = ?", (ts, int(event_id)))
                return {"result": "SKIP", "reason": "RULE"}
            if conn.execute("SELECT 1 FROM chungyak_watch_deliveries WHERE event_id = ? AND channel_type = ?",
                            (int(event_id), CHANNEL_TYPE)).fetchone() is not None:
                return {"result": "SKIP", "reason": "DUPLICATE"}
            quota_date = to_kst(moment).date().isoformat()
            used = {int(r[0]) for r in conn.execute(
                "SELECT quota_slot FROM chungyak_watch_deliveries WHERE chat_id = ? AND quota_date_kst = ?",
                (str(ev["chat_id"]), quota_date)).fetchall()}
            free = [s for s in range(1, DAILY_QUOTA + 1) if s not in used]
            if not free:
                conn.execute("UPDATE chungyak_watch_events SET state = 'SUPPRESSED_QUOTA', updated_at = ? "
                             "WHERE event_id = ?", (ts, int(event_id)))
                return {"result": "QUOTA"}
            key = f"cywd:{int(event_id):012d}"
            token = uuid.uuid4().hex
            conn.execute(
                """INSERT INTO chungyak_watch_deliveries
                   (delivery_key, event_id, rule_id, chat_id, channel_type, quota_date_kst, quota_slot, status,
                    attempt_no, lease_token, lease_expires_at_utc, scheduled_at_kst, trigger_context, created_at_utc,
                    updated_at_utc)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', 1, ?, ?, ?, ?, ?, ?)""",
                (key, int(event_id), int(ev["rule_id"]), str(ev["chat_id"]), CHANNEL_TYPE, quota_date, free[0], token,
                 _utc_text(moment + timedelta(seconds=int(lease_seconds))), ev["scheduled_at_kst"], str(trigger),
                 ts, ts))
            conn.execute("UPDATE chungyak_watch_events SET state = 'PENDING', updated_at = ? WHERE event_id = ?",
                         (ts, int(event_id)))
            return {"result": "RESERVED", "delivery_key": key, "lease_token": token, "quota_slot": free[0]}

    def finalize(self, delivery_key: str, lease_token: str, status: str, provider_msg_id: Optional[str] = None,
                 error: Optional[str] = None, *, now: Optional[datetime] = None) -> bool:
        """Lease-fenced: only the current PENDING lease holder may write SENT / FAILED / UNKNOWN."""
        if status not in ("SENT", "FAILED", "UNKNOWN"):
            raise ValueError(status)
        ts = _utc_text(now)
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE chungyak_watch_deliveries SET status = ?, provider_msg_id = ?, error_detail = ?,
                     lease_token = NULL, lease_expires_at_utc = NULL, updated_at_utc = ?
                   WHERE delivery_key = ? AND lease_token = ? AND status = 'PENDING'""",
                (status, provider_msg_id, (str(error)[:300] if error else None), ts, delivery_key, lease_token))
            if cur.rowcount == 0:
                return False
            conn.execute(
                "UPDATE chungyak_watch_events SET state = ?, updated_at = ? WHERE event_id = "
                "(SELECT event_id FROM chungyak_watch_deliveries WHERE delivery_key = ?)", (status, ts, delivery_key))
            return True

    # ------------------------------------------------------------------ dispatch
    def dispatch(
        self, channel: Any, *, active_chat_ids_provider: Optional[Callable[[], Any]] = None,
        dispatcher: Any = None, trigger: str = "CRON_TICK", now: Optional[datetime] = None, dry_run: bool = False,
        lock_dir: Optional[str | Path] = None,
        renderer: Optional[Callable[[dict[str, Any]], tuple[str, dict[str, Any]]]] = None,
    ) -> dict[str, Any]:
        """`--watch-dispatch`: WATCH_RADAR ledger only. CRON_TICK inside 08:00~08:15 KST sends; STARTUP_INIT / MANUAL
        never send; missed windows -> WINDOW_MISSED. `dry_run` plans only (no ledger writes at all). Live sends are
        Fail-Closed on the alerts.sqlite3 gate and the shared send lock (`lock_dir`)."""
        trig = str(getattr(trigger, "value", trigger))
        moment = _aware(now)
        now_kst = to_kst(moment)
        stats: dict[str, Any] = {
            "trigger": trig, "now_kst": now_kst.strftime(TS_FMT), "in_window": in_morning_window(moment),
            "dry_run": bool(dry_run), "blocked": False, "blocked_reason": None, "lease_expired_to_unknown": 0,
            "window_missed": 0, "due": 0, "sent": 0, "unknown": 0, "failed": 0, "suppressed_quota": 0,
            "suppressed_revoked": 0, "suppressed_rule": 0, "skipped_inactive": 0, "planned": [],
        }
        if not dry_run:
            stats["lease_expired_to_unknown"] = self.sweep_expired_leases(moment)
            stats["window_missed"] = self.expire_missed(moment)
        if trig != "CRON_TICK" or not stats["in_window"]:
            return stats  # [PROD-LIVE] STARTUP_INIT / restart / out-of-window never sends
        try:
            if active_chat_ids_provider is None:
                raise RuntimeError("active subscription provider not configured")
            active = {str(c) for c in active_chat_ids_provider()}
        except Exception as exc:  # Fail-Closed (alerts.sqlite3 gate unreadable)
            stats["blocked"], stats["blocked_reason"] = True, f"GATE:{type(exc).__name__}"
            logger.warning("[PROD-LIVE] watch dispatch BLOCKED (gate): %s", type(exc).__name__)
            return stats
        if dry_run:
            for ev in self.due_events(moment):
                stats["due"] += 1
                if str(ev["chat_id"]) in active and int(ev.get("rule_active") or 0):
                    stats["planned"].append((CHANNEL_TYPE, str(ev["chat_id"]), int(ev["event_id"]), ev["event_type"]))
                else:
                    stats["skipped_inactive"] += 1
            return stats
        if lock_dir is None:
            return self._send_due(channel, active, dispatcher, trig, moment, now, stats, renderer)
        with send_lock(lock_dir) as acquired:
            if not acquired:
                stats["blocked"], stats["blocked_reason"] = True, "SEND_LOCK_BUSY"
                logger.warning("[PROD-LIVE] watch dispatch BLOCKED: another chungyak sender holds the lock")
                return stats
            return self._send_due(channel, active, dispatcher, trig, moment, now, stats, renderer)

    def _send_due(self, channel: Any, active: set[str], dispatcher: Any, trig: str, moment: datetime,
                  now: Optional[datetime], stats: dict[str, Any],
                  renderer: Optional[Callable[[dict[str, Any]], tuple[str, dict[str, Any]]]]) -> dict[str, Any]:
        if renderer is None:
            from chungyak_brief.channels.watch_telegram import render_event_push
            renderer = render_event_push
        if dispatcher is None:
            from chungyak_brief.channels.telegram_limiter import SafeTelegramDispatcher
            dispatcher = SafeTelegramDispatcher()
        events = self.due_events(moment)
        stats["due"] = len(events)
        for ev in events:
            chat = str(ev["chat_id"])
            if chat not in active:
                stats["skipped_inactive"] += 1
                continue  # left queued -> WINDOW_MISSED on a later sweep (never compensated)
            res = self.reserve_event(int(ev["event_id"]), now=moment, trigger=trig)
            if res["result"] == "QUOTA":
                stats["suppressed_quota"] += 1
                continue
            if res["result"] != "RESERVED":
                if res.get("reason") == "REVOKED":
                    stats["suppressed_revoked"] += 1
                elif res.get("reason") == "RULE":
                    stats["suppressed_rule"] += 1
                continue
            try:
                text, markup = renderer(ev)
                status, msg_id, err = dispatcher.send_one(channel, chat, text, reply_markup=markup)
            except Exception as exc:  # outcome unknown -> UNKNOWN (terminal, never resent)
                status, msg_id, err = "UNKNOWN", None, type(exc).__name__
            status = status if status in ("SENT", "FAILED", "UNKNOWN") else "FAILED"
            self.finalize(res["delivery_key"], res["lease_token"], status, msg_id, err,
                          now=moment if now is not None else utc_now())
            stats[{"SENT": "sent", "UNKNOWN": "unknown"}.get(status, "failed")] += 1
        return stats


# ================================================================================================ offline fixture
SAMPLE_LAWD_CD = "11680"
SAMPLE_APT_SEQ = "11680-9001"
SAMPLE_APT_NAME = "레이더샘플"
_SAMPLE_BASE_AMOUNTS: tuple[str, ...] = ("98,000", "101,000", "99,500", "102,000", "100,500", "97,500")


def _sample_trade(day: int, ym: str, area: str, amount: str, *, floor: int = 1, cancel: bool = False,
                  apt_seq: str = SAMPLE_APT_SEQ, apt_name: str = SAMPLE_APT_NAME) -> str:
    """One RTMS 매매 `<item>` (offline fixture)."""
    y, m = ym[:4], str(int(ym[4:]))
    cancel_tag = f"<cdealType>O</cdealType><cdealDay>{y[2:]}.{int(m):02d}.{int(day):02d}</cdealDay>" if cancel else ""
    return (f"<item><aptSeq>{apt_seq}</aptSeq><aptNm>{apt_name}</aptNm><umdNm>샘플동</umdNm><jibun>{day}</jibun>"
            f"<floor>{floor}</floor><excluUseAr>{area}</excluUseAr><dealYear>{y}</dealYear><dealMonth>{m}</dealMonth>"
            f"<dealDay>{day}</dealDay><dealAmount>{amount}</dealAmount>{cancel_tag}</item>")


def _sample_xml(items: list[str]) -> str:
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><response><header><resultCode>000</resultCode>"
            f"<resultMsg>OK</resultMsg></header><body><items>{''.join(items)}</items><numOfRows>1000</numOfRows>"
            f"<pageNo>1</pageNo><totalCount>{len(items)}</totalCount></body></response>")


def sample_watch_fetcher(extra: Optional[dict[str, list[str]]] = None) -> FetchXml:
    """Deterministic offline RTMS 매매 fetcher for `--demo` / tests: every month holds 3 trades of
    `SAMPLE_APT_SEQ` (84㎡대, 9.75억~10.2억); `extra` appends items per `DEAL_YMD`. No network."""
    added = {k: list(v) for k, v in (extra or {}).items()}

    def fetch(endpoint: str, params: dict[str, Any]) -> tuple[int, str]:
        ym = str(params.get("DEAL_YMD") or "")
        if len(ym) != 6 or not ym.isdigit():
            return 200, _sample_xml([])
        seed = int(ym) % len(_SAMPLE_BASE_AMOUNTS)
        items = [_sample_trade(5, ym, "84.50", "100,000", floor=7)]
        for i in range(2):
            amount = _SAMPLE_BASE_AMOUNTS[(seed + i) % len(_SAMPLE_BASE_AMOUNTS)]
            items.append(_sample_trade(10 + i * 5, ym, "84.90", amount, floor=3 + i))
        return 200, _sample_xml(items + added.get(ym, []))

    return fetch


__all__ = [
    "CHANNEL_TYPE",
    "DAILY_QUOTA",
    "EVENT_STATES",
    "EVENT_TYPES",
    "EVENT_TYPE_LABELS",
    "MAX_RULES_PER_CHAT",
    "SAMPLE_APT_SEQ",
    "SAMPLE_LAWD_CD",
    "SEND_LOCK_FILENAME",
    "WATCH_SCHEMA_SQL",
    "WatchRadar",
    "WatchRuleError",
    "evaluate_budget",
    "evaluate_new_high",
    "evaluate_rule",
    "evaluate_sharp_drop",
    "in_morning_window",
    "make_idempotency_key",
    "next_morning_slot",
    "sample_watch_fetcher",
    "send_lock",
    "to_kst",
]
