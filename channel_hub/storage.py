"""Sidecar SQLite storage for the Group A 1:N Channel Hub (`channel_hub.sqlite3`).

Invariants (see `.agents/rules/data-delivery-integrity.md`):
- `UNKNOWN` is terminal: an expired `SENDING` lease becomes `UNKNOWN` and is never re-claimed / auto-resent.
- `FAILED` is terminal. Only a definite, provider-confirmed non-delivery with `retry_after` (HTTP 429) is
  returned to `PENDING` with an explicit `retry_after_until` back-off and a `RETRY_SCHEDULED` event.
- Claim gates (pause, quiet hours, daily cap 50, in-flight, spacing/back-off) are evaluated inside the same
  `BEGIN IMMEDIATE` transaction that transitions `PENDING -> SENDING`.
- Non-live modes (`DEMO` / `DRY_RUN` / `ADMIN_PREVIEW`) never count toward the `AUTO_LIVE` cap and can never be
  claimed for a live send.
- Startup never performs compensatory redelivery: `STARTUP_*` trigger contexts are not claimable and
  `expire_stale_pending_on_startup` skips stale `PENDING` rows outside the 15-minute window.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator
import uuid

from channel_hub.models import (
    CLAIM_CAP,
    CLAIM_CLAIMED,
    CLAIM_IN_FLIGHT,
    CLAIM_NO_PENDING,
    CLAIM_PAUSED,
    CLAIM_QUIET,
    CLAIM_SPACING,
    CLAIM_UNKNOWN_CHANNEL,
    DEFAULT_CHANNEL_SEEDS,
    DEFAULT_DAILY_CAP,
    DEFAULT_MIN_SPACING_SECONDS,
    DEFAULT_QUIET_END_KST,
    DEFAULT_QUIET_START_KST,
    DEFAULT_TOKEN_ENV,
    DISPATCH_MODES,
    GROUP_A_CHANNELS,
    KST,
    STARTUP_TRIGGER_CONTEXTS,
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS channel_config (
        channel_key TEXT PRIMARY KEY CHECK (channel_key IN ('brief_ch','travel_ch','chungyak_ch')),
        token_env TEXT NOT NULL DEFAULT 'CHANNEL_BOT_TOKEN',
        channel_id_env TEXT NOT NULL,
        cta_bot_id TEXT NOT NULL,
        cta_bot_username TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 1,
        paused INTEGER NOT NULL DEFAULT 0,
        pause_reason TEXT,
        daily_cap INTEGER NOT NULL DEFAULT 50 CHECK (daily_cap = 50),
        min_spacing_seconds INTEGER NOT NULL DEFAULT 60,
        quiet_start_kst TEXT NOT NULL DEFAULT '22:00',
        quiet_end_kst TEXT NOT NULL DEFAULT '08:00',
        updated_by TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channel_items (
        channel_key TEXT NOT NULL,
        item_id TEXT NOT NULL,
        slug TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_key TEXT NOT NULL,
        content_revision INTEGER NOT NULL DEFAULT 1,
        content_hash TEXT NOT NULL,
        text_html TEXT NOT NULL,
        item_context_json TEXT NOT NULL DEFAULT '{}',
        is_live INTEGER NOT NULL DEFAULT 1,
        is_sample INTEGER NOT NULL DEFAULT 0,
        source_as_of_kst TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (channel_key, item_id),
        UNIQUE (channel_key, slug)
    )
    """,
    # NOTE: the uniqueness key includes dispatch_mode so that a DEMO / DRY_RUN / ADMIN_PREVIEW record of a
    # revision can never occupy (and thereby block or masquerade as) the single AUTO_LIVE row of that revision.
    """
    CREATE TABLE IF NOT EXISTS channel_deliveries (
        delivery_id TEXT PRIMARY KEY,
        channel_key TEXT NOT NULL,
        item_id TEXT NOT NULL,
        content_revision INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        dispatch_mode TEXT NOT NULL CHECK (dispatch_mode IN ('AUTO_LIVE','DEMO','DRY_RUN','ADMIN_PREVIEW')),
        trigger_context TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('PENDING','SENDING','SENT','FAILED','UNKNOWN','SKIPPED')),
        message_text_html TEXT NOT NULL,
        provider_message_id INTEGER,
        attempt_no INTEGER NOT NULL DEFAULT 0,
        lease_owner TEXT,
        lease_token TEXT,
        lease_expires_at TEXT,
        retry_after_until TEXT,
        error_code TEXT,
        error_detail TEXT,
        scheduled_at_kst TEXT,
        sent_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (channel_key, item_id, content_revision, dispatch_mode)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channel_delivery_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        delivery_id TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT NOT NULL,
        event_type TEXT NOT NULL,
        detail TEXT,
        occurred_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channel_reactions (
        channel_key TEXT NOT NULL,
        message_id INTEGER NOT NULL,
        emoji TEXT NOT NULL,
        total_count INTEGER NOT NULL DEFAULT 0,
        observed_at TEXT NOT NULL,
        PRIMARY KEY (channel_key, message_id, emoji)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channel_funnel_counts (
        channel_key TEXT NOT NULL,
        item_id TEXT,
        slug TEXT NOT NULL,
        entry_date_kst TEXT NOT NULL,
        entry_count INTEGER NOT NULL DEFAULT 0,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        PRIMARY KEY (channel_key, slug, entry_date_kst)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channel_hub_leases (
        lease_name TEXT PRIMARY KEY,
        lease_owner TEXT NOT NULL,
        lease_token TEXT NOT NULL,
        lease_expires_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS channel_hub_poll_state (
        poller_name TEXT PRIMARY KEY,
        last_update_id INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_channel_deliveries_claim "
    "ON channel_deliveries (channel_key, dispatch_mode, status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_channel_delivery_events_delivery "
    "ON channel_delivery_events (delivery_id, event_id)",
)

# Statuses that count toward the AUTO_LIVE daily cap. UNKNOWN is included conservatively: the post may have
# reached the channel, so it must not free a cap slot.
_CAP_STATUSES = ("SENT", "SENDING", "UNKNOWN")


# ---------------------------------------------------------------------------------------------------------
# Time helpers (UTC ISO for lease/sent timestamps, KST ISO for slot dates). Second precision, lexicographic.
# ---------------------------------------------------------------------------------------------------------
def _as_aware(dt: datetime | None, default_tz: timezone = KST) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz)
    return dt


def utc_iso(dt: datetime | None = None) -> str:
    return _as_aware(dt).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def kst_iso(dt: datetime | None = None) -> str:
    return _as_aware(dt).astimezone(KST).strftime("%Y-%m-%dT%H:%M:%S+09:00")


def _parse_hhmm(value: str) -> int:
    hh, mm = str(value).strip().split(":", 1)
    h, m = int(hh), int(mm)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"invalid HH:MM: {value!r}")
    return h * 60 + m


def is_quiet_hours(now_kst: datetime, start_kst: str = DEFAULT_QUIET_START_KST,
                   end_kst: str = DEFAULT_QUIET_END_KST) -> bool:
    """True when `now_kst` falls in [start, end) KST, handling the midnight wrap (22:00~08:00)."""
    local = _as_aware(now_kst).astimezone(KST)
    minute = local.hour * 60 + local.minute
    start, end = _parse_hhmm(start_kst), _parse_hhmm(end_kst)
    if start == end:
        return False
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class ChannelHubDatabase:
    def __init__(self, db_path: str | Path = "channel_hub.sqlite3") -> None:
        self.db_path = str(db_path)
        self._init_schema()

    # -- connection -------------------------------------------------------------------------------------
    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Autocommit connection (each statement is its own transaction)."""
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """`BEGIN IMMEDIATE` write transaction: commit on success, rollback on any exception."""
        conn = self._open()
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

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
        with self._tx() as conn:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)
            now = utc_iso()
            for key in GROUP_A_CHANNELS:
                seed = DEFAULT_CHANNEL_SEEDS[key]
                conn.execute(
                    """INSERT OR IGNORE INTO channel_config
                       (channel_key, token_env, channel_id_env, cta_bot_id, cta_bot_username, enabled, paused,
                        daily_cap, min_spacing_seconds, quiet_start_kst, quiet_end_kst, updated_by, updated_at)
                       VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, 'SEED', ?)""",
                    (key, DEFAULT_TOKEN_ENV, seed["channel_id_env"], seed["cta_bot_id"], seed["cta_bot_username"],
                     DEFAULT_DAILY_CAP, DEFAULT_MIN_SPACING_SECONDS, DEFAULT_QUIET_START_KST,
                     DEFAULT_QUIET_END_KST, now),
                )

    @staticmethod
    def _log_event(conn: sqlite3.Connection, delivery_id: str, from_status: str | None, to_status: str,
                   event_type: str, detail: Any = None, now_utc: str | None = None) -> None:
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False, default=str)
        conn.execute(
            """INSERT INTO channel_delivery_events (delivery_id, from_status, to_status, event_type, detail, occurred_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (delivery_id, from_status, to_status, event_type, detail, now_utc or utc_iso()),
        )

    @staticmethod
    def _require_channel(channel_key: str) -> str:
        key = str(channel_key or "").strip()
        if key not in GROUP_A_CHANNELS:
            raise ValueError(f"unknown Group A channel: {channel_key!r}")
        return key

    # -- channel config ---------------------------------------------------------------------------------
    def list_channels(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM channel_config").fetchall()
        order = {k: i for i, k in enumerate(GROUP_A_CHANNELS)}
        return sorted((dict(r) for r in rows), key=lambda r: order.get(r["channel_key"], 99))

    def get_channel(self, channel_key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row(conn.execute("SELECT * FROM channel_config WHERE channel_key = ?",
                                     (str(channel_key),)).fetchone())

    def set_channel_paused(self, channel_key: str, paused: bool, reason: str | None = None,
                           updated_by: str = "ADMIN_WEB") -> dict[str, Any]:
        key = self._require_channel(channel_key)
        with self._tx() as conn:
            conn.execute(
                "UPDATE channel_config SET paused = ?, pause_reason = ?, updated_by = ?, updated_at = ? "
                "WHERE channel_key = ?",
                (1 if paused else 0, (str(reason)[:200] if (paused and reason) else None), str(updated_by),
                 utc_iso(), key),
            )
            row = conn.execute("SELECT * FROM channel_config WHERE channel_key = ?", (key,)).fetchone()
        return dict(row)

    # -- items ------------------------------------------------------------------------------------------
    def upsert_item(
        self,
        channel_key: str,
        item_id: str,
        *,
        slug: str,
        source_kind: str,
        source_key: str,
        content_hash: str,
        text_html: str,
        item_context: dict[str, Any] | None = None,
        is_live: bool = True,
        is_sample: bool = False,
        source_as_of_kst: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Create or update an item. A changed `content_hash` bumps `content_revision` (slug is preserved).

        `is_live` / `is_sample` are always synchronized with the caller's latest view, even when the content hash
        is unchanged, and a sample item is never live (`is_sample=1` forces `is_live=0`)."""
        key = self._require_channel(channel_key)
        ctx_json = json.dumps(item_context or {}, ensure_ascii=False, sort_keys=True, default=str)
        now = utc_iso()
        bumped = False
        sample_flag = 1 if is_sample else 0
        live_flag = 1 if (is_live and not sample_flag) else 0
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM channel_items WHERE channel_key = ? AND item_id = ?", (key, str(item_id))
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO channel_items
                       (channel_key, item_id, slug, source_kind, source_key, content_revision, content_hash,
                        text_html, item_context_json, is_live, is_sample, source_as_of_kst, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (key, str(item_id), str(slug), str(source_kind), str(source_key), str(content_hash),
                     str(text_html), ctx_json, live_flag, sample_flag, source_as_of_kst,
                     now, now),
                )
            elif existing["content_hash"] != str(content_hash):
                bumped = True
                conn.execute(
                    """UPDATE channel_items SET content_revision = content_revision + 1, content_hash = ?,
                       text_html = ?, item_context_json = ?, source_kind = ?, source_key = ?, is_live = ?,
                       is_sample = ?, source_as_of_kst = ?, updated_at = ?
                       WHERE channel_key = ? AND item_id = ?""",
                    (str(content_hash), str(text_html), ctx_json, str(source_kind), str(source_key),
                     live_flag, sample_flag, source_as_of_kst, now, key, str(item_id)),
                )
            elif int(existing["is_live"]) != live_flag or int(existing["is_sample"]) != sample_flag:
                # Same content, changed provenance: sync the flags without bumping the revision.
                conn.execute(
                    "UPDATE channel_items SET is_live = ?, is_sample = ?, updated_at = ? "
                    "WHERE channel_key = ? AND item_id = ?",
                    (live_flag, sample_flag, now, key, str(item_id)),
                )
            row = conn.execute(
                "SELECT * FROM channel_items WHERE channel_key = ? AND item_id = ?", (key, str(item_id))
            ).fetchone()
        return dict(row), bumped

    def get_item(self, channel_key: str, item_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row(conn.execute("SELECT * FROM channel_items WHERE channel_key = ? AND item_id = ?",
                                     (str(channel_key), str(item_id))).fetchone())

    def get_item_by_slug(self, channel_key: str, slug: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row(conn.execute("SELECT * FROM channel_items WHERE channel_key = ? AND slug = ?",
                                     (str(channel_key), str(slug))).fetchone())

    def list_items(self, channel_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 500))
        sql, params = "SELECT * FROM channel_items", []
        if channel_key:
            sql += " WHERE channel_key = ?"
            params.append(str(channel_key))
        sql += " ORDER BY updated_at DESC, item_id LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # -- deliveries -------------------------------------------------------------------------------------
    def enqueue_delivery(
        self,
        channel_key: str,
        item_id: str,
        *,
        dispatch_mode: str = "AUTO_LIVE",
        trigger_context: str = "CRON_TICK",
        scheduled_at_kst: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently enqueue a `PENDING` delivery for the item's current revision. Returns (row, created)."""
        key = self._require_channel(channel_key)
        mode = str(dispatch_mode).strip().upper()
        if mode not in DISPATCH_MODES:
            raise ValueError(f"invalid dispatch_mode: {dispatch_mode!r}")
        trigger = str(trigger_context or "").strip().upper() or "UNSPECIFIED"
        if mode == "AUTO_LIVE" and trigger in STARTUP_TRIGGER_CONTEXTS:
            raise ValueError("AUTO_LIVE deliveries may not be enqueued from a startup trigger context")
        now = utc_iso()
        with self._tx() as conn:
            item = conn.execute(
                "SELECT * FROM channel_items WHERE channel_key = ? AND item_id = ?", (key, str(item_id))
            ).fetchone()
            if item is None:
                raise LookupError(f"item not found: {key}/{item_id}")
            if mode == "AUTO_LIVE" and (int(item["is_sample"]) != 0 or int(item["is_live"]) != 1):
                # Fail-closed: sample / non-live items can never enter the live queue.
                raise ValueError(f"AUTO_LIVE refused for sample/non-live item: {key}/{item_id}")
            delivery_id = uuid.uuid4().hex
            cur = conn.execute(
                """INSERT OR IGNORE INTO channel_deliveries
                   (delivery_id, channel_key, item_id, content_revision, content_hash, dispatch_mode,
                    trigger_context, status, message_text_html, attempt_no, scheduled_at_kst, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, 0, ?, ?, ?)""",
                (delivery_id, key, str(item_id), int(item["content_revision"]), item["content_hash"], mode,
                 trigger, item["text_html"], scheduled_at_kst, now, now),
            )
            created = cur.rowcount == 1
            if created:
                self._log_event(conn, delivery_id, None, "PENDING", "ENQUEUED",
                                {"dispatch_mode": mode, "trigger_context": trigger,
                                 "content_revision": int(item["content_revision"])}, now)
            row = conn.execute(
                """SELECT * FROM channel_deliveries WHERE channel_key = ? AND item_id = ?
                   AND content_revision = ? AND dispatch_mode = ?""",
                (key, str(item_id), int(item["content_revision"]), mode),
            ).fetchone()
        return dict(row), created

    def get_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row(conn.execute("SELECT * FROM channel_deliveries WHERE delivery_id = ?",
                                     (str(delivery_id),)).fetchone())

    def _expire_stale_sending(self, conn: sqlite3.Connection, channel_key: str | None, now_utc: str) -> int:
        sql = "SELECT delivery_id FROM channel_deliveries WHERE status = 'SENDING' AND lease_expires_at < ?"
        params: list[Any] = [now_utc]
        if channel_key:
            sql += " AND channel_key = ?"
            params.append(channel_key)
        stale = [r["delivery_id"] for r in conn.execute(sql, params).fetchall()]
        for did in stale:
            conn.execute(
                """UPDATE channel_deliveries SET status = 'UNKNOWN', error_code = 'LEASE_EXPIRED',
                   error_detail = 'SENDING lease expired before an outcome was recorded; never auto-resent',
                   lease_token = NULL, updated_at = ? WHERE delivery_id = ? AND status = 'SENDING'""",
                (now_utc, did),
            )
            self._log_event(conn, did, "SENDING", "UNKNOWN", "LEASE_EXPIRED", None, now_utc)
        return len(stale)

    def expire_stale_sending(self, *, now_kst: datetime | None = None, channel_key: str | None = None) -> int:
        with self._tx() as conn:
            return self._expire_stale_sending(conn, channel_key, utc_iso(now_kst))

    def claim_next_auto_live_delivery(
        self,
        channel_key: str,
        *,
        now_kst: datetime,
        lease_owner: str,
        lease_ttl_seconds: int = 120,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically claim the oldest eligible `AUTO_LIVE` `PENDING` row (`PENDING -> SENDING`)."""
        key = str(channel_key or "").strip()
        now = _as_aware(now_kst)
        now_utc = utc_iso(now)
        now_kst_text = kst_iso(now)
        today_kst = now_kst_text[:10]
        with self._tx() as conn:
            # 1. stale SENDING -> UNKNOWN (terminal)
            self._expire_stale_sending(conn, key, now_utc)
            # 2. pause / enabled, read inside the same transaction
            cfg = conn.execute("SELECT * FROM channel_config WHERE channel_key = ?", (key,)).fetchone()
            if cfg is None:
                return None, CLAIM_UNKNOWN_CHANNEL
            if not int(cfg["enabled"]) or int(cfg["paused"]):
                return None, CLAIM_PAUSED
            # 3. quiet hours
            if is_quiet_hours(now, cfg["quiet_start_kst"], cfg["quiet_end_kst"]):
                return None, CLAIM_QUIET
            # 4. daily cap (AUTO_LIVE only; non-live modes never count)
            placeholders = ",".join("?" for _ in _CAP_STATUSES)
            used = conn.execute(
                f"""SELECT COUNT(*) FROM channel_deliveries
                    WHERE channel_key = ? AND dispatch_mode = 'AUTO_LIVE' AND status IN ({placeholders})
                    AND substr(scheduled_at_kst, 1, 10) = ?""",
                (key, *_CAP_STATUSES, today_kst),
            ).fetchone()[0]
            if int(used) >= int(cfg["daily_cap"]):
                return None, CLAIM_CAP
            # 5a. single in-flight send per channel
            in_flight = conn.execute(
                "SELECT 1 FROM channel_deliveries WHERE channel_key = ? AND status = 'SENDING' LIMIT 1", (key,)
            ).fetchone()
            if in_flight is not None:
                return None, CLAIM_IN_FLIGHT
            # 5b. min spacing since last AUTO_LIVE SENT, and channel-level 429 back-off
            last_sent = conn.execute(
                "SELECT MAX(sent_at) FROM channel_deliveries WHERE channel_key = ? AND dispatch_mode = 'AUTO_LIVE' "
                "AND status = 'SENT'", (key,)
            ).fetchone()[0]
            spacing = max(0, int(cfg["min_spacing_seconds"]))
            if last_sent and spacing and last_sent > utc_iso(now - timedelta(seconds=spacing)):
                return None, CLAIM_SPACING
            backoff = conn.execute(
                "SELECT 1 FROM channel_deliveries WHERE channel_key = ? AND dispatch_mode = 'AUTO_LIVE' "
                "AND status = 'PENDING' AND retry_after_until IS NOT NULL AND retry_after_until > ? LIMIT 1",
                (key, now_utc),
            ).fetchone()
            if backoff is not None:
                return None, CLAIM_SPACING
            # 6. oldest eligible PENDING AUTO_LIVE row (never UNKNOWN/FAILED, never STARTUP_* contexts)
            startup_ph = ",".join("?" for _ in STARTUP_TRIGGER_CONTEXTS)
            cand = conn.execute(
                f"""SELECT * FROM channel_deliveries
                    WHERE channel_key = ? AND dispatch_mode = 'AUTO_LIVE' AND status = 'PENDING'
                    AND trigger_context NOT IN ({startup_ph})
                    AND (retry_after_until IS NULL OR retry_after_until <= ?)
                    AND (scheduled_at_kst IS NULL OR scheduled_at_kst <= ?)
                    ORDER BY created_at ASC, delivery_id ASC LIMIT 1""",
                (key, *STARTUP_TRIGGER_CONTEXTS, now_utc, now_kst_text),
            ).fetchone()
            if cand is None:
                return None, CLAIM_NO_PENDING
            token = uuid.uuid4().hex
            expires = utc_iso(now + timedelta(seconds=max(1, int(lease_ttl_seconds))))
            cur = conn.execute(
                """UPDATE channel_deliveries SET status = 'SENDING', attempt_no = attempt_no + 1, lease_owner = ?,
                   lease_token = ?, lease_expires_at = ?, scheduled_at_kst = ?, retry_after_until = NULL,
                   updated_at = ? WHERE delivery_id = ? AND status = 'PENDING'""",
                (str(lease_owner), token, expires, now_kst_text, now_utc, cand["delivery_id"]),
            )
            if cur.rowcount != 1:
                return None, CLAIM_NO_PENDING
            self._log_event(conn, cand["delivery_id"], "PENDING", "SENDING", "CLAIMED",
                            {"lease_owner": str(lease_owner), "attempt_no": int(cand["attempt_no"]) + 1}, now_utc)
            row = conn.execute("SELECT * FROM channel_deliveries WHERE delivery_id = ?",
                               (cand["delivery_id"],)).fetchone()
        return dict(row), CLAIM_CLAIMED

    def _transition_from_sending(self, delivery_id: str, lease_token: str, to_status: str, event_type: str,
                                 sets: dict[str, Any], detail: Any = None,
                                 now_utc: str | None = None) -> bool:
        now_utc = now_utc or utc_iso()
        assignments = ", ".join(f"{col} = ?" for col in sets)
        with self._tx() as conn:
            cur = conn.execute(
                f"""UPDATE channel_deliveries SET status = ?, {assignments}, updated_at = ?
                    WHERE delivery_id = ? AND status = 'SENDING' AND lease_token = ?""",
                (to_status, *sets.values(), now_utc, str(delivery_id), str(lease_token)),
            )
            if cur.rowcount != 1:
                return False
            self._log_event(conn, str(delivery_id), "SENDING", to_status, event_type, detail, now_utc)
        return True

    def mark_delivery_sent(self, delivery_id: str, lease_token: str, provider_message_id: int | None,
                           sent_at: datetime | None = None) -> bool:
        sent = utc_iso(sent_at)
        return self._transition_from_sending(
            delivery_id, lease_token, "SENT", "SENT",
            {"provider_message_id": provider_message_id, "sent_at": sent, "lease_token": None,
             "error_code": None, "error_detail": None},
            {"provider_message_id": provider_message_id}, sent,
        )

    def mark_delivery_failed(self, delivery_id: str, lease_token: str, error_code: str, error_detail: str | None,
                             retry_after_seconds: int | None = None, *, now: datetime | None = None) -> bool:
        """Definite non-delivery. With `retry_after_seconds` (HTTP 429) the row returns to `PENDING` behind an
        explicit `retry_after_until` back-off; otherwise it is terminal `FAILED`."""
        detail = (str(error_detail)[:500] if error_detail is not None else None)
        if retry_after_seconds is not None and int(retry_after_seconds) >= 0:
            base = _as_aware(now) if now is not None else datetime.now(timezone.utc)
            until = utc_iso(base + timedelta(seconds=int(retry_after_seconds)))
            return self._transition_from_sending(
                delivery_id, lease_token, "PENDING", "RETRY_SCHEDULED",
                {"error_code": str(error_code), "error_detail": detail, "retry_after_until": until,
                 "lease_token": None, "lease_expires_at": None},
                {"error_code": str(error_code), "retry_after_until": until},
            )
        return self._transition_from_sending(
            delivery_id, lease_token, "FAILED", "FAILED",
            {"error_code": str(error_code), "error_detail": detail, "lease_token": None},
            {"error_code": str(error_code)},
        )

    def mark_delivery_unknown(self, delivery_id: str, lease_token: str, error_code: str,
                              error_detail: str | None) -> bool:
        """Ambiguous outcome. `UNKNOWN` is terminal and never re-claimed."""
        return self._transition_from_sending(
            delivery_id, lease_token, "UNKNOWN", "UNKNOWN",
            {"error_code": str(error_code), "error_detail": (str(error_detail)[:500] if error_detail else None),
             "lease_token": None},
            {"error_code": str(error_code)},
        )

    def mark_delivery_skipped(self, delivery_id: str, reason: str) -> bool:
        """`PENDING -> SKIPPED` (never from SENDING / terminal states)."""
        now = utc_iso()
        with self._tx() as conn:
            cur = conn.execute(
                """UPDATE channel_deliveries SET status = 'SKIPPED', error_code = ?, updated_at = ?
                   WHERE delivery_id = ? AND status = 'PENDING'""",
                (str(reason)[:120], now, str(delivery_id)),
            )
            if cur.rowcount != 1:
                return False
            self._log_event(conn, str(delivery_id), "PENDING", "SKIPPED", "SKIPPED", {"reason": str(reason)}, now)
        return True

    def expire_stale_pending_on_startup(self, *, now_kst: datetime | None = None,
                                        max_age_seconds: int = 900) -> int:
        """On process start, skip `AUTO_LIVE` `PENDING` rows older than the 15-minute window so a restart never
        compensatively publishes a backlog. 429-rescheduled rows (`retry_after_until` set) are included: their
        original window has passed too. Also resolves stale `SENDING` leases to terminal `UNKNOWN`."""
        now = _as_aware(now_kst)
        now_utc = utc_iso(now)
        cutoff = utc_iso(now - timedelta(seconds=max(0, int(max_age_seconds))))
        with self._tx() as conn:
            self._expire_stale_sending(conn, None, now_utc)
            rows = conn.execute(
                "SELECT delivery_id FROM channel_deliveries WHERE dispatch_mode = 'AUTO_LIVE' AND status = 'PENDING' "
                "AND created_at < ?", (cutoff,)
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE channel_deliveries SET status = 'SKIPPED', error_code = 'STARTUP_STALE_PENDING', "
                    "updated_at = ? WHERE delivery_id = ? AND status = 'PENDING'", (now_utc, r["delivery_id"]),
                )
                self._log_event(conn, r["delivery_id"], "PENDING", "SKIPPED", "STARTUP_STALE_PENDING",
                                {"max_age_seconds": int(max_age_seconds)}, now_utc)
        return len(rows)

    def list_deliveries(self, channel_key: str | None = None, status: str | None = None,
                        dispatch_mode: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 500))
        where, params = [], []
        if channel_key:
            where.append("channel_key = ?")
            params.append(str(channel_key))
        if status:
            where.append("status = ?")
            params.append(str(status).upper())
        if dispatch_mode:
            where.append("dispatch_mode = ?")
            params.append(str(dispatch_mode).upper())
        sql = "SELECT * FROM channel_deliveries"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, delivery_id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_delivery_events(self, delivery_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 500))
        sql, params = "SELECT * FROM channel_delivery_events", []
        if delivery_id:
            sql += " WHERE delivery_id = ?"
            params.append(str(delivery_id))
        sql += " ORDER BY event_id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # -- reactions / funnel -----------------------------------------------------------------------------
    def record_reaction_snapshot(self, channel_key: str, message_id: int, counts: dict[str, int],
                                 observed_at: datetime | None = None) -> int:
        """Replace the reaction snapshot of one channel message. An empty `counts` clears stale emoji rows."""
        key = self._require_channel(channel_key)
        ts = utc_iso(observed_at)
        with self._tx() as conn:
            conn.execute("DELETE FROM channel_reactions WHERE channel_key = ? AND message_id = ?",
                         (key, int(message_id)))
            for emoji, total in (counts or {}).items():
                conn.execute(
                    """INSERT INTO channel_reactions (channel_key, message_id, emoji, total_count, observed_at)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(channel_key, message_id, emoji)
                       DO UPDATE SET total_count = excluded.total_count, observed_at = excluded.observed_at""",
                    (key, int(message_id), str(emoji), max(0, int(total)), ts),
                )
        return len(counts or {})

    def increment_funnel_count(self, channel_key: str, slug: str, *, item_id: str | None = None,
                               now_kst: datetime | None = None) -> dict[str, Any]:
        key = self._require_channel(channel_key)
        now = _as_aware(now_kst)
        ts, day = utc_iso(now), kst_iso(now)[:10]
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO channel_funnel_counts
                   (channel_key, item_id, slug, entry_date_kst, entry_count, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT(channel_key, slug, entry_date_kst)
                   DO UPDATE SET entry_count = entry_count + 1, last_seen_at = excluded.last_seen_at,
                                 item_id = COALESCE(channel_funnel_counts.item_id, excluded.item_id)""",
                (key, item_id, str(slug), day, ts, ts),
            )
            row = conn.execute(
                "SELECT * FROM channel_funnel_counts WHERE channel_key = ? AND slug = ? AND entry_date_kst = ?",
                (key, str(slug), day),
            ).fetchone()
        return dict(row)

    # -- reaction poll cursor ----------------------------------------------------------------------------
    def get_poll_offset(self, poller_name: str) -> int:
        """Last processed Telegram `update_id` for `poller_name` (0 when never polled)."""
        with self._connect() as conn:
            row = conn.execute("SELECT last_update_id FROM channel_hub_poll_state WHERE poller_name = ?",
                               (str(poller_name),)).fetchone()
        return int(row["last_update_id"]) if row is not None else 0

    def set_poll_offset(self, poller_name: str, last_update_id: int) -> None:
        """Atomic upsert of the poll cursor. The cursor never moves backwards."""
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO channel_hub_poll_state (poller_name, last_update_id, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(poller_name) DO UPDATE SET
                     last_update_id = MAX(channel_hub_poll_state.last_update_id, excluded.last_update_id),
                     updated_at = excluded.updated_at""",
                (str(poller_name), max(0, int(last_update_id)), utc_iso()),
            )

    # -- hub leases ---------------------------------------------------------------------------------------
    def acquire_hub_lease(self, lease_name: str, lease_owner: str, ttl_seconds: int = 60, *,
                          now: datetime | None = None) -> str | None:
        """Single-runner lease. Returns a lease token or None if another live owner holds it."""
        base = _as_aware(now) if now is not None else datetime.now(timezone.utc)
        now_utc = utc_iso(base)
        expires = utc_iso(base + timedelta(seconds=max(1, int(ttl_seconds))))
        token = uuid.uuid4().hex
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM channel_hub_leases WHERE lease_name = ?",
                               (str(lease_name),)).fetchone()
            if row is not None and row["lease_expires_at"] > now_utc:
                return None
            conn.execute(
                """INSERT INTO channel_hub_leases (lease_name, lease_owner, lease_token, lease_expires_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(lease_name) DO UPDATE SET lease_owner = excluded.lease_owner,
                     lease_token = excluded.lease_token, lease_expires_at = excluded.lease_expires_at,
                     updated_at = excluded.updated_at""",
                (str(lease_name), str(lease_owner), token, expires, now_utc),
            )
        return token

    def release_hub_lease(self, lease_name: str, lease_token: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM channel_hub_leases WHERE lease_name = ? AND lease_token = ?",
                               (str(lease_name), str(lease_token)))
            return cur.rowcount == 1
