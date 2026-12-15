"""chungyak_bot: 3-State eligibility, ledger/lease invariants, quiet hours & 08:00 window, [TG-01/02/04/05/06],
alerts.sqlite3 subscription gate, Admin sidecar read-only APIs. No network, no Telegram I/O, temp DBs only."""
from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from chungyak_brief.channels.telegram import (
    MAX_HTML_CHARS,
    MAX_VISIBLE_CHARS,
    ChungyakTelegramChannel,
    callback_ok,
    measure_message,
    render_notice_block,
    split_blocks,
    within_limits,
)
from chungyak_brief.channels.telegram_limiter import SafeTelegramDispatcher, TelegramRateLimiter
from chungyak_brief.collector import ChungyakCollector, sample_notices
from chungyak_brief.eligibility import EligibilityEngine, should_notify
from chungyak_brief import interactive_bot as ib
from chungyak_brief.interactive_bot import (
    ChungyakAlertService,
    ChungyakInteractiveBot,
    _btn,
    build_demo_dispatcher,
    filter_regular_notices,
    in_morning_window,
    is_private_chat,
    is_quiet_hours,
    next_morning_slot,
    parse_condition_text,
)
from chungyak_brief.models import (
    AccountType,
    ChannelType,
    ChungyakNotice,
    DeliveryStatus,
    EligibilityStatus,
    HouseType,
    NoticeType,
    RegularSubPrefs,
    StrategyState,
    TriggerContext,
    UserProfile,
)
from chungyak_brief.storage.db import (
    REGULAR_SUB_MIGRATIONS,
    ChungyakDatabase,
    SubscriptionGateBlocked,
    load_active_chat_ids,
)

KST = ZoneInfo("Asia/Seoul")
ROOT = Path(__file__).resolve().parents[1]
XSS = "<script>alert(1)</script>&\"'"


def kst(y: int, mo: int, d: int, h: int, mi: int) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=KST)


def make_notice(key: str = "T1", **kw) -> ChungyakNotice:
    base = dict(
        notice_key=f"APT_GENERAL:{key}:{key}",
        notice_type=NoticeType.APT_GENERAL,
        house_name=f"테스트 단지 {key}",
        region_sido="경기",
        region_sigungu="화성시",
        is_regulated=False,
        min_price_eok=Decimal("5.2"),
        min_area_m2=Decimal("74.5"),
        receipt_start=date(2026, 12, 2),
        receipt_end=date(2026, 12, 31),
        homepage_url="https://www.applyhome.co.kr",
    )
    base.update(kw)
    return ChungyakNotice(**base).ensure_hash()


ELIGIBLE_FIELDS = dict(
    residence_sido="경기", residence_years=3, is_homeless=True, is_household_head=True,
    account_months=24, deposit_manwon=600, payment_count=24, max_price_eok=Decimal("6"),
    account_type=AccountType.COMPREHENSIVE,  # 통장 종류 미입력이면 공공/민영은 PARTIAL_UNKNOWN
)


def eligible_profile(chat_id: str = "c1", **kw) -> UserProfile:
    fields = dict(ELIGIBLE_FIELDS)
    fields.update(kw)
    return UserProfile(chat_id=chat_id, **fields)


def sends(channel: ChungyakTelegramChannel) -> list[dict]:
    return [p for m, p in channel.call_log if m == "sendMessage"]


def fast_dispatcher(sleeps: list | None = None) -> SafeTelegramDispatcher:
    rec = sleeps if sleeps is not None else []
    limiter = TelegramRateLimiter(max_global_rate=1000.0, min_chat_interval=0.0, sleep=lambda _s: None)
    return SafeTelegramDispatcher(rate_limiter=limiter, sleep=rec.append)


# =========================================================================================================
# 3-State eligibility
# =========================================================================================================
class EligibilityTests(unittest.TestCase):
    def setUp(self):
        self.engine = EligibilityEngine()
        self.notice = make_notice()

    def test_eligible(self):
        res = self.engine.evaluate(self.notice, eligible_profile())
        self.assertEqual(res.status, EligibilityStatus.ELIGIBLE, res)
        self.assertEqual(res.unknowns, [])
        self.assertTrue(should_notify(res, eligible_profile()))

    def test_partial_unknown_when_answer_missing(self):
        res = self.engine.evaluate(self.notice, eligible_profile(account_months=None))
        self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
        self.assertIn("청약통장 가입기간", res.unknowns)

    def test_ineligible_hard_fail(self):
        res = self.engine.evaluate(self.notice, eligible_profile(max_price_eok=Decimal("5.1")))
        self.assertEqual(res.status, EligibilityStatus.INELIGIBLE)
        self.assertFalse(should_notify(res, eligible_profile()))
        res2 = self.engine.evaluate(self.notice, eligible_profile(account_months=6))
        self.assertEqual(res2.status, EligibilityStatus.INELIGIBLE)

    def test_all_null_profile_is_partial_unknown_and_not_notified(self):
        empty = UserProfile(chat_id="e1")
        self.assertTrue(empty.is_empty())
        for notice in [self.notice] + sample_notices():
            if notice.house_type != HouseType.APT:
                continue
            with self.subTest(notice=notice.notice_key):
                res = self.engine.evaluate(notice, empty)
                self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
                self.assertIn("프로필 미입력", res.unknowns)
                self.assertFalse(should_notify(res, empty))  # no region interest -> no nationwide spam

    def test_partial_unknown_notifies_only_with_region_interest(self):
        p = UserProfile(chat_id="r1", preferred_regions=["경기"])
        res = self.engine.evaluate(self.notice, p)
        self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
        self.assertTrue(should_notify(res, p))

    def test_max_price_decimal_boundary_and_roundtrip(self):
        equal = self.engine.evaluate(self.notice, eligible_profile(max_price_eok=Decimal("5.20")))
        self.assertEqual(equal.status, EligibilityStatus.ELIGIBLE)
        below = self.engine.evaluate(self.notice, eligible_profile(max_price_eok=Decimal("5.19999999999999999")))
        self.assertEqual(below.status, EligibilityStatus.INELIGIBLE)
        db = ChungyakDatabase(":memory:")
        try:
            prof = db.update_profile("d1", max_price_eok=Decimal("5.20"))
            self.assertIsInstance(prof.max_price_eok, Decimal)
            self.assertEqual(prof.max_price_eok, Decimal("5.2"))
            with db._read() as conn:
                raw = conn.execute("SELECT max_price_eok, typeof(max_price_eok) t FROM chungyak_user_profiles").fetchone()
            self.assertEqual((raw[0], raw[1]), ("5.2", "text"))
        finally:
            db.close()

    def test_officetel_excluded_by_default(self):
        ofc = make_notice("O1", house_type=HouseType.OFFICETEL)
        res = self.engine.evaluate(ofc, eligible_profile())
        self.assertEqual(res.status, EligibilityStatus.INELIGIBLE)
        self.assertTrue(any("오피스텔" in r for r in res.reasons))
        opted = self.engine.evaluate(ofc, eligible_profile(include_officetel=True))
        self.assertFalse(any("오피스텔" in r for r in opted.reasons))
        self.assertNotIn("URBTY_OFCTL", ChungyakCollector().sources(include_officetel=False))
        self.assertIn("URBTY_OFCTL", ChungyakCollector().sources(include_officetel=True))


# =========================================================================================================
# Storage: content_hash amendment, atomic lease, UNKNOWN terminal
# =========================================================================================================
class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = ChungyakDatabase(":memory:")

    def tearDown(self):
        self.db.close()

    def test_content_hash_amendment(self):
        n = make_notice()
        self.assertEqual(self.db.upsert_notice(replace(n)), "NEW")
        self.assertEqual(self.db.upsert_notice(replace(n)), "UNCHANGED")
        amended = replace(n, receipt_end=date(2027, 1, 5))
        self.assertEqual(self.db.upsert_notice(amended), "AMENDED")
        stored = self.db.get_notice(n.notice_key)
        self.assertEqual(stored.revision, 2)
        self.assertNotEqual(stored.content_hash, n.content_hash)
        self.assertEqual(n.compute_content_hash(), replace(n).compute_content_hash())  # deterministic
        # a SENT old revision does not suppress the amended revision
        lease = self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                         channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
        self.db.finalize_delivery(lease["delivery_key"], lease["lease_token"], DeliveryStatus.SENT)
        self.assertTrue(self.db.is_notice_delivered("c1", n.notice_key, n.content_hash))
        self.assertFalse(self.db.is_notice_delivered("c1", n.notice_key, stored.content_hash))

    def test_reserve_is_exclusive_across_channels_and_fenced(self):
        n = make_notice()
        first = self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                         channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
        self.assertEqual(first["status"], "PENDING")
        again = self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                         channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
        self.assertIsNone(again)
        other = self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                         channel=ChannelType.REGULAR_DAILY, trigger_context="CRON_TICK")
        self.assertIsNone(other)
        self.assertFalse(self.db.finalize_delivery(first["delivery_key"], "wrong-token", DeliveryStatus.SENT))
        self.assertTrue(self.db.finalize_delivery(first["delivery_key"], first["lease_token"], DeliveryStatus.SENT))
        self.assertFalse(self.db.finalize_delivery(first["delivery_key"], first["lease_token"], DeliveryStatus.FAILED))

    def test_atomic_lease_claim_under_concurrency(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            ChungyakDatabase(path)
            n = make_notice()
            results: list = []
            barrier = threading.Barrier(8)

            def worker():
                db = ChungyakDatabase(path)
                barrier.wait()
                results.append(db.reserve_delivery(
                    chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                    channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK"))

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            self.assertEqual(sum(1 for r in results if r is not None), 1)

            # QUEUED_MORNING claim: a second claimer gets nothing.
            db = ChungyakDatabase(path)
            m = make_notice("Q1")
            db.reserve_delivery(chat_id="c2", notice_key=m.notice_key, content_hash=m.content_hash,
                                channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK",
                                queue_until_kst="2026-11-25 08:00:00")
            claimed = db.claim_queued_morning("2026-11-25 08:00:00")
            self.assertEqual(len(claimed), 1)
            self.assertEqual(db.claim_queued_morning("2026-11-25 08:00:00"), [])

    def test_unknown_is_terminal_and_lease_expiry_becomes_unknown(self):
        n = make_notice()
        lease = self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                         channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
        self.db.finalize_delivery(lease["delivery_key"], lease["lease_token"], DeliveryStatus.UNKNOWN, error_detail="timeout")
        for ch in ChannelType:
            self.assertIsNone(self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                                       channel=ch, trigger_context="CRON_TICK"))
        t0 = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)
        m = make_notice("L1")
        lease2 = self.db.reserve_delivery(chat_id="c1", notice_key=m.notice_key, content_hash=m.content_hash,
                                          channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK", now=t0)
        self.assertEqual(self.db.sweep_expired_leases(now=t0 + timedelta(seconds=200)), 1)
        self.assertEqual(self.db.get_delivery(lease2["delivery_key"])["status"], "UNKNOWN")
        self.assertIsNone(self.db.reserve_delivery(chat_id="c1", notice_key=m.notice_key, content_hash=m.content_hash,
                                                   channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK"))

    def test_failed_is_retryable_but_bounded(self):
        n = make_notice()
        for attempt in range(1, 4):
            lease = self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                             channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
            self.assertIsNotNone(lease, attempt)
            self.db.finalize_delivery(lease["delivery_key"], lease["lease_token"], DeliveryStatus.FAILED, error_detail="400")
        self.assertIsNone(self.db.reserve_delivery(chat_id="c1", notice_key=n.notice_key, content_hash=n.content_hash,
                                                   channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK"))


# =========================================================================================================
# Alert service: quiet hours, 08:00~08:15 window, STARTUP_INIT, UNKNOWN no-retry, regular dedup
# =========================================================================================================
class _ServiceBase(unittest.TestCase):
    def setUp(self):
        self.db = ChungyakDatabase(":memory:")
        self.db.upsert_notice(make_notice())
        self.db.update_profile("c1", **ELIGIBLE_FIELDS)
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.active = {"c1"}

    def tearDown(self):
        self.db.close()

    def service(self, channel=None, provider="default") -> ChungyakAlertService:
        prov = (lambda: self.active) if provider == "default" else provider
        return ChungyakAlertService(db=self.db, channel=channel or self.channel, dispatcher=fast_dispatcher(),
                                    active_chat_ids_provider=prov)


class QuietHoursTests(_ServiceBase):
    def test_time_policy_boundaries(self):
        cases = {(21, 59): False, (22, 0): True, (7, 29): True, (7, 30): False, (7, 59): False, (8, 0): False}
        for (h, m), quiet in cases.items():
            with self.subTest(t=f"{h:02d}:{m:02d}"):
                self.assertEqual(is_quiet_hours(kst(2026, 11, 25, h, m)), quiet)
        windows = {(7, 59): False, (8, 0): True, (8, 14): True, (8, 15): False}
        for (h, m), inside in windows.items():
            with self.subTest(w=f"{h:02d}:{m:02d}"):
                self.assertEqual(in_morning_window(kst(2026, 11, 25, h, m)), inside)
        self.assertEqual(next_morning_slot(kst(2026, 11, 24, 22, 0)), kst(2026, 11, 25, 8, 0))
        self.assertEqual(next_morning_slot(kst(2026, 11, 25, 7, 29)), kst(2026, 11, 25, 8, 0))

    def test_2159_sends_immediately(self):
        st = self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 21, 59))
        self.assertEqual(st["custom"]["sent"], 1)
        self.assertEqual(len(sends(self.channel)), 1)

    def test_2200_queues_then_morning_window_sequence(self):
        svc = self.service()
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 22, 0))
        self.assertEqual(st["custom"]["queued_morning"], 1)
        self.assertEqual(sends(self.channel), [])
        rows = self.db.list_deliveries(status="QUEUED_MORNING")
        self.assertEqual([r["scheduled_at_kst"] for r in rows], ["2026-11-25 08:00:00"])
        for h, m in ((7, 29), (7, 30), (7, 59)):
            svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, h, m))
            self.assertEqual(sends(self.channel), [], f"{h}:{m}")
        st8 = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 8, 0))
        self.assertEqual(st8["morning_bundle"]["sent"], 1)
        self.assertEqual(len(sends(self.channel)), 1)
        self.assertEqual(self.db.list_deliveries()[0]["status"], "SENT")
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 8, 5))
        self.assertEqual(len(sends(self.channel)), 1)  # idempotent

    def test_0814_still_sends(self):
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 23, 10))
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 8, 14))
        self.assertEqual(st["morning_bundle"]["sent"], 1)

    def test_0815_window_missed_no_compensation(self):
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 23, 10))
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 8, 15))
        self.assertEqual(st["window_missed"], 1)
        self.assertEqual(sends(self.channel), [])
        row = self.db.list_deliveries()[0]
        self.assertEqual(row["status"], "FAILED")
        self.assertTrue(row["error_detail"].startswith("WINDOW_MISSED"))
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 8, 16))
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(sends(self.channel), [])

    def test_startup_init_never_sends(self):
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 23, 10))
        inside = svc.run_tick(TriggerContext.STARTUP_INIT, now=kst(2026, 11, 25, 8, 5))
        self.assertEqual(sends(self.channel), [])
        self.assertEqual(inside["morning_bundle"]["sent"], 0)
        outside = svc.run_tick(TriggerContext.STARTUP_INIT, now=kst(2026, 11, 25, 8, 20))
        self.assertEqual(outside["window_missed"], 1)
        self.assertEqual(sends(self.channel), [])
        # A fresh match at STARTUP_INIT during the day is not sent either.
        self.db.upsert_notice(make_notice("S2"))
        svc.run_tick(TriggerContext.STARTUP_INIT, now=kst(2026, 11, 25, 14, 0))
        self.assertEqual(sends(self.channel), [])

    def test_manual_trigger_does_not_flush_morning_queue(self):
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 23, 10))
        svc.run_tick(TriggerContext.MANUAL, now=kst(2026, 11, 25, 8, 5))
        self.assertEqual(sends(self.channel), [])


class _TimeoutChannel(ChungyakTelegramChannel):
    def __init__(self):
        super().__init__(token="", dry_run=True)
        self.attempts = 0

    def send_message(self, chat_id, text, reply_markup=None):
        self.attempts += 1
        raise TimeoutError("read timed out")


class DedupTests(_ServiceBase):
    def test_custom_sent_suppresses_regular_digest(self):
        self.db.set_regular_sub("c1", True)
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        self.assertEqual(len(sends(self.channel)), 1)
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st["regular_daily"]["chats"], 0)
        self.assertEqual(len(sends(self.channel)), 1)

    def test_regular_digest_once_then_custom_suppressed(self):
        self.db.set_regular_sub("c1", True)
        svc = self.service()
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st["regular_daily"]["sent"], 1)
        self.assertEqual(st["custom"]["matched"], 0)
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 2))
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 27, 8, 1))
        self.assertEqual(len(sends(self.channel)), 1)
        self.assertEqual([r["channel_type"] for r in self.db.list_deliveries()], ["REGULAR_DAILY"])

    def test_timeout_unknown_never_retried(self):
        self.db.set_regular_sub("c1", True)
        ch = _TimeoutChannel()
        svc = self.service(channel=ch)
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        self.assertEqual(st["custom"]["unknown"], 1)
        self.assertEqual(self.db.list_deliveries()[0]["status"], "UNKNOWN")
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 5))
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(ch.attempts, 1)

    def test_inactive_subscriber_gets_nothing(self):
        self.active = set()
        self.db.set_regular_sub("c1", True)
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(sends(self.channel), [])

    def test_dry_run_plans_without_writes(self):
        svc = ChungyakAlertService(db=self.db, channel=self.channel, dispatcher=fast_dispatcher(),
                                   active_chat_ids_provider=lambda: self.active, dry_run=True)
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        self.assertEqual(len(st["planned"]), 1)
        self.assertEqual(self.db.list_deliveries(), [])
        self.assertEqual(sends(self.channel), [])


# =========================================================================================================
# alerts.sqlite3 active-subscription cross-check (Fail-Closed)
# =========================================================================================================
class SubscriptionGateTests(unittest.TestCase):
    def _alerts_db(self, path: Path) -> None:
        conn = sqlite3.connect(str(path))
        try:
            conn.executescript(
                """CREATE TABLE users (telegram_user_id TEXT PRIMARY KEY, status TEXT);
                   CREATE TABLE subscriptions (telegram_user_id TEXT, bot_id TEXT, status TEXT);"""
            )
            conn.executemany("INSERT INTO users VALUES (?, ?)",
                             [("c1", "ACTIVE"), ("c2", "ACTIVE"), ("c3", "ACTIVE"), ("c4", "SUSPENDED"), ("c5", "GRACE_PERIOD")])
            conn.executemany("INSERT INTO subscriptions VALUES (?, ?, ?)", [
                ("c1", "chungyak_bot", "ACTIVE"), ("c2", "chungyak_bot", "CANCELLED"), ("c3", "brief_bot", "ACTIVE"),
                ("c4", "chungyak_bot", "ACTIVE"), ("c5", "chungyak_bot", "GRACE_PERIOD"),
            ])
            conn.commit()
        finally:
            conn.close()

    def test_cross_check_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            alerts = Path(tmp) / "alerts.sqlite3"
            with self.assertRaises(SubscriptionGateBlocked):
                load_active_chat_ids(alerts)
            sqlite3.connect(str(alerts)).close()  # empty file: tables missing
            with self.assertRaises(SubscriptionGateBlocked):
                load_active_chat_ids(alerts)
            alerts.unlink()
            self._alerts_db(alerts)
            self.assertEqual(load_active_chat_ids(alerts), {"c1", "c5"})

    def test_service_blocked_when_gate_unavailable(self):
        db = ChungyakDatabase(":memory:")
        try:
            db.upsert_notice(make_notice())
            db.update_profile("c1", **ELIGIBLE_FIELDS)
            ch = ChungyakTelegramChannel(token="", dry_run=True)

            def boom():
                raise SubscriptionGateBlocked("alerts DB not found")

            for provider in (boom, None):
                svc = ChungyakAlertService(db=db, channel=ch, dispatcher=fast_dispatcher(),
                                           active_chat_ids_provider=provider)
                st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
                self.assertTrue(st["blocked"])
            self.assertEqual(sends(ch), [])
            self.assertEqual(db.list_deliveries(), [])
        finally:
            db.close()


# =========================================================================================================
# [TG-04] Interactive bot: ACK first, 64-byte callbacks, in-place confirm, commands
# =========================================================================================================
class InteractiveTests(unittest.TestCase):
    def setUp(self):
        self.db = ChungyakDatabase(":memory:")
        for n in sample_notices():
            self.db.upsert_notice(n)
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, include_samples=True,
                                          today_provider=lambda: date(2026, 11, 24))

    def tearDown(self):
        self.db.close()

    def cb(self, data: str, cq_id: str = "q1", chat: str = "u1"):
        return self.bot.handle_update({"callback_query": {"id": cq_id, "data": data,
                                                          "message": {"chat": {"id": chat}, "message_id": 7}}})

    def test_ack_precedes_any_db_work_and_is_sent_once(self):
        order: list[str] = []
        orig_ensure, orig_update = self.db.ensure_profile, self.db.update_profile

        def spy(name, fn):
            def inner(*a, **k):
                order.append(name)
                self.assertIn("answerCallbackQuery", [m for m, _ in self.channel.call_log], "ACK must come first")
                return fn(*a, **k)
            return inner

        self.db.ensure_profile = spy("ensure", orig_ensure)
        self.db.update_profile = spy("update", orig_update)
        self.assertEqual(self.cb("cy:sido:SEL", "q-ack"), "sido")
        acks = [p for m, p in self.channel.call_log if m == "answerCallbackQuery"]
        self.assertEqual([a["callback_query_id"] for a in acks], ["q-ack"])
        self.assertEqual(self.channel.call_log[0][0], "answerCallbackQuery")
        self.assertIn("update", order)
        self.assertEqual(self.db.get_profile("u1").residence_sido, "서울")

    def test_ack_even_for_foreign_or_locked_callbacks(self):
        self.bot.access_checker = lambda _c: False
        self.assertEqual(self.cb("cy:home", "q-locked"), "locked")
        self.assertIsNone(self.cb("zz:other", "q-foreign"))
        acked = [p["callback_query_id"] for m, p in self.channel.call_log if m == "answerCallbackQuery"]
        self.assertEqual(acked, ["q-locked", "q-foreign"])
        self.assertIsNone(self.db.get_profile("u1"))  # locked user: no state mutation

    def test_every_callback_is_ascii_and_within_64_bytes(self):
        profile = self.db.update_profile("u1", preferred_regions=["서울", "경기"], special_types=["NEWLYWED"])
        profile = self.db.update_profile("u1", chungyak_score=84, birth_year=2025)  # stepper edges
        views = [self.bot.render_home(profile), self.bot.render_settings(profile), self.bot.render_regular(profile),
                 self.bot.render_list(profile), self.bot.render_custom(profile), self.bot.render_advanced(profile),
                 self.bot.render_regular_regions("u1"), self.bot.render_regular_price("u1")]
        views += [self.bot.render_question(profile, f) for f in ("sido", "rg", "sp", "ry", "hl", "hh", "acct", "dep", "pay",
                                                                  "price", "atype", "score", "birth", "ramt")]
        count = 0
        for _text, markup in views:
            for row in markup["inline_keyboard"]:
                for btn in row:
                    if "url" in btn:  # 🌐 web buttons appear only when REPORT_BASE_URL is configured
                        self.assertTrue(btn["url"].startswith(("https://", "http://")), btn)
                        self.assertNotIn("callback_data", btn)
                        continue
                    data = btn["callback_data"]
                    count += 1
                    self.assertTrue(data.startswith("cy:"), data)
                    self.assertTrue(callback_ok(data), data)
                    self.assertLessEqual(len(data.encode("ascii")), 64)
        self.assertGreater(count, 40)
        with self.assertRaises(ValueError):
            _btn("x", "cy:" + "a" * 62)
        with self.assertRaises(ValueError):
            _btn("x", "cy:지역")

    def test_reset_requires_in_place_confirm(self):
        self.db.update_profile("u1", residence_sido="서울")
        self.db.update_regular_prefs("u1", enabled=True, regions=["부산"], areas=["84"])
        self.cb("cy:reset:ask", "r1")
        self.assertEqual(self.db.get_profile("u1").residence_sido, "서울")
        confirm = [p for m, p in self.channel.call_log if m == "editMessageText"][-1]
        datas = [b["callback_data"] for row in confirm["reply_markup"]["inline_keyboard"] for b in row]
        self.assertEqual(datas, ["cy:reset:do", "cy:custom"])
        self.cb("cy:reset:do", "r2")
        self.assertIsNone(self.db.get_profile("u1").residence_sido)
        # 맞춤 초기화는 정기알림 구독/필터를 건드리지 않는다
        prefs = self.db.get_regular_prefs("u1")
        self.assertEqual((prefs.is_enabled, prefs.regions, prefs.areas), (True, ["부산"], ["84"]))

    def test_regular_off_requires_confirm(self):
        self.db.set_regular_sub("u1", True)
        self.cb("cy:reg:off", "g1")
        self.assertTrue(self.db.get_regular_sub("u1"))
        self.cb("cy:reg:offok", "g2")
        self.assertFalse(self.db.get_regular_sub("u1"))
        self.cb("cy:reg:on", "g3")
        self.assertTrue(self.db.get_regular_sub("u1"))

    def test_commands_start_custom_regular_today(self):
        for text, expect in (("/start", "/start"), ("/custom", "/custom"), ("/regular@ChungyakBot", "/regular"),
                             ("/today", "/today"), ("/help", "/help"), ("hello", None)):
            with self.subTest(cmd=text):
                self.assertEqual(self.bot.handle_update({"message": {"chat": {"id": "u2"}, "text": text}}), expect)
        msgs = sends(self.channel)
        self.assertEqual(len(msgs), 5)
        self.assertIn("청약 알림 구독", msgs[0]["text"])  # /start = Role Hub
        self.assertIn("맞춤알림", msgs[1]["text"])
        self.assertIn("정기알림", msgs[2]["text"])
        self.assertIn("진행중 공고", msgs[3]["text"])
        for m in msgs:
            self.assertTrue(within_limits(m["text"]))

    def test_edit_not_modified_is_ignored(self):
        ch = ChungyakTelegramChannel(token="", dry_run=True)

        def not_modified(method, payload, timeout=None):
            ch.call_log.append((method, payload))
            if method == "editMessageText":
                raise RuntimeError("Telegram HTTP 400: Bad Request: message is not modified")
            return {"ok": True, "result": {"message_id": 1}}

        ch._api_call = not_modified
        res = ch.safe_edit_or_send("u1", 5, "same")
        self.assertTrue(res.get("not_modified"))
        self.assertEqual([m for m, _ in ch.call_log], ["editMessageText"])


# =========================================================================================================
# [TG-01/02] HTML size split & escape
# =========================================================================================================
class TemplateTests(unittest.TestCase):
    def test_split_respects_limits_and_keeps_every_block_once(self):
        notices = [make_notice(f"X{i}", house_name=f"{XSS} 단지 {i}" * 2, region_sigungu=XSS,
                               homepage_url="https://www.applyhome.co.kr/?a=1&b=<2>") for i in range(40)]
        blocks = [render_notice_block(n) for n in notices]
        parts = split_blocks("📋 <b>헤더</b>", blocks, "ℹ️ 꼬리말")
        self.assertGreater(len(parts), 1)
        seen = []
        for html_text, idxs in parts:
            visible, raw = measure_message(html_text)
            self.assertLessEqual(visible, MAX_VISIBLE_CHARS)
            self.assertLessEqual(raw, MAX_HTML_CHARS)
            self.assertNotIn("<script>", html_text)
            self.assertIn("&lt;script&gt;", html_text)
            seen.extend(idxs)
        self.assertEqual(sorted(seen), list(range(40)))

    def test_only_allowed_tags_and_https_links(self):
        n = make_notice("J1", house_name=XSS, homepage_url="javascript:alert(1)")
        html_text = render_notice_block(n, EligibilityEngine().evaluate(n, UserProfile(chat_id="z")))
        self.assertNotIn("<a ", html_text)
        import re
        tags = set(re.findall(r"</?([a-zA-Z]+)", html_text))
        self.assertTrue(tags <= {"b", "i", "code", "pre", "a"}, tags)
        ok = render_notice_block(make_notice("J2"))
        self.assertIn('<a href="https://www.applyhome.co.kr">', ok)


