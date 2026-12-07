"""Address -> 5-digit LAWD_CD (시군구 법정동코드) resolution for the 실거래가 enrichment (chungyak V2).

- Uses a VERSIONED static reference table (`LAWD_TABLE_VERSION`), never free-form regex guessing of codes.
  특례시·일반시 하위 구 (수원시 영통구, 천안시 서북구, 창원시 의창구 ...) are separate rows: `수원시 영통구` resolves to
  영통구 (41117), never to a bare 수원시 code.
- Resolution status:
    EXACT         : 시군구 + 법정동(읍·면·동·가·리) 토큰 모두 확인
    SIGUNGU_ONLY  : 시군구만 확인 (도로명 주소 등; 법정동은 추정하지 않음)
    AMBIGUOUS     : 후보가 여러 개 (시·도 미상 + 동명 구, 표에 없는 하위 구가 붙은 시 ...)
    UNKNOWN       : 해석 불가
  AMBIGUOUS / UNKNOWN -> 실거래 API 호출 생략 (통계 UNAVAILABLE). Never falls back to a nationwide query.
- Fail-closed for areas whose codes changed recently and are not verified in this table version
  (e.g. 2026 인천 행정체제 개편 중구·동구·서구·영종구·제물포구·검단구, 화성시 신설 구): they resolve to UNKNOWN /
  AMBIGUOUS instead of guessing.

Schema (additive; registered in `market_brief/admin_sync_registry.py`):
- chungyak_lawd_codes            : versioned LAWD_CD reference rows (seeded idempotently from `LAWD_CODE_ROWS`).
- chungyak_address_resolutions   : per-source address resolution (PENDING until resolved; failures != 수집 실패).
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from typing import Any, Optional

from chungyak_brief.models import normalize_sido

LAWD_TABLE_VERSION = "2026.12-static-v1"

RESOLUTION_STATUSES: tuple[str, ...] = ("PENDING", "EXACT", "SIGUNGU_ONLY", "AMBIGUOUS", "UNKNOWN")
RESOLVED_STATUSES: frozenset[str] = frozenset({"EXACT", "SIGUNGU_ONLY"})

ADDRESS_SCHEMA_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS chungyak_lawd_codes (
        lawd_cd TEXT NOT NULL,
        table_version TEXT NOT NULL,
        sido TEXT NOT NULL,
        city_name TEXT NOT NULL DEFAULT '',
        sigungu_name TEXT NOT NULL,
        full_name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (lawd_cd, table_version)
    )""",
    """CREATE TABLE IF NOT EXISTS chungyak_address_resolutions (
        source_key TEXT PRIMARY KEY,
        address TEXT NOT NULL DEFAULT '',
        region_sido TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        lawd_cd TEXT,
        sigungu_full TEXT,
        bjdong_name TEXT,
        candidates_json TEXT NOT NULL DEFAULT '[]',
        table_version TEXT,
        reason TEXT,
        resolved_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_addr_status ON chungyak_address_resolutions(status)",
)

# (lawd_cd, sido short name, parent city ('' when none), sigungu name). Static, versioned with LAWD_TABLE_VERSION.
LAWD_CODE_ROWS: tuple[tuple[str, str, str, str], ...] = (
    # 서울
    ("11110", "서울", "", "종로구"), ("11140", "서울", "", "중구"), ("11170", "서울", "", "용산구"),
    ("11200", "서울", "", "성동구"), ("11215", "서울", "", "광진구"), ("11230", "서울", "", "동대문구"),
    ("11260", "서울", "", "중랑구"), ("11290", "서울", "", "성북구"), ("11305", "서울", "", "강북구"),
    ("11320", "서울", "", "도봉구"), ("11350", "서울", "", "노원구"), ("11380", "서울", "", "은평구"),
    ("11410", "서울", "", "서대문구"), ("11440", "서울", "", "마포구"), ("11470", "서울", "", "양천구"),
    ("11500", "서울", "", "강서구"), ("11530", "서울", "", "구로구"), ("11545", "서울", "", "금천구"),
    ("11560", "서울", "", "영등포구"), ("11590", "서울", "", "동작구"), ("11620", "서울", "", "관악구"),
    ("11650", "서울", "", "서초구"), ("11680", "서울", "", "강남구"), ("11710", "서울", "", "송파구"),
    ("11740", "서울", "", "강동구"),
    # 부산
    ("26110", "부산", "", "중구"), ("26140", "부산", "", "서구"), ("26170", "부산", "", "동구"),
    ("26200", "부산", "", "영도구"), ("26230", "부산", "", "부산진구"), ("26260", "부산", "", "동래구"),
    ("26290", "부산", "", "남구"), ("26320", "부산", "", "북구"), ("26350", "부산", "", "해운대구"),
    ("26380", "부산", "", "사하구"), ("26410", "부산", "", "금정구"), ("26440", "부산", "", "강서구"),
    ("26470", "부산", "", "연제구"), ("26500", "부산", "", "수영구"), ("26530", "부산", "", "사상구"),
    ("26710", "부산", "", "기장군"),
    # 대구
    ("27110", "대구", "", "중구"), ("27140", "대구", "", "동구"), ("27170", "대구", "", "서구"),
    ("27200", "대구", "", "남구"), ("27230", "대구", "", "북구"), ("27260", "대구", "", "수성구"),
    ("27290", "대구", "", "달서구"), ("27710", "대구", "", "달성군"), ("27720", "대구", "", "군위군"),
    # 인천 (2026 행정체제 개편 대상 중구·동구·서구는 미검증 -> 표에서 제외, UNKNOWN 처리)
    ("28177", "인천", "", "미추홀구"), ("28185", "인천", "", "연수구"), ("28200", "인천", "", "남동구"),
    ("28237", "인천", "", "부평구"), ("28245", "인천", "", "계양구"), ("28710", "인천", "", "강화군"),
    ("28720", "인천", "", "옹진군"),
    # 광주 / 대전 / 울산 / 세종
    ("29110", "광주", "", "동구"), ("29140", "광주", "", "서구"), ("29155", "광주", "", "남구"),
    ("29170", "광주", "", "북구"), ("29200", "광주", "", "광산구"),
    ("30110", "대전", "", "동구"), ("30140", "대전", "", "중구"), ("30170", "대전", "", "서구"),
    ("30200", "대전", "", "유성구"), ("30230", "대전", "", "대덕구"),
    ("31110", "울산", "", "중구"), ("31140", "울산", "", "남구"), ("31170", "울산", "", "동구"),
    ("31200", "울산", "", "북구"), ("31710", "울산", "", "울주군"),
    ("36110", "세종", "", "세종특별자치시"),
    # 경기 (특례시·일반시 하위 구 포함)
    ("41111", "경기", "수원시", "장안구"), ("41113", "경기", "수원시", "권선구"),
    ("41115", "경기", "수원시", "팔달구"), ("41117", "경기", "수원시", "영통구"),
    ("41131", "경기", "성남시", "수정구"), ("41133", "경기", "성남시", "중원구"),
    ("41135", "경기", "성남시", "분당구"),
    ("41150", "경기", "", "의정부시"),
    ("41171", "경기", "안양시", "만안구"), ("41173", "경기", "안양시", "동안구"),
    ("41192", "경기", "부천시", "원미구"), ("41194", "경기", "부천시", "소사구"),
    ("41196", "경기", "부천시", "오정구"),
    ("41210", "경기", "", "광명시"), ("41220", "경기", "", "평택시"), ("41250", "경기", "", "동두천시"),
    ("41271", "경기", "안산시", "상록구"), ("41273", "경기", "안산시", "단원구"),
    ("41281", "경기", "고양시", "덕양구"), ("41285", "경기", "고양시", "일산동구"),
    ("41287", "경기", "고양시", "일산서구"),
    ("41290", "경기", "", "과천시"), ("41310", "경기", "", "구리시"), ("41360", "경기", "", "남양주시"),
    ("41370", "경기", "", "오산시"), ("41390", "경기", "", "시흥시"), ("41410", "경기", "", "군포시"),
    ("41430", "경기", "", "의왕시"), ("41450", "경기", "", "하남시"),
    ("41461", "경기", "용인시", "처인구"), ("41463", "경기", "용인시", "기흥구"),
    ("41465", "경기", "용인시", "수지구"),
    ("41480", "경기", "", "파주시"), ("41500", "경기", "", "이천시"), ("41550", "경기", "", "안성시"),
    ("41570", "경기", "", "김포시"), ("41590", "경기", "", "화성시"), ("41610", "경기", "", "광주시"),
    ("41630", "경기", "", "양주시"), ("41650", "경기", "", "포천시"), ("41670", "경기", "", "여주시"),
    ("41800", "경기", "", "연천군"), ("41820", "경기", "", "가평군"), ("41830", "경기", "", "양평군"),
    # 강원
    ("51110", "강원", "", "춘천시"), ("51130", "강원", "", "원주시"), ("51150", "강원", "", "강릉시"),
    ("51170", "강원", "", "동해시"), ("51190", "강원", "", "태백시"), ("51210", "강원", "", "속초시"),
    ("51230", "강원", "", "삼척시"),
    # 충북 / 충남
    ("43111", "충북", "청주시", "상당구"), ("43112", "충북", "청주시", "서원구"),
    ("43113", "충북", "청주시", "흥덕구"), ("43114", "충북", "청주시", "청원구"),
    ("43130", "충북", "", "충주시"), ("43150", "충북", "", "제천시"),
    ("44131", "충남", "천안시", "동남구"), ("44133", "충남", "천안시", "서북구"),
    ("44150", "충남", "", "공주시"), ("44180", "충남", "", "보령시"), ("44200", "충남", "", "아산시"),
    ("44210", "충남", "", "서산시"), ("44230", "충남", "", "논산시"), ("44250", "충남", "", "계룡시"),
    ("44270", "충남", "", "당진시"),
    # 전북 / 전남
    ("52111", "전북", "전주시", "완산구"), ("52113", "전북", "전주시", "덕진구"),
    ("52130", "전북", "", "군산시"), ("52140", "전북", "", "익산시"), ("52180", "전북", "", "정읍시"),
    ("52190", "전북", "", "남원시"), ("52210", "전북", "", "김제시"),
    ("46110", "전남", "", "목포시"), ("46130", "전남", "", "여수시"), ("46150", "전남", "", "순천시"),
    ("46170", "전남", "", "나주시"), ("46230", "전남", "", "광양시"),
    # 경북 / 경남
    ("47111", "경북", "포항시", "남구"), ("47113", "경북", "포항시", "북구"),
    ("47130", "경북", "", "경주시"), ("47150", "경북", "", "김천시"), ("47170", "경북", "", "안동시"),
    ("47190", "경북", "", "구미시"), ("47210", "경북", "", "영주시"), ("47230", "경북", "", "영천시"),
    ("47250", "경북", "", "상주시"), ("47280", "경북", "", "문경시"), ("47290", "경북", "", "경산시"),
    ("48121", "경남", "창원시", "의창구"), ("48123", "경남", "창원시", "성산구"),
    ("48125", "경남", "창원시", "마산합포구"), ("48127", "경남", "창원시", "마산회원구"),
    ("48129", "경남", "창원시", "진해구"),
    ("48170", "경남", "", "진주시"), ("48220", "경남", "", "통영시"), ("48240", "경남", "", "사천시"),
    ("48250", "경남", "", "김해시"), ("48270", "경남", "", "밀양시"), ("48310", "경남", "", "거제시"),
    ("48330", "경남", "", "양산시"),
    # 제주
    ("50110", "제주", "", "제주시"), ("50130", "제주", "", "서귀포시"),
)

# 법정동 토큰: ~동 / ~가 / ~읍 / ~면 / ~리 (숫자 지번 앞). 도로명(~로 / ~길)은 법정동으로 취급하지 않는다.
_BJDONG_RE = re.compile(r"^[가-힣0-9]+(동|가|읍|면|리)$")
_ROAD_RE = re.compile(r"(로|길)(\d|$)")
_CITY_GU_GLUED_RE = re.compile(r"^([가-힣]+시)([가-힣]+구)$")


@dataclass(frozen=True)
class LawdEntry:
    lawd_cd: str
    sido: str
    city: str
    sigungu: str

    @property
    def full_name(self) -> str:
        return " ".join(x for x in (self.sido, self.city, self.sigungu) if x)


@dataclass(frozen=True)
class AddressResolution:
    status: str
    lawd_cd: Optional[str] = None
    sigungu_full: Optional[str] = None
    bjdong_name: Optional[str] = None
    candidates: tuple[str, ...] = ()
    reason: str = ""
    table_version: str = LAWD_TABLE_VERSION

    @property
    def is_resolved(self) -> bool:
        return self.status in RESOLVED_STATUSES and bool(self.lawd_cd)


LAWD_ENTRIES: tuple[LawdEntry, ...] = tuple(LawdEntry(*row) for row in LAWD_CODE_ROWS)
# Cities that have sub-구 rows in the table (a bare "수원시 ..." without a 구 is AMBIGUOUS, never 수원시 전체).
_CITIES_WITH_GU: frozenset[tuple[str, str]] = frozenset((e.sido, e.city) for e in LAWD_ENTRIES if e.city)


def _tokens(address: str) -> list[str]:
    out: list[str] = []
    for raw in str(address or "").replace(",", " ").split():
        tok = raw.strip("()[]")
        if not tok:
            continue
        m = _CITY_GU_GLUED_RE.match(tok)  # "수원시영통구" -> "수원시", "영통구"
        if m:
            out.extend([m.group(1), m.group(2)])
        else:
            out.append(tok)
    return out


def _bjdong_after(tokens: list[str], idx: int) -> Optional[str]:
    if idx >= len(tokens):
        return None
    tok = tokens[idx]
    if _ROAD_RE.search(tok) or not _BJDONG_RE.match(tok):
        return None
    return tok


def _done(entry: LawdEntry, tokens: list[str], next_idx: int, reason: str) -> AddressResolution:
    dong = _bjdong_after(tokens, next_idx)
    return AddressResolution(
        status="EXACT" if dong else "SIGUNGU_ONLY",
        lawd_cd=entry.lawd_cd,
        sigungu_full=entry.full_name,
        bjdong_name=dong,
        candidates=(entry.lawd_cd,),
        reason=reason,
    )


def resolve_address(address: str, region_sido: Optional[str] = None) -> AddressResolution:
    """Pure (no I/O) resolution against the static versioned table. See module docstring for statuses."""
    tokens = _tokens(address)
    if not tokens:
        return AddressResolution(status="UNKNOWN", reason="EMPTY_ADDRESS")
    sido = normalize_sido(tokens[0])
    start = 1 if sido else 0
    if sido is None:
        sido = normalize_sido(region_sido)
    if sido == "세종":
        entry = next(e for e in LAWD_ENTRIES if e.lawd_cd == "36110")
        nxt = start
        if nxt < len(tokens) and tokens[nxt] in ("세종시", "세종특별자치시"):
            nxt += 1
        return _done(entry, tokens, nxt, "SEJONG_SINGLE_SIGUNGU")
    if start >= len(tokens):
        return AddressResolution(status="UNKNOWN", reason="NO_SIGUNGU_TOKEN")
    head = tokens[start]
    pool = [e for e in LAWD_ENTRIES if sido is None or e.sido == sido]

    # 1) 시 + 하위 구 (특례시·일반시)
    city_rows = [e for e in pool if e.city == head]
    if city_rows:
        gu = tokens[start + 1] if start + 1 < len(tokens) else ""
        hit = [e for e in city_rows if e.sigungu == gu]
        if len(hit) == 1:
            return _done(hit[0], tokens, start + 2, "CITY_GU")
        if len({e.sido for e in city_rows}) > 1:
            return AddressResolution(
                status="AMBIGUOUS", candidates=tuple(e.lawd_cd for e in city_rows), reason="CITY_IN_MULTIPLE_SIDO"
            )
        return AddressResolution(
            status="AMBIGUOUS",
            candidates=tuple(e.lawd_cd for e in city_rows),
            reason="CITY_WITHOUT_KNOWN_GU",
        )
    # 2) 단일 시군구 (서울 마포구, 화성시, 해운대구 ...)
    direct = [e for e in pool if not e.city and e.sigungu == head]
    if len(direct) == 1:
        entry = direct[0]
        nxt = start + 1
        if nxt < len(tokens) and tokens[nxt].endswith("구") and _BJDONG_RE.match(tokens[nxt]) is None:
            # "화성시 동탄구" 처럼 표에 없는 하위 구가 붙은 시: 시 전체 코드로 추정하지 않는다.
            return AddressResolution(
                status="AMBIGUOUS", candidates=(entry.lawd_cd,), reason="UNVERIFIED_SUB_GU"
            )
        return _done(entry, tokens, nxt, "SIGUNGU")
    if len(direct) > 1:
        return AddressResolution(
            status="AMBIGUOUS", candidates=tuple(e.lawd_cd for e in direct), reason="SIGUNGU_IN_MULTIPLE_SIDO"
        )
    # 3) 하위 구만 적힌 주소 ("영통구 ...") — 시·도가 확인된 경우에만 단일 후보 허용
    gu_rows = [e for e in pool if e.city and e.sigungu == head]
    if len(gu_rows) == 1 and sido is not None:
        return _done(gu_rows[0], tokens, start + 1, "GU_ONLY_WITH_SIDO")
    if gu_rows:
        return AddressResolution(
            status="AMBIGUOUS", candidates=tuple(e.lawd_cd for e in gu_rows), reason="GU_WITHOUT_CITY"
        )
    return AddressResolution(status="UNKNOWN", reason="NOT_IN_TABLE")


# ------------------------------------------------------------------------------------------------ persistence
def seed_lawd_codes(conn: sqlite3.Connection, ts: str) -> int:
    """Idempotent seed of the current table version (INSERT OR IGNORE). Returns rows inserted."""
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO chungyak_lawd_codes "
        "(lawd_cd, table_version, sido, city_name, sigungu_name, full_name, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(e.lawd_cd, LAWD_TABLE_VERSION, e.sido, e.city, e.sigungu, e.full_name, ts) for e in LAWD_ENTRIES],
    )
    return conn.total_changes - before


def ensure_pending_resolution(
    conn: sqlite3.Connection, source_key: str, address: str, region_sido: Optional[str], ts: str
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO chungyak_address_resolutions "
        "(source_key, address, region_sido, status, created_at, updated_at) VALUES (?, ?, ?, 'PENDING', ?, ?)",
        (source_key, address or "", region_sido, ts, ts),
    )


def save_resolution(
    conn: sqlite3.Connection, source_key: str, address: str, region_sido: Optional[str],
    res: AddressResolution, ts: str,
) -> None:
    conn.execute(
        """INSERT INTO chungyak_address_resolutions
           (source_key, address, region_sido, status, lawd_cd, sigungu_full, bjdong_name, candidates_json,
            table_version, reason, resolved_at, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source_key) DO UPDATE SET
             address = excluded.address, region_sido = excluded.region_sido, status = excluded.status,
             lawd_cd = excluded.lawd_cd, sigungu_full = excluded.sigungu_full, bjdong_name = excluded.bjdong_name,
             candidates_json = excluded.candidates_json, table_version = excluded.table_version,
             reason = excluded.reason, resolved_at = excluded.resolved_at, updated_at = excluded.updated_at""",
        (
            source_key, address or "", region_sido, res.status, res.lawd_cd, res.sigungu_full, res.bjdong_name,
            json.dumps(list(res.candidates)), res.table_version, res.reason[:200], ts, ts, ts,
        ),
    )


def get_resolution(conn: sqlite3.Connection, source_key: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        "SELECT * FROM chungyak_address_resolutions WHERE source_key = ?", (source_key,)
    ).fetchone()
    return dict(row) if row is not None else None


__all__ = [
    "ADDRESS_SCHEMA_SQL",
    "AddressResolution",
    "LAWD_CODE_ROWS",
    "LAWD_ENTRIES",
    "LAWD_TABLE_VERSION",
    "RESOLUTION_STATUSES",
    "RESOLVED_STATUSES",
    "ensure_pending_resolution",
    "get_resolution",
    "resolve_address",
    "save_resolution",
    "seed_lawd_codes",
]
