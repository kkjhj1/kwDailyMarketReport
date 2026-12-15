"""Conditional `/plan` parser and safe curation planner for YOLO Bot.

The planner intentionally keeps the command surface small.  User-provided
natural language is parsed into enums first; renderers only receive those
normalised values and never echo the original command.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
import re
import unicodedata
from typing import Any, Mapping, Optional, Sequence

from yolo_brief.models import (
    ActivityMode,
    Season,
    SettingType,
    SoloArchetype,
    TimeSlot,
    WeatherClass,
    WeatherSnapshot,
    YoloCuration,
    YoloUserProfile,
    is_curation_valid_on,
    is_temp_in_range,
)
from yolo_brief.weather_engine import (
    evaluate_weather_gate,
    get_kst_season,
    get_kst_today,
    temperature_bonus,
)


class BudgetTier(str, Enum):
    ALL = "ALL"
    FREE = "FREE"
    FREE_OR_10K = "FREE_OR_10K"
    UNDER_30K = "UNDER_30K"
    FLEX = "FLEX"

    @property
    def cap_krw(self) -> Optional[int]:
        return {
            BudgetTier.ALL: None,
            BudgetTier.FREE: 0,
            BudgetTier.FREE_OR_10K: 10_000,
            BudgetTier.UNDER_30K: 30_000,
            BudgetTier.FLEX: None,
        }[self]

    @property
    def label(self) -> str:
        return {
            BudgetTier.ALL: "예산 전체",
            BudgetTier.FREE: "무료",
            BudgetTier.FREE_OR_10K: "1만원 이하",
            BudgetTier.UNDER_30K: "3만원 이하",
            BudgetTier.FLEX: "예산 자유",
        }[self]


class SettingFilter(str, Enum):
    ALL = "ALL"
    HOME_ONLY = "HOME_ONLY"
    OUT_ONLY = "OUT_ONLY"

    @property
    def label(self) -> str:
        return {
            SettingFilter.ALL: "공간 전체",
            SettingFilter.HOME_ONLY: "집콕",
            SettingFilter.OUT_ONLY: "외출",
        }[self]


class MoodFilter(str, Enum):
    ALL = "ALL"
    ACTIVE = "ACTIVE"
    CALM = "CALM"
    LEARN = "LEARN"

    @property
    def label(self) -> str:
        return {
            MoodFilter.ALL: "기분 전체",
            MoodFilter.ACTIVE: "활동",
            MoodFilter.CALM: "차분",
            MoodFilter.LEARN: "배움",
        }[self]


@dataclass(frozen=True)
class PlanQuery:
    time_slot: TimeSlot = TimeSlot.ALL
    budget_tier: BudgetTier = BudgetTier.ALL
    setting: SettingFilter = SettingFilter.ALL
    mood: MoodFilter = MoodFilter.ALL
    budget_cap_krw: Optional[int] = None
    # Constructor aliases make the public object tolerant of callers that use
    # the enum names (`setting_filter` / `mood_filter`) from the audit wording.
    setting_filter: Optional[SettingFilter] = None
    mood_filter: Optional[MoodFilter] = None
    # Phase D: plain-sanitised leftovers of the `/plan` text that matched no
    # supported condition.  Renderers must still `html.escape` every token.
    unrecognized_tokens: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "unrecognized_tokens", tuple(str(t) for t in self.unrecognized_tokens))
        object.__setattr__(self, "time_slot", TimeSlot(self.time_slot))
        object.__setattr__(self, "budget_tier", BudgetTier(self.budget_tier))
        setting = SettingFilter(self.setting_filter) if self.setting_filter is not None else SettingFilter(self.setting)
        mood = MoodFilter(self.mood_filter) if self.mood_filter is not None else MoodFilter(self.mood)
        object.__setattr__(self, "setting", setting)
        object.__setattr__(self, "mood", mood)
        object.__setattr__(self, "setting_filter", setting)
        object.__setattr__(self, "mood_filter", mood)
        cap = self.budget_cap_krw
        if cap is None:
            cap = self.budget_tier.cap_krw
        if cap is not None and int(cap) < 0:
            raise ValueError("budget_cap_krw must be >= 0")
        object.__setattr__(self, "budget_cap_krw", int(cap) if cap is not None else None)

@dataclass
class PlanResult:
    items: list[YoloCuration]
    query: PlanQuery
    weather_forced_indoor: bool = False
    effective_weather: WeatherClass = WeatherClass.UNKNOWN
    weather_reason: str = "기상 정보 미확인 (안전 실내 모드)"
    relaxed_mood: bool = False
    relaxed_time_slot: bool = False
    effective_setting: SettingFilter = SettingFilter.ALL

    @property
    def mood_relaxed(self) -> bool:
        return self.relaxed_mood

    @property
    def time_slot_relaxed(self) -> bool:
        return self.relaxed_time_slot

    @property
    def relaxation_labels(self) -> tuple[str, ...]:
        labels: list[str] = []
        if self.relaxed_mood:
            labels.append("기분 조건 완화")
        if self.relaxed_time_slot:
            labels.append("시간대 조건 완화")
        return tuple(labels)


_COMMAND_RE = re.compile(r"^/plan(?:@[A-Za-z0-9_]+)?(?:\s+(?P<args>.*))?$", re.IGNORECASE)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

MAX_PLAN_CHARS = 200
MAX_PLAN_BYTES = 600
MAX_UNRECOGNIZED_TOKENS = 5
MAX_UNRECOGNIZED_TOTAL_CHARS = 120
MAX_UNRECOGNIZED_TOKEN_CHARS = 20

_HOME_WORDS = ("집콕", "집에서", "홈", "집안", "집 안")
_OUT_WORDS = ("외출", "밖", "야외")
_FREE_WORDS = ("무료", "0원")
_BUDGET_RE = re.compile(r"(?:1만원|10,?000원|3만원|30,?000원)")
_FLEX_WORDS = ("자유",)
_SLOT_WORDS = ("2시간", "두시간", "2h", "반나절", "하루", "1박", "종일")
_MOOD_WORDS = (
    "활동", "운동", "액티브",
    "차분", "휴식", "힐링",
    "배움", "학습", "자기계발", "공부",
)
_RECOGNIZED_WORDS = _HOME_WORDS + _OUT_WORDS + _FREE_WORDS + _FLEX_WORDS + _SLOT_WORDS + _MOOD_WORDS


def _is_recognized_token(token: str) -> bool:
    if token == "집":
        return True
    return _contains_any(token.lower(), _RECOGNIZED_WORDS) or bool(_BUDGET_RE.search(token))


def _plain_token(token: str) -> str:
    """Drop format/control/surrogate code points (zero-width, bidi overrides...)
    and cap the length; HTML escaping is still the renderer's job."""
    kept = "".join(
        ch for ch in token
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")
    )
    return kept.strip()[:MAX_UNRECOGNIZED_TOKEN_CHARS]


