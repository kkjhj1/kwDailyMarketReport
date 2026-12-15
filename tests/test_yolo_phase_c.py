from __future__ import annotations

from dataclasses import replace

from yolo_brief.channels.telegram import YoloTelegramChannel
from yolo_brief.channels.telegram_card import MAX_CALLBACK_BYTES, measure_message, render_plan_card
from yolo_brief.fixtures.seed_curations import SEED_CURATIONS
from yolo_brief.interactive import YoloInteractiveBot
from yolo_brief.models import (
    ActivityMode,
    BudgetLine,
    ProfileState,
    SettingType,
    SoloArchetype,
    TimeSlot,
    WeatherClass,
    WeatherSnapshot,
    YoloCuration,
    YoloUserProfile,
)
from yolo_brief.planner import (
    BudgetTier,
    MoodFilter,
    PlanQuery,
    SettingFilter,
    parse_plan_command,
    plan_curations,
)
from yolo_brief.storage.db import YoloDatabase


def _active_user(arc: SoloArchetype = SoloArchetype.ACTIVE_CHALLENGER) -> YoloUserProfile:
    return YoloUserProfile(
        chat_id="phase-c-user",
        profile_state=ProfileState.ACTIVE,
        archetype=arc,
    )


def test_phase_c_seed_count_completeness_and_explicit_home_scope() -> None:
    assert len(SEED_CURATIONS) == 56
    home = [c for c in SEED_CURATIONS if c.setting == SettingType.HOME]
    assert len(home) >= 14
    new_home = [c for c in home if "-HOME-" in c.id]
    assert len(new_home) == 14
    assert all(c.activity_mode == ActivityMode.INDOOR for c in new_home)
    assert all(len(c.how_to_steps) == 3 and 2 <= len(c.checklist) <= 4 for c in new_home)
    assert all(c.budget_known and c.timeline and c.solo_secrets for c in new_home)


def test_phase_c_budget_known_distinguishes_unknown_from_free_and_round_trips_setting() -> None:
    unknown = replace(SEED_CURATIONS[0], id="PHASE-C-UNKNOWN", budget_breakdown=())
    free = replace(
        unknown,
        id="PHASE-C-FREE",
        setting=SettingType.HOME,
        budget_breakdown=(BudgetLine("명시적 무료", 0),),
    )
    assert unknown.budget_known is False and unknown.known_budget_krw is None
    assert free.budget_known is True and free.known_budget_krw == 0

    db = YoloDatabase(":memory:")
    db.upsert_curation(free)
    loaded = db.get_curation("PHASE-C-FREE")
    assert loaded is not None
    assert loaded.setting == SettingType.HOME
    assert loaded.budget_known and loaded.known_budget_krw == 0


def test_phase_c_parser_is_strict_and_normalises_conditions() -> None:
    query, error = parse_plan_command("/plan@YoloBot 집콕 무료 2시간 차분")
    assert error is None
    assert query is not None
    assert query.setting == SettingFilter.HOME_ONLY
    assert query.budget_tier == BudgetTier.FREE
    assert query.time_slot == TimeSlot.QUICK_2H
    assert query.mood == MoodFilter.CALM
    assert parse_plan_command("/planx 무료")[0] is None
    assert parse_plan_command("/plan 집콕 외출")[1]
    assert parse_plan_command("/plan " + ("가" * 201))[1]


def test_phase_c_weather_gate_forces_safe_indoor_for_out_only() -> None:
    result = plan_curations(
        _active_user(),
        SEED_CURATIONS,
        PlanQuery(setting=SettingFilter.OUT_ONLY),
        snapshot=WeatherSnapshot(weather_class=WeatherClass.UNKNOWN),
    )
    assert result.weather_forced_indoor is True
    assert result.items
    assert all(c.activity_mode == ActivityMode.INDOOR for c in result.items)


def test_phase_c_budget_cap_is_never_relaxed() -> None:
    result = plan_curations(
        _active_user(SoloArchetype.WELLNESS_DEEPDIVER),
        SEED_CURATIONS,
        PlanQuery(budget_tier=BudgetTier.FREE, budget_cap_krw=0, mood=MoodFilter.ACTIVE),
        snapshot=WeatherSnapshot(weather_class=WeatherClass.CLEAR),
    )
    assert all(c.budget_known and c.known_budget_krw == 0 for c in result.items)


def test_phase_c_plan_card_and_interactive_routes_are_safe() -> None:
    db = YoloDatabase(":memory:")
    db.seed_curations(SEED_CURATIONS)
    user = db.set_user_archetype("phase-c-chat", SoloArchetype.ACTIVE_CHALLENGER)
    result = plan_curations(user, db.list_active_curations(), PlanQuery())
    text, markup = render_plan_card(user, result)
    visible, raw = measure_message(text)
    assert visible <= 1800 and raw <= 3500
    assert "예산 미상" in text or "₩" in text
    callbacks = [
        button.get("callback_data")
        for row in markup["inline_keyboard"]
        for button in row
        if button.get("callback_data")
    ]
    assert {"yolo:plan:all", "yolo:plan:home", "yolo:plan:out", "yolo:plan:0", "yolo:plan:10k", "yolo:plan:30k"} <= set(callbacks)
    assert all(len(c.encode("utf-8")) <= MAX_CALLBACK_BYTES for c in callbacks)

    channel = YoloTelegramChannel(token="", dry_run=True)
    bot = YoloInteractiveBot(db=db, channel=channel, default_weather=WeatherSnapshot(weather_class=WeatherClass.CLEAR))
    bot.handle_update({"message": {"chat": {"id": "phase-c-chat"}, "text": "/plan 무료"}})
    assert "맞춤 플랜" in channel.call_log[-1][1]["text"]
    bot.handle_update({"callback_query": {"id": "phase-c-cb", "data": "yolo:plan:home", "message": {"chat": {"id": "phase-c-chat"}, "message_id": 1}}})
    assert channel.call_log[-2][0] == "answerCallbackQuery"


def test_dynamic_bot_manager_yolo_routes_callbacks_and_plan_command() -> None:
    import json
    from market_brief.multi_bot_manager import DynamicBotManager
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    class _FakeResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload
        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")
        def __enter__(self) -> "_FakeResp":
            return self
        def __exit__(self, *args: object) -> None:
            return None

    mgr = DynamicBotManager(SubscriptionEngine(MarketBriefDatabase(":memory:")))
    opener = lambda req, timeout=10: _FakeResp({"ok": True, "result": {"message_id": 1}})

    for cb in ("yolo:set:ACTIVE_CHALLENGER", "yolo:profile", "yolo:mbti:INFP", "yolo:plan:all"):
        handled, reason = mgr._dispatch_yolo_bot_update(
            "dummy_token",
            {
                "callback_query": {
                    "id": f"cb_{cb}",
                    "from": {"id": 7820975792},
                    "data": cb,
                    "message": {"chat": {"id": 7820975792}, "message_id": 1},
                }
            },
            opener=opener,
        )
        assert handled is True and reason == "yolo_callback_handled"

    handled_plan, reason_plan = mgr._dispatch_yolo_bot_update(
        "dummy_token",
        {"message": {"chat": {"id": 7820975792}, "text": "/plan 2시간 1만원 집"}},
        opener=opener,
    )
    assert handled_plan is True and reason_plan == "yolo_message_handled"


# ---------------------------------------------------------------------------
# Phase D contract tests
# ---------------------------------------------------------------------------

