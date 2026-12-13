"""Channel Hub publisher: claims one AUTO_LIVE delivery atomically and posts it to the Group A channel.

- `STARTUP_INIT` / `STARTUP_COMPENSATORY` trigger contexts are refused (no compensatory redelivery).
- Missing `CHANNEL_BOT_TOKEN` / channel id env -> `FAILED` (`MISSING_CHANNEL_CREDENTIALS`), never a crash.
- Ambiguous transport outcomes -> terminal `UNKNOWN`. 429 -> `PENDING` behind `retry_after_until`.
- Preview / DEMO / DRY_RUN never touch the network and never consume the AUTO_LIVE daily cap.
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from typing import Any, Mapping

from channel_hub.models import (
    CLAIM_CLAIMED,
    KST,
    NON_LIVE_DISPATCH_MODES,
    STARTUP_TRIGGER_CONTEXTS,
    PublishResult,
)
from channel_hub.storage import ChannelHubDatabase
from channel_hub.telegram import (
    Transport,
    build_cta_url,
    build_url_button_markup,
    send_channel_message,
    validate_channel_html,
    visible_length,
)

DEFAULT_CTA_LABEL = "👉 봇에서 자세히 보기"
DEFAULT_CTA_PREFIX = "ch_"


def build_item_markup(channel: Mapping[str, Any] | None, item: Mapping[str, Any] | None,
                      label: str = DEFAULT_CTA_LABEL) -> dict[str, Any] | None:
    if not channel or not item:
        return None
    ctx: Any = {}
    try:
        ctx = json.loads(item.get("item_context_json") or "{}")
    except (TypeError, ValueError):
        ctx = {}
    if not isinstance(ctx, dict):
        ctx = {}
    prefix = str(ctx.get("cta_prefix") or "").strip() or DEFAULT_CTA_PREFIX
    url = build_cta_url(str(channel.get("cta_bot_username") or ""), str(item.get("slug") or ""), prefix=prefix)
    if not url:
        return None
    custom = str(ctx.get("cta_label") or "").strip()
    return build_url_button_markup(custom or label, url)


class ChannelPublisher:
    def __init__(self, db: ChannelHubDatabase, transport: Transport | None = None,
                 env: Mapping[str, str] | None = None) -> None:
        self.db = db
        self.transport = transport
        self.env = env if env is not None else os.environ

    @staticmethod
    def _lease_lost(channel_key: str, delivery_id: str) -> PublishResult:
        """The SENDING lease was lost mid-flight (e.g. expired -> UNKNOWN by another worker); never report success."""
        return PublishResult(channel_key=channel_key, status="UNKNOWN", reason="LEASE_LOST", delivery_id=delivery_id)

    def _now(self, now_kst: datetime | None) -> datetime:
        if now_kst is None:
            return datetime.now(KST)
        return now_kst if now_kst.tzinfo is not None else now_kst.replace(tzinfo=KST)

    def publish_next_auto_live(
        self,
        channel_key: str,
        *,
        now_kst: datetime | None = None,
        trigger_context: str = "CRON_TICK",
        lease_owner: str = "publisher",
    ) -> PublishResult:
        trigger = str(trigger_context or "").strip().upper()
        if trigger in STARTUP_TRIGGER_CONTEXTS:
            return PublishResult(channel_key=channel_key, status="REFUSED", reason="STARTUP_COMPENSATORY_BLOCKED")
        now = self._now(now_kst)
        channel = self.db.get_channel(channel_key) or {}
        token = str(self.env.get(str(channel.get("token_env") or "CHANNEL_BOT_TOKEN"), "") or "").strip()
        chat_id = str(self.env.get(str(channel.get("channel_id_env") or ""), "") or "").strip()
        if not channel or not token or not chat_id:
            # Checked BEFORE claiming so a misconfigured env never burns queued deliveries into FAILED.
            return PublishResult(channel_key=channel_key, status="BLOCKED", reason="MISSING_CHANNEL_CREDENTIALS")

        row, reason = self.db.claim_next_auto_live_delivery(channel_key, now_kst=now, lease_owner=lease_owner)
        if row is None or reason != CLAIM_CLAIMED:
            return PublishResult(channel_key=channel_key, status="IDLE", reason=reason)

        delivery_id, lease_token = row["delivery_id"], row["lease_token"]
        item = self.db.get_item(channel_key, row["item_id"])
        if item is None or int(item.get("is_sample") or 0) != 0 or int(item.get("is_live") or 0) != 1:
            # Fail-closed: a sample / non-live item must never reach a live channel.
            transitioned = self.db.mark_delivery_failed(delivery_id, lease_token, "NON_LIVE_ITEM",
                                                        "sample or non-live item refused for AUTO_LIVE")
            if not transitioned:
                return self._lease_lost(channel_key, delivery_id)
            return PublishResult(channel_key=channel_key, status="FAILED", reason="NON_LIVE_ITEM",
                                 delivery_id=delivery_id)
        try:
            markup = build_item_markup(channel, item)
        except ValueError:
            markup = None
        if markup is None:
            # Group A invariant: exactly one inline URL CTA button. Missing/invalid CTA -> fail-closed, never send.
            transitioned = self.db.mark_delivery_failed(delivery_id, lease_token, "INVALID_CTA",
                                                        "CTA URL/button missing or invalid")
            if not transitioned:
                return self._lease_lost(channel_key, delivery_id)
            return PublishResult(channel_key=channel_key, status="FAILED", reason="INVALID_CTA",
                                 delivery_id=delivery_id)

        result = send_channel_message(token, chat_id, row["message_text_html"], reply_markup=markup,
                                      transport=self.transport)
        if result.status == "SENT":
            transitioned = self.db.mark_delivery_sent(delivery_id, lease_token, result.message_id, sent_at=now)
            if not transitioned:
                return self._lease_lost(channel_key, delivery_id)
            return PublishResult(channel_key=channel_key, status="SENT", reason="OK", delivery_id=delivery_id,
                                 provider_message_id=result.message_id)
        if result.status == "FAILED":
            if result.retry_after is not None:
                transitioned = self.db.mark_delivery_failed(
                    delivery_id, lease_token, result.error_code or "RATE_LIMITED", result.error_detail,
                    retry_after_seconds=result.retry_after, now=now)
                if not transitioned:
                    return self._lease_lost(channel_key, delivery_id)
                return PublishResult(channel_key=channel_key, status="RETRY_SCHEDULED",
                                     reason=result.error_code or "RATE_LIMITED", delivery_id=delivery_id,
                                     retry_after=result.retry_after)
            transitioned = self.db.mark_delivery_failed(delivery_id, lease_token, result.error_code or "FAILED",
                                                        result.error_detail)
            if not transitioned:
                return self._lease_lost(channel_key, delivery_id)
            return PublishResult(channel_key=channel_key, status="FAILED", reason=result.error_code or "FAILED",
                                 delivery_id=delivery_id)
        self.db.mark_delivery_unknown(delivery_id, lease_token, result.error_code or "UNKNOWN", result.error_detail)
        return PublishResult(channel_key=channel_key, status="UNKNOWN", reason=result.error_code or "UNKNOWN",
                             delivery_id=delivery_id)

    def render_preview(self, channel_key: str, slug: str) -> dict[str, Any] | None:
        """Read-only preview (no network, no delivery row)."""
        item = self.db.get_item_by_slug(channel_key, slug)
        if item is None:
            return None
        channel = self.db.get_channel(channel_key)
        try:
            markup = build_item_markup(channel, item)
        except ValueError:
            markup = None
        ok, reason = validate_channel_html(item["text_html"])
        return {
            "channel_key": channel_key,
            "item": item,
            "text_html": item["text_html"],
            "reply_markup": markup,
            "visible_length": visible_length(item["text_html"]),
            "valid": ok,
            "validation": reason,
        }

    def run_demo_publish(self, channel_key: str, item_id: str, *, dispatch_mode: str = "DEMO",
                         trigger_context: str = "ADMIN_DEMO") -> PublishResult:
        """Record a non-live dispatch (DEMO / DRY_RUN / ADMIN_PREVIEW) as SKIPPED. Never sends."""
        mode = str(dispatch_mode or "").strip().upper()
        if mode not in NON_LIVE_DISPATCH_MODES:
            raise ValueError(f"run_demo_publish only accepts non-live modes, got {dispatch_mode!r}")
        row, _created = self.db.enqueue_delivery(channel_key, item_id, dispatch_mode=mode,
                                                 trigger_context=trigger_context)
        if row["status"] == "PENDING":
            self.db.mark_delivery_skipped(row["delivery_id"], f"{mode}_NO_SEND")
        return PublishResult(channel_key=channel_key, status="SKIPPED", reason=f"{mode}_NO_SEND",
                             delivery_id=row["delivery_id"])