def _collect_unrecognized(args: str) -> tuple[str, ...]:
    """Up to 5 plain-sanitised tokens (<= 120 chars total) that matched no condition."""
    out: list[str] = []
    total = 0
    for raw_token in args.replace("집 안", "집안").split():
        if _is_recognized_token(raw_token):
            continue
        token = _plain_token(raw_token)
        if not token or token in out:
            continue
        if len(out) >= MAX_UNRECOGNIZED_TOKENS or total + len(token) > MAX_UNRECOGNIZED_TOTAL_CHARS:
            break
        out.append(token)
        total += len(token)
    return tuple(out)


def _contains_any(text: str, words: Sequence[str]) -> bool:
    return any(word in text for word in words)


def parse_plan_command(text: str) -> tuple[Optional[PlanQuery], Optional[str]]:
    """Parse exactly `/plan` or `/plan@BotName` plus a small option vocabulary."""
    raw = str(text or "").strip()
    if len(raw) > MAX_PLAN_CHARS or len(raw.encode("utf-8", "surrogatepass")) > MAX_PLAN_BYTES:
        return None, "맞춤 플랜 명령은 200자 이내로 입력해 주세요."
    if _CONTROL_RE.search(raw):
        return None, "맞춤 플랜 명령에 사용할 수 없는 제어 문자가 있어요."
    match = _COMMAND_RE.fullmatch(raw)
    if not match:
        if re.match(r"^/plan", raw, re.IGNORECASE):
            return None, "맞춤 플랜은 /plan 또는 /plan@BotName 형식으로 입력해 주세요."
        return None, None
    args = (match.group("args") or "").strip()

    wants_home = _contains_any(args, _HOME_WORDS) or "집" in args.split()
    wants_out = _contains_any(args, _OUT_WORDS)
    if wants_home and wants_out:
        return None, "공간 조건은 집콕과 외출 중 하나만 선택해 주세요."

    budget = BudgetTier.ALL
    cap: Optional[int] = None
    if _contains_any(args, ("무료", "0원")):
        budget, cap = BudgetTier.FREE, 0
    elif re.search(r"(?:1만원|10,?000원)", args):
        budget, cap = BudgetTier.FREE_OR_10K, 10_000
    elif re.search(r"(?:3만원|30,?000원)", args):
        budget, cap = BudgetTier.UNDER_30K, 30_000
    elif "자유" in args:
        budget = BudgetTier.FLEX

    slot = TimeSlot.ALL
    if _contains_any(args, ("2시간", "두시간", "2h")):
        slot = TimeSlot.QUICK_2H
    elif "반나절" in args:
        slot = TimeSlot.HALF_DAY
    elif _contains_any(args, ("하루", "1박", "종일")):
        slot = TimeSlot.FULL_OR_TRIP

    mood = MoodFilter.ALL
    if _contains_any(args, ("활동", "운동", "액티브")):
        mood = MoodFilter.ACTIVE
    elif _contains_any(args, ("차분", "휴식", "힐링")):
        mood = MoodFilter.CALM
    elif _contains_any(args, ("배움", "학습", "자기계발", "공부")):
        mood = MoodFilter.LEARN

    setting = SettingFilter.HOME_ONLY if wants_home else (SettingFilter.OUT_ONLY if wants_out else SettingFilter.ALL)
    return PlanQuery(
        time_slot=slot,
        budget_tier=budget,
        setting=setting,
        mood=mood,
        budget_cap_krw=cap,
        unrecognized_tokens=_collect_unrecognized(args),
    ), None


