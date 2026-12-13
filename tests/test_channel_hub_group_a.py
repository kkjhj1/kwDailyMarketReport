"""Group A channel hub Phase B2: strict-live sources, formatters, CTA prefixes and publisher runner.

Offline only: every provider / engine / transport is a fake; no Naver, no Telegram, no fixtures/.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import channel_publisher_runner as runner
from channel_hub.formatters import (
    CTA_PREFIX_BRIEF,
    CTA_PREFIX_CHUNGYAK,
    CTA_PREFIX_TRAVEL,
    format_brief_channel_post,
    format_chungyak_channel_post,
    format_travel_channel_post,
)
from channel_hub.models import KST, MAX_VISIBLE_CHARS
from channel_hub.publisher import ChannelPublisher, build_item_markup
from channel_hub.sources.brief import collect_brief_channel_items
from channel_hub.sources.chungyak import collect_chungyak_channel_items
from channel_hub.sources.travel import collect_travel_channel_items
from channel_hub.storage import ChannelHubDatabase
from channel_hub.telegram import build_cta_url, visible_length
from market_brief.market_data.models import Quote
from travel_brief.models import FlightDeal

ROOT = Path(__file__).resolve().parents[1]
T_AM = datetime(2026, 12, 14, 8, 5, tzinfo=KST)  # Monday, inside the 08:00~08:15 window
T_DAY = datetime(2026, 12, 14, 10, 0, tzinfo=KST)
ENV = {"CHANNEL_BOT_TOKEN": "test-token", "CHANNEL_ID_BRIEF": "-1001", "CHANNEL_ID_TRAVEL": "-1002",
       "CHANNEL_ID_CHUNGYAK": "-1003"}


class FakeTransport:
    def __init__(self, responses=None):
        self.calls: list[tuple[str, dict, float]] = []
        self.responses = list(responses or [])

    def __call__(self, url, payload, timeout):
        self.calls.append((url, payload, timeout))
        if self.responses:
            return self.responses.pop(0)
        return 200, {"ok": True, "result": {"message_id": 500 + len(self.calls)}}


class FailTransport:
    def __call__(self, url, payload, timeout):
        raise AssertionError(f"network must not be touched: {url}")


def quote(symbol: str, value: str, prev: str, unit: str = "INDEX") -> Quote:
    asset = {"INDEX": "KR_EQUITY", "FX": "ALTERNATIVE", "PERCENT_YIELD": "US_BOND", "PRICE": "ALTERNATIVE"}[unit]
    market = "KR" if unit == "INDEX" else "GLOBAL"
    return Quote(symbol=symbol, asset_class=asset, market=market, session="REGULAR" if unit == "INDEX" else "REFERENCE",
                 trade_date=T_AM.date(), as_of=T_AM, value=Decimal(value), previous_close=Decimal(prev),
                 unit=unit, source=f"NAVER:{symbol}")


class FakeProvider:
    def __init__(self, quotes=None, exc: BaseException | None = None):
        self.quotes = list(quotes or [])
        self.exc = exc
        self.calls: list[list[str]] = []

    def fetch(self, symbols, *, now=None):
        self.calls.append(list(symbols))
        if self.exc is not None:
            raise self.exc
        return [q for q in self.quotes if q.symbol in symbols]


@dataclass
class FakeDeal:
    destination_code: str
    price_krw: int
    data_source: str = "LIVE_SSE"
    freshness: str = "FRESH"
    is_live: bool = True
    origin_code: str = "ICN"
    destination_name: str = "도쿄"
    departure_date: str = "2027-01-15"
    return_date: str = "2027-01-18"
    departure_day_of_week: str = "금"
    return_day_of_week: str = "월"
    nights: int = 3
    airline: str = "<b>Air</b> & Co"
    baseline_krw: int = 400000
    fetched_at: str = "2026-12-14T10:00:00"


class FakeEngine:
    def __init__(self, deals):
        self.deals = list(deals)
        self.calls: list[str] = []

    def search_deals(self, **kwargs):
        self.calls.append(f"search:{sorted(kwargs.items())}")
        return list(self.deals)

    def ensure_deals_sse_verified(self, deals):
        self.calls.append(f"verify:{len(deals)}")
        return list(deals)


class HubTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.hub = ChannelHubDatabase(self.tmp / "channel_hub.sqlite3")

    def tearDown(self):
        self._tmp.cleanup()

    def publish(self, channel: str, now: datetime):
        transport = FakeTransport()
        res = ChannelPublisher(self.hub, transport=transport, env=ENV).publish_next_auto_live(channel, now_kst=now)
        return res, transport


# --------------------------------------------------------------------------------------------------- brief
class BriefChannelTests(HubTestBase):
    def test_no_live_quotes_skips_without_fixture_fallback(self):
        for provider in (FakeProvider([]), FakeProvider(exc=OSError("naver down"))):
            with self.subTest(provider=provider.exc):
                res = collect_brief_channel_items(self.hub, slot="am", now_kst=T_AM, provider=provider)
                self.assertEqual(res, {"status": "SKIPPED", "reason": "NO_LIVE_MARKET_DATA", "enqueued": 0})
                self.assertTrue(provider.calls)  # live provider was consulted, nothing substituted
        self.assertEqual(self.hub.list_items("brief_ch"), [])
        self.assertEqual(self.hub.list_deliveries(), [])
        source = (ROOT / "channel_hub" / "sources" / "brief.py").read_text(encoding="utf-8")
        self.assertNotIn("fixtures", source)

    def test_live_quotes_post_is_escaped_bounded_with_single_brief_cta(self):
        provider = FakeProvider([quote("KOSPI", "2500.50", "2480.00"), quote("USDKRW", "1350.2", "1355.0", "FX"),
                                 quote("US10Y", "4.25", "4.20", "PERCENT_YIELD")])
        res = collect_brief_channel_items(self.hub, slot="am", now_kst=T_AM, provider=provider)
        self.assertEqual((res["status"], res["enqueued"], res["item_id"], res["slug"]),
                         ("OK", 1, "brief:2026-12-14:am", "20261214_am"))
        item = self.hub.get_item("brief_ch", "brief:2026-12-14:am")
        self.assertLessEqual(visible_length(item["text_html"]), MAX_VISIBLE_CHARS)
        self.assertIn("코스피", item["text_html"])
        self.assertIn("▲0.83%", item["text_html"])
        self.assertIn("▲5.0bp", item["text_html"])
        # same data again -> no revision bump, no second AUTO_LIVE row
        again = collect_brief_channel_items(self.hub, slot="am", now_kst=T_AM + timedelta(minutes=1),
                                            provider=provider)
        self.assertEqual((again["content_revision"], again["enqueued"]), (1, 0))
        res, transport = self.publish("brief_ch", T_AM)
        self.assertEqual(res.status, "SENT")
        keyboard = transport.calls[0][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual((len(keyboard), len(keyboard[0])), (1, 1))
        url = keyboard[0][0]["url"]
        self.assertEqual(url, "https://t.me/kw_brief_bot?start=from_ch_brief_20261214_am")
        self.assertLessEqual(len(url.split("start=", 1)[1]), 64)

    def test_brief_formatter_escapes_and_guards_length(self):
        text, ctx = format_brief_channel_post(
            {"date_kst": "2026-12-14<i>", "quotes": [{"symbol": "<script>&", "value": "1", "unit": "INDEX"}]}, "pm")
        self.assertIn("&lt;script&gt;&amp;", text)
        self.assertNotIn("<script>", text)
        self.assertNotIn("<i>", text)
        self.assertEqual(ctx["cta_prefix"], CTA_PREFIX_BRIEF)
        many = [{"symbol": f"SYM{i:04d}" * 3, "value": str(1000 + i), "change_pct": "1.0"} for i in range(400)]
        big, _ = format_brief_channel_post({"date_kst": "2026-12-14", "quotes": many}, "am")
        self.assertLessEqual(visible_length(big), MAX_VISIBLE_CHARS)
        self.assertIn("… 외", big)
        with self.assertRaises(ValueError):
            format_brief_channel_post({"date_kst": "2026-12-14", "quotes": []}, "am")


# -------------------------------------------------------------------------------------------------- travel
class TravelChannelTests(HubTestBase):
    def test_strict_live_filter_rejects_estimates_pg_stale_and_zero_price(self):
        good = FakeDeal("NRT", 210000)
        deals = [
            good,
            FakeDeal("KIX", 150000, data_source="LIVE_PG"),
            FakeDeal("FUK", 140000, freshness="STALE"),
            FakeDeal("CTS", 130000, is_live=False),
            FakeDeal("OKA", 0),
            FakeDeal("TPE", 120000, data_source="OFFLINE_ESTIMATE", is_live=False),
            # real model: LIVE_PG is_live property is True but data_source is not LIVE_SSE -> rejected
            FlightDeal("BKK", "방콕", "ICN", "2027-01-15", "2027-01-19", "금", "화", 4, "TG", 90000, 500000,
                       data_source="LIVE_PG"),
        ]
        res = collect_travel_channel_items(self.hub, now_kst=T_DAY, engine=FakeEngine(deals))
        self.assertEqual(res["status"], "OK")
        ids = [i["item_id"] for i in self.hub.list_items("travel_ch")]
        self.assertEqual(ids, ["ICN-NRT:2027-01-15:2027-01-18"])
        self.assertEqual(res["enqueued"], 1)
        # a real LIVE_SSE + FRESH FlightDeal is accepted
        real = FlightDeal("DAD", "다낭", "ICN", "2027-02-05", "2027-02-09", "금", "화", 4, "VJ", 250000, 450000,
                          data_source="LIVE_SSE")
        res2 = collect_travel_channel_items(self.hub, now_kst=T_DAY, engine=FakeEngine([real]))
        self.assertEqual((res2["status"], res2["enqueued"]), ("OK", 1))
        self.assertIsNotNone(self.hub.get_item("travel_ch", "ICN-DAD:2027-02-05:2027-02-09"))

    def test_only_rejected_deals_skip_cleanly(self):
        res = collect_travel_channel_items(self.hub, now_kst=T_DAY,
                                           engine=FakeEngine([FakeDeal("KIX", 150000, data_source="LIVE_PG")]))
        self.assertEqual((res["status"], res["reason"], res["enqueued"]), ("SKIPPED", "NO_STRICT_LIVE_DEALS", 0))
        self.assertEqual(self.hub.list_items("travel_ch"), [])

    def test_identical_price_never_bumps_and_price_drop_bumps_revision(self):
        item_id = "ICN-NRT:2027-01-15:2027-01-18"
        first = collect_travel_channel_items(self.hub, now_kst=T_DAY, engine=FakeEngine([FakeDeal("NRT", 210000)]))
        self.assertEqual(first["items"][0]["content_revision"], 1)
        first_slug = self.hub.get_item("travel_ch", item_id)["slug"]
        # same price, different fetch timestamp -> same revision, no new delivery
        tick2 = FakeDeal("NRT", 210000, fetched_at="2026-12-14T12:00:00")
        second = collect_travel_channel_items(self.hub, now_kst=T_DAY + timedelta(hours=2), engine=FakeEngine([tick2]))
        self.assertEqual((second["items"][0]["content_revision"], second["enqueued"]), (1, 0))
        self.assertEqual(len(self.hub.list_deliveries(channel_key="travel_ch")), 1)
        # price drop -> bump + new AUTO_LIVE row for the new revision
        drop = collect_travel_channel_items(self.hub, now_kst=T_DAY + timedelta(hours=4),
                                            engine=FakeEngine([FakeDeal("NRT", 189000)]))
        self.assertEqual((drop["items"][0]["content_revision"], drop["enqueued"]), (2, 1))
        # price rise -> revision refresh only, never re-posted as a deal
        rise = collect_travel_channel_items(self.hub, now_kst=T_DAY + timedelta(hours=6),
                                            engine=FakeEngine([FakeDeal("NRT", 230000)]))
        self.assertEqual((rise["items"][0]["content_revision"], rise["enqueued"]), (3, 0))
        revisions = sorted(d["content_revision"] for d in self.hub.list_deliveries(channel_key="travel_ch"))
        self.assertEqual(revisions, [1, 2])
        final = self.hub.get_item("travel_ch", item_id)
        self.assertEqual(final["slug"], first_slug)  # slug is stable across revisions
        self.assertTrue(first_slug.startswith("t_"))

    def test_travel_post_escaped_and_cta_prefix(self):
        collect_travel_channel_items(self.hub, now_kst=T_DAY, engine=FakeEngine([FakeDeal("NRT", 210000)]))
        item = self.hub.get_item("travel_ch", "ICN-NRT:2027-01-15:2027-01-18")
        self.assertIn("&lt;b&gt;Air&lt;/b&gt; &amp; Co", item["text_html"])
        self.assertIn("210,000원~", item["text_html"])
        res, transport = self.publish("travel_ch", T_DAY)
        self.assertEqual(res.status, "SENT")
        url = transport.calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["url"]
        self.assertTrue(url.startswith(f"https://t.me/kw_travel_bot?start={CTA_PREFIX_TRAVEL}t_"))
        self.assertLessEqual(len(url.split("start=", 1)[1]), 64)
        _text, ctx = format_travel_channel_post(FakeDeal("NRT", 210000))
        self.assertEqual(ctx["cta_prefix"], CTA_PREFIX_TRAVEL)


# ------------------------------------------------------------------------------------------------ chungyak
class ChungyakChannelTests(HubTestBase):
    def make_source_db(self) -> Path:
        from chungyak_brief.storage.db import ChungyakDatabase

        path = self.tmp / "chungyak_brief.sqlite3"
        ChungyakDatabase(path)  # real schema
        recent, old = "2026-12-13 23:00:00", "2026-12-01 00:00:00"  # UTC
        rows = [
            # key, is_sample, receipt_start, receipt_end, first_seen
            ("LIVE1", 0, "2026-12-20", "2026-12-22", recent),
            ("SAMPLE1", 1, "2026-12-20", "2026-12-22", recent),
            ("D1A", 0, "2026-12-15", "2026-12-17", old),
            ("D1S", 1, "2026-12-15", "2026-12-17", recent),
            ("ENDS", 0, "2026-12-10", "2026-12-15", old),
        ]
        conn = sqlite3.connect(path)
        try:
            for key, sample, start, end, seen in rows:
                conn.execute(
                    "INSERT INTO chungyak_notices (notice_key, notice_type, house_name, region_sido, region_sigungu, "
                    "supply_households, receipt_start, receipt_end, is_sample, content_hash, first_seen_at, updated_at) "
                    "VALUES (?, 'APT', ?, '서울', '강남구', 120, ?, ?, ?, ?, ?, ?)",
                    (key, f"{key} <단지> & 1", start, end, sample, f"h-{key}", seen, seen),
                )
            conn.commit()
        finally:
            conn.close()
        return path

    def test_samples_strictly_excluded_and_namespaces_separated(self):
        path = self.make_source_db()
        res = collect_chungyak_channel_items(self.hub, chungyak_db_path=path, now_kst=T_AM)
        self.assertEqual(res["status"], "OK")
        ids = sorted(i["item_id"] for i in self.hub.list_items("chungyak_ch"))
        self.assertEqual(ids, ["d1:D1A", "d1:ENDS", "new:LIVE1"])
        self.assertFalse(any("SAMPLE" in i or "D1S" in i for i in ids))
        items = {i["item_id"]: i for i in self.hub.list_items("chungyak_ch")}
        self.assertTrue(items["new:LIVE1"]["slug"].startswith("n_"))
        self.assertTrue(items["d1:D1A"]["slug"].startswith("d1_"))
        self.assertIn("내일 접수 시작", items["d1:D1A"]["text_html"])
        self.assertIn("내일 접수 마감", items["d1:ENDS"]["text_html"])
        self.assertIn("&lt;단지&gt; &amp; 1", items["new:LIVE1"]["text_html"])
        self.assertTrue(all(int(i["is_sample"]) == 0 and int(i["is_live"]) == 1 for i in items.values()))
        self.assertEqual(res["enqueued"], 3)
        # re-collect in a later tick: nothing re-posted
        again = collect_chungyak_channel_items(self.hub, chungyak_db_path=path, now_kst=T_AM + timedelta(hours=4))
        self.assertEqual(again["enqueued"], 0)
        res_pub, transport = self.publish("chungyak_ch", T_AM)
        self.assertEqual(res_pub.status, "SENT")
        url = transport.calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["url"]
        self.assertIn(f"?start={CTA_PREFIX_CHUNGYAK}", url)
        self.assertLessEqual(len(url.split("start=", 1)[1]), 64)

    def test_row_level_sample_guard_and_missing_db(self):
        res = collect_chungyak_channel_items(self.hub, chungyak_db_path=self.tmp / "missing.sqlite3", now_kst=T_AM)
        self.assertEqual((res["status"], res["reason"], res["enqueued"]), ("SKIPPED", "CHUNGYAK_DB_UNAVAILABLE", 0))
        self.assertFalse((self.tmp / "missing.sqlite3").exists())
        leaked = [{"notice_key": "LEAK", "house_name": "x", "is_sample": 1, "receipt_start": "2026-12-15"}]
        with patch("channel_hub.sources.chungyak.load_live_notices", return_value=(leaked, leaked)):
            res = collect_chungyak_channel_items(self.hub, chungyak_db_path="unused", now_kst=T_AM)
        self.assertEqual((res["status"], res["excluded_samples"], res["enqueued"]), ("SKIPPED", 2, 0))
        self.assertEqual(self.hub.list_items("chungyak_ch"), [])

    def test_chungyak_formatter_kinds(self):
        text, ctx = format_chungyak_channel_post({"notice_key": "K", "house_name": "A"}, "d1", d1_event="end")
        self.assertIn("내일 접수 마감", text)
        self.assertEqual((ctx["cta_prefix"], ctx["d1_event"]), (CTA_PREFIX_CHUNGYAK, "end"))
        with self.assertRaises(ValueError):
            format_chungyak_channel_post({"notice_key": "K", "house_name": "A"}, "other")


# ------------------------------------------------------------------------------------------ B1 fixes / CTA
class B1FixTests(HubTestBase):
    def test_cta_prefix_default_and_custom(self):
        self.assertEqual(build_cta_url("kw_brief_bot", "s1"), "https://t.me/kw_brief_bot?start=ch_s1")
        url = build_cta_url("kw_brief_bot", "x" * 100, prefix="from_ch_brief_")
        self.assertEqual(len(url.split("start=", 1)[1]), 64)
        channel = self.hub.get_channel("travel_ch")
        item = {"slug": "t_abc", "item_context_json": json.dumps({"cta_prefix": CTA_PREFIX_TRAVEL})}
        markup = build_item_markup(channel, item)
        self.assertEqual(markup["inline_keyboard"][0][0]["url"], "https://t.me/kw_travel_bot?start=from_ch_travel_t_abc")
        self.assertEqual(build_item_markup(channel, {"slug": "s"})["inline_keyboard"][0][0]["url"],
                         "https://t.me/kw_travel_bot?start=ch_s")

    def test_sample_items_never_enter_live_queue_and_flags_sync(self):
        row, _ = self.hub.upsert_item("brief_ch", "smp", slug="smp", source_kind="T", source_key="k",
                                      content_hash="h", text_html="<b>x</b>", is_sample=True)
        self.assertEqual((row["is_sample"], row["is_live"]), (1, 0))
        with self.assertRaises(ValueError):
            self.hub.enqueue_delivery("brief_ch", "smp")
        demo, created = self.hub.enqueue_delivery("brief_ch", "smp", dispatch_mode="DEMO")
        self.assertTrue(created)
        # same hash, provenance now live -> flags synced without a revision bump
        row, bumped = self.hub.upsert_item("brief_ch", "smp", slug="smp", source_kind="T", source_key="k",
                                           content_hash="h", text_html="<b>x</b>")
        self.assertEqual((row["is_sample"], row["is_live"], row["content_revision"], bumped), (0, 1, 1, False))
        # and back to sample: re-synced, live enqueue refused again
        row, _ = self.hub.upsert_item("brief_ch", "smp", slug="smp", source_kind="T", source_key="k",
                                      content_hash="h", text_html="<b>x</b>", is_live=True, is_sample=True)
        self.assertEqual((row["is_sample"], row["is_live"]), (1, 0))
        with self.assertRaises(ValueError):
            self.hub.enqueue_delivery("brief_ch", "smp")

    def test_publisher_fails_closed_if_item_turned_sample_after_enqueue(self):
        self.hub.upsert_item("brief_ch", "it", slug="it", source_kind="T", source_key="k", content_hash="h",
                             text_html="<b>x</b>")
        pending, _ = self.hub.enqueue_delivery("brief_ch", "it")
        self.hub.upsert_item("brief_ch", "it", slug="it", source_kind="T", source_key="k", content_hash="h",
                             text_html="<b>x</b>", is_sample=True)
        res, transport = self.publish("brief_ch", T_DAY)
        self.assertEqual((res.status, res.reason), ("FAILED", "NON_LIVE_ITEM"))
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.hub.get_delivery(pending["delivery_id"])["status"], "FAILED")


# ----------------------------------------------------------------------------------------------- runner CLI
def run_cli(argv, **kw) -> tuple[int, list[dict]]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = runner.main(argv, **kw)
    lines = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
    return code, lines


def boom_collectors():
    def boom(*_a, **_k):
        raise AssertionError("collector must not run")
    return {"brief_ch": boom, "travel_ch": boom, "chungyak_ch": boom}


class PublisherRunnerTests(HubTestBase):
    def enqueue_live(self, channel="brief_ch", item_id="it1"):
        self.hub.upsert_item(channel, item_id, slug=item_id, source_kind="T", source_key="k", content_hash="h",
                             text_html="<b>x</b>")
        return self.hub.enqueue_delivery(channel, item_id)[0]

    def test_demo_never_touches_db_network_or_collectors(self):
        code, out = run_cli(["--demo", "--channel", "all"], env=ENV, transport=FailTransport(),
                            collectors=boom_collectors(), now_fn=lambda: T_AM)
        self.assertEqual(code, 0)
        self.assertEqual([o["channel"] for o in out], ["brief_ch", "travel_ch", "chungyak_ch"])
        self.assertTrue(all(o["mode"] == "DEMO" and o["visible_length"] <= MAX_VISIBLE_CHARS for o in out))
        self.assertIn("start=from_ch_brief_", out[0]["cta_url"])
        self.assertEqual(self.hub.list_deliveries(), [])

    def test_dry_run_is_read_only_and_never_sends(self):
        pending = self.enqueue_live()
        code, out = run_cli(["--dry-run", "--channel", "brief_ch"], hub=self.hub, env=ENV,
                            transport=FailTransport(), collectors=boom_collectors(), now_fn=lambda: T_DAY)
        self.assertEqual(code, 0)
        self.assertEqual((out[0]["mode"], out[0]["pending_auto_live"]), ("DRY_RUN", 1))
        self.assertEqual(self.hub.get_delivery(pending["delivery_id"])["status"], "PENDING")
        self.assertEqual(len(self.hub.list_deliveries()), 1)

    def test_startup_init_refused_with_cleanup_only(self):
        pending = self.enqueue_live()
        transport = FakeTransport()
        code, out = run_cli(["--collect-and-publish", "--channel", "brief_ch", "--trigger", "STARTUP_INIT"],
                            hub=self.hub, env=ENV, transport=transport, collectors=boom_collectors(),
                            now_fn=lambda: datetime.now(KST) + timedelta(hours=1))
        self.assertEqual(code, 0)
        self.assertEqual((out[0]["status"], out[0]["reason"]), ("REFUSED", "STARTUP_COMPENSATORY_BLOCKED"))
        self.assertEqual(transport.calls, [])
        row = self.hub.get_delivery(pending["delivery_id"])
        self.assertEqual((row["status"], row["error_code"]), ("SKIPPED", "STARTUP_STALE_PENDING"))

    def test_startup_init_with_demo_or_dry_run_is_refused_before_any_db_access(self):
        pending = self.enqueue_live()
        missing = self.tmp / "missing.sqlite3"
        for mode in ("--demo", "--dry-run"):
            with self.subTest(mode=mode):
                transport = FakeTransport()
                # injected hub: cleanup must NOT run (the stale PENDING row stays PENDING)
                code, out = run_cli([mode, "--channel", "all", "--trigger", "STARTUP_INIT"], hub=self.hub, env=ENV,
                                    transport=transport, collectors=boom_collectors(),
                                    now_fn=lambda: datetime.now(KST) + timedelta(hours=1))
                self.assertEqual(code, 0)
                self.assertEqual(out, [{"status": "REFUSED", "reason": "STARTUP_COMPENSATORY_BLOCKED",
                                        "stale_pending_skipped": 0}])
                self.assertEqual(transport.calls, [])
                self.assertEqual(self.hub.get_delivery(pending["delivery_id"])["status"], "PENDING")
                # no hub: the DB path is never opened or created
                code, out = run_cli([mode, "--trigger", "STARTUP_INIT", "--db", str(missing)], env=ENV,
                                    transport=FailTransport(), collectors=boom_collectors())
                self.assertEqual((code, out[0]["status"], out[0]["reason"]),
                                 (0, "REFUSED", "STARTUP_COMPENSATORY_BLOCKED"))
                self.assertFalse(missing.exists())

    def test_dry_run_on_missing_db_never_creates_the_file(self):
        missing = self.tmp / "missing.sqlite3"
        code, out = run_cli(["--dry-run", "--channel", "all", "--db", str(missing)], env=ENV,
                            transport=FailTransport(), collectors=boom_collectors(), now_fn=lambda: T_DAY)
        self.assertEqual(code, 0)
        self.assertEqual([o["channel"] for o in out], ["brief_ch", "travel_ch", "chungyak_ch"])
        for o in out:
            self.assertEqual((o["mode"], o["db_exists"], o["pending_auto_live"], o["paused"], o["rows"]),
                             ("DRY_RUN", False, 0, False, []))
        self.assertFalse(missing.exists())
        self.assertFalse(Path(str(missing) + "-wal").exists())
        self.assertFalse(Path(str(missing) + "-shm").exists())

    def test_dry_run_on_existing_db_is_strictly_read_only(self):
        pending = self.enqueue_live()
        self.hub.set_channel_paused("travel_ch", True, reason="t")
        db_file = self.tmp / "channel_hub.sqlite3"
        before = db_file.read_bytes()
        deliveries_before = self.hub.list_deliveries()
        code, out = run_cli(["--dry-run", "--channel", "all", "--db", str(db_file)], env=ENV,
                            transport=FailTransport(), collectors=boom_collectors(), now_fn=lambda: T_DAY)
        self.assertEqual(code, 0)
        by_ch = {o["channel"]: o for o in out}
        self.assertEqual((by_ch["brief_ch"]["db_exists"], by_ch["brief_ch"]["pending_auto_live"]), (True, 1))
        self.assertEqual(by_ch["brief_ch"]["rows"][0]["delivery_id"], pending["delivery_id"])
        self.assertIsNotNone(by_ch["brief_ch"]["rows"][0]["reply_markup"])
        self.assertEqual((by_ch["travel_ch"]["paused"], by_ch["travel_ch"]["pending_auto_live"]), (True, 0))
        self.assertEqual(db_file.read_bytes(), before)
        self.assertEqual(self.hub.list_deliveries(), deliveries_before)
        # a raw (pre-schema) SQLite file is read as empty, and is not schema-initialized by --dry-run
        raw = self.tmp / "raw.sqlite3"
        sqlite3.connect(raw).close()
        raw_before = raw.read_bytes()
        code, out = run_cli(["--dry-run", "--channel", "brief_ch", "--db", str(raw)], env=ENV,
                            transport=FailTransport(), collectors=boom_collectors())
        self.assertEqual((code, out[0]["db_exists"], out[0]["pending_auto_live"]), (0, True, 0))
        self.assertEqual(raw.read_bytes(), raw_before)

    def test_cron_tick_brief_outside_window_and_missing_credentials_never_collect(self):
        transport = FakeTransport()
        code, out = run_cli(["--collect-and-publish", "--channel", "brief_ch", "--slot", "am", "--trigger",
                             "CRON_TICK"], hub=self.hub, env=ENV, transport=transport,
                            collectors=boom_collectors(), now_fn=lambda: T_DAY)
        self.assertEqual((code, out[-1]["status"], out[-1]["reason"]), (0, "SKIPPED", "OUT_OF_WINDOW"))
        code, out = run_cli(["--collect-and-publish", "--channel", "travel_ch", "--trigger", "CRON_TICK"],
                            hub=self.hub, env={}, transport=transport, collectors=boom_collectors(),
                            now_fn=lambda: T_DAY)
        self.assertEqual((code, out[-1]["status"], out[-1]["reason"]), (0, "BLOCKED", "MISSING_CHANNEL_CREDENTIALS"))
        self.assertEqual(transport.calls, [])

    def test_collect_and_publish_travel_tick_with_fake_engine(self):
        engine = FakeEngine([FakeDeal("NRT", 210000), replace(FakeDeal("KIX", 99000), data_source="LIVE_PG")])
        collectors = {"travel_ch": lambda hub, now, slot: collect_travel_channel_items(hub, now_kst=now,
                                                                                       engine=engine)}
        transport = FakeTransport()
        sleeps: list[float] = []
        code, out = run_cli(["--collect-and-publish", "--channel", "travel_ch", "--trigger", "CRON_TICK"],
                            hub=self.hub, env=ENV, transport=transport, collectors=collectors,
                            now_fn=lambda: T_DAY, sleep_fn=sleeps.append)
        self.assertEqual(code, 0)
        entry = out[-1]
        self.assertEqual((entry["collect"]["status"], entry["collect"]["enqueued"]), ("OK", 1))
        self.assertEqual(entry["publish"][0]["status"], "SENT")
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("from_ch_travel_t_", transport.calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["url"])
        self.assertTrue(all(p["status"] != "SENT" for p in entry["publish"][1:]))  # one item -> one send
        self.assertIsNotNone(self.hub.acquire_hub_lease(runner.RUNNER_LEASE, "next"))  # runner lease released


if __name__ == "__main__":
    unittest.main()
