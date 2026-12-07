"""Domain models for chungyak_bot (아파트 청약 알림봇).

- All `UserProfile` fields are nullable except `chat_id` (unknown != false; empty profile -> PARTIAL_UNKNOWN).
- Monetary/area numerics use `Decimal` (never float) and are persisted as TEXT.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import Enum
import hashlib
import json
from typing import Any, ClassVar, Optional


class NoticeType(str, Enum):
    APT_GENERAL = "APT_GENERAL"  # APT 일반분양(민영)
    MOOSUNWI = "MOOSUNWI"        # 무순위(사후접수)
    IMUI = "IMUI"                # 임의공급
    CANCEL_RE = "CANCEL_RE"      # 계약취소주택 재공급
    PUBLIC = "PUBLIC"            # 공공분양(국민주택)

    @property
    def label(self) -> str:
        return {
            NoticeType.APT_GENERAL: "APT 일반",
            NoticeType.MOOSUNWI: "무순위",
            NoticeType.IMUI: "임의공급",
            NoticeType.CANCEL_RE: "취소후재공급",
            NoticeType.PUBLIC: "공공분양",
        }[self]


class AccountType(str, Enum):
    """청약통장 종류. 공공분양/민영 신청 가능 여부가 통장 종류로 결정된다."""

    COMPREHENSIVE = "COMPREHENSIVE"  # 주택청약종합저축
    SAVINGS = "SAVINGS"              # 청약저축 (공공 전용)
    DEPOSIT = "DEPOSIT"              # 청약예금 (민영 전용)
    INSTALLMENT = "INSTALLMENT"      # 청약부금 (민영 전용 85㎡ 이하)

    @property
    def label(self) -> str:
        return ACCOUNT_TYPE_LABELS[self.value]

    @classmethod
    def parse(cls, value: Any) -> Optional["AccountType"]:
        """Enum value / 한글 명칭 -> AccountType. None/'' -> None. Invalid -> ValueError (never guessed)."""
        if value is None:
            return None
        if isinstance(value, AccountType):
            return value
        raw = str(value).strip()
        if not raw:
            return None
        if raw.upper() in cls.__members__:
            return cls[raw.upper()]
        for code, label in ACCOUNT_TYPE_LABELS.items():
            if raw == label:
                return cls(code)
        raise ValueError(f"invalid account_type: {raw!r}")


ACCOUNT_TYPE_LABELS: dict[str, str] = {
    "COMPREHENSIVE": "주택청약종합저축",
    "SAVINGS": "청약저축",
    "DEPOSIT": "청약예금",
    "INSTALLMENT": "청약부금",
}

BIRTH_YEAR_MIN = 1920
BIRTH_YEAR_MAX = 2025
CHUNGYAK_SCORE_MIN = 0
CHUNGYAK_SCORE_MAX = 84


def validate_birth_year(value: Any) -> Optional[int]:
    """None -> None; int in [1920, 2025] -> int; otherwise ValueError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid birth_year")
    year = int(value)
    if not BIRTH_YEAR_MIN <= year <= BIRTH_YEAR_MAX:
        raise ValueError(f"birth_year out of range: {year}")
    return year


def validate_chungyak_score(value: Any) -> Optional[int]:
    """None -> None; int in [0, 84] -> int; otherwise ValueError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid chungyak_score")
    score = int(value)
    if not CHUNGYAK_SCORE_MIN <= score <= CHUNGYAK_SCORE_MAX:
        raise ValueError(f"chungyak_score out of range: {score}")
    return score


def validate_recognized_amount(value: Any) -> Optional[int]:
    """공공 납입 인정금액(만원). None -> None; 0 이상 정수 -> int; otherwise ValueError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid recognized_amount_manwon")
    amount = int(value)
    if amount < 0 or amount > 1_000_000:
        raise ValueError(f"recognized_amount_manwon out of range: {amount}")
    return amount


class HouseType(str, Enum):
    APT = "APT"
    OFFICETEL = "OFFICETEL"
    URBAN_LIFE = "URBAN_LIFE"  # 도시형생활주택


