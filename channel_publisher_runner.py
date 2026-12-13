"""Group A 1:N channel publisher CLI (Phase B2).

  --channel brief_ch|travel_ch|chungyak_ch|all
  --slot am|pm|auto                 (brief_ch only; auto = the slot whose on-time window contains now)
  --collect-and-publish             strict-live collect -> enqueue AUTO_LIVE -> atomic claim & send
  --demo                            no network, no DB: render formatter previews from in-memory demo values
  --dry-run                         no network, no send: list queued AUTO_LIVE rows + preview their markup
  --trigger CRON_TICK|MANUAL|STARTUP_INIT

[PROD-LIVE] invariants:
- `STARTUP_INIT` never publishes: it only runs `expire_stale_pending_on_startup()` cleanup and exits 0
  (with `--demo` / `--dry-run` it is refused before any DB access).
- `--dry-run` is strictly read-only (`mode=ro` URI); it never creates or modifies the hub DB file.
- Each live tick first skips AUTO_LIVE `PENDING` rows older than the 15-minute window (no compensatory backlog).
- `CRON_TICK` brief posts only run inside their on-time window (am 08:00~08:15, pm 15:40~15:55 KST).
- `--demo` / `--dry-run` never touch Telegram and never consume the AUTO_LIVE daily cap.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from channel_hub.formatters import (
    format_brief_channel_post,
    format_chungyak_channel_post,
    format_travel_channel_post,
)
from channel_hub.models import CLAIM_SPACING, GROUP_A_CHANNELS, KST
from channel_hub.publisher import ChannelPublisher, build_item_markup
from channel_hub.storage import ChannelHubDatabase
from channel_hub.telegram import Transport, build_cta_url, visible_length

TRIGGERS = ("CRON_TICK", "MANUAL", "STARTUP_INIT")
BRIEF_WINDOWS: dict[str, tuple[int, int]] = {"am": (8 * 60, 8 * 60 + 15), "pm": (15 * 60 + 40, 15 * 60 + 55)}
ON_TIME_WINDOW_SECONDS = 900
MAX_POSTS_PER_CHANNEL = 10
MAX_LOOP_SECONDS = 8 * 60
RUNNER_LEASE = "channel_publisher_runner"

Collector = Callable[[ChannelHubDatabase, datetime, str], dict]


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def _kst(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(KST)
    return now if now.tzinfo is not None else now.replace(tzinfo=KST)


def resolve_brief_slot(slot: str, now_kst: datetime) -> str | None:
    """`am`/`pm` pass through; `auto` -> the slot whose window contains now, else None."""
    slot = str(slot or "auto").strip().lower()
    if slot in BRIEF_WINDOWS:
        return slot
    minute = now_kst.hour * 60 + now_kst.minute
    for name, (lo, hi) in BRIEF_WINDOWS.items():
        if lo <= minute < hi:
            return name
    return None


def in_brief_window(slot: str, now_kst: datetime) -> bool:
    lo, hi = BRIEF_WINDOWS[slot]
    minute = now_kst.hour * 60 + now_kst.minute
    return lo <= minute < hi


def _channels(arg: str) -> list[str]:
    return list(GROUP_A_CHANNELS) if arg == "all" else [arg]


# ----------------------------------------------------------------------------------------------- collectors
def _default_collectors(chungyak_db_path: str) -> dict[str, Collector]:
    def brief(hub: ChannelHubDatabase, now: datetime, slot: str) -> dict:
        from channel_hub.sources.brief import collect_brief_channel_items

        return collect_brief_channel_items(hub, slot=slot, now_kst=now)

    def travel(hub: ChannelHubDatabase, now: datetime, slot: str) -> dict:
        from channel_hub.sources.travel import collect_travel_channel_items

        return collect_travel_channel_items(hub, now_kst=now)

    def chungyak(hub: ChannelHubDatabase, now: datetime, slot: str) -> dict:
        from channel_hub.sources.chungyak import collect_chungyak_channel_items

        return collect_chungyak_channel_items(hub, chungyak_db_path=chungyak_db_path, now_kst=now)

    return {"brief_ch": brief, "travel_ch": travel, "chungyak_ch": chungyak}


# ---------------------------------------------------------------------------------------------------- modes
def run_demo(channels: list[str], slot: str, now: datetime) -> list[dict[str, Any]]:
    """In-memory demo values only (no fixtures/, no DB, no network). Never enqueued, never sent."""
    out: list[dict[str, Any]] = []
    demo_slot = slot if slot in BRIEF_WINDOWS else "am"
    for ch in channels:
        if ch == "brief_ch":
            text, ctx = format_brief_channel_post({"date_kst": now.date().isoformat(), "quotes": [
                {"symbol": "KOSPI", "value": "2500.00", "unit": "INDEX", "change_pct": "0.50"},
                {"symbol": "USDKRW", "value": "1350.00", "unit": "FX", "change_pct": "-0.20"},
            ]}, demo_slot)
            slug = f"demo_{demo_slot}"
            username = "kw_brief_bot"
        elif ch == "travel_ch":
            text, ctx = format_travel_channel_post({
                "origin_code": "ICN", "destination_code": "DEMO", "destination_name": "데모 도시",
                "departure_date": "2026-01-01", "return_date": "2026-01-04", "nights": 3,
                "airline": "DEMO AIR", "price_krw": 199000, "baseline_krw": 300000})
            slug = "demo_travel"
            username = "kw_travel_bot"
        else:
            text, ctx = format_chungyak_channel_post({
                "notice_key": "DEMO-1", "house_name": "데모 단지", "region_sido": "서울",
                "receipt_start": "2026-01-02", "receipt_end": "2026-01-03"}, "new")
            slug = "demo_chungyak"
            username = "kw_chungyak_bot"
        out.append({"mode": "DEMO", "channel": ch, "visible_length": visible_length(text),
                    "cta_url": build_cta_url(username, slug, prefix=ctx["cta_prefix"]), "text_html": text})
    return out


class ReadOnlyHubView:
    """Strict read-only view of an existing channel_hub DB (`mode=ro` URI): no WAL switch, no schema, no seed.

    Only the three lookups `run_dry_run` needs. A missing table (pre-schema DB) reads as empty."""

    def __init__(self, db_path: str | Path) -> None:
        self.uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"

    def _query(self, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        conn = sqlite3.connect(self.uri, uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()

    def get_channel(self, channel_key: str) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM channel_config WHERE channel_key = ?", (str(channel_key),))
        return rows[0] if rows else None

    def get_item(self, channel_key: str, item_id: str) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM channel_items WHERE channel_key = ? AND item_id = ?",
                           (str(channel_key), str(item_id)))
        return rows[0] if rows else None

    def list_deliveries(self, channel_key: str | None = None, status: str | None = None,
                        dispatch_mode: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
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
        params.append(max(1, min(int(limit or 50), 500)))
        return self._query(sql, params)


def run_dry_run(hub: Any, channels: list[str]) -> list[dict[str, Any]]:
    """Read-only: queued AUTO_LIVE rows and their CTA markup. No collection, no send, no delivery rows.

    `hub=None` means the DB file does not exist yet: report empty readiness without creating it."""
    out: list[dict[str, Any]] = []
    for ch in channels:
        if hub is None:
            out.append({"mode": "DRY_RUN", "channel": ch, "db_exists": False, "paused": False,
                        "pending_auto_live": 0, "rows": []})
            continue
        channel = hub.get_channel(ch)
        pending = hub.list_deliveries(channel_key=ch, status="PENDING", dispatch_mode="AUTO_LIVE", limit=20)
        rows = []
        for d in pending:
            item = hub.get_item(ch, d["item_id"])
            try:
                markup = build_item_markup(channel, item)
            except ValueError:
                markup = None
            rows.append({"delivery_id": d["delivery_id"], "item_id": d["item_id"],
                         "visible_length": visible_length(d["message_text_html"]), "reply_markup": markup})
        out.append({"mode": "DRY_RUN", "channel": ch, "db_exists": True,
                    "paused": bool(int((channel or {}).get("paused") or 0)),
                    "pending_auto_live": len(pending), "rows": rows})
    return out


def run_live(
    hub: ChannelHubDatabase,
    channels: list[str],
    *,
    slot: str,
    trigger: str,
    env: Mapping[str, str],
    transport: Transport | None,
    collectors: Mapping[str, Collector],
    now_fn: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    now = _kst(now_fn())
    # 15-minute on-time window: never carry a stale backlog into this tick.
    skipped = hub.expire_stale_pending_on_startup(now_kst=now, max_age_seconds=ON_TIME_WINDOW_SECONDS)
    if skipped:
        results.append({"channel": "*", "status": "STALE_PENDING_SKIPPED", "count": skipped})
    publisher = ChannelPublisher(hub, transport=transport, env=env)
    started = time.monotonic()
    for ch in channels:
        cfg = hub.get_channel(ch) or {}
        token = str(env.get(str(cfg.get("token_env") or "CHANNEL_BOT_TOKEN"), "") or "").strip()
        chat_id = str(env.get(str(cfg.get("channel_id_env") or ""), "") or "").strip()
        if not token or not chat_id:
            # Checked before collecting: no live source calls / queue growth without credentials.
            results.append({"channel": ch, "status": "BLOCKED", "reason": "MISSING_CHANNEL_CREDENTIALS"})
            continue
        if int(cfg.get("paused") or 0) or not int(cfg.get("enabled", 1) or 0):
            results.append({"channel": ch, "status": "SKIPPED", "reason": "PAUSED_OR_DISABLED"})
            continue
        ch_slot = ""
        if ch == "brief_ch":
            resolved = resolve_brief_slot(slot, now)
            if resolved is None or (trigger == "CRON_TICK" and not in_brief_window(resolved, now)):
                results.append({"channel": ch, "status": "SKIPPED", "reason": "OUT_OF_WINDOW"})
                continue
            if trigger == "CRON_TICK" and now.weekday() >= 5:
                results.append({"channel": ch, "status": "SKIPPED", "reason": "WEEKEND"})
                continue
            ch_slot = resolved
        try:
            collected = collectors[ch](hub, now, ch_slot)
        except Exception as exc:  # a broken source never publishes anything for this channel
            results.append({"channel": ch, "status": "SKIPPED", "reason": "COLLECT_ERROR",
                            "detail": type(exc).__name__})
            continue
        entry: dict[str, Any] = {"channel": ch, "collect": collected, "publish": []}
        for _ in range(MAX_POSTS_PER_CHANNEL):
            res = publisher.publish_next_auto_live(ch, now_kst=_kst(now_fn()), trigger_context=trigger,
                                                   lease_owner=f"runner:{os.getpid()}")
            entry["publish"].append({"status": res.status, "reason": res.reason, "delivery_id": res.delivery_id,
                                     "message_id": res.provider_message_id})
            if res.status == "SENT":
                continue
            if res.status == "IDLE" and res.reason == CLAIM_SPACING and \
                    time.monotonic() - started < MAX_LOOP_SECONDS:
                sleep_fn(float(cfg.get("min_spacing_seconds") or 60))
                continue
            break
        results.append(entry)
    return results


# ------------------------------------------------------------------------------------------------------ CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Group A 1:N channel publisher")
    p.add_argument("--channel", default="all", choices=(*GROUP_A_CHANNELS, "all"))
    p.add_argument("--slot", default="auto", choices=("am", "pm", "auto"))
    p.add_argument("--collect-and-publish", action="store_true")
    p.add_argument("--demo", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--trigger", default="MANUAL", choices=TRIGGERS)
    p.add_argument("--db", default=None, help="channel_hub.sqlite3 path (default: $CHANNEL_HUB_DB_PATH)")
    p.add_argument("--chungyak-db", default=None, help="chungyak_brief.sqlite3 path (default: $CHUNGYAK_DB_PATH)")
    return p


def main(
    argv: Sequence[str] | None = None,
    *,
    hub: ChannelHubDatabase | None = None,
    env: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    collectors: Mapping[str, Collector] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    env = env if env is not None else os.environ
    now_fn = now_fn or (lambda: datetime.now(KST))
    channels = _channels(args.channel)

    db_path = args.db or str(env.get("CHANNEL_HUB_DB_PATH", "") or "channel_hub.sqlite3")

    # STARTUP_INIT is checked before every other mode: it never publishes, and combined with --demo / --dry-run
    # it must not even touch the DB (no cleanup either).
    if args.trigger == "STARTUP_INIT":
        if args.demo or args.dry_run:
            _print({"status": "REFUSED", "reason": "STARTUP_COMPENSATORY_BLOCKED", "stale_pending_skipped": 0})
            return 0
        hub = hub or ChannelHubDatabase(db_path)
        cleaned = hub.expire_stale_pending_on_startup(now_kst=_kst(now_fn()))
        _print({"status": "REFUSED", "reason": "STARTUP_COMPENSATORY_BLOCKED", "stale_pending_skipped": cleaned})
        return 0

    if args.demo:
        for row in run_demo(channels, args.slot, _kst(now_fn())):
            _print(row)
        return 0

    if args.dry_run:
        # 100% read-only: never ChannelHubDatabase(db_path) (WAL/schema/seed writes, or file creation).
        if hub is not None:
            view: Any = hub
        elif Path(db_path).is_file():
            view = ReadOnlyHubView(db_path)
        else:
            view = None
        for row in run_dry_run(view, channels):
            _print(row)
        return 0

    if not args.collect_and_publish:
        _print({"status": "NOOP", "reason": "NO_MODE_SELECTED",
                "hint": "use --collect-and-publish, --dry-run or --demo"})
        return 2

    hub = hub or ChannelHubDatabase(db_path)
    chungyak_db = args.chungyak_db or str(env.get("CHUNGYAK_DB_PATH", "") or "chungyak_brief.sqlite3")
    owner = f"{RUNNER_LEASE}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    lease = hub.acquire_hub_lease(RUNNER_LEASE, owner, ttl_seconds=MAX_LOOP_SECONDS + 120)
    if lease is None:
        _print({"status": "BUSY", "reason": "RUNNER_LEASE_HELD"})
        return 0
    try:
        results = run_live(
            hub, channels, slot=args.slot, trigger=args.trigger, env=env, transport=transport,
            collectors=collectors or _default_collectors(chungyak_db), now_fn=now_fn,
            sleep_fn=sleep_fn or time.sleep,
        )
    finally:
        hub.release_hub_lease(RUNNER_LEASE, lease)
    for row in results:
        _print(row)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    sys.exit(main())
