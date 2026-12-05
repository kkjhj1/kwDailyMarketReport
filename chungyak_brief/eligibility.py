"""3-State eligibility engine (ELIGIBLE / PARTIAL_UNKNOWN / INELIGIBLE) for 청약 notices.

Invariants:
- Unknown (None) profile answers never count as satisfied: they yield PARTIAL_UNKNOWN, never ELIGIBLE.
- An empty profile (only `chat_id`) is always PARTIAL_UNKNOWN unless a hard exclusion applies.
- Prices/areas are compared as `Decimal` (never float).
- Status describes 1순위(또는 특별공급) 신청 가능성 — 최종 자격은 입주자모집공고 원문으로 확인해야 한다.
"""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
from typing import Any, Optional

from chungyak_brief.models import (
    AccountType,
    ChungyakNotice,
    EligibilityResult,
    EligibilityStatus,
    NoticeType,
    SPECIAL_SUPPLY_TYPES,
    StrategyRecommendation,
    StrategyState,
    UserProfile,
    decimal_text,
)

RULES_PATH = Path(__file__).resolve().with_name("rules_2026.json")
# [DATA-01] 특공 소득·자산 등 세부요건은 입력받지 않으므로 항상 "확인필요" (가짜 커트라인 금지).
SPECIAL_DETAIL_UNKNOWN = "특공 세부요건(소득·자산 등)"
_RULES_CACHE: dict[str, Any] | None = None


def load_rules(path: str | Path | None = None) -> dict[str, Any]:
    global _RULES_CACHE
    if path is None and _RULES_CACHE is not None:
        return _RULES_CACHE
    rules = json.loads(Path(path or RULES_PATH).read_text(encoding="utf-8"))
    if path is None:
        _RULES_CACHE = rules
    return rules


