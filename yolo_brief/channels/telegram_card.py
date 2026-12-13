"""[TG-01/02/03/04] Slim Mobile 1-Line-1-Info Card Renderer for YOLO Bot (욜로 구독).
- Enforces visible text <= 1,800 chars and raw HTML <= 3,500 chars ([TG-01]).
- Escapes all dynamic text via `html.escape()` ([TG-02]).
- Enforces 64-byte UTF-8 limit on all `callback_data` ([TG-04]).
"""
from __future__ import annotations

from market_brief.channels.tg_ui_style import (
    NAV_BACK,
    NAV_CANCEL,
    NAV_HOME,
    NAV_NEXT,
    NAV_PORTAL,
    NAV_SETTINGS,
    NAV_UNSUB,
    TG_DIVIDER,
    tg_btn,
    tg_confirm_row,
    tg_fit_rows,
    tg_url_btn,
)
from market_brief.channels.tg_ui_style import validate_callback_data as _shared_validate_callback_data
import html
import re
from typing import Any, Optional, Sequence

from yolo_brief.matching import TIME_SLOT_RELAXED_NOTICE, MatchResult
from yolo_brief.planner import PlanResult
from yolo_brief.models import (
    AREA_NAMES,
    AREA_SHORT_CODES,
    ActivityMode,
    SOLO_LEVEL_LABELS,
    SoloArchetype,
    TimeSlot,
    VALID_MBTI_TYPES,
    WeatherSnapshot,
    YoloCuration,
    YoloUserProfile,
)
from yolo_brief.weather_engine import evaluate_weather_gate, get_temp_advice_ko

MAX_VISIBLE_CHARS = 1800
MAX_HTML_CHARS = 3500
MAX_CALLBACK_BYTES = 64

WEB_MAGAZINE_URL = "http://161.33.196.211:8002/reports/yolo_latest.html"
WEB_MAGAZINE_BUTTON_TEXT = "🌐 나홀로 풀코스 매거진"  # 360px 1-column row <= 34u
PORTAL_MENU_URL = "https://t.me/KwMenu_bot?start=from_sub"
MORE_BUTTON_TEXT = "⚙️ 설정·더보기"  # 14u (2-col <= 16u)
HELP_BUTTON_TEXT = "❓ 도움말"

# [BOT-STD-02] Blue [/] menu SSOT for yolo_bot (mirrored by OFFICIAL_BOT_COMMANDS["yolo_bot"]).
# `/curation` and `/yolo` stay hidden working aliases of `/weekend`.
YOLO_COMMANDS: tuple[dict[str, str], ...] = (
    {"command": "start", "description": "🏠 욜로 라이프 시작"},
    {"command": "menu", "description": "🧭 메인 메뉴"},
    {"command": "weekend", "description": "🏄 이번 주말 핫플레이스"},
    {"command": "plan", "description": "🗓️ 1인 플랜 짜기"},
    {"command": "ott", "description": "🍿 집콕·OTT 추천"},
    {"command": "settings", "description": "⚙️ 성향·알림 설정"},
    {"command": "help", "description": "❓ 이용 가이드"},
)

_TAG_RE = re.compile(r"<[^>]+>")
_NUMBER_BADGES = ("1️⃣", "2️⃣", "3️⃣")


def measure_message(html_text: str) -> tuple[int, int]:
    """Returns `(visible_char_len, raw_html_len)`."""
    stripped = _TAG_RE.sub("", html_text)
    unescaped = html.unescape(stripped)
    return len(unescaped), len(html_text)


def validate_callback_data(callback_data: str) -> str:
    """[TG-04] Delegates to the shared ``tg_ui_style`` validator (never truncates).

    Kept under this name for backward compatibility; the ``[TG-04 Violation]``
    message prefix is part of the existing contract.
    """
    try:
        return _shared_validate_callback_data(callback_data)
    except ValueError as exc:
        raise ValueError(f"[TG-04 Violation] {exc}") from exc


def build_archetype_keyboard(
    current: Optional[SoloArchetype] = None,
) -> dict[str, Any]:
    """Builds inline keyboard for selecting among the 4 Solo Archetypes."""
    rows: list[list[dict[str, str]]] = []
    for arc in SoloArchetype:
        prefix = "✅ " if current == arc else ""
        label = f"{prefix}{arc.emoji} {arc.label}"
        rows.append([tg_btn(label, f"yolo:set:{arc.value}")])
    if current is not None:
        rows.append([tg_btn(NAV_BACK, "yolo:view:weekend")])
    return {"inline_keyboard": rows}


AREA_CODE_TO_SHORT: dict[str, str] = {code: short for short, code in AREA_SHORT_CODES.items()}

_SLOT_BUTTON_LABELS: dict[TimeSlot, str] = {
    TimeSlot.ALL: "전체",
    TimeSlot.QUICK_2H: "⚡2시간",
    TimeSlot.HALF_DAY: "🌤반나절",
    TimeSlot.FULL_OR_TRIP: "🧳하루·1박",
}


def area_label(area_code: str) -> str:
    return AREA_NAMES.get(str(area_code), "서울·수도권")


def format_temp_suffix(feels_like_c: Optional[float]) -> str:
    """` ｜ 🌡 체감 N°C · advice` (escaped) or "" when the feels-like temperature is unknown ([DATA-01])."""
    if feels_like_c is None:
        return ""
    advice = get_temp_advice_ko(feels_like_c)
    text = f"체감 {float(feels_like_c):.0f}°C" + (f" · {advice}" if advice else "")
    return f" ｜ 🌡 <b>{html.escape(text)}</b>"


def build_item_action_rows(match: Optional[MatchResult]) -> list[list[dict[str, str]]]:
    """`📘 가이드` / `⭐ 찜` / `✅ 다녀옴` rows for the items on the card (`<= 64B`)."""
    if match is None or match.blocked_by_weather_no_fallback or not match.items:
        return []
    guide_row: list[dict[str, str]] = []
    save_row: list[dict[str, str]] = []
    done_row: list[dict[str, str]] = []
    for idx, item in enumerate(match.items[:3], start=1):
        # [TG-04] tg_btn fails fast on oversize callbacks (never truncated or silently skipped).
        guide_row.append(tg_btn(f"📘 {idx}번", f"yolo:guide:{item.id}"))
        save_row.append(tg_btn(f"⭐ {idx}번 찜", f"yolo:log:sav:{item.id}"))
        done_row.append(tg_btn(f"✅ {idx}번 다녀옴", f"yolo:log:done:{item.id}"))
    return [row for row in (guide_row, save_row, done_row) if row]


def build_time_slot_row(current: TimeSlot) -> list[dict[str, str]]:
    row = []
    for slot in TimeSlot:
        label = _SLOT_BUTTON_LABELS[slot]
        if slot == current:
            label = f"✔{label}"
        row.append(tg_btn(label, f"yolo:slot:{slot.callback_code}"))
    return row


