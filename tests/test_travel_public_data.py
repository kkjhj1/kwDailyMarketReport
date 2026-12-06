import json
from datetime import datetime, timedelta, timezone

from travel_brief.city_catalog import resolve_city_coords, resolve_mofa_scope
from travel_brief.public_data import MofaAdvisoryClient
from travel_brief.storage.db import TravelBriefDatabase


def test_mofa_region_scope_does_not_fall_back_to_mainland():
    assert resolve_mofa_scope("HKG") == ("HK", None)
    assert resolve_mofa_scope("MFM") == ("MO", None)
    assert resolve_mofa_scope("TPE") == ("TW", None)
    assert resolve_mofa_scope("GUM") == ("US", "Guam")
    assert resolve_mofa_scope("SPN") == ("US", "Northern Mariana")
    assert resolve_mofa_scope("HNL") == ("US", "Hawaii")
    assert resolve_mofa_scope("PVG") == ("CN", None)
    assert resolve_city_coords("ICN") == (37.4602, 126.4407)


def test_snapshot_304_ttl_preserves_payload_and_delivery_idempotency():
    db = TravelBriefDatabase(":memory:")
    old = db.upsert_info_snapshot("MOFA", "JP", "OK", "2026-12-06T00:00:00+00:00", {"x": 1}, normalized_level=1, ttl_seconds=1)
    touched = db.touch_info_snapshot_ttl("MOFA", "JP", fetched_at="2026-12-06T00:00:01+00:00", ttl_seconds=1800)
    assert touched["payload_json"] == old["payload_json"]
    assert touched["normalized_level"] == 1
    claim = db.claim_info_delivery("k", 1, "c", "JP", "SUMMARY", "2026-12-07")
    assert claim.claimed
    assert db.mark_info_delivery_unknown("k", claim.lease_token, "timeout")
    assert not db.claim_info_delivery("k", 1, "c", "JP", "SUMMARY", "2026-12-07").claimed


def test_unknown_level_is_not_zero_and_region_miss_is_unknown():
    class Resp:
        status = 200
        headers = {}
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self): return json.dumps({"response": {"body": {"items": {"item": [{"country_nm": "United States", "alarm_lvl": "1"}]}}}}).encode()
    result = MofaAdvisoryClient(service_key="key", opener=lambda *a, **k: Resp()).fetch("US", "Guam")
    assert result.status == "UNKNOWN" and result.normalized_level is None