# =========================================================================================================
# [TG-05] Safe dispatcher: 429 retry, timeout UNKNOWN
# =========================================================================================================
class _ScriptedChannel:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def send_message(self, chat_id, text, reply_markup=None):
        self.calls += 1
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


class DispatcherTests(unittest.TestCase):
    def test_429_retry_after_then_sent(self):
        sleeps: list = []
        ch = _ScriptedChannel([RuntimeError('Telegram HTTP 429: {"ok":false,"parameters":{"retry_after":1}}'),
                               {"ok": True, "result": {"message_id": 77}}])
        status, msg_id, err = fast_dispatcher(sleeps).send_one(ch, "c1", "hi")
        self.assertEqual((status, msg_id, err), ("SENT", "77", None))
        self.assertEqual(ch.calls, 2)
        self.assertEqual(sleeps, [1.5])

    def test_429_exhausted_is_failed(self):
        ch = _ScriptedChannel([RuntimeError("Telegram HTTP 429: Too Many Requests")] * 3)
        status, _, err = fast_dispatcher().send_one(ch, "c1", "hi")
        self.assertEqual(status, "FAILED")
        self.assertEqual(ch.calls, 3)
        self.assertIn("429", err)

    def test_timeouts_are_unknown_without_retry(self):
        for exc in (TimeoutError("x"), socket.timeout("x"), RuntimeError("The read operation timed out"),
                    RuntimeError("Connection reset by peer")):
            with self.subTest(exc=repr(exc)):
                ch = _ScriptedChannel([exc, {"ok": True}])
                status, _, _ = fast_dispatcher().send_one(ch, "c1", "hi")
                self.assertEqual(status, "UNKNOWN")
                self.assertEqual(ch.calls, 1)

    def test_rate_limiter_spacing(self):
        clock = [0.0]
        slept: list = []

        def sleep(s):
            slept.append(round(s, 3))
            clock[0] += s

        lim = TelegramRateLimiter(sleep=sleep, clock=lambda: clock[0])
        lim.wait_before_send("a")
        lim.wait_before_send("a")
        self.assertEqual(slept, [1.0])
        lim.wait_before_send("b")
        self.assertEqual(slept[-1], 0.04)


# =========================================================================================================
# [TG-06] --demo: zero file writes, zero network
# =========================================================================================================
class DemoTests(unittest.TestCase):
    def test_demo_is_memory_only_and_offline(self):
        import chungyak_bot_runner as runner

        paths: list[str] = []
        real_db = runner.ChungyakDatabase

        def recording_db(path=":memory:"):
            paths.append(str(path))
            return real_db(path)

        before_root = {p.name for p in ROOT.iterdir()}
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            out = io.StringIO()
            try:
                with patch.object(runner, "ChungyakDatabase", side_effect=recording_db), \
                        patch.object(socket.socket, "connect", side_effect=AssertionError("network used")), \
                        patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                        contextlib.redirect_stdout(out):
                    rc = runner.main(["--demo"])
            finally:
                os.chdir(cwd)
            self.assertEqual(os.listdir(tmp), [])
        self.assertEqual(rc, 0)
        self.assertEqual(paths, [":memory:"])
        self.assertEqual({p.name for p in ROOT.iterdir()}, before_root)
        text = out.getvalue()
        self.assertIn("STARTUP_INIT", text)
        self.assertIn("Chungyak Demo", text)


# =========================================================================================================
# Admin sidecar (read-only) + catalogue wiring
# =========================================================================================================
class AdminChungyakApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app

        os.environ.pop("ADMIN_API_TOKEN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.app = create_admin_app(db_path=str(self.dir / "alerts.sqlite3"), env_path=self.dir / "empty.env")
        self.client = TestClient(self.app)
        self.sidecar = self.dir / "chungyak_brief.sqlite3"

    def tearDown(self):
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def test_absent_sidecar_returns_empty_and_is_never_created(self):
        for ep in ("notices", "watches", "deliveries"):
            with self.subTest(ep=ep):
                res = self.client.get(f"/api/chungyak/{ep}")
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json(), [])
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "t0k"}):
            res = self.client.get("/api/chungyak/subscribers", headers={"X-Admin-Token": "t0k"})
            self.assertEqual((res.status_code, res.json()), (200, []))
        self.assertFalse(self.sidecar.exists())
        self.assertEqual(self.client.get("/api/chungyak/deliveries?status=BOGUS").status_code, 400)

    def test_subscribers_pii_endpoint_fails_closed(self):
        self.assertEqual(self.client.get("/api/chungyak/subscribers").status_code, 503)
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "t0k"}):
            self.assertEqual(self.client.get("/api/chungyak/subscribers").status_code, 401)
            self.assertEqual(self.client.get("/api/chungyak/subscribers", headers={"X-Admin-Token": "bad"}).status_code, 401)
            self.assertEqual(self.client.get("/api/chungyak/subscribers", headers={"X-Admin-Token": "t0k"}).status_code, 200)

    def test_populated_sidecar_masking_decimal_and_status_labels(self):
        cdb = ChungyakDatabase(self.sidecar)
        big = Decimal("12.34567890123456789")
        n1 = make_notice("A1", house_name=XSS, min_price_eok=big)
        n2 = make_notice("A2")
        cdb.upsert_notice(n1)
        cdb.upsert_notice(n2)
        cdb.update_profile("123456789", residence_sido="서울", max_price_eok=Decimal("9.50"), preferred_regions=["서울"])
        cdb.set_regular_sub("123456789", True)
        cdb.reserve_delivery(chat_id="123456789", notice_key=n1.notice_key, content_hash=n1.content_hash,
                             channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK",
                             queue_until_kst="2026-11-25 08:00:00")
        lease = cdb.reserve_delivery(chat_id="123456789", notice_key=n2.notice_key, content_hash=n2.content_hash,
                                     channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
        cdb.finalize_delivery(lease["delivery_key"], lease["lease_token"], DeliveryStatus.UNKNOWN, error_detail="timeout")
        cdb.close()

        notices = self.client.get("/api/chungyak/notices").json()
        by_key = {n["notice_key"]: n for n in notices}
        self.assertEqual(by_key[n1.notice_key]["min_price_eok"], "12.34567890123456789")
        self.assertEqual(by_key[n1.notice_key]["house_name"], XSS)  # raw JSON; UI esc()

        watches = self.client.get("/api/chungyak/watches").json()
        self.assertEqual(len(watches), 1)
        self.assertEqual(watches[0]["chat_id_masked"], "12*****89")
        self.assertEqual(watches[0]["max_price_eok"], "9.5")
        self.assertIsNone(watches[0]["is_homeless"])  # unknown stays unknown (not False)

        deliveries = self.client.get("/api/chungyak/deliveries").json()
        statuses = {d["status"]: d for d in deliveries}
        self.assertEqual(set(statuses), {"QUEUED_MORNING", "UNKNOWN"})
        self.assertNotEqual(statuses["QUEUED_MORNING"]["status_label"], statuses["UNKNOWN"]["status_label"])
        self.assertEqual(statuses["QUEUED_MORNING"]["scheduled_at_kst"], "2026-11-25 08:00:00")
        only_unknown = self.client.get("/api/chungyak/deliveries?status=unknown").json()
        self.assertEqual([d["status"] for d in only_unknown], ["UNKNOWN"])
        for payload in (watches, deliveries):
            self.assertNotIn("123456789", json.dumps(payload, ensure_ascii=False))

        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "t0k"}):
            subs = self.client.get("/api/chungyak/subscribers", headers={"X-Admin-Token": "t0k"}).json()
        self.assertEqual([(s["chat_id"], s["is_enabled"]) for s in subs], [("123456789", True)])

    def test_admin_never_instantiates_chungyak_database(self):
        for rel in ("admin_server.py", "market_brief/storage/db.py"):
            self.assertNotIn("ChungyakDatabase", (ROOT / rel).read_text(encoding="utf-8"), rel)

    def test_admin_ui_panel_markup(self):
        from market_brief.admin_ui import ADMIN_DASHBOARD_HTML as html

        s = html.index('<div id="subpane-custom-dispatch"')
        e = html.index("</section>", s)
        markup = html[s:e]
        self.assertIn('id="chungyakPanel"', markup)
        self.assertNotIn("onclick=", markup)
        js = html[html.index("function chungyakStatusBadge("):html.index("(function bindChungyakUi()")]
        self.assertIn("QUEUED_MORNING", js)
        self.assertIn("UNKNOWN", js)
        self.assertNotIn("Number(", js)
        self.assertNotIn("parseFloat", js)
        self.assertNotIn("onclick", js)
        self.assertIn("addEventListener", html[html.index("(function bindChungyakUi()"):])


class CatalogueWiringTests(unittest.TestCase):
    def test_portal_enum_is_public(self):
        from market_brief.bot_visibility import is_wip_bot_id
        from portal_hub.models import BotServiceType

        bot = BotServiceType("chungyak_bot")
        self.assertIs(bot, BotServiceType.CHUNGYAK)
        self.assertIs(bot.is_public, True)
        self.assertIs(is_wip_bot_id("chungyak_bot"), False)
        self.assertTrue(bot.title and bot.short_name and bot.icon and bot.one_line_desc)
        env = {k: v for k, v in os.environ.items()
               if k not in ("APTAPP_TELEGRAM_BOT_USERNAME", "CHUNGYAK_BOT_USERNAME")}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(bot.telegram_handle, "KwAptApply_bot")

    def test_portal_runner_registers_active_idempotently(self):
        import portal_bot_runner
        from portal_hub import PortalDatabase

        db = PortalDatabase(":memory:")
        # Schema seeds chungyak_bot as active, so the runner is a no-op on a fresh DB.
        self.assertFalse(portal_bot_runner.ensure_chungyak_bot_registered(db))
        # Insert path: when the row is missing, it is inserted once and then left alone.
        with db._get_conn() as conn:
            conn.execute("DELETE FROM bots WHERE bot_id = 'chungyak_bot'")
            conn.commit()
        self.assertTrue(portal_bot_runner.ensure_chungyak_bot_registered(db))
        self.assertFalse(portal_bot_runner.ensure_chungyak_bot_registered(db))
        with db._get_conn() as conn:
            rows = conn.execute(
                "SELECT is_active, telegram_username FROM bots WHERE bot_id = 'chungyak_bot'"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], 1)
        self.assertEqual(rows[0][1], "KwAptApply_bot")

    def test_portal_runner_preserves_explicit_admin_disable(self):
        import portal_bot_runner
        from portal_hub import PortalDatabase

        db = PortalDatabase(":memory:")
        portal_bot_runner.ensure_chungyak_bot_registered(db)
        with db._get_conn() as conn:
            conn.execute("UPDATE bots SET is_active = 0 WHERE bot_id = 'chungyak_bot'")
            conn.commit()
        self.assertFalse(portal_bot_runner.ensure_chungyak_bot_registered(db))
        with db._get_conn() as conn:
            row = conn.execute(
                "SELECT is_active, telegram_username FROM bots WHERE bot_id = 'chungyak_bot'"
            ).fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], "KwAptApply_bot")

    def test_portal_runner_promotes_legacy_wip_seed_row(self):
        import portal_bot_runner
        from portal_hub import PortalDatabase

        db = PortalDatabase(":memory:")
        portal_bot_runner.ensure_chungyak_bot_registered(db)
        with db._get_conn() as conn:
            conn.execute(
                "UPDATE bots SET is_active = 0, telegram_username = '' WHERE bot_id = 'chungyak_bot'"
            )
            conn.commit()
        self.assertFalse(portal_bot_runner.ensure_chungyak_bot_registered(db))
        with db._get_conn() as conn:
            row = conn.execute(
                "SELECT is_active, telegram_username FROM bots WHERE bot_id = 'chungyak_bot'"
            ).fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], "KwAptApply_bot")

    def test_manager_commands_route_to_interactive_bot(self):
        from chungyak_brief.interactive_bot import COMMANDS_ALL
        from market_brief.multi_bot_manager import OFFICIAL_BOT_COMMANDS, DynamicBotManager

        cmds = {"/" + c["command"] for c in OFFICIAL_BOT_COMMANDS["chungyak_bot"]}
        self.assertTrue(cmds <= set(COMMANDS_ALL), cmds - set(COMMANDS_ALL))
        self.assertTrue(callable(getattr(DynamicBotManager, "_dispatch_chungyak_bot_update", None)))


# =========================================================================================================
# UX overhaul: additive migration, presets, wizard, one-line parser, regular multi-filter, routing
# =========================================================================================================
LEGACY_REGULAR_SUBS_SQL = """CREATE TABLE chungyak_regular_subs (
    chat_id TEXT PRIMARY KEY,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    send_time_kst TEXT NOT NULL DEFAULT '08:00',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)"""


def _make_legacy_sidecar(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(LEGACY_REGULAR_SUBS_SQL)
        conn.execute("INSERT INTO chungyak_regular_subs VALUES ('777', 1, '08:00', '2026-11-01 00:00:00', "
                     "'2026-11-01 00:00:00')")
        conn.commit()
    finally:
        conn.close()


class MigrationTests(unittest.TestCase):
    def test_additive_migration_is_idempotent_and_backward_compatible(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            _make_legacy_sidecar(path)
            for _ in range(2):  # re-open: ALTERs must not run twice
                db = ChungyakDatabase(path)
                db.close()
            conn = sqlite3.connect(path)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_regular_subs)").fetchall()}
            finally:
                conn.close()
            self.assertTrue({c for c, _ in REGULAR_SUB_MIGRATIONS} <= cols)
            db = ChungyakDatabase(path)
            try:
                self.assertTrue(db.get_regular_sub("777"))
                self.assertEqual(db.list_regular_sub_chat_ids(), ["777"])
                prefs = db.get_regular_prefs("777")
                self.assertEqual(
                    (prefs.is_enabled, prefs.moosunwi, prefs.public, prefs.general, prefs.areas, prefs.deadline_d1),
                    (True, True, True, True, None, False),
                )
                db.set_regular_sub("777", False)
                self.assertFalse(db.get_regular_prefs("777").is_enabled)
            finally:
                db.close()

    def test_update_regular_prefs_merges_and_validates(self):
        db = ChungyakDatabase(":memory:")
        try:
            self.assertIsNone(db.get_regular_sub("n1"))
            prefs = db.update_regular_prefs("n1", public=False, areas=["84", "bogus", "59"])
            self.assertFalse(prefs.is_enabled)  # filter edits never silently subscribe
            self.assertEqual(prefs.areas, ["59", "84"])
            self.assertEqual((prefs.moosunwi, prefs.public, prefs.general), (True, False, True))
            db.set_regular_sub("n1", True)
            prefs = db.update_regular_prefs("n1", deadline_d1=True)
            self.assertTrue(prefs.is_enabled and prefs.deadline_d1 and not prefs.public)
            self.assertEqual(db.update_regular_prefs("n1", areas=None).areas, None)
            with self.assertRaises(ValueError):
                db.update_regular_prefs("n1", is_enabled=True)
            self.assertTrue(UserProfile(chat_id="n1").is_empty())
        finally:
            db.close()


class ParserTests(unittest.TestCase):
    def test_full_sentence(self):
        got = parse_condition_text("서울, 경기 84 9억 무주택 세대주 24개월 신혼 생애최초 줍줍")
        self.assertEqual(got["preferred_regions"], ["서울", "경기"])
        self.assertEqual(got["areas"], ["84"])
        self.assertEqual(got["max_price_eok"], Decimal("9"))
        self.assertIs(got["is_homeless"], True)
        self.assertIs(got["is_household_head"], True)
        self.assertEqual(got["account_months"], 24)
        self.assertEqual(got["special_types"], ["FIRST_LIFE", "NEWLYWED"])
        self.assertIs(got["moosunwi_only"], True)

    def test_areas_aliases_and_units(self):
        self.assertEqual(parse_condition_text("34평 85+ 59㎡")["areas"], ["59", "84", "85+"])
        self.assertEqual(parse_condition_text("74")["areas"], ["84"])
        self.assertEqual(parse_condition_text("2년")["account_months"], 24)
        self.assertEqual(parse_condition_text("9.5억")["max_price_eok"], Decimal("9.5"))
        self.assertEqual(parse_condition_text("서울특별시 경기도")["preferred_regions"], ["서울", "경기"])
        self.assertEqual(parse_condition_text("전국")["preferred_regions"], [])
        self.assertEqual(parse_condition_text("다자녀 노부모 신생아 청년")["special_types"],
                         ["ELDERLY_PARENT", "MULTI_CHILD", "NEWBORN", "YOUTH"])
        # price / months are consumed before the area scan (9억 is not "9", 24개월 is not an area)
        self.assertNotIn("areas", parse_condition_text("10억 24개월"))

    def test_unrecognized_text_is_empty(self):
        for text in ("", "hello", "/start", "/today 서울", "ㅋㅋ 고마워요", "1", "2024년"):
            with self.subTest(text=text):
                self.assertEqual(parse_condition_text(text), {})

    def test_private_chat_detection(self):
        self.assertTrue(is_private_chat({"id": 5, "type": "private"}))
        self.assertTrue(is_private_chat({"id": "u1"}))
        self.assertFalse(is_private_chat({"id": -100, "type": "supergroup"}))
        self.assertFalse(is_private_chat({"id": 5, "type": "group"}))
        self.assertFalse(is_private_chat({"id": "-42"}))


class UxFlowTests(unittest.TestCase):
    def setUp(self):
        ib._DRAFTS.clear()
        self.db = ChungyakDatabase(":memory:")
        for n in sample_notices():
            self.db.upsert_notice(n)
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.clock = [1000.0]
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, include_samples=True,
                                          today_provider=lambda: date(2026, 11, 24),
                                          draft_clock=lambda: self.clock[0])

    def tearDown(self):
        ib._DRAFTS.clear()
        self.db.close()

    def cb(self, data: str, chat: str = "u1"):
        return self.bot.handle_update({"callback_query": {"id": "q", "data": data,
                                                          "message": {"chat": {"id": chat}, "message_id": 7}}})

    def text(self, text: str, chat: str = "u1", ctype: str | None = "private"):
        chat_obj = {"id": chat} if ctype is None else {"id": chat, "type": ctype}
        return self.bot.handle_update({"message": {"chat": chat_obj, "text": text}})

    def last_view(self) -> dict:
        return [p for m, p in self.channel.call_log if m in ("editMessageText", "sendMessage")][-1]

    @staticmethod
    def datas(markup: dict) -> list[str]:
        return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]

    def test_home_is_compact_and_advanced_holds_granular_buttons(self):
        profile = self.db.ensure_profile("u1")
        text, kb = self.bot.render_home(profile)  # Role Hub
        self.assertEqual(self.datas(kb), ["cy:regular", "cy:custom", "cy:list", "cy:cal:0:a", "cy:set", "cy:help"])
        self.assertEqual(len(kb["inline_keyboard"]), 4)
        self.assertEqual(kb["inline_keyboard"][-1], [{"text": "🧭 통합 구독", "url": "https://t.me/KwMenu_bot?start=from_sub"}])
        self.assertTrue(within_limits(text))
        ctext, ckb = self.bot.render_custom(profile)
        self.assertEqual(self.datas(ckb), ["cy:wiz:1", "cy:pre:menu", "cy:adv", "cy:list", "cy:set", "cy:home"])
        self.assertTrue(within_limits(ctext))
        _t, adv = self.bot.render_advanced(profile)
        asks = [d for d in self.datas(adv) if d.startswith("cy:ask:")]
        self.assertEqual(len(asks), 14)
        for d in ("cy:ask:atype", "cy:ask:score", "cy:ask:ramt", "cy:ask:birth"):
            self.assertIn(d, asks)
        self.assertIn("cy:custom", self.datas(adv))
        self.assertIn("cy:reset:ask", self.datas(self.bot.render_settings(profile)[1]))
        self.cb("cy:help")
        from chungyak_brief.interactive_bot import HELP_TEXT
        self.assertEqual(self.last_view()["text"], HELP_TEXT)
        self.assertEqual(self.datas(self.last_view()["reply_markup"]), ["cy:set", "cy:home"])
        self.cb("cy:ask:hl")
        self.assertIn("cy:adv", self.datas(self.last_view()["reply_markup"]))
        self.cb("cy:hl:Y")
        self.assertIn("상세 조건", self.last_view()["text"])

    def test_all_new_callbacks_ascii_within_64_bytes(self):
        profile = self.db.update_profile("u1", preferred_regions=["서울"], special_types=["YOUTH"])
        self.db.update_regular_prefs("u1", areas=["85+"], deadline_d1=True)
        views = [self.bot.render_home(profile), self.bot.render_advanced(profile), self.bot.render_presets(),
                 self.bot.render_regular(profile), self.bot.render_settings(profile)]
        views += [self.bot.render_wizard(profile, s) for s in ("1", "2", "3")]
        views.append(self.bot.render_draft_preview("서울 84", parse_condition_text("서울 84"), "a1b2c3d4"))
        count = 0
        for _text, markup in views:
            self.assertTrue(within_limits(_text))
            for data in self.datas(markup):
                count += 1
                self.assertTrue(data.startswith("cy:") and callback_ok(data), data)
        self.assertGreater(count, 60)

    def test_three_step_wizard(self):
        self.cb("cy:wiz:1")
        self.assertIn("1/3", self.last_view()["text"])
        for data in ("cy:w1:SEL", "cy:w1:GGI", "cy:w1:SEL"):
            self.cb(data)
        self.assertEqual(self.db.get_profile("u1").preferred_regions, ["경기"])
        self.assertIn("✅경기", [b["text"] for row in self.last_view()["reply_markup"]["inline_keyboard"] for b in row])
        self.cb("cy:wiz:2")
        self.assertIn("2/3", self.last_view()["text"])
        self.cb("cy:w2:7")
        self.assertEqual(self.db.get_profile("u1").max_price_eok, Decimal("7"))
        self.assertIn("3/3", self.last_view()["text"])  # 1-tap auto-advance
        self.cb("cy:w2:999")  # not an offered choice -> no write, stays on step 2
        self.assertEqual(self.db.get_profile("u1").max_price_eok, Decimal("7"))
        self.cb("cy:w3:SEL")
        self.assertEqual(self.db.get_profile("u1").residence_sido, "서울")
        view = self.last_view()
        self.assertIn("빠른 설정 완료", view["text"])
        self.assertEqual(self.datas(view["reply_markup"])[0], "cy:wiz:1")  # home keyboard
        self.cb("cy:w2:U")
        self.assertIsNone(self.db.get_profile("u1").max_price_eok)

    def test_presets_merge_without_wiping(self):
        self.db.update_profile("u1", residence_sido="부산", special_types=["YOUTH"], account_months=36,
                               custom_alert_enabled=False)
        self.cb("cy:pre:menu")
        self.assertEqual(self.datas(self.last_view()["reply_markup"]),
                         ["cy:pre:mo", "cy:pre:nw", "cy:pre:g1", "cy:custom"])
        self.cb("cy:pre:nw")
        p = self.db.get_profile("u1")
        self.assertEqual((p.residence_sido, p.is_homeless), ("부산", True))
        self.assertEqual(p.special_types, ["FIRST_LIFE", "NEWLYWED", "YOUTH"])
        self.cb("cy:pre:g1")
        p = self.db.get_profile("u1")
        self.assertEqual((p.is_homeless, p.is_household_head, p.account_months), (True, True, 36))
        self.db.update_profile("u1", account_months=6)
        self.cb("cy:pre:g1")
        self.assertEqual(self.db.get_profile("u1").account_months, 24)
        self.cb("cy:pre:mo")
        prefs = self.db.get_regular_prefs("u1")
        self.assertEqual((prefs.is_enabled, prefs.moosunwi, prefs.public, prefs.general), (True, True, False, False))
        p = self.db.get_profile("u1")
        self.assertTrue(p.custom_alert_enabled)
        self.assertEqual((p.residence_sido, p.special_types), ("부산", ["FIRST_LIFE", "NEWLYWED", "YOUTH"]))

    def test_free_text_preview_does_not_touch_db_until_save(self):
        self.assertEqual(self.text("<b>서울</b> 84 9억 무주택 <script>alert(1)</script>"), "draft")
        self.assertIsNone(self.db.get_profile("u1"))
        self.assertIsNone(self.db.get_regular_sub("u1"))
        preview = self.last_view()
        self.assertNotIn("<script>", preview["text"])
        self.assertIn("&lt;script&gt;", preview["text"])
        self.assertTrue(within_limits(preview["text"]))
        save, cancel, save_regular = self.datas(preview["reply_markup"])
        nonce = save.split(":")[2]
        self.assertEqual(cancel, f"cy:cancel:{nonce}")
        self.assertEqual(save_regular, f"cy:savr:{nonce}")  # 정기 항목(평형)이 있을 때만 노출
        self.assertTrue(callback_ok(save) and callback_ok(save_regular) and len(nonce) <= 16 and nonce.isascii())

        self.cb(save, chat="u9")  # foreign chat cannot redeem u1's draft
        self.assertIn("저장할 수 없는", self.last_view()["text"])
        self.assertIsNone(self.db.get_profile("u9").preferred_regions)

        self.cb(save)
        p = self.db.get_profile("u1")
        self.assertEqual((p.preferred_regions, p.max_price_eok, p.is_homeless), (["서울"], Decimal("9"), True))
        # 맞춤 저장은 정기알림 필터를 조용히 바꾸지 않는다
        self.assertIsNone(self.db.get_regular_prefs("u1").areas)
        self.assertIsNone(self.db.get_regular_sub("u1"))
        self.assertIn("저장했어요", self.last_view()["text"])

        self.db.update_profile("u1", preferred_regions=["부산"])
        self.cb(save)  # single-use nonce
        self.assertEqual(self.db.get_profile("u1").preferred_regions, ["부산"])
        self.assertIn("저장할 수 없는", self.last_view()["text"])

    def test_free_text_save_with_regular_applies_only_on_explicit_choice(self):
        self.text("서울 84 줍줍")
        save, _cancel, save_regular = self.datas(self.last_view()["reply_markup"])
        self.cb(save_regular)
        prefs = self.db.get_regular_prefs("u1")
        self.assertEqual((prefs.areas, prefs.is_enabled, prefs.moosunwi, prefs.public, prefs.general),
                         (["84"], True, True, False, False))
        self.assertEqual(prefs.regions, None)  # 맞춤 관심지역은 정기 지역 필터로 복사되지 않는다
        self.assertEqual(self.db.get_profile("u1").preferred_regions, ["서울"])
        self.assertIn("정기알림에도 적용", self.last_view()["text"])
        self.cb(save)  # same draft already consumed
        self.assertIn("저장할 수 없는", self.last_view()["text"])

    def test_free_text_profile_extension_fields(self):
        got = parse_condition_text("1990년생 청약예금 가점 65점 인정금액 1200만")
        self.assertEqual(
            (got["birth_year"], got["account_type"], got["chungyak_score"], got["recognized_amount_manwon"]),
            (1990, "DEPOSIT", 65, 1200),
        )
        self.assertNotIn("areas", got)  # "65점" / "1200만" are never mistaken for an area
        self.assertNotIn("account_months", got)
        self.assertEqual(parse_condition_text("주택청약종합저축")["account_type"], "COMPREHENSIVE")
        self.assertEqual(parse_condition_text("청약저축 85년생")["account_type"], "SAVINGS")
        self.assertEqual(parse_condition_text("85년생")["birth_year"], 1985)
        self.assertNotIn("chungyak_score", parse_condition_text("가점 99"))  # out of 0~84
        self.text("청약부금 가점 70 1988년생")
        save = self.datas(self.last_view()["reply_markup"])[0]
        self.cb(save)
        p = self.db.get_profile("u1")
        self.assertEqual((p.account_type, p.chungyak_score, p.birth_year), (AccountType.INSTALLMENT, 70, 1988))

    def test_free_text_cancel_and_expiry(self):
        self.text("경기 5억")
        nonce = self.datas(self.last_view()["reply_markup"])[0].split(":")[2]
        self.cb(f"cy:cancel:{nonce}")
        self.cb(f"cy:save:{nonce}")
        self.assertIsNone(self.db.get_profile("u1").max_price_eok)

        self.text("경기 5억")
        nonce = self.datas(self.last_view()["reply_markup"])[0].split(":")[2]
        self.clock[0] += ib.DRAFT_TTL_SECONDS + 1
        self.cb(f"cy:save:{nonce}")
        self.assertIsNone(self.db.get_profile("u1").max_price_eok)
        self.assertIn("만료", self.last_view()["text"])

    def test_free_text_ignored_in_groups_and_when_unmatched(self):
        self.assertIsNone(self.text("서울 84", chat="-1001", ctype="supergroup"))
        self.assertIsNone(self.text("서울 84", chat="-42", ctype=None))
        self.assertIsNone(self.text("고마워요"))
        self.assertEqual(sends(self.channel), [])
        self.assertEqual(ib._DRAFTS, {})
        self.assertEqual(self.text("서울 84", ctype=None), "draft")  # legacy/test update without chat.type

    def test_free_text_locked_user(self):
        self.bot.access_checker = lambda _c: False
        self.assertEqual(self.text("서울 84"), "locked")
        self.assertEqual(ib._DRAFTS, {})
        self.assertIsNone(self.db.get_profile("u1"))

    def test_regular_multi_select_toggles(self):
        self.cb("cy:regv")
        kb = self.datas(self.last_view()["reply_markup"])
        for data in ("cy:rt:m", "cy:rt:p", "cy:rt:g", "cy:rt:d", "cy:ra:59", "cy:ra:84", "cy:ra:85+", "cy:ra:X",
                     "cy:reg:onv"):
            self.assertIn(data, kb)
        self.cb("cy:rt:p")
        self.cb("cy:rt:d")
        self.cb("cy:ra:84")
        self.cb("cy:ra:85+")
        self.cb("cy:ra:84")
        prefs = self.db.get_regular_prefs("u1")
        self.assertEqual((prefs.public, prefs.deadline_d1, prefs.areas, prefs.is_enabled), (False, True, ["85+"], False))
        self.assertIn("⬜ 공공분양", [b["text"] for row in self.last_view()["reply_markup"]["inline_keyboard"] for b in row])
        self.cb("cy:reg:onv")
        self.assertTrue(self.db.get_regular_sub("u1"))
        self.assertIn("cy:reg:off", self.datas(self.last_view()["reply_markup"]))
        self.cb("cy:reg:off")  # OFF still needs the 2-step confirm
        self.assertTrue(self.db.get_regular_sub("u1"))
        self.cb("cy:ra:X")
        self.assertIsNone(self.db.get_regular_prefs("u1").areas)


