"""국토교통부 아파트 실거래가 (매매 `RTMSDataSvcAptTradeDev` + 전월세 `RTMSDataSvcAptRent`) enrichment (chungyak V2).

Invariants ([DATA-01]):
- XML only through `parse_rtms_xml()`: DOCTYPE / ENTITY declarations are rejected before parsing, and the internal
  `resultCode` must be `00` / `000` (HTTP 200 alone is never success). An error code is NOT "0 trades".
- Money / area are `Decimal` only (no binary float anywhere); persisted as TEXT. 해제거래 (cdealType / cdealDay),
  future deal dates, zero / negative / non-numeric amounts are dropped; duplicate source rows are de-duplicated.
- Unresolved addresses (AMBIGUOUS / UNKNOWN) never trigger an API call -> freshness `UNAVAILABLE`
  (never a nationwide fallback).
- Area: only `area_basis == EXCLUSIVE_M2` notices are area-matched (`MATCHED`) and only then is 전세가율 computed.
  `SUPPLY_M2` -> `INCOMPATIBLE_BASIS` (no stats). Missing / unknown-basis area -> regional stats without area filter,
  ratio NULL. `jeonse_ratio_pct` is NULL unless `ratio_status == COMPUTED` (NULL != 0).
- Cache TTL: this / last month 12h, older months 7d, failures 1h (negative cache). A failed refresh may serve the
  last good payload until `stale_until` as `STALE` with a reason; STALE data is never labelled "최신".
- Enrichment never touches `chungyak_notices`, `content_hash`, `revision` or the delivery ledger.

Schema (additive; `chungyak_market_cache` is ADMIN_EXEMPT internal cache, `chungyak_market_stats` is registered).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
import hashlib
import logging
import os
import sqlite3
from typing import Any, Callable, Iterable, Optional
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from chungyak_brief.address_resolver import AddressResolution, resolve_address
from chungyak_brief.models import decimal_text, to_decimal

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
TS_FMT = "%Y-%m-%d %H:%M:%S"

PROVIDER = "MOLIT_RTMS"
API_BASE = "https://apis.data.go.kr/1613000"
TRADE_ENDPOINT = "RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev"
RENT_ENDPOINT = "RTMSDataSvcAptRent/getRTMSDataSvcAptRent"
PARSER_VERSION = "rtms-xml-v1"
OK_RESULT_CODES: frozenset[str] = frozenset({"00", "000"})

AREA_BASES: tuple[str, ...] = ("EXCLUSIVE_M2", "SUPPLY_M2", "UNKNOWN")
AREA_MATCH_STATUSES: tuple[str, ...] = (
    "MATCHED", "UNFILTERED_MISSING_NOTICE_AREA", "INCOMPATIBLE_BASIS", "UNKNOWN",
)
RATIO_STATUSES: tuple[str, ...] = (
    "COMPUTED", "AREA_NOT_MATCHED", "INSUFFICIENT_SAMPLE", "NO_DATA", "UNAVAILABLE",
)
FRESHNESS: tuple[str, ...] = ("FRESH", "STALE", "UNAVAILABLE")

AREA_TOLERANCE_M2 = Decimal("5")
MIN_RATIO_SAMPLE = 3
RECENT_TTL = timedelta(hours=12)
PAST_TTL = timedelta(days=7)
FAILURE_TTL = timedelta(hours=1)
STALE_WINDOW = timedelta(days=30)
MANWON_PER_EOK = Decimal("10000")

FetchXml = Callable[[str, dict[str, Any]], tuple[int, str]]

MARKET_SCHEMA_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS chungyak_market_cache (
        cache_key TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        lawd_cd TEXT NOT NULL,
        deal_ymd TEXT NOT NULL,
        page_no INTEGER NOT NULL,
        num_of_rows INTEGER NOT NULL,
        parser_version TEXT NOT NULL,
        payload_text TEXT,
        payload_sha256 TEXT,
        row_count INTEGER,
        total_count INTEGER,
        http_status INTEGER,
        fetched_at_utc TEXT,
        expires_at_utc TEXT,
        stale_until_utc TEXT,
        last_error_code TEXT,
        last_error_at_utc TEXT,
        error_until_utc TEXT,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chungyak_market_stats (
        source_key TEXT NOT NULL,
        window_months INTEGER NOT NULL,
        lawd_cd TEXT,
        resolution_status TEXT NOT NULL,
        as_of_kst TEXT NOT NULL,
        area_basis TEXT NOT NULL DEFAULT 'UNKNOWN',
        area_match_status TEXT NOT NULL DEFAULT 'UNKNOWN',
        area_min_m2 TEXT,
        area_max_m2 TEXT,
        trade_count INTEGER,
        trade_median_manwon TEXT,
        trade_min_manwon TEXT,
        trade_max_manwon TEXT,
        jeonse_count INTEGER,
        jeonse_median_manwon TEXT,
        jeonse_min_manwon TEXT,
        jeonse_max_manwon TEXT,
        wolse_count INTEGER,
        wolse_deposit_median_manwon TEXT,
        wolse_rent_median_manwon TEXT,
        jeonse_ratio_pct TEXT,
        ratio_status TEXT NOT NULL DEFAULT 'UNAVAILABLE',
        freshness TEXT NOT NULL DEFAULT 'UNAVAILABLE',
        stale_reason TEXT,
        data_fetched_at_utc TEXT,
        parser_version TEXT NOT NULL,
        computed_at_utc TEXT NOT NULL,
        PRIMARY KEY (source_key, window_months)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_mstats_lawd ON chungyak_market_stats(lawd_cd)",
)


class MarketApiError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = str(code)[:60]


@dataclass(frozen=True)
class DealRecord:
    kind: str  # TRADE / RENT
    deal_date: date
    area_m2: Decimal
    amount_manwon: Optional[Decimal] = None   # TRADE
    deposit_manwon: Optional[Decimal] = None  # RENT
    monthly_rent_manwon: Optional[Decimal] = None  # RENT (0 = 전세)
    umd_name: str = ""
    apt_name: str = ""
    tx_key: str = ""

    @property
    def is_jeonse(self) -> bool:
        return self.kind == "RENT" and self.monthly_rent_manwon is not None and self.monthly_rent_manwon == 0


@dataclass
class MarketStats:
    source_key: str
    window_months: int
    as_of_kst: str
    resolution_status: str
    lawd_cd: Optional[str] = None
    area_basis: str = "UNKNOWN"
    area_match_status: str = "UNKNOWN"
    area_min_m2: Optional[Decimal] = None
    area_max_m2: Optional[Decimal] = None
    trade_count: Optional[int] = None
    trade_median_manwon: Optional[Decimal] = None
    trade_min_manwon: Optional[Decimal] = None
    trade_max_manwon: Optional[Decimal] = None
    jeonse_count: Optional[int] = None
    jeonse_median_manwon: Optional[Decimal] = None
    jeonse_min_manwon: Optional[Decimal] = None
    jeonse_max_manwon: Optional[Decimal] = None
    wolse_count: Optional[int] = None
    wolse_deposit_median_manwon: Optional[Decimal] = None
    wolse_rent_median_manwon: Optional[Decimal] = None
    jeonse_ratio_pct: Optional[Decimal] = None
    ratio_status: str = "UNAVAILABLE"
    freshness: str = "UNAVAILABLE"
    stale_reason: Optional[str] = None
    data_fetched_at_utc: Optional[str] = None
    parser_version: str = PARSER_VERSION

    @property
    def has_data(self) -> bool:
        return self.freshness != "UNAVAILABLE" and bool((self.trade_count or 0) + (self.jeonse_count or 0)
                                                        + (self.wolse_count or 0))


# ------------------------------------------------------------------------------------------------ helpers
def _utc_text(moment: datetime) -> str:
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime(TS_FMT)


def _money(value: Any) -> Optional[Decimal]:
    """'82,500' / ' 82500 ' -> Decimal(82500). Non-numeric / NaN / Inf -> None (never float)."""
    if value is None:
        return None
    return to_decimal(str(value).replace(" ", "").replace(",", ""))


def median(values: Iterable[Decimal]) -> Optional[Decimal]:
    """Decimal median: odd -> middle, even -> Decimal mean of the two middle values. Empty -> None."""
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / Decimal(2)


def window_months(as_of: date, months: int) -> list[str]:
    """YYYYMM list, newest first: as_of month and the `months - 1` preceding months."""
    out: list[str] = []
    y, m = as_of.year, as_of.month
    for _ in range(max(1, int(months))):
        out.append(f"{y:04d}{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out


def window_start(as_of: date, months: int) -> date:
    ym = window_months(as_of, months)[-1]
    return date(int(ym[:4]), int(ym[4:]), 1)


def cache_ttl(deal_ymd: str, now_kst: datetime) -> timedelta:
    this_month = f"{now_kst.year:04d}{now_kst.month:02d}"
    prev = window_months(now_kst.date(), 2)[-1]
    return RECENT_TTL if deal_ymd in (this_month, prev) else PAST_TTL


def make_cache_key(endpoint: str, lawd_cd: str, deal_ymd: str, page_no: int, num_of_rows: int) -> str:
    return "|".join((PROVIDER, endpoint, lawd_cd, deal_ymd, str(page_no), str(num_of_rows), PARSER_VERSION))


def format_manwon(value: Optional[Decimal]) -> str:
    """Decimal 만원 -> '8억 2,500만' / '9,800만' / '12억'. None -> ''. Integer math only (no float)."""
    if value is None:
        return ""
    dec = value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if dec <= 0:
        return f"{int(dec):,}만"
    eok, rest = divmod(dec, MANWON_PER_EOK)
    if eok == 0:
        return f"{int(rest):,}만"
    return f"{int(eok)}억" + (f" {int(rest):,}만" if rest else "")


# ------------------------------------------------------------------------------------------------ XML parsing
def _text(item: ET.Element, *tags: str) -> str:
    for tag in tags:
        v = item.findtext(tag)
        if v is not None and v.strip():
            return v.strip()
    return ""


def _deal_date(item: ET.Element) -> Optional[date]:
    try:
        y = int(_text(item, "dealYear", "년"))
        m = int(_text(item, "dealMonth", "월"))
        d = int(_text(item, "dealDay", "일"))
        return date(y, m, d)
    except (TypeError, ValueError):
        return None


def parse_rtms_xml(text: str, kind: str, *, as_of: Optional[date] = None) -> tuple[list[DealRecord], int]:
    """Validated parse of one RTMS XML page -> (records, totalCount). Raises MarketApiError on any protocol error."""
    if kind not in ("TRADE", "RENT"):
        raise ValueError(f"invalid kind: {kind}")
    if not text or not str(text).strip():
        raise MarketApiError("EMPTY_BODY")
    low = str(text).lower()
    if "<!doctype" in low or "<!entity" in low:
        raise MarketApiError("XML_DTD_REJECTED")
    try:
        root = ET.fromstring(str(text))
    except ET.ParseError as exc:
        raise MarketApiError("XML_PARSE_ERROR") from exc
    code = root.findtext(".//header/resultCode")
    if code is None:
        reason = root.findtext(".//returnReasonCode") or root.findtext(".//resultCode")
        raise MarketApiError(f"API_{(reason or 'NO_RESULT_CODE').strip()}")
    code = code.strip()
    if code not in OK_RESULT_CODES:
        raise MarketApiError(f"RESULT_{code}")
    body = root.find(".//body")
    if body is None:
        raise MarketApiError("NO_BODY")
    total_raw = to_decimal(body.findtext("totalCount"))
    total = int(total_raw) if total_raw is not None and total_raw >= 0 else 0
    records: list[DealRecord] = []
    seen: set[str] = set()
    for item in body.findall("./items/item"):
        if _text(item, "cdealType", "해제여부") or _text(item, "cdealDay", "해제사유발생일"):
            continue  # 해제거래
        deal = _deal_date(item)
        if deal is None or (as_of is not None and deal > as_of):
            continue  # 날짜 미상 / 미래 거래일 거부
        area = to_decimal(_text(item, "excluUseAr", "전용면적"))
        if area is None or area <= 0:
            continue
        apt = _text(item, "aptNm", "아파트")
        umd = _text(item, "umdNm", "법정동")
        ident = "|".join((
            kind, _text(item, "aptSeq") or apt, umd, _text(item, "jibun", "지번"), _text(item, "floor", "층"),
            decimal_text(area) or "", deal.isoformat(),
        ))
        if kind == "TRADE":
            amount = _money(_text(item, "dealAmount", "거래금액"))
            if amount is None or amount <= 0:
                continue
            key = f"{ident}|{decimal_text(amount)}"
            rec = DealRecord(kind, deal, area, amount_manwon=amount, umd_name=umd, apt_name=apt, tx_key=key)
        else:
            deposit = _money(_text(item, "deposit", "보증금액"))
            monthly_raw = _text(item, "monthlyRent", "월세금액")
            monthly = _money(monthly_raw) if monthly_raw else Decimal(0)
            if deposit is None or monthly is None or deposit < 0 or monthly < 0:
                continue
            if deposit == 0 and monthly == 0:
                continue
            if monthly == 0 and deposit <= 0:
                continue
            key = f"{ident}|{decimal_text(deposit)}|{decimal_text(monthly)}"
            rec = DealRecord(kind, deal, area, deposit_manwon=deposit, monthly_rent_manwon=monthly,
                             umd_name=umd, apt_name=apt, tx_key=key)
        if key in seen:
            continue
        seen.add(key)
        records.append(rec)
    return records, total


@dataclass(frozen=True)
class TradeRow:
    """Adapter metadata for the 주거 레이더 observation SSOT (매매 only). Unlike `DealRecord`, 해제거래 rows are KEPT
    (`cancelled=True`) so the watch store can mark the matching observation REVOKED, and `aptSeq` is preserved.

    - `identity_key`: same unit / floor / area / deal date WITHOUT the amount (a cancel row matches it).
    - `row_key`: identity + amount (one concrete source row; UNIQUE in the observation table)."""
    lawd_cd: str
    deal_date: date
    area_m2: Decimal
    amount_manwon: Decimal
    apt_seq: str
    apt_name: str
    umd_name: str
    jibun: str
    floor: str
    cancelled: bool
    cancel_day: str
    identity_key: str
    row_key: str


def parse_rtms_trade_rows(text: str, *, lawd_cd: str, as_of: Optional[date] = None) -> tuple[list[TradeRow], int]:
    """Validated parse of one RTMS 매매 page -> (rows incl. 해제거래, totalCount). Same XML guards as
    `parse_rtms_xml` (DTD rejected, resultCode 00/000 required). Future / undated / non-positive rows are dropped."""
    if not text or not str(text).strip():
        raise MarketApiError("EMPTY_BODY")
    low = str(text).lower()
    if "<!doctype" in low or "<!entity" in low:
        raise MarketApiError("XML_DTD_REJECTED")
    try:
        root = ET.fromstring(str(text))
    except ET.ParseError as exc:
        raise MarketApiError("XML_PARSE_ERROR") from exc
    code = root.findtext(".//header/resultCode")
    if code is None:
        reason = root.findtext(".//returnReasonCode") or root.findtext(".//resultCode")
        raise MarketApiError(f"API_{(reason or 'NO_RESULT_CODE').strip()}")
    if code.strip() not in OK_RESULT_CODES:
        raise MarketApiError(f"RESULT_{code.strip()}")
    body = root.find(".//body")
    if body is None:
        raise MarketApiError("NO_BODY")
    total_raw = to_decimal(body.findtext("totalCount"))
    total = int(total_raw) if total_raw is not None and total_raw >= 0 else 0
    rows: list[TradeRow] = []
    seen: set[str] = set()
    for item in body.findall("./items/item"):
        deal = _deal_date(item)
        if deal is None or (as_of is not None and deal > as_of):
            continue
        area = to_decimal(_text(item, "excluUseAr", "전용면적"))
        amount = _money(_text(item, "dealAmount", "거래금액"))
        if area is None or area <= 0 or amount is None or amount <= 0:
            continue
        apt_seq = _text(item, "aptSeq")
        apt = _text(item, "aptNm", "아파트")
        umd = _text(item, "umdNm", "법정동")
        jibun = _text(item, "jibun", "지번")
        floor = _text(item, "floor", "층")
        cancel_type = _text(item, "cdealType", "해제여부")
        cancel_day = _text(item, "cdealDay", "해제사유발생일")
        identity = "|".join((
            PROVIDER, "TRADE", str(lawd_cd), apt_seq or apt, umd, jibun, floor, decimal_text(area) or "",
            deal.isoformat(),
        ))
        row_key = f"{identity}|{decimal_text(amount)}"
        dedupe = f"{row_key}|{'C' if (cancel_type or cancel_day) else 'A'}"
        if dedupe in seen:
            continue
        seen.add(dedupe)
        rows.append(TradeRow(
            lawd_cd=str(lawd_cd), deal_date=deal, area_m2=area, amount_manwon=amount, apt_seq=apt_seq,
            apt_name=apt, umd_name=umd, jibun=jibun, floor=floor, cancelled=bool(cancel_type or cancel_day),
            cancel_day=cancel_day, identity_key=identity, row_key=row_key,
        ))
    return rows, total


# ------------------------------------------------------------------------------------------------ statistics
def area_match_status(area_basis: str, area_min: Optional[Decimal], area_max: Optional[Decimal]) -> str:
    if area_min is None and area_max is None:
        return "UNFILTERED_MISSING_NOTICE_AREA"
    if area_basis == "EXCLUSIVE_M2":
        return "MATCHED"
    if area_basis == "SUPPLY_M2":
        return "INCOMPATIBLE_BASIS"
    return "UNKNOWN"


def _range(values: list[Decimal]) -> tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal]]:
    if not values:
        return None, None, None
    return median(values), min(values), max(values)


def compute_stats(
    stats: MarketStats, trades: list[DealRecord], rents: list[DealRecord], *, as_of: date
) -> MarketStats:
    """Fills counts / medians / ranges / 전세가율 on `stats` (freshness already set by the caller)."""
    if stats.freshness == "UNAVAILABLE":
        stats.ratio_status = "UNAVAILABLE"
        return stats
    status = stats.area_match_status
    if status == "INCOMPATIBLE_BASIS":
        stats.ratio_status = "AREA_NOT_MATCHED"
        return stats  # 면적 basis 불일치 -> 통계 미산출 (counts stay NULL)
    start = window_start(as_of, stats.window_months)

    def keep(r: DealRecord) -> bool:
        if r.deal_date < start or r.deal_date > as_of:
            return False
        if status != "MATCHED":
            return True
        lo = (stats.area_min_m2 if stats.area_min_m2 is not None else stats.area_max_m2) - AREA_TOLERANCE_M2
        hi = (stats.area_max_m2 if stats.area_max_m2 is not None else stats.area_min_m2) + AREA_TOLERANCE_M2
        return lo <= r.area_m2 <= hi

    seen: set[str] = set()
    t_vals: list[Decimal] = []
    j_vals: list[Decimal] = []
    w_dep: list[Decimal] = []
    w_rent: list[Decimal] = []
    for r in list(trades) + list(rents):
        if r.tx_key in seen or not keep(r):
            continue
        seen.add(r.tx_key)
        if r.kind == "TRADE" and r.amount_manwon is not None:
            t_vals.append(r.amount_manwon)
        elif r.is_jeonse and r.deposit_manwon is not None:
            j_vals.append(r.deposit_manwon)
        elif r.kind == "RENT" and r.deposit_manwon is not None and r.monthly_rent_manwon is not None:
            w_dep.append(r.deposit_manwon)
            w_rent.append(r.monthly_rent_manwon)
    stats.trade_count = len(t_vals)
    stats.trade_median_manwon, stats.trade_min_manwon, stats.trade_max_manwon = _range(t_vals)
    stats.jeonse_count = len(j_vals)
    stats.jeonse_median_manwon, stats.jeonse_min_manwon, stats.jeonse_max_manwon = _range(j_vals)
    stats.wolse_count = len(w_dep)
    stats.wolse_deposit_median_manwon = median(w_dep)
    stats.wolse_rent_median_manwon = median(w_rent)
    stats.jeonse_ratio_pct = None
    if status != "MATCHED":
        stats.ratio_status = "AREA_NOT_MATCHED"
    elif not t_vals and not j_vals:
        stats.ratio_status = "NO_DATA"
    elif len(t_vals) < MIN_RATIO_SAMPLE or len(j_vals) < MIN_RATIO_SAMPLE:
        stats.ratio_status = "INSUFFICIENT_SAMPLE"
    elif stats.trade_median_manwon is None or stats.trade_median_manwon <= 0 or stats.jeonse_median_manwon is None:
        stats.ratio_status = "NO_DATA"
    else:
        ratio = stats.jeonse_median_manwon / stats.trade_median_manwon * Decimal(100)
        stats.jeonse_ratio_pct = ratio.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
        stats.ratio_status = "COMPUTED"
    return stats


# ------------------------------------------------------------------------------------------------ persistence
def cache_get(conn: sqlite3.Connection, cache_key: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM chungyak_market_cache WHERE cache_key = ?", (cache_key,)).fetchone()
    return dict(row) if row is not None else None


def cache_put_success(
    conn: sqlite3.Connection, *, cache_key: str, endpoint: str, lawd_cd: str, deal_ymd: str, page_no: int,
    num_of_rows: int, payload_text: str, row_count: int, total_count: int, http_status: int, now: datetime,
    ttl: timedelta,
) -> None:
    ts = _utc_text(now)
    conn.execute(
        """INSERT INTO chungyak_market_cache
           (cache_key, provider, endpoint, lawd_cd, deal_ymd, page_no, num_of_rows, parser_version, payload_text,
            payload_sha256, row_count, total_count, http_status, fetched_at_utc, expires_at_utc, stale_until_utc,
            last_error_code, last_error_at_utc, error_until_utc, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
           ON CONFLICT(cache_key) DO UPDATE SET
             payload_text = excluded.payload_text, payload_sha256 = excluded.payload_sha256,
             row_count = excluded.row_count, total_count = excluded.total_count, http_status = excluded.http_status,
             fetched_at_utc = excluded.fetched_at_utc, expires_at_utc = excluded.expires_at_utc,
             stale_until_utc = excluded.stale_until_utc, last_error_code = NULL, last_error_at_utc = NULL,
             error_until_utc = NULL, updated_at = excluded.updated_at""",
        (
            cache_key, PROVIDER, endpoint, lawd_cd, deal_ymd, page_no, num_of_rows, PARSER_VERSION, payload_text,
            hashlib.sha256(payload_text.encode("utf-8")).hexdigest(), row_count, total_count, http_status, ts,
            _utc_text(now + ttl), _utc_text(now + STALE_WINDOW), ts,
        ),
    )


def cache_put_failure(
    conn: sqlite3.Connection, *, cache_key: str, endpoint: str, lawd_cd: str, deal_ymd: str, page_no: int,
    num_of_rows: int, error_code: str, http_status: Optional[int], now: datetime,
) -> None:
    """Negative cache (1h). The last good payload (if any) is kept for STALE fallback."""
    ts = _utc_text(now)
    conn.execute(
        """INSERT INTO chungyak_market_cache
           (cache_key, provider, endpoint, lawd_cd, deal_ymd, page_no, num_of_rows, parser_version, http_status,
            last_error_code, last_error_at_utc, error_until_utc, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(cache_key) DO UPDATE SET
             http_status = excluded.http_status, last_error_code = excluded.last_error_code,
             last_error_at_utc = excluded.last_error_at_utc, error_until_utc = excluded.error_until_utc,
             updated_at = excluded.updated_at""",
        (
            cache_key, PROVIDER, endpoint, lawd_cd, deal_ymd, page_no, num_of_rows, PARSER_VERSION, http_status,
            error_code[:60], ts, _utc_text(now + FAILURE_TTL), ts,
        ),
    )


STATS_COLUMNS: tuple[str, ...] = (
    "source_key", "window_months", "lawd_cd", "resolution_status", "as_of_kst", "area_basis", "area_match_status",
    "area_min_m2", "area_max_m2", "trade_count", "trade_median_manwon", "trade_min_manwon", "trade_max_manwon",
    "jeonse_count", "jeonse_median_manwon", "jeonse_min_manwon", "jeonse_max_manwon", "wolse_count",
    "wolse_deposit_median_manwon", "wolse_rent_median_manwon", "jeonse_ratio_pct", "ratio_status", "freshness",
    "stale_reason", "data_fetched_at_utc", "parser_version",
)
_DEC_STATS = {c for c in STATS_COLUMNS if c.endswith(("_manwon", "_m2", "_pct"))}


def stats_save(conn: sqlite3.Connection, stats: MarketStats, now: datetime) -> None:
    values = []
    for col in STATS_COLUMNS:
        v = getattr(stats, col)
        values.append(decimal_text(v) if col in _DEC_STATS else v)
    cols = list(STATS_COLUMNS) + ["computed_at_utc"]
    values.append(_utc_text(now))
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("source_key", "window_months"))
    conn.execute(
        f"INSERT INTO chungyak_market_stats ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(source_key, window_months) DO UPDATE SET {updates}",
        values,
    )


def stats_load(conn: sqlite3.Connection, source_key: str, window: Optional[int] = None) -> Optional[MarketStats]:
    sql = "SELECT * FROM chungyak_market_stats WHERE source_key = ?"
    params: list[Any] = [source_key]
    if window is not None:
        sql += " AND window_months = ?"
        params.append(int(window))
    row = conn.execute(sql + " ORDER BY window_months LIMIT 1", params).fetchone()
    if row is None:
        return None
    d = dict(row)
    kwargs: dict[str, Any] = {}
    for col in STATS_COLUMNS:
        v = d.get(col)
        kwargs[col] = to_decimal(v) if col in _DEC_STATS else v
    return MarketStats(**kwargs)


# ------------------------------------------------------------------------------------------------ service
def get_market_service_key() -> str:
    """CHUNGYAK_API_KEY -> DATA_GO_KR_SERVICE_KEY -> CHUNGYAK_MARKET_API_KEY (legacy fallback). Never logged."""
    return (
        os.environ.get("CHUNGYAK_API_KEY")
        or os.environ.get("DATA_GO_KR_SERVICE_KEY")
        or os.environ.get("CHUNGYAK_MARKET_API_KEY")
        or ""
    ).strip()


def default_fetch_xml(endpoint: str, params: dict[str, Any], timeout: float = 15.0) -> tuple[int, str]:
    key = get_market_service_key()
    if not key:
        raise MarketApiError("NO_API_KEY")
    query = urllib.parse.urlencode({**params, "serviceKey": key})
    req = urllib.request.Request(f"{API_BASE}/{endpoint}?{query}", headers={"Accept": "application/xml"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https host
            return int(getattr(resp, "status", 200) or 200), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), ""


@dataclass
class _MonthResult:
    records: list[DealRecord]
    freshness: str
    fetched_at: Optional[str] = None
    reason: Optional[str] = None


class MarketDataService:
    """Cached 실거래가 lookup + per-notice stats. `db` is a `ChungyakDatabase` (cache / stats / resolution I/O)."""

    def __init__(
        self,
        db: Any,
        fetch_xml: Optional[FetchXml] = None,
        *,
        window: int = 3,
        num_of_rows: int = 1000,
        max_pages: int = 10,
    ) -> None:
        self.db = db
        self.fetch_xml = fetch_xml or default_fetch_xml
        self.window = max(1, int(window))
        self.num_of_rows = max(1, int(num_of_rows))
        self.max_pages = max(1, int(max_pages))
        self.api_calls = 0

    def available(self) -> bool:
        """False when the default fetcher has no API key (the collect stage is then skipped, no network)."""
        return self.fetch_xml is not default_fetch_xml or bool(get_market_service_key())

    def _fallback(self, row: Optional[dict[str, Any]], reason: str, kind: str, as_of: date,
                  now_s: str) -> tuple[list[DealRecord], int, str, Optional[str]]:
        if row and row.get("payload_text") and row.get("stale_until_utc") and now_s < str(row["stale_until_utc"]):
            try:
                recs, total = parse_rtms_xml(str(row["payload_text"]), kind, as_of=as_of)
                return recs, total, "STALE", row.get("fetched_at_utc")
            except MarketApiError:
                pass
        return [], 0, "UNAVAILABLE", None

    def _fetch_page(self, endpoint: str, kind: str, lawd_cd: str, ymd: str, page: int, as_of: date,
                    now: datetime) -> tuple[list[DealRecord], int, str, Optional[str], Optional[str]]:
        """-> (records, total, freshness, fetched_at, reason)."""
        key = make_cache_key(endpoint, lawd_cd, ymd, page, self.num_of_rows)
        now_s = _utc_text(now)
        row = self.db.market_cache_get(key)
        if row and row.get("payload_text") and row.get("expires_at_utc") and now_s < str(row["expires_at_utc"]):
            try:
                recs, total = parse_rtms_xml(str(row["payload_text"]), kind, as_of=as_of)
                return recs, total, "FRESH", row.get("fetched_at_utc"), None
            except MarketApiError:
                row = None
        if row and row.get("error_until_utc") and now_s < str(row["error_until_utc"]):
            reason = str(row.get("last_error_code") or "NEGATIVE_CACHE")
            return (*self._fallback(row, reason, kind, as_of, now_s), reason)
        if not self.available():
            return (*self._fallback(row, "NO_API_KEY", kind, as_of, now_s), "NO_API_KEY")
        params = {"LAWD_CD": lawd_cd, "DEAL_YMD": ymd, "pageNo": page, "numOfRows": self.num_of_rows}
        http_status: Optional[int] = None
        try:
            self.api_calls += 1
            http_status, text = self.fetch_xml(endpoint, params)
            if int(http_status) != 200:
                raise MarketApiError(f"HTTP_{int(http_status)}")
            recs, total = parse_rtms_xml(text, kind, as_of=as_of)
        except MarketApiError as exc:
            code = exc.code
        except Exception as exc:  # network / timeout: Fail-Open, never crash the collect run
            code = type(exc).__name__[:40]
        else:
            self.db.market_cache_put_success(
                cache_key=key, endpoint=endpoint, lawd_cd=lawd_cd, deal_ymd=ymd, page_no=page,
                num_of_rows=self.num_of_rows, payload_text=text, row_count=len(recs), total_count=total,
                http_status=int(http_status), now=now, ttl=cache_ttl(ymd, now.astimezone(KST)),
            )
            return recs, total, "FRESH", _utc_text(now), None
        logger.warning("실거래가 %s %s %s 조회 실패 (Fail-Open): %s", endpoint.split("/")[0], lawd_cd, ymd, code)
        self.db.market_cache_put_failure(
            cache_key=key, endpoint=endpoint, lawd_cd=lawd_cd, deal_ymd=ymd, page_no=page,
            num_of_rows=self.num_of_rows, error_code=code, http_status=http_status, now=now,
        )
        return (*self._fallback(row, code, kind, as_of, now_s), code)

    def _fetch_month(self, endpoint: str, kind: str, lawd_cd: str, ymd: str, as_of: date,
                     now: datetime) -> _MonthResult:
        records: list[DealRecord] = []
        worst, fetched, reason = "FRESH", None, None
        page = 1
        while True:
            recs, total, fresh, at, why = self._fetch_page(endpoint, kind, lawd_cd, ymd, page, as_of, now)
            if fresh == "UNAVAILABLE":
                return _MonthResult([], "UNAVAILABLE", None, why or "UNAVAILABLE")
            if fresh == "STALE":
                worst, reason = "STALE", why
            fetched = min(fetched, at) if (fetched and at) else (fetched or at)
            records.extend(recs)
            if page * self.num_of_rows >= total:
                return _MonthResult(records, worst, fetched, reason)
            if page >= self.max_pages:
                return _MonthResult([], "UNAVAILABLE", None, "PAGE_CAP")  # partial month -> no stats
            page += 1

    def build_stats(
        self,
        source_key: str,
        address: str,
        region_sido: Optional[str],
        *,
        area_basis: str = "UNKNOWN",
        area_min: Optional[Decimal] = None,
        area_max: Optional[Decimal] = None,
        as_of: date,
        now: Optional[datetime] = None,
        resolution: Optional[AddressResolution] = None,
    ) -> MarketStats:
        moment = now or datetime.now(timezone.utc)
        res = resolution or resolve_address(address, region_sido)
        self.db.save_address_resolution(source_key, address, region_sido, res, now=moment)
        basis = area_basis if area_basis in AREA_BASES else "UNKNOWN"
        stats = MarketStats(
            source_key=source_key, window_months=self.window, as_of_kst=as_of.isoformat(),
            resolution_status=res.status, lawd_cd=res.lawd_cd if res.is_resolved else None, area_basis=basis,
            area_match_status=area_match_status(basis, area_min, area_max), area_min_m2=area_min,
            area_max_m2=area_max,
        )
        if not res.is_resolved:
            stats.freshness, stats.stale_reason = "UNAVAILABLE", f"ADDRESS_{res.status}"
            return compute_stats(stats, [], [], as_of=as_of)
        if stats.area_match_status == "INCOMPATIBLE_BASIS":
            stats.freshness, stats.stale_reason = "UNAVAILABLE", "INCOMPATIBLE_AREA_BASIS"
            stats.ratio_status = "AREA_NOT_MATCHED"
            return stats  # no API call: stats would not be produced anyway
        trades: list[DealRecord] = []
        rents: list[DealRecord] = []
        worst, reason, fetched_at = "FRESH", None, None
        for ymd in window_months(as_of, self.window):
            for endpoint, kind, sink in ((TRADE_ENDPOINT, "TRADE", trades), (RENT_ENDPOINT, "RENT", rents)):
                month = self._fetch_month(endpoint, kind, str(res.lawd_cd), ymd, as_of, moment)
                if month.freshness == "UNAVAILABLE":
                    stats.freshness, stats.stale_reason = "UNAVAILABLE", month.reason
                    return compute_stats(stats, [], [], as_of=as_of)
                if month.freshness == "STALE":
                    worst, reason = "STALE", month.reason
                if month.fetched_at:
                    fetched_at = min(fetched_at, month.fetched_at) if fetched_at else month.fetched_at
                sink.extend(month.records)
        stats.freshness, stats.stale_reason, stats.data_fetched_at_utc = worst, reason, fetched_at
        return compute_stats(stats, trades, rents, as_of=as_of)

    def enrich(self, items: Iterable[dict[str, Any]], *, as_of: date, now: Optional[datetime] = None,
               limit: int = 40) -> dict[str, int]:
        """`items`: dicts with source_key/address/region_sido/area_basis/area_min/area_max. Saves stats per item.
        Per-item failures are isolated (logged, counted) and never abort the batch."""
        counts = {"FRESH": 0, "STALE": 0, "UNAVAILABLE": 0, "ERROR": 0}
        moment = now or datetime.now(timezone.utc)
        for i, it in enumerate(items):
            if i >= max(0, int(limit)):
                break
            try:
                stats = self.build_stats(
                    str(it["source_key"]), str(it.get("address") or ""), it.get("region_sido"),
                    area_basis=str(it.get("area_basis") or "UNKNOWN"), area_min=it.get("area_min"),
                    area_max=it.get("area_max"), as_of=as_of, now=moment,
                )
                self.db.save_market_stats(stats, now=moment)
                counts[stats.freshness] = counts.get(stats.freshness, 0) + 1
            except Exception as exc:  # isolation: one notice never blocks the others
                logger.warning("실거래가 통계 실패 (Fail-Open) %s: %s", it.get("source_key"), type(exc).__name__)
                counts["ERROR"] += 1
        return counts


def market_items_from_notices(
    notices: Iterable[Any], *, today: date, include_samples: bool = False
) -> list[dict[str, Any]]:
    """Open (receipt_end >= today or unknown) 청약홈 notices -> `MarketDataService.enrich` items (source_key =
    notice_key). `area_basis` comes from the in-memory collector enrichment (not persisted)."""
    out: list[dict[str, Any]] = []
    for n in notices:
        if getattr(n, "is_sample", False) and not include_samples:
            continue
        end = getattr(n, "receipt_end", None)
        if end is not None and end < today:
            continue
        out.append({
            "source_key": n.notice_key,
            "address": n.address,
            "region_sido": n.region_sido,
            "area_basis": getattr(n, "area_basis", "UNKNOWN"),
            "area_min": n.min_area_m2,
            "area_max": n.max_area_m2,
        })
    return out


# ------------------------------------------------------------------------------------------------ demo fixture
def _sample_item(kind: str, day: int, area: str, amount: str = "", deposit: str = "", monthly: str = "0",
                 *, ym: str, cancel: bool = False, apt: str = "샘플아파트") -> str:
    y, m = ym[:4], str(int(ym[4:]))
    money = (f"<dealAmount>{amount}</dealAmount>" if kind == "TRADE"
             else f"<deposit>{deposit}</deposit><monthlyRent>{monthly}</monthlyRent>")
    cancel_tag = "<cdealType>O</cdealType>" if cancel else ""
    return (f"<item><aptNm>{apt}</aptNm><umdNm>샘플동</umdNm><jibun>{day}</jibun><floor>{day % 20 + 1}</floor>"
            f"<excluUseAr>{area}</excluUseAr><dealYear>{y}</dealYear><dealMonth>{m}</dealMonth>"
            f"<dealDay>{day}</dealDay>{money}{cancel_tag}</item>")


def sample_fetch_xml(endpoint: str, params: dict[str, Any]) -> tuple[int, str]:
    """Offline deterministic RTMS fixture (`--demo` / tests only). Includes a 해제거래 and a 0-amount row that the
    parser must drop."""
    ym = str(params.get("DEAL_YMD") or "202612")
    if "Trade" in endpoint:
        items = [
            _sample_item("TRADE", 3, "84.97", "98,000", ym=ym),
            _sample_item("TRADE", 9, "84.12", "102,500", ym=ym),
            _sample_item("TRADE", 15, "59.95", "71,000", ym=ym),
            _sample_item("TRADE", 18, "84.50", "95,000", ym=ym, cancel=True),
            _sample_item("TRADE", 21, "84.80", "0", ym=ym),
        ]
    else:
        items = [
            _sample_item("RENT", 4, "84.97", deposit="55,000", ym=ym),
            _sample_item("RENT", 10, "84.12", deposit="58,000", ym=ym),
            _sample_item("RENT", 12, "84.40", deposit="20,000", monthly="120", ym=ym),
            _sample_item("RENT", 16, "59.95", deposit="40,000", ym=ym),
        ]
    body = "".join(items)
    xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><response><header><resultCode>000</resultCode>"
           f"<resultMsg>OK</resultMsg></header><body><items>{body}</items><numOfRows>1000</numOfRows>"
           f"<pageNo>1</pageNo><totalCount>{len(items)}</totalCount></body></response>")
    return 200, xml


def freshness_label(stats: MarketStats) -> str:
    """User-facing basis line. STALE is never called "최신"."""
    as_of = str(stats.as_of_kst or "").replace("-", ".")
    if stats.freshness == "FRESH":
        return f"실거래 기준일 {as_of}"
    if stats.freshness == "STALE":
        return f"실거래 기준일 {as_of} · 캐시 자료 (갱신 실패)"
    return "실거래 자료 없음"


__all__ = [
    "AREA_BASES",
    "AREA_MATCH_STATUSES",
    "DealRecord",
    "MARKET_SCHEMA_SQL",
    "MarketApiError",
    "MarketDataService",
    "MarketStats",
    "PARSER_VERSION",
    "RATIO_STATUSES",
    "TradeRow",
    "area_match_status",
    "get_market_service_key",
    "parse_rtms_trade_rows",
    "cache_ttl",
    "compute_stats",
    "format_manwon",
    "freshness_label",
    "median",
    "parse_rtms_xml",
    "sample_fetch_xml",
    "window_months",
]