def build_time_slot_rows(current: TimeSlot) -> list[list[dict[str, str]]]:
    """Time slots as a 2x2 grid: `⚡2시간`(7u) / `🌤반나절`(8u) / `🧳하루·1박`(10u) overflow 4 columns at 360px."""
    return tg_fit_rows(build_time_slot_row(current), cols=2)


def build_guide_detail_row(match: Optional[MatchResult]) -> list[dict[str, str]]:
    """Phase D Row 1: `[📘 1번] [📘 2번] [📘 3번]` (`yolo:guide:<id>`, `<= 64B`, fail-fast)."""
    if match is None or match.blocked_by_weather_no_fallback or not match.items:
        return []
    return [tg_btn(f"📘 {idx}번", f"yolo:guide:{item.id}") for idx, item in enumerate(match.items[:3], start=1)]


def build_main_keyboard(
    user: YoloUserProfile, match: Optional[MatchResult] = None
) -> dict[str, Any]:
    """[BOT-STD-02] 4-row Home (<= 9 buttons): `📘 1~3번` / `▶ 다음 | 🎯 맞춤 플랜` /
    `⭐ 보관함 | ⚙️ 설정·더보기` / `❓ 도움말 | 🧭 통합 구독`.

    Time slots, profile, area, fallback toggle, rain preview, archetype switch,
    unsubscribe and the web magazine URL all live behind `[⚙️ 설정·더보기]`
    (`yolo:more`).  Save/done actions stay one tap away inside each `📘 상세` coach card."""
    rows: list[list[dict[str, str]]] = []
    detail_row = build_guide_detail_row(match)
    if detail_row:
        rows.append(detail_row)
    elif match is not None and match.blocked_by_weather_no_fallback:
        # The blocked card tells the user to switch the indoor fallback on: keep it one tap away.
        rows.append([tg_btn("☔ 실내대체 켜기", "yolo:cfg:fb:1")])
    rows.append(
        [
            tg_btn(NAV_NEXT, "yolo:view:next"),
            tg_btn("🎯 맞춤 플랜", "yolo:plan:all"),
        ]
    )
    rows.append(
        [
            tg_btn("⭐ 보관함", "yolo:view:saved"),
            tg_btn(MORE_BUTTON_TEXT, "yolo:more"),
        ]
    )
    rows.append([tg_btn(HELP_BUTTON_TEXT, "yolo:help"), tg_url_btn(NAV_PORTAL, PORTAL_MENU_URL)])
    return {"inline_keyboard": rows}


def build_more_keyboard(user: YoloUserProfile) -> dict[str, Any]:
    """`yolo:more` settings keyboard: everything moved off the main board."""
    fb_next = "0" if user.weather_fallback_enabled else "1"
    fb_label = "☔ 실내대체 ON" if user.weather_fallback_enabled else "☔ 실내대체 OFF"
    rows: list[list[dict[str, str]]] = [
        *build_time_slot_rows(TimeSlot(user.preferred_time_slot)),
        [
            tg_btn("🧩 성향·MBTI", "yolo:profile"),
            tg_btn("📍 지역 변경", "yolo:area:menu"),
        ],
        [
            tg_btn(fb_label, f"yolo:cfg:fb:{fb_next}"),
            tg_btn("🌧️ 우천 대체", "yolo:view:rain"),
        ],
        [tg_btn("🎬 집콕·OTT", "yo:menu")],
        [
            tg_btn("🎯 주 성향 변경", "yolo:menu"),
            tg_btn(NAV_UNSUB, "yolo:unsub:ask"),
        ],
        [tg_btn(NAV_BACK, "yolo:view:weekend")],
        # Web magazine URL moved off the Home board ([BOT-STD-02] 4-row Home).
        [tg_url_btn(WEB_MAGAZINE_BUTTON_TEXT, WEB_MAGAZINE_URL)],
    ]
    return {"inline_keyboard": rows}


def render_more_card(user: YoloUserProfile) -> tuple[str, dict[str, Any]]:
    """`⚙️ 설정·더보기` card (`yolo:more`)."""
    arc_txt = f"{user.archetype.emoji} {user.archetype.label}" if user.archetype else "미선택"
    mbti_txt = f" · {user.mbti}" if user.mbti else ""
    slot = TimeSlot(user.preferred_time_slot)
    fb_txt = "ON" if user.weather_fallback_enabled else "OFF"
    lines = [
        "⚙️ <b>나홀로 욜로 · 설정·더보기</b>",
        TG_DIVIDER,
        f"🎯 주 성향: <b>{html.escape(arc_txt)}</b>",
        f"🧩 레벨: <b>{html.escape(user.solo_level_label + mbti_txt)}</b>",
        f"⏱ 시간대: <b>{html.escape(slot.label)}</b>",
        f"📍 지역: <b>{html.escape(area_label(user.weather_area_code))}</b>",
        f"☔ 실내대체: <b>{fb_txt}</b>",
        TG_DIVIDER,
        "👇 <i>바꿀 항목을 누르면 추천이 바로 다시 계산돼요.</i>",
    ]
    return "\n".join(lines), build_more_keyboard(user)


def render_help_card(user: Optional[YoloUserProfile] = None) -> tuple[str, dict[str, Any]]:
    """`/help` usage card."""
    lines = [
        "❓ <b>나홀로 욜로 라이프 이용 가이드</b>",
        TG_DIVIDER,
        "🏄 <code>/weekend</code> — 이번 주 내 성향 맞춤 추천 3개",
        "🎯 <code>/plan 2시간 1만원 집</code> — 조건 맞춤 플랜",
        "🎬 <code>/ott</code> — 내 OTT에서 오늘 볼 3편",
        "   · 예산: 무료 / 1만원 / 3만원",
        "   · 시간: 2시간 / 반나절 / 하루",
        "   · 공간: 집콕 / 외출",
        "🏠 <code>/menu</code> — 이번 주 추천 홈",
        "⚙️ <code>/settings</code> — 시간대·성향·지역 설정",
        TG_DIVIDER,
        "📘 <b>N번</b> (상세): 1인 실행 요령·준비물·찜/다녀옴",
        "▶ <b>다음</b>: 이번 추천을 넘기고 새 코스",
        "⭐ <b>보관함</b>: 찜·완료 기록",
        "⚙️ <b>설정·더보기</b>: 시간대·성향·지역·실내대체·해지",
    ]
    has_arc = user is not None and user.archetype is not None
    rows: list[list[dict[str, str]]] = [
        [
            tg_btn("🏄 추천 보기", "yolo:view:weekend") if has_arc else tg_btn("🎯 성향 고르기", "yolo:menu"),
            tg_btn("🎯 맞춤 플랜", "yolo:plan:all"),
        ],
        [tg_btn(NAV_SETTINGS, "yolo:more"), tg_btn(NAV_HOME, "yolo:view:weekend")],
        [tg_url_btn(NAV_PORTAL, PORTAL_MENU_URL)],
    ]
    return "\n".join(lines), {"inline_keyboard": rows}


