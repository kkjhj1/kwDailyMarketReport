"""Group A channel reaction poller CLI (Phase B2).

  --poll                 one live `getUpdates` pass (allowed_updates=["message_reaction_count"] only)
  --dry-run              no network: print cursor / config readiness only (strict read-only, never creates the DB)
  --demo                 no network: run the poller against a temp DB with a fake transport
  --trigger CRON_TICK    trigger context (STARTUP_INIT is refused: no startup-time polling)

Never calls `deleteWebhook`, never registers in `DynamicBotManager`, never sends a message.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Any, Mapping, Sequence

from channel_hub.models import DEFAULT_CHANNEL_SEEDS, GROUP_A_CHANNELS
from channel_hub.reaction_poller import POLLER_NAME, TOKEN_ENV, ReactionPoller
from channel_hub.storage import ChannelHubDatabase
from channel_hub.telegram import Transport

TRIGGERS = ("CRON_TICK", "MANUAL", "STARTUP_INIT")


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def read_poll_offset_readonly(db_path: str | Path) -> int:
    """`last_update_id` via a strict `mode=ro` URI connection (0 when the table/row is missing)."""
    uri = f"file:{Path(db_path).resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error:
        return 0
    try:
        row = conn.execute("SELECT last_update_id FROM channel_hub_poll_state WHERE poller_name = ?",
                           (POLLER_NAME,)).fetchone()
        return int(row[0]) if row is not None else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def env_chat_ids(env: Mapping[str, str]) -> dict[str, str]:
    """`chat_id -> channel_key` from `CHANNEL_ID_*` env values only (no DB access)."""
    out: dict[str, str] = {}
    for key in GROUP_A_CHANNELS:
        chat_id = str(env.get(DEFAULT_CHANNEL_SEEDS[key]["channel_id_env"], "") or "").strip()
        if chat_id:
            out[chat_id] = key
    return out


def _demo_transport() -> Transport:
    def transport(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        return 200, {"ok": True, "result": [{
            "update_id": 1,
            "message_reaction_count": {
                "chat": {"id": -100999, "type": "channel"}, "message_id": 1, "date": 0,
                "reactions": [{"type": {"type": "emoji", "emoji": "👍"}, "total_count": 3}],
            },
        }]}
    return transport


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Group A channel reaction poller")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--poll", action="store_true", help="one live getUpdates pass")
    mode.add_argument("--dry-run", action="store_true", help="no network; readiness only")
    mode.add_argument("--demo", action="store_true", help="no network; fake transport + temp DB")
    p.add_argument("--trigger", default="MANUAL", choices=TRIGGERS)
    p.add_argument("--db", default=None, help="channel_hub.sqlite3 path (default: $CHANNEL_HUB_DB_PATH)")
    return p


def main(argv: Sequence[str] | None = None, *, hub: ChannelHubDatabase | None = None,
         env: Mapping[str, str] | None = None, transport: Transport | None = None) -> int:
    args = build_parser().parse_args(argv)
    env = env if env is not None else os.environ
    if args.trigger == "STARTUP_INIT":
        _print({"status": "REFUSED", "reason": "STARTUP_INIT_NOT_ALLOWED"})
        return 0

    if args.demo:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            demo_hub = ChannelHubDatabase(Path(tmp) / "channel_hub_demo.sqlite3")
            poller = ReactionPoller(demo_hub, transport=_demo_transport(), env={TOKEN_ENV: "demo-token"},
                                    channel_chat_map={"-100999": "brief_ch"})
            result = poller.poll_once()
            result["mode"] = "DEMO"
            _print(result)
        return 0

    db_path = args.db or str(env.get("CHANNEL_HUB_DB_PATH", "") or "channel_hub.sqlite3")
    if args.dry_run:
        # 100% read-only: never ChannelHubDatabase(db_path) here (WAL/schema/seed writes, or file creation).
        if hub is not None:
            offset = hub.get_poll_offset(POLLER_NAME)
            mapped = len(ReactionPoller(hub, transport=None, env=env).chat_map())
            db_exists = True
        else:
            db_exists = Path(db_path).is_file()
            offset = read_poll_offset_readonly(db_path) if db_exists else 0
            mapped = len(env_chat_ids(env))
        _print({"status": "DRY_RUN", "poller": POLLER_NAME, "offset": offset,
                "token_configured": bool(str(env.get(TOKEN_ENV, "") or "").strip()),
                "channels_mapped": mapped, **({} if hub is not None else {"db_exists": db_exists})})
        return 0

    hub = hub or ChannelHubDatabase(db_path)
    poller = ReactionPoller(hub, transport=transport, env=env)
    result = poller.poll_once()
    _print(result)
    return 0 if result.get("status") in ("OK", "CONFLICT_BACKOFF", "BLOCKED") else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass
    sys.exit(main())