def _mood_matches(curation: YoloCuration, mood: MoodFilter) -> bool:
    if mood == MoodFilter.ALL:
        return True
    arcs = set(curation.archetypes)
    if mood == MoodFilter.ACTIVE:
        return SoloArchetype.ACTIVE_CHALLENGER in arcs
    if mood == MoodFilter.CALM:
        return SoloArchetype.WELLNESS_DEEPDIVER in arcs
    return SoloArchetype.URBAN_HIPSTER in arcs


def _setting_matches(curation: YoloCuration, setting: SettingFilter) -> bool:
    if setting == SettingFilter.ALL:
        return True
    if setting == SettingFilter.HOME_ONLY:
        return curation.setting == SettingType.HOME
    return curation.setting in (SettingType.URBAN, SettingType.OUTDOOR)


def _budget_matches(curation: YoloCuration, query: PlanQuery) -> bool:
    cap = query.budget_cap_krw
    if cap is None:
        return True
    # [DATA-01] Unknown budgets never pass a bounded tier, including FREE.
    return curation.budget_known and curation.known_budget_krw is not None and curation.known_budget_krw <= cap


def _rank_plan(
    items: Sequence[YoloCuration],
    user: YoloUserProfile,
    user_stats: Optional[Mapping[str, Mapping[str, Any]]],
    feels_like_c: Optional[float] = None,
) -> list[YoloCuration]:
    stats = user_stats or {}

    def key(item: YoloCuration) -> tuple[float, int, str]:
        profile_bonus = 1 if user.archetype and user.archetype in item.archetypes else 0
        seen = int((stats.get(item.id) or {}).get("seen_30d_count") or 0)
        score = (
            float(item.priority)
            + profile_bonus * 20
            - min(seen, 3) * 8
            + temperature_bonus(item, feels_like_c)
        )
        return (-score, -item.priority, item.id)

    return sorted(items, key=key)


