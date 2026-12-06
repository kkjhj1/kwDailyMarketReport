"""Weekly 효도 briefing builder (일요일 20:00 KST) + daily smart digest (07:55 KST, Silence Rule).
dispatch_key = 'weekly:<ISO year>-W<week>' / 'smart:YYYY-MM-DD' → silver_dispatch_log keeps re-runs idempotent per chat.
"""
from __future__ import annotations
from datetime import date
from typing import Any, Optional

from silver_care.channels.telegram_card import (
    WEEKLY_ITEMS_PER_PARENT,
    format_smart_digest,
    format_weekly_briefing,
    parent_name,
)
from silver_care.matching import match_benefits
from silver_care.models import (
    AGE_MILESTONES,
    BenefitMatch,
    MissionStatus,
    NotificationEventType,
    ParentProfile,
)
from silver_care.storage.db import SilverCareDatabase

_ACTIVE_STATUSES = frozenset({
    MissionStatus.CONSENT_NEEDED.value, MissionStatus.DOCS_PREPARING.value, MissionStatus.SUBMITTED.value,
})
_DONE_STATUSES = frozenset({MissionStatus.SUBMITTED.value, MissionStatus.RECEIVING.value})
_REMIND_STATUSES = frozenset({MissionStatus.CONSENT_NEEDED.value, MissionStatus.DOCS_PREPARING.value})
DEADLINE_WINDOW_DAYS = 7
MISSION_STALE_DAYS = 7


def weekly_dispatch_key(today: date) -> str:
    iso = today.isocalendar()
    return f"weekly:{iso[0]}-W{iso[1]:02d}"


def smart_dispatch_key(today: date) -> str:
    return f"smart:{today.isoformat()}"


def rotate_matches(matches: list[BenefitMatch], week: int, size: int = WEEKLY_ITEMS_PER_PARENT) -> list[BenefitMatch]:
    """Picks a different window of the graded list each week so the briefing does not repeat."""
    if len(matches) <= size:
        return list(matches)
    start = (week * size) % len(matches)
    return [matches[(start + i) % len(matches)] for i in range(size)]


def _weekly_candidates(db: SilverCareDatabase, parent: ParentProfile, today: date) -> list[BenefitMatch]:
    """영구 제외 혜택 + 이미 수급 중(RECEIVING)인 혜택은 주간 추천 순환에서 뺀다."""
    excluded = db.excluded_benefit_ids(parent.chat_id, parent.id, today)
    excluded |= {
        m.benefit_id for m in db.list_missions(parent.chat_id, parent.id)
        if m.status == MissionStatus.RECEIVING.value
    }
    return [m for m in db.match_for_parent(parent, today.year) if m.benefit.id not in excluded]


def build_weekly_messages(db: SilverCareDatabase, today: Optional[date] = None) -> tuple[str, list[tuple[int, str]]]:
    today = today or date.today()
    week = today.isocalendar()[1]
    key = weekly_dispatch_key(today)
    messages: list[tuple[int, str]] = []
    for chat_id in db.list_weekly_chat_ids():
        sections = [
            (p, rotate_matches(_weekly_candidates(db, p, today), week))
            for p in db.list_parents(chat_id)
        ]
        titles = [b.title for _, bid in db.list_bookmarks(chat_id) if (b := db.get_benefit(bid))]
        label = f"{today.month}월 {today.day}일"
        active = active_missions_for_chat(db, chat_id, [p for p, _ in sections])
        messages.append((chat_id, format_weekly_briefing(sections, titles, label, today.year, active)))
    return key, messages


def active_missions_for_chat(
    db: SilverCareDatabase, chat_id: int, parents: list[ParentProfile]
) -> list[tuple[str, str, str]]:
    """진행 중(부모님 확인·서류 준비·대리접수 완료) 미션 → (혜택명, 배지, 라벨). 혜택 중복 제거."""
    out: list[tuple[str, str, str]] = []
    seen: set[tuple[int, str]] = set()
    for p in parents:
        for m in db.list_missions(chat_id, p.id):
            if m.status not in _ACTIVE_STATUSES or (m.benefit_id, m.status) in seen:
                continue
            benefit = db.get_benefit(m.benefit_id)
            if benefit is None:
                continue
            seen.add((m.benefit_id, m.status))
            status = MissionStatus(m.status)
            out.append((benefit.title, status.badge, status.label))
    return out


# ── Smart digest ──────────────────────────────────────────────
def _event(event_type: NotificationEventType, key: str, parent: ParentProfile, benefit_id: int,
           title: str, body: str, ref_year: int) -> dict[str, Any]:
    return {
        "event_type": event_type.value, "event_key": key, "parent_id": parent.id, "benefit_id": benefit_id,
        "title": title, "body": body, "who": parent_name(parent, ref_year),
    }


def _stale(updated_at: str, today: date) -> bool:
    try:
        day = date.fromisoformat(str(updated_at)[:10])
    except ValueError:
        return True
    return (today - day).days >= MISSION_STALE_DAYS


