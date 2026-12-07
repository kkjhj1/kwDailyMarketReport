"""SQLite sidecar (`chungyak_brief.sqlite3`, next to `alerts.sqlite3`) for chungyak_bot.

Tables (all surfaced in Admin via `market_brief/admin_sync_registry.py`):
- chungyak_notices         : 청약홈 공고 (content_hash + revision for 정정공고 감지)
- chungyak_user_profiles   : 사용자 자격 프로필 (chat_id 외 전 필드 nullable)
- chungyak_regular_subs    : 08:00 정기 다이제스트 구독
- chungyak_deliveries      : 발송 원장 (lease + SENT/UNKNOWN 재발송 차단, QUEUED_MORNING)

V2 additive tables (DDL declared in the domain modules, executed by `_init_schema`, all `[ADMIN-SYNC]` registered):
- `chungyak_brief/lh_collector.py`     : chungyak_notice_sources, chungyak_canonical_projects
- `chungyak_brief/address_resolver.py` : chungyak_address_resolutions, chungyak_lawd_codes
- `chungyak_brief/market_data.py`      : chungyak_market_cache (ADMIN_EXEMPT), chungyak_market_stats
- `chungyak_brief/watch_radar.py`      : 주거 레이더 chungyak_watch_rules, chungyak_market_observations,
  chungyak_watch_events, chungyak_watch_deliveries (own quota ledger, never mixed with chungyak_deliveries),
  chungyak_market_collection_runs
The V2 migration only INSERTs (OR IGNORE) into the new tables; the 4 legacy tables, `content_hash`, `revision` and the
delivery ledger are never rewritten.

Delivery ledger invariants ([PROD-LIVE]):
- SENT / UNKNOWN are terminal: never re-reserved, and they suppress REGULAR_DAILY for the same notice revision.
- A PENDING row whose lease expired without a recorded result becomes UNKNOWN (never retried).
- Only the lease holder (matching `lease_token`) may finalize a PENDING row (fencing).
- All state transitions run inside `BEGIN IMMEDIATE` transactions.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Optional
import uuid

from chungyak_brief import BOT_ID
from chungyak_brief import address_resolver as _addr
from chungyak_brief import lh_collector as _lh
from chungyak_brief import market_data as _mkt
from chungyak_brief import watch_radar as _watch
from chungyak_brief.models import (
    AREA_BUCKETS,
    AccountType,
    ChannelType,
    RegularSubPrefs,
    ChungyakNotice,
    DeliveryStatus,
    HouseType,
    NoticeType,
    SIDO_CODES,
    UserProfile,
    decimal_text,
    normalize_move_in_ym,
    normalize_sido,
    parse_date,
    to_decimal,
    validate_birth_year,
    validate_chungyak_score,
    validate_recognized_amount,
)

TS_FMT = "%Y-%m-%d %H:%M:%S"
MAX_FAILED_ATTEMPTS = 3
WINDOW_MISSED = "WINDOW_MISSED"
LEASE_EXPIRED = "LEASE_EXPIRED"

SCHEMA_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS chungyak_notices (
        notice_key TEXT PRIMARY KEY,
        notice_type TEXT NOT NULL,
        house_type TEXT NOT NULL DEFAULT 'APT',
        house_manage_no TEXT NOT NULL DEFAULT '',
        pblanc_no TEXT NOT NULL DEFAULT '',
        house_name TEXT NOT NULL,
        region_sido TEXT,
        region_sigungu TEXT,
        address TEXT NOT NULL DEFAULT '',
        supply_households INTEGER,
        announce_date TEXT,
        receipt_start TEXT,
        receipt_end TEXT,
        winner_date TEXT,
        homepage_url TEXT NOT NULL DEFAULT '',
        min_area_m2 TEXT,
        max_area_m2 TEXT,
        min_price_eok TEXT,
        is_regulated INTEGER,
        special_supply_types TEXT NOT NULL DEFAULT '[]',
        is_sample INTEGER NOT NULL DEFAULT 0,
        content_hash TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 1,
        first_seen_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chungyak_user_profiles (
        chat_id TEXT PRIMARY KEY,
        residence_sido TEXT,
        residence_sigungu TEXT,
        residence_years INTEGER,
        is_homeless INTEGER,
        is_household_head INTEGER,
        account_months INTEGER,
        deposit_manwon INTEGER,
        payment_count INTEGER,
        preferred_regions TEXT,
        max_price_eok TEXT,
        desired_area_m2 TEXT,
        special_types TEXT,
        include_officetel INTEGER,
        custom_alert_enabled INTEGER,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chungyak_regular_subs (
        chat_id TEXT PRIMARY KEY,
        is_enabled INTEGER NOT NULL DEFAULT 1,
        send_time_kst TEXT NOT NULL DEFAULT '08:00',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chungyak_deliveries (
        delivery_key TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        notice_key TEXT NOT NULL,
        channel_type TEXT NOT NULL,
        status TEXT NOT NULL,
        attempt_no INTEGER NOT NULL DEFAULT 0,
        lease_token TEXT,
        lease_expires_at TEXT,
        provider_msg_id TEXT,
        error_detail TEXT,
        scheduled_at_kst TEXT,
        trigger_context TEXT,
        content_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_deliv_chat_notice ON chungyak_deliveries(chat_id, notice_key, content_hash)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_deliv_status ON chungyak_deliveries(status, scheduled_at_kst)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_deliv_created ON chungyak_deliveries(created_at)",
)

# Additive, idempotent migrations (allowlisted column name -> fixed DDL). Old DBs gain the columns with defaults
# equivalent to the legacy behaviour (all categories ON, all areas, no D-1 filter).
REGULAR_SUB_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("sub_moosunwi", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_moosunwi INTEGER NOT NULL DEFAULT 1"),
    ("sub_public", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_public INTEGER NOT NULL DEFAULT 1"),
    ("sub_general", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_general INTEGER NOT NULL DEFAULT 1"),
    ("sub_areas_json", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_areas_json TEXT DEFAULT NULL"),
    ("sub_deadline_d1", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_deadline_d1 INTEGER NOT NULL DEFAULT 0"),
    # 정기알림 시장 필터 (NULL = 전국 / 금액 제한 없음). Decimal 은 TEXT 로 저장 (float 금지).
    ("sub_regions_json", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_regions_json TEXT DEFAULT NULL"),
    ("sub_max_price_eok", "ALTER TABLE chungyak_regular_subs ADD COLUMN sub_max_price_eok TEXT DEFAULT NULL"),
)
REGULAR_PREF_FIELDS: tuple[str, ...] = (
    "moosunwi", "public", "general", "areas", "deadline_d1", "regions", "max_price_eok",
)

# 맞춤 프로필 확장 (출생연도·통장 종류·가점·공공 납입 인정금액). 모두 nullable (unknown != false).
PROFILE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("birth_year", "ALTER TABLE chungyak_user_profiles ADD COLUMN birth_year INTEGER DEFAULT NULL"),
    ("account_type", "ALTER TABLE chungyak_user_profiles ADD COLUMN account_type TEXT DEFAULT NULL"),
    ("chungyak_score", "ALTER TABLE chungyak_user_profiles ADD COLUMN chungyak_score INTEGER DEFAULT NULL"),
    (
        "recognized_amount_manwon",
        "ALTER TABLE chungyak_user_profiles ADD COLUMN recognized_amount_manwon INTEGER DEFAULT NULL",
    ),
)
# 알림 정책 플래그 (답변 필드 아님 -> NOT NULL DEFAULT 0, 구 DB = "확인필요 포함" 하위호환).
PROFILE_FLAG_MIGRATIONS: tuple[tuple[str, str], ...] = (
    (
        "confirmed_only",
        "ALTER TABLE chungyak_user_profiles ADD COLUMN confirmed_only INTEGER NOT NULL DEFAULT 0",
    ),
)

# 경쟁률 (volatile, excluded from content_hash). Decimal persisted as TEXT (never float).
NOTICE_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("max_cmpet_rate", "ALTER TABLE chungyak_notices ADD COLUMN max_cmpet_rate TEXT DEFAULT NULL"),
    ("cmpet_summary", "ALTER TABLE chungyak_notices ADD COLUMN cmpet_summary TEXT DEFAULT NULL"),
    # 입주예정월 "YYYY.MM" (additive sidecar, excluded from content_hash).
    ("move_in_ym", "ALTER TABLE chungyak_notices ADD COLUMN move_in_ym TEXT DEFAULT NULL"),
)
V2_SCHEMA_SQL: tuple[str, ...] = _lh.SOURCE_SCHEMA_SQL + _addr.ADDRESS_SCHEMA_SQL + _mkt.MARKET_SCHEMA_SQL
# 주거 통합 레이더 V1 (additive, DDL in `chungyak_brief/watch_radar.py`, [ADMIN-SYNC] registered).
WATCH_SCHEMA_SQL: tuple[str, ...] = _watch.WATCH_SCHEMA_SQL
CMPET_COLUMNS: tuple[str, ...] = ("max_cmpet_rate", "cmpet_summary")
SIDECAR_COLUMNS: tuple[str, ...] = ("move_in_ym",)
# 주택형별 상세(Mdl) enrichment: outside content_hash; incoming None never overwrites stored values (Fail-Open).
ENRICH_COLUMNS: tuple[str, ...] = ("min_price_eok", "min_area_m2", "max_area_m2")

PROFILE_COLUMNS: tuple[str, ...] = (
    "residence_sido", "residence_sigungu", "residence_years", "is_homeless", "is_household_head",
    "account_months", "deposit_manwon", "payment_count", "preferred_regions", "max_price_eok",
    "desired_area_m2", "special_types", "include_officetel", "custom_alert_enabled",
    "birth_year", "account_type", "chungyak_score", "recognized_amount_manwon", "confirmed_only",
)
_BOOL_COLS = {"is_homeless", "is_household_head", "include_officetel", "custom_alert_enabled"}
# NOT NULL 정책 플래그: None 저장 금지(-> 0), 읽기 시 None/손상 -> False.
_FLAG_COLS = {"confirmed_only"}
_INT_COLS = {
    "residence_years", "account_months", "deposit_manwon", "payment_count",
    "birth_year", "chungyak_score", "recognized_amount_manwon",
}
_VALIDATORS = {
    "birth_year": validate_birth_year,
    "chungyak_score": validate_chungyak_score,
    "recognized_amount_manwon": validate_recognized_amount,
}
_LIST_COLS = {"preferred_regions", "special_types"}
_DEC_COLS = {"max_price_eok", "desired_area_m2"}


class SubscriptionGateBlocked(RuntimeError):
    """alerts.sqlite3 active-subscription cross-check is unavailable -> Fail-Closed (BLOCKED)."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_text(now: Optional[datetime]) -> str:
    moment = now or utc_now()
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime(TS_FMT)