class EligibilityStatus(str, Enum):
    ELIGIBLE = "ELIGIBLE"
    PARTIAL_UNKNOWN = "PARTIAL_UNKNOWN"
    INELIGIBLE = "INELIGIBLE"

    @property
    def badge(self) -> str:
        return {
            EligibilityStatus.ELIGIBLE: "🟢 자격 충족",
            EligibilityStatus.PARTIAL_UNKNOWN: "🟡 정보 부족",
            EligibilityStatus.INELIGIBLE: "🔴 자격 미달",
        }[self]


class DeliveryStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"
    QUEUED_MORNING = "QUEUED_MORNING"


# SENT / UNKNOWN are terminal "treated as delivered" states ([PROD-LIVE] §3) — never auto re-sent.
DELIVERED_LIKE_STATUSES: frozenset[str] = frozenset({DeliveryStatus.SENT.value, DeliveryStatus.UNKNOWN.value})


class ChannelType(str, Enum):
    CUSTOM_MATCH = "CUSTOM_MATCH"    # 맞춤 조건 매칭 즉시 알림 (야간은 QUEUED_MORNING)
    REGULAR_DAILY = "REGULAR_DAILY"  # 08:00 정기 다이제스트


class TriggerContext(str, Enum):
    CRON_TICK = "CRON_TICK"
    STARTUP_INIT = "STARTUP_INIT"
    MANUAL = "MANUAL"


SPECIAL_SUPPLY_TYPES: tuple[str, ...] = (
    "NEWLYWED", "FIRST_LIFE", "MULTI_CHILD", "ELDERLY_PARENT", "NEWBORN", "YOUTH",
)

# ASCII callback-safe sido codes -> Korean short names used by 청약홈 (SUBSCRPT_AREA_CODE_NM).
SIDO_CODES: dict[str, str] = {
    "SEL": "서울", "BSN": "부산", "DGU": "대구", "ICN": "인천", "GWJ": "광주", "DJN": "대전",
    "ULS": "울산", "SJG": "세종", "GGI": "경기", "GWN": "강원", "CCB": "충북", "CCN": "충남",
    "JLB": "전북", "JLN": "전남", "GSB": "경북", "GSN": "경남", "JJU": "제주",
}
SIDO_NAME_TO_CODE: dict[str, str] = {v: k for k, v in SIDO_CODES.items()}

_SIDO_ALIASES: dict[str, str] = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구", "인천광역시": "인천",
    "광주광역시": "광주", "대전광역시": "대전", "울산광역시": "울산", "세종특별자치시": "세종",
    "경기도": "경기", "강원도": "강원", "강원특별자치도": "강원", "충청북도": "충북", "충청남도": "충남",
    "전라북도": "전북", "전북특별자치도": "전북", "전라남도": "전남", "경상북도": "경북",
    "경상남도": "경남", "제주특별자치도": "제주", "제주도": "제주",
}