def _phase_d_bot(db: YoloDatabase, **kwargs: object) -> tuple[YoloInteractiveBot, YoloTelegramChannel]:
    channel = YoloTelegramChannel(token="", dry_run=True)
    bot = YoloInteractiveBot(
        db=db,
        channel=channel,
        default_weather=WeatherSnapshot(weather_class=WeatherClass.CLEAR),
        **kwargs,  # type: ignore[arg-type]
    )
    return bot, channel


def _cb(chat_id: str, data: str, cb_id: str = "cb-d") -> dict:
    return {"callback_query": {"id": cb_id, "data": data, "message": {"chat": {"id": chat_id}, "message_id": 1}}}


def _callbacks(markup: dict) -> list[str]:
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


def _seeded_db() -> YoloDatabase:
    db = YoloDatabase(":memory:")
    db.seed_curations(SEED_CURATIONS)
    return db


def test_phase_d_main_keyboard_is_4_rows_8_buttons() -> None:
    from yolo_brief.channels.telegram_card import render_curation_card
    from yolo_brief.matching import match_curations

    db = _seeded_db()
    user = db.set_user_archetype("phase-d", SoloArchetype.URBAN_HIPSTER)
    match = match_curations(user, db.list_active_curations(), snapshot=WeatherSnapshot(weather_class=WeatherClass.CLEAR))
    assert len(match.items) == 3
    _, markup = render_curation_card(user, match)
    rows = markup["inline_keyboard"]
    # [BOT-STD-02] 4 rows / 9 buttons: magazine URL moved to `yolo:more`, Row 4 = help + portal.
    assert len(rows) == 4
    assert sum(len(r) for r in rows) == 9
    assert [b["callback_data"] for b in rows[0]] == [f"yolo:guide:{i.id}" for i in match.items[:3]]
    assert [b["callback_data"] for b in rows[1]] == ["yolo:view:next", "yolo:plan:all"]
    assert [b["callback_data"] for b in rows[2]] == ["yolo:view:saved", "yolo:more"]
    assert rows[3][0]["callback_data"] == "yolo:help"
    assert rows[3][1] == {"text": "🧭 통합 구독", "url": "https://t.me/KwMenu_bot?start=from_sub"}
    assert all(len(c.encode("utf-8")) <= MAX_CALLBACK_BYTES for c in _callbacks(markup))


def test_phase_d_more_card_holds_moved_settings_and_acks_first() -> None:
    from yolo_brief.interactive import ALLOWED_STATIC_CALLBACKS

    assert "yolo:more" in ALLOWED_STATIC_CALLBACKS
    db = _seeded_db()
    db.set_user_archetype("phase-d", SoloArchetype.ACTIVE_CHALLENGER)
    bot, channel = _phase_d_bot(db)
    bot.handle_update(_cb("phase-d", "yolo:more"))
    assert channel.call_log[0][0] == "answerCallbackQuery"
    payload = channel.call_log[-1][1]
    assert "설정·더보기" in payload["text"]
    cbs = set(_callbacks(payload["reply_markup"]))
    expected = {
        "yolo:slot:all", "yolo:slot:q2", "yolo:slot:half", "yolo:slot:full",
        "yolo:profile", "yolo:area:menu", "yolo:view:rain", "yolo:menu",
        "yolo:unsub:ask", "yolo:view:weekend",
    }
    assert expected <= cbs
    assert ("yolo:cfg:fb:0" in cbs) or ("yolo:cfg:fb:1" in cbs)
    assert all(len(c.encode("utf-8")) <= MAX_CALLBACK_BYTES for c in cbs)


def test_home_help_callback_opens_help_card_with_settings_home_portal_footer() -> None:
    from yolo_brief.interactive import ALLOWED_STATIC_CALLBACKS

    assert "yolo:help" in ALLOWED_STATIC_CALLBACKS
    db = _seeded_db()
    db.set_user_archetype("phase-d", SoloArchetype.ACTIVE_CHALLENGER)
    bot, channel = _phase_d_bot(db)
    bot.handle_update(_cb("phase-d", "yolo:help"))
    assert channel.call_log[0][0] == "answerCallbackQuery"
    payload = channel.call_log[-1][1]
    assert "이용 가이드" in payload["text"]
    rows = payload["reply_markup"]["inline_keyboard"]
    assert {"yolo:more", "yolo:view:weekend"} <= set(_callbacks(payload["reply_markup"]))
    assert rows[-1] == [{"text": "🧭 통합 구독", "url": "https://t.me/KwMenu_bot?start=from_sub"}]


def test_phase_d_seeds_have_no_bare_home_urls_and_model_rejects_them() -> None:
    import pytest
    from yolo_brief.models import is_bare_home_url

    for cur in SEED_CURATIONS:
        for field in ("action_url", "map_naver_url", "map_kakao_url"):
            assert not is_bare_home_url(getattr(cur, field)), (cur.id, field)
    base = SEED_CURATIONS[0]
    for bad in ("https://map.naver.com/", "https://www.google.com", "https://www.youtube.com/", "https://www.coupang.com/"):
        with pytest.raises(ValueError):
            replace(base, action_url=bad)
    with pytest.raises(ValueError):
        replace(base, map_naver_url="https://map.naver.com")


def test_phase_d_legacy_bare_home_url_rows_are_normalized_on_read() -> None:
    from urllib.parse import quote

    db = _seeded_db()
    target = SEED_CURATIONS[0]
    with db._connect() as conn:  # simulate a legacy production row
        conn.execute(
            "UPDATE yolo_curations SET action_url = ?, map_naver_url = ? WHERE id = ?",
            ("https://map.naver.com/", "https://www.google.com/", target.id),
        )
    cur = db.get_curation(target.id)
    assert cur is not None
    expected = f"https://map.naver.com/p/search/{quote(target.location_name)}"
    assert cur.action_url == expected
    assert cur.map_naver_url == expected
    assert target.id in {c.id for c in db.list_active_curations()}


def test_phase_d_plan_unrecognized_tokens_are_bounded_and_escaped() -> None:
    query, err = parse_plan_command('/plan 2시간 1만원 집 <script>x</script> 바다 "quote"')
    assert err is None and query is not None
    assert query.time_slot == TimeSlot.QUICK_2H
    assert query.budget_cap_krw == 10_000
    assert query.setting == SettingFilter.HOME_ONLY
    assert "<script>x</script>" in query.unrecognized_tokens
    assert "바다" in query.unrecognized_tokens
    assert len(query.unrecognized_tokens) <= 5
    assert sum(len(t) for t in query.unrecognized_tokens) <= 120

    many, _ = parse_plan_command("/plan " + " ".join(f"tok{i}" for i in range(20)))
    assert many is not None and len(many.unrecognized_tokens) == 5

    clean, _ = parse_plan_command("/plan 2시간 1만원 집")
    assert clean is not None and clean.unrecognized_tokens == ()

    _, too_long = parse_plan_command("/plan " + "가" * 199)
    assert too_long is not None
    _, too_many_bytes = parse_plan_command("/plan " + "😀" * 160)
    assert too_many_bytes is not None
    _, ctrl = parse_plan_command("/plan 집\x00")
    assert ctrl is not None

    db = _seeded_db()
    user = db.set_user_archetype("phase-d", SoloArchetype.WELLNESS_DEEPDIVER)
    result = plan_curations(user, db.list_active_curations(), query)
    text, _ = render_plan_card(user, result)
    assert "미인식 조건" in text
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "&quot;quote&quot;" in text
    assert "지원: 무료/1만원/3만원" in text

    # Slim fallback (oversized titles) keeps the escaped notice within TG-01 limits.
    long_items = [replace(c, title="긴제목" * 300) for c in db.list_active_curations()[:3]]
    slim_res = replace(result, items=long_items)
    slim_text, _ = render_plan_card(user, slim_res)
    visible, raw = measure_message(slim_text)
    assert visible <= 1800 and raw <= 3500
    assert "미인식 조건" in slim_text and "<script>" not in slim_text


