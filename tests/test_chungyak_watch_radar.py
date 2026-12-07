"""주거 통합 레이더 V1 (chungyak_bot watch radar) — storage, detection, dispatch, Telegram UX, Admin Sync, schedule."""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import io
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid
from zoneinfo import ZoneInfo

from chungyak_brief import watch_radar as wr
from chungyak_brief.channels.telegram import ChungyakTelegramChannel, callback_ok, measure_message, within_limits
from chungyak_brief.channels.watch_telegram import (
    LH_NOTE,
    WatchRadarUI,
    b36,
    parse_b36,
    render_event_push,
)
from chungyak_brief.interactive_bot import COMMANDS_ALL, ChungyakInteractiveBot, build_demo_dispatcher
from chungyak_brief.market_data import parse_rtms_trade_rows
from chungyak_brief.storage.db import ChungyakDatabase
from chungyak_brief.watch_radar import WatchRadar, evaluate_new_high, evaluate_sharp_drop

ROOT = Path(__file__).resolve().parents[1]
KST = ZoneInfo("Asia/Seoul")
UTC = timezone.utc
LAWD = "11440"
APT = "11440-A1"
RULE_AT = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
DAY1 = datetime(2026, 11, 20, 7, 35, tzinfo=KST)
DAY2 = datetime(2026, 11, 21, 7, 35, tzinfo=KST)
DAY3 = datetime(2026, 11, 22, 7, 35, tzinfo=KST)
SEND_AT = datetime(2026, 11, 21, 8, 5, tzinfo=KST)


def item(day: int, area: str, amount: str, *, floor: int = 1, jibun: str = "", apt_seq: str = APT,
         apt: str = "레이더아파트", ym: str = "202611", cancel: bool = False) -> str:
    y, m = ym[:4], str(int(ym[4:]))
    seq = f"<aptSeq>{apt_seq}</aptSeq>" if apt_seq else ""
    cancel_tag = "<cdealType>O</cdealType><cdealDay>26.11.21</cdealDay>" if cancel else ""
    return (f"<item>{seq}<aptNm>{apt}</aptNm><umdNm>상암동</umdNm><jibun>{jibun or day}</jibun><floor>{floor}</floor>"
            f"<excluUseAr>{area}</excluUseAr><dealYear>{y}</dealYear><dealMonth>{m}</dealMonth><dealDay>{day}</dealDay>"
            f"<dealAmount>{amount}</dealAmount>{cancel_tag}</item>")


def xml(items: list[str], total: int | None = None, code: str = "000") -> str:
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><response><header><resultCode>" + code + "</resultCode>"
            "<resultMsg>OK</resultMsg></header><body><items>" + "".join(items) + "</items><numOfRows>1000</numOfRows>"
            f"<pageNo>1</pageNo><totalCount>{len(items) if total is None else total}</totalCount></body></response>")


class Fetch:
    def __init__(self, items: list[str], *, status: int = 200, total: int | None = None, code: str = "000",
                 exc: Exception | None = None) -> None:
        self.items, self.status, self.total, self.code, self.exc = items, status, total, code, exc
        self.calls: list[dict] = []

    def __call__(self, endpoint, params):
        self.calls.append(dict(params))
        if self.exc is not None:
            raise self.exc
        return self.status, xml(self.items, self.total, self.code)


BASE = [item(d, "84.50", a, floor=d) for d, a in ((1, "90,000"), (2, "95,000"), (3, "97,000"), (4, "99,000"),
                                                    (5, "100,000"))]


class RadarCase(unittest.TestCase):
    def setUp(self) -> None:
        self.db = ChungyakDatabase(":memory:")

    def tearDown(self) -> None:
        self.db.close()

    def radar(self, items: list[str], **kw) -> WatchRadar:
        return WatchRadar(self.db, fetch_xml=Fetch(items, **kw))

    def rule(self, chat: str = "c1", **kw) -> dict:
        kw.setdefault("lawd_cd", LAWD)
        kw.setdefault("apt_seq", APT)
        kw.setdefault("area_min_m2", "84")
        kw.setdefault("area_max_m2", "84")
        kw.setdefault("history_months", 1)
        return WatchRadar(self.db).create_rule(chat, now=kw.pop("now", RULE_AT), **kw)

    def two_days(self, new_items: list[str], **rule_kw) -> tuple[dict, dict]:
        self.rule(**rule_kw)
        s1 = self.radar(BASE).collect(now=DAY1)
        s2 = self.radar(BASE + new_items).collect(now=DAY2)
        return s1, s2

    def events(self) -> list[dict]:
        return WatchRadar(self.db).list_all_events()