class RegularFilterTests(unittest.TestCase):
    TODAY = date(2026, 11, 26)

    def setUp(self):
        tomorrow = self.TODAY + timedelta(days=1)
        self.n = {
            "MO": make_notice("MO", notice_type=NoticeType.MOOSUNWI, min_area_m2=Decimal("59")),
            "PU": make_notice("PU", notice_type=NoticeType.PUBLIC, min_area_m2=Decimal("84")),
            "GE": make_notice("GE", min_area_m2=Decimal("101")),
            "IM": make_notice("IM", notice_type=NoticeType.IMUI, min_area_m2=None),
            "D1": make_notice("D1", min_area_m2=Decimal("84.9"), receipt_end=tomorrow),
            "SP": make_notice("SP", notice_type=NoticeType.CANCEL_RE, min_area_m2=Decimal("49"),
                              max_area_m2=Decimal("110")),
        }
        self.order = list(self.n.values())

    def keys(self, **kw) -> list[str]:
        prefs = RegularSubPrefs(chat_id="c1", is_enabled=True, **kw)
        return [n.notice_key.split(":")[1] for n in filter_regular_notices(self.order, prefs, self.TODAY)]

    def test_category_filters(self):
        self.assertEqual(self.keys(), ["MO", "PU", "GE", "IM", "D1", "SP"])
        self.assertEqual(self.keys(public=False, general=False), ["MO"])
        self.assertEqual(self.keys(moosunwi=False, general=False), ["PU"])
        self.assertEqual(self.keys(moosunwi=False, public=False), ["GE", "IM", "D1", "SP"])

    def test_area_buckets(self):
        self.assertEqual(self.keys(areas=["59"]), ["MO", "IM", "SP"])  # unknown area kept; span 49~110 touches 59
        self.assertEqual(self.keys(areas=["84"]), ["PU", "IM", "D1", "SP"])
        self.assertEqual(self.keys(areas=["85+"]), ["GE", "IM", "SP"])

    def test_deadline_d1_semantics(self):
        self.assertEqual(self.keys(deadline_d1=True)[0], "D1")  # prioritized, nothing dropped
        self.assertEqual(len(self.keys(deadline_d1=True)), 6)
        self.assertEqual(self.keys(moosunwi=False, public=False, general=False, deadline_d1=True), ["D1"])
        self.assertEqual(self.keys(moosunwi=False, public=False, general=False), [])

    def test_bucket_boundaries(self):
        from chungyak_brief.models import area_bucket_of

        cases = {"59.99": "59", "60": "84", "85": "84", "85.01": "85+"}
        for raw, bucket in cases.items():
            with self.subTest(area=raw):
                self.assertEqual(area_bucket_of(Decimal(raw)), bucket)


class RegularDigestFilterServiceTests(_ServiceBase):
    def test_digest_respects_category_prefs(self):
        self.db.update_regular_prefs("c1", enabled=True, moosunwi=True, public=False, general=False)
        st = self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st["regular_daily"]["chats"], 0)  # APT_GENERAL filtered out of the digest
        self.assertEqual([r["channel_type"] for r in self.db.list_deliveries()], ["CUSTOM_MATCH"])

    def test_digest_legacy_defaults_unchanged(self):
        self.db.set_regular_sub("c1", True)
        st = self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st["regular_daily"]["sent"], 1)


class ManagerFreeTextRoutingTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import MagicMock

        from market_brief.multi_bot_manager import DynamicBotManager

        engine = MagicMock()
        engine.db.db_path = ":memory:"
        self.mgr = DynamicBotManager(engine, router=MagicMock())

    def route(self, text: str, chat: dict) -> tuple[bool, str]:
        item = {"update_id": 1, "message": {"message_id": 1, "chat": chat, "text": text}}
        return self.mgr._dispatch_chungyak_bot_update("1:A", item)

    def test_private_free_text_routing(self):
        priv = {"id": 5, "type": "private"}
        with patch.object(ChungyakInteractiveBot, "handle_update", return_value="draft") as handle, \
                patch.object(ChungyakAlertService, "run_tick", side_effect=AssertionError("no alert dispatch")):
            self.assertEqual(self.route("서울 84 9억", priv), (True, "chungyak_message_handled"))
            self.assertEqual(self.route("/today", priv), (True, "chungyak_message_handled"))
            # [BOT-STD-02] `/start`·`/menu` reach render_home() (un-subscribed callers never get here: access gate)
            self.assertEqual(self.route("/start", priv), (True, "chungyak_message_handled"))
            self.assertEqual(self.route("/menu@KwAptApply_bot", priv), (True, "chungyak_message_handled"))
            self.assertEqual(self.route("hello", priv), (False, "not_chungyak_interactive_event"))
            self.assertEqual(self.route("/unknown 서울", priv), (False, "not_chungyak_interactive_event"))
            self.assertEqual(self.route("서울 84", {"id": -100, "type": "supergroup"}),
                             (False, "not_chungyak_interactive_event"))
            self.assertEqual(self.route("서울 84", {"id": 7, "type": "group"}), (False, "not_chungyak_interactive_event"))
        self.assertEqual(handle.call_count, 4)  # free text, /today, /start, /menu


class AdminRegularPrefsApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app

        os.environ.pop("ADMIN_API_TOKEN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.client = TestClient(create_admin_app(db_path=str(self.dir / "alerts.sqlite3"),
                                                  env_path=self.dir / "empty.env"))
        self.sidecar = self.dir / "chungyak_brief.sqlite3"

    def tearDown(self):
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def subscribers(self) -> list[dict]:
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "t0k"}):
            res = self.client.get("/api/chungyak/subscribers", headers={"X-Admin-Token": "t0k"})
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_legacy_sidecar_without_new_columns_gets_defaults(self):
        _make_legacy_sidecar(self.sidecar)
        subs = self.subscribers()
        self.assertEqual(len(subs), 1)
        s = subs[0]
        self.assertEqual((s["chat_id"], s["is_enabled"]), ("777", True))
        self.assertEqual((s["sub_moosunwi"], s["sub_public"], s["sub_general"], s["sub_areas_json"],
                          s["sub_deadline_d1"]), (True, True, True, None, False))
        conn = sqlite3.connect(self.sidecar)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_regular_subs)").fetchall()}
        finally:
            conn.close()
        self.assertNotIn("sub_moosunwi", cols)  # admin stays read-only: never migrates the sidecar

    def test_prefs_surface_in_subscribers_and_masked_watches(self):
        cdb = ChungyakDatabase(self.sidecar)
        cdb.update_profile("123456789", residence_sido="서울")
        cdb.update_regular_prefs("123456789", enabled=True, public=False, areas=["85+", "59"], deadline_d1=True)
        cdb.ensure_profile("555555555")
        cdb.close()
        s = self.subscribers()[0]
        self.assertEqual((s["sub_public"], s["sub_areas_json"], s["sub_deadline_d1"]), (False, ["59", "85+"], True))
        watches = {w["chat_id_masked"]: w for w in self.client.get("/api/chungyak/watches").json()}
        self.assertEqual(watches["12*****89"]["regular"]["sub_areas_json"], ["59", "85+"])
        self.assertTrue(watches["12*****89"]["regular"]["is_enabled"])
        self.assertIsNone(watches["55*****55"]["regular"])
        self.assertNotIn("123456789", json.dumps(watches, ensure_ascii=False))

    def test_admin_ui_renders_regular_prefs_safely(self):
        from market_brief.admin_ui import ADMIN_DASHBOARD_HTML as html

        js = html[html.index("function chungyakStatusBadge("):html.index("(function bindChungyakUi()")]
        self.assertIn("function chungyakRegularLine(", js)
        self.assertIn("esc(chungyakRegularLine(p.regular))", js)
        self.assertIn('data-regular="', js)
        self.assertNotIn("JSON.stringify", js)
        self.assertNotIn("onclick", js)


# =========================================================================================================
# 청약 경쟁률 (ApplyhomeInfoCmpetRtSvc): volatile sidecar fields, Fail-Open, no content_hash impact
# =========================================================================================================
from chungyak_brief import collector as cy_collector  # noqa: E402
from chungyak_brief.storage.db import NOTICE_MIGRATIONS  # noqa: E402

APT_DETAIL_REC = {
    "HOUSE_MANAGE_NO": "2026990001", "PBLANC_NO": "2026990001", "HOUSE_NM": "경쟁률 테스트 단지",
    "HOUSE_SECD": "01", "HOUSE_SECD_NM": "APT", "HOUSE_DTL_SECD": "01", "SUBSCRPT_AREA_CODE_NM": "경기",
    "HSSPLY_ADRES": "경기도 화성시 오산동 1", "TOT_SUPLY_HSHLDCO": "100",
    "RCRIT_PBLANC_DE": "2026-11-20", "RCEPT_BGNDE": "2026-12-01", "RCEPT_ENDDE": "2026-12-03",
    "PBLANC_URL": "https://www.applyhome.co.kr", "MIN_PRICE_EOK": "5.0",
}


class _FakeFetch:
    """Endpoint-routed fake for both 청약홈 detail and 경쟁률 endpoints. Records every call."""

    def __init__(self, cmpet_rows=None, cmpet_error: Exception | None = None, cmpet_payload=None):
        self.calls: list[str] = []
        self.cmpet_rows = cmpet_rows or []
        self.cmpet_error = cmpet_error
        self.cmpet_payload = cmpet_payload

    def __call__(self, endpoint: str, params: dict) -> dict:
        self.calls.append(endpoint)
        if endpoint in cy_collector.CMPET_ENDPOINTS.values():
            if self.cmpet_error is not None:
                raise self.cmpet_error
            if self.cmpet_payload is not None:
                return self.cmpet_payload
            return {"data": list(self.cmpet_rows) if endpoint == "getAPTLttotPblancCmpet" else []}
        if endpoint == cy_collector.ENDPOINTS["APT"]:
            return {"data": [dict(APT_DETAIL_REC)]}
        return {"data": []}


class CompetitionRateTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network used")))
        self.stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("network used")))

    def tearDown(self):
        self.stack.close()

    def rows(self, *rates):
        return [{"HOUSE_MANAGE_NO": "2026990001", "PBLANC_NO": "2026990001", "CMPET_RATE": r} for r in rates]

    def test_hash_payload_excludes_competition_fields(self):
        a = make_notice("H1")
        b = make_notice("H1", max_cmpet_rate=Decimal("99.9"), cmpet_summary="최고 99.9:1")
        self.assertNotIn("max_cmpet_rate", a.hash_payload())
        self.assertNotIn("cmpet_summary", a.hash_payload())
        self.assertEqual(a.content_hash, b.content_hash)

    def test_decimal_max_not_string_max_and_invalid_tokens_ignored(self):
        idx = cy_collector.build_cmpet_index(self.rows("9.5", "12.40", "(△3)", "-", "", None, "NaN", True))
        self.assertEqual(idx[("2026990001", "2026990001")], Decimal("12.40"))
        self.assertIsInstance(idx[("2026990001", "2026990001")], Decimal)
        self.assertEqual(max(["9.5", "12.40"]), "9.5")  # the string-max bug we must avoid
        self.assertEqual(cy_collector.parse_cmpet_rate({"CMPET_RATE": "1,234.5:1"}), Decimal("1234.5"))
        self.assertEqual(cy_collector.parse_cmpet_rate({"REQ_CNT": "1,530", "SUPLY_HSHLDCO": "120"}),
                         Decimal("12.75"))
        self.assertIsNone(cy_collector.parse_cmpet_rate({"REQ_CNT": "5", "SUPLY_HSHLDCO": "0"}))
        self.assertIsNone(cy_collector.parse_cmpet_rate({"REQ_CNT": "x", "SUPLY_HSHLDCO": "3"}))
        self.assertEqual(cy_collector.format_cmpet_summary(Decimal("12.40")), "최고 12.4:1")

    def test_index_never_keyed_by_house_name(self):
        idx = cy_collector.build_cmpet_index([
            {"HOUSE_NM": "경쟁률 테스트 단지", "CMPET_RATE": "50"},
            {"HOUSE_MANAGE_NO": "2026990001", "CMPET_RATE": "40"},  # missing PBLANC_NO
            {"HOUSE_MANAGE_NO": "2026990001", "PBLANC_NO": "OTHER", "CMPET_RATE": "30"},
        ])
        self.assertEqual(list(idx), [("2026990001", "OTHER")])

    def test_collector_has_no_float_calls(self):
        import ast

        tree = ast.parse((ROOT / "chungyak_brief" / "collector.py").read_text(encoding="utf-8"))
        floats = [n for n in ast.walk(tree)
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "float"]
        self.assertEqual(floats, [])

    def test_fetch_batches_competition_once_per_endpoint(self):
        fake = _FakeFetch(cmpet_rows=self.rows("9.5", "12.40"))
        notices = ChungyakCollector(fetch_json=fake).fetch()
        self.assertEqual(len(notices), 1)
        n = notices[0]
        self.assertEqual(n.max_cmpet_rate, Decimal("12.40"))
        self.assertEqual(n.cmpet_summary, "최고 12.4:1")
        for ep in cy_collector.CMPET_ENDPOINTS.values():
            self.assertEqual(fake.calls.count(ep), 1)
        # Separate dedicated competition fetcher is honoured too.
        detail, cmpet = _FakeFetch(), _FakeFetch(cmpet_rows=self.rows("3"))
        n2 = ChungyakCollector(fetch_json=detail, fetch_cmpet_json=cmpet).fetch()[0]
        self.assertEqual(n2.max_cmpet_rate, Decimal("3"))
        self.assertFalse(set(detail.calls) & set(cy_collector.CMPET_ENDPOINTS.values()))

    def test_fail_open_on_api_error_invalid_json_and_missing_key(self):
        for fake in (_FakeFetch(cmpet_error=RuntimeError("quota")),
                     _FakeFetch(cmpet_error=json.JSONDecodeError("bad", "x", 0)),
                     _FakeFetch(cmpet_payload=["not", "a", "dict"]),
                     _FakeFetch(cmpet_payload={"data": "garbage"})):
            with self.subTest(fake=fake.cmpet_error or fake.cmpet_payload):
                with self.assertLogs("chungyak_brief.collector", level="WARNING"):
                    notices = ChungyakCollector(fetch_json=fake).fetch()
                self.assertEqual(len(notices), 1)
                self.assertIsNone(notices[0].max_cmpet_rate)
                self.assertEqual(notices[0].cmpet_summary, "")
        env = {k: v for k, v in os.environ.items()
               if k not in ("CHUNGYAK_COMPETITION_API_KEY", "CHUNGYAK_API_KEY", "DATA_GO_KR_SERVICE_KEY")}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(cy_collector.get_competition_service_key(), "")
            collector = ChungyakCollector(fetch_json=_FakeFetch())
            collector.fetch_cmpet_json = cy_collector.default_cmpet_fetch_json
            with self.assertLogs("chungyak_brief.collector", level="WARNING") as logs:
                notices = collector.fetch()
            self.assertEqual(len(notices), 1)
            self.assertIsNone(notices[0].max_cmpet_rate)
            self.assertTrue(any("Fail-Open" in m for m in logs.output))

    def test_competition_key_priority_and_never_logged(self):
        with patch.dict(os.environ, {"CHUNGYAK_COMPETITION_API_KEY": "cmp-secret", "CHUNGYAK_API_KEY": "main",
                                     "DATA_GO_KR_SERVICE_KEY": "dg"}):
            self.assertEqual(cy_collector.get_competition_service_key(), "cmp-secret")
            with self.assertLogs("chungyak_brief.collector", level="WARNING") as logs:
                ChungyakCollector(fetch_json=_FakeFetch(cmpet_error=RuntimeError("boom cmp-secret"))).fetch()
            self.assertFalse(any("cmp-secret" in m for m in logs.output))
        with patch.dict(os.environ, {"CHUNGYAK_COMPETITION_API_KEY": "", "CHUNGYAK_API_KEY": "main"}):
            self.assertEqual(cy_collector.get_competition_service_key(), "main")

    def test_sample_and_parse_record_make_no_competition_calls(self):
        with patch.object(cy_collector, "default_cmpet_fetch_json", side_effect=AssertionError("called")), \
                patch.object(cy_collector, "default_fetch_json", side_effect=AssertionError("called")):
            ns = cy_collector.sample_notices()
            self.assertTrue(ns)
            self.assertTrue(all(n.max_cmpet_rate is None and n.cmpet_summary == "" for n in ns))
            self.assertIsNotNone(cy_collector.parse_record("APT", dict(APT_DETAIL_REC)))

    def test_rate_update_is_unchanged_keeps_revision_and_ledger_suppresses(self):
        db = ChungyakDatabase(":memory:")
        try:
            base = make_notice("R1")
            self.assertEqual(db.upsert_notice(base), "NEW")
            h0 = base.content_hash
            lease = db.reserve_delivery(chat_id="c1", notice_key=base.notice_key, content_hash=h0,
                                        channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
            db.finalize_delivery(lease["delivery_key"], lease["lease_token"], DeliveryStatus.SENT)

            upd = make_notice("R1", max_cmpet_rate=Decimal("12.40"), cmpet_summary="최고 12.4:1")
            self.assertEqual(db.upsert_notice(upd), "UNCHANGED")
            stored = db.get_notice(base.notice_key)
            self.assertEqual((stored.revision, stored.content_hash), (1, h0))
            self.assertEqual(stored.max_cmpet_rate, Decimal("12.4"))
            self.assertEqual(stored.cmpet_summary, "최고 12.4:1")
            self.assertTrue(db.is_notice_delivered("c1", base.notice_key, upd.content_hash))
            self.assertIsNone(db.reserve_delivery(chat_id="c1", notice_key=base.notice_key,
                                                  content_hash=upd.content_hash, channel=ChannelType.CUSTOM_MATCH,
                                                  trigger_context="CRON_TICK"))
            self.assertIsNone(db.reserve_delivery(chat_id="c1", notice_key=base.notice_key,
                                                  content_hash=upd.content_hash, channel=ChannelType.REGULAR_DAILY,
                                                  trigger_context="CRON_TICK"))

            # Competition API failed next tick -> incoming empty -> DB values preserved, not NULLed.
            failed = make_notice("R1")
            self.assertEqual(db.upsert_notice(failed), "UNCHANGED")
            kept = db.get_notice(base.notice_key)
            self.assertEqual((kept.max_cmpet_rate, kept.cmpet_summary), (Decimal("12.4"), "최고 12.4:1"))
            self.assertEqual(failed.cmpet_summary, "최고 12.4:1")  # copied back for rendering

            # A real amendment with empty competition still preserves the stored rate.
            amended = make_notice("R1", receipt_end=date(2027, 1, 5))
            self.assertEqual(db.upsert_notice(amended), "AMENDED")
            am = db.get_notice(base.notice_key)
            self.assertEqual((am.revision, am.cmpet_summary), (2, "최고 12.4:1"))
        finally:
            db.close()

    def test_end_to_end_fetch_store_with_failing_competition_preserves_db(self):
        db = ChungyakDatabase(":memory:")
        try:
            res1 = ChungyakCollector.store(db, ChungyakCollector(fetch_json=_FakeFetch(cmpet_rows=self.rows("7"))).fetch())
            self.assertEqual(len(res1["NEW"]), 1)
            key = res1["NEW"][0].notice_key
            with self.assertLogs("chungyak_brief.collector", level="WARNING"):
                res2 = ChungyakCollector.store(
                    db, ChungyakCollector(fetch_json=_FakeFetch(cmpet_error=RuntimeError("x"))).fetch())
            self.assertEqual(len(res2["UNCHANGED"]), 1)
            self.assertEqual(db.get_notice(key).max_cmpet_rate, Decimal("7"))
        finally:
            db.close()

    def test_card_escapes_and_clips_summary_within_limits(self):
        n = make_notice("X1", cmpet_summary=XSS * 20)
        block = render_notice_block(n)
        self.assertNotIn("<script>", block)
        self.assertIn("📊 경쟁률 <b>", block)
        line = [ln for ln in block.split("\n") if ln.startswith("📊")][0]
        inner = line[len("📊 경쟁률 <b>"):-len("</b>")]
        import html as _html
        self.assertLessEqual(len(_html.unescape(inner)), 28)
        self.assertTrue(within_limits(block))
        self.assertNotIn("📊", render_notice_block(make_notice("X2")))
        blocks = [render_notice_block(make_notice(f"L{i}", house_name=XSS * 10, cmpet_summary=XSS * 20))
                  for i in range(30)]
        for text, _ in split_blocks("<b>청약</b>", blocks):
            v, h = measure_message(text)
            self.assertLessEqual(v, MAX_VISIBLE_CHARS)
            self.assertLessEqual(h, MAX_HTML_CHARS)

    def test_notice_migration_is_idempotent_on_legacy_notices_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            _make_legacy_notices(path)
            for _ in range(2):
                ChungyakDatabase(path).close()
            conn = sqlite3.connect(path)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
            finally:
                conn.close()
            self.assertTrue({c for c, _ in NOTICE_MIGRATIONS} <= cols)
            db = ChungyakDatabase(path)
            try:
                legacy = db.get_notice("APT_GENERAL:OLD:OLD")
                self.assertIsNone(legacy.max_cmpet_rate)
                self.assertEqual(legacy.cmpet_summary, "")
            finally:
                db.close()

    def test_demo_shows_competition_without_network(self):
        import chungyak_bot_runner as runner

        out = io.StringIO()
        with patch.object(cy_collector, "default_cmpet_fetch_json", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(runner.run_demo(), 0)
        self.assertIn("경쟁률=2건", out.getvalue())  # (△2) row is ignored, not counted


def _make_legacy_notices(path: Path) -> None:
    """Pre-competition `chungyak_notices` schema (no max_cmpet_rate / cmpet_summary)."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("""CREATE TABLE chungyak_notices (
            notice_key TEXT PRIMARY KEY, notice_type TEXT NOT NULL, house_type TEXT NOT NULL DEFAULT 'APT',
            house_manage_no TEXT NOT NULL DEFAULT '', pblanc_no TEXT NOT NULL DEFAULT '', house_name TEXT NOT NULL,
            region_sido TEXT, region_sigungu TEXT, address TEXT NOT NULL DEFAULT '', supply_households INTEGER,
            announce_date TEXT, receipt_start TEXT, receipt_end TEXT, winner_date TEXT,
            homepage_url TEXT NOT NULL DEFAULT '', min_area_m2 TEXT, max_area_m2 TEXT, min_price_eok TEXT,
            is_regulated INTEGER, special_supply_types TEXT NOT NULL DEFAULT '[]', is_sample INTEGER NOT NULL DEFAULT 0,
            content_hash TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, first_seen_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO chungyak_notices (notice_key, notice_type, house_name, content_hash, first_seen_at, "
                     "updated_at) VALUES ('APT_GENERAL:OLD:OLD', 'APT_GENERAL', '레거시 단지', 'h', "
                     "'2026-11-01 00:00:00', '2026-11-01 00:00:00')")
        conn.commit()
    finally:
        conn.close()


class AdminCompetitionApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app

        os.environ.pop("ADMIN_API_TOKEN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.client = TestClient(create_admin_app(db_path=str(self.dir / "alerts.sqlite3"),
                                                  env_path=self.dir / "empty.env"))
        self.sidecar = self.dir / "chungyak_brief.sqlite3"

    def tearDown(self):
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def test_old_sidecar_returns_none_and_is_not_migrated(self):
        _make_legacy_notices(self.sidecar)
        notices = self.client.get("/api/chungyak/notices").json()
        self.assertEqual(len(notices), 1)
        self.assertIsNone(notices[0]["max_cmpet_rate"])
        self.assertIsNone(notices[0]["cmpet_summary"])
        conn = sqlite3.connect(self.sidecar)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
        finally:
            conn.close()
        self.assertNotIn("max_cmpet_rate", cols)

    def test_migrated_sidecar_returns_exact_decimal_text(self):
        cdb = ChungyakDatabase(self.sidecar)
        cdb.upsert_notice(make_notice("C1", max_cmpet_rate=Decimal("1234.56789012345678"),
                                      cmpet_summary="최고 1234.56789012345678:1"))
        cdb.upsert_notice(make_notice("C2"))
        cdb.close()
        by_key = {n["notice_key"]: n for n in self.client.get("/api/chungyak/notices").json()}
        c1 = by_key["APT_GENERAL:C1:C1"]
        self.assertEqual(c1["max_cmpet_rate"], "1234.56789012345678")
        self.assertIsInstance(c1["max_cmpet_rate"], str)
        self.assertEqual(c1["cmpet_summary"], "최고 1234.56789012345678:1")
        self.assertIsNone(by_key["APT_GENERAL:C2:C2"]["max_cmpet_rate"])
        self.assertIsNone(by_key["APT_GENERAL:C2:C2"]["cmpet_summary"])

    def test_admin_ui_escapes_cmpet_summary(self):
        from market_brief.admin_ui import ADMIN_DASHBOARD_HTML as html

        self.assertIn("esc(n.cmpet_summary)", html)


# =========================================================================================================
# 청약 캘린더: Telegram /cal + cy:cal:<week>:<filter>, sidecar calendar reader, public web calendar
# =========================================================================================================
CAL_TODAY = date(2026, 12, 1)  # Tuesday


class CalendarBotTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("REPORT_BASE_URL", None)
        self.db = ChungyakDatabase(":memory:")
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, today_provider=lambda: CAL_TODAY)
        # A: receipt 12.02~12.04 (week 0), winner 12.10 (week 1)
        self.db.upsert_notice(make_notice("A", receipt_start=date(2026, 12, 2), receipt_end=date(2026, 12, 4),
                                          winner_date=date(2026, 12, 10)))
        # B: receipt already closed; only its 12.03 winner announcement falls in week 0 (lookback)
        self.db.upsert_notice(make_notice("B", receipt_start=date(2026, 11, 20), receipt_end=date(2026, 11, 25),
                                          winner_date=date(2026, 12, 3)))
        # S: Seoul notice -> INELIGIBLE for a 경기-only profile (filter "m" must drop it)
        self.db.upsert_notice(make_notice("S", region_sido="서울", region_sigungu="강남구",
                                          receipt_start=date(2026, 12, 2), receipt_end=date(2026, 12, 9)))

    def tearDown(self):
        self.db.close()
        self._env.stop()

    def cb(self, data: str, chat: str = "u1"):
        return self.bot.handle_update({"callback_query": {"id": "q", "data": data,
                                                          "message": {"chat": {"id": chat}, "message_id": 7}}})

    def last_view(self) -> dict:
        return [p for m, p in self.channel.call_log if m in ("editMessageText", "sendMessage")][-1]

    @staticmethod
    def datas(markup: dict) -> list[str]:
        return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]

    @staticmethod
    def urls(markup: dict) -> list[str]:
        return [b["url"] for row in markup["inline_keyboard"] for b in row if "url" in b]

    def test_cal_commands_registered_and_routed(self):
        from market_brief.multi_bot_manager import OFFICIAL_BOT_COMMANDS

        self.assertEqual(ib.COMMANDS_CAL, ("/cal", "/일정", "/캘린더"))
        self.assertTrue(set(ib.COMMANDS_CAL) <= set(ib.COMMANDS_ALL))
        self.assertIn({"command": "cal", "description": "📅 청약 캘린더"}, OFFICIAL_BOT_COMMANDS["chungyak_bot"])
        for cmd in ib.COMMANDS_CAL:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bot.handle_update({"message": {"chat": {"id": "u1"}, "text": cmd}}), cmd)
                self.assertIn("청약 캘린더", self.last_view()["text"])
        self.assertIsNone(self.db.get_profile("u1"))  # /cal is read-only (no profile row created)

    def test_home_and_list_have_calendar_button(self):
        profile = self.db.ensure_profile("u1")
        self.assertIn("cy:cal:0:a", self.datas(self.bot.render_home(profile)[1]))
        self.assertIn("cy:cal:0:m:r:0", self.datas(self.bot.render_list(profile)[1]))

    @staticmethod
    def rows(markup: dict) -> list[list[str]]:
        return [[b["callback_data"] for b in row if "callback_data" in b] for row in markup["inline_keyboard"]]

    def keys(self, week: str = "0", filt: str = "a", kind: str = "r") -> list[str]:
        _s, _e, items = self.bot.calendar_items(UserProfile(chat_id="u1"), week, filt, kind)
        return [n.notice_key for n in items]

    def walk_pages(self, week: str = "0", filt: str = "a", kind: str = "r") -> list[dict]:
        """Follow `▶ 다음` (NAV_NEXT) from page 0 until it disappears; returns every page view."""
        views: list[dict] = []
        data: str | None = f"cy:cal:{week}:{filt}:{kind}:0"
        while data is not None:
            self.assertLess(len(views), 200)
            self.cb(data)
            view = self.last_view()
            views.append(view)
            nxt = [b for row in view["reply_markup"]["inline_keyboard"] for b in row if b.get("text") == "▶ 다음"]
            data = nxt[0]["callback_data"] if nxt else None
        return views

    def assert_all_callbacks_ok(self, markup: dict) -> None:
        for data in self.datas(markup):
            self.assertTrue(callback_ok(data), data)
            self.assertTrue(data.isascii() and len(data.encode()) <= 64, data)

    def test_receipt_and_winner_tabs_are_separated(self):
        self.bot.handle_update({"message": {"chat": {"id": "u1"}, "text": "/cal"}})  # default = week 0, r tab
        view = self.last_view()
        text = view["text"]
        self.assertIn("12.01~12.07", text)
        self.assertIn("📝 접수 일정", text)
        self.assertIn("📄 1/1페이지 · 총 2건", text)
        self.assertIn("🗓 <b>12.02~12.04</b> · <b>테스트 단지 A</b>", text)
        self.assertIn("📍 경기 화성시 · APT 일반 · 최저 <b>5.2억</b>", text)
        self.assertIn("🗓 <b>12.02~12.09</b> · <b>테스트 단지 S</b>", text)
        self.assertLess(text.index("테스트 단지 A"), text.index("테스트 단지 S"))  # receipt_end order
        self.assertNotIn("테스트 단지 B", text)  # receipt closed 11.25 -> not a 접수 item
        self.assertNotIn("🎉", text)
        self.assertTrue(within_limits(text))
        self.assertEqual(self.rows(view["reply_markup"])[0], ["cy:cal:0:a:r:0", "cy:cal:0:a:w:0"])
        self.assertTrue(view["reply_markup"]["inline_keyboard"][0][0]["text"].startswith("✅"))
        self.assertTrue(view["reply_markup"]["inline_keyboard"][0][1]["text"].startswith("·"))

        self.cb("cy:cal:0:a:w:0")
        view = self.last_view()
        text = view["text"]
        self.assertIn("🎉 당첨 발표", text)
        self.assertIn("📄 1/1페이지 · 총 1건", text)
        self.assertIn("🎉 <b>12.03 (목)</b> · <b>테스트 단지 B</b>", text)  # closed receipt, winner in window
        self.assertNotIn("테스트 단지 A", text)  # A's winner date (12.10) is next week
        self.assertNotIn("테스트 단지 S", text)
        self.assertNotIn("최저", text)
        self.assertTrue(view["reply_markup"]["inline_keyboard"][0][1]["text"].startswith("✅"))

        self.assertEqual(self.keys("1", "a", "r"), ["APT_GENERAL:S:S"])
        self.assertEqual(self.keys("1", "a", "w"), ["APT_GENERAL:A:A"])
        self.cb("cy:cal:1:a:w:0")
        text1 = self.last_view()["text"]
        self.assertIn("12.08~12.14", text1)
        self.assertIn("🎉 <b>12.10 (목)</b> · <b>테스트 단지 A</b>", text1)

    def test_legacy_and_malformed_callbacks_normalize(self):
        cases = {
            "cy:cal:1:m": ("1", "m", "r"),
            "cy:cal:0:a": ("0", "a", "r"),
            "cy:cal:9:z": ("0", "a", "r"),
            "cy:cal": ("0", "a", "r"),
            "cy:cal:0:a:x:5": ("0", "a", "r"),
            "cy:cal:0:a:w:abc": ("0", "a", "w"),
            "cy:cal:0:a:w:-1": ("0", "a", "w"),
            "cy:cal:0:a:r:１": ("0", "a", "r"),  # non-ASCII digit
            "cy:cal:0:a:r:99999999": ("0", "a", "r"),
        }
        for data, (week, filt, kind) in cases.items():
            with self.subTest(data=data):
                self.cb(data)
                view = self.last_view()
                self.assertIn("📄 1/1페이지", view["text"])
                self.assertIn("📝 접수 일정" if kind == "r" else "🎉 당첨 발표", view["text"])
                rows = self.rows(view["reply_markup"])
                self.assertEqual(rows[0], [f"cy:cal:{week}:{filt}:r:0", f"cy:cal:{week}:{filt}:w:0"])
                other_week = "1" if week == "0" else "0"
                other_filt = "m" if filt == "a" else "a"
                self.assertEqual(rows[1], [f"cy:cal:{other_week}:{filt}:{kind}:0",
                                           f"cy:cal:{week}:{other_filt}:{kind}:0"])
                self.assert_all_callbacks_ok(view["reply_markup"])

    def test_state_preserving_callbacks(self):
        self.db.ensure_profile("u1")
        self.db.update_profile("u1", preferred_regions=["경기"])
        self.cb("cy:cal:0:m:r:0")
        view = self.last_view()
        self.assertIn("내 조건 맞춤", view["text"])
        self.assertNotIn("테스트 단지 S", view["text"])  # INELIGIBLE excluded
        self.assertEqual(self.rows(view["reply_markup"])[1], ["cy:cal:1:m:r:0", "cy:cal:0:a:r:0"])
        self.cb("cy:cal:1:m:w:0")  # week + kind preserved in week/filter buttons
        view = self.last_view()
        self.assertEqual(self.rows(view["reply_markup"])[0], ["cy:cal:1:m:r:0", "cy:cal:1:m:w:0"])
        self.assertEqual(self.rows(view["reply_markup"])[1], ["cy:cal:0:m:w:0", "cy:cal:1:a:w:0"])
        self.cb("cy:cal:1:a:r:0")  # filter flips, week is preserved
        view = self.last_view()
        self.assertIn("전체 공고", view["text"])
        self.assertIn("테스트 단지 S", view["text"])
        self.assertEqual(self.rows(view["reply_markup"])[1], ["cy:cal:0:a:r:0", "cy:cal:1:m:r:0"])
        self.assert_all_callbacks_ok(view["reply_markup"])

    def test_receipt_overlap_boundaries_and_invalid_ranges(self):
        d = date
        specs = {
            "EDGE_END": (d(2026, 11, 20), d(2026, 12, 1), True),    # ends on window start
            "EDGE_START": (d(2026, 12, 7), d(2026, 12, 20), True),  # starts on window end
            "SPAN": (d(2026, 11, 1), d(2026, 12, 31), True),        # covers whole window
            "BEFORE": (d(2026, 11, 20), d(2026, 11, 30), False),
            "AFTER": (d(2026, 12, 8), d(2026, 12, 20), False),
            "NOSTART": (None, d(2026, 12, 3), False),
            "NOEND": (d(2026, 12, 3), None, False),
            "INVERTED": (d(2026, 12, 5), d(2026, 12, 2), False),
        }
        for key, (rs, re_, _ok) in specs.items():
            self.db.upsert_notice(make_notice(key, receipt_start=rs, receipt_end=re_))
        got = set(self.keys("0", "a", "r"))
        for key, (_rs, _re, ok) in specs.items():
            with self.subTest(key=key):
                self.assertEqual(f"APT_GENERAL:{key}:{key}" in got, ok)
        # winner tab: inclusive window bounds
        for key, wd in {"W1": d(2026, 12, 1), "W7": d(2026, 12, 7), "W0": d(2026, 11, 30), "W8": d(2026, 12, 8)}.items():
            self.db.upsert_notice(make_notice(key, receipt_start=None, receipt_end=None, winner_date=wd))
        wkeys = self.keys("0", "a", "w")
        self.assertEqual(wkeys, ["APT_GENERAL:W1:W1", "APT_GENERAL:B:B", "APT_GENERAL:W7:W7"])  # winner_date order
        self.assertNotIn("APT_GENERAL:W1:W1", self.keys("0", "a", "r"))

    def test_one_notice_one_item(self):
        # D: start, end and winner date all inside week 0 -> exactly one item per tab
        self.db.upsert_notice(make_notice("D", receipt_start=date(2026, 12, 2), receipt_end=date(2026, 12, 3),
                                          winner_date=date(2026, 12, 6)))
        for kind in ("r", "w"):
            with self.subTest(kind=kind):
                keys = self.keys("0", "a", kind)
                self.assertEqual(len(keys), len(set(keys)))
                self.assertEqual(keys.count("APT_GENERAL:D:D"), 1)
                text, _kb = self.bot.render_calendar(UserProfile(chat_id="u1"), "0", "a", kind, 0)
                self.assertEqual(text.count("테스트 단지 D"), 1)
        text, _kb = self.bot.render_calendar(UserProfile(chat_id="u1"), "0", "a", "r", 0)
        self.assertEqual(text.count("테스트 단지 A"), 1)  # A: both start (12.02) and end (12.04) in window

    def test_db_window_query_has_no_500_cap(self):
        # 600 open notices that sort BEFORE the target and are outside the window (old LIMIT 500 path dropped it)
        for i in range(600):
            self.db.upsert_notice(make_notice(f"OLD{i:03d}", receipt_start=date(2026, 10, 1),
                                              receipt_end=date(2026, 11, 29)))
        self.db.upsert_notice(make_notice("TARGET", receipt_start=date(2026, 12, 5), receipt_end=date(2026, 12, 6)))
        self.db.upsert_notice(make_notice("SAMPLE", is_sample=True, receipt_start=date(2026, 12, 5),
                                          receipt_end=date(2026, 12, 6)))
        rows = self.db.list_calendar_notices(date(2026, 12, 1), date(2026, 12, 7))
        keys = {n.notice_key for n in rows}
        self.assertIn("APT_GENERAL:TARGET:TARGET", keys)
        self.assertNotIn("APT_GENERAL:OLD000:OLD000", keys)
        self.assertNotIn("APT_GENERAL:SAMPLE:SAMPLE", keys)
        self.assertIn("APT_GENERAL:SAMPLE:SAMPLE",
                      {n.notice_key for n in self.db.list_calendar_notices(date(2026, 12, 1), date(2026, 12, 7),
                                                                           include_samples=True)})
        self.assertIn("APT_GENERAL:TARGET:TARGET", self.keys("0", "a", "r"))
        # > 500 in-window notices are all returned (no LIMIT)
        for i in range(520):
            self.db.upsert_notice(make_notice(f"IN{i:03d}", receipt_start=date(2026, 12, 3),
                                              receipt_end=date(2026, 12, 4)))
        in_keys = [k for k in self.keys("0", "a", "r") if k.startswith("APT_GENERAL:IN")]
        self.assertEqual(len(in_keys), 520)

    def test_pagination_every_item_once_and_within_limits(self):
        for i in range(80):
            name = f"아주 긴 이름의 대단지 아파트 {i:02d}" + ("&<>" * 10 if i % 2 else "가" * 30)
            self.db.upsert_notice(make_notice(f"X{i:02d}", house_name=name, region_sigungu="아주긴시군구이름" * 3,
                                              min_price_eok=Decimal("12.3400000000000001"),
                                              receipt_start=date(2026, 12, 2 + i % 5),
                                              receipt_end=date(2026, 12, 3 + i % 5)))
        expected = len(self.keys("0", "a", "r"))
        self.assertEqual(expected, 82)  # 80 + A + S
        views = self.walk_pages("0", "a", "r")
        total_pages = len(views)
        self.assertGreater(total_pages, 1)
        seen: list[str] = []
        for idx, view in enumerate(views):
            text, kb = view["text"], view["reply_markup"]
            visible, raw = measure_message(text)
            self.assertLessEqual(visible, MAX_VISIBLE_CHARS)
            self.assertLessEqual(raw, MAX_HTML_CHARS)
            self.assertIn(f"📄 {idx + 1}/{total_pages}페이지 · 총 {expected}건", text)
            self.assertNotIn("&<>", text)
            texts = [b.get("text") for row in kb["inline_keyboard"] for b in row]
            self.assertEqual("◀ 이전" in texts, idx > 0)
            self.assertEqual("▶ 다음" in texts, idx < total_pages - 1)
            if idx > 0:
                self.assertIn(f"cy:cal:0:a:r:{idx - 1}", self.datas(kb))
            self.assert_all_callbacks_ok(kb)
            seen += re.findall(r"아파트 (\d\d)", text)
            seen += re.findall(r"테스트 단지 ([AS])", text)
        self.assertEqual(sorted(seen), sorted([f"{i:02d}" for i in range(80)] + ["A", "S"]))  # each exactly once
        # out-of-range page -> clamped to the last page
        self.cb("cy:cal:0:a:r:999")
        self.assertIn(f"📄 {total_pages}/{total_pages}페이지", self.last_view()["text"])
        self.assertEqual(self.last_view()["text"], views[-1]["text"])
        # switching tab / week / filter resets page to 0
        self.cb(f"cy:cal:0:a:r:{total_pages - 1}")
        rows = self.rows(self.last_view()["reply_markup"])
        self.assertEqual(rows[0], ["cy:cal:0:a:r:0", "cy:cal:0:a:w:0"])
        self.assertEqual(rows[2], ["cy:cal:1:a:r:0", "cy:cal:0:m:r:0"])

    def test_paginate_helper_never_exceeds_limits_with_worst_case_items(self):
        n = replace(make_notice("W"), house_name="&" * 200, region_sido="<" * 50, region_sigungu=">" * 50,
                    min_price_eok=Decimal("1" * 40))
        items = [ChungyakInteractiveBot._cal_item(n, "r")] * 300
        pages = ChungyakInteractiveBot._cal_paginate(lambda p, t: [f"hdr {p}/{t}"], items)
        self.assertEqual(sum(len(p) for p in pages), 300)
        for p in pages:
            text = ChungyakInteractiveBot._cal_compose([f"hdr {len(pages)}/{len(pages)}"], p)
            self.assertTrue(within_limits(text))

    def test_callback_is_acked_first(self):
        self.cb("cy:cal:0:a")
        self.assertEqual(self.channel.call_log[0][0], "answerCallbackQuery")

    def test_empty_window(self):
        bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, today_provider=lambda: date(2027, 6, 1))
        for kind, label in (("r", "접수 일정이 없어요"), ("w", "당첨 발표 일정이 없어요")):
            with self.subTest(kind=kind):
                text, kb = bot.render_calendar(UserProfile(chat_id="u1"), "0", "a", kind, 5)
                self.assertIn(label, text)
                self.assertIn("📄 1/1페이지 · 총 0건", text)
                texts = [b.get("text") for row in kb["inline_keyboard"] for b in row]
                self.assertNotIn("◀ 이전", texts)
                self.assertNotIn("▶ 다음", texts)

    def test_xss_escaped_in_name_region_and_type(self):
        self.db.upsert_notice(make_notice("Z", house_name=XSS, region_sido=XSS, region_sigungu=None,
                                          receipt_start=date(2026, 12, 5), receipt_end=date(2026, 12, 6),
                                          winner_date=date(2026, 12, 7)))
        with patch.object(NoticeType, "label", property(lambda self: "<b>x</b>&'")):
            for kind in ("r", "w"):
                with self.subTest(kind=kind):
                    text, _kb = self.bot.render_calendar(UserProfile(chat_id="u1"), "0", "a", kind, 0)
                    self.assertNotIn("<script>", text)
                    self.assertNotIn("<b>x</b>", text)
                    self.assertIn("&lt;script&gt;", text)
                    self.assertIn("&lt;b&gt;x&lt;/b&gt;", text)
                    self.assertTrue(within_limits(text))

    def test_web_button_only_when_report_base_url_configured(self):
        _t, kb = self.bot.render_calendar(UserProfile(chat_id="u1"), "0", "a")
        self.assertEqual(self.urls(kb), [])  # unset -> no default fallback URL
        for bad in ("ftp://example.com", "javascript:alert(1)", "http://localhost:8002", "   "):
            with self.subTest(bad=bad), patch.dict(os.environ, {"REPORT_BASE_URL": bad}):
                self.assertEqual(self.urls(self.bot.render_calendar(UserProfile(chat_id="u1"), "0", "a")[1]), [])
        with patch.dict(os.environ, {"REPORT_BASE_URL": "https://reports.example.com/reports/"}):
            _t, kb = self.bot.render_calendar(UserProfile(chat_id="u1"), "1", "a")
        self.assertEqual(self.urls(kb), ["https://reports.example.com/chungyak/calendar?month=2026-12"])
        self.assertIsNone(ib.calendar_web_url(environ={}))
        self.assertEqual(ib.calendar_web_url(environ={"REPORT_BASE_URL": "http://161.33.196.211:8002/reports/"}),
                         "http://161.33.196.211:8002/chungyak/calendar")


class CalendarSidecarAndWebTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.storage.db import MarketBriefDatabase

        os.environ.pop("ADMIN_API_TOKEN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.alerts = str(self.dir / "alerts.sqlite3")
        self.client = TestClient(create_admin_app(db_path=self.alerts, env_path=self.dir / "empty.env"))
        self.mdb = MarketBriefDatabase(self.alerts)
        self.sidecar = self.dir / "chungyak_brief.sqlite3"

    def tearDown(self):
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def _seed(self):
        cdb = ChungyakDatabase(self.sidecar)
        cdb.upsert_notice(make_notice("C1", receipt_start=date(2026, 12, 2), receipt_end=date(2026, 12, 4),
                                      winner_date=date(2027, 1, 8), min_price_eok=Decimal("12.3400000000000001"),
                                      max_cmpet_rate=Decimal("1234.56789012345678"),
                                      cmpet_summary="최고 1234.56789012345678:1", house_name=XSS,
                                      homepage_url="https://www.applyhome.co.kr/x"))
        cdb.upsert_notice(make_notice("C2", receipt_start=date(2026, 11, 28), receipt_end=date(2026, 12, 1),
                                      homepage_url="javascript:alert(1)"))
        cdb.upsert_notice(make_notice("OUT", receipt_start=date(2027, 2, 1), receipt_end=date(2027, 2, 3)))
        cdb.upsert_notice(make_notice("SMP", is_sample=True, receipt_start=date(2026, 12, 2)))
        cdb.close()

    def test_missing_db_returns_empty_and_creates_nothing(self):
        res = self.mdb.list_chungyak_calendar_events("2026-12")
        self.assertEqual(res, {"month": "2026-12", "items": [], "events_by_date": {}})
        api = self.client.get("/api/chungyak/calendar?month=2026-12")
        self.assertEqual((api.status_code, api.json()["items"]), (200, []))
        self.assertFalse(self.sidecar.exists())
        # table missing in an existing file -> still empty
        sqlite3.connect(self.sidecar).close()
        self.assertEqual(self.mdb.list_chungyak_calendar_events("2026-12")["items"], [])

    def test_default_month_and_validation(self):
        from market_brief.storage.db import MarketBriefDatabase

        now_month = datetime.now(KST).strftime("%Y-%m")
        self.assertEqual(self.client.get("/api/chungyak/calendar").json()["month"], now_month)
        self.assertEqual(MarketBriefDatabase.normalize_calendar_month(""), now_month)
        for bad in ("2026-13", "2026-1", "26-12", "2026/12", "abcd-ef", "2026-12-01"):
            with self.subTest(bad=bad):
                self.assertEqual(self.client.get("/api/chungyak/calendar", params={"month": bad}).status_code, 400)

    def test_old_db_without_competition_columns(self):
        _make_legacy_notices(self.sidecar)
        conn = sqlite3.connect(self.sidecar)
        conn.execute("UPDATE chungyak_notices SET receipt_start = '2026-12-05', min_price_eok = '7.10'")
        conn.commit()
        conn.close()
        res = self.client.get("/api/chungyak/calendar?month=2026-12").json()
        self.assertEqual(len(res["items"]), 1)
        item = res["items"][0]
        self.assertIsNone(item["max_cmpet_rate"])
        self.assertIsNone(item["cmpet_summary"])
        self.assertEqual(item["min_price_eok"], "7.10")
        self.assertEqual(res["events_by_date"], {"2026-12-05": [{"type": "receipt_start",
                                                                 "notice_key": "APT_GENERAL:OLD:OLD"}]})
        conn = sqlite3.connect(self.sidecar)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
        finally:
            conn.close()
        self.assertNotIn("cmpet_summary", cols)  # never migrated by the admin reader

    def test_normal_db_month_filter_exact_strings_and_no_pii(self):
        self._seed()
        res = self.mdb.list_chungyak_calendar_events("2026-12")
        by_key = {i["notice_key"]: i for i in res["items"]}
        self.assertEqual(set(by_key), {"APT_GENERAL:C1:C1", "APT_GENERAL:C2:C2"})  # OUT/sample excluded
        c1 = by_key["APT_GENERAL:C1:C1"]
        self.assertEqual(c1["min_price_eok"], "12.3400000000000001")
        self.assertEqual(c1["max_cmpet_rate"], "1234.56789012345678")
        self.assertIsInstance(c1["max_cmpet_rate"], str)
        self.assertEqual(c1["homepage_url"], "https://www.applyhome.co.kr/x")
        self.assertEqual(c1["house_name"], XSS)  # raw in JSON; escaped by the page's esc()
        self.assertIsNone(by_key["APT_GENERAL:C2:C2"]["homepage_url"])  # non-https dropped
        self.assertEqual(sorted(res["events_by_date"]), ["2026-12-01", "2026-12-02", "2026-12-04"])
        self.assertNotIn("2027-01-08", res["events_by_date"])
        self.assertNotIn("2026-11-28", res["events_by_date"])
        self.assertEqual(res["events_by_date"]["2026-12-01"], [{"type": "receipt_end",
                                                               "notice_key": "APT_GENERAL:C2:C2"}])
        allowed = {"notice_key", "notice_type", "notice_type_label", "house_type", "house_name", "region_sido",
                   "region_sigungu", "supply_households", "receipt_start", "receipt_end", "winner_date",
                   "min_price_eok", "max_cmpet_rate", "cmpet_summary", "homepage_url"}
        for item in res["items"]:
            self.assertEqual(set(item), allowed)
        jan = self.client.get("/api/chungyak/calendar?month=2027-01").json()
        self.assertEqual(jan["events_by_date"], {"2027-01-08": [{"type": "winner_date",
                                                                 "notice_key": "APT_GENERAL:C1:C1"}]})

    def test_calendar_page_and_mobile_safety(self):
        from chungyak_brief.web_calendar import render_chungyak_calendar_html

        res = self.client.get("/chungyak/calendar?month=2026-12")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers["content-type"])
        page = res.text
        self.assertIn('data-month="2026-12"', page)
        self.assertIn("fetch('/api/chungyak/calendar?month='", page)
        self.assertIn("overflow-x:hidden", page)
        self.assertIn("box-sizing:border-box", page)
        self.assertIn("min-height:44px", page)
        self.assertIn("min-width:44px", page)
        self.assertIn("minmax(0,1fr)", page)
        self.assertIn('name="viewport"', page)
        self.assertIn("data-date=", page)
        self.assertIn("addEventListener('click'", page)
        self.assertNotIn("onclick=", page.lower())
        self.assertNotIn("Number(", page)
        self.assertNotIn("parseFloat(", page)
        for field in ("house_name", "notice_type_label", "min_price_eok", "cmpet_summary"):
            self.assertIn(f"esc(it.{field}", page)
        self.assertIn("/^https:\\/\\//i.test(u)", page)
        # tampered month never reaches the page unescaped; it falls back to the current KST month
        bad = self.client.get("/chungyak/calendar", params={"month": '"><script>alert(1)</script>'})
        self.assertEqual(bad.status_code, 200)
        self.assertNotIn("<script>alert(1)", bad.text)
        self.assertIn(f'data-month="{datetime.now(KST).strftime("%Y-%m")}"', bad.text)
        self.assertIn('data-month="2027-03"', render_chungyak_calendar_html("2027-03", today="2027-03-02"))

    def test_registry_lists_calendar_api(self):
        from market_brief.admin_sync_registry import ADMIN_SYNC_REGISTRY

        self.assertIn("GET /api/chungyak/calendar", ADMIN_SYNC_REGISTRY["chungyak_notices"]["admin_api"])

    # ---------------------------------------------------------------- cal-ux: filters / grouped notices
    def _seed_ux(self):
        cdb = ChungyakDatabase(self.sidecar)
        cdb.upsert_notice(make_notice("G1", region_sido="경기", receipt_start=date(2026, 12, 2),
                                      receipt_end=date(2026, 12, 4), winner_date=date(2026, 12, 10),
                                      min_price_eok=Decimal("9.80"), house_name="가" * 80,
                                      cmpet_summary="최고 " + "9" * 40 + ":1"))
        cdb.upsert_notice(make_notice("S1", region_sido="서울", receipt_start=date(2026, 12, 3),
                                      receipt_end=date(2026, 12, 5), homepage_url="http://insecure.example"))
        cdb.upsert_notice(make_notice("M1", notice_key="MOOSUNWI:M1:M1", notice_type=NoticeType.MOOSUNWI,
                                      region_sido="서울", receipt_start=date(2026, 12, 7),
                                      receipt_end=date(2026, 12, 7)))
        cdb.close()

    def test_grouped_notices_one_record_per_notice(self):
        self._seed_ux()
        res = self.mdb.list_chungyak_calendar_events("2026-12")
        keys = [n["notice_key"] for n in res["notices"]]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(set(keys), {"APT_GENERAL:G1:G1", "APT_GENERAL:S1:S1", "MOOSUNWI:M1:M1"})
        g1 = next(n for n in res["notices"] if n["notice_key"] == "APT_GENERAL:G1:G1")
        self.assertEqual(g1["events"], ["receipt_start", "receipt_end", "winner_date"])
        self.assertEqual(g1["min_price_eok"], "9.8")  # decimal_text() normalizes trailing zeros
        self.assertLessEqual(len(g1["house_name"]), 60)
        self.assertLessEqual(len(g1["cmpet_summary"]), 32)
        s1 = next(n for n in res["notices"] if n["notice_key"] == "APT_GENERAL:S1:S1")
        self.assertIsNone(s1["homepage_url"])  # https-only
        self.assertEqual(res["regions"], ["경기", "서울"])
        self.assertFalse(res["truncated"])
        self.assertIn("items", res)
        self.assertIn("events_by_date", res)

    def test_filters_region_type_event(self):
        self._seed_ux()
        seoul = self.mdb.list_chungyak_calendar_events("2026-12", region="서울")
        self.assertEqual({n["notice_key"] for n in seoul["notices"]}, {"APT_GENERAL:S1:S1", "MOOSUNWI:M1:M1"})
        self.assertEqual(seoul["regions"], ["경기", "서울"])  # dropdown options stay complete
        moo = self.mdb.list_chungyak_calendar_events("2026-12", notice_type="MOOSUNWI")
        self.assertEqual([n["notice_key"] for n in moo["notices"]], ["MOOSUNWI:M1:M1"])
        win = self.mdb.list_chungyak_calendar_events("2026-12", event_type="winner_date")
        self.assertEqual([n["notice_key"] for n in win["notices"]], ["APT_GENERAL:G1:G1"])
        self.assertEqual(list(win["events_by_date"]), ["2026-12-10"])
        self.assertEqual(win["notices"][0]["events"], ["winner_date"])
        api = self.client.get("/api/chungyak/calendar", params={"month": "2026-12", "region": "경기",
                                                                "notice_type": "APT_GENERAL"}).json()
        self.assertEqual([n["notice_key"] for n in api["notices"]], ["APT_GENERAL:G1:G1"])
        for bad in ({"notice_type": "DROP TABLE"}, {"event_type": "house_name"}, {"region": "<x>"}):
            with self.subTest(bad=bad):
                r = self.client.get("/api/chungyak/calendar", params={"month": "2026-12", **bad})
                self.assertEqual(r.status_code, 400)

    def test_truncated_flag_over_limit(self):
        from market_brief.storage.db import MarketBriefDatabase

        self._seed_ux()
        with patch.object(MarketBriefDatabase, "_CHUNGYAK_CAL_LIMIT", 2):
            res = self.mdb.list_chungyak_calendar_events("2026-12")
        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["items"]), 2)
        self.assertEqual(len(res["notices"]), 2)

    def test_old_db_fallback_with_filters(self):
        _make_legacy_notices(self.sidecar)
        conn = sqlite3.connect(self.sidecar)
        conn.execute("UPDATE chungyak_notices SET receipt_start = '2026-12-05'")
        conn.commit()
        conn.close()
        res = self.mdb.list_chungyak_calendar_events("2026-12", event_type="receipt_start")
        self.assertEqual(len(res["notices"]), 1)
        self.assertIsNone(res["notices"][0]["cmpet_summary"])
        none = self.mdb.list_chungyak_calendar_events("2026-12", event_type="winner_date")
        self.assertEqual(none.get("notices", []), [])
        self.assertEqual(none["items"], [])

    def test_web_calendar_ux_invariants(self):
        import re as _re

        from chungyak_brief.web_calendar import render_chungyak_calendar_html

        page = render_chungyak_calendar_html("2026-12", today="2026-12-02")
        self.assertIn('data-today="2026-12-02"', page)
        # grouped cards + Korean schedule lines
        self.assertIn("noticeList()", page)
        for label in ("접수 시작", "접수 마감", "당첨 발표", "청약홈 공고", "최저 "):
            self.assertIn(label, page)
        # smart default selection + quick buttons
        self.assertIn("function smartSelect()", page)
        self.assertIn("dates[i] >= TODAY", page)
        self.assertIn('id="cal-today"', page)
        self.assertIn('id="cal-all"', page)
        self.assertIn(">전체 일정</button>", page)
        self.assertIn("renderSummary(true)", page)  # summary reset to loading at load()
        # filters
        self.assertIn('id="cal-region"', page)
        for v in ('value="MOOSUNWI">무순위', 'value="PUBLIC">공공', 'value="IMUI">임의', 'value="CANCEL_RE">취소',
                  'value="receipt_start">접수시작', 'value="receipt_end">접수마감', 'value="winner_date">당첨발표'):
            self.assertIn(v, page)
        # legend matches cell badges
        self.assertIn('<span class="b rs">시</span> 접수 시작', page)
        self.assertIn('<span class="b re">마</span> 접수 마감', page)
        self.assertIn('<span class="b wd">발</span> 당첨 발표', page)
        # a11y
        self.assertIn('aria-current="date"', page)
        self.assertIn("aria-pressed=", page)
        self.assertIn('id="cal-detail" aria-live="polite"', page)
        self.assertIn(":focus-visible", page)
        # 360px: .day never carries min-width:44px
        day_rule = _re.search(r"\n\.day\{([^}]*)\}", page).group(1)
        self.assertIn("min-width:0", day_rule)
        self.assertNotIn("min-width:44px", day_rule)
        self.assertIn("repeat(7,minmax(0,1fr))", page)
        # injection / numeric re-parse guards
        self.assertNotIn("onclick=", page.lower())
        self.assertNotIn("Number(", page)
        self.assertNotIn("parseFloat(", page)
        self.assertIn("esc(it.house_name)", page)


