"""Weekly 효도 briefing builder (일요일 20:00 KST).
dispatch_key = 'weekly:<ISO year>-W<week>' → silver_dispatch_log keeps re-runs idempotent per chat.
"""
from __future__ import annotations
from datetime import date
from typing import Optional

from silver_care.channels.telegram_card import WEEKLY_ITEMS_PER_PARENT, format_weekly_briefing
from silver_care.models import BenefitMatch, MissionStatus, ParentProfile
from silver_care.storage.db import SilverCareDatabase

_ACTIVE_STATUSES = frozenset({
    MissionStatus.CONSENT_NEEDED.value, MissionStatus.DOCS_PREPARING.value, MissionStatus.SUBMITTED.value,
})


def weekly_dispatch_key(today: date) -> str:
    iso = today.isocalendar()
    return f"weekly:{iso[0]}-W{iso[1]:02d}"


def rotate_matches(matches: list[BenefitMatch], week: int, size: int = WEEKLY_ITEMS_PER_PARENT) -> list[BenefitMatch]:
    """Picks a different window of the graded list each week so the briefing does not repeat."""
    if len(matches) <= size:
        return list(matches)
    start = (week * size) % len(matches)
    return [matches[(start + i) % len(matches)] for i in range(size)]


def build_weekly_messages(db: SilverCareDatabase, today: Optional[date] = None) -> tuple[str, list[tuple[int, str]]]:
    today = today or date.today()
    week = today.isocalendar()[1]
    key = weekly_dispatch_key(today)
    messages: list[tuple[int, str]] = []
    for chat_id in db.list_weekly_chat_ids():
        sections = [
            (p, rotate_matches(db.match_for_parent(p, today.year), week))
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