def test_phase_d_help_command_renders_help_card() -> None:
    bot, channel = _phase_d_bot(_seeded_db())
    bot.handle_update({"message": {"chat": {"id": "phase-d"}, "text": "/help"}})
    payload = channel.call_log[-1][1]
    assert "이용 가이드" in payload["text"]
    assert "/plan 2시간 1만원 집" in payload["text"]
    assert "/weekend" in payload["text"]
    assert "yolo:more" in _callbacks(payload["reply_markup"])


def test_phase_d_interactive_hooks_archetype_and_unsubscribe() -> None:
    db = _seeded_db()
    changed: list[tuple[str, SoloArchetype]] = []
    unsubs: list[str] = []
    bot, _ = _phase_d_bot(
        db,
        on_archetype_changed=lambda cid, arc: changed.append((cid, arc)),
        on_unsubscribe=lambda cid: unsubs.append(cid) or True,
    )
    bot.handle_update(_cb("phase-d", "yolo:set:ROAD_NOMAD"))
    assert changed == [("phase-d", SoloArchetype.ROAD_NOMAD)]
    bot.handle_update(_cb("phase-d", "yolo:unsub:ok"))
    assert unsubs == ["phase-d"]
    assert db.get_user("phase-d").profile_state == ProfileState.UNSUBSCRIBED

    # Platform failure -> local profile stays ACTIVE and the user sees a failure notice.
    db2 = _seeded_db()
    db2.set_user_archetype("phase-d2", SoloArchetype.URBAN_HIPSTER)
    bot2, ch2 = _phase_d_bot(db2, on_unsubscribe=lambda cid: False)
    bot2.handle_update(_cb("phase-d2", "yolo:unsub:ok"))
    assert db2.get_user("phase-d2").profile_state == ProfileState.ACTIVE
    assert "처리하지 못했어요" in ch2.call_log[-1][1]["text"]

    # Standalone runner (no hooks) keeps the old local-only behaviour.
    db3 = _seeded_db()
    db3.set_user_archetype("phase-d3", SoloArchetype.URBAN_HIPSTER)
    bot3, _ = _phase_d_bot(db3)
    bot3.handle_update(_cb("phase-d3", "yolo:unsub:ok"))
    assert db3.get_user("phase-d3").profile_state == ProfileState.UNSUBSCRIBED


def _phase_d_manager(tmp_path):
    import json
    from market_brief.multi_bot_manager import DynamicBotManager
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    class _FakeResp:
        def read(self) -> bytes:
            return json.dumps({"ok": True, "result": {"message_id": 1}}).encode("utf-8")

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    mgr = DynamicBotManager(SubscriptionEngine(MarketBriefDatabase(str(tmp_path / "platform.sqlite3"))))
    yolo_db = YoloDatabase(str(tmp_path / "yolo_brief.sqlite3"))
    return mgr, (lambda req, timeout=10: _FakeResp()), yolo_db


def _mgr_cb(chat_id: int, data: str) -> dict:
    return {
        "callback_query": {
            "id": f"cb_{chat_id}_{data}",
            "from": {"id": chat_id},
            "data": data,
            "message": {"chat": {"id": chat_id}, "message_id": 1},
        }
    }


def test_phase_d_manager_target_config_and_legacy_alias() -> None:
    from market_brief.multi_bot_manager import TARGET_SELECTION_CONFIG, _normalize_yolo_archetype

    codes = [opt["code"] for row in TARGET_SELECTION_CONFIG["yolo_bot"]["options"] for opt in row]
    assert codes == [a.value for a in SoloArchetype]
    assert _normalize_yolo_archetype("GOURMET_NOMAD") == SoloArchetype.ROAD_NOMAD
    assert _normalize_yolo_archetype("cozy_healer") == SoloArchetype.WELLNESS_DEEPDIVER
    assert _normalize_yolo_archetype("URBAN_HIPSTER") == SoloArchetype.URBAN_HIPSTER
    assert _normalize_yolo_archetype("ALL") is None
    assert _normalize_yolo_archetype(None) is None


def test_phase_d_manager_uses_user_targets_and_syncs_ssot(tmp_path) -> None:
    mgr, opener, yolo_db = _phase_d_manager(tmp_path)
    chat = 7820975001
    # Legacy alias in the real router cache seeds the YOLO profile on first callback.
    mgr.router._user_targets[(str(chat), "yolo_bot")] = "COZY_HEALER"
    handled, reason = mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(chat, "yolo:more"), opener=opener)
    assert handled and reason == "yolo_callback_handled"
    assert yolo_db.get_user(str(chat)).archetype == SoloArchetype.WELLNESS_DEEPDIVER

    # Archetype change writes back to the router cache.
    mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(chat, "yolo:set:ACTIVE_CHALLENGER"), opener=opener)
    assert mgr.router._user_targets[(str(chat), "yolo_bot")] == "ACTIVE_CHALLENGER"

    # Unsubscribe goes through the platform engine first.
    calls: list[tuple] = []

    def _fake_unsub(uid, bot_id, actor="USER", reason="USER_STOP"):
        calls.append((uid, bot_id, actor, reason))
        return {"success": True}

    mgr.engine.unsubscribe_bot = _fake_unsub  # type: ignore[method-assign]
    mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(chat, "yolo:unsub:ok"), opener=opener)
    assert calls == [(str(chat), "yolo_bot", "USER", "YOLO_MENU_UNSUB")]
    assert yolo_db.get_user(str(chat)).profile_state == ProfileState.UNSUBSCRIBED


def test_phase_d_manager_unsubscribe_already_cancelled_and_failure(tmp_path) -> None:
    mgr, opener, yolo_db = _phase_d_manager(tmp_path)

    mgr.engine.unsubscribe_bot = lambda *a, **k: {"success": False, "code": "NOT_SUBSCRIBED"}  # type: ignore[method-assign]
    mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(7820975002, "yolo:unsub:ok"), opener=opener)
    assert yolo_db.get_user("7820975002").profile_state == ProfileState.UNSUBSCRIBED

    def _boom(*a, **k):
        raise RuntimeError("db locked")

    mgr.engine.unsubscribe_bot = _boom  # type: ignore[method-assign]
    mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(7820975003, "yolo:unsub:ok"), opener=opener)
    assert yolo_db.get_user("7820975003").profile_state == ProfileState.ACTIVE


# =========================================================================
# Date window / feels-like temperature / live weather (L2)
# =========================================================================
import sqlite3 as _sqlite3
from datetime import date as _date, datetime as _datetime
from pathlib import Path as _Path

import pytest

from yolo_brief.matching import match_curations
from yolo_brief.models import KST, Season, is_curation_valid_on, is_temp_in_range
from yolo_brief.weather_engine import (
    TEMP_BONUS_MAX,
    evaluate_weather_gate,
    fetch_live_weather_snapshot,
    get_temp_advice_ko,
    temperature_bonus,
)
from yolo_brief.web_report import MODE_LIVE_SAFE, MODE_OFFLINE_CATALOG, YoloWebReportGenerator

