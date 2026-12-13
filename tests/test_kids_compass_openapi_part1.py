from __future__ import annotations

from datetime import date

from kids_compass.collector import seed_all
from kids_compass.models import AgeGroup
from kids_compass.openapi_collector import (
    KCISA_OPENAPI,
    SEOUL_OPENAPI,
    OpenAPICollector,
    booking_from_record,
    classify_and_filter_record,
    experience_from_record,
    sanitize_external_url,
)
from kids_compass.storage.db import KidsCompassDatabase


def _row(external_id: str = "x1", target: str = "ELEMENTARY", place: str = "서울특별시 강서구", **extra):
    return {
        "SVCID": external_id,
        "SVCNM": "어린이 과학 체험",
        "USETGTINFO": target,
        "PLACENM": place,
        "RCPTBGNDT": "2026-12-10 09:00",
        "SVCURL": "https://example.com/reserve",
        **extra,
    }


def test_no_key_does_not_call_network_or_write_db():
    db = KidsCompassDatabase(":memory:")
    calls = []
    before = db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    result = OpenAPICollector(db, opener=lambda *args, **kwargs: calls.append(args), environ={}).collect_all()
    after = db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    assert result[SEOUL_OPENAPI]["status"] == "SKIPPED_NO_KEY"
    assert result[KCISA_OPENAPI]["status"] == "SKIPPED_NO_KEY"
    assert calls == []
    assert before == after
    assert db.list_collect_runs() == []


def test_data_go_kr_key_uses_service_key_fallback_and_api_key_override():
    calls = []

    def opener(url, **kwargs):
        calls.append(url)
        return b'{"response": {"body": {"items": []}}}'

    service_result = OpenAPICollector(
        KidsCompassDatabase(":memory:"), opener=opener,
        environ={"DATA_GO_KR_SERVICE_KEY": "service-key"},
    ).collect_source(KCISA_OPENAPI)
    assert service_result["status"] == "SUCCESS"
    assert calls and all("serviceKey=service-key" in url for url in calls)

    calls.clear()
    override_result = OpenAPICollector(
        KidsCompassDatabase(":memory:"), opener=opener,
        environ={"DATA_GO_KR_API_KEY": "api-key", "DATA_GO_KR_SERVICE_KEY": "service-key"},
    ).collect_source(KCISA_OPENAPI)
    assert override_result["status"] == "SUCCESS"
    assert calls and all("serviceKey=api-key" in url for url in calls)


def test_seed_rows_and_external_rows_are_isolated():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, date(2026, 12, 6))
    original = db.get_experience("nmk_kids").title
    exp = experience_from_record(_row("api-1"), SEOUL_OPENAPI, "2026-12-06 00:00:00")
    booking = booking_from_record(_row("api-1"), SEOUL_OPENAPI, "2026-12-06 00:00:00")
    db.upsert_openapi_experiences_and_bookings(SEOUL_OPENAPI, [exp], [booking], True, date(2026, 12, 6))
    seed_all(db, date(2026, 12, 6))
    assert db.get_experience("nmk_kids").title == original
    assert db.conn.execute("SELECT COUNT(*) FROM kids_experiences WHERE source=?", (SEOUL_OPENAPI,)).fetchone()[0] == 1
    assert db.conn.execute("SELECT COUNT(*) FROM kids_booking_events WHERE source=?", (SEOUL_OPENAPI,)).fetchone()[0] == 1
    assert db.conn.execute("SELECT MIN(booking_id) FROM kids_booking_events WHERE source=?", (SEOUL_OPENAPI,)).fetchone()[0] >= 100000


def test_three_filters_and_age_mapping():
    for target, expected in (("INFANT", AgeGroup.INFANT), ("PRESCHOOL", AgeGroup.PRESCHOOL),
                             ("ELEMENTARY", AgeGroup.ELEMENTARY), ("ALL", AgeGroup.ALL)):
        assert classify_and_filter_record(_row(target=target))["age_group"] == expected
    assert classify_and_filter_record(_row(SVCNM="성인 테니스 대관")) is None
    assert classify_and_filter_record(_row(target="대상 미정")) is None
    assert classify_and_filter_record(_row(place="알 수 없는 장소")) is None
    assert classify_and_filter_record(_row(SVCSTATNM="접수마감")) is None


def test_url_falls_back_and_culture_rows_have_no_booking():
    fallback = sanitize_external_url("javascript:alert(1)", "서울 어린이관", "체험")
    assert fallback.startswith("https://search.naver.com/")
    assert sanitize_external_url("https://user:pass@example.com/x", "장소", "제목").startswith(
        "https://search.naver.com/"
    )
    assert booking_from_record(_row("culture-1", RCPTBGNDT=""), KCISA_OPENAPI) is None


def test_partial_snapshot_does_not_deactivate_and_complete_snapshot_does():
    db = KidsCompassDatabase(":memory:")
    first = experience_from_record(_row("one"), SEOUL_OPENAPI)
    second = experience_from_record(_row("two"), SEOUL_OPENAPI)
    db.upsert_openapi_experiences_and_bookings(SEOUL_OPENAPI, [first, second], [], True, date(2026, 12, 6))
    db.upsert_openapi_experiences_and_bookings(SEOUL_OPENAPI, [first], [], False, date(2026, 12, 6))
    assert db.conn.execute("SELECT is_active FROM kids_experiences WHERE external_id='two'").fetchone()[0] == 1
    db.upsert_openapi_experiences_and_bookings(SEOUL_OPENAPI, [first], [], True, date(2026, 12, 6))
    assert db.conn.execute("SELECT is_active FROM kids_experiences WHERE external_id='two'").fetchone()[0] == 0
    assert db.list_experiences(region_sido="서울")


def _http_error_opener(body: bytes, code: int = 403):
    import io
    from urllib.error import HTTPError

    def opener(*args, **kwargs):
        raise HTTPError("https://apis.data.go.kr/x?serviceKey=SECRET", code, "Forbidden", {}, io.BytesIO(body))
    return opener


def test_request_maps_unregistered_key_403_to_clear_error():
    import pytest

    collector = OpenAPICollector(
        KidsCompassDatabase(":memory:"),
        opener=_http_error_opener(b"<OpenAPI_ServiceResponse>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</OpenAPI_ServiceResponse>"),
        environ={"DATA_GO_KR_SERVICE_KEY": "SECRET"},
    )
    with pytest.raises(RuntimeError) as info:
        collector._request("https://apis.data.go.kr/x?serviceKey=SECRET")
    msg = str(info.value)
    assert msg.startswith("UNSUBSCRIBED_API_KEY: SERVICE_KEY_IS_NOT_REGISTERED_ERROR")
    assert "SECRET" not in msg


def test_request_other_http_error_stays_redacted():
    import pytest

    collector = OpenAPICollector(
        KidsCompassDatabase(":memory:"),
        opener=_http_error_opener(b"Forbidden"),
        environ={"DATA_GO_KR_SERVICE_KEY": "SECRET"},
    )
    with pytest.raises(RuntimeError) as info:
        collector._request("https://apis.data.go.kr/x?serviceKey=SECRET")
    msg = str(info.value)
    assert "UNSUBSCRIBED_API_KEY" not in msg
    assert "SECRET" not in msg

