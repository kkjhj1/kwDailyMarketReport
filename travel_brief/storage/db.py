"""Production SQLite / Turso database management for Market Brief admin and runner."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
import json
import logging
from pathlib import Path
import sqlite3
import threading
import uuid
from typing import Any, Optional

from travel_brief.storage.models import (
    AttemptStatus,
    BatchStatus,
    DeliveryBatch,
    DeliveryJob,
    DeliveryJobRecipient,
    JobFinalStatus,
    Recipient,
    SystemConfig,
)


def _platform_active_subscriber_ids(
    db_path: str, bot_ids: tuple[str, ...], conn: Optional[sqlite3.Connection] = None
) -> Optional[set[str]]:
    """Platform subscription SSOT for outbound delivery (same DB or sibling `alerts.sqlite3`).
    None -> no platform `subscriptions` table reachable (standalone / `:memory:`): caller applies no filter.
    set  -> chat ids holding an ACTIVE subscription to `bot_ids` AND an ACTIVE/GRACE_PERIOD platform user.
    Fail-closed: a platform DB that exists but cannot be read yields an empty set."""

    def _query(c: sqlite3.Connection) -> Optional[set[str]]:
        tables = {
            r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('subscriptions', 'users')"
            ).fetchall()
        }
        if "subscriptions" not in tables:
            return None
        marks = ",".join("?" * len(bot_ids))
        sql = f"SELECT DISTINCT s.telegram_user_id FROM subscriptions s WHERE s.status = 'ACTIVE' AND s.bot_id IN ({marks})"
        if "users" in tables:
            sql += (
                " AND EXISTS (SELECT 1 FROM users u"
                " WHERE u.telegram_user_id = s.telegram_user_id AND u.status IN ('ACTIVE', 'GRACE_PERIOD'))"
            )
        return {str(r[0]).strip() for r in c.execute(sql, tuple(bot_ids)).fetchall()}

    try:
        if conn is not None:
            found = _query(conn)
            if found is not None:
                return found
        path = str(db_path or "").strip()
        if not path or path == ":memory:" or path.startswith("file:"):
            return None
        own = Path(path).resolve()
        candidates = [] if conn is not None else [own]
        sibling = own.with_name("alerts.sqlite3")
        if sibling != own:
            candidates.append(sibling)
        for cand in candidates:
            if not cand.is_file():
                continue
            ext = sqlite3.connect(str(cand), timeout=5.0)
            try:
                found = _query(ext)
            finally:
                ext.close()
            if found is not None:
                return found
        return None
    except Exception:
        return set()


DEFAULT_THRESHOLDS = {
    "KOSPI": {"unit": "PERCENT", "threshold": 3.0, "recovery": 1.5, "cooldown_minutes": 120, "max_daily": 2},
    "KOSDAQ": {"unit": "PERCENT", "threshold": 3.0, "recovery": 1.5, "cooldown_minutes": 120, "max_daily": 2},
    "KOSPI200": {"unit": "PERCENT", "threshold": 3.0, "recovery": 1.5, "cooldown_minutes": 120, "max_daily": 2},
    "USDKRW": {"unit": "PERCENT", "threshold": 1.2, "recovery": 0.6, "cooldown_minutes": 180, "max_daily": 2},
    "KR10Y": {"unit": "BASIS_POINTS", "threshold": 10.0, "recovery": 5.0, "cooldown_minutes": 240, "max_daily": 1},
    "US10Y": {"unit": "BASIS_POINTS", "threshold": 10.0, "recovery": 5.0, "cooldown_minutes": 240, "max_daily": 1},
    "WTI": {"unit": "PERCENT", "threshold": 4.0, "recovery": 2.0, "cooldown_minutes": 180, "max_daily": 2},
    "GOLD": {"unit": "PERCENT", "threshold": 2.5, "recovery": 1.2, "cooldown_minutes": 180, "max_daily": 2},
}

logger = logging.getLogger(__name__)

# Track B cap for NEW watches. Chats that already hold more (pre-cap users) are grandfathered: their existing
# watches stay active and editable; only new / re-activated watches are blocked while active >= 4.
WATCH_MAX_ACTIVE_PER_CHAT = 4
WATCH_PRESET_KINDS = ("DEAL", "FLOOR", "CUSTOM", "BASELINE")
WATCH_DAY_PATTERNS = ("ANY", "FRI_MON", "THU_SUN")
WATCH_DELIVERY_STATUSES = ("IN_FLIGHT", "SENT", "UNKNOWN", "FAILED")
# Statuses that count as "delivered" for duplicate / cooldown purposes (UNKNOWN is never auto-retried).
WATCH_BLOCKING_STATUSES = ("SENT", "UNKNOWN", "IN_FLIGHT")
WATCH_COOLDOWN_DAYS = 7
WATCH_MIN_REDROP_KRW = 10_000
TRAVEL_BOT_ID = "travel_bot"
# V2 watch model (additive columns; legacy rows keep their behaviour, see `_migrate_travel_watch_schema`)
WATCH_MODES = ("FLEX", "FIXED")
WATCH_HORIZONS = (1, 3, 6, 12)
WATCH_WEEKDAY_OPTIONS = ("WEEKEND", "WEEKDAY", "ANY", "OFFICE")
WATCH_NOTIFY_MODES = ("DROP", "DAILY")
WATCH_DELIVERY_KINDS = ("DAILY", "DROP", "NUDGE")
# Ledger kinds the DROP cooldown / re-drop floor / same-slot rule may see. NUDGE rows are NEVER included:
# a "target not reached" reminder must not block, re-anchor or otherwise influence a real price alert.
WATCH_PRICE_ALERT_KINDS = ("DAILY", "DROP")
# 7-day low-target nudge (DROP watches whose target is unrealistically low).
WATCH_NUDGE_COOLDOWN_DAYS = 7
WATCH_NUDGE_MAX_COUNT = 3
WATCH_NUDGE_MIN_AGE_DAYS = 7
# Opt-out flag for the nudge only (the DROP watch itself stays active).
_WATCH_NUDGE_COLUMNS: tuple[tuple[str, str], ...] = (("nudge_muted", "INTEGER NOT NULL DEFAULT 0"),)
# Per-watch pause: stays `is_active = 1` (visible, counts toward the cap) but is skipped by delivery.
_WATCH_PAUSE_COLUMNS: tuple[tuple[str, str], ...] = (("is_paused", "INTEGER NOT NULL DEFAULT 0"),)
# Flight-type preference: 0 == 무관 (경유 포함 허용, legacy default) / 1 == 직항만.
_WATCH_DIRECT_COLUMNS: tuple[tuple[str, str], ...] = (("direct_only", "INTEGER NOT NULL DEFAULT 0"),)
# Pre-upgrade rows were 6-month weekend-only watches: backfilled once so they keep that exact scope.
LEGACY_WATCH_BACKFILL = {"horizon_months": 6, "weekday_option": "WEEKEND"}
_WATCH_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("watch_mode", "TEXT NOT NULL DEFAULT 'FLEX'"),
    ("horizon_months", "INTEGER NOT NULL DEFAULT 3"),
    ("weekday_option", "TEXT NOT NULL DEFAULT 'ANY'"),
    ("fixed_dep_date", "TEXT DEFAULT NULL"),
    ("fixed_ret_date", "TEXT DEFAULT NULL"),
    ("notify_mode", "TEXT NOT NULL DEFAULT 'DROP'"),
    ("initial_price_krw", "INTEGER DEFAULT NULL"),
    ("last_daily_sent_date", "TEXT DEFAULT NULL"),
)
# Time-window filter (minutes of day 0..1439; NULL == no filter; from > to == overnight wrap).
WATCH_TIME_COLUMNS = ("dep_time_from_min", "dep_time_to_min", "ret_arr_from_min", "ret_arr_to_min")
_WATCH_TIME_COLUMNS: tuple[tuple[str, str], ...] = tuple((c, "INTEGER DEFAULT NULL") for c in WATCH_TIME_COLUMNS)


class _Unset:
    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


# Omitted-argument sentinel: `UNSET` keeps the stored value, `None` explicitly clears it to NULL.
UNSET: Any = _Unset()


def validate_time_pair(from_min: Any, to_min: Any) -> tuple[Optional[int], Optional[int]]:
    """Both None (no filter) or both ints in 0..1439 with from != to (from > to == overnight wrap)."""
    if from_min is None and to_min is None:
        return None, None
    if from_min is None or to_min is None:
        raise ValueError("time window requires both from and to (or neither)")
    if isinstance(from_min, bool) or isinstance(to_min, bool):
        raise ValueError("time window bounds must be integers")
    f, t = int(from_min), int(to_min)
    if f != from_min or t != to_min:
        raise ValueError("time window bounds must be integers")
    if not (0 <= f <= 1439 and 0 <= t <= 1439):
        raise ValueError("time window bounds must be within 0..1439")
    if f == t:
        raise ValueError("time window from and to must differ")
    return f, t


_DELIVERY_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("delivery_kind", "TEXT NOT NULL DEFAULT 'DROP'"),
    ("kst_date", "TEXT DEFAULT NULL"),
)
# Track A personalisation (travel_user_prefs V2). Invariant: freq == 'OFF' <-> weekly_brief_enabled = 0.
WEEKLY_BRIEF_FREQS = ("THU_1X", "TUE_THU_2X", "OFF")
WEEKLY_BRIEF_REGIONS = ("ALL", "JP", "TWHK", "CNMN", "SEASIA", "PAC", "OCE", "NA", "EU")
WEEKLY_BRIEF_THEMES = ("ALL", "RESORT", "CITY")
WEEKLY_BRIEF_DEFAULT_ON_FREQ = "THU_1X"
_PREFS_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("weekly_brief_region", "TEXT NOT NULL DEFAULT 'ALL'"),
    ("weekly_brief_theme", "TEXT NOT NULL DEFAULT 'ALL'"),
    ("weekly_brief_freq", "TEXT NOT NULL DEFAULT 'THU_1X'"),
)
_PREFS_DEFAULTS: dict[str, Any] = {
    "weekly_brief_enabled": True,
    "watches_paused": False,
    "weekly_brief_freq": WEEKLY_BRIEF_DEFAULT_ON_FREQ,
    "weekly_brief_region": "ALL",
    "weekly_brief_theme": "ALL",
}


def _sync_weekly_freq(enabled: bool, freq: Optional[str]) -> tuple[bool, str]:
    """Normalises (enabled, freq) so `freq == OFF <-> enabled == 0` always holds. `weekly_brief_enabled`
    is authoritative for on/off (legacy writers only know that column); an invalid freq maps to the default."""
    f = (freq or "").strip().upper()
    if f not in WEEKLY_BRIEF_FREQS:
        f = WEEKLY_BRIEF_DEFAULT_ON_FREQ
    if not enabled:
        return False, "OFF"
    if f == "OFF":
        f = WEEKLY_BRIEF_DEFAULT_ON_FREQ
    return True, f


class WatchLimitError(Exception):
    """Raised when activating another watch would exceed the per-chat active watch limit."""

    def __init__(self, limit: int, active: int):
        super().__init__(f"limit_exceeded: {active}/{limit} active watches")
        self.limit = limit
        self.active = active


@dataclass(frozen=True)
class WatchClaim:
    claimed: bool
    reason: str
    delivery_key: str
    lease_token: Optional[str] = None
    attempt_no: int = 0


@dataclass(frozen=True)
class InfoDeliveryClaim:
    claimed: bool
    reason: str
    delivery_key: str
    lease_token: Optional[str] = None
    attempt_no: int = 0


def _utc_str(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _topics_of(raw: Optional[str]) -> list[str]:
    return [t.strip().upper() for t in (raw or "").split(",") if t.strip()]


def watch_cooldown_block_reason(
    recent_rows: list[Any],
    dep_date: str,
    ret_date: str,
    price_krw: int,
    min_drop_krw: int = WATCH_MIN_REDROP_KRW,
    allow_same_slot_drop: bool = False,
) -> Optional[str]:
    """7-day anti-spam rule over recent SENT/UNKNOWN/IN_FLIGHT rows of ONE watch.
    Same (dep, ret) slot -> `slot_cooldown` (unless `allow_same_slot_drop`, used ONLY by FIXED watches whose
    whole point is one exact slot); otherwise the price must undercut the cheapest recent alert by
    `min_drop_krw` -> else `insufficient_drop`. Returns None when the alert may be claimed.
    """
    if not recent_rows:
        return None
    if not allow_same_slot_drop and any(r["dep_date"] == dep_date and r["ret_date"] == ret_date for r in recent_rows):
        return "slot_cooldown"
    floor = min(int(r["price_krw"]) for r in recent_rows)
    if int(price_krw) > floor - int(min_drop_krw):
        return "insufficient_drop"
    return None


def _fp_suffix(fingerprint: str) -> str:
    fp = (fingerprint or "").strip()
    return f":fp={fp}" if fp else ""


def make_watch_delivery_key(
    watch_id: int, chat_id: str, dest_code: str, dep_date: str, ret_date: str, price_krw: int,
    fingerprint: str = "",
) -> str:
    """Ledger key always embeds `watch_id` so two watches can never collide on the same candidate.
    A time-window watch appends the itinerary fingerprint (bit-identical key when `fingerprint` is empty)."""
    return (
        f"watch:{int(watch_id)}:{str(chat_id).strip()}:{dest_code.upper()}:{dep_date}:{ret_date}:{int(price_krw)}"
        + _fp_suffix(fingerprint)
    )


def make_watch_daily_key(watch_id: int, kst_date: str) -> str:
    """One DAILY briefing per watch per KST date (no price: a price change never re-opens the day)."""
    return f"travel-watch:v2:{int(watch_id)}:DAILY:{kst_date}"


def make_watch_nudge_key(watch_id: int, kst_date: str) -> str:
    """At most one low-target nudge per watch per KST date (cooldown / cap are enforced on top)."""
    return f"travel-watch:v2:{int(watch_id)}:NUDGE:{kst_date}"


def make_watch_drop_key_v2(watch_id: int, dep_date: str, ret_date: str, price_krw: int, fingerprint: str = "") -> str:
    return f"travel-watch:v2:{int(watch_id)}:DROP:{dep_date}:{ret_date}:{int(price_krw)}" + _fp_suffix(fingerprint)


def kst_date_of(dt: Optional[datetime] = None) -> str:
    return ((dt or datetime.now(timezone.utc)).astimezone(timezone.utc) + timedelta(hours=9)).date().isoformat()


def _add_missing_columns(conn: sqlite3.Connection, table: str, columns: tuple[tuple[str, str], ...]) -> list[str]:
    """Idempotent additive migration (`PRAGMA table_info` + `ALTER TABLE ADD COLUMN`); never drops/rebuilds.
    A concurrent initialiser that added the column first is tolerated (`duplicate column name`)."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    added: list[str] = []
    for name, ddl in columns:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            added.append(name)
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    return added


