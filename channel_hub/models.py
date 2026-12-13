"""Group A 1:N Channel Hub — constants and typed records (Phase B1).

The hub publishes curated items to three public Telegram channels (Group A) through a single dedicated
channel bot token (`CHANNEL_BOT_TOKEN`). Every channel post carries exactly one CTA URL button that deep-links
into the owning 1:1 bot. Delivery state lives in the sidecar `channel_hub.sqlite3`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta, timezone
from typing import Any

KST = timezone(timedelta(hours=9))

CHANNEL_HUB_DB_FILE = "channel_hub.sqlite3"

GROUP_A_CHANNELS: tuple[str, ...] = ("brief_ch", "travel_ch", "chungyak_ch")

DEFAULT_TOKEN_ENV = "CHANNEL_BOT_TOKEN"
DEFAULT_DAILY_CAP = 50
DEFAULT_QUIET_START_KST = "22:00"
DEFAULT_QUIET_END_KST = "08:00"
DEFAULT_MIN_SPACING_SECONDS = 60

DISPATCH_MODES: tuple[str, ...] = ("AUTO_LIVE", "DEMO", "DRY_RUN", "ADMIN_PREVIEW")
NON_LIVE_DISPATCH_MODES: tuple[str, ...] = ("DEMO", "DRY_RUN", "ADMIN_PREVIEW")
DELIVERY_STATUSES: tuple[str, ...] = ("PENDING", "SENDING", "SENT", "FAILED", "UNKNOWN", "SKIPPED")
TERMINAL_STATUSES: tuple[str, ...] = ("SENT", "FAILED", "UNKNOWN", "SKIPPED")

# Trigger contexts that must never cause a (compensatory) live send.
STARTUP_TRIGGER_CONTEXTS: tuple[str, ...] = ("STARTUP_INIT", "STARTUP_COMPENSATORY")

# Visible-text budget for a channel post (Telegram hard limit is 4096; we keep a safe margin).
MAX_VISIBLE_CHARS = 1800
MAX_HTML_CHARS = 4096

DEFAULT_CHANNEL_SEEDS: dict[str, dict[str, str]] = {
    "brief_ch": {
        "channel_id_env": "CHANNEL_ID_BRIEF",
        "cta_bot_id": "brief_bot",
        "cta_bot_username": "kw_brief_bot",
    },
    "travel_ch": {
        "channel_id_env": "CHANNEL_ID_TRAVEL",
        "cta_bot_id": "travel_bot",
        "cta_bot_username": "kw_travel_bot",
    },
    "chungyak_ch": {
        "channel_id_env": "CHANNEL_ID_CHUNGYAK",
        "cta_bot_id": "chungyak_bot",
        "cta_bot_username": "kw_chungyak_bot",
    },
}

# Claim outcome reasons returned by ChannelHubDatabase.claim_next_auto_live_delivery.
CLAIM_CLAIMED = "CLAIMED"
CLAIM_UNKNOWN_CHANNEL = "UNKNOWN_CHANNEL"
CLAIM_PAUSED = "PAUSED_OR_DISABLED"
CLAIM_QUIET = "QUIET_HOURS"
CLAIM_CAP = "DAILY_CAP_REACHED"
CLAIM_IN_FLIGHT = "IN_FLIGHT"
CLAIM_SPACING = "SPACING_OR_BACKOFF"
CLAIM_NO_PENDING = "NO_PENDING"


@dataclass(frozen=True)
class ChannelConfig:
    channel_key: str
    token_env: str
    channel_id_env: str
    cta_bot_id: str
    cta_bot_username: str
    enabled: bool
    paused: bool
    pause_reason: str | None
    daily_cap: int
    min_spacing_seconds: int
    quiet_start_kst: str
    quiet_end_kst: str
    updated_by: str | None
    updated_at: str

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "ChannelConfig":
        return cls(
            channel_key=str(row["channel_key"]),
            token_env=str(row["token_env"]),
            channel_id_env=str(row["channel_id_env"]),
            cta_bot_id=str(row["cta_bot_id"]),
            cta_bot_username=str(row.get("cta_bot_username") or ""),
            enabled=bool(row["enabled"]),
            paused=bool(row["paused"]),
            pause_reason=row.get("pause_reason"),
            daily_cap=int(row["daily_cap"]),
            min_spacing_seconds=int(row["min_spacing_seconds"]),
            quiet_start_kst=str(row["quiet_start_kst"]),
            quiet_end_kst=str(row["quiet_end_kst"]),
            updated_by=row.get("updated_by"),
            updated_at=str(row["updated_at"]),
        )


@dataclass(frozen=True)
class ChannelItem:
    channel_key: str
    item_id: str
    slug: str
    source_kind: str
    source_key: str
    content_revision: int
    content_hash: str
    text_html: str
    item_context_json: str = "{}"
    is_live: bool = True
    is_sample: bool = False
    source_as_of_kst: str | None = None


@dataclass(frozen=True)
class ChannelDelivery:
    delivery_id: str
    channel_key: str
    item_id: str
    content_revision: int
    dispatch_mode: str
    trigger_context: str
    status: str
    attempt_no: int = 0
    provider_message_id: int | None = None
    lease_token: str | None = None


@dataclass
class PublishResult:
    channel_key: str
    status: str  # SENT / FAILED / UNKNOWN / SKIPPED / IDLE / REFUSED / BLOCKED / RETRY_SCHEDULED
    reason: str = ""
    delivery_id: str | None = None
    provider_message_id: int | None = None
    retry_after: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)