_SEED_BY_ID = {c.id: c for c in SEED_CURATIONS}
_WINTER_DAY = _date(2026, 12, 20)
_SUMMER_DAY = _date(2026, 7, 15)


def _window_curation(**kw) -> YoloCuration:
    base = dict(
        id="WIN-TEST",
        title="기간 검증",
        summary="요약",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울",
        cost_or_duration="무료",
        action_url="https://example.com",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#1인환영",),
    )
    base.update(kw)
    return YoloCuration(**base)


def test_l2_ymd_date_window_is_inclusive() -> None:
    c = _window_curation(valid_from="2026-12-01", valid_until="2026-12-24")
    assert is_curation_valid_on(c, _date(2026, 12, 1))
    assert is_curation_valid_on(c, _date(2026, 12, 24))
    assert not is_curation_valid_on(c, _date(2026, 11, 30))
    assert not is_curation_valid_on(c, _date(2026, 12, 25))
    assert not is_curation_valid_on(c, _date(2027, 12, 10))
    # empty window => always valid
    assert is_curation_valid_on(_window_curation(), _date(2030, 1, 1))


def test_l2_mmdd_window_wraps_around_new_year() -> None:
    c = _window_curation(valid_from="12-15", valid_until="01-15")
    for d in (_date(2026, 12, 15), _date(2026, 12, 31), _date(2027, 1, 1), _date(2027, 1, 15)):
        assert is_curation_valid_on(c, d), d
    for d in (_date(2026, 12, 14), _date(2027, 1, 16), _date(2027, 6, 1)):
        assert not is_curation_valid_on(c, d), d
    plain = _window_curation(valid_from="10-20", valid_until="11-20")
    assert is_curation_valid_on(plain, _date(2031, 11, 1))
    assert not is_curation_valid_on(plain, _date(2031, 11, 21))


def test_l2_mmdd_window_accepts_feb_29_in_non_leap_years() -> None:
    c = _window_curation(valid_from="02-29", valid_until="03-05")
    assert is_curation_valid_on(c, _date(2028, 2, 29))
    assert is_curation_valid_on(c, _date(2027, 3, 1))
    assert not is_curation_valid_on(c, _date(2027, 2, 28))


@pytest.mark.parametrize(
    "vf,vu",
    [
        ("2026-13-01", "2026-12-31"),
        ("13-01", "12-31"),
        ("02-30", "03-01"),
        ("2026/12/01", "2026/12/31"),
        ("2026-12-01", "12-31"),       # mixed formats
        ("2026-12-31", "2026-12-01"),  # from > until
        ("12-01", ""),                 # only one bound
        ("", "12-31"),
        ("1-5", "2-5"),
    ],
)
def test_l2_malformed_date_window_fails_closed(vf: str, vu: str) -> None:
    with pytest.raises(ValueError):
        _window_curation(valid_from=vf, valid_until=vu)


def test_l2_temp_range_validation_and_none_vs_zero() -> None:
    with pytest.raises(ValueError):
        _window_curation(min_temp_c=10.0, max_temp_c=5.0)
    with pytest.raises(ValueError):
        _window_curation(min_temp_c=float("nan"))
    warm_only = _window_curation(min_temp_c=1.0)
    freezing_ok = _window_curation(max_temp_c=0.0)
    # [DATA-01] None (unknown) never excludes; 0.0 is a real 0°C reading
    assert is_temp_in_range(warm_only, None) is True
    assert is_temp_in_range(warm_only, 0.0) is False
    assert is_temp_in_range(freezing_ok, 0.0) is True
    assert is_temp_in_range(freezing_ok, 0.5) is False


def test_l2_weather_snapshot_defaults_and_gate_handle_none_feels_like() -> None:
    snap = WeatherSnapshot()
    assert snap.feels_like_c is None
    assert snap.pm_grade == "UNKNOWN"

    severe, eff, reason = evaluate_weather_gate(WeatherSnapshot(weather_class=WeatherClass.CLEAR))
    assert (severe, eff) == (False, WeatherClass.CLEAR)
    assert "체감" not in reason

    severe0, eff0, _ = evaluate_weather_gate(
        WeatherSnapshot(weather_class=WeatherClass.CLEAR, feels_like_c=0.0)
    )
    assert (severe0, eff0) == (False, WeatherClass.CLEAR)
    cold = evaluate_weather_gate(WeatherSnapshot(weather_class=WeatherClass.CLEAR, feels_like_c=-10.0))
    assert cold[:2] == (True, WeatherClass.COLD) and "체감 -10°C" in cold[2]
    heat = evaluate_weather_gate(WeatherSnapshot(weather_class=WeatherClass.HEAT))
    assert heat[:2] == (True, WeatherClass.HEAT) and "체감" not in heat[2]


def test_l2_temp_advice_and_bounded_temperature_bonus() -> None:
    assert get_temp_advice_ko(None) == ""
    assert "방한" in get_temp_advice_ko(0.0)
    assert "겉옷" in get_temp_advice_ko(5.0)
    assert "쾌적" in get_temp_advice_ko(15.0)
    assert "수분" in get_temp_advice_ko(30.0)

    indoor = _window_curation(activity_mode=ActivityMode.INDOOR)
    outdoor = _window_curation(activity_mode=ActivityMode.OUTDOOR)
    assert temperature_bonus(indoor, None) == 0.0 and temperature_bonus(outdoor, None) == 0.0
    assert temperature_bonus(indoor, 0.0) == TEMP_BONUS_MAX and temperature_bonus(outdoor, 0.0) == 0.0
    assert temperature_bonus(outdoor, 15.0) == TEMP_BONUS_MAX and temperature_bonus(indoor, 15.0) == 0.0
    assert temperature_bonus(indoor, 30.0) == TEMP_BONUS_MAX and temperature_bonus(outdoor, 30.0) == 0.0
    for t in (-20.0, 0.0, 5.0, 15.0, 25.0, 40.0):
        for c in (indoor, outdoor):
            assert 0.0 <= temperature_bonus(c, t) <= TEMP_BONUS_MAX


