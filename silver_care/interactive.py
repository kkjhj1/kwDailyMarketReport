"""Interactive 2-step explorer for SilverCare (실버케어).

Flow: 메인 메뉴 ➔ [1-클릭] 연령대 (만 65세 이상 / 만 60~64세) — 호칭·지역 설문 없음
      ➔ 자녀 대리신청 1순위 미션 카드 (최대 5개 순환)
         ➔ 대리신청 키트 / 통화 대본 / 안심 카톡 / 진행 상태
         ➔ [✖ 해당없음 · 다시 안 보기] 영구 제외 (SC:exc) → 다음 미션
         ➔ [📍 우리 지역 공고도 받기] 시·도(SC:lset) → 생월(SC:bmth) → 출생연도(SC:byr) → 지자체 공고·연령 알림
         ➔ [🔎 생활·소득 조건 보완] (1-클릭 카드·지역 승격 후 모두 · 미보완 시) 생활 형태(SC:uliv) → 소득·수급(SC:uinc) → 미션
      ➔ [📚 전체 혜택 목록] 후보 리스트 ➔ 혜택 상세 ➔ 통화 대본 / 카톡 전송문 / 찜하기

[TG-04] callback_data = 'SC:<action>[:<args>]' (ASCII, <= 64 bytes). answerCallbackQuery is always
called first, before any DB work. Screen updates go through _safe_edit_or_send. Deleting a parent
profile uses an in-place 2-step confirm. The legacy 7-step wizard (SC:new) is still routed for
backward compatibility but is no longer offered from the menu.
"""
from __future__ import annotations
import logging
import re
from datetime import date
from typing import Any, Optional

from market_brief.channels.http_keepalive import answer_callback_once, callback_ack_scope
from market_brief.channels.tg_ui_style import (
    NAV_BACK,
    NAV_CANCEL,
    NAV_DELETE,
    NAV_HOME,
    NAV_LIST,
    NAV_PORTAL,
    NAV_SETTINGS,
    TG_DIVIDER,
    tg_btn,
    tg_confirm_row,
    tg_fit_rows,
    tg_footer,
    tg_pager,
    tg_url_btn,
)

from silver_care.channels.telegram_card import (
    LIST_PAGE_SIZE,
    esc,
    format_benefit_card,
    format_bookmarks,
    format_candidate_list,
    format_main_menu,
    format_mission_status_picker,
    format_no_mission,
    format_parent_peace_card,
    format_phone_script,
    format_proxy_action_kit,
    format_single_mission_card,
    format_wizard_prompt,
    page_bounds,
    parent_name,
)
from silver_care.matching import BASIC_PENSION_ID, MAX_MISSIONS, rank_missions
from silver_care.models import (
    AGE_BAND_PROBE_AGE,
    SIDO_NAMES,
    ExclusionReason,
    LivingType,
    MissionStatus,
    ParentProfile,
    ReliabilityGrade,
    age_band_birth_year,
    age_band_of,
    normalize_sido_code,
    sido_name,
)
from silver_care.storage.db import SilverCareDatabase

logger = logging.getLogger(__name__)

CB_PREFIX = "SC"
MAX_CALLBACK_BYTES = 64
DEFAULT_REPORT_URL = "http://161.33.196.211:8002/reports/silver_latest.html"
PORTAL_MENU_URL = "https://t.me/KwMenu_bot?start=from_sub"
_COMPLETED_STATUSES = frozenset({MissionStatus.SUBMITTED.value, MissionStatus.RECEIVING.value})

ALIAS_CODES: dict[str, str] = {"M": "엄마", "F": "아빠", "MI": "어머님", "FI": "아버님"}
DECADES: tuple[int, ...] = (1935, 1940, 1945, 1950, 1955, 1960, 1965)  # 5-year bands
INCOME_CODES: dict[str, tuple[str, int, int]] = {
    # code: (label, is_pension_receiver, is_low_income)
    "PEN": ("기초연금 받으심", 1, -1),
    "LOW": ("기초수급·차상위", 1, 1),
    "NO": ("둘 다 아님", 0, 0),
    "UNK": ("잘 모름", -1, -1),
}
# 1-클릭 승격 프로필 생활·소득 보완 (SC:uliv / SC:uinc). SKIP은 기존 값을 유지한다.
REFINE_LIVING_CODES: dict[str, tuple[str, str]] = {
    # code: (label, LivingType value)
    "ALONE": ("🏠 혼자 사심", LivingType.ALONE.value),
    "WITH_FAMILY": ("👨‍👩‍👧 배우자·가족과 함께", LivingType.FAM.value),
}
REFINE_INCOME_CODES: dict[str, str] = {
    # code: INCOME_CODES key (is_pension_receiver, is_low_income 매핑 재사용)
    "PENSION": "PEN",
    "LOW": "LOW",
    "GENERAL": "NO",
}
REFINE_SKIP = "SKIP"
_TAG_RE = re.compile(r"<[^>]*>")
_SIGUNGU_RE = re.compile(r"[^0-9A-Za-z가-힣 ]")


def cb(*parts: object) -> str:
    data = ":".join([CB_PREFIX, *(str(p) for p in parts)])
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback_data exceeds {MAX_CALLBACK_BYTES} bytes: {data!r}")
    return data


def _kb(rows: list[list[dict[str, str]]]) -> dict[str, Any]:
    return {"inline_keyboard": rows}


def _josa(word: str, with_batchim: str, without_batchim: str) -> str:
    """한글 조사 선택 (예: '수급 중'+'으로', '대리접수 완료'+'로'). 'ㄹ' 받침은 '로' 규칙을 따른다."""
    last = (word or " ").rstrip()[-1:] or " "
    code = ord(last) - 0xAC00
    if not 0 <= code < 11172:
        return without_batchim
    jong = code % 28
    if jong == 0 or (with_batchim == "으로" and jong == 8):
        return without_batchim
    return with_batchim


def _short(title: str, limit: int = 18) -> str:
    return title if len(title) <= limit else title[: limit - 1] + "…"


