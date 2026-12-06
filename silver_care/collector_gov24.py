"""보조금24 (행정안전부 공공서비스 OpenAPI, api.odcloud.kr/api/gov24/v3) collector for SilverCare.

- serviceList: 서비스 목록 (키워드 `cond[서비스명::LIKE]` 조회 + 클라이언트 측 고령자 필터).
- supportConditions: 서비스별 지원조건 (JA0110 대상연령 시작 / JA0111 대상연령 종료).
- API key: GOV24_API_KEY → DATA_GO_KR_API_KEY → DATA_GO_KR_SERVICE_KEY (never logged).
  No key → no network call, sync run recorded as SKIPPED_NO_API_KEY.
- Baseline: the very first load (no GOV24 row yet) never emits notification events (스팸 방지).
Standard library only; `opener` is injectable for tests (same contract as urllib.request.urlopen).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import urllib.parse
import urllib.request
from datetime import date, datetime
from typing import Any, Callable, Iterable, Optional

from silver_care.models import (
    BenefitCategory,
    BenefitSource,
    JurisdictionType,
    ReviewStatus,
    SilverBenefit,
    TargetIncome,
    TargetLiving,
)

logger = logging.getLogger(__name__)

API_BASE = "https://api.odcloud.kr/api/gov24/v3"
PER_PAGE = 100
SUPPORT_LOOKUP_LIMIT = 60  # supportConditions 개별 조회 상한 (1회 sync)
DEFAULT_MIN_AGE = 65

SENIOR_KEYWORDS: tuple[str, ...] = ("노인", "어르신", "고령", "기초연금", "치매", "장기요양", "경로")
YOUTH_ONLY_KEYWORDS: tuple[str, ...] = ("아동", "청년", "창업", "영유아", "청소년", "임산부", "학생", "신혼")
SEARCH_KEYWORDS: tuple[str, ...] = SENIOR_KEYWORDS

STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"
STATUS_SKIPPED_NO_API_KEY = "SKIPPED_NO_API_KEY"

_AGE_TEXT_RE = re.compile(r"(?:만\s*)?(\d{2})\s*세\s*이상")
_DATE_RE = re.compile(r"(\d{4})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})")

# 소관기관명 앞머리 → 시도 코드 (지자체 공고 지역 판정)
_SIDO_PREFIXES: dict[str, str] = {
    "서울": "11", "부산": "26", "대구": "27", "인천": "28", "광주": "29", "대전": "30", "울산": "31",
    "세종": "36", "경기": "41", "충청북도": "43", "충북": "43", "충청남도": "44", "충남": "44",
    "전라남도": "46", "전남": "46", "경상북도": "47", "경북": "47", "경상남도": "48", "경남": "48",
    "제주": "50", "강원": "51", "전북": "52", "전라북도": "52",
}

_CATEGORY_MAP: tuple[tuple[str, str], ...] = (
    ("보건", BenefitCategory.MEDICAL.value),
    ("의료", BenefitCategory.MEDICAL.value),
    ("주거", BenefitCategory.HOUSING.value),
    ("안전", BenefitCategory.HOUSING.value),
    ("생활안정", BenefitCategory.FINANCE.value),
    ("고용", BenefitCategory.FINANCE.value),
)


def get_gov24_api_key() -> str:
    return (
        os.environ.get("GOV24_API_KEY")
        or os.environ.get("DATA_GO_KR_API_KEY")
        or os.environ.get("DATA_GO_KR_SERVICE_KEY")
        or ""
    ).strip()


# ── Parsing helpers ───────────────────────────────────────────
def _text(item: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = item.get(k)
        if v is not None and str(v).strip():
            return " ".join(str(v).split())
    return ""


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if 0 <= n <= 130 else None


def service_id_of(item: dict[str, Any]) -> str:
    return _text(item, "서비스ID", "SVC_ID", "svcId")


def parse_application_period(text: str) -> tuple[str, str, str]:
    """'2026.01.02 ~ 2026.12.31' → ('2026-01-02', '2026-12-31', 'HIGH').
    Single date → ('', date, 'MEDIUM'). 상시/미상 → ('', '', 'NONE')."""
    found: list[str] = []
    for y, m, d in _DATE_RE.findall(str(text or "")):
        try:
            found.append(date(int(y), int(m), int(d)).isoformat())
        except ValueError:
            continue
    if len(found) >= 2:
        start, end = found[0], found[1]
        if start > end:
            start, end = end, start
        return start, end, "HIGH"
    if len(found) == 1:
        return "", found[0], "MEDIUM"
    return "", "", "NONE"


def is_senior_service(item: dict[str, Any], conditions: Optional[dict[str, Any]] = None) -> bool:
    """고령자 대상 여부: 연령 조건(JA0110/JA0111) 또는 노인·어르신·고령·기초연금·치매·장기요양·경로 키워드.
    아동·청년·창업 전용(서비스명에 해당 키워드 + 고령 키워드 없음)은 제외."""
    conditions = conditions or {}
    name = _text(item, "서비스명", "SVC_NM")
    target = _text(item, "지원대상")
    field = _text(item, "서비스분야")
    age_from = _int_or_none(conditions.get("JA0110"))
    age_to = _int_or_none(conditions.get("JA0111"))
    if age_to is not None and age_to < 60:
        return False
    name_senior = any(k in name for k in SENIOR_KEYWORDS)
    if any(k in name for k in YOUTH_ONLY_KEYWORDS) and not name_senior:
        return False
    if age_from is not None and age_from >= 60:
        return True
    return name_senior or any(k in target for k in SENIOR_KEYWORDS) or any(k in field for k in SENIOR_KEYWORDS)


def _region_of(agency: str, agency_type: str) -> tuple[str, str]:
    """→ (jurisdiction_type, region_code). 중앙행정기관/공공기관은 전국."""
    if agency_type and not any(k in agency_type for k in ("지자체", "지방")):
        return JurisdictionType.NATIONAL.value, "ALL"
    for prefix, code in _SIDO_PREFIXES.items():
        if agency.startswith(prefix):
            return JurisdictionType.LOCAL.value, code
    if agency_type:
        return JurisdictionType.LOCAL.value, "ALL"
    return JurisdictionType.NATIONAL.value, "ALL"


def _category_of(field: str) -> str:
    for key, cat in _CATEGORY_MAP:
        if key in field:
            return cat
    return BenefitCategory.SOCIAL.value


def content_hash_of(item: dict[str, Any], conditions: Optional[dict[str, Any]] = None) -> str:
    keys = ("서비스명", "지원대상", "선정기준", "지원내용", "신청방법", "신청기한", "소관기관명", "접수기관", "전화문의")
    payload = {k: _text(item, k) for k in keys}
    payload["JA0110"] = (conditions or {}).get("JA0110")
    payload["JA0111"] = (conditions or {}).get("JA0111")
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def to_silver_benefit(item: dict[str, Any], conditions: Optional[dict[str, Any]] = None) -> Optional[SilverBenefit]:
    """Maps one serviceList row (+ supportConditions row) to a GOV24 SilverBenefit; None if not senior / invalid."""
    sid = service_id_of(item)
    title = _text(item, "서비스명", "SVC_NM")
    if not sid or not title or not is_senior_service(item, conditions):
        return None
    conditions = conditions or {}
    target = _text(item, "지원대상")
    age_from = _int_or_none(conditions.get("JA0110"))
    age_to = _int_or_none(conditions.get("JA0111"))
    text_age = _AGE_TEXT_RE.search(target)
    has_age_evidence = (age_from is not None and age_from >= 50) or text_age is not None
    if age_from is not None and age_from >= 50:
        min_age = age_from
    elif text_age is not None and 50 <= int(text_age.group(1)) <= 90:
        min_age = int(text_age.group(1))
    else:
        min_age = DEFAULT_MIN_AGE
    max_age = age_to if age_to is not None and age_to < 120 and age_to >= min_age else None
    name_senior = any(k in title for k in SENIOR_KEYWORDS)
    review = ReviewStatus.APPROVED.value if (has_age_evidence or name_senior) else ReviewStatus.REVIEW_REQUIRED.value
    agency = _text(item, "소관기관명") or "보조금24"
    jurisdiction, region = _region_of(agency, _text(item, "소관기관유형"))
    period = _text(item, "신청기한") or "기관 문의"
    start, end, confidence = parse_application_period(period)
    support = _text(item, "지원내용", "서비스목적요약") or "공고 원문 확인"
    url = _text(item, "상세조회URL")
    return SilverBenefit(
        id=0,
        title=title[:80],
        jurisdiction_type=jurisdiction,
        category=_category_of(_text(item, "서비스분야")),
        min_age=min_age,
        target_income=TargetIncome.ALL.value,
        target_living=TargetLiving.ANY.value,
        support_amount=support[:120],
        is_pre_approval_required=False,
        requires_prescription=False,
        region_code=region,
        agency_name=(_text(item, "접수기관") or agency)[:60],
        application_period=period[:80],
        detail_guide=(_text(item, "서비스목적요약") or support)[:300],
        phone_script=f"보조금24 '{title[:40]}' 신청 대상과 서류를 여쭤보려고요.",
        parent_msg_template="{alias}, " + f"'{title[:40]}' 신청할 수 있는지 제가 알아볼게요.",
        source_url=url if url.startswith("https://") else "",
        source_agency=agency[:60],
        verified_at=date.today().isoformat(),
        source=BenefitSource.GOV24_API.value,
        external_service_id=sid,
        content_hash=content_hash_of(item, conditions),
        application_start=start,
        application_end=end,
        deadline_confidence=confidence,
        review_status=review,
        max_age=max_age,
    )


# ── HTTP client ───────────────────────────────────────────────
class Gov24Client:
    def __init__(self, api_key: str, opener: Optional[Callable[..., Any]] = None, timeout: float = 15.0):
        # data.go.kr 'Encoding' 키도 허용: 한 번 디코딩 후 urlencode (이중 인코딩 방지)
        self.api_key = urllib.parse.unquote(api_key)
        self._open = opener or urllib.request.urlopen
        self.timeout = timeout

    def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urllib.parse.urlencode({**params, "serviceKey": self.api_key, "returnType": "JSON"})
        req = urllib.request.Request(f"{API_BASE}/{path}?{query}", headers={"Accept": "application/json"})
        with self._open(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("unexpected gov24 response")
        return body

    def service_list(self, page: int, keyword: str = "", per_page: int = PER_PAGE) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "perPage": per_page}
        if keyword:
            params["cond[서비스명::LIKE]"] = keyword
        return self._get("serviceList", params)

    def support_conditions(self, service_id: str) -> dict[str, Any]:
        body = self._get("supportConditions", {"page": 1, "perPage": 1, "cond[서비스ID::EQ]": service_id})
        rows = body.get("data") or []
        return rows[0] if rows and isinstance(rows[0], dict) else {}


def fetch_senior_services(
    client: Gov24Client, max_pages: int = 3, keywords: Iterable[str] = SEARCH_KEYWORDS
) -> tuple[list[SilverBenefit], dict[str, Any], int]:
    """Returns (benefits, raw payload by service id, pages fetched). Dedupes by 서비스ID."""
    rows: dict[str, dict[str, Any]] = {}
    pages = 0
    for kw in keywords:
        for page in range(1, max(1, int(max_pages)) + 1):
            body = client.service_list(page, kw)
            pages += 1
            data = [d for d in (body.get("data") or []) if isinstance(d, dict)]
            for item in data:
                sid = service_id_of(item)
                if sid and sid not in rows:
                    rows[sid] = item
            total = int(body.get("matchCount") or body.get("totalCount") or 0)
            if len(data) < PER_PAGE or page * PER_PAGE >= total:
                break
    candidates = [(sid, item) for sid, item in rows.items() if is_senior_service(item)]
    benefits: list[SilverBenefit] = []
    raw: dict[str, Any] = {}
    for n, (sid, item) in enumerate(candidates):
        conditions: dict[str, Any] = {}
        if n < SUPPORT_LOOKUP_LIMIT:
            try:
                conditions = client.support_conditions(sid)
            except Exception as exc:  # noqa: BLE001 - one bad lookup must not drop the batch
                logger.info("gov24 supportConditions %s failed: %s", sid, type(exc).__name__)
        b = to_silver_benefit(item, conditions)
        if b is not None:
            benefits.append(b)
            raw[sid] = {"service": item, "conditions": conditions}
    return benefits, raw, pages


def sync_gov24_benefits(
    db: Any, api_key: Optional[str] = None, opener: Optional[Callable[..., Any]] = None, max_pages: int = 3,
    keywords: Iterable[str] = SEARCH_KEYWORDS,
) -> dict[str, Any]:
    """Collect → upsert → record silver_gov24_sync_runs. Never raises; returns a summary dict."""
    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    key = (api_key if api_key is not None else get_gov24_api_key()).strip()
    if not key:
        db.record_sync_run(STATUS_SKIPPED_NO_API_KEY, started_at=started,
                           error_message="GOV24_API_KEY / DATA_GO_KR_API_KEY 미설정")
        return {"status": STATUS_SKIPPED_NO_API_KEY, "pages": 0, "fetched": 0, "inserted": 0, "updated": 0,
                "events": 0, "baseline": False}
    baseline = db.count_gov24_rows() == 0
    try:
        benefits, raw, pages = fetch_senior_services(Gov24Client(key, opener), max_pages, keywords)
    except Exception as exc:  # noqa: BLE001
        msg = type(exc).__name__ + ": " + str(exc)
        for secret in {key, urllib.parse.unquote(key), urllib.parse.quote(urllib.parse.unquote(key), safe="")}:
            if secret:
                msg = msg.replace(secret, "***")
        db.record_sync_run(STATUS_FAILED, started_at=started, error_message=msg)
        return {"status": STATUS_FAILED, "pages": 0, "fetched": 0, "inserted": 0, "updated": 0, "events": 0,
                "baseline": baseline, "error": msg}
    stats = db.upsert_gov24_benefits(benefits, emit_events=not baseline, raw_payloads=raw)
    db.record_sync_run(STATUS_SUCCESS, started_at=started, pages_fetched=pages, fetched_count=stats["fetched"],
                       inserted_count=stats["inserted"], updated_count=stats["updated"])
    return {"status": STATUS_SUCCESS, "pages": pages, "baseline": baseline, **stats}