def normalize_sido(value: Any) -> Optional[str]:
    """Maps '서울특별시' / '서울' / 'SEL' -> '서울'. Unknown/empty -> None."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.upper() in SIDO_CODES:
        return SIDO_CODES[raw.upper()]
    if raw in SIDO_NAME_TO_CODE:
        return raw
    if raw in _SIDO_ALIASES:
        return _SIDO_ALIASES[raw]
    head = raw.split()[0]
    if head in _SIDO_ALIASES:
        return _SIDO_ALIASES[head]
    if head in SIDO_NAME_TO_CODE:
        return head
    return None


def to_decimal(value: Any) -> Optional[Decimal]:
    """Decimal-safe parse (`Decimal(str(v))`); None/''/invalid/non-finite -> None. Never float()."""
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip().replace(",", "")
    if not raw:
        return None
    try:
        dec = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def decimal_text(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def parse_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    raw = str(value).strip().replace(".", "-").replace("/", "-")
    if not raw:
        return None
    if len(raw) == 8 and raw.isdigit():
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def normalize_move_in_ym(value: Any) -> Optional[str]:
    """입주예정월 정규화: '202805' / '2028.05' / '2028-05' / '2028/05' -> '2028.05'. Invalid/empty -> None."""
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    for sep in (".", "-", "/"):
        raw = raw.replace(sep, "")
    if len(raw) != 6 or not raw.isdigit():
        return None
    year, month = int(raw[:4]), int(raw[4:])
    if not (1990 <= year <= 2100 and 1 <= month <= 12):
        return None
    return f"{year:04d}.{month:02d}"


@dataclass
class ChungyakNotice:
    notice_key: str
    notice_type: NoticeType
    house_name: str
    house_type: HouseType = HouseType.APT
    house_manage_no: str = ""
    pblanc_no: str = ""
    region_sido: Optional[str] = None
    region_sigungu: Optional[str] = None
    address: str = ""
    supply_households: Optional[int] = None
    announce_date: Optional[date] = None
    receipt_start: Optional[date] = None
    receipt_end: Optional[date] = None
    winner_date: Optional[date] = None
    homepage_url: str = ""
    min_area_m2: Optional[Decimal] = None
    max_area_m2: Optional[Decimal] = None
    min_price_eok: Optional[Decimal] = None
    is_regulated: Optional[bool] = None  # 투기과열/조정대상 (None = unknown)
    special_supply_types: list[str] = field(default_factory=list)
    is_sample: bool = False
    content_hash: str = ""
    revision: int = 1
    # Volatile 경쟁률 sidecar fields: deliberately EXCLUDED from `hash_payload()` so rate updates never change
    # content_hash / revision (no duplicate AMENDED custom alerts).
    max_cmpet_rate: Optional[Decimal] = None
    cmpet_summary: str = ""
    # 입주예정월 (MVN_PREARNGE_YM, normalized "YYYY.MM"). Additive sidecar: deliberately EXCLUDED from
    # `hash_payload()` so backfilling it on existing rows never mass-produces AMENDED alerts.
    move_in_ym: Optional[str] = None
    # V2 실거래가 면적 기준 (EXCLUSIVE_M2 / SUPPLY_M2 / UNKNOWN) of min/max_area_m2. In-memory enrichment only:
    # not persisted in `chungyak_notices`, EXCLUDED from `hash_payload()` and from equality.
    area_basis: str = field(default="UNKNOWN", compare=False)

    def hash_payload(self) -> dict[str, Any]:
        """Canonical, deterministic subset used for amendment (정정공고) detection.

        Never add `max_cmpet_rate` / `cmpet_summary` / `move_in_ym` here (volatile / additive sidecar data).
        `min_price_eok` / `min_area_m2` / `max_area_m2` are enrichment from the 주택형별 상세(Mdl) batch and are
        likewise EXCLUDED, so Mdl backfills / Mdl outages never produce false AMENDED alerts."""
        return {
            "notice_type": self.notice_type.value,
            "house_type": self.house_type.value,
            "house_name": self.house_name.strip(),
            "region_sido": self.region_sido,
            "region_sigungu": self.region_sigungu,
            "address": self.address.strip(),
            "supply_households": self.supply_households,
            "announce_date": self.announce_date.isoformat() if self.announce_date else None,
            "receipt_start": self.receipt_start.isoformat() if self.receipt_start else None,
            "receipt_end": self.receipt_end.isoformat() if self.receipt_end else None,
            "winner_date": self.winner_date.isoformat() if self.winner_date else None,
            "homepage_url": self.homepage_url.strip(),
            "is_regulated": self.is_regulated,
            "special_supply_types": sorted(set(self.special_supply_types)),
        }

    @staticmethod
    def _digest(payload: dict[str, Any]) -> str:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def legacy_hash_payload(
        self,
        *,
        min_price_eok: Optional[Decimal] = None,
        min_area_m2: Optional[Decimal] = None,
        max_area_m2: Optional[Decimal] = None,
    ) -> dict[str, Any]:
        """Pre-Mdl hash payload (included price/area). Used only to recognise rows stored with the old hash.

        The price/area values are supplied by the caller (normally the values stored alongside the old hash)."""
        return {
            **self.hash_payload(),
            "min_area_m2": decimal_text(min_area_m2),
            "max_area_m2": decimal_text(max_area_m2),
            "min_price_eok": decimal_text(min_price_eok),
        }

    def compute_legacy_hash(
        self,
        *,
        min_price_eok: Optional[Decimal] = None,
        min_area_m2: Optional[Decimal] = None,
        max_area_m2: Optional[Decimal] = None,
    ) -> str:
        return self._digest(self.legacy_hash_payload(
            min_price_eok=min_price_eok, min_area_m2=min_area_m2, max_area_m2=max_area_m2,
        ))

    def compute_content_hash(self) -> str:
        return self._digest(self.hash_payload())

    def ensure_hash(self) -> "ChungyakNotice":
        self.content_hash = self.compute_content_hash()
        return self


@dataclass
class UserProfile:
    """Every field except `chat_id` is nullable: None means "not answered yet" (unknown)."""

    chat_id: str
    residence_sido: Optional[str] = None
    residence_sigungu: Optional[str] = None
    residence_years: Optional[int] = None
    is_homeless: Optional[bool] = None
    is_household_head: Optional[bool] = None
    account_months: Optional[int] = None
    deposit_manwon: Optional[int] = None
    payment_count: Optional[int] = None
    preferred_regions: Optional[list[str]] = None
    max_price_eok: Optional[Decimal] = None
    desired_area_m2: Optional[Decimal] = None
    special_types: Optional[list[str]] = None
    include_officetel: Optional[bool] = None
    custom_alert_enabled: Optional[bool] = None
    # 출생연도 (나이는 매년 바뀌므로 저장하지 않음), 통장 종류, 가점(0~84), 공공 납입 인정금액(만원; 예치금과 별개)
    birth_year: Optional[int] = None
    account_type: Optional[AccountType] = None
    chungyak_score: Optional[int] = None
    recognized_amount_manwon: Optional[int] = None
    # 맞춤 알림 범위: False(기본) = 확인필요(PARTIAL_UNKNOWN) 포함 / True = 자격확정(ELIGIBLE)만. 답변 필드 아님.
    confirmed_only: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

    ANSWER_FIELDS: ClassVar[tuple[str, ...]] = (
        "residence_sido", "residence_sigungu", "residence_years", "is_homeless", "is_household_head", "account_months",
        "deposit_manwon", "payment_count", "preferred_regions", "max_price_eok", "desired_area_m2",
        "special_types", "birth_year", "account_type", "chungyak_score", "recognized_amount_manwon",
    )

    def __post_init__(self) -> None:
        self.account_type = AccountType.parse(self.account_type)
        self.birth_year = validate_birth_year(self.birth_year)
        self.chungyak_score = validate_chungyak_score(self.chungyak_score)
        self.recognized_amount_manwon = validate_recognized_amount(self.recognized_amount_manwon)

    def age_in(self, year: int) -> Optional[int]:
        """만 나이가 아닌 연 나이(year - birth_year). birth_year 미입력 -> None."""
        return None if self.birth_year is None else year - self.birth_year

    def is_empty(self) -> bool:
        return all(getattr(self, name) in (None, []) for name in self.ANSWER_FIELDS)

    @property
    def alerts_on(self) -> bool:
        # Default ON (None) for custom alerts once the user has a profile row.
        return self.custom_alert_enabled is not False


AREA_BUCKETS: tuple[str, ...] = ("59", "84", "85+")
AREA_BUCKET_LABELS: dict[str, str] = {"59": "~59㎡", "84": "60~84㎡", "85+": "85㎡+"}


def area_bucket_of(area_m2: Optional[Decimal]) -> Optional[str]:
    """`~59`: area < 60, `84`: 60 <= area <= 85, `85+`: area > 85. None -> None (unknown)."""
    if area_m2 is None:
        return None
    if area_m2 < Decimal("60"):
        return "59"
    if area_m2 <= Decimal("85"):
        return "84"
    return "85+"


@dataclass
class RegularSubPrefs:
    """08:00 정기 다이제스트 구독 + 시장 필터 (`chungyak_regular_subs`). 맞춤(UserProfile) 자격과 완전히 분리된다.

    `areas=None` -> 전체 면적, `regions=None` -> 전국 (`sub_regions_json`), `max_price_eok=None` -> 금액 제한 없음
    (`sub_max_price_eok`). `sub_regions` / `sub_max_price_eok` 는 DB 컬럼명과 같은 읽기 전용 별칭이다."""

    chat_id: str
    is_enabled: bool = False
    moosunwi: bool = True
    public: bool = True
    general: bool = True
    areas: Optional[list[str]] = None
    deadline_d1: bool = False
    regions: Optional[list[str]] = None
    max_price_eok: Optional[Decimal] = None

    @property
    def sub_regions(self) -> Optional[list[str]]:
        return self.regions

    @property
    def sub_max_price_eok(self) -> Optional[Decimal]:
        return self.max_price_eok

    def wants_region(self, notice: "ChungyakNotice") -> bool:
        if not self.regions:
            return True
        if not notice.region_sido:
            return True  # 공고 지역 미상 -> 제외하지 않음 (unknown != false)
        return notice.region_sido in self.regions

    def wants_price(self, notice: "ChungyakNotice") -> bool:
        if self.max_price_eok is None or notice.min_price_eok is None:
            return True  # 제한 없음 / 분양가 미공개 -> 제외하지 않음
        return notice.min_price_eok <= self.max_price_eok

    def matches(self, notice: "ChungyakNotice") -> bool:
        """순수 시장 필터 (유형·지역·금액·평형). D-1 마감 필터는 날짜가 필요해 호출부에서 적용한다."""
        return (
            self.wants_type(notice.notice_type)
            and self.wants_region(notice)
            and self.wants_price(notice)
            and self.wants_area(notice)
        )

    def wants_type(self, notice_type: NoticeType) -> bool:
        if notice_type == NoticeType.MOOSUNWI:
            return self.moosunwi
        if notice_type == NoticeType.PUBLIC:
            return self.public
        return self.general  # APT_GENERAL / IMUI / CANCEL_RE

    def wants_area(self, notice: "ChungyakNotice") -> bool:
        if not self.areas:
            return True
        lo = area_bucket_of(notice.min_area_m2) or area_bucket_of(notice.max_area_m2)
        hi = area_bucket_of(notice.max_area_m2) or lo
        if lo is None or hi is None:
            return True  # 면적 미상 -> 제외하지 않음 (unknown != false)
        i, j = sorted((AREA_BUCKETS.index(lo), AREA_BUCKETS.index(hi)))
        return bool(set(AREA_BUCKETS[i:j + 1]) & set(self.areas))


class StrategyState(str, Enum):
    """유리한 청약방식 추천 상태. [DATA-01] unknown 입력은 MATCHED 로 승격되지 않는다."""

    MATCHED = "MATCHED"                # 입력된 조건으로 확인된 경로
    POSSIBLE = "POSSIBLE"              # 경로는 열려 있으나 일부 조건 미확인
    UNKNOWN = "UNKNOWN"                # 조건 미입력 -> 추천 불가
    NOT_APPLICABLE = "NOT_APPLICABLE"  # 자격 미충족 (추천 없음)


@dataclass(frozen=True)
class StrategyRecommendation:
    track: str  # MOOSUNWI / SPECIAL:<CODE> / GENERAL_LOCAL / GENERAL_OTHER / NONE / UNKNOWN
    state: StrategyState
    label: str
    reasons: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()


@dataclass
class EligibilityResult:
    status: EligibilityStatus
    reasons: list[str] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    residence_priority: str = "UNKNOWN"  # LOCAL / AREA / NATIONWIDE / NONE / UNKNOWN
    required_deposit_manwon: Optional[int] = None
    special_matches: list[str] = field(default_factory=list)
    strategy: Optional[StrategyRecommendation] = None