def collect_smart_events(db: SilverCareDatabase, chat_id: int, today: date) -> list[dict[str, Any]]:
    """Read-only: computes this chat's undispatched events, sorted D-7 > 신규 공고 > 연령 마일스톤 > 미션 리마인드."""
    benefits = db.list_benefits()
    by_id = {b.id: b for b in benefits}
    pending_new = db.list_pending_events(chat_id, NotificationEventType.NEW_GOV24_NOTICE.value)
    events: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(ev: dict[str, Any]) -> None:
        if ev["event_key"] in seen or db.is_event_dispatched(ev["event_key"], chat_id):
            return
        seen.add(ev["event_key"])
        events.append(ev)

    for parent in db.list_parents(chat_id):
        excluded = db.excluded_benefit_ids(chat_id, parent.id, today)
        missions = {m.benefit_id: m for m in db.list_missions(chat_id, parent.id)}
        matches = match_benefits(benefits, parent, today.year, excluded_ids=excluded)
        matched_ids = {m.benefit.id for m in matches}

        # 1) DEADLINE_D7 — 마감 7일 이내, 아직 접수 전
        for m in matches:
            end = m.benefit.deadline_date()
            mission = missions.get(m.benefit.id)
            if end is None or (mission and mission.status in _DONE_STATUSES):
                continue
            left = (end - today).days
            if 0 <= left <= DEADLINE_WINDOW_DAYS:
                add(_event(NotificationEventType.DEADLINE_D7, f"D7:{parent.id}:{m.benefit.id}:{end.isoformat()}",
                           parent, m.benefit.id, m.benefit.title,
                           f"D-{left} · {end.month}월 {end.day}일 마감", today.year))

        # 2) NEW_GOV24_NOTICE — 수집 시 생성된 PENDING 이벤트 (여전히 매칭·미제외인 것만).
        #    같은 혜택이 이미 D-7로 실리면 화면에서는 합치고(merged) 발송 완료 처리만 함께 한다.
        d7_ids = {e["benefit_id"] for e in events
                  if e["parent_id"] == parent.id and e["event_type"] == NotificationEventType.DEADLINE_D7.value}
        for row in pending_new:
            bid = int(row["benefit_id"])
            if int(row["parent_id"]) != parent.id or bid not in matched_ids:
                continue
            b = by_id[bid]
            ev = _event(NotificationEventType.NEW_GOV24_NOTICE, row["event_key"], parent, bid, b.title,
                        b.support_amount, today.year)
            ev["merged"] = bid in d7_ids
            add(ev)

        # 3) AGE_MILESTONE — 실제 생년·생월을 아는 프로필만 (1-클릭 가상 프로필 제외)
        age = parent.age_in(today.year)
        if not parent.is_age_only and parent.birth_month == today.month and age in AGE_MILESTONES:
            unlocked = [m.benefit.title for m in matches if m.benefit.min_age == age]
            body = (f"새로 해당되는 혜택 {len(unlocked)}개: " + ", ".join(unlocked[:2])) if unlocked \
                else "받을 수 있는 혜택을 다시 확인해보세요"
            add(_event(NotificationEventType.AGE_MILESTONE, f"AGE:{parent.id}:{today.year}:{age}", parent, 0,
                       f"올해 만 {age}세", body, today.year))

        # 4) MISSION_REMINDER — 부모님 확인·서류 준비에서 7일 이상 멈춘 미션 (주 1회)
        iso = today.isocalendar()
        for bid, mission in missions.items():
            if mission.status not in _REMIND_STATUSES or bid in excluded or not _stale(mission.updated_at, today):
                continue
            b = by_id.get(bid)
            if b is None:
                continue
            status = MissionStatus(mission.status)
            add(_event(NotificationEventType.MISSION_REMINDER, f"MR:{parent.id}:{bid}:{iso[0]}-W{iso[1]:02d}",
                       parent, bid, b.title, f"{status.label} 단계 — 이어서 진행해보세요", today.year))

    order = {t.value: t.priority for t in NotificationEventType}
    events.sort(key=lambda e: order[e["event_type"]])
    return events


def build_smart_digest(
    db: SilverCareDatabase, today: Optional[date] = None
) -> tuple[str, list[tuple[int, str]], dict[int, list[dict[str, Any]]]]:
    """Returns (dispatch_key, messages, events_by_chat). Silence Rule: chats with zero events get no message."""
    today = today or date.today()
    key = smart_dispatch_key(today)
    messages: list[tuple[int, str]] = []
    events_by_chat: dict[int, list[dict[str, Any]]] = {}
    label = f"{today.month}월 {today.day}일"
    for chat_id in db.list_weekly_chat_ids():
        events = collect_smart_events(db, chat_id, today)
        if not any(not e.get("merged") for e in events):
            continue  # Silence Rule
        messages.append((chat_id, format_smart_digest(events, label)))
        events_by_chat[chat_id] = events
    return key, messages, events_by_chat


def build_smart_digest_messages(db: SilverCareDatabase, today: Optional[date] = None) -> tuple[str, list[tuple[int, str]]]:
    key, messages, _ = build_smart_digest(db, today)
    return key, messages


def mark_digest_dispatched(db: SilverCareDatabase, dispatch_key: str,
                           events_by_chat: dict[int, list[dict[str, Any]]]) -> int:
    """After a send: marks events of chats whose digest is logged SUCCESS as DISPATCHED. Returns count."""
    marked = 0
    for chat_id, events in events_by_chat.items():
        if not db.has_dispatched(dispatch_key, chat_id):
            continue
        for ev in events:
            db.mark_event_dispatched(ev["event_key"], chat_id, ev["parent_id"], ev["benefit_id"],
                                     ev["event_type"], ev["title"], ev["body"])
            marked += 1
    return marked