# ── Keyboards ─────────────────────────────────────────────────
def build_main_menu_keyboard(
    parents: list[ParentProfile] = (), weekly_on: bool = False, ref_year: Optional[int] = None
) -> dict[str, Any]:
    """[BOT-STD-02] 4-row Home: 연령대 1-클릭 2행 + [⚙️ 설정 | ❓ 도움말] + 통합 구독.

    ``SC:bm``(찜한 혜택)·``SC:wk``(주간 알림)는 설정 화면(``SC:set``)에서 계속 노출된다.
    ``parents``·``weekly_on``은 하위호환용 시그니처로 유지한다.
    """
    year = ref_year or date.today().year
    return _kb([
        [tg_btn(f"🟢 65세+ ({year - 65}년 이전) · 핵심 85%", cb("age", 65))],
        [tg_btn(f"🟡 만 60~64세 ({year - 64}~{year - 60}년생)", cb("age", 60))],
        [tg_btn(NAV_SETTINGS, cb("set")), tg_btn("❓ 도움말", cb("hlp"))],
        [tg_url_btn(NAV_PORTAL, PORTAL_MENU_URL)],
    ])


def build_wizard_keyboard(step: str, draft: dict[str, Any]) -> Optional[dict[str, Any]]:
    cancel = [tg_btn(NAV_CANCEL, cb("m"))]
    if step == "alias":
        rows = tg_fit_rows([tg_btn(v, cb("a", k)) for k, v in ALIAS_CODES.items()], cols=2)
    elif step == "decade":
        rows = tg_fit_rows([tg_btn(f"{d}~{d + 4}년생", cb("dc", d)) for d in DECADES], cols=2)
    elif step == "year":
        start = int(draft.get("decade", DECADES[0]))
        rows = tg_fit_rows([tg_btn(f"{y}년", cb("y", y)) for y in range(start, start + 5)], cols=3)
    elif step == "region":
        rows = tg_fit_rows([tg_btn(name, cb("r", code)) for code, name in SIDO_NAMES.items()], cols=3)
    elif step == "sigungu":
        rows = [[tg_btn("⏭ 건너뛰기", cb("sk"))]]
    elif step == "living":
        rows = [[tg_btn(lt.label, cb("l", lt.value))] for lt in LivingType]
    elif step == "income":
        rows = tg_fit_rows(
            [tg_btn(label, cb("i", code)) for code, (label, _, _) in INCOME_CODES.items()], cols=2
        )
    else:
        return None
    return _kb(rows + [cancel])


def build_list_keyboard(parent: ParentProfile, matches: list, page: int) -> dict[str, Any]:
    page, start, last_page = page_bounds(len(matches), page)
    rows = [
        [tg_btn(f"{m.grade.badge} {_short(m.benefit.title)}", cb("d", parent.id, m.benefit.id, page))]
        for m in matches[start:start + LIST_PAGE_SIZE]
    ]
    if last_page > 0:
        # Emits SC:all:<pid>:<page> (prev / current / next) — protocol unchanged.
        rows.append(tg_pager(cb("all", parent.id), page, last_page + 1))
    rows.append([tg_btn("🎯 1순위 미션", cb("L", parent.id, 0))])
    rows.append([tg_btn(NAV_DELETE, cb("x", parent.id)), tg_btn(NAV_HOME, cb("m"))])
    return _kb(rows)


EXCLUDE_LABEL = "✖ 해당없음 · 다시 안 보기"
LOCAL_UPGRADE_LABEL = "📍 우리 지역 공고도 받기"
REFINE_LABEL = "🔎 생활·소득 조건 보완"


def format_grade_split(matches: list, refine: bool = False) -> str:
    """미션 카드 하단 요약: 확실(A) vs 확인 필요(B/C) 건수 — UNKNOWN 매칭을 확정으로 오해하지 않게 분리 표기.
    refine=True 이고 확인 필요 건이 있으면 [🔎 생활·소득 조건 보완] 안내 1줄을 덧붙인다."""
    sure = sum(1 for m in matches if m.grade == ReliabilityGrade.GRADE_A)
    check = len(matches) - sure
    line = (f"{ReliabilityGrade.GRADE_A.badge} 확실(A) <b>{sure}</b>"
            f" · {ReliabilityGrade.GRADE_B.badge}{ReliabilityGrade.GRADE_C.badge} 확인 필요(B/C) <b>{check}</b>")
    if refine and check:
        line += f"\n👉 <b>[{REFINE_LABEL}]</b>로 '확인 필요'를 줄일 수 있어요."
    return line


def build_detail_keyboard(
    pid: int, bid: int, page: int, bookmarked: bool, report_url: str = ""
) -> dict[str, Any]:
    url = report_url or DEFAULT_REPORT_URL
    return _kb([
        [tg_btn("📞 통화 대본", cb("t", pid, bid, page)), tg_btn("💌 카톡 전송문", cb("k", pid, bid, page))],
        [tg_url_btn("📊 부모님 복지 상세 리포트 ↗", url)],
        [tg_btn("⭐ 찜 해제" if bookmarked else "⭐ 찜하기", cb("b", pid, bid, page))],
        [tg_btn(EXCLUDE_LABEL, cb("exc", pid, bid, page))],
        [tg_btn(NAV_LIST, cb("all", pid, page)), tg_btn(NAV_HOME, cb("m"))],
    ])


def build_mission_keyboard(
    pid: int, bid: int, index: int, total: int, report_url: str = "", age_only: bool = False,
    refine: bool = False,
) -> dict[str, Any]:
    rows = [
        [tg_btn("🎒 대리신청 준비물", cb("prx", pid, bid))],
        [tg_url_btn("📊 상세 웹 리포트 ↗", report_url or DEFAULT_REPORT_URL)],
        [tg_btn("📞 통화 대본", cb("t", pid, bid)), tg_btn("💌 안심 카톡", cb("k", pid, bid))],
        [tg_btn("📌 진행 상태 변경", cb("mst", pid, bid))],
    ]
    if bid == BASIC_PENSION_ID:
        rows.append([tg_btn("✔ 이미 기초연금 받으심 (건너뛰기)", cb("skp", pid, bid))])
    rows.append([tg_btn(EXCLUDE_LABEL, cb("exc", pid, bid))])
    if total > 1:
        nxt = (index + 1) % total
        rows.append([tg_btn(f"▶ 다음 추천 ({nxt + 1}/{total})", cb("nxt", pid, bid, nxt))])
    rows.append([tg_btn(NAV_LIST, cb("all", pid, 0))])
    if age_only:
        rows.append([tg_btn(LOCAL_UPGRADE_LABEL, cb("loc", pid))])
    if refine:
        rows.append([tg_btn(REFINE_LABEL, cb("uliv", pid))])
    rows.append([tg_btn(NAV_SETTINGS, cb("m"))])
    return _kb(rows)