PLAN_SUPPORTED_HINT = "지원: 무료/1만원/3만원, 2시간/반나절/하루, 집콕/외출"
_PLAN_SETTING_FILTERS: tuple[tuple[str, str], ...] = (
    ("전체", "yolo:plan:all"),
    ("🏠 집콕", "yolo:plan:home"),
    ("🚶 외출", "yolo:plan:out"),
)
_PLAN_BUDGET_FILTERS: tuple[tuple[str, str], ...] = (
    ("무료", "yolo:plan:0"),
    ("1만원", "yolo:plan:10k"),
    ("3만원", "yolo:plan:30k"),
)


def _plan_unrecognized_lines(query: Any) -> list[str]:
    """`⚠️ 미인식 조건` notice; every token is escaped (`quote=True`)."""
    tokens = tuple(getattr(query, "unrecognized_tokens", ()) or ())[:5]
    if not tokens:
        return []
    joined = ", ".join(html.escape(str(t)[:20], quote=True) for t in tokens)
    return [
        f"⚠️ 미인식 조건: <b>{joined}</b>",
        f"ℹ️ {html.escape(PLAN_SUPPORTED_HINT)}",
    ]


def render_plan_card(
    user: YoloUserProfile,
    plan_result: PlanResult,
) -> tuple[str, dict[str, Any]]:
    """Render a `/plan` result using only normalised condition labels."""
    query = plan_result.query
    condition_bits = [
        html.escape(query.time_slot.label),
        html.escape(query.budget_tier.label),
        html.escape(query.setting.label),
    ]
    lines: list[str] = [
        "🎯 <b>나홀로 맞춤 플랜</b>",
        f"조건: <b>{' · '.join(condition_bits)}</b>",
        f"기분: <b>{html.escape(query.mood.label)}</b>",
    ]
    unrecognized_lines = _plan_unrecognized_lines(query)
    lines.extend(unrecognized_lines)
    if plan_result.weather_forced_indoor:
        lines.append("☔ <b>악천후·기상 미확인으로 안전한 실내 코스로 전환했어요.</b>")
    if plan_result.relaxation_labels:
        lines.append("ℹ️ " + " · ".join(html.escape(label) for label in plan_result.relaxation_labels))
    lines.append(TG_DIVIDER)
    if not plan_result.items:
        lines.append("조건에 맞는 코스가 아직 없어요. 예산이나 시간 조건을 바꿔보세요.")
    else:
        for idx, item in enumerate(plan_result.items[:3], start=1):
            budget_text = (
                f"₩{item.known_budget_krw:,}"
                if item.budget_known and item.known_budget_krw is not None
                else "예산 미상"
            )
            lines.append(f"{idx}. {item.emoji} <b>{html.escape(item.title)}</b>")
            lines.append(
                f"📍 {html.escape(item.location_name)} · ⏱ {html.escape(item.cost_or_duration)} · 💸 <b>{html.escape(budget_text)}</b>"
            )
    lines.append(TG_DIVIDER)
    lines.append("👇 조건을 바꾸거나 코스별 실행 가이드를 열어보세요.")
    full_html = "\n".join(lines)
    vis_len, html_len = measure_message(full_html)
    if vis_len > MAX_VISIBLE_CHARS or html_len > MAX_HTML_CHARS:
        slim_lines = [
            "🎯 <b>나홀로 맞춤 플랜</b>",
            f"조건: <b>{' · '.join(condition_bits)}</b>",
            *unrecognized_lines,
        ]
        if plan_result.weather_forced_indoor:
            slim_lines.append("☔ <b>안전 실내 전환</b>")
        for idx, item in enumerate(plan_result.items[:3], start=1):
            budget_text = (
                f"₩{item.known_budget_krw:,}"
                if item.budget_known and item.known_budget_krw is not None
                else "예산 미상"
            )
            slim_lines.append(
                f"{idx}. {item.emoji} <b>{html.escape(item.title[:55])}</b> · {html.escape(budget_text)}"
            )
        full_html = "\n".join(slim_lines)
    # Fixed fallback content is deliberately short; re-measure after fallback
    # so callers can rely on TG-01 limits even with hostile long seed text.
    final_visible, final_html = measure_message(full_html)
    if final_visible > MAX_VISIBLE_CHARS or final_html > MAX_HTML_CHARS:
        full_html = "🎯 <b>나홀로 맞춤 플랜</b>\n조건: <b>안전 추천</b>\n조건에 맞는 코스를 확인해 보세요."
        if unrecognized_lines:
            full_html += "\n" + "\n".join(unrecognized_lines)

    filter_rows = tg_fit_rows([tg_btn(label, data) for label, data in _PLAN_SETTING_FILTERS], cols=3)
    filter_rows += tg_fit_rows([tg_btn(label, data) for label, data in _PLAN_BUDGET_FILTERS], cols=3)
    # [TG-04] fail-fast: oversize guide callbacks raise instead of being silently dropped.
    guide_row = [
        tg_btn(f"📘 {idx}번", f"yolo:guide:{item.id}") for idx, item in enumerate(plan_result.items[:3], start=1)
    ]
    rows = filter_rows + ([guide_row] if guide_row else [])
    rows.append([tg_btn(NAV_BACK, "yolo:view:weekend")])
    return full_html, {"inline_keyboard": rows}


def build_area_keyboard(user: YoloUserProfile) -> dict[str, Any]:
    """7 weather areas (`yolo:area:<SHORT>`), 2 per row, plus a back button."""
    buttons = [
        tg_btn(f"✔ {AREA_NAMES[code]}" if code == user.weather_area_code else AREA_NAMES[code], f"yolo:area:{short}")
        for short, code in AREA_SHORT_CODES.items()
    ]
    rows = tg_fit_rows(buttons, cols=2)
    rows.append([tg_btn(NAV_BACK, "yolo:view:weekend")])
    return {"inline_keyboard": rows}


def render_area_menu_card(user: YoloUserProfile) -> tuple[str, dict[str, Any]]:
    """Area picker card: the chosen area drives the real-time weather lookup."""
    text = "\n".join(
        [
            "📍 <b>날씨 기준 지역 변경</b>",
            TG_DIVIDER,
            f"현재 지역: <b>{html.escape(area_label(user.weather_area_code))}</b>",
            "선택한 지역의 실시간 날씨로 야외/실내 코스를 판단해요.",
        ]
    )
    return text, build_area_keyboard(user)