def test_l2_sqlite_migration_is_idempotent_and_round_trips_window_temp(tmp_path: _Path) -> None:
    legacy_path = tmp_path / "legacy_l2.sqlite3"
    conn = _sqlite3.connect(legacy_path)
    conn.executescript(
        """
        CREATE TABLE yolo_curations (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, summary TEXT NOT NULL,
            season TEXT NOT NULL, weather_class TEXT NOT NULL DEFAULT 'ALL',
            activity_mode TEXT NOT NULL, location_name TEXT NOT NULL,
            location_area_code TEXT NOT NULL DEFAULT '1100000000',
            cost_or_duration TEXT NOT NULL, action_url TEXT NOT NULL,
            is_fallback INTEGER NOT NULL DEFAULT 0, fallback_for TEXT,
            priority INTEGER NOT NULL DEFAULT 100, is_active INTEGER NOT NULL DEFAULT 1,
            emoji TEXT NOT NULL DEFAULT '✨', created_at TEXT NOT NULL
        );
        CREATE TABLE yolo_curation_archetypes (curation_id TEXT NOT NULL, archetype TEXT NOT NULL,
            PRIMARY KEY (curation_id, archetype));
        CREATE TABLE yolo_curation_solo_tags (curation_id TEXT NOT NULL, solo_tag TEXT NOT NULL,
            PRIMARY KEY (curation_id, solo_tag));
        INSERT INTO yolo_curations (id, title, summary, season, activity_mode, location_name,
            cost_or_duration, action_url, created_at)
        VALUES ('OLD-L2', '레거시', '요약', 'AUTUMN', 'INDOOR', '서울', '무료',
            'https://example.com', '2026-01-01');
        INSERT INTO yolo_curation_archetypes VALUES ('OLD-L2', 'URBAN_HIPSTER');
        INSERT INTO yolo_curation_solo_tags VALUES ('OLD-L2', '#1인환영');
        """
    )
    conn.commit()
    conn.close()

    db = YoloDatabase(legacy_path)
    YoloDatabase(legacy_path)  # second init must not fail (idempotent ALTER TABLE)
    with db._connect() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(yolo_curations)").fetchall()}
    assert {"valid_from", "valid_until", "min_temp_c", "max_temp_c"} <= cols

    legacy = {c.id: c for c in db.list_active_curations()}["OLD-L2"]
    assert (legacy.valid_from, legacy.valid_until) == ("", "")
    assert legacy.min_temp_c is None and legacy.max_temp_c is None

    rt = _window_curation(
        id="RT-L2", valid_from="12-15", valid_until="01-15", min_temp_c=0.0, max_temp_c=None
    )
    db.upsert_curation(rt)
    loaded = {c.id: c for c in db.list_active_curations()}["RT-L2"]
    assert loaded == rt
    assert loaded.min_temp_c == 0.0 and loaded.max_temp_c is None

    db.seed_curations(SEED_CURATIONS)
    seeded = {c.id: c for c in db.list_active_curations()}
    for c in SEED_CURATIONS:
        assert seeded[c.id] == c

    # A malformed window written straight into SQLite hides only that row (fail-closed).
    with db._connect() as c:
        c.execute("UPDATE yolo_curations SET valid_from = '13-45', valid_until = '01-01' WHERE id = 'RT-L2'")
    ids = {c.id for c in db.list_active_curations()}
    assert "RT-L2" not in ids
    assert "OLD-L2" in ids
    db.close()


def _snap(wc: WeatherClass, feels: float) -> WeatherSnapshot:
    if wc == WeatherClass.RAIN:
        return WeatherSnapshot(weather_class=wc, pop_percent=80, precip_mm=8.0, feels_like_c=feels)
    return WeatherSnapshot(weather_class=wc, pop_percent=10, feels_like_c=feels)


@pytest.mark.parametrize("arc", list(SoloArchetype))
@pytest.mark.parametrize("wc", [WeatherClass.CLEAR, WeatherClass.RAIN, WeatherClass.UNKNOWN])
@pytest.mark.parametrize("feels", [0.0, 15.0, 30.0])
@pytest.mark.parametrize("season,day", [(Season.WINTER, _WINTER_DAY), (Season.SUMMER, _SUMMER_DAY)])
def test_l2_pool_coverage_every_archetype_season_temp_weather(
    arc: SoloArchetype, wc: WeatherClass, feels: float, season: Season, day: _date
) -> None:
    user = _active_user(arc)
    snap = _snap(wc, feels)
    res = match_curations(user, SEED_CURATIONS, snapshot=snap, target_season=season, ref_date=day)
    assert len(res.items) >= 3, (arc, wc, feels, season)
    assert res.feels_like_c == feels
    for item in res.items:
        assert is_temp_in_range(item, feels), item.id
        assert is_curation_valid_on(item, day), item.id
        if wc != WeatherClass.CLEAR:
            assert item.activity_mode == ActivityMode.INDOOR, item.id


def test_l2_date_and_temp_gates_are_never_relaxed_by_time_slot() -> None:
    nomad = _active_user(SoloArchetype.ROAD_NOMAD)
    clear = _snap(WeatherClass.CLEAR, 15.0)
    # NOM-AUT-02 (전주향교 은행나무) only between 10-20 and 11-20, even with its own FULL slot selected
    in_window = match_curations(
        nomad, SEED_CURATIONS, snapshot=clear, ref_date=_date(2026, 11, 1),
        time_slot=TimeSlot.FULL_OR_TRIP, limit=50,
    )
    out_window = match_curations(
        nomad, SEED_CURATIONS, snapshot=clear, ref_date=_date(2026, 11, 25),
        time_slot=TimeSlot.FULL_OR_TRIP, limit=50,
    )
    assert "NOM-AUT-02" in {c.id for c in in_window.items}
    assert "NOM-AUT-02" not in {c.id for c in out_window.items}

    urban = _active_user(SoloArchetype.URBAN_HIPSTER)
    dec = match_curations(urban, SEED_CURATIONS, snapshot=clear, ref_date=_date(2026, 12, 10), limit=50)
    jan = match_curations(urban, SEED_CURATIONS, snapshot=clear, ref_date=_date(2027, 1, 10), limit=50)
    assert "URB-WIN-01" in {c.id for c in dec.items}
    assert "URB-WIN-01" not in {c.id for c in jan.items}

    # Temp gate: surf class (min 18°C) hidden at 15°C, shown at 25°C; unknown temp never hides it
    act = _active_user(SoloArchetype.ACTIVE_CHALLENGER)
    for feels, expected in ((15.0, False), (25.0, True)):
        res = match_curations(
            act, SEED_CURATIONS, snapshot=_snap(WeatherClass.CLEAR, feels),
            ref_date=_SUMMER_DAY, time_slot=TimeSlot.FULL_OR_TRIP, limit=50,
        )
        assert ("ACT-SUM-02" in {c.id for c in res.items}) is expected, feels
    unknown_temp = match_curations(
        act, SEED_CURATIONS, snapshot=WeatherSnapshot(weather_class=WeatherClass.CLEAR),
        ref_date=_SUMMER_DAY, limit=50,
    )
    assert "ACT-SUM-02" in {c.id for c in unknown_temp.items}


def test_l2_planner_applies_date_and_temp_gates() -> None:
    act = _active_user(SoloArchetype.ACTIVE_CHALLENGER)
    cold = plan_curations(
        act, SEED_CURATIONS, PlanQuery(), snapshot=_snap(WeatherClass.CLEAR, 15.0),
        ref_date=_SUMMER_DAY, limit=50,
    )
    warm = plan_curations(
        act, SEED_CURATIONS, PlanQuery(), snapshot=_snap(WeatherClass.CLEAR, 25.0),
        ref_date=_SUMMER_DAY, limit=50,
    )
    assert "ACT-SUM-02" not in {c.id for c in cold.items}
    assert "ACT-SUM-02" in {c.id for c in warm.items}

    nomad = _active_user(SoloArchetype.ROAD_NOMAD)
    late = plan_curations(
        nomad, SEED_CURATIONS, PlanQuery(time_slot=TimeSlot.FULL_OR_TRIP),
        snapshot=_snap(WeatherClass.CLEAR, 15.0), ref_date=_date(2026, 11, 25), limit=50,
    )
    assert "NOM-AUT-02" not in {c.id for c in late.items}