def make_delivery_key(channel: ChannelType | str, chat_id: str, notice_key: str, content_hash: str) -> str:
    ch = channel.value if isinstance(channel, ChannelType) else str(channel)
    return f"{ch}:{chat_id}:{notice_key}:{content_hash[:12]}"


def load_active_chat_ids(alerts_db_path: str | Path, bot_id: str = BOT_ID) -> set[str]:
    """Active chungyak_bot subscribers from the platform SSOT (`alerts.sqlite3`), opened read-only.

    Raises SubscriptionGateBlocked when the file/tables are missing or unreadable ([PROD-LIVE] Fail-Closed).
    """
    path = Path(alerts_db_path)
    if not path.is_file():
        raise SubscriptionGateBlocked(f"alerts DB not found: {path.name}")
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
        rows = conn.execute(
            """SELECT s.telegram_user_id
                 FROM subscriptions s
                 JOIN users u ON u.telegram_user_id = s.telegram_user_id
                WHERE s.bot_id = ?
                  AND s.status IN ('ACTIVE', 'GRACE_PERIOD')
                  AND u.status IN ('ACTIVE', 'GRACE_PERIOD')""",
            (bot_id,),
        ).fetchall()
        return {str(r[0]).strip() for r in rows if r[0] is not None and str(r[0]).strip()}
    except (sqlite3.Error, OSError) as exc:
        raise SubscriptionGateBlocked(f"alerts DB unreadable: {type(exc).__name__}") from exc
    finally:
        if conn is not None:
            conn.close()