def render_onboarding_card(
    user: Optional[YoloUserProfile] = None,
) -> tuple[str, dict[str, Any]]:
    """Renders the /start or archetype selection card."""
    current_arc = user.archetype if user else None
    lines = [
        "🎯 <b>나홀로 욜로 라이프 · 취향 성향 선택</b>",
        "",
        "혼자 있을 때 에너지를 얻는 나만의 방식을 골라주세요.",
        "사계절 날씨와 100% 1인 맞춤 코스가 실시간 연결됩니다.",
        "",
        TG_DIVIDER,
        "🏃 <b>액티브 챌린저</b> ｜ 땀·성취 (마라톤/등산/클라이밍)",
        "🎨 <b>어반 힙스터</b> ｜ 문화·미식 (전시/팝업/1인 LP바)",
        "✈️ <b>로드 노마드</b> ｜ 혼여·방랑 (KTX당일/섬/온천)",
        "🛋️ <b>웰니스 딥다이버</b> ｜ 홈바·휴식 (칵테일/북캉스/OTT)",
        TG_DIVIDER,
    ]
    if current_arc:
        lines.append(f"현재 선택: <b>{current_arc.emoji} {current_arc.label}</b>")
    else:
        lines.append("👇 <i>아래 버튼을 눌러 성향을 선택하세요 (언제든 1초 변경 가능)</i>")
    text = "\n".join(lines)
    return text, build_archetype_keyboard(current=current_arc)


def render_curation_card(
    user: YoloUserProfile,
    match: MatchResult,
) -> tuple[str, dict[str, Any]]:
    """Renders [TG-01/02/03] 1-line-1-info mobile card with up to 3 solo curations."""
    if user.archetype is None:
        return render_onboarding_card(user)

    arc = user.archetype
    area_label = AREA_NAMES.get(user.weather_area_code, "서울·수도권")
    esc_reason = html.escape(match.weather_reason)
    esc_arc = html.escape(f"{arc.emoji} {arc.label}")
    esc_season = html.escape(match.season.label)
    esc_area = html.escape(area_label)

    temp_suffix = format_temp_suffix(match.feels_like_c)
    if match.fallback_applied:
        title_line = "☔ <b>이번 주 나홀로 욜로 · 실내 스마트 대체</b>"
        weather_line = f"🌧 날씨: <b>{esc_reason}</b> (실내 대체 가동){temp_suffix}"
    elif match.is_severe_weather:
        title_line = "⚠️ <b>이번 주 나홀로 욜로 · 기상 주의</b>"
        weather_line = f"🌧 날씨: <b>{esc_reason}</b>{temp_suffix}"
    else:
        title_line = f"✨ <b>이번 주 나홀로 욜로 · {esc_season} 큐레이션</b>"
        weather_line = f"🌤 날씨: <b>{esc_reason}</b> ({esc_area}){temp_suffix}"

    slot_suffix = (
        f" ｜ ⏱ <b>{html.escape(match.time_slot.label)}</b>"
        if match.time_slot != TimeSlot.ALL
        else ""
    )
    profile_bits = [html.escape(user.solo_level_label)]
    if user.mbti:
        profile_bits.append(html.escape(user.mbti))
    if user.secondary_archetype and user.secondary_archetype != arc:
        profile_bits.append(f"+{html.escape(user.secondary_archetype.label)}")
    profile_suffix = f" ｜ 🧩 <b>{'·'.join(profile_bits)}</b>"

    lines: list[str] = [
        title_line,
        f"🎯 <b>{esc_arc}</b>{profile_suffix} ｜ {weather_line}{slot_suffix}",
        TG_DIVIDER,
    ]
    if match.time_slot_relaxed:
        lines.append(f"ℹ️ <i>{html.escape(TIME_SLOT_RELAXED_NOTICE)}</i>")

    if match.blocked_by_weather_no_fallback:
        lines.extend(
            [
                "🚨 <b>악천후 안전 가드 작동</b>",
                "현재 야외 활동이 위험하며, <b>실내 대체(Fallback)</b> 설정이 꺼져 있어 야외 추천을 보류합니다.",
                "",
                "👉 아래 <b>[☔ 실내대체 켜기]</b> 버튼을 누르시면 비·눈·폭염에도 안전한 1인 실내 코스를 바로 추천해 드립니다.",
            ]
        )
    elif not match.items:
        lines.append("현재 조건에 맞는 1인 큐레이션이 없습니다. 성향을 변경해 보세요.")
    else:
        for idx, item in enumerate(match.items[:3]):
            badge = _NUMBER_BADGES[idx] if idx < len(_NUMBER_BADGES) else "•"
            esc_title = html.escape(item.title)
            esc_loc = html.escape(item.location_name)
            esc_cost = html.escape(item.cost_or_duration)
            tags_str = " · ".join(html.escape(t) for t in item.solo_tags[:3])
            safe_url = html.escape(item.action_url, quote=True)
            diff_badge = f"<code>[Lv.{int(item.solo_difficulty)}]</code>"
            mbti_chip = (
                f"  🧩<i>{'·'.join(html.escape(m) for m in item.mbti_tags[:2])}</i>"
                if item.mbti_tags
                else ""
            )

            lines.append(f"{badge} {item.emoji} <b>{esc_title}</b> {diff_badge}")
            lines.append(f"📍 {esc_loc}  ｜  ⏱ {esc_cost}")
            lines.append(f"🏷️ <b>{tags_str}</b>{mbti_chip}  <a href=\"{safe_url}\">바로가기↗</a>")
            if idx < len(match.items[:3]) - 1:
                lines.append("")

    lines.append(TG_DIVIDER)
    lines.append("💡 <i>초보 실행 요령·준비물은 [📘 N번], 사진·풀코스는 웹 매거진에서!</i>")

    full_html = "\n".join(lines)
    vis_len, html_len = measure_message(full_html)
    if vis_len > MAX_VISIBLE_CHARS or html_len > MAX_HTML_CHARS:
        # Fixed slim fallback without arbitrary item deletion ([TG-01])
        slim_lines = [
            title_line,
            f"🎯 성향: <b>{esc_arc}</b>",
            weather_line,
            TG_DIVIDER,
        ]
        for idx, item in enumerate(match.items[:3]):
            badge = _NUMBER_BADGES[idx] if idx < len(_NUMBER_BADGES) else "•"
            esc_title = html.escape(item.title[:40])
            esc_loc = html.escape(item.location_name[:20])
            tags_str = " · ".join(html.escape(t) for t in item.solo_tags[:2])
            safe_url = html.escape(item.action_url, quote=True)
            slim_lines.append(f"{badge} {item.emoji} <b>{esc_title}</b>")
            slim_lines.append(f"📍 {esc_loc} | 🧍 <b>{tags_str}</b>")
            slim_lines.append(f'🔗 <a href="{safe_url}">상세 웹 리포트 보기</a>')
        full_html = "\n".join(slim_lines)

    # [BOT-STD-02] 4-row Home; the web magazine URL button now lives in `⚙️ 설정·더보기` (build_more_keyboard).
    keyboard = build_main_keyboard(user, match)
    return full_html, keyboard


def render_unsub_confirm_card() -> tuple[str, dict[str, Any]]:
    """[TG-04] In-Place 2-step confirmation for unsubscribe action."""
    text = (
        "🔕 <b>나홀로 욜로 라이프 정기 브리핑 해지 확인</b>\n"
        f"{TG_DIVIDER}\n"
        "주간 맞춤형 1인 라이프스타일 큐레이션 알림을 중단하시겠습니까?\n"
        "해지 후에도 언제든 <code>/start</code>로 다시 시작할 수 있습니다."
    )
    keyboard = {
        "inline_keyboard": [
            tg_confirm_row("yolo:unsub:ok", "yolo:unsub:no", confirm_label=NAV_UNSUB, cancel_label=NAV_CANCEL)
        ]
    }
    return text, keyboard


