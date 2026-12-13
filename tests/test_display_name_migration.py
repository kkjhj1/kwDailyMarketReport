"""Stage 3: bots display-name migration (tmp_path SQLite only; never touches real DBs)."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import migrate_subscription_display_names as mig  # noqa: E402

SCHEMA = """CREATE TABLE bots (
    bot_id TEXT PRIMARY KEY,
    bot_type TEXT NOT NULL DEFAULT 'INFO',
    name TEXT NOT NULL,
    telegram_username TEXT DEFAULT '',
    token TEXT DEFAULT '',
    category TEXT DEFAULT '일반',
    icon_emoji TEXT DEFAULT '🤖',
    description TEXT DEFAULT '',
    topic_code TEXT DEFAULT 'GENERAL',
    is_active INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 10,
    last_offset INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
)"""

PRESERVED = ("bot_type", "telegram_username", "token", "category", "icon_emoji", "topic_code",
             "is_active", "sort_order", "last_offset", "created_at")


def _make_db(path: Path) -> Path:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute(SCHEMA)
        conn.execute("CREATE TABLE subscriptions (telegram_user_id TEXT, bot_id TEXT, status TEXT)")
        conn.execute("INSERT INTO subscriptions VALUES ('42', 'brief_bot', 'ACTIVE')")
        for i, bot_id in enumerate(mig.BUILTIN_BOT_IDS):
            conn.execute(
                "INSERT INTO bots (bot_id, name, telegram_username, token, description, is_active, "
                "sort_order, last_offset, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2020-01-01 00:00:00', '2020-01-01 00:00:00')",
                (bot_id, f"old {bot_id}", f"user_{bot_id}", f"123:SECRET_{bot_id}",
                 f"old desc {bot_id}", i % 2, i, 1000 + i),
            )
        # already-correct row must be skipped (idempotent per row)
        name, desc = mig.TARGETS["travel_bot"]
        conn.execute("UPDATE bots SET name = ?, description = ? WHERE bot_id = 'travel_bot'", (name, desc))
        conn.execute(
            "INSERT INTO bots (bot_id, name, token, description, updated_at) "
            "VALUES ('custom_bot', 'Custom', 'tok', 'custom desc', '2020-01-01 00:00:00')"
        )
    conn.close()
    return path


def _rows(path: Path) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return {r["bot_id"]: dict(r) for r in conn.execute("SELECT * FROM bots")}
    finally:
        conn.close()


def _schema(path: Path) -> list:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
    finally:
        conn.close()


def test_targets_cover_exactly_8_builtin_bots():
    assert set(mig.BUILTIN_BOT_IDS) == {
        "menu_bot", "brief_bot", "travel_bot", "admission_bot",
        "silver_bot", "kids_bot", "yolo_bot", "chungyak_bot",
    }


def test_targets_match_db_seed(tmp_path):
    """Migration targets must equal the seed in market_brief/storage/db.py (no drift)."""
    from market_brief.storage.db import MarketBriefDatabase

    seeded = tmp_path / "seed.sqlite3"
    MarketBriefDatabase(str(seeded), env_path=tmp_path / "missing.env")
    rows = _rows(seeded)
    for bot_id, (name, desc) in mig.TARGETS.items():
        assert rows[bot_id]["name"] == name, bot_id
        assert rows[bot_id]["description"] == desc, bot_id


def test_dry_run_does_not_mutate(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    before_bytes = db.read_bytes()
    before = _rows(db)

    assert mig.main(["--db-path", str(db)]) == 0

    assert db.read_bytes() == before_bytes
    assert _rows(db) == before
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "to_update=7" in out
    assert list(tmp_path.iterdir()) == [db]  # no backup created
    assert "SECRET" not in out


def test_apply_updates_only_name_description_updated_at(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    schema_before = _schema(db)
    before = _rows(db)
    bk = tmp_path / "bk"

    assert mig.main(["--db-path", str(db), "--apply", "--backup-dir", str(bk)]) == 0
    out = capsys.readouterr().out
    assert "bots_rows_before=9" in out and "bots_rows_after=9" in out and "updated=7" in out

    after = _rows(db)
    assert set(after) == set(before)
    for bot_id, (name, desc) in mig.TARGETS.items():
        assert after[bot_id]["name"] == name
        assert after[bot_id]["description"] == desc
        for col in PRESERVED:
            assert after[bot_id][col] == before[bot_id][col], (bot_id, col)
        if bot_id == "travel_bot":
            assert after[bot_id]["updated_at"] == before[bot_id]["updated_at"]
        else:
            assert after[bot_id]["updated_at"] != before[bot_id]["updated_at"]
    assert after["custom_bot"] == before["custom_bot"]
    assert _schema(db) == schema_before

    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT * FROM subscriptions").fetchall() == [("42", "brief_bot", "ACTIVE")]
    finally:
        conn.close()

    backups = list(bk.iterdir())
    assert len(backups) == 1
    assert _rows(backups[0]) == before  # backup holds pre-migration state


def test_apply_is_idempotent(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    assert mig.main(["--db-path", str(db), "--apply", "--no-backup"]) == 0
    first = _rows(db)
    capsys.readouterr()

    assert mig.main(["--db-path", str(db), "--apply", "--no-backup"]) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert _rows(db) == first
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bots.sqlite3"]


def test_missing_builtin_row_is_reported_not_inserted(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("DELETE FROM bots WHERE bot_id = 'yolo_bot'")
    conn.close()

    assert mig.main(["--db-path", str(db), "--apply", "--no-backup"]) == 0
    assert "yolo_bot: row missing" in capsys.readouterr().out
    assert "yolo_bot" not in _rows(db)


def test_missing_db_fails_without_creating_file(tmp_path):
    target = tmp_path / "nope.sqlite3"
    assert mig.main(["--db-path", str(target)]) == 2
    assert not target.exists()


def test_db_path_is_required():
    with pytest.raises(SystemExit):
        mig.main([])
