"""Contract: Admin sync registry (SSOT) -> auto_factory product presets forward sync.

Every bot package that declares a DB schema (`SCHEMA_SOURCES`) and every bot_id surfaced in
`ADMIN_SYNC_REGISTRY` must be reachable as a product preset via the explicit maps below. Product presets
with no registry footprint must be listed in `_DOCUMENTED_EXCEPTIONS` with a reason, so a new preset
cannot ship without either being mapped or explicitly justified.
"""
from __future__ import annotations

from auto_factory.presets import PRESETS, Preset
from market_brief.admin_sync_registry import ADMIN_SYNC_REGISTRY, SCHEMA_SOURCES

_PACKAGE_TO_PRESET = {
    "market_brief": "brief",
    "travel_brief": "travel",
    "chungyak_brief": "chungyak",
    "admission_brief": "admission",
    "silver_care": "silver",
    "channel_hub": "channel_hub",
}

_BOT_ID_TO_PRESET = {
    "brief_bot": "brief",
    "travel_bot": "travel",
    "kids_bot": "kids",
    "chungyak_bot": "chungyak",
    "admission_bot": "admission",
    "silver_bot": "silver",
    "channel_hub": "channel_hub",
}

# Product presets with no SCHEMA_SOURCES / ADMIN_SYNC_REGISTRY footprint, each with a justification.
_DOCUMENTED_EXCEPTIONS = {
    "portal": "portal_hub UI hub (menu/subscription routing); owns no bot DB tables of its own",
    "yolo": "yolo_brief (not yet in SCHEMA_SOURCES / ADMIN_SYNC_REGISTRY; tracked in USER_CONTEXT_REGISTRY)",
}

_NON_PRODUCT_PRESETS = {"scripts"}


def _preset(alias: str) -> Preset:
    assert alias in PRESETS, f"mapped preset missing from PRESETS: {alias}"
    p = PRESETS[alias]
    assert isinstance(p, Preset) and p.alias == alias
    return p


def test_every_schema_source_maps_to_product_preset():
    assert SCHEMA_SOURCES
    for src in SCHEMA_SOURCES:
        pkg = src.split("/", 1)[0]
        assert pkg in _PACKAGE_TO_PRESET, f"unmapped SCHEMA_SOURCES package: {src}"
        assert _preset(_PACKAGE_TO_PRESET[pkg]).is_product is True, src


def test_every_registry_bot_id_maps_to_product_preset():
    bot_ids = {entry["bot_id"] for entry in ADMIN_SYNC_REGISTRY.values()} - {"all"}
    assert bot_ids
    for bot_id in sorted(bot_ids):
        assert bot_id in _BOT_ID_TO_PRESET, f"unmapped ADMIN_SYNC_REGISTRY bot_id: {bot_id}"
        assert _preset(_BOT_ID_TO_PRESET[bot_id]).is_product is True, bot_id
    # No stale map entries: each mapped bot_id must still exist in the registry.
    assert set(_BOT_ID_TO_PRESET) == bot_ids


def test_unmapped_product_presets_are_exactly_documented_exceptions():
    covered = {_PACKAGE_TO_PRESET[s.split("/", 1)[0]] for s in SCHEMA_SOURCES}
    covered |= {_BOT_ID_TO_PRESET[e["bot_id"]] for e in ADMIN_SYNC_REGISTRY.values() if e["bot_id"] != "all"}
    products = {a for a, p in PRESETS.items() if p.is_product}
    assert products - covered == set(_DOCUMENTED_EXCEPTIONS)
    assert all(reason.strip() for reason in _DOCUMENTED_EXCEPTIONS.values())
    assert set(PRESETS) == products | _NON_PRODUCT_PRESETS
    for alias in _NON_PRODUCT_PRESETS:
        assert PRESETS[alias].is_product is False


def test_chungyak_preset_excludes_db_schema():
    p = _preset("chungyak")
    assert "chungyak_brief/storage/db.py" not in p.allowed_paths
    assert not any("/storage/" in path for path in p.allowed_paths)
    assert p.tests == ("tests/test_chungyak_bot.py",)