def test_l2_web_report_offline_catalog_vs_live_safe() -> None:
    gen = YoloWebReportGenerator()
    nov1 = _datetime(2026, 11, 1, 9, 0, tzinfo=KST)
    nov25 = _datetime(2026, 11, 25, 9, 0, tzinfo=KST)

    offline = gen.render_html(SEED_CURATIONS, season=Season.AUTUMN, generated_at=nov1)
    assert "날씨 확인 필요" in offline
    assert "출발 전 기상·공식 운영정보를 확인하세요" in offline
    assert 'id="NOM-AUT-02"' in offline
    assert 'id="ACT-AUT-01"' in offline  # offline catalog keeps outdoor courses
    offline_late = gen.render_html(SEED_CURATIONS, season=Season.AUTUMN, generated_at=nov25)
    assert 'id="NOM-AUT-02"' not in offline_late

    live = gen.render_html(
        SEED_CURATIONS, season=Season.SUMMER, generated_at=_datetime(2026, 7, 15, 9, 0, tzinfo=KST),
        weather_snapshot=_snap(WeatherClass.CLEAR, 15.0), mode=MODE_LIVE_SAFE,
    )
    assert "날씨 확인 필요" not in live
    assert "체감 15°C" in live and "쾌적" in live
    assert 'id="ACT-SUM-02"' not in live  # min 18°C

    # LIVE_SAFE without a snapshot fails safe to UNKNOWN: no outdoor course
    live_none = gen.render_html(SEED_CURATIONS, season=Season.AUTUMN, generated_at=nov1, mode=MODE_LIVE_SAFE)
    assert "기상 정보 미확인" in live_none
    for c in SEED_CURATIONS:
        if c.activity_mode == ActivityMode.OUTDOOR:
            assert f'id="{c.id}"' not in live_none

    with pytest.raises(ValueError):
        gen.render_html(SEED_CURATIONS, season=Season.AUTUMN, mode="SOMETHING")
    assert MODE_OFFLINE_CATALOG == "OFFLINE_CATALOG"


@pytest.mark.parametrize("feels", [None, 0.0, 30.0])
def test_l2_telegram_card_shows_feels_like_only_when_known(feels) -> None:
    from yolo_brief.channels.telegram_card import (
        MAX_HTML_CHARS,
        MAX_VISIBLE_CHARS,
        render_curation_card,
    )

    user = _active_user(SoloArchetype.URBAN_HIPSTER)
    snap = WeatherSnapshot(weather_class=WeatherClass.CLEAR, pop_percent=10, feels_like_c=feels)
    res = match_curations(user, SEED_CURATIONS, snapshot=snap, target_season=Season.WINTER, ref_date=_WINTER_DAY)
    card, _ = render_curation_card(user, res)
    vis, raw = measure_message(card)
    assert vis <= MAX_VISIBLE_CHARS and raw <= MAX_HTML_CHARS
    if feels is None:
        assert "체감" not in card
    else:
        assert f"체감 {feels:.0f}°C" in card
        assert get_temp_advice_ko(feels) in card


def test_l2_seed_nom_sum_01_replaced_and_event_windows_set() -> None:
    nom = _SEED_BY_ID["NOM-SUM-01"]
    blob = " ".join(
        [nom.title, nom.summary, nom.solo_secrets, *nom.how_to_steps]
        + [f"{t.spot} {t.desc}" for t in nom.timeline]
    )
    assert "바다열차" not in blob and "산타열차" not in blob
    assert "바다부채길" in nom.title and "강릉" in nom.title
    assert nom.action_url.startswith("https://")
    assert nom.activity_mode == ActivityMode.OUTDOOR and nom.season == Season.SUMMER

    assert (_SEED_BY_ID["URB-WIN-01"].valid_from, _SEED_BY_ID["URB-WIN-01"].valid_until) == ("11-01", "12-31")
    assert (_SEED_BY_ID["NOM-AUT-02"].valid_from, _SEED_BY_ID["NOM-AUT-02"].valid_until) == ("10-20", "11-20")
    # Temp ranges are only placed on outdoor courses (indoor coverage stays unconditional)
    for c in SEED_CURATIONS:
        if c.min_temp_c is not None or c.max_temp_c is not None:
            assert c.activity_mode == ActivityMode.OUTDOOR, c.id


class _BoomClient:
    def get_weather(self, area_code: str) -> WeatherSnapshot:
        raise TimeoutError("network down")


def test_l2_live_weather_fetch_fails_safe_to_unknown() -> None:
    from yolo_brief.weather_client import StaticWeatherClient

    snap = fetch_live_weather_snapshot("1100000000", client=_BoomClient())
    assert snap.weather_class == WeatherClass.UNKNOWN
    assert snap.feels_like_c is None
    ok = fetch_live_weather_snapshot(
        "1100000000", client=StaticWeatherClient(_snap(WeatherClass.CLEAR, 3.0))
    )
    assert ok.weather_class == WeatherClass.CLEAR and ok.feels_like_c == 3.0


def test_l2_generate_report_live_mode_and_demo_stays_offline(tmp_path: _Path, monkeypatch) -> None:
    import yolo_bot_runner
    from yolo_brief.weather_client import StaticWeatherClient

    out = yolo_bot_runner.generate_report(
        tmp_path / "live.html", season=Season.WINTER, live_weather=True,
        weather_client=StaticWeatherClient(_snap(WeatherClass.CLEAR, 0.0)),
    )
    text = out.read_text(encoding="utf-8")
    assert "체감 0°C" in text and "날씨 확인 필요" not in text

    failed = yolo_bot_runner.generate_report(
        tmp_path / "failed.html", season=Season.WINTER, live_weather=True, weather_client=_BoomClient(),
    )
    failed_text = failed.read_text(encoding="utf-8")
    assert "기상 정보 미확인" in failed_text
    assert "20°C" not in failed_text

    def _no_network(*_a, **_k):
        raise AssertionError("--demo must stay offline")

    monkeypatch.setattr(yolo_bot_runner, "fetch_live_weather_snapshot", _no_network)
    monkeypatch.setattr("yolo_brief.weather_client.OpenMeteoWeatherClient.get_weather", _no_network)
    assert yolo_bot_runner.run_demo() == 0


def test_l2_platform_previews_have_no_fabricated_clear_20c() -> None:
    root = _Path(__file__).resolve().parents[1]
    for rel in ("market_brief/briefing_service.py", "market_brief/multi_bot_manager.py", "yolo_bot_runner.py"):
        src = (root / rel).read_text(encoding="utf-8")
        assert "feels_like_c=20.0" not in src, rel
        assert "feels_like_c=18.0" not in src, rel
    for rel in ("market_brief/briefing_service.py", "market_brief/multi_bot_manager.py"):
        assert "fetch_live_weather_snapshot(" in (root / rel).read_text(encoding="utf-8"), rel


# --- Batch B: per-user budget cap (max_budget_krw, default None) ---------------

def test_user_max_budget_defaults_none_and_round_trips_db() -> None:
    assert _active_user().max_budget_krw is None
    db = _seeded_db()
    user = db.set_user_archetype("bud-user", SoloArchetype.URBAN_HIPSTER)
    assert user.max_budget_krw is None
    assert db.set_user_max_budget("bud-user", 30_000).max_budget_krw == 30_000
    assert db.set_user_max_budget("bud-user", None).max_budget_krw is None
    try:
        db.set_user_max_budget("bud-user", 12_345)
    except ValueError:
        pass
    else:
        raise AssertionError("non-tier budget must be rejected")


