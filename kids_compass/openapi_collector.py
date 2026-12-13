"""Safe, deliberately small OpenAPI collectors for Kids Compass.

The module has no import-time network activity.  A source is considered a complete
snapshot only when every page configured for that source was fetched and parsed.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from kids_compass.collector import naver_search
from kids_compass.models import AgeGroup, BookingEvent, ExperienceCategory, ExperienceItem

SEOUL_OPENAPI = "SEOUL_OPENAPI"
KCISA_OPENAPI = "KCISA_OPENAPI"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
SEOUL_PAGE_SIZE = 200
DEFAULT_TIMEOUT = 10
DEFAULT_MAX_PAGES = 5

SEOUL_ENDPOINTS = (
    "http://openapi.seoul.go.kr:8088/{key}/json/ListPublicReservationCulture/{start}/{end}/",
    "http://openapi.seoul.go.kr:8088/{key}/json/ListPublicReservationEducation/{start}/{end}/",
)
KCISA_ENDPOINTS = (
    "https://apis.data.go.kr/B553457/cultureinfo/period2?serviceKey={key}&pageNo={page}&numOfRows=100&from={from_ymd}&to={to_ymd}",
)

_BLACKLIST = (
    "테니스", "풋살", "족구", "배드민턴", "탁구", "골프", "수영장 자유", "회의실", "강당",
    "대관", "주차", "성인", "노인", "어르신", "실버", "청년", "취업", "창업", "자격증",
)
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_REGIONS = (
    ("서울", ("서울특별시", "서울시", "서울")),
    ("경기", ("경기도", "경기")),
    ("인천", ("인천광역시", "인천시", "인천")),
    ("부산", ("부산광역시", "부산시", "부산")),
    ("대구", ("대구광역시", "대구시", "대구")),
    ("광주", ("광주광역시", "광주시", "광주")),
    ("대전", ("대전광역시", "대전시", "대전")),
    ("울산", ("울산광역시", "울산시", "울산")),
    ("세종", ("세종특별자치시", "세종시", "세종")),
    ("제주", ("제주특별자치도", "제주시", "제주")),
)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(_text(v) for v in value)
    return unicodedata.normalize("NFKC", str(value)).strip()


def _first(record: Mapping[str, Any], *names: str) -> str:
    lowered = {str(k).lower(): v for k, v in record.items()}
    for name in names:
        value = record.get(name, lowered.get(name.lower(), ""))
        if value not in (None, ""):
            return _text(value)
    return ""


def _all_text(record: Mapping[str, Any]) -> str:
    return _text(" ".join(_text(v) for v in record.values()))


def sanitize_external_url(url: Any, venue: str = "", title: str = "") -> str:
    """Return a safe HTTP(S) URL or a Naver search fallback.

    Credentials, control characters, empty hosts and non-web schemes are rejected.
    The fallback intentionally contains only source-derived display text.
    """
    candidate = _text(url)
    valid = bool(candidate) and len(candidate) <= 512 and not _CONTROL_CHARS.search(candidate)
    if valid:
        try:
            parsed = urlsplit(candidate)
            valid = parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)
            valid = valid and parsed.username is None and parsed.password is None
        except ValueError:
            valid = False
    if valid:
        return candidate
    return naver_search(f"{_text(venue)} {_text(title)}".strip())


def _region(record: Mapping[str, Any]) -> str:
    region_text = " ".join(
        _first(record, key) for key in (
            "region_sido", "sido", "AREANM", "area", "areaName", "address", "ADDR", "place", "venue", "PLACENM"
        )
    )
    for normalized, aliases in _REGIONS:
        if any(alias in region_text for alias in aliases):
            return normalized
    return "UNKNOWN"


def _age_group(record: Mapping[str, Any]) -> Optional[AgeGroup]:
    target = _first(record, "USETGTINFO", "target", "target_age", "age", "ageGroup", "age_group")
    norm = target.replace(" ", "")
    upper = norm.upper()
    if upper in {"INFANT", "영아", "영유아", "0~3세", "0-3세", "0∼3세"}:
        return AgeGroup.INFANT
    if upper in {"PRESCHOOL", "유아", "유치원", "미취학", "4~7세", "4-7세", "4∼7세"}:
        return AgeGroup.PRESCHOOL
    if upper in {"ELEMENTARY", "초등", "초등학생", "8~13세", "8-13세", "8∼13세"}:
        return AgeGroup.ELEMENTARY
    if upper in {"ALL", "전연령", "누구나", "전체", "전연령층"}:
        return AgeGroup.ALL
    return None


def _category(record: Mapping[str, Any]) -> ExperienceCategory:
    value = _first(record, "category", "CATEGORY", "분류", "subject", "SVCNM", "title").upper()
    if any(word in value for word in ("과학", "천문", "SCIENCE")):
        return ExperienceCategory.SCIENCE
    if any(word in value for word in ("숲", "생태", "곤충", "자연", "NATURE")):
        return ExperienceCategory.NATURE
    if any(word in value for word in ("안전", "소방", "SAFETY")):
        return ExperienceCategory.SAFETY
    if any(word in value for word in ("경제", "화폐", "ECONOMY")):
        return ExperienceCategory.ECONOMY
    return ExperienceCategory.PLAY


def classify_and_filter_record(record: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Normalize an API row and return it only when it is suitable for children."""
    if not isinstance(record, Mapping):
        return None
    full = _all_text(record)
    if any(word in full for word in _BLACKLIST):
        return None
    status = _first(record, "SVCSTATNM", "status", "statusName", "상태")
    if status == "접수마감":
        return None
    age_group = _age_group(record)
    region_sido = _region(record)
    if age_group is None or region_sido == "UNKNOWN":
        return None
    title = _first(record, "SVCNM", "title", "TITLE", "contents_nm", "prfnm", "name")
    venue = _first(record, "PLACENM", "place", "venue", "facility", "기관명")
    if not title or not venue:
        return None
    return {
        "title": title,
        "venue_name": venue,
        "age_group": age_group,
        "category": _category(record),
        "region_sido": region_sido,
        "region_sigungu": _first(record, "region_sigungu", "gugun", "GUGUN", "district", "자치구"),
        "external_id": _first(record, "external_id", "SVCID", "svcId", "serviceId", "CONTENTS_ID", "contentId", "id", "seq"),
        "booking_url": sanitize_external_url(
            _first(record, "SVCURL", "url", "URL", "homepage", "homepageUrl"), venue, title
        ),
        "open_datetime": _first(record, "RCPTBGNDT", "open_datetime", "reservationOpenDate"),
        "valid_until": _first(record, "valid_until", "endDate", "ENDDT", "RCPTENDDT"),
        "is_indoor": not any(word in full for word in ("야외", "공원", "숲", "생태")),
        "fee_detail": _first(record, "fee", "PAYAT", "price", "이용요금"),
        "description": _first(record, "description", "DTLCONT", "detail", "내용", "summary"),
        "target_date_range": _first(record, "target_date_range", "date", "useDate", "운영기간"),
    }


