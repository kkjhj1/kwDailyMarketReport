"""DR Step 1: registry-driven WAL-safe snapshot + manifest.json + verify-only (temporary DBs only)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import dr_backup  # noqa: E402
from market_brief.bot_runtime_registry import (  # noqa: E402
    BOT_RUNTIME_REGISTRY,
    BotRuntimeSpec,
    discover_active_db_paths,
)

EXPECTED_BOTS = {
    "menu_bot": None,
    "brief_bot": None,
    "travel_bot": None,
    "admission_bot": None,
    "chungyak_bot": "chungyak_brief.sqlite3",
    "kids_bot": "kids_compass.sqlite3",
    "silver_bot": "silver_care.sqlite3",
    "yolo_bot": "yolo_brief.sqlite3",
}


def _wal_db(path: Path, ddl: list[str], rows: list[tuple[str, tuple]] = ()) -> sqlite3.Connection:
    """Create a WAL DB and return an OPEN connection holding uncheckpointed WAL frames."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    for stmt in ddl:
        conn.execute(stmt)
    for sql, params in rows:
        conn.execute(sql, params)
    conn.commit()
    return conn


BOTS_DDL = "CREATE TABLE bots (bot_id TEXT PRIMARY KEY, is_active INTEGER NOT NULL DEFAULT 1, last_offset INTEGER NOT NULL DEFAULT 0)"


class DrBackupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        self.out = Path(self._tmp.name) / "snaps"
        self.env: dict[str, str] = {}
        self.conns: list[sqlite3.Connection] = []
        alerts_rows = [
            ("INSERT INTO bots VALUES (?, ?, ?)", ("brief_bot", 1, 101)),
            ("INSERT INTO bots VALUES (?, ?, ?)", ("travel_bot", 1, 202)),
            ("INSERT INTO bots VALUES (?, ?, ?)", ("kids_bot", 1, 303)),
            ("INSERT INTO bots VALUES (?, ?, ?)", ("yolo_bot", 0, 404)),
        ] + [("INSERT INTO travel_watch_deliveries (status) VALUES (?)", ("SENT",))] * 3
        self.conns.append(
            _wal_db(
                self.root / "alerts.sqlite3",
                [
                    BOTS_DDL,
                    "CREATE TABLE subscriptions (id INTEGER PRIMARY KEY)",
                    "CREATE TABLE travel_watch_deliveries (id INTEGER PRIMARY KEY, status TEXT)",
                ],
                alerts_rows,
            )
        )
        self.conns.append(
            _wal_db(
                self.root / "kids_compass.sqlite3",
                ["CREATE TABLE kids_notification_deliveries (id INTEGER PRIMARY KEY)"],
                [("INSERT INTO kids_notification_deliveries DEFAULT VALUES", ())] * 2,
            )
        )
        self.conns.append(_wal_db(self.root / "quotes.sqlite3", ["CREATE TABLE q (x)"]))
        # Legacy / demo files must not be picked up nor warned about.
        for legacy in ("yolo_bot.sqlite3", "demo_platform.sqlite3", "alerts_backup_1.sqlite3"):
            sqlite3.connect(str(self.root / legacy)).close()

    def tearDown(self):
        for c in self.conns:
            c.close()
        self._tmp.cleanup()

    # ---------------------------------------------------------------- registry
    def test_registry_maps_all_current_bots(self):
        self.assertEqual(set(BOT_RUNTIME_REGISTRY), set(EXPECTED_BOTS))
        for bot_id, fname in EXPECTED_BOTS.items():
            self.assertEqual(BOT_RUNTIME_REGISTRY[bot_id].db_filename, fname, bot_id)
        self.assertNotIn("yolo_bot.sqlite3", {s.db_filename for s in BOT_RUNTIME_REGISTRY.values()})

    def test_discovery_dedupes_and_excludes_legacy(self):
        warns: list[str] = []
        paths = discover_active_db_paths(self.root, environ=self.env, warnings_out=warns)
        names = [p.name for p in paths]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(names[:2], ["alerts.sqlite3", "quotes.sqlite3"])
        self.assertIn("kids_compass.sqlite3", names)
        self.assertIn("yolo_brief.sqlite3", names)
        self.assertNotIn("yolo_bot.sqlite3", names)
        self.assertEqual(warns, [])

    def test_discovery_warns_on_unexpected_root_db(self):
        sqlite3.connect(str(self.root / "mystery.sqlite3")).close()
        warns: list[str] = []
        paths = discover_active_db_paths(self.root, environ=self.env, warnings_out=warns)
        self.assertNotIn("mystery.sqlite3", [p.name for p in paths])
        self.assertEqual(len(warns), 1)
        self.assertIn("mystery.sqlite3", warns[0])

    def test_discovery_honors_env_var_and_dr_data_dir(self):
        data = Path(self._tmp.name) / "stage"
        data.mkdir()
        env = {"DR_DATA_DIR": str(data), "KIDS_DB_PATH": "custom_kids.sqlite3"}
        paths = discover_active_db_paths(self.root, environ=env)
        self.assertEqual(paths[0], data / "alerts.sqlite3")
        self.assertIn(data / "custom_kids.sqlite3", paths)
        self.assertNotIn(data / "kids_compass.sqlite3", paths)

    def test_unmapped_active_bot_fails_closed(self):
        self.conns[0].execute("INSERT INTO bots VALUES ('newcomer_bot', 1, 0)")
        self.conns[0].commit()
        with self.assertRaisesRegex(RuntimeError, r"UNMAPPED_ACTIVE_BOT: .*newcomer_bot"):
            discover_active_db_paths(self.root, environ=self.env)
        with self.assertRaisesRegex(RuntimeError, "UNMAPPED_ACTIVE_BOT"):
            dr_backup.create_snapshot(self.root, self.out, environ=self.env)
        self.assertFalse(self.out.exists() and any(self.out.iterdir()), "no snapshot/staging may remain")

    def test_inactive_unmapped_bot_is_not_fatal(self):
        self.conns[0].execute("INSERT INTO bots VALUES ('retired_bot', 0, 0)")
        self.conns[0].commit()
        discover_active_db_paths(self.root, environ=self.env)

    def test_newly_mapped_bot_is_auto_backed_up(self):
        self.conns[0].execute("INSERT INTO bots VALUES ('newcomer_bot', 1, 77)")
        self.conns[0].commit()
        self.conns.append(
            _wal_db(
                self.root / "newcomer.sqlite3",
                ["CREATE TABLE newcomer_deliveries (id INTEGER PRIMARY KEY)"],
                [("INSERT INTO newcomer_deliveries DEFAULT VALUES", ())] * 4,
            )
        )
        reg = dict(BOT_RUNTIME_REGISTRY)
        reg["newcomer_bot"] = BotRuntimeSpec(
            bot_id="newcomer_bot",
            db_filename="newcomer.sqlite3",
            db_env_var=None,
            runner_script="newcomer_bot_runner.py",
            tasks=(),
            supports_dry_run=True,
            delivery_tables=("newcomer_deliveries",),
            report_dir=None,
        )
        snap = dr_backup.create_snapshot(self.root, self.out, environ=self.env, registry=reg)
        manifest = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
        entry = next(d for d in manifest["databases"] if d["name"] == "newcomer.sqlite3")
        self.assertEqual(entry["bots"], ["newcomer_bot"])
        self.assertEqual(manifest["row_counts"]["newcomer.sqlite3"]["newcomer_deliveries"], 4)
        self.assertEqual(manifest["bots_last_offset"]["newcomer_bot"], 77)
        self.assertEqual(dr_backup.verify_manifest(snap / "manifest.json"), [])

    # ---------------------------------------------------------------- snapshot
    def test_snapshot_wal_manifest_complete(self):
        # Uncommitted-to-main-file data lives only in -wal: the snapshot must still contain it.
        self.assertTrue((self.root / "alerts.sqlite3-wal").exists())
        snap = dr_backup.create_snapshot(self.root, self.out, environ=self.env)

        self.assertRegex(snap.name, r"^\d{8}T\d{6}$")
        self.assertEqual([p.name for p in self.out.iterdir()], [snap.name], "staging dir must be gone")
        files = sorted(p.name for p in snap.iterdir())
        self.assertEqual(files, ["alerts.sqlite3", "kids_compass.sqlite3", "manifest.json", "quotes.sqlite3"])

        m = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["status"], "COMPLETE")
        self.assertIn("+09:00", m["started_at_kst"])
        self.assertIn("+09:00", m["finished_at_kst"])
        self.assertIn("git_head", m)
        self.assertEqual(m["bots_last_offset"], {"brief_bot": 101, "kids_bot": 303, "travel_bot": 202, "yolo_bot": 404})
        alerts_counts = m["row_counts"]["alerts.sqlite3"]
        self.assertEqual(alerts_counts["travel_watch_deliveries"], 3)
        self.assertEqual(alerts_counts["bots"], 4)
        self.assertIsNone(alerts_counts["travel_price_watches"])
        self.assertEqual(m["row_counts"]["kids_compass.sqlite3"]["kids_notification_deliveries"], 2)
        missing = {Path(x["source_path"]).name for x in m["missing_databases"]}
        self.assertEqual(missing, {"chungyak_brief.sqlite3", "silver_care.sqlite3", "yolo_brief.sqlite3"})

        for entry in m["databases"]:
            p = snap / entry["snapshot_file"]
            self.assertEqual(entry["sha256"], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertEqual(entry["integrity_check"], "ok")
            self.assertFalse((snap / (entry["snapshot_file"] + "-wal")).exists())
        alerts_entry = next(d for d in m["databases"] if d["name"] == "alerts.sqlite3")
        self.assertEqual(set(alerts_entry["bots"]), {"menu_bot", "brief_bot", "travel_bot", "admission_bot"})

        c = sqlite3.connect(str(snap / "alerts.sqlite3"))
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM travel_watch_deliveries").fetchone()[0], 3)
            self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            c.close()

        self.assertEqual(dr_backup.main(["--verify-only", str(snap / "manifest.json")]), 0)

    def test_verify_only_detects_hash_mismatch(self):
        snap = dr_backup.create_snapshot(self.root, self.out, environ=self.env)
        target = snap / "kids_compass.sqlite3"
        c = sqlite3.connect(str(target))
        c.execute("INSERT INTO kids_notification_deliveries DEFAULT VALUES")
        c.commit()
        c.close()
        errors = dr_backup.verify_manifest(snap / "manifest.json")
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("SHA256_MISMATCH: kids_compass.sqlite3"))
        self.assertEqual(dr_backup.main(["--verify-only", str(snap / "manifest.json")]), 1)

    def test_verify_only_rejects_incomplete_or_missing(self):
        snap = dr_backup.create_snapshot(self.root, self.out, environ=self.env)
        mpath = snap / "manifest.json"
        data = json.loads(mpath.read_text(encoding="utf-8"))
        data["status"] = "PARTIAL"
        mpath.write_text(json.dumps(data), encoding="utf-8")
        self.assertIn("STATUS_NOT_COMPLETE: 'PARTIAL'", dr_backup.verify_manifest(mpath))
        (snap / "quotes.sqlite3").unlink()
        self.assertIn("MISSING_FILE: quotes.sqlite3", dr_backup.verify_manifest(mpath))

    def test_prune_keeps_latest_and_ignores_tmp(self):
        from datetime import datetime

        for hour in range(4):
            dr_backup.create_snapshot(
                self.root, self.out, environ=self.env, now=datetime(2026, 12, 9, hour, 0, 0, tzinfo=dr_backup.KST)
            )
        (self.out / ".tmp_20261209T050000_1").mkdir()
        (self.out / "not_a_snapshot").mkdir()
        pruned = dr_backup.prune_snapshots(self.out, keep=2)
        self.assertEqual([p.name for p in pruned], ["20261209T000000", "20261209T010000"])
        remaining = sorted(p.name for p in self.out.iterdir())
        self.assertEqual(remaining, [".tmp_20261209T050000_1", "20261209T020000", "20261209T030000", "not_a_snapshot"])

    def test_list_complete_snapshots_skips_partial_dirs(self):
        snap = dr_backup.create_snapshot(self.root, self.out, environ=self.env)
        partial = self.out / "20991231T000000"
        partial.mkdir()
        (partial / "manifest.json").write_text(json.dumps({"status": "PARTIAL"}), encoding="utf-8")
        self.assertEqual(dr_backup.list_complete_snapshots(self.out), [snap])


if __name__ == "__main__":
    unittest.main()
