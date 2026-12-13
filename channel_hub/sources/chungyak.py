"""`chungyak_ch` strict-live source: `chungyak_brief.sqlite3` (opened READ-ONLY) -> new-notice and D-1 items.

- Samples are excluded twice: SQL `is_sample = 0` AND a row-level `is_sample != 0 -> continue` guard.
- Separate item namespaces: `new:<notice_key>` (recently first-seen open notices) and `d1:<notice_key>`
  (receipt starts or ends tomorrow, KST).
- Missing DB / table -> `SKIPPED` cleanly. The source DB is never written (no schema init, `mode=ro`).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

from channel_hub.formatters import format_chungyak_channel_post, stable_hash
from channel_hub.models import KST
from channel_hub.storage import ChannelHubDatabase, kst_iso
from channel_hub.telegram import validate_channel_html

CHANNEL_KEY = "chungyak_ch"
SOURCE_KIND = "CHUNGYAK_DB"
DEFAULT_NEW_SINCE_HOURS = 72
_HASH_FIELDS = ("house_name", "region_sido", "region_sigungu", "house_type", "supply_households",
                "receipt_start", "receipt_end", "winner_date")


def _now(now_kst: datetime | None) -> datetime:
    if now_kst is None:
        return datetime.now(KST)
    return now_kst if now_kst.tzinfo is not None else now_kst.replace(tzinfo=KST)


def new_slug(notice_key: str) -> str:
    return f"n_{hashlib.sha1(notice_key.encode('utf-8')).hexdigest()[:12]}"


def d1_slug(notice_key: str) -> str:
    return f"d1_{hashlib.sha1(notice_key.encode('utf-8')).hexdigest()[:11]}"


def _open_read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _query(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def load_live_notices(db_path: str | Path, *, now_kst: datetime, max_items: int,
                      new_since_hours: int = DEFAULT_NEW_SINCE_HOURS) -> tuple[list[dict], list[dict]] | None:
    """Return (new_rows, d1_rows) or None when the DB/table is unavailable. Every query enforces is_sample = 0."""
    path = Path(db_path)
    if not path.is_file():
        return None
    now = _now(now_kst)
    today = now.astimezone(KST).date()
    tomorrow = (today + timedelta(days=1)).isoformat()
    since_utc = (now.astimezone(timezone.utc) - timedelta(hours=max(1, int(new_since_hours)))).strftime(
        "%Y-%m-%d %H:%M:%S")
    limit = max(1, int(max_items))
    try:
        conn = _open_read_only(path)
    except sqlite3.Error:
        return None
    try:
        new_rows = _query(
            conn,
            "SELECT * FROM chungyak_notices WHERE is_sample = 0 "
            "AND (receipt_end IS NULL OR receipt_end >= ?) AND first_seen_at >= ? "
            "ORDER BY first_seen_at DESC, notice_key LIMIT ?",
            (today.isoformat(), since_utc, limit),
        )
        d1_rows = _query(
            conn,
            "SELECT * FROM chungyak_notices WHERE is_sample = 0 AND (receipt_start = ? OR receipt_end = ?) "
            "ORDER BY notice_key LIMIT ?",
            (tomorrow, tomorrow, limit),
        )
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return new_rows, d1_rows


def _content_hash(item_id: str, row: dict[str, Any], extra: dict[str, Any] | None = None) -> str:
    payload = {"item_id": item_id, **{k: row.get(k) for k in _HASH_FIELDS}, **(extra or {})}
    return stable_hash(payload)


def collect_chungyak_channel_items(
    hub: ChannelHubDatabase,
    *,
    chungyak_db_path: str | Path = "chungyak_brief.sqlite3",
    now_kst: datetime | None = None,
    max_items: int = 10,
    new_since_hours: int = DEFAULT_NEW_SINCE_HOURS,
    dispatch_mode: str | None = "AUTO_LIVE",
    trigger_context: str = "CRON_TICK",
) -> dict[str, Any]:
    now = _now(now_kst)
    loaded = load_live_notices(chungyak_db_path, now_kst=now, max_items=max_items, new_since_hours=new_since_hours)
    if loaded is None:
        return {"status": "SKIPPED", "reason": "CHUNGYAK_DB_UNAVAILABLE", "enqueued": 0}
    new_rows, d1_rows = loaded
    tomorrow = (now.astimezone(KST).date() + timedelta(days=1)).isoformat()

    plans: list[tuple[str, str, dict[str, Any], str, str]] = []  # (item_id, slug, row, kind, d1_event)
    excluded_samples = 0
    for row in new_rows:
        if int(row.get("is_sample") or 0) != 0:  # row-level double guard
            excluded_samples += 1
            continue
        key = str(row.get("notice_key") or "").strip()
        if key:
            plans.append((f"new:{key}", new_slug(key), row, "new", ""))
    for row in d1_rows:
        if int(row.get("is_sample") or 0) != 0:  # row-level double guard
            excluded_samples += 1
            continue
        key = str(row.get("notice_key") or "").strip()
        if not key:
            continue
        event = "start" if str(row.get("receipt_start") or "")[:10] == tomorrow else "end"
        plans.append((f"d1:{key}", d1_slug(key), row, "d1", event))

    items: list[dict[str, Any]] = []
    enqueued = 0
    for item_id, slug, row, kind, event in plans[: max(1, int(max_items)) * 2]:
        try:
            text_html, context = format_chungyak_channel_post(row, kind, d1_event=event or "start")
        except ValueError:
            continue
        ok, _reason = validate_channel_html(text_html)
        if not ok:
            continue
        extra = {"d1_event": event, "d1_date": tomorrow} if kind == "d1" else None
        if extra:
            context.update(extra)
        previous = hub.get_item(CHANNEL_KEY, item_id)
        if previous is None:
            should_post = True
        elif kind == "d1":
            # A D-1 reminder is posted once per (receipt date, event); amendments never re-post it.
            try:
                prev_ctx = json.loads(previous.get("item_context_json") or "{}")
            except (TypeError, ValueError):
                prev_ctx = {}
            prev_ctx = prev_ctx if isinstance(prev_ctx, dict) else {}
            should_post = (prev_ctx.get("d1_date"), prev_ctx.get("d1_event")) != (tomorrow, event)
        else:
            should_post = False  # a "new notice" post is never repeated for later amendments
        item, bumped = hub.upsert_item(
            CHANNEL_KEY, item_id, slug=slug, source_kind=SOURCE_KIND, source_key=str(row.get("notice_key")),
            content_hash=_content_hash(item_id, row, extra), text_html=text_html, item_context=context,
            is_live=True, is_sample=False, source_as_of_kst=kst_iso(now),
        )
        created = False
        if dispatch_mode and should_post:
            _row, created = hub.enqueue_delivery(CHANNEL_KEY, item_id, dispatch_mode=dispatch_mode,
                                                 trigger_context=trigger_context)
            enqueued += 1 if created else 0
        items.append({"item_id": item_id, "kind": kind, "content_revision": int(item["content_revision"]),
                      "bumped": bool(bumped), "enqueued": bool(created)})
    if not items:
        return {"status": "SKIPPED", "reason": "NO_LIVE_NOTICES", "enqueued": 0,
                "excluded_samples": excluded_samples}
    return {"status": "OK", "reason": "COLLECTED", "enqueued": enqueued, "items": items,
            "excluded_samples": excluded_samples}
