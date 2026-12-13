"""Content parsers, special-session calendar, and Telegram size guard tests."""

import io
import json
import unittest
from datetime import date, datetime, time
from decimal import Decimal
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from market_brief.calendar_manager import MarketCalendar
from market_brief.channels.telegram import format_telegram_html, telegram_visible_len
from market_brief.core import AssetSummary, Briefing, InvestorTrend, LeadingSector
from market_brief.market_data.naver_provider import (
    NewsItem,
    fetch_naver_investor_trend,
    fetch_naver_leading_sectors,
)

KST = ZoneInfo("Asia/Seoul")


class _JsonResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _opener_for(payload):
    def opener(_request, timeout=5):
        del timeout
        return _JsonResponse(json.dumps(payload).encode("utf-8"))

    return opener


class ContentAndCalendarTests(unittest.TestCase):
    def setUp(self):
        self.calendar = MarketCalendar()

    def test_kr_holidays_and_special_session_windows(self):
        self.assertFalse(self.calendar.is_trading_day("KR", date(2026, 12, 31)))
        self.assertEqual(
            self.calendar.get_kr_session_window(date(2026, 11, 19)),
            (time(10, 0), time(16, 30)),
        )
        self.assertEqual(
            self.calendar.get_kr_session_window(date(2026, 1, 2)),
            (time(10, 0), time(15, 30)),
        )

    def test_csat_session_status_and_closing_briefing_window(self):
        csat = date(2026, 11, 19)
        for clock in (time(10, 5), time(16, 25)):
            info = self.calendar.get_session_info("KR", datetime.combine(csat, clock, tzinfo=KST))
            self.assertTrue(info.is_open)
        for clock in (time(9, 30), time(16, 35)):
            info = self.calendar.get_session_info("KR", datetime.combine(csat, clock, tzinfo=KST))
            self.assertFalse(info.is_open)

        self.assertEqual(
            self.calendar.get_regular_briefing_window("closing", csat),
            (time(16, 40), time(16, 55), time(19, 0)),
        )
        self.assertFalse(
            self.calendar.should_run_regular_briefing(
                "closing", datetime(2026, 11, 19, 15, 42, tzinfo=KST)
            )
        )
        self.assertTrue(
            self.calendar.should_run_regular_briefing(
                "closing", datetime(2026, 11, 19, 16, 42, tzinfo=KST)
            )
        )

    def test_investor_trend_parser_is_fail_safe(self):
        payload = {
            "bizdate": "20261119",
            "personalValue": "-12,345",
            "foreignValue": "8,765억",
            "institutionalValue": "3,580",
        }
        trend = fetch_naver_investor_trend(opener=_opener_for(payload), trade_date=date(2026, 11, 19))
        self.assertIsNotNone(trend)
        self.assertEqual(trend.personal, "-12,345억")
        self.assertEqual(trend.foreign, "+8,765억")
        self.assertEqual(trend.institutional, "+3,580억")
        self.assertIsNone(
            fetch_naver_investor_trend(
                opener=_opener_for(payload), trade_date=date(2026, 11, 20)
            )
        )

        for malformed in ({}, [], "", {"bizdate": "bad"}):
            self.assertIsNone(fetch_naver_investor_trend(opener=_opener_for(malformed)))
        self.assertIsNone(fetch_naver_investor_trend(opener=lambda *_args, **_kwargs: _JsonResponse(b"")))

        def non_200(*_args, **_kwargs):
            raise HTTPError("https://m.stock.naver.com", 503, "unavailable", {}, None)

        self.assertIsNone(fetch_naver_investor_trend(opener=non_200))

    def test_leading_sector_parser_returns_top_positive_three(self):
        payload = {
            "groups": [
                {"name": "반도체", "changeRate": "4.20"},
                {"name": "바이오", "changeRate": "1.10%"},
                {"name": "자동차", "changeRate": "3.30"},
                {"name": "은행", "changeRate": "-2.00"},
                {"name": "조선", "changeRate": "0.50"},
            ]
        }
        sectors = fetch_naver_leading_sectors(opener=_opener_for(payload))
        self.assertEqual([sector.name for sector in sectors], ["반도체", "자동차", "바이오"])
        self.assertEqual([sector.change_rate for sector in sectors], ["+4.20%", "+3.30%", "+1.10%"])

        self.assertEqual(fetch_naver_leading_sectors(opener=_opener_for({})), [])
        self.assertEqual(
            fetch_naver_leading_sectors(
                opener=_opener_for({"groups": [{"name": "하락", "changeRate": "-1.0"}]})
            ),
            [],
        )

        def broken(*_args, **_kwargs):
            raise OSError("offline")

        self.assertEqual(fetch_naver_leading_sectors(opener=broken), [])

    def test_economic_event_labels(self):
        fomc = self.calendar.get_economic_events(date(2026, 1, 29))
        csat = self.calendar.get_economic_events(date(2026, 11, 19))
        self.assertTrue(any("FOMC" in label for label in fomc))
        self.assertTrue(any("대학수학능력시험" in label for label in csat))
        self.assertEqual(self.calendar.get_economic_events(date(2026, 1, 30)), [])

    def test_2027_kr_and_us_holidays(self):
        for d in (date(2027, 1, 1), date(2027, 5, 3), date(2027, 7, 19), date(2027, 12, 31),
                  date(2027, 2, 9), date(2027, 9, 15), date(2027, 10, 4), date(2027, 10, 11),
                  date(2027, 12, 27)):
            self.assertFalse(self.calendar.is_trading_day("KR", d), d)
        self.assertTrue(self.calendar.is_trading_day("KR", date(2027, 1, 4)))
        self.assertTrue(self.calendar.is_trading_day("KR", date(2027, 6, 7)))  # 현충일(일) 대체공휴일 없음
        for d in (date(2027, 3, 26), date(2027, 7, 5), date(2027, 11, 25), date(2027, 12, 24)):
            self.assertFalse(self.calendar.is_trading_day("US", d), d)
        self.assertTrue(self.calendar.is_trading_day("US", date(2027, 11, 26)))

    def test_2027_new_year_opening_and_csat_sessions(self):
        ny = date(2027, 1, 4)
        self.assertEqual(self.calendar.get_kr_session_window(ny), (time(10, 0), time(15, 30)))
        self.assertFalse(self.calendar.get_session_info("KR", datetime.combine(ny, time(9, 30), tzinfo=KST)).is_open)
        self.assertTrue(self.calendar.get_session_info("KR", datetime.combine(ny, time(10, 5), tzinfo=KST)).is_open)
        self.assertIn("증시 개장식", self.calendar.get_session_notice(ny))

        csat = date(2027, 11, 18)
        self.assertEqual(self.calendar.get_kr_session_window(csat), (time(10, 0), time(16, 30)))
        self.assertTrue(self.calendar.get_session_info("KR", datetime.combine(csat, time(16, 25), tzinfo=KST)).is_open)
        self.assertFalse(self.calendar.get_session_info("KR", datetime.combine(csat, time(9, 30), tzinfo=KST)).is_open)
        self.assertEqual(
            self.calendar.get_regular_briefing_window("closing", csat),
            (time(16, 40), time(16, 55), time(19, 0)),
        )
        self.assertFalse(self.calendar.should_run_regular_briefing("closing", datetime(2027, 11, 18, 15, 42, tzinfo=KST)))
        self.assertTrue(self.calendar.should_run_regular_briefing("closing", datetime(2027, 11, 18, 16, 42, tzinfo=KST)))
        self.assertIn("대학수학능력시험일", self.calendar.get_session_notice(csat))

    def test_2027_economic_events_and_backward_compat(self):
        from market_brief.calendar_manager import ECONOMIC_EVENTS, ECONOMIC_EVENTS_2026, ECONOMIC_EVENTS_2027

        for d in (date(2027, 3, 11), date(2027, 6, 10), date(2027, 9, 9), date(2027, 12, 9)):
            self.assertTrue(any("동시 만기일" in e for e in self.calendar.get_economic_events(d)), d)
        self.assertTrue(any("대학수학능력시험" in e for e in self.calendar.get_economic_events(date(2027, 11, 18))))
        self.assertEqual(self.calendar.get_economic_events(date(2027, 3, 12)), [])
        # 2027 FOMC & BOK MPC schedules
        self.assertTrue(any("FOMC" in label for label in self.calendar.get_economic_events(date(2027, 1, 28))))
        self.assertTrue(any("한국은행" in label for label in self.calendar.get_economic_events(date(2027, 1, 14))))
        self.assertTrue(any("한국은행" in label for label in self.calendar.get_economic_events(date(2027, 11, 25))))
        # Combined same-day events (FOMC + witching on 2027-06-10; FOMC + CSAT on 2027-11-18)
        jun10 = self.calendar.get_economic_events(date(2027, 6, 10))
        self.assertTrue(any("FOMC" in label for label in jun10) and any("만기일" in label for label in jun10))
        nov18 = self.calendar.get_economic_events(date(2027, 11, 18))
        self.assertTrue(any("FOMC" in label for label in nov18) and any("대학수학능력시험" in label for label in nov18))
        self.assertIn(date(2026, 1, 29), ECONOMIC_EVENTS_2026)
        self.assertNotIn(date(2027, 3, 11), ECONOMIC_EVENTS_2026)
        self.assertEqual(set(ECONOMIC_EVENTS), set(ECONOMIC_EVENTS_2026) | set(ECONOMIC_EVENTS_2027))

    def _web_briefing(self, kind, **extras):
        return Briefing(
            kind=kind,
            headline="테스트 헤드라인",
            as_of="2027-11-18 16:42 KST",
            assets=(),
            report_url="https://example.com/r",
            one_line_summary="요약",
            **extras,
        )

    def test_web_report_renders_session_notice_and_morning_events(self):
        from market_brief.web_report import HTMLReportRenderer

        evil = '<script>alert("x")</script> & "q"'
        doc = HTMLReportRenderer().render(
            self._web_briefing(
                "morning",
                session_notice="⏰ 수능일 " + evil,
                economic_events=("⚡ 국내 선물·옵션 동시 만기일", evil),
                investor_trend=InvestorTrend(personal="+1억"),
                leading_sectors=(LeadingSector("반도체", "+4.20%"),),
            ),
            [],
        )
        self.assertIn('class="session-notice"', doc)
        self.assertIn("⏰ 수능일", doc)
        self.assertIn("오늘의 주요 경제 일정", doc)
        self.assertIn("⚡ 국내 선물·옵션 동시 만기일", doc)
        self.assertNotIn("<script>alert", doc)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &quot;q&quot;", doc)
        # closing-only card is not rendered on morning
        self.assertNotIn("수급 &amp; 주도 업종", doc)
        self.assertNotIn('class="flow-grid"', doc)

    def test_web_report_renders_closing_investor_and_sectors(self):
        from market_brief.web_report import HTMLReportRenderer

        renderer = HTMLReportRenderer()
        doc = renderer.render(
            self._web_briefing(
                "closing",
                economic_events=("⚡ 이벤트",),
                investor_trend=InvestorTrend(personal="-12,345억", foreign="+8,765억",
                                             institutional='<b>"x"&</b>', bizdate="20271118"),
                leading_sectors=(LeadingSector("반도체", "+4.20%"), LeadingSector('<i>"a"&b</i>', "+1.00%")),
            ),
            [],
        )
        self.assertIn("코스피 투자자별 순매수", doc)
        self.assertIn("-12,345억", doc)
        self.assertIn("+8,765억", doc)
        self.assertIn("20271118", doc)
        self.assertIn("&lt;b&gt;&quot;x&quot;&amp;&lt;/b&gt;", doc)
        self.assertIn("주도 업종", doc)
        self.assertIn("반도체", doc)
        self.assertIn("+4.20%", doc)
        self.assertIn("&lt;i&gt;&quot;a&quot;&amp;b&lt;/i&gt;", doc)
        self.assertNotIn('<i>"a"', doc)
        self.assertNotIn("오늘의 주요 경제 일정", doc)  # morning-only card
        self.assertNotIn('class="session-notice"', doc)  # empty notice -> no banner
        # 360px safety CSS present
        self.assertIn("overflow-wrap: anywhere", doc)
        self.assertIn(".flow-grid { grid-template-columns: minmax(0, 1fr); }", doc)

        # sectors only (no investor trend) still renders the card; nothing at all -> no card
        only_sectors = renderer.render(
            self._web_briefing("closing", leading_sectors=(LeadingSector("자동차", "+3.30%"),)), []
        )
        self.assertIn("자동차", only_sectors)
        self.assertNotIn('class="flow-grid"', only_sectors)
        bare = renderer.render(self._web_briefing("closing"), [])
        self.assertNotIn('class="extra-card"', bare)
        self.assertNotIn('class="extras-section"', bare)

    # ------------------------------------------------------------------
    # latest.html stale repair + atomic alias writer
    # ------------------------------------------------------------------
    @staticmethod
    def _report_html(as_of: str) -> str:
        return (f'<html><span class="curr-date">📅 {as_of[:10]}</span>'
                f'<div class="as-of">기준: {as_of} KST (전 지표 종가 기준)</div></html>')

    def test_sync_latest_brief_report_cases(self):
        import tempfile
        from pathlib import Path
        from market_brief.web_report import sync_latest_brief_report

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # no candidates -> None, latest untouched/absent
            self.assertIsNone(sync_latest_brief_report(d))
            self.assertFalse((d / "latest.html").exists())
            (d / "latest.html").write_text("KEEP", encoding="utf-8")
            (d / "urgent_KR_KOSPI_2026-12-04.html").write_text("x", encoding="utf-8")
            self.assertIsNone(sync_latest_brief_report(d))
            self.assertEqual((d / "latest.html").read_text(encoding="utf-8"), "KEEP")
            (d / "latest.html").unlink()

            # missing latest.html -> created from newest candidate
            (d / "briefing_20261109_0750_morning.html").write_text(
                self._report_html("2026-11-09 07:50"), encoding="utf-8")
            (d / "briefing_20261204_0750_morning.html").write_text(
                self._report_html("2026-12-04 07:50"), encoding="utf-8")
            self.assertEqual(sync_latest_brief_report(d), d / "latest.html")
            self.assertIn("2026-12-04 07:50", (d / "latest.html").read_text(encoding="utf-8"))
            # already up to date -> None
            self.assertIsNone(sync_latest_brief_report(d))

            # stale 2026-11-09 latest.html -> refreshed
            (d / "latest.html").write_text(self._report_html("2026-11-09 07:50"), encoding="utf-8")
            self.assertEqual(sync_latest_brief_report(d), d / "latest.html")
            self.assertIn("2026-12-04 07:50", (d / "latest.html").read_text(encoding="utf-8"))

            # same-day newer closing report (0750 -> 1540)
            (d / "briefing_20261204_1540_closing.html").write_text(
                self._report_html("2026-12-04 15:40"), encoding="utf-8")
            self.assertEqual(sync_latest_brief_report(d), d / "latest.html")
            self.assertIn("2026-12-04 15:40", (d / "latest.html").read_text(encoding="utf-8"))
            self.assertIsNone(sync_latest_brief_report(d))

            # malformed latest.html -> rewritten
            (d / "latest.html").write_text("<html>garbage</html>", encoding="utf-8")
            self.assertEqual(sync_latest_brief_report(d), d / "latest.html")
            self.assertIn("2026-12-04 15:40", (d / "latest.html").read_text(encoding="utf-8"))

            # curr-date-only fallback (hhmm=0000) is older than a same-day 07:50 candidate
            (d / "latest.html").write_text('<span class="curr-date">📅 2026-12-04</span>', encoding="utf-8")
            self.assertEqual(sync_latest_brief_report(d), d / "latest.html")

            # newer latest.html (e.g. later manual/urgent alias) is never downgraded
            (d / "latest.html").write_text(self._report_html("2026-12-05 07:50"), encoding="utf-8")
            self.assertIsNone(sync_latest_brief_report(d))
            self.assertIn("2026-12-05 07:50", (d / "latest.html").read_text(encoding="utf-8"))
            self.assertEqual([p.name for p in d.iterdir() if p.name.endswith(".tmp")], [])

    def test_atomic_write_preserves_target_on_error(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from market_brief import web_report
        from market_brief.web_report import atomic_write_text, sync_latest_brief_report

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            target = d / "latest.html"
            atomic_write_text(target, "OLD")
            self.assertEqual(target.read_text(encoding="utf-8"), "OLD")
            with mock.patch.object(web_report.os, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    atomic_write_text(target, "NEW")
            self.assertEqual(target.read_text(encoding="utf-8"), "OLD")
            self.assertEqual([p.name for p in d.iterdir()], ["latest.html"])

            # unreadable candidate -> None, latest untouched
            (d / "briefing_20261204_1540_closing.html").write_bytes(b"\xff\xfe\xfa invalid utf8")
            self.assertIsNone(sync_latest_brief_report(d))
            self.assertEqual(target.read_text(encoding="utf-8"), "OLD")

    def test_pipeline_aliases_written_atomically(self):
        import tempfile
        from pathlib import Path
        from market_brief.pipeline import MarketBriefingPipeline

        with tempfile.TemporaryDirectory() as tmp:
            pipe = MarketBriefingPipeline(provider=None, gateway=None, report_dir=tmp,
                                          quote_store=object(), alert_store=object())
            path = pipe._save_report_with_latest_aliases(
                self._web_briefing("closing"), self._full_quotes(), None, "briefing_20271118_1642_closing")
            d = Path(tmp)
            body = path.read_text(encoding="utf-8")
            self.assertEqual((d / "latest.html").read_text(encoding="utf-8"), body)
            self.assertEqual((d / "index.html").read_text(encoding="utf-8"), body)
            self.assertEqual([p.name for p in d.iterdir() if p.name.endswith(".tmp")], [])

    # ------------------------------------------------------------------
    # Inline SVG charts & diagrams
    # ------------------------------------------------------------------
    @staticmethod
    def _quote(symbol, value, prev, unit="INDEX", asset_class="KR_EQUITY", market="KR"):
        from market_brief.market_data.models import Quote

        return Quote(
            symbol=symbol, asset_class=asset_class, market=market, session="REGULAR",
            trade_date=date(2027, 11, 18), as_of=datetime(2027, 11, 18, 16, 40, tzinfo=KST),
            value=Decimal(str(value)), previous_close=None if prev is None else Decimal(str(prev)),
            unit=unit, source="test",
        )

    def _full_quotes(self):
        q = self._quote
        return [
            q("KOSPI", 2600, 2574.26), q("KOSDAQ", 850, 860), q("KOSPI200", 350, 347),
            q("SP500", 5000, 4950, asset_class="US_EQUITY", market="US"),
            q("NASDAQ_COMPOSITE", 16000, 15800, asset_class="US_EQUITY", market="US"),
            q("USDKRW", 1380, 1385, unit="FX", asset_class="ALTERNATIVE", market="GLOBAL"),
            q("WTI", 78, 80, unit="PRICE", asset_class="ALTERNATIVE", market="GLOBAL"),
            q("GOLD", 2300, 2290, unit="PRICE", asset_class="ALTERNATIVE", market="GLOBAL"),
            q("KR3Y", "3.250", "3.240", unit="PERCENT_YIELD", asset_class="KR_BOND"),
            q("KR10Y", "3.100", "3.120", unit="PERCENT_YIELD", asset_class="KR_BOND"),
            q("US2Y", "4.300", "4.310", unit="PERCENT_YIELD", asset_class="US_BOND", market="US"),
            q("US10Y", "4.500", "4.480", unit="PERCENT_YIELD", asset_class="US_BOND", market="US"),
        ]

    def test_web_report_renders_svg_charts_for_full_quote_set(self):
        from market_brief.web_report import HTMLReportRenderer

        doc = HTMLReportRenderer().render(
            self._web_briefing(
                "closing",
                investor_trend=InvestorTrend(personal="-12,345억", foreign="+8,765억", institutional="+3,580억"),
                leading_sectors=(LeadingSector("반도체", "+4.20%"), LeadingSector("자동차", "+2.10%")),
            ),
            self._full_quotes(),
        )
        # sentiment gauge: eq_avg=(1.0+1.0101+1.2658)/3≈1.0920, usdkrw≈-0.3610 -> score≈+1.45 Risk-On
        self.assertIn("시장 심리 스펙트럼", doc)
        self.assertIn("+1.45%p", doc)
        self.assertIn("위험선호 Risk-On", doc)
        # diverging return chart
        self.assertIn("주요 자산 등락률 비교", doc)
        self.assertIn("+1.00%", doc)
        self.assertIn("-1.16%", doc)  # KOSDAQ 850/860
        self.assertIn("-2.50%", doc)  # WTI 78/80
        self.assertIn('class="svg-down"', doc)
        self.assertIn('class="svg-up"', doc)
        # yield curve slope diagrams (KR inverted, US normal)
        self.assertIn("수익률 곡선 기울기", doc)
        self.assertIn("🔴 역전 -15.0bp", doc)
        self.assertIn("🟢 정상 우상향 +20.0bp", doc)
        self.assertIn("3.250%", doc)
        self.assertIn("4.500%", doc)
        self.assertIn('class="yc-line yc-alert"', doc)
        self.assertIn('class="yc-line yc-ok"', doc)
        # investor flow & sector bars
        self.assertEqual(doc.count('class="flow-bar"'), 3)
        self.assertIn('class="flow-fill down" style="right: 50%; width: 50.0%;"', doc)
        self.assertIn('class="flow-fill up"', doc)
        self.assertEqual(doc.count('class="sector-bar"'), 2)
        self.assertIn('style="width: 100.0%;"', doc)
        self.assertIn('style="width: 50.0%;"', doc)
        # svg responsiveness + existing contracts
        self.assertIn('viewBox="0 0 320', doc)
        self.assertIn('width="100%"', doc)
        three = HTMLReportRenderer().render(
            self._web_briefing("closing", three_line_summary=("a", "b", "c")), self._full_quotes())
        self.assertIn('id="summaryList"', three)
        self.assertIn("function toggleTheme()", doc)
        self.assertIn("function copySummary()", doc)
        self.assertIn('class="curr-date"', doc)
        self.assertIn('class="as-of"', doc)
        self.assertIn("--up-color", doc)

    def test_web_report_partial_quotes_omit_gauge_and_missing_curve(self):
        from market_brief.web_report import HTMLReportRenderer

        renderer = HTMLReportRenderer()
        partial = [q for q in self._full_quotes() if q.symbol not in {"USDKRW", "US2Y", "KR3Y"}]
        doc = renderer.render(self._web_briefing("closing"), partial)
        self.assertNotIn("시장 심리 스펙트럼", doc)
        self.assertIn("주요 자산 등락률 비교", doc)
        self.assertNotIn("수익률 곡선 기울기", doc)

        # change_pct None (no previous_close) counts as missing
        no_prev = [self._quote("KOSPI", 2600, None)] + [
            q for q in self._full_quotes() if q.symbol != "KOSPI"]
        self.assertNotIn("시장 심리 스펙트럼", renderer.render(self._web_briefing("closing"), no_prev))

        # only US curve pair present
        us_only = [q for q in self._full_quotes() if q.symbol in {"US2Y", "US10Y"}]
        doc = renderer.render(self._web_briefing("closing"), us_only)
        self.assertIn("수익률 곡선 기울기", doc)
        self.assertIn("미국채 2Y", doc)
        self.assertNotIn("국고채 3Y", doc)
        self.assertNotIn("주요 자산 등락률 비교", doc)  # < 2 valid pct quotes

        empty = renderer.render(self._web_briefing("closing"), [])
        self.assertNotIn('class="charts-section"', empty)
        self.assertNotIn("<svg", empty)

    def test_web_report_hostile_extras_escaped_without_bars(self):
        from market_brief.web_report import HTMLReportRenderer, _parse_numeric_value

        self.assertEqual(_parse_numeric_value(" +8,765억 "), 8765.0)
        self.assertEqual(_parse_numeric_value("-12,345억"), -12345.0)
        self.assertEqual(_parse_numeric_value("+4.20%"), 4.2)
        for bad in ("", None, "—", "NaN", "inf", '<b>"x"&</b>', "1e999999", "12억원x"):
            self.assertIsNone(_parse_numeric_value(bad), bad)

        doc = HTMLReportRenderer().render(
            self._web_briefing(
                "closing",
                investor_trend=InvestorTrend(personal='<script>"p"</script>', foreign="N/A",
                                             institutional='<img src=x onerror=1>'),
                leading_sectors=(LeadingSector('<svg onload=1>', '<b>"bad"</b>'), LeadingSector("은행", "-1.00%")),
            ),
            [],
        )
        self.assertNotIn('class="flow-bar"', doc)
        self.assertNotIn('class="sector-bar"', doc)
        self.assertNotIn("<script>\"p\"", doc)
        self.assertNotIn("<img src=x", doc)
        self.assertNotIn("<svg onload", doc)
        self.assertIn("&lt;script&gt;&quot;p&quot;&lt;/script&gt;", doc)
        self.assertIn("&lt;svg onload=1&gt;", doc)
        self.assertIn("&lt;b&gt;&quot;bad&quot;&lt;/b&gt;", doc)

    def test_web_report_is_self_contained_and_touch_safe(self):
        import re as _re
        from market_brief.web_report import HTMLReportRenderer

        doc = HTMLReportRenderer().render(
            self._web_briefing("closing", investor_trend=InvestorTrend(personal="+1억")),
            self._full_quotes(),
        )
        self.assertIsNone(_re.search(r"<script[^>]*\bsrc\s*=", doc, _re.I))
        self.assertIsNone(_re.search(r"<img[^>]*\bsrc\s*=", doc, _re.I))
        self.assertIsNone(_re.search(r"<link[^>]*\bhref\s*=", doc, _re.I))
        self.assertIsNone(_re.search(r"https?://", doc))
        self.assertIsNone(_re.search(r"cdn", doc, _re.I))
        self.assertIn("min-height: 44px", doc)
        self.assertIn("min-width: 44px", doc)
        self.assertIn("overflow-x: hidden", doc)
        self.assertIn(".svg-wrap {", doc)
        self.assertIn("max-width: 100%", doc)

    def test_telegram_html_guard_with_long_content(self):
        assets = tuple(
            AssetSummary(
                "국내주식",
                "매우 긴 지표 이름 " + "지표" * 20,
                "+1.23%",
                "상승",
                value=Decimal("1234.56"),
                diff=Decimal("12.34"),
                unit="INDEX",
            )
            for _ in range(12)
        )
        long_news = tuple(
            NewsItem(
                title="긴 뉴스 제목 " + "제목" * 500,
                summary="긴 뉴스 요약 " + "요약" * 500,
                source="출처" * 100,
                url="https://example.com/news/1",
                published_at="2026-11-19T16:40:00+09:00",
            )
            for _ in range(5)
        )
        briefing = Briefing(
            kind="closing",
            headline="긴 헤드라인 " + "헤드라인" * 500,
            as_of="2026-11-19 16:42 KST",
            assets=assets,
            report_url="https://example.com/reports/closing",
            one_line_summary="긴 요약 " + "요약" * 1000,
            news=long_news,
        )
        rendered = format_telegram_html(briefing)
        self.assertLessEqual(telegram_visible_len(rendered), 1800)
        self.assertLessEqual(len(rendered), 3500)


def _live_quote(symbol="KOSPI", value="2701.23", prev="2690.00", trade=date(2026, 12, 11)):
    from market_brief.market_data.models import Quote

    return Quote(
        symbol=symbol,
        asset_class="KR_EQUITY",
        market="KR",
        session="REGULAR",
        trade_date=trade,
        as_of=datetime(trade.year, trade.month, trade.day, 15, 30, tzinfo=ZoneInfo("Asia/Seoul")),
        value=Decimal(value),
        previous_close=Decimal(prev),
        unit="INDEX",
        source="NAVER:TEST",
        is_final=True,
    )


_EMPTY_EXTRAS = {"investor_trend": None, "leading_sectors": [], "economic_events": [], "session_notice": ""}


class BriefLiveModeTests(unittest.TestCase):
    """[DATA-01] brief_bot live views: SSOT live switch, no silent fixture fallback, accurate as-of label."""

    def setUp(self):
        from market_brief.briefing_service import clear_briefing_cache

        clear_briefing_cache()

    def _live_patches(self, provider_fetch):
        from unittest.mock import MagicMock, patch

        provider = MagicMock()
        provider.return_value.fetch.side_effect = provider_fetch
        return (
            patch.dict("os.environ", {"BRIEF_LIVE_ON_START": "1"}),
            patch("market_brief.market_data.NaverFinanceProvider", provider),
            patch("market_brief.market_data.naver_provider.fetch_naver_market_news", MagicMock(return_value=[])),
            patch("market_brief.report_engine.collect_briefing_extras", MagicMock(return_value=dict(_EMPTY_EXTRAS))),
        )

    def _router_and_bot(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from market_brief.multi_bot_manager import MultiBotInteractionRouter

        router = MultiBotInteractionRouter(MagicMock())
        bot = SimpleNamespace(bot_id="brief_bot", icon_emoji="📊", name="시황", description="d")
        return router, bot

    def test_brief_live_enabled_ssot(self):
        import os
        import sys
        from unittest.mock import patch

        from market_brief.report_engine import brief_live_enabled

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BRIEF_LIVE_ON_START", None)
            # Running under unittest/pytest -> offline by default.
            self.assertFalse(brief_live_enabled())
            os.environ["BRIEF_LIVE_ON_START"] = "1"
            self.assertTrue(brief_live_enabled())
            os.environ["BRIEF_LIVE_ON_START"] = "0"
            self.assertFalse(brief_live_enabled())

        with patch.dict(os.environ, {"TESTING": "1"}, clear=False):
            os.environ.pop("BRIEF_LIVE_ON_START", None)
            self.assertFalse(brief_live_enabled())

        # Clean production environment -> live by default.
        with patch.dict(os.environ, {}, clear=False), patch.dict(sys.modules, {}, clear=False):
            for key in ("BRIEF_LIVE_ON_START", "PYTEST_CURRENT_TEST", "TESTING"):
                os.environ.pop(key, None)
            sys.modules.pop("unittest", None)
            self.assertTrue(brief_live_enabled())
        self.assertIn("unittest", sys.modules)

    def test_format_brief_as_of_label_same_day_vs_prior_trade_date(self):
        from market_brief.report_engine import format_brief_as_of_label

        kst = ZoneInfo("Asia/Seoul")
        same_day = datetime(2026, 12, 11, 10, 5, tzinfo=kst)
        self.assertEqual(format_brief_as_of_label([_live_quote()], same_day), "2026-12-11 10:05 KST")
        weekend = datetime(2026, 12, 13, 9, 30, tzinfo=kst)
        self.assertEqual(
            format_brief_as_of_label([_live_quote(), _live_quote("KOSDAQ", trade=date(2026, 12, 10))], weekend),
            "조회 2026-12-13 09:30 KST · 시세 기준일 2026-12-11",
        )
        self.assertEqual(format_brief_as_of_label([], weekend), "2026-12-13 09:30 KST")

    def test_live_service_and_router_use_naver_not_fixture(self):
        from contextlib import ExitStack

        from market_brief.briefing_service import generate_bot_briefing

        with ExitStack() as stack:
            for p in self._live_patches(lambda symbols: [_live_quote()]):
                stack.enter_context(p)
            result = generate_bot_briefing("brief_bot", preset="morning")
            router, bot = self._router_and_bot()
            routed = router._build_target_briefing(bot, refresh=True)

        for blob in (result["title"] + result["content_html"], routed["html"]):
            self.assertNotIn("3025.50", blob)
            self.assertNotIn("3,025.50", blob)
            self.assertNotIn("10/13", blob)
            self.assertRegex(blob, r"2,?701\.23")
        self.assertIn("시세 기준일 2026-12-11", result["title"])
        self.assertLessEqual(telegram_visible_len(routed["html"]), 1800)
        self.assertLessEqual(len(routed["html"]), 3500)

    def test_live_empty_or_failing_provider_never_shows_fixture(self):
        from contextlib import ExitStack

        from market_brief.briefing_service import generate_bot_briefing

        def _raise(symbols):
            raise ConnectionError("naver down")

        for fetch in (lambda symbols: [], _raise):
            with self.subTest(fetch=fetch), ExitStack() as stack:
                for p in self._live_patches(fetch):
                    stack.enter_context(p)
                result = generate_bot_briefing("brief_bot", preset="closing")
                router, bot = self._router_and_bot()
                routed = router._build_target_briefing(bot, refresh=True)

            for blob in (result["title"] + result["content_html"], routed["html"]):
                self.assertNotIn("3025.50", blob)
                self.assertNotIn("3,025.50", blob)
                self.assertNotIn("10/13", blob)
            self.assertIn("데이터 수집 중 오류", result["content_html"])
            self.assertLessEqual(telegram_visible_len(routed["html"]), 1800)
            self.assertLessEqual(len(routed["html"]), 3500)

    def test_offline_default_uses_fixture_without_network(self):
        import os
        from unittest.mock import MagicMock, patch

        from market_brief.briefing_service import generate_bot_briefing

        naver = MagicMock(side_effect=AssertionError("network provider must not be used offline"))
        with patch.dict(os.environ, {}, clear=False), patch("market_brief.market_data.NaverFinanceProvider", naver):
            os.environ.pop("BRIEF_LIVE_ON_START", None)
            result = generate_bot_briefing("brief_bot", preset="morning")
        naver.assert_not_called()
        self.assertNotIn("데이터 수집 중 오류", result["content_html"])


if __name__ == "__main__":
    unittest.main()