def plan_curations(
    user: YoloUserProfile,
    curations: Sequence[YoloCuration],
    query: PlanQuery,
    snapshot: Optional[WeatherSnapshot] = None,
    ref_date: Optional[date] = None,
    user_stats: Optional[Mapping[str, Mapping[str, Any]]] = None,
    limit: int = 3,
) -> PlanResult:
    """Return a safe, conditionally filtered plan without relaxing its budget."""
    # Late import: matching.py re-exports this module at import time (circular otherwise).
    from yolo_brief.matching import is_transport_compatible

    query = query if isinstance(query, PlanQuery) else PlanQuery(**dict(query))
    take = max(1, int(limit))
    severe, weather, reason = evaluate_weather_gate(snapshot)
    forced = severe and query.setting == SettingFilter.OUT_ONLY
    effective_setting = SettingFilter.ALL if forced else query.setting
    season = get_kst_season(ref_date)
    ref_day = get_kst_today(ref_date)
    feels = snapshot.feels_like_c if snapshot is not None else None

    base: list[YoloCuration] = []
    for curation in curations:
        if not curation.is_active or not curation.solo_tags:
            continue
        if curation.season not in (season, Season.ALL):
            continue
        # Operating date window & feels-like range: hard gates, never relaxed.
        if not is_curation_valid_on(curation, ref_day):
            continue
        if not is_temp_in_range(curation, feels):
            continue
        if user.archetype is not None and not any(
            arc in curation.archetypes for arc in (user.archetype, user.secondary_archetype)
            if arc is not None
        ):
            continue
        # Safety is applied before any later relaxation and is never undone.
        if severe and curation.activity_mode == ActivityMode.OUTDOOR:
            continue
        if not _setting_matches(curation, effective_setting):
            continue
        # Same asymmetric hard gate as matching (PUBLIC drops CAR-only; CAR/ALL keep all); never relaxed.
        if not is_transport_compatible(curation, user):
            continue
        if not _budget_matches(curation, query):
            continue
        base.append(curation)

    def select(*, use_mood: bool, use_slot: bool) -> list[YoloCuration]:
        pool = base
        if use_mood and query.mood != MoodFilter.ALL:
            pool = [c for c in pool if _mood_matches(c, query.mood)]
        if use_slot and query.time_slot != TimeSlot.ALL:
            pool = [c for c in pool if c.time_slot in (query.time_slot, TimeSlot.ALL)]
        return _rank_plan(pool, user, user_stats, feels_like_c=feels)[:take]

    target = min(3, take)
    items = select(use_mood=True, use_slot=True)
    relaxed_mood = False
    relaxed_slot = False
    if len(items) < target and query.mood != MoodFilter.ALL:
        relaxed_mood = True
        items = select(use_mood=False, use_slot=True)
    if len(items) < target and query.time_slot != TimeSlot.ALL:
        relaxed_slot = True
        items = select(use_mood=False, use_slot=False)

    return PlanResult(
        items=items,
        query=query,
        weather_forced_indoor=forced,
        effective_weather=weather,
        weather_reason=reason,
        relaxed_mood=relaxed_mood,
        relaxed_time_slot=relaxed_slot,
        effective_setting=effective_setting,
    )


__all__ = [
    "BudgetTier",
    "SettingFilter",
    "MoodFilter",
    "PlanQuery",
    "PlanResult",
    "parse_plan_command",
    "plan_curations",
]