def render_unsubscribed_card() -> tuple[str, dict[str, Any]]:
    """Renders completion card after unsubscribing."""
    text = (
        "✅ <b>정기 브리핑 구독이 해지되었습니다.</b>\n"
        "혼자만의 영감과 휴식이 필요할 때 언제든 다시 찾아주세요!"
    )
    keyboard = {
        "inline_keyboard": [
            [tg_btn("🔄 다시 성향 고르고 시작하기", "yolo:menu")]
        ]
    }
    return text, keyboard


def render_guide_card(
    user: YoloUserProfile,
    curation: YoloCuration,
    snapshot: Optional[WeatherSnapshot] = None,
) -> tuple[str, dict[str, Any]]:
    """Renders the Phase B 1-person execution coach card (`yolo:guide:<id>`).
    Enforces [INV-02] weather gate, [TG-01] 1,800/3,500 length caps, and [TG-02] HTML escape."""
    is_severe, _, reason = evaluate_weather_gate(snapshot)
    esc_reason = html.escape(reason)

    # [INV-02] Hard gate: never expose an OUTDOOR execution guide under severe/UNKNOWN weather
    if is_severe and curation.activity_mode == ActivityMode.OUTDOOR:
        blocked_text = "\n".join(
            [
                "☔ <b>1인 실행 코치 · 기상 안전 가드</b>",
                f"🌧 현재 날씨: <b>{esc_reason}</b>",
                TG_DIVIDER,
                "선택하신 코스는 <b>야외 활동</b>이므로 현재 기상 조건에서는 안전을 위해 실행 가이드를 보류합니다.",
                "👉 아래 버튼으로 오늘 날씨에 안전한 <b>1인 실내 스마트 대체 코스</b>를 확인해 보세요!",
            ]
        )
        kb = {
            "inline_keyboard": [
                [tg_btn("☔ 안전한 실내 대체 코스 보기", "yolo:view:weekend")],
                [tg_btn("⭐ 내 찜·완료 보관함", "yolo:view:saved")],
            ]
        }
        return blocked_text, kb

    esc_title = html.escape(curation.title)
    esc_loc = html.escape(curation.location_name)
    esc_cost = html.escape(curation.cost_or_duration)
    esc_diff = html.escape(curation.difficulty_label)
    mbti_str = " · ".join(f"#{html.escape(m)}" for m in curation.mbti_tags) if curation.mbti_tags else "전 성향"
    pace_label = "예약·계획형(J)" if curation.pace_fit == "J" else ("즉흥출발형(P)" if curation.pace_fit == "P" else "자유형")
    social_label = "완전독립·무대화(I)" if curation.social_fit == "I" else ("현장감·클래스(E)" if curation.social_fit == "E" else "1인 자유")

    lines: list[str] = [
        f"📘 <b>1인 실행 코치 · {curation.emoji} {esc_title}</b>",
        f"🎚 난이도: <b>{esc_diff}</b> ｜ 🧩 <b>{mbti_str}</b> ({social_label}·{pace_label})",
        f"📍 {esc_loc} ｜ ⏱ {esc_cost}",
    ]
    guide_temp = format_temp_suffix(snapshot.feels_like_c if snapshot is not None else None)
    if guide_temp:
        lines.append(guide_temp.lstrip(" ｜"))
    lines.append(TG_DIVIDER)

    if curation.how_to_steps:
        lines.append("👣 <b>혼자 처음 할 때 3단계 행동 요령</b>")
        for idx, step in enumerate(curation.how_to_steps[:3]):
            badge = _NUMBER_BADGES[idx] if idx < len(_NUMBER_BADGES) else f"{idx + 1}."
            lines.append(f"{badge} {html.escape(step)}")
        lines.append("")

    if curation.checklist:
        lines.append("🎒 <b>출발·시작 전 준비물 체크리스트</b>")
        lines.append(" · ".join(f"☑️ {html.escape(c)}" for c in curation.checklist[:4]))
        lines.append("")

    if curation.timeline:
        lines.append("🕒 <b>나홀로 동선 요약</b>")
        for t in curation.timeline[:4]:
            lines.append(
                f"• <code>{html.escape(t.time)}</code> <b>{html.escape(t.spot)}</b> — {html.escape(t.desc)}"
            )
        lines.append("")

    if curation.total_budget_krw > 0:
        lines.append(f"💸 <b>1인 예상 총경비</b>: <b>₩{curation.total_budget_krw:,}</b>")

    if curation.solo_secrets:
        lines.append(f"🤫 <b>1인 시크릿 팁</b>: {html.escape(curation.solo_secrets)}")

    full_html = "\n".join(lines)
    vis_len, html_len = measure_message(full_html)
    if vis_len > MAX_VISIBLE_CHARS or html_len > MAX_HTML_CHARS:
        slim = [
            f"📘 <b>1인 실행 코치 · {curation.emoji} {html.escape(curation.title[:50])}</b>",
            f"🎚 <b>{esc_diff}</b> ｜ 📍 {html.escape(curation.location_name[:30])}",
            TG_DIVIDER,
        ]
        for idx, step in enumerate(curation.how_to_steps[:3]):
            badge = _NUMBER_BADGES[idx] if idx < len(_NUMBER_BADGES) else f"{idx + 1}."
            slim.append(f"{badge} {html.escape(step[:120])}")
        if curation.checklist:
            slim.append("🎒 " + " · ".join(html.escape(c[:30]) for c in curation.checklist[:4]))
        if curation.timeline:
            slim.append("🕒 " + " → ".join(f"{html.escape(t.time)} {html.escape(t.spot[:18])}" for t in curation.timeline[:3]))
        if curation.solo_secrets:
            slim.append(f"🤫 {html.escape(curation.solo_secrets[:140])}")
        full_html = "\n".join(slim)

    # Telegram URL buttons are not HTML, but still enforce the same HTTPS
    # allowlist as model construction.  A malformed legacy object gets no
    # external button rather than becoming an unsafe link.
    rows: list[list[dict[str, str]]] = []
    action_url = str(curation.action_url or "")
    if action_url.startswith("https://"):
        rows.append([tg_url_btn("🔗 상세·1인 예약 안내 바로가기", action_url)])
    # [TG-04] fail-fast: oversize save/done callbacks raise instead of being silently dropped.
    rows.append(
        [
            tg_btn("⭐ 이 코스 찜", f"yolo:log:sav:{curation.id}"),
            tg_btn("✅ 다녀옴 완료", f"yolo:log:done:{curation.id}"),
        ]
    )
    rows.append(
        [
            tg_btn("⭐ 내 보관함", "yolo:view:saved"),
            tg_btn(NAV_BACK, "yolo:view:weekend"),
        ]
    )
    return full_html, {"inline_keyboard": rows}


