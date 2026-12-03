"""Admin Dispatch Studio (targeting / async / retry) + delivery failure monitoring contract tests.

Never touches real Telegram: the transport + dispatcher are patched with in-memory fakes, and every test runs on a
temporary SQLite file.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from admin_server import create_admin_app
from market_brief.briefing_service import (
    finish_manual_broadcast_job,
    open_manual_broadcast_job,
    record_manual_broadcast_result,
    resolve_broadcast_targets,
)
from market_brief.storage.db import classify_delivery_error
from market_brief.storage.models import Recipient


class _FakeChannel:
    def __init__(self, *args, **kwargs):
        pass


class _FakeDispatcher:
    """Records sends; per-chat outcome via `outcomes`; optional gate to hold the async worker mid-flight."""

    calls: list[str] = []
    outcomes: dict[str, tuple[str, str | None, str | None]] = {}
    gate: threading.Event | None = None

    def __init__(self, *args, **kwargs):
        pass

    def send_text_to_recipient(self, tg, chat_id, text, parse_mode="HTML", reply_markup=None):
        if _FakeDispatcher.gate is not None:
            _FakeDispatcher.gate.wait(timeout=10)
        _FakeDispatcher.calls.append(str(chat_id))
        return _FakeDispatcher.outcomes.get(str(chat_id), ("SENT", "m1", None))


class _ForbiddenTransport:
    def __init__(self, *args, **kwargs):
        raise AssertionError("Telegram transport must not be constructed")


def _utc(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%d %H:%M:%S")


class DispatchMonitorTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "alerts.sqlite3"
        self.app = create_admin_app(db_path=str(self.db_path), env_path=Path(self.tmp.name) / "empty.env")
        self.client = TestClient(self.app)
        self.eng = self.app.state.sub_engine
        self.db = self.eng.db
        _FakeDispatcher.calls = []
        _FakeDispatcher.outcomes = {}
        _FakeDispatcher.gate = None
        self._patches = [
            patch("market_brief.briefing_service.get_bot_token_and_chat", return_value=("TEST_TOKEN", "1")),
            patch("travel_brief.channels.telegram.TelegramChannel", _FakeChannel),
            patch("travel_brief.channels.telegram_limiter.SafeTelegramDispatcher", _FakeDispatcher),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        if _FakeDispatcher.gate is not None:
            _FakeDispatcher.gate.set()
        for p in reversed(self._patches):
            p.stop()
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def _user(self, uid: str, tier: str = "WHITE", bot_id: str = "brief_bot") -> None:
        self.eng.upsert_user(telegram_user_id=uid, full_name=f"user{uid}", tier=tier)
        res = self.eng.attempt_subscribe(uid, bot_id, actor="ADMIN", bypass_quota=True)
        self.assertTrue(res.get("success"), res)

    def _job_with_results(self, bot_id: str, results: dict[str, tuple[str, str | None]], topic: str = "FINANCE") -> str:
        job_id = open_manual_broadcast_job(self.eng, bot_id, list(results), topic=topic)
        self.assertIsNotNone(job_id)
        sent = fail = unknown = 0
        for cid, (status, err) in results.items():
            record_manual_broadcast_result(self.eng, job_id, cid, status, error_detail=err)
            sent += status == "SENT"
            fail += status == "FAILED"
            unknown += status == "UNKNOWN"
        finish_manual_broadcast_job(self.eng, job_id, total=len(results), success=sent, fail=fail, unknown=unknown)
        return job_id

    def _dispatch(self, bot_id: str = "brief_bot", **extra):
        body = {"content_html": "<b>hi</b>"}
        body.update(extra)
        return self.client.post(f"/api/platform/bots/{bot_id}/dispatch-subscribers", json=body)


class ClassifierAndDbTests(DispatchMonitorTestBase):
    def test_classify_delivery_error(self):
        self.assertEqual(classify_delivery_error("UNKNOWN", None), "UNKNOWN_DELIVERY")
        self.assertEqual(classify_delivery_error("FAILED", "Forbidden: bot was blocked by the user"), "BOT_BLOCKED")
        self.assertEqual(classify_delivery_error("FAILED", "HTTP 403"), "BOT_BLOCKED")
        self.assertEqual(classify_delivery_error("FAILED", "Bad Request: chat not found"), "BOT_BLOCKED")
        self.assertEqual(classify_delivery_error("FAILED", "Forbidden: user is deactivated"), "BOT_BLOCKED")
        self.assertEqual(classify_delivery_error("FAILED", "429 Too Many Requests: retry after 5"), "RATE_LIMIT")
        self.assertEqual(classify_delivery_error("FAILED", "connection reset"), "TRANSIENT_ERROR")
        self.assertEqual(classify_delivery_error("FAILED", None), "TRANSIENT_ERROR")
        self.assertEqual(classify_delivery_error("SENT", None), "NONE")
        self.assertEqual(classify_delivery_error(None, None), "NONE")

    def test_file_db_uses_wal_and_busy_timeout(self):
        with self.db._connect() as conn:
            self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
            self.assertEqual(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]), 15000)
        with self.eng._read_conn() as conn:
            self.assertEqual(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]), 15000)

    def test_job_recipients_expose_error_category_and_user_status(self):
        self._user("7001")
        job_id = self._job_with_results("brief_bot", {"7001": ("FAILED", "403 Forbidden: bot was blocked by the user"),
                                                     "7999": ("UNKNOWN", None)})
        rows = {r["chat_id"]: r for r in self.db.get_job_recipients(job_id)}
        self.assertEqual(rows["7001"]["error_category"], "BOT_BLOCKED")
        self.assertEqual(rows["7001"]["user_status"], "ACTIVE")
        self.assertEqual(rows["7999"]["error_category"], "UNKNOWN_DELIVERY")
        self.assertEqual(rows["7999"]["user_status"], "ACTIVE")  # no users row -> COALESCE default
        self.assertIn("name", rows["7001"])  # legacy fields preserved

        details = self.client.get(f"/api/history/{job_id}/details").json()
        self.assertEqual(details["job_id"], job_id)
        self.assertEqual(len(details["recipients"]), 2)
        self.assertEqual(details["job"]["status"], "FAILED")
        self.assertEqual(details["job"]["unknown_count"], 1)

    def test_get_recent_jobs_additive_filters(self):
        brief_job = self._job_with_results("brief_bot", {"1": ("FAILED", "x"), "2": ("SENT", None)})
        travel_job = self._job_with_results("travel_bot", {"3": ("SENT", None)}, topic="TRAVEL")
        ok, _, regular = self.db.acquire_batch_lease("REGULAR:2026-12-01:morning", "FINANCE", "morning", "2026-12-01", "t")
        self.assertTrue(ok)
        from market_brief.storage.models import JobFinalStatus
        self.db.complete_job(regular.job_id, JobFinalStatus.SENT, 1, 1, 0, 0)

        all_ids = {j["job_id"] for j in self.db.get_recent_jobs(limit=50)}
        self.assertEqual(all_ids, {brief_job, travel_job, regular.job_id})
        brief_ids = {j["job_id"] for j in self.db.get_recent_jobs(limit=50, bot_id="brief_bot")}
        self.assertEqual(brief_ids, {brief_job, regular.job_id})
        self.assertEqual({j["job_id"] for j in self.db.get_recent_jobs(limit=50, only_failures=True)}, {brief_job})
        self.assertEqual(
            {j["job_id"] for j in self.db.get_recent_jobs(limit=50, status="sent")}, {travel_job, regular.job_id}
        )
        api = self.client.get("/api/history?limit=50&bot_id=travel_bot").json()
        self.assertEqual({j["job_id"] for j in api}, {travel_job})
        api = self.client.get("/api/history?limit=50&only_failures=true").json()
        self.assertEqual({j["job_id"] for j in api}, {brief_job})
        self.assertEqual(len(self.client.get("/api/history?limit=50").json()), 3)


class MonitorSummaryTests(DispatchMonitorTestBase):
    def test_utc_24h_boundary_and_missing_sidecar_not_created(self):
        recent = self._job_with_results("brief_bot", {"8001": ("FAILED", "429 Too Many Requests"), "8002": ("SENT", None)})
        old = self._job_with_results("brief_bot", {"8003": ("FAILED", "403 blocked")})
        with self.db._connect() as conn:
            conn.execute("UPDATE delivery_jobs SET started_at = ? WHERE job_id = ?", (_utc(timedelta(hours=-25)), old))
            conn.execute(
                "UPDATE delivery_job_recipients SET updated_at = ? WHERE job_id = ?", (_utc(timedelta(hours=-25)), old)
            )
            conn.execute(
                "UPDATE delivery_jobs SET started_at = ? WHERE job_id = ?", (_utc(timedelta(hours=-23, minutes=-50)), recent)
            )

        sidecar = self.db_path.with_name("chungyak_brief.sqlite3")
        self.assertFalse(sidecar.exists())
        s = self.db.get_delivery_monitor_summary(hours=24)
        self.assertFalse(sidecar.exists(), "monitor must never create the chungyak sidecar")
        self.assertEqual(s["total_jobs"], 1)
        self.assertEqual(s["partial_jobs"], 1)
        self.assertEqual(s["success_count"], 1)
        self.assertEqual(s["fail_count"], 1)
        self.assertEqual(s["success_rate_pct"], 50.0)
        self.assertEqual([f["chat_id"] for f in s["recent_failures"]], ["8001"])
        self.assertEqual(s["recent_failures"][0]["error_category"], "RATE_LIMIT")
        self.assertEqual(s["error_counts"]["RATE_LIMIT"], 1)
        self.assertEqual(s["error_counts"]["BOT_BLOCKED"], 0)

    def test_empty_db_rate_defaults_100(self):
        s = self.db.get_delivery_monitor_summary()
        self.assertEqual(s["total_jobs"], 0)
        self.assertEqual(s["success_rate_pct"], 100.0)
        self.assertEqual(s["recent_failures"], [])

    def test_sidecar_and_watch_failures_merged_newest_first(self):
        sidecar = self.db_path.with_name("chungyak_brief.sqlite3")
        conn = sqlite3.connect(sidecar)
        conn.execute(
            """CREATE TABLE chungyak_deliveries (delivery_key TEXT PRIMARY KEY, chat_id TEXT, status TEXT,
               error_detail TEXT, scheduled_at_kst TEXT, created_at TEXT, updated_at TEXT)"""
        )
        now_iso = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO chungyak_deliveries VALUES (?,?,?,?,?,?,?)",
            ("k1:abc", "123456789", "FAILED", "Forbidden: bot was blocked by the user", "2099-01-01 09:00:00",
             now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO chungyak_deliveries VALUES (?,?,?,?,?,?,?)",
            ("k2:abc", "123456780", "FAILED", "old", None, "2000-01-01T00:00:00Z", "2000-01-01T00:00:00Z"),
        )
        conn.commit()
        conn.close()
        with self.db._connect() as c:
            c.execute(
                """INSERT INTO market_watch_deliveries (delivery_key, watch_id, chat_id, symbol, market, session_id,
                   trade_date, trigger_side, status, error_detail, created_at, updated_at)
                   VALUES ('mw1', 1, '555', 'KOSPI', 'KR', 's', '2026-12-01', 'UP', 'UNKNOWN', NULL, ?, ?)""",
                (_utc(timedelta(minutes=-30)), _utc(timedelta(minutes=-30))),
            )
        res = self.client.get("/api/platform/delivery-monitor?hours=24&limit=30")
        self.assertEqual(res.status_code, 200)
        feed = res.json()["recent_failures"]
        self.assertEqual([f["source"] for f in feed], ["CHUNGYAK", "CUSTOM_WATCH"])
        self.assertEqual(feed[0]["error_category"], "BOT_BLOCKED")
        self.assertNotEqual(feed[0]["chat_id"], "123456789")  # masked
        self.assertEqual(feed[1]["error_category"], "UNKNOWN_DELIVERY")
        self.assertEqual(res.json()["blocked_count"], 1)


class TargetingAndDispatchTests(DispatchMonitorTestBase):
    def test_legacy_dispatch_backward_compatible(self):
        self._user("9001")
        self._user("9002")
        res = self._dispatch()
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertTrue(data["success"])
        self.assertNotIn("async", data)
        self.assertEqual(data["total_targets"], 2)
        self.assertEqual(data["sent_count"], 2)
        self.assertEqual(data["failed_count"], 0)
        self.assertEqual(sorted(_FakeDispatcher.calls), ["9001", "9002"])
        self.assertEqual(self.db.get_job_summary(data["job_id"])["status"], "SENT")

    def test_tier_and_chat_id_intersection_dedup_blocked_and_empty(self):
        self._user("1001", tier="WHITE")
        self._user("1002", tier="GREEN")
        self._user("1003", tier="GREEN")
        self._user("1004", tier="RED")
        res = resolve_broadcast_targets(self.eng, "brief_bot", target_tiers=["green", "RED"])
        self.assertEqual(res["chat_ids"], ["1002", "1003", "1004"])
        self.assertEqual(res["tier_counts"]["GREEN"], 2)
        self.assertEqual(res["tier_counts"]["RED"], 1)
        res = resolve_broadcast_targets(self.eng, "brief_bot", target_tiers=["GREEN"], target_chat_ids=["1003", "1004"])
        self.assertEqual(res["chat_ids"], ["1003"])

        class _Stub:
            def __init__(self, db):
                self.db = db

            def get_bot_active_recipients(self, bot_id):
                return [Recipient(chat_id="1002", name="a"), Recipient(chat_id="1002", name="a"),
                        Recipient(chat_id="1001", name="b")]

        with self.db._connect() as conn:
            conn.execute("UPDATE users SET status = 'BLOCKED' WHERE telegram_user_id = '1001'")
        res = resolve_broadcast_targets(_Stub(self.db), "brief_bot")
        self.assertEqual(res["chat_ids"], ["1002"])  # dedup + BLOCKED excluded

        preview = self.client.post("/api/platform/bots/brief_bot/target-preview", json={"target_tiers": ["BLACK"]})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["total_targets"], 0)
        empty = self._dispatch(target_tiers=["BLACK"])
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["total_targets"], 0)
        self.assertIsNone(empty.json()["job_id"])
        self.assertEqual(_FakeDispatcher.calls, [])

    def test_async_returns_job_immediately_then_terminal_and_concurrent_409(self):
        self._user("2001")
        self._user("2002")
        _FakeDispatcher.gate = threading.Event()
        _FakeDispatcher.outcomes = {"2002": ("FAILED", None, "403 Forbidden: bot was blocked by the user")}
        res = self._dispatch(async_mode=True)
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertTrue(data["async"])
        job_id = data["job_id"]
        self.assertEqual(data["total_targets"], 2)
        self.assertEqual(self.db.get_job_summary(job_id)["status"], "RUNNING")

        conflict = self._dispatch(async_mode=True)
        self.assertEqual(conflict.status_code, 409)
        legacy_conflict = self._dispatch()
        self.assertEqual(legacy_conflict.status_code, 409)

        _FakeDispatcher.gate.set()
        deadline = time.time() + 10
        status = None
        while time.time() < deadline:
            job = self.client.get(f"/api/history/{job_id}/details").json()["job"]
            status = job["status"]
            if status in ("SENT", "PARTIAL", "FAILED", "UNKNOWN"):
                break
            time.sleep(0.05)
        self.assertEqual(status, "PARTIAL")
        self.assertEqual(job["success_count"], 1)
        self.assertEqual(job["fail_count"], 1)
        self.assertIsNone(self.db.get_active_manual_job_for_bot("brief_bot"))

    def test_stale_running_job_does_not_lock_forever(self):
        self._user("2101")
        job_id = open_manual_broadcast_job(self.eng, "brief_bot", ["2101"], topic="FINANCE")
        self.db.mark_job_running(job_id)
        self.assertIsNotNone(self.db.get_active_manual_job_for_bot("brief_bot"))
        with self.db._connect() as conn:
            conn.execute("UPDATE delivery_jobs SET started_at = ? WHERE job_id = ?", (_utc(timedelta(minutes=-31)), job_id))
        self.assertIsNone(self.db.get_active_manual_job_for_bot("brief_bot"))

    def test_manual_retry_once_and_unknown_excluded_by_default(self):
        for uid in ("3001", "3002", "3003"):
            self._user(uid)
        src = self._job_with_results(
            "brief_bot", {"3001": ("FAILED", "timeout"), "3002": ("UNKNOWN", None), "3003": ("SENT", None)}
        )
        preview = self.client.post(
            "/api/platform/bots/brief_bot/target-preview", json={"source_job_id": src, "include_unknown": True}
        ).json()
        self.assertEqual(preview["total_targets"], 2)

        first = self._dispatch(source_job_id=src, target_chat_ids=["3001", "3002", "3003"])
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["total_targets"], 1)
        self.assertEqual(_FakeDispatcher.calls, ["3001"])
        self.assertTrue(self.db.has_manual_retry_for_source(src))
        retry_job = self.db.get_job_summary(first.json()["job_id"])
        self.assertEqual(retry_job["batch_key"], f"MANUAL_RETRY:{src}")

        second = self._dispatch(source_job_id=src, target_chat_ids=["3001"], include_unknown=True)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(_FakeDispatcher.calls, ["3001"])

        src2 = self._job_with_results("brief_bot", {"3001": ("FAILED", "x"), "3002": ("UNKNOWN", None)})
        third = self._dispatch(source_job_id=src2, include_unknown=True)
        self.assertEqual(third.status_code, 200, third.text)
        self.assertEqual(sorted(_FakeDispatcher.calls[1:]), ["3001", "3002"])

    def test_ledger_failure_is_fail_closed(self):
        self._user("4001")
        with patch.object(self.db, "acquire_batch_lease", side_effect=RuntimeError("disk full")):
            res = self._dispatch(target_tiers=["WHITE"])
        self.assertEqual(res.status_code, 400)
        self.assertEqual(_FakeDispatcher.calls, [])


class BlockedUserTests(DispatchMonitorTestBase):
    def test_block_user_atomic_audit_and_no_telegram(self):
        self._user("5001")
        with patch("travel_brief.channels.telegram.TelegramChannel", _ForbiddenTransport), \
             patch("travel_brief.channels.telegram_limiter.SafeTelegramDispatcher", _ForbiddenTransport), \
             patch("admin_server.TelegramChannel", _ForbiddenTransport), \
             patch("admin_server.SafeTelegramDispatcher", _ForbiddenTransport):
            res = self.client.post(
                "/api/platform/users/handle-blocked", json={"chat_ids": ["5001", "5001", "nope"], "action": "BLOCK_USER"}
            )
        self.assertEqual(res.status_code, 200, res.text)
        data = res.json()
        self.assertEqual(data["processed"], 2)
        self.assertEqual(data["succeeded"], 1)
        codes = {r["chat_id"]: r["code"] for r in data["results"]}
        self.assertEqual(codes["nope"], "USER_NOT_FOUND")
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("SELECT status FROM users WHERE telegram_user_id='5001'").fetchone()[0], "BLOCKED")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM subscriptions WHERE telegram_user_id='5001' AND status='ACTIVE'").fetchone()[0], 0
            )
            rec = conn.execute("SELECT is_active FROM recipients WHERE chat_id='5001'").fetchone()
            self.assertTrue(rec is None or rec[0] == 0)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM subscription_audit_logs WHERE telegram_user_id='5001' AND action='USER_BLOCKED'"
                ).fetchone()[0],
                1,
            )
        self.assertEqual(resolve_broadcast_targets(self.eng, "brief_bot")["chat_ids"], [])
        with self.assertRaises(KeyError):
            self.eng.block_user("missing")

    def test_unsubscribe_bot_action_and_validation(self):
        self._user("5101")
        res = self.client.post(
            "/api/platform/users/handle-blocked",
            json={"chat_ids": ["5101"], "action": "UNSUBSCRIBE_BOT", "bot_id": "brief_bot"},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["succeeded"], 1)
        self.assertFalse(self.eng.is_user_subscribed("5101", "brief_bot"))
        bad = self.client.post("/api/platform/users/handle-blocked", json={"chat_ids": ["5101"], "action": "DELETE"})
        self.assertEqual(bad.status_code, 400)
        no_bot = self.client.post("/api/platform/users/handle-blocked", json={"chat_ids": ["5101"], "action": "UNSUBSCRIBE_BOT"})
        self.assertEqual(no_bot.status_code, 400)


class AuthAndUiContractTests(DispatchMonitorTestBase):
    def test_new_endpoints_require_token_when_configured(self):
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "tok_123"}):
            self.assertEqual(self.client.get("/api/platform/delivery-monitor").status_code, 401)
            self.assertEqual(
                self.client.post("/api/platform/bots/brief_bot/target-preview", json={}).status_code, 401
            )
            self.assertEqual(
                self.client.post(
                    "/api/platform/users/handle-blocked", json={"chat_ids": ["1"], "action": "BLOCK_USER"}
                ).status_code,
                401,
            )
            ok = self.client.get("/api/platform/delivery-monitor", headers={"X-Admin-Token": "tok_123"})
            self.assertEqual(ok.status_code, 200)

    def test_ui_static_contract(self):
        from market_brief.admin_ui import ADMIN_DASHBOARD_HTML as html

        for needle in (
            'id="bfEditHtml"', 'data-bf-action="toggle-edit"', "✏️ 메시지 직접 편집", "data-bf-tier",
            'id="bfProgressBar"', "async_mode: true", "/target-preview", "function sanitizeTelegramHtml(",
            "'BLOCKQUOTE'", "'tg://'", "id=\"dmKpiDashboard\"", "id=\"dmKpiHistory\"", 'id="dmFailureFeed"',
            'id="dispatchBotFilter"', 'id="dispatchStatusFilter"', "🚨 실패·부분실패만", 'data-jd-action="retry"',
            'data-jd-action="blocked-apply"', "🚫 403 차단", "⏳ 일시 오류", "⚠️ UNKNOWN", "⏱️ 429 제한",
            "/api/platform/users/handle-blocked", "/api/platform/delivery-monitor",
            ".dm-touch { min-height: 44px; min-width: 44px; }",
            ".dm-kpi-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));",
            "addEventListener('input'",
        ):
            self.assertIn(needle, html)

        def section(start: str, end: str) -> str:
            s = html.index(start)
            return html[s:html.index(end, s)]

        new_fragments = [
            section('id="bfTargetBox"', 'class="dispatch-actions-grid"'),
            section('id="bfEditToggle"', "<!-- STEP 3"),
            section('id="jobDetailActions"', 'id="jobDetailList"'),
            section('<div class="dm-filter-row">', '<div class="table-wrap">'),
            section('id="dmKpiDashboard"', "<!-- 1-Row 3-Stat"),
            section("const BF = {", "async function openBriefingModal("),
            section("const ERR_CAT_BADGES", "function debouncedLoadAuditLogs("),
        ]
        for frag in new_fragments:
            self.assertNotIn("onclick", frag)
            self.assertNotIn("onchange", frag)
        js = section("const ERR_CAT_BADGES", "function debouncedLoadAuditLogs(")
        self.assertIn('data-chat-id="${esc(r.chat_id)}"', js)
        self.assertIn("${esc(f.error_detail)}", js)
        sanitizer = section("function sanitizeTelegramHtml(", "function telegramOutboundHtml(")
        self.assertNotIn("setAttribute('on", sanitizer)
        self.assertIn("TG_DROP_TAGS.has(tag)", sanitizer)


if __name__ == "__main__":
    unittest.main()
