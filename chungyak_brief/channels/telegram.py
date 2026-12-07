"""Telegram channel + fixed slim templates for chungyak_bot.

- [TG-01] visible <= 1,800 chars / HTML <= 3,500 chars; multi-notice bundles are split per notice block
  (never trimmed mid-block) by `split_blocks`.
- [TG-02] every dynamic string is `html.escape()`d; only <b>, <i>, <code>, <a href> tags are emitted.
- [TG-04] `answer_callback` goes through `answer_callback_once` (one ACK per callback id).
- [TG-06] dry-run / token-less mode records calls in `call_log` and never touches the network.
Token lookup: APTAPP_TELEGRAM_BOT_TOKEN -> CHUNGYAK_TELEGRAM_BOT_TOKEN -> TELEGRAM_BOT_TOKEN (never logged).
"""
from __future__ import annotations

from datetime import date
import html
import json
import logging
import os
import re
from typing import Any, Optional
import urllib.error
import urllib.request

from chungyak_brief.models import ChungyakNotice, EligibilityResult, StrategyState, decimal_text
from market_brief.channels.http_keepalive import answer_callback_once, open_request

try:  # shared 360px divider ([TG-03]); fallback keeps this channel importable in isolation
    from market_brief.channels.tg_ui_style import TG_DIVIDER
except ImportError:  # pragma: no cover
    TG_DIVIDER = "──────────────"

logger = logging.getLogger(__name__)

MAX_VISIBLE_CHARS = 1800
MAX_HTML_CHARS = 3500
MAX_CALLBACK_BYTES = 64
TOKEN_ENV_ORDER: tuple[str, ...] = (
    "APTAPP_TELEGRAM_BOT_TOKEN",
    "CHUNGYAK_TELEGRAM_BOT_TOKEN",
    "TELEGRAM_BOT_TOKEN",
)
CHAT_ID_ENV = "APTAPP_TELEGRAM_CHAT_ID"

_TAG_RE = re.compile(r"<[^>]+>")


