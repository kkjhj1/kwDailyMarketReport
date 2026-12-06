"""SQLite storage for SilverCare (실버케어).
Tables: silver_benefits, silver_parents, silver_bookmarks, silver_missions, silver_sessions, silver_dispatch_log,
silver_benefit_exclusions, silver_gov24_sync_runs, silver_notification_events.
Supports ':memory:' for token-free demo / tests ([TG-06]: no production file writes).
"""
from __future__ import annotations
import json
import re
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from silver_care.matching import evaluate_benefit, match_benefits
from silver_care.models import (
    BenefitMatch,
    BenefitSource,
    ExclusionReason,
    MissionStatus,
    NotificationEventType,
    ParentProfile,
    ReviewStatus,
    SilverBenefit,
    SilverMission,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS silver_benefits (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    jurisdiction_type TEXT NOT NULL,
    category TEXT NOT NULL,
    min_age INTEGER NOT NULL,
    target_income TEXT NOT NULL,
    target_living TEXT NOT NULL,
    support_amount TEXT NOT NULL,
    is_pre_approval_required INTEGER NOT NULL DEFAULT 0,
    requires_prescription INTEGER NOT NULL DEFAULT 0,
    region_code TEXT NOT NULL DEFAULT 'ALL',
    agency_name TEXT NOT NULL,
    application_period TEXT NOT NULL,
    detail_guide TEXT NOT NULL,
    phone_script TEXT NOT NULL,
    parent_msg_template TEXT NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}',
    is_active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS silver_parents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    alias TEXT NOT NULL,
    birth_year INTEGER NOT NULL,
    sido_code TEXT NOT NULL,
    sigungu_name TEXT NOT NULL DEFAULT '',
    living_type TEXT NOT NULL,
    is_pension_receiver INTEGER NOT NULL DEFAULT -1,
    is_low_income INTEGER NOT NULL DEFAULT -1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_silver_parents_chat ON silver_parents(chat_id);
CREATE TABLE IF NOT EXISTS silver_bookmarks (
    chat_id INTEGER NOT NULL,
    parent_id INTEGER NOT NULL,
    benefit_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, parent_id, benefit_id)
);
CREATE TABLE IF NOT EXISTS silver_missions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    parent_id INTEGER NOT NULL,
    benefit_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'NOT_STARTED',
    updated_at TEXT NOT NULL,
    UNIQUE(chat_id, parent_id, benefit_id)
);
CREATE INDEX IF NOT EXISTS idx_silver_missions_parent ON silver_missions(chat_id, parent_id);
CREATE TABLE IF NOT EXISTS silver_sessions (
    chat_id INTEGER PRIMARY KEY,
    draft_json TEXT NOT NULL DEFAULT '{}',
    weekly_opt_in INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS silver_dispatch_log (
    dispatch_key TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (dispatch_key, chat_id)
);
CREATE TABLE IF NOT EXISTS silver_benefit_exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    parent_id INTEGER NOT NULL,
    benefit_id INTEGER NOT NULL,
    reason_code TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(chat_id, parent_id, benefit_id, reason_code)
);
CREATE INDEX IF NOT EXISTS idx_silver_exclusions_parent ON silver_benefit_exclusions(chat_id, parent_id);
CREATE TABLE IF NOT EXISTS silver_gov24_sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    inserted_count INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS silver_notification_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    parent_id INTEGER NOT NULL DEFAULT 0,
    benefit_id INTEGER NOT NULL DEFAULT 0,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at TEXT NOT NULL,
    dispatched_at TEXT NOT NULL DEFAULT '',
    UNIQUE(event_key, chat_id)
);
CREATE INDEX IF NOT EXISTS idx_silver_events_status ON silver_notification_events(status, chat_id);
"""

# Additive migrations for pre-existing DBs (each ALTER is idempotent via try/except).
BENEFIT_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("extra_json", "ALTER TABLE silver_benefits ADD COLUMN extra_json TEXT NOT NULL DEFAULT '{}'"),
    ("source", "ALTER TABLE silver_benefits ADD COLUMN source TEXT NOT NULL DEFAULT 'CURATED'"),
    ("external_service_id", "ALTER TABLE silver_benefits ADD COLUMN external_service_id TEXT NOT NULL DEFAULT ''"),
    ("content_hash", "ALTER TABLE silver_benefits ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''"),
    ("application_start", "ALTER TABLE silver_benefits ADD COLUMN application_start TEXT NOT NULL DEFAULT ''"),
    ("application_end", "ALTER TABLE silver_benefits ADD COLUMN application_end TEXT NOT NULL DEFAULT ''"),
    ("deadline_confidence", "ALTER TABLE silver_benefits ADD COLUMN deadline_confidence TEXT NOT NULL DEFAULT 'NONE'"),
    ("review_status", "ALTER TABLE silver_benefits ADD COLUMN review_status TEXT NOT NULL DEFAULT 'APPROVED'"),
    ("max_age", "ALTER TABLE silver_benefits ADD COLUMN max_age INTEGER"),
    ("first_seen_at", "ALTER TABLE silver_benefits ADD COLUMN first_seen_at TEXT NOT NULL DEFAULT ''"),
    ("last_seen_at", "ALTER TABLE silver_benefits ADD COLUMN last_seen_at TEXT NOT NULL DEFAULT ''"),
    ("raw_payload_json", "ALTER TABLE silver_benefits ADD COLUMN raw_payload_json TEXT NOT NULL DEFAULT '{}'"),
)
PARENT_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("birth_month", "ALTER TABLE silver_parents ADD COLUMN birth_month INTEGER NOT NULL DEFAULT 0"),
)
_POST_MIGRATION_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_silver_benefits_source_ext "
    "ON silver_benefits(source, external_service_id) WHERE external_service_id != ''",
)

# 보조금24 자동 수집 혜택 ID 대역 (큐레이션 1~999와 충돌 방지)
GOV24_ID_BASE = 100000
_EXT_COLS = (
    "source", "external_service_id", "content_hash", "application_start", "application_end",
    "deadline_confidence", "review_status", "max_age",
)
_TITLE_NORM_RE = re.compile(r"[\s()\[\]·ㆍ,.\-]+")


def _norm_title(text: str) -> str:
    return _TITLE_NORM_RE.sub("", str(text or "")).lower()

_BENEFIT_COLS = (
    "id", "title", "jurisdiction_type", "category", "min_age", "target_income", "target_living",
    "support_amount", "is_pre_approval_required", "requires_prescription", "region_code",
    "agency_name", "application_period", "detail_guide", "phone_script", "parent_msg_template",
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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


class SilverCareDatabase:
    """Single-connection SQLite store (thread-safe via lock) so ':memory:' persists across calls."""

    def __init__(self, db_path: str = "silver_care.sqlite3"):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            for _col, ddl in BENEFIT_MIGRATIONS + PARENT_MIGRATIONS:
                try:
                    self._conn.execute(ddl)
                except sqlite3.OperationalError:
                    pass  # column already exists
            for ddl in _POST_MIGRATION_DDL:
                self._conn.execute(ddl)
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    # ── Benefits ──────────────────────────────────────────────
    def upsert_benefits(self, benefits: Iterable[SilverBenefit]) -> int:
        def _extra(b: SilverBenefit) -> str:
            return json.dumps({
                "documents": b.documents,
                "application_steps": b.application_steps,
                "rejection_response": b.rejection_response,
                "warning_notes": b.warning_notes,
                "source_url": b.source_url,
                "source_agency": b.source_agency,
                "verified_at": b.verified_at,
            }, ensure_ascii=False)

        rows = [
            tuple(int(v) if isinstance(v, bool) else v for v in (getattr(b, c) for c in _BENEFIT_COLS)) + (_extra(b), _now())
            for b in benefits
        ]
        cols = ", ".join(_BENEFIT_COLS) + ", extra_json"
        marks = ", ".join("?" for _ in range(len(_BENEFIT_COLS) + 1))
        updates = ", ".join(f"{c}=excluded.{c}" for c in _BENEFIT_COLS if c != "id") + ", extra_json=excluded.extra_json"
        with self._lock:
            self._conn.executemany(
                f"INSERT INTO silver_benefits ({cols}, updated_at) VALUES ({marks}, ?) "
                f"ON CONFLICT(id) DO UPDATE SET {updates}, updated_at=excluded.updated_at, is_active=1",
                rows,
            )
            self._conn.commit()
        return len(rows)

    @staticmethod
    def _row_to_benefit(row: sqlite3.Row) -> SilverBenefit:
        data = {c: row[c] for c in _BENEFIT_COLS}
        data["is_pre_approval_required"] = bool(data["is_pre_approval_required"])
        data["requires_prescription"] = bool(data["requires_prescription"])
        if "extra_json" in row.keys() and row["extra_json"]:
            try:
                extra = json.loads(row["extra_json"])
                if isinstance(extra, dict):
                    data.update({
                        "documents": extra.get("documents", []),
                        "application_steps": extra.get("application_steps", []),
                        "rejection_response": extra.get("rejection_response", ""),
                        "warning_notes": extra.get("warning_notes", []),
                        "source_url": extra.get("source_url", ""),
                        "source_agency": extra.get("source_agency", ""),
                        "verified_at": extra.get("verified_at", "2026-11-01"),
                    })
            except Exception:
                pass
        keys = row.keys()
        for col in _EXT_COLS:
            if col in keys and row[col] is not None:
                data[col] = row[col]
        return SilverBenefit(**data)

    def list_benefits(self, active_only: bool = True) -> list[SilverBenefit]:
        sql = "SELECT * FROM silver_benefits" + (" WHERE is_active = 1" if active_only else "") + " ORDER BY id"
        return [self._row_to_benefit(r) for r in self._query(sql)]

    def get_benefit(self, benefit_id: int) -> Optional[SilverBenefit]:
        rows = self._query("SELECT * FROM silver_benefits WHERE id = ? AND is_active = 1", (benefit_id,))
        return self._row_to_benefit(rows[0]) if rows else None

    def count_benefits(self, source: Optional[str] = None) -> int:
        if source is None:
            return self._query("SELECT COUNT(*) AS n FROM silver_benefits WHERE is_active = 1")[0]["n"]
        return self._query(
            "SELECT COUNT(*) AS n FROM silver_benefits WHERE is_active = 1 AND source = ?", (source,)
        )[0]["n"]

    def count_gov24_rows(self) -> int:
        """All GOV24 rows incl. inactive/duplicate — 0 means the next sync is the baseline load."""
        return self._query(
            "SELECT COUNT(*) AS n FROM silver_benefits WHERE source = ?", (BenefitSource.GOV24_API.value,)
        )[0]["n"]

    def upsert_gov24_benefits(self, benefits: Iterable[SilverBenefit], emit_events: bool = True,
                              raw_payloads: Optional[dict[str, Any]] = None) -> dict[str, int]:
        """Upserts 보조금24 benefits keyed by (source, external_service_id).

        - id: reused for known services, new ones get GOV24_ID_BASE+ (never collides with curated ids).
        - Same normalized title + agency as an active curated benefit → stored as DUPLICATE/inactive
          (curated stays the representative card).
        - Baseline (no GOV24 row yet) never emits events, even with emit_events=True (스팸 방지).
        - New APPROVED benefits emit NEW_GOV24_NOTICE events (PENDING) for each matching parent.
        Returns counts: fetched / inserted / updated / unchanged / duplicate / events.
        """
        items = [b for b in benefits if b.external_service_id]
        stats = {"fetched": len(items), "inserted": 0, "updated": 0, "unchanged": 0, "duplicate": 0, "events": 0}
        if not items:
            return stats
        is_baseline = self.count_gov24_rows() == 0
        curated_keys = {
            (_norm_title(r["title"]), _norm_title(r["agency_name"]))
            for r in self._query(
                "SELECT title, agency_name FROM silver_benefits WHERE source = ? AND is_active = 1",
                (BenefitSource.CURATED.value,),
            )
        }
        new_ids: list[int] = []
        now = _now()
        raw_payloads = raw_payloads or {}
        with self._lock:
            next_id = max(
                GOV24_ID_BASE,
                int(self._conn.execute("SELECT COALESCE(MAX(id), 0) FROM silver_benefits").fetchone()[0]) + 1,
            )
            for b in items:
                b.source = BenefitSource.GOV24_API.value
                if (_norm_title(b.title), _norm_title(b.agency_name)) in curated_keys:
                    b.review_status = ReviewStatus.DUPLICATE.value
                    stats["duplicate"] += 1
                existing = self._conn.execute(
                    "SELECT id, content_hash, review_status FROM silver_benefits "
                    "WHERE source = ? AND external_service_id = ?",
                    (b.source, b.external_service_id),
                ).fetchone()
                active = 0 if b.review_status == ReviewStatus.DUPLICATE.value else 1
                raw = json.dumps(raw_payloads.get(b.external_service_id, {}), ensure_ascii=False)[:20000]
                if existing is not None:
                    b.id = int(existing["id"])
                    if existing["content_hash"] == b.content_hash and existing["review_status"] == b.review_status:
                        self._conn.execute(
                            "UPDATE silver_benefits SET last_seen_at = ? WHERE id = ?", (now, b.id)
                        )
                        stats["unchanged"] += 1
                        continue
                    self._write_benefit_row(b, active, now, raw, insert=False)
                    stats["updated"] += 1
                    continue
                b.id = next_id
                next_id += 1
                self._write_benefit_row(b, active, now, raw, insert=True)
                stats["inserted"] += 1
                if active and b.review_status == ReviewStatus.APPROVED.value:
                    new_ids.append(b.id)
            self._conn.commit()
        if emit_events and not is_baseline and new_ids:
            stats["events"] = self._emit_new_notice_events(new_ids)
        return stats

    def _write_benefit_row(self, b: SilverBenefit, active: int, now: str, raw: str, insert: bool) -> None:
        """Caller holds the lock. Writes base + GOV24 columns for one benefit."""
        base = tuple(int(v) if isinstance(v, bool) else v for v in (getattr(b, c) for c in _BENEFIT_COLS))
        ext = tuple(getattr(b, c) for c in _EXT_COLS)
        extra = json.dumps({
            "documents": b.documents, "application_steps": b.application_steps,
            "rejection_response": b.rejection_response, "warning_notes": b.warning_notes,
            "source_url": b.source_url, "source_agency": b.source_agency, "verified_at": b.verified_at,
        }, ensure_ascii=False)
        cols = _BENEFIT_COLS + _EXT_COLS + ("extra_json", "is_active", "updated_at", "last_seen_at", "raw_payload_json")
        values = base + ext + (extra, active, now, now, raw)
        if insert:
            marks = ", ".join("?" for _ in range(len(cols) + 1))
            self._conn.execute(
                f"INSERT INTO silver_benefits ({', '.join(cols)}, first_seen_at) VALUES ({marks})",
                values + (now,),
            )
        else:
            sets = ", ".join(f"{c} = ?" for c in cols if c != "id")
            self._conn.execute(
                f"UPDATE silver_benefits SET {sets} WHERE id = ?",
                values[1:] + (b.id,),
            )

    def _emit_new_notice_events(self, benefit_ids: Iterable[int]) -> int:
        """NEW_GOV24_NOTICE (PENDING) per matching parent — excluded benefits are skipped."""
        benefits = [b for bid in benefit_ids if (b := self.get_benefit(int(bid))) is not None]
        if not benefits:
            return 0
        created = 0
        year = date.today().year
        for row in self._query("SELECT * FROM silver_parents ORDER BY id"):
            parent = self._row_to_parent(row)
            excluded = self.excluded_benefit_ids(parent.chat_id, parent.id)
            for b in benefits:
                if b.id in excluded or evaluate_benefit(b, parent, year) is None:
                    continue
                if self.upsert_notification_event(
                    f"NEW:{b.source}:{b.external_service_id}", parent.chat_id, parent.id, b.id,
                    NotificationEventType.NEW_GOV24_NOTICE.value, b.title, b.support_amount,
                ):
                    created += 1
        return created

    # ── Parents ───────────────────────────────────────────────
    @staticmethod
    def _row_to_parent(row: sqlite3.Row) -> ParentProfile:
        return ParentProfile(
            id=row["id"], chat_id=row["chat_id"], alias=row["alias"], birth_year=row["birth_year"],
            sido_code=row["sido_code"], sigungu_name=row["sigungu_name"], living_type=row["living_type"],
            is_pension_receiver=row["is_pension_receiver"], is_low_income=row["is_low_income"],
            birth_month=row["birth_month"] if "birth_month" in row.keys() else 0,
        )

    def save_parent(self, parent: ParentProfile) -> int:
        """Inserts (id <= 0) or updates the parent profile. Returns the row id."""
        values = (
            parent.chat_id, parent.alias, parent.birth_year, parent.sido_code, parent.sigungu_name,
            parent.living_type, parent.is_pension_receiver, parent.is_low_income, parent.birth_month,
        )
        if parent.id and parent.id > 0:
            self._exec(
                "UPDATE silver_parents SET chat_id=?, alias=?, birth_year=?, sido_code=?, sigungu_name=?, "
                "living_type=?, is_pension_receiver=?, is_low_income=?, birth_month=? WHERE id=?",
                values + (parent.id,),
            )
            return parent.id
        cur = self._exec(
            "INSERT INTO silver_parents (chat_id, alias, birth_year, sido_code, sigungu_name, living_type, "
            "is_pension_receiver, is_low_income, birth_month, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            values + (_now(),),
        )
        parent.id = int(cur.lastrowid)
        return parent.id

    def get_parent(self, parent_id: int, chat_id: Optional[int] = None) -> Optional[ParentProfile]:
        """Fetches a parent; when chat_id is given, only returns it if owned by that chat."""
        rows = self._query("SELECT * FROM silver_parents WHERE id = ?", (parent_id,))
        if not rows:
            return None
        parent = self._row_to_parent(rows[0])
        if chat_id is not None and int(parent.chat_id) != int(chat_id):
            return None
        return parent

    def list_parents(self, chat_id: int) -> list[ParentProfile]:
        rows = self._query("SELECT * FROM silver_parents WHERE chat_id = ? ORDER BY id", (chat_id,))
        return [self._row_to_parent(r) for r in rows]

    def delete_parent(self, parent_id: int, chat_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM silver_parents WHERE id = ? AND chat_id = ?", (parent_id, chat_id))
            if cur.rowcount:
                self._conn.execute(
                    "DELETE FROM silver_bookmarks WHERE parent_id = ? AND chat_id = ?", (parent_id, chat_id)
                )
                for table in ("silver_missions", "silver_benefit_exclusions", "silver_notification_events"):
                    self._conn.execute(
                        f"DELETE FROM {table} WHERE parent_id = ? AND chat_id = ?", (parent_id, chat_id)
                    )
            self._conn.commit()
            return cur.rowcount > 0

    # ── Matching ──────────────────────────────────────────────
    def match_for_parent(
        self, parent: ParentProfile, ref_year: Optional[int] = None, apply_exclusions: bool = False
    ) -> list[BenefitMatch]:
        excluded = self.excluded_benefit_ids(parent.chat_id, parent.id) if apply_exclusions else ()
        return match_benefits(self.list_benefits(), parent, ref_year, excluded_ids=excluded)

    def evaluate(self, parent: ParentProfile, benefit_id: int, ref_year: Optional[int] = None) -> Optional[BenefitMatch]:
        benefit = self.get_benefit(benefit_id)
        return evaluate_benefit(benefit, parent, ref_year) if benefit else None

    # ── Bookmarks ─────────────────────────────────────────────
    def toggle_bookmark(self, chat_id: int, parent_id: int, benefit_id: int) -> bool:
        """Returns True when the bookmark is now ON."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM silver_bookmarks WHERE chat_id = ? AND parent_id = ? AND benefit_id = ?",
                (chat_id, parent_id, benefit_id),
            )
            on = cur.rowcount == 0
            if on:
                self._conn.execute(
                    "INSERT INTO silver_bookmarks (chat_id, parent_id, benefit_id, created_at) VALUES (?, ?, ?, ?)",
                    (chat_id, parent_id, benefit_id, _now()),
                )
            self._conn.commit()
            return on

    def is_bookmarked(self, chat_id: int, parent_id: int, benefit_id: int) -> bool:
        return bool(self._query(
            "SELECT 1 FROM silver_bookmarks WHERE chat_id = ? AND parent_id = ? AND benefit_id = ?",
            (chat_id, parent_id, benefit_id),
        ))

    def list_bookmarks(self, chat_id: int) -> list[tuple[int, int]]:
        """Returns [(parent_id, benefit_id), ...] in saved order."""
        rows = self._query(
            "SELECT parent_id, benefit_id FROM silver_bookmarks WHERE chat_id = ? ORDER BY created_at, benefit_id",
            (chat_id,),
        )
        return [(r["parent_id"], r["benefit_id"]) for r in rows]

    # ── Missions (자녀 대리신청 진행 상태) ─────────────────────
    @staticmethod
    def _row_to_mission(row: sqlite3.Row) -> SilverMission:
        return SilverMission(
            id=row["id"], chat_id=row["chat_id"], parent_id=row["parent_id"], benefit_id=row["benefit_id"],
            status=row["status"], updated_at=row["updated_at"],
        )

    def get_mission(self, chat_id: int, parent_id: int, benefit_id: int) -> Optional[SilverMission]:
        rows = self._query(
            "SELECT * FROM silver_missions WHERE chat_id = ? AND parent_id = ? AND benefit_id = ?",
            (chat_id, parent_id, benefit_id),
        )
        return self._row_to_mission(rows[0]) if rows else None

    def set_mission_status(self, chat_id: int, parent_id: int, benefit_id: int, status: str) -> SilverMission:
        """Upserts the mission status. Raises ValueError on an unknown status."""
        status = MissionStatus(status).value
        with self._lock:
            self._conn.execute(
                "INSERT INTO silver_missions (chat_id, parent_id, benefit_id, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(chat_id, parent_id, benefit_id) "
                "DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at",
                (chat_id, parent_id, benefit_id, status, _now()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM silver_missions WHERE chat_id = ? AND parent_id = ? AND benefit_id = ?",
                (chat_id, parent_id, benefit_id),
            ).fetchone()
        return self._row_to_mission(row)

    def list_missions(self, chat_id: int, parent_id: int) -> list[SilverMission]:
        rows = self._query(
            "SELECT * FROM silver_missions WHERE chat_id = ? AND parent_id = ? ORDER BY benefit_id",
            (chat_id, parent_id),
        )
        return [self._row_to_mission(r) for r in rows]

    # ── Exclusions (영구 제외: 해당없음·반려·추천 거부) ─────────
    def add_exclusion(self, chat_id: int, parent_id: int, benefit_id: int,
                      reason_code: str = ExclusionReason.NOT_ELIGIBLE.value, expires_at: str = "") -> None:
        """Raises ValueError on an unknown reason. expires_at '' = permanent (YYYY-MM-DD otherwise)."""
        reason = ExclusionReason(reason_code).value
        now = _now()
        self._exec(
            "INSERT INTO silver_benefit_exclusions (chat_id, parent_id, benefit_id, reason_code, created_at, "
            "expires_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id, parent_id, benefit_id, reason_code) "
            "DO UPDATE SET expires_at = excluded.expires_at, updated_at = excluded.updated_at",
            (chat_id, parent_id, benefit_id, reason, now, str(expires_at or ""), now),
        )

    def remove_exclusion(self, chat_id: int, parent_id: int, benefit_id: int, reason_code: Optional[str] = None) -> int:
        sql = "DELETE FROM silver_benefit_exclusions WHERE chat_id = ? AND parent_id = ? AND benefit_id = ?"
        params: list[Any] = [chat_id, parent_id, benefit_id]
        if reason_code:
            sql += " AND reason_code = ?"
            params.append(ExclusionReason(reason_code).value)
        return self._exec(sql, params).rowcount

    def list_exclusions(self, chat_id: int, parent_id: Optional[int] = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM silver_benefit_exclusions WHERE chat_id = ?", [chat_id]
        if parent_id is not None:
            sql += " AND parent_id = ?"
            params.append(parent_id)
        return [dict(r) for r in self._query(sql + " ORDER BY id", params)]

    def excluded_benefit_ids(self, chat_id: int, parent_id: int, today: Optional[date] = None) -> set[int]:
        """Active (permanent or not-yet-expired) exclusions for one parent."""
        day = (today or date.today()).isoformat()
        rows = self._query(
            "SELECT benefit_id FROM silver_benefit_exclusions WHERE chat_id = ? AND parent_id = ? "
            "AND (expires_at = '' OR expires_at >= ?)",
            (chat_id, parent_id, day),
        )
        return {int(r["benefit_id"]) for r in rows}

    # ── 보조금24 sync runs ─────────────────────────────────────
    def record_sync_run(self, status: str, started_at: str = "", pages_fetched: int = 0, fetched_count: int = 0,
                        inserted_count: int = 0, updated_count: int = 0, error_message: str = "") -> int:
        cur = self._exec(
            "INSERT INTO silver_gov24_sync_runs (started_at, finished_at, status, pages_fetched, fetched_count, "
            "inserted_count, updated_count, error_message) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (started_at or _now(), _now(), str(status), int(pages_fetched), int(fetched_count),
             int(inserted_count), int(updated_count), str(error_message or "")[:500]),
        )
        return int(cur.lastrowid)

    def get_latest_sync_run(self) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM silver_gov24_sync_runs ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    # ── Notification events (스마트 알림 원장) ─────────────────
    def upsert_notification_event(self, event_key: str, chat_id: int, parent_id: int, benefit_id: int,
                                  event_type: str, title: str = "", body: str = "") -> bool:
        """Inserts a PENDING event. Returns False when (event_key, chat_id) already exists (멱등)."""
        etype = NotificationEventType(event_type).value
        cur = self._exec(
            "INSERT OR IGNORE INTO silver_notification_events (event_key, chat_id, parent_id, benefit_id, "
            "event_type, title, body, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)",
            (event_key, chat_id, parent_id, benefit_id, etype, str(title)[:200], str(body)[:500], _now()),
        )
        return cur.rowcount > 0

    def list_pending_events(self, chat_id: Optional[int] = None,
                            event_type: Optional[str] = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM silver_notification_events WHERE status = 'PENDING'", []
        if chat_id is not None:
            sql += " AND chat_id = ?"
            params.append(chat_id)
        if event_type is not None:
            sql += " AND event_type = ?"
            params.append(NotificationEventType(event_type).value)
        return [dict(r) for r in self._query(sql + " ORDER BY id", params)]

    def is_event_dispatched(self, event_key: str, chat_id: int) -> bool:
        return bool(self._query(
            "SELECT 1 FROM silver_notification_events WHERE event_key = ? AND chat_id = ? AND status = 'DISPATCHED'",
            (event_key, chat_id),
        ))

    def mark_event_dispatched(self, event_key: str, chat_id: int, parent_id: int = 0, benefit_id: int = 0,
                              event_type: str = NotificationEventType.MISSION_REMINDER.value,
                              title: str = "", body: str = "") -> None:
        """Marks (event_key, chat_id) DISPATCHED, creating the row for computed (non-stored) events."""
        self.upsert_notification_event(event_key, chat_id, parent_id, benefit_id, event_type, title, body)
        self._exec(
            "UPDATE silver_notification_events SET status = 'DISPATCHED', dispatched_at = ? "
            "WHERE event_key = ? AND chat_id = ?",
            (_now(), event_key, chat_id),
        )

    # ── Sessions (wizard draft + weekly opt-in) ───────────────
    def _ensure_session(self, chat_id: int) -> None:
        self._exec(
            "INSERT OR IGNORE INTO silver_sessions (chat_id, draft_json, weekly_opt_in, updated_at) VALUES (?, '{}', 1, ?)",
            (chat_id, _now()),
        )

    def get_draft(self, chat_id: int) -> dict[str, Any]:
        rows = self._query("SELECT draft_json FROM silver_sessions WHERE chat_id = ?", (chat_id,))
        if not rows:
            return {}
        try:
            return json.loads(rows[0]["draft_json"] or "{}")
        except json.JSONDecodeError:
            return {}

    def set_draft(self, chat_id: int, draft: dict[str, Any]) -> None:
        self._ensure_session(chat_id)
        self._exec(
            "UPDATE silver_sessions SET draft_json = ?, updated_at = ? WHERE chat_id = ?",
            (json.dumps(draft, ensure_ascii=False), _now(), chat_id),
        )

    def clear_draft(self, chat_id: int) -> None:
        self.set_draft(chat_id, {})

    def is_weekly_opt_in(self, chat_id: int) -> bool:
        rows = self._query("SELECT weekly_opt_in FROM silver_sessions WHERE chat_id = ?", (chat_id,))
        return bool(rows[0]["weekly_opt_in"]) if rows else True

    def set_weekly_opt_in(self, chat_id: int, on: bool) -> None:
        self._ensure_session(chat_id)
        self._exec(
            "UPDATE silver_sessions SET weekly_opt_in = ?, updated_at = ? WHERE chat_id = ?",
            (int(on), _now(), chat_id),
        )

    def list_weekly_chat_ids(self) -> list[int]:
        """Chats that registered at least one parent and did not opt out of the weekly briefing."""
        rows = self._query(
            "SELECT DISTINCT p.chat_id FROM silver_parents p "
            "LEFT JOIN silver_sessions s ON s.chat_id = p.chat_id "
            "WHERE COALESCE(s.weekly_opt_in, 1) = 1 ORDER BY p.chat_id"
        )
        # Platform SSOT: only ACTIVE users with an ACTIVE silver_bot subscription (no-op when standalone)
        with self._lock:
            platform_ids = _platform_active_subscriber_ids(self.db_path, ("silver_bot",), conn=self._conn)
        return [
            r["chat_id"] for r in rows
            if platform_ids is None or str(r["chat_id"]).strip() in platform_ids
        ]

    # ── Dispatch log (weekly briefing idempotency) ────────────
    def has_dispatched(self, dispatch_key: str, chat_id: int) -> bool:
        return bool(self._query(
            "SELECT 1 FROM silver_dispatch_log WHERE dispatch_key = ? AND chat_id = ? AND status = 'SUCCESS'",
            (dispatch_key, chat_id),
        ))

    def log_dispatch(self, dispatch_key: str, chat_id: int, status: str) -> None:
        self._exec(
            "INSERT INTO silver_dispatch_log (dispatch_key, chat_id, status, sent_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(dispatch_key, chat_id) DO UPDATE SET status = excluded.status, sent_at = excluded.sent_at",
            (dispatch_key, chat_id, status, _now()),
        )
