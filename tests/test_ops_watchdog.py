"""24/7 ops watchdog: read-only audits, incident state machine, admin-only notify ([PROD-LIVE], [TG-01]/[TG-02])."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from market_brief import ops_watchdog as ow
from market_brief.ops_watchdog import (
    AdminTelegramNotifier,
    OpsWatchdog,
    fit_message,
    open_readonly,
    resolve_admin_chat_id,
    visible_text,
)
from market_brief.storage.db import MarketBriefDatabase

KST = ZoneInfo("Asia/Seoul")
TRADING_DAY = (2026, 12, 8)  # Tuesday
ROOT = Path(__file__).resolve().parents[1]


def kst(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=KST)


class FakeNotifier:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.messages: list[str] = []

    def send(self, text: str) -> bool:
        self.messages.append(text)
        return self.ok


class WatchdogTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "alerts.sqlite3"
        self.db = MarketBriefDatabase(str(self.db_path), env_path=self.tmp / "empty.env")
        self.notifier = FakeNotifier()

    def tearDown(self):
        self._tmp.cleanup()

    def wd(self, **kw) -> OpsWatchdog:
        kw.setdefault("notifier", self.notifier)
        return OpsWatchdog(self.db, **kw)

    def sql(self, statement: str, params: tuple = (), path: Path | None = None):
        conn = sqlite3.connect(path or self.db_path)
        try:
            conn.execute(statement, params)
            conn.commit()
        finally:
            conn.close()

    def add_job(self, job_id, batch_key, status, started_at="2026-12-07 23:00:00", is_forced=0):
        self.sql("INSERT INTO delivery_jobs (job_id, batch_key, status, started_at, is_forced) VALUES (?,?,?,?,?)",
                 (job_id, batch_key, status, started_at, is_forced))

    def keys(self, incidents):
        return {i.dedupe_key for i in incidents}


class CalendarBoundaryTests(WatchdogTestBase):
    def test_missing_morning_only_after_window_end_on_trading_day(self):
        w = self.wd()
        self.assertNotIn("MISSING_REGULAR_BRIEFING:2026-12-08:morning", self.keys(w.detect(kst(*TRADING_DAY, 8, 4))))
        keys = self.keys(w.detect(kst(*TRADING_DAY, 8, 6)))
        self.assertIn("MISSING_REGULAR_BRIEFING:2026-12-08:morning", keys)
        self.assertNotIn("MISSING_REGULAR_BRIEFING:2026-12-08:closing", keys)

    def test_sent_or_partial_job_clears_missing(self):
        self.add_job("j1", "REGULAR:2026-12-08:morning", "PARTIAL")
        self.add_job("j2", "REGULAR:2026-12-08:closing", "SENT")
        keys = self.keys(self.wd().detect(kst(*TRADING_DAY, 16, 0)))
        self.assertFalse(any(k.startswith("MISSING_REGULAR_BRIEFING") for k in keys))

    def test_failed_job_does_not_count_as_sent(self):
        self.add_job("j1", "REGULAR:2026-12-08:morning", "FAILED")
        keys = self.keys(self.wd().detect(kst(*TRADING_DAY, 9, 0)))
        self.assertIn("MISSING_REGULAR_BRIEFING:2026-12-08:morning", keys)
        self.assertIn("DELIVERY_FAILED:delivery_jobs", keys)

    def test_pending_job_in_flight_until_cutoff(self):
        self.add_job("j1", "REGULAR:2026-12-08:morning", "PENDING")
        self.assertNotIn("MISSING_REGULAR_BRIEFING:2026-12-08:morning", self.keys(self.wd().detect(kst(*TRADING_DAY, 8, 30))))
        self.assertIn("MISSING_REGULAR_BRIEFING:2026-12-08:morning", self.keys(self.wd().detect(kst(*TRADING_DAY, 8, 51))))

    def test_weekend_and_holiday_never_missing(self):
        for day in ((2026, 12, 12), (2026, 12, 25)):
            with self.subTest(day=day):
                keys = self.keys(self.wd().detect(kst(*day, 20, 0)))
                self.assertFalse(any(k.startswith("MISSING_REGULAR_BRIEFING") for k in keys))

    def test_csat_day_closing_deadline_shifts_to_1655(self):
        self.add_job("j1", "REGULAR:2026-11-19:morning", "SENT", started_at="2026-11-18 22:50:00")
        self.assertNotIn("MISSING_REGULAR_BRIEFING:2026-11-19:closing",
                         self.keys(self.wd().detect(kst(2026, 11, 19, 16, 0))))
        self.assertIn("MISSING_REGULAR_BRIEFING:2026-11-19:closing",
                      self.keys(self.wd().detect(kst(2026, 11, 19, 16, 56))))

    def test_only_today_is_audited_after_restart(self):
        # yesterday's slots are missing in the ledger, but a restart today must not alarm on them
        keys = self.keys(self.wd().detect(kst(*TRADING_DAY, 7, 0)))
        self.assertFalse(any(k.startswith("MISSING_REGULAR_BRIEFING") for k in keys))

    def test_scheduler_disabled_suppresses_missing(self):
        w = self.wd(scheduler_status_provider=lambda: {"is_enabled": False, "is_running": False})
        self.assertFalse(any(k.startswith("MISSING") for k in self.keys(w.detect(kst(*TRADING_DAY, 9, 0)))))

    def test_watchdog_never_runs_briefing_job(self):
        src = (ROOT / "market_brief" / "ops_watchdog.py").read_text(encoding="utf-8")
        self.assertNotIn("_run_briefing_job(", src.replace("`_run_briefing_job()`", ""))
        self.assertNotIn("acquire_batch_lease", src)


class LedgerAuditTests(WatchdogTestBase):
    NOW = kst(*TRADING_DAY, 7, 0)  # before morning window -> no MISSING noise

    def test_failed_and_unknown_are_separate_incidents(self):
        self.add_job("j1", "REGULAR:2026-12-07:closing", "FAILED", started_at="2026-12-07 07:00:00")
        self.add_job("j2", "MANUAL:x", "UNKNOWN", started_at="2026-12-07 08:00:00")
        self.sql("INSERT INTO delivery_job_recipients (job_id, chat_id, status, error_detail, updated_at) "
                 "VALUES ('j1','1','FAILED','403 Forbidden: bot was blocked by the user','2026-12-07 07:00:00')")
        incs = {i.dedupe_key: i for i in self.wd().detect(self.NOW)}
        self.assertIn("DELIVERY_FAILED:delivery_jobs", incs)
        self.assertIn("DELIVERY_UNKNOWN:delivery_jobs", incs)
        self.assertEqual(incs["DELIVERY_FAILED:delivery_jobs"].count, 1)
        self.assertNotIn("DELIVERY_FAILED:delivery_job_recipients", incs)  # bot-blocked is user choice

    def test_rows_outside_window_are_ignored(self):
        self.add_job("old", "MANUAL:x", "FAILED", started_at="2026-12-05 00:00:00")
        self.assertNotIn("DELIVERY_FAILED:delivery_jobs", self.keys(self.wd().detect(self.NOW)))

    def test_duplicate_regular_sent_grouping(self):
        self.add_job("a", "REGULAR:2026-12-07:closing", "SENT", started_at="2026-12-07 06:40:00")
        self.add_job("b", "REGULAR:2026-12-07:closing", "PARTIAL", started_at="2026-12-07 06:45:00")
        self.add_job("c", "REGULAR:2026-12-07:morning", "SENT", started_at="2026-12-06 22:50:00")
        self.add_job("d", "REGULAR:2026-12-07:morning", "SENT", started_at="2026-12-06 23:30:00", is_forced=1)
        incs = {i.dedupe_key: i for i in self.wd().detect(self.NOW)}
        dup = incs["DUPLICATE_SENT:delivery_jobs"]
        self.assertEqual(dup.count, 1)
        self.assertEqual(dup.evidence["batch_keys"], ["REGULAR:2026-12-07:closing"])

    def _travel_schema(self):
        from travel_brief.storage.db import TravelBriefDatabase

        TravelBriefDatabase(db_path=str(self.db_path))

    def _travel_row(self, key, dep, price, kind="DROP", created="2026-12-07 03:00:00", watch_id=1):
        self.sql("INSERT INTO travel_watch_deliveries (delivery_key, watch_id, chat_id, dest_code, dep_date, ret_date, "
                 "price_krw, status, created_at, updated_at, delivery_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (key, watch_id, "c1", "FUK", dep, "2027-01-20", price, "SENT", created, created, kind))

    def test_travel_past_departure_and_drop_above_target(self):
        self._travel_schema()
        self.sql("INSERT INTO travel_price_watches (watch_id, chat_id, dest_code, target_price_krw, created_at, "
                 "updated_at) VALUES (1,'c1','FUK',200000,'2026-12-01 00:00:00','2026-12-01 00:00:00')")
        self._travel_row("ok", "2027-01-14", 150000)
        self._travel_row("past", "2026-12-01", 150000)
        self._travel_row("over", "2027-01-15", 250000)
        self._travel_row("nudge", "2027-01-16", 260000, kind="NUDGE")  # NUDGE above target is by design
        incs = {i.dedupe_key: i for i in self.wd().detect(self.NOW)}
        self.assertEqual(incs["TRAVEL_PAST_DEPARTURE:travel_watch_deliveries"].evidence["keys"], ["past"])
        self.assertEqual(incs["TRAVEL_DROP_ABOVE_TARGET:travel_watch_deliveries"].evidence["keys"], ["over"])

    def _chungyak_sidecar(self) -> Path:
        path = self.tmp / "chungyak_brief.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE chungyak_notices (notice_key TEXT PRIMARY KEY, receipt_end TEXT, "
                     "is_sample INTEGER NOT NULL DEFAULT 0)")
        conn.execute("CREATE TABLE chungyak_deliveries (delivery_key TEXT PRIMARY KEY, chat_id TEXT, notice_key TEXT, "
                     "channel_type TEXT, status TEXT, content_hash TEXT, created_at TEXT, updated_at TEXT)")
        conn.executemany("INSERT INTO chungyak_notices VALUES (?,?,?)", [
            ("n_ok", "2026-12-20", 0), ("n_sample", "2026-12-20", 1), ("n_expired", "2026-12-01", 0)])
        for key, notice, status in (("d1", "n_ok", "SENT"), ("d2", "n_sample", "SENT"), ("d3", "n_expired", "SENT"),
                                    ("d4", "n_ok", "UNKNOWN")):
            conn.execute("INSERT INTO chungyak_deliveries VALUES (?,?,?,?,?,?,?,?)",
                         (key, "c1", notice, "CUSTOM_MATCH", status, f"h-{key}", "2026-12-07 01:00:00",
                          "2026-12-07 01:00:00"))
        conn.commit()
        conn.close()
        return path

    def test_chungyak_sample_expired_and_unknown_from_readonly_sidecar(self):
        path = self._chungyak_sidecar()
        before = path.read_bytes()
        incs = {i.dedupe_key: i for i in self.wd().detect(self.NOW)}
        self.assertEqual(incs["CHUNGYAK_SAMPLE_SENT:chungyak_deliveries"].evidence["keys"], ["d2"])
        self.assertEqual(incs["CHUNGYAK_EXPIRED_SENT:chungyak_deliveries"].evidence["keys"], ["d3"])
        self.assertIn("DELIVERY_UNKNOWN:chungyak_deliveries", incs)
        self.assertEqual(path.read_bytes(), before)

    def test_chungyak_duplicate_same_content(self):
        path = self._chungyak_sidecar()
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO chungyak_deliveries VALUES ('d1b','c1','n_ok','CUSTOM_MATCH','SENT','h-d1',"
                     "'2026-12-07 02:00:00','2026-12-07 02:00:00')")
        conn.commit()
        conn.close()
        self.assertIn("DUPLICATE_SENT:chungyak_deliveries", self.keys(self.wd().detect(self.NOW)))

    def test_missing_sidecars_are_skipped_and_never_created(self):
        self.wd().detect(self.NOW)
        for name in ow.SIDECAR_FILES:
            with self.subTest(name=name):
                self.assertFalse((self.tmp / name).exists())

    def test_sidecar_without_table_is_safe(self):
        sqlite3.connect(self.tmp / "kids_compass.sqlite3").close()
        self.wd().detect(self.NOW)  # no exception

    def test_readonly_connection_rejects_writes(self):
        conn = open_readonly(self.db_path)
        self.assertIsNotNone(conn)
        try:
            with self.assertRaises(sqlite3.Error):
                conn.execute("INSERT INTO system_settings (setting_key, setting_value) VALUES ('x','y')")
        finally:
            conn.close()
        self.assertIsNone(open_readonly(self.tmp / "nope.sqlite3"))
        self.assertFalse((self.tmp / "nope.sqlite3").exists())

    def test_yolo_and_silver_ledgers(self):
        y = self.tmp / "yolo_brief.sqlite3"
        conn = sqlite3.connect(y)
        conn.execute("CREATE TABLE yolo_dispatch_logs (dispatch_id TEXT, sent_status TEXT, sent_at TEXT)")
        conn.execute("INSERT INTO yolo_dispatch_logs VALUES ('1','FAILED','2026-12-07T05:00:00+00:00')")
        conn.commit()
        conn.close()
        s = self.tmp / "silver_care.sqlite3"
        conn = sqlite3.connect(s)
        conn.execute("CREATE TABLE silver_dispatch_log (dispatch_key TEXT, chat_id INTEGER, status TEXT, sent_at TEXT)")
        conn.execute("INSERT INTO silver_dispatch_log VALUES ('k',1,'UNKNOWN','2026-12-07T05:00:00')")
        conn.commit()
        conn.close()
        keys = self.keys(self.wd().detect(self.NOW))
        self.assertIn("DELIVERY_FAILED:yolo_dispatch_logs", keys)
        self.assertIn("DELIVERY_UNKNOWN:silver_dispatch_log", keys)


class RuntimeHealthTests(WatchdogTestBase):
    NOW = kst(*TRADING_DAY, 7, 0)

    def test_worker_and_scheduler_failures(self):
        w = self.wd(
            worker_status_provider=lambda: {"brief_bot": {"worker_running": True}, "travel_bot": {"worker_running": False}},
            scheduler_status_provider=lambda: {"is_running": True, "is_enabled": True, "has_crashed": True,
                                               "task_alive": False, "last_tick_age_sec": 300.0},
        )
        keys = self.keys(w.detect(self.NOW))
        for k in ("WORKER_DEAD:travel_bot", "SCHEDULER_CRASHED", "SCHEDULER_TASK_DEAD", "SCHEDULER_STALE"):
            self.assertIn(k, keys)
        self.assertNotIn("WORKER_DEAD:brief_bot", keys)

    def test_healthy_scheduler_no_incident(self):
        w = self.wd(scheduler_status_provider=lambda: {"is_running": True, "is_enabled": True, "has_crashed": False,
                                                       "task_alive": True, "last_tick_age_sec": 20.0})
        self.assertFalse(any(k.startswith("SCHEDULER") for k in self.keys(w.detect(self.NOW))))

    def test_scheduler_status_exposes_task_alive_and_tick_age(self):
        from market_brief.briefing_scheduler import InternalBriefingScheduler

        sched = InternalBriefingScheduler(db=self.db, sub_engine=None, root_dir=self.tmp,
                                          get_bot_token=lambda: "", get_report_base_url=lambda: "http://x")
        st = sched.get_status()
        self.assertEqual((st["task_alive"], st["last_tick_age_sec"]), (False, None))
        sched._last_tick_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        self.assertLess(sched.get_status()["last_tick_age_sec"], 5.0)

        async def scenario():
            with patch.object(InternalBriefingScheduler, "is_enabled", return_value=False):
                await sched.start()
                await asyncio.sleep(0)
                self.assertTrue(sched.get_status()["task_alive"])
                await sched.stop()
            self.assertFalse(sched.get_status()["task_alive"])
            self.assertFalse(sched.get_status()["has_crashed"])

        asyncio.run(scenario())


class StateMachineTests(WatchdogTestBase):
    def _fail(self):
        self.add_job("f1", "MANUAL:x", "FAILED", started_at="2026-12-07 20:00:00")

    def test_first_notify_then_6h_cooldown_persisted(self):
        self._fail()
        r1 = self.wd().run_once(kst(*TRADING_DAY, 7, 0))
        self.assertIn("DELIVERY_FAILED:delivery_jobs", r1["notified"])
        r2 = self.wd().run_once(kst(*TRADING_DAY, 7, 30))  # fresh instance -> state comes from DB
        self.assertIn("DELIVERY_FAILED:delivery_jobs", r2["suppressed"])
        self.assertEqual(len(self.notifier.messages), 1)
        r3 = self.wd().run_once(kst(*TRADING_DAY, 13, 1))  # > 6h later and still active
        self.assertIn("DELIVERY_FAILED:delivery_jobs", r3["notified"])
        ev = {e["dedupe_key"]: e for e in self.db.get_watchdog_events()}["DELIVERY_FAILED:delivery_jobs"]
        self.assertEqual(ev["state"], "OPEN")
        self.assertTrue(ev["last_notified_at"].startswith("2026-12-08 04:01"))

    def test_send_failure_does_not_stamp_last_notified(self):
        self._fail()
        bad = FakeNotifier(ok=False)
        r = self.wd(notifier=bad).run_once(kst(*TRADING_DAY, 7, 0))
        self.assertIn("DELIVERY_FAILED:delivery_jobs", r["pending_notify"])
        ev = self.db.get_watchdog_events()[0]
        self.assertIsNone(ev["last_notified_at"])
        r2 = self.wd().run_once(kst(*TRADING_DAY, 7, 1))  # retried on the next tick
        self.assertIn("DELIVERY_FAILED:delivery_jobs", r2["notified"])

    def test_recovery_notified_exactly_once(self):
        self._fail()
        self.wd().run_once(kst(*TRADING_DAY, 7, 0))
        self.sql("UPDATE delivery_jobs SET status = 'SENT' WHERE job_id = 'f1'")
        r = self.wd().run_once(kst(*TRADING_DAY, 7, 1))
        self.assertEqual(r["recovered"], ["DELIVERY_FAILED:delivery_jobs"])
        self.assertIn("운영 복구", self.notifier.messages[-1])
        r2 = self.wd().run_once(kst(*TRADING_DAY, 7, 2))
        self.assertEqual(r2["recovered"], [])
        self.assertEqual(len(self.notifier.messages), 2)
        self.assertEqual(self.db.get_watchdog_events()[0]["state"], "RESOLVED")

    def test_reopen_after_resolution_notifies_again(self):
        self._fail()
        self.wd().run_once(kst(*TRADING_DAY, 7, 0))
        self.sql("UPDATE delivery_jobs SET status = 'SENT' WHERE job_id = 'f1'")
        self.wd().run_once(kst(*TRADING_DAY, 7, 1))
        self.sql("UPDATE delivery_jobs SET status = 'FAILED' WHERE job_id = 'f1'")
        r = self.wd().run_once(kst(*TRADING_DAY, 7, 2))
        self.assertIn("DELIVERY_FAILED:delivery_jobs", r["notified"])
        ev = self.db.get_watchdog_events()[0]
        self.assertEqual((ev["state"], ev["occurrence_count"]), ("OPEN", 2))

    def test_day_scoped_missing_expires_silently(self):
        self.wd().run_once(kst(*TRADING_DAY, 9, 0))
        self.assertEqual(len(self.notifier.messages), 1)
        r = self.wd().run_once(kst(2026, 12, 9, 7, 0))  # next day before window -> slot no longer audited
        self.assertEqual(r["recovered"], [])
        self.assertEqual(len(self.notifier.messages), 1)
        ev = {e["dedupe_key"]: e for e in self.db.get_watchdog_events()}
        self.assertEqual(ev["MISSING_REGULAR_BRIEFING:2026-12-08:morning"]["state"], "EXPIRED")

    def test_unnotified_incident_resolves_silently(self):
        self._fail()
        self.wd(notifier=FakeNotifier(ok=False)).run_once(kst(*TRADING_DAY, 7, 0))
        self.sql("DELETE FROM delivery_jobs")
        r = self.wd().run_once(kst(*TRADING_DAY, 7, 1))
        self.assertEqual((r["recovered"], self.notifier.messages), ([], []))
        self.assertEqual(self.db.get_watchdog_events()[0]["state"], "RESOLVED")

    def test_notifications_per_tick_are_capped(self):
        for i in range(8):
            self.sql("INSERT INTO delivery_jobs (job_id, batch_key, status, started_at) VALUES (?,?,?,?)",
                     (f"x{i}", "MANUAL:x", "FAILED", "2026-12-07 20:00:00"))
        w = self.wd(worker_status_provider=lambda: {f"bot{i}": {"worker_running": False} for i in range(8)})
        r = w.run_once(kst(*TRADING_DAY, 7, 0))
        self.assertEqual(len(r["notified"]), ow.MAX_NOTIFICATIONS_PER_TICK)
        self.assertTrue(r["pending_notify"])


class NotifierTests(unittest.TestCase):
    def test_admin_chat_resolution_order_and_multi_id_rejection(self):
        self.assertEqual(resolve_admin_chat_id({"PORTAL_ADMIN_CHAT_ID": "111", "TELEGRAM_CHAT_ID": "333"}), "111")
        self.assertEqual(resolve_admin_chat_id({"PORTAL_TELEGRAM_CHAT_ID": "222", "TELEGRAM_CHAT_ID": "333"}), "222")
        self.assertEqual(resolve_admin_chat_id({"TELEGRAM_CHAT_ID": "-100123"}), "-100123")
        self.assertIsNone(resolve_admin_chat_id({"PORTAL_ADMIN_CHAT_ID": "111,222", "TELEGRAM_CHAT_ID": "333"}))
        self.assertIsNone(resolve_admin_chat_id({"TELEGRAM_CHAT_ID": "111 222"}))
        self.assertIsNone(resolve_admin_chat_id({}))

    def test_multi_id_env_never_sends(self):
        calls = []
        n = AdminTelegramNotifier(lambda: "tok", chat_id_provider=lambda: resolve_admin_chat_id({"TELEGRAM_CHAT_ID": "1,2"}),
                                  transport=lambda t, p: calls.append(p) or True)
        self.assertFalse(n.send("x"))
        self.assertEqual(calls, [])

    def test_no_token_never_sends(self):
        calls = []
        n = AdminTelegramNotifier(lambda: "", chat_id_provider=lambda: "1", transport=lambda t, p: calls.append(p) or True)
        self.assertFalse(n.send("x"))
        self.assertEqual(calls, [])

    def test_pytest_blocks_network(self):
        self.assertTrue(ow.network_blocked())
        with patch("urllib.request.urlopen", side_effect=AssertionError("network called")) as urlopen:
            n = AdminTelegramNotifier(lambda: "tok", chat_id_provider=lambda: "1")
            self.assertFalse(n.send("hello"))
            urlopen.assert_not_called()

    def test_dry_run_env_blocks_network(self):
        with patch.dict(os.environ, {"OPS_WATCHDOG_DRY_RUN": "1"}):
            self.assertTrue(ow.network_blocked())

    def test_transport_payload_is_single_admin_html(self):
        calls = []
        n = AdminTelegramNotifier(lambda: "tok", chat_id_provider=lambda: "42",
                                  transport=lambda t, p: calls.append((t, p)) or True)
        self.assertTrue(n.send("<b>x</b>"))
        self.assertEqual(calls[0][1]["chat_id"], "42")
        self.assertEqual(calls[0][1]["parse_mode"], "HTML")

    def test_message_escape_and_length_limits(self):
        evil = '<script>alert("x")</script>&' * 200
        msg = fit_message(evil, [evil] * 50)
        self.assertNotIn("<script>", msg)
        self.assertIn("&lt;script&gt;", msg)
        self.assertIn("&quot;", msg)
        self.assertLessEqual(len(msg), ow.HTML_LIMIT)
        self.assertLessEqual(len(visible_text(msg)), ow.VISIBLE_LIMIT)
        self.assertTrue(msg.startswith("<b>"))


class AdminApiTests(unittest.TestCase):
    def test_watchdog_api_registered_and_token_protected(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.admin_sync_registry import ADMIN_SYNC_REGISTRY

        meta = ADMIN_SYNC_REGISTRY["ops_watchdog_events"]
        self.assertEqual(meta["admin_api"], ["GET /api/platform/watchdog"])
        self.assertEqual(meta["db_reader"], "MarketBriefDatabase.get_watchdog_events")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ADMIN_API_TOKEN": "k3y"}):
                os.environ.pop("ADMIN_PASSWORD", None)
                app = create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"), env_path=Path(tmp) / "empty.env")
                self.assertIsNone(app.state.ops_watchdog.scheduler_status_provider)
                client = TestClient(app)
                self.assertEqual(client.get("/api/platform/watchdog").status_code, 401)
                app.state.db.record_watchdog_event_seen("SCHEDULER_STALE", "fp", json.dumps({"title": "t"}),
                                                        "2026-12-08 00:00:00")
                res = client.get("/api/platform/watchdog", headers={"X-Admin-Token": "k3y"})
                self.assertEqual(res.status_code, 200)
                body = res.json()
                self.assertEqual((body["status"], body["open_count"]), ("ALERT", 1))
                self.assertEqual(body["events"][0]["evidence"], {"title": "t"})
                self.assertNotIn("evidence_json", body["events"][0])
                self.assertFalse(body["runner_enabled"])

    def test_admin_ui_surfaces_watchdog_in_ops_queue(self):
        ui = (ROOT / "market_brief" / "admin_ui.py").read_text(encoding="utf-8")
        fn = ui[ui.index("async function loadOpsActionQueue("):ui.index("async function handleOpsAction(")]
        self.assertIn("/api/platform/watchdog", fn)
        self.assertIn("'워치독'", fn)
        self.assertIn("🐕 워치독 경보", fn)
        self.assertNotIn("onclick", fn)
        self.assertNotIn("Number(it.", ui)
        self.assertNotIn("Number(w.", ui)


if __name__ == "__main__":
    unittest.main()
