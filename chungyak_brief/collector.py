"""청약홈 (한국부동산원 ApplyhomeInfoDetailSvc) OpenAPI collector.

- Notice kinds: APT_GENERAL / PUBLIC (APT 분양정보), MOOSUNWI / CANCEL_RE (무순위·잔여세대), IMUI (임의공급).
- 오피스텔·도시형생활주택 endpoint is fetched only with explicit opt-in (`include_officetel=True`).
- Each notice gets a deterministic `content_hash` (canonical JSON, sorted keys) so 정정공고 are detected as AMENDED.
- Network access goes through an injectable `fetch_json` callable; tests / `--demo` never touch the network.
- The service key is read from env (`CHUNGYAK_API_KEY` -> `DATA_GO_KR_SERVICE_KEY`) and never logged.
- 경쟁률 (ApplyhomeInfoCmpetRtSvc) is fetched once per batch and is Fail-Open: missing key / API error leaves
  `max_cmpet_rate=None, cmpet_summary=""`. These fields never enter `content_hash`.
- 주택형별 상세 (`MDL_ENDPOINTS`) is fetched once per endpoint per batch (paginated, no N+1) and fills
  `min_price_eok` (LTTOT_TOP_AMOUNT 만원 -> 억 Decimal) / `min_area_m2` / `max_area_m2` (HOUSE_TY, SUPLY_AR).
  Fail-Open: a failing endpoint leaves the Detail values (normally None) so the DB keeps its stored price/area.
  Price/area are outside `content_hash`. `parse_record()` / `sample_notices()` never touch the network.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
import json
import logging
import os
import re
from typing import Any, Callable, Iterable, Optional
import urllib.parse
import urllib.request

from chungyak_brief.models import (
    SPECIAL_SUPPLY_TYPES,
    ChungyakNotice,
    HouseType,
    NoticeType,
    decimal_text,
    normalize_move_in_ym,
    normalize_sido,
    parse_date,
    to_decimal,
)

logger = logging.getLogger(__name__)

API_BASE = "https://api.odcloud.kr/api/ApplyhomeInfoDetailSvc/v1"
ENDPOINTS: dict[str, str] = {
    "APT": "getAPTLttotPblancDetail",
    "REMNDR": "getRemndrLttotPblancDetail",
    "OPT": "getOPTLttotPblancDetail",
    "URBTY_OFCTL": "getUrbtyOfctlLttotPblancDetail",
}

# 청약 경쟁률 (ApplyhomeInfoCmpetRtSvc): fetched once per `fetch()` batch, joined by (HOUSE_MANAGE_NO, PBLANC_NO).
CMPET_API_BASE = "https://api.odcloud.kr/api/ApplyhomeInfoCmpetRtSvc/v1"
CMPET_ENDPOINTS: dict[str, str] = {
    "APT": "getAPTLttotPblancCmpet",
    "REMNDR": "getRemndrLttotPblancCmpet",
}

# 주택형별 상세 (분양가 LTTOT_TOP_AMOUNT 만원, 주택형 HOUSE_TY / 공급면적 SUPLY_AR) under the same API_BASE.
# Fetched once per endpoint per `fetch()` batch (paginated, never per notice), joined by (HOUSE_MANAGE_NO, PBLANC_NO).
MDL_ENDPOINTS: tuple[str, ...] = ("getAPTLttotPblancMdl", "getRemndrLttotPblancMdl")
MANWON_PER_EOK = Decimal("10000")
_LEADING_NUMBER_RE = re.compile(r"\s*(\d+(?:\.\d+)?)")

FetchJson = Callable[[str, dict[str, Any]], dict[str, Any]]
CmpetKey = tuple[str, str]


@dataclass
class MdlSummary:
    """Per-notice aggregate of 주택형별 rows (Decimal only).

    `area_basis` (V2): EXCLUSIVE_M2 when every area came from HOUSE_TY (주택형 = 전용면적), SUPPLY_M2 when every area
    came from SUPLY_AR, UNKNOWN when none / mixed. `compare=False` keeps legacy equality semantics."""

    min_price_eok: Optional[Decimal] = None
    min_area_m2: Optional[Decimal] = None
    max_area_m2: Optional[Decimal] = None
    area_basis: str = field(default="UNKNOWN", compare=False)
    _basis_mixed: bool = field(default=False, compare=False, repr=False)

    def _add_basis(self, basis: str) -> None:
        if self._basis_mixed:
            return
        if self.min_area_m2 is None and self.max_area_m2 is None:
            self.area_basis = basis
        elif self.area_basis != basis:
            self.area_basis, self._basis_mixed = "UNKNOWN", True

    def add(self, price: Optional[Decimal], area: Optional[Decimal], basis: str = "UNKNOWN") -> None:
        if price is not None and (self.min_price_eok is None or price < self.min_price_eok):
            self.min_price_eok = price
        if area is not None:
            self._add_basis(basis)
            if self.min_area_m2 is None or area < self.min_area_m2:
                self.min_area_m2 = area
            if self.max_area_m2 is None or area > self.max_area_m2:
                self.max_area_m2 = area

    def merge(self, other: "MdlSummary") -> None:
        basis = "UNKNOWN" if other._basis_mixed else other.area_basis
        self.add(other.min_price_eok, other.min_area_m2, basis)
        self.add(None, other.max_area_m2, basis)


def parse_mdl_price_eok(value: Any) -> Optional[Decimal]:
    """LTTOT_TOP_AMOUNT (만원, "52,000" / " 52000 ") -> 억 Decimal. `<= 0`, "-", non-numeric, NaN/Inf -> None."""
    if value is None or isinstance(value, bool):
        return None
    manwon = to_decimal(str(value).replace(" ", ""))
    if manwon is None or manwon <= 0:
        return None
    return Decimal(str(manwon)) / MANWON_PER_EOK


def _positive_decimal(text: str) -> Optional[Decimal]:
    dec = to_decimal(text)
    return dec if dec is not None and dec > 0 else None


def parse_mdl_area_with_basis(rec: dict[str, Any]) -> tuple[Optional[Decimal], str]:
    """(area, basis): HOUSE_TY leading number -> EXCLUSIVE_M2 (주택형 = 전용면적); else SUPLY_AR -> SUPPLY_M2."""
    house_ty = rec.get("HOUSE_TY")
    if house_ty is not None and not isinstance(house_ty, bool):
        m = _LEADING_NUMBER_RE.match(str(house_ty))
        if m:
            area = _positive_decimal(m.group(1))
            if area is not None:
                return area, "EXCLUSIVE_M2"
    suply = rec.get("SUPLY_AR")
    if suply is None or isinstance(suply, bool):
        return None, "UNKNOWN"
    area = _positive_decimal(str(suply))
    return area, ("SUPPLY_M2" if area is not None else "UNKNOWN")


def parse_mdl_area(rec: dict[str, Any]) -> Optional[Decimal]:
    """Leading number of HOUSE_TY ("055.0000A" -> 55.0000, "084.9903C" -> 84.9903); else SUPLY_AR. Positive only."""
    return parse_mdl_area_with_basis(rec)[0]


def build_mdl_index(records: Iterable[Any]) -> dict[CmpetKey, MdlSummary]:
    """(HOUSE_MANAGE_NO, PBLANC_NO) -> MdlSummary. Rows without both keys are skipped (never keyed by name)."""
    index: dict[CmpetKey, MdlSummary] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        manage_no = _s(rec, "HOUSE_MANAGE_NO")
        pblanc_no = _s(rec, "PBLANC_NO")
        if not manage_no or not pblanc_no:
            continue
        price = parse_mdl_price_eok(rec.get("LTTOT_TOP_AMOUNT"))
        area, basis = parse_mdl_area_with_basis(rec)
        if price is None and area is None:
            continue
        index.setdefault((manage_no, pblanc_no), MdlSummary()).add(price, area, basis)
    return index


def get_service_key() -> str:
    return (os.environ.get("CHUNGYAK_API_KEY") or os.environ.get("DATA_GO_KR_SERVICE_KEY") or "").strip()


def get_competition_service_key() -> str:
    """CHUNGYAK_COMPETITION_API_KEY -> CHUNGYAK_API_KEY -> DATA_GO_KR_SERVICE_KEY (never logged)."""
    return (
        os.environ.get("CHUNGYAK_COMPETITION_API_KEY")
        or os.environ.get("CHUNGYAK_API_KEY")
        or os.environ.get("DATA_GO_KR_SERVICE_KEY")
        or ""
    ).strip()


def default_cmpet_fetch_json(endpoint: str, params: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    key = get_competition_service_key()
    if not key:
        raise RuntimeError("청약 경쟁률 API 키가 설정되지 않았습니다.")
    query = urllib.parse.urlencode({**params, "serviceKey": key})
    req = urllib.request.Request(f"{CMPET_API_BASE}/{endpoint}?{query}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https host
        return json.loads(resp.read().decode("utf-8"))


def parse_cmpet_rate(rec: dict[str, Any]) -> Optional[Decimal]:
    """Decimal competition rate for one 주택형 row (never float()).

    `CMPET_RATE` ("12.40", "12.4:1", "1,234.5") first; otherwise `REQ_CNT / SUPLY_HSHLDCO` when both are valid and
    supply > 0. Non-numeric tokens ("(△3)", "-", "미달") -> None (ignored)."""
    raw = rec.get("CMPET_RATE")
    if raw is not None and not isinstance(raw, bool):
        text = str(raw).strip()
        if text.endswith(":1"):
            text = text[:-2]
        rate = to_decimal(text)
        if rate is not None and rate >= 0:
            return rate
    req = to_decimal(rec.get("REQ_CNT"))
    supply = to_decimal(rec.get("SUPLY_HSHLDCO"))
    if req is None or supply is None or req < 0 or supply <= 0:
        return None
    return (req / supply).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def format_cmpet_summary(rate: Optional[Decimal]) -> str:
    if rate is None:
        return ""
    return f"최고 {decimal_text(rate)}:1"


def build_cmpet_index(records: Iterable[Any]) -> dict[CmpetKey, Decimal]:
    """(HOUSE_MANAGE_NO, PBLANC_NO) -> max Decimal rate. Rows without both keys are skipped (never keyed by name)."""
    index: dict[CmpetKey, Decimal] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        manage_no = _s(rec, "HOUSE_MANAGE_NO")
        pblanc_no = _s(rec, "PBLANC_NO")
        if not manage_no or not pblanc_no:
            continue
        rate = parse_cmpet_rate(rec)
        if rate is None:
            continue
        key = (manage_no, pblanc_no)
        cur = index.get(key)
        if cur is None or rate > cur:
            index[key] = rate
    return index


def default_fetch_json(endpoint: str, params: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    key = get_service_key()
    if not key:
        raise RuntimeError("청약홈 API 키(CHUNGYAK_API_KEY)가 설정되지 않았습니다.")
    query = urllib.parse.urlencode({**params, "serviceKey": key})
    req = urllib.request.Request(f"{API_BASE}/{endpoint}?{query}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https host
        return json.loads(resp.read().decode("utf-8"))


def _s(rec: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = rec.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _flag(rec: dict[str, Any], *keys: str) -> Optional[bool]:
    seen = False
    for k in keys:
        v = rec.get(k)
        if v is None or str(v).strip() == "":
            continue
        seen = True
        if str(v).strip().upper() in ("Y", "1", "TRUE"):
            return True
    return False if seen else None


def _int(value: Any) -> Optional[int]:
    dec = to_decimal(value)
    return int(dec) if dec is not None else None


def classify_notice_type(source: str, rec: dict[str, Any]) -> Optional[NoticeType]:
    secd = _s(rec, "HOUSE_SECD")
    secd_nm = _s(rec, "HOUSE_SECD_NM")
    dtl = _s(rec, "HOUSE_DTL_SECD", "HOUSE_DTL_SECD_NM")
    if source == "APT":
        if dtl in ("03",) or "국민" in dtl or "공공" in secd_nm:
            return NoticeType.PUBLIC
        return NoticeType.APT_GENERAL
    if source == "REMNDR":
        if secd == "06" or "취소" in secd_nm or "재공급" in secd_nm:
            return NoticeType.CANCEL_RE
        return NoticeType.MOOSUNWI
    if source == "OPT":
        return NoticeType.IMUI
    if source == "URBTY_OFCTL":
        return NoticeType.APT_GENERAL
    return None


def classify_house_type(source: str, rec: dict[str, Any]) -> HouseType:
    if source != "URBTY_OFCTL":
        return HouseType.APT
    name = _s(rec, "HOUSE_SECD_NM", "HOUSE_DTL_SECD_NM")
    if "도시형" in name:
        return HouseType.URBAN_LIFE
    return HouseType.OFFICETEL


def parse_special_types(rec: dict[str, Any]) -> list[str]:
    """Reads explicit `SPSPLY_TYPES` (comma list) or per-type household counts (`*_HSHLDCO` > 0)."""
    explicit = rec.get("SPSPLY_TYPES")
    found: set[str] = set()
    if isinstance(explicit, (list, tuple)):
        found |= {str(x).strip().upper() for x in explicit}
    elif isinstance(explicit, str) and explicit.strip():
        found |= {x.strip().upper() for x in explicit.split(",")}
    count_fields = {
        "NEWLYWED": "NWWDS_HSHLDCO",
        "FIRST_LIFE": "LFE_FRST_HSHLDCO",
        "MULTI_CHILD": "MNYCH_HSHLDCO",
        "ELDERLY_PARENT": "OLD_PARNTS_SUPORT_HSHLDCO",
        "NEWBORN": "NWBB_HSHLDCO",
        "YOUTH": "YGMN_HSHLDCO",
    }
    for code, fld in count_fields.items():
        n = _int(rec.get(fld))
        if n is not None and n > 0:
            found.add(code)
    return sorted(c for c in found if c in SPECIAL_SUPPLY_TYPES)


def parse_record(source: str, rec: dict[str, Any], *, is_sample: bool = False) -> Optional[ChungyakNotice]:
    notice_type = classify_notice_type(source, rec)
    manage_no = _s(rec, "HOUSE_MANAGE_NO")
    pblanc_no = _s(rec, "PBLANC_NO") or manage_no
    name = _s(rec, "HOUSE_NM")
    if notice_type is None or not manage_no or not name:
        return None
    house_type = classify_house_type(source, rec)
    prefix = notice_type.value if house_type == HouseType.APT else house_type.value
    address = _s(rec, "HSSPLY_ADRES")
    sido = normalize_sido(_s(rec, "SUBSCRPT_AREA_CODE_NM")) or normalize_sido(address)
    sigungu = None
    parts = address.split()
    if len(parts) >= 2:
        sigungu = parts[1]
    regulated = _flag(rec, "SPECLT_RDN_EARTH_AT", "MDAT_TRGET_AREA_SECD")
    notice = ChungyakNotice(
        notice_key=f"{prefix}:{manage_no}:{pblanc_no}",
        notice_type=notice_type,
        house_type=house_type,
        house_manage_no=manage_no,
        pblanc_no=pblanc_no,
        house_name=name,
        region_sido=sido,
        region_sigungu=sigungu,
        address=address,
        supply_households=_int(rec.get("TOT_SUPLY_HSHLDCO")),
        announce_date=parse_date(rec.get("RCRIT_PBLANC_DE")),
        receipt_start=parse_date(rec.get("RCEPT_BGNDE") or rec.get("SUBSCRPT_RCEPT_BGNDE")),
        receipt_end=parse_date(rec.get("RCEPT_ENDDE") or rec.get("SUBSCRPT_RCEPT_ENDDE")),
        winner_date=parse_date(rec.get("PRZWNER_PRESNATN_DE")),
        homepage_url=_s(rec, "PBLANC_URL", "HMPG_ADRES"),
        min_area_m2=to_decimal(rec.get("MIN_SUPLY_AR")),
        max_area_m2=to_decimal(rec.get("MAX_SUPLY_AR")),
        min_price_eok=to_decimal(rec.get("MIN_PRICE_EOK")),
        is_regulated=regulated,
        special_supply_types=parse_special_types(rec),
        is_sample=is_sample,
        move_in_ym=normalize_move_in_ym(rec.get("MVN_PREARNGE_YM")),  # additive sidecar; not in content_hash
    )
    if notice.min_area_m2 is not None or notice.max_area_m2 is not None:
        notice.area_basis = "SUPPLY_M2"  # Detail MIN/MAX_SUPLY_AR = 공급면적 (V2; not in content_hash)
    return notice.ensure_hash()


class ChungyakCollector:
    def __init__(
        self,
        fetch_json: Optional[FetchJson] = None,
        per_page: int = 100,
        *,
        fetch_cmpet_json: Optional[FetchJson] = None,
        cmpet_per_page: int = 1000,
        fetch_mdl_json: Optional[FetchJson] = None,
        mdl_per_page: int = 1000,
        mdl_max_pages: int = 30,
        detail_max_pages: int = 20,
    ) -> None:
        self.detail_max_pages = max(1, int(detail_max_pages))
        self.fetch_json = fetch_json or default_fetch_json
        # 주택형별 상세 shares API_BASE with the detail endpoints, so it defaults to the (possibly injected) fetch_json.
        self.fetch_mdl_json = fetch_mdl_json or self.fetch_json
        self.mdl_per_page = max(1, int(mdl_per_page))
        self.mdl_max_pages = max(1, int(mdl_max_pages))
        # An injected `fetch_json` also serves the 경쟁률 endpoints (distinct endpoint names) unless a dedicated
        # fetcher is given, so a fake fetcher can never fall through to the real network.
        if fetch_cmpet_json is not None:
            self.fetch_cmpet_json = fetch_cmpet_json
        elif fetch_json is not None:
            self.fetch_cmpet_json = fetch_json
        else:
            self.fetch_cmpet_json = default_cmpet_fetch_json
        self.per_page = max(1, int(per_page))
        self.cmpet_per_page = cmpet_per_page

    def fetch_competition_index(self) -> dict[CmpetKey, Decimal]:
        """One call per 경쟁률 endpoint (no N+1). Fail-Open: any error -> that endpoint contributes nothing."""
        if self.fetch_cmpet_json is default_cmpet_fetch_json and not get_competition_service_key():
            logger.warning("청약 경쟁률 API 키 미설정: 경쟁률 없이 계속 진행 (Fail-Open)")
            return {}
        index: dict[CmpetKey, Decimal] = {}
        for source, endpoint in CMPET_ENDPOINTS.items():
            params: dict[str, Any] = {"page": 1, "perPage": self.cmpet_per_page, "returnType": "JSON"}
            try:
                payload = self.fetch_cmpet_json(endpoint, params)
                if not isinstance(payload, dict):
                    raise ValueError("invalid payload")
                rows = payload.get("data") or []
                if not isinstance(rows, list):
                    raise ValueError("invalid data")
                part = build_cmpet_index(rows)
            except Exception as exc:  # network / quota / bad JSON: Fail-Open, never crash the cron tick
                logger.warning("청약 경쟁률 %s 수집 실패 (Fail-Open): %s", source, type(exc).__name__)
                continue
            for key, rate in part.items():
                cur = index.get(key)
                if cur is None or rate > cur:
                    index[key] = rate
        return index

    @staticmethod
    def apply_competition(notices: Iterable[ChungyakNotice], index: dict[CmpetKey, Decimal]) -> None:
        """Attaches max rate + summary by (house_manage_no, pblanc_no). content_hash is not touched."""
        for n in notices:
            rate = index.get((n.house_manage_no, n.pblanc_no))
            n.max_cmpet_rate = rate
            n.cmpet_summary = format_cmpet_summary(rate)

    def _fetch_mdl_endpoint(self, endpoint: str, wanted: set[CmpetKey]) -> dict[CmpetKey, MdlSummary]:
        """All pages of one Mdl endpoint (bounded by `mdl_max_pages`). Any error -> raises (caller Fail-Open drops
        the whole endpoint so a partial page set never yields a wrong min/max)."""
        index: dict[CmpetKey, MdlSummary] = {}
        last_page_keys: set[CmpetKey] = set()
        for page in range(1, self.mdl_max_pages + 1):
            params: dict[str, Any] = {"page": page, "perPage": self.mdl_per_page, "returnType": "JSON"}
            payload = self.fetch_mdl_json(endpoint, params)
            if not isinstance(payload, dict):
                raise ValueError("invalid payload")
            rows = payload.get("data") or []
            if not isinstance(rows, list):
                raise ValueError("invalid data")
            part = build_mdl_index(rows)
            last_page_keys = set(part)
            for key, summary in part.items():
                if key in wanted:
                    index.setdefault(key, MdlSummary()).merge(summary)
            total = to_decimal(payload.get("totalCount"))
            if len(rows) < self.mdl_per_page or (total is not None and page * self.mdl_per_page >= total):
                return index
        # Page cap hit with more rows remaining: a notice on the last page may continue on the next one, so its
        # aggregate could be partial -> drop those keys (they keep Detail/DB values).
        logger.warning("청약홈 주택형 %s 페이지 상한(%d) 도달: 일부 공고 분양가 보강 생략", endpoint, self.mdl_max_pages)
        for key in last_page_keys:
            index.pop(key, None)
        return index

    def fetch_mdl_index(self, wanted: Iterable[CmpetKey]) -> dict[CmpetKey, MdlSummary]:
        """Batch 주택형별 상세 for `wanted` keys: one paginated pass per endpoint, independent of notice count.
        Fail-Open: a failing endpoint contributes nothing (stored DB price/area are then preserved by upsert)."""
        wanted_set = set(wanted)
        index: dict[CmpetKey, MdlSummary] = {}
        if not wanted_set:
            return index
        for endpoint in MDL_ENDPOINTS:
            try:
                part = self._fetch_mdl_endpoint(endpoint, wanted_set)
            except Exception as exc:  # network / quota / bad JSON: Fail-Open, never crash the cron tick
                logger.warning("청약홈 주택형 %s 수집 실패 (Fail-Open): %s", endpoint, type(exc).__name__)
                continue
            for key, summary in part.items():
                index.setdefault(key, MdlSummary()).merge(summary)
        return index

    @staticmethod
    def apply_mdl(notices: Iterable[ChungyakNotice], index: dict[CmpetKey, MdlSummary]) -> None:
        """Overrides price/area only with values Mdl actually provided; otherwise keeps the Detail values (usually
        None -> upsert preserves the stored DB values). content_hash is unaffected (price/area are outside it)."""
        for n in notices:
            summary = index.get((n.house_manage_no, n.pblanc_no))
            if summary is None:
                continue
            if summary.min_price_eok is not None:
                n.min_price_eok = summary.min_price_eok
            if summary.min_area_m2 is not None:
                n.min_area_m2 = summary.min_area_m2
            if summary.max_area_m2 is not None:
                n.max_area_m2 = summary.max_area_m2
            if summary.min_area_m2 is not None or summary.max_area_m2 is not None:
                n.area_basis = summary.area_basis  # V2 실거래 면적 기준 (not in content_hash)

    def sources(self, include_officetel: bool = False) -> list[str]:
        base = ["APT", "REMNDR", "OPT"]
        return base + (["URBTY_OFCTL"] if include_officetel else [])

    def _fetch_detail_source(self, source: str, since: Optional[date]) -> list[ChungyakNotice]:
        """All pages of one Detail endpoint (bounded by `detail_max_pages`). Each row is a self-contained notice, so
        an error on page N keeps pages 1..N-1 (Fail-Open) and stops this source; it never crashes the cron tick."""
        out: list[ChungyakNotice] = []
        seen: set[CmpetKey] = set()
        per_page = self.per_page
        for page in range(1, self.detail_max_pages + 1):
            params: dict[str, Any] = {"page": page, "perPage": per_page, "returnType": "JSON"}
            if since is not None:
                params["cond[RCRIT_PBLANC_DE::GTE]"] = since.isoformat()
            try:
                payload = self.fetch_json(ENDPOINTS[source], params)
                if not isinstance(payload, dict):
                    raise ValueError("invalid payload")
                rows = payload.get("data") or []
                if not isinstance(rows, list):
                    raise ValueError("invalid data")
            except Exception as exc:  # network / quota / bad JSON: keep earlier pages, stop this source
                logger.warning("청약홈 %s 수집 실패 (page %d): %s", source, page, type(exc).__name__)
                return out
            added = 0
            for rec in rows:
                if not isinstance(rec, dict):
                    continue
                notice = parse_record(source, rec)
                if notice is None:
                    continue
                key = (notice.house_manage_no, notice.pblanc_no)
                if key in seen:
                    continue
                seen.add(key)
                out.append(notice)
                added += 1
            total = to_decimal(payload.get("totalCount"))
            if len(rows) < per_page or (total is not None and page * per_page >= total):
                return out
            if added == 0:  # full page with nothing new: the endpoint is not advancing -> stop (no busy loop)
                return out
        logger.warning("청약홈 %s 페이지 상한(%d) 도달: 이후 공고 생략", source, self.detail_max_pages)
        return out

    def fetch(self, since: Optional[date] = None, include_officetel: bool = False) -> list[ChungyakNotice]:
        notices: list[ChungyakNotice] = []
        for source in self.sources(include_officetel):
            notices.extend(self._fetch_detail_source(source, since))
        if notices:
            try:
                mdl_index = self.fetch_mdl_index((n.house_manage_no, n.pblanc_no) for n in notices)
            except Exception as exc:  # defensive: Mdl enrichment must never block notice collection
                logger.warning("청약홈 주택형 처리 실패 (Fail-Open): %s", type(exc).__name__)
                mdl_index = {}
            self.apply_mdl(notices, mdl_index)
            try:
                index = self.fetch_competition_index()
            except Exception as exc:  # defensive: competition data must never block notice collection
                logger.warning("청약 경쟁률 처리 실패 (Fail-Open): %s", type(exc).__name__)
                index = {}
            self.apply_competition(notices, index)
        return notices

    @staticmethod
    def store(db: Any, notices: Iterable[ChungyakNotice]) -> dict[str, list[ChungyakNotice]]:
        result: dict[str, list[ChungyakNotice]] = {"NEW": [], "AMENDED": [], "UNCHANGED": []}
        for n in notices:
            result[db.upsert_notice(n)].append(n)
        return result


# ---------------------------------------------------------------------------------------------------------
# Sample fixtures (is_sample=1): used by `--demo` / `--seed-sample` / tests only. Live dispatch excludes them.
# ---------------------------------------------------------------------------------------------------------
SAMPLE_RECORDS: list[tuple[str, dict[str, Any]]] = [
    ("APT", {
        "HOUSE_MANAGE_NO": "2026910001", "PBLANC_NO": "2026910001", "HOUSE_NM": "[샘플] 한강 리버뷰 자이",
        "HOUSE_SECD": "01", "HOUSE_SECD_NM": "APT", "HOUSE_DTL_SECD": "01", "SUBSCRPT_AREA_CODE_NM": "서울",
        "HSSPLY_ADRES": "서울특별시 마포구 상암동 1-1", "TOT_SUPLY_HSHLDCO": "412",
        "RCRIT_PBLANC_DE": "2026-11-20", "RCEPT_BGNDE": "2026-12-01", "RCEPT_ENDDE": "2026-12-03",
        "PRZWNER_PRESNATN_DE": "2026-12-10", "PBLANC_URL": "https://www.applyhome.co.kr",
        "SPECLT_RDN_EARTH_AT": "Y", "MIN_SUPLY_AR": "59.9", "MAX_SUPLY_AR": "84.9", "MIN_PRICE_EOK": "9.8",
        "NWWDS_HSHLDCO": "40", "LFE_FRST_HSHLDCO": "20", "MNYCH_HSHLDCO": "10", "MVN_PREARNGE_YM": "202905",
    }),
    ("APT", {
        "HOUSE_MANAGE_NO": "2026910002", "PBLANC_NO": "2026910002", "HOUSE_NM": "[샘플] 동탄 센트럴 푸르지오",
        "HOUSE_SECD": "01", "HOUSE_SECD_NM": "APT", "HOUSE_DTL_SECD": "01", "SUBSCRPT_AREA_CODE_NM": "경기",
        "HSSPLY_ADRES": "경기도 화성시 오산동 100", "TOT_SUPLY_HSHLDCO": "850",
        "RCRIT_PBLANC_DE": "2026-11-21", "RCEPT_BGNDE": "2026-12-02", "RCEPT_ENDDE": "2026-12-04",
        "PRZWNER_PRESNATN_DE": "2026-12-11", "PBLANC_URL": "https://www.applyhome.co.kr",
        "SPECLT_RDN_EARTH_AT": "N", "MDAT_TRGET_AREA_SECD": "N", "MIN_SUPLY_AR": "74.5", "MAX_SUPLY_AR": "101.8",
        "MIN_PRICE_EOK": "5.2", "NWWDS_HSHLDCO": "120", "NWBB_HSHLDCO": "30", "MVN_PREARNGE_YM": "2028-11",
    }),
    ("APT", {
        "HOUSE_MANAGE_NO": "2026910003", "PBLANC_NO": "2026910003", "HOUSE_NM": "[샘플] 3기 신도시 공공분양",
        "HOUSE_SECD": "01", "HOUSE_SECD_NM": "APT", "HOUSE_DTL_SECD": "03", "SUBSCRPT_AREA_CODE_NM": "인천",
        "HSSPLY_ADRES": "인천광역시 계양구 박촌동 50", "TOT_SUPLY_HSHLDCO": "600",
        "RCRIT_PBLANC_DE": "2026-11-22", "RCEPT_BGNDE": "2026-12-05", "RCEPT_ENDDE": "2026-12-09",
        "PRZWNER_PRESNATN_DE": "2026-12-18", "PBLANC_URL": "https://www.applyhome.co.kr",
        "SPECLT_RDN_EARTH_AT": "N", "MIN_SUPLY_AR": "55", "MAX_SUPLY_AR": "84", "MIN_PRICE_EOK": "4.1",
        "SPSPLY_TYPES": "YOUTH,NEWBORN,NEWLYWED",
    }),
    ("REMNDR", {
        "HOUSE_MANAGE_NO": "2026910004", "PBLANC_NO": "2026910004", "HOUSE_NM": "[샘플] 해운대 오션 무순위",
        "HOUSE_SECD": "04", "HOUSE_SECD_NM": "무순위", "SUBSCRPT_AREA_CODE_NM": "부산",
        "HSSPLY_ADRES": "부산광역시 해운대구 우동 77", "TOT_SUPLY_HSHLDCO": "3",
        "RCRIT_PBLANC_DE": "2026-11-23", "RCEPT_BGNDE": "2026-11-30", "RCEPT_ENDDE": "2026-11-30",
        "PRZWNER_PRESNATN_DE": "2026-12-03", "PBLANC_URL": "https://www.applyhome.co.kr",
        "MIN_SUPLY_AR": "84.9", "MAX_SUPLY_AR": "84.9", "MIN_PRICE_EOK": "7.4",
    }),
    ("URBTY_OFCTL", {
        "HOUSE_MANAGE_NO": "2026910005", "PBLANC_NO": "2026910005", "HOUSE_NM": "[샘플] 강남 오피스텔 레지던스",
        "HOUSE_SECD": "02", "HOUSE_SECD_NM": "오피스텔", "SUBSCRPT_AREA_CODE_NM": "서울",
        "HSSPLY_ADRES": "서울특별시 강남구 역삼동 9", "TOT_SUPLY_HSHLDCO": "120",
        "RCRIT_PBLANC_DE": "2026-11-23", "RCEPT_BGNDE": "2026-12-01", "RCEPT_ENDDE": "2026-12-02",
        "PBLANC_URL": "https://www.applyhome.co.kr", "MIN_PRICE_EOK": "4.5",
    }),
]


# Offline 경쟁률 fixture rows (`--demo` only). Note "9.5" vs "12.40": the max is chosen by Decimal, not by string.
SAMPLE_CMPET_RECORDS: list[dict[str, Any]] = [
    {"HOUSE_MANAGE_NO": "2026910001", "PBLANC_NO": "2026910001", "HOUSE_TY": "059.9000A", "CMPET_RATE": "9.5"},
    {"HOUSE_MANAGE_NO": "2026910001", "PBLANC_NO": "2026910001", "HOUSE_TY": "084.9000A", "CMPET_RATE": "12.40"},
    {"HOUSE_MANAGE_NO": "2026910002", "PBLANC_NO": "2026910002", "HOUSE_TY": "074.5000A",
     "REQ_CNT": "1,530", "SUPLY_HSHLDCO": "120"},
    {"HOUSE_MANAGE_NO": "2026910004", "PBLANC_NO": "2026910004", "HOUSE_TY": "084.9000A", "CMPET_RATE": "(△2)"},
]


def sample_competition_index() -> dict[CmpetKey, Decimal]:
    return build_cmpet_index(dict(r) for r in SAMPLE_CMPET_RECORDS)


def sample_notices() -> list[ChungyakNotice]:
    out: list[ChungyakNotice] = []
    for source, rec in SAMPLE_RECORDS:
        n = parse_record(source, dict(rec), is_sample=True)
        if n is not None:
            out.append(n)
    return out