# ------------------------------------------------------------------------------------------------ schema / keys
class SchemaAndKeyTests(unittest.TestCase):
    def test_five_tables_declared_in_watch_module_and_registered(self):
        from market_brief.admin_sync_registry import ADMIN_SYNC_REGISTRY, SCHEMA_SOURCES

        text = (ROOT / "chungyak_brief/watch_radar.py").read_text(encoding="utf-8")
        tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", text))
        expected = {"chungyak_watch_rules", "chungyak_market_observations", "chungyak_watch_events",
                    "chungyak_watch_deliveries", "chungyak_market_collection_runs"}
        self.assertEqual(tables, expected)
        self.assertIn("chungyak_brief/watch_radar.py", SCHEMA_SOURCES)
        core = (ROOT / "chungyak_brief/storage/db.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"CREATE TABLE IF NOT EXISTS", core)), 4)  # legacy 4 only
        from market_brief.storage.db import MarketBriefDatabase

        for t in expected:
            with self.subTest(table=t):
                meta = ADMIN_SYNC_REGISTRY[t]
                self.assertEqual((meta["bot_id"], meta["db_file"]), ("chungyak_bot", "chungyak_brief.sqlite3"))
                self.assertTrue(all(a.startswith("GET /api/chungyak/watch-") for a in meta["admin_api"]))
                self.assertTrue(callable(getattr(MarketBriefDatabase, meta["db_reader"].split(".", 1)[1])))

    def test_tables_created_on_init_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            ChungyakDatabase(path).close()
            db = ChungyakDatabase(path)  # re-init on an existing file
            with db.reader() as conn:
                names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            db.close()
        self.assertTrue({"chungyak_watch_rules", "chungyak_watch_deliveries"} <= names)

    def test_api_key_precedence(self):
        from chungyak_brief.lh_collector import get_lh_service_key
        from chungyak_brief.market_data import get_market_service_key

        env = {"CHUNGYAK_API_KEY": "a", "DATA_GO_KR_SERVICE_KEY": "b", "CHUNGYAK_MARKET_API_KEY": "m",
               "CHUNGYAK_LH_API_KEY": "l"}
        with patch.dict(os.environ, env):
            self.assertEqual((get_market_service_key(), get_lh_service_key()), ("a", "a"))
        with patch.dict(os.environ, {**env, "CHUNGYAK_API_KEY": ""}):
            self.assertEqual((get_market_service_key(), get_lh_service_key()), ("b", "b"))
        with patch.dict(os.environ, {**env, "CHUNGYAK_API_KEY": "", "DATA_GO_KR_SERVICE_KEY": ""}):
            self.assertEqual((get_market_service_key(), get_lh_service_key()), ("m", "l"))

    def test_no_float_in_radar_modules(self):
        for rel in ("chungyak_brief/watch_radar.py", "chungyak_brief/channels/watch_telegram.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("float(", src, rel)


# ------------------------------------------------------------------------------------------------ adapter
class AdapterTests(unittest.TestCase):
    def test_trade_rows_keep_cancel_flag_and_apt_seq(self):
        rows, total = parse_rtms_trade_rows(xml([item(3, "84.97", "98,000"), item(3, "84.97", "98,000", cancel=True),
                                                 item(4, "84.00", "0")]), lawd_cd=LAWD)
        self.assertEqual((total, len(rows)), (3, 2))
        self.assertEqual([r.cancelled for r in rows], [False, True])
        self.assertEqual(rows[0].apt_seq, APT)
        self.assertEqual(rows[0].row_key, rows[1].row_key)
        self.assertIsInstance(rows[0].amount_manwon, Decimal)
        self.assertNotIn("98000", rows[0].identity_key)  # identity excludes the amount

    def test_dtd_and_error_codes_rejected(self):
        from chungyak_brief.market_data import MarketApiError

        with self.assertRaises(MarketApiError):
            parse_rtms_trade_rows("<!DOCTYPE x><response/>", lawd_cd=LAWD)
        with self.assertRaises(MarketApiError):
            parse_rtms_trade_rows(xml([], code="99"), lawd_cd=LAWD)


# ------------------------------------------------------------------------------------------------ formulas
class FormulaTests(unittest.TestCase):
    H5 = [Decimal(v) for v in ("90000", "95000", "97000", "99000", "100000")]

    def test_sample_boundary_4_vs_5(self):
        self.assertIsNone(evaluate_new_high(Decimal("200000"), self.H5[:4]))
        self.assertIsNotNone(evaluate_new_high(Decimal("200000"), self.H5))
        self.assertIsNone(evaluate_sharp_drop(Decimal("1000"), self.H5[:4]))
        self.assertIsNotNone(evaluate_sharp_drop(Decimal("1000"), self.H5))

    def test_new_high_3pct_and_1000_boundaries(self):
        self.assertIsNotNone(evaluate_new_high(Decimal("103000"), self.H5))  # +3% exactly
        self.assertIsNone(evaluate_new_high(Decimal("102999"), self.H5))
        small = [Decimal("20000")] * 5  # 3% = 600 < 1,000만 floor
        self.assertIsNotNone(evaluate_new_high(Decimal("21000"), small))
        self.assertIsNone(evaluate_new_high(Decimal("20999"), small))
        self.assertIsNone(evaluate_new_high(Decimal("100000"), self.H5))  # equal to max is not a new high

    def test_sharp_drop_10pct_and_1000_boundaries(self):
        hist = [Decimal("100000")] * 5
        hit = evaluate_sharp_drop(Decimal("90000"), hist)  # -10% exactly
        self.assertIsNotNone(hit)
        self.assertIsInstance(hit["pct"], Decimal)
        self.assertIsNone(evaluate_sharp_drop(Decimal("90001"), hist))
        cheap = [Decimal("8000")] * 5
        self.assertIsNone(evaluate_sharp_drop(Decimal("7200"), cheap))  # -10% but only 800만
        self.assertIsNotNone(evaluate_sharp_drop(Decimal("7000"), cheap))  # -12.5% and 1,000만

    def test_morning_slot_helpers(self):
        self.assertTrue(wr.in_morning_window(datetime(2026, 11, 21, 8, 0, tzinfo=KST)))
        self.assertTrue(wr.in_morning_window(datetime(2026, 11, 21, 8, 14, 59, tzinfo=KST)))
        self.assertFalse(wr.in_morning_window(datetime(2026, 11, 21, 8, 15, tzinfo=KST)))
        self.assertFalse(wr.in_morning_window(datetime(2026, 11, 21, 7, 59, tzinfo=KST)))
        self.assertEqual(wr.next_morning_slot(datetime(2026, 11, 21, 23, 0, tzinfo=KST)).day, 22)
        self.assertEqual(wr.next_morning_slot(datetime(2026, 11, 21, 7, 35, tzinfo=KST)).day, 21)

    def test_idempotency_key_format(self):
        self.assertEqual(wr.make_idempotency_key(7, 2, "NEW_HIGH", 42), "cywr:7:v2:NEW_HIGH:42")


# ------------------------------------------------------------------------------------------------ collection
class CollectionTests(RadarCase):
    def test_initial_backfill_silent_then_new_trade_events_idempotent(self):
        s1, s2 = self.two_days([item(20, "84.10", "103,000", floor=20)])
        self.assertEqual((s1["fresh"], s1["initial_backfill"], s1["events"]), (1, 1, 0))
        self.assertEqual((s2["new_observations"], s2["events"]), (1, 1))
        ev = self.events()[0]
        self.assertEqual((ev["event_type"], ev["state"], ev["source_freshness"]), ("NEW_HIGH", "QUEUED_MORNING", "FRESH"))
        self.assertEqual(ev["idempotency_key"], f"cywr:{ev['rule_id']}:v1:NEW_HIGH:{ev['observation_id']}")
        self.assertEqual((ev["baseline_value"], ev["delta_value"], ev["delta_pct"], ev["sample_count"]),
                         ("100000", "3000", "3", 5))  # baseline excludes the current trade
        self.assertEqual(ev["scheduled_at_kst"], "2026-11-21 08:00")
        s3 = self.radar(BASE + [item(20, "84.10", "103,000", floor=20)]).collect(now=DAY3)
        self.assertEqual((s3["new_observations"], s3["events"], len(self.events())), (0, 0, 1))

    def test_new_high_below_threshold_no_event(self):
        _s1, s2 = self.two_days([item(20, "84.10", "102,999", floor=20)])
        self.assertEqual((s2["new_observations"], s2["events"]), (1, 0))

    def test_sharp_drop_and_budget(self):
        _s1, s2 = self.two_days([item(20, "84.00", "85,000", floor=20)], budget_manwon="90000")
        types = sorted(e["event_type"] for e in self.events())
        self.assertEqual(types, ["BUDGET_BELOW", "SHARP_DROP"])  # median 97,000 -> -12.4%

    def test_rule_without_apt_seq_budget_only(self):
        with self.assertRaises(ValueError):
            WatchRadar(self.db).create_rule("c1", lawd_cd=LAWD, notify_new_high=True)  # no budget, no aptSeq
        rule = self.rule(apt_seq=None, budget_manwon="200000", notify_new_high=True, notify_sharp_drop=True)
        self.assertEqual((rule["target_kind"], rule["notify_new_high"], rule["notify_sharp_drop"]), ("REGION", 0, 0))
        self.radar(BASE).collect(now=DAY1)
        self.radar(BASE + [item(20, "84.10", "150,000", floor=20)]).collect(now=DAY2)
        self.assertEqual([e["event_type"] for e in self.events()], ["BUDGET_BELOW"])

    def test_same_apt_seq_and_area_tolerance(self):
        base = [item(d, "86.00", "100,000", floor=d) for d in range(1, 5)] + [item(5, "86.01", "100,000", floor=5)]
        self.rule(area_min_m2=None, area_max_m2=None)
        self.radar(base).collect(now=DAY1)
        # 84.00 + 2 = 86.00 included (4 samples), 86.01 excluded -> 4 < 5 -> no NEW_HIGH
        self.radar(base + [item(20, "84.00", "200,000", floor=20)]).collect(now=DAY2)
        self.assertEqual(self.events(), [])
        # other apt_seq never counts as history nor triggers
        self.radar(base + [item(20, "84.00", "200,000", floor=20), item(20, "86.00", "300,000", floor=21,
                                                                         apt_seq="OTHER")]).collect(now=DAY3)
        self.assertEqual(self.events(), [])

    def test_area_rule_bounds(self):
        self.two_days([item(20, "86.50", "120,000", floor=20)])  # rule 84 +-2 -> 86.5 outside
        self.assertEqual(self.events(), [])

    def test_silence_on_unavailable_error_zero_and_page_cap(self):
        self.rule()
        self.radar(BASE).collect(now=DAY1)
        new = BASE + [item(20, "84.10", "120,000", floor=20)]
        cases = {
            "HTTP_500": dict(status=500),
            "RESULT_99": dict(code="99"),
            "TimeoutError": dict(exc=TimeoutError("t")),
            "ZERO_ROWS": dict(items_override=[]),
            "PAGE_CAP": dict(total=5000),
        }
        for reason, kw in cases.items():
            with self.subTest(reason=reason):
                items = kw.pop("items_override", new)
                radar = WatchRadar(self.db, fetch_xml=Fetch(items, **kw), max_pages=2)
                stats = radar.collect(now=DAY2)
                run = stats["runs"][0]
                self.assertEqual((run["status"], stats["events"]), ("UNAVAILABLE", 0))
                self.assertEqual(run["error_detail"], reason)
                self.assertEqual(len(WatchRadar(self.db).list_observations()), 5)  # nothing upserted
                self.db.close()
                self.db = ChungyakDatabase(":memory:")
                self.rule()
                self.radar(BASE).collect(now=DAY1)
        self.assertEqual(self.events(), [])

    def test_no_api_key_no_network(self):
        self.rule()
        with patch.dict(os.environ, {"CHUNGYAK_API_KEY": "", "DATA_GO_KR_SERVICE_KEY": "",
                                     "CHUNGYAK_MARKET_API_KEY": ""}), \
                patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            radar = WatchRadar(self.db)
            self.assertFalse(radar.available())
            stats = radar.collect(now=DAY1)
        self.assertEqual((stats["runs"][0]["status"], stats["runs"][0]["error_detail"]), ("UNAVAILABLE", "NO_API_KEY"))

    def test_stale_cache_never_used_for_watch(self):
        self.rule()
        self.radar(BASE).collect(now=DAY1)
        # day 2: cache for 202611 expired (12h TTL) and the API fails -> UNAVAILABLE, not STALE data
        stats = self.radar(BASE, status=503).collect(now=DAY2)
        self.assertEqual(stats["runs"][0]["status"], "UNAVAILABLE")

    def test_cancel_revokes_and_disappearance_does_not(self):
        self.two_days([item(20, "84.10", "120,000", floor=20)])
        self.assertEqual(self.events()[0]["state"], "QUEUED_MORNING")
        # disappearing from the API is not a revocation
        self.radar(BASE).collect(now=DAY3)
        obs = {o["amount_manwon"]: o["status"] for o in WatchRadar(self.db).list_observations()}
        self.assertEqual(obs["120000"], "ACTIVE")
        # official cancel mark -> REVOKED; the queued event is suppressed (never sent / resent)
        day4 = DAY3 + timedelta(days=1)
        stats = self.radar(BASE + [item(20, "84.10", "120,000", floor=20, cancel=True)]).collect(now=day4)
        self.assertEqual(stats["revoked"], 1)
        obs = {o["amount_manwon"]: o for o in WatchRadar(self.db).list_observations()}
        self.assertEqual(obs["120000"]["status"], "REVOKED")
        self.assertTrue(obs["120000"]["revocation_source_key"].startswith("CANCEL:"))
        self.assertEqual(self.events()[0]["state"], "SUPPRESSED_REVOKED")

    def test_unseen_cancelled_row_stored_revoked_without_event(self):
        self.two_days([item(20, "84.10", "60,000", floor=20, cancel=True)], budget_manwon="90000")
        obs = [o for o in WatchRadar(self.db).list_observations() if o["amount_manwon"] == "60000"]
        self.assertEqual([o["status"] for o in obs], ["REVOKED"])
        self.assertEqual(self.events(), [])

    def test_rule_version_backfill_forbidden(self):
        rule = self.rule(now=datetime(2026, 11, 21, 0, 0, tzinfo=UTC))  # after DAY1, before DAY2 (07:35 KST)
        self.radar(BASE).collect(now=DAY1)
        self.radar(BASE + [item(20, "84.10", "120,000", floor=20)]).collect(now=DAY2)
        self.assertEqual(len(self.events()), 1)
        radar = WatchRadar(self.db)
        updated = radar.update_rule("c1", rule["rule_id"], budget_manwon="200000", notify_budget=True,
                                    now=datetime(2026, 11, 21, 1, 0, tzinfo=UTC))
        self.assertEqual(updated["rule_version"], 2)
        self.assertEqual(self.events()[0]["state"], "SUPPRESSED_RULE")  # queued v1 event never sent
        # re-collect: the v2 rule must not backfill already-observed trades
        self.radar(BASE + [item(20, "84.10", "120,000", floor=20)]).collect(now=DAY3)
        self.assertEqual(len(self.events()), 1)
        # an observation first seen before the rule existed never triggers it
        self.rule(chat="c2", now=datetime(2026, 11, 23, 0, 0, tzinfo=UTC))
        self.radar(BASE + [item(20, "84.10", "120,000", floor=20)]).collect(now=DAY3 + timedelta(days=2))
        self.assertEqual({e["chat_id"] for e in self.events()}, {"c1"})

    def test_rule_limit_and_ownership(self):
        for i in range(wr.MAX_RULES_PER_CHAT):
            self.rule(budget_manwon=str(90000 + i))
        with self.assertRaises(ValueError):
            self.rule()
        rid = WatchRadar(self.db).list_rules("c1")[0]["rule_id"]
        self.assertIsNone(WatchRadar(self.db).get_rule("intruder", rid))
        self.assertFalse(WatchRadar(self.db).deactivate_rule("intruder", rid))
        self.assertTrue(WatchRadar(self.db).deactivate_rule("c1", rid))


# ------------------------------------------------------------------------------------------------ dispatch
class FakeDispatcher:
    def __init__(self, status: str = "SENT") -> None:
        self.status, self.sent = status, []

    def send_one(self, channel, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return self.status, "99" if self.status == "SENT" else None, None if self.status == "SENT" else "x"


class DispatchTests(RadarCase):
    def setUp(self) -> None:
        super().setUp()
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)

    def seed(self, n_new: int = 1, chat: str = "c1") -> None:
        self.rule(chat=chat, budget_manwon="200000")
        self.radar(BASE).collect(now=DAY1)
        news = [item(20 + i % 5, "84.10", f"{110000 + i * 10},000"[:-4] + ",000", floor=30 + i, jibun=f"9{i}")
                for i in range(n_new)]
        self.radar(BASE + news).collect(now=DAY2)

    def dispatch(self, now=SEND_AT, **kw):
        kw.setdefault("active_chat_ids_provider", lambda: {"c1"})
        kw.setdefault("dispatcher", FakeDispatcher())
        return WatchRadar(self.db).dispatch(self.channel, now=now, **kw)

    def test_window_boundaries_and_startup_init(self):
        self.seed()
        self.assertGreaterEqual(len(self.events()), 1)
        d = FakeDispatcher()
        self.assertEqual(self.dispatch(trigger="STARTUP_INIT", dispatcher=d)["sent"], 0)
        self.assertEqual(self.dispatch(now=datetime(2026, 11, 21, 7, 59, tzinfo=KST), dispatcher=d)["sent"], 0)
        self.assertEqual(d.sent, [])
        stats = self.dispatch(now=datetime(2026, 11, 21, 8, 0, tzinfo=KST), dispatcher=d)
        self.assertGreaterEqual(stats["sent"], 1)
        self.assertEqual(self.dispatch(dispatcher=d)["sent"], 0)  # idempotent re-run

    def test_window_missed_no_compensation(self):
        self.seed()
        d = FakeDispatcher()
        stats = self.dispatch(now=datetime(2026, 11, 21, 8, 15, tzinfo=KST), dispatcher=d)
        self.assertEqual((stats["sent"], stats["in_window"]), (0, False))
        self.assertEqual({e["state"] for e in self.events()}, {"WINDOW_MISSED"})
        stats = self.dispatch(now=datetime(2026, 11, 22, 8, 5, tzinfo=KST), dispatcher=d)
        self.assertEqual((stats["sent"], d.sent), (0, []))

    def test_daily_quota_three_per_chat(self):
        self.seed(n_new=5)
        self.assertEqual(len(self.events()), 5)
        stats = self.dispatch()
        self.assertEqual((stats["sent"], stats["suppressed_quota"]), (3, 2))
        slots = sorted(d["quota_slot"] for d in WatchRadar(self.db).list_deliveries())
        self.assertEqual(slots, [1, 2, 3])
        self.assertEqual(sorted(e["state"] for e in self.events()).count("SUPPRESSED_QUOTA"), 2)

    def test_concurrent_quota_reservation_max_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.db.close()
            self.db = ChungyakDatabase(Path(tmp) / "chungyak_brief.sqlite3")
            self.seed(n_new=8)
            ids = [int(e["event_id"]) for e in self.events()]
            self.assertEqual(len(ids), 8)
            results: list[str] = []
            lock = threading.Lock()

            def worker(chunk):
                radar = WatchRadar(self.db)
                for eid in chunk:
                    res = radar.reserve_event(eid, now=SEND_AT)["result"]
                    with lock:
                        results.append(res)

            threads = [threading.Thread(target=worker, args=(ids[i::2],)) for i in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(results.count("RESERVED"), 3)
            self.assertEqual(results.count("QUOTA"), 5)
            self.assertEqual(len(WatchRadar(self.db).list_deliveries()), 3)
            self.db.close()

    def test_lease_fencing_and_expiry_unknown(self):
        self.seed()
        radar = WatchRadar(self.db)
        eid = int(self.events()[0]["event_id"])
        claim = radar.reserve_event(eid, now=SEND_AT, lease_seconds=60)
        self.assertEqual(claim["result"], "RESERVED")
        self.assertFalse(radar.finalize(claim["delivery_key"], "wrong-token", "SENT", now=SEND_AT))
        self.assertEqual(radar.sweep_expired_leases(SEND_AT + timedelta(seconds=120)), 1)
        self.assertFalse(radar.finalize(claim["delivery_key"], claim["lease_token"], "SENT", now=SEND_AT))
        self.assertEqual(radar.list_deliveries()[0]["status"], "UNKNOWN")
        self.assertEqual(self.events()[0]["state"], "UNKNOWN")
        self.assertEqual(radar.reserve_event(eid, now=SEND_AT)["result"], "SKIP")  # never retried

    def test_unknown_send_result_is_terminal(self):
        self.seed()
        stats = self.dispatch(dispatcher=FakeDispatcher("UNKNOWN"))
        self.assertEqual(stats["unknown"], 1)
        self.assertEqual(self.dispatch()["sent"], 0)

    def test_gate_blocked_and_inactive_chat(self):
        self.seed()

        def boom():
            raise RuntimeError("alerts DB unreadable")

        d = FakeDispatcher()
        stats = self.dispatch(active_chat_ids_provider=boom, dispatcher=d)
        self.assertTrue(stats["blocked"])
        stats = self.dispatch(active_chat_ids_provider=lambda: {"someone"}, dispatcher=d)
        self.assertEqual((stats["skipped_inactive"], d.sent), (1, []))

    def test_dry_run_writes_nothing(self):
        self.seed()
        stats = self.dispatch(dry_run=True)
        self.assertEqual(len(stats["planned"]), 1)
        self.assertEqual(WatchRadar(self.db).list_deliveries(), [])
        self.assertEqual(self.events()[0]["state"], "QUEUED_MORNING")

    def test_deactivated_rule_suppresses_queue(self):
        self.seed()
        rid = WatchRadar(self.db).list_rules("c1")[0]["rule_id"]
        WatchRadar(self.db).deactivate_rule("c1", rid)
        self.assertEqual(self.dispatch()["sent"], 0)
        self.assertEqual(self.events()[0]["state"], "SUPPRESSED_RULE")

    def test_send_lock_blocks_second_sender(self):
        with tempfile.TemporaryDirectory() as tmp:
            with wr.send_lock(tmp) as first:
                with wr.send_lock(tmp) as second:
                    self.assertEqual((first, second), (True, False))
            self.assertFalse((Path(tmp) / wr.SEND_LOCK_FILENAME).exists())

    def test_live_send_uses_real_renderer_within_limits(self):
        self.seed()
        stats = WatchRadar(self.db).dispatch(self.channel, active_chat_ids_provider=lambda: {"c1"},
                                             dispatcher=build_demo_dispatcher(), now=SEND_AT)
        self.assertEqual(stats["sent"], 1)
        sends = [p for m, p in self.channel.call_log if m == "sendMessage"]
        self.assertEqual(len(sends), 1)
        self.assertTrue(within_limits(sends[0]["text"]))
        self.assertEqual(WatchRadar(self.db).list_deliveries()[0]["channel_type"], "WATCH_RADAR")
        # legacy chungyak ledger untouched
        self.assertEqual(self.db.list_deliveries(), [])


# ------------------------------------------------------------------------------------------------ Telegram UX
def _load_width_guard():
    spec = importlib.util.spec_from_file_location("_bwg", ROOT / "tests" / "test_button_width_guard.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TelegramUxTests(RadarCase):
    def setUp(self) -> None:
        super().setUp()
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.clock = lambda: datetime(2026, 11, 21, 3, 0, tzinfo=UTC)
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel,
                                          watch_ui=WatchRadarUI(WatchRadar(self.db), now_provider=self.clock))

    def cb(self, data: str, chat: str = "c1") -> dict:
        self.bot.handle_update({"callback_query": {"id": uuid.uuid4().hex, "data": data,
                                                   "message": {"chat": {"id": chat}, "message_id": 5}}})
        return self.channel.call_log[-1][1]

    def cmd(self, text: str, chat: str = "c1") -> dict:
        self.bot.handle_update({"message": {"chat": {"id": chat, "type": "private"}, "text": text}})
        return self.channel.call_log[-1][1]

    def test_commands_registered(self):
        self.assertIn("/radar", COMMANDS_ALL)
        self.assertIn("/레이더", COMMANDS_ALL)

    def test_radar_home_and_create_flow(self):
        home = self.cmd("/radar")
        self.assertIn("주거 통합 레이더", home["text"])
        self.assertIn("PARTIAL_UNKNOWN", home["text"])
        bad = self.cmd("/radar add 1144 84 9")
        self.assertIn("형식을 확인", bad["text"])
        self.assertEqual(WatchRadar(self.db).list_rules("c1"), [])
        region_no_budget = self.cmd("/radar add 11440 84 -")
        self.assertIn("예산이 필요", region_no_budget["text"])
        made = self.cmd(f"/radar add 11440 84 9.5 {APT}")
        self.assertIn("감시를 시작", made["text"])
        rule = WatchRadar(self.db).list_rules("c1")[0]
        self.assertEqual((rule["budget_manwon"], rule["apt_seq"], rule["target_kind"]), ("95000", APT, "APT"))
        self.assertEqual(rule["effective_at_utc"], "2026-11-21 03:00:00")

    def test_callbacks_ack_first_once_and_ownership(self):
        self.rule(apt_name="<b>해킹</b>&단지", budget_manwon="95000")
        rid = WatchRadar(self.db).list_rules("c1")[0]["rule_id"]
        before = len(self.channel.call_log)
        view = self.cb(f"cy:wr:r:{b36(rid)}")
        methods = [m for m, _ in self.channel.call_log[before:]]
        self.assertEqual(methods[0], "answerCallbackQuery")
        self.assertEqual(methods.count("answerCallbackQuery"), 1)
        self.assertIn("&lt;b&gt;해킹&lt;/b&gt;&amp;단지", view["text"])
        self.assertNotIn("<b>해킹</b>", view["text"])
        other = self.cb(f"cy:wr:r:{b36(rid)}", chat="intruder")
        self.assertIn("찾을 수 없어요", other["text"])
        self.assertNotIn("해킹", other["text"])
        # malformed ids never crash
        for data in ("cy:wr:r:!!", "cy:wr:e:", "cy:wr:zz", "cy:wr:xo:zzzzzzzzzz"):
            with self.subTest(data=data):
                self.assertTrue(self.cb(data)["text"])

    def test_two_step_deactivate(self):
        self.rule(budget_manwon="95000")
        rid = WatchRadar(self.db).list_rules("c1")[0]["rule_id"]
        ask = self.cb(f"cy:wr:x:{b36(rid)}")
        self.assertIn("끌까요", ask["text"])
        self.assertEqual(len(WatchRadar(self.db).list_rules("c1")), 1)
        self.cb(f"cy:wr:xo:{b36(rid)}", chat="intruder")
        self.assertEqual(len(WatchRadar(self.db).list_rules("c1")), 1)
        done = self.cb(f"cy:wr:xo:{b36(rid)}")
        self.assertIn("껐어요", done["text"])
        self.assertEqual(WatchRadar(self.db).list_rules("c1"), [])

    def test_event_view_and_push_limits_https_and_64b(self):
        self.rule(budget_manwon="200000", apt_name="가" * 300)
        self.radar(BASE).collect(now=DAY1)
        self.radar(BASE + [item(20, "84.10", "120,000", floor=20, apt="나" * 500)]).collect(now=DAY2)
        events = WatchRadar(self.db).list_events("c1")
        self.assertTrue(events)
        guard = _load_width_guard()
        markups = []
        for ev in events:
            view = self.cb(f"cy:wr:e:{b36(int(ev['event_id']))}")
            self.assertTrue(within_limits(view["text"]), measure_message(view["text"]))
            markups.append(view["reply_markup"])
            detail = WatchRadar(self.db).get_event("c1", int(ev["event_id"]))
            text, markup = render_event_push(detail, WatchRadar(self.db).get_rule("c1", int(ev["rule_id"])))
            self.assertLessEqual(measure_message(text)[0], 1800)
            self.assertLessEqual(measure_message(text)[1], 3500)
            markups.append(markup)
        for name in ("cy:wr:home", "cy:wr:list", f"cy:wr:r:{b36(int(events[0]['rule_id']))}"):
            markups.append(self.cb(name)["reply_markup"])
        markups.append(self.cmd("/radar")["reply_markup"])
        for mk in markups:
            for row in mk["inline_keyboard"]:
                for btn in row:
                    if "callback_data" in btn:
                        self.assertTrue(callback_ok(btn["callback_data"]))
                        self.assertLessEqual(len(btn["callback_data"].encode("ascii")), 64)
                    else:
                        self.assertTrue(btn["url"].startswith("https://"))
        self.assertEqual(guard.markup_violations(markups, "radar"), [])  # 360px button widths

    def test_b36_roundtrip_and_max_callback(self):
        for n in (0, 1, 35, 36, 10 ** 9, 36 ** 8 - 1):
            self.assertEqual(parse_b36(b36(n)), n)
        self.assertIsNone(parse_b36("x" * 9))
        self.assertTrue(callback_ok(f"cy:wr:xo:{b36(36 ** 8 - 1)}"))

    def test_lh_note_mentions_partial_unknown(self):
        self.assertIn("PARTIAL_UNKNOWN", LH_NOTE)

    def test_existing_home_keyboard_unchanged(self):
        _text, kb = self.bot.render_home(self.db.ensure_profile("c1"))
        datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row if "callback_data" in b]
        self.assertEqual(datas, ["cy:regular", "cy:custom", "cy:list", "cy:cal:0:a", "cy:set", "cy:help"])


# ------------------------------------------------------------------------------------------------ runner
class RunnerTests(unittest.TestCase):
    def test_demo_offline_no_token_network_or_files(self):
        import chungyak_bot_runner as runner

        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                out = io.StringIO()
                with patch.dict(os.environ, {"APTAPP_TELEGRAM_BOT_TOKEN": "", "CHUNGYAK_TELEGRAM_BOT_TOKEN": "",
                                             "TELEGRAM_BOT_TOKEN": ""}), \
                        patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                        contextlib.redirect_stdout(out):
                    rc = runner.main(["--demo"])
            finally:
                os.chdir(cwd)
            self.assertEqual(rc, 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        text = out.getvalue()
        self.assertIn("[10] 수집 1일차 FRESH=1 초기백필=1 이벤트=0", text)
        self.assertIn("STARTUP_INIT sent=0", text)
        self.assertIn("[14] 타 chat 소유권 검증: 차단", text)

    def test_watch_flags_skip_without_key_and_dry_run_dispatch(self):
        import chungyak_bot_runner as runner

        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with patch.dict(os.environ, {"CHUNGYAK_API_KEY": "", "DATA_GO_KR_SERVICE_KEY": "",
                                         "CHUNGYAK_MARKET_API_KEY": "", "APTAPP_TELEGRAM_BOT_TOKEN": "",
                                         "CHUNGYAK_TELEGRAM_BOT_TOKEN": "", "TELEGRAM_BOT_TOKEN": ""}), \
                    patch.object(runner, "_load_env_file", lambda: None), \
                    patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                    contextlib.redirect_stdout(out):
                rc = runner.main(["--watch-collect", "--watch-dispatch", "--db-path", str(Path(tmp) / "c.sqlite3"),
                                  "--alerts-db", str(Path(tmp) / "alerts.sqlite3")])
                live = runner.main(["--watch-dispatch", "--confirm-live", "--db-path", str(Path(tmp) / "c.sqlite3"),
                                    "--alerts-db", str(Path(tmp) / "alerts.sqlite3")])
        text = out.getvalue()
        self.assertIn("주거 레이더 수집 생략", text)
        self.assertIn("주거 레이더 dispatch DRY-RUN", text)
        self.assertIn(rc, (0, 3))  # outside 08:00 window -> 0, gate missing inside window -> 3 (Fail-Closed)
        self.assertEqual(live, 2)  # --confirm-live without token -> BLOCKED
        self.assertIn("BLOCKED", text)


# ------------------------------------------------------------------------------------------------ admin / schedule
class AdminAndScheduleTests(unittest.TestCase):
    APIS = ("watch-rules", "watch-observations", "watch-events", "watch-deliveries")

    def test_admin_apis_empty_without_sidecar_and_never_create_it(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADMIN_API_TOKEN", None)
                client = TestClient(create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"),
                                                     env_path=Path(tmp) / "empty.env"))
                for ep in self.APIS:
                    with self.subTest(ep=ep):
                        res = client.get(f"/api/chungyak/{ep}")
                        self.assertEqual((res.status_code, res.json()), (200, []))
                health = client.get("/api/chungyak/watch-health")
                self.assertEqual(health.status_code, 200)
                self.assertEqual(health.json()["runs"], [])
                self.assertEqual(client.get("/api/chungyak/watch-events?state=nope").status_code, 400)
                self.assertEqual(client.get("/api/chungyak/watch-deliveries?status=nope").status_code, 400)
            self.assertFalse((Path(tmp) / "chungyak_brief.sqlite3").exists())

    def test_admin_readers_mask_chat_id_with_real_sidecar(self):
        from market_brief.storage.db import MarketBriefDatabase

        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / "chungyak_brief.sqlite3"
            db = ChungyakDatabase(sidecar)
            WatchRadar(db).create_rule("123456789", lawd_cd=LAWD, apt_seq=APT, area_min_m2="84", area_max_m2="84",
                                       budget_manwon="200000", history_months=1, now=RULE_AT)
            WatchRadar(db, fetch_xml=Fetch(BASE)).collect(now=DAY1)
            WatchRadar(db, fetch_xml=Fetch(BASE + [item(20, "84.10", "120,000", floor=20)])).collect(now=DAY2)
            WatchRadar(db).dispatch(ChungyakTelegramChannel(token="", dry_run=True),
                                    active_chat_ids_provider=lambda: {"123456789"}, dispatcher=FakeDispatcher(),
                                    now=SEND_AT)
            db.close()
            mdb = MarketBriefDatabase(str(Path(tmp) / "alerts.sqlite3"))
            rules = mdb.list_chungyak_watch_rules()
            self.assertEqual(rules[0]["chat_id_masked"], "12*****89")
            self.assertNotIn("chat_id", rules[0])
            self.assertEqual(rules[0]["budget_manwon"], "200000")
            self.assertIsInstance(rules[0]["budget_manwon"], str)
            events = mdb.list_chungyak_watch_events()
            self.assertEqual(events[0]["state"], "SENT")
            self.assertEqual(len(mdb.list_chungyak_watch_observations()), 6)
            dl = mdb.list_chungyak_watch_deliveries()
            self.assertEqual((dl[0]["quota_slot"], dl[0]["status"], dl[0]["chat_id_masked"]), (1, "SENT", "12*****89"))
            health = mdb.get_chungyak_watch_health()
            self.assertEqual(health["run_status"], {"FRESH": 2})
            self.assertEqual(health["rules"], {"active": 1, "total": 1})

    def test_admin_ui_surfaces_radar_panel(self):
        ui = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        for token in ("loadChungyakWatchPanel()", "/api/chungyak/watch-health", "/api/chungyak/watch-rules",
                      "/api/chungyak/watch-events", "/api/chungyak/watch-deliveries", 'id="chungyakWatchRuleList"'):
            self.assertIn(token, ui)
        js = ui[ui.index("async function loadChungyakWatchPanel("):ui.index("async function loadSilverOverview(")]
        self.assertNotIn("parseFloat", js)
        self.assertNotIn("Number(", js)
        self.assertNotIn("innerHTML = rules", js)

    def test_schedule_catalog_and_run_cron_cases(self):
        from market_brief import schedule_manager as sm
        from market_brief.schedule_manager import TASK_CATALOG, command_for

        app = "/home/ubuntu/kwDailyMarketReport"
        for task_id, hhmm, expr in (("chungyak_watch_collect", "07:35", "35 7 * * *"),
                                    ("chungyak_watch_dispatch", "08:05", "5 8 * * *")):
            with self.subTest(task=task_id):
                spec = TASK_CATALOG[task_id]
                self.assertEqual((spec.bot_id, spec.default_times, spec.days_mode), ("chungyak_bot", (hhmm,), "DAILY"))
                self.assertEqual(sm.compile_cron_exprs(sm.default_config(spec, enabled=True)), [expr])
                self.assertFalse(sm.default_config(spec)["enabled"])  # opt-in: never enabled by default
                self.assertEqual(command_for(task_id, app), f"{app}/run_cron.sh {task_id}")
        hh, mm = map(int, TASK_CATALOG["chungyak_watch_dispatch"].default_times[0].split(":"))
        self.assertTrue(8 * 60 <= hh * 60 + mm < 8 * 60 + 15)
        script = (ROOT / "run_cron.sh").read_text(encoding="utf-8")
        self.assertIn("    chungyak_watch_collect)", script)
        self.assertIn("chungyak_bot_runner.py --watch-collect --trigger CRON_TICK >>", script)
        self.assertIn("    chungyak_watch_dispatch)", script)
        self.assertIn("chungyak_bot_runner.py --watch-dispatch --confirm-live --trigger CRON_TICK >>", script)
        collect_case = script[script.index("    chungyak_watch_collect)"):script.index("    chungyak_watch_dispatch)")]
        self.assertNotIn("--confirm-live", collect_case)
        self.assertLess(script.index("chungyak_watch_dispatch)"), script.index("    *)"))


if __name__ == "__main__":
    unittest.main()
