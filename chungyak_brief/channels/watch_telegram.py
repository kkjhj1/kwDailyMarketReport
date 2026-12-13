"""주거 통합 레이더 Telegram sub-tab (`/radar`, `/레이더`, callbacks `cy:wr:*`).

- Callbacks (ASCII, <= 64 bytes): `cy:wr:home`, `cy:wr:list`, `cy:wr:r:<b36 rule_id>`, `cy:wr:e:<b36 event_id>`,
  2-step switch-off `cy:wr:x:<b36>` (confirm) -> `cy:wr:xo:<b36>`. ids are strict base36 (1..8 chars).
- Every rule / event lookup is ownership-checked in the DB by chat_id (a forged id shows "찾을 수 없어요").
- [TG-01] visible <= 1,800 / HTML <= 3,500 (body lines are dropped, never cut mid-tag). [TG-02] every dynamic value
  is `esc()`d. Links are HTTPS only (`_safe_link`). [TG-04] the ACK is sent by `ChungyakInteractiveBot` first.
- LH: V1 does not watch LH 공공분양·임대 — only an explanatory `PARTIAL_UNKNOWN` note (no auto alert).
- UI only: this module never fetches market data and never sends on its own (dispatch = `WatchRadar.dispatch`).
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import re
from typing import Any, Callable, Optional

from chungyak_brief.channels.telegram import _clip, _safe_link, callback_ok, esc, within_limits
from chungyak_brief.market_data import format_manwon
from chungyak_brief.models import decimal_text, to_decimal
from chungyak_brief.watch_radar import (
    DAILY_QUOTA,
    DEFAULT_AREA_TOLERANCE_M2,
    EVENT_TYPE_LABELS,
    MAX_RULES_PER_CHAT,
    WatchRadar,
    WatchRuleError,
    to_kst,
    utc_now,
)

COMMANDS_RADAR: tuple[str, ...] = ("/radar", "/레이더")
RTMS_PUBLIC_URL = "https://rt.molit.go.kr/"
LH_NOTE = ("ℹ️ LH 공공분양·임대는 레이더 자동 알림 대상이 아니에요 (<code>PARTIAL_UNKNOWN</code>). "
           "LH 공고는 📋 오늘 공고에서 확인해 주세요.")
EVENT_ICONS = {"NEW_HIGH": "🔺", "SHARP_DROP": "📉", "BUDGET_BELOW": "💰"}
BASELINE_LABELS = {"NEW_HIGH": "직전 최고가", "SHARP_DROP": "과거 중앙값", "BUDGET_BELOW": "내 예산"}
STATE_LABELS = {
    "DETECTED": "08:00 대기", "QUEUED_MORNING": "08:00 대기", "PENDING": "발송 중", "SENT": "발송됨",
    "UNKNOWN": "결과 불명", "FAILED": "발송 실패", "WINDOW_MISSED": "시간대 지남", "SUPPRESSED_QUOTA": "일일 한도 초과",
    "SUPPRESSED_REVOKED": "거래 해제", "SUPPRESSED_RULE": "감시 변경·해제",
}
USAGE = (
    "📝 <b>감시 등록</b>: <code>/radar add 시군구코드 전용㎡ 예산(억) [단지코드]</code>\n"
    "• 지역: <code>/radar add 11680 84 9.5</code> → 예산 이하 거래\n"
    "• 단지: <code>/radar add 11680 84 12 11680-1234</code> → 신고가·급락·예산 이하\n"
    "  └ 예산 없이 단지만: 예산 자리에 <code>-</code> · 면적 무관: 면적 자리에 <code>-</code>"
)
FORMAT_ERROR = "⚠️ 형식을 확인해 주세요."

_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"
_B36_RE = re.compile(r"^[0-9a-z]{1,8}$")
_LAWD_RE = re.compile(r"^\d{5}$")
_AREA_RE = re.compile(r"^(\d{2,3}(?:\.\d{1,2})?)(?:㎡|m2|m²)?$")
_BUDGET_EOK_RE = re.compile(r"^(\d{1,4}(?:\.\d{1,2})?)억?$")
_BUDGET_MAN_RE = re.compile(r"^([\d,]{1,9})만(?:원)?$")
_APT_SEQ_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z\-]{2,29}$")


# ================================================================================================ helpers
def b36(value: int) -> str:
    n = int(value)
    if n < 0:
        raise ValueError("negative id")
    out = ""
    while True:
        n, r = divmod(n, 36)
        out = _B36[r] + out
        if n == 0:
            return out


def parse_b36(text: Any) -> Optional[int]:
    """Strict: ASCII [0-9a-z], 1..8 chars. Anything else -> None (callback args are never trusted)."""
    s = str(text or "")
    return int(s, 36) if _B36_RE.match(s) else None


def _btn(text: str, data: str) -> dict[str, str]:
    if not callback_ok(data):
        raise ValueError(f"callback too long / non-ascii: {data!r}")
    return {"text": text, "callback_data": data}


def cb_rule(rule_id: int) -> str:
    return f"cy:wr:r:{b36(rule_id)}"


def cb_event(event_id: int) -> str:
    return f"cy:wr:e:{b36(event_id)}"


def _fit(text: str) -> str:
    """Drop body lines (keeping the first and last) until within [TG-01] limits."""
    if within_limits(text):
        return text
    lines = text.split("\n")
    while len(lines) > 2 and not within_limits("\n".join(lines)):
        lines.pop(-2)
    out = "\n".join(lines)
    return out if within_limits(out) else esc(_clip(re.sub(r"<[^>]+>", "", lines[0]), 200))


def _money(value: Any) -> str:
    dec = to_decimal(value)
    return format_manwon(dec) if dec is not None else "-"


def _signed_pct(value: Any) -> str:
    dec = to_decimal(value)
    if dec is None:
        return ""
    return f"{'+' if dec > 0 else ''}{decimal_text(dec) or '0'}%"


def rule_title(rule: dict[str, Any]) -> str:
    """Plain (unescaped) one-line rule label."""
    if rule.get("target_kind") == "APT":
        return f"🏢 {_clip(rule.get('apt_name') or rule.get('apt_seq') or '단지', 24)}"
    return f"🗺 시군구 {rule.get('lawd_cd')}"


def rule_conditions(rule: dict[str, Any]) -> str:
    """Plain (unescaped) condition summary."""
    lo, hi = to_decimal(rule.get("area_min_m2")), to_decimal(rule.get("area_max_m2"))
    tol = to_decimal(rule.get("area_tolerance_m2"))
    tol = DEFAULT_AREA_TOLERANCE_M2 if tol is None else tol
    if lo is None and hi is None:
        area = "전체 면적"
    elif lo is None or hi is None or lo == hi:
        area = f"전용 {decimal_text(lo if lo is not None else hi)}㎡±{decimal_text(tol)}"
    else:
        area = f"전용 {decimal_text(lo)}~{decimal_text(hi)}㎡"
    kinds = []
    if int(rule.get("notify_budget") or 0):
        kinds.append(f"예산 {_money(rule.get('budget_manwon'))} 이하")
    if int(rule.get("notify_new_high") or 0):
        kinds.append("신고가")
    if int(rule.get("notify_sharp_drop") or 0):
        kinds.append("급락")
    return f"{area} · {', '.join(kinds) or '알림 없음'}"


def _not_found() -> tuple[str, dict[str, Any]]:
    return ("⚠️ 해당 항목을 찾을 수 없어요. (삭제되었거나 다른 사용자의 항목)",
            {"inline_keyboard": [[_btn("📋 내 감시 목록", "cy:wr:list")], [_btn("📡 레이더 홈", "cy:wr:home")]]})


# ================================================================================================ event card
def render_event_body(ev: dict[str, Any]) -> list[str]:
    etype = str(ev.get("event_type"))
    label = EVENT_TYPE_LABELS.get(etype, etype)
    floor = f" · {esc(_clip(ev.get('floor'), 4))}층" if ev.get("floor") else ""
    area = decimal_text(to_decimal(ev.get("area_m2"))) or "-"
    lines = [
        f"📡 <b>주거 통합 레이더</b> · {EVENT_ICONS.get(etype, '📡')} <b>{esc(label)}</b>",
        f"🏢 <b>{esc(_clip(ev.get('apt_name') or ev.get('rule_apt_name') or '-', 30))}</b>"
        f" · {esc(_clip(ev.get('umd_name') or '', 12))} · 전용 {esc(area)}㎡{floor}",
        f"🗓 거래일 {esc(str(ev.get('deal_date') or '-').replace('-', '.'))} · 💵 <b>{esc(_money(ev.get('metric_value')))}</b>",
    ]
    pct = _signed_pct(ev.get("delta_pct"))
    sample = f" · 표본 {esc(ev.get('sample_count'))}건" if etype != "BUDGET_BELOW" and ev.get("sample_count") else ""
    lines.append(f"📊 {esc(BASELINE_LABELS.get(etype, '기준'))} {esc(_money(ev.get('baseline_value')))}"
                 + (f" ({esc(pct)})" if pct else "") + sample)
    as_of = str(ev.get("source_as_of_kst") or "-").replace("-", ".")
    lines.append(f"✅ 실거래 기준일 {esc(as_of)} (FRESH 수집분)")
    if str(ev.get("observation_status") or "ACTIVE") != "ACTIVE":
        lines.append("⚠️ 이 거래는 이후 <b>해제 신고</b>되었어요.")
    link = _safe_link(RTMS_PUBLIC_URL)
    if link:
        lines.append(f'🔗 <a href="{esc(link)}">국토부 실거래가 공개시스템</a>')
    lines.append("ℹ️ 신고 기준 자료로 해제·정정될 수 있어요. 투자 판단의 근거가 아닙니다.")
    return lines


def render_event_push(ev: dict[str, Any], rule: Optional[dict[str, Any]] = None) -> tuple[str, dict[str, Any]]:
    """Dispatcher card (one event = one message). `rule` (optional) adds the watch label."""
    lines = render_event_body(ev)
    if rule:
        lines.insert(1, f"🎯 {esc(rule_title(rule))} · {esc(rule_conditions(rule))}")
    kb = [[_btn("🔎 자세히", cb_event(int(ev["event_id"]))), _btn("📋 내 감시", "cy:wr:list")]]
    return _fit("\n".join(lines)), {"inline_keyboard": kb}


# ================================================================================================ UI
class WatchRadarUI:
    """`/radar` command + `cy:wr:*` callback views on a `WatchRadar` (ownership checked per chat)."""

    def __init__(self, radar: WatchRadar, now_provider: Optional[Callable[[], datetime]] = None) -> None:
        self.radar = radar
        self.now_provider = now_provider or utc_now

    def _now(self) -> datetime:
        return self.now_provider()

    # ------------------------------------------------------------------ views
    def render_home(self, chat_id: str, notice: str = "") -> tuple[str, dict[str, Any]]:
        rules = self.radar.list_rules(chat_id)
        used = self.radar.quota_used(chat_id, to_kst(self._now()).date().isoformat())
        as_of = self.radar.latest_fresh_as_of()
        lines = ([notice, ""] if notice else []) + [
            "📡 <b>주거 통합 레이더</b> · 관심 단지·지역 매매 실거래 감시",
            f"🎯 내 감시 <b>{len(rules)}</b>/{MAX_RULES_PER_CHAT}개 · 오늘 알림 <b>{used}</b>/{DAILY_QUOTA}건",
            f"🗓 실거래 기준일 <b>{esc(as_of.replace('-', '.')) if as_of else '수집 전'}</b> (FRESH 수집분만 판정)",
            "⏰ 알림은 매일 <b>08:00</b>에 모아서 보내요 (하루 최대 3건, 등록 이후 새 신고 거래만).",
            LH_NOTE,
            "",
            USAGE,
        ]
        kb = [[_btn("📋 내 감시 목록", "cy:wr:list")], [_btn("🏠 청약 구독 홈", "cy:home")]]
        return _fit("\n".join(lines)), {"inline_keyboard": kb}

    def render_list(self, chat_id: str, notice: str = "") -> tuple[str, dict[str, Any]]:
        rules = self.radar.list_rules(chat_id)
        events = self.radar.list_events(chat_id, limit=5)
        lines = ([notice, ""] if notice else []) + ["📋 <b>내 레이더 감시</b>"]
        kb: list[list[dict[str, str]]] = []
        if not rules:
            lines.append("등록된 감시가 없어요. 레이더 홈에서 등록 방법을 확인하세요.")
        for r in rules:
            lines.append(f"{esc(rule_title(r))} · {esc(rule_conditions(r))}")
            kb.append([_btn(_clip(rule_title(r), 14), cb_rule(int(r["rule_id"])))])
        if events:
            lines += ["", "🔔 <b>최근 감지</b>"]
            for e in events:
                etype = str(e["event_type"])
                icon, label = EVENT_ICONS.get(etype, "•"), EVENT_TYPE_LABELS.get(etype, etype)
                lines.append(f"{icon} {esc(_clip(e.get('apt_name') or '-', 16))} {esc(label)} "
                             f"{esc(_money(e.get('metric_value')))} · {esc(STATE_LABELS.get(str(e['state']), e['state']))}")
                kb.append([_btn(f"{icon} {_clip(e.get('apt_name') or '-', 8)} {label}", cb_event(int(e["event_id"])))])
        kb.append([_btn("📡 레이더 홈", "cy:wr:home")])
        return _fit("\n".join(lines)), {"inline_keyboard": kb}

    def render_rule(self, chat_id: str, rule_id: int, notice: str = "") -> tuple[str, dict[str, Any]]:
        rule = self.radar.get_rule(chat_id, rule_id)
        if rule is None:
            return _not_found()
        is_apt = rule["target_kind"] == "APT"
        lines = ([notice, ""] if notice else []) + [
            f"{esc(rule_title(rule))} <i>{'단지' if is_apt else '지역'} 감시</i>",
            f"📍 시군구 <code>{esc(rule['lawd_cd'])}</code>"
            + (f" · 단지코드 <code>{esc(rule['apt_seq'])}</code>" if rule.get("apt_seq") else ""),
            f"🎯 {esc(rule_conditions(rule))}",
            f"📊 비교 기간 최근 {esc(rule['history_months'])}개월 · 규칙 v{esc(rule['rule_version'])}",
            "ℹ️ 등록 이후 새로 신고된 거래만 알려드려요 (과거분 일괄 알림 없음).",
        ]
        if is_apt:
            lines.append("ℹ️ 신고가·급락은 같은 단지·±2㎡ 과거 거래가 5건 이상일 때만 판정해요.")
        else:
            lines.append("ℹ️ 지역 감시는 단지 식별이 없어 <b>예산 이하</b> 알림만 가능해요.")
        kb = [
            [_btn("🔕 감시 끄기", f"cy:wr:x:{b36(int(rule['rule_id']))}")],
            [_btn("📋 목록", "cy:wr:list"), _btn("📡 레이더 홈", "cy:wr:home")],
        ]
        return _fit("\n".join(lines)), {"inline_keyboard": kb}

    def render_event(self, chat_id: str, event_id: int) -> tuple[str, dict[str, Any]]:
        ev = self.radar.get_event(chat_id, event_id)
        if ev is None:
            return _not_found()
        lines = render_event_body(ev)
        lines.insert(1, f"🔔 상태 {esc(STATE_LABELS.get(str(ev['state']), ev['state']))}")
        kb = [[_btn("📋 목록", "cy:wr:list"), _btn("📡 레이더 홈", "cy:wr:home")]]
        return _fit("\n".join(lines)), {"inline_keyboard": kb}

    # ------------------------------------------------------------------ routing
    def handle_callback(self, chat_id: str, parts: list[str]) -> tuple[str, dict[str, Any]]:
        """`parts` = callback data after `cy:wr:` split on ':'. Malformed ids never raise (-> not found / home)."""
        action = parts[0] if parts else "home"
        arg = parts[1] if len(parts) > 1 else ""
        if action == "list":
            return self.render_list(chat_id)
        if action not in ("r", "e", "x", "xo"):
            return self.render_home(chat_id)
        ident = parse_b36(arg)
        if ident is None:
            return _not_found()
        if action == "r":
            return self.render_rule(chat_id, ident)
        if action == "e":
            return self.render_event(chat_id, ident)
        rule = self.radar.get_rule(chat_id, ident)
        if rule is None:
            return _not_found()
        if action == "x":
            return (f"⚠️ <b>{esc(rule_title(rule))}</b> 감시를 끌까요?\n이미 받은 알림 기록은 그대로 남아요.",
                    {"inline_keyboard": [[_btn("✅ 끄기", f"cy:wr:xo:{b36(ident)}"), _btn("↩️ 취소", cb_rule(ident))]]})
        self.radar.deactivate_rule(chat_id, ident, now=self._now())
        return self.render_list(chat_id, notice="🔕 감시를 껐어요. 대기 중이던 알림도 보내지 않아요.")

    def handle_command(self, chat_id: str, text: str) -> tuple[str, dict[str, Any]]:
        tokens = str(text or "").split()[1:]
        sub = tokens[0].lower() if tokens else ""
        if sub in ("list", "목록"):
            return self.render_list(chat_id)
        if sub not in ("add", "등록", "추가"):
            return self.render_home(chat_id)
        try:
            kwargs = parse_add_args(tokens[1:])
        except WatchRuleError as exc:
            return self.render_home(chat_id, notice=f"{FORMAT_ERROR} {esc(str(exc))}")
        try:
            rule = self.radar.create_rule(chat_id, now=self._now(), **kwargs)
        except WatchRuleError as exc:
            return self.render_home(chat_id, notice=f"⚠️ {esc(str(exc))}")
        return self.render_rule(chat_id, int(rule["rule_id"]),
                                notice="✅ <b>감시를 시작했어요.</b> 다음 수집부터 새로 신고된 거래를 확인해요.")


def parse_add_args(tokens: list[str]) -> dict[str, Any]:
    """`/radar add <시군구5> <전용㎡|-> <예산(억)|-> [단지코드]` -> `WatchRadar.create_rule` kwargs.
    Raises WatchRuleError on any malformed token (the caller shows the format help)."""
    if not 3 <= len(tokens) <= 4:
        raise WatchRuleError("입력 개수가 달라요.")
    lawd, area_tok, budget_tok = tokens[0], tokens[1], tokens[2]
    if not _LAWD_RE.match(lawd):
        raise WatchRuleError("시군구 코드는 5자리 숫자예요.")
    out: dict[str, Any] = {"lawd_cd": lawd}
    if area_tok != "-":
        m = _AREA_RE.match(area_tok)
        if not m:
            raise WatchRuleError("전용면적은 숫자(㎡)로 입력해 주세요.")
        out["area_min_m2"] = out["area_max_m2"] = Decimal(m.group(1))
    if budget_tok != "-":
        m = _BUDGET_EOK_RE.match(budget_tok)
        if m:
            out["budget_manwon"] = Decimal(m.group(1)) * Decimal(10000)
        else:
            m = _BUDGET_MAN_RE.match(budget_tok)
            if not m:
                raise WatchRuleError("예산은 억 단위 숫자(예: 9.5)로 입력해 주세요.")
            out["budget_manwon"] = Decimal(m.group(1).replace(",", ""))
    if len(tokens) == 4:
        if not _APT_SEQ_RE.match(tokens[3]):
            raise WatchRuleError("단지 코드 형식이 올바르지 않아요.")
        out["apt_seq"] = tokens[3]
    return out


__all__ = [
    "COMMANDS_RADAR",
    "LH_NOTE",
    "RTMS_PUBLIC_URL",
    "WatchRadarUI",
    "b36",
    "cb_event",
    "cb_rule",
    "parse_add_args",
    "parse_b36",
    "render_event_body",
    "render_event_push",
]