def test_match_curations_budget_cap_only_drops_known_costs_over_cap() -> None:
    cheap = _window_curation(id="BUD-CHEAP", budget_breakdown=(BudgetLine("입장료", 20_000),))
    pricey = _window_curation(id="BUD-PRICEY", budget_breakdown=(BudgetLine("코스", 40_000), BudgetLine("식사", 15_000)))
    unknown = _window_curation(id="BUD-UNKNOWN")
    pool = [cheap, pricey, unknown]
    snap = WeatherSnapshot(weather_class=WeatherClass.CLEAR)
    user = _active_user(SoloArchetype.URBAN_HIPSTER)

    ids = {c.id for c in match_curations(user, pool, snapshot=snap, limit=5).items}
    assert ids == {"BUD-CHEAP", "BUD-PRICEY", "BUD-UNKNOWN"}  # None = no filtering

    capped = replace(user, max_budget_krw=50_000)
    ids = {c.id for c in match_curations(capped, pool, snapshot=snap, limit=5).items}
    assert ids == {"BUD-CHEAP", "BUD-UNKNOWN"}  # 55,000 > 50,000 dropped; unknown kept

    ids = {c.id for c in match_curations(replace(user, max_budget_krw=100_000), pool, snapshot=snap, limit=5).items}
    assert ids == {"BUD-CHEAP", "BUD-PRICEY", "BUD-UNKNOWN"}


def test_more_card_budget_toggle_cycles_and_persists() -> None:
    from yolo_brief.interactive import ALLOWED_BUDGET_CALLBACKS

    assert set(ALLOWED_BUDGET_CALLBACKS) == {"yolo:bud:all", "yolo:bud:30000", "yolo:bud:50000", "yolo:bud:100000"}
    db = _seeded_db()
    db.set_user_archetype("phase-d", SoloArchetype.ACTIVE_CHALLENGER)
    bot, channel = _phase_d_bot(db)
    bot.handle_update(_cb("phase-d", "yolo:more"))
    payload = channel.call_log[-1][1]
    assert "제한없음" in payload["text"]
    assert "yolo:bud:30000" in _callbacks(payload["reply_markup"])
    assert payload["reply_markup"]["inline_keyboard"][-2][0]["callback_data"] == "yolo:view:weekend"

    before = len(channel.call_log)
    bot.handle_update(_cb("phase-d", "yolo:bud:30000", cb_id="cb-bud"))
    assert channel.call_log[before][0] == "answerCallbackQuery"  # [TG-04] ACK precedes the DB write
    assert db.get_user("phase-d").max_budget_krw == 30_000
    payload = channel.call_log[-1][1]
    assert "3만원 이하" in payload["text"]
    assert "yolo:bud:50000" in _callbacks(payload["reply_markup"])
    assert all(len(c.encode("utf-8")) <= MAX_CALLBACK_BYTES for c in _callbacks(payload["reply_markup"]))

    bot.handle_update(_cb("phase-d", "yolo:bud:all", cb_id="cb-bud2"))
    assert db.get_user("phase-d").max_budget_krw is None


# --- 90+ R1: transport_mode (ALL|PUBLIC|CAR) & weekly_limit (1..3) ---------------

def test_user_transport_and_weekly_limit_defaults_clamp_and_round_trip_db(tmp_path: _Path) -> None:
    user = _active_user()
    assert (user.transport_mode, user.weekly_limit) == ("ALL", 3)
    assert replace(user, transport_mode="bogus").transport_mode == "ALL"
    assert replace(user, weekly_limit=9).weekly_limit == 3
    assert replace(user, weekly_limit=0).weekly_limit == 1

    db = _seeded_db()
    db.set_user_archetype("trn-user", SoloArchetype.URBAN_HIPSTER)
    assert db.set_user_transport_mode("trn-user", "public").transport_mode == "PUBLIC"
    assert db.set_user_weekly_limit("trn-user", 1).weekly_limit == 1
    for bad_call in (lambda: db.set_user_transport_mode("trn-user", "BIKE"),
                     lambda: db.set_user_weekly_limit("trn-user", 4)):
        try:
            bad_call()
        except ValueError:
            pass
        else:
            raise AssertionError("invalid value must be rejected")

    # Legacy table without the new columns: additive migration with defaults, idempotent.
    path = tmp_path / "legacy_yolo.sqlite3"
    first = YoloDatabase(str(path))
    first.set_user_archetype("legacy", SoloArchetype.ROAD_NOMAD)
    conn = _sqlite3.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(yolo_users)")}
    conn.close()
    assert {"transport_mode", "weekly_limit"} <= cols
    again = YoloDatabase(str(path))
    loaded = again.get_user("legacy")
    assert (loaded.transport_mode, loaded.weekly_limit) == ("ALL", 3)


def test_match_curations_transport_mode_public_drops_car_only_and_car_is_soft() -> None:
    from yolo_brief.matching import curation_transport_tags

    urban = SettingType.URBAN
    public = _window_curation(id="TRN-PUB", setting=urban, solo_tags=("#1인환영", "#지하철직결"))
    car = _window_curation(id="TRN-CAR", setting=urban, cost_or_duration="자차 · 3시간")
    both = _window_curation(id="TRN-BOTH", setting=urban, cost_or_duration="따릉이/자차 · 3시간")
    untagged = _window_curation(id="TRN-NONE", setting=urban)
    home_car = _window_curation(id="TRN-HOME", setting=SettingType.HOME, solo_tags=("#1인환영", "#드라이브감성"))
    assert curation_transport_tags(public) == {"PUBLIC"}
    assert curation_transport_tags(car) == {"CAR"}
    assert curation_transport_tags(both) == {"PUBLIC", "CAR"}
    pool = [public, car, both, untagged, home_car]
    snap = WeatherSnapshot(weather_class=WeatherClass.CLEAR)
    user = _active_user(SoloArchetype.URBAN_HIPSTER)
    everything = {"TRN-PUB", "TRN-CAR", "TRN-BOTH", "TRN-NONE", "TRN-HOME"}

    ids = lambda u: {c.id for c in match_curations(u, pool, snapshot=snap, limit=5).items}  # noqa: E731
    assert ids(user) == everything
    # PUBLIC: only the explicitly car-only curation is dropped (HOME / untagged / mixed kept).
    assert ids(replace(user, transport_mode="PUBLIC")) == everything - {"TRN-CAR"}
    # CAR: nothing is dropped; car-tagged curations get a bounded ranking bonus.
    car_user = replace(user, transport_mode="CAR")
    assert ids(car_user) == everything
    top2 = [c.id for c in match_curations(car_user, pool, snapshot=snap, limit=2).items]
    assert set(top2) == {"TRN-CAR", "TRN-BOTH"}


def test_seed_pool_keeps_public_and_car_users_supplied() -> None:
    snap = WeatherSnapshot(weather_class=WeatherClass.CLEAR)
    for arc in SoloArchetype:
        for mode in ("PUBLIC", "CAR"):
            user = replace(_active_user(arc), transport_mode=mode)
            assert len(match_curations(user, SEED_CURATIONS, snapshot=snap, ref_date=_date(2026, 10, 10)).items) == 3


def test_match_curations_weekly_limit_defaults_to_user_pref_and_clamps() -> None:
    pool = [_window_curation(id=f"WK-{i}") for i in range(5)]
    snap = WeatherSnapshot(weather_class=WeatherClass.CLEAR)
    user = _active_user(SoloArchetype.URBAN_HIPSTER)
    assert len(match_curations(user, pool, snapshot=snap).items) == 3  # legacy default
    assert len(match_curations(replace(user, weekly_limit=1), pool, snapshot=snap).items) == 1
    assert len(match_curations(replace(user, weekly_limit=2), pool, snapshot=snap).items) == 2
    # An explicit limit (planner / tests) is still honoured as before.
    assert len(match_curations(replace(user, weekly_limit=1), pool, snapshot=snap, limit=5).items) == 5