def render_saved_locker_card(
    user: YoloUserProfile,
    saved_curations: Sequence[YoloCuration],
    done_curations: Sequence[YoloCuration],
    snapshot: Optional[WeatherSnapshot] = None,
) -> tuple[str, dict[str, Any]]:
    """Renders the user's `⭐ 찜` & `✅ 다녀옴 완료` locker (`yolo:view:saved`).
    Enforces [INV-02] weather gate: outdoor items are hidden under severe/UNKNOWN weather."""
    is_severe, _, reason = evaluate_weather_gate(snapshot)
    hidden_outdoor = 0
    if is_severe:
        safe_saved = []
        for c in saved_curations:
            if c.activity_mode == ActivityMode.OUTDOOR:
                hidden_outdoor += 1
            else:
                safe_saved.append(c)
        safe_done = [c for c in done_curations if c.activity_mode != ActivityMode.OUTDOOR]
    else:
        safe_saved = list(saved_curations)
        safe_done = list(done_curations)

    lines: list[str] = [
        "⭐ <b>나홀로 욜로 · 내 찜 &amp; 완료 보관함</b>",
        f"🧩 내 레벨: <b>{html.escape(user.solo_level_label)}</b>"
        + (f" · MBTI: <b>{html.escape(user.mbti)}</b>" if user.mbti else "")
        + f" ｜ 누적 완료: <b>{len(done_curations)}건</b>",
        TG_DIVIDER,
    ]
    if is_severe and hidden_outdoor > 0:
        lines.append(
            f"☔ <i>현재 기상({html.escape(reason)}) 안전 가드로 야외 찜 코스 {hidden_outdoor}건은 일시 숨김 처리되었습니다.</i>"
        )

    guide_buttons: list[list[dict[str, str]]] = []
    lines.append(f"📌 <b>내가 찜한 코스 ({len(safe_saved)}건)</b>")
    if not safe_saved:
        lines.append("• 아직 찜한 코스가 없습니다. 추천 카드에서 [⭐ 찜]을 눌러보세요!")
    else:
        for idx, c in enumerate(safe_saved[:5], start=1):
            lines.append(
                f"{idx}. {c.emoji} <b>{html.escape(c.title)}</b> <code>[Lv.{c.solo_difficulty}]</code>"
            )
            short_title = c.title[:14] + ("…" if len(c.title) > 14 else "")
            guide_buttons.append([tg_btn(f"📘 가이드 · {short_title}", f"yolo:guide:{c.id}")])

    lines.append("")
    lines.append(f"✅ <b>내가 다녀온 완료 코스 ({len(safe_done)}건)</b>")
    if not safe_done:
        lines.append("• 완료한 코스가 없습니다. 다녀온 뒤 [✅ 다녀옴]을 눌러 기록을 쌓아보세요!")
    else:
        for idx, c in enumerate(safe_done[:5], start=1):
            lines.append(f"✔ {c.emoji} {html.escape(c.title)} <code>[Lv.{c.solo_difficulty}]</code>")

    full_html = "\n".join(lines)
    rows = guide_buttons[:4]
    rows.append([tg_btn(NAV_BACK, "yolo:view:weekend")])
    return full_html, {"inline_keyboard": rows}


def build_profile_keyboard(user: YoloUserProfile) -> dict[str, Any]:
    """Builds inline keyboard for Solo Level (1..5) and 16 MBTI types (`<= 64B`)."""
    lvl_rows = tg_fit_rows(
        [tg_btn(f"{'✔' if user.solo_level == lvl else ''}Lv.{lvl}", f"yolo:lvl:{lvl}") for lvl in range(1, 6)],
        cols=5,
    )
    mbti_rows = tg_fit_rows(
        [tg_btn(f"{'✔' if user.mbti == code else ''}{code}", f"yolo:mbti:{code}") for code in VALID_MBTI_TYPES],
        cols=4,
    )

    rows: list[list[dict[str, str]]] = [
        *lvl_rows,
        *mbti_rows,
        [
            tg_btn("🎯 주 성향 변경", "yolo:menu"),
            tg_btn(NAV_BACK, "yolo:view:weekend"),
        ],
    ]
    return {"inline_keyboard": rows}


def render_profile_card(user: YoloUserProfile) -> tuple[str, dict[str, Any]]:
    """Renders the Phase B personality & solo-level tuning card (`yolo:profile`)."""
    arc_txt = f"{user.archetype.emoji} {user.archetype.label}" if user.archetype else "미선택"
    sec_txt = (
        f"{user.secondary_archetype.emoji} {user.secondary_archetype.label}"
        if user.secondary_archetype
        else "자동/미설정"
    )
    mbti_txt = user.mbti or "미설정 (아래에서 1초 선택)"
    energy_txt = (
        "I (완전 독립·무대화 선호)"
        if user.social_energy == "I"
        else ("E (현장감·원데이클래스 선호)" if user.social_energy == "E" else "전체")
    )
    pace_txt = (
        "J (사전 예약·체계적 풀코스)"
        if user.pace_style == "J"
        else ("P (예약 없는 즉흥 출발)" if user.pace_style == "P" else "전체")
    )

    lines = [
        "🧩 <b>나홀로 욜로 · 내 성향 &amp; 혼자 레벨 설정</b>",
        TG_DIVIDER,
        f"• 주 성향: <b>{html.escape(arc_txt)}</b>",
        f"• 보조 성향: <b>{html.escape(sec_txt)}</b>",
        f"• 혼자 레벨: <b>{html.escape(user.solo_level_label)}</b>",
        f"• 나의 MBTI: <b>{html.escape(mbti_txt)}</b>",
        f"• 몰입 스타일: <b>{html.escape(energy_txt)} / {html.escape(pace_txt)}</b>",
        TG_DIVIDER,
        "👇 <i>혼자 레벨(Lv.1~5)과 MBTI를 선택하면 내 성향에 딱 맞는 난이도와 코스가 우선 추천됩니다.</i>",
    ]
    return "\n".join(lines), build_profile_keyboard(user)


# ===========================================================================
# 집콕·OTT 3-slot recommender cards (`yo:*`, all callbacks <= 64B)
# ===========================================================================
OTT_BACK_TO_MORE = "yolo:more"
OTT_STALE_TEXT = "제공 여부 확인 필요"
OTT_SEARCH_LINK_TEXT = "검색 결과 확인"


def _ott_fit(full_html: str, slim_html: str) -> str:
    """[TG-01] Use `slim_html` when `full_html` exceeds the limits; last-resort fixed text."""
    for candidate in (full_html, slim_html):
        vis, raw = measure_message(candidate)
        if vis <= MAX_VISIBLE_CHARS and raw <= MAX_HTML_CHARS:
            return candidate
    return "🎬 <b>집콕·OTT</b>\n추천을 불러왔어요. 아래 버튼으로 확인해 주세요."


def _ott_platform_text(codes: Sequence[str]) -> str:
    from yolo_brief.ott import PLATFORM_LABELS

    names = [PLATFORM_LABELS[c] for c in codes if c in PLATFORM_LABELS]
    return " · ".join(names) if names else "미선택"


