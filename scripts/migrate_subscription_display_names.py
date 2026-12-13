#!/usr/bin/env python3
"""Idempotent display-name migration for the 8 built-in rows of the ``bots`` table.

Dry-run by default (zero writes; the DB is opened read-only). ``--apply`` updates ONLY
``name``, ``description`` and ``updated_at`` for built-in ``bot_id`` rows whose values differ
from the target. Every other column (``token``, ``telegram_username``, ``is_active``,
``last_offset``, ...) and every other table is left untouched. Custom / non-built-in rows are
never touched. Missing built-in rows are reported, never inserted.

Target values mirror the ``default_bots`` seed in ``market_brief/storage/db.py``
(parity enforced by ``tests/test_display_name_migration.py``).

Usage:
    python scripts/migrate_subscription_display_names.py --db-path alerts.sqlite3            # dry-run
    python scripts/migrate_subscription_display_names.py --db-path alerts.sqlite3 --apply    # backup + write
    python scripts/migrate_subscription_display_names.py --db-path X --apply --backup-dir bk
    python scripts/migrate_subscription_display_names.py --db-path X --apply --no-backup
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# bot_id -> (name, description). Must match market_brief/storage/db.py default_bots seed.
TARGETS: dict[str, tuple[str, str]] = {
    "menu_bot": (
        "통합 구독 안내",
        "전체 서비스 타이틀 안내, 내 등급·슬롯 확인 및 구독할 서비스를 선택하는 공식 구독 메뉴입니다.",
    ),
    "brief_bot": (
        "시황",
        "장전 07:50 모닝 시황, 15:40 장마감 브리핑 및 ±3% 급변동 긴급 알림을 발송합니다.",
    ),
    "travel_bot": (
        "여행",
        "전 세계 특가 항공권·숙소 핫딜 알림과 AI 기반 맞춤 여행지 가이드를 제공합니다.",
    ),
    "admission_bot": (
        "입시",
        "학년별 주간 대입·고입 큐레이션 및 학부모 설명회 티켓팅 오픈 알림을 제공합니다.",
    ),
    "silver_bot": (
        "실버케어",
        "부모님 맞춤 동사무소·보건소 복지 혜택 및 주간 안심 효도 브리핑을 제공합니다.",
    ),
    "kids_bot": (
        "자녀",
        "주말 연령별 맞춤 나들이 체험/예약 D-Day 및 해열제·달빛병원 응급 가이드를 제공합니다.",
    ),
    "yolo_bot": (
        "욜로",
        "나홀로 성향별 주말 핫플레이스, 액티비티 및 힐링 라이프스타일 큐레이션을 제공합니다.",
    ),
    "chungyak_bot": (
        "청약",
        "내 조건 맞춤 청약 공고 3단계 자격 판정 및 08:00 정기 다이제스트를 제공합니다.",
    ),
}
BUILTIN_BOT_IDS: tuple[str, ...] = tuple(TARGETS)


@dataclass(frozen=True)
class Change:
    bot_id: str
    old_name: str
    new_name: str
    old_description: str
    new_description: str


def _is_memory(db_path: str) -> bool:
    p = db_path.strip()
    return p == ":memory:" or p.startswith("file::memory:")


def plan_changes(conn: sqlite3.Connection) -> tuple[list[Change], list[str]]:
    """Return (changes, missing_bot_ids). Read-only."""
    placeholders = ",".join("?" for _ in BUILTIN_BOT_IDS)
    rows = conn.execute(
        f"SELECT bot_id, name, description FROM bots WHERE bot_id IN ({placeholders})",
        BUILTIN_BOT_IDS,
    ).fetchall()
    current = {r[0]: (r[1] or "", r[2] or "") for r in rows}
    changes: list[Change] = []
    missing: list[str] = []
    for bot_id in BUILTIN_BOT_IDS:
        if bot_id not in current:
            missing.append(bot_id)
            continue
        old_name, old_desc = current[bot_id]
        new_name, new_desc = TARGETS[bot_id]
        if old_name != new_name or old_desc != new_desc:
            changes.append(Change(bot_id, old_name, new_name, old_desc, new_desc))
    return changes, missing


def apply_changes(conn: sqlite3.Connection, changes: list[Change]) -> int:
    """Apply planned changes in one transaction; returns updated row count."""
    updated = 0
    with conn:
        for c in changes:
            cur = conn.execute(
                "UPDATE bots SET name = ?, description = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE bot_id = ? AND (name IS NOT ? OR description IS NOT ?)",
                (c.new_name, c.new_description, c.bot_id, c.new_name, c.new_description),
            )
            updated += cur.rowcount
    return updated


def backup_db(conn: sqlite3.Connection, db_path: Path, backup_dir: Path | None) -> Path:
    """WAL-safe snapshot via the sqlite3 backup API."""
    target_dir = backup_dir if backup_dir is not None else db_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = target_dir / f"{db_path.name}.bak_display_names_{ts}"
    n = 1
    while dest.exists():
        dest = target_dir / f"{db_path.name}.bak_display_names_{ts}_{n}"
        n += 1
    out = sqlite3.connect(str(dest))
    try:
        conn.backup(out)
    finally:
        out.close()
    return dest


def _row_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM bots").fetchone()[0])


def _print_changes(changes: list[Change], missing: list[str]) -> None:
    for c in changes:
        print(f"  ~ {c.bot_id}")
        if c.old_name != c.new_name:
            print(f"      name: {c.old_name!r} -> {c.new_name!r}")
        if c.old_description != c.new_description:
            print(f"      description: {c.old_description!r} -> {c.new_description!r}")
    for bot_id in missing:
        print(f"  ! {bot_id}: row missing (not inserted)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db-path", required=True, help="SQLite DB containing the `bots` table")
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    parser.add_argument("--backup-dir", default=None, help="backup directory (default: next to the DB)")
    parser.add_argument("--no-backup", action="store_true", help="skip the pre-apply backup")
    args = parser.parse_args(argv)

    db_path_str = str(args.db_path)
    memory = _is_memory(db_path_str)
    db_path = Path(db_path_str)
    if not memory and not db_path.is_file():
        print(f"ERROR: DB not found: {db_path}", file=sys.stderr)
        return 2

    mode = "APPLY" if args.apply else "DRY-RUN"
    if args.apply or memory:
        conn = sqlite3.connect(db_path_str, timeout=15.0)
    else:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
    try:
        has_bots = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bots'"
        ).fetchone()
        if not has_bots:
            print("ERROR: `bots` table not found", file=sys.stderr)
            return 2

        before_count = _row_count(conn)
        changes, missing = plan_changes(conn)
        print(f"[{mode}] db={db_path.name} bots_rows_before={before_count} "
              f"to_update={len(changes)} unchanged={len(BUILTIN_BOT_IDS) - len(changes) - len(missing)} "
              f"missing={len(missing)}")
        _print_changes(changes, missing)

        if not args.apply:
            print("[DRY-RUN] no changes written. Re-run with --apply to write.")
            return 0
        if not changes:
            print("[APPLY] nothing to do (already up to date).")
            print(f"[APPLY] bots_rows_after={_row_count(conn)}")
            return 0

        if not args.no_backup and not memory:
            backup_path = backup_db(conn, db_path, Path(args.backup_dir) if args.backup_dir else None)
            print(f"[APPLY] backup: {backup_path}")
        updated = apply_changes(conn, changes)
        after_count = _row_count(conn)
        print(f"[APPLY] updated={updated} bots_rows_after={after_count}")
        if after_count != before_count:
            print("ERROR: bots row count changed unexpectedly", file=sys.stderr)
            return 3
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")  # emoji-safe on cp949 consoles
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