def test_severe_weather_budget_empty_result_is_explained_not_silent() -> None:
    from yolo_brief.interactive import render_curation_card_explained

    pricey_indoor = _window_curation(
        id="SEV-PRICEY", budget_breakdown=(BudgetLine("전시", 40_000), BudgetLine("식사", 20_000)),
    )
    outdoor = _window_curation(id="SEV-OUT", activity_mode=ActivityMode.OUTDOOR, setting=SettingType.OUTDOOR)
    rain = WeatherSnapshot(weather_class=WeatherClass.RAIN, pop_percent=90, precip_mm=12.0)
    user = replace(_active_user(SoloArchetype.URBAN_HIPSTER), max_budget_krw=30_000)
    res = match_curations(user, [pricey_indoor, outdoor], snapshot=rain)
    assert res.is_severe_weather and res.items == []
    assert "1인 예산 상한(3만원 이하)" in res.empty_reason
    card_html, _ = render_curation_card_explained(user, res)
    assert "3만원 이하" in card_html
    assert "성향을 변경해 보세요" not in card_html

    # Transport preference removing every indoor alternative is explained as well.
    car_indoor = _window_curation(id="SEV-CAR", setting=SettingType.URBAN, cost_or_duration="자차 · 2시간")
    res = match_curations(replace(user, max_budget_krw=None, transport_mode="PUBLIC"), [car_indoor, outdoor], snapshot=rain)
    assert res.items == [] and "이동수단(대중교통)" in res.empty_reason

    # Without a user-fixable cause the legacy behaviour is unchanged (no reason).
    res = match_curations(replace(user, max_budget_krw=None), [outdoor], snapshot=rain)
    assert res.items == [] and res.empty_reason == ""
    clear = match_curations(user, [pricey_indoor], snapshot=WeatherSnapshot(weather_class=WeatherClass.CLEAR))
    assert clear.empty_reason == ""


def test_more_card_transport_and_weekly_toggles_cycle_persist_and_fit() -> None:
    from yolo_brief.interactive import ALLOWED_TRANSPORT_CALLBACKS, ALLOWED_WEEKLY_LIMIT_CALLBACKS

    assert set(ALLOWED_TRANSPORT_CALLBACKS) == {"yolo:trn:all", "yolo:trn:pub", "yolo:trn:car"}
    assert set(ALLOWED_WEEKLY_LIMIT_CALLBACKS) == {"yolo:wk:1", "yolo:wk:2", "yolo:wk:3"}
    db = _seeded_db()
    db.set_user_archetype("phase-d", SoloArchetype.ACTIVE_CHALLENGER)
    bot, channel = _phase_d_bot(db)
    bot.handle_update(_cb("phase-d", "yolo:more"))
    payload = channel.call_log[-1][1]
    assert "이동수단: <b>전체</b>" in payload["text"] and "주간 추천: <b>3개</b>" in payload["text"]
    cbs = _callbacks(payload["reply_markup"])
    assert {"yolo:trn:pub", "yolo:wk:2", "yolo:bud:30000"} <= set(cbs)
    assert payload["reply_markup"]["inline_keyboard"][-2][0]["callback_data"] == "yolo:view:weekend"

    before = len(channel.call_log)
    bot.handle_update(_cb("phase-d", "yolo:trn:pub", cb_id="cb-trn"))
    assert channel.call_log[before][0] == "answerCallbackQuery"  # [TG-04] ACK precedes the DB write
    assert db.get_user("phase-d").transport_mode == "PUBLIC"
    assert "yolo:trn:car" in _callbacks(channel.call_log[-1][1]["reply_markup"])

    before = len(channel.call_log)
    bot.handle_update(_cb("phase-d", "yolo:wk:2", cb_id="cb-wk"))
    assert channel.call_log[before][0] == "answerCallbackQuery"
    assert db.get_user("phase-d").weekly_limit == 2
    payload = channel.call_log[-1][1]
    assert "주간 추천: <b>2개</b>" in payload["text"]
    assert "yolo:wk:1" in _callbacks(payload["reply_markup"])
    for row in payload["reply_markup"]["inline_keyboard"]:
        for b in row:
            if "callback_data" in b:
                assert len(b["callback_data"].encode("utf-8")) <= MAX_CALLBACK_BYTES

    # Unknown values stay rejected (no DB write).
    bot.handle_update(_cb("phase-d", "yolo:wk:9", cb_id="cb-wk9"))
    bot.handle_update(_cb("phase-d", "yolo:trn:bike", cb_id="cb-trnx"))
    assert (db.get_user("phase-d").weekly_limit, db.get_user("phase-d").transport_mode) == (2, "PUBLIC")


def test_dispatch_weekly_briefings_applies_weekly_limit() -> None:
    db = _seeded_db()
    db.set_user_archetype("wk-user", SoloArchetype.URBAN_HIPSTER)
    db.set_user_weekly_limit("wk-user", 1)
    bot, channel = _phase_d_bot(db)
    stats = bot.dispatch_weekly_briefings()
    assert stats["sent"] == 1
    sent = [entry for entry in channel.call_log if entry[0] == "sendMessage"][-1][1]
    guide_row = sent["reply_markup"]["inline_keyboard"][0]
    assert len([b for b in guide_row if b["callback_data"].startswith("yolo:guide:")]) == 1


# --- /plan transport_mode wiring (same asymmetric rule as matching.is_transport_compatible) -------------------
def _transport_pool() -> list[YoloCuration]:
    arc = (SoloArchetype.URBAN_HIPSTER,)
    return [
        _window_curation(id="TR-CAR", archetypes=arc, setting=SettingType.URBAN, solo_tags=("#1인환영", "#드라이브")),
        _window_curation(id="TR-PUB", archetypes=arc, setting=SettingType.URBAN, solo_tags=("#1인환영", "#지하철")),
        _window_curation(id="TR-BOTH", archetypes=arc, setting=SettingType.URBAN,
                         solo_tags=("#1인환영", "#드라이브", "#지하철")),
        _window_curation(id="TR-NONE", archetypes=arc, setting=SettingType.URBAN),
        _window_curation(id="TR-HOME", archetypes=arc, setting=SettingType.HOME, solo_tags=("#1인환영", "#드라이브")),
    ]


def _transport_user(mode: str) -> YoloUserProfile:
    return replace(_active_user(SoloArchetype.URBAN_HIPSTER), transport_mode=mode)


def test_plan_transport_public_drops_car_only_and_car_all_keep_everything() -> None:
    pool = _transport_pool()
    ids = lambda mode: {c.id for c in plan_curations(_transport_user(mode), pool, PlanQuery(), limit=50).items}
    everything = {"TR-CAR", "TR-PUB", "TR-BOTH", "TR-NONE", "TR-HOME"}
    assert ids("PUBLIC") == everything - {"TR-CAR"}
    assert ids("CAR") == everything
    assert ids("ALL") == everything


def test_plan_transport_default_user_is_backward_compatible() -> None:
    pool = _transport_pool()
    legacy = plan_curations(_active_user(SoloArchetype.URBAN_HIPSTER), pool, PlanQuery(), limit=50)
    assert {c.id for c in legacy.items} == {c.id for c in pool}
