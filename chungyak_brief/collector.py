"""청약홈 (한국부동산원 ApplyhomeInfoDetailSvc) OpenAPI collector.

- Notice kinds: APT_GENERAL / PUBLIC (APT 분양정보), MOOSUNWI / CANCEL_RE (무순위·잔여세대), IMUI (임의공급).
- 오피스텔·도시형생활주택 endpoint is fetched only with explicit opt-in (`include_officetel=True`).
- Each notice gets a deterministic `content_hash` (canonical JSON, sorted keys) so 정정공고 are detected as AMENDED.
- Network access goes through an injectable `fetch_json` callable; tests / `--demo` never touch the network.
- The service key is read from env (`CHUNGYAK_API_KEY` -> `DATA_GO_KR_SERVICE_KEY`) and never logged.
- 경쟁률 (ApplyhomeInfoCmpetRtSvc) is fetched once per batch and is Fail-Open: missing key / API error leaves
  `max_cmpet_rate=None, cmpet_summary=""`. These fields never enter `content_hash`.
"""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
import json
import logging
import os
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

FetchJson = Callable[[str, dict[str, Any]], dict[str, Any]]
CmpetKey = tuple[str, str]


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
    return notice.ensure_hash()


class ChungyakCollector:
    def __init__(
        self,
        fetch_json: Optional[FetchJson] = None,
        per_page: int = 100,
        *,
        fetch_cmpet_json: Optional[FetchJson] = None,
        cmpet_per_page: int = 1000,
    ) -> None:
        self.fetch_json = fetch_json or default_fetch_json
        # An injected `fetch_json` also serves the 경쟁률 endpoints (distinct endpoint names) unless a dedicated
        # fetcher is given, so a fake fetcher can never fall through to the real network.
        if fetch_cmpet_json is not None:
            self.fetch_cmpet_json = fetch_cmpet_json
        elif fetch_json is not None:
            self.fetch_cmpet_json = fetch_json
        else:
            self.fetch_cmpet_json = default_cmpet_fetch_json
        self.per_page = per_page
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

    def sources(self, include_officetel: bool = False) -> list[str]:
        base = ["APT", "REMNDR", "OPT"]
        return base + (["URBTY_OFCTL"] if include_officetel else [])

    def fetch(self, since: Optional[date] = None, include_officetel: bool = False) -> list[ChungyakNotice]:
        notices: list[ChungyakNotice] = []
        for source in self.sources(include_officetel):
            params: dict[str, Any] = {"page": 1, "perPage": self.per_page, "returnType": "JSON"}
            if since is not None:
                params["cond[RCRIT_PBLANC_DE::GTE]"] = since.isoformat()
            try:
                payload = self.fetch_json(ENDPOINTS[source], params)
            except Exception as exc:  # network / quota: skip this source, never crash the cron tick
                logger.warning("청약홈 %s 수집 실패: %s", source, type(exc).__name__)
                continue
            for rec in payload.get("data") or []:
                if not isinstance(rec, dict):
                    continue
                notice = parse_record(source, rec)
                if notice is not None:
                    notices.append(notice)
        if notices:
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
