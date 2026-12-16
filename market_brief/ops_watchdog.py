"""24/7 read-only operations watchdog (admin-only Telegram alerts).

Audits delivery ledgers in `alerts.sqlite3` and the sibling bot sidecars (`chungyak_brief`, `kids_compass`,
`silver_care`, `yolo_brief`, `channel_hub`) strictly read-only (`?mode=ro` + `PRAGMA query_only=ON`), plus in-process worker /
scheduler liveness, and notifies ONE admin chat.

Invariants:
- Never triggers, retries or compensates a delivery (`_run_briefing_job()` is never called) — [PROD-LIVE].
- Only today's (KST) regular slots and the last `WINDOW_HOURS` of ledger rows are audited, so a restart never
  raises alarms for past dates.
- One admin recipient only (`PORTAL_ADMIN_CHAT_ID` -> `PORTAL_TELEGRAM_CHAT_ID` -> `TELEGRAM_CHAT_ID`); multi-ID
  values are rejected; no subscriber fallback.
- Network is blocked under pytest / `--demo` / `OPS_WATCHDOG_DRY_RUN`.
- State lives in `ops_watchdog_events` (dedupe_key): first notify once, then 6h cooldown; a failed send never
  stamps `last_notified_at`; a resolved incident that was notified gets exactly one recovery message.
- Daily audit digest (1x/day at >= 21:00 KST): stored directly as RESOLVED (`DAILY_AUDIT_DIGEST:<date>`) so it is
  never counted as an OPEN incident; a failed/blocked send is not recorded and is retried on the next tick.
- Channel hub rows count only `dispatch_mode = 'AUTO_LIVE'` (DEMO / DRY_RUN / ADMIN_PREVIEW never alarm).
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from market_brief.calendar_manager import MarketCalendar
from market_brief.storage.db import MarketBriefDatabase, _parse_utc_ts, classify_delivery_error

logger = logging.getLogger("ops_watchdog")
KST = ZoneInfo("Asia/Seoul")

WINDOW_HOURS = 24
COOLDOWN = timedelta(hours=6)
TICK_INTERVAL_SEC = 60.0
SCHEDULER_STALE_SEC = 120.0
MAX_NOTIFICATIONS_PER_TICK = 5
ROW_SCAN_LIMIT = 2000
DIGEST_ROW_SCAN_LIMIT = 20000
DAILY_DIGEST_HOUR_KST = 21
DAILY_DIGEST_KEY_PREFIX = "DAILY_AUDIT_DIGEST"

VISIBLE_LIMIT = 1800
HTML_LIMIT = 3500
TG_DIVIDER = "──────────────"

ADMIN_CHAT_ENV_KEYS = ("PORTAL_ADMIN_CHAT_ID", "PORTAL_TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_ID")
_CHAT_ID_RE = re.compile(r"^-?\d{1,20}$")

SIDECAR_FILES = ("chungyak_brief.sqlite3", "kids_compass.sqlite3", "silver_care.sqlite3", "yolo_brief.sqlite3",
                 "channel_hub.sqlite3")
KIDS_REGIONAL_STREAMS = ("WEEKEND", "DDAY_OPEN")


# ---------------------------------------------------------------------------------------------------------
# Ledger specs: (db_file or None for the main DB, table, status column, time column, FAILED values, UNKNOWN values)
# ---------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class LedgerSpec:
    label: str
    db_file: Optional[str]
    table: str
    status_col: str
    time_col: str
    failed_values: tuple[str, ...] = ("FAILED",)
    unknown_values: tuple[str, ...] = ("UNKNOWN",)
    sent_values: tuple[str, ...] = ("SENT",)
    # (column, value): when the column exists only matching rows are audited (e.g. channel hub AUTO_LIVE only).
    live_filter: Optional[tuple[str, str]] = None


LEDGERS: tuple[LedgerSpec, ...] = (
    LedgerSpec("정기 브리핑 잡", None, "delivery_jobs", "status", "started_at", sent_values=("SENT", "PARTIAL")),
    LedgerSpec("정기 브리핑 수신자", None, "delivery_job_recipients", "status", "updated_at"),
    LedgerSpec("시황 맞춤 감시", None, "market_watch_deliveries", "status", "updated_at"),
    LedgerSpec("여행 특가 감시", None, "travel_watch_deliveries", "status", "updated_at"),
    LedgerSpec("입시 맞춤 발송", None, "admission_dispatch_logs", "status", "dispatched_at",
               sent_values=("SENT", "SUCCESS")),
    LedgerSpec("청약 발송", "chungyak_brief.sqlite3", "chungyak_deliveries", "status", "updated_at"),
    LedgerSpec("자녀 알림", "kids_compass.sqlite3", "kids_notification_deliveries", "status", "delivered_at"),
    LedgerSpec("실버 발송", "silver_care.sqlite3", "silver_dispatch_log", "status", "sent_at"),
    LedgerSpec("여가 발송", "yolo_brief.sqlite3", "yolo_dispatch_logs", "sent_status", "sent_at"),
    LedgerSpec("채널 허브 발행", "channel_hub.sqlite3", "channel_deliveries", "status", "updated_at",
               live_filter=("dispatch_mode", "AUTO_LIVE")),
)


@dataclass
class Incident:
    dedupe_key: str
    title: str
    detail: str
    count: int = 1
    evidence: dict[str, Any] = field(default_factory=dict)
    scope_date: Optional[str] = None  # KST date for day-scoped incidents (expire silently on day change)

    @property
    def fingerprint(self) -> str:
        raw = json.dumps(self.evidence, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------------------------------------
# Read-only DB helpers
# ---------------------------------------------------------------------------------------------------------
def _is_memory(path: str) -> bool:
    p = str(path or "").strip()
    return p == ":memory:" or p.startswith("file::memory:")


def open_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """`?mode=ro` + `query_only` connection; never creates the file. Missing/unreadable -> None."""
    try:
        if not path.is_file():
            return None
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
    except (sqlite3.Error, OSError, ValueError):
        return None
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    except sqlite3.Error:
        conn.close()
        return None


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    # `table` is always an internal constant from LEDGERS (never user input).
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _kst_date_of(value: Any) -> Optional[date]:
    dt = _parse_utc_ts(value)
    return dt.astimezone(KST).date() if dt else None


def _utc_text(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _live_clause(spec: LedgerSpec, cols: set[str]) -> tuple[str, tuple[str, ...]]:
    """` AND <col> = ?` when the spec has a live filter and the column exists (internal constants only)."""
    if spec.live_filter is None or spec.live_filter[0] not in cols:
        return "", ()
    col, value = spec.live_filter
    return f" AND UPPER({col}) = ?", (value.upper(),)


# ---------------------------------------------------------------------------------------------------------
# Admin notifier
# ---------------------------------------------------------------------------------------------------------
def resolve_admin_chat_id(env: Optional[dict[str, str]] = None) -> Optional[str]:
    """First configured key wins. A multi-ID / malformed value is rejected (None) — never falls through to a
    broader audience and never to subscribers."""
    source = os.environ if env is None else env
    for key in ADMIN_CHAT_ENV_KEYS:
        raw = str(source.get(key, "") or "").strip().strip('"').strip("'")
        if not raw:
            continue
        if _CHAT_ID_RE.match(raw):
            return raw
        logger.warning(f"[OpsWatchdog] {key} rejected (single numeric chat id required)")
        return None
    return None


def network_blocked() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") is not None or "pytest" in sys.modules:
        return True
    if "--demo" in sys.argv:
        return True
    return os.environ.get("OPS_WATCHDOG_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on")


def fit_message(title: str, lines: list[str], max_lines: int = 8) -> str:
    """Fixed slim template: escaped bold title + divider + bullet lines, each line capped at a fixed width.
    Guarantees visible <= 1800 and HTML <= 3500 chars ([TG-01]/[TG-02])."""
    per_line = 160
    safe_title = html.escape(str(title)[:80], quote=True)
    body: list[str] = []
    for raw in lines[:max_lines]:
        text = str(raw).replace("\n", " ").strip()
        if len(text) > per_line:
            text = text[: per_line - 1] + "…"
        body.append(f"• {html.escape(text, quote=True)}")
    msg = f"<b>{safe_title}</b>\n{TG_DIVIDER}\n" + "\n".join(body)
    # Defensive hard bound (unreachable with the fixed caps above, kept as an invariant guard).
    while (len(msg) > HTML_LIMIT or len(visible_text(msg)) > VISIBLE_LIMIT) and body:
        body.pop()
        msg = f"<b>{safe_title}</b>\n{TG_DIVIDER}\n" + "\n".join(body)
    return msg


def visible_text(msg: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", msg))


class AdminTelegramNotifier:
    """Single-admin sender. Returns True only on a confirmed Telegram `ok`."""

    def __init__(
        self,
        token_provider: Callable[[], str],
        chat_id_provider: Callable[[], Optional[str]] = resolve_admin_chat_id,
        transport: Optional[Callable[[str, dict[str, Any]], bool]] = None,
    ):
        self.token_provider = token_provider
        self.chat_id_provider = chat_id_provider
        self.transport = transport
        self.sent: list[dict[str, str]] = []  # last messages (observability / tests)

    def send(self, text: str) -> bool:
        chat_id = self.chat_id_provider()
        if not chat_id:
            return False
        token = ""
        try:
            token = (self.token_provider() or "").strip()
        except Exception:
            token = ""
        if not token:
            return False
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        if self.transport is not None:
            ok = bool(self.transport(token, payload))
        elif network_blocked():
            return False
        else:
            ok = self._post(token, payload)
        if ok:
            self.sent.append({"chat_id": chat_id, "text": text})
            del self.sent[:-20]
        return ok

    @staticmethod
    def _post(token: str, payload: dict[str, Any]) -> bool:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"User-Agent": "MarketBriefOpsWatchdog"})
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                body = json.loads(res.read().decode("utf-8"))
                return bool(body.get("ok"))
        except urllib.error.HTTPError as exc:  # 429 / 4xx: no retry here, next tick re-evaluates cooldown
            logger.warning(f"[OpsWatchdog] admin alert HTTP {exc.code}")
            return False
        except Exception as exc:  # timeout -> treated as not-notified (admin-only, duplicate is acceptable)
            logger.warning(f"[OpsWatchdog] admin alert failed: {type(exc).__name__}")
            return False


# ---------------------------------------------------------------------------------------------------------
# Watchdog engine
# ---------------------------------------------------------------------------------------------------------
class OpsWatchdog:
    def __init__(
        self,
        db: MarketBriefDatabase,
        notifier: Optional[AdminTelegramNotifier] = None,
        calendar: Optional[MarketCalendar] = None,
        scheduler_status_provider: Optional[Callable[[], dict[str, Any]]] = None,
        worker_status_provider: Optional[Callable[[], dict[str, dict[str, Any]]]] = None,
        window_hours: int = WINDOW_HOURS,
        daily_digest_hour_kst: int = DAILY_DIGEST_HOUR_KST,
    ):
        self.db = db
        self.notifier = notifier
        self.calendar = calendar or MarketCalendar()
        self.scheduler_status_provider = scheduler_status_provider
        self.worker_status_provider = worker_status_provider
        self.window_hours = window_hours
        self.last_run_kst: Optional[str] = None
        self.last_result: dict[str, Any] = {}
        self.daily_digest_hour_kst = daily_digest_hour_kst
        self.last_daily_digest_date: Optional[str] = None

    # -------------------------- connections --------------------------
    def _main_db_path(self) -> Optional[Path]:
        if _is_memory(self.db.db_path):
            return None
        return Path(self.db.db_path)

    def _open(self, db_file: Optional[str]) -> Optional[sqlite3.Connection]:
        main = self._main_db_path()
        if main is None:
            return None
        return open_readonly(main if db_file is None else main.resolve().with_name(db_file))

    # -------------------------- detection --------------------------
    def detect(self, now: datetime) -> list[Incident]:
        now_kst = now.astimezone(KST)
        since = now_kst - timedelta(hours=self.window_hours)
        incidents: list[Incident] = []
        sched = self._scheduler_status()
        incidents += self._detect_missing_regular(now_kst, sched)
        conns: dict[Optional[str], Optional[sqlite3.Connection]] = {}
        try:
            for spec in LEDGERS:
                if spec.db_file not in conns:
                    conns[spec.db_file] = self._open(spec.db_file)
                conn = conns[spec.db_file]
                if conn is None:
                    continue
                try:
                    incidents += self._detect_ledger_status(conn, spec, since)
                except sqlite3.Error as exc:
                    logger.warning(f"[OpsWatchdog] {spec.table} scan skipped: {exc}")
            main = conns.get(None)
            if main is not None:
                incidents += self._safe(self._detect_regular_duplicates, main, since)
                incidents += self._safe(self._detect_travel_anomalies, main, since)
                incidents += self._safe(self._detect_admission_anomalies, main, since)
            for db_file, fn in (("kids_compass.sqlite3", self._detect_kids_anomalies),
                                ("silver_care.sqlite3", self._detect_silver_anomalies),
                                ("yolo_brief.sqlite3", self._detect_yolo_anomalies)):
                side = conns.get(db_file)
                if side is not None:
                    incidents += self._safe(fn, side, since)
            chungyak = conns.get("chungyak_brief.sqlite3")
            if chungyak is not None:
                incidents += self._safe(self._detect_chungyak_anomalies, chungyak, since)
        finally:
            for c in conns.values():
                if c is not None:
                    c.close()
        incidents += self._detect_runtime(sched)
        return incidents

    @staticmethod
    def _safe(fn: Callable[[sqlite3.Connection, datetime], list[Incident]], conn: sqlite3.Connection,
              since: datetime) -> list[Incident]:
        try:
            return fn(conn, since)
        except sqlite3.Error as exc:
            logger.warning(f"[OpsWatchdog] {fn.__name__} skipped: {exc}")
            return []

    def _scheduler_status(self) -> Optional[dict[str, Any]]:
        if self.scheduler_status_provider is None:
            return None
        try:
            return self.scheduler_status_provider() or {}
        except Exception as exc:
            return {"_error": str(exc)}

    def _detect_missing_regular(self, now_kst: datetime, sched: Optional[dict[str, Any]]) -> list[Incident]:
        today = now_kst.date()
        if sched is not None and sched.get("is_enabled") is False:
            return []  # scheduler deliberately disabled -> no missing-slot alarm
        if not self.calendar.is_trading_day("KR", today):
            return []
        conn = self._open(None)
        if conn is None:
            return []
        out: list[Incident] = []
        try:
            if not _table_exists(conn, "delivery_jobs"):
                return []
            for kind in ("morning", "closing"):
                _start, window_end, cutoff = self.calendar.get_regular_briefing_window(kind, today)
                if now_kst.time() < window_end:
                    continue
                batch_key = f"REGULAR:{today.isoformat()}:{kind}"
                rows = conn.execute(
                    "SELECT status FROM delivery_jobs WHERE batch_key = ?", (batch_key,)
                ).fetchall()
                statuses = [str(r["status"]).upper() for r in rows]
                if any(s in ("SENT", "PARTIAL") for s in statuses):
                    continue
                if "PENDING" in statuses and now_kst.time() <= cutoff:
                    continue  # lease acquired in-window, delivery still in flight

                out.append(Incident(
                    dedupe_key=f"MISSING_REGULAR_BRIEFING:{today.isoformat()}:{kind}",
                    title="정기 브리핑 누락",
                    detail=f"{'아침' if kind == 'morning' else '마감'} 브리핑 {window_end.strftime('%H:%M')} 경과 · 성공 잡 없음",
                    count=1,
                    evidence={"batch_key": batch_key, "job_statuses": statuses},
                    scope_date=today.isoformat(),
                ))
        except sqlite3.Error as exc:
            logger.warning(f"[OpsWatchdog] missing-regular check skipped: {exc}")
        finally:
            conn.close()
        return out

    def _recent_rows(self, conn: sqlite3.Connection, sql: str, params: tuple, time_key: str,
                     since: datetime) -> list[sqlite3.Row]:
        rows = conn.execute(sql + f" LIMIT {ROW_SCAN_LIMIT}", params).fetchall()
        out = []
        for r in rows:
            ts = _parse_utc_ts(r[time_key])
            if ts is not None and ts >= since.astimezone(timezone.utc):
                out.append(r)
        return out

    def _detect_ledger_status(self, conn: sqlite3.Connection, spec: LedgerSpec, since: datetime) -> list[Incident]:
        if not _table_exists(conn, spec.table):
            return []
        cols = _columns(conn, spec.table)
        if spec.status_col not in cols or spec.time_col not in cols:
            return []
        has_error = "error_detail" in cols
        select_err = ", error_detail" if has_error else ""
        values = spec.failed_values + spec.unknown_values
        marks = ",".join("?" for _ in values)
        live_sql, live_params = _live_clause(spec, cols)
        rows = self._recent_rows(
            conn,
            f"SELECT UPPER({spec.status_col}) AS st, {spec.time_col} AS ts{select_err} FROM {spec.table} "
            f"WHERE UPPER({spec.status_col}) IN ({marks}){live_sql} ORDER BY {spec.time_col} DESC",
            values + live_params, "ts", since,
        )
        failed, unknown = [], []
        for r in rows:
            if r["st"] in spec.unknown_values:
                unknown.append(r)
            elif r["st"] in spec.failed_values:
                # Recipient-level blocks (user blocked the bot) are user choice, not an ops incident.
                if spec.table == "delivery_job_recipients" and has_error and \
                        classify_delivery_error("FAILED", r["error_detail"]) == "BOT_BLOCKED":
                    continue
                failed.append(r)
        out = []
        for kind, bucket, title in (("DELIVERY_FAILED", failed, "발송 실패"), ("DELIVERY_UNKNOWN", unknown, "전달 미확인")):
            if not bucket:
                continue
            out.append(Incident(
                dedupe_key=f"{kind}:{spec.table}",
                title=f"{title} · {spec.label}",
                detail=f"최근 {self.window_hours}h {len(bucket)}건 (최근 {str(bucket[0]['ts'])[:19]})",
                count=len(bucket),
                evidence={"table": spec.table, "count": len(bucket), "latest": str(bucket[0]["ts"])},
            ))
        return out

    def _detect_regular_duplicates(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        if not _table_exists(conn, "delivery_jobs"):
            return []
        cols = _columns(conn, "delivery_jobs")
        forced_filter = " AND COALESCE(is_forced, 0) = 0" if "is_forced" in cols else ""
        rows = conn.execute(
            "SELECT batch_key, COUNT(*) AS cnt, MAX(started_at) AS ts FROM delivery_jobs "
            "WHERE status IN ('SENT','PARTIAL') AND batch_key LIKE 'REGULAR:%'" + forced_filter +
            " GROUP BY batch_key HAVING cnt > 1"
        ).fetchall()
        dups = [r for r in rows if (_parse_utc_ts(r["ts"]) or datetime.min.replace(tzinfo=timezone.utc))
                >= since.astimezone(timezone.utc)]
        if not dups:
            return []
        keys = sorted(str(r["batch_key"]) for r in dups)
        return [Incident(
            dedupe_key="DUPLICATE_SENT:delivery_jobs",
            title="중복 발송 · 정기 브리핑",
            detail=f"동일 슬롯 중복 성공 {len(dups)}건 ({keys[0]})",
            count=len(dups),
            evidence={"batch_keys": keys[:10]},
        )]

    def _detect_travel_anomalies(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        if not _table_exists(conn, "travel_watch_deliveries"):
            return []
        cols = _columns(conn, "travel_watch_deliveries")
        kind_col = "delivery_kind" if "delivery_kind" in cols else "'DROP'"
        has_watches = _table_exists(conn, "travel_price_watches")
        join = (" LEFT JOIN travel_price_watches w ON w.watch_id = d.watch_id" if has_watches else "")
        target = "w.target_price_krw" if has_watches else "NULL"
        rows = self._recent_rows(
            conn,
            f"SELECT d.delivery_key, d.chat_id, d.dest_code, d.dep_date, d.ret_date, d.price_krw, "
            f"{kind_col} AS kind, {target} AS target_price, d.created_at AS ts "
            f"FROM travel_watch_deliveries d{join} WHERE UPPER(d.status) = 'SENT' ORDER BY d.created_at DESC",
            (), "ts", since,
        )
        past, over, seen, dup = [], [], {}, []
        for r in rows:
            sent_date = _kst_date_of(r["ts"])
            dep = str(r["dep_date"] or "")[:10]
            if sent_date and dep and dep < sent_date.isoformat():
                past.append(r)
            if str(r["kind"] or "DROP").upper() == "DROP" and r["target_price"] is not None:
                try:
                    if int(r["price_krw"]) > int(r["target_price"]):
                        over.append(r)
                except (TypeError, ValueError):
                    pass
            slot = (r["chat_id"], r["dest_code"], r["dep_date"], r["ret_date"], r["price_krw"],
                    str(r["kind"]), sent_date)
            seen[slot] = seen.get(slot, 0) + 1
            if seen[slot] == 2:
                dup.append(slot)
        out = []
        if past:
            out.append(Incident("TRAVEL_PAST_DEPARTURE:travel_watch_deliveries", "과거 출발일 발송 · 여행",
                                f"출발일이 발송일 이전인 SENT {len(past)}건 ({past[0]['dest_code']} {past[0]['dep_date']})",
                                len(past), {"keys": sorted(str(r["delivery_key"]) for r in past)[:10]}))
        if over:
            out.append(Incident("TRAVEL_DROP_ABOVE_TARGET:travel_watch_deliveries", "목표가 초과 특가 발송 · 여행",
                                f"DROP 가격 > 목표가 SENT {len(over)}건 ({over[0]['dest_code']})",
                                len(over), {"keys": sorted(str(r["delivery_key"]) for r in over)[:10]}))
        if dup:
            out.append(Incident("DUPLICATE_SENT:travel_watch_deliveries", "중복 발송 · 여행",
                                f"동일 운임·동일일 중복 SENT {len(dup)}건 ({dup[0][1]} {dup[0][2]})",
                                len(dup), {"slots": [list(map(str, s)) for s in dup[:10]]}))
        return out

    def _detect_chungyak_anomalies(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        if not _table_exists(conn, "chungyak_deliveries"):
            return []
        has_notices = _table_exists(conn, "chungyak_notices")
        ncols = _columns(conn, "chungyak_notices") if has_notices else set()
        sample = "n.is_sample" if "is_sample" in ncols else "0"
        rend = "n.receipt_end" if "receipt_end" in ncols else "NULL"
        join = " LEFT JOIN chungyak_notices n ON n.notice_key = d.notice_key" if has_notices else ""
        rows = self._recent_rows(
            conn,
            f"SELECT d.delivery_key, d.chat_id, d.notice_key, d.channel_type, d.content_hash, "
            f"{sample} AS is_sample, {rend} AS receipt_end, d.updated_at AS ts "
            f"FROM chungyak_deliveries d{join} WHERE UPPER(d.status) = 'SENT' ORDER BY d.updated_at DESC",
            (), "ts", since,
        )
        samples, expired, seen, dup = [], [], {}, []
        for r in rows:
            if r["is_sample"] not in (None, 0, "0"):
                samples.append(r)
            sent_date = _kst_date_of(r["ts"])
            rend_txt = str(r["receipt_end"] or "")[:10]
            if sent_date and re.match(r"^\d{4}-\d{2}-\d{2}$", rend_txt) and rend_txt < sent_date.isoformat():
                expired.append(r)
            slot = (r["chat_id"], r["notice_key"], r["channel_type"], r["content_hash"])
            seen[slot] = seen.get(slot, 0) + 1
            if seen[slot] == 2:
                dup.append(slot)
        out = []
        if samples:
            out.append(Incident("CHUNGYAK_SAMPLE_SENT:chungyak_deliveries", "샘플 공고 발송 · 청약",
                                f"is_sample 공고 SENT {len(samples)}건", len(samples),
                                {"keys": sorted(str(r["delivery_key"]) for r in samples)[:10]}))
        if expired:
            out.append(Incident("CHUNGYAK_EXPIRED_SENT:chungyak_deliveries", "접수마감 공고 발송 · 청약",
                                f"접수 종료일 경과 공고 SENT {len(expired)}건 ({expired[0]['receipt_end']})",
                                len(expired), {"keys": sorted(str(r["delivery_key"]) for r in expired)[:10]}))
        if dup:
            out.append(Incident("DUPLICATE_SENT:chungyak_deliveries", "중복 발송 · 청약",
                                f"동일 공고·동일 내용 중복 SENT {len(dup)}건", len(dup),
                                {"slots": [list(map(str, s)) for s in dup[:10]]}))
        return out

    def _detect_duplicate_sent(self, conn: sqlite3.Connection, since: datetime, *, table: str, status_col: str,
                               time_col: str, key_cols: tuple[str, ...], sent_values: tuple[str, ...],
                               label: str) -> list[Incident]:
        """Same recipient + same dispatch key confirmed SENT more than once within the window."""
        if not _table_exists(conn, table):
            return []
        cols = _columns(conn, table)
        if not {status_col, time_col, *key_cols} <= cols:
            return []
        marks = ",".join("?" for _ in sent_values)
        key_sql = ", ".join(f"CAST({c} AS TEXT) AS k{i}" for i, c in enumerate(key_cols))
        rows = self._recent_rows(
            conn,
            f"SELECT {key_sql}, {time_col} AS ts FROM {table} WHERE UPPER({status_col}) IN ({marks}) "
            f"ORDER BY {time_col} DESC",
            tuple(v.upper() for v in sent_values), "ts", since,
        )
        seen: dict[tuple, int] = {}
        dup: list[tuple] = []
        for r in rows:
            slot = tuple(str(r[f"k{i}"]) for i in range(len(key_cols)))
            seen[slot] = seen.get(slot, 0) + 1
            if seen[slot] == 2:
                dup.append(slot)
        if not dup:
            return []
        return [Incident(f"DUPLICATE_SENT:{table}", f"중복 발송 · {label}",
                         f"동일 수신자·동일 발송키 중복 SENT {len(dup)}건 ({' / '.join(dup[0])[:60]})",
                         len(dup), {"table": table, "slots": [list(s) for s in sorted(dup)[:10]]})]

    def _detect_admission_anomalies(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        return self._detect_duplicate_sent(
            conn, since, table="admission_dispatch_logs", status_col="status", time_col="dispatched_at",
            key_cols=("chat_id", "briefing_id"), sent_values=("SENT", "SUCCESS"), label="입시")

    def _detect_silver_anomalies(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        return self._detect_duplicate_sent(
            conn, since, table="silver_dispatch_log", status_col="status", time_col="sent_at",
            key_cols=("chat_id", "dispatch_key"), sent_values=("SENT",), label="실버")

    def _detect_yolo_anomalies(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        return self._detect_duplicate_sent(
            conn, since, table="yolo_dispatch_logs", status_col="sent_status", time_col="sent_at",
            key_cols=("chat_id", "week_key", "dispatch_type"), sent_values=("SENT",), label="여가")

    def _detect_kids_anomalies(self, conn: sqlite3.Connection, since: datetime) -> list[Incident]:
        out = self._detect_duplicate_sent(
            conn, since, table="kids_notification_deliveries", status_col="status", time_col="delivered_at",
            key_cols=("telegram_user_id", "dispatch_key"), sent_values=("SENT",), label="자녀")
        table = "kids_notification_deliveries"
        if not _table_exists(conn, table):
            return out
        if not {"telegram_user_id", "dispatch_key", "status", "delivered_at"} <= _columns(conn, table):
            return out
        users = next((t for t in ("kids_users", "kids_user_profiles")
                      if _table_exists(conn, t) and {"telegram_user_id", "default_region"} <= _columns(conn, t)), None)
        if users is None:
            return out
        rows = self._recent_rows(
            conn,
            f"SELECT d.telegram_user_id AS uid, d.dispatch_key, d.delivered_at AS ts FROM {table} d "
            f"JOIN {users} u ON CAST(u.telegram_user_id AS TEXT) = CAST(d.telegram_user_id AS TEXT) "
            f"WHERE UPPER(d.status) = 'SENT' AND TRIM(COALESCE(u.default_region, '')) = '' "
            f"ORDER BY d.delivered_at DESC",
            (), "ts", since,
        )
        token_re = re.compile(r"(?:^|[^A-Z])(" + "|".join(KIDS_REGIONAL_STREAMS) + r")(?:$|[^A-Z])")
        bad = [r for r in rows if token_re.search(str(r["dispatch_key"] or "").upper())]
        if bad:
            out.append(Incident(
                "KIDS_UNSET_REGION_SENT:kids_notification_deliveries", "지역 미설정 사용자 지역 알림 발송 · 자녀",
                f"default_region 미설정 사용자에게 지역 스트림 SENT {len(bad)}건 ({str(bad[0]['dispatch_key'])[:40]})",
                len(bad),
                {"slots": sorted([str(r["uid"]), str(r["dispatch_key"])] for r in bad)[:10]},
            ))
        return out

    def _detect_runtime(self, sched: Optional[dict[str, Any]]) -> list[Incident]:
        out: list[Incident] = []
        if self.worker_status_provider is not None:
            try:
                statuses = self.worker_status_provider() or {}
            except Exception:
                statuses = {}
            failed = sorted(bid for bid, st in statuses.items() if not (st or {}).get("worker_running"))
            for bid in failed:
                out.append(Incident(f"WORKER_DEAD:{bid}", "봇 워커 중단", f"{bid} 폴링 워커가 종료됨",
                                    1, {"bot_id": bid}))
        if sched is not None and sched.get("is_running"):
            if sched.get("has_crashed"):
                out.append(Incident("SCHEDULER_CRASHED", "브리핑 스케줄러 장애",
                                    f"has_crashed · {str(sched.get('last_error') or '')[:80]}", 1, {"crashed": True}))
            if sched.get("task_alive") is False:
                out.append(Incident("SCHEDULER_TASK_DEAD", "브리핑 스케줄러 태스크 종료",
                                    "메인 루프 태스크가 살아있지 않음", 1, {"task_alive": False}))
            age = sched.get("last_tick_age_sec")
            if isinstance(age, (int, float)) and age > SCHEDULER_STALE_SEC:
                out.append(Incident("SCHEDULER_STALE", "브리핑 스케줄러 지연",
                                    f"마지막 tick {int(age)}초 전 (> {int(SCHEDULER_STALE_SEC)}초)", 1,
                                    {"stale": True}))
        return out

    # -------------------------- daily audit digest --------------------------
    def _today_counts(self, conn: sqlite3.Connection, spec: LedgerSpec, today: date) -> Optional[dict[str, int]]:
        if not _table_exists(conn, spec.table):
            return None
        cols = _columns(conn, spec.table)
        if spec.status_col not in cols or spec.time_col not in cols:
            return None
        values = tuple(v.upper() for v in spec.sent_values + spec.failed_values + spec.unknown_values)
        marks = ",".join("?" for _ in values)
        live_sql, live_params = _live_clause(spec, cols)
        rows = conn.execute(
            f"SELECT UPPER({spec.status_col}) AS st, {spec.time_col} AS ts FROM {spec.table} "
            f"WHERE UPPER({spec.status_col}) IN ({marks}){live_sql} ORDER BY {spec.time_col} DESC "
            f"LIMIT {DIGEST_ROW_SCAN_LIMIT}",
            values + live_params,
        ).fetchall()
        counts = {"sent": 0, "failed": 0, "unknown": 0}
        for r in rows:
            if _kst_date_of(r["ts"]) != today:
                continue
            if r["st"] in spec.sent_values:
                counts["sent"] += 1
            elif r["st"] in spec.failed_values:
                counts["failed"] += 1
            elif r["st"] in spec.unknown_values:
                counts["unknown"] += 1
        return counts

    def collect_daily_counts(self, now_kst: datetime) -> dict[str, dict[str, int]]:
        """Read-only per-ledger SENT/FAILED/UNKNOWN counts for today's KST date. Missing DB/table -> omitted."""
        today = now_kst.astimezone(KST).date()
        out: dict[str, dict[str, int]] = {}
        conns: dict[Optional[str], Optional[sqlite3.Connection]] = {}
        try:
            for spec in LEDGERS:
                if spec.db_file not in conns:
                    conns[spec.db_file] = self._open(spec.db_file)
                conn = conns[spec.db_file]
                if conn is None:
                    continue
                try:
                    counts = self._today_counts(conn, spec, today)
                except sqlite3.Error as exc:
                    logger.warning(f"[OpsWatchdog] digest {spec.table} skipped: {exc}")
                    continue
                if counts is not None:
                    out[spec.label] = counts
        finally:
            for c in conns.values():
                if c is not None:
                    c.close()
        return out

    def build_daily_audit_digest(self, now_kst: datetime) -> str:
        now_kst = now_kst.astimezone(KST)
        counts = self.collect_daily_counts(now_kst)
        open_count = len(self.db.list_open_watchdog_events())
        tot = {k: sum(c[k] for c in counts.values()) for k in ("sent", "failed", "unknown")}
        lines = [
            f"{now_kst.date().isoformat()} KST · 열린 경보 {open_count}건",
            f"합계 성공 {tot['sent']} · 실패 {tot['failed']} · 미확인 {tot['unknown']}",
        ]
        if not counts:
            lines.append("집계 가능한 발송 원장 없음")
        for label, c in counts.items():
            lines.append(f"{label}: 성공 {c['sent']} · 실패 {c['failed']} · 미확인 {c['unknown']}")
        lines.append("읽기 전용 집계 · 자동 재발송 없음")
        return fit_message("📊 [운영 일일 점검] 발송 원장 요약", lines, max_lines=len(LEDGERS) + 4)

    def _maybe_send_daily_digest(self, now: datetime) -> Optional[str]:
        """Returns 'sent' / 'already_sent' / 'send_failed' / None (not due / no notifier)."""
        now_kst = now.astimezone(KST)
        if now_kst.hour < self.daily_digest_hour_kst or self.notifier is None:
            return None
        today_txt = now_kst.date().isoformat()
        key = f"{DAILY_DIGEST_KEY_PREFIX}:{today_txt}"
        if self.last_daily_digest_date == today_txt or self.db.get_watchdog_event(key) is not None:
            self.last_daily_digest_date = today_txt
            return "already_sent"
        msg = self.build_daily_audit_digest(now_kst)
        if not self.notifier.send(msg):
            return "send_failed"  # nothing recorded -> retried on a later tick today
        self.db.record_watchdog_digest_sent(
            key, json.dumps({"title": "운영 일일 점검", "kind": "DAILY_AUDIT_DIGEST", "scope_date": today_txt},
                            ensure_ascii=False), _utc_text(now))
        self.last_daily_digest_date = today_txt
        return "sent"

    # -------------------------- state machine + notify --------------------------
    def run_once(self, now: Optional[datetime] = None) -> dict[str, Any]:
        now = (now or datetime.now(KST)).astimezone(KST)
        now_txt = _utc_text(now)
        incidents = self.detect(now)
        active_keys = {i.dedupe_key for i in incidents}
        notified, recovered, suppressed, send_failed = [], [], [], []
        budget = MAX_NOTIFICATIONS_PER_TICK

        for inc in incidents:
            row = self.db.record_watchdog_event_seen(
                inc.dedupe_key, inc.fingerprint,
                json.dumps({"title": inc.title, "detail": inc.detail, "count": inc.count,
                            "scope_date": inc.scope_date, **inc.evidence}, ensure_ascii=False, default=str),
                now_txt,
            )
            last = _parse_utc_ts(row.get("last_notified_at"))
            if last is not None and now.astimezone(timezone.utc) - last < COOLDOWN:
                suppressed.append(inc.dedupe_key)
                continue
            if budget <= 0 or self.notifier is None:
                send_failed.append(inc.dedupe_key)
                continue
            budget -= 1
            msg = fit_message(f"🚨 [운영 경보] {inc.title}", [
                inc.detail,
                f"키: {inc.dedupe_key}",
                f"발생 {int(row.get('occurrence_count') or 1)}회 · 최초 {str(row.get('first_seen_at') or '')[:16]} UTC",
                "자동 재발송 없음 · 관리자 콘솔에서 확인",
            ])
            if self.notifier.send(msg):
                self.db.mark_watchdog_event_notified(inc.dedupe_key, now_txt)
                notified.append(inc.dedupe_key)
            else:
                send_failed.append(inc.dedupe_key)

        today_txt = now.date().isoformat()
        for ev in self.db.list_open_watchdog_events():
            key = ev["dedupe_key"]
            if key in active_keys:
                continue
            scope_date = None
            try:
                scope_date = (json.loads(ev.get("evidence_json") or "{}") or {}).get("scope_date")
            except (TypeError, ValueError):
                scope_date = None
            if scope_date and scope_date != today_txt:
                self.db.resolve_watchdog_event(key, now_txt, state="EXPIRED")
                continue
            if not ev.get("last_notified_at"):
                self.db.resolve_watchdog_event(key, now_txt)
                continue
            if self.notifier is None or budget <= 0:
                continue
            budget -= 1
            msg = fit_message("✅ [운영 복구] 경보 해소", [
                f"키: {key}",
                f"해소 확인 {now.strftime('%Y-%m-%d %H:%M')} KST",
            ])
            if self.notifier.send(msg):
                self.db.resolve_watchdog_event(key, now_txt)
                recovered.append(key)

        daily_digest = self._maybe_send_daily_digest(now)

        result = {
            "checked_at_kst": now.strftime("%Y-%m-%d %H:%M:%S"),
            "active": sorted(active_keys),
            "notified": notified,
            "recovered": recovered,
            "suppressed": suppressed,
            "pending_notify": send_failed,
            "daily_digest": daily_digest,
        }
        self.last_run_kst = result["checked_at_kst"]
        self.last_result = result
        return result

    def get_status(self) -> dict[str, Any]:
        return {
            "last_run_kst": self.last_run_kst,
            "last_result": self.last_result,
            "admin_chat_configured": resolve_admin_chat_id() is not None,
            "network_blocked": network_blocked(),
            "cooldown_hours": int(COOLDOWN.total_seconds() // 3600),
            "window_hours": self.window_hours,
            "daily_digest_hour_kst": self.daily_digest_hour_kst,
            "last_daily_digest_date": self.last_daily_digest_date,
        }


class OpsWatchdogRunner:
    """Separate asyncio loop (default 60s). Never touches the briefing scheduler's delivery path."""

    def __init__(self, watchdog: OpsWatchdog, interval: float = TICK_INTERVAL_SEC):
        self.watchdog = watchdog
        self.interval = interval
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    @staticmethod
    def is_enabled() -> bool:
        return os.environ.get("ENABLE_OPS_WATCHDOG", "true").strip().lower() in ("1", "true", "yes", "on")

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="ops_watchdog_loop")

    async def stop(self, timeout: float = 5.0) -> None:
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            self._task.cancel()
        self._task = None

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.watchdog.run_once)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"[OpsWatchdog] tick error: {exc}", exc_info=True)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
                break
            except asyncio.TimeoutError:
                continue
