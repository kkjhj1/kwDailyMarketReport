"""Pure builders for the three Admission personalized push streams.

The builders only select content and prepare a Telegram payload.  They do not
claim delivery slots or make network calls; that boundary lives in
``SafeTelegramDispatcher.dispatch_personalized``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

from admission_brief.models import (
    AdmissionBriefing,
    AdmissionEvent,
    BriefingType,
    ChildProfile,
    EducationStage,
    EventCategory,
    GradeLevel,
    ParentUserProfile,
    TargetGrade,
    TargetRegion,
    admission_track_matches,
    child_filter_summary,
    subject_track_matches,
)
from admission_brief.storage.db import AdmissionDatabase

KST = ZoneInfo("Asia/Seoul")
EXAM_SELECTION_MONTHS = frozenset({4, 5, 6, 7, 10, 11, 12})
WEEKLY_COOLDOWN_DAYS = 28
DDAY_OFFSETS = (3, 1)
ACK_LABEL = "✅ 확인 완료"
# Every stream an item can be recorded under; used for strict ACK ownership checks.
ACK_OWNERSHIP_STREAMS: tuple[str, ...] = ("weekly", "policy", "dday") + tuple(
    f"dday:D{offset}" for offset in DDAY_OFFSETS
)


def dday_stream(days_left: int) -> str:
    """Per-offset history tag so one event can alert at D-3 and again at D-1."""
    return f"dday:D{days_left}"


@dataclass(frozen=True)
class PersonalizedPush:
    """One consolidated, user-specific message ready for safe dispatch."""

    chat_id: str
    briefing: AdmissionBriefing
    item_ids: tuple[str, ...]
    item_kind: str
    stream: str
    reply_markup: Optional[dict[str, Any]] = None


def _kst(value: datetime) -> datetime:
    return value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)


def _children(profile: ParentUserProfile) -> list[ChildProfile]:
    return list(profile.children) if profile.children else [profile.get_active_child()]


def _catalog_filter(catalog: Any, child: ChildProfile, now: datetime, card_type: str) -> tuple[Any, ...]:
    """Call the validated catalog while remaining friendly to small test doubles."""
    try:
        return tuple(catalog.filter(
            child.education_stage,
            child.grade_level,
            month=now.month,
            today=now.date(),
            card_type=card_type,
        ))
    except TypeError:
        try:
            return tuple(catalog.filter(child.education_stage, child.grade_level, card_type=card_type))
        except (AttributeError, TypeError, ValueError):
            return ()
    except (AttributeError, TypeError, ValueError):
        return ()


def _urgent(card: Any) -> bool:
    value = getattr(card, "urgent", getattr(card, "is_urgent", False))
    if isinstance(value, str):
        return value.upper() in {"URGENT", "HIGH", "BREAKING", "TRUE", "1"}
    return bool(value) or str(getattr(card, "urgency", "")).upper() in {"URGENT", "HIGH", "BREAKING"}


def _card_version(card: Any) -> int:
    version = getattr(card, "version", 1)
    return version if type(version) is int and version >= 1 else 1


def _fresh_card(
    db: AdmissionDatabase, chat_id: str, card: Any, stream: str, now: Optional[datetime] = None
) -> bool:
    """Un-ACKed (for this card version) and not recently sent on ``stream``.

    Only the weekly stream uses a cooldown; every other stream stays strict.
    """
    if db.is_card_acked(chat_id, card.content_id, current_version=_card_version(card)):
        return False
    cooldown = WEEKLY_COOLDOWN_DAYS if stream == "weekly" else None
    return not db.has_content_been_sent(
        chat_id, card.content_id, stream, cooldown_days=cooldown, now=now
    )


def _fresh_event(db: AdmissionDatabase, chat_id: str, event: AdmissionEvent, stream: str) -> bool:
    return not db.is_card_acked(chat_id, event.event_id) and not db.has_content_been_sent(
        chat_id, event.event_id, stream
    )


def _target_grade_for_children(children: Iterable[ChildProfile]) -> TargetGrade:
    grades = {child.grade for child in children}
    return next(iter(grades)) if len(grades) == 1 else TargetGrade.ALL


def _fresh_dday_event(
    db: AdmissionDatabase, chat_id: str, event: AdmissionEvent, days_left: int, today: date
) -> bool:
    """Fresh for this D-n offset: not ACKed, not sent under ``dday:D<n>``, and
    not sent today under the plain ``dday`` tag (legacy or mixed-offset days)."""
    if db.is_card_acked(chat_id, event.event_id):
        return False
    if db.has_content_been_sent(chat_id, event.event_id, dday_stream(days_left)):
        return False
    last = db.get_content_sent_at(chat_id, event.event_id, "dday")
    return last is None or _kst(last).date() < today


ACKED_LABEL = "✅ 확인됨"
ACK_TITLE_MAX = 16
CHILD_ITEM_LINES_MAX = 6
CHILD_ITEM_LINE_MAX = 90


def is_ackable_id(item_id: str) -> bool:
    """Catalog ids are already validated as <=24 ASCII.  Event ids can be
    legacy/untrusted, so long/unsafe IDs deliberately get the safe menu action."""
    item_id = str(item_id or "")
    return bool(item_id) and item_id.isascii() and len(item_id) <= 24 and all(
        ch.isalnum() or ch == "-" for ch in item_id
    )


def _short_title(title: Any) -> str:
    text = " ".join(str(title or "").split())
    return text if len(text) <= ACK_TITLE_MAX else text[: ACK_TITLE_MAX - 1] + "…"


def build_ack_keyboard(
    item_ids: Iterable[str],
    *,
    acked: Iterable[str] = (),
    titles: Optional[dict[str, str]] = None,
    include_menu: bool = False,
) -> Optional[dict[str, Any]]:
    """ACK keyboard; acked items show ``✅ 확인됨`` and un-acked keep the ACK action.

    Button text is plain (Telegram does not parse HTML in buttons); child labels
    and titles are never placed inside ``callback_data``.
    """
    rows: list[list[dict[str, str]]] = []
    ackable = [item_id for item_id in item_ids if is_ackable_id(item_id)]
    acked_set = set(acked)
    titles = titles or {}
    for idx, item_id in enumerate(ackable, 1):
        base = ACKED_LABEL if item_id in acked_set else ACK_LABEL
        label = base if len(ackable) == 1 else f"{base} ({idx}/{len(ackable)})"
        title = _short_title(titles.get(item_id, ""))
        if title and len(ackable) > 1:
            label = f"{label} · {title}"
        rows.append([{"text": label, "callback_data": f"adm:ack:{item_id}"}])
    if include_menu or not rows:
        rows.append([{"text": "📚 자세히 보기", "callback_data": "adm:menu"}])
    return {"inline_keyboard": rows} if rows else None


def _ack_markup(
    item_ids: Iterable[str], *, include_menu: bool = False, titles: Optional[dict[str, str]] = None
) -> Optional[dict[str, Any]]:
    return build_ack_keyboard(item_ids, titles=titles, include_menu=include_menu)


def child_label(child: ChildProfile) -> str:
    """Plain ``[첫째 · 중2학년]`` label; the HTML formatter escapes it exactly once."""
    level = child.grade_level
    level_txt = level.label if level not in (None, GradeLevel.ALL, GradeLevel.LEGACY) else child.grade.label
    return f"[{child.alias} · {level_txt}]"


def _attributed_lines(cards: list[Any], attribution: dict[str, list[str]]) -> list[str]:
    """One numbered line per card (matching ACK button order) with child labels."""
    lines: list[str] = []
    for card in cards[:CHILD_ITEM_LINES_MAX]:
        labels = attribution.get(card.content_id, [])
        prefix = " ".join(labels[:3])
        line = f"{prefix} {card.headline}".strip()
        lines.append(line if len(line) <= CHILD_ITEM_LINE_MAX else line[: CHILD_ITEM_LINE_MAX - 1] + "…")
    return lines


def _briefing_from_cards(
    briefing_id: str,
    cards: list[Any],
    now: datetime,
    *,
    target_grade: TargetGrade,
    briefing_type: BriefingType,
    headline_prefix: str,
    silent: bool = True,
) -> AdmissionBriefing:
    summaries: list[str] = []
    todos: list[str] = []
    for card in cards:
        summaries.extend(str(item) for item in getattr(card, "summary_3lines", ())[:3])
        todos.extend(str(item) for item in getattr(card, "action_todos", ())[:2])
    summaries = summaries[:3]
    todos = todos[:6]
    headlines = " · ".join(str(card.headline) for card in cards[:3])
    first = cards[0]
    return AdmissionBriefing(
        briefing_id=briefing_id,
        briefing_type=briefing_type,
        target_grade=target_grade,
        target_region=TargetRegion.ALL,
        headline=f"{headline_prefix}: {headlines}"[:240],
        summary_3lines=summaries,
        so_what=str(getattr(first, "so_what", "")),
        action_todos=todos,
        source_name=str(getattr(first, "source_name", "공식 오피셜")),
        source_url=getattr(first, "source_url", None),
        silent=silent,
        as_of=now.strftime("%Y-%m-%d %H:%M KST"),
    )


def _briefing_from_events(
    briefing_id: str, events: list[AdmissionEvent], now: datetime, *, stream: str
) -> AdmissionBriefing:
    first = events[0]
    summaries: list[str] = []
    todos: list[str] = []
    for event in events:
        summaries.extend(event.summary_3lines[:3])
        todos.extend(event.action_todos[:2])
    breaking = stream == "policy" and any(e.event_type == BriefingType.BREAKING_NEWS for e in events)
    if stream == "policy" and not breaking:
        # Routine official notices (e.g. 교육부 보도자료) are not framed as breaking news.
        briefing_type, head, urgency = BriefingType.POLICY_TRANSLATE, "📢 정책·공식 발표 알림", "NORMAL"
    elif stream == "policy":
        briefing_type, head, urgency = BriefingType.BREAKING_NEWS, "🚨 정책 긴급 알림", "BREAKING"
    else:
        briefing_type, head, urgency = BriefingType.TICKETING_ALERT, "⏰ 자녀 맞춤 행사 D-Day", "HIGH"
    return AdmissionBriefing(
        briefing_id=briefing_id,
        briefing_type=briefing_type,
        target_grade=first.target_grade if all(e.target_grade == first.target_grade for e in events) else TargetGrade.ALL,
        target_region=TargetRegion.ALL,
        headline=(head + " · " + " · ".join(e.title for e in events[:3]))[:240],
        summary_3lines=summaries[:3],
        so_what=first.so_what,
        action_todos=todos[:6],
        booking_url=first.booking_url,
        source_name=first.source_name,
        source_url=first.source_url,
        urgency=urgency,
        category=first.category if stream == "dday" else None,
        silent=False,
        as_of=now.strftime("%Y-%m-%d %H:%M KST"),
    )


def _cadence_allows(stage: EducationStage, now: datetime, urgent: bool) -> bool:
    if stage in {EducationStage.HIGH, EducationStage.POST_HIGH, EducationStage.ALL}:
        return True
    if stage in {EducationStage.MIDDLE, EducationStage.ELEMENTARY}:
        iso_week = now.date().isocalendar().week
        return iso_week % 2 == 0 or now.month in EXAM_SELECTION_MONTHS or urgent
    return False


def build_weekly_personalized_pushes(
    db: AdmissionDatabase, catalog: Any, now_kst: datetime
) -> list[PersonalizedPush]:
    """Build at most one fresh consolidated weekly push per user."""
    now = _kst(now_kst)
    iso_year, iso_week = now.date().isocalendar()[:2]
    pushes: list[PersonalizedPush] = []
    for profile in db.list_subscribers(active_only=True):
        if not profile.weekly_guide_enabled:
            continue
        briefing_id = f"push:weekly:{iso_year}W{iso_week:02d}:{profile.chat_id}"
        if db.has_dispatched(briefing_id, profile.chat_id):
            continue
        cards_by_id: dict[str, Any] = {}
        # One card shared by several children is sent (and ACKed) once per parent;
        # every matching child's label is kept for display.
        attribution: dict[str, list[str]] = {}
        children = _children(profile)
        for child in children:
            candidates = list(_catalog_filter(catalog, child, now, "STUDY_GUIDE"))
            candidates.extend(_catalog_filter(catalog, child, now, "WEEKLY_TODO"))
            urgent = any(_urgent(card) for card in candidates)
            if not _cadence_allows(child.education_stage, now, urgent):
                continue
            for card in candidates:
                if _fresh_card(db, profile.chat_id, card, "weekly", now=now):
                    cards_by_id[card.content_id] = card
                    labels = attribution.setdefault(card.content_id, [])
                    label = child_label(child)
                    if label not in labels:
                        labels.append(label)
        cards = list(cards_by_id.values())
        if not cards:
            continue
        briefing = _briefing_from_cards(
            briefing_id, cards, now, target_grade=_target_grade_for_children(children),
            briefing_type=BriefingType.WEEKLY_TODO, headline_prefix="이번 주 자녀 맞춤 가이드",
        )
        if len(children) > 1:
            briefing.summary_3lines = _attributed_lines(cards, attribution)
        titles = {card.content_id: str(card.headline) for card in cards}
        pushes.append(PersonalizedPush(
            chat_id=str(profile.chat_id), briefing=briefing,
            item_ids=tuple(card.content_id for card in cards), item_kind="CARD", stream="weekly",
            reply_markup=_ack_markup((card.content_id for card in cards), titles=titles),
        ))
    return pushes


def _event_matches_child(event: AdmissionEvent, child: ChildProfile) -> bool:
    if child.grade != TargetGrade.ALL and event.target_grade not in {TargetGrade.ALL, child.grade}:
        return False
    # Track focus: "ALL" or events without track keywords are never dropped.
    if not admission_track_matches(
        getattr(child, "track_focus", "ALL"), event.title, event.organizer, *(event.summary_3lines or ())
    ):
        return False
    # Subject track (계열): same rule — only events explicitly tagged with other 계열 are dropped.
    if not subject_track_matches(
        getattr(child, "subject_track", "ALL"), event.title, event.organizer, *(event.summary_3lines or ())
    ):
        return False
    if child.region == TargetRegion.ALL:
        return True
    if child.region == TargetRegion.ONLINE:
        return event.is_online_live or event.target_region == TargetRegion.ONLINE
    return event.is_online_live or event.target_region in {TargetRegion.ALL, child.region}


def dday_filter_note(children: Iterable[ChildProfile]) -> str:
    """'🎯 맞춤 필터: 정시·수능 · 자연계열' (per child when several) or '' when every filter is ALL."""
    kids = list(children)
    parts: list[str] = []
    for child in kids:
        summary = child_filter_summary(child)
        if summary:
            parts.append(f"{child.alias} {summary}" if len(kids) > 1 else summary)
    return f"🎯 맞춤 필터: {' / '.join(parts)}" if parts else ""


def _policy_event_matches_child(event: AdmissionEvent, child: ChildProfile) -> bool:
    """Policy breaking news is stage-scoped; event D-Day remains grade-scoped."""
    event_stage = {
        TargetGrade.MIDDLE: EducationStage.MIDDLE,
        TargetGrade.HIGH_1_2: EducationStage.HIGH,
        TargetGrade.HIGH_3_N: EducationStage.HIGH,
        TargetGrade.ALL: EducationStage.ALL,
    }.get(event.target_grade, EducationStage.ALL)
    stage_match = (
        child.education_stage == EducationStage.ALL
        or event_stage == EducationStage.ALL
        or child.education_stage == event_stage
        or (child.education_stage == EducationStage.POST_HIGH and event.target_grade == TargetGrade.HIGH_3_N)
    )
    if not stage_match:
        return False
    if child.region == TargetRegion.ALL:
        return True
    if child.region == TargetRegion.ONLINE:
        return event.is_online_live or event.target_region == TargetRegion.ONLINE
    return event.is_online_live or event.target_region in {TargetRegion.ALL, child.region}


def _event_date(event: AdmissionEvent) -> Optional[date]:
    try:
        return date.fromisoformat((event.event_date_str or "")[:10])
    except ValueError:
        return None


def build_event_dday_pushes(db: AdmissionDatabase, now_kst: datetime) -> list[PersonalizedPush]:
    """Build D-3/D-1 event alerts using the KST calendar date.

    At most one consolidated message per user per day (``push:dday:<YYYYMMDD>:<chat>``).
    History is tagged ``dday:D<n>`` so the same event alerts once at D-3 and once
    at D-1.  When one day's message mixes offsets the shared ``dday`` tag is used;
    its ``sent_at`` blocks only same-day repeats, never the other offset.
    """
    now = _kst(now_kst)
    today = now.date()
    events: list[tuple[AdmissionEvent, int]] = []
    for event in db.list_all_events():
        # Publication-dated official posts / policy notices never produce D-Day alerts.
        if not getattr(event, "dday_eligible", True) or event.event_type == BriefingType.POLICY_TRANSLATE:
            continue
        event_date = _event_date(event)
        if event_date is None:
            continue
        days_left = (event_date - today).days
        if days_left in DDAY_OFFSETS:
            events.append((event, days_left))
    events.sort(key=lambda pair: pair[1])  # D-1 (most urgent) first
    pushes: list[PersonalizedPush] = []
    for profile in db.list_subscribers(active_only=True):
        if not profile.event_dday_enabled:
            continue
        briefing_id = f"push:dday:{now.strftime('%Y%m%d')}:{profile.chat_id}"
        if db.has_dispatched(briefing_id, profile.chat_id):
            continue
        children = _children(profile)
        matched = [
            (event, days_left) for event, days_left in events
            if any(_event_matches_child(event, child) for child in children)
            and _fresh_dday_event(db, profile.chat_id, event, days_left, today)
        ]
        if not matched:
            continue
        offsets = {days_left for _, days_left in matched}
        stream = dday_stream(next(iter(offsets))) if len(offsets) == 1 else "dday"
        matched_events = [event for event, _ in matched]
        briefing = _briefing_from_events(briefing_id, matched_events, now, stream="dday")
        note = dday_filter_note(children)
        if note:
            # Note first: renderers clip so_what (240 chars), the filter context must survive the clip.
            briefing.so_what = f"{note}\n{briefing.so_what}" if briefing.so_what else note
        pushes.append(PersonalizedPush(
            chat_id=str(profile.chat_id), briefing=briefing,
            item_ids=tuple(event.event_id for event in matched_events), item_kind="EVENT", stream=stream,
            reply_markup=_ack_markup((event.event_id for event in matched_events), include_menu=True),
        ))
    return pushes


def _live_unexpired(event: AdmissionEvent, now: datetime) -> bool:
    """Live official notices carry ``expires_at``; stale/undated ones are never pushed."""
    if event.expires_at is None:
        return False
    return _kst(event.expires_at) > now


def build_policy_pushes(
    db: AdmissionDatabase, catalog: Any, now_kst: datetime
) -> list[PersonalizedPush]:
    """Build fresh POLICY cards plus BREAKING_NEWS / live POLICY_TRANSLATE event pushes per user."""
    now = _kst(now_kst)
    iso_year, iso_week = now.date().isocalendar()[:2]
    pushes: list[PersonalizedPush] = []
    breaking_events = [
        event for event in db.list_all_events()
        if event.event_type == BriefingType.BREAKING_NEWS
        or (event.event_type == BriefingType.POLICY_TRANSLATE and _live_unexpired(event, now))
    ]
    for profile in db.list_subscribers(active_only=True):
        if not profile.policy_breaking_enabled:
            continue
        briefing_id = f"push:policy:{iso_year}W{iso_week:02d}:{profile.chat_id}"
        if db.has_dispatched(briefing_id, profile.chat_id):
            continue
        cards_by_id: dict[str, Any] = {}
        for child in _children(profile):
            for card in _catalog_filter(catalog, child, now, "POLICY"):
                if _fresh_card(db, profile.chat_id, card, "policy"):
                    cards_by_id[card.content_id] = card
        events = [
            event for event in breaking_events
            if any(_policy_event_matches_child(event, child) for child in _children(profile))
            and _fresh_event(db, profile.chat_id, event, "policy")
        ]
        if not cards_by_id and not events:
            continue
        if cards_by_id and events:
            # Keep a single message per stream while retaining a card acknowledgement
            # button for the catalog content.  Breaking-news items use the safe menu.
            briefing = _briefing_from_cards(
                briefing_id, list(cards_by_id.values()), now,
                target_grade=_target_grade_for_children(_children(profile)),
                briefing_type=BriefingType.POLICY_TRANSLATE,
                headline_prefix="정책·긴급 변화 알림",
                silent=False,
            )
            briefing.headline += " · " + " · ".join(event.title for event in events[:2])
            item_ids = tuple(cards_by_id) + tuple(event.event_id for event in events)
            markup = _ack_markup(tuple(cards_by_id), include_menu=True)
        elif cards_by_id:
            briefing = _briefing_from_cards(
                briefing_id, list(cards_by_id.values()), now,
                target_grade=_target_grade_for_children(_children(profile)),
                briefing_type=BriefingType.POLICY_TRANSLATE,
                headline_prefix="정책 변화 알림",
                silent=False,
            )
            item_ids = tuple(cards_by_id)
            markup = _ack_markup(item_ids)
        else:
            briefing = _briefing_from_events(briefing_id, events, now, stream="policy")
            item_ids = tuple(event.event_id for event in events)
            markup = _ack_markup(item_ids, include_menu=True)
        pushes.append(PersonalizedPush(
            chat_id=str(profile.chat_id), briefing=briefing,
            item_ids=item_ids, item_kind="MIXED" if cards_by_id and events else ("CARD" if cards_by_id else "EVENT"),
            stream="policy", reply_markup=markup,
        ))
    return pushes