# =========================================================================================================
# 유리한 청약방식 추천 (StrategyRecommendation) + [TG-01] single-block cap
# =========================================================================================================
class StrategyRecommendationTests(unittest.TestCase):
    def setUp(self):
        self.engine = EligibilityEngine()

    def test_moosunwi_first(self):
        n = make_notice("MS", notice_key="MOOSUNWI:MS:MS", notice_type=NoticeType.MOOSUNWI)
        s = self.engine.evaluate(n, eligible_profile()).strategy
        self.assertEqual((s.track, s.state, s.label), ("MOOSUNWI", StrategyState.MATCHED, "무순위(줍줍) 신청"))
        self.assertNotIn("청약통장 무관", " ".join((s.label,) + s.reasons))

    def test_special_track(self):
        n = make_notice("SP", special_supply_types=["NEWLYWED", "FIRST_LIFE"])
        res = self.engine.evaluate(n, eligible_profile(special_types=["FIRST_LIFE"]))
        s = res.strategy
        self.assertEqual(s.track, "SPECIAL:FIRST_LIFE")
        # [DATA-01] 특공 소득·자산 등 세부요건은 입력받지 않음 -> 확인필요, 절대 MATCHED/ELIGIBLE 아님
        self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
        self.assertEqual(s.state, StrategyState.POSSIBLE)
        self.assertIn("특공 세부요건(소득·자산 등)", s.unknowns)
        self.assertEqual(s.label, "생애최초 특공 우선")
        # homeless unknown -> POSSIBLE, never MATCHED
        s2 = self.engine.evaluate(n, eligible_profile(special_types=["FIRST_LIFE"], is_homeless=None)).strategy
        self.assertEqual(s2.track, "SPECIAL:FIRST_LIFE")
        self.assertEqual(s2.state, StrategyState.POSSIBLE)
        self.assertIn("무주택 여부", s2.unknowns)

    def test_general_local(self):
        s = self.engine.evaluate(make_notice("GL"), eligible_profile()).strategy
        self.assertEqual((s.track, s.state), ("GENERAL_LOCAL", StrategyState.MATCHED))
        self.assertEqual(s.label, "1순위 해당지역(시·도 기준)")
        s2 = self.engine.evaluate(make_notice("GL"), eligible_profile(account_months=None)).strategy
        self.assertEqual((s2.track, s2.state), ("GENERAL_LOCAL", StrategyState.POSSIBLE))

    def test_general_other(self):
        s = self.engine.evaluate(make_notice("GO", region_sido="경기"), eligible_profile(residence_sido="서울")).strategy
        self.assertEqual((s.track, s.state), ("GENERAL_OTHER", StrategyState.MATCHED))
        self.assertEqual(s.label, "1순위 기타지역(광역/전국)")
        imui = make_notice("IM", notice_key="IMUI:IM:IM", notice_type=NoticeType.IMUI)
        self.assertEqual(self.engine.evaluate(imui, eligible_profile()).strategy.track, "GENERAL_OTHER")

    def test_unknown_for_empty_profile(self):
        empty = UserProfile(chat_id="e1")
        self.assertTrue(empty.is_empty())
        for n in (make_notice("U1"), make_notice("U2", notice_key="IMUI:U2:U2", notice_type=NoticeType.IMUI)):
            with self.subTest(n=n.notice_key):
                s = self.engine.evaluate(n, empty).strategy
                self.assertEqual((s.track, s.state, s.label), ("UNKNOWN", StrategyState.UNKNOWN, "조건 입력 시 추천"))
                self.assertTrue(s.unknowns)

    def test_profile_not_empty_with_sigungu_or_head(self):
        self.assertFalse(UserProfile(chat_id="x", residence_sigungu="화성시").is_empty())
        self.assertFalse(UserProfile(chat_id="x", is_household_head=True).is_empty())

    def test_not_applicable_when_ineligible(self):
        res = self.engine.evaluate(make_notice("NA", min_price_eok=Decimal("9")), eligible_profile())
        self.assertEqual(res.status, EligibilityStatus.INELIGIBLE)
        s = res.strategy
        self.assertEqual((s.track, s.state, s.label), ("NONE", StrategyState.NOT_APPLICABLE, "자격 요건 미충족"))
        self.assertEqual(s.reasons, tuple(res.reasons[:2]))
        self.assertNotIn("🎯 추천", render_notice_block(make_notice("NA"), res))

    def test_data01_none_never_fake_certainty(self):
        from chungyak_brief.eligibility import recommend_strategy

        cases = [
            (make_notice("D1"), UserProfile(chat_id="d", account_months=24)),
            (make_notice("D2", is_regulated=None), eligible_profile(residence_years=None, is_household_head=None)),
            (make_notice("D3", region_sido=None), eligible_profile()),
            (make_notice("D4", special_supply_types=["NEWLYWED"]), eligible_profile(special_types=None)),
        ]
        for notice, prof in cases:
            with self.subTest(n=notice.notice_key):
                res = self.engine.evaluate(notice, prof)
                s = recommend_strategy(notice, prof, res)
                self.assertEqual(s, res.strategy)
                if res.status != EligibilityStatus.ELIGIBLE:
                    self.assertNotEqual(s.state, StrategyState.MATCHED)
                text = " ".join((s.label,) + s.reasons + s.unknowns)
                self.assertNotIn("추첨", text)
                self.assertNotIn("85㎡ 초과", text)
                self.assertNotRegex(text, r"\d+(\.\d+)?\s*(점|%)")  # no numeric scores / fake odds

    def test_card_shows_strategy(self):
        res = self.engine.evaluate(make_notice("C"), eligible_profile())
        block = render_notice_block(make_notice("C"), res)
        self.assertIn("🎯 추천 <b>1순위 해당지역(시·도 기준)</b>", block)

    def test_render_notice_block_tg01_cap(self):
        huge_url = "https://www.applyhome.co.kr/" + "a" * 500
        n = make_notice("BIG", house_name=XSS * 50, region_sigungu="구" * 300, cmpet_summary="<b>" * 400,
                        homepage_url=huge_url)
        res = self.engine.evaluate(n, eligible_profile())
        res.reasons = [XSS * 200] * 5
        res.unknowns = ["&" * 500] * 5
        block = render_notice_block(n, res)
        self.assertTrue(within_limits(block), measure_message(block))
        self.assertNotIn(huge_url, block)  # >200 char URL omitted
        # split_blocks never emits an oversized message even for a forged oversized block
        forged = "x" * (MAX_VISIBLE_CHARS + 500)
        for text, idxs in split_blocks("hdr", [block, forged, block]):
            self.assertTrue(within_limits(text), measure_message(text))
        covered = sorted(i for _t, idxs in split_blocks("hdr", [block, forged, block]) for i in idxs)
        self.assertEqual(covered, [0, 1, 2])


# =========================================================================================================
# 정기알림 vs 맞춤알림 역할 분리: 순수 시장 다이제스트, 통장 종류·가점·인정금액·출생연도, Role Hub
# =========================================================================================================
class RegularDecoupledDigestTests(_ServiceBase):
    """REGULAR_DAILY never consults UserProfile / EligibilityEngine — only RegularSubPrefs."""

    def setUp(self):
        super().setUp()
        self.active = {"c1"}

    def test_ineligible_custom_profile_does_not_filter_regular_digest(self):
        # 맞춤 프로필상 INELIGIBLE (부산만 관심 + 예산 1억 + 청약저축) 이지만 정기 다이제스트는 그대로 받아야 한다.
        self.db.update_profile("c1", preferred_regions=["부산"], max_price_eok=Decimal("1"),
                               account_type=AccountType.SAVINGS, custom_alert_enabled=False)
        notice = self.db.get_notice(make_notice().notice_key)
        self.assertEqual(EligibilityEngine().evaluate(notice, self.db.get_profile("c1")).status,
                         EligibilityStatus.INELIGIBLE)
        self.db.set_regular_sub("c1", True)
        with patch.object(EligibilityEngine, "evaluate", side_effect=AssertionError("engine used by regular")):
            st = self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st["regular_daily"]["sent"], 1)
        self.assertEqual([r["channel_type"] for r in self.db.list_deliveries()], ["REGULAR_DAILY"])
        text = sends(self.channel)[0]["text"]
        self.assertNotIn(EligibilityStatus.INELIGIBLE.badge, text)  # result=None: no qualification badge
        self.assertNotIn(EligibilityStatus.ELIGIBLE.badge, text)

    def test_sub_regions_and_sub_max_price_filter_the_digest(self):
        self.db.update_profile("c1", custom_alert_enabled=False)  # isolate the regular channel
        self.db.upsert_notice(make_notice("SEL", region_sido="서울", min_price_eok=Decimal("12")))
        self.db.upsert_notice(make_notice("BSN", region_sido="부산", min_price_eok=Decimal("4")))
        self.db.upsert_notice(make_notice("NOP", region_sido="서울", min_price_eok=None))
        self.db.update_regular_prefs("c1", enabled=True, regions=["서울", "경기"], max_price_eok=Decimal("10"))
        st = self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        keys = sorted(r["notice_key"].split(":")[1] for r in self.db.list_deliveries())
        # T1(경기 5.2억) + NOP(서울, 분양가 미공개 -> 유지); SEL(12억 > 10억), BSN(부산) 제외
        self.assertEqual(keys, ["NOP", "T1"])
        self.assertEqual(st["regular_daily"]["notices"], 2)

    def test_regular_filter_ignores_profile_regions_and_budget(self):
        prefs = RegularSubPrefs(chat_id="c1", is_enabled=True, regions=["부산"], max_price_eok=Decimal("3"))
        n_busan = make_notice("B", region_sido="부산", min_price_eok=Decimal("2.5"))
        n_gyeonggi = make_notice("G", region_sido="경기", min_price_eok=Decimal("2"))
        n_pricey = make_notice("P", region_sido="부산", min_price_eok=Decimal("3.01"))
        n_unknown = make_notice("U", region_sido=None, min_price_eok=Decimal("1"))
        got = filter_regular_notices([n_busan, n_gyeonggi, n_pricey, n_unknown], prefs, date(2026, 11, 26))
        self.assertEqual([n.notice_key.split(":")[1] for n in got], ["B", "U"])
        self.assertEqual((prefs.sub_regions, prefs.sub_max_price_eok), (["부산"], Decimal("3")))
        self.assertTrue(prefs.matches(n_busan))
        self.assertFalse(prefs.matches(n_pricey))

    def test_regular_digest_excludes_officetel(self):
        self.db.update_profile("c1", custom_alert_enabled=False, include_officetel=True)
        self.db.upsert_notice(make_notice("OF", house_type=HouseType.OFFICETEL))
        self.db.set_regular_sub("c1", True)
        self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual([r["notice_key"].split(":")[1] for r in self.db.list_deliveries()], ["T1"])

    def test_custom_to_regular_dedup_still_holds(self):
        self.db.update_regular_prefs("c1", enabled=True, regions=["경기"])
        svc = self.service()
        svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))  # CUSTOM_MATCH SENT
        self.assertEqual(len(sends(self.channel)), 1)
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st["regular_daily"]["chats"], 0)
        self.assertEqual(len(sends(self.channel)), 1)
        self.assertEqual([r["channel_type"] for r in self.db.list_deliveries()], ["CUSTOM_MATCH"])

    def test_custom_unknown_also_suppresses_regular(self):
        self.db.set_regular_sub("c1", True)
        svc = self.service(channel=_TimeoutChannel())
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        self.assertEqual(st["custom"]["unknown"], 1)
        st2 = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertEqual(st2["regular_daily"]["chats"], 0)