def resolve_bot_token(environ: Optional[dict[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    for name in TOKEN_ENV_ORDER:
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def resolve_default_chat_id(environ: Optional[dict[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return str(env.get(CHAT_ID_ENV) or "").strip()


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def measure_message(html_text: str) -> tuple[int, int]:
    """(visible chars without tags, raw HTML length)."""
    visible = html.unescape(_TAG_RE.sub("", html_text))
    return len(visible), len(html_text)


def within_limits(html_text: str) -> bool:
    v, h = measure_message(html_text)
    return v <= MAX_VISIBLE_CHARS and h <= MAX_HTML_CHARS


def callback_ok(data: str) -> bool:
    try:
        raw = data.encode("ascii")
    except UnicodeEncodeError:
        return False
    return 0 < len(raw) <= MAX_CALLBACK_BYTES


def _clip(text: Any, limit: int) -> str:
    s = "" if text is None else str(text).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _md(d: Optional[date]) -> str:
    return d.strftime("%m.%d") if d else "미정"


MAX_LINK_URL_CHARS = 200


def _safe_link(url: str) -> Optional[str]:
    """https-only; over-long URLs (> MAX_LINK_URL_CHARS) are omitted rather than cut (a cut URL is broken)."""
    u = (url or "").strip()
    if not u.lower().startswith("https://") or len(u) > MAX_LINK_URL_CHARS:
        return None
    return u


DEADLINE_SOON_DAYS = 3


def deadline_tag(notice: ChungyakNotice, today: Optional[date]) -> str:
    """접수 마감 임박 배지: 당일 `🔥 오늘마감`, 1~3일 전 `⏰ D-n`. today/마감일 미상·지난 마감 -> ''."""
    if today is None or notice.receipt_end is None:
        return ""
    days = (notice.receipt_end - today).days
    if days == 0:
        return "🔥 오늘마감"
    if 0 < days <= DEADLINE_SOON_DAYS:
        return f"⏰ D-{days}"
    return ""


def feature_badges(notice: ChungyakNotice) -> list[str]:
    """`🔒 규제` (is_regulated is True only; None=unknown 은 표시 안 함) / `🏗 YYYY.MM 입주` (escaped)."""
    badges: list[str] = []
    if notice.is_regulated is True:
        badges.append("🔒 규제")
    if notice.move_in_ym:
        badges.append(f"🏗 {esc(_clip(notice.move_in_ym, 10))} 입주")
    return badges


def _compose_notice_block(
    notice: ChungyakNotice,
    result: Optional[EligibilityResult],
    amended: bool,
    *,
    with_cmpet: bool = True,
    with_money: bool = True,
    with_link: bool = True,
    with_badges: bool = True,
    reason_clip: int = 28,
    unknown_clip: int = 16,
    today: Optional[date] = None,
) -> str:
    tag = " · ✏️ 정정" if (amended or notice.revision > 1) else ""
    lines = [f"🏢 <b>{esc(_clip(notice.house_name, 40))}</b> <i>{esc(notice.notice_type.label)}</i>{tag}"]
    loc = " ".join(x for x in (notice.region_sido, notice.region_sigungu) if x) or "지역 미상"
    hh = f" · <b>{esc(notice.supply_households)}</b>세대" if notice.supply_households else ""
    lines.append(f"📍 {esc(_clip(loc, 24))}{hh}")
    urgency = deadline_tag(notice, today)
    lines.append(
        f"🗓 접수 <b>{_md(notice.receipt_start)}~{_md(notice.receipt_end)}</b> · 발표 {_md(notice.winner_date)}"
        + (f" · <b>{urgency}</b>" if urgency else "")
    )
    badges = feature_badges(notice) if with_badges else []
    if badges:
        lines.append(" · ".join(badges))
    if with_money:
        price = decimal_text(notice.min_price_eok)
        area = decimal_text(notice.min_area_m2)
        money = []
        if price:
            money.append(f"최저 <b>{esc(price)}억</b>")
        if area:
            money.append(f"{esc(area)}㎡~")
        if money:
            lines.append("💰 " + " · ".join(money))
    if with_cmpet and notice.cmpet_summary:
        lines.append(f"📊 경쟁률 <b>{esc(_clip(notice.cmpet_summary, 28))}</b>")
    if result is not None:
        why = " · ".join(_clip(r, reason_clip) for r in result.reasons[:2])
        lines.append(f"{esc(result.status.badge)}" + (f" · {esc(why)}" if why else ""))
        strategy = result.strategy
        if strategy is not None and strategy.state != StrategyState.NOT_APPLICABLE:
            hint = " · <i>확인 필요</i>" if strategy.state == StrategyState.POSSIBLE else ""
            lines.append(f"🎯 추천 <b>{esc(_clip(strategy.label, 28))}</b>{hint}")
        if result.unknowns:
            lines.append("❔ 미확인: " + esc(", ".join(_clip(u, unknown_clip) for u in result.unknowns[:3])))
    link = _safe_link(notice.homepage_url) if with_link else None
    if link:
        lines.append(f'🔗 <a href="{esc(link)}">청약홈 공고 보기</a>')
    return "\n".join(lines)


def _plain_compact(block: str, limit: int = 300) -> str:
    """Last-resort compaction: tag-free, escaped, clipped text (always within [TG-01])."""
    visible = html.unescape(_TAG_RE.sub("", block))
    return esc(_clip(visible, limit))


def _compose_compact_block(
    notice: ChungyakNotice,
    result: Optional[EligibilityResult],
    amended: bool,
    *,
    with_money: bool = True,
    with_cmpet: bool = True,
    with_link: bool = True,
    with_badges: bool = True,
    today: Optional[date] = None,
) -> str:
    """3-line slim card: 1) 단지명·유형·마감임박 2) 지역·접수기간·가격·경쟁률 3) 배지·규제·입주·추천전략·공고 링크."""
    tag = " · ✏️ 정정" if (amended or notice.revision > 1) else ""
    urgency = deadline_tag(notice, today)
    if urgency:
        tag += f" · <b>{urgency}</b>"
    line1 = f"🏢 <b>{esc(_clip(notice.house_name, 30))}</b> <i>{esc(notice.notice_type.label)}</i>{tag}"
    loc = " ".join(x for x in (notice.region_sido, notice.region_sigungu) if x) or "지역 미상"
    line2 = f"📍 {esc(_clip(loc, 14))} · 🗓 {_md(notice.receipt_start)}~{_md(notice.receipt_end)}"
    price = decimal_text(notice.min_price_eok) if with_money else ""
    if price:
        line2 += f" · 💰 <b>{esc(_clip(price, 12))}억</b>"
    if with_cmpet and notice.cmpet_summary:
        line2 += f" · 📊 <b>{esc(_clip(notice.cmpet_summary, 20))}</b>"
    parts: list[str] = []
    if result is not None:
        parts.append(esc(result.status.badge))
        strategy = result.strategy
        if strategy is not None and strategy.state != StrategyState.NOT_APPLICABLE:
            parts.append(f"🎯 <b>{esc(_clip(strategy.label, 16))}</b>")
    if with_badges:
        parts.extend(feature_badges(notice))
    link = _safe_link(notice.homepage_url) if with_link else None
    if link:
        parts.append(f'<a href="{esc(link)}">공고</a>')
    lines = [line1, line2]
    if parts:
        lines.append(" · ".join(parts))
    return "\n".join(lines)


def render_notice_block(
    notice: ChungyakNotice,
    result: Optional[EligibilityResult] = None,
    *,
    amended: bool = False,
    compact: bool = False,
    today: Optional[date] = None,
) -> str:
    """Fixed per-notice block. [TG-01] single-block guarantee: the result ALWAYS satisfies `within_limits()`;
    optional parts are dropped in order (경쟁률 -> 규제/입주 배지 -> 가격/면적 -> 링크 -> 사유 축약).

    `compact=True`  -> 3-line slim card (목록 페이지 / 2건 이상 묶음 알림).
    `compact=False` -> full detail (1건씩 크게 보기 `cy:card:<i>` / 단건 알림).
    `today` (KST date) enables the 마감 임박 배지 (`🔥 오늘마감` / `⏰ D-n`); None keeps the legacy output."""
    if compact:
        compact_steps: tuple[dict[str, Any], ...] = (
            {},
            {"with_cmpet": False},
            {"with_cmpet": False, "with_badges": False},
            {"with_cmpet": False, "with_badges": False, "with_money": False},
            {"with_cmpet": False, "with_badges": False, "with_money": False, "with_link": False},
        )
        slim = ""
        for opts in compact_steps:
            slim = _compose_compact_block(notice, result, amended, today=today, **opts)
            if within_limits(slim):
                return slim
        return _plain_compact(slim)
    off = {"with_cmpet": False, "with_badges": False}
    steps: tuple[dict[str, Any], ...] = (
        {},
        {"with_cmpet": False},
        dict(off),
        {**off, "with_money": False},
        {**off, "with_money": False, "with_link": False},
        {**off, "with_money": False, "with_link": False, "reason_clip": 12, "unknown_clip": 8},
    )
    block = ""
    for opts in steps:
        block = _compose_notice_block(notice, result, amended, today=today, **opts)
        if within_limits(block):
            return block
    return _plain_compact(block)


def split_blocks(
    header: str,
    blocks: list[str],
    footer: str = "",
    *,
    max_visible: int = MAX_VISIBLE_CHARS,
    max_html: int = MAX_HTML_CHARS,
) -> list[tuple[str, list[int]]]:
    """Packs blocks into messages under [TG-01] limits. Returns [(html, [block indexes])].
    Blocks are never cut between messages; every block index appears in exactly one message. A single block
    that cannot fit even alone is compacted (trailing whole lines dropped, then tag-free clipped text) instead
    of ever producing an oversized message."""
    sep = "\n\n"
    block_sep = f"\n{TG_DIVIDER}\n"  # cards are visually separated by the shared 360px divider
    out: list[tuple[str, list[int]]] = []
    cur: list[int] = []
    blocks = list(blocks)

    def compose(idxs: list[int], part: int) -> str:
        head = header if part == 0 else f"{header} <i>(이어서)</i>"
        body = block_sep.join(blocks[i] for i in idxs)
        return sep.join(x for x in (head, body, footer) if x)

    def fits(text: str) -> bool:
        v, h = measure_message(text)
        return v <= max_visible and h <= max_html

    for i, block in enumerate(blocks):
        if fits(compose([i], 1)):
            continue
        lines = block.split("\n")
        while len(lines) > 1:
            lines.pop()
            blocks[i] = "\n".join(lines)
            if fits(compose([i], 1)):
                break
        if not fits(compose([i], 1)):
            blocks[i] = _plain_compact(block, 120)

    for i in range(len(blocks)):
        trial = cur + [i]
        text = compose(trial, len(out))
        v, h = measure_message(text)
        if (v > max_visible or h > max_html) and cur:
            out.append((compose(cur, len(out)), cur))
            cur = [i]
        else:
            cur = trial
    if cur:
        out.append((compose(cur, len(out)), cur))
    return out


# ---------------------------------------------------------------------------------------------------------
# V2: 실거래가 요약 (`cy:mk:<idx>`) / LH 관련 공고 (`cy:lh:<idx>`). Summary only (counts · medians · 기준일);
# raw trade lists / XML stay out of Telegram. STALE is labelled "캐시 자료", never "최신".
# ---------------------------------------------------------------------------------------------------------
_RATIO_REASON_LABELS = {
    "AREA_NOT_MATCHED": "면적 기준 불일치",
    "INSUFFICIENT_SAMPLE": "표본 부족",
    "NO_DATA": "거래 없음",
    "UNAVAILABLE": "자료 없음",
}
_AREA_MATCH_LABELS = {
    "MATCHED": "전용 {lo}~{hi}㎡ (±5㎡) 기준",
    "UNFILTERED_MISSING_NOTICE_AREA": "공고 면적 미상 · 지역 전체(면적 무관)",
    "UNKNOWN": "면적 기준 미확인 · 지역 전체(면적 무관)",
    "INCOMPATIBLE_BASIS": "공급면적 공고 · 전용면적 통계 미산출",
}


def _count(value: Optional[int]) -> str:
    return "-" if value is None else str(int(value))


def render_market_block(house_name: str, stats: Any, *, region_label: str = "") -> str:
    """[TG-01] single block, always within limits; every dynamic string escaped."""
    from chungyak_brief.market_data import format_manwon, freshness_label

    lines = [f"📈 <b>{esc(_clip(house_name, 30))}</b> 실거래 요약"]
    where = region_label or (stats.lawd_cd or "")
    lines.append(f"📍 {esc(_clip(where, 24))} · 최근 {esc(stats.window_months)}개월")
    if stats.freshness == "UNAVAILABLE":
        reason = _clip(stats.stale_reason or "자료 없음", 30)
        lines.append(f"⚠️ 실거래 자료를 불러오지 못했어요 <i>({esc(reason)})</i>")
        return "\n".join(lines)
    if stats.area_match_status == "INCOMPATIBLE_BASIS":
        lines.append("📐 " + esc(_AREA_MATCH_LABELS["INCOMPATIBLE_BASIS"]))
        lines.append(f"🗓 {esc(freshness_label(stats))}")
        return "\n".join(lines)
    trade = format_manwon(stats.trade_median_manwon)
    span = ""
    if stats.trade_min_manwon is not None and stats.trade_max_manwon is not None:
        span = f" ({esc(format_manwon(stats.trade_min_manwon))}~{esc(format_manwon(stats.trade_max_manwon))})"
    lines.append(f"🏷 매매 {_count(stats.trade_count)}건" + (f" · 중앙 <b>{esc(trade)}</b>{span}" if trade else ""))
    jeonse = format_manwon(stats.jeonse_median_manwon)
    lines.append(f"🔑 전세 {_count(stats.jeonse_count)}건" + (f" · 중앙 <b>{esc(jeonse)}</b>" if jeonse else ""))
    if stats.wolse_count:
        lines.append(
            f"💸 월세 {_count(stats.wolse_count)}건 · 보증금 {esc(format_manwon(stats.wolse_deposit_median_manwon))}"
            f" / 월 {esc(format_manwon(stats.wolse_rent_median_manwon))}"
        )
    if stats.ratio_status == "COMPUTED" and stats.jeonse_ratio_pct is not None:
        lines.append(f"📊 전세가율 <b>{esc(decimal_text(stats.jeonse_ratio_pct))}%</b>")
    else:
        lines.append(f"📊 전세가율 미산출 <i>({esc(_RATIO_REASON_LABELS.get(stats.ratio_status, '자료 없음'))})</i>")
    area_tpl = _AREA_MATCH_LABELS.get(stats.area_match_status, _AREA_MATCH_LABELS["UNKNOWN"])
    lo = decimal_text(stats.area_min_m2 if stats.area_min_m2 is not None else stats.area_max_m2) or "?"
    hi = decimal_text(stats.area_max_m2 if stats.area_max_m2 is not None else stats.area_min_m2) or "?"
    lines.append("📐 " + esc(area_tpl.format(lo=lo, hi=hi)))
    lines.append(f"🗓 {esc(freshness_label(stats))}")
    block = "\n".join(lines)
    return block if within_limits(block) else _plain_compact(block, 600)


def render_lh_sources_block(house_name: str, sources: list[dict[str, Any]], *, max_items: int = 5) -> str:
    """LH 관련 공고 (canonical project 로 묶인 원천). program_type label preserved; https links only."""
    from chungyak_brief.lh_collector import PROGRAM_TYPE_LABELS

    lines = [f"🏛 <b>{esc(_clip(house_name, 30))}</b> LH 관련 공고 {len(sources)}건"]
    for src in sources[:max_items]:
        label = PROGRAM_TYPE_LABELS.get(str(src.get("program_type") or ""), "기타")
        end = str(src.get("receipt_end") or "")
        end_txt = end[5:].replace("-", ".") if len(end) >= 10 else "미정"
        status = _clip(src.get("status_text") or "", 10)
        lines.append(
            f"• <b>{esc(label)}</b> {esc(_clip(src.get('title') or '', 36))}"
            + (f" · {esc(status)}" if status else "") + f" · 마감 {esc(end_txt)}"
        )
        link = _safe_link(str(src.get("detail_url") or ""))
        if link:
            lines.append(f'  🔗 <a href="{esc(link)}">LH 청약센터 공고</a>')
    if len(sources) > max_items:
        lines.append(f"<i>외 {len(sources) - max_items}건</i>")
    lines.append("<i>ℹ️ LH 공고는 조회 전용이며 알림은 별도 활성화 전까지 발송되지 않아요.</i>")
    block = "\n".join(lines)
    return block if within_limits(block) else _plain_compact(block, 600)


class ChungyakTelegramChannel:
    def __init__(
        self,
        token: Optional[str] = None,
        dry_run: bool = False,
        timeout: float = 10.0,
        opener: Optional[Any] = None,
    ) -> None:
        self.token = (token if token is not None else resolve_bot_token()).strip()
        self.dry_run = bool(dry_run) or not self.token
        self.timeout = timeout
        self._opener = opener
        self.call_log: list[tuple[str, dict[str, Any]]] = []
        self._dry_msg_id = 1000

    def _api_call(self, method: str, payload: dict[str, Any], timeout: Optional[float] = None) -> dict[str, Any]:
        self.call_log.append((method, dict(payload)))
        if self.dry_run:
            self._dry_msg_id += 1
            return {"ok": True, "result": {"message_id": self._dry_msg_id, "dry_run": True}}
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with open_request(req, timeout or self.timeout, opener=self._opener) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise RuntimeError(f"Telegram HTTP {exc.code}: {err_body[:300]}") from exc
        if not body.get("ok", False):
            raise RuntimeError(f"Telegram API error: {str(body.get('description') or '')[:300]}")
        return body

    def answer_callback(self, callback_query_id: str, text: Optional[str] = None) -> bool:
        payload: dict[str, Any] = {"callback_query_id": str(callback_query_id)}
        if text:
            payload["text"] = text[:180]

        def _send() -> bool:
            try:
                self._api_call("answerCallbackQuery", payload)
                return True
            except Exception as exc:
                logger.warning("answerCallbackQuery non-fatal error: %s", type(exc).__name__)
                return False

        return bool(answer_callback_once(callback_query_id, _send))

    def send_message(self, chat_id: str, text: str, reply_markup: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._api_call("sendMessage", payload)

    def safe_edit_or_send(
        self,
        chat_id: str,
        message_id: Optional[int],
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if message_id is not None:
            payload: dict[str, Any] = {
                "chat_id": str(chat_id),
                "message_id": int(message_id),
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            try:
                return self._api_call("editMessageText", payload)
            except Exception as exc:
                low = str(exc).lower()
                if "message is not modified" in low:
                    return {"ok": True, "not_modified": True}
                if "timed out" in low or "timeout" in low:
                    raise
                logger.info("editMessageText failed, falling back to sendMessage")
        return self.send_message(chat_id, text, reply_markup=reply_markup)

    def get_updates(self, offset: Optional[int] = None, timeout: int = 20) -> list[dict[str, Any]]:
        if self.dry_run:
            return []
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        res = self._api_call("getUpdates", payload, timeout=float(timeout) + 10.0)
        return list(res.get("result", []))
