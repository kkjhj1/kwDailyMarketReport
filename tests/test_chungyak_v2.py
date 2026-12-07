"""Chungyak V2: 주소 해석 · 실거래가(매매/전월세) · LH 보완 수집 · Admin read-only · Telegram/web 표시."""
from __future__ import annotations

import contextlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from chungyak_brief.address_resolver import LAWD_TABLE_VERSION, resolve_address
from chungyak_brief.channels.telegram import (
    callback_ok,
    measure_message,
    render_lh_sources_block,
    render_market_block,
    within_limits,
)
from chungyak_brief.collector import ChungyakCollector, MdlSummary, build_mdl_index, sample_notices
from chungyak_brief.interactive_bot import ChungyakInteractiveBot
from chungyak_brief.lh_collector import (
    LhCollector,
    classify_program_type,
    parse_lh_payload,
    sample_lh_payload,
)
from chungyak_brief.market_data import (
    MarketApiError,
    MarketDataService,
    MarketStats,
    cache_ttl,
    compute_stats,
    format_manwon,
    freshness_label,
    median,
    parse_rtms_xml,
    sample_fetch_xml,
    window_months,
)
from chungyak_brief.models import ChannelType, ChungyakNotice, NoticeType
from chungyak_brief.storage.db import SCHEMA_SQL, ChungyakDatabase

ROOT = Path(__file__).resolve().parents[1]
KST_TODAY = date(2026, 12, 6)
NOW = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
XSS = '<script>alert("x")</script>&'


def _xml(items: str, code: str = "000", total: int | None = None) -> str:
    n = items.count("<item>") if total is None else total
    return (f"<response><header><resultCode>{code}</resultCode><resultMsg>OK</resultMsg></header>"
            f"<body><items>{items}</items><numOfRows>1000</numOfRows><pageNo>1</pageNo>"
            f"<totalCount>{n}</totalCount></body></response>")


def _trade(day: int, amount: str, area: str = "84.9", *, ym: str = "202612", apt: str = "A", extra: str = "") -> str:
    return (f"<item><aptNm>{apt}</aptNm><umdNm>상암동</umdNm><jibun>1</jibun><floor>{day}</floor>"
            f"<excluUseAr>{area}</excluUseAr><dealYear>{ym[:4]}</dealYear><dealMonth>{int(ym[4:])}</dealMonth>"
            f"<dealDay>{day}</dealDay><dealAmount>{amount}</dealAmount>{extra}</item>")


def _rent(day: int, deposit: str, monthly: str = "0", area: str = "84.9", *, ym: str = "202612") -> str:
    return (f"<item><aptNm>A</aptNm><umdNm>상암동</umdNm><jibun>1</jibun><floor>{day}</floor>"
            f"<excluUseAr>{area}</excluUseAr><dealYear>{ym[:4]}</dealYear><dealMonth>{int(ym[4:])}</dealMonth>"
            f"<dealDay>{day}</dealDay><deposit>{deposit}</deposit><monthlyRent>{monthly}</monthlyRent></item>")


class _FakeFetch:
    """Records calls; returns per-call (status, xml) from a callable."""

    def __init__(self, responder=None):
        self.calls: list[tuple[str, dict]] = []
        self.responder = responder or sample_fetch_xml

    def __call__(self, endpoint, params):
        self.calls.append((endpoint, dict(params)))
        return self.responder(endpoint, params)


# =========================================================================================================
# 주소 해석
# =========================================================================================================
class AddressResolverTests(unittest.TestCase):
    def test_special_city_sub_gu(self):
        r = resolve_address("경기도 수원시 영통구 이의동 1")
        self.assertEqual((r.status, r.lawd_cd, r.bjdong_name), ("EXACT", "41117", "이의동"))
        r = resolve_address("충청남도 천안시 서북구 불당로 10")
        self.assertEqual((r.status, r.lawd_cd, r.bjdong_name), ("SIGUNGU_ONLY", "44133", None))
        r = resolve_address("경기도 수원시영통구 매탄동")  # glued city+gu
        self.assertEqual((r.status, r.lawd_cd), ("EXACT", "41117"))
        r = resolve_address("경상남도 창원시 의창구 중동")
        self.assertEqual(r.lawd_cd, "48121")

    def test_road_address_is_sigungu_only(self):
        r = resolve_address("경기도 시흥시 장현천로155")
        self.assertEqual((r.status, r.lawd_cd, r.bjdong_name), ("SIGUNGU_ONLY", "41390", None))
        self.assertTrue(r.is_resolved)
        r = resolve_address("서울특별시 마포구 상암동 1-1")
        self.assertEqual((r.status, r.lawd_cd, r.bjdong_name), ("EXACT", "11440", "상암동"))

    def test_ambiguous_and_unknown_fail_closed(self):
        self.assertEqual(resolve_address("중구 을지로 1").status, "AMBIGUOUS")  # no sido -> multiple 중구
        self.assertEqual(resolve_address("서울특별시 중구 을지로 1").lawd_cd, "11140")  # sido disambiguates
        self.assertEqual(resolve_address("경기도 수원시 매탄동").status, "AMBIGUOUS")  # 시 without its 구
        self.assertEqual(resolve_address("경기도 화성시 동탄구 오산동").status, "AMBIGUOUS")  # unverified new 구
        self.assertEqual(resolve_address("").status, "UNKNOWN")
        self.assertEqual(resolve_address("어딘가 모르는 주소").status, "UNKNOWN")
        self.assertEqual(resolve_address("인천광역시 영종구 운서동").status, "UNKNOWN")  # unverified 2026 개편
        for r in (resolve_address("중구 을지로 1"), resolve_address("")):
            self.assertFalse(r.is_resolved)
            self.assertIsNone(r.lawd_cd)

    def test_region_hint_and_sejong(self):
        self.assertEqual(resolve_address("마포구 상암동", region_sido="서울").lawd_cd, "11440")
        r = resolve_address("세종특별자치시 반곡동 1")
        self.assertEqual((r.status, r.lawd_cd), ("EXACT", "36110"))
        self.assertEqual(r.table_version, LAWD_TABLE_VERSION)