def ott_availability_line(
    availability: Any,
    selected_platforms: Sequence[str],
    now: Optional[Any] = None,
) -> str:
    """Fresh -> `📺 <b>넷플릭스</b> (12/05 확인)`; expired/unknown -> "제공 여부 확인 필요" + search link.
    The search link is labelled as a search result, never as an official OTT page."""
    from yolo_brief.models import KST

    if availability is not None and availability.is_fresh(now):
        shown = [p for p in availability.platforms if p in set(selected_platforms)] or list(availability.platforms)
        checked = availability.checked_at_dt
        when = f" <i>({checked.astimezone(KST).strftime('%m/%d')} 확인)</i>" if checked is not None else ""
        return f"📺 <b>{html.escape(_ott_platform_text(shown))}</b>{when}"
    url = str(getattr(availability, "search_url", "") or "")
    if url.startswith("https://") and len(url) <= 500:
        safe = html.escape(url, quote=True)
        return f"📺 {OTT_STALE_TEXT} · <a href=\"{safe}\">{OTT_SEARCH_LINK_TEXT}</a>"
    return f"📺 {OTT_STALE_TEXT}"


def _ott_runtime_text(content: Any) -> str:
    if content.is_series:
        return f"회당 {int(content.runtime_min)}분 · 시리즈"
    return f"{int(content.runtime_min)}분"


def render_ott_platform_card(
    selected: Sequence[str], warn_empty: bool = False
) -> tuple[str, dict[str, Any]]:
    """Step 1: platform multi-select (`yo:p:<code>` toggle, `yo:p:go` next)."""
    from yolo_brief.ott import PLATFORM_CODES, PLATFORM_LABELS

    chosen = [c for c in PLATFORM_CODES if c in set(selected)]
    lines = [
        "🎬 <b>집콕·OTT · 1단계 내 OTT 고르기</b>",
        TG_DIVIDER,
        "구독 중인 OTT를 모두 눌러주세요 (여러 개 선택 가능).",
        f"선택: <b>{html.escape(_ott_platform_text(chosen))}</b>",
    ]
    if warn_empty:
        lines.append("⚠️ <b>OTT를 1개 이상 골라야 다음 단계로 넘어갈 수 있어요.</b>")
    lines.append("ℹ️ <i>고른 OTT 밖의 작품은 절대 섞지 않아요.</i>")
    rows = tg_fit_rows(
        [
            tg_btn(f"✅ {PLATFORM_LABELS[code]}" if code in chosen else PLATFORM_LABELS[code], f"yo:p:{code}")
            for code in PLATFORM_CODES
        ],
        cols=2,
    )
    rows.append([tg_btn("▶ 다음: 인생작 고르기", "yo:p:go")])
    rows.append([tg_btn(NAV_BACK, OTT_BACK_TO_MORE)])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_ott_anchor_card(
    user: YoloUserProfile, anchors: Sequence[Any]
) -> tuple[str, dict[str, Any]]:
    """Step 2: pick one anchor title (`yo:a:<id>`) or skip (`yo:a:skip`)."""
    current = next((a for a in anchors if a.id == user.ott_anchor_id), None)
    lines = [
        "🎬 <b>집콕·OTT · 2단계 인생작 고르기</b>",
        TG_DIVIDER,
        "재밌게 본 작품을 하나 고르면 비슷한 결로 찾아드려요.",
        f"현재 기준작: <b>{html.escape(current.title) if current else '없음'}</b>",
    ]
    # [TG-04] fail-fast: oversize anchor callbacks raise instead of being silently dropped.
    rows = tg_fit_rows([tg_btn(anchor.anchor_label, f"yo:a:{anchor.id}") for anchor in anchors], cols=2)
    rows.append([tg_btn("⏭ 건너뛰기", "yo:a:skip")])
    rows.append([tg_btn(NAV_BACK, "yo:cfg")])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_ott_mood_card(user: YoloUserProfile) -> tuple[str, dict[str, Any]]:
    """Step 3: mood (`yo:m:<code>`) x runtime (`yo:t:<code>`), then `yo:go`."""
    from yolo_brief.ott import MOOD_CODES, MOOD_LABELS, RUNTIME_CODES, RUNTIME_LABELS

    mood = user.ott_mood if user.ott_mood in MOOD_CODES else ""
    runtime = user.ott_runtime if user.ott_runtime in RUNTIME_CODES else "all"
    lines = [
        "🎬 <b>집콕·OTT · 3단계 오늘 기분 · 러닝타임</b>",
        TG_DIVIDER,
        f"기분: <b>{html.escape(MOOD_LABELS.get(mood, '아무거나'))}</b>",
        f"러닝타임: <b>{html.escape(RUNTIME_LABELS[runtime])}</b>",
        "ℹ️ <i>짧게 = 90분 이내 단편(부족하면 120분까지), 시리즈 = 연속물·장편</i>",
    ]
    mood_btns = [
        tg_btn(f"✔{MOOD_LABELS[m]}" if m == mood else MOOD_LABELS[m], f"yo:m:{m}") for m in MOOD_CODES
    ]
    rows = tg_fit_rows(mood_btns, cols=2)
    rows.append(
        [tg_btn(f"✔{RUNTIME_LABELS[r]}" if r == runtime else RUNTIME_LABELS[r], f"yo:t:{r}") for r in RUNTIME_CODES]
    )
    rows.append([tg_btn("🎬 3편 추천 받기", "yo:go")])
    rows.append([tg_btn(NAV_BACK, "yo:p:go")])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_ott_card(
    user: YoloUserProfile,
    rec: Any,
    now: Optional[Any] = None,
    notice: str = "",
) -> tuple[str, dict[str, Any]]:
    """3-slot OTT card ([TG-01] limits, [TG-02] escape, `yo:*` <= 64B)."""
    from yolo_brief.ott import MOOD_LABELS, PICK_LABELS, RUNTIME_LABELS, SHORT_MAX_MIN, SHORT_RELAX_MAX_MIN

    cond = " ｜ ".join(
        [
            html.escape(_ott_platform_text(rec.platforms)),
            html.escape(MOOD_LABELS.get(rec.mood, "기분 무관")),
            "⏱ " + html.escape(RUNTIME_LABELS.get(rec.runtime, "전체")),
        ]
    )
    head = [
        "🎬 <b>집콕·OTT · 오늘 혼자 볼 3편</b>",
        f"📺 {cond}",
    ]
    if rec.anchor is not None:
        head.append(f"🎯 기준작: <b>{html.escape(rec.anchor.title)}</b>")
    if notice:
        head.append(f"✅ {html.escape(notice)}")
    head.append(TG_DIVIDER)

    body: list[str] = []
    slim_body: list[str] = []
    picks = list(rec.picks)[:3]
    if not picks:
        body.append("고른 OTT·러닝타임에 맞는 작품이 아직 없어요.")
        body.append("👉 러닝타임을 <b>전체</b>로 바꾸거나 OTT를 추가해 보세요.")
        slim_body = list(body)
    for idx, pick in enumerate(picks):
        c = pick.content
        badge = _NUMBER_BADGES[idx]
        title = html.escape(c.title)
        genres = html.escape(" · ".join(c.genres[:2]))
        body.append(f"{badge} {html.escape(PICK_LABELS.get(pick.pick_type, ''))} · <b>{title}</b>")
        body.append(f"⏱ {html.escape(_ott_runtime_text(c))} · {genres} · ★{c.rating:.1f}")
        body.append(ott_availability_line(pick.availability, rec.platforms, now))
        if pick.pick_type == "taste" and pick.similar_to:
            body.append(f"🔗 <i>{html.escape(pick.similar_to)}</i>와 비슷한 결")
        if pick.pick_type == "mood" and c.pairing_snack:
            body.append(f"🍿 1인 페어링: {html.escape(c.pairing_snack)}")
        if idx < len(picks) - 1:
            body.append("")
        slim_body.append(f"{badge} <b>{html.escape(c.title[:30])}</b> · {html.escape(_ott_runtime_text(c))}")
        slim_body.append(ott_availability_line(pick.availability, rec.platforms, now))

    tail: list[str] = []
    if getattr(rec, "runtime_relaxed", False):
        tail.append(f"ℹ️ {SHORT_MAX_MIN}분 이내 작품이 부족해 {SHORT_RELAX_MAX_MIN}분까지 넓혔어요.")
    if getattr(rec, "is_partial", False):
        tail.append(f"ℹ️ 조건에 맞는 작품이 {len(picks)}편뿐이에요. 다른 OTT 작품으로 채우지 않았어요.")
    tail.append(TG_DIVIDER)
    if picks:
        tail.append("👍 좋아요 · 👀 이미 봄 · 👎 별로 · 💡 추천 이유")

    full_html = "\n".join(head + body + tail)
    slim_html = "\n".join(head[:2] + [TG_DIVIDER] + slim_body + tail)
    text = _ott_fit(full_html, slim_html)

    rows: list[list[dict[str, str]]] = []
    if picks:
        feedback_rows: list[list[dict[str, str]]] = [[], [], [], []]
        for idx, pick in enumerate(picks, start=1):
            cid = pick.content.id
            cbs = (f"yo:f:{cid}:ok", f"yo:f:{cid}:sn", f"yo:f:{cid}:bd", f"yo:why:{cid}")
            # [TG-04] fail-fast: tg_btn raises on oversize callbacks (never silently skipped).
            feedback_rows[0].append(tg_btn(f"👍 {idx}번", cbs[0]))
            feedback_rows[1].append(tg_btn(f"👀 {idx}번", cbs[1]))
            feedback_rows[2].append(tg_btn(f"👎 {idx}번", cbs[2]))
            feedback_rows[3].append(tg_btn(f"💡 {idx}번", cbs[3]))
        rows.extend(r for r in feedback_rows if r)
        rows.append([tg_btn("🔀 다른 3편", "yo:next"), tg_btn("⚙️ 취향 수정", "yo:cfg")])
    else:
        rows.append([tg_btn("⏱ 전체 길이로", "yo:t:all"), tg_btn("⚙️ 취향 수정", "yo:cfg")])
    rows.append([tg_btn(NAV_BACK, OTT_BACK_TO_MORE)])
    return text, {"inline_keyboard": rows}