class ChungyakDatabase:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._mem_conn: sqlite3.Connection | None = None
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # ------------------------------------------------------------------ connection
    def _open(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
                self._mem_conn.row_factory = sqlite3.Row
            return self._mem_conn
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE write transaction (serializes concurrent poll / cron writers)."""
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            if conn is not self._mem_conn:
                conn.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            yield conn
        finally:
            if conn is not self._mem_conn:
                conn.close()

    def _init_schema(self) -> None:
        with self._tx() as conn:
            for stmt in SCHEMA_SQL:
                conn.execute(stmt)
            existing = {str(r[1]) for r in conn.execute("PRAGMA table_info(chungyak_regular_subs)").fetchall()}
            for col, ddl in REGULAR_SUB_MIGRATIONS:
                if col not in existing:
                    conn.execute(ddl)
            notice_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
            for col, ddl in NOTICE_MIGRATIONS:
                if col not in notice_cols:
                    conn.execute(ddl)
            profile_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(chungyak_user_profiles)").fetchall()}
            for col, ddl in PROFILE_MIGRATIONS + PROFILE_FLAG_MIGRATIONS:
                if col not in profile_cols:
                    conn.execute(ddl)
            # V2 additive schema + idempotent 1:1 APPLYHOME source mapping (INSERT OR IGNORE only).
            for stmt in V2_SCHEMA_SQL + WATCH_SCHEMA_SQL:
                conn.execute(stmt)
            ts = _utc_text(None)
            _addr.seed_lawd_codes(conn, ts)
            _lh.migrate_applyhome_sources(conn, ts)

    # Public transaction / read handles for the additive domain modules (주거 레이더 `watch_radar.WatchRadar`).
    def transaction(self) -> Any:
        """`BEGIN IMMEDIATE` write transaction (context manager)."""
        return self._tx()

    def reader(self) -> Any:
        """Read-only connection handle (context manager)."""
        return self._read()

    # ------------------------------------------------------------------ V2: sources / address / market
    def verify_source_mapping(self) -> dict[str, Any]:
        """notices == APPLYHOME sources (1:1), no missing / orphan rows, every source has a project."""
        with self._read() as conn:
            return _lh.verify_source_mapping(conn)

    def store_lh_notices(self, notices: Any, now: Optional[datetime] = None) -> dict[str, int]:
        with self._tx() as conn:
            return _lh.store_lh_notices(conn, list(notices), _utc_text(now))

    def list_sources(self, provider: Optional[str] = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM chungyak_notice_sources", []
        if provider:
            sql += " WHERE source_provider = ?"
            params.append(str(provider))
        with self._read() as conn:
            rows = conn.execute(sql + " ORDER BY source_key", params).fetchall()
        return [dict(r) for r in rows]

    def list_related_lh_sources(self, notice_key: str) -> list[dict[str, Any]]:
        with self._read() as conn:
            return _lh.list_related_lh_sources(conn, notice_key)

    def save_address_resolution(
        self, source_key: str, address: str, region_sido: Optional[str], res: Any, now: Optional[datetime] = None
    ) -> None:
        with self._tx() as conn:
            _addr.save_resolution(conn, source_key, address, region_sido, res, _utc_text(now))

    def get_address_resolution(self, source_key: str) -> Optional[dict[str, Any]]:
        with self._read() as conn:
            return _addr.get_resolution(conn, source_key)

    def market_cache_get(self, cache_key: str) -> Optional[dict[str, Any]]:
        with self._read() as conn:
            return _mkt.cache_get(conn, cache_key)

    def market_cache_put_success(self, **kwargs: Any) -> None:
        with self._tx() as conn:
            _mkt.cache_put_success(conn, **kwargs)

    def market_cache_put_failure(self, **kwargs: Any) -> None:
        with self._tx() as conn:
            _mkt.cache_put_failure(conn, **kwargs)

    def save_market_stats(self, stats: Any, now: Optional[datetime] = None) -> None:
        with self._tx() as conn:
            _mkt.stats_save(conn, stats, now or utc_now())

    def get_market_stats(self, source_key: str, window: Optional[int] = None) -> Optional[Any]:
        with self._read() as conn:
            return _mkt.stats_load(conn, source_key, window)

    def close(self) -> None:
        if self._mem_conn is not None:
            self._mem_conn.close()
            self._mem_conn = None

    # ------------------------------------------------------------------ notices
    @staticmethod
    def _notice_row(notice: ChungyakNotice) -> dict[str, Any]:
        return {
            "notice_key": notice.notice_key,
            "notice_type": notice.notice_type.value,
            "house_type": notice.house_type.value,
            "house_manage_no": notice.house_manage_no,
            "pblanc_no": notice.pblanc_no,
            "house_name": notice.house_name,
            "region_sido": notice.region_sido,
            "region_sigungu": notice.region_sigungu,
            "address": notice.address,
            "supply_households": notice.supply_households,
            "announce_date": notice.announce_date.isoformat() if notice.announce_date else None,
            "receipt_start": notice.receipt_start.isoformat() if notice.receipt_start else None,
            "receipt_end": notice.receipt_end.isoformat() if notice.receipt_end else None,
            "winner_date": notice.winner_date.isoformat() if notice.winner_date else None,
            "homepage_url": notice.homepage_url,
            "min_area_m2": decimal_text(notice.min_area_m2),
            "max_area_m2": decimal_text(notice.max_area_m2),
            "min_price_eok": decimal_text(notice.min_price_eok),
            "is_regulated": None if notice.is_regulated is None else int(bool(notice.is_regulated)),
            "special_supply_types": json.dumps(sorted(set(notice.special_supply_types)), ensure_ascii=False),
            "is_sample": int(bool(notice.is_sample)),
            "content_hash": notice.content_hash or notice.compute_content_hash(),
            "max_cmpet_rate": decimal_text(notice.max_cmpet_rate),
            "cmpet_summary": (notice.cmpet_summary or "").strip() or None,
            "move_in_ym": normalize_move_in_ym(notice.move_in_ym),
        }

    @staticmethod
    def _row_to_notice(row: sqlite3.Row) -> ChungyakNotice:
        d = dict(row)
        try:
            sp = json.loads(d.get("special_supply_types") or "[]")
        except (TypeError, ValueError):
            sp = []
        reg = d.get("is_regulated")
        return ChungyakNotice(
            notice_key=d["notice_key"],
            notice_type=NoticeType(d["notice_type"]),
            house_type=HouseType(d.get("house_type") or "APT"),
            house_manage_no=d.get("house_manage_no") or "",
            pblanc_no=d.get("pblanc_no") or "",
            house_name=d["house_name"],
            region_sido=d.get("region_sido"),
            region_sigungu=d.get("region_sigungu"),
            address=d.get("address") or "",
            supply_households=d.get("supply_households"),
            announce_date=parse_date(d.get("announce_date")),
            receipt_start=parse_date(d.get("receipt_start")),
            receipt_end=parse_date(d.get("receipt_end")),
            winner_date=parse_date(d.get("winner_date")),
            homepage_url=d.get("homepage_url") or "",
            min_area_m2=to_decimal(d.get("min_area_m2")),
            max_area_m2=to_decimal(d.get("max_area_m2")),
            min_price_eok=to_decimal(d.get("min_price_eok")),
            is_regulated=None if reg is None else bool(reg),
            special_supply_types=list(sp) if isinstance(sp, list) else [],
            is_sample=bool(d.get("is_sample")),
            content_hash=d["content_hash"],
            revision=int(d.get("revision") or 1),
            max_cmpet_rate=to_decimal(d.get("max_cmpet_rate")),
            cmpet_summary=str(d.get("cmpet_summary") or ""),
            move_in_ym=normalize_move_in_ym(d.get("move_in_ym")),
        )

    def upsert_notice(self, notice: ChungyakNotice, now: Optional[datetime] = None) -> str:
        """Returns NEW / AMENDED (content_hash changed -> revision+1) / UNCHANGED.

        경쟁률 (`max_cmpet_rate` / `cmpet_summary`) is volatile and outside content_hash:
        - UNCHANGED + incoming 경쟁률 present -> only those columns (+ updated_at) change; revision/hash kept.
        - incoming 경쟁률 absent (API failed / key missing) -> existing DB values are preserved (never NULLed),
          and are copied back onto `notice` so downstream rendering still shows them.

        입주예정월 (`move_in_ym`) is an additive sidecar, also outside content_hash:
        - UNCHANGED + incoming value present and different -> only `move_in_ym` (+ updated_at) changes.
        - incoming value absent -> existing DB value is preserved (never NULLed) and copied back onto `notice`.

        분양가·면적 (`min_price_eok` / `min_area_m2` / `max_area_m2`, 주택형별 상세 Mdl enrichment) are outside
        content_hash too: incoming non-None values that differ are written without a revision bump; incoming None
        preserves the stored value (also on AMENDED).

        Legacy hash compatibility: rows stored before price/area left the hash carry the old hash. When the stored
        hash equals `compute_legacy_hash()` (computed with the STORED price/area), the row is UNCHANGED: its
        content_hash is normalized to the new hash (revision kept) and the delivery ledger rows of that notice are
        re-keyed from the old hash to the new one in the same transaction, so SENT/UNKNOWN/FAILED(WINDOW_MISSED)
        history keeps suppressing re-delivery ([PROD-LIVE]: no duplicate / compensatory sends).
        """
        notice.ensure_hash()
        row = self._notice_row(notice)
        incoming_cmpet = row["max_cmpet_rate"] is not None or row["cmpet_summary"] is not None
        incoming_move_in = row["move_in_ym"] is not None
        ts = _utc_text(now)
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT content_hash, revision, max_cmpet_rate, cmpet_summary, move_in_ym, "
                "min_price_eok, min_area_m2, max_area_m2 FROM chungyak_notices WHERE notice_key = ?",
                (notice.notice_key,),
            ).fetchone()
            if existing is None:
                cols = list(row) + ["revision", "first_seen_at", "updated_at"]
                vals = list(row.values()) + [1, ts, ts]
                conn.execute(
                    f"INSERT INTO chungyak_notices ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})", vals
                )
                _lh.register_applyhome_notice(conn, row, ts)  # V2 1:1 source mapping (additive tables only)
                notice.revision = 1
                return "NEW"
            if not incoming_cmpet:
                notice.max_cmpet_rate = to_decimal(existing["max_cmpet_rate"])
                notice.cmpet_summary = str(existing["cmpet_summary"] or "")
            if not incoming_move_in:
                notice.move_in_ym = normalize_move_in_ym(existing["move_in_ym"])
            for col in ENRICH_COLUMNS:
                if row[col] is None:
                    setattr(notice, col, to_decimal(existing[col]))
            stored_hash = existing["content_hash"]
            new_hash = row["content_hash"]
            legacy_hash = notice.compute_legacy_hash(
                min_price_eok=to_decimal(existing["min_price_eok"]),
                min_area_m2=to_decimal(existing["min_area_m2"]),
                max_area_m2=to_decimal(existing["max_area_m2"]),
            )
            if stored_hash in (new_hash, legacy_hash):
                notice.revision = int(existing["revision"])
                updates: dict[str, Any] = {}  # allowlisted column names only
                for col in ENRICH_COLUMNS:
                    if row[col] is not None and row[col] != existing[col]:
                        updates[col] = row[col]
                if incoming_cmpet and (row["max_cmpet_rate"], row["cmpet_summary"]) != (
                    existing["max_cmpet_rate"], existing["cmpet_summary"]
                ):
                    updates["max_cmpet_rate"] = row["max_cmpet_rate"]
                    updates["cmpet_summary"] = row["cmpet_summary"]
                if incoming_move_in and row["move_in_ym"] != existing["move_in_ym"]:
                    updates["move_in_ym"] = row["move_in_ym"]  # additive backfill (no AMENDED alert)
                if stored_hash != new_hash:
                    updates["content_hash"] = new_hash  # legacy hash normalization, revision kept
                    self._rekey_deliveries_in_tx(conn, notice.notice_key, stored_hash, new_hash)
                if updates:
                    names = list(updates)
                    conn.execute(
                        f"UPDATE chungyak_notices SET {', '.join(f'{c} = ?' for c in names)}, updated_at = ? "
                        "WHERE notice_key = ?",
                        [updates[c] for c in names] + [ts, notice.notice_key],
                    )
                return "UNCHANGED"
            revision = int(existing["revision"]) + 1
            sets = [
                c for c in row
                if c != "notice_key"
                and (incoming_cmpet or c not in CMPET_COLUMNS)
                and (incoming_move_in or c not in SIDECAR_COLUMNS)
                and (row[c] is not None or c not in ENRICH_COLUMNS)
            ]
            conn.execute(
                f"UPDATE chungyak_notices SET {', '.join(f'{c} = ?' for c in sets)}, revision = ?, updated_at = ? "
                "WHERE notice_key = ?",
                [row[c] for c in sets] + [revision, ts, notice.notice_key],
            )
            notice.revision = revision
            return "AMENDED"

    @staticmethod
    def _rekey_deliveries_in_tx(conn: sqlite3.Connection, notice_key: str, old_hash: str, new_hash: str) -> int:
        """Moves ledger rows of `notice_key` from `old_hash` to `new_hash` (content_hash + delivery_key).

        Same revision, new hash representation only: keeps SENT / UNKNOWN / PENDING / QUEUED_MORNING suppression and
        FAILED attempt / WINDOW_MISSED history intact. A row whose new delivery_key already exists keeps its key but
        still gets the new content_hash (suppression is by content_hash). An in-flight lease finalizing with the old
        key afterwards simply misses and is swept to UNKNOWN (terminal, never resent)."""
        if not old_hash or old_hash == new_hash:
            return 0
        rows = conn.execute(
            "SELECT delivery_key, chat_id, channel_type FROM chungyak_deliveries "
            "WHERE notice_key = ? AND content_hash = ?",
            (notice_key, old_hash),
        ).fetchall()
        for r in rows:
            new_key = make_delivery_key(str(r["channel_type"]), str(r["chat_id"]), notice_key, new_hash)
            taken = conn.execute(
                "SELECT 1 FROM chungyak_deliveries WHERE delivery_key = ?", (new_key,)
            ).fetchone() is not None
            conn.execute(
                "UPDATE chungyak_deliveries SET content_hash = ?, delivery_key = ? WHERE delivery_key = ?",
                (new_hash, r["delivery_key"] if taken else new_key, r["delivery_key"]),
            )
        return len(rows)

    def get_notice(self, notice_key: str) -> Optional[ChungyakNotice]:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM chungyak_notices WHERE notice_key = ?", (notice_key,)).fetchone()
        return self._row_to_notice(row) if row else None

    def list_open_notices(
        self, today: date, include_samples: bool = False, limit: Optional[int] = None
    ) -> list[ChungyakNotice]:
        """Notices whose receipt has not ended yet (or end date unknown), soonest receipt first.

        `limit=None` (default) -> no cap: open notices are never silently dropped. A positive `limit` -> `LIMIT ?`."""
        sql = "SELECT * FROM chungyak_notices WHERE (receipt_end IS NULL OR receipt_end >= ?)"
        if not include_samples:
            sql += " AND is_sample = 0"
        sql += " ORDER BY COALESCE(receipt_start, '9999-12-31'), notice_key"
        params: list[Any] = [today.isoformat()]
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_notice(r) for r in rows]

    def list_calendar_notices(
        self, start: date, end: date, *, include_samples: bool = False
    ) -> list[ChungyakNotice]:
        """Notices with a receipt period overlapping [start, end] or a winner date inside it (KST dates).

        Windowed query with no LIMIT: in-window notices are never silently dropped however large the table."""
        s, e = start.isoformat(), end.isoformat()
        sql = (
            "SELECT * FROM chungyak_notices WHERE ("
            "(receipt_start IS NOT NULL AND receipt_end IS NOT NULL AND receipt_start <= ? AND receipt_end >= ?)"
            " OR (winner_date IS NOT NULL AND winner_date BETWEEN ? AND ?))"
        )
        if not include_samples:
            sql += " AND is_sample = 0"
        sql += " ORDER BY notice_key"
        with self._read() as conn:
            rows = conn.execute(sql, (e, s, s, e)).fetchall()
        return [self._row_to_notice(r) for r in rows]

    # ------------------------------------------------------------------ profiles
    @staticmethod
    def _encode_profile_value(col: str, value: Any) -> Any:
        if col in _FLAG_COLS:
            return int(bool(value))  # None -> 0 (NOT NULL)
        if value is None:
            return None
        if col == "account_type":
            parsed = AccountType.parse(value)  # invalid -> ValueError (never stored)
            return None if parsed is None else parsed.value
        if col in _VALIDATORS:
            return _VALIDATORS[col](value)  # out of range -> ValueError
        if col in _BOOL_COLS:
            return int(bool(value))
        if col in _INT_COLS:
            return int(value)
        if col in _LIST_COLS:
            return json.dumps(list(value), ensure_ascii=False)
        if col in _DEC_COLS:
            return decimal_text(to_decimal(value))
        return str(value)

    @staticmethod
    def _row_to_profile(row: sqlite3.Row) -> UserProfile:
        d = dict(row)
        kwargs: dict[str, Any] = {"chat_id": str(d["chat_id"])}
        for col in PROFILE_COLUMNS:
            raw = d.get(col)
            if col in _FLAG_COLS:
                try:
                    kwargs[col] = raw is not None and int(raw) == 1
                except (TypeError, ValueError):
                    kwargs[col] = False
            elif raw is None:
                kwargs[col] = None
            elif col == "account_type" or col in _VALIDATORS:
                # 손상된 값은 미입력(None)으로 취급 — 읽기 경로는 절대 예외를 던지지 않는다.
                try:
                    kwargs[col] = AccountType.parse(raw) if col == "account_type" else _VALIDATORS[col](raw)
                except (TypeError, ValueError):
                    kwargs[col] = None
            elif col in _BOOL_COLS:
                kwargs[col] = bool(raw)
            elif col in _INT_COLS:
                kwargs[col] = int(raw)
            elif col in _LIST_COLS:
                try:
                    parsed = json.loads(raw)
                except (TypeError, ValueError):
                    parsed = None
                kwargs[col] = list(parsed) if isinstance(parsed, list) else None
            elif col in _DEC_COLS:
                kwargs[col] = to_decimal(raw)
            else:
                kwargs[col] = raw
        kwargs["created_at"] = d.get("created_at")
        kwargs["updated_at"] = d.get("updated_at")
        return UserProfile(**kwargs)

    def get_profile(self, chat_id: str) -> Optional[UserProfile]:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM chungyak_user_profiles WHERE chat_id = ?", (str(chat_id),)).fetchone()
        return self._row_to_profile(row) if row else None

    def ensure_profile(self, chat_id: str, now: Optional[datetime] = None) -> UserProfile:
        ts = _utc_text(now)
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO chungyak_user_profiles (chat_id, created_at, updated_at) VALUES (?, ?, ?)",
                (str(chat_id), ts, ts),
            )
        profile = self.get_profile(chat_id)
        assert profile is not None
        return profile

    def update_profile(self, chat_id: str, now: Optional[datetime] = None, **fields: Any) -> UserProfile:
        unknown = set(fields) - set(PROFILE_COLUMNS)
        if unknown:
            raise ValueError(f"unknown profile fields: {sorted(unknown)}")
        self.ensure_profile(chat_id, now=now)
        if fields:
            ts = _utc_text(now)
            cols = list(fields)
            with self._tx() as conn:
                conn.execute(
                    f"UPDATE chungyak_user_profiles SET {', '.join(f'{c} = ?' for c in cols)}, updated_at = ? "
                    "WHERE chat_id = ?",
                    [self._encode_profile_value(c, fields[c]) for c in cols] + [ts, str(chat_id)],
                )
        profile = self.get_profile(chat_id)
        assert profile is not None
        return profile

    def delete_profile(self, chat_id: str, *, include_regular: bool = False) -> bool:
        """맞춤 프로필만 삭제한다. 정기알림 구독(`chungyak_regular_subs`)은 `include_regular=True` 일 때만 함께 삭제."""
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM chungyak_user_profiles WHERE chat_id = ?", (str(chat_id),))
            if include_regular:
                conn.execute("DELETE FROM chungyak_regular_subs WHERE chat_id = ?", (str(chat_id),))
            return cur.rowcount > 0

    def delete_regular_sub(self, chat_id: str) -> bool:
        """정기알림 구독/필터 행만 삭제 (맞춤 프로필은 유지)."""
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM chungyak_regular_subs WHERE chat_id = ?", (str(chat_id),))
            return cur.rowcount > 0

    def list_profiles(self) -> list[UserProfile]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM chungyak_user_profiles ORDER BY chat_id").fetchall()
        return [self._row_to_profile(r) for r in rows]

    def has_any_officetel_opt_in(self) -> bool:
        """True if at least one 맞춤 profile opted into 오피스텔·도시형 (drives profile-driven collection)."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM chungyak_user_profiles WHERE include_officetel = 1 LIMIT 1"
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------ regular subs
    def set_regular_sub(self, chat_id: str, enabled: bool, now: Optional[datetime] = None) -> None:
        ts = _utc_text(now)
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO chungyak_regular_subs (chat_id, is_enabled, created_at, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET is_enabled = excluded.is_enabled, updated_at = excluded.updated_at""",
                (str(chat_id), int(bool(enabled)), ts, ts),
            )

    def get_regular_sub(self, chat_id: str) -> Optional[bool]:
        with self._read() as conn:
            row = conn.execute(
                "SELECT is_enabled FROM chungyak_regular_subs WHERE chat_id = ?", (str(chat_id),)
            ).fetchone()
        return None if row is None else bool(row["is_enabled"])

    @staticmethod
    def _decode_areas(raw: Any) -> Optional[list[str]]:
        if raw in (None, ""):
            return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, list):
            return None
        areas = [a for a in AREA_BUCKETS if a in {str(x) for x in parsed}]
        return areas or None

    @staticmethod
    def _normalize_regions(values: Any) -> Optional[list[str]]:
        """시·도 목록 정규화 (SIDO 코드 순서, 중복 제거). 비어 있으면 None (= 전국)."""
        if values in (None, ""):
            return None
        if isinstance(values, str):
            values = [values]
        names = {normalize_sido(v) for v in values}
        ordered = [name for name in SIDO_CODES.values() if name in names]
        return ordered or None

    @classmethod
    def _decode_regions(cls, raw: Any) -> Optional[list[str]]:
        if raw in (None, ""):
            return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return cls._normalize_regions(parsed) if isinstance(parsed, list) else None

    @staticmethod
    def _normalize_price(value: Any) -> Optional[Decimal]:
        dec = to_decimal(value)
        return dec if dec is not None and dec > 0 else None

    def get_regular_prefs(self, chat_id: str) -> RegularSubPrefs:
        """Regular digest subscription + filters. Missing row -> disabled with legacy defaults."""
        with self._read() as conn:
            row = conn.execute("SELECT * FROM chungyak_regular_subs WHERE chat_id = ?", (str(chat_id),)).fetchone()
        if row is None:
            return RegularSubPrefs(chat_id=str(chat_id))
        d = dict(row)
        return RegularSubPrefs(
            chat_id=str(chat_id),
            is_enabled=bool(d.get("is_enabled")),
            moosunwi=bool(d.get("sub_moosunwi", 1)),
            public=bool(d.get("sub_public", 1)),
            general=bool(d.get("sub_general", 1)),
            areas=self._decode_areas(d.get("sub_areas_json")),
            deadline_d1=bool(d.get("sub_deadline_d1", 0)),
            regions=self._decode_regions(d.get("sub_regions_json")),
            max_price_eok=self._normalize_price(d.get("sub_max_price_eok")),
        )

    def update_regular_prefs(
        self, chat_id: str, *, enabled: Optional[bool] = None, now: Optional[datetime] = None, **prefs: Any
    ) -> RegularSubPrefs:
        """Upserts filter fields (`moosunwi`/`public`/`general`/`areas`/`deadline_d1`) without touching the others.

        A new row is created disabled unless `enabled` is given; `enabled=None` keeps the current on/off state.
        """
        unknown = set(prefs) - set(REGULAR_PREF_FIELDS)
        if unknown:
            raise ValueError(f"unknown regular pref fields: {sorted(unknown)}")
        ts = _utc_text(now)
        cols: dict[str, Any] = {}
        for name in ("moosunwi", "public", "general", "deadline_d1"):
            if name in prefs:
                cols[f"sub_{name}"] = int(bool(prefs[name]))
        if "areas" in prefs:
            areas = [a for a in AREA_BUCKETS if a in {str(x) for x in (prefs["areas"] or [])}]
            cols["sub_areas_json"] = json.dumps(areas) if areas else None
        if "regions" in prefs:
            regions = self._normalize_regions(prefs["regions"])
            cols["sub_regions_json"] = json.dumps(regions, ensure_ascii=False) if regions else None
        if "max_price_eok" in prefs:
            cols["sub_max_price_eok"] = decimal_text(self._normalize_price(prefs["max_price_eok"]))
        if enabled is not None:
            cols["is_enabled"] = int(bool(enabled))
        with self._tx() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO chungyak_regular_subs (chat_id, is_enabled, created_at, updated_at)
                   VALUES (?, 0, ?, ?)""",
                (str(chat_id), ts, ts),
            )
            if cols:
                names = list(cols)  # allowlisted column names only (built above)
                conn.execute(
                    f"UPDATE chungyak_regular_subs SET {', '.join(f'{c} = ?' for c in names)}, updated_at = ? "
                    "WHERE chat_id = ?",
                    [cols[c] for c in names] + [ts, str(chat_id)],
                )
        return self.get_regular_prefs(chat_id)

    def list_regular_sub_chat_ids(self) -> list[str]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT chat_id FROM chungyak_regular_subs WHERE is_enabled = 1 ORDER BY chat_id"
            ).fetchall()
        return [str(r["chat_id"]) for r in rows]

    # ------------------------------------------------------------------ delivery ledger
    def is_notice_delivered(self, chat_id: str, notice_key: str, content_hash: str) -> bool:
        """True when ANY channel already holds SENT/UNKNOWN (or an in-flight/queued row) for this revision."""
        with self._read() as conn:
            row = conn.execute(
                """SELECT 1 FROM chungyak_deliveries
                    WHERE chat_id = ? AND notice_key = ? AND content_hash = ?
                      AND status IN ('SENT', 'UNKNOWN', 'PENDING', 'QUEUED_MORNING')
                    LIMIT 1""",
                (str(chat_id), notice_key, content_hash),
            ).fetchone()
        return row is not None

    def reserve_delivery(
        self,
        *,
        chat_id: str,
        notice_key: str,
        content_hash: str,
        channel: ChannelType,
        trigger_context: str,
        now: Optional[datetime] = None,
        lease_seconds: int = 120,
        queue_until_kst: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Atomically reserves a delivery slot.

        Returns `{"delivery_key", "lease_token", "status"}` (status PENDING or QUEUED_MORNING) or None when the
        notice revision is already SENT/UNKNOWN/in-flight/queued for this chat on any channel, or terminally failed.
        """
        cid = str(chat_id)
        key = make_delivery_key(channel, cid, notice_key, content_hash)
        moment = now or utc_now()
        ts = _utc_text(moment)
        with self._tx() as conn:
            self._sweep_expired_in_tx(conn, ts)
            blocking = conn.execute(
                """SELECT 1 FROM chungyak_deliveries
                    WHERE chat_id = ? AND notice_key = ? AND content_hash = ? AND delivery_key != ?
                      AND status IN ('SENT', 'UNKNOWN', 'PENDING', 'QUEUED_MORNING')
                    LIMIT 1""",
                (cid, notice_key, content_hash, key),
            ).fetchone()
            if blocking is not None:
                return None
            existing = conn.execute("SELECT * FROM chungyak_deliveries WHERE delivery_key = ?", (key,)).fetchone()
            if queue_until_kst is not None:
                new_status, token, expires, attempt = DeliveryStatus.QUEUED_MORNING.value, None, None, 0
            else:
                new_status = DeliveryStatus.PENDING.value
                token = uuid.uuid4().hex
                expires = _utc_text(moment + timedelta(seconds=lease_seconds))
                attempt = 1
            if existing is None:
                conn.execute(
                    """INSERT INTO chungyak_deliveries
                       (delivery_key, chat_id, notice_key, channel_type, status, attempt_no, lease_token,
                        lease_expires_at, scheduled_at_kst, trigger_context, content_hash, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (key, cid, notice_key, channel.value, new_status, attempt, token, expires, queue_until_kst,
                     trigger_context, content_hash, ts, ts),
                )
                return {"delivery_key": key, "lease_token": token, "status": new_status}
            status = existing["status"]
            err = str(existing["error_detail"] or "")
            retryable = (
                status == DeliveryStatus.FAILED.value
                and not err.startswith(WINDOW_MISSED)
                and int(existing["attempt_no"] or 0) < MAX_FAILED_ATTEMPTS
            )
            if not retryable:
                return None
            attempt = int(existing["attempt_no"] or 0) + (1 if new_status == DeliveryStatus.PENDING.value else 0)
            conn.execute(
                """UPDATE chungyak_deliveries
                      SET status = ?, attempt_no = ?, lease_token = ?, lease_expires_at = ?, scheduled_at_kst = ?,
                          trigger_context = ?, error_detail = NULL, updated_at = ?
                    WHERE delivery_key = ? AND status = 'FAILED'""",
                (new_status, attempt, token, expires, queue_until_kst, trigger_context, ts, key),
            )
            return {"delivery_key": key, "lease_token": token, "status": new_status}

    def claim_queued_morning(
        self,
        now_kst_text: str,
        *,
        now: Optional[datetime] = None,
        lease_seconds: int = 300,
        trigger_context: str = "CRON_TICK",
    ) -> list[dict[str, Any]]:
        """QUEUED_MORNING rows due by `now_kst_text` -> PENDING with a shared lease token (bundled send)."""
        moment = now or utc_now()
        ts = _utc_text(moment)
        token = uuid.uuid4().hex
        expires = _utc_text(moment + timedelta(seconds=lease_seconds))
        with self._tx() as conn:
            rows = conn.execute(
                """SELECT * FROM chungyak_deliveries
                    WHERE status = 'QUEUED_MORNING' AND scheduled_at_kst <= ?
                    ORDER BY chat_id, created_at, delivery_key""",
                (now_kst_text,),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for r in rows:
                cur = conn.execute(
                    """UPDATE chungyak_deliveries
                          SET status = 'PENDING', attempt_no = attempt_no + 1, lease_token = ?, lease_expires_at = ?,
                              trigger_context = ?, updated_at = ?
                        WHERE delivery_key = ? AND status = 'QUEUED_MORNING'""",
                    (token, expires, trigger_context, ts, r["delivery_key"]),
                )
                if cur.rowcount == 1:
                    d = dict(r)
                    d.update(status="PENDING", lease_token=token)
                    claimed.append(d)
            return claimed

    def expire_missed_morning(self, cutoff_kst_text: str, now: Optional[datetime] = None) -> int:
        """QUEUED_MORNING rows scheduled at/before `cutoff_kst_text` whose window passed -> FAILED(WINDOW_MISSED).
        No compensatory redelivery ([PROD-LIVE] §2)."""
        ts = _utc_text(now)
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE chungyak_deliveries
                      SET status = 'FAILED', error_detail = ?, lease_token = NULL, lease_expires_at = NULL,
                          updated_at = ?
                    WHERE status = 'QUEUED_MORNING' AND scheduled_at_kst <= ?""",
                (f"{WINDOW_MISSED}: 08:00~08:15 KST 윈도우 경과 (보상 발송 금지)", ts, cutoff_kst_text),
            )
            return int(cur.rowcount)

    def finalize_delivery(
        self,
        delivery_key: str,
        lease_token: str,
        status: DeliveryStatus | str,
        *,
        provider_msg_id: Optional[str] = None,
        error_detail: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Records the send result. Fenced: only the current lease holder of a PENDING row may finalize."""
        st = status.value if isinstance(status, DeliveryStatus) else str(status)
        if st not in (DeliveryStatus.SENT.value, DeliveryStatus.UNKNOWN.value, DeliveryStatus.FAILED.value):
            raise ValueError(f"invalid final status: {st}")
        ts = _utc_text(now)
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE chungyak_deliveries
                      SET status = ?, provider_msg_id = ?, error_detail = ?, lease_token = NULL,
                          lease_expires_at = NULL, updated_at = ?
                    WHERE delivery_key = ? AND lease_token = ? AND status = 'PENDING'""",
                (st, provider_msg_id, (error_detail or None) and str(error_detail)[:500], ts, delivery_key, lease_token),
            )
            return cur.rowcount == 1

    @staticmethod
    def _sweep_expired_in_tx(conn: sqlite3.Connection, ts: str) -> int:
        cur = conn.execute(
            """UPDATE chungyak_deliveries
                  SET status = 'UNKNOWN', error_detail = ?, lease_token = NULL, updated_at = ?
                WHERE status = 'PENDING' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?""",
            (f"{LEASE_EXPIRED}: 결과 미기록 리스 만료 (재시도 금지)", ts, ts),
        )
        return int(cur.rowcount)

    def sweep_expired_leases(self, now: Optional[datetime] = None) -> int:
        with self._tx() as conn:
            return self._sweep_expired_in_tx(conn, _utc_text(now))

    def get_delivery(self, delivery_key: str) -> Optional[dict[str, Any]]:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM chungyak_deliveries WHERE delivery_key = ?", (delivery_key,)).fetchone()
        return dict(row) if row else None

    def list_deliveries(self, chat_id: Optional[str] = None, status: Optional[str] = None) -> list[dict[str, Any]]:
        where, params = ["1 = 1"], []
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(str(chat_id))
        if status is not None:
            where.append("status = ?")
            params.append(str(status))
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT * FROM chungyak_deliveries WHERE {' AND '.join(where)} ORDER BY created_at, delivery_key",
                params,
            ).fetchall()
        return [dict(r) for r in rows]