# =========================================================================================================
# 실거래 XML 파싱 · Decimal 통계
# =========================================================================================================
class RtmsParserTests(unittest.TestCase):
    def test_result_code_and_protocol_errors(self):
        recs, total = parse_rtms_xml(_xml(_trade(1, "82,500")), "TRADE", as_of=KST_TODAY)
        self.assertEqual((len(recs), total, recs[0].amount_manwon), (1, 1, Decimal("82500")))
        parse_rtms_xml(_xml("", code="00"), "TRADE")  # 00 also OK
        for bad, code in (
            (_xml(_trade(1, "1"), code="03"), "RESULT_03"),
            ("", "EMPTY_BODY"),
            ("<response><header>", "XML_PARSE_ERROR"),
            ('<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x "y">]><response/>', "XML_DTD_REJECTED"),
            ("<OpenAPI_ServiceResponse><cmmMsgHeader><returnReasonCode>22</returnReasonCode></cmmMsgHeader>"
             "</OpenAPI_ServiceResponse>", "API_22"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(MarketApiError) as ctx:
                    parse_rtms_xml(bad, "TRADE")
                self.assertEqual(ctx.exception.code, code)

    def test_error_is_not_zero_trades(self):
        recs, total = parse_rtms_xml(_xml(""), "TRADE")
        self.assertEqual((recs, total), ([], 0))  # 정상 0건
        with self.assertRaises(MarketApiError):
            parse_rtms_xml(_xml("", code="99"), "TRADE")  # API 오류는 0건이 아님

    def test_drops_cancelled_future_invalid_and_duplicates(self):
        items = "".join([
            _trade(1, "90,000"),
            _trade(1, "90,000"),  # exact duplicate source row
            _trade(2, "0"),
            _trade(3, "-5"),
            _trade(4, "NaN"),
            _trade(5, "abc"),
            _trade(6, "95,000", extra="<cdealType>O</cdealType>"),
            _trade(7, "96,000", extra="<cdealDay>26.12.05</cdealDay>"),
            _trade(30, "99,000"),  # future vs as_of 12-06
            _trade(8, "91,000", area="0"),
        ])
        recs, _ = parse_rtms_xml(_xml(items), "TRADE", as_of=KST_TODAY)
        self.assertEqual([r.amount_manwon for r in recs], [Decimal("90000")])
        rents, _ = parse_rtms_xml(_xml(_rent(1, "50,000") + _rent(2, "0", "0") + _rent(3, "1,000", "-1")
                                       + _rent(4, "0", "80")), "RENT", as_of=KST_TODAY)
        self.assertEqual([(r.deposit_manwon, r.monthly_rent_manwon, r.is_jeonse) for r in rents],
                         [(Decimal("50000"), Decimal("0"), True), (Decimal("0"), Decimal("80"), False)])

    def test_decimal_median_and_format(self):
        self.assertIsNone(median([]))
        self.assertEqual(median([Decimal("3"), Decimal("1"), Decimal("2")]), Decimal("2"))
        self.assertEqual(median([Decimal("1"), Decimal("2"), Decimal("4"), Decimal("3")]), Decimal("2.5"))
        self.assertEqual(median([Decimal("0.1"), Decimal("0.2")]), Decimal("0.15"))  # exact, no float drift
        self.assertEqual(format_manwon(Decimal("82500")), "8억 2,500만")
        self.assertEqual(format_manwon(Decimal("9800")), "9,800만")
        self.assertEqual(format_manwon(Decimal("120000")), "12억")
        self.assertEqual(format_manwon(None), "")
        self.assertEqual(window_months(date(2026, 1, 15), 3), ["202601", "202512", "202511"])

    def test_no_float_in_v2_modules(self):
        for rel in ("chungyak_brief/market_data.py", "chungyak_brief/address_resolver.py",
                    "chungyak_brief/lh_collector.py"):
            with self.subTest(rel=rel):
                self.assertNotIn("float(", (ROOT / rel).read_text(encoding="utf-8"))


class MarketStatsTests(unittest.TestCase):
    def _stats(self, basis="EXCLUSIVE_M2", lo=Decimal("84"), hi=Decimal("85"), match=None):
        from chungyak_brief.market_data import area_match_status

        return MarketStats(source_key="K", window_months=3, as_of_kst="2026-12-06", resolution_status="EXACT",
                           lawd_cd="11440", area_basis=basis, area_min_m2=lo, area_max_m2=hi,
                           area_match_status=match or area_match_status(basis, lo, hi), freshness="FRESH")

    def _records(self, n_trade=3, n_jeonse=3):
        t, _ = parse_rtms_xml(_xml("".join(_trade(i + 1, str(90000 + i * 1000)) for i in range(n_trade))
                                   + _trade(5, "50,000", area="59.9")), "TRADE", as_of=KST_TODAY)
        r, _ = parse_rtms_xml(_xml("".join(_rent(i + 1, str(50000 + i * 1000)) for i in range(n_jeonse))),
                              "RENT", as_of=KST_TODAY)
        return t, r

    def test_matched_area_filter_and_ratio(self):
        t, r = self._records()
        s = compute_stats(self._stats(), t, r, as_of=KST_TODAY)
        self.assertEqual(s.area_match_status, "MATCHED")
        self.assertEqual((s.trade_count, s.trade_median_manwon), (3, Decimal("91000")))  # 59.9㎡ excluded
        self.assertEqual((s.jeonse_count, s.jeonse_median_manwon), (3, Decimal("51000")))
        self.assertEqual((s.ratio_status, s.jeonse_ratio_pct), ("COMPUTED", Decimal("56.0")))

    def test_supply_basis_incompatible_no_stats(self):
        t, r = self._records()
        s = compute_stats(self._stats(basis="SUPPLY_M2"), t, r, as_of=KST_TODAY)
        self.assertEqual(s.area_match_status, "INCOMPATIBLE_BASIS")
        self.assertEqual((s.trade_count, s.jeonse_count, s.jeonse_ratio_pct), (None, None, None))

    def test_missing_area_unfiltered_without_ratio(self):
        t, r = self._records()
        s = compute_stats(self._stats(basis="UNKNOWN", lo=None, hi=None), t, r, as_of=KST_TODAY)
        self.assertEqual(s.area_match_status, "UNFILTERED_MISSING_NOTICE_AREA")
        self.assertEqual(s.trade_count, 4)  # 59.9㎡ included (no area filter)
        self.assertIsNone(s.jeonse_ratio_pct)
        self.assertEqual(s.ratio_status, "AREA_NOT_MATCHED")

    def test_ratio_null_vs_zero(self):
        t, r = self._records(n_trade=2)
        s = compute_stats(self._stats(), t, r, as_of=KST_TODAY)
        self.assertEqual((s.ratio_status, s.jeonse_ratio_pct), ("INSUFFICIENT_SAMPLE", None))
        s = compute_stats(self._stats(), [], [], as_of=KST_TODAY)
        self.assertEqual((s.trade_count, s.ratio_status, s.jeonse_ratio_pct), (0, "NO_DATA", None))
        unavailable = self._stats()
        unavailable.freshness = "UNAVAILABLE"
        s = compute_stats(unavailable, *self._records(), as_of=KST_TODAY)
        self.assertEqual((s.trade_count, s.ratio_status), (None, "UNAVAILABLE"))  # error != 0건
        db = ChungyakDatabase(":memory:")
        try:
            t, r = self._records(n_trade=2)
            db.save_market_stats(compute_stats(self._stats(), t, r, as_of=KST_TODAY), now=NOW)
            with db._read() as conn:
                raw = conn.execute("SELECT jeonse_ratio_pct, trade_median_manwon FROM chungyak_market_stats").fetchone()
            self.assertIsNone(raw[0])  # NULL, never "0"
            self.assertEqual(raw[1], "90500")
            loaded = db.get_market_stats("K")
            self.assertEqual((loaded.trade_median_manwon, loaded.jeonse_ratio_pct), (Decimal("90500"), None))
        finally:
            db.close()


# =========================================================================================================
# 캐시 TTL / STALE / negative cache / 주소 미해석
# =========================================================================================================
class MarketCacheTests(unittest.TestCase):
    def setUp(self):
        self.db = ChungyakDatabase(":memory:")

    def tearDown(self):
        self.db.close()

    def _build(self, svc, address="서울특별시 마포구 상암동 1", now=NOW):
        return svc.build_stats("APT_GENERAL:X:X", address, "서울", area_basis="EXCLUSIVE_M2",
                               area_min=Decimal("84"), area_max=Decimal("85"), as_of=KST_TODAY, now=now)

    def test_ttl_policy(self):
        now_kst = datetime(2026, 12, 6, 9, 0)
        self.assertEqual(cache_ttl("202612", now_kst), timedelta(hours=12))
        self.assertEqual(cache_ttl("202611", now_kst), timedelta(hours=12))
        self.assertEqual(cache_ttl("202610", now_kst), timedelta(days=7))

    def test_fresh_cache_reused_then_refetched_after_expiry(self):
        fetch = _FakeFetch()
        s1 = self._build(MarketDataService(self.db, fetch_xml=fetch))
        self.assertEqual(s1.freshness, "FRESH")
        self.assertEqual(len(fetch.calls), 6)  # 3 months x (매매, 전월세)
        s2 = self._build(MarketDataService(self.db, fetch_xml=fetch), now=NOW + timedelta(hours=1))
        self.assertEqual((s2.freshness, len(fetch.calls)), ("FRESH", 6))  # cache hit, no API
        self._build(MarketDataService(self.db, fetch_xml=fetch), now=NOW + timedelta(hours=13))
        self.assertEqual(len(fetch.calls), 10)  # recent 2 months x 2 refetched; 202610 (7d TTL) still cached

    def test_429_serves_stale_with_reason_and_negative_cache(self):
        good = _FakeFetch()
        self._build(MarketDataService(self.db, fetch_xml=good))
        failing = _FakeFetch(lambda e, p: (429, ""))
        later = NOW + timedelta(days=8)  # every page expired
        stale = self._build(MarketDataService(self.db, fetch_xml=failing), now=later)
        self.assertEqual((stale.freshness, stale.stale_reason), ("STALE", "HTTP_429"))
        self.assertGreater(stale.trade_count, 0)
        label = freshness_label(stale)
        self.assertIn("캐시 자료", label)
        self.assertNotIn("최신", label)
        block = render_market_block("단지", stale)
        self.assertNotIn("최신", block)
        self.assertIn("캐시 자료", block)
        n = len(failing.calls)
        again = self._build(MarketDataService(self.db, fetch_xml=failing), now=later + timedelta(minutes=30))
        self.assertEqual((len(failing.calls), again.freshness), (n, "STALE"))  # 1h negative cache: no API call
        self._build(MarketDataService(self.db, fetch_xml=failing), now=later + timedelta(hours=2))
        self.assertGreater(len(failing.calls), n)  # negative cache expired -> retried

    def test_failure_without_cache_is_unavailable(self):
        fetch = _FakeFetch(lambda e, p: (200, _xml("", code="30")))
        s = self._build(MarketDataService(self.db, fetch_xml=fetch))
        self.assertEqual((s.freshness, s.stale_reason, s.trade_count), ("UNAVAILABLE", "RESULT_30", None))
        self.assertEqual(render_market_block("단지", s).count("전세가율"), 0)

    def test_unresolved_address_skips_api(self):
        fetch = _FakeFetch()
        svc = MarketDataService(self.db, fetch_xml=fetch)
        s = svc.build_stats("APT_GENERAL:X:X", "중구 어딘가 1", None, area_basis="EXCLUSIVE_M2",
                            area_min=Decimal("84"), area_max=Decimal("85"), as_of=KST_TODAY, now=NOW)
        self.assertEqual((s.freshness, s.stale_reason, len(fetch.calls)), ("UNAVAILABLE", "ADDRESS_AMBIGUOUS", 0))
        self.assertEqual(self.db.get_address_resolution("APT_GENERAL:X:X")["status"], "AMBIGUOUS")

    def test_supply_basis_skips_api(self):
        fetch = _FakeFetch()
        s = MarketDataService(self.db, fetch_xml=fetch).build_stats(
            "K2", "서울특별시 마포구 상암동", "서울", area_basis="SUPPLY_M2", area_min=Decimal("110"),
            area_max=Decimal("112"), as_of=KST_TODAY, now=NOW)
        self.assertEqual((s.area_match_status, len(fetch.calls), s.trade_count), ("INCOMPATIBLE_BASIS", 0, None))

    def test_default_fetcher_without_key_never_touches_network(self):
        with patch.dict(os.environ, {"CHUNGYAK_API_KEY": "", "CHUNGYAK_MARKET_API_KEY": "",
                                     "DATA_GO_KR_SERVICE_KEY": ""}), \
                patch("urllib.request.urlopen", side_effect=AssertionError("network used")):
            svc = MarketDataService(self.db)
            self.assertFalse(svc.available())
            s = self._build(svc)
        self.assertEqual((s.freshness, s.stale_reason), ("UNAVAILABLE", "NO_API_KEY"))


# =========================================================================================================
# 모델 / collector: area_basis 는 hash·equality 밖
# =========================================================================================================
class AreaBasisModelTests(unittest.TestCase):
    def test_mdl_summary_basis_compare_false(self):
        idx = build_mdl_index([
            {"HOUSE_MANAGE_NO": "1", "PBLANC_NO": "1", "HOUSE_TY": "084.9903C"},
            {"HOUSE_MANAGE_NO": "2", "PBLANC_NO": "2", "SUPLY_AR": "112.3"},
            {"HOUSE_MANAGE_NO": "3", "PBLANC_NO": "3", "HOUSE_TY": "059.0000A"},
            {"HOUSE_MANAGE_NO": "3", "PBLANC_NO": "3", "SUPLY_AR": "112.3"},
        ])
        self.assertEqual(idx[("1", "1")].area_basis, "EXCLUSIVE_M2")
        self.assertEqual(idx[("2", "2")].area_basis, "SUPPLY_M2")
        self.assertEqual(idx[("3", "3")].area_basis, "UNKNOWN")  # mixed
        self.assertEqual(MdlSummary(min_area_m2=Decimal("1"), area_basis="SUPPLY_M2"),
                         MdlSummary(min_area_m2=Decimal("1"), area_basis="EXCLUSIVE_M2"))

    def test_area_basis_outside_hash(self):
        n = sample_notices()[0]
        before = n.compute_content_hash()
        self.assertEqual(n.area_basis, "SUPPLY_M2")  # Detail MIN_SUPLY_AR
        ChungyakCollector.apply_mdl([n], build_mdl_index([
            {"HOUSE_MANAGE_NO": n.house_manage_no, "PBLANC_NO": n.pblanc_no, "HOUSE_TY": "084.9000A"}]))
        self.assertEqual(n.area_basis, "EXCLUSIVE_M2")
        self.assertEqual(n.compute_content_hash(), before)
        self.assertNotIn("area_basis", n.hash_payload())


# =========================================================================================================
# DB 무손상 마이그레이션 (기존 4 테이블 + 원장)
# =========================================================================================================
class MigrationTests(unittest.TestCase):
    def _legacy_db(self, path: Path, n: int = 12) -> None:
        conn = sqlite3.connect(path)
        for stmt in SCHEMA_SQL:
            conn.execute(stmt)
        for i in range(n):
            key = f"APT_GENERAL:{i}:{i}"
            conn.execute(
                "INSERT INTO chungyak_notices (notice_key, notice_type, house_name, address, region_sido, "
                "content_hash, revision, first_seen_at, updated_at) VALUES (?, 'APT_GENERAL', ?, ?, '서울', ?, ?, "
                "'2026-01-01 00:00:00', '2026-01-01 00:00:00')",
                (key, f"단지{i}", "서울특별시 마포구 상암동 1", f"hash{i}", 1 + i % 3),
            )
            conn.execute(
                "INSERT INTO chungyak_deliveries (delivery_key, chat_id, notice_key, channel_type, status, "
                "content_hash, created_at, updated_at) VALUES (?, 'c1', ?, 'CUSTOM_MATCH', 'SENT', ?, 't', 't')",
                (f"CUSTOM_MATCH:c1:{key}:hash{i}", key, f"hash{i}"),
            )
        conn.commit()
        conn.close()

    @staticmethod
    def _snapshot(path: Path):
        conn = sqlite3.connect(path)
        try:
            notices = conn.execute(
                "SELECT notice_key, content_hash, revision, first_seen_at, updated_at FROM chungyak_notices "
                "ORDER BY notice_key").fetchall()
            deliveries = conn.execute("SELECT * FROM chungyak_deliveries ORDER BY delivery_key").fetchall()
        finally:
            conn.close()
        return notices, deliveries

    def test_additive_migration_preserves_legacy_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chungyak_brief.sqlite3"
            self._legacy_db(path)
            before = self._snapshot(path)
            db = ChungyakDatabase(path)
            try:
                check = db.verify_source_mapping()
                self.assertTrue(check["ok"], check)
                self.assertEqual((check["notices"], check["applyhome_sources"], check["lh_sources"]), (12, 12, 0))
                src = {s["source_key"]: s for s in db.list_sources("APPLYHOME")}
                self.assertEqual(src["APT_GENERAL:3:3"]["canonical_project_id"], "CP:APPLYHOME:APT_GENERAL:3:3")
                self.assertEqual(src["APT_GENERAL:3:3"]["alert_policy"], "APPLYHOME_LEGACY")
                self.assertEqual(db.get_address_resolution("APT_GENERAL:3:3")["status"], "PENDING")
            finally:
                db.close()
            self.assertEqual(self._snapshot(path), before)  # hash / revision / ledger untouched
            ChungyakDatabase(path).close()  # idempotent re-open
            self.assertEqual(self._snapshot(path), before)
            conn = sqlite3.connect(path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM chungyak_notice_sources").fetchone()[0], 12)
                self.assertEqual(conn.execute(
                    "SELECT COUNT(*) FROM chungyak_lawd_codes WHERE table_version = ?", (LAWD_TABLE_VERSION,)
                ).fetchone()[0], len(__import__("chungyak_brief.address_resolver", fromlist=["x"]).LAWD_CODE_ROWS))
            finally:
                conn.close()

    def test_new_notice_gets_source_mapping_and_enrichment_never_changes_hash(self):
        db = ChungyakDatabase(":memory:")
        try:
            notices = sample_notices()
            ChungyakCollector.store(db, notices)
            self.assertTrue(db.verify_source_mapping()["ok"])
            n = db.get_notice(notices[0].notice_key)
            svc = MarketDataService(db, fetch_xml=_FakeFetch())
            svc.enrich([{"source_key": n.notice_key, "address": n.address, "region_sido": n.region_sido,
                         "area_basis": "EXCLUSIVE_M2", "area_min": Decimal("59.9"), "area_max": Decimal("84.9")}],
                       as_of=KST_TODAY, now=NOW)
            after = db.get_notice(n.notice_key)
            self.assertEqual((after.content_hash, after.revision), (n.content_hash, n.revision))
            self.assertEqual(ChungyakCollector.store(db, sample_notices())["NEW"], [])
            self.assertEqual(db.list_deliveries(), [])
        finally:
            db.close()


# =========================================================================================================
# LH 보완 수집 ([PROD-LIVE] 초기 백필 억제 · program_type 보존 · 중복 제거 · 병합 보수성)
# =========================================================================================================
class LhCollectorTests(unittest.TestCase):
    def test_parse_dedup_filters_and_program_type(self):
        notices, total = parse_lh_payload(sample_lh_payload())
        self.assertEqual(total, 4)
        self.assertEqual([n.pan_id for n in notices], ["2026000901", "2026000902"])  # dup + 토지 dropped
        self.assertEqual({n.pan_id: n.program_type for n in notices},
                         {"2026000901": "PUBLIC_SALE", "2026000902": "HAPPY_HOUSING"})
        self.assertEqual(classify_program_type("임대주택", "국민임대"), "NATIONAL_RENTAL")
        self.assertEqual(classify_program_type("임대주택", "기타임대"), "RENTAL_OTHER")
        self.assertNotEqual(classify_program_type("분양주택", "공공분양"), NoticeType.PUBLIC.value)

    def test_payload_errors_are_not_empty_results(self):
        for bad in ([{"resHeader": [{"SS_CODE": "N"}], "dsList": []}], {"foo": 1}, [{"dsList": "x"}]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_lh_payload(bad)
        self.assertEqual(parse_lh_payload([{"dsList": [], "resHeader": [{"SS_CODE": "Y"}]}]), ([], None))

    def test_initial_backfill_suppressed_then_hold_and_no_delivery(self):
        db = ChungyakDatabase(":memory:")
        try:
            ChungyakCollector.store(db, sample_notices())
            notices_before = [(n.notice_key, n.content_hash, n.revision)
                              for n in db.list_open_notices(date(2026, 1, 1), include_samples=True)]
            first = db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
            self.assertEqual((first["NEW"], first["SUPPRESSED"], first["HELD"]), (2, 2, 0))
            policies = {s["source_key"]: s["alert_policy"] for s in db.list_sources("LH")}
            self.assertEqual(set(policies.values()), {"SUPPRESS_INITIAL_BACKFILL"})
            again = db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
            self.assertEqual((again["NEW"], again["UNCHANGED"]), (0, 2))

            def later(params):
                payload = sample_lh_payload(params)
                payload[1]["dsList"] = [dict(payload[1]["dsList"][1], PAN_ID="2026000999", PAN_NM="새 국민임대",
                                             AIS_TP_CD_NM="국민임대")]
                return payload

            third = db.store_lh_notices(LhCollector(fetch_json=later).fetch(KST_TODAY))
            self.assertEqual((third["NEW"], third["HELD"]), (1, 1))
            src = {s["source_key"]: s for s in db.list_sources("LH")}
            self.assertEqual(src["LH:2026000999"]["alert_policy"], "HOLD_PENDING_OPT_IN")
            self.assertEqual(src["LH:2026000999"]["program_type"], "NATIONAL_RENTAL")
            self.assertEqual(src["LH:2026000901"]["alert_policy"], "SUPPRESS_INITIAL_BACKFILL")  # kept
            # LH never enters chungyak_notices / the delivery ledger
            self.assertIsNone(db.get_notice("LH:2026000901"))
            self.assertEqual(db.list_deliveries(), [])
            self.assertEqual([(n.notice_key, n.content_hash, n.revision)
                              for n in db.list_open_notices(date(2026, 1, 1), include_samples=True)],
                             notices_before)
        finally:
            db.close()

    def test_merge_only_on_unique_high_confidence_match(self):
        db = ChungyakDatabase(":memory:")
        try:
            ChungyakCollector.store(db, sample_notices())
            db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
            src = {s["source_key"]: s for s in db.list_sources()}
            merged = src["LH:2026000901"]  # same 시·도 + name + 공고일 as the 청약홈 PUBLIC sample
            self.assertEqual(merged["canonical_project_id"], "CP:APPLYHOME:PUBLIC:2026910003:2026910003")
            self.assertEqual(src["LH:2026000902"]["canonical_project_id"], "CP:LH:2026000902")
            self.assertEqual(len(db.list_related_lh_sources("PUBLIC:2026910003:2026910003")), 1)
            # APPLYHOME row is untouched (key / hash / revision)
            self.assertEqual(src["PUBLIC:2026910003:2026910003"]["source_provider"], "APPLYHOME")
        finally:
            db.close()

        db = ChungyakDatabase(":memory:")
        try:
            a = sample_notices()[2]
            b = ChungyakNotice(notice_key="PUBLIC:X:X", notice_type=NoticeType.PUBLIC, house_name=a.house_name,
                               region_sido=a.region_sido, announce_date=a.announce_date)
            ChungyakCollector.store(db, [a, b])  # two identical candidates -> ambiguous -> preserved separately
            counts = db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
            self.assertEqual(counts["MERGED"], 0)
        finally:
            db.close()

    def test_lh_stage_failure_raises_only_without_pages(self):
        calls = {"n": 0}

        def flaky(params):
            calls["n"] += 1
            if calls["n"] == 1:
                payload = sample_lh_payload(params)
                payload[1]["dsList"][0]["ALL_CNT"] = "500"
                return payload
            raise TimeoutError("x")

        got = LhCollector(fetch_json=flaky, page_size=2).fetch(KST_TODAY)
        self.assertEqual(len(got), 2)  # page 1 kept
        with self.assertRaises(TimeoutError):
            LhCollector(fetch_json=lambda p: (_ for _ in ()).throw(TimeoutError("x"))).fetch(KST_TODAY)


# =========================================================================================================
# Telegram [TG-01] / 버튼 부착 조건
# =========================================================================================================
class TelegramV2Tests(unittest.TestCase):
    def setUp(self):
        from chungyak_brief.channels.telegram import ChungyakTelegramChannel

        self.db = ChungyakDatabase(":memory:")
        self.channel = ChungyakTelegramChannel(token="", dry_run=True)
        self.bot = ChungyakInteractiveBot(db=self.db, channel=self.channel, include_samples=True,
                                          today_provider=lambda: date(2026, 11, 24))
        notices = sample_notices()
        notices[0].house_name = XSS
        ChungyakCollector.store(self.db, notices)

    def tearDown(self):
        self.db.close()

    def _cb(self, data):
        self.bot.handle_update({"callback_query": {"id": data, "data": data,
                                                   "message": {"chat": {"id": "c1"}, "message_id": 1}}})
        payload = self.channel.call_log[-1][1]
        cbs = [b.get("callback_data") for row in payload["reply_markup"]["inline_keyboard"] for b in row
               if b.get("callback_data")]
        return payload["text"], cbs

    def _idx(self, manage_no):
        items = self.bot.list_items(self.db.ensure_profile("c1"))
        return next(i for i, (n, _r) in enumerate(items) if n.house_manage_no == manage_no)

    def test_buttons_only_when_data_exists(self):
        i1, i3 = self._idx("2026910001"), self._idx("2026910003")
        _t, cbs = self._cb(f"cy:card:{i1}")
        self.assertFalse(any(c.startswith(("cy:mk:", "cy:lh:")) for c in cbs))
        n = self.db.get_notice("APT_GENERAL:2026910001:2026910001")
        MarketDataService(self.db, fetch_xml=_FakeFetch()).enrich(
            [{"source_key": n.notice_key, "address": n.address, "region_sido": n.region_sido,
              "area_basis": "EXCLUSIVE_M2", "area_min": Decimal("59.9"), "area_max": Decimal("84.9")}],
            as_of=date(2026, 11, 24), now=NOW)
        self.db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
        _t, cbs = self._cb(f"cy:card:{i1}")
        self.assertIn(f"cy:mk:{i1}", cbs)
        self.assertNotIn(f"cy:lh:{i1}", cbs)
        _t, cbs = self._cb(f"cy:card:{i3}")
        self.assertIn(f"cy:lh:{i3}", cbs)
        self.assertNotIn(f"cy:mk:{i3}", cbs)  # no stats for this notice
        for c in cbs:
            self.assertTrue(callback_ok(c), c)

        text, cbs = self._cb(f"cy:mk:{i1}")
        self.assertIn("전세가율", text)
        self.assertNotIn("<script>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertTrue(within_limits(text))
        self.assertEqual(cbs, [f"cy:card:{i1}", f"cy:list:{i1 // 3}"])
        text, _ = self._cb(f"cy:lh:{i3}")
        self.assertIn("공공분양", text)
        self.assertIn("발송되지 않아요", text)
        self.assertTrue(within_limits(text))
        text, _ = self._cb("cy:mk:9999")  # clamp, never crash
        self.assertTrue(within_limits(text))

    def test_market_block_limits_and_escape(self):
        s = MarketStats(source_key="K", window_months=3, as_of_kst="2026-12-06", resolution_status="EXACT",
                        lawd_cd="11440", area_basis="EXCLUSIVE_M2", area_match_status="MATCHED",
                        area_min_m2=Decimal("84"), area_max_m2=Decimal("85"), trade_count=0, jeonse_count=0,
                        wolse_count=0, ratio_status="NO_DATA", freshness="FRESH")
        block = render_market_block(XSS * 20, s, region_label=XSS * 10)
        v, h = measure_message(block)
        self.assertLessEqual(v, 1800)
        self.assertLessEqual(h, 3500)
        self.assertNotIn("<script>", block)
        self.assertIn("미산출", block)
        self.assertNotIn("0%", block)
        many = [{"program_type": "HAPPY_HOUSING", "title": XSS * 30, "status_text": "접수중",
                 "receipt_end": "2026-12-12", "detail_url": "https://apply.lh.or.kr/" + "a" * 150}] * 40
        block = render_lh_sources_block(XSS, many)
        self.assertTrue(within_limits(block))
        self.assertNotIn("<script>", block)


# =========================================================================================================
# Admin read-only readers / API / listings additive field / web portal
# =========================================================================================================
class AdminV2Tests(unittest.TestCase):
    def test_registry_and_routes(self):
        from admin_server import create_admin_app
        from market_brief.admin_sync_registry import ADMIN_EXEMPT_TABLES, ADMIN_SYNC_REGISTRY, SCHEMA_SOURCES

        for rel in ("chungyak_brief/lh_collector.py", "chungyak_brief/address_resolver.py",
                    "chungyak_brief/market_data.py"):
            self.assertIn(rel, SCHEMA_SOURCES)
        for table in ("chungyak_notice_sources", "chungyak_canonical_projects", "chungyak_address_resolutions",
                      "chungyak_lawd_codes", "chungyak_market_stats"):
            self.assertIn(table, ADMIN_SYNC_REGISTRY)
        self.assertIn("chungyak_market_cache", ADMIN_EXEMPT_TABLES)
        with tempfile.TemporaryDirectory() as tmp:
            app = create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"), env_path=Path(tmp) / "empty.env")
            paths = {r.path for r in app.routes}
        for ep in ("sources", "projects", "address-resolutions", "market-summaries", "market-health"):
            self.assertIn(f"/api/chungyak/{ep}", paths)

    def test_readers_empty_without_sidecar_and_never_create_it(self):
        from fastapi.testclient import TestClient

        from admin_server import create_admin_app

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADMIN_API_TOKEN", None)
                client = TestClient(create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"),
                                                     env_path=Path(tmp) / "empty.env"))
                for ep in ("sources", "projects", "address-resolutions", "market-summaries"):
                    with self.subTest(ep=ep):
                        res = client.get(f"/api/chungyak/{ep}")
                        self.assertEqual((res.status_code, res.json()), (200, []))
                health = client.get("/api/chungyak/market-health").json()
                self.assertEqual((health["lawd_table"], health["cache"]["entries"]), ([], 0))
                self.assertEqual(client.get("/api/chungyak/sources?provider=x").status_code, 400)
                self.assertEqual(client.get("/api/chungyak/address-resolutions?status=x").status_code, 400)
            self.assertFalse((Path(tmp) / "chungyak_brief.sqlite3").exists())

    def test_old_sidecar_read_only_and_new_sidecar_values(self):
        from market_brief.storage.db import MarketBriefDatabase

        with tempfile.TemporaryDirectory() as tmp:
            sidecar = Path(tmp) / "chungyak_brief.sqlite3"
            conn = sqlite3.connect(sidecar)
            for stmt in SCHEMA_SQL:
                conn.execute(stmt)
            conn.commit()
            conn.close()
            mdb = MarketBriefDatabase(str(Path(tmp) / "alerts.sqlite3"))
            self.assertEqual((mdb.list_chungyak_sources(), mdb.list_chungyak_market_summaries()), ([], []))
            self.assertEqual(mdb.list_chungyak_listings(today=date(2026, 11, 24))["items"], [])
            conn = sqlite3.connect(sidecar)
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            finally:
                conn.close()
            self.assertNotIn("chungyak_notice_sources", tables)  # admin never migrates

            db = ChungyakDatabase(sidecar)
            notices = sample_notices()
            for n in notices:
                n.is_sample = False  # listings exclude samples
            ChungyakCollector.store(db, notices)
            n = notices[0]
            MarketDataService(db, fetch_xml=_FakeFetch()).enrich(
                [{"source_key": n.notice_key, "address": n.address, "region_sido": n.region_sido,
                  "area_basis": "EXCLUSIVE_M2", "area_min": Decimal("59.9"), "area_max": Decimal("84.9")}],
                as_of=date(2026, 11, 24), now=NOW)
            db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
            db.close()

            listing = mdb.list_chungyak_listings(today=date(2026, 11, 24))
            by_key = {it["notice_key"]: it for it in listing["items"]}
            market = by_key[n.notice_key]["market"]
            self.assertEqual(market["freshness"], "FRESH")
            self.assertEqual(market["trade_median_text"], "9억 8,000만")
            self.assertIsInstance(market["jeonse_ratio_pct"], str)
            others = [it for k, it in by_key.items() if k != n.notice_key]
            self.assertTrue(others and all(it["market"] is None for it in others))
            for legacy in ("badge", "d_day", "status", "min_price_eok", "homepage_url"):
                self.assertIn(legacy, by_key[n.notice_key])
            summaries = mdb.list_chungyak_market_summaries()
            self.assertEqual(summaries[0]["house_name"], n.house_name)
            lh = mdb.list_chungyak_sources(provider="LH")
            self.assertEqual({s["alert_policy"] for s in lh}, {"SUPPRESS_INITIAL_BACKFILL"})
            self.assertIn("행복주택", {s["program_label"] for s in lh})
            health = mdb.get_chungyak_market_health()
            self.assertEqual(health["lawd_table"][0]["version"], LAWD_TABLE_VERSION)
            self.assertEqual(health["sources"]["LH"], 2)
            self.assertGreater(health["cache"]["entries"], 0)
            self.assertEqual(mdb.list_chungyak_address_resolutions(status="EXACT")[0]["lawd_cd"], "11440")

    def test_reader_bodies_are_read_only_and_float_free(self):
        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        start = reader.index("# Chungyak V2 (실거래가 + LH 보완 수집)")
        body = reader[start:reader.index("def _fmt_krw", start)]
        self.assertNotIn("float(", body)
        self.assertNotIn("ChungyakDatabase", body)
        self.assertNotIn("INSERT", body.upper().replace("INSERT_", ""))
        ui = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        js = ui[ui.index("async function loadChungyakV2Panel("):ui.index("(function bindChungyakUi()")]
        self.assertNotIn("Number(", js)
        self.assertNotIn("parseFloat", js)
        self.assertIn("/api/chungyak/market-health", js)

    def test_web_portal_market_row(self):
        from chungyak_brief.web_portal import render_chungyak_portal_html

        page = render_chungyak_portal_html("2026-12", today="2026-12-06")
        self.assertIn("function marketRow(m)", page)
        self.assertIn("m.freshness === 'UNAVAILABLE'", page)
        js = page[page.index("function marketRow(m)"):]
        self.assertNotIn("parseFloat", js[:1200])
        self.assertNotIn("Number(", js[:1200])
        self.assertNotIn("최신", page)


# =========================================================================================================
# Runner --collect: 단계 격리 · --no-lh / --no-market
# =========================================================================================================
class RunnerCollectV2Tests(unittest.TestCase):
    def _run(self, argv_extra, *, collector_cls, lh_cls, market_cls):
        import chungyak_bot_runner as runner

        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--collect", "--db-path", str(Path(tmp) / "c.sqlite3"),
                    "--alerts-db", str(Path(tmp) / "alerts.sqlite3"), *argv_extra]
            out = io.StringIO()
            with patch.object(runner, "ChungyakCollector", collector_cls), \
                    patch.object(runner, "LhCollector", lh_cls), \
                    patch.object(runner, "MarketDataService", market_cls), \
                    patch.object(runner, "_load_env_file", lambda: None), \
                    patch("urllib.request.urlopen", side_effect=AssertionError("network used")), \
                    contextlib.redirect_stdout(out):
                rc = runner.main(argv)
            return rc, out.getvalue()

    def test_stage_isolation_and_skip_flags(self):
        seen: list[str] = []

        class BoomCollector:
            def fetch(self, since=None, include_officetel=False):
                raise RuntimeError("applyhome down")

            store = staticmethod(ChungyakCollector.store)

        class FakeLh:
            def __init__(self, *a, **k):
                pass

            def available(self):
                return True

            def fetch(self, today):
                seen.append("lh")
                return LhCollector(fetch_json=sample_lh_payload).fetch(today)

        class FakeMarket:
            def __init__(self, db, *a, **k):
                self.api_calls = 0

            def available(self):
                return True

            def enrich(self, items, **kw):
                seen.append("market")
                return {"FRESH": 0}

        rc, out = self._run([], collector_cls=BoomCollector, lh_cls=FakeLh, market_cls=FakeMarket)
        self.assertEqual(rc, 0)
        self.assertEqual(seen, ["lh", "market"])  # applyhome failure did not block the other stages
        self.assertIn("청약홈 수집 실패", out)
        self.assertIn("발송 예약 없음", out)
        self.assertIn("원천 매핑 ok=True", out)
        seen.clear()
        rc, out = self._run(["--no-lh", "--no-market"], collector_cls=BoomCollector, lh_cls=FakeLh,
                            market_cls=FakeMarket)
        self.assertEqual((rc, seen), (0, []))

    def test_lh_failure_isolated_and_missing_keys_skip(self):
        class EmptyCollector:
            def fetch(self, since=None, include_officetel=False):
                return []

            store = staticmethod(ChungyakCollector.store)

        class FailingLh:
            def __init__(self, *a, **k):
                pass

            def available(self):
                return True

            def fetch(self, today):
                raise TimeoutError("lh down")

        calls: list[str] = []

        class FakeMarket:
            def __init__(self, db, *a, **k):
                self.api_calls = 0

            def available(self):
                return True

            def enrich(self, items, **kw):
                calls.append("market")
                return {}

        rc, out = self._run([], collector_cls=EmptyCollector, lh_cls=FailingLh, market_cls=FakeMarket)
        self.assertEqual((rc, calls), (0, ["market"]))
        self.assertIn("LH 수집 실패: TimeoutError", out)

        with patch.dict(os.environ, {"CHUNGYAK_API_KEY": "", "CHUNGYAK_LH_API_KEY": "",
                                     "CHUNGYAK_MARKET_API_KEY": "", "DATA_GO_KR_SERVICE_KEY": ""}):
            rc, out = self._run([], collector_cls=EmptyCollector, lh_cls=LhCollector, market_cls=MarketDataService)
        self.assertEqual(rc, 0)
        self.assertIn("LH 수집 생략", out)
        self.assertIn("실거래가 생략", out)


class LedgerIsolationTests(unittest.TestCase):
    def test_v2_tables_do_not_affect_alert_reservations(self):
        db = ChungyakDatabase(":memory:")
        try:
            ChungyakCollector.store(db, sample_notices())
            db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(KST_TODAY))
            n = sample_notices()[0]
            got = db.reserve_delivery(chat_id="c", notice_key=n.notice_key, content_hash=n.content_hash,
                                      channel=ChannelType.CUSTOM_MATCH, trigger_context="MANUAL")
            self.assertIsNotNone(got)
            self.assertEqual({d["notice_key"] for d in db.list_deliveries()}, {n.notice_key})
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