class TravelBriefDatabase:
    """Thread-safe SQLite database manager supporting ACID transactions and atomic lease locks."""

    def __init__(self, db_path: str = "alerts.sqlite3", env_path: Path | None = None):
        self.db_path = str(db_path)
        self.env_path = env_path
        self._lock = threading.RLock()
        self._uri = self.db_path.startswith("file:")
        self._shared_conn: Optional[sqlite3.Connection] = None
        if self.db_path == ":memory:" or (self._uri and "mode=memory" in self.db_path):
            # One shared handle for the process lifetime: each `:memory:` connect would be a new empty DB.
            self._shared_conn = sqlite3.connect(
                self.db_path, timeout=15.0, check_same_thread=False, uri=self._uri
            )
            self._shared_conn.row_factory = sqlite3.Row
        else:
            self._enable_wal()
        self._init_schema()
        self._seed_initial_data()

    @property
    def is_memory(self) -> bool:
        return self._shared_conn is not None

    def _open_file_conn(self, autocommit: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, uri=self._uri)
        if autocommit:
            conn.isolation_level = None
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _enable_wal(self) -> None:
        try:
            conn = self._open_file_conn(autocommit=True)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("WAL journal mode could not be enabled for %s: %s", self.db_path, exc)

    def journal_mode(self) -> str:
        with self._connect() as db:
            return str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()

    @contextmanager
    def _connect(self):
        if self._shared_conn is not None:
            with self._lock:
                with self._shared_conn:
                    yield self._shared_conn
            return
        conn = self._open_file_conn()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _immediate_tx(self):
        """`BEGIN IMMEDIATE` write transaction (cross-process safe for file DBs, RLock for `:memory:`)."""
        if self._shared_conn is not None:
            with self._lock:
                conn = self._shared_conn
                if conn.in_transaction:
                    conn.commit()
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.rollback()
                    raise
                else:
                    conn.commit()
            return
        conn = self._open_file_conn(autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def close(self) -> None:
        if self._shared_conn is not None:
            with self._lock:
                self._shared_conn.close()
                self._shared_conn = None

    def _init_schema(self) -> None:
        with self._connect() as db:
            # 1. Backward-compatible legacy tables
            db.execute(
                """CREATE TABLE IF NOT EXISTS alert_reservations (
                    key TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    change_pct REAL,
                    symbol TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS delivery_audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    status TEXT NOT NULL,
                    provider_msg_id TEXT,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    error_detail TEXT,
                    logged_at TEXT NOT NULL
                )"""
            )

            # 2. Modern Recipients Master
            db.execute(
                """CREATE TABLE IF NOT EXISTS recipients (
                    chat_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'TELEGRAM',
                    group_tag TEXT DEFAULT 'GENERAL',
                    subscribed_topics TEXT DEFAULT 'TRAVEL',
                    is_active INTEGER NOT NULL DEFAULT 1,
                    inactivation_reason TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )

            # 3. Logical Batch Master (Hardware-level Unique batch_key & Atomic Lease)
            db.execute(
                """CREATE TABLE IF NOT EXISTS delivery_batches (
                    batch_key TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    scheduled_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    lease_owner TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT
                )"""
            )

            # 4. Physical Execution Jobs
            db.execute(
                """CREATE TABLE IF NOT EXISTS delivery_jobs (
                    job_id TEXT PRIMARY KEY,
                    batch_key TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL DEFAULT 1,
                    is_forced INTEGER DEFAULT 0,
                    force_reason TEXT,
                    status TEXT NOT NULL,
                    total_targets INTEGER DEFAULT 0,
                    success_count INTEGER DEFAULT 0,
                    fail_count INTEGER DEFAULT 0,
                    unknown_count INTEGER DEFAULT 0,
                    report_path TEXT,
                    started_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT,
                    FOREIGN KEY(batch_key) REFERENCES delivery_batches(batch_key)
                )"""
            )

            # 5. Immutable Target Recipient Snapshot per Job
            db.execute(
                """CREATE TABLE IF NOT EXISTS delivery_job_recipients (
                    job_id TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    error_detail TEXT,
                    provider_msg_id TEXT,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(job_id, chat_id),
                    FOREIGN KEY(job_id) REFERENCES delivery_jobs(job_id)
                )"""
            )

            # 6. Dynamic System Settings & Versioning History
            db.execute(
                """CREATE TABLE IF NOT EXISTS system_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL,
                    description TEXT,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS system_config_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    config_version INTEGER NOT NULL,
                    setting_key TEXT NOT NULL,
                    setting_value TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )

            # 7. Telegram Update Sync Offset
            db.execute(
                """CREATE TABLE IF NOT EXISTS telegram_sync_state (
                    id INTEGER PRIMARY KEY CHECK(id = 1),
                    last_update_id INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            db.execute("INSERT OR IGNORE INTO telegram_sync_state (id, last_update_id) VALUES (1, 0)")

            # 8. Travel price watches (settings only; delivery state lives in the ledger below)
            db.execute(
                """CREATE TABLE IF NOT EXISTS travel_price_watches (
                    watch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    dest_code TEXT NOT NULL,
                    target_price_krw INTEGER NOT NULL,
                    preset_kind TEXT NOT NULL DEFAULT 'DEAL',
                    day_pattern TEXT NOT NULL DEFAULT 'ANY',
                    include_peak INTEGER NOT NULL DEFAULT 1,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    last_seen_price_krw INTEGER,
                    last_seen_slot TEXT,
                    last_seen_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(chat_id, dest_code)
                )"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_travel_watches_active ON travel_price_watches (is_active, dest_code)"
            )

            # 9. Watch alert delivery ledger (SSOT for SENT/UNKNOWN, keyed by watch_id)
            db.execute(
                """CREATE TABLE IF NOT EXISTS travel_watch_deliveries (
                    delivery_key TEXT PRIMARY KEY,
                    watch_id INTEGER NOT NULL,
                    chat_id TEXT NOT NULL,
                    dest_code TEXT NOT NULL,
                    dep_date TEXT NOT NULL,
                    ret_date TEXT NOT NULL,
                    price_krw INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    lease_token TEXT,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    attempt_no INTEGER NOT NULL DEFAULT 1,
                    provider_msg_id INTEGER,
                    error_detail TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_travel_watch_deliveries_watch ON travel_watch_deliveries (watch_id, created_at)"
            )
            self._migrate_travel_watch_schema(db)

            # 10. Singleton tick lease (manager vs cron cross-process guard)
            db.execute(
                """CREATE TABLE IF NOT EXISTS travel_watch_tick_leases (
                    lease_name TEXT PRIMARY KEY,
                    lease_token TEXT NOT NULL,
                    lease_owner TEXT NOT NULL,
                    acquired_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                )"""
            )

            # 11. Per-chat travel delivery preferences (Track A weekly opt-out / Track B pause).
            #     No row == defaults (weekly ON, watches NOT paused) so legacy users keep both tracks.
            db.execute(
                """CREATE TABLE IF NOT EXISTS travel_user_prefs (
                    chat_id TEXT PRIMARY KEY,
                    weekly_brief_enabled INTEGER NOT NULL DEFAULT 1,
                    watches_paused INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS travel_advisory_snapshots (
                    source TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    etag TEXT,
                    payload_hash TEXT,
                    payload_json TEXT,
                    normalized_level INTEGER,
                    error_detail TEXT,
                    PRIMARY KEY (source, scope_key)
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_travel_info_snapshots_expiry ON travel_advisory_snapshots (expires_at)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS travel_info_deliveries (
                    delivery_key TEXT PRIMARY KEY,
                    watch_id INTEGER NOT NULL,
                    chat_id TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    trip_date TEXT NOT NULL,
                    status TEXT NOT NULL,
                    lease_token TEXT,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    attempt_no INTEGER NOT NULL DEFAULT 1,
                    provider_msg_id INTEGER,
                    error_detail TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_travel_info_deliveries_watch ON travel_info_deliveries (watch_id, created_at)")
        # Prefs V2 migration runs in its own BEGIN IMMEDIATE so the ALTERs and the freq backfill are atomic.
        with self._immediate_tx() as tx:
            self._migrate_travel_prefs_schema(tx)

    # =========================================================================
    # Travel public-information snapshots and idempotent delivery ledger
    # =========================================================================

    @staticmethod
    def _parse_info_time(value: Any) -> Optional[datetime]:
        if value is None:
            return None
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            try:
                dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)

    def upsert_info_snapshot(
        self, source: str, scope_key: str, status: str, observed_at: str, payload_json: Any = "{}",
        *, fetched_at: Optional[str] = None, expires_at: Optional[str] = None, etag: Optional[str] = None,
        payload_hash: Optional[str] = None, normalized_level: Optional[int] = None, error_detail: str = "",
        ttl_seconds: int = 1800,
    ) -> dict[str, Any]:
        now = fetched_at or _utc_str()
        exp = expires_at or datetime.fromtimestamp(
            (self._parse_info_time(now) or datetime.now(timezone.utc)).timestamp() + int(ttl_seconds), timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S")
        if not isinstance(payload_json, str):
            payload_json = json.dumps(payload_json or {}, ensure_ascii=False, sort_keys=True)
        if payload_hash is None:
            import hashlib
            payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        with self._immediate_tx() as db:
            db.execute(
                """INSERT INTO travel_advisory_snapshots
                   (source, scope_key, status, observed_at, fetched_at, expires_at, etag, payload_hash, payload_json, normalized_level, error_detail)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(source, scope_key) DO UPDATE SET
                     status=excluded.status, observed_at=excluded.observed_at, fetched_at=excluded.fetched_at,
                     expires_at=excluded.expires_at, etag=excluded.etag, payload_hash=excluded.payload_hash,
                     payload_json=excluded.payload_json, normalized_level=excluded.normalized_level, error_detail=excluded.error_detail""",
                (str(source), str(scope_key), str(status), str(observed_at), now, exp, etag, payload_hash, payload_json, normalized_level, error_detail or None),
            )
            row = db.execute("SELECT * FROM travel_advisory_snapshots WHERE source=? AND scope_key=?", (source, scope_key)).fetchone()
        return dict(row)

    def touch_info_snapshot_ttl(
        self, source: str, scope_key: str, *, fetched_at: Optional[str] = None,
        expires_at: Optional[str] = None, ttl_seconds: int = 1800, now: Optional[Any] = None,
    ) -> Optional[dict[str, Any]]:
        now_s = fetched_at or (now.strftime("%Y-%m-%d %H:%M:%S") if isinstance(now, datetime) else str(now or _utc_str()))
        exp = expires_at or datetime.fromtimestamp(
            (self._parse_info_time(now_s) or datetime.now(timezone.utc)).timestamp() + int(ttl_seconds), timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S")
        with self._immediate_tx() as db:
            db.execute("UPDATE travel_advisory_snapshots SET fetched_at=?, expires_at=? WHERE source=? AND scope_key=?", (now_s, exp, source, scope_key))
            row = db.execute("SELECT * FROM travel_advisory_snapshots WHERE source=? AND scope_key=?", (source, scope_key)).fetchone()
        return dict(row) if row else None

    def get_info_snapshot(self, source: str, scope_key: str, now: Optional[Any] = None) -> Optional[dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT * FROM travel_advisory_snapshots WHERE source=? AND scope_key=?", (source, scope_key)).fetchone()
        if not row:
            return None
        current = now if isinstance(now, datetime) else self._parse_info_time(now) or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        expiry = self._parse_info_time(row["expires_at"])
        return dict(row) if expiry is None or expiry > current.astimezone(timezone.utc) else None

    def list_info_snapshots(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM travel_advisory_snapshots ORDER BY fetched_at DESC LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()]

    def prune_expired_info_snapshots(self, now: Optional[Any] = None) -> int:
        current = now if isinstance(now, datetime) else self._parse_info_time(now) or datetime.now(timezone.utc)
        stamp = current.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self._immediate_tx() as db:
            return db.execute("DELETE FROM travel_advisory_snapshots WHERE expires_at <= ?", (stamp,)).rowcount

    def claim_info_delivery(
        self, delivery_key: str, watch_id: int, chat_id: str, scope_key: str, kind: str, trip_date: str,
        lease_owner: str = "travel-info", lease_ttl_seconds: int = 120, now: Optional[Any] = None,
    ) -> InfoDeliveryClaim:
        current = now if isinstance(now, datetime) else datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        now_s = current.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        expires = (current.astimezone(timezone.utc) + timedelta(seconds=lease_ttl_seconds)).strftime("%Y-%m-%d %H:%M:%S")
        token = uuid.uuid4().hex
        with self._immediate_tx() as db:
            row = db.execute("SELECT * FROM travel_info_deliveries WHERE delivery_key=?", (delivery_key,)).fetchone()
            if row is not None:
                if row["status"] in ("SENT", "UNKNOWN"):
                    return InfoDeliveryClaim(False, f"blocked_{row['status'].lower()}", delivery_key, attempt_no=int(row["attempt_no"] or 1))
                if row["status"] == "IN_FLIGHT" and row["lease_expires_at"] and str(row["lease_expires_at"]) > now_s:
                    return InfoDeliveryClaim(False, "lease_active", delivery_key, attempt_no=int(row["attempt_no"] or 1))
                attempt = int(row["attempt_no"] or 1) + 1
                db.execute("""UPDATE travel_info_deliveries SET status='IN_FLIGHT', lease_token=?, lease_owner=?, lease_expires_at=?, attempt_no=?, updated_at=?, error_detail=NULL WHERE delivery_key=?""", (token, lease_owner, expires, attempt, now_s, delivery_key))
            else:
                attempt = 1
                db.execute("""INSERT INTO travel_info_deliveries (delivery_key, watch_id, chat_id, scope_key, kind, trip_date, status, lease_token, lease_owner, lease_expires_at, attempt_no, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'IN_FLIGHT', ?, ?, ?, 1, ?, ?)""", (delivery_key, int(watch_id), str(chat_id), str(scope_key), str(kind), str(trip_date), token, lease_owner, expires, now_s, now_s))
        return InfoDeliveryClaim(True, "claimed", delivery_key, token, attempt)

    def _mark_info_delivery(self, delivery_key: str, lease_token: Optional[str], status: str, provider_msg_id: Optional[int] = None, error_detail: Optional[str] = None) -> bool:
        with self._immediate_tx() as db:
            cur = db.execute("UPDATE travel_info_deliveries SET status=?, provider_msg_id=?, error_detail=?, lease_token=NULL, lease_expires_at=NULL, updated_at=? WHERE delivery_key=? AND status='IN_FLIGHT' AND (? IS NULL OR lease_token=?)", (status, provider_msg_id, error_detail, _utc_str(), delivery_key, lease_token, lease_token))
            return cur.rowcount > 0

    def mark_info_delivery_sent(self, delivery_key: str, lease_token: Optional[str], provider_msg_id: Optional[int] = None) -> bool:
        return self._mark_info_delivery(delivery_key, lease_token, "SENT", provider_msg_id)

    def mark_info_delivery_failed(self, delivery_key: str, lease_token: Optional[str], error_detail: str = "") -> bool:
        return self._mark_info_delivery(delivery_key, lease_token, "FAILED", error_detail=error_detail)

    def mark_info_delivery_unknown(self, delivery_key: str, lease_token: Optional[str], error_detail: str = "") -> bool:
        return self._mark_info_delivery(delivery_key, lease_token, "UNKNOWN", error_detail=error_detail)

    @staticmethod
    def _migrate_travel_prefs_schema(conn: sqlite3.Connection) -> list[str]:
        """Idempotent `PRAGMA table_info` migration adding region/theme/freq to `travel_user_prefs`.
        Existing rows are backfilled `weekly_brief_enabled = 1 -> 'THU_1X'`, `0 -> 'OFF'`; afterwards any row
        whose freq disagrees with `weekly_brief_enabled` (e.g. a legacy writer's raw INSERT that picked up the
        column default) is repaired with `weekly_brief_enabled` as the on/off authority."""
        added = _add_missing_columns(conn, "travel_user_prefs", _PREFS_V2_COLUMNS)
        if "weekly_brief_freq" in added:
            conn.execute(
                "UPDATE travel_user_prefs SET weekly_brief_freq = "
                "CASE WHEN weekly_brief_enabled = 1 THEN 'THU_1X' ELSE 'OFF' END"
            )
        conn.execute(
            "UPDATE travel_user_prefs SET weekly_brief_freq = 'OFF' "
            "WHERE weekly_brief_enabled = 0 AND weekly_brief_freq != 'OFF'"
        )
        conn.execute(
            "UPDATE travel_user_prefs SET weekly_brief_freq = 'THU_1X' "
            "WHERE weekly_brief_enabled != 0 AND weekly_brief_freq NOT IN ('THU_1X', 'TUE_THU_2X')"
        )
        conn.execute(
            "UPDATE travel_user_prefs SET weekly_brief_region = 'ALL' WHERE weekly_brief_region NOT IN ("
            + ",".join(f"'{r}'" for r in WEEKLY_BRIEF_REGIONS) + ")"
        )
        conn.execute(
            "UPDATE travel_user_prefs SET weekly_brief_theme = 'ALL' WHERE weekly_brief_theme NOT IN ("
            + ",".join(f"'{t}'" for t in WEEKLY_BRIEF_THEMES) + ")"
        )
        return added

    @staticmethod
    def _migrate_travel_watch_schema(conn: sqlite3.Connection) -> dict[str, list[str]]:
        """V2 watch columns + delivery cadence columns (additive, idempotent). Rows that existed before the
        upgrade were 6-month weekend-only watches; they are backfilled once (in the same transaction as the
        ALTER) so the upgrade never silently widens or narrows a live user's alert scope."""
        added_watch = _add_missing_columns(conn, "travel_price_watches", _WATCH_V2_COLUMNS)
        if "horizon_months" in added_watch and "weekday_option" in added_watch:
            conn.execute(
                "UPDATE travel_price_watches SET horizon_months = ?, weekday_option = ?",
                (LEGACY_WATCH_BACKFILL["horizon_months"], LEGACY_WATCH_BACKFILL["weekday_option"]),
            )
        # Time-window columns: nullable, no backfill (NULL == no filter keeps every existing scope).
        added_watch += _add_missing_columns(conn, "travel_price_watches", _WATCH_TIME_COLUMNS)
        # Nudge opt-out: default 0 (not muted) for every existing row.
        added_watch += _add_missing_columns(conn, "travel_price_watches", _WATCH_NUDGE_COLUMNS)
        # Per-watch pause: default 0 (not paused) for every existing row.
        added_watch += _add_missing_columns(conn, "travel_price_watches", _WATCH_PAUSE_COLUMNS)
        # Direct-flight preference: default 0 (무관) for every existing row (scope never narrows on upgrade).
        added_watch += _add_missing_columns(conn, "travel_price_watches", _WATCH_DIRECT_COLUMNS)
        added_delivery = _add_missing_columns(conn, "travel_watch_deliveries", _DELIVERY_V2_COLUMNS)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_travel_watch_deliveries_kind "
            "ON travel_watch_deliveries (watch_id, delivery_kind, kst_date)"
        )
        return {"travel_price_watches": added_watch, "travel_watch_deliveries": added_delivery}

    def _seed_initial_data(self) -> None:
        with self._connect() as db:
            # Seed system settings
            db.execute(
                """INSERT OR IGNORE INTO system_settings (setting_key, setting_value, description)
                   VALUES ('thresholds', ?, '자산군별 긴급 알림 변동률 및 쿨다운 설정')""",
                (json.dumps(DEFAULT_THRESHOLDS, ensure_ascii=False),),
            )
            db.execute(
                """INSERT OR IGNORE INTO system_settings (setting_key, setting_value, description)
                   VALUES ('schedules', ?, '정기 브리핑 기준 발송 시각')""",
                (json.dumps({"morning": "06:30", "closing": "15:40"}),),
            )

            # Seed recipients from .env if table is empty
            row_count = db.execute("SELECT COUNT(*) FROM recipients").fetchone()[0]
            if row_count == 0 and self.env_path and self.env_path.exists():
                try:
                    for line in self.env_path.read_text(encoding="utf-8-sig").splitlines():
                        line = line.strip()
                        if line.startswith("TELEGRAM_CHAT_ID="):
                            raw = line.split("=", 1)[1].strip().strip('"').strip("'")
                            for cid in raw.split(","):
                                cid = cid.strip()
                                if cid:
                                    db.execute(
                                        """INSERT OR IGNORE INTO recipients
                                           (chat_id, name, channel, group_tag, subscribed_topics, is_active)
                                           VALUES (?, ?, 'TELEGRAM', 'DEFAULT', 'TRAVEL', 1)""",
                                        (cid, f"수신자_{cid[-4:]}"),
                                    )
                except Exception:
                    pass

    # =========================================================================
    # Atomic Idempotency & Lease Locking
    # =========================================================================

    def acquire_batch_lease(
        self,
        batch_key: str,
        topic: str,
        kind: str,
        scheduled_date: str,
        runner_id: str,
        lease_minutes: int = 15,
        is_forced: bool = False,
        force_reason: str | None = None,
    ) -> tuple[bool, str, DeliveryJob | None]:
        """Atomically acquires execution lock for the logical batch key.
        Returns: (acquired, reason, job)
        """
        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=lease_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        token = uuid.uuid4().hex
        job_id = f"job_{uuid.uuid4().hex[:12]}"

        with self._connect() as db:
            row = db.execute("SELECT * FROM delivery_batches WHERE batch_key = ?", (batch_key,)).fetchone()

            if row:
                current_status = row["status"]
                lease_exp = row["lease_expires_at"]
                is_expired = lease_exp and lease_exp < now.strftime("%Y-%m-%d %H:%M:%S")

                if current_status == BatchStatus.COMPLETED and not is_forced:
                    return False, "ALREADY_COMPLETED", None

                if current_status == BatchStatus.LOCKED and not is_expired and not is_forced:
                    return False, f"ACTIVE_LEASE_HELD_BY_{row['lease_owner']}", None

                # Safe takeover / Force rerun
                cursor = db.execute(
                    """UPDATE delivery_batches
                       SET status = 'LOCKED', lease_owner = ?, lease_token = ?, lease_expires_at = ?
                       WHERE batch_key = ? AND (status != 'COMPLETED' OR ? = 1)""",
                    (runner_id, token, expires_at, batch_key, 1 if is_forced else 0),
                )
                if cursor.rowcount == 0:
                    return False, "CONCURRENT_LOCK_CONFLICT", None

                attempt_no = db.execute(
                    "SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM delivery_jobs WHERE batch_key = ?",
                    (batch_key,),
                ).fetchone()[0]
            else:
                # Fresh insert
                try:
                    db.execute(
                        """INSERT INTO delivery_batches
                           (batch_key, topic, kind, scheduled_date, status, lease_owner, lease_token, lease_expires_at)
                           VALUES (?, ?, ?, ?, 'LOCKED', ?, ?, ?)""",
                        (batch_key, topic, kind, scheduled_date, runner_id, token, expires_at),
                    )
                    attempt_no = 1
                except sqlite3.IntegrityError:
                    return False, "CONCURRENT_INSERT_CONFLICT", None

            # Create physical job record
            db.execute(
                """INSERT INTO delivery_jobs
                   (job_id, batch_key, attempt_no, is_forced, force_reason, status)
                   VALUES (?, ?, ?, ?, ?, 'PENDING')""",
                (job_id, batch_key, attempt_no, 1 if is_forced else 0, force_reason),
            )

            job = DeliveryJob(
                job_id=job_id,
                batch_key=batch_key,
                attempt_no=attempt_no,
                is_forced=is_forced,
                force_reason=force_reason,
                status=JobFinalStatus.PENDING,
            )
            return True, "LEASE_ACQUIRED", job

    def snapshot_job_recipients(self, job_id: str, recipients: list[Recipient]) -> None:
        """Fixes the target recipient list for this job execution (immutable snapshot)."""
        with self._connect() as db:
            for r in recipients:
                db.execute(
                    """INSERT OR IGNORE INTO delivery_job_recipients (job_id, chat_id, status)
                       VALUES (?, ?, 'PENDING')""",
                    (job_id, r.chat_id),
                )

    def record_recipient_result(
        self,
        job_id: str,
        chat_id: str,
        status: str,
        provider_msg_id: str | None = None,
        error_detail: str | None = None,
    ) -> None:
        """Records granular recipient delivery result."""
        with self._connect() as db:
            db.execute(
                """UPDATE delivery_job_recipients
                   SET status = ?, provider_msg_id = ?, error_detail = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE job_id = ? AND chat_id = ?""",
                (status, provider_msg_id, error_detail, job_id, chat_id),
            )

    def complete_job(
        self,
        job_id: str,
        status: JobFinalStatus,
        total: int,
        success: int,
        fail: int,
        unknown: int,
        report_path: str | None = None,
    ) -> None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as db:
            row = db.execute("SELECT batch_key FROM delivery_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return
            batch_key = row["batch_key"]

            db.execute(
                """UPDATE delivery_jobs
                   SET status = ?, total_targets = ?, success_count = ?, fail_count = ?,
                       unknown_count = ?, report_path = ?, finished_at = ?
                   WHERE job_id = ?""",
                (status.value, total, success, fail, unknown, report_path, now_str, job_id),
            )

            # Mark batch completed if at least partial or success
            batch_status = BatchStatus.COMPLETED if status in {JobFinalStatus.SENT, JobFinalStatus.PARTIAL} else BatchStatus.FAILED
            db.execute(
                """UPDATE delivery_batches
                   SET status = ?, finished_at = ?
                   WHERE batch_key = ?""",
                (batch_status.value, now_str, batch_key),
            )

            # Legacy compatibility mirror
            db.execute(
                """INSERT OR REPLACE INTO alert_reservations (key, status, change_pct, symbol, updated_at)
                   VALUES (?, 'sent', 0.0, 'regular', CURRENT_TIMESTAMP)""",
                (batch_key,),
            )

    def fail_job(self, job_id: str, error_message: str) -> None:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as db:
            row = db.execute("SELECT batch_key FROM delivery_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row:
                batch_key = row["batch_key"]
                db.execute(
                    "UPDATE delivery_batches SET status = 'FAILED', finished_at = ? WHERE batch_key = ?",
                    (now_str, batch_key),
                )
            db.execute(
                "UPDATE delivery_jobs SET status = 'FAILED', finished_at = ? WHERE job_id = ?",
                (now_str, job_id),
            )

    # =========================================================================
    # Recipient Management (CRUD)
    # =========================================================================

    def get_active_recipients(self, topic: str = "FINANCE") -> list[Recipient]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM recipients WHERE is_active = 1 ORDER BY created_at ASC"
            ).fetchall()
            # Platform SSOT for TRAVEL broadcasts: ACTIVE user + ACTIVE travel_bot subscription
            # (no-op when no platform `subscriptions` table is reachable, e.g. standalone / `:memory:`).
            platform_ids = (
                _platform_active_subscriber_ids(self.db_path, (TRAVEL_BOT_ID,), conn=db)
                if topic.strip().upper() == "TRAVEL"
                else None
            )
            results = []
            for r in rows:
                if platform_ids is not None and str(r["chat_id"]).strip() not in platform_ids:
                    continue
                topics = [t.strip().upper() for t in (r["subscribed_topics"] or "").split(",") if t.strip()]
                if topic.upper() in topics or "ALL" in topics:
                    results.append(
                        Recipient(
                            chat_id=r["chat_id"],
                            name=r["name"],
                            channel=r["channel"],
                            group_tag=r["group_tag"],
                            subscribed_topics=r["subscribed_topics"],
                            is_active=bool(r["is_active"]),
                            inactivation_reason=r["inactivation_reason"],
                            created_at=r["created_at"],
                        )
                    )
            return results

    def get_all_recipients(self, topic: str | None = None) -> list[Recipient]:
        with self._connect() as db:
            if topic:
                rows = db.execute("SELECT * FROM recipients WHERE subscribed_topics LIKE ? ORDER BY created_at DESC", (f"%{topic}%",)).fetchall()
            else:
                rows = db.execute("SELECT * FROM recipients ORDER BY created_at DESC").fetchall()
            return [
                Recipient(
                    chat_id=r["chat_id"],
                    name=r["name"],
                    channel=r["channel"],
                    group_tag=r["group_tag"],
                    subscribed_topics=r["subscribed_topics"],
                    is_active=bool(r["is_active"]),
                    inactivation_reason=r["inactivation_reason"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def add_recipient(
        self,
        chat_id: str,
        name: str,
        channel: str = "TELEGRAM",
        group_tag: str = "GENERAL",
        subscribed_topics: str = "TRAVEL",
        topic: str | None = None,
    ) -> bool:
        effective_topic = (topic or subscribed_topics).strip().upper()
        cid = str(chat_id).strip()
        clean_name = name.strip()
        with self._connect() as db:
            row = db.execute("SELECT subscribed_topics FROM recipients WHERE chat_id = ?", (cid,)).fetchone()
            if row:
                existing_topics = set(t.strip() for t in (row["subscribed_topics"] or "").split(",") if t.strip())
                for t in effective_topic.split(","):
                    if t.strip():
                        existing_topics.add(t.strip().upper())
                merged_topics = ",".join(sorted(existing_topics))
                cursor = db.execute(
                    "UPDATE recipients SET is_active = 1, subscribed_topics = ?, inactivation_reason = NULL WHERE chat_id = ?",
                    (merged_topics, cid),
                )
            else:
                cursor = db.execute(
                    """INSERT INTO recipients
                       (chat_id, name, channel, group_tag, subscribed_topics, is_active, inactivation_reason)
                       VALUES (?, ?, ?, ?, ?, 1, NULL)""",
                    (cid, clean_name, channel, group_tag, effective_topic),
                )
            return cursor.rowcount > 0

    def update_recipient_name(self, chat_id: str, new_name: str) -> bool:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE recipients SET name = ? WHERE chat_id = ?",
                (new_name.strip(), str(chat_id).strip()),
            )
            return cursor.rowcount > 0

    def deactivate_recipient(self, chat_id: str, reason: str = "MANUAL_STOP") -> bool:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE recipients SET is_active = 0, inactivation_reason = ? WHERE chat_id = ?",
                (reason, str(chat_id).strip()),
            )
            return cursor.rowcount > 0

    def delete_recipient(self, chat_id: str) -> bool:
        with self._connect() as db:
            cursor = db.execute("DELETE FROM recipients WHERE chat_id = ?", (str(chat_id).strip(),))
            return cursor.rowcount > 0

    # =========================================================================
    # Telegram Offset Sync
    # =========================================================================

    def get_telegram_offset(self) -> int:
        with self._connect() as db:
            row = db.execute("SELECT last_update_id FROM telegram_sync_state WHERE id = 1").fetchone()
            return row["last_update_id"] if row else 0

    def update_telegram_offset(self, offset: int) -> None:
        with self._connect() as db:
            db.execute(
                "UPDATE telegram_sync_state SET last_update_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
                (offset,),
            )

    # =========================================================================
    # Settings & Audit History
    # =========================================================================

    def get_setting(self, key: str) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT setting_value FROM system_settings WHERE setting_key = ?", (key,)).fetchone()
            return row["setting_value"] if row else None

    def set_setting(self, key: str, value: str, updated_by: str = "ADMIN", reason: str | None = None) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT OR REPLACE INTO system_settings (setting_key, setting_value, updated_at)
                   VALUES (?, ?, CURRENT_TIMESTAMP)""",
                (key, value),
            )
            # Log version history
            v = db.execute(
                "SELECT COALESCE(MAX(config_version), 0) + 1 FROM system_config_history WHERE setting_key = ?",
                (key,),
            ).fetchone()[0]
            db.execute(
                """INSERT INTO system_config_history (config_version, setting_key, setting_value, updated_by, reason)
                   VALUES (?, ?, ?, ?, ?)""",
                (v, key, value, updated_by, reason),
            )

    def get_recent_jobs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT j.*, b.topic, b.kind, b.scheduled_date
                   FROM delivery_jobs j
                   JOIN delivery_batches b ON j.batch_key = b.batch_key
                   ORDER BY j.started_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_job_recipients(self, job_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT jr.*, r.name, r.channel
                   FROM delivery_job_recipients jr
                   LEFT JOIN recipients r ON jr.chat_id = r.chat_id
                   WHERE jr.job_id = ?
                   ORDER BY jr.updated_at ASC""",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    # =========================================================================
    # Travel Price Watches
    # =========================================================================

    def upsert_travel_watch(
        self,
        chat_id: str,
        dest_code: str,
        target_price_krw: int,
        preset_kind: str = "DEAL",
        day_pattern: Optional[str] = None,
        include_peak: Optional[int] = None,
        max_active: int = WATCH_MAX_ACTIVE_PER_CHAT,
        *,
        watch_mode: Optional[str] = None,
        horizon_months: Optional[int] = None,
        weekday_option: Optional[str] = None,
        fixed_dep_date: Optional[str] = None,
        fixed_ret_date: Optional[str] = None,
        notify_mode: Optional[str] = None,
        initial_price_krw: Optional[int] = None,
        dep_time_from_min: Any = UNSET,
        dep_time_to_min: Any = UNSET,
        ret_arr_from_min: Any = UNSET,
        ret_arr_to_min: Any = UNSET,
        direct_only: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Creates/updates/re-activates the `(chat_id, dest_code)` watch atomically.
        `direct_only` (직항만) follows the V2 rule: `None` keeps the stored flag (0 == 무관 for new rows).
        Time windows (`dep_time_*` / `ret_arr_*`, minutes 0..1439) are set per pair: `UNSET` (omitted) keeps the
        stored pair, `None` clears it to NULL (no filter). A pair must be both-None or both-int with from != to.
        `day_pattern` / `include_peak` default to ANY / 1 for new watches and keep existing toggles otherwise.
        V2 options (`watch_mode` .. `notify_mode`) follow the same rule: `None` keeps the stored value (column
        defaults for new rows). `dest_code` may be a city code or an `@`-country scope (e.g. `@JP`).
        FIXED requires both fixed dates (passed or stored); switching to FLEX clears them. A re-activation or a
        mode/date change resets the `initial_price_krw` anchor unless a new anchor is passed.
        Raises `WatchLimitError` when a new or re-activated watch would exceed `max_active`.
        """
        cid = str(chat_id).strip()
        code = (dest_code or "").strip().upper()
        target = int(target_price_krw)
        kind = (preset_kind or "DEAL").upper()
        if not cid or not code or code == "ALL":
            raise ValueError("watch requires a chat_id and a concrete destination code")
        if target <= 0:
            raise ValueError("target_price_krw must be positive")
        if kind not in WATCH_PRESET_KINDS:
            raise ValueError(f"invalid preset_kind: {preset_kind}")
        if day_pattern is not None and day_pattern not in WATCH_DAY_PATTERNS:
            raise ValueError(f"invalid day_pattern: {day_pattern}")
        mode = watch_mode.upper() if watch_mode else None
        if mode is not None and mode not in WATCH_MODES:
            raise ValueError(f"invalid watch_mode: {watch_mode}")
        if horizon_months is not None and int(horizon_months) not in WATCH_HORIZONS:
            raise ValueError(f"invalid horizon_months: {horizon_months}")
        wopt = weekday_option.upper() if weekday_option else None
        if wopt is not None and wopt not in WATCH_WEEKDAY_OPTIONS:
            raise ValueError(f"invalid weekday_option: {weekday_option}")
        notify = notify_mode.upper() if notify_mode else None
        if notify is not None and notify not in WATCH_NOTIFY_MODES:
            raise ValueError(f"invalid notify_mode: {notify_mode}")
        for raw in (fixed_dep_date, fixed_ret_date):
            if raw is not None:
                date.fromisoformat(raw)  # ValueError on malformed dates
        if initial_price_krw is not None and int(initial_price_krw) <= 0:
            raise ValueError("initial_price_krw must be positive")
        time_sets: dict[str, Optional[int]] = {}
        for f_name, t_name, f_val, t_val in (
            ("dep_time_from_min", "dep_time_to_min", dep_time_from_min, dep_time_to_min),
            ("ret_arr_from_min", "ret_arr_to_min", ret_arr_from_min, ret_arr_to_min),
        ):
            f_unset, t_unset = f_val is UNSET, t_val is UNSET
            if f_unset and t_unset:
                continue
            if f_unset or t_unset:
                raise ValueError(f"{f_name}/{t_name} must be passed together")
            f_ok, t_ok = validate_time_pair(f_val, t_val)
            time_sets[f_name], time_sets[t_name] = f_ok, t_ok
        now = _utc_str()

        with self._immediate_tx() as db:
            row = db.execute(
                "SELECT * FROM travel_price_watches WHERE chat_id = ? AND dest_code = ?", (cid, code)
            ).fetchone()
            reactivating = row is None or not row["is_active"]
            if reactivating:
                active = db.execute(
                    "SELECT COUNT(*) FROM travel_price_watches WHERE chat_id = ? AND is_active = 1", (cid,)
                ).fetchone()[0]
                if active >= max_active:
                    raise WatchLimitError(max_active, active)

            cur_mode = mode or (row["watch_mode"] if row is not None else "FLEX")
            if cur_mode == "FIXED":
                dep = fixed_dep_date or (row["fixed_dep_date"] if row is not None else None)
                ret = fixed_ret_date or (row["fixed_ret_date"] if row is not None else None)
                if not dep or not ret:
                    raise ValueError("FIXED watch requires fixed_dep_date and fixed_ret_date")
                if date.fromisoformat(ret) <= date.fromisoformat(dep):
                    raise ValueError("fixed_ret_date must be after fixed_dep_date")
            else:
                dep = ret = None

            if row is None:
                db.execute(
                    """INSERT INTO travel_price_watches
                       (chat_id, dest_code, target_price_krw, preset_kind, day_pattern, include_peak,
                        is_active, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                    (cid, code, target, kind, day_pattern or "ANY",
                     1 if include_peak is None else (1 if include_peak else 0), now, now),
                )
            else:
                db.execute(
                    """UPDATE travel_price_watches
                       SET target_price_krw = ?, preset_kind = ?, day_pattern = ?, include_peak = ?,
                           is_active = 1, updated_at = ?
                       WHERE watch_id = ?""",
                    (target, kind, day_pattern or row["day_pattern"],
                     row["include_peak"] if include_peak is None else (1 if include_peak else 0),
                     now, row["watch_id"]),
                )
            # V2 columns: only touched when a V2 option was passed (legacy callers keep legacy rows intact).
            v2_sets: dict[str, Any] = {}
            if mode is not None:
                v2_sets["watch_mode"] = mode
            if mode is not None or fixed_dep_date is not None or fixed_ret_date is not None:
                v2_sets["fixed_dep_date"] = dep
                v2_sets["fixed_ret_date"] = ret
            if horizon_months is not None:
                v2_sets["horizon_months"] = int(horizon_months)
            if wopt is not None:
                v2_sets["weekday_option"] = wopt
            if notify is not None:
                v2_sets["notify_mode"] = notify
            if direct_only is not None:
                v2_sets["direct_only"] = 1 if direct_only else 0
            schedule_changed = row is not None and "fixed_dep_date" in v2_sets and (
                cur_mode != row["watch_mode"] or dep != row["fixed_dep_date"] or ret != row["fixed_ret_date"]
            )
            if time_sets:
                v2_sets.update(time_sets)
                # A different time window changes what "the price" means -> re-anchor like a schedule change.
                if row is not None and any(row[k] != v for k, v in time_sets.items()):
                    schedule_changed = True
            if initial_price_krw is not None:
                v2_sets["initial_price_krw"] = int(initial_price_krw)
            elif row is not None and (reactivating or schedule_changed):
                v2_sets["initial_price_krw"] = None
            if row is not None and reactivating and "is_paused" in row.keys():
                # A re-registered (previously deleted) watch starts un-paused; a live watch keeps its pause.
                v2_sets["is_paused"] = 0
            if v2_sets:
                assignments = ", ".join(f"{k} = ?" for k in v2_sets)
                db.execute(
                    f"UPDATE travel_price_watches SET {assignments} WHERE chat_id = ? AND dest_code = ?",
                    (*v2_sets.values(), cid, code),
                )
            out = db.execute(
                "SELECT * FROM travel_price_watches WHERE chat_id = ? AND dest_code = ?", (cid, code)
            ).fetchone()
            return dict(out)

    def expire_fixed_watches(self, today_kst_iso: str) -> int:
        """Pre-fetch expiry: FIXED watches whose departure date already passed (KST) -> `is_active = 0`."""
        date.fromisoformat(today_kst_iso)
        with self._immediate_tx() as db:
            cur = db.execute(
                """UPDATE travel_price_watches SET is_active = 0, updated_at = ?
                   WHERE is_active = 1 AND watch_mode = 'FIXED'
                     AND fixed_dep_date IS NOT NULL AND fixed_dep_date < ?""",
                (_utc_str(), today_kst_iso),
            )
            return cur.rowcount

    def set_watch_initial_price_if_null(self, watch_id: int, price_krw: int) -> bool:
        """Anchors the first verified live price after (re-)registration; never overwrites an anchor."""
        with self._immediate_tx() as db:
            cur = db.execute(
                "UPDATE travel_price_watches SET initial_price_krw = ? "
                "WHERE watch_id = ? AND initial_price_krw IS NULL",
                (int(price_krw), int(watch_id)),
            )
            return cur.rowcount > 0

    def list_travel_watches(self, chat_id: Optional[str] = None, active_only: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM travel_price_watches WHERE 1 = 1"
        params: list[Any] = []
        if chat_id is not None:
            sql += " AND chat_id = ?"
            params.append(str(chat_id).strip())
        if active_only:
            sql += " AND is_active = 1"
        sql += " ORDER BY created_at ASC, watch_id ASC"
        with self._connect() as db:
            return [dict(r) for r in db.execute(sql, params).fetchall()]

    def get_travel_watch(self, chat_id: str, dest_code: str) -> Optional[dict[str, Any]]:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM travel_price_watches WHERE chat_id = ? AND dest_code = ?",
                (str(chat_id).strip(), (dest_code or "").strip().upper()),
            ).fetchone()
            return dict(row) if row else None

    def deactivate_travel_watch(self, chat_id: str, dest_code: str) -> bool:
        with self._immediate_tx() as db:
            cur = db.execute(
                """UPDATE travel_price_watches SET is_active = 0, updated_at = ?
                   WHERE chat_id = ? AND dest_code = ? AND is_active = 1""",
                (_utc_str(), str(chat_id).strip(), (dest_code or "").strip().upper()),
            )
            return cur.rowcount > 0

    @staticmethod
    def _deactivate_watches_in_tx(conn: sqlite3.Connection, chat_id: str) -> int:
        cur = conn.execute(
            "UPDATE travel_price_watches SET is_active = 0, updated_at = ? WHERE chat_id = ? AND is_active = 1",
            (_utc_str(), str(chat_id).strip()),
        )
        return cur.rowcount

    def deactivate_all_watches_for_chat(self, chat_id: str) -> int:
        with self._immediate_tx() as db:
            return self._deactivate_watches_in_tx(db, chat_id)

    def deactivate_recipient_and_watches(
        self,
        chat_id: str,
        reason: str = "USER_STOP_COMMAND",
        topic: str = "TRAVEL",
        cancel_subscription: bool = False,
        bot_id: str = TRAVEL_BOT_ID,
    ) -> dict[str, Any]:
        """Travel `/stop` in ONE `BEGIN IMMEDIATE` transaction: removes the TRAVEL topic from the recipient
        (`is_active=0` once no other topic remains, so a shared FINANCE subscriber keeps their market brief)
        and deactivates every travel watch for the chat. With `cancel_subscription=True` (standalone runner)
        an existing platform `subscriptions` row is cancelled in the same transaction; the manager path
        leaves it to `SubscriptionEngine.unsubscribe_bot` (quota / audit reconciliation).
        """
        cid = str(chat_id).strip()
        drop = topic.strip().upper()
        recipient_deactivated = False
        subscription_cancelled = False
        with self._immediate_tx() as db:
            if cancel_subscription and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'subscriptions'"
            ).fetchone():
                kst_now = (datetime.now(timezone.utc) + timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S")
                cur = db.execute(
                    """UPDATE subscriptions SET status = 'CANCELLED', cancelled_at = ?
                       WHERE telegram_user_id = ? AND bot_id = ? AND status != 'CANCELLED'""",
                    (kst_now, cid, bot_id),
                )
                subscription_cancelled = cur.rowcount > 0
                if subscription_cancelled and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'subscription_audit_logs'"
                ).fetchone():
                    db.execute(
                        """INSERT INTO subscription_audit_logs
                           (telegram_user_id, bot_id, action, actor, detail, logged_at)
                           VALUES (?, ?, 'UNSUBSCRIBE', 'USER', ?, ?)""",
                        (cid, bot_id, json.dumps({"reason": reason}, ensure_ascii=False), kst_now),
                    )
            row = db.execute("SELECT subscribed_topics FROM recipients WHERE chat_id = ?", (cid,)).fetchone()
            if row is not None:
                remaining = [t for t in _topics_of(row["subscribed_topics"]) if t != drop]
                if remaining:
                    db.execute(
                        "UPDATE recipients SET subscribed_topics = ? WHERE chat_id = ?",
                        (",".join(remaining), cid),
                    )
                else:
                    db.execute(
                        "UPDATE recipients SET is_active = 0, inactivation_reason = ? WHERE chat_id = ?",
                        (reason, cid),
                    )
                    recipient_deactivated = True
            watches = self._deactivate_watches_in_tx(db, cid)
        return {
            "recipient_found": row is not None,
            "recipient_deactivated": recipient_deactivated,
            "watches_deactivated": watches,
            "subscription_cancelled": subscription_cancelled,
        }

    # =========================================================================
    # Travel delivery preferences (Track A weekly opt-out / Track B pause / reset)
    # =========================================================================

    @staticmethod
    def _prefs_row_to_dict(chat_id: str, row: Optional[sqlite3.Row]) -> dict[str, Any]:
        """All 5 Track A/B fields. Read-side normalisation keeps the freq/enabled invariant even for rows a
        legacy writer inserted after start-up (the stored row is repaired on the next write / restart)."""
        if row is None:
            return {"chat_id": chat_id, **_PREFS_DEFAULTS, "updated_at": None}
        keys = set(row.keys())
        enabled, freq = _sync_weekly_freq(
            bool(row["weekly_brief_enabled"]),
            row["weekly_brief_freq"] if "weekly_brief_freq" in keys else None,
        )
        region = str(row["weekly_brief_region"] if "weekly_brief_region" in keys else "ALL").upper()
        theme = str(row["weekly_brief_theme"] if "weekly_brief_theme" in keys else "ALL").upper()
        return {
            "chat_id": chat_id,
            "weekly_brief_enabled": enabled,
            "watches_paused": bool(row["watches_paused"]),
            "weekly_brief_freq": freq,
            "weekly_brief_region": region if region in WEEKLY_BRIEF_REGIONS else "ALL",
            "weekly_brief_theme": theme if theme in WEEKLY_BRIEF_THEMES else "ALL",
            "updated_at": row["updated_at"],
        }

    def get_travel_user_prefs(self, chat_id: str) -> dict[str, Any]:
        cid = str(chat_id).strip()
        with self._connect() as db:
            row = db.execute("SELECT * FROM travel_user_prefs WHERE chat_id = ?", (cid,)).fetchone()
        return self._prefs_row_to_dict(cid, row)

    def is_weekly_brief_enabled(self, chat_id: str) -> bool:
        return bool(self.get_travel_user_prefs(chat_id)["weekly_brief_enabled"])

    def _update_prefs(self, chat_id: str, mutate: Any) -> dict[str, Any]:
        """ONE `BEGIN IMMEDIATE` read-modify-write of the whole prefs row: `mutate(current) -> changes`.
        `weekly_brief_freq` and `weekly_brief_enabled` are always written together (synced), so concurrent
        taps never lose an update and the two columns can never disagree."""
        cid = str(chat_id).strip()
        if not cid:
            raise ValueError("chat_id is required")
        with self._immediate_tx() as db:
            row = db.execute("SELECT * FROM travel_user_prefs WHERE chat_id = ?", (cid,)).fetchone()
            current = self._prefs_row_to_dict(cid, row)
            new = {**current, **(mutate(current) or {})}
            enabled, freq = _sync_weekly_freq(bool(new["weekly_brief_enabled"]), new["weekly_brief_freq"])
            db.execute(
                """INSERT INTO travel_user_prefs
                       (chat_id, weekly_brief_enabled, watches_paused, weekly_brief_freq,
                        weekly_brief_region, weekly_brief_theme, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                       weekly_brief_enabled = excluded.weekly_brief_enabled,
                       watches_paused = excluded.watches_paused,
                       weekly_brief_freq = excluded.weekly_brief_freq,
                       weekly_brief_region = excluded.weekly_brief_region,
                       weekly_brief_theme = excluded.weekly_brief_theme,
                       updated_at = excluded.updated_at""",
                (
                    cid,
                    int(enabled),
                    int(bool(new["watches_paused"])),
                    freq,
                    new["weekly_brief_region"],
                    new["weekly_brief_theme"],
                    _utc_str(),
                ),
            )
            row = db.execute("SELECT * FROM travel_user_prefs WHERE chat_id = ?", (cid,)).fetchone()
        return self._prefs_row_to_dict(cid, row)

    def _set_pref_flag(self, chat_id: str, column: str, value: Optional[bool]) -> dict[str, Any]:
        """Atomic upsert of one pref flag. `value=None` toggles the current (or default) value
        inside the same `BEGIN IMMEDIATE` transaction so concurrent taps never lose an update."""
        if column not in ("weekly_brief_enabled", "watches_paused"):
            raise ValueError(f"invalid travel pref: {column}")

        def _mutate(cur: dict[str, Any]) -> dict[str, Any]:
            new_value = (not cur[column]) if value is None else bool(value)
            changes: dict[str, Any] = {column: new_value}
            if column == "weekly_brief_enabled":
                # Legacy on/off maps onto freq: OFF <-> 0; turning on restores the default THU_1X cadence
                # (an already-on TUE_THU_2X subscriber keeps 2x when "enabled=True" is re-sent).
                if not new_value:
                    changes["weekly_brief_freq"] = "OFF"
                elif cur["weekly_brief_freq"] == "OFF":
                    changes["weekly_brief_freq"] = WEEKLY_BRIEF_DEFAULT_ON_FREQ
            return changes

        return self._update_prefs(chat_id, _mutate)

    def set_weekly_brief_enabled(self, chat_id: str, enabled: Optional[bool] = None) -> dict[str, Any]:
        """Track A (정기 브리핑) legacy opt-in/out. `enabled=None` toggles. Keeps `weekly_brief_freq` synced
        (off -> `OFF`, on -> `THU_1X` unless already `TUE_THU_2X`)."""
        return self._set_pref_flag(chat_id, "weekly_brief_enabled", enabled)

    def set_weekly_brief_freq(self, chat_id: str, freq: str) -> dict[str, Any]:
        """Track A cadence: `THU_1X` (목 1회) | `TUE_THU_2X` (화·목 2회) | `OFF`. Syncs `weekly_brief_enabled`."""
        f = (freq or "").strip().upper()
        if f not in WEEKLY_BRIEF_FREQS:
            raise ValueError(f"invalid weekly_brief_freq: {freq}")
        return self._update_prefs(
            chat_id, lambda cur: {"weekly_brief_freq": f, "weekly_brief_enabled": f != "OFF"}
        )

    def set_weekly_brief_region(self, chat_id: str, region: str) -> dict[str, Any]:
        """Track A interest region (`ALL` or one of the 8 UI regions; never an IATA code like `SEA`)."""
        r = (region or "").strip().upper()
        if r not in WEEKLY_BRIEF_REGIONS:
            raise ValueError(f"invalid weekly_brief_region: {region}")
        return self._update_prefs(chat_id, lambda cur: {"weekly_brief_region": r})

    def set_weekly_brief_theme(self, chat_id: str, theme: str) -> dict[str, Any]:
        """Track A travel style: `ALL` | `RESORT` (휴양) | `CITY` (관광)."""
        t = (theme or "").strip().upper()
        if t not in WEEKLY_BRIEF_THEMES:
            raise ValueError(f"invalid weekly_brief_theme: {theme}")
        return self._update_prefs(chat_id, lambda cur: {"weekly_brief_theme": t})

    def set_watches_paused(self, chat_id: str, paused: Optional[bool] = None) -> dict[str, Any]:
        """Track B (맞춤 특가 알림) pause/resume without deleting watches. `paused=None` toggles."""
        return self._set_pref_flag(chat_id, "watches_paused", paused)

    def count_active_watches(self, chat_id: str) -> int:
        with self._connect() as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM travel_price_watches WHERE chat_id = ? AND is_active = 1",
                (str(chat_id).strip(),),
            ).fetchone()[0])

    def reserve_travel_weekly_delivery(self, chat_id: str, kst_date: str) -> bool:
        """Per-(KST date, chat) Track A ledger claim in `alert_reservations` (INSERT OR IGNORE). False means the
        slot was already claimed (SENT / UNKNOWN / in-flight) -> never re-sent automatically ([PROD-LIVE])."""
        date.fromisoformat(kst_date)
        key = f"TRAVEL_WEEKLY:{kst_date}:{str(chat_id).strip()}"
        with self._immediate_tx() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO alert_reservations (key, status, change_pct, symbol) "
                "VALUES (?, 'sent', 0.0, 'TRAVEL_WEEKLY')",
                (key,),
            )
            return cur.rowcount == 1

    def reset_travel_watches(self, chat_id: str) -> int:
        """ONE `BEGIN IMMEDIATE` tx: deactivate every active watch for the chat AND clear the pause flag,
        preserving `weekly_brief_enabled` (Track A choice is independent of a Track B reset)."""
        cid = str(chat_id).strip()
        if not cid:
            raise ValueError("chat_id is required")
        with self._immediate_tx() as db:
            count = self._deactivate_watches_in_tx(db, cid)
            db.execute(
                """INSERT INTO travel_user_prefs (chat_id, weekly_brief_enabled, watches_paused, updated_at)
                   VALUES (?, 1, 0, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET watches_paused = 0, updated_at = excluded.updated_at""",
                (cid, _utc_str()),
            )
        return count

    def toggle_travel_watch_option(self, chat_id: str, dest_code: str, field: str) -> Optional[dict[str, Any]]:
        """`day_pattern`: ANY -> FRI_MON -> THU_SUN -> ANY; `include_peak`: 1 <-> 0. Active watches only."""
        key = {"day": "day_pattern", "pk": "include_peak"}.get(field, field)
        if key not in ("day_pattern", "include_peak"):
            raise ValueError(f"invalid watch option: {field}")
        cid = str(chat_id).strip()
        code = (dest_code or "").strip().upper()
        with self._immediate_tx() as db:
            row = db.execute(
                "SELECT * FROM travel_price_watches WHERE chat_id = ? AND dest_code = ? AND is_active = 1",
                (cid, code),
            ).fetchone()
            if row is None:
                return None
            if key == "day_pattern":
                cur = row["day_pattern"] if row["day_pattern"] in WATCH_DAY_PATTERNS else "ANY"
                value: Any = WATCH_DAY_PATTERNS[(WATCH_DAY_PATTERNS.index(cur) + 1) % len(WATCH_DAY_PATTERNS)]
            else:
                value = 0 if row["include_peak"] else 1
            db.execute(
                f"UPDATE travel_price_watches SET {key} = ?, updated_at = ? WHERE watch_id = ?",
                (value, _utc_str(), row["watch_id"]),
            )
            return dict(db.execute(
                "SELECT * FROM travel_price_watches WHERE watch_id = ?", (row["watch_id"],)
            ).fetchone())

    def update_watch_observation(
        self, watch_id: int, price_krw: int, slot_key: str, observed_at: Optional[str] = None
    ) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE travel_price_watches
                   SET last_seen_price_krw = ?, last_seen_slot = ?, last_seen_at = ?
                   WHERE watch_id = ?""",
                (int(price_krw), slot_key, observed_at or _utc_str(), int(watch_id)),
            )

    def list_deliverable_watches(self, bot_id: str = TRAVEL_BOT_ID) -> tuple[list[dict[str, Any]], bool]:
        """Subscription SSOT filter: active watch AND active TRAVEL recipient AND Track B not paused
        (`travel_user_prefs.watches_paused`, missing row == not paused) AND (if the platform
        `subscriptions` table lives in this DB) an ACTIVE `travel_bot` subscription.
        Returns (watches, subscriptions_checked).
        """
        with self._connect() as db:
            has_subs = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'subscriptions'"
            ).fetchone() is not None
            sql = """SELECT w.*, r.subscribed_topics AS recipient_topics
                     FROM travel_price_watches w
                     JOIN recipients r ON r.chat_id = w.chat_id
                     LEFT JOIN travel_user_prefs p ON p.chat_id = w.chat_id
                     WHERE w.is_active = 1 AND r.is_active = 1
                       AND COALESCE(w.is_paused, 0) = 0
                       AND COALESCE(p.watches_paused, 0) = 0"""
            params: list[Any] = []
            if has_subs:
                sql += """ AND EXISTS (
                             SELECT 1 FROM subscriptions s
                             WHERE s.telegram_user_id = w.chat_id AND s.bot_id = ? AND s.status = 'ACTIVE')"""
                params.append(bot_id)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'").fetchone():
                    # Fail-closed: BANNED / BLOCKED / missing platform users get no deliveries
                    # (GRACE_PERIOD keeps its ACTIVE kept bot)
                    sql += """ AND EXISTS (
                                 SELECT 1 FROM users u
                                 WHERE u.telegram_user_id = w.chat_id AND u.status IN ('ACTIVE', 'GRACE_PERIOD'))"""
            sql += " ORDER BY w.dest_code ASC, w.watch_id ASC"
            rows = db.execute(sql, params).fetchall()
        out = []
        for r in rows:
            topics = _topics_of(r["recipient_topics"])
            if "TRAVEL" in topics or "ALL" in topics:
                out.append(dict(r))
        return out, has_subs

    # =========================================================================
    # Watch Delivery Ledger & Leases
    # =========================================================================

    @staticmethod
    def _expire_stale_in_tx(conn: sqlite3.Connection, now_str: str) -> int:
        cur = conn.execute(
            """UPDATE travel_watch_deliveries
               SET status = 'UNKNOWN', updated_at = ?,
                   error_detail = COALESCE(error_detail, 'LEASE_EXPIRED_QUARANTINED')
               WHERE status = 'IN_FLIGHT' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?""",
            (now_str, now_str),
        )
        return cur.rowcount

    def expire_stale_watch_in_flight(self, now_iso: Optional[str] = None) -> int:
        """Quarantines expired IN_FLIGHT claims as UNKNOWN (never auto-retried, [PROD-LIVE])."""
        with self._immediate_tx() as db:
            return self._expire_stale_in_tx(db, now_iso or _utc_str())

    @staticmethod
    def _blocking_rows_in_tx(
        conn: sqlite3.Connection, watch_id: int, since_str: str, *, kinds: tuple[str, ...] = WATCH_PRICE_ALERT_KINDS
    ) -> list[dict[str, Any]]:
        """Recent SENT/UNKNOWN (+ any IN_FLIGHT) rows of the given ledger kinds. The default excludes NUDGE so a
        reminder never feeds the DROP cooldown, the re-drop floor or the same-slot rule. Legacy rows without a
        `delivery_kind` value are treated as DROP."""
        bad = [k for k in kinds if k not in WATCH_DELIVERY_KINDS]
        if bad or not kinds:
            raise ValueError(f"invalid delivery kinds: {kinds}")
        status_ph = ",".join("?" for _ in WATCH_BLOCKING_STATUSES)
        kind_ph = ",".join("?" for _ in kinds)
        rows = conn.execute(
            f"""SELECT dep_date, ret_date, price_krw, status, COALESCE(delivery_kind, 'DROP') AS delivery_kind
                FROM travel_watch_deliveries
                WHERE watch_id = ? AND status IN ({status_ph})
                  AND COALESCE(delivery_kind, 'DROP') IN ({kind_ph})
                  AND (created_at >= ? OR status = 'IN_FLIGHT')""",
            (int(watch_id), *WATCH_BLOCKING_STATUSES, *kinds, since_str),
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_blocking_watch_deliveries(
        self, watch_id: int, days: int = WATCH_COOLDOWN_DAYS, now: Optional[datetime] = None,
        *, kinds: tuple[str, ...] = WATCH_PRICE_ALERT_KINDS,
    ) -> list[dict[str, Any]]:
        """Read-only view of the rows `claim_watch_delivery` evaluates (used for dry-run previews)."""
        since = _utc_str((now or datetime.now(timezone.utc)) - timedelta(days=days))
        with self._connect() as db:
            return self._blocking_rows_in_tx(db, watch_id, since, kinds=kinds)

    # ------------------------------------------------------------------
    # 7-day low-target nudge (isolated NUDGE ledger kind)
    # ------------------------------------------------------------------
    def _set_active_watch_fields(
        self, chat_id: str, dest_code: str, sets: dict[str, Any], touch_updated_at: bool
    ) -> Optional[dict[str, Any]]:
        cid = str(chat_id).strip()
        code = (dest_code or "").strip().upper()
        with self._immediate_tx() as db:
            row = db.execute(
                "SELECT watch_id FROM travel_price_watches WHERE chat_id = ? AND dest_code = ? AND is_active = 1",
                (cid, code),
            ).fetchone()
            if row is None:
                return None
            values = dict(sets)
            if touch_updated_at:
                values["updated_at"] = _utc_str()
            assignments = ", ".join(f"{k} = ?" for k in values)
            db.execute(
                f"UPDATE travel_price_watches SET {assignments} WHERE watch_id = ?",
                (*values.values(), row["watch_id"]),
            )
            return dict(db.execute(
                "SELECT * FROM travel_price_watches WHERE watch_id = ?", (row["watch_id"],)
            ).fetchone())

    def set_watch_nudge_muted(self, chat_id: str, dest_code: str, muted: bool) -> Optional[dict[str, Any]]:
        """Opt-out/in of the low-target nudge only. Active watches only (None otherwise). Target price, V2 options
        and `updated_at` are untouched, so the nudge age / cap window is not reset by a mute toggle."""
        return self._set_active_watch_fields(
            chat_id, dest_code, {"nudge_muted": 1 if muted else 0}, touch_updated_at=False
        )

    def set_watch_paused(self, chat_id: str, dest_code: str, paused: bool) -> Optional[dict[str, Any]]:
        """Per-watch pause/resume. Active watches only (None otherwise). The watch stays `is_active = 1` (listed,
        counts toward the per-chat cap); target price, V2 options and `updated_at` are untouched."""
        return self._set_active_watch_fields(
            chat_id, dest_code, {"is_paused": 1 if paused else 0}, touch_updated_at=False
        )

    def set_watch_notify_mode(self, chat_id: str, dest_code: str, notify_mode: str) -> Optional[dict[str, Any]]:
        """Atomically switches `notify_mode` (DROP <-> DAILY) of an active watch, preserving every other stored
        option (target, preset, schedule, time windows, anchor). Bumps `updated_at` like any settings change."""
        mode = (notify_mode or "").strip().upper()
        if mode not in WATCH_NOTIFY_MODES:
            raise ValueError(f"invalid notify_mode: {notify_mode}")
        return self._set_active_watch_fields(chat_id, dest_code, {"notify_mode": mode}, touch_updated_at=True)

    @staticmethod
    def _nudge_count_in_tx(conn: sqlite3.Connection, watch_id: int, since_str: str) -> int:
        return int(conn.execute(
            """SELECT COUNT(*) FROM travel_watch_deliveries
               WHERE watch_id = ? AND delivery_kind = 'NUDGE' AND status IN ('SENT', 'UNKNOWN')
                 AND created_at >= ?""",
            (int(watch_id), since_str),
        ).fetchone()[0])

    def count_watch_nudge_deliveries(self, watch_id: int) -> int:
        """NUDGE rows (SENT/UNKNOWN) created since the watch's last settings change (`updated_at`): raising /
        changing the target resets the 3-nudge cap. Missing watch -> 0."""
        with self._connect() as db:
            row = db.execute(
                "SELECT updated_at FROM travel_price_watches WHERE watch_id = ?", (int(watch_id),)
            ).fetchone()
            if row is None:
                return 0
            return self._nudge_count_in_tx(db, watch_id, row["updated_at"] or "")

    @classmethod
    def _nudge_block_reason_in_tx(
        cls,
        conn: sqlite3.Connection,
        watch_id: int,
        now_dt: datetime,
        *,
        cooldown_days: int,
        max_nudges: int,
        min_age_days: int,
    ) -> Optional[str]:
        """Shared (claim + dry-run preview) eligibility rules evaluated against the stored watch + ledger."""
        w = conn.execute("SELECT * FROM travel_price_watches WHERE watch_id = ?", (int(watch_id),)).fetchone()
        if w is None or not w["is_active"]:
            return "inactive"
        keys = w.keys()
        if "is_paused" in keys and int(w["is_paused"] or 0):
            return "paused"
        if "nudge_muted" in keys and int(w["nudge_muted"] or 0):
            return "nudge_muted"
        if str(w["notify_mode"] or "DROP").upper() != "DROP":
            return "not_drop"
        updated = w["updated_at"] or ""
        if not updated or updated > _utc_str(now_dt - timedelta(days=min_age_days)):
            return "too_recent"
        since = _utc_str(now_dt - timedelta(days=cooldown_days))
        if cls._blocking_rows_in_tx(conn, watch_id, since, kinds=("DROP", "NUDGE")):
            return "nudge_cooldown"
        if cls._nudge_count_in_tx(conn, watch_id, updated) >= int(max_nudges):
            return "nudge_cap"
        return None

    def watch_nudge_block_reason(
        self,
        watch_id: int,
        now: Optional[datetime] = None,
        cooldown_days: int = WATCH_NUDGE_COOLDOWN_DAYS,
        max_nudges: int = WATCH_NUDGE_MAX_COUNT,
        min_age_days: int = WATCH_NUDGE_MIN_AGE_DAYS,
    ) -> Optional[str]:
        """Read-only preview of `claim_watch_nudge_delivery` (dry-run): None when a nudge could be claimed."""
        now_dt = now or datetime.now(timezone.utc)
        with self._connect() as db:
            existing = db.execute(
                "SELECT status FROM travel_watch_deliveries WHERE delivery_key = ?",
                (make_watch_nudge_key(watch_id, kst_date_of(now_dt)),),
            ).fetchone()
            if existing is not None and existing["status"] != "FAILED":
                return f"duplicate_{existing['status'].lower()}"
            return self._nudge_block_reason_in_tx(
                db, watch_id, now_dt, cooldown_days=cooldown_days, max_nudges=max_nudges, min_age_days=min_age_days
            )

    def claim_watch_nudge_delivery(
        self,
        watch_id: int,
        chat_id: str,
        dest_code: str,
        dep_date: str,
        ret_date: str,
        price_krw: int,
        lease_owner: str,
        lease_ttl_seconds: int = 300,
        now: Optional[datetime] = None,
        cooldown_days: int = WATCH_NUDGE_COOLDOWN_DAYS,
        max_nudges: int = WATCH_NUDGE_MAX_COUNT,
        min_age_days: int = WATCH_NUDGE_MIN_AGE_DAYS,
    ) -> WatchClaim:
        """Atomically claims an IN_FLIGHT lease for one low-target nudge (`travel-watch:v2:{id}:NUDGE:{kst}`).
        Inside one `BEGIN IMMEDIATE`: stale leases quarantined; duplicate key rejected (only FAILED re-claimable);
        the watch must be active, DROP, not `nudge_muted`, unchanged for `min_age_days`; no DROP/NUDGE
        SENT/UNKNOWN/IN_FLIGHT within `cooldown_days`; fewer than `max_nudges` NUDGE SENT/UNKNOWN since
        `updated_at`. NUDGE rows never feed DROP / DAILY rules (see `_blocking_rows_in_tx`)."""
        now_dt = now or datetime.now(timezone.utc)
        return self._claim_delivery(
            make_watch_nudge_key(watch_id, kst_date_of(now_dt)),
            watch_id, chat_id, dest_code, dep_date, ret_date, int(price_krw), lease_owner, lease_ttl_seconds,
            now_dt, kind="NUDGE", cooldown_days=cooldown_days,
            max_nudges=max_nudges, min_age_days=min_age_days,
        )

    def is_watch_delivery_blocked(self, delivery_key: str) -> Optional[str]:
        row = self.get_watch_delivery(delivery_key)
        if row is not None and row["status"] != "FAILED":
            return f"duplicate_{row['status'].lower()}"
        return None

    def get_watch_delivery(self, delivery_key: str) -> Optional[dict[str, Any]]:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM travel_watch_deliveries WHERE delivery_key = ?", (delivery_key,)
            ).fetchone()
            return dict(row) if row else None

    def claim_watch_delivery(
        self,
        watch_id: int,
        chat_id: str,
        dest_code: str,
        dep_date: str,
        ret_date: str,
        price_krw: int,
        lease_owner: str,
        lease_ttl_seconds: int = 300,
        cooldown_days: int = WATCH_COOLDOWN_DAYS,
        min_drop_krw: int = WATCH_MIN_REDROP_KRW,
        now: Optional[datetime] = None,
        *,
        allow_same_slot_drop: bool = False,
        key_version: int = 1,
        fingerprint: str = "",
    ) -> WatchClaim:
        """Atomically claims an IN_FLIGHT lease for one DROP watch alert.
        Rules (inside one `BEGIN IMMEDIATE`):
        1. Expired IN_FLIGHT rows are quarantined to UNKNOWN first.
        2. Same delivery_key already SENT / UNKNOWN / IN_FLIGHT -> rejected (only FAILED may be re-claimed).
        3. Within `cooldown_days` of any SENT/UNKNOWN/IN_FLIGHT for this watch: the same (dep, ret) slot is
           rejected (unless `allow_same_slot_drop`, FIXED watches only), and the price must be at least
           `min_drop_krw` cheaper than the cheapest recent alert.
        `key_version=1` keeps the legacy `watch:...` key; `2` uses `travel-watch:v2:{id}:DROP:...`.
        """
        now_dt = now or datetime.now(timezone.utc)
        if key_version == 2:
            key = make_watch_drop_key_v2(watch_id, dep_date, ret_date, price_krw, fingerprint)
        else:
            key = make_watch_delivery_key(watch_id, chat_id, dest_code, dep_date, ret_date, price_krw, fingerprint)
        return self._claim_delivery(
            key, watch_id, chat_id, dest_code, dep_date, ret_date, int(price_krw), lease_owner, lease_ttl_seconds,
            now_dt, kind="DROP", cooldown_days=cooldown_days, min_drop_krw=min_drop_krw,
            allow_same_slot_drop=allow_same_slot_drop,
        )

    def claim_watch_daily_delivery(
        self,
        watch_id: int,
        chat_id: str,
        dest_code: str,
        kst_date: str,
        dep_date: str,
        ret_date: str,
        price_krw: int,
        lease_owner: str,
        lease_ttl_seconds: int = 300,
        now: Optional[datetime] = None,
    ) -> WatchClaim:
        """One DAILY briefing per watch per KST date (`travel-watch:v2:{id}:DAILY:{kst_date}`).
        SENT / UNKNOWN / IN_FLIGHT for that date block the whole day (UNKNOWN is never retried, [PROD-LIVE]);
        only a non-ambiguous FAILED may be re-claimed. The 7-day DROP cooldown does not apply to DAILY, but
        DAILY rows do count as "last notified" for later DROP claims. The claim also stamps the
        `last_daily_sent_date` projection in the same transaction."""
        date.fromisoformat(kst_date)
        key = make_watch_daily_key(watch_id, kst_date)
        return self._claim_delivery(
            key, watch_id, chat_id, dest_code, dep_date, ret_date, int(price_krw), lease_owner, lease_ttl_seconds,
            now or datetime.now(timezone.utc), kind="DAILY", kst_date=kst_date,
        )

    def _claim_delivery(
        self,
        key: str,
        watch_id: int,
        chat_id: str,
        dest_code: str,
        dep_date: str,
        ret_date: str,
        price: int,
        lease_owner: str,
        lease_ttl_seconds: int,
        now_dt: datetime,
        *,
        kind: str,
        kst_date: Optional[str] = None,
        cooldown_days: int = WATCH_COOLDOWN_DAYS,
        min_drop_krw: int = WATCH_MIN_REDROP_KRW,
        allow_same_slot_drop: bool = False,
        max_nudges: int = WATCH_NUDGE_MAX_COUNT,
        min_age_days: int = WATCH_NUDGE_MIN_AGE_DAYS,
    ) -> WatchClaim:
        if kind not in WATCH_DELIVERY_KINDS:
            raise ValueError(f"invalid delivery kind: {kind}")
        now_str = _utc_str(now_dt)
        since_str = _utc_str(now_dt - timedelta(days=cooldown_days))
        day = kst_date or kst_date_of(now_dt)

        with self._immediate_tx() as db:
            self._expire_stale_in_tx(db, now_str)
            existing = db.execute(
                "SELECT * FROM travel_watch_deliveries WHERE delivery_key = ?", (key,)
            ).fetchone()
            if existing is not None and existing["status"] != "FAILED":
                return WatchClaim(False, f"duplicate_{existing['status'].lower()}", key)

            # Re-check the watch row inside the claim tx for EVERY kind: closes the race where the user
            # deactivates / pauses a watch after `list_deliverable_watches()` enumerated it.
            watch = db.execute(
                "SELECT * FROM travel_price_watches WHERE watch_id = ?", (int(watch_id),)
            ).fetchone()
            if watch is None or not watch["is_active"]:
                return WatchClaim(False, "inactive", key)
            if "is_paused" in watch.keys() and int(watch["is_paused"] or 0):
                return WatchClaim(False, "paused", key)

            if kind == "DROP":
                recent = self._blocking_rows_in_tx(db, watch_id, since_str)
                blocked = watch_cooldown_block_reason(
                    recent, dep_date, ret_date, price, min_drop_krw, allow_same_slot_drop=allow_same_slot_drop
                )
                if blocked:
                    return WatchClaim(False, blocked, key)
            elif kind == "NUDGE":
                blocked = self._nudge_block_reason_in_tx(
                    db, watch_id, now_dt, cooldown_days=cooldown_days, max_nudges=max_nudges,
                    min_age_days=min_age_days,
                )
                if blocked:
                    return WatchClaim(False, blocked, key)

            token = uuid.uuid4().hex
            expires = _utc_str(now_dt + timedelta(seconds=lease_ttl_seconds))
            if existing is None:
                attempt_no = 1
                db.execute(
                    """INSERT INTO travel_watch_deliveries
                       (delivery_key, watch_id, chat_id, dest_code, dep_date, ret_date, price_krw, status,
                        lease_token, lease_owner, lease_expires_at, attempt_no, created_at, updated_at,
                        delivery_kind, kst_date)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'IN_FLIGHT', ?, ?, ?, 1, ?, ?, ?, ?)""",
                    (key, int(watch_id), str(chat_id).strip(), dest_code.upper(), dep_date, ret_date, price,
                     token, lease_owner, expires, now_str, now_str, kind, day),
                )
            else:
                attempt_no = int(existing["attempt_no"] or 1) + 1
                cur = db.execute(
                    """UPDATE travel_watch_deliveries
                       SET status = 'IN_FLIGHT', lease_token = ?, lease_owner = ?, lease_expires_at = ?,
                           attempt_no = ?, error_detail = NULL, provider_msg_id = NULL,
                           dep_date = ?, ret_date = ?, price_krw = ?,
                           created_at = ?, updated_at = ?
                       WHERE delivery_key = ? AND status = 'FAILED'""",
                    (token, lease_owner, expires, attempt_no, dep_date, ret_date, price, now_str, now_str, key),
                )
                if cur.rowcount == 0:
                    return WatchClaim(False, "concurrent_claim_conflict", key)
            if kind == "DAILY":
                db.execute(
                    "UPDATE travel_price_watches SET last_daily_sent_date = ? WHERE watch_id = ?",
                    (day, int(watch_id)),
                )
            return WatchClaim(True, "claimed", key, token, attempt_no)

    def finalize_watch_delivery(
        self,
        delivery_key: str,
        lease_token: str,
        status: str,
        provider_msg_id: Any = None,
        error_detail: Optional[str] = None,
    ) -> bool:
        """IN_FLIGHT -> SENT/UNKNOWN/FAILED, only for the lease holder. A lease that was already quarantined
        to UNKNOWN may still be upgraded to SENT by its holder (never downgraded or retried)."""
        final = (status or "").upper()
        if final not in ("SENT", "UNKNOWN", "FAILED"):
            raise ValueError(f"invalid final status: {status}")
        try:
            msg_id = int(provider_msg_id) if provider_msg_id is not None else None
        except (TypeError, ValueError):
            msg_id = None
        allowed_from = ("IN_FLIGHT", "UNKNOWN") if final == "SENT" else ("IN_FLIGHT",)
        with self._immediate_tx() as db:
            cur = db.execute(
                f"""UPDATE travel_watch_deliveries
                    SET status = ?, provider_msg_id = ?, error_detail = ?, updated_at = ?, lease_expires_at = NULL
                    WHERE delivery_key = ? AND lease_token = ? AND status IN ({",".join("?" for _ in allowed_from)})""",
                (final, msg_id, (error_detail or None) and str(error_detail)[:500], _utc_str(),
                 delivery_key, lease_token, *allowed_from),
            )
            return cur.rowcount > 0

    def acquire_watch_tick_lease(
        self, lease_name: str, lease_owner: str, ttl_seconds: int = 600, now: Optional[datetime] = None
    ) -> Optional[str]:
        """Singleton tick lease shared by every process on this DB. Returns the token, or None if held."""
        now_dt = now or datetime.now(timezone.utc)
        now_str = _utc_str(now_dt)
        with self._immediate_tx() as db:
            row = db.execute(
                "SELECT * FROM travel_watch_tick_leases WHERE lease_name = ?", (lease_name,)
            ).fetchone()
            if row is not None and row["expires_at"] > now_str:
                return None
            token = uuid.uuid4().hex
            db.execute(
                """INSERT OR REPLACE INTO travel_watch_tick_leases
                   (lease_name, lease_token, lease_owner, acquired_at, expires_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (lease_name, token, lease_owner, now_str, _utc_str(now_dt + timedelta(seconds=ttl_seconds))),
            )
            return token

    def release_watch_tick_lease(self, lease_name: str, lease_token: str) -> bool:
        with self._immediate_tx() as db:
            cur = db.execute(
                "DELETE FROM travel_watch_tick_leases WHERE lease_name = ? AND lease_token = ?",
                (lease_name, lease_token),
            )
            return cur.rowcount > 0

    # =========================================================================
    # Backward Compatibility with AlertStore
    # =========================================================================

    def is_regular_briefing_sent(self, kind: str, trade_date: date) -> bool:
        key = f"REGULAR:{trade_date.isoformat()}:{kind}"
        with self._connect() as db:
            row = db.execute(
                """SELECT 1 FROM delivery_batches
                   WHERE batch_key = ? AND status = 'COMPLETED'
                   UNION
                   SELECT 1 FROM alert_reservations WHERE key = ?""",
                (key, key),
            ).fetchone()
            return row is not None

    def reserve_regular_briefing(self, kind: str, trade_date: date) -> bool:
        key = f"REGULAR:{trade_date.isoformat()}:{kind}"
        with self._connect() as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO alert_reservations (key, status, change_pct, symbol) VALUES (?, 'sent', 0.0, ?)",
                (key, kind),
            )
            return cursor.rowcount == 1


MarketBriefDatabase = TravelBriefDatabase
