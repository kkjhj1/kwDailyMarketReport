"""`travel_ch` strict-live source: Naver live flight deals -> channel items keyed by route + dates.

Strict-live filter (every condition required): `is_live is True`, `data_source == "LIVE_SSE"`,
`freshness == "FRESH"`, `price_krw > 0`. Estimates, `LIVE_PG`, `STALE` and non-positive prices are discarded.

`item_id = "<route>:<departure_date>:<return_date>"` is stable across ticks and `content_hash` excludes every
timestamp, so an identical price never bumps `content_revision`. A new item or a price DROP is enqueued; a price
rise only refreshes the stored revision (never re-posted as a "deal").
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Any

from channel_hub.formatters import (
    format_travel_channel_post,
    stable_hash,
    travel_direct_or_stops,
    travel_item_id,
)
from channel_hub.models import KST
from channel_hub.storage import ChannelHubDatabase, kst_iso
from channel_hub.telegram import validate_channel_html

CHANNEL_KEY = "travel_ch"
SOURCE_KIND = "NAVER_FLIGHT_LIVE_SSE"


def _now(now_kst: datetime | None) -> datetime:
    if now_kst is None:
        return datetime.now(KST)
    return now_kst if now_kst.tzinfo is not None else now_kst.replace(tzinfo=KST)


def _price(deal: Any) -> int:
    try:
        return int(getattr(deal, "price_krw", 0) or 0)
    except (TypeError, ValueError):
        return 0


def is_strict_live_deal(deal: Any) -> bool:
    return (
        getattr(deal, "is_live", False) is True
        and getattr(deal, "data_source", "") == "LIVE_SSE"
        and getattr(deal, "freshness", "") == "FRESH"
        and _price(deal) > 0
    )


def travel_content_hash(deal: Any) -> str:
    """Hash of (item_id, price_krw, airline, direct_or_stops). Timestamps are deliberately excluded."""
    return stable_hash({
        "item_id": travel_item_id(deal),
        "price_krw": _price(deal),
        "airline": str(getattr(deal, "airline", "") or "").strip(),
        "direct_or_stops": travel_direct_or_stops(deal),
    })


def travel_slug(item_id: str) -> str:
    return f"t_{hashlib.sha1(item_id.encode('utf-8')).hexdigest()[:12]}"


def _discount_key(deal: Any) -> tuple[float, int]:
    price = _price(deal)
    baseline = 0
    try:
        baseline = int(getattr(deal, "baseline_krw", 0) or 0)
    except (TypeError, ValueError):
        baseline = 0
    ratio = price / baseline if baseline > 0 else 9.0
    return ratio, price


def _fetch_candidates(engine: Any) -> list[Any]:
    deals = list(engine.search_deals(fast_live=True) or [])
    # One cheapest candidate per destination, then SSE-verify only those (bounded live calls).
    best: dict[str, Any] = {}
    for d in deals:
        code = str(getattr(d, "destination_code", "") or "")
        if code and _price(d) > 0 and (code not in best or _price(d) < _price(best[code])):
            best[code] = d
    picked = sorted(best.values(), key=_discount_key)
    verify = getattr(engine, "ensure_deals_sse_verified", None)
    if callable(verify) and picked:
        picked = list(verify(picked) or [])
    return picked


def collect_travel_channel_items(
    hub: ChannelHubDatabase,
    *,
    now_kst: datetime | None = None,
    engine: Any | None = None,
    max_items: int = 5,
    dispatch_mode: str | None = "AUTO_LIVE",
    trigger_context: str = "CRON_TICK",
) -> dict[str, Any]:
    now = _now(now_kst)
    if engine is None:
        from travel_brief.flight_engine import FlightEngine

        engine = FlightEngine(live_naver=True)
    try:
        candidates = _fetch_candidates(engine)
    except Exception as exc:  # live source failure -> skip (never fall back to estimates)
        return {"status": "SKIPPED", "reason": "LIVE_SOURCE_ERROR", "detail": type(exc).__name__, "enqueued": 0}

    live = [d for d in candidates if is_strict_live_deal(d)]
    rejected = len(candidates) - len(live)
    if not live:
        return {"status": "SKIPPED", "reason": "NO_STRICT_LIVE_DEALS", "enqueued": 0, "rejected": rejected}

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    enqueued = 0
    for deal in sorted(live, key=_discount_key):
        if len(items) >= max(1, int(max_items)):
            break
        item_id = travel_item_id(deal)
        if item_id in seen:
            continue
        seen.add(item_id)
        try:
            text_html, context = format_travel_channel_post(deal)
        except ValueError:
            rejected += 1
            continue
        ok, _reason = validate_channel_html(text_html)
        if not ok:
            rejected += 1
            continue
        previous = hub.get_item(CHANNEL_KEY, item_id)
        prev_price = None
        if previous is not None:
            try:
                prev_price = int(json.loads(previous.get("item_context_json") or "{}").get("price_krw") or 0) or None
            except (TypeError, ValueError, AttributeError):
                prev_price = None
        item, bumped = hub.upsert_item(
            CHANNEL_KEY, item_id, slug=travel_slug(item_id), source_kind=SOURCE_KIND, source_key=item_id,
            content_hash=travel_content_hash(deal), text_html=text_html, item_context=context,
            is_live=True, is_sample=False, source_as_of_kst=kst_iso(now),
        )
        price = _price(deal)
        should_post = previous is None or (bumped and prev_price is not None and price < prev_price)
        created = False
        if dispatch_mode and should_post:
            _row, created = hub.enqueue_delivery(CHANNEL_KEY, item_id, dispatch_mode=dispatch_mode,
                                                 trigger_context=trigger_context)
            enqueued += 1 if created else 0
        items.append({"item_id": item_id, "content_revision": int(item["content_revision"]),
                      "bumped": bool(bumped), "price_krw": price, "enqueued": bool(created)})
    return {"status": "OK", "reason": "COLLECTED", "enqueued": enqueued, "rejected": rejected, "items": items}
