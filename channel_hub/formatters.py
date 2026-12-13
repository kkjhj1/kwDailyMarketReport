"""Group A channel post formatters (Phase B2). Pure functions: no network, no DB, no fixtures.

Every dynamic string is HTML-escaped (`html.escape`) and every post is kept within
`MAX_VISIBLE_CHARS` (1800) visible characters. Each formatter returns `(text_html, item_context)` where
`item_context["cta_prefix"]` drives the single CTA deep link (`/start <prefix><slug>`, <= 64 chars).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import html
import json
from typing import Any, Iterable, Mapping

from channel_hub.models import MAX_VISIBLE_CHARS
from channel_hub.telegram import truncate_plain, visible_length, visible_text

CTA_PREFIX_BRIEF = "from_ch_brief_"
CTA_PREFIX_TRAVEL = "from_ch_travel_"
CTA_PREFIX_CHUNGYAK = "from_ch_chungyak_"

CTA_LABEL_BRIEF = "📊 시황봇에서 전체 브리핑 보기"
CTA_LABEL_TRAVEL = "✈️ 트래블봇에서 특가 자세히 보기"
CTA_LABEL_CHUNGYAK = "🏠 청약봇에서 자격·일정 확인"

BRIEF_SLOTS = ("am", "pm")
CHUNGYAK_KINDS = ("new", "d1")
D1_EVENTS = ("start", "end")

BRIEF_LABELS: dict[str, str] = {
    "KOSPI": "코스피",
    "KOSDAQ": "코스닥",
    "KOSPI200": "코스피200",
    "SP500": "S&P500",
    "NASDAQ_COMPOSITE": "나스닥",
    "USDKRW": "원/달러",
    "KR3Y": "국고 3년",
    "KR10Y": "국고 10년",
    "US10Y": "미 국채 10년",
    "US2Y": "미 국채 2년",
    "WTI": "WTI 유가",
    "GOLD": "금",
}

_MAX_NAME = 60
_MAX_LINE = 120


def esc(value: Any) -> str:
    """Strict HTML escape of any dynamic value (None -> '')."""
    return html.escape("" if value is None else str(value), quote=True)


def _clip(value: Any, limit: int = _MAX_LINE) -> str:
    """Truncate PLAIN text first, escape afterwards (entities are never split)."""
    return esc(truncate_plain("" if value is None else str(value).strip(), limit))


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        dec = Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def _date_text(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()[:10]


def stable_hash(payload: Any) -> str:
    """Deterministic sha256 over a JSON-normalized payload (never include fetch timestamps)."""
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def fit_post(head: list[str], body: list[str], foot: list[str], *, limit: int = MAX_VISIBLE_CHARS) -> str:
    """Join lines; drop trailing body lines (with a '… 외 N개' marker) until the visible length fits."""
    kept = list(body)
    dropped = 0
    while True:
        lines = head + kept + ([f"… 외 {dropped}개"] if dropped else []) + foot
        text = "\n".join(lines).strip()
        if visible_length(text) <= limit or not kept:
            break
        kept.pop()
        dropped += 1
    if visible_length(text) > limit:
        # Last resort: never exceed the budget (plain fallback, still escaped).
        text = esc(truncate_plain(visible_text(text), limit))
    return text


# ------------------------------------------------------------------------------------------------- brief
def _fmt_value(value: Decimal, unit: str) -> str:
    if unit == "PERCENT_YIELD":
        return f"{value:.3f}%"
    return f"{value:,.2f}"


def _fmt_change(change_pct: Decimal | None, change_bp: Decimal | None) -> str:
    if change_bp is not None:
        arrow = "▲" if change_bp > 0 else ("▼" if change_bp < 0 else "–")
        return f"{arrow}{abs(change_bp):.1f}bp"
    if change_pct is not None:
        arrow = "▲" if change_pct > 0 else ("▼" if change_pct < 0 else "–")
        return f"{arrow}{abs(change_pct):.2f}%"
    return "–"


def normalize_brief_metrics(quotes: Iterable[Any]) -> list[dict[str, Any]]:
    """Normalized, rounded metric rows (used for both rendering and content hashing; no timestamps)."""
    rows: list[dict[str, Any]] = []
    for q in quotes or ():
        symbol = str(_get(q, "symbol", "") or "").strip()
        value = _to_decimal(_get(q, "value"))
        if not symbol or value is None:
            continue
        unit = str(_get(q, "unit", "INDEX") or "INDEX")
        pct = _to_decimal(_get(q, "change_pct"))
        bp = _to_decimal(_get(q, "change_bp"))
        rows.append({
            "symbol": symbol,
            "unit": unit,
            "value": str(value.quantize(Decimal("0.001"))),
            "change_pct": None if pct is None else str(pct.quantize(Decimal("0.01"))),
            "change_bp": None if bp is None else str(bp.quantize(Decimal("0.1"))),
        })
    return rows


def format_brief_channel_post(snapshot: Mapping[str, Any], slot: str = "am") -> tuple[str, dict[str, Any]]:
    """`snapshot = {"date_kst": "YYYY-MM-DD", "quotes": [{symbol, value, unit, change_pct, change_bp}, ...]}`."""
    slot = str(slot or "am").strip().lower()
    if slot not in BRIEF_SLOTS:
        raise ValueError(f"invalid brief slot: {slot!r}")
    date_kst = _date_text(_get(snapshot, "date_kst", ""))
    metrics = normalize_brief_metrics(_get(snapshot, "quotes", []) or [])
    if not metrics:
        raise ValueError("brief snapshot has no metrics")
    title = "🌅 오늘의 모닝 시황" if slot == "am" else "🌇 오늘의 마감 시황"
    head = [f"<b>{esc(title)}</b>", f"🗓 {esc(date_kst)} 기준", ""]
    body: list[str] = []
    for m in metrics:
        label = BRIEF_LABELS.get(m["symbol"], m["symbol"])
        value = _fmt_value(Decimal(m["value"]), m["unit"])
        change = _fmt_change(_to_decimal(m["change_pct"]), _to_decimal(m["change_bp"]))
        body.append(f"• {_clip(label, 30)} <b>{esc(value)}</b> {esc(change)}")
    foot = ["", esc("※ 네이버 금융 실시간 시세 기준 · 투자 판단의 책임은 본인에게 있습니다.")]
    text = fit_post(head, body, foot)
    context = {
        "cta_prefix": CTA_PREFIX_BRIEF,
        "cta_label": CTA_LABEL_BRIEF,
        "kind": "brief",
        "slot": slot,
        "date_kst": date_kst,
        "symbols": [m["symbol"] for m in metrics],
    }
    return text, context


# ------------------------------------------------------------------------------------------------ travel
def travel_route(deal: Any) -> str:
    origin = str(_get(deal, "origin_code", "") or "").strip().upper() or "ICN"
    dest = str(_get(deal, "destination_code", "") or "").strip().upper()
    return f"{origin}-{dest}"


def travel_item_id(deal: Any) -> str:
    return f"{travel_route(deal)}:{_date_text(_get(deal, 'departure_date'))}:{_date_text(_get(deal, 'return_date'))}"


def travel_direct_or_stops(deal: Any) -> str:
    raw = _get(deal, "direct_or_stops", None)
    if raw is None:
        raw = _get(deal, "stops", None)
    return "" if raw is None else str(raw).strip()


def format_travel_channel_post(deal: Any) -> tuple[str, dict[str, Any]]:
    price = int(_get(deal, "price_krw", 0) or 0)
    if price <= 0:
        raise ValueError("travel deal price must be > 0")
    route = travel_route(deal)
    dest_name = _get(deal, "destination_name", "") or _get(deal, "destination_code", "")
    dep = _date_text(_get(deal, "departure_date"))
    ret = _date_text(_get(deal, "return_date"))
    dep_dow = str(_get(deal, "departure_day_of_week", "") or "")
    ret_dow = str(_get(deal, "return_day_of_week", "") or "")
    nights = _get(deal, "nights", None)
    airline = str(_get(deal, "airline", "") or "").strip()
    stops = travel_direct_or_stops(deal)
    baseline = int(_get(deal, "baseline_krw", 0) or 0)

    head = ["<b>✈️ 실시간 항공 특가</b>", ""]
    body = [f"<b>{_clip(dest_name, _MAX_NAME)}</b> ({esc(route.replace('-', '→'))})"]
    dates = f"📅 {dep}{f'({dep_dow})' if dep_dow else ''} ~ {ret}{f'({ret_dow})' if ret_dow else ''}"
    if nights:
        dates += f" · {int(nights)}박"
    body.append(_clip(dates))
    price_line = f"💰 <b>{esc(f'{price:,}원~')}</b>"
    if airline:
        price_line += f" · {_clip(airline, 40)}"
    body.append(price_line)
    if stops:
        body.append(f"🛫 {_clip(stops, 40)}")
    if baseline > price:
        pct = round((1 - price / baseline) * 100)
        body.append(esc(f"📉 평소 대비 약 {pct}% 저렴"))
    foot = ["", esc("🟢 네이버 실시간 관측가 · 결제 단계에서 변동될 수 있습니다.")]
    text = fit_post(head, body, foot)
    context = {
        "cta_prefix": CTA_PREFIX_TRAVEL,
        "cta_label": CTA_LABEL_TRAVEL,
        "kind": "travel",
        "route": route,
        "departure_date": dep,
        "return_date": ret,
        "price_krw": price,
        "airline": airline,
        "direct_or_stops": stops,
    }
    return text, context


# ---------------------------------------------------------------------------------------------- chungyak
def format_chungyak_channel_post(notice: Any, kind: str = "new", *,
                                 d1_event: str = "start") -> tuple[str, dict[str, Any]]:
    kind = str(kind or "new").strip().lower()
    if kind not in CHUNGYAK_KINDS:
        raise ValueError(f"invalid chungyak kind: {kind!r}")
    notice_key = str(_get(notice, "notice_key", "") or "").strip()
    name = _get(notice, "house_name", "") or notice_key
    if not notice_key or not str(name).strip():
        raise ValueError("chungyak notice requires notice_key and house_name")
    region = " ".join(str(x).strip() for x in (_get(notice, "region_sido"), _get(notice, "region_sigungu")) if x)
    households = _get(notice, "supply_households")
    r_start = _date_text(_get(notice, "receipt_start"))
    r_end = _date_text(_get(notice, "receipt_end"))
    winner = _date_text(_get(notice, "winner_date"))
    house_type = str(_get(notice, "house_type", "") or "").strip()

    if kind == "new":
        head = ["<b>🏠 신규 청약 공고</b>", ""]
    else:
        event = "start" if str(d1_event or "start").strip().lower() != "end" else "end"
        head = [f"<b>⏰ 청약 D-1 · 내일 접수 {'시작' if event == 'start' else '마감'}</b>", ""]
    body = [f"<b>{_clip(name, _MAX_NAME)}</b>"]
    if region:
        body.append(f"📍 {_clip(region, 60)}")
    if house_type:
        body.append(f"🏢 {_clip(house_type, 30)}")
    try:
        if households is not None and int(households) > 0:
            body.append(esc(f"🏘 공급 {int(households):,}세대"))
    except (TypeError, ValueError):
        pass
    if r_start or r_end:
        body.append(esc(f"🗓 접수 {r_start or '미정'} ~ {r_end or '미정'}"))
    if winner:
        body.append(esc(f"🎯 당첨자 발표 {winner}"))
    foot = ["", esc("※ 청약홈 공고 기준 · 자격 요건은 공고문을 반드시 확인하세요.")]
    text = fit_post(head, body, foot)
    context: dict[str, Any] = {
        "cta_prefix": CTA_PREFIX_CHUNGYAK,
        "cta_label": CTA_LABEL_CHUNGYAK,
        "kind": f"chungyak_{kind}",
        "notice_key": notice_key,
        "receipt_start": r_start,
        "receipt_end": r_end,
    }
    if kind == "d1":
        context["d1_event"] = "end" if str(d1_event).strip().lower() == "end" else "start"
    return text, context