def render_ott_dislike_reason_card(content: Any) -> tuple[str, dict[str, Any]]:
    """After `👎`: optional 1-tap reason (`yo:r:<id>:<g|p|m>`)."""
    lines = [
        f"👎 <b>{html.escape(content.title)}</b>",
        "다음부터 비슷한 작품은 덜 보여드릴게요.",
        TG_DIVIDER,
        "어떤 점이 별로였나요? <i>(선택)</i>",
    ]
    cbs = [f"yo:r:{content.id}:{code}" for code in ("g", "p", "m")]
    rows: list[list[dict[str, str]]] = [
        [tg_btn("🎭 장르", cbs[0]), tg_btn("🐢 전개", cbs[1]), tg_btn("🌧️ 분위기", cbs[2])]
    ]
    rows.append([tg_btn("⏭ 건너뛰고 추천 보기", "yo:go")])
    return _ott_fit("\n".join(lines), "👎 반영했어요."), {"inline_keyboard": rows}


def render_ott_why_card(
    content: Any,
    availability: Any,
    anchor: Optional[Any] = None,
    selected_platforms: Sequence[str] = (),
    now: Optional[Any] = None,
) -> tuple[str, dict[str, Any]]:
    """`💡 추천 이유` (`yo:why:<id>`): creators / genres / similar-to-anchor / snack pairing."""
    from yolo_brief.ott import MOOD_LABELS

    creators = " · ".join(content.creators[:3]) or "정보 없음"
    lines = [
        f"💡 <b>추천 이유 · {html.escape(content.title)}</b>",
        f"🎬 연출·제작: <b>{html.escape(creators)}</b>",
        f"🏷 장르: {html.escape(' · '.join(content.genres[:3]))}",
        f"🎚 톤: {html.escape(' · '.join(content.tone_tags[:3]) or '-')}",
        f"🧭 기분: {html.escape(' · '.join(MOOD_LABELS[m] for m in content.moods if m in MOOD_LABELS))}",
        f"⏱ {html.escape(_ott_runtime_text(content))} · ★{content.rating:.1f}",
    ]
    if anchor is not None and anchor.id != content.id:
        shared = [g for g in content.genres if g in anchor.genres]
        shared += [t for t in content.tone_tags if t in anchor.tone_tags]
        shared += [c for c in content.creators if c in anchor.creators]
        if shared:
            lines.append(
                f"🔗 기준작 <b>{html.escape(anchor.title)}</b>과 닮은 점: {html.escape(' · '.join(shared[:4]))}"
            )
        else:
            lines.append(f"🧭 기준작 <b>{html.escape(anchor.title)}</b>과 결이 다른 새로운 발견")
    if content.pairing_snack:
        lines.append(f"🍿 1인 페어링: {html.escape(content.pairing_snack)}")
    if content.solo_note:
        lines.append(f"🧍 {html.escape(content.solo_note)}")
    lines.append(TG_DIVIDER)
    lines.append(ott_availability_line(availability, selected_platforms, now))
    slim = "\n".join(
        [
            f"💡 <b>추천 이유 · {html.escape(content.title[:30])}</b>",
            ott_availability_line(availability, selected_platforms, now),
        ]
    )
    cbs = (f"yo:f:{content.id}:ok", f"yo:f:{content.id}:sn", f"yo:f:{content.id}:bd")
    rows: list[list[dict[str, str]]] = [
        [tg_btn("👍 좋아요", cbs[0]), tg_btn("👀 봤어요", cbs[1]), tg_btn("👎 별로", cbs[2])]
    ]
    rows.append([tg_btn(NAV_BACK, "yo:go")])
    return _ott_fit("\n".join(lines), slim), {"inline_keyboard": rows}
