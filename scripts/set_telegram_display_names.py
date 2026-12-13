#!/usr/bin/env python3
"""Roll out Telegram display names (Bot API ``setMyName``) for the 8 built-in bots.

Dry-run by default: ZERO network calls, only prints the plan. ``--apply`` performs exactly one
``POST https://api.telegram.org/bot<TOKEN>/setMyName`` per selected bot, in a fixed order, and
stops immediately on the first HTTP / API / transport error (fail-closed).

Tokens are read from the ``bots.token`` column of ``--db-path`` (opened read-only). Tokens are
never printed; any error text is scrubbed of the token before output. This script never calls
``sendMessage`` or any method other than ``setMyName``.

Usage:
    python scripts/set_telegram_display_names.py                                  # dry-run plan
    python scripts/set_telegram_display_names.py --db-path alerts.sqlite3         # dry-run + token check
    python scripts/set_telegram_display_names.py --db-path alerts.sqlite3 --apply --bots menu_bot,brief_bot
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

DISPLAY_NAMES: dict[str, str] = {
    "menu_bot": "🧭 통합 구독 안내",
    "brief_bot": "📈 시황 브리핑 구독",
    "travel_bot": "✈️ 여행 특가 구독",
    "admission_bot": "🎓 입시 나침반 구독",
    "silver_bot": "👵 실버케어 구독",
    "kids_bot": "👶 자녀 나침반 구독",
    "yolo_bot": "🏄 욜로 라이프 구독",
    "chungyak_bot": "🏠 청약 알림 구독",
}
API_BASE = "https://api.telegram.org"
ALLOWED_METHOD = "setMyName"
TELEGRAM_NAME_MAX = 64

# transport(url, form_data, timeout) -> (http_status, response_body_text)
Transport = Callable[[str, dict[str, str], float], tuple[int, str]]


class RolloutError(RuntimeError):
    pass


def urllib_transport(url: str, data: dict[str, str], timeout: float) -> tuple[int, str]:
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https host)
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace") if exc.fp else ""


def _scrub(text: str, secrets: list[str]) -> str:
    out = str(text)
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


def parse_bot_filter(raw: str | None) -> list[str]:
    if not raw:
        return list(DISPLAY_NAMES)
    wanted = [b.strip() for b in raw.split(",") if b.strip()]
    unknown = [b for b in wanted if b not in DISPLAY_NAMES]
    if unknown:
        raise RolloutError(f"unknown bot_id(s): {', '.join(unknown)}")
    # keep canonical order, de-duplicate
    return [b for b in DISPLAY_NAMES if b in wanted]


def load_tokens(db_path: Path, bot_ids: list[str]) -> dict[str, str]:
    """Read tokens read-only from the `bots` table. Missing/blank -> ''."""
    if not db_path.is_file():
        raise RolloutError(f"DB not found: {db_path}")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
    try:
        placeholders = ",".join("?" for _ in bot_ids)
        rows = conn.execute(
            f"SELECT bot_id, token FROM bots WHERE bot_id IN ({placeholders})", bot_ids
        ).fetchall()
    finally:
        conn.close()
    found = {r[0]: (r[1] or "").strip() for r in rows}
    return {b: found.get(b, "") for b in bot_ids}


def set_my_name(token: str, name: str, transport: Transport, timeout: float = 15.0) -> None:
    url = f"{API_BASE}/bot{token}/{ALLOWED_METHOD}"
    try:
        status, body = transport(url, {"name": name}, timeout)
    except Exception as exc:  # transport failure -> fail-closed, scrubbed
        raise RolloutError(f"transport error: {_scrub(f'{type(exc).__name__}: {exc}', [token])}") from None
    try:
        payload = json.loads(body) if body else {}
    except ValueError:
        payload = {}
    if status != 200 or not payload.get("ok"):
        desc = payload.get("description") or (body or "")[:200]
        raise RolloutError(_scrub(f"HTTP {status}: {desc}", [token]))


def run(
    *,
    apply: bool,
    bots: list[str],
    db_path: Path | None,
    transport: Transport | None = None,
    out: Callable[[str], None] = print,
) -> int:
    for bot_id in bots:
        name = DISPLAY_NAMES[bot_id]
        if not name or len(name) > TELEGRAM_NAME_MAX:
            raise RolloutError(f"{bot_id}: invalid display name length")

    tokens: dict[str, str] = {}
    if db_path is not None:
        tokens = load_tokens(db_path, bots)

    if not apply:
        out(f"[DRY-RUN] {len(bots)} bot(s); no network calls will be made.")
        for bot_id in bots:
            token_state = ""
            if db_path is not None:
                token_state = " token=present" if tokens.get(bot_id) else " token=MISSING"
            out(f"  - {bot_id}: setMyName -> {DISPLAY_NAMES[bot_id]!r}{token_state}")
        out("[DRY-RUN] re-run with --db-path <db> --apply to call setMyName.")
        return 0

    if db_path is None:
        raise RolloutError("--apply requires --db-path (token source)")
    missing = [b for b in bots if not tokens.get(b)]
    if missing:
        raise RolloutError(f"missing token for: {', '.join(missing)} (nothing sent)")

    send = transport or urllib_transport
    secrets = [tokens[b] for b in bots]
    done = 0
    for bot_id in bots:
        name = DISPLAY_NAMES[bot_id]
        try:
            set_my_name(tokens[bot_id], name, send)
        except RolloutError as exc:
            out(f"  x {bot_id}: FAILED ({_scrub(str(exc), secrets)})")
            out(f"[APPLY] stopped (fail-closed) after {done}/{len(bots)} success.")
            return 1
        done += 1
        out(f"  OK {bot_id}: {name!r}")
    out(f"[APPLY] done {done}/{len(bots)}.")
    return 0


def main(argv: list[str] | None = None, transport: Transport | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="call setMyName (default: dry-run)")
    mode.add_argument("--dry-run", action="store_true", help="print plan only (default)")
    parser.add_argument("--bots", default=None, help="comma-separated bot_id filter")
    parser.add_argument("--db-path", default=None, help="SQLite DB with `bots.token` (read-only)")
    args = parser.parse_args(argv)
    try:
        bots = parse_bot_filter(args.bots)
        return run(
            apply=bool(args.apply),
            bots=bots,
            db_path=Path(args.db_path) if args.db_path else None,
            transport=transport,
        )
    except RolloutError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")  # emoji-safe on cp949 consoles
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
