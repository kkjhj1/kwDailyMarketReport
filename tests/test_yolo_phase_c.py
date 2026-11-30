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
    assert len(rows) == 4
    assert sum(len(r) for r in rows) == 8
    assert "url" in rows[0][0]
    assert [b["callback_data"] for b in rows[1]] == [f"yolo:guide:{i.id}" for i in match.items[:3]]
    assert [b["callback_data"] for b in rows[2]] == ["yolo:view:next", "yolo:plan:all"]
    assert [b["callback_data"] for b in rows[3]] == ["yolo:view:saved", "yolo:more"]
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