class ProfileSplitStorageTests(unittest.TestCase):
    def setUp(self):
        self.db = ChungyakDatabase(":memory:")

    def tearDown(self):
        self.db.close()

    def test_delete_profile_preserves_regular_subs(self):
        self.db.update_profile("u1", residence_sido="서울", chungyak_score=50)
        self.db.update_regular_prefs("u1", enabled=True, regions=["서울"], max_price_eok=Decimal("8"), areas=["84"])
        self.assertTrue(self.db.delete_profile("u1"))
        self.assertIsNone(self.db.get_profile("u1"))
        prefs = self.db.get_regular_prefs("u1")
        self.assertEqual((prefs.is_enabled, prefs.regions, prefs.max_price_eok, prefs.areas),
                         (True, ["서울"], Decimal("8"), ["84"]))
        self.assertEqual(self.db.list_regular_sub_chat_ids(), ["u1"])
        # explicit options only
        self.assertTrue(self.db.delete_regular_sub("u1"))
        self.assertIsNone(self.db.get_regular_sub("u1"))
        self.db.update_profile("u2", residence_sido="부산")
        self.db.set_regular_sub("u2", True)
        self.db.delete_profile("u2", include_regular=True)
        self.assertIsNone(self.db.get_regular_sub("u2"))

    def test_new_profile_fields_persist_and_validate(self):
        p = self.db.update_profile("u1", birth_year=1990, account_type="청약예금", chungyak_score=0,
                                   recognized_amount_manwon=1200, deposit_manwon=300)
        self.assertEqual((p.birth_year, p.account_type, p.chungyak_score, p.recognized_amount_manwon, p.deposit_manwon),
                         (1990, AccountType.DEPOSIT, 0, 1200, 300))  # 인정금액 != 예치금 (never merged)
        self.assertFalse(p.is_empty())
        with self.db._read() as conn:
            raw = dict(conn.execute("SELECT account_type, birth_year, typeof(birth_year) t FROM chungyak_user_profiles")
                       .fetchone())
        self.assertEqual(raw, {"account_type": "DEPOSIT", "birth_year": 1990, "t": "integer"})
        for bad in ({"birth_year": 1919}, {"birth_year": 2026}, {"chungyak_score": 85}, {"chungyak_score": -1},
                    {"account_type": "BOGUS"}, {"recognized_amount_manwon": -5}, {"birth_year": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.db.update_profile("u1", **bad)
        self.assertEqual(self.db.get_profile("u1").birth_year, 1990)  # rejected writes leave the row unchanged
        self.assertEqual(self.db.update_profile("u1", account_type=None, chungyak_score=None).account_type, None)
        for field_name in ("birth_year", "account_type", "chungyak_score", "recognized_amount_manwon"):
            with self.subTest(field=field_name):
                self.assertIn(field_name, UserProfile.ANSWER_FIELDS)
                self.assertFalse(UserProfile(chat_id="x", **{field_name: {
                    "birth_year": 1990, "account_type": AccountType.SAVINGS, "chungyak_score": 10,
                    "recognized_amount_manwon": 600}[field_name]}).is_empty())
        with self.assertRaises(ValueError):
            UserProfile(chat_id="x", account_type="NOPE")
        self.assertEqual(AccountType.parse("주택청약종합저축"), AccountType.COMPREHENSIVE)
        self.assertIsNone(AccountType.parse(""))

    def test_corrupt_stored_values_read_as_unknown(self):
        self.db.ensure_profile("u1")
        with self.db._tx() as conn:
            conn.execute("UPDATE chungyak_user_profiles SET account_type = 'X', chungyak_score = 999, birth_year = 5")
        p = self.db.get_profile("u1")
        self.assertEqual((p.account_type, p.chungyak_score, p.birth_year), (None, None, None))

    def test_regular_region_and_price_prefs_normalize(self):
        prefs = self.db.update_regular_prefs("u1", regions=["경기도", "SEL", "bogus", "서울"], max_price_eok="9.50")
        self.assertEqual((prefs.regions, prefs.max_price_eok, prefs.is_enabled), (["서울", "경기"], Decimal("9.5"), False))
        with self.db._read() as conn:
            raw = dict(conn.execute("SELECT sub_regions_json, sub_max_price_eok FROM chungyak_regular_subs").fetchone())
        self.assertEqual(raw["sub_max_price_eok"], "9.5")
        self.assertEqual(json.loads(raw["sub_regions_json"]), ["서울", "경기"])
        prefs = self.db.update_regular_prefs("u1", regions=None, max_price_eok=None)
        self.assertEqual((prefs.regions, prefs.max_price_eok), (None, None))
        self.assertEqual(self.db.update_regular_prefs("u1", max_price_eok="0").max_price_eok, None)

    def test_legacy_profile_and_regular_tables_migrate_idempotently(self):
        from chungyak_brief.storage.db import PROFILE_MIGRATIONS

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            _make_legacy_sidecar(path)
            conn = sqlite3.connect(path)
            try:
                conn.execute("""CREATE TABLE chungyak_user_profiles (chat_id TEXT PRIMARY KEY, residence_sido TEXT,
                    residence_sigungu TEXT, residence_years INTEGER, is_homeless INTEGER, is_household_head INTEGER,
                    account_months INTEGER, deposit_manwon INTEGER, payment_count INTEGER, preferred_regions TEXT,
                    max_price_eok TEXT, desired_area_m2 TEXT, special_types TEXT, include_officetel INTEGER,
                    custom_alert_enabled INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
                conn.execute("INSERT INTO chungyak_user_profiles (chat_id, residence_sido, created_at, updated_at) "
                             "VALUES ('777', '서울', 't', 't')")
                conn.commit()
            finally:
                conn.close()
            for _ in range(2):
                ChungyakDatabase(path).close()
            conn = sqlite3.connect(path)
            try:
                pcols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_user_profiles)").fetchall()}
                rcols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_regular_subs)").fetchall()}
            finally:
                conn.close()
            self.assertTrue({c for c, _ in PROFILE_MIGRATIONS} <= pcols)
            self.assertTrue({"sub_regions_json", "sub_max_price_eok"} <= rcols)
            db = ChungyakDatabase(path)
            try:
                p = db.get_profile("777")
                self.assertEqual((p.residence_sido, p.birth_year, p.account_type), ("서울", None, None))
                prefs = db.get_regular_prefs("777")
                self.assertEqual((prefs.is_enabled, prefs.regions, prefs.max_price_eok), (True, None, None))
            finally:
                db.close()


class AccountTypeEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.engine = EligibilityEngine()
        self.public = make_notice("PB", notice_key="PUBLIC:PB:PB", notice_type=NoticeType.PUBLIC, min_area_m2=Decimal("59"))
        self.private = make_notice("PV", min_area_m2=Decimal("74.5"))
        self.private_big = make_notice("PX", min_area_m2=Decimal("84"), max_area_m2=Decimal("101"))
        self.moosunwi = make_notice("MO", notice_key="MOOSUNWI:MO:MO", notice_type=NoticeType.MOOSUNWI)

    def status(self, notice, atype):
        return self.engine.evaluate(notice, eligible_profile(account_type=atype))

    def test_account_type_matrix(self):
        S, E, I = EligibilityStatus.PARTIAL_UNKNOWN, EligibilityStatus.ELIGIBLE, EligibilityStatus.INELIGIBLE
        matrix = {
            AccountType.COMPREHENSIVE: (E, E, E),
            AccountType.SAVINGS: (E, I, I),
            AccountType.DEPOSIT: (I, E, E),
            AccountType.INSTALLMENT: (I, E, I),
            None: (S, S, S),
        }
        for atype, (pub, priv, priv_big) in matrix.items():
            with self.subTest(atype=atype):
                self.assertEqual(self.status(self.public, atype).status, pub)
                self.assertEqual(self.status(self.private, atype).status, priv)
                self.assertEqual(self.status(self.private_big, atype).status, priv_big)
                # 무순위는 통장 종류가 자격 게이트가 아니다
                mo = self.status(self.moosunwi, atype)
                self.assertNotEqual(mo.status, I)
                self.assertNotIn("통장 종류", mo.unknowns)

    def test_reasons_and_unknown_labels(self):
        self.assertIn("청약예금·부금은 공공분양 불가", self.status(self.public, AccountType.DEPOSIT).reasons)
        self.assertIn("청약저축은 민영주택 불가", self.status(self.private, AccountType.SAVINGS).reasons)
        self.assertIn("청약부금은 전용 85㎡ 이하만 가능", self.status(self.private_big, AccountType.INSTALLMENT).reasons)
        self.assertIn("통장 종류", self.status(self.private, None).unknowns)
        # max_area 미상이면 min_area 로 판단, 둘 다 미상이면 제외하지 않는다
        only_min = make_notice("PM", min_area_m2=Decimal("85.01"), max_area_m2=None)
        self.assertEqual(self.status(only_min, AccountType.INSTALLMENT).status, EligibilityStatus.INELIGIBLE)
        no_area = make_notice("PN", min_area_m2=None, max_area_m2=None)
        self.assertEqual(self.status(no_area, AccountType.INSTALLMENT).status, EligibilityStatus.ELIGIBLE)
        boundary = make_notice("PB85", min_area_m2=Decimal("59"), max_area_m2=Decimal("85"))
        self.assertEqual(self.status(boundary, AccountType.INSTALLMENT).status, EligibilityStatus.ELIGIBLE)

    def test_recognized_amount_never_merged_with_deposit(self):
        # 예치금 미달은 인정금액으로 메워지지 않는다
        res = self.engine.evaluate(self.private, eligible_profile(deposit_manwon=100, recognized_amount_manwon=5000))
        self.assertEqual(res.status, EligibilityStatus.INELIGIBLE)
        self.assertTrue(any("예치금 100만" in r for r in res.reasons))
        # 인정금액만 있고 공고에 공공 기준이 없으면 임의 기준으로 탈락시키지 않는다
        pub = self.engine.evaluate(self.public, eligible_profile(recognized_amount_manwon=1))
        self.assertEqual(pub.status, EligibilityStatus.ELIGIBLE)

    def test_score_is_display_only(self):
        low = self.engine.evaluate(self.private, eligible_profile(chungyak_score=0))
        self.assertEqual(low.status, EligibilityStatus.ELIGIBLE)
        self.assertEqual(low.strategy.label, "1순위 해당지역(시·도 기준) · 가점 0점")
        other = self.engine.evaluate(make_notice("GO", region_sido="경기"),
                                     eligible_profile(residence_sido="서울", chungyak_score=65)).strategy
        self.assertEqual((other.track, other.label), ("GENERAL_OTHER", "1순위 기타지역(광역/전국) · 가점 65점"))
        mo = self.engine.evaluate(self.moosunwi, eligible_profile(chungyak_score=65)).strategy
        self.assertNotIn("가점", mo.label)

    def test_data01_moosunwi_partial_unknown_is_possible_not_matched(self):
        res = self.engine.evaluate(self.moosunwi, UserProfile(chat_id="m", residence_sido="서울"))
        self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
        self.assertEqual((res.strategy.track, res.strategy.state), ("MOOSUNWI", StrategyState.POSSIBLE))
        ok = self.engine.evaluate(self.moosunwi, eligible_profile())
        self.assertEqual(ok.status, EligibilityStatus.ELIGIBLE)
        self.assertEqual(ok.strategy.state, StrategyState.MATCHED)
        empty = self.engine.evaluate(self.moosunwi, UserProfile(chat_id="e"))
        self.assertNotEqual(empty.strategy.state, StrategyState.MATCHED)


class RoleHubUxTests(unittest.TestCase):
    def setUp(self):
        ib._DRAFTS.clear()
        self.db = ChungyakDatabase(":memory:")
        for n in sample_notices():
            self.db.upsert_notice(n)
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, include_samples=True,
                                          today_provider=lambda: date(2026, 11, 24))

    def tearDown(self):
        ib._DRAFTS.clear()
        self.db.close()

    def cb(self, data: str, chat: str = "u1"):
        return self.bot.handle_update({"callback_query": {"id": "q", "data": data,
                                                          "message": {"chat": {"id": chat}, "message_id": 7}}})

    def last_view(self) -> dict:
        return [p for m, p in self.channel.call_log if m in ("editMessageText", "sendMessage")][-1]

    @staticmethod
    def datas(markup: dict) -> list[str]:
        return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]

    def test_hub_regular_custom_entry_points(self):
        self.assertEqual(self.bot.handle_update({"message": {"chat": {"id": "u1"}, "text": "/start"}}), "/start")
        hub = self.last_view()
        self.assertIn("정기알림", hub["text"])
        self.assertIn("맞춤알림", hub["text"])
        self.assertEqual(self.datas(hub["reply_markup"])[:2], ["cy:regular", "cy:custom"])
        self.assertEqual(self.cb("cy:home"), "home")
        self.assertEqual(self.last_view()["text"], hub["text"])  # backward-compatible cy:home -> hub
        self.cb("cy:regular")
        self.assertIn("cy:rr:menu", self.datas(self.last_view()["reply_markup"]))
        self.cb("cy:regv")  # legacy callback still renders the regular screen
        self.assertIn("cy:rp:menu", self.datas(self.last_view()["reply_markup"]))
        self.cb("cy:custom")
        custom = self.last_view()
        for label in ("나이", "통장", "가점", "인정금액", "예치금", "거주지", "특공"):
            self.assertIn(label, custom["text"])
        self.assertEqual(self.datas(custom["reply_markup"])[:3], ["cy:wiz:1", "cy:pre:menu", "cy:adv"])

    def test_new_profile_callbacks(self):
        self.cb("cy:ask:atype")
        self.assertEqual(self.datas(self.last_view()["reply_markup"])[:4], ["cy:at:C", "cy:at:S", "cy:at:D", "cy:at:I"])
        self.cb("cy:at:D")
        self.assertEqual(self.db.get_profile("u1").account_type, AccountType.DEPOSIT)
        self.cb("cy:at:ZZ")  # tampered -> no change
        self.assertEqual(self.db.get_profile("u1").account_type, AccountType.DEPOSIT)
        self.cb("cy:sc:60")
        self.assertIn("cy:sc:65", self.datas(self.last_view()["reply_markup"]))  # stepper stays on screen
        self.cb("cy:sc:65")
        self.assertEqual(self.db.get_profile("u1").chungyak_score, 65)
        for bad in ("cy:sc:85", "cy:sc:-1", "cy:sc:６５", "cy:sc:abc"):
            self.cb(bad)
            self.assertEqual(self.db.get_profile("u1").chungyak_score, 65, bad)
        self.cb("cy:by:1990")
        self.cb("cy:by:1989")
        self.assertEqual(self.db.get_profile("u1").birth_year, 1989)
        self.cb("cy:by:1800")
        self.assertEqual(self.db.get_profile("u1").birth_year, 1989)
        self.cb("cy:ram:1500")
        self.assertEqual(self.db.get_profile("u1").recognized_amount_manwon, 1500)
        self.cb("cy:ram:7")  # not an offered choice
        self.assertEqual(self.db.get_profile("u1").recognized_amount_manwon, 1500)
        self.assertIsNone(self.db.get_profile("u1").deposit_manwon)  # 인정금액 never writes 예치금
        self.cb("cy:custom")
        text = self.last_view()["text"]
        self.assertIn("1989년생", text)
        self.assertIn("청약예금", text)
        self.assertIn("65점", text)
        self.assertIn("1500만", text)
        for cbd, field_name in (("cy:at:U", "account_type"), ("cy:sc:U", "chungyak_score"),
                                ("cy:by:U", "birth_year"), ("cy:ram:U", "recognized_amount_manwon")):
            self.cb(cbd)
            self.assertIsNone(getattr(self.db.get_profile("u1"), field_name), cbd)

    def test_regular_region_and_price_callbacks_do_not_touch_profile(self):
        self.db.update_profile("u1", preferred_regions=["부산"], max_price_eok=Decimal("3"))
        self.cb("cy:rr:menu")
        kb = self.datas(self.last_view()["reply_markup"])
        self.assertIn("cy:rr:SEL", kb)
        self.assertIn("cy:rr:X", kb)
        self.cb("cy:rr:SEL")
        self.cb("cy:rr:GGI")
        self.cb("cy:rr:SEL")
        self.cb("cy:rr:ZZZ")
        self.assertEqual(self.db.get_regular_prefs("u1").regions, ["경기"])
        self.cb("cy:rp:menu")
        self.assertIn("cy:rp:U", self.datas(self.last_view()["reply_markup"]))
        self.cb("cy:rp:10")
        self.assertEqual(self.db.get_regular_prefs("u1").max_price_eok, Decimal("10"))
        self.cb("cy:rp:999")  # not offered -> unchanged
        self.assertEqual(self.db.get_regular_prefs("u1").max_price_eok, Decimal("10"))
        self.assertIn("10억", self.last_view()["text"])  # picker shows the current cap
        self.assertIn("10억 이하", self.bot.render_regular(self.db.get_profile("u1"))[0])
        p = self.db.get_profile("u1")
        self.assertEqual((p.preferred_regions, p.max_price_eok), (["부산"], Decimal("3")))  # 맞춤 untouched
        self.assertFalse(self.db.get_regular_prefs("u1").is_enabled)  # filter edits never subscribe
        self.cb("cy:rr:X")
        self.cb("cy:rp:U")
        prefs = self.db.get_regular_prefs("u1")
        self.assertEqual((prefs.regions, prefs.max_price_eok), (None, None))

    def test_spec_callbacks_ascii_within_64_bytes(self):
        profile = self.db.update_profile("u1", chungyak_score=0, birth_year=1920)
        views = [self.bot.render_home(profile), self.bot.render_custom(profile), self.bot.render_advanced(profile),
                 self.bot.render_regular(profile), self.bot.render_regular_regions("u1"),
                 self.bot.render_regular_price("u1")]
        views += [self.bot.render_question(profile, f) for f in ("atype", "score", "birth", "ramt")]
        seen: set[str] = set()
        for text, markup in views:
            self.assertTrue(within_limits(text))
            for data in self.datas(markup):
                self.assertTrue(data.startswith("cy:") and callback_ok(data), data)
                self.assertLessEqual(len(data.encode("ascii")), 64)
                seen.add(data)
        for expected in ("cy:regular", "cy:custom", "cy:rr:SEL", "cy:rr:X", "cy:rp:5", "cy:rp:U", "cy:ask:atype",
                         "cy:ask:score", "cy:ask:ramt", "cy:ask:birth", "cy:list", "cy:cal:0:a", "cy:reg:onv"):
            self.assertIn(expected, seen)
        self.assertNotIn("cy:sc:-1", seen)  # stepper never offers out-of-range values
        self.assertNotIn("cy:by:1919", seen)


# =========================================================================================================
# Option A: 텔레그램 3줄 슬림 카드 + 3건/페이지 목록 + 1건씩 슬라이드, 모바일 웹 카드뷰 (/chungyak)
# =========================================================================================================
TG_DIVIDER_TEXT = "──────────────"
LIST_TODAY = date(2026, 12, 1)


def _units(text: str) -> int:
    """Conservative 360px width estimate (ASCII = 1, everything else = 2, FE0F/ZWJ = 0)."""
    return sum(0 if ord(ch) in (0xFE0F, 0x200D) else (1 if ord(ch) < 0x2500 else 2) for ch in text)


class SlimCardTemplateTests(unittest.TestCase):
    def test_compact_block_is_three_lines_with_badge_strategy_and_link(self):
        n = make_notice("K1", cmpet_summary="최고 12.5:1")
        res = EligibilityEngine().evaluate(n, eligible_profile())
        block = render_notice_block(n, res, compact=True)
        lines = block.split("\n")
        self.assertEqual(len(lines), 3, block)
        self.assertTrue(lines[0].startswith("🏢 <b>테스트 단지 K1</b> <i>"))
        self.assertIn("📍 경기 화성시 · 🗓 12.02~12.31", lines[1])
        self.assertIn("💰 <b>5.2억</b>", lines[1])
        self.assertIn("📊 <b>최고 12.5:1</b>", lines[1])
        self.assertTrue(lines[2].startswith(res.status.badge))
        self.assertIn('<a href="https://www.applyhome.co.kr">공고</a>', lines[2])
        self.assertTrue(within_limits(block))
        # full detail stays the default (supply/winner/청약홈 공고 보기)
        full = render_notice_block(n, res)
        self.assertIn("청약홈 공고 보기", full)
        self.assertGreater(len(full.split("\n")), 3)

    def test_compact_block_escapes_and_drops_unsafe_link(self):
        n = make_notice("K2", house_name=XSS * 3, region_sigungu=XSS, homepage_url="javascript:alert(1)",
                        revision=2)
        block = render_notice_block(n, compact=True)
        self.assertNotIn("<script>", block)
        self.assertNotIn("<a ", block)
        self.assertIn("✏️ 정정", block.split("\n")[0])
        self.assertEqual(len(block.split("\n")), 2)  # no result + no safe link -> 2 lines
        self.assertTrue(within_limits(block))
        self.assertLessEqual(len(re.sub(r"<[^>]+>", "", block.split("\n")[0])), 80)

    def test_split_blocks_separates_cards_with_divider(self):
        parts = split_blocks("📋 <b>헤더</b>", ["A", "B", "C"], "꼬리")
        self.assertEqual(len(parts), 1)
        text, idxs = parts[0]
        self.assertEqual(idxs, [0, 1, 2])
        self.assertEqual(text, f"📋 <b>헤더</b>\n\nA\n{TG_DIVIDER_TEXT}\nB\n{TG_DIVIDER_TEXT}\nC\n\n꼬리")
        from market_brief.channels.tg_ui_style import TG_DIVIDER

        self.assertEqual(TG_DIVIDER, TG_DIVIDER_TEXT)


class SlimListPaginationTests(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        os.environ.pop("REPORT_BASE_URL", None)
        self.db = ChungyakDatabase(":memory:")
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, today_provider=lambda: LIST_TODAY)
        for i in range(7):
            self.db.upsert_notice(make_notice(f"L{i}", receipt_start=date(2026, 11, 20) + timedelta(days=i),
                                              receipt_end=date(2026, 12, 20)))

    def tearDown(self):
        self.db.close()
        self._env.stop()

    def cb(self, data: str):
        return self.bot.handle_update({"callback_query": {"id": "q", "data": data,
                                                          "message": {"chat": {"id": "u1"}, "message_id": 7}}})

    def last_view(self) -> dict:
        return [p for m, p in self.channel.call_log if m in ("editMessageText", "sendMessage")][-1]

    @staticmethod
    def datas(markup: dict) -> list[str]:
        return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]

    @staticmethod
    def texts(markup: dict) -> list[str]:
        return [b["text"] for row in markup["inline_keyboard"] for b in row]

    def assert_markup_ok(self, markup: dict) -> None:
        limits = {1: 34, 2: 16, 3: 10}
        for row in markup["inline_keyboard"]:
            self.assertIn(len(row), limits, row)
            for btn in row:
                self.assertLessEqual(_units(btn["text"]), limits[len(row)], btn["text"])
                if "callback_data" in btn:
                    self.assertTrue(callback_ok(btn["callback_data"]), btn["callback_data"])

    def test_today_shows_three_slim_cards_per_page(self):
        self.assertEqual(ib.LIST_PAGE_SIZE, 3)
        self.assertEqual(self.bot.handle_update({"message": {"chat": {"id": "u1"}, "text": "/today"}}), "/today")
        view = self.last_view()
        text = view["text"]
        self.assertIn("진행중 공고", text)
        self.assertIn("<b>7</b>건 · 1/3쪽", text)
        self.assertEqual(text.count(TG_DIVIDER_TEXT), 2)
        self.assertEqual(text.count("🏢 "), 3)
        self.assertNotIn("청약홈 공고 보기", text)  # slim cards only on list pages
        self.assertTrue(within_limits(text))
        datas = self.datas(view["reply_markup"])
        self.assertEqual(datas[:2], ["cy:list:0", "cy:list:1"])  # page 0: no ◀ 이전
        for expected in ("cy:card:0", "cy:cal:0:m:r:0", "cy:home", "cy:list:0"):
            self.assertIn(expected, datas)
        self.assertNotIn("◀ 이전", self.texts(view["reply_markup"]))
        self.assertIn("1/3", self.texts(view["reply_markup"]))
        self.assertFalse(any("url" in b for row in view["reply_markup"]["inline_keyboard"] for b in row))
        self.assert_markup_ok(view["reply_markup"])

    def test_list_page_navigation_and_clamp(self):
        keys = [n.notice_key for n, _ in self.bot.list_items(UserProfile(chat_id="u1"))]
        self.assertEqual(len(keys), 7)
        self.assertEqual(self.cb("cy:list:1"), "list")
        mid = self.last_view()
        self.assertIn("2/3쪽", mid["text"])
        for k in keys[3:6]:
            self.assertIn(f"테스트 단지 {k.split(':')[1]}", mid["text"])
        self.assertEqual(self.datas(mid["reply_markup"])[:3], ["cy:list:0", "cy:list:1", "cy:list:2"])
        self.assertIn("cy:card:3", self.datas(mid["reply_markup"]))
        self.assert_markup_ok(mid["reply_markup"])
        self.cb("cy:list:99")  # clamped to the last page
        last = self.last_view()
        self.assertIn("3/3쪽", last["text"])
        self.assertEqual(last["text"].count("🏢 "), 1)
        self.assertNotIn("▶ 다음", self.texts(last["reply_markup"]))
        for legacy in ("cy:list", "cy:list:abc", "cy:list:-1", "cy:list:99999"):
            with self.subTest(data=legacy):
                self.cb(legacy)
                self.assertIn("1/3쪽", self.last_view()["text"])

    def test_card_slide_full_detail(self):
        self.assertEqual(self.cb("cy:card:0"), "card")
        first = self.last_view()
        self.assertIn("공고 1/7", first["text"])
        self.assertIn("청약홈 공고 보기", first["text"])  # compact=False full detail
        self.assertEqual(first["text"].count("🏢 "), 1)
        self.assertTrue(within_limits(first["text"]))
        datas = self.datas(first["reply_markup"])
        self.assertEqual(datas, ["cy:card:1", "cy:list:0", "cy:home"])
        self.assert_markup_ok(first["reply_markup"])
        self.cb("cy:card:4")
        mid = self.datas(self.last_view()["reply_markup"])
        self.assertEqual(mid, ["cy:card:3", "cy:card:5", "cy:list:1", "cy:home"])
        self.cb("cy:card:99")  # clamped to the last notice
        last = self.last_view()
        self.assertIn("공고 7/7", last["text"])
        self.assertEqual(self.datas(last["reply_markup"]), ["cy:card:5", "cy:list:2", "cy:home"])

    def test_web_button_only_with_report_base_url(self):
        profile = UserProfile(chat_id="u1")
        os.environ["REPORT_BASE_URL"] = "https://reports.example.com/some/path"
        markup = self.bot.render_list(profile)[1]
        urls = [b["url"] for row in markup["inline_keyboard"] for b in row if "url" in b]
        self.assertEqual(urls, ["https://reports.example.com/chungyak"])
        self.assertIn("🌐 웹에서 크게 보기", self.texts(markup))
        self.assert_markup_ok(markup)
        self.assertEqual(ib.portal_web_url(environ={"REPORT_BASE_URL": "http://127.0.0.1:8002"}), None)
        self.assertEqual(ib.portal_web_url(environ={}), None)
        os.environ.pop("REPORT_BASE_URL", None)
        markup = self.bot.render_list(profile)[1]
        self.assertFalse(any("url" in b for row in markup["inline_keyboard"] for b in row))

    def test_empty_list_has_no_card_button(self):
        db = ChungyakDatabase(":memory:")
        try:
            bot = ChungyakInteractiveBot(db=db, channel=self.channel, today_provider=lambda: LIST_TODAY)
            text, markup = bot.render_list(UserProfile(chat_id="u1"))
            self.assertIn("공고가 없어요", text)
            self.assertNotIn("cy:card:0", self.datas(markup))
            self.assertEqual(bot.render_card(UserProfile(chat_id="u1"), 3)[0], text)  # empty card -> list
        finally:
            db.close()


class ChungyakListingsPortalTests(unittest.TestCase):
    TODAY = date(2026, 12, 10)

    def setUp(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.storage.db import MarketBriefDatabase

        os.environ.pop("ADMIN_API_TOKEN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.alerts = str(self.dir / "alerts.sqlite3")
        self.client = TestClient(create_admin_app(db_path=self.alerts, env_path=self.dir / "empty.env"))
        self.mdb = MarketBriefDatabase(self.alerts)
        self.sidecar = self.dir / "chungyak_brief.sqlite3"

    def tearDown(self):
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def _seed(self, base: date):
        d = lambda n: base + timedelta(days=n)  # noqa: E731
        cdb = ChungyakDatabase(self.sidecar)
        cdb.upsert_notice(make_notice("OPEN", receipt_start=d(-9), receipt_end=d(5), winner_date=d(12),
                                      min_price_eok=Decimal("12.3400000000000001"),
                                      max_area_m2=Decimal("84.99"),
                                      max_cmpet_rate=Decimal("1234.56789012345678"),
                                      cmpet_summary="최고 1234.56789012345678:1", house_name=XSS))
        cdb.upsert_notice(make_notice("TODAYEND", receipt_start=d(-5), receipt_end=d(0),
                                      homepage_url="javascript:alert(1)"))
        cdb.upsert_notice(make_notice("UP", notice_type=NoticeType.MOOSUNWI, region_sido="서울",
                                      region_sigungu="강남구", receipt_start=d(10), receipt_end=d(12)))
        cdb.upsert_notice(make_notice("CLOSED", receipt_start=d(-20), receipt_end=d(-15)))
        cdb.upsert_notice(make_notice("OLD", receipt_start=d(-100), receipt_end=d(-95)))
        cdb.upsert_notice(make_notice("SMP", is_sample=True, receipt_start=d(-1), receipt_end=d(3)))
        cdb.close()

    def test_missing_db_and_table_return_empty_without_creating(self):
        res = self.mdb.list_chungyak_listings(today=self.TODAY)
        self.assertEqual(res, {"today": "2026-12-10", "items": [], "regions": [], "truncated": False})
        api = self.client.get("/api/chungyak/listings")
        self.assertEqual((api.status_code, api.json()["items"]), (200, []))
        self.assertFalse(self.sidecar.exists())
        sqlite3.connect(self.sidecar).close()
        self.assertEqual(self.mdb.list_chungyak_listings(today=self.TODAY)["items"], [])

    def test_badges_order_filters_and_exact_decimal_text(self):
        self._seed(self.TODAY)
        res = self.mdb.list_chungyak_listings(today=self.TODAY)
        keys = [i["notice_key"].split(":")[1] for i in res["items"]]
        self.assertEqual(keys, ["TODAYEND", "OPEN", "UP"])  # open (마감 임박순) -> upcoming; closed/sample excluded
        by = {i["notice_key"].split(":")[1]: i for i in res["items"]}
        self.assertEqual((by["TODAYEND"]["status"], by["TODAYEND"]["badge"], by["TODAYEND"]["d_day"]),
                         ("open", "오늘마감", 0))
        self.assertEqual((by["OPEN"]["status"], by["OPEN"]["badge"]), ("open", "접수중 D-5"))
        self.assertEqual((by["UP"]["status"], by["UP"]["badge"]), ("upcoming", "접수예정 D-10"))
        self.assertEqual(by["OPEN"]["min_price_eok"], "12.3400000000000001")
        self.assertEqual(by["OPEN"]["max_cmpet_rate"], "1234.56789012345678")
        self.assertEqual(by["OPEN"]["max_area_m2"], "84.99")
        self.assertIsInstance(by["OPEN"]["min_area_m2"], str)
        self.assertEqual(by["OPEN"]["house_name"], XSS)  # raw in JSON; the page escapes it
        self.assertEqual(by["OPEN"]["homepage_url"], "https://www.applyhome.co.kr")
        self.assertIsNone(by["TODAYEND"]["homepage_url"])  # non-https dropped
        self.assertEqual(set(res["regions"]), {"경기", "서울"})
        everything = self.mdb.list_chungyak_listings(status="all", today=self.TODAY)
        keys_all = [i["notice_key"].split(":")[1] for i in everything["items"]]
        self.assertEqual(keys_all, ["TODAYEND", "OPEN", "UP", "CLOSED"])  # OLD (> 45d) excluded
        self.assertEqual(everything["items"][-1]["badge"], "마감")
        only = self.mdb.list_chungyak_listings(region="서울", notice_type="MOOSUNWI", today=self.TODAY)
        self.assertEqual([i["notice_key"].split(":")[1] for i in only["items"]], ["UP"])
        self.assertEqual(set(only["regions"]), {"경기", "서울"})  # dropdown options ignore region/type filters
        capped = self.mdb.list_chungyak_listings(limit=1, today=self.TODAY)
        self.assertEqual((len(capped["items"]), capped["truncated"]), (1, True))

    def test_old_db_without_competition_columns(self):
        _make_legacy_notices(self.sidecar)
        conn = sqlite3.connect(self.sidecar)
        conn.execute("UPDATE chungyak_notices SET receipt_start = '2026-12-05', receipt_end = '2026-12-12', "
                     "min_price_eok = '7.10'")
        conn.commit()
        conn.close()
        res = self.mdb.list_chungyak_listings(today=self.TODAY)
        self.assertEqual(len(res["items"]), 1)
        item = res["items"][0]
        self.assertIsNone(item["max_cmpet_rate"])
        self.assertIsNone(item["cmpet_summary"])
        self.assertEqual((item["min_price_eok"], item["badge"]), ("7.10", "접수중 D-2"))
        conn = sqlite3.connect(self.sidecar)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
        finally:
            conn.close()
        self.assertNotIn("cmpet_summary", cols)  # never migrated by the admin reader

    def test_reader_is_sidecar_readonly_and_float_free(self):
        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        start = reader.index("def list_chungyak_listings")
        body = reader[start:reader.index("\n    def ", start + 10)]
        self.assertIn("_open_readonly_sidecar", body)
        self.assertIn('_table_exists(conn, "chungyak_notices")', body)
        self.assertIn("_table_columns(conn, \"chungyak_notices\")", body)
        self.assertNotIn("ChungyakDatabase", body)
        self.assertNotIn("float(", body)

    def test_listings_api_filters_and_validation(self):
        today_kst = datetime.now(KST).date()
        self._seed(today_kst)
        res = self.client.get("/api/chungyak/listings", params={"notice_type": "MOOSUNWI"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual([i["notice_key"].split(":")[1] for i in res.json()["items"]], ["UP"])
        self.assertEqual(res.json()["today"], today_kst.isoformat())
        all_res = self.client.get("/api/chungyak/listings", params={"status": "all"}).json()
        self.assertIn("CLOSED", [i["notice_key"].split(":")[1] for i in all_res["items"]])
        for params in ({"status": "bad"}, {"notice_type": "NOPE"}, {"region": "<script>"}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get("/api/chungyak/listings", params=params).status_code, 400)

    def test_portal_page_mobile_safe_and_calendar_still_served(self):
        page = self.client.get("/chungyak")
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        html_text = page.text
        for needle in ("box-sizing:border-box", "min-height:44px", "min-width:0", "overflow-x:hidden",
                       'data-tab="listings"', 'data-tab="calendar"', "📋 청약 물건", "📅 청약 캘린더",
                       "aria-selected", "aria-pressed", "addEventListener", "/api/chungyak/listings",
                       "/api/chungyak/calendar", "function esc(", "전체", "일반", "무순위", "공공", "임의", "취소",
                       "접수·예정", "청약홈 공고"):
            self.assertIn(needle, html_text)
        for banned in ("onclick=", "onchange=", "Number(", "parseFloat("):
            self.assertNotIn(banned, html_text)
        self.assertIn('id="cy-root" data-month="', html_text)
        cal_tab = self.client.get("/chungyak", params={"tab": "calendar", "month": "2026-12"}).text
        self.assertIn('data-month="2026-12" data-tab="calendar"', cal_tab)
        hostile = self.client.get("/chungyak", params={"tab": "<script>x</script>", "month": "<script>"}).text
        self.assertIn('data-tab="listings"', hostile)
        self.assertNotIn("<script>x", hostile)
        cal = self.client.get("/chungyak/calendar")
        self.assertEqual(cal.status_code, 200)
        self.assertIn("text/html", cal.headers["content-type"])


# =========================================================================================================
# Top 3 UX: 입주예정월(move_in_ym) sidecar, D-day·규제·입주 배지, 묶음 슬림 발송 + 개인화 웹 URL, 리스팅 필터
# =========================================================================================================
from urllib.parse import parse_qs, urlparse  # noqa: E402

from chungyak_brief.channels.telegram import deadline_tag  # noqa: E402
from chungyak_brief.models import normalize_move_in_ym  # noqa: E402

WEB_ENV = {"REPORT_BASE_URL": "https://reports.example.com/reports/"}


class MoveInYmTests(unittest.TestCase):
    def test_normalize_move_in_ym_formats(self):
        for raw in ("202805", "2028.05", "2028-05", " 2028/05 ", 202805):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_move_in_ym(raw), "2028.05")
        for bad in (None, "", "  ", "2028-13", "2028-00", "20285", "abcdef", "2028.5", "1800.01", True):
            with self.subTest(bad=bad):
                self.assertIsNone(normalize_move_in_ym(bad))

    def test_collector_extracts_mvn_prearnge_ym_outside_hash(self):
        base = dict(APT_DETAIL_REC)
        with_ym = dict(APT_DETAIL_REC, MVN_PREARNGE_YM="2028-05")
        bad_ym = dict(APT_DETAIL_REC, MVN_PREARNGE_YM="미정")
        a = cy_collector.parse_record("APT", base)
        b = cy_collector.parse_record("APT", with_ym)
        c = cy_collector.parse_record("APT", bad_ym)
        self.assertIsNone(a.move_in_ym)
        self.assertEqual(b.move_in_ym, "2028.05")
        self.assertIsNone(c.move_in_ym)
        self.assertNotIn("move_in_ym", b.hash_payload())
        self.assertEqual(a.content_hash, b.content_hash)  # backfill never mass-produces AMENDED
        self.assertEqual(a.content_hash, c.content_hash)
        samples = {n.house_manage_no: n for n in sample_notices()}
        self.assertEqual(samples["2026910001"].move_in_ym, "2029.05")
        self.assertEqual(samples["2026910002"].move_in_ym, "2028.11")

    def test_unchanged_additive_update_keeps_revision_and_hash(self):
        db = ChungyakDatabase(":memory:")
        try:
            self.assertEqual(db.upsert_notice(make_notice("M1")), "NEW")
            before = db.get_notice("APT_GENERAL:M1:M1")
            self.assertIsNone(before.move_in_ym)
            incoming = make_notice("M1", move_in_ym="2028.05")
            self.assertEqual(db.upsert_notice(incoming), "UNCHANGED")
            after = db.get_notice("APT_GENERAL:M1:M1")
            self.assertEqual(after.move_in_ym, "2028.05")
            self.assertEqual((after.revision, after.content_hash), (before.revision, before.content_hash))
            # incoming None/empty -> existing value preserved (never NULLed) and copied back for rendering
            again = make_notice("M1")
            self.assertEqual(db.upsert_notice(again), "UNCHANGED")
            self.assertEqual(again.move_in_ym, "2028.05")
            self.assertEqual(db.get_notice("APT_GENERAL:M1:M1").move_in_ym, "2028.05")
            # a changed value is updated in place, still no revision bump
            self.assertEqual(db.upsert_notice(make_notice("M1", move_in_ym="2028.07")), "UNCHANGED")
            self.assertEqual(db.get_notice("APT_GENERAL:M1:M1").move_in_ym, "2028.07")
            self.assertEqual(db.get_notice("APT_GENERAL:M1:M1").revision, 1)
            # a real 정정 (content change) without move_in keeps the stored month
            amended = make_notice("M1", supply_households=999)
            self.assertEqual(db.upsert_notice(amended), "AMENDED")
            row = db.get_notice("APT_GENERAL:M1:M1")
            self.assertEqual((row.revision, row.move_in_ym), (2, "2028.07"))
        finally:
            db.close()

    def test_legacy_notices_table_gains_move_in_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            _make_legacy_notices(path)
            for _ in range(2):
                ChungyakDatabase(path).close()  # idempotent migration
            conn = sqlite3.connect(path)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
            finally:
                conn.close()
            self.assertIn("move_in_ym", cols)
            db = ChungyakDatabase(path)
            try:
                self.assertIsNone(db.get_notice("APT_GENERAL:OLD:OLD").move_in_ym)
            finally:
                db.close()


class DeadlineAndFeatureBadgeTests(unittest.TestCase):
    TODAY = date(2026, 12, 10)

    def test_deadline_tag_boundaries(self):
        cases = {0: "🔥 오늘마감", 1: "⏰ D-1", 2: "⏰ D-2", 3: "⏰ D-3", 4: "", -1: ""}
        for days, expected in cases.items():
            with self.subTest(days=days):
                n = make_notice("D", receipt_start=self.TODAY - timedelta(days=5),
                                receipt_end=self.TODAY + timedelta(days=days))
                self.assertEqual(deadline_tag(n, self.TODAY), expected)
        self.assertEqual(deadline_tag(make_notice("D"), None), "")
        self.assertEqual(deadline_tag(make_notice("D", receipt_end=None), self.TODAY), "")

    def test_badges_in_full_and_compact_blocks(self):
        n = make_notice("B1", receipt_end=self.TODAY, is_regulated=True, move_in_ym="2028.05")
        res = EligibilityEngine().evaluate(n, eligible_profile())
        full = render_notice_block(n, res, today=self.TODAY)
        self.assertIn("🔥 오늘마감", full)
        self.assertIn("🔒 규제", full)
        self.assertIn("🏗 2028.05 입주", full)
        self.assertTrue(within_limits(full))
        slim = render_notice_block(n, res, compact=True, today=self.TODAY)
        lines = slim.split("\n")
        self.assertEqual(len(lines), 3, slim)
        self.assertIn("🔥 오늘마감", lines[0])
        self.assertIn("🔒 규제", lines[2])
        self.assertIn("🏗 2028.05 입주", lines[2])
        self.assertTrue(within_limits(slim))
        d2 = make_notice("B2", receipt_end=self.TODAY + timedelta(days=2))
        self.assertIn("⏰ D-2", render_notice_block(d2, compact=True, today=self.TODAY).split("\n")[0])
        self.assertIn("⏰ D-2", render_notice_block(d2, today=self.TODAY))

    def test_no_badges_when_unknown_or_without_today(self):
        n = make_notice("B3", receipt_end=self.TODAY)
        for reg in (None, False):
            with self.subTest(reg=reg):
                block = render_notice_block(replace(n, is_regulated=reg), today=self.TODAY)
                self.assertNotIn("🔒", block)
                self.assertNotIn("🏗", block)
        # today omitted -> legacy output (backward compatible)
        self.assertEqual(render_notice_block(n), render_notice_block(n, today=None))
        self.assertNotIn("오늘마감", render_notice_block(n))
        self.assertEqual(render_notice_block(n, compact=True), render_notice_block(n, compact=True, today=None))

    def test_hostile_values_escaped_and_tg01_limits(self):
        n = make_notice("X", house_name=XSS * 60, region_sigungu=XSS * 10, cmpet_summary=XSS * 40,
                        move_in_ym=XSS * 5, is_regulated=True, receipt_end=self.TODAY)
        res = EligibilityEngine().evaluate(n, eligible_profile())
        for compact in (False, True):
            with self.subTest(compact=compact):
                block = render_notice_block(n, res, compact=compact, today=self.TODAY)
                self.assertNotIn("<script>", block)
                self.assertTrue(within_limits(block))
                v, h = measure_message(block)
                self.assertLessEqual(v, MAX_VISIBLE_CHARS)
                self.assertLessEqual(h, MAX_HTML_CHARS)
        blocks = [render_notice_block(make_notice(f"Y{i}", house_name=XSS * 20, move_in_ym="2028.05",
                                                  is_regulated=True), compact=True, today=self.TODAY)
                  for i in range(30)]
        for text, _ in split_blocks("🔔 <b>맞춤 청약 알림</b>", blocks, ib.DISCLAIMER):
            self.assertTrue(within_limits(text))


class PortalWebUrlTests(unittest.TestCase):
    def test_requires_explicit_report_base_url(self):
        profile = UserProfile(chat_id="u1", preferred_regions=["서울"])
        self.assertIsNone(ib.portal_web_url(profile, environ={}))
        self.assertIsNone(ib.portal_web_url(profile, environ={"REPORT_BASE_URL": "http://127.0.0.1:8002"}))
        self.assertEqual(ib.portal_web_url(None, environ=WEB_ENV), "https://reports.example.com/chungyak")
        self.assertEqual(ib.portal_web_url(environ=WEB_ENV), "https://reports.example.com/chungyak")

    def test_allowlist_only_never_pii(self):
        profile = UserProfile(
            chat_id="987654321", birth_year=1990, chungyak_score=65, deposit_manwon=600, account_months=24,
            residence_sido="부산", preferred_regions=["서울", "경기"], max_price_eok=Decimal("7.50"),
        )
        url = ib.portal_web_url(profile, environ=WEB_ENV)
        parsed = urlparse(url)
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", "https://reports.example.com/chungyak")
        qs = parse_qs(parsed.query)
        self.assertEqual(set(qs), {"regions", "max_price"})
        self.assertEqual(qs["regions"], ["서울,경기"])
        self.assertEqual(qs["max_price"], ["7.5"])
        self.assertNotIn("987654321", url)
        for banned in ("chat_id", "birth", "score", "deposit", "account", "residence"):
            self.assertNotIn(banned, url)
        single = parse_qs(urlparse(ib.portal_web_url(
            UserProfile(chat_id="u1", preferred_regions=["서울", "XX"]), environ=WEB_ENV)).query)
        self.assertEqual(single, {"region": ["서울"]})  # unknown region dropped
        self.assertEqual(ib.portal_web_url(UserProfile(chat_id="u1"), environ=WEB_ENV),
                         "https://reports.example.com/chungyak")

    def test_url_length_cap_drops_regions_first(self):
        profile = UserProfile(chat_id="u1", preferred_regions=list(ib.SIDO_CODES.values()),
                              max_price_eok=Decimal("10"))
        url = ib.portal_web_url(profile, environ=WEB_ENV)
        self.assertLessEqual(len(url), ib.PORTAL_URL_MAX_CHARS)
        qs = parse_qs(urlparse(url).query)
        self.assertNotIn("regions", qs)
        self.assertEqual(qs["max_price"], ["10"])


class BundleSlimPushTests(_ServiceBase):
    def setUp(self):
        super().setUp()
        self._env = patch.dict(os.environ, WEB_ENV, clear=False)
        self._env.start()
        self.db.update_profile("c1", preferred_regions=["경기"])

    def tearDown(self):
        self._env.stop()
        super().tearDown()

    def _run(self):
        svc = self.service()
        with patch.object(ib, "render_notice_block", wraps=ib.render_notice_block) as spy:
            st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 24, 21, 59))
        return st, spy

    @staticmethod
    def _urls(markup: dict) -> list[str]:
        return [b["url"] for row in markup["inline_keyboard"] for b in row if "url" in b]

    def test_two_or_more_items_use_slim_cards_and_personal_web_button(self):
        self.db.upsert_notice(make_notice("P2", receipt_start=date(2026, 11, 20), receipt_end=date(2026, 11, 26)))
        st, spy = self._run()
        self.assertEqual(st["custom"]["sent"], 1)
        self.assertEqual([c.kwargs.get("compact") for c in spy.call_args_list], [True, True])
        self.assertTrue(all(c.kwargs.get("today") == date(2026, 11, 24) for c in spy.call_args_list))
        msg = sends(self.channel)[0]
        self.assertEqual(msg["text"].count(TG_DIVIDER_TEXT), 1)
        self.assertNotIn("청약홈 공고 보기", msg["text"])  # slim cards, not full detail
        self.assertIn("⏰ D-2", msg["text"])
        self.assertTrue(within_limits(msg["text"]))
        urls = self._urls(msg["reply_markup"])
        self.assertEqual(len(urls), 1)
        qs = parse_qs(urlparse(urls[0]).query)
        self.assertEqual(qs, {"region": ["경기"], "max_price": ["6"]})
        self.assertNotIn("c1", urlparse(urls[0]).query)
        self.assertIn("🌐 웹에서 크게 보기",
                      [b["text"] for row in msg["reply_markup"]["inline_keyboard"] for b in row])

    def test_single_item_uses_full_detail(self):
        st, spy = self._run()
        self.assertEqual(st["custom"]["sent"], 1)
        self.assertEqual([c.kwargs.get("compact") for c in spy.call_args_list], [False])
        msg = sends(self.channel)[0]
        self.assertIn("청약홈 공고 보기", msg["text"])
        self.assertEqual(len(self._urls(msg["reply_markup"])), 1)

    def test_no_web_button_without_report_base_url(self):
        os.environ.pop("REPORT_BASE_URL", None)
        self._run()
        msg = sends(self.channel)[0]
        self.assertEqual(self._urls(msg["reply_markup"]), [])

    def test_regular_keyboard_uses_base_url(self):
        svc = self.service()
        self.assertEqual(self._urls(svc._keyboard(None)), ["https://reports.example.com/chungyak"])
        self.assertEqual(self._urls(svc._keyboard()), ["https://reports.example.com/chungyak"])


class ListingsRegionsPriceTests(unittest.TestCase):
    TODAY = date(2026, 12, 10)

    def setUp(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.storage.db import MarketBriefDatabase

        os.environ.pop("ADMIN_API_TOKEN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.alerts = str(self.dir / "alerts.sqlite3")
        self.client = TestClient(create_admin_app(db_path=self.alerts, env_path=self.dir / "empty.env"))
        self.mdb = MarketBriefDatabase(self.alerts)
        self.sidecar = self.dir / "chungyak_brief.sqlite3"

    def tearDown(self):
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def _seed(self, base: date):
        rs, re_ = base - timedelta(days=2), base + timedelta(days=5)
        cdb = ChungyakDatabase(self.sidecar)
        cdb.upsert_notice(make_notice("A", receipt_start=rs, receipt_end=re_, is_regulated=True,
                                      move_in_ym="2028.05"))  # 경기 5.2
        cdb.upsert_notice(make_notice("B", region_sido="서울", receipt_start=rs, receipt_end=re_,
                                      min_price_eok=Decimal("7.0000000000000001")))
        cdb.upsert_notice(make_notice("C", region_sido="부산", receipt_start=rs, receipt_end=re_,
                                      min_price_eok=None))
        cdb.upsert_notice(make_notice("D", receipt_start=rs, receipt_end=re_, min_price_eok=Decimal("12")))
        cdb.close()

    @staticmethod
    def keys(res: dict) -> set[str]:
        return {i["notice_key"].split(":")[1] for i in res["items"]}

    def test_regions_and_decimal_max_price(self):
        self._seed(self.TODAY)
        res = self.mdb.list_chungyak_listings(today=self.TODAY)
        by = {i["notice_key"].split(":")[1]: i for i in res["items"]}
        self.assertEqual((by["A"]["move_in_ym"], by["A"]["is_regulated"]), ("2028.05", True))
        self.assertEqual((by["B"]["move_in_ym"], by["B"]["is_regulated"]), (None, False))
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(regions="서울,부산", today=self.TODAY)), {"B", "C"})
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(region="경기", regions="서울", today=self.TODAY)),
                         {"A", "B", "D"})
        # Decimal compare: 7.0000000000000001 > 7 (a float() compare would wrongly keep B); with a budget set the
        # unknown (None) price C is excluded by default and kept only with include_unknown_price=True.
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(max_price="7", today=self.TODAY)), {"A"})
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(max_price="7", today=self.TODAY,
                                                                   include_unknown_price=True)), {"A", "C"})
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(region="경기", max_price="10", today=self.TODAY)),
                         {"A"})
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(max_price="12", today=self.TODAY)),
                         {"A", "B", "D"})
        self.assertEqual(self.keys(self.mdb.list_chungyak_listings(max_price="12", today=self.TODAY,
                                                                   include_unknown_price=True)),
                         {"A", "B", "C", "D"})
        # No budget -> unknown price always listed, regardless of the flag.
        self.assertIn("C", self.keys(self.mdb.list_chungyak_listings(today=self.TODAY)))

    def test_api_validates_regions_and_max_price(self):
        self._seed(datetime.now(KST).date())
        ok = self.client.get("/api/chungyak/listings", params={"regions": "서울,부산", "max_price": "7.5"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self.keys(ok.json()), {"B"})
        ok2 = self.client.get("/api/chungyak/listings",
                              params={"regions": "서울,부산", "max_price": "7.5", "include_unknown_price": "true"})
        self.assertEqual(ok2.status_code, 200)
        self.assertEqual(self.keys(ok2.json()), {"B", "C"})
        for params in ({"max_price": "abc"}, {"max_price": "-1"}, {"max_price": "0"}, {"max_price": "NaN"},
                       {"max_price": "Infinity"}, {"max_price": "1" * 20}, {"regions": "서울,<script>"},
                       {"regions": "a;b"}):
            with self.subTest(params=params):
                self.assertEqual(self.client.get("/api/chungyak/listings", params=params).status_code, 400)

    def test_old_db_fallback_move_in_and_regulated_none(self):
        _make_legacy_notices(self.sidecar)
        conn = sqlite3.connect(self.sidecar)
        conn.execute("UPDATE chungyak_notices SET receipt_start = '2026-12-05', receipt_end = '2026-12-12'")
        conn.commit()
        conn.close()
        self.assertEqual(self.mdb.list_chungyak_listings(today=self.TODAY, max_price="5")["items"], [])
        item = self.mdb.list_chungyak_listings(today=self.TODAY, max_price="5", include_unknown_price=True)["items"][0]
        self.assertIsNone(item["move_in_ym"])
        self.assertIsNone(item["is_regulated"])
        self.assertIsNone(self.mdb.list_chungyak_notices()[0]["move_in_ym"])
        conn = sqlite3.connect(self.sidecar)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_notices)").fetchall()}
        finally:
            conn.close()
        self.assertNotIn("move_in_ym", cols)  # admin reader never migrates

    def test_reader_body_float_free(self):
        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        for name in ("def list_chungyak_listings", "def _price_within", "def normalize_listing_max_price"):
            start = reader.index(name)
            body = reader[start:reader.index("\n    def ", start + 10)]
            self.assertNotIn("float(", body, name)

    def test_portal_page_has_budget_filter_and_query_preset(self):
        html_text = self.client.get("/chungyak").text
        for needle in ('id="ls-price"', "예산", "5억 이하", "15억 이하", "URLSearchParams", "max_price",
                       "regions", "🔒 규제", "입주", "applyQueryPreset"):
            self.assertIn(needle, html_text)
        for banned in ("onclick=", "onchange=", "Number(", "parseFloat("):
            self.assertNotIn(banned, html_text)

    def test_admin_ui_shows_move_in_escaped(self):
        src = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        self.assertIn("esc(n.move_in_ym)", src)

    def test_price_within_unknown_policy(self):
        from market_brief.storage.db import MarketBriefDatabase as M

        cap = Decimal("5")
        for unknown in (None, "", "  ", "abc", "NaN", "Infinity", True):
            with self.subTest(value=unknown):
                self.assertFalse(M._price_within(unknown, cap))
                self.assertTrue(M._price_within(unknown, cap, include_unknown=True))
                self.assertTrue(M._price_within(unknown, None))
        self.assertTrue(M._price_within("5", cap))
        self.assertFalse(M._price_within("5.0000000000000001", cap))
        self.assertFalse(M._price_within("5.0000000000000001", cap, include_unknown=True))

    def test_portal_has_include_unknown_price_checkbox(self):
        html_text = self.client.get("/chungyak").text
        for needle in ('id="ls-unknown"', 'type="checkbox"', "가격 미공개 포함", "include_unknown_price",
                       "syncUnknown", "label.chk", "min-height:44px", "unkChk.disabled", "replaceState"):
            self.assertIn(needle, html_text)
        css_rule = re.search(r"\.filters label\.chk\{[^}]*\}", html_text)
        self.assertIsNotNone(css_rule)
        self.assertIn("min-height:44px", css_rule.group(0))
        for banned in ("onclick=", "onchange=", "Number(", "parseFloat("):
            self.assertNotIn(banned, html_text)


# =========================================================================================================
# 주택형별 상세 (Mdl) enrichment + legacy content_hash compatibility
# =========================================================================================================
_MDL_APT = "getAPTLttotPblancMdl"


def _detail_rec(i: int) -> dict:
    rec = dict(APT_DETAIL_REC, HOUSE_MANAGE_NO=f"20269911{i:02d}", PBLANC_NO=f"20269911{i:02d}",
               HOUSE_NM=f"주택형 테스트 {i}")
    rec.pop("MIN_PRICE_EOK", None)  # real Detail API carries no price
    return rec


def _mdl_rows(i: int) -> list[dict]:
    k = {"HOUSE_MANAGE_NO": f"20269911{i:02d}", "PBLANC_NO": f"20269911{i:02d}"}
    return [
        dict(k, HOUSE_TY="084.9903C", LTTOT_TOP_AMOUNT="52,000"),
        dict(k, HOUSE_TY="055.0000A", LTTOT_TOP_AMOUNT=" 48000 "),
        dict(k, HOUSE_TY="074.0000B", LTTOT_TOP_AMOUNT="0"),
        dict(k, HOUSE_TY="074.0000B", LTTOT_TOP_AMOUNT="-"),
        dict(k, HOUSE_TY="074.0000B", LTTOT_TOP_AMOUNT="NaN"),
        dict(k, HOUSE_TY="074.0000B", LTTOT_TOP_AMOUNT="Infinity"),
        dict(k, HOUSE_TY="", SUPLY_AR="0", LTTOT_TOP_AMOUNT="abc"),
    ]


class _MdlFake:
    """Endpoint-routed fake: detail APT + paginated Mdl (with totalCount); competition endpoints return nothing."""

    def __init__(self, n_notices=1, mdl_rows=None, mdl_error=None, mdl_payload=None):
        self.calls: list[tuple[str, int]] = []
        self.details = [_detail_rec(i) for i in range(n_notices)]
        self.mdl_rows = mdl_rows if mdl_rows is not None else [r for i in range(n_notices) for r in _mdl_rows(i)]
        self.mdl_error = mdl_error
        self.mdl_payload = mdl_payload

    def __call__(self, endpoint: str, params: dict) -> dict:
        self.calls.append((endpoint, int(params.get("page") or 1)))
        if endpoint in cy_collector.MDL_ENDPOINTS:
            if self.mdl_error is not None:
                raise self.mdl_error
            if self.mdl_payload is not None:
                return self.mdl_payload
            rows = list(self.mdl_rows) if endpoint == _MDL_APT else []
            page, per = int(params["page"]), int(params["perPage"])
            return {"data": rows[(page - 1) * per:page * per], "totalCount": len(rows)}
        if endpoint == cy_collector.ENDPOINTS["APT"]:
            return {"data": [dict(r) for r in self.details]}
        return {"data": []}

    def mdl_calls(self) -> int:
        return sum(1 for ep, _ in self.calls if ep in cy_collector.MDL_ENDPOINTS)


class MdlEnrichmentTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network used")))
        self.stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("network used")))

    def tearDown(self):
        self.stack.close()

    def test_parsers_decimal_only(self):
        p = cy_collector.parse_mdl_price_eok
        self.assertEqual(p("52,000"), Decimal("5.2"))
        self.assertIsInstance(p("52,000"), Decimal)
        self.assertEqual(p(" 123456 "), Decimal("12.3456"))
        for bad in ("0", "-1", "-", "", None, "NaN", "Infinity", "abc", True):
            with self.subTest(bad=bad):
                self.assertIsNone(p(bad))
        a = cy_collector.parse_mdl_area
        self.assertEqual(a({"HOUSE_TY": "055.0000A"}), Decimal("55.0000"))
        self.assertEqual(a({"HOUSE_TY": "084.9903C"}), Decimal("84.9903"))
        self.assertEqual(a({"HOUSE_TY": "타입A", "SUPLY_AR": "101.52"}), Decimal("101.52"))
        self.assertEqual(a({"HOUSE_TY": "000.0000A", "SUPLY_AR": "59.9"}), Decimal("59.9"))
        self.assertIsNone(a({"HOUSE_TY": "A", "SUPLY_AR": "NaN"}))
        self.assertIsNone(a({}))

    def test_index_keyed_by_manage_and_pblanc_only(self):
        idx = cy_collector.build_mdl_index([
            {"HOUSE_NM": "x", "HOUSE_TY": "059.0000A", "LTTOT_TOP_AMOUNT": "30000"},
            {"HOUSE_MANAGE_NO": "M", "HOUSE_TY": "059.0000A", "LTTOT_TOP_AMOUNT": "30000"},
            {"HOUSE_MANAGE_NO": "M", "PBLANC_NO": "P", "HOUSE_TY": "059.0000A", "LTTOT_TOP_AMOUNT": "30000"},
        ])
        self.assertEqual(list(idx), [("M", "P")])

    def test_batch_fetch_not_n_plus_one_and_values(self):
        one, many = _MdlFake(n_notices=1), _MdlFake(n_notices=6)
        n1 = ChungyakCollector(fetch_json=one).fetch()
        n6 = ChungyakCollector(fetch_json=many).fetch()
        self.assertEqual((len(n1), len(n6)), (1, 6))
        self.assertEqual(one.mdl_calls(), len(cy_collector.MDL_ENDPOINTS))
        self.assertEqual(many.mdl_calls(), len(cy_collector.MDL_ENDPOINTS))  # independent of notice count
        for n in n1 + n6:
            self.assertEqual(n.min_price_eok, Decimal("4.8"))  # 48000만원; 0 / - / NaN / Infinity ignored
            self.assertIsInstance(n.min_price_eok, Decimal)
            self.assertEqual(n.min_area_m2, Decimal("55.0000"))
            self.assertEqual(n.max_area_m2, Decimal("84.9903"))
        # pagination: 42 rows at perPage=10 -> 5 pages for APT + 1 page for REMNDR, still not per notice
        paged = _MdlFake(n_notices=6)
        ChungyakCollector(fetch_json=paged, mdl_per_page=10).fetch()
        self.assertEqual([p for ep, p in paged.calls if ep == _MDL_APT], [1, 2, 3, 4, 5])
        self.assertEqual(paged.mdl_calls(), 6)
        # dedicated Mdl fetcher is honoured (detail fetcher never sees Mdl endpoints)
        detail, mdl = _MdlFake(n_notices=1), _MdlFake(n_notices=1)
        got = ChungyakCollector(fetch_json=detail, fetch_mdl_json=mdl).fetch()[0]
        self.assertEqual(got.min_price_eok, Decimal("4.8"))
        self.assertEqual(detail.mdl_calls(), 0)

    def test_page_cap_drops_possibly_partial_keys(self):
        fake = _MdlFake(n_notices=3)
        with self.assertLogs("chungyak_brief.collector", level="WARNING"):
            ns = ChungyakCollector(fetch_json=fake, mdl_per_page=7, mdl_max_pages=2).fetch()
        by = {n.house_manage_no: n for n in ns}
        self.assertEqual(by["2026991100"].min_price_eok, Decimal("4.8"))  # page 1 fully
        self.assertIsNone(by["2026991101"].min_price_eok)  # last fetched page -> may continue -> dropped
        self.assertIsNone(by["2026991102"].min_price_eok)  # never fetched

    def test_mdl_failure_fail_open_preserves_db(self):
        db = ChungyakDatabase(":memory:")
        try:
            res1 = ChungyakCollector.store(db, ChungyakCollector(fetch_json=_MdlFake()).fetch())
            key = res1["NEW"][0].notice_key
            for fake in (_MdlFake(mdl_error=RuntimeError("quota")), _MdlFake(mdl_payload={"data": "garbage"}),
                         _MdlFake(mdl_payload=["bad"])):
                with self.subTest(fake=fake.mdl_error or fake.mdl_payload):
                    with self.assertLogs("chungyak_brief.collector", level="WARNING"):
                        ns = ChungyakCollector(fetch_json=fake).fetch()
                    self.assertEqual(len(ns), 1)
                    self.assertIsNone(ns[0].min_price_eok)  # incoming None (Detail has no price)
                    res = ChungyakCollector.store(db, ns)
                    self.assertEqual(len(res["UNCHANGED"]), 1)
                    self.assertEqual(ns[0].min_price_eok, Decimal("4.8"))  # copied back from DB
                    kept = db.get_notice(key)
                    self.assertEqual((kept.min_price_eok, kept.min_area_m2, kept.max_area_m2, kept.revision),
                                     (Decimal("4.8"), Decimal("55"), Decimal("84.9903"), 1))
        finally:
            db.close()

    def test_sample_and_parse_record_make_no_network_calls(self):
        with patch.object(cy_collector, "default_fetch_json", side_effect=AssertionError("called")), \
                patch.object(ChungyakCollector, "fetch_mdl_index", side_effect=AssertionError("called")):
            ns = cy_collector.sample_notices()
            self.assertTrue(ns)
            self.assertEqual({n.house_manage_no: n.min_price_eok for n in ns}["2026910001"], Decimal("9.8"))
            self.assertIsNotNone(cy_collector.parse_record("APT", _detail_rec(0)))

    # ------------------------------------------------------------------ legacy hash compatibility
    def test_hash_excludes_price_area_and_legacy_payload_matches_old_formula(self):
        a = make_notice("HX")
        b = make_notice("HX", min_price_eok=Decimal("9.9"), min_area_m2=Decimal("10"), max_area_m2=Decimal("200"))
        for f in ("min_price_eok", "min_area_m2", "max_area_m2"):
            self.assertNotIn(f, a.hash_payload())
        self.assertEqual(a.content_hash, b.content_hash)
        import hashlib

        old_payload = dict(a.hash_payload(), min_price_eok="5.2", min_area_m2="74.5", max_area_m2=None)
        old = hashlib.sha256(json.dumps(old_payload, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(a.compute_legacy_hash(min_price_eok=a.min_price_eok, min_area_m2=a.min_area_m2,
                                               max_area_m2=a.max_area_m2), old)
        self.assertNotEqual(old, a.content_hash)

    @staticmethod
    def _seed_legacy(db: ChungyakDatabase, n: ChungyakNotice) -> str:
        """Simulates an OCI row stored before price/area left the hash (old hash over the STORED price/area)."""
        db.upsert_notice(replace(n))
        legacy = n.compute_legacy_hash(min_price_eok=n.min_price_eok, min_area_m2=n.min_area_m2,
                                       max_area_m2=n.max_area_m2)
        with db._tx() as conn:
            conn.execute("UPDATE chungyak_notices SET content_hash = ? WHERE notice_key = ?", (legacy, n.notice_key))
        return legacy

    def test_legacy_rows_reupsert_with_mdl_is_unchanged(self):
        db = ChungyakDatabase(":memory:")
        try:
            seeds = [make_notice(f"LG{i}", min_price_eok=None, min_area_m2=None) for i in range(5)]
            seeds.append(make_notice("LGP"))  # legacy row that already had Detail price/area stored
            legacy = {n.notice_key: self._seed_legacy(db, n) for n in seeds}
            sent = db.reserve_delivery(chat_id="c1", notice_key="APT_GENERAL:LG0:LG0",
                                       content_hash=legacy["APT_GENERAL:LG0:LG0"],
                                       channel=ChannelType.CUSTOM_MATCH, trigger_context="CRON_TICK")
            db.finalize_delivery(sent["delivery_key"], sent["lease_token"], DeliveryStatus.SENT)

            incoming = [replace(n, min_price_eok=Decimal("4.8"), min_area_m2=Decimal("55.0000"),
                                max_area_m2=Decimal("84.9903")).ensure_hash() for n in seeds]
            res = ChungyakCollector.store(db, incoming)
            self.assertEqual(len(res["AMENDED"]), 0)
            self.assertEqual(len(res["UNCHANGED"]), len(seeds))
            for n in incoming:
                stored = db.get_notice(n.notice_key)
                self.assertEqual(stored.revision, 1)
                self.assertEqual(stored.content_hash, n.content_hash)  # normalized to the new hash
                self.assertEqual((stored.min_price_eok, stored.min_area_m2, stored.max_area_m2),
                                 (Decimal("4.8"), Decimal("55"), Decimal("84.9903")))

            # Ledger re-keyed: the SENT row still suppresses both channels under the new hash (no duplicate send).
            new_hash = incoming[0].content_hash
            self.assertTrue(db.is_notice_delivered("c1", "APT_GENERAL:LG0:LG0", new_hash))
            for ch in (ChannelType.CUSTOM_MATCH, ChannelType.REGULAR_DAILY):
                self.assertIsNone(db.reserve_delivery(chat_id="c1", notice_key="APT_GENERAL:LG0:LG0",
                                                      content_hash=new_hash, channel=ch,
                                                      trigger_context="CRON_TICK"))
            rows = db.list_deliveries(chat_id="c1")
            self.assertEqual(len(rows), 1)
            self.assertEqual((rows[0]["status"], rows[0]["content_hash"]), ("SENT", new_hash))
            self.assertTrue(rows[0]["delivery_key"].endswith(new_hash[:12]))

            # Second pass (Mdl down -> None) stays UNCHANGED and keeps the stored values.
            again = [replace(n, min_price_eok=None, min_area_m2=None, max_area_m2=None).ensure_hash()
                     for n in seeds]
            res2 = ChungyakCollector.store(db, again)
            self.assertEqual((len(res2["UNCHANGED"]), len(res2["AMENDED"])), (len(seeds), 0))
            self.assertEqual(db.get_notice("APT_GENERAL:LG1:LG1").min_price_eok, Decimal("4.8"))

            # A real 정정 on a legacy row is still AMENDED and keeps price/area when incoming is None.
            fresh = ChungyakDatabase(":memory:")
            try:
                n = make_notice("AM", min_price_eok=Decimal("6.1"), min_area_m2=Decimal("59"))
                self._seed_legacy(fresh, n)
                amended = replace(n, receipt_end=date(2027, 1, 9), min_price_eok=None, min_area_m2=None).ensure_hash()
                self.assertEqual(fresh.upsert_notice(amended), "AMENDED")
                got = fresh.get_notice(n.notice_key)
                self.assertEqual((got.revision, got.min_price_eok, got.min_area_m2), (2, Decimal("6.1"), Decimal("59")))
            finally:
                fresh.close()
        finally:
            db.close()

    def test_mdl_value_change_never_amends(self):
        db = ChungyakDatabase(":memory:")
        try:
            self.assertEqual(db.upsert_notice(make_notice("PV")), "NEW")
            h0 = db.get_notice("APT_GENERAL:PV:PV").content_hash
            upd = make_notice("PV", min_price_eok=Decimal("6.75"), max_area_m2=Decimal("101.5"))
            self.assertEqual(db.upsert_notice(upd), "UNCHANGED")
            got = db.get_notice("APT_GENERAL:PV:PV")
            self.assertEqual((got.revision, got.content_hash, got.min_price_eok, got.max_area_m2),
                             (1, h0, Decimal("6.75"), Decimal("101.5")))
        finally:
            db.close()


# =========================================================================================================
# Tier 1 + Tier 2 매칭 갭: Detail 페이지네이션 / 오피스텔 옵트인 수집 / confirmed_only / 파서 / 특공 정직성
# =========================================================================================================
class _PagedDetailFake:
    """Detail endpoints serve `n_apt` APT rows page by page (honours page/perPage); everything else empty."""

    def __init__(self, n_apt: int, total_count: bool = True, error_on_page: int | None = None,
                 ignore_paging: bool = False):
        self.calls: list[tuple[str, int, int]] = []
        self.rows = [_detail_rec(i) for i in range(n_apt)]
        self.total_count = total_count
        self.error_on_page = error_on_page
        self.ignore_paging = ignore_paging

    def __call__(self, endpoint: str, params: dict) -> dict:
        page, per = int(params.get("page") or 1), int(params.get("perPage") or 100)
        self.calls.append((endpoint, page, per))
        if endpoint != cy_collector.ENDPOINTS["APT"]:
            return {"data": []}
        if self.error_on_page is not None and page == self.error_on_page:
            raise RuntimeError("quota")
        rows = self.rows[:per] if self.ignore_paging else self.rows[(page - 1) * per:page * per]
        payload: dict = {"data": [dict(r) for r in rows]}
        if self.total_count:
            payload["totalCount"] = len(self.rows)
        return payload

    def apt_pages(self) -> list[int]:
        return [p for ep, p, _ in self.calls if ep == cy_collector.ENDPOINTS["APT"]]


class Tier12MatchingGapTests(unittest.TestCase):
    def setUp(self):
        ib._DRAFTS.clear()
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(socket.socket, "connect", side_effect=AssertionError("network used")))
        self.stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("network used")))
        self.engine = EligibilityEngine()

    def tearDown(self):
        ib._DRAFTS.clear()
        self.stack.close()

    # ---------------------------------------------------------------- 1) Detail pagination
    def test_detail_paginates_until_short_page(self):
        fake = _PagedDetailFake(n_apt=25)
        got = ChungyakCollector(fetch_json=fake, per_page=10).fetch()
        self.assertEqual(fake.apt_pages(), [1, 2, 3])  # 10 + 10 + 5 (short page) -> stop
        self.assertEqual(len(got), 25)
        self.assertEqual(len({n.notice_key for n in got}), 25)
        # other Detail endpoints answered < perPage on page 1 -> exactly one call each
        for source in ("REMNDR", "OPT"):
            self.assertEqual([p for ep, p, _ in fake.calls if ep == cy_collector.ENDPOINTS[source]], [1])
        self.assertTrue(all(per == 10 for ep, _p, per in fake.calls if ep in cy_collector.ENDPOINTS.values()))

    def test_detail_stops_on_total_count_and_without_it_on_empty_page(self):
        exact = _PagedDetailFake(n_apt=20)
        self.assertEqual(len(ChungyakCollector(fetch_json=exact, per_page=10).fetch()), 20)
        self.assertEqual(exact.apt_pages(), [1, 2])  # totalCount reached -> no 3rd call
        no_total = _PagedDetailFake(n_apt=20, total_count=False)
        self.assertEqual(len(ChungyakCollector(fetch_json=no_total, per_page=10).fetch()), 20)
        self.assertEqual(no_total.apt_pages(), [1, 2, 3])  # page 3 is empty (< perPage) -> stop

    def test_detail_single_page_mock_is_one_call(self):
        fake = _MdlFake(n_notices=3)  # legacy-style mock: ignores page, returns < perPage rows
        self.assertEqual(len(ChungyakCollector(fetch_json=fake).fetch()), 3)
        self.assertEqual([p for ep, p in fake.calls if ep == cy_collector.ENDPOINTS["APT"]], [1])

    def test_detail_page_cap_error_and_non_advancing_endpoint(self):
        capped = _PagedDetailFake(n_apt=50)
        with self.assertLogs("chungyak_brief.collector", level="WARNING"):
            got = ChungyakCollector(fetch_json=capped, per_page=10, detail_max_pages=2).fetch()
        self.assertEqual((capped.apt_pages(), len(got)), ([1, 2], 20))
        broken = _PagedDetailFake(n_apt=30, error_on_page=2)
        with self.assertLogs("chungyak_brief.collector", level="WARNING"):
            got = ChungyakCollector(fetch_json=broken, per_page=10).fetch()
        self.assertEqual(len(got), 10)  # page 1 kept (Fail-Open), page 2 failed -> source stops
        self.assertEqual(broken.apt_pages(), [1, 2])
        stuck = _PagedDetailFake(n_apt=10, total_count=False, ignore_paging=True)  # always returns page 1
        got = ChungyakCollector(fetch_json=stuck, per_page=10).fetch()
        self.assertEqual(len(got), 10)
        self.assertEqual(stuck.apt_pages(), [1, 2])  # full page with nothing new -> stop (no busy loop)

    def test_detail_officetel_source_paginated_only_when_enabled(self):
        fake = _PagedDetailFake(n_apt=1)
        ChungyakCollector(fetch_json=fake).fetch(include_officetel=False)
        self.assertNotIn(cy_collector.ENDPOINTS["URBTY_OFCTL"], [ep for ep, _p, _ in fake.calls])
        fake2 = _PagedDetailFake(n_apt=1)
        ChungyakCollector(fetch_json=fake2).fetch(include_officetel=True)
        self.assertIn(cy_collector.ENDPOINTS["URBTY_OFCTL"], [ep for ep, _p, _ in fake2.calls])

    def test_list_open_notices_has_no_arbitrary_cap(self):
        db = ChungyakDatabase(":memory:")
        try:
            for i in range(205):
                db.upsert_notice(make_notice(f"OPEN{i:03d}"))
            db.upsert_notice(make_notice("CLOSED", receipt_end=date(2026, 11, 1)))
            today = date(2026, 12, 1)
            self.assertEqual(len(db.list_open_notices(today)), 205)
            self.assertEqual(len(db.list_open_notices(today, limit=None)), 205)
            self.assertEqual(len(db.list_open_notices(today, limit=7)), 7)
            self.assertEqual(len(db.list_open_notices(today, limit=0)), 205)  # non-positive -> no LIMIT
        finally:
            db.close()

    # ---------------------------------------------------------------- 2) officetel opt-in drives collection
    def test_has_any_officetel_opt_in(self):
        db = ChungyakDatabase(":memory:")
        try:
            self.assertFalse(db.has_any_officetel_opt_in())
            db.update_profile("a", include_officetel=False)
            db.ensure_profile("b")
            self.assertFalse(db.has_any_officetel_opt_in())
            db.update_profile("c", include_officetel=True)
            self.assertTrue(db.has_any_officetel_opt_in())
        finally:
            db.close()

    def test_runner_collect_wires_officetel_opt_in(self):
        import chungyak_bot_runner as runner

        class _FakeCollector:
            seen: list[bool] = []

            def fetch(self, since=None, include_officetel=False):
                _FakeCollector.seen.append(include_officetel)
                return []

            store = staticmethod(ChungyakCollector.store)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "chungyak_brief.sqlite3"
            argv = ["--collect", "--db-path", str(db_path), "--alerts-db", str(Path(tmp) / "alerts.sqlite3")]
            with patch.object(runner, "ChungyakCollector", _FakeCollector), \
                    patch.object(runner, "_load_env_file", lambda: None), \
                    patch.dict(os.environ, {"CHUNGYAK_INCLUDE_OFFICETEL": ""}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.main(argv), 0)  # no opt-in yet -> False
                db = ChungyakDatabase(db_path)
                try:
                    db.update_profile("u1", include_officetel=True)
                finally:
                    db.close()
                self.assertEqual(runner.main(argv), 0)  # profile opt-in -> True
                db = ChungyakDatabase(db_path)
                try:
                    db.update_profile("u1", include_officetel=False)
                finally:
                    db.close()
                with patch.dict(os.environ, {"CHUNGYAK_INCLUDE_OFFICETEL": "1"}):
                    self.assertEqual(runner.main(argv), 0)  # env override -> True
        self.assertEqual(_FakeCollector.seen, [False, True, True])

    # ---------------------------------------------------------------- 3) confirmed_only
    def test_confirmed_only_blocks_partial_unknown(self):
        partial = self.engine.evaluate(make_notice("CO"), eligible_profile(account_months=None,
                                                                           preferred_regions=["경기"]))
        self.assertEqual(partial.status, EligibilityStatus.PARTIAL_UNKNOWN)
        loose = eligible_profile(preferred_regions=["경기"])
        strict = eligible_profile(preferred_regions=["경기"], confirmed_only=True)
        self.assertIs(loose.confirmed_only, False)  # default = 확인필요 포함 (backward compatible)
        self.assertTrue(should_notify(partial, loose))
        self.assertFalse(should_notify(partial, strict))
        ok = self.engine.evaluate(make_notice("CO"), strict)
        self.assertEqual(ok.status, EligibilityStatus.ELIGIBLE)
        self.assertTrue(should_notify(ok, strict))
        bad = self.engine.evaluate(make_notice("CO"), eligible_profile(max_price_eok=Decimal("1")))
        self.assertFalse(should_notify(bad, strict))
        self.assertFalse(should_notify(bad, loose))

    def test_confirmed_only_column_migrates_and_roundtrips(self):
        from chungyak_brief.storage.db import PROFILE_FLAG_MIGRATIONS

        self.assertEqual([c for c, _ in PROFILE_FLAG_MIGRATIONS], ["confirmed_only"])
        self.assertIn("NOT NULL DEFAULT 0", PROFILE_FLAG_MIGRATIONS[0][1])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            conn = sqlite3.connect(path)
            try:
                conn.execute("""CREATE TABLE chungyak_user_profiles (chat_id TEXT PRIMARY KEY, residence_sido TEXT,
                    residence_sigungu TEXT, residence_years INTEGER, is_homeless INTEGER, is_household_head INTEGER,
                    account_months INTEGER, deposit_manwon INTEGER, payment_count INTEGER, preferred_regions TEXT,
                    max_price_eok TEXT, desired_area_m2 TEXT, special_types TEXT, include_officetel INTEGER,
                    custom_alert_enabled INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
                conn.execute("INSERT INTO chungyak_user_profiles (chat_id, created_at, updated_at) VALUES ('7','t','t')")
                conn.commit()
            finally:
                conn.close()
            for _ in range(2):  # idempotent
                ChungyakDatabase(path).close()
            db = ChungyakDatabase(path)
            try:
                self.assertIs(db.get_profile("7").confirmed_only, False)  # legacy row -> 확인필요 포함
                self.assertIs(db.update_profile("7", confirmed_only=True).confirmed_only, True)
                self.assertIs(db.update_profile("7", confirmed_only=None).confirmed_only, False)  # never NULL
                self.assertTrue(db.get_profile("7").is_empty())  # policy flag is not an answer field
            finally:
                db.close()

    def test_admin_reader_exposes_confirmed_only_with_old_db_fallback(self):
        from market_brief.storage.db import MarketBriefDatabase

        with tempfile.TemporaryDirectory() as tmp:
            alerts = Path(tmp) / "alerts.sqlite3"
            sidecar = Path(tmp) / "chungyak_brief.sqlite3"
            conn = sqlite3.connect(sidecar)
            try:  # old sidecar: no confirmed_only column
                conn.execute("""CREATE TABLE chungyak_user_profiles (chat_id TEXT PRIMARY KEY, residence_sido TEXT,
                    residence_sigungu TEXT, residence_years INTEGER, is_homeless INTEGER, is_household_head INTEGER,
                    account_months INTEGER, deposit_manwon INTEGER, payment_count INTEGER, preferred_regions TEXT,
                    max_price_eok TEXT, desired_area_m2 TEXT, special_types TEXT, include_officetel INTEGER,
                    custom_alert_enabled INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
                conn.execute("INSERT INTO chungyak_user_profiles (chat_id, created_at, updated_at) "
                             "VALUES ('111111111', 't', 't')")
                conn.commit()
            finally:
                conn.close()
            mdb = MarketBriefDatabase(str(alerts))
            self.assertIs(mdb.list_chungyak_user_profiles()[0]["confirmed_only"], False)
            db = ChungyakDatabase(sidecar)  # bot-side migration
            try:
                db.update_profile("111111111", confirmed_only=True)
            finally:
                db.close()
            self.assertIs(mdb.list_chungyak_user_profiles()[0]["confirmed_only"], True)

    def test_strict_toggle_callback_ascii_64b_and_persists(self):
        db = ChungyakDatabase(":memory:")
        channel = ChungyakTelegramChannel(token="", dry_run=True)
        bot = ChungyakInteractiveBot(db=db, channel=channel, include_samples=True,
                                     today_provider=lambda: date(2026, 11, 24))
        try:
            def press(data: str) -> dict:
                bot.handle_update({"callback_query": {"id": "q", "data": data,
                                                      "message": {"chat": {"id": "u1"}, "message_id": 7}}})
                return [p for m, p in channel.call_log if m in ("editMessageText", "sendMessage")][-1]

            text, kb = bot.render_settings(db.ensure_profile("u1"))
            datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row if "callback_data" in b]
            self.assertIn("cy:strict:on", datas)
            self.assertIn("🎯 맞춤 알림 범위: <b>확인필요 포함</b>", text)
            view = press("cy:strict:on")
            self.assertIs(db.get_profile("u1").confirmed_only, True)
            self.assertIn("🎯 맞춤 알림 범위: <b>자격확정만</b>", view["text"])
            datas = [b["callback_data"] for row in view["reply_markup"]["inline_keyboard"] for b in row
                     if "callback_data" in b]
            self.assertIn("cy:strict:off", datas)
            for data in datas + ["cy:strict:on", "cy:strict:off"]:
                self.assertTrue(callback_ok(data) and len(data.encode("ascii")) <= 64, data)
            self.assertTrue(within_limits(view["text"]))
            press("cy:strict:bogus")  # unknown arg -> no write
            self.assertIs(db.get_profile("u1").confirmed_only, True)
            press("cy:strict:off")
            self.assertIs(db.get_profile("u1").confirmed_only, False)
        finally:
            db.close()

    # ---------------------------------------------------------------- 4) free-text parser parity
    def test_parser_deposit_payment_residence(self):
        got = parse_condition_text("서울 예치금 1000만 24회 거주 2년 인정금액 1200만")
        self.assertEqual((got["deposit_manwon"], got["payment_count"], got["residence_years"],
                          got["recognized_amount_manwon"]), (1000, 24, 2, 1200))
        self.assertNotIn("account_months", got)  # "거주 2년" is residence, never 통장 24개월
        self.assertNotIn("areas", got)  # 1000 / 24 are not areas
        self.assertEqual(parse_condition_text("예치 600만원")["deposit_manwon"], 600)
        self.assertEqual(parse_condition_text("예치금 1,500만원")["deposit_manwon"], 1500)
        self.assertEqual(parse_condition_text("납입 12회")["payment_count"], 12)
        self.assertEqual(parse_condition_text("2년거주")["residence_years"], 2)
        self.assertEqual(parse_condition_text("3년 거주 2년")["residence_years"], 3)
        self.assertEqual(parse_condition_text("3년 거주 2년")["account_months"], 24)  # remaining "2년" = 통장
        self.assertNotIn("deposit_manwon", parse_condition_text("인정금액 900만"))
        self.assertNotIn("payment_count", parse_condition_text("1240회"))

    def test_parser_new_fields_preview_escaped_and_saved_only_on_confirm(self):
        db = ChungyakDatabase(":memory:")
        channel = ChungyakTelegramChannel(token="", dry_run=True)
        bot = ChungyakInteractiveBot(db=db, channel=channel, include_samples=True,
                                     today_provider=lambda: date(2026, 11, 24), draft_clock=lambda: 1000.0)
        try:
            msg = "예치금 1000만 24회 거주 2년 <script>alert(1)</script>"
            self.assertEqual(bot.handle_update({"message": {"chat": {"id": "u1", "type": "private"}, "text": msg}}),
                             "draft")
            self.assertIsNone(db.get_profile("u1"))  # zero DB writes before [✅ 저장]
            preview = [p for m, p in channel.call_log if m == "sendMessage"][-1]
            self.assertNotIn("<script>", preview["text"])
            self.assertIn("&lt;script&gt;", preview["text"])
            for frag in ("예치금(민영) <b>1000만</b>", "납입 <b>24회+</b>", "거주 <b>2년+</b>"):
                self.assertIn(frag, preview["text"])
            self.assertTrue(within_limits(preview["text"]))
            save = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertTrue(save.startswith("cy:save:") and callback_ok(save))
            bot.handle_update({"callback_query": {"id": "q", "data": save,
                                                  "message": {"chat": {"id": "u1"}, "message_id": 7}}})
            p = db.get_profile("u1")
            self.assertEqual((p.deposit_manwon, p.payment_count, p.residence_years), (1000, 24, 2))
            self.assertIsNone(p.recognized_amount_manwon)  # 예치금 != 인정금액
            self.assertIsNone(p.account_months)
        finally:
            db.close()

    # ---------------------------------------------------------------- 5) [DATA-01] special-supply honesty
    def test_special_supply_match_is_partial_unknown_never_eligible(self):
        n = make_notice("SPX", special_supply_types=["NEWLYWED"])
        res = self.engine.evaluate(n, eligible_profile(special_types=["NEWLYWED"]))
        self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
        self.assertIn("특공 세부요건(소득·자산 등)", res.unknowns)
        self.assertEqual(res.strategy.state, StrategyState.POSSIBLE)
        self.assertIn("특공 세부요건(소득·자산 등)", res.strategy.unknowns)
        self.assertFalse(should_notify(res, eligible_profile(special_types=["NEWLYWED"], confirmed_only=True)))
        # no intersection -> general path unchanged (ELIGIBLE, no special unknown)
        plain = self.engine.evaluate(n, eligible_profile(special_types=["YOUTH"]))
        self.assertEqual(plain.status, EligibilityStatus.ELIGIBLE)
        self.assertNotIn("특공 세부요건(소득·자산 등)", plain.unknowns)

    def test_special_supply_rescues_general_only_fail_as_partial_not_eligible(self):
        n = make_notice("SPR", special_supply_types=["NEWLYWED"])
        for general_fail in ({"deposit_manwon": 100}, {"account_months": 6}):
            with self.subTest(fail=general_fail):
                res = self.engine.evaluate(n, eligible_profile(special_types=["NEWLYWED"], **general_fail))
                self.assertEqual(res.status, EligibilityStatus.PARTIAL_UNKNOWN)
                self.assertIn("특공 세부요건(소득·자산 등)", res.unknowns)
                self.assertNotEqual(res.strategy.state, StrategyState.MATCHED)

    def test_special_supply_never_overrides_hard_ineligible(self):
        n = make_notice("SPH", special_supply_types=["NEWLYWED"])
        public = make_notice("SPP", notice_key="PUBLIC:SPP:SPP", notice_type=NoticeType.PUBLIC,
                             special_supply_types=["NEWLYWED"])
        for notice, hard in ((n, {"max_price_eok": Decimal("1")}), (n, {"preferred_regions": ["부산"]}),
                             (public, {"is_homeless": False})):  # 공공 = 무주택 필수 (rules homeless_required_types)
            with self.subTest(hard=hard):
                res = self.engine.evaluate(notice, eligible_profile(special_types=["NEWLYWED"], **hard))
                self.assertEqual(res.status, EligibilityStatus.INELIGIBLE)
                self.assertNotIn("특공 세부요건(소득·자산 등)", res.unknowns)
                self.assertEqual(res.strategy.state, StrategyState.NOT_APPLICABLE)
        # 유주택이면 무주택 필수 특공 경로 자체가 없음 -> 특공 확인필요 미부여, 민영 일반공급 판정은 그대로
        owner = self.engine.evaluate(n, eligible_profile(special_types=["NEWLYWED"], is_homeless=False))
        self.assertEqual(owner.status, EligibilityStatus.ELIGIBLE)
        self.assertNotIn("특공 세부요건(소득·자산 등)", owner.unknowns)
        # no special path (not homeless) + general fail -> still INELIGIBLE
        res = self.engine.evaluate(n, eligible_profile(special_types=["NEWLYWED"], is_homeless=None,
                                                       account_months=6))
        self.assertEqual(res.status, EligibilityStatus.INELIGIBLE)


class DisplayCapOverflowTests(_ServiceBase):
    """REGULAR_DAILY / CUSTOM_MATCH bundles cap at 8 and show an overflow line instead of silently dropping."""

    def test_regular_digest_caps_at_limit_and_shows_overflow(self):
        self.db.update_profile("c1", custom_alert_enabled=False, residence_sido="부산", preferred_regions=["부산"])
        for i in range(10):
            self.db.upsert_notice(make_notice(f"S{i}", region_sido="서울", receipt_end=date(2026, 12, 20)))
        self.db.upsert_notice(make_notice("MY", region_sido="부산", receipt_end=date(2026, 12, 30)))
        self.db.set_regular_sub("c1", True)
        st = self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        rows = self.db.list_deliveries()
        self.assertEqual(ib.DAILY_DIGEST_LIMIT, 8)
        self.assertEqual(len(rows), ib.DAILY_DIGEST_LIMIT)
        self.assertEqual({r["channel_type"] for r in rows}, {"REGULAR_DAILY"})
        self.assertEqual(st["regular_daily"]["notices"], 8)
        # 내 지역(부산) 공고는 정렬 우선 -> 상한 안에 포함; 타 지역은 제외되지 않고 함께 발송
        keys = {r["notice_key"].split(":")[1] for r in rows}
        self.assertIn("MY", keys)
        self.assertTrue(any(k.startswith("S") for k in keys))
        msgs = sends(self.channel)
        self.assertEqual(len(msgs), 1)
        self.assertIn("📌 외 <b>4</b>건 더 있음 · /calendar 에서 전체 확인", msgs[0]["text"])  # 12 unseen - 8
        self.assertTrue(within_limits(msgs[0]["text"]))

    def test_regular_digest_no_overflow_line_when_within_limit(self):
        self.db.update_profile("c1", custom_alert_enabled=False)
        self.db.set_regular_sub("c1", True)
        self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 26, 8, 1))
        self.assertNotIn("더 있음", sends(self.channel)[0]["text"])

    def test_custom_match_caps_and_reserves_only_sent_slice(self):
        for i in range(10):
            self.db.upsert_notice(make_notice(f"C{i}"))
        svc = self.service()
        st = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        self.assertEqual(ib.CUSTOM_MATCH_LIMIT, 8)
        rows = self.db.list_deliveries()
        self.assertEqual(len(rows), ib.CUSTOM_MATCH_LIMIT)  # overflow 3 NOT reserved / marked delivered
        self.assertEqual({r["channel_type"] for r in rows}, {"CUSTOM_MATCH"})
        self.assertEqual(st["custom"]["matched"], 8)
        self.assertEqual(st["custom"]["sent"], 1)
        msgs = sends(self.channel)
        self.assertEqual(len(msgs), 1)
        self.assertIn("🔔 <b>맞춤 청약 알림</b> · <b>8</b>건", msgs[0]["text"])
        self.assertIn("📌 외 <b>3</b>건 더 있음 · /calendar 에서 전체 확인", msgs[0]["text"])
        self.assertTrue(within_limits(msgs[0]["text"]))
        # 다음 틱에서 남은 3건이 정상 발송된다 (오버플로우가 잘못 delivered 처리되지 않았음)
        st2 = svc.run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 15))
        self.assertEqual(st2["custom"]["matched"], 3)
        self.assertEqual(len(self.db.list_deliveries()), 11)
        self.assertNotIn("더 있음", sends(self.channel)[1]["text"])


class CustomMatchRationaleTests(_ServiceBase):
    """90+ R1: CUSTOM_MATCH header carries an applied-filter summary + 전국 nudge; settings shows region CTA."""

    def test_rationale_helper_lines(self):
        p = eligible_profile(preferred_regions=["서울", "경기"], desired_area_m2=Decimal("84"))
        lines = ib.custom_match_rationale_lines(p, [])
        self.assertEqual(lines, ["🧭 적용 조건: 지역 서울·경기 · 예산 6억↓ · 면적 84㎡ · 확인필요 포함"])
        unk = type("R", (), {"status": EligibilityStatus.PARTIAL_UNKNOWN})()
        ok = type("R", (), {"status": EligibilityStatus.ELIGIBLE})()
        lines = ib.custom_match_rationale_lines(p, [unk, ok, unk, None])
        self.assertIn("🟡 확인필요 <b>2</b>건", lines[1])
        self.assertNotIn(ib.NATIONWIDE_HINT, "\n".join(lines))
        # 전국 + 확인필요 포함 -> 지역 설정 유도 / 자격확정만이면 유도 없음
        nationwide = ib.custom_match_rationale_lines(eligible_profile(), [])
        self.assertTrue(nationwide[0].startswith("🧭 적용 조건: 지역 전국"))
        self.assertEqual(nationwide[-1], ib.NATIONWIDE_HINT)
        strict = ib.custom_match_rationale_lines(eligible_profile(confirmed_only=True), [])
        self.assertIn("자격확정만", strict[0])
        self.assertNotIn(ib.NATIONWIDE_HINT, "\n".join(strict))
        self.assertEqual(ib.custom_match_rationale_lines(None, []), [])

    def test_custom_alert_header_includes_rationale_and_nationwide_hint(self):
        self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        msgs = sends(self.channel)
        self.assertEqual(len(msgs), 1)
        self.assertIn("🧭 적용 조건: 지역 전국 · 예산 6억↓ · 확인필요 포함", msgs[0]["text"])
        self.assertIn(ib.NATIONWIDE_HINT, msgs[0]["text"])
        self.assertTrue(within_limits(msgs[0]["text"]))

    def test_custom_alert_header_with_regions_has_no_nationwide_hint(self):
        self.db.update_profile("c1", preferred_regions=["경기"])
        self.service().run_tick(TriggerContext.CRON_TICK, now=kst(2026, 11, 25, 14, 0))
        text = sends(self.channel)[0]["text"]
        self.assertIn("🧭 적용 조건: 지역 경기", text)
        self.assertNotIn(ib.NATIONWIDE_HINT, text)

    def test_settings_shows_region_cta_only_for_nationwide_alerts_on(self):
        bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, include_samples=True,
                                     today_provider=lambda: date(2026, 11, 24))

        def datas(kb):
            return [b["callback_data"] for row in kb["inline_keyboard"] for b in row if "callback_data" in b]

        text, kb = bot.render_settings(self.db.get_profile("c1"))
        self.assertIn(ib.NATIONWIDE_HINT, text)
        self.assertIn("cy:ask:rg", datas(kb))
        self.assertTrue(all(callback_ok(d) and len(d.encode()) <= 64 for d in datas(kb)))
        for fields in ({"preferred_regions": ["서울"]}, {"confirmed_only": True}, {"custom_alert_enabled": False}):
            with self.subTest(fields=fields):
                prof = self.db.update_profile("c1", **fields)
                text, kb = bot.render_settings(prof)
                self.assertNotIn(ib.NATIONWIDE_HINT, text)
                self.assertNotIn("cy:ask:rg", datas(kb))
                self.db.update_profile("c1", preferred_regions=None, confirmed_only=False, custom_alert_enabled=True)


if __name__ == "__main__":
    unittest.main()
