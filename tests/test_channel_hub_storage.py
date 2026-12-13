"""Channel Hub (Group A 1:N) storage + publisher tests. Offline only: every send uses a fake transport."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest

from channel_hub.models import GROUP_A_CHANNELS, KST
from channel_hub.publisher import ChannelPublisher
from channel_hub.storage import ChannelHubDatabase, is_quiet_hours
from channel_hub.telegram import (
    build_url_button_markup,
    send_channel_message,
    validate_channel_html,
)

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=KST)
ENV = {"CHANNEL_BOT_TOKEN": "test-token", "CHANNEL_ID_BRIEF": "-1001", "CHANNEL_ID_TRAVEL": "-1002",
       "CHANNEL_ID_CHUNGYAK": "-1003"}
EXPECTED_TABLES = {
    "channel_config", "channel_items", "channel_deliveries", "channel_delivery_events", "channel_reactions",
    "channel_funnel_counts", "channel_hub_leases", "channel_hub_poll_state",
}


class FakeTransport:
    def __init__(self, responses=None, exc: BaseException | None = None):
        self.calls: list[tuple[str, dict, float]] = []
        self.responses = list(responses or [])
        self.exc = exc

    def __call__(self, url, payload, timeout):
        self.calls.append((url, payload, timeout))
        if self.exc is not None:
            raise self.exc
        if self.responses:
            return self.responses.pop(0)
        return 200, {"ok": True, "result": {"message_id": 1000 + len(self.calls)}}


class ChannelHubTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "channel_hub.sqlite3"
        self.db = ChannelHubDatabase(self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def add_item(self, n: int, channel: str = "brief_ch", content_hash: str | None = None):
        return self.db.upsert_item(
            channel, f"it{n}", slug=f"s{n}", source_kind="TEST", source_key=f"k{n}",
            content_hash=content_hash or f"h{n}", text_html=f"<b>item {n}</b> &amp; more",
        )

    def enqueue(self, n: int, channel: str = "brief_ch", mode: str = "AUTO_LIVE", trigger: str = "CRON_TICK"):
        self.add_item(n, channel)
        row, _created = self.db.enqueue_delivery(channel, f"it{n}", dispatch_mode=mode, trigger_context=trigger)
        return row

    def set_spacing(self, seconds: int, channel: str = "brief_ch"):
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("UPDATE channel_config SET min_spacing_seconds = ? WHERE channel_key = ?", (seconds, channel))
            conn.commit()
        finally:
            conn.close()


class SchemaTests(ChannelHubTestBase):
    def test_schema_declares_eight_tables_and_seeds_group_a(self):
        source = (ROOT / "channel_hub" / "storage.py").read_text(encoding="utf-8")
        declared = set(re.findall(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", source))
        self.assertEqual(declared, EXPECTED_TABLES)
        conn = sqlite3.connect(self.path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue(EXPECTED_TABLES <= tables)
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE channel_config SET daily_cap = 51 WHERE channel_key = 'brief_ch'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO channel_config (channel_key, channel_id_env, cta_bot_id, updated_at) "
                             "VALUES ('other_ch', 'X', 'y', 't')")
        finally:
            conn.close()
        channels = self.db.list_channels()
        self.assertEqual([c["channel_key"] for c in channels], list(GROUP_A_CHANNELS))
        for c in channels:
            self.assertEqual((c["daily_cap"], c["quiet_start_kst"], c["quiet_end_kst"], c["min_spacing_seconds"],
                              c["token_env"], c["paused"], c["enabled"]),
                             (50, "22:00", "08:00", 60, "CHANNEL_BOT_TOKEN", 0, 1))
        ChannelHubDatabase(self.path)  # re-init is idempotent
        self.assertEqual(len(self.db.list_channels()), 3)

    def test_upsert_item_bumps_revision_and_keeps_slug(self):
        row, bumped = self.add_item(1)
        self.assertEqual((row["content_revision"], bumped), (1, False))
        row, bumped = self.add_item(1)
        self.assertEqual((row["content_revision"], bumped), (1, False))
        row, bumped = self.db.upsert_item("brief_ch", "it1", slug="changed", source_kind="TEST", source_key="k1",
                                          content_hash="h1-v2", text_html="<b>v2</b>")
        self.assertEqual((row["content_revision"], bumped, row["slug"]), (2, True, "s1"))
        first, created = self.db.enqueue_delivery("brief_ch", "it1")
        again, created_again = self.db.enqueue_delivery("brief_ch", "it1")
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["delivery_id"], again["delivery_id"])
        self.assertEqual(first["content_revision"], 2)


class ClaimTests(ChannelHubTestBase):
    def test_concurrent_claims_yield_at_most_one_row(self):
        self.enqueue(1)
        self.enqueue(2)
        barrier = threading.Barrier(2)
        results: list[tuple] = []
        lock = threading.Lock()

        def worker(name):
            local = ChannelHubDatabase(self.path)
            barrier.wait()
            out = local.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner=name)
            with lock:
                results.append(out)

        threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        reasons = sorted(r[1] for r in results)
        self.assertEqual(reasons, ["CLAIMED", "IN_FLIGHT"])
        self.assertEqual(len(self.db.list_deliveries(status="SENDING")), 1)

    def test_expired_lease_becomes_unknown_and_is_never_resent(self):
        first = self.enqueue(1)
        claimed, reason = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner="a",
                                                                lease_ttl_seconds=120)
        self.assertEqual((reason, claimed["delivery_id"]), ("CLAIMED", first["delivery_id"]))
        old_token = claimed["lease_token"]
        later = T0 + timedelta(minutes=5)
        self.assertEqual(self.db.claim_next_auto_live_delivery("brief_ch", now_kst=later, lease_owner="b"),
                         (None, "NO_PENDING"))
        row = self.db.get_delivery(first["delivery_id"])
        self.assertEqual((row["status"], row["error_code"]), ("UNKNOWN", "LEASE_EXPIRED"))
        self.assertFalse(self.db.mark_delivery_sent(first["delivery_id"], old_token, 1, sent_at=later))
        events = [(e["from_status"], e["to_status"]) for e in self.db.list_delivery_events(first["delivery_id"])]
        self.assertIn(("SENDING", "UNKNOWN"), events)
        second = self.enqueue(2)
        claimed2, reason2 = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=later, lease_owner="b")
        self.assertEqual((reason2, claimed2["delivery_id"]), ("CLAIMED", second["delivery_id"]))
        self.assertTrue(self.db.mark_delivery_sent(second["delivery_id"], claimed2["lease_token"], 2, sent_at=later))
        for minutes in (10, 60, 600):
            self.assertIsNone(self.db.claim_next_auto_live_delivery(
                "brief_ch", now_kst=T0 + timedelta(minutes=minutes), lease_owner="c")[0])
        self.assertEqual(self.db.get_delivery(first["delivery_id"])["status"], "UNKNOWN")

    def test_daily_cap_50_and_non_live_modes_never_consume_it(self):
        self.set_spacing(0)
        publisher = ChannelPublisher(self.db, transport=FakeTransport(), env=ENV)
        self.add_item(0)
        for mode in ("DEMO", "DRY_RUN", "ADMIN_PREVIEW"):
            res = publisher.run_demo_publish("brief_ch", "it0", dispatch_mode=mode)
            self.assertEqual(res.status, "SKIPPED")
        with self.assertRaises(ValueError):
            publisher.run_demo_publish("brief_ch", "it0", dispatch_mode="AUTO_LIVE")
        _live, created = self.db.enqueue_delivery("brief_ch", "it0")
        self.assertTrue(created)  # non-live rows never occupy the AUTO_LIVE slot of a revision
        for i in range(50):
            if i:
                self.enqueue(i)
            now = T0 + timedelta(seconds=i)
            row, reason = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=now, lease_owner="p")
            self.assertEqual(reason, "CLAIMED", f"claim #{i}")
            self.assertEqual(row["dispatch_mode"], "AUTO_LIVE")
            self.assertTrue(self.db.mark_delivery_sent(row["delivery_id"], row["lease_token"], i, sent_at=now))
        self.enqueue(50)
        self.assertEqual(self.db.claim_next_auto_live_delivery("brief_ch", now_kst=T0 + timedelta(minutes=5),
                                                               lease_owner="p"), (None, "DAILY_CAP_REACHED"))
        # other channels have their own cap
        self.enqueue(51, channel="travel_ch")
        self.assertEqual(self.db.claim_next_auto_live_delivery("travel_ch", now_kst=T0, lease_owner="p")[1],
                         "CLAIMED")
        non_live = [d for d in self.db.list_deliveries(channel_key="brief_ch", limit=500)
                    if d["dispatch_mode"] != "AUTO_LIVE"]
        self.assertEqual(sorted(d["dispatch_mode"] for d in non_live), ["ADMIN_PREVIEW", "DEMO", "DRY_RUN"])
        self.assertTrue(all(d["status"] == "SKIPPED" for d in non_live))
        next_day = T0 + timedelta(days=1)
        self.assertEqual(self.db.claim_next_auto_live_delivery("brief_ch", now_kst=next_day, lease_owner="p")[1],
                         "CLAIMED")

    def test_quiet_hours_window(self):
        for hhmm, quiet in (("23:30", True), ("07:59", True), ("22:00", True), ("00:00", True),
                            ("08:00", False), ("21:59", False), ("12:00", False)):
            h, m = map(int, hhmm.split(":"))
            with self.subTest(t=hhmm):
                self.assertEqual(is_quiet_hours(datetime(2026, 12, 14, h, m, tzinfo=KST)), quiet)
        self.enqueue(1)
        self.assertEqual(self.db.claim_next_auto_live_delivery(
            "brief_ch", now_kst=datetime(2026, 12, 14, 23, 30, tzinfo=KST), lease_owner="p"), (None, "QUIET_HOURS"))
        self.assertEqual(self.db.claim_next_auto_live_delivery(
            "brief_ch", now_kst=datetime(2026, 12, 15, 7, 59, tzinfo=KST), lease_owner="p"), (None, "QUIET_HOURS"))
        self.assertEqual(self.db.claim_next_auto_live_delivery(
            "brief_ch", now_kst=datetime(2026, 12, 15, 8, 0, tzinfo=KST), lease_owner="p")[1], "CLAIMED")

    def test_min_spacing_and_retry_after(self):
        first = self.enqueue(1)
        row, _ = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner="p")
        self.assertTrue(self.db.mark_delivery_sent(row["delivery_id"], row["lease_token"], 1, sent_at=T0))
        self.enqueue(2)
        self.assertEqual(self.db.claim_next_auto_live_delivery(
            "brief_ch", now_kst=T0 + timedelta(seconds=30), lease_owner="p"), (None, "SPACING_OR_BACKOFF"))
        t1 = T0 + timedelta(seconds=60)
        row2, reason = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=t1, lease_owner="p")
        self.assertEqual(reason, "CLAIMED")
        self.assertNotEqual(row2["delivery_id"], first["delivery_id"])
        self.assertTrue(self.db.mark_delivery_failed(row2["delivery_id"], row2["lease_token"], "RATE_LIMITED",
                                                     "429", retry_after_seconds=30, now=t1))
        retry_row = self.db.get_delivery(row2["delivery_id"])
        self.assertEqual(retry_row["status"], "PENDING")
        self.assertIsNotNone(retry_row["retry_after_until"])
        self.assertEqual(self.db.claim_next_auto_live_delivery(
            "brief_ch", now_kst=t1 + timedelta(seconds=10), lease_owner="p"), (None, "SPACING_OR_BACKOFF"))
        row3, reason = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=t1 + timedelta(seconds=31),
                                                             lease_owner="p")
        self.assertEqual((reason, row3["delivery_id"], row3["attempt_no"]), ("CLAIMED", row2["delivery_id"], 2))
        events = [e["event_type"] for e in self.db.list_delivery_events(row2["delivery_id"])]
        self.assertIn("RETRY_SCHEDULED", events)
        # terminal FAILED (no retry_after) is never re-claimed
        self.assertTrue(self.db.mark_delivery_failed(row3["delivery_id"], row3["lease_token"], "HTTP_400", "bad"))
        self.assertEqual(self.db.claim_next_auto_live_delivery(
            "brief_ch", now_kst=t1 + timedelta(minutes=10), lease_owner="p"), (None, "NO_PENDING"))

    def test_pause_blocks_claim_and_resume_restores(self):
        pending = self.enqueue(1)
        self.db.set_channel_paused("brief_ch", True, reason="maintenance")
        self.assertEqual(self.db.get_channel("brief_ch")["pause_reason"], "maintenance")
        self.assertEqual(self.db.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner="p"),
                         (None, "PAUSED_OR_DISABLED"))
        self.assertEqual(self.db.get_delivery(pending["delivery_id"])["status"], "PENDING")
        self.db.set_channel_paused("brief_ch", False)
        self.assertIsNone(self.db.get_channel("brief_ch")["pause_reason"])
        self.assertEqual(self.db.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner="p")[1], "CLAIMED")
        with self.assertRaises(ValueError):
            self.db.set_channel_paused("unknown_ch", True)

    def test_startup_never_performs_compensatory_redelivery(self):
        pending = self.enqueue(1)
        transport = FakeTransport()
        publisher = ChannelPublisher(self.db, transport=transport, env=ENV)
        res = publisher.publish_next_auto_live("brief_ch", now_kst=T0, trigger_context="STARTUP_INIT")
        self.assertEqual((res.status, res.reason), ("REFUSED", "STARTUP_COMPENSATORY_BLOCKED"))
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.db.get_delivery(pending["delivery_id"])["status"], "PENDING")
        with self.assertRaises(ValueError):
            self.db.enqueue_delivery("brief_ch", "it1", trigger_context="STARTUP_INIT")
        skipped = self.db.expire_stale_pending_on_startup(now_kst=datetime.now(KST) + timedelta(hours=1))
        self.assertEqual(skipped, 1)
        row = self.db.get_delivery(pending["delivery_id"])
        self.assertEqual((row["status"], row["error_code"]), ("SKIPPED", "STARTUP_STALE_PENDING"))
        res = publisher.publish_next_auto_live("brief_ch", now_kst=T0)
        self.assertEqual((res.status, res.reason), ("IDLE", "NO_PENDING"))
        self.assertEqual(transport.calls, [])

    def test_startup_skips_stale_429_rescheduled_pending(self):
        pending = self.enqueue(1)
        row, reason = self.db.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner="p")
        self.assertEqual(reason, "CLAIMED")
        self.assertTrue(self.db.mark_delivery_failed(row["delivery_id"], row["lease_token"], "RATE_LIMITED",
                                                     "429", retry_after_seconds=30, now=T0))
        retry_row = self.db.get_delivery(pending["delivery_id"])
        self.assertEqual(retry_row["status"], "PENDING")
        self.assertIsNotNone(retry_row["retry_after_until"])
        skipped = self.db.expire_stale_pending_on_startup(now_kst=datetime.now(KST) + timedelta(minutes=16))
        self.assertEqual(skipped, 1)
        row = self.db.get_delivery(pending["delivery_id"])
        self.assertEqual((row["status"], row["error_code"]), ("SKIPPED", "STARTUP_STALE_PENDING"))
        transport = FakeTransport()
        res = ChannelPublisher(self.db, transport=transport, env=ENV).publish_next_auto_live(
            "brief_ch", now_kst=T0 + timedelta(hours=1))
        self.assertEqual((res.status, res.reason), ("IDLE", "NO_PENDING"))
        self.assertEqual(transport.calls, [])

    def test_hub_lease_single_owner(self):
        token = self.db.acquire_hub_lease("publisher", "a", ttl_seconds=60, now=T0)
        self.assertIsNotNone(token)
        self.assertIsNone(self.db.acquire_hub_lease("publisher", "b", ttl_seconds=60, now=T0 + timedelta(seconds=10)))
        self.assertIsNotNone(self.db.acquire_hub_lease("publisher", "b", now=T0 + timedelta(seconds=61)))
        self.assertFalse(self.db.release_hub_lease("publisher", token))

    def test_reactions_and_funnel(self):
        self.assertEqual(self.db.record_reaction_snapshot("brief_ch", 77, {"👍": 3, "🔥": 1}, observed_at=T0), 2)
        self.db.record_reaction_snapshot("brief_ch", 77, {"👍": 5}, observed_at=T0)
        conn = sqlite3.connect(self.path)
        try:
            n = conn.execute("SELECT total_count FROM channel_reactions WHERE emoji = '👍'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 5)
        self.db.increment_funnel_count("brief_ch", "s1", item_id="it1", now_kst=T0)
        row = self.db.increment_funnel_count("brief_ch", "s1", now_kst=T0)
        self.assertEqual((row["entry_count"], row["item_id"], row["entry_date_kst"]), (2, "it1", "2026-12-14"))


class PublisherTests(ChannelHubTestBase):
    def test_successful_send_uses_single_cta_button(self):
        pending = self.enqueue(1)
        transport = FakeTransport([(200, {"ok": True, "result": {"message_id": 77}})])
        res = ChannelPublisher(self.db, transport=transport, env=ENV).publish_next_auto_live("brief_ch", now_kst=T0)
        self.assertEqual((res.status, res.provider_message_id), ("SENT", 77))
        row = self.db.get_delivery(pending["delivery_id"])
        self.assertEqual((row["status"], row["provider_message_id"]), ("SENT", 77))
        url, payload, _timeout = transport.calls[0]
        self.assertIn("/bottest-token/sendMessage", url)
        self.assertEqual((payload["chat_id"], payload["parse_mode"]), ("-1001", "HTML"))
        keyboard = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(keyboard), 1)
        self.assertEqual(len(keyboard[0]), 1)
        self.assertEqual(keyboard[0][0]["url"], "https://t.me/kw_brief_bot?start=ch_s1")

    def test_ambiguous_network_error_marks_unknown_terminal(self):
        pending = self.enqueue(1)
        transport = FakeTransport(exc=TimeoutError("timed out"))
        publisher = ChannelPublisher(self.db, transport=transport, env=ENV)
        res = publisher.publish_next_auto_live("brief_ch", now_kst=T0)
        self.assertEqual((res.status, res.reason), ("UNKNOWN", "TIMEOUT"))
        self.assertEqual(self.db.get_delivery(pending["delivery_id"])["status"], "UNKNOWN")
        for minutes in (1, 30, 120):
            res = publisher.publish_next_auto_live("brief_ch", now_kst=T0 + timedelta(minutes=minutes))
            self.assertEqual(res.status, "IDLE")
        self.assertEqual(len(transport.calls), 1)

    def test_server_error_is_unknown_and_429_is_retry_scheduled(self):
        self.enqueue(1)
        transport = FakeTransport([(502, {"ok": False, "description": "Bad Gateway"}),
                                   (429, {"ok": False, "parameters": {"retry_after": 5}})])
        publisher = ChannelPublisher(self.db, transport=transport, env=ENV)
        self.assertEqual(publisher.publish_next_auto_live("brief_ch", now_kst=T0).status, "UNKNOWN")
        second = self.enqueue(2)
        res = publisher.publish_next_auto_live("brief_ch", now_kst=T0 + timedelta(minutes=2))
        self.assertEqual((res.status, res.retry_after), ("RETRY_SCHEDULED", 5))
        self.assertEqual(self.db.get_delivery(second["delivery_id"])["status"], "PENDING")

    def test_invalid_cta_fails_closed_without_sending(self):
        pending = self.enqueue(1)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("UPDATE channel_config SET cta_bot_username = '' WHERE channel_key = 'brief_ch'")
            conn.commit()
        finally:
            conn.close()
        transport = FakeTransport()
        res = ChannelPublisher(self.db, transport=transport, env=ENV).publish_next_auto_live("brief_ch", now_kst=T0)
        self.assertEqual((res.status, res.reason, res.delivery_id), ("FAILED", "INVALID_CTA", pending["delivery_id"]))
        self.assertEqual(transport.calls, [])
        row = self.db.get_delivery(pending["delivery_id"])
        self.assertEqual((row["status"], row["error_code"]), ("FAILED", "INVALID_CTA"))

    def test_lease_lost_during_send_reports_unknown(self):
        pending = self.enqueue(1)
        db = self.db

        class ExpiringTransport(FakeTransport):
            def __call__(self, url, payload, timeout):
                # another worker observes the expired lease mid-flight and resolves it to terminal UNKNOWN
                db.expire_stale_sending(now_kst=T0 + timedelta(minutes=10))
                return super().__call__(url, payload, timeout)

        transport = ExpiringTransport([(200, {"ok": True, "result": {"message_id": 55}})])
        res = ChannelPublisher(self.db, transport=transport, env=ENV).publish_next_auto_live("brief_ch", now_kst=T0)
        self.assertEqual((res.status, res.reason, res.delivery_id), ("UNKNOWN", "LEASE_LOST", pending["delivery_id"]))
        self.assertEqual(len(transport.calls), 1)
        row = self.db.get_delivery(pending["delivery_id"])
        self.assertEqual((row["status"], row["error_code"]), ("UNKNOWN", "LEASE_EXPIRED"))
        self.assertIsNone(row["provider_message_id"])

    def test_missing_credentials_never_claims_or_sends(self):
        pending = self.enqueue(1)
        transport = FakeTransport()
        res = ChannelPublisher(self.db, transport=transport, env={}).publish_next_auto_live("brief_ch", now_kst=T0)
        self.assertEqual((res.status, res.reason), ("BLOCKED", "MISSING_CHANNEL_CREDENTIALS"))
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.db.get_delivery(pending["delivery_id"])["status"], "PENDING")

    def test_render_preview_is_read_only(self):
        self.add_item(1)
        preview = ChannelPublisher(self.db, transport=FakeTransport(), env=ENV).render_preview("brief_ch", "s1")
        self.assertTrue(preview["valid"])
        self.assertEqual(preview["visible_length"], len("item 1 & more"))
        self.assertEqual(self.db.list_deliveries(), [])
        self.assertIsNone(ChannelPublisher(self.db, env=ENV).render_preview("brief_ch", "missing"))

    def test_telegram_helpers_guard_without_network(self):
        self.assertEqual(validate_channel_html("x" * 1801), (False, "VISIBLE_TOO_LONG"))
        self.assertEqual(validate_channel_html("<b>ok</b>"), (True, "OK"))
        self.assertEqual(validate_channel_html("   "), (False, "EMPTY_TEXT"))
        res = send_channel_message("", "-1001", "<b>hi</b>")  # empty token -> no transport, no network
        self.assertEqual((res.status, res.error_code), ("FAILED", "MISSING_CHANNEL_CREDENTIALS"))
        with self.assertRaises(ValueError):
            build_url_button_markup("go", "javascript:alert(1)")
        transport = FakeTransport([(403, {"ok": False, "description": "Forbidden"})])
        res = send_channel_message("t", "-1001", "<b>hi</b>", transport=transport)
        self.assertEqual((res.status, res.error_code), ("FAILED", "HTTP_403"))


if __name__ == "__main__":
    unittest.main()
