"""`brief_ch` strict-live source: Naver Finance quotes -> one channel item per (KST date, slot).

Strict-live: never loads static sample files, never falls back to mock / sample data. No live quotes -> `SKIPPED`.
The provider is injectable (`provider=`) so tests stay fully offline.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from channel_hub.formatters import (
    BRIEF_SLOTS,
    format_brief_channel_post,
    normalize_brief_metrics,
    stable_hash,
)
from channel_hub.models import KST
from channel_hub.storage import ChannelHubDatabase, kst_iso
from channel_hub.telegram import validate_channel_html

CHANNEL_KEY = "brief_ch"
SOURCE_KIND = "NAVER_FINANCE"
BRIEF_SYMBOLS: tuple[str, ...] = ("KOSPI", "KOSDAQ", "SP500", "NASDAQ_COMPOSITE", "USDKRW", "US10Y", "WTI", "GOLD")


def _now(now_kst: datetime | None) -> datetime:
    if now_kst is None:
        return datetime.now(KST)
    return now_kst if now_kst.tzinfo is not None else now_kst.replace(tzinfo=KST)


def fetch_live_quotes(provider: Any, symbols: tuple[str, ...] = BRIEF_SYMBOLS,
                      now_kst: datetime | None = None) -> list[Any]:
    """Per-symbol isolated fetch through the provider's public `fetch(symbols, now=)` API. Failures drop the
    symbol (never substituted with fixture/mock values)."""
    out: list[Any] = []
    for sym in symbols:
        try:
            got = provider.fetch([sym], now=now_kst)
        except Exception:  # one broken endpoint must not kill the post, and must never trigger a fallback
            continue
        out.extend(q for q in (got or []) if str(getattr(q, "symbol", "") or "") == sym)
    return out


def _quote_row(q: Any) -> dict[str, Any]:
    return {
        "symbol": getattr(q, "symbol", ""),
        "value": getattr(q, "value", None),
        "unit": getattr(q, "unit", "INDEX"),
        "change_pct": getattr(q, "change_pct", None),
        "change_bp": getattr(q, "change_bp", None),
    }


def collect_brief_channel_items(
    hub: ChannelHubDatabase,
    *,
    slot: str = "am",
    now_kst: datetime | None = None,
    provider: Any | None = None,
    dispatch_mode: str | None = "AUTO_LIVE",
    trigger_context: str = "CRON_TICK",
) -> dict[str, Any]:
    slot = str(slot or "").strip().lower()
    if slot not in BRIEF_SLOTS:
        return {"status": "SKIPPED", "reason": "INVALID_SLOT", "enqueued": 0}
    now = _now(now_kst)
    today_kst = now.astimezone(KST).date().isoformat()
    if provider is None:
        from market_brief.market_data.naver_provider import NaverFinanceProvider

        provider = NaverFinanceProvider()
    quotes = fetch_live_quotes(provider, BRIEF_SYMBOLS, now)
    rows = [_quote_row(q) for q in quotes]
    metrics = normalize_brief_metrics(rows)
    if not metrics:
        return {"status": "SKIPPED", "reason": "NO_LIVE_MARKET_DATA", "enqueued": 0}

    text_html, context = format_brief_channel_post({"date_kst": today_kst, "quotes": rows}, slot)
    ok, reason = validate_channel_html(text_html)
    if not ok:
        return {"status": "SKIPPED", "reason": reason, "enqueued": 0}
    item_id = f"brief:{today_kst}:{slot}"
    slug = f"{today_kst.replace('-', '')}_{slot}"
    content_hash = stable_hash({"item_id": item_id, "metrics": metrics})
    item, bumped = hub.upsert_item(
        CHANNEL_KEY, item_id, slug=slug, source_kind=SOURCE_KIND, source_key=f"{today_kst}:{slot}",
        content_hash=content_hash, text_html=text_html, item_context=context, is_live=True, is_sample=False,
        source_as_of_kst=kst_iso(now),
    )
    enqueued = 0
    if dispatch_mode:
        _row, created = hub.enqueue_delivery(CHANNEL_KEY, item_id, dispatch_mode=dispatch_mode,
                                             trigger_context=trigger_context)
        enqueued = 1 if created else 0
    return {
        "status": "OK",
        "reason": "COLLECTED",
        "enqueued": enqueued,
        "item_id": item_id,
        "slug": item["slug"],
        "content_revision": int(item["content_revision"]),
        "bumped": bool(bumped),
        "metrics": len(metrics),
    }
