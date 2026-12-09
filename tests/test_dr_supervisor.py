"""DR Step 2: DR_BOT_ALLOWLIST, DR_SCHEDULER_MODE, DR_DATA_DIR isolation, structured TaskSpec, dr_supervisor gates.

Temporary DBs / fake subprocess runners / fake health probes only: no network, no Telegram, no repo-root writes.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import dr_supervisor as ds  # noqa: E402
from market_brief import schedule_manager as sm  # noqa: E402
from market_brief.briefing_scheduler import resolve_data_dir, resolve_scheduler_mode  # noqa: E402
from market_brief.multi_bot_manager import (  # noqa: E402
    DynamicBotManager,
    apply_dr_bot_allowlist,
    parse_dr_bot_allowlist,
)
from market_brief.schedule_manager import KST, TASK_CATALOG  # noqa: E402

DAY = datetime(2026, 12, 9, tzinfo=KST)  # Wednesday


def _at(hh: int, mm: int, day: datetime = DAY) -> datetime:
    return day.replace(hour=hh, minute=mm, second=0, microsecond=0)


def _make_snapshot(base: Path, finished: datetime) -> Path:
    snap = base / "20261209T073000"
    snap.mkdir(parents=True)
    db = snap / "alerts.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE bots (bot_id TEXT PRIMARY KEY, is_active INTEGER, last_offset INTEGER)")
    conn.commit()
    conn.close()
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    manifest = {
        "schema_version": 1,
        "status": "COMPLETE",
        "snapshot_id": snap.name,
        "finished_at_kst": finished.isoformat(timespec="seconds"),
        "databases": [{"name": "alerts.sqlite3", "snapshot_file": "alerts.sqlite3", "sha256": digest}],
    }
    (snap / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return snap / "manifest.json"


def _unreachable(_url: str) -> ds.FenceResult:
    return ds.FenceResult(False, None, "unreachable: test")


class _FakeProc:
    returncode = 0


class _Recorder:
    def __init__(self):
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), dict(kwargs)))
        return _FakeProc()


# =========================================================================
# DR_BOT_ALLOWLIST
# =========================================================================


class _FakeEngine:
    def __init__(self, rows):
        self.rows = rows

    def list_bots(self, include_raw_token: bool = False):
        return [dict(r) for r in self.rows]


async def _idle_poll(self, bot_id):  # replaces the Telegram long-poll loop (no network)
    await asyncio.sleep(3600)


class DrBotAllowlistTests(unittest.TestCase):
    def test_parse_unset_star_spaces_and_duplicates(self):
        self.assertIsNone(parse_dr_bot_allowlist(None))
        self.assertIsNone(parse_dr_bot_allowlist(""))
        self.assertIsNone(parse_dr_bot_allowlist("   "))
        self.assertIsNone(parse_dr_bot_allowlist("*"))
        self.assertIsNone(parse_dr_bot_allowlist(" , , "))
        self.assertIsNone(parse_dr_bot_allowlist("menu_bot,*"))
        self.assertEqual(parse_dr_bot_allowlist(" menu_bot , brief_bot,menu_bot ,, "), ("menu_bot", "brief_bot"))

    def test_apply_filters_and_logs_unknown_and_inactive(self):
        bots = [
            {"bot_id": "menu_bot", "is_active": 1},
            {"bot_id": "brief_bot", "is_active": 1},
            {"bot_id": "kids_bot", "is_active": 0},
        ]
        desired = {"menu_bot": "t1", "brief_bot": "t2"}
        self.assertEqual(apply_dr_bot_allowlist(desired, bots, ""), desired)
        self.assertEqual(apply_dr_bot_allowlist(desired, bots, "*"), desired)
        with self.assertLogs("market_brief.multi_bot_manager", level="WARNING") as logs:
            out = apply_dr_bot_allowlist(desired, bots, "menu_bot, ghost_bot, kids_bot, menu_bot")
        self.assertEqual(out, {"menu_bot": "t1"})
        joined = "\n".join(logs.output)
        self.assertIn("unknown bot_id ignored: ghost_bot", joined)
        self.assertIn("not started: kids_bot", joined)

    def _reload(self, rows, allowlist):
        async def scenario():
            mgr = DynamicBotManager(_FakeEngine(rows), router=object())
            with patch.object(DynamicBotManager, "_poll_loop_for_bot", _idle_poll), \
                 patch.dict(os.environ, {"DR_BOT_ALLOWLIST": allowlist}):
                await mgr.start()
                first = sorted(mgr._tasks)
                rows.append({"bot_id": "brand_new_bot", "token": "tok-new", "is_active": 1})
                await mgr.reload_bots()
                second = sorted(mgr._tasks)
                await mgr.stop()
            return first, second

        return asyncio.run(scenario())

    def _rows(self):
        return [
            {"bot_id": "alpha_bot", "token": "tok-a", "is_active": 1},
            {"bot_id": "beta_bot", "token": "tok-b", "is_active": 1},
            {"bot_id": "gamma_bot", "token": "tok-g", "is_active": 0},
            {"bot_id": "empty_bot", "token": "  ", "is_active": 1},
        ]

    def test_unset_starts_all_active_and_auto_discovers_new_bot(self):
        first, second = self._reload(self._rows(), "")
        self.assertEqual(first, ["alpha_bot", "beta_bot"])
        self.assertEqual(second, ["alpha_bot", "beta_bot", "brand_new_bot"])

    def test_star_equals_unset(self):
        first, second = self._reload(self._rows(), "*")
        self.assertEqual(first, ["alpha_bot", "beta_bot"])
        self.assertIn("brand_new_bot", second)

    def test_allowlist_restricts_and_never_crashes_on_unknown_or_inactive(self):
        first, second = self._reload(self._rows(), " alpha_bot , ghost_bot,gamma_bot,alpha_bot")
        self.assertEqual(first, ["alpha_bot"])
        self.assertEqual(second, ["alpha_bot"])  # new bot not allow-listed -> not started


# =========================================================================
# DR_SCHEDULER_MODE
# =========================================================================


class SchedulerModeTests(unittest.TestCase):
    def test_resolve_mode_default_valid_and_invalid_fail_closed(self):
        self.assertEqual(resolve_scheduler_mode({}), "internal")
        self.assertEqual(resolve_scheduler_mode({"DR_SCHEDULER_MODE": "  "}), "internal")
        self.assertEqual(resolve_scheduler_mode({"DR_SCHEDULER_MODE": "EXTERNAL"}), "external")
        self.assertEqual(resolve_scheduler_mode({"DR_SCHEDULER_MODE": "disabled"}), "disabled")
        for bad in ("both", "true", "intern"):
            with self.assertRaises(ValueError):
                resolve_scheduler_mode({"DR_SCHEDULER_MODE": bad})
            with self.assertRaises(ds.GateError):
                ds.resolve_mode({"DR_SCHEDULER_MODE": bad})
        self.assertEqual(ds.resolve_mode({}), "internal")

    def _decide(self, task_id, mode, **kw):
        return ds.evaluate_task(
            TASK_CATALOG[task_id],
            now=_at(10, 0),
            live=False,
            mode=mode,
            snapshot=None,
            outage_start=None,
            ledgers={},
            canonical=None,
            **kw,
        )

    def test_supervisor_mutual_exclusion(self):
        for task_id in TASK_CATALOG:
            self.assertEqual(self._decide(task_id, "disabled").code, "MODE_DISABLED")
        for task_id in ("market_auto", "market_check_urgent", "market_morning", "market_closing"):
            self.assertTrue(TASK_CATALOG[task_id].internal_managed)
            self.assertEqual(self._decide(task_id, "internal").code, "INTERNAL_MANAGED")
            self.assertTrue(self._decide(task_id, "external").allowed)
        self.assertTrue(self._decide("travel_watches", "internal").allowed)

    def test_supervisor_main_refuses_disabled_and_invalid_modes(self):
        rec = _Recorder()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _make_snapshot(Path(tmp) / "snaps", _at(7, 30))
            stage = Path(tmp) / "stage"
            stage.mkdir()
            argv = ["--manifest", str(manifest), "--dr-data-dir", str(stage), "--task", "travel_watches"]
            with patch.dict(os.environ, {"DR_SCHEDULER_MODE": "disabled"}):
                self.assertEqual(ds.main(argv, probe=_unreachable, run_fn=rec), ds.EXIT_BLOCKED)
            with patch.dict(os.environ, {"DR_SCHEDULER_MODE": "sometimes"}):
                self.assertEqual(ds.main(argv, probe=_unreachable, run_fn=rec), ds.EXIT_USAGE)
            with patch.dict(os.environ, {"DR_SCHEDULER_MODE": "internal"}):
                argv_mkt = argv[:-1] + ["market_auto"]
                self.assertEqual(ds.main(argv_mkt, probe=_unreachable, run_fn=rec), ds.EXIT_BLOCKED)
        self.assertEqual(rec.calls, [])

    def test_run_cron_guard_static(self):
        script = (ROOT / "run_cron.sh").read_text(encoding="utf-8")
        guard = script.index("DR_SCHEDULER_MODE")
        self.assertLess(guard, script.index('case "$TASK" in'))
        self.assertIn('[ "$DR_MODE" = "disabled" ]', script)
        self.assertIn('[ "$DR_MODE" = "internal" ]', script)
        self.assertIn('[ "$TASK" = "market_auto" ]', script)
        self.assertIn("exit 2", script[guard:script.index('case "$TASK" in')])
        # Unset mode keeps the legacy dual path: the guard only acts on a non-empty value.
        self.assertIn('[ -n "$DR_MODE" ]', script)

    def _admin_app(self, mode: str | None, tmp: str, enable_bot_workers: bool = False):
        import admin_server

        env = {} if mode is None else {"DR_SCHEDULER_MODE": mode}
        with patch.dict(os.environ, env):
            if mode is None:
                os.environ.pop("DR_SCHEDULER_MODE", None)
            return admin_server.create_admin_app(
                db_path=str(Path(tmp) / "admin.sqlite3"),
                env_path=Path(tmp) / "none.env",
                enable_bot_workers=enable_bot_workers,
            )

    def test_admin_server_scheduler_mode(self):
        from market_brief.briefing_scheduler import InternalBriefingScheduler

        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsInstance(self._admin_app(None, tmp).state.briefing_scheduler, InternalBriefingScheduler)
            self.assertIsInstance(self._admin_app("internal", tmp).state.briefing_scheduler, InternalBriefingScheduler)
            ext = self._admin_app("external", tmp)
            self.assertIsNone(ext.state.briefing_scheduler)
            self.assertEqual(ext.state.scheduler_mode, "external")
            self.assertIsNone(self._admin_app("disabled", tmp).state.briefing_scheduler)
            with self.assertRaises(ValueError):
                self._admin_app("both", tmp)

    def test_admin_lifespan_external_never_starts_internal_scheduler(self):
        from fastapi.testclient import TestClient

        from market_brief.briefing_scheduler import InternalBriefingScheduler
        from market_brief.ops_watchdog import OpsWatchdogRunner

        for mode, expect_calls in (("external", 0), ("internal", 1)):
            with tempfile.TemporaryDirectory() as tmp, \
                 patch.object(InternalBriefingScheduler, "start", new=AsyncMock()) as start_mock, \
                 patch.object(InternalBriefingScheduler, "stop", new=AsyncMock()), \
                 patch.object(DynamicBotManager, "start", new=AsyncMock()), \
                 patch.object(DynamicBotManager, "stop", new=AsyncMock()), \
                 patch.object(DynamicBotManager, "get_worker_statuses", return_value={}), \
                 patch.object(OpsWatchdogRunner, "is_enabled", return_value=False):
                app = self._admin_app(mode, tmp, enable_bot_workers=True)
                with patch.dict(os.environ, {"DR_SCHEDULER_MODE": mode}), TestClient(app) as client:
                    body = client.get("/healthz").json()
                self.assertEqual(start_mock.await_count, expect_calls, mode)
                if mode == "external":
                    self.assertEqual(body["briefing_scheduler"], {"is_running": False, "scheduler_mode": "external"})


# =========================================================================
# Fencing
# =========================================================================


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FencingTests(unittest.TestCase):
    URL = "http://oracle.invalid:8002/healthz"

    def test_probe_200_503_unreachable(self):
        ok = ds.probe_oracle_health(self.URL, opener=lambda req, timeout: _Resp())
        self.assertTrue(ok.reachable)
        self.assertEqual(ok.status, 200)

        def degraded(req, timeout):
            raise urllib.error.HTTPError(self.URL, 503, "DEGRADED", {}, None)

        self.assertEqual((ds.probe_oracle_health(self.URL, opener=degraded).reachable,
                          ds.probe_oracle_health(self.URL, opener=degraded).status), (True, 503))

        def down(req, timeout):
            raise urllib.error.URLError("timed out")

        self.assertFalse(ds.probe_oracle_health(self.URL, opener=down).reachable)

    def test_gate_aborts_on_any_answer_and_passes_unreachable(self):
        for status in (200, 503):
            with self.assertRaises(ds.GateError) as ctx:
                ds.fencing_gate(self.URL, probe=lambda u, s=status: ds.FenceResult(True, s, "HTTP"))
            self.assertEqual(ctx.exception.code, "SPLIT_BRAIN_RISK")
        self.assertFalse(ds.fencing_gate(self.URL, probe=_unreachable).reachable)

    def test_main_split_brain_runs_nothing(self):
        rec = _Recorder()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _make_snapshot(Path(tmp) / "snaps", _at(7, 30))
            stage = Path(tmp) / "stage"
            stage.mkdir()
            for status in (200, 503):
                rc = ds.main(
                    ["--manifest", str(manifest), "--dr-data-dir", str(stage), "--loop", "--max-ticks", "1"],
                    probe=lambda u, s=status: ds.FenceResult(True, s, "HTTP"),
                    run_fn=rec,
                )
                self.assertEqual(rc, ds.EXIT_BLOCKED)
        self.assertEqual(rec.calls, [])

    def test_live_requires_confirm_fenced(self):
        rec = _Recorder()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _make_snapshot(Path(tmp) / "snaps", _at(7, 30))
            stage = Path(tmp) / "stage"
            stage.mkdir()
            rc = ds.main(["--manifest", str(manifest), "--dr-data-dir", str(stage), "--task", "travel_watches", "--live"],
                         probe=_unreachable, run_fn=rec)
        self.assertEqual(rc, ds.EXIT_USAGE)
        self.assertEqual(rec.calls, [])


# =========================================================================
# UNKNOWN_WINDOW / on-time window / STARTUP_INIT
# =========================================================================


class UnknownWindowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.manifest = _make_snapshot(self.base / "snaps", _at(7, 30))
        self.snapshot = ds.load_snapshot(self.manifest)
        self.stage = self.base / "stage"
        self.stage.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _live(self, task_id, now, outage, ledgers=None, canonical=None, loop_started_at=None):
        return ds.evaluate_task(
            TASK_CATALOG[task_id],
            now=now,
            live=True,
            mode="external",
            snapshot=self.snapshot,
            outage_start=outage,
            ledgers=ledgers or {},
            canonical=canonical,
            loop_started_at=loop_started_at,
        )

    def test_manifest_hash_mismatch_is_rejected(self):
        db = self.manifest.parent / "alerts.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE tamper (x INTEGER)")
        conn.commit()
        conn.close()
        with self.assertRaises(ds.GateError) as ctx:
            ds.load_snapshot(self.manifest)
        self.assertEqual(ctx.exception.code, "MANIFEST_INVALID")

    def test_live_send_needs_outage_start(self):
        d = self._live("chungyak_dispatch", _at(8, 6), None)
        self.assertEqual((d.allowed, d.code), (False, "UNKNOWN_WINDOW"))

    def test_slot_overlapping_blind_interval_is_unknown_window(self):
        d = self._live("chungyak_dispatch", _at(8, 10), _at(8, 7))
        self.assertEqual((d.allowed, d.code), (False, "UNKNOWN_WINDOW"))
        self.assertIn("blind interval", d.detail)

    def test_snapshot_after_outage_or_future_outage_is_unknown_window(self):
        self.assertEqual(self._live("chungyak_dispatch", _at(8, 6), _at(7, 0)).code, "UNKNOWN_WINDOW")
        self.assertEqual(self._live("chungyak_dispatch", _at(8, 6), _at(8, 30)).code, "UNKNOWN_WINDOW")

    def test_clean_outage_before_slot_is_allowed_in_window_only(self):
        ok = self._live("chungyak_dispatch", _at(8, 6), _at(7, 45))
        self.assertEqual((ok.allowed, ok.code), (True, "LIVE_OK"))
        late = self._live("chungyak_dispatch", _at(9, 0), _at(7, 45))
        self.assertEqual((late.allowed, late.code), (False, "OUT_OF_WINDOW"))
        # kst_window caps the slot: 08:05 + 15 would be 08:20, but the dispatch window closes at 08:15.
        self.assertEqual(self._live("chungyak_dispatch", _at(8, 16), _at(7, 45)).code, "OUT_OF_WINDOW")

    def test_manual_task_without_window_is_never_live(self):
        d = self._live("admission_dday", _at(8, 6), _at(7, 45))
        self.assertEqual((d.allowed, d.code), (False, "OUT_OF_WINDOW"))

    def test_disabled_schedule_blocks_explicit_live_task(self):
        canonical = {"chungyak_dispatch": {"enabled": False, "times_kst": ["08:05"], "days_mode": "DAILY", "weekdays": []}}
        self.assertEqual(self._live("chungyak_dispatch", _at(8, 6), _at(7, 45), canonical=canonical).code, "SCHEDULE_DISABLED")

    def test_stage_ledger_unknown_partial_failed_blocks(self):
        db = self.stage / "chungyak_brief.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE chungyak_deliveries (id INTEGER PRIMARY KEY, status TEXT, updated_at TEXT)")
        conn.execute("INSERT INTO chungyak_deliveries (status, updated_at) VALUES ('UNKNOWN', '2026-12-08 23:10:00')")
        conn.execute("INSERT INTO chungyak_deliveries (status, updated_at) VALUES ('SENT', '2026-12-01 23:10:00')")
        conn.commit()
        conn.close()
        ledgers = ds.scan_delivery_ledgers(self.stage, _at(0, 0))
        self.assertEqual(ledgers, {"chungyak_bot": {"UNKNOWN": 1}})
        d = self._live("chungyak_dispatch", _at(8, 6), _at(7, 45), ledgers=ledgers)
        self.assertEqual((d.allowed, d.code), (False, "UNKNOWN_WINDOW"))
        self.assertEqual(ds.ledger_block_reason("kids_bot", {"kids_bot": {"PARTIAL": 2}})[:14], "UNKNOWN_WINDOW")
        self.assertTrue(ds.ledger_block_reason("yolo_bot", {"yolo_bot": {"FAILED": 1}}).startswith("LEDGER_FAILED"))
        self.assertIsNone(ds.ledger_block_reason("yolo_bot", {"yolo_bot": {"SENT": 3}}))

    def test_loop_never_fires_startup_init_catch_up(self):
        canonical = {"chungyak_dispatch": {"enabled": True, "times_kst": ["08:05"], "days_mode": "DAILY", "weekdays": list(range(7))}}
        late = self._live("chungyak_dispatch", _at(8, 7), _at(7, 45), canonical=canonical, loop_started_at=_at(8, 6))
        self.assertEqual((late.allowed, late.code), (False, "STARTUP_INIT_SUPPRESSED"))
        on_time = self._live("chungyak_dispatch", _at(8, 6), _at(7, 45), canonical=canonical, loop_started_at=_at(8, 4))
        self.assertEqual((on_time.allowed, on_time.code), (True, "LIVE_OK"))
        # Tasks absent from the admin canonical stay OFF in the loop (production default OFF).
        self.assertEqual(self._live("chungyak_dispatch", _at(8, 6), _at(7, 45), canonical={}, loop_started_at=_at(8, 4)).code, "NOT_DUE")
        for spec in TASK_CATALOG.values():
            for argv in (spec.argv, spec.dry_run_argv, *spec.pre_argv):
                self.assertNotIn("STARTUP_INIT", argv)

    def test_supervisor_tick_started_mid_window_sends_nothing(self):
        rec = _Recorder()
        clock = {"now": _at(8, 6)}
        sup = ds.Supervisor(
            data_dir=self.stage, live=True, mode="external", snapshot=self.snapshot, outage_start=_at(7, 45),
            probe=_unreachable, run_fn=rec, now_fn=lambda: clock["now"],
        )
        with patch.object(ds, "load_schedule_configs", return_value=None):
            sup.loop(max_ticks=1, sleep_fn=lambda s: None)  # started 08:06: 08:05 slots already open
            self.assertEqual(rec.calls, [])
            # market_check_urgent (internal-daemon catalog default) at a fresh 09:07 slot fires exactly once.
            clock["now"] = _at(9, 7)
            fired = sup.tick(_at(8, 6))
            again = sup.tick(_at(8, 6))
        self.assertEqual([d.task_id for d in fired], ["market_check_urgent"])
        self.assertEqual(again, [])
        self.assertEqual(len(rec.calls), 1)
        self.assertEqual(rec.calls[0][0][1:], [str(ROOT / "telegram_bot_runner.py"), "--check-urgent", "--live-naver"])


# =========================================================================
# DR_DATA_DIR isolation (root non-pollution)
# =========================================================================


class DrDataDirTests(unittest.TestCase):
    ROOT_FILES = ("alerts.sqlite3", "quotes.sqlite3", "chungyak_brief.sqlite3", "kids_compass.sqlite3",
                  "silver_care.sqlite3", "yolo_brief.sqlite3")

    def _root_state(self):
        out = {}
        for name in self.ROOT_FILES:
            p = ROOT / name
            out[name] = (p.stat().st_size, p.stat().st_mtime_ns) if p.exists() else None
        return out

    def test_unset_keeps_legacy_paths(self):
        from market_brief.storage.db import resolve_dr_data_path
        from market_brief.web_report import resolve_reports_dir
        from portal_hub.db import resolve_default_db_path

        clean = {k: v for k, v in os.environ.items() if k not in ("DR_DATA_DIR", "REPORTS_DIR", "ALERTS_DB_PATH")}
        with patch.dict(os.environ, clean, clear=True):
            self.assertEqual(resolve_dr_data_path("alerts.sqlite3"), "alerts.sqlite3")
            self.assertEqual(resolve_reports_dir(ROOT), ROOT / "reports")
            self.assertEqual(resolve_default_db_path(), ROOT / "alerts.sqlite3")
            self.assertEqual(resolve_data_dir(ROOT, {}), ROOT)

    def test_dr_data_dir_redirects_every_default_path(self):
        import telegram_bot_runner
        from market_brief.storage.db import MarketBriefDatabase, resolve_dr_data_path
        from market_brief.web_report import resolve_reports_dir
        from portal_hub.db import resolve_default_db_path

        before = self._root_state()
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            env = {"DR_DATA_DIR": str(data)}
            clean = {k: v for k, v in os.environ.items() if k not in ("REPORTS_DIR", "ALERTS_DB_PATH", "QUOTES_DB_PATH")}
            with patch.dict(os.environ, {**clean, **env}, clear=True):
                for name in self.ROOT_FILES:
                    self.assertEqual(Path(resolve_dr_data_path(name)), data / name)
                self.assertEqual(resolve_dr_data_path(":memory:"), ":memory:")
                abs_path = str(data / "explicit.sqlite3")
                self.assertEqual(resolve_dr_data_path(abs_path), abs_path)
                self.assertEqual(resolve_reports_dir(ROOT), data / "reports")
                self.assertEqual(resolve_default_db_path(), data / "alerts.sqlite3")
                self.assertEqual(resolve_data_dir(ROOT), data)
                alerts, quotes, reports = telegram_bot_runner.resolve_data_paths()
                self.assertEqual((alerts, quotes, reports), (data / "alerts.sqlite3", data / "quotes.sqlite3", data / "reports"))
                self.assertEqual(telegram_bot_runner.resolve_data_paths(str(data / "x.sqlite3"))[0], data / "x.sqlite3")
                db = MarketBriefDatabase()  # bare default name
                self.assertEqual(Path(db.db_path), data / "alerts.sqlite3")
                self.assertTrue((data / "alerts.sqlite3").exists())
                with patch.dict(os.environ, {"REPORTS_DIR": str(data / "rp"), "QUOTES_DB_PATH": "q2.sqlite3"}):
                    self.assertEqual(resolve_reports_dir(ROOT), data / "rp")
                    self.assertEqual(telegram_bot_runner.resolve_data_paths()[1], data / "q2.sqlite3")
                with patch.dict(os.environ, {"ALERTS_DB_PATH": "other.sqlite3"}):
                    self.assertEqual(resolve_default_db_path(), data / "other.sqlite3")

                spec = TASK_CATALOG["chungyak_dispatch"]
                child = ds.build_child_env(data, spec, dry_run=True)
                for key in ("ALERTS_DB_PATH", "CHUNGYAK_DB_PATH", "KIDS_DB_PATH", "SILVER_DB_PATH", "YOLO_DB_PATH",
                            "ADMISSION_DB_PATH", "REPORTS_DIR", "DR_DATA_DIR"):
                    self.assertTrue(Path(child[key]).resolve().is_relative_to(data.resolve()), key)
        self.assertEqual(self._root_state(), before)

    def test_supervisor_refuses_repo_root_as_stage(self):
        with self.assertRaises(ds.GateError) as ctx:
            ds._resolve_data_dir(str(ROOT))
        self.assertEqual(ctx.exception.code, "DR_DATA_DIR_IS_REPO_ROOT")


# =========================================================================
# Structured TaskSpec + dry-run isolation
# =========================================================================


class TaskSpecTests(unittest.TestCase):
    def test_catalog_contract(self):
        self.assertEqual(sm.validate_task_catalog(), [])
        for task_id in ("market_morning", "market_closing", "admission_dday"):
            spec = TASK_CATALOG[task_id]
            self.assertFalse(spec.editable)
            self.assertEqual(spec.control_mode, sm.MANUAL_ONLY)
            self.assertEqual(spec.delivery_mode, "manual")
        script = (ROOT / "run_cron.sh").read_text(encoding="utf-8")
        for task_id, spec in TASK_CATALOG.items():
            self.assertIn(f"    {task_id})", script)  # every catalog task maps to a run_cron.sh case
            live_line = " ".join(spec.argv)
            self.assertIn(live_line, script, task_id)  # structured argv mirrors the audited cron command
            for pre in spec.pre_argv:
                self.assertIn(" ".join(pre), script)

    def test_backward_compatible_defaults(self):
        spec = sm.TaskSpec(task_id="x", bot_id="y", label="l", description="d")
        self.assertEqual((spec.argv, spec.dry_run_argv, spec.db_bindings, spec.pre_argv), ((), (), (), ()))
        self.assertIsNone(spec.kst_window)
        self.assertEqual(spec.delivery_mode, "regular")
        self.assertIn("x: argv/dry_run_argv missing", sm.validate_task_catalog({"x": spec}))

    def test_validator_rejects_confirm_live_in_dry_run(self):
        bad = sm.TaskSpec(task_id="b", bot_id="y", label="l", description="d",
                          argv=("r.py", "--confirm-live"), dry_run_argv=("r.py", "--confirm-live"))
        errors = sm.validate_task_catalog({"b": bad})
        self.assertTrue(any("--confirm-live" in e for e in errors))

    def test_manual_tasks_hidden_from_admin_schedule_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            from market_brief.storage.db import MarketBriefDatabase

            db = MarketBriefDatabase(db_path=str(Path(tmp) / "s.sqlite3"), env_path=Path(tmp) / "none.env")
            mgr = sm.ScheduleManager(db, sm.InMemoryCrontabDriver(""), app_dir="/home/ubuntu/kwDailyMarketReport")
            ids = {t["task_id"] for t in mgr.get_overview()["tasks"]}
        self.assertNotIn("market_morning", ids)
        self.assertNotIn("admission_dday", ids)
        self.assertIn("market_auto", ids)

    def test_dry_run_commands_never_confirm_live(self):
        for spec in TASK_CATALOG.values():
            for cmd in ds.build_commands(spec, dry_run=True, python="py"):
                self.assertNotIn("--confirm-live", cmd, spec.task_id)
                self.assertTrue(cmd[1].startswith(str(ROOT)))

    def test_dry_run_main_zero_http_calls_and_blank_tokens(self):
        rec = _Recorder()
        secret_env = {"TELEGRAM_BOT_TOKEN": "123:secret", "TRAVEL_BOT_TOKEN": "456:secret", "DR_SCHEDULER_MODE": "external"}
        with tempfile.TemporaryDirectory() as tmp:
            manifest = _make_snapshot(Path(tmp) / "snaps", _at(7, 30))
            stage = Path(tmp) / "stage"
            stage.mkdir()
            urlopen = MagicMock(side_effect=AssertionError("no HTTP allowed in dry-run"))
            with patch.dict(os.environ, secret_env), patch("urllib.request.urlopen", urlopen):
                for task_id in ("travel_watches", "chungyak_dispatch", "market_auto", "admission_weekly"):
                    rc = ds.main(["--manifest", str(manifest), "--dr-data-dir", str(stage), "--task", task_id],
                                 probe=_unreachable, run_fn=rec, now_fn=lambda: _at(3, 0))
                    self.assertEqual(rc, ds.EXIT_OK, task_id)
            urlopen.assert_not_called()
            self.assertTrue(rec.calls)
            for cmd, kwargs in rec.calls:
                self.assertNotIn("--confirm-live", cmd)
                self.assertFalse(kwargs["shell"])
                self.assertEqual(cmd[0], sys.executable)
                env = kwargs["env"]
                self.assertEqual(env["TELEGRAM_BOT_TOKEN"], "")
                self.assertEqual(env["TRAVEL_BOT_TOKEN"], "")
                self.assertEqual(Path(env["DR_DATA_DIR"]), stage.resolve())
                self.assertTrue(Path(env["ALERTS_DB_PATH"]).resolve().is_relative_to(stage.resolve()))
            argvs = [c[0][1:] for c in rec.calls]
            self.assertIn([str(ROOT / "travel_bot_runner.py"), "--check-watches", "--dry-run"], argvs)
            self.assertIn([str(ROOT / "telegram_bot_runner.py"), "--demo"], argvs)
            # admission_weekly: non-sending collect step precedes the dry-run dispatch.
            i = argvs.index([str(ROOT / "admission_bot_runner.py"), "--collect"])
            self.assertEqual(argvs[i + 1][-1], "--dry-run")


if __name__ == "__main__":
    unittest.main()