def _parse_kst_datetime(value: str) -> Optional[str]:
    value = _text(value)
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M")
    except ValueError:
        return None
    return parsed.strftime("%Y-%m-%d %H:%M")


def _exp_id(source: str, external_id: str) -> str:
    return f"{source}:{external_id}"


def _booking_id(source: str, external_key: str) -> int:
    # Keep all external booking ids outside the small human-authored SEED range.
    digest = int(sha256(f"{source}:{external_key}".encode("utf-8")).hexdigest()[:12], 16)
    return 100000 + digest % 2_000_000_000


def experience_from_record(record: Mapping[str, Any], source: str, now_iso: str = "") -> Optional[ExperienceItem]:
    normalized = classify_and_filter_record(record)
    if normalized is None or not normalized["external_id"]:
        return None
    return ExperienceItem(
        exp_id=_exp_id(source, normalized["external_id"]), title=normalized["title"],
        age_group=normalized["age_group"], category=normalized["category"],
        region_sido=normalized["region_sido"], region_sigungu=normalized["region_sigungu"],
        venue_name=normalized["venue_name"], fee_type="", fee_detail=normalized["fee_detail"],
        is_indoor=normalized["is_indoor"], stroller_accessible=False, nursing_room=False,
        booking_required=source == SEOUL_OPENAPI, booking_url=normalized["booking_url"],
        booking_open_rule="공공서비스예약 공지 확인", key_points=normalized["description"],
        source=source, external_id=normalized["external_id"], valid_until=normalized["valid_until"],
        last_synced_at=now_iso,
    )


def booking_from_record(record: Mapping[str, Any], source: str, now_iso: str = "") -> Optional[BookingEvent]:
    normalized = classify_and_filter_record(record)
    if normalized is None or source != SEOUL_OPENAPI or not normalized["external_id"]:
        return None
    opened = _parse_kst_datetime(normalized["open_datetime"])
    if opened is None:
        return None
    key = normalized["external_id"]
    return BookingEvent(
        booking_id=_booking_id(source, key), exp_id=_exp_id(source, key), title=normalized["title"],
        open_datetime=opened, target_date_range=normalized["target_date_range"],
        booking_url=normalized["booking_url"], memo="서울시 공공서비스예약", source=source,
        external_key=key, valid_until=normalized["valid_until"], last_synced_at=now_iso,
    )