class EligibilityEngine:
    def __init__(self, rules: Optional[dict[str, Any]] = None) -> None:
        self.rules = rules or load_rules()
        self._groups: dict[str, str] = {}
        for group, members in self.rules["region_groups"].items():
            for sido in members:
                self._groups[sido] = group
        self._capital = set(self.rules["capital_area"])

    # ------------------------------------------------------------------ helpers
    def region_group(self, sido: Optional[str]) -> Optional[str]:
        if not sido:
            return None
        return self._groups.get(sido, "OTHER")

    def region_group_label(self, sido: Optional[str]) -> Optional[str]:
        group = self.region_group(sido)
        return self.rules["region_group_labels"].get(group) if group else None

    @staticmethod
    def area_band(area_m2: Optional[Decimal]) -> str:
        if area_m2 is None:
            return "85"
        if area_m2 <= Decimal("85"):
            return "85"
        if area_m2 <= Decimal("102"):
            return "102"
        if area_m2 <= Decimal("135"):
            return "135"
        return "all"

    def required_deposit(self, residence_sido: Optional[str], area_m2: Optional[Decimal]) -> Optional[int]:
        """민영주택 1순위 예치기준금액(만원) — 신청자 거주지 기준."""
        group = self.region_group(residence_sido)
        if group is None:
            return None
        return int(self.rules["deposit_table_manwon"][group][self.area_band(area_m2)])

    def _requirement(self, table: str, notice: ChungyakNotice) -> tuple[int, bool]:
        """Returns (required value, is_conservative_guess). Unknown regulation -> strictest value."""
        req = self.rules[table]
        if notice.is_regulated is True:
            return int(req["regulated"]), False
        if notice.is_regulated is None:
            return int(req["regulated"]), True
        key = "capital_area" if notice.region_sido in self._capital else "non_capital"
        return int(req[key]), False

    def residence_priority(self, notice: ChungyakNotice, profile: UserProfile) -> str:
        if notice.notice_type.value in self.rules["nationwide_types"]:
            return "NATIONWIDE"
        if not profile.residence_sido or not notice.region_sido:
            return "UNKNOWN"
        if profile.residence_sido == notice.region_sido:
            return "LOCAL"
        if profile.residence_sido in self._capital and notice.region_sido in self._capital:
            return "AREA"
        return "NONE"

    @staticmethod
    def _account_type_failures(notice: ChungyakNotice, profile: UserProfile) -> list[str]:
        """통장 종류 하드 제외 사유. 공공=종합·저축 / 민영=종합·예금·부금(부금은 전용 85㎡ 이하) / 무순위=무관."""
        atype = profile.account_type
        if atype is None or notice.notice_type == NoticeType.MOOSUNWI:
            return []
        fails: list[str] = []
        if notice.notice_type == NoticeType.PUBLIC:
            if atype in (AccountType.DEPOSIT, AccountType.INSTALLMENT):
                fails.append("청약예금·부금은 공공분양 불가")
        elif notice.notice_type == NoticeType.APT_GENERAL:
            if atype == AccountType.SAVINGS:
                fails.append("청약저축은 민영주택 불가")
            elif atype == AccountType.INSTALLMENT:
                area = notice.max_area_m2 if notice.max_area_m2 is not None else notice.min_area_m2
                if area is not None and area > Decimal("85"):
                    fails.append("청약부금은 전용 85㎡ 이하만 가능")
        return fails

    # ------------------------------------------------------------------ main
    def evaluate(self, notice: ChungyakNotice, profile: UserProfile) -> EligibilityResult:
        rules = self.rules
        nt = notice.notice_type.value
        hard: list[str] = []
        unknown: list[str] = []
        reasons: list[str] = []
        general_fail: list[str] = []
        general_unknown: list[str] = []

        # 0) 오피스텔·도시형생활주택: 기본 제외 (명시적 opt-in 시에만 포함)
        if notice.house_type.value in rules["excluded_house_types_default"] and profile.include_officetel is not True:
            hard.append("오피스텔·도시형 제외 (옵트인 필요)")

        # 1) 관심 지역
        if profile.preferred_regions:
            if notice.region_sido and notice.region_sido not in profile.preferred_regions:
                hard.append("관심 지역 아님")
            elif not notice.region_sido:
                unknown.append("공고 지역 미상")

        # 2) 예산 상한 (Decimal)
        if profile.max_price_eok is not None:
            if notice.min_price_eok is None:
                unknown.append("분양가 미공개")
            elif notice.min_price_eok > profile.max_price_eok:
                hard.append(
                    f"최저 분양가 {decimal_text(notice.min_price_eok)}억 > 상한 {decimal_text(profile.max_price_eok)}억"
                )
            else:
                reasons.append("예산 이내")

        # 3) 거주지 우선순위
        priority = self.residence_priority(notice, profile)
        if priority == "UNKNOWN":
            unknown.append("거주지" if not profile.residence_sido else "공고 지역 미상")
        elif priority == "LOCAL" and notice.is_regulated is not False:
            min_years = int(rules["local_priority_min_residence_years_regulated"])
            if profile.residence_years is None:
                if notice.is_regulated is True:
                    unknown.append("거주기간")
            elif profile.residence_years < min_years and notice.is_regulated is True:
                priority = "AREA"
                reasons.append(f"거주 {min_years}년 미만 → 기타지역 순위")
        if priority == "NONE" and nt in rules["residence_required_types"]:
            hard.append("공급 지역 거주 요건 미충족")
        elif priority == "LOCAL":
            reasons.append("해당지역 우선")
        elif priority == "AREA":
            reasons.append("기타지역(광역권)")
        elif priority == "NATIONWIDE":
            reasons.append("전국 신청 가능")

        # 4) 무주택 요건
        if nt in rules["homeless_required_types"]:
            if profile.is_homeless is None:
                unknown.append("무주택 여부")
            elif profile.is_homeless is False:
                hard.append("무주택 요건 미충족")

        # 5) 1순위 통장 요건 (일반공급 경로)
        required_deposit: Optional[int] = None
        if nt in rules["account_required_types"]:
            if nt == "PUBLIC":
                need, guessed = self._requirement("public_first_priority_min_payments", notice)
                if profile.payment_count is None:
                    general_unknown.append("납입 횟수")
                elif profile.payment_count < need:
                    if guessed and profile.payment_count >= int(
                        rules["public_first_priority_min_payments"]["non_capital"]
                    ):
                        general_unknown.append("규제지역 여부")
                    else:
                        general_fail.append(f"납입 {profile.payment_count}회 < {need}회")
            else:
                need, guessed = self._requirement("first_priority_min_account_months", notice)
                if profile.account_months is None:
                    general_unknown.append("청약통장 가입기간")
                elif profile.account_months < need:
                    if guessed and profile.account_months >= int(
                        rules["first_priority_min_account_months"]["non_capital"]
                    ):
                        general_unknown.append("규제지역 여부")
                    else:
                        general_fail.append(f"가입 {profile.account_months}개월 < {need}개월")
                area = profile.desired_area_m2 if profile.desired_area_m2 is not None else notice.min_area_m2
                required_deposit = self.required_deposit(profile.residence_sido, area)
                if required_deposit is None:
                    general_unknown.append("예치금 기준(거주지)")
                elif profile.deposit_manwon is None:
                    general_unknown.append("예치금")
                elif profile.deposit_manwon < required_deposit:
                    general_fail.append(f"예치금 {profile.deposit_manwon}만 < {required_deposit}만")
                if notice.is_regulated is True:
                    if profile.is_household_head is None:
                        general_unknown.append("세대주 여부")
                    elif profile.is_household_head is False:
                        general_fail.append("규제지역 1순위 세대주 요건")

        # 5-1) 청약통장 종류 (결정적 규칙; 무순위는 통장 무관, 미입력은 unknown 으로만 취급)
        hard.extend(self._account_type_failures(notice, profile))
        if profile.account_type is None and notice.notice_type in (NoticeType.PUBLIC, NoticeType.APT_GENERAL):
            unknown.append("통장 종류")

        # 6) 특별공급 (본인 신고 유형 ∩ 공고 유형, 무주택 필수)
        special_matches: list[str] = []
        user_sp = set(profile.special_types or [])
        notice_sp = set(notice.special_supply_types or [])
        sp_rules = rules["special_supply"]
        for code in sorted(user_sp & notice_sp):
            meta = sp_rules.get(code)
            if not meta:
                continue
            if meta.get("requires_homeless") and profile.is_homeless is not True:
                continue
            special_matches.append(meta["label"])
        special_ok = bool(special_matches)
        if special_ok:
            reasons.append("특별공급: " + "·".join(special_matches))
        # [DATA-01] 특공 세부요건(소득·자산·혼인기간 등)은 프로필에 없으므로 절대 충족으로 간주하지 않는다.
        # 본인 신고 유형 ∩ 공고 유형이 (무주택 미충족으로 배제된 경우를 제외하고) 있으면 확인필요로 남긴다.
        special_detail_unknown = any(
            sp_rules.get(code) and not (sp_rules[code].get("requires_homeless") and profile.is_homeless is False)
            for code in user_sp & notice_sp
        )

        # ---- verdict
        result = self._verdict(
            profile, hard, unknown, reasons, general_fail, general_unknown, priority, required_deposit,
            special_matches, special_detail_unknown,
        )
        result.strategy = self.recommend_strategy(notice, profile, result)
        return result

    def _verdict(
        self,
        profile: UserProfile,
        hard: list[str],
        unknown: list[str],
        reasons: list[str],
        general_fail: list[str],
        general_unknown: list[str],
        priority: str,
        required_deposit: Optional[int],
        special_matches: list[str],
        special_detail_unknown: bool = False,
    ) -> EligibilityResult:
        special_ok = bool(special_matches)
        if hard:
            return EligibilityResult(
                status=EligibilityStatus.INELIGIBLE,
                reasons=hard + reasons,
                unknowns=unknown,
                residence_priority=priority,
                required_deposit_manwon=required_deposit,
                special_matches=special_matches,
            )
        if general_fail and not special_ok:
            return EligibilityResult(
                status=EligibilityStatus.INELIGIBLE,
                reasons=general_fail + reasons,
                unknowns=unknown + general_unknown,
                residence_priority=priority,
                required_deposit_manwon=required_deposit,
                special_matches=special_matches,
            )
        # 일반공급이 막혔지만 특별공급 경로가 열린 경우 일반공급 미확인 항목은 무관하다.
        all_unknown = list(unknown) + ([] if (general_fail and special_ok) else list(general_unknown))
        # 하드 제외·일반공급 탈락(특공 경로 없음)은 위에서 이미 INELIGIBLE 로 반환되었다. 여기까지 온 특공 교집합은
        # 세부요건 미확인이므로 ELIGIBLE 이 될 수 없다 (일반공급 탈락을 특공이 구제한 경우 포함).
        if special_detail_unknown and SPECIAL_DETAIL_UNKNOWN not in all_unknown:
            all_unknown.append(SPECIAL_DETAIL_UNKNOWN)
        if all_unknown or profile.is_empty():
            if profile.is_empty() and "프로필 미입력" not in all_unknown:
                all_unknown.insert(0, "프로필 미입력")
            status = EligibilityStatus.PARTIAL_UNKNOWN
        else:
            status = EligibilityStatus.ELIGIBLE
        return EligibilityResult(
            status=status,
            reasons=reasons + general_fail,
            unknowns=all_unknown,
            residence_priority=priority,
            required_deposit_manwon=required_deposit,
            special_matches=special_matches,
        )

    # ------------------------------------------------------------------ strategy (유리한 청약방식)
    def special_labels(self) -> dict[str, str]:
        return {code: str(meta.get("label") or code) for code, meta in self.rules["special_supply"].items()}

    def recommend_strategy(
        self,
        notice: ChungyakNotice,
        profile: UserProfile,
        result: Optional[EligibilityResult] = None,
    ) -> StrategyRecommendation:
        """Rule-based track recommendation. [DATA-01]: no numeric scores, and unknown (None) answers are never
        replaced by defaults — they keep the state at POSSIBLE / UNKNOWN instead of MATCHED.
        Never recommends a 85㎡ 초과 추첨제 track (no lottery-ratio field exists)."""
        if result is None:
            result = self.evaluate(notice, profile)
        unknowns = tuple(result.unknowns[:3])
        if result.status == EligibilityStatus.INELIGIBLE:
            return StrategyRecommendation(
                track="NONE",
                state=StrategyState.NOT_APPLICABLE,
                label="자격 요건 미충족",
                reasons=tuple(result.reasons[:2]),
            )
        eligible = result.status == EligibilityStatus.ELIGIBLE

        # 1) 무순위(사후접수) 공고 — [DATA-01] ELIGIBLE 만 MATCHED, PARTIAL_UNKNOWN 은 POSSIBLE.
        if notice.notice_type == NoticeType.MOOSUNWI:
            return StrategyRecommendation(
                track="MOOSUNWI",
                state=StrategyState.MATCHED if eligible else StrategyState.POSSIBLE,
                label="무순위(줍줍) 신청",
                reasons=("무순위 공고 · 우선 검토",),
                unknowns=unknowns,
            )

        # 2) 특별공급: 본인 신고 유형 ∩ 공고 유형 (무주택 필수 유형은 is_homeless=False 이면 제외)
        labels = self.special_labels()
        sp_rules = self.rules["special_supply"]
        common = set(profile.special_types or []) & set(notice.special_supply_types or [])
        ordered = [c for c in SPECIAL_SUPPLY_TYPES if c in common] + sorted(common - set(SPECIAL_SUPPLY_TYPES))
        for code in ordered:
            meta = sp_rules.get(code)
            if not meta:
                continue
            needs_homeless = bool(meta.get("requires_homeless"))
            if needs_homeless and profile.is_homeless is False:
                continue
            confirmed = (not needs_homeless) or profile.is_homeless is True
            head = () if confirmed else ("무주택 여부",)
            detail = (SPECIAL_DETAIL_UNKNOWN,) if SPECIAL_DETAIL_UNKNOWN in result.unknowns else ()
            sp_unknowns = tuple(dict.fromkeys(head + detail + tuple(result.unknowns)))[:3]
            name = labels.get(code, code)
            return StrategyRecommendation(
                track=f"SPECIAL:{code}",
                state=StrategyState.MATCHED if (eligible and confirmed) else StrategyState.POSSIBLE,
                label=f"{name} 특공 우선",
                reasons=(f"특별공급 {name} 해당 신고",),
                unknowns=sp_unknowns,
            )

        # 3/4) 일반공급 1순위 경로 — 엔진이 거주기간까지 반영한 우선순위(result.residence_priority)를 사용한다.
        # 빈 프로필(모든 답변 None)은 어떤 일반공급 경로도 추천하지 않는다 -> UNKNOWN fallback.
        priority = "UNKNOWN" if profile.is_empty() else (
            result.residence_priority or self.residence_priority(notice, profile)
        )
        # 가점은 표시 전용 (커트라인 필드가 없으므로 가점으로 공고를 제외하지 않는다).
        score_suffix = f" · 가점 {profile.chungyak_score}점" if profile.chungyak_score is not None else ""
        if priority == "LOCAL":
            return StrategyRecommendation(
                track="GENERAL_LOCAL",
                state=StrategyState.MATCHED if (eligible and profile.residence_sido) else StrategyState.POSSIBLE,
                label="1순위 해당지역(시·도 기준)" + score_suffix,
                reasons=("거주 시·도 = 공급 지역",),
                unknowns=unknowns,
            )
        if priority in ("AREA", "NATIONWIDE", "METRO", "NATIONAL"):
            nationwide = priority in ("NATIONWIDE", "NATIONAL")
            return StrategyRecommendation(
                track="GENERAL_OTHER",
                state=StrategyState.MATCHED if eligible else StrategyState.POSSIBLE,
                label="1순위 기타지역(광역/전국)" + score_suffix,
                reasons=("전국 신청 가능",) if nationwide else ("기타지역(광역권)",),
                unknowns=unknowns,
            )

        # Fallback: 조건 미입력/미상 -> 추천 보류 (가짜 확신 금지)
        missing: list[str] = []
        if profile.is_empty():
            missing.append("프로필 미입력")
        if not profile.residence_sido:
            missing.append("거주지")
        if not notice.region_sido:
            missing.append("공고 지역 미상")
        if notice.special_supply_types and profile.special_types is None:
            missing.append("특별공급 유형")
        for u in result.unknowns:
            if u not in missing:
                missing.append(u)
        return StrategyRecommendation(
            track="UNKNOWN",
            state=StrategyState.UNKNOWN,
            label="조건 입력 시 추천",
            unknowns=tuple(missing[:3]),
        )


_DEFAULT_ENGINE: Optional[EligibilityEngine] = None


def recommend_strategy(
    notice: ChungyakNotice,
    profile: UserProfile,
    result: Optional[EligibilityResult] = None,
    engine: Optional[EligibilityEngine] = None,
) -> StrategyRecommendation:
    """Module-level wrapper around `EligibilityEngine.recommend_strategy` (default rules)."""
    global _DEFAULT_ENGINE
    if engine is None:
        if _DEFAULT_ENGINE is None:
            _DEFAULT_ENGINE = EligibilityEngine()
        engine = _DEFAULT_ENGINE
    return engine.recommend_strategy(notice, profile, result)


def should_notify(result: EligibilityResult, profile: UserProfile) -> bool:
    """Custom-match alert policy: ELIGIBLE always; PARTIAL_UNKNOWN only with an explicit region interest
    (prevents an empty profile from matching every notice nationwide) and only when the user did not choose
    `confirmed_only` (자격확정만); INELIGIBLE never."""
    if result.status == EligibilityStatus.ELIGIBLE:
        return True
    if getattr(profile, "confirmed_only", False) is True:
        return False
    if result.status == EligibilityStatus.PARTIAL_UNKNOWN:
        return bool(profile.preferred_regions)
    return False