def build_region_upgrade_keyboard(pid: int) -> dict[str, Any]:
    rows = tg_fit_rows([tg_btn(name, cb("lset", pid, code)) for code, name in SIDO_NAMES.items()], cols=3)
    rows.append([tg_btn(NAV_BACK, cb("L", pid, 0))])
    return _kb(rows)


def build_birth_month_keyboard(pid: int) -> dict[str, Any]:
    rows = tg_fit_rows([tg_btn(f"{m}월", cb("bmth", pid, m)) for m in range(1, 13)], cols=4)
    rows.append([tg_btn("⏭ 건너뛰기", cb("bmth", pid, 0))])
    return _kb(rows)


def birth_year_choices(band: int, year: int) -> list[int]:
    """연령대 기준선 안의 실제 출생연도 후보 (60대 초반: 5개 / 65세+: 만 65~90세)."""
    if band == 60:
        return list(range(year - 64, year - 59))
    return list(range(year - 90, year - 64))


def build_birth_year_keyboard(pid: int, band: int, year: int) -> dict[str, Any]:
    rows = tg_fit_rows([tg_btn(str(y), cb("byr", pid, y)) for y in birth_year_choices(band, year)], cols=5)
    rows.append([tg_btn("⏭ 건너뛰기 (생일 알림 끔)", cb("byr", pid, 0))])
    return _kb(rows)


def build_refine_living_keyboard(pid: int) -> dict[str, Any]:
    rows = [[tg_btn(label, cb("uliv", pid, code))] for code, (label, _) in REFINE_LIVING_CODES.items()]
    rows.append([tg_btn("⏭ 건너뛰기", cb("uliv", pid, REFINE_SKIP))])
    rows.append([tg_btn(NAV_BACK, cb("L", pid, 0))])
    return _kb(rows)


def build_refine_income_keyboard(pid: int) -> dict[str, Any]:
    rows = tg_fit_rows(
        [tg_btn(INCOME_CODES[key][0], cb("uinc", pid, code)) for code, key in REFINE_INCOME_CODES.items()],
        cols=2,
    )
    rows.append([tg_btn("⏭ 건너뛰기", cb("uinc", pid, REFINE_SKIP))])
    rows.append([tg_btn(NAV_BACK, cb("L", pid, 0))])
    return _kb(rows)


def build_mission_status_keyboard(pid: int, bid: int, current: str) -> dict[str, Any]:
    rows = [
        [tg_btn(f"{'✔ ' if s.value == current else ''}{s.badge} {s.label}", cb("mss", pid, bid, s.value))]
        for s in MissionStatus
    ]
    rows.append([tg_btn(NAV_BACK, cb("mc", pid, bid))])
    return _kb(rows)


def build_back_to_mission_keyboard(pid: int, bid: int) -> dict[str, Any]:
    return _kb([[tg_btn(NAV_BACK, cb("mc", pid, bid)), tg_btn(NAV_HOME, cb("m"))]])


def build_back_to_detail_keyboard(pid: int, bid: int, page: int) -> dict[str, Any]:
    return _kb([[tg_btn(NAV_BACK, cb("d", pid, bid, page)), tg_btn(NAV_HOME, cb("m"))]])


def build_delete_confirm_keyboard(pid: int) -> dict[str, Any]:
    return _kb([tg_confirm_row(cb("xy", pid), cb("L", pid, 0),
                               confirm_label=NAV_DELETE, cancel_label=NAV_CANCEL)])


SETTINGS_PARENT_MAX = 3


def format_settings_card(
    parents: list[ParentProfile] = (), weekly_on: bool = False, ref_year: Optional[int] = None
) -> str:
    lines = ["⚙️ <b>실버케어 · 내 설정</b>", TG_DIVIDER]
    if parents:
        lines.append(f"👵 <b>등록된 부모님 ({len(parents)}명)</b>")
        lines.extend(f"• {esc(parent_name(p, ref_year))} · 📍 {esc(p.region_label)}" for p in parents)
    else:
        lines.append("👵 아직 등록된 부모님이 없습니다. 홈에서 연령대를 눌러 바로 시작하세요.")
    lines.append(f"🔔 <b>주간 혜택 알림</b>: {'ON' if weekly_on else 'OFF'}")
    lines.append(TG_DIVIDER)
    lines.append("👇 <i>부모님 이름을 누르면 1순위 미션을, 알림 버튼으로 ON/OFF를 바꿀 수 있습니다.</i>")
    return "\n".join(lines)


def build_settings_keyboard(
    parents: list[ParentProfile] = (), weekly_on: bool = False, ref_year: Optional[int] = None
) -> dict[str, Any]:
    rows = [
        [tg_btn(f"👵 {_short(parent_name(p, ref_year), 14)}", cb("L", p.id, 0))]
        for p in list(parents)[:SETTINGS_PARENT_MAX]
    ]
    rows.append([tg_btn(f"🔔 주간 알림 {'ON' if weekly_on else 'OFF'}", cb("wk")), tg_btn("⭐ 찜한 혜택", cb("bm"))])
    rows.append([tg_btn("❓ 도움말", cb("hlp")), tg_btn(NAV_HOME, cb("m"))])
    rows.extend(tg_footer(portal_url=PORTAL_MENU_URL))
    return _kb(rows)