def _xml_to_record(element: ET.Element) -> dict[str, str]:
    return {child.tag.rsplit("}", 1)[-1]: _text(child.text) for child in list(element)}


def _parse_payload(payload: bytes) -> list[dict[str, Any]]:
    if len(payload) > MAX_RESPONSE_BYTES:
        raise ValueError("OpenAPI response exceeds 4MB")
    stripped = payload.lstrip()
    if stripped.startswith(b"<"):
        root = ET.fromstring(payload)
        codes = [_text(node.text) for node in root.iter() if node.tag.rsplit("}", 1)[-1].upper() in {"CODE", "RESULTCODE"}]
        if any(code and code not in {"00", "INFO-000", "SUCCESS"} for code in codes):
            raise ValueError("OpenAPI returned an error code")
        rows = []
        for element in root.iter():
            name = element.tag.rsplit("}", 1)[-1].lower()
            if name in {"row", "item", "record"}:
                row = _xml_to_record(element)
                if row:
                    rows.append(row)
        return rows
    try:
        obj = json.loads(payload.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("OpenAPI response is not valid JSON/XML") from exc
    codes: list[str] = []
    rows: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                key_upper = str(key).upper()
                if key_upper in {"CODE", "RESULT.CODE", "RESULTCODE", "RESULT_CODE"} and child not in (None, ""):
                    codes.append(_text(child))
                walk(child)
        elif isinstance(value, list):
            if value and all(isinstance(item, Mapping) for item in value):
                rows.extend(dict(item) for item in value)
            for child in value:
                walk(child)

    walk(obj)
    if any(code and code not in {"00", "INFO-000", "SUCCESS"} for code in codes):
        raise ValueError("OpenAPI returned an error code")
    return rows


def _read_response(response: Any) -> bytes:
    if isinstance(response, (bytes, bytearray)):
        return bytes(response)
    if isinstance(response, str):
        return response.encode("utf-8")
    try:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    except TypeError:
        data = response.read()
    return bytes(data)


def _safe_error(exc: Exception) -> str:
    # Never echo a URL or service key into the run log.
    message = _text(exc)
    message = re.sub(r"https?://[^\s]+", "<redacted-url>", message, flags=re.I)
    message = re.sub(r"(serviceKey|key|apikey|api_key)=[^&\s]+", r"\1=***", message, flags=re.I)
    return message[:500] or "OpenAPI request failed"


@dataclass
class CollectionResult:
    source: str
    status: str
    fetched_count: int = 0
    accepted_count: int = 0
    filtered_out_count: int = 0
    deactivated_count: int = 0
    error_message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class OpenAPICollector:
    def __init__(self, db: Any, opener: Optional[Callable[..., Any]] = None,
                 environ: Optional[Mapping[str, str]] = None, timeout: int = DEFAULT_TIMEOUT,
                 max_pages: int = DEFAULT_MAX_PAGES):
        self.db = db
        self.opener = opener or urlopen
        self.environ = environ
        self.timeout = int(timeout)
        self.max_pages = max(1, min(int(max_pages), DEFAULT_MAX_PAGES))

    def _env(self, name: str) -> str:
        if self.environ is not None:
            return str(self.environ.get(name, "") or "").strip()
        import os
        return os.environ.get(name, "").strip()

    def _request(self, url: str) -> bytes:
        try:
            if hasattr(self.opener, "open") and not callable(self.opener):
                response = self.opener.open(Request(url), timeout=self.timeout)
            else:
                try:
                    response = self.opener(url, timeout=self.timeout)
                except TypeError:
                    response = self.opener(Request(url), timeout=self.timeout)
            return _read_response(response)
        except HTTPError as exc:
            body = ""
            try:
                body = (exc.read(1024) or b"").decode("utf-8", errors="replace")
            except Exception:
                body = ""
            if "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in body:
                # Fixed message only: never echo the raw body/URL (key-redaction invariant).
                raise RuntimeError(
                    "UNSUBSCRIBED_API_KEY: SERVICE_KEY_IS_NOT_REGISTERED_ERROR "
                    "(data.go.kr B553457/cultureinfo 활용신청 필요)"
                ) from None
            raise RuntimeError(_safe_error(exc)) from None
        except Exception as exc:
            raise RuntimeError(_safe_error(exc)) from None

    def _fetch_source(self, source: str, key: str) -> tuple[list[dict[str, Any]], bool, str]:
        templates = SEOUL_ENDPOINTS if source == SEOUL_OPENAPI else KCISA_ENDPOINTS
        all_rows: list[dict[str, Any]] = []
        complete = True
        errors: list[str] = []
        if source == KCISA_OPENAPI:
            today = datetime.now().date()
            from_ymd = today.strftime("%Y%m%d")
            to_ymd = (today + timedelta(days=60)).strftime("%Y%m%d")
        for template in templates:
            endpoint_rows: list[dict[str, Any]] = []
            endpoint_ok = False
            for page in range(1, self.max_pages + 1):
                if source == SEOUL_OPENAPI:
                    start, end = (page - 1) * SEOUL_PAGE_SIZE + 1, page * SEOUL_PAGE_SIZE
                    url = template.format(key=quote(key, safe=""), start=start, end=end)
                else:
                    encoded_key = key if "%" in key else quote(key, safe="")
                    url = template.format(key=encoded_key, page=page, from_ymd=from_ymd, to_ymd=to_ymd)
                try:
                    rows = _parse_payload(self._request(url))
                    endpoint_ok = True
                except Exception as exc:
                    complete = False
                    errors.append(_safe_error(exc))
                    break
                endpoint_rows.extend(rows)
                if not rows or len(rows) < (SEOUL_PAGE_SIZE if source == SEOUL_OPENAPI else 100):
                    break
            if endpoint_ok:
                all_rows.extend(endpoint_rows)
            else:
                complete = False
        return all_rows, complete, "; ".join(errors)[:500]

    def collect_source(self, source: str) -> dict[str, Any]:
        key = (
            self._env("SEOUL_OPEN_API_KEY")
            if source == SEOUL_OPENAPI
            else self._env("DATA_GO_KR_API_KEY") or self._env("DATA_GO_KR_SERVICE_KEY")
        )
        if not key:
            return CollectionResult(source, "SKIPPED_NO_KEY").as_dict()
        started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now_iso = started
        try:
            rows, complete, error = self._fetch_source(source, key)
            exps: list[ExperienceItem] = []
            bookings: list[BookingEvent] = []
            filtered = 0
            seen: set[str] = set()
            for row in rows:
                normalized = classify_and_filter_record(row)
                if normalized is None or not normalized["external_id"]:
                    filtered += 1
                    continue
                ext = normalized["external_id"]
                if ext in seen:
                    continue
                seen.add(ext)
                exp = experience_from_record(row, source, now_iso)
                if exp is None:
                    filtered += 1
                    continue
                exps.append(exp)
                booking = booking_from_record(row, source, now_iso)
                if booking is not None:
                    bookings.append(booking)
            write_stats = self.db.upsert_openapi_experiences_and_bookings(
                source, exps, bookings, complete_snapshot=complete, today=datetime.now().date(), now_iso=now_iso
            )
            status = "SUCCESS" if complete else "PARTIAL"
            result = CollectionResult(source, status, len(rows), len(exps), filtered,
                                      write_stats.get("deactivated_count", 0), error)
        except Exception as exc:
            result = CollectionResult(source, "ERROR", error_message=_safe_error(exc))
        self.db.record_collect_run(**result.as_dict(), started_at=started, finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        return result.as_dict()

    def collect_all(self) -> dict[str, dict[str, Any]]:
        return {
            SEOUL_OPENAPI: self.collect_source(SEOUL_OPENAPI),
            KCISA_OPENAPI: self.collect_source(KCISA_OPENAPI),
        }


def collect_openapi(db: Any, source: Optional[str] = None, opener: Optional[Callable[..., Any]] = None,
                    environ: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """Convenience entry point used by jobs and tests."""
    collector = OpenAPICollector(db, opener=opener, environ=environ)
    return collector.collect_all() if source is None else collector.collect_source(source)


def collect_source(db: Any, source: str, opener: Optional[Callable[..., Any]] = None,
                   environ: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    return OpenAPICollector(db, opener=opener, environ=environ).collect_source(source)


def collect_all(db: Any, opener: Optional[Callable[..., Any]] = None,
                environ: Optional[Mapping[str, str]] = None) -> dict[str, dict[str, Any]]:
    return OpenAPICollector(db, opener=opener, environ=environ).collect_all()


__all__ = [
    "SEOUL_OPENAPI", "KCISA_OPENAPI", "CollectionResult", "OpenAPICollector", "collect_openapi",
    "collect_source", "collect_all",
    "sanitize_external_url", "classify_and_filter_record", "experience_from_record", "booking_from_record",
]