def format_help_card() -> str:
    return "\n".join([
        "❓ <b>실버케어 이용 가이드</b>",
        TG_DIVIDER,
        "🏠 <code>/menu</code> — 연령대 1-클릭 홈",
        "📋 <code>/parents</code> — 부모님 등록·혜택 찾기",
        "⭐ <code>/bookmarks</code> — 찜한 혜택 모아보기",
        "⚙️ <code>/settings</code> — 등록 부모님·주간 알림 설정",
        TG_DIVIDER,
        "1️⃣ 부모님 연령대를 누르면 1순위 대리신청 미션이 바로 열립니다.",
        "2️⃣ 미션 카드의 📞 통화 대본·💌 카톡 전송문으로 부모님께 확인하세요.",
        "3️⃣ 📌 진행 상태를 저장하면 다음 추천으로 넘어갑니다.",
        "💡 <i>구독 해지는 언제든 <code>/stop</code> 을 입력하세요.</i>",
    ])


def build_help_keyboard() -> dict[str, Any]:
    return _kb([
        [tg_btn(NAV_SETTINGS, cb("set")), tg_btn(NAV_HOME, cb("m"))],
        *tg_footer(portal_url=PORTAL_MENU_URL),
    ])


# ── Bot ───────────────────────────────────────────────────────
class SilverCareInteractiveBot:
    def __init__(self, channel: Any, db: SilverCareDatabase, ref_year: Optional[int] = None):
        self.channel = channel
        self.db = db
        self.ref_year = ref_year

    # ---------- entry ----------
    def handle_update(self, update: dict[str, Any]) -> None:
        try:
            if "callback_query" in update:
                self._handle_callback(update["callback_query"])
            elif "message" in update:
                self._handle_message(update["message"])
        except Exception:  # noqa: BLE001 - one bad update must not kill the poll loop
            logger.exception("SilverCare update handling failed")

    def poll_once(self, offset: int = 0) -> int:
        for upd in self.channel.get_updates(offset=offset):
            offset = max(offset, int(upd["update_id"]) + 1)
            self.handle_update(upd)
        return offset

    # ---------- messages ----------
    def _handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = int((msg.get("chat") or {}).get("id") or 0)
        text = (msg.get("text") or "").strip()
        if not chat_id or not text:
            return
        cmd = text.split()[0].split("@")[0].lower()
        if cmd in ("/start", "/menu", "/parents"):
            self.db.clear_draft(chat_id)
            self._show_menu(chat_id, None)
            return
        if cmd == "/settings":
            self.db.clear_draft(chat_id)
            self._show_settings(chat_id, None)
            return
        if cmd == "/help":
            self._show_help(chat_id, None)
            return
        if cmd == "/bookmarks":
            self._show_bookmarks(chat_id, None)
            return
        draft = self.db.get_draft(chat_id)
        if draft.get("step") == "sigungu" and not text.startswith("/"):
            draft["sigungu_name"] = _SIGUNGU_RE.sub("", _TAG_RE.sub("", text))[:20].strip()
            self._advance(chat_id, None, draft, "living")
            return
        self._show_menu(chat_id, None)

    # ---------- callbacks ----------
    @staticmethod
    def _toast(action: str) -> str:
        return {
            "b": "⭐ 찜 목록을 업데이트했어요", "xy": "🗑 삭제했어요", "wk": "🔔 알림 설정을 바꿨어요",
            "mss": "📌 진행 상태를 저장했어요", "skp": "✔ 이미 받는 혜택으로 저장했어요",
            "exc": "✖ 다시 추천하지 않을게요", "byr": "📍 지역 맞춤 알림을 켰어요",
            "uinc": "🔎 생활·소득 조건을 반영했어요",
        }.get(action, "")

    def _handle_callback(self, cq: dict[str, Any]) -> None:
        # Single-ack scope: joins the manager's scope when dispatched by `DynamicBotManager`.
        with callback_ack_scope(cq.get("id", "")):
            self._handle_callback_scoped(cq)

    def _handle_callback_scoped(self, cq: dict[str, Any]) -> None:
        data = str(cq.get("data") or "")
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 and parts[0] == CB_PREFIX else ""
        # [TG-04] Acknowledge first — before any DB work — to clear the loading spinner (exactly once)
        cq_id, toast = cq.get("id", ""), self._toast(action)
        answer_callback_once(cq_id, lambda: self.channel.answer_callback_query(cq_id, text=toast))

        msg = cq.get("message") or {}
        chat_id = int((msg.get("chat") or {}).get("id") or (cq.get("from") or {}).get("id") or 0)
        message_id = msg.get("message_id")
        if not chat_id or not action:
            return
        args = parts[2:]
        try:
            self._route(chat_id, message_id, action, args)
        except (ValueError, IndexError):
            logger.info("Malformed SilverCare callback %r", data)
            self._show_menu(chat_id, message_id)

    def _route(self, chat_id: int, mid: Optional[int], action: str, args: list[str]) -> None:
        if action == "m":
            self.db.clear_draft(chat_id)
            self._show_menu(chat_id, mid)
        elif action == "age":
            self._select_age_band(chat_id, mid, int(args[0]))
        elif action == "new":
            self._advance(chat_id, mid, {}, "alias")
        elif action in ("a", "dc", "y", "r", "sk", "l", "i"):
            self._wizard_step(chat_id, mid, action, args)
        elif action == "L":
            self._show_mission(chat_id, mid, int(args[0]), 0)
        elif action == "all":
            self._show_list(chat_id, mid, int(args[0]), int(args[1]) if len(args) > 1 else 0)
        elif action == "nxt":
            self._show_mission(chat_id, mid, int(args[0]), int(args[2]))
        elif action == "mc":
            self._show_mission(chat_id, mid, int(args[0]), bid=int(args[1]))
        elif action == "mst":
            self._show_mission_status(chat_id, mid, int(args[0]), int(args[1]))
        elif action == "mss":
            pid, bid, status = int(args[0]), int(args[1]), MissionStatus(args[2]).value
            self._save_mission_status(chat_id, mid, pid, bid, status)
        elif action == "skp":
            self._skip_received(chat_id, mid, int(args[0]), int(args[1]))
        elif action == "exc":
            page = int(args[2]) if len(args) > 2 else None
            self._exclude_benefit(chat_id, mid, int(args[0]), int(args[1]), page)
        elif action == "loc":
            self._show_region_upgrade(chat_id, mid, int(args[0]))
        elif action == "lset":
            self._set_upgrade_region(chat_id, mid, int(args[0]), args[1])
        elif action == "bmth":
            self._set_birth_month(chat_id, mid, int(args[0]), int(args[1]))
        elif action == "byr":
            self._set_birth_year(chat_id, mid, int(args[0]), int(args[1]))
        elif action == "uliv":
            self._refine_living(chat_id, mid, int(args[0]), args[1] if len(args) > 1 else "")
        elif action == "uinc":
            self._refine_income(chat_id, mid, int(args[0]), args[1])
        elif action == "prx" or (action in ("t", "k") and len(args) == 2):
            # 2-arg t/k come from the mission card → back button returns to the mission card
            self._show_mission_tool(chat_id, mid, action, int(args[0]), int(args[1]))
        elif action in ("d", "t", "k", "b"):
            pid, bid = int(args[0]), int(args[1])
            page = int(args[2]) if len(args) > 2 else 0
            if action == "b":
                if self.db.get_parent(pid, chat_id):
                    self.db.toggle_bookmark(chat_id, pid, bid)
                action = "d"
            self._show_benefit(chat_id, mid, action, pid, bid, page)
        elif action == "bm":
            self._show_bookmarks(chat_id, mid)
        elif action == "set":
            self.db.clear_draft(chat_id)
            self._show_settings(chat_id, mid)
        elif action == "hlp":
            self._show_help(chat_id, mid)
        elif action == "x":
            self._confirm_delete(chat_id, mid, int(args[0]))
        elif action == "xy":
            self.db.delete_parent(int(args[0]), chat_id)
            self._show_menu(chat_id, mid)
        elif action == "wk":
            self.db.set_weekly_opt_in(chat_id, not self.db.is_weekly_opt_in(chat_id))
            self._show_settings(chat_id, mid)  # the toggle lives on the Settings screen
        else:
            self._show_menu(chat_id, mid)

    # ---------- 연령대 1-클릭 ----------
    def _select_age_band(self, chat_id: int, mid: Optional[int], band: int) -> None:
        """Reuses (or creates) this chat's alias-less nationwide profile for the band ➔ 1순위 미션."""
        if band not in AGE_BAND_PROBE_AGE:
            raise ValueError(band)
        year = self.ref_year or date.today().year
        self.db.clear_draft(chat_id)
        # 호칭 없는 프로필(1-클릭, 지역 승격 포함)을 재사용 → 승격한 지역·생일 정보 유지
        existing = [
            p for p in self.db.list_parents(chat_id)
            if p.is_alias_less and age_band_of(p.age_in(year)) == band
        ]
        existing.sort(key=lambda p: p.is_age_only)  # 지역 승격 프로필 우선
        if existing:
            pid = existing[0].id
        else:
            pid = self.db.save_parent(ParentProfile(
                id=0, chat_id=chat_id, alias="", birth_year=age_band_birth_year(band, year), sido_code="ALL",
            ))
        self._show_mission(chat_id, mid, pid, 0)

    # ---------- wizard ----------
    def _advance(self, chat_id: int, mid: Optional[int], draft: dict[str, Any], step: str) -> None:
        draft["step"] = step
        self.db.set_draft(chat_id, draft)
        self._safe_edit_or_send(chat_id, mid, format_wizard_prompt(step, draft), build_wizard_keyboard(step, draft))

    def _wizard_step(self, chat_id: int, mid: Optional[int], action: str, args: list[str]) -> None:
        draft = self.db.get_draft(chat_id)
        if not draft.get("step"):  # stale button after menu/cancel
            self._show_menu(chat_id, mid)
            return
        if action == "a":
            draft["alias"] = ALIAS_CODES[args[0]]
            self._advance(chat_id, mid, draft, "decade")
        elif action == "dc":
            decade = int(args[0])
            if decade not in DECADES:
                raise ValueError(decade)
            draft["decade"] = decade
            self._advance(chat_id, mid, draft, "year")
        elif action == "y":
            year = int(args[0])
            if not (DECADES[0] <= year < DECADES[-1] + 5):
                raise ValueError(year)
            draft["birth_year"] = year
            self._advance(chat_id, mid, draft, "region")
        elif action == "r":
            code = normalize_sido_code(args[0])  # 구 강원 42 / 전북 45 → 51 / 52
            if code not in SIDO_NAMES:
                raise ValueError(code)
            draft["sido_code"] = code
            self._advance(chat_id, mid, draft, "sigungu")
        elif action == "sk":
            draft["sigungu_name"] = ""
            self._advance(chat_id, mid, draft, "living")
        elif action == "l":
            draft["living_type"] = LivingType(args[0]).value
            self._advance(chat_id, mid, draft, "income")
        elif action == "i":
            _, pension, low = INCOME_CODES[args[0]]
            required = ("alias", "birth_year", "sido_code", "living_type")
            if any(k not in draft for k in required):
                self._show_menu(chat_id, mid)
                return
            parent = ParentProfile(
                id=0, chat_id=chat_id, alias=draft["alias"], birth_year=int(draft["birth_year"]),
                sido_code=draft["sido_code"], sigungu_name=draft.get("sigungu_name", ""),
                living_type=draft["living_type"], is_pension_receiver=pension, is_low_income=low,
            )
            pid = self.db.save_parent(parent)
            self.db.clear_draft(chat_id)
            self._show_mission(chat_id, mid, pid, 0)

    # ---------- screens ----------
    def _show_menu(self, chat_id: int, mid: Optional[int]) -> None:
        parents = self.db.list_parents(chat_id)
        self._safe_edit_or_send(
            chat_id, mid, format_main_menu(parents, self.ref_year),
            build_main_menu_keyboard(parents, self.db.is_weekly_opt_in(chat_id), self.ref_year),
        )

    def _show_settings(self, chat_id: int, mid: Optional[int]) -> None:
        """Dedicated `/settings` screen (`SC:set`): registered parents + weekly alert switch."""
        self._safe_edit_or_send(
            chat_id, mid,
            format_settings_card(self.db.list_parents(chat_id), self.db.is_weekly_opt_in(chat_id), self.ref_year),
            build_settings_keyboard(self.db.list_parents(chat_id), self.db.is_weekly_opt_in(chat_id), self.ref_year),
        )

    def _show_help(self, chat_id: int, mid: Optional[int]) -> None:
        """Dedicated `/help` screen (`SC:hlp`): commands + how the 1-click mission works."""
        self._safe_edit_or_send(chat_id, mid, format_help_card(), build_help_keyboard())

    def _show_list(self, chat_id: int, mid: Optional[int], pid: int, page: int) -> None:
        parent = self.db.get_parent(pid, chat_id)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        matches = self.db.match_for_parent(parent, self.ref_year, apply_exclusions=True)
        page, _, _ = page_bounds(len(matches), page)  # clamp stale pager buttons
        self._safe_edit_or_send(
            chat_id, mid, format_candidate_list(parent, matches, page, self.ref_year),
            build_list_keyboard(parent, matches, page),
        )

    def _completed_ids(self, chat_id: int, pid: int) -> set[int]:
        """SUBMITTED/RECEIVING 상태 혜택 ID (1순위 추천 큐에서 뒤로 밀림)."""
        return {m.benefit_id for m in self.db.list_missions(chat_id, pid) if m.status in _COMPLETED_STATUSES}

    def _ranked_missions(self, chat_id: int, parent: ParentProfile) -> tuple[list, list, set[int]]:
        """Returns (matches, missions, completed_ids) — missions put unfinished ones first.
        영구 제외(해당없음) 혜택은 matches·missions 모두에서 빠진다."""
        matches = self.db.match_for_parent(parent, self.ref_year, apply_exclusions=True)
        completed = self._completed_ids(chat_id, parent.id)
        return matches, rank_missions(matches, parent, MAX_MISSIONS, completed), completed

    def _mission_position(self, chat_id: int, parent: ParentProfile, bid: int) -> int:
        ids = [m.benefit.id for m in self._ranked_missions(chat_id, parent)[1]]
        return ids.index(bid) if bid in ids else 0

    def _advance_after_completion(self, chat_id: int, mid: Optional[int], parent: ParentProfile, pos: int,
                                  notice: str) -> None:
        """완료·건너뛰기 직후: 같은 순번의 다음 미완료 미션 (끝이면 1순위로) + 안내 배너."""
        missions = self._ranked_missions(chat_id, parent)[1]
        index = pos if pos < len(missions) else 0
        self._show_mission(chat_id, mid, parent.id, index, status_notice=notice)

    def _save_mission_status(self, chat_id: int, mid: Optional[int], pid: int, bid: int, status: str) -> None:
        parent = self.db.get_parent(pid, chat_id)
        match = self.db.evaluate(parent, bid, self.ref_year) if parent else None
        if parent is None or match is None:
            self._show_mission(chat_id, mid, pid, bid=bid)
            return
        pos = self._mission_position(chat_id, parent, bid)
        self.db.set_mission_status(chat_id, pid, bid, status)
        if status not in _COMPLETED_STATUSES:
            self._show_mission(chat_id, mid, pid, bid=bid)  # 진행 중 상태: 현재 미션 카드 유지
            return
        label = MissionStatus(status).label
        notice = (
            f"✅ <b>{esc(match.benefit.title)}</b> 상태를 <b>{label}</b>{_josa(label, '으로', '로')} "
            "저장하고 다음 추천으로 이동했어요."
        )
        self._advance_after_completion(chat_id, mid, parent, pos, notice)

    def _skip_received(self, chat_id: int, mid: Optional[int], pid: int, bid: int) -> None:
        """[✔ 이미 받으심] → 수급 중으로 저장 (기초연금이면 프로필 수급 여부도 반영) 후 다음 미션."""
        parent = self.db.get_parent(pid, chat_id)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        match = self.db.evaluate(parent, bid, self.ref_year)
        if match is None:
            self._show_mission(chat_id, mid, pid, 0)
            return
        pos = self._mission_position(chat_id, parent, bid)
        if bid == BASIC_PENSION_ID and parent.is_pension_receiver != 1:
            parent.is_pension_receiver = 1
            self.db.save_parent(parent)
        self.db.set_mission_status(chat_id, pid, bid, MissionStatus.RECEIVING.value)
        title = match.benefit.title
        notice = (
            f"✔ <b>{esc(title)}</b>{_josa(title, '은', '는')} 이미 받고 계신 것으로 저장하고 "
            "다음 추천으로 이동했어요."
        )
        self._advance_after_completion(chat_id, mid, parent, pos, notice)

    def _exclude_benefit(self, chat_id: int, mid: Optional[int], pid: int, bid: int, page: Optional[int]) -> None:
        """[✖ 해당없음 · 다시 안 보기] → NOT_ELIGIBLE 영구 제외 후 다음 미션(미션 카드) / 목록(상세 카드)."""
        parent = self.db.get_parent(pid, chat_id)
        benefit = self.db.get_benefit(bid)
        if parent is None or benefit is None:
            self._show_menu(chat_id, mid)
            return
        pos = self._mission_position(chat_id, parent, bid)
        self.db.add_exclusion(chat_id, pid, bid, ExclusionReason.NOT_ELIGIBLE.value)
        if page is not None:
            self._show_list(chat_id, mid, pid, page)
            return
        notice = f"✖ <b>{esc(benefit.title)}</b>{_josa(benefit.title, '은', '는')} 다시 추천하지 않을게요."
        self._advance_after_completion(chat_id, mid, parent, pos, notice)

    # ---------- 📍 우리 지역 공고도 받기 (1-클릭 → 지역 승격) ----------
    def _upgradable_parent(self, chat_id: int, pid: int) -> Optional[ParentProfile]:
        """호칭 없는(1-클릭 출발) 본인 소유 프로필만 승격 대상. 위저드 프로필은 변경하지 않는다."""
        parent = self.db.get_parent(pid, chat_id)
        return parent if parent is not None and parent.is_alias_less else None

    def _show_region_upgrade(self, chat_id: int, mid: Optional[int], pid: int) -> None:
        parent = self._upgradable_parent(chat_id, pid)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        text = "\n".join([
            "📍 <b>우리 지역 공고도 받기</b>",
            "부모님이 사시는 시·도를 고르시면 지자체 복지 공고까지 함께 찾아드려요.",
            "<i>시·군·구·주소는 묻지 않아요.</i>",
        ])
        self._safe_edit_or_send(chat_id, mid, text, build_region_upgrade_keyboard(pid))

    def _set_upgrade_region(self, chat_id: int, mid: Optional[int], pid: int, code: str) -> None:
        parent = self._upgradable_parent(chat_id, pid)
        code = normalize_sido_code(code)
        if code not in SIDO_NAMES:
            raise ValueError(code)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        parent.sido_code = code
        self.db.save_parent(parent)
        text = "\n".join([
            f"✅ 📍 <b>{esc(sido_name(code))}</b> 지역 공고도 함께 찾아드릴게요.",
            "",
            "🎂 <b>부모님 생신이 몇 월인가요?</b> (선택)",
            "만 60·65·70·75·80세가 되시는 달에 새로 받을 수 있는 혜택을 알려드려요.",
        ])
        self._safe_edit_or_send(chat_id, mid, text, build_birth_month_keyboard(pid))

    def _set_birth_month(self, chat_id: int, mid: Optional[int], pid: int, month: int) -> None:
        if not 0 <= month <= 12:
            raise ValueError(month)
        parent = self._upgradable_parent(chat_id, pid)
        if parent is None or parent.is_age_only:
            self._show_menu(chat_id, mid)
            return
        if month == 0:
            parent.birth_month = 0
            self.db.save_parent(parent)
            self._show_mission(chat_id, mid, pid, 0, status_notice=self._upgrade_notice(parent))
            return
        parent.birth_month = month
        self.db.save_parent(parent)
        year = self.ref_year or date.today().year
        band = age_band_of(parent.age_in(year)) or 60
        text = "\n".join([
            f"🎂 생신 <b>{month}월</b>",
            "",
            "정확한 나이 알림을 위해 <b>출생 연도</b>를 골라주세요.",
            "<i>건너뛰면 생신 달 알림은 보내지 않아요.</i>",
        ])
        self._safe_edit_or_send(chat_id, mid, text, build_birth_year_keyboard(pid, band, year))

    def _set_birth_year(self, chat_id: int, mid: Optional[int], pid: int, birth_year: int) -> None:
        parent = self._upgradable_parent(chat_id, pid)
        if parent is None or parent.is_age_only:
            self._show_menu(chat_id, mid)
            return
        year = self.ref_year or date.today().year
        band = age_band_of(parent.age_in(year)) or 60
        if birth_year == 0:
            parent.birth_month = 0  # 출생연도 없이 생월만으로는 마일스톤을 판정하지 않는다
        elif birth_year in birth_year_choices(band, year):
            parent.birth_year = birth_year
        else:
            raise ValueError(birth_year)
        self.db.save_parent(parent)
        self._show_mission(chat_id, mid, pid, 0, status_notice=self._upgrade_notice(parent))

    # ---------- 🔎 생활·소득 조건 보완 (1-클릭 승격 프로필) ----------
    @staticmethod
    def _needs_refine(parent: ParentProfile) -> bool:
        """1-클릭 프로필(지역 승격 전·후 모두) 중 소득·수급이 아직 '모름'인 경우에만 보완 버튼을 노출한다.
        순수 1-클릭 카드에서도 2탭(생활 → 소득)으로 바로 '확인 필요'를 줄일 수 있게 한다."""
        return parent.is_alias_less and parent.is_pension_receiver == -1 and parent.is_low_income == -1

    def _refine_living(self, chat_id: int, mid: Optional[int], pid: int, code: str) -> None:
        """SC:uliv:<pid> → 생활 형태 질문 / SC:uliv:<pid>:<ALONE|WITH_FAMILY|SKIP> → 저장 후 소득 질문."""
        if code and code != REFINE_SKIP and code not in REFINE_LIVING_CODES:
            raise ValueError(code)
        parent = self._upgradable_parent(chat_id, pid)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        if not code:
            text = "\n".join([
                "🔎 <b>생활·소득 조건 보완</b> (1/2)",
                "부모님은 지금 어떻게 지내세요?",
                "<i>'확인 필요' 혜택을 줄여 더 정확히 추천해드려요.</i>",
            ])
            self._safe_edit_or_send(chat_id, mid, text, build_refine_living_keyboard(pid))
            return
        if code != REFINE_SKIP:
            parent.living_type = REFINE_LIVING_CODES[code][1]
            self.db.save_parent(parent)
        text = "\n".join([
            "🔎 <b>생활·소득 조건 보완</b> (2/2)",
            "부모님 소득·수급 상황에 가까운 것을 골라주세요.",
            "<i>모르시면 건너뛰어도 괜찮아요.</i>",
        ])
        self._safe_edit_or_send(chat_id, mid, text, build_refine_income_keyboard(pid))

    def _refine_income(self, chat_id: int, mid: Optional[int], pid: int, code: str) -> None:
        """SC:uinc:<pid>:<PENSION|LOW|GENERAL|SKIP> → 저장 후 1순위 미션 카드."""
        if code != REFINE_SKIP and code not in REFINE_INCOME_CODES:
            raise ValueError(code)
        parent = self._upgradable_parent(chat_id, pid)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        if code == REFINE_SKIP:
            notice = "🔎 소득·수급 정보는 건너뛰었어요. 추천은 그대로 보여드릴게요."
        else:
            label, pension, low = INCOME_CODES[REFINE_INCOME_CODES[code]]
            parent.is_pension_receiver, parent.is_low_income = pension, low
            self.db.save_parent(parent)
            living = LivingType(parent.living_type).label
            notice = f"🔎 <b>{esc(living)} · {esc(label)}</b> 조건으로 추천을 다시 골랐어요."
        self._show_mission(chat_id, mid, pid, 0, status_notice=notice)

    @staticmethod
    def _upgrade_notice(parent: ParentProfile) -> str:
        notice = f"📍 <b>{esc(sido_name(parent.sido_code))}</b> 지자체 공고까지 함께 찾아드려요."
        if parent.birth_month:
            notice += f"\n🎂 {parent.birth_year}년 {parent.birth_month}월생 — 나이가 바뀌는 달에 알려드릴게요."
        return notice

    def _show_mission(
        self, chat_id: int, mid: Optional[int], pid: int, index: int = 0, bid: Optional[int] = None,
        status_notice: str = "",
    ) -> None:
        """Renders one proxy-application mission card. bid (when ranked) wins over index.

        미완료 미션이 1순위로 뜨도록 완료(SUBMITTED/RECEIVING) 미션은 큐 뒤로 밀린다. 단, bid가 명시되면
        그 미션이 완료 상태여도 그대로 보여준다.
        """
        parent = self.db.get_parent(pid, chat_id)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        matches, missions, completed = self._ranked_missions(chat_id, parent)
        if bid is not None and bid not in {m.benefit.id for m in missions}:
            full = rank_missions(matches, parent, MAX_MISSIONS)  # matches는 이미 영구 제외 반영
            if bid in {m.benefit.id for m in full}:
                missions = full
        if not missions:
            kb = _kb([[tg_btn(NAV_LIST, cb("all", pid, 0))],
                      [tg_btn(NAV_SETTINGS, cb("m"))]])
            self._safe_edit_or_send(chat_id, mid, format_no_mission(parent, self.ref_year), kb)
            return
        ids = [m.benefit.id for m in missions]
        index = ids.index(bid) if bid in ids else min(max(0, index), len(missions) - 1)
        match = missions[index]
        if status_notice and match.benefit.id in completed:
            status_notice += "\n🎉 추천 미션을 모두 마쳤어요! [📚 전체 혜택 목록]도 확인해보세요."
        mission = self.db.get_mission(chat_id, pid, match.benefit.id)
        text = format_single_mission_card(
            parent, match, mission, index + 1, len(missions), len(matches), self.ref_year, status_notice
        )
        refine = self._needs_refine(parent)
        text += "\n" + format_grade_split(matches, refine=refine)
        self._safe_edit_or_send(
            chat_id, mid, text,
            build_mission_keyboard(pid, match.benefit.id, index, len(missions), age_only=parent.is_age_only,
                                   refine=refine),
        )

    def _show_mission_status(self, chat_id: int, mid: Optional[int], pid: int, bid: int) -> None:
        parent = self.db.get_parent(pid, chat_id)
        match = self.db.evaluate(parent, bid, self.ref_year) if parent else None
        if parent is None or match is None:
            self._show_menu(chat_id, mid)
            return
        mission = self.db.get_mission(chat_id, pid, bid)
        current = mission.status if mission else MissionStatus.NOT_STARTED.value
        self._safe_edit_or_send(
            chat_id, mid, format_mission_status_picker(match.benefit, mission),
            build_mission_status_keyboard(pid, bid, current),
        )

    def _show_mission_tool(self, chat_id: int, mid: Optional[int], view: str, pid: int, bid: int) -> None:
        """대리신청 키트(prx) / 통화 대본(t) / 안심 카톡(k) opened from the mission card."""
        parent = self.db.get_parent(pid, chat_id)
        match = self.db.evaluate(parent, bid, self.ref_year) if parent else None
        if parent is None or match is None:
            self._show_menu(chat_id, mid)
            return
        if view == "prx":
            text = format_proxy_action_kit(parent, match.benefit)
        elif view == "t":
            text = format_phone_script(match.benefit, parent)
        else:
            text = format_parent_peace_card(match.benefit)
        self._safe_edit_or_send(chat_id, mid, text, build_back_to_mission_keyboard(pid, bid))

    def _show_benefit(self, chat_id: int, mid: Optional[int], view: str, pid: int, bid: int, page: int) -> None:
        parent = self.db.get_parent(pid, chat_id)
        match = self.db.evaluate(parent, bid, self.ref_year) if parent else None
        if parent is None or match is None:
            self._show_menu(chat_id, mid)
            return
        if view == "t":
            text, kb = format_phone_script(match.benefit, parent), build_back_to_detail_keyboard(pid, bid, page)
        elif view == "k":
            text, kb = format_parent_peace_card(match.benefit), build_back_to_detail_keyboard(pid, bid, page)
        else:
            marked = self.db.is_bookmarked(chat_id, pid, bid)
            text = format_benefit_card(parent, match, marked, self.ref_year)
            kb = build_detail_keyboard(pid, bid, page, marked)
        self._safe_edit_or_send(chat_id, mid, text, kb)

    def _show_bookmarks(self, chat_id: int, mid: Optional[int]) -> None:
        items, rows = [], []
        for pid, bid in self.db.list_bookmarks(chat_id):
            parent, benefit = self.db.get_parent(pid, chat_id), self.db.get_benefit(bid)
            if parent and benefit:
                items.append((parent, benefit))
                rows.append([tg_btn(f"⭐ {_short(benefit.title)} · {parent_name(parent, self.ref_year)}", cb("d", pid, bid, 0))])
        rows.append([tg_btn(NAV_HOME, cb("m"))])
        self._safe_edit_or_send(chat_id, mid, format_bookmarks(items), _kb(rows))

    def _confirm_delete(self, chat_id: int, mid: Optional[int], pid: int) -> None:
        parent = self.db.get_parent(pid, chat_id)
        if parent is None:
            self._show_menu(chat_id, mid)
            return
        text = f"🗑 <b>{esc(parent_name(parent, self.ref_year))}</b> 정보와 찜·진행 상태를 삭제할까요?\n되돌릴 수 없어요."
        self._safe_edit_or_send(chat_id, mid, text, build_delete_confirm_keyboard(pid))

    # ---------- transport ----------
    def _safe_edit_or_send(
        self, chat_id: int, message_id: Optional[int], text: str, reply_markup: Optional[dict[str, Any]] = None
    ) -> None:
        """Edits in place ('message is not modified' = success); falls back to a new message."""
        if message_id and self.channel.edit_message_text(chat_id, message_id, text, reply_markup=reply_markup):
            return
        self.channel.send_message(chat_id, text, reply_markup=reply_markup)
