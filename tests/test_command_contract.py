"""[BOT-STD-02] Phase A command contract for all 8 bots.

- `OFFICIAL_BOT_COMMANDS`: <= 7 per bot, unique, `start`/`menu`/`settings`/`help` mandatory.
- Standalone command lists == manager lists; every advertised command reaches a real (non-fallback) handler,
  `@BotName` suffix included.
- `/settings` and `/help` are dedicated screens (different from Home, own back/home callback, <= 64-byte
  callbacks); `/menu` is always Home; first-time `/start` -> onboarding, configured `/start` -> Home.

Token-free: fake/dry-run channels and `:memory:` / pytest temp DBs only.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from market_brief.multi_bot_manager import (
    KIDS_DISPATCH_COMMANDS,
    OFFICIAL_BOT_COMMANDS,
    SILVER_DISPATCH_COMMANDS,
    YOLO_DISPATCH_COMMANDS,
    MultiBotInteractionRouter,
    brief_public_screen,
)

EXPECTED_BOTS = {
    "menu_bot", "brief_bot", "travel_bot", "admission_bot",
    "chungyak_bot", "kids_bot", "silver_bot", "yolo_bot",
}
CORE = {"start", "menu", "settings", "help"}
TARGET_COMMANDS = {
    "menu_bot": {"start", "menu", "settings", "help", "subs", "category", "support"},
    "brief_bot": {"start", "menu", "settings", "help", "briefing", "market", "watch"},
    "travel_bot": {"start", "menu", "settings", "help", "search", "watch"},
    "admission_bot": {"start", "menu", "settings", "help", "todo", "events", "guide"},
    "chungyak_bot": {"start", "menu", "settings", "help", "custom", "today", "cal"},
    "kids_bot": {"start", "menu", "settings", "help", "fever", "hospital", "weekend"},
    "silver_bot": {"start", "menu", "settings", "help", "parents", "bookmarks"},
    "yolo_bot": {"start", "menu", "settings", "help", "weekend", "plan", "ott"},
}


def _names(bot_id: str) -> list[str]:
    return [c["command"] for c in OFFICIAL_BOT_COMMANDS[bot_id]]


def _callbacks(markup: Any) -> list[str]:
    rows = markup.get("inline_keyboard", []) if isinstance(markup, dict) else (markup or [])
    return [b["callback_data"] for row in rows for b in row if "callback_data" in b]


def _assert_callbacks_ok(markup: Any) -> None:
    for data in _callbacks(markup):
        assert 1 <= len(data.encode("utf-8")) <= 64, data


class RecordingChannel:
    """Fake Telegram channel shared by kids / silver (send / edit / answer)."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def answer_callback_query(self, callback_query_id, text="", **_: Any):
        self.calls.append(("answer", callback_query_id))
        return True

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None, **_: Any):
        self.calls.append(("edit", chat_id, text, reply_markup))
        return True

    def send_message(self, chat_id, text, reply_markup=None, **_: Any):
        self.calls.append(("send", chat_id, text, reply_markup))
        return 1

    def last(self) -> tuple[str, Any]:
        view = [c for c in self.calls if c[0] in ("send", "edit")][-1]
        return view[2], view[3]


# =============================================================================
# 1. all_bots_have_core_commands
# =============================================================================


def test_all_bots_have_core_commands():
    assert set(OFFICIAL_BOT_COMMANDS) == EXPECTED_BOTS
    for bot_id, commands in OFFICIAL_BOT_COMMANDS.items():
        names = [item["command"] for item in commands]
        assert len(names) <= 7, bot_id
        assert len(names) == len(set(names)), bot_id
        assert CORE <= set(names), bot_id
        assert set(names) == TARGET_COMMANDS[bot_id], bot_id
        assert names[0] == "start" and names[1] == "menu", bot_id


# =============================================================================
# 2. official_commands_match_runtime
# =============================================================================


def test_standalone_lists_match_manager_lists():
    import portal_bot_runner
    from admission_brief.channels.telegram import ADMISSION_BOT_COMMANDS
    from kids_compass.channels.telegram import KIDS_COMMANDS
    from silver_care.channels.telegram import SILVER_COMMANDS
    from yolo_brief.channels.telegram_card import YOLO_COMMANDS

    assert list(portal_bot_runner.PORTAL_BOT_COMMANDS) == OFFICIAL_BOT_COMMANDS["menu_bot"]
    assert list(ADMISSION_BOT_COMMANDS) == OFFICIAL_BOT_COMMANDS["admission_bot"]
    assert list(KIDS_COMMANDS) == OFFICIAL_BOT_COMMANDS["kids_bot"]
    assert list(SILVER_COMMANDS) == OFFICIAL_BOT_COMMANDS["silver_bot"]
    assert list(YOLO_COMMANDS) == OFFICIAL_BOT_COMMANDS["yolo_bot"]


def test_manager_dispatch_tables_cover_official_commands():
    from chungyak_brief.interactive_bot import COMMANDS_ALL, COMMANDS_HUB

    assert {"/" + n for n in _names("yolo_bot")} <= YOLO_DISPATCH_COMMANDS
    assert {"/curation", "/yolo"} <= YOLO_DISPATCH_COMMANDS  # hidden /weekend aliases
    assert {"/" + n for n in _names("silver_bot")} <= SILVER_DISPATCH_COMMANDS
    # kids `/start`·`/menu` are routed by their own (active subscriber / profile) branch
    assert {"/" + n for n in _names("kids_bot")} - {"/start", "/menu"} <= KIDS_DISPATCH_COMMANDS
    assert {"/child", "/preg", "/food", "/dday", "/cancel"} <= KIDS_DISPATCH_COMMANDS
    assert COMMANDS_HUB == ("/start", "/menu")
    assert {"/" + n for n in _names("chungyak_bot")} <= set(COMMANDS_ALL)
    assert {"/regular", "/radar", "/profile", "/list"} <= set(COMMANDS_ALL)


@pytest.mark.parametrize("suffix", ["", "@KwMenu_bot"])
def test_official_commands_match_runtime_menu_bot(suffix):
    from portal_bot_runner import match_menu_action

    expected = {"start": "START", "menu": "START", "settings": "SETTINGS", "help": "HELP",
                "subs": "SUBS", "category": "CAT", "support": "SUPPORT"}
    for name in _names("menu_bot"):
        assert match_menu_action(f"/{name}{suffix}") == expected[name]
    assert match_menu_action(f"/tiers{suffix}") == "TIER"  # hidden legacy alias


@pytest.mark.parametrize("suffix", ["", "@KwAptApply_bot"])
def test_official_commands_match_runtime_chungyak(suffix):
    from chungyak_brief.channels.telegram import ChungyakTelegramChannel
    from chungyak_brief.interactive_bot import ChungyakInteractiveBot
    from chungyak_brief.storage.db import ChungyakDatabase

    db = ChungyakDatabase(":memory:")
    try:
        bot = ChungyakInteractiveBot(db=db, channel=ChungyakTelegramChannel(token="", dry_run=True))
        for name in _names("chungyak_bot") + ["regular"]:
            res = bot.handle_update({"message": {"chat": {"id": "u1", "type": "private"}, "text": f"/{name}{suffix}"}})
            assert res == f"/{name}", name
    finally:
        db.close()


@pytest.mark.parametrize("suffix", ["", "@KwEduBot"])
def test_official_commands_match_runtime_admission(suffix):
    from admission_brief.channels.telegram import TelegramChannel
    from admission_brief.interactive_bot import AdmissionInteractiveBot
    from admission_brief.storage.db import AdmissionDatabase

    db = AdmissionDatabase(db_path=":memory:")
    bot = AdmissionInteractiveBot(channel=MagicMock(spec=TelegramChannel), db=db)
    with patch.object(bot, "_send_main_menu_fallback", side_effect=AssertionError("unknown fallback")):
        for name in _names("admission_bot") + ["glossary", "hot", "recap", "fact", "grade", "region", "briefing"]:
            bot.handle_update({"message": {"chat": {"id": 4242, "first_name": "A"}, "text": f"/{name}{suffix}"}})


def test_official_commands_match_runtime_travel():
    from travel_brief.interactive import TravelInteractiveHandler

    with patch("travel_brief.interactive.TelegramChannel"):
        h = TravelInteractiveHandler(bot_token="dummy_token")
    h.tg = MagicMock()
    h.tg.send_text.return_value = "77"
    try:
        expected = {
            "start": "travel_start", "menu": "travel_menu", "search": "travel_guide",
            "watch": "travel_watch_unavailable", "settings": "travel_watch_unavailable", "help": "travel_help",
        }
        for name in _names("travel_bot"):
            for suffix in ("", "@KwTravelBot"):
                assert h.handle_text_message("c1", 1, "u1", f"/{name}{suffix}") == (True, expected[name])
    finally:
        h.shutdown()


# =============================================================================
# Per-bot fixtures for screen-level checks
# =============================================================================


@pytest.fixture
def kids_bot():
    from kids_compass.collector import seed_all
    from kids_compass.interactive_bot import KidsCompassInteractiveBot
    from kids_compass.storage.db import KidsCompassDatabase

    now = datetime(2026, 11, 9, 9, 0)
    db = KidsCompassDatabase(":memory:")
    seed_all(db, now.date())
    ch = RecordingChannel()
    yield KidsCompassInteractiveBot(ch, db, clock=lambda: now), ch, db
    db.close()


@pytest.fixture
def silver_bot():
    from silver_care.fixtures.seed_benefits import SEED_BENEFITS
    from silver_care.interactive import SilverCareInteractiveBot
    from silver_care.storage.db import SilverCareDatabase

    db = SilverCareDatabase(":memory:")
    db.upsert_benefits(SEED_BENEFITS)
    ch = RecordingChannel()
    yield SilverCareInteractiveBot(ch, db, ref_year=2026), ch, db
    db.close()


@pytest.fixture
def yolo_bot():
    from yolo_brief.channels.telegram import YoloTelegramChannel
    from yolo_brief.fixtures.seed_curations import SEED_CURATIONS
    from yolo_brief.interactive import YoloInteractiveBot
    from yolo_brief.models import WeatherClass, WeatherSnapshot
    from yolo_brief.storage.db import YoloDatabase

    db = YoloDatabase(":memory:")
    db.seed_curations(SEED_CURATIONS)
    ch = YoloTelegramChannel(token="", dry_run=True)
    bot = YoloInteractiveBot(db=db, channel=ch, default_weather=WeatherSnapshot(weather_class=WeatherClass.CLEAR))
    yield bot, ch, db


def _yolo_last(ch) -> tuple[str, Any]:
    payload = ch.call_log[-1][1]
    return payload["text"], payload.get("reply_markup")


@pytest.fixture
def brief_router(tmp_path: Path):
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    db = MarketBriefDatabase(db_path=str(tmp_path / "platform.sqlite3"))
    engine = SubscriptionEngine(db)
    router = MultiBotInteractionRouter(engine)
    member = "700000501"
    engine.attempt_subscribe(member, "brief_bot", full_name="Member")
    return router, engine, member


# =============================================================================
# 3. settings_and_help_dedicated_routes (+ start/menu Home contract)
# =============================================================================


def test_settings_and_help_dedicated_routes_menu_bot():
    from portal_bot_runner import render_start_or_home
    from portal_hub.interactive import render_help_view, render_main_menu, render_settings_view
    from portal_hub.models import UserProfile, UserTier

    user = UserProfile(user_id=1, chat_id=1, first_name="T", tier=UserTier.FREE)
    home_text, home_kb = render_main_menu(user, {})
    settings_text, settings_kb = render_settings_view(user, {})
    help_text, help_kb = render_help_view()
    assert settings_text != home_text and help_text != home_text
    for kb in (settings_kb, help_kb):
        assert "nav:main" in _callbacks(kb)
        _assert_callbacks_ok(kb)
    # first-time /start -> onboarding; /menu & re-visit -> Home
    user.is_new = True
    onboarding_text, onboarding_kb = render_start_or_home("/start", user, {})
    assert onboarding_text != home_text and "cat:home" in _callbacks(onboarding_kb)
    assert render_start_or_home("/menu", user, {})[0] == home_text
    user.is_new = False
    assert render_start_or_home("/start", user, {})[0] == home_text


def test_settings_and_help_dedicated_routes_brief_bot(brief_router):
    router, engine, member = brief_router
    start = router.handle_interaction("brief_bot", member, text="/start")
    menu = router.handle_interaction("brief_bot", member, text="/menu@KwDailyMarketInfo_bot")
    settings = router.handle_interaction("brief_bot", member, text="/settings")
    help_ = router.handle_interaction("brief_bot", member, text="/help")
    assert start["screen"] == menu["screen"] == "brief_home"
    assert menu["reply_html"] == start["reply_html"] and menu["inline_keyboard"] == start["inline_keyboard"]
    assert (settings["screen"], settings["result_code"]) == ("brief_settings", "BRIEF_SETTINGS")
    assert (help_["screen"], help_["result_code"]) == ("brief_help", "BRIEF_HELP")
    for out in (settings, help_):
        assert out["reply_html"] != menu["reply_html"]
        assert "info:home:brief_bot" in _callbacks(out["inline_keyboard"])
        _assert_callbacks_ok(out["inline_keyboard"])
    # nav buttons route to the same screens
    for cb, screen in (("info:home:brief_bot", "brief_home"), ("info:settings:brief_bot", "brief_settings"),
                       ("info:help:brief_bot", "brief_help")):
        assert router.handle_interaction("brief_bot", member, callback_data=cb)["screen"] == screen
    # subscriber-only dedicated handlers
    assert router.handle_interaction("brief_bot", member, text="/briefing")["result_code"] == "BRIEF_BRIEFING"
    assert router.handle_interaction("brief_bot", member, text="/market")["result_code"] == "BRIEF_MARKET"
    assert router.handle_interaction("brief_bot", member, text="/watch")["result_code"] == "WATCH_HOME"
    assert router.handle_interaction("brief_bot", member, text="/alert")["result_code"] == "WATCH_HOME"


def test_brief_guest_core_screens_never_subscribe_or_lock(brief_router):
    router, engine, _ = brief_router
    guest = "700000502"
    for text, screen in (("/menu", "brief_home"), ("/settings", "brief_settings"), ("/help", "brief_help")):
        out = router.handle_interaction("brief_bot", guest, text=text)
        assert out["screen"] == screen
        assert out["result_code"] not in {"SUBSCRIBED", "ALREADY_SUBSCRIBED", "NOT_SUBSCRIBED_LOCKED"}
        assert "info:sub:brief_bot" in _callbacks(out["inline_keyboard"])
        assert not any(c.startswith("mbw:") for c in _callbacks(out["inline_keyboard"]))
    assert not engine.is_user_subscribed(guest, "brief_bot")
    # data commands stay locked for guests
    assert router.handle_interaction("brief_bot", guest, text="/briefing")["result_code"] == "NOT_SUBSCRIBED_LOCKED"
    assert router.handle_interaction("brief_bot", guest, text="/watch")["result_code"] == "WATCH_REQUIRES_SUBSCRIPTION"
    # first-time /start -> onboarding/subscription
    assert router.handle_interaction("brief_bot", guest, text="/start")["result_code"] == "SUBSCRIBED"
    assert brief_public_screen("travel_bot", "/menu", None) is None


def test_settings_and_help_dedicated_routes_kids_bot(kids_bot):
    bot, ch, db = kids_bot
    chat = 7

    def send(text):
        bot.handle_update({"message": {"chat": {"id": chat}, "text": text}})
        return ch.last()

    new_home = send("/start")
    assert "k:ob:c" in _callbacks(new_home[1])  # unregistered Home = register-first onboarding
    assert send("/menu@KidsBot") == new_home
    settings, help_ = send("/settings"), send("/help@KidsBot")
    for text, kb in (settings, help_):
        assert text != new_home[0]
        assert "k:home" in _callbacks(kb) or "k:set" in _callbacks(kb)
        _assert_callbacks_ok(kb)
    assert "이용 가이드" in help_[0] and "k:home" in _callbacks(help_[1])
    db.add_child(chat, "콩이", "2024-01-01", 10.0)
    home = send("/start")
    assert "k:ob:c" not in _callbacks(home[1]) and send("/menu") == home


def test_settings_and_help_dedicated_routes_silver_bot(silver_bot):
    bot, ch, _ = silver_bot
    chat = 9

    def send(text):
        bot.handle_update({"message": {"chat": {"id": chat}, "text": text}})
        return ch.last()

    home = send("/start")
    assert send("/menu@SilverBot") == home
    settings, help_ = send("/settings"), send("/help")
    for text, kb in (settings, help_):
        assert text != home[0]
        assert "SC:m" in _callbacks(kb)
        _assert_callbacks_ok(kb)
    assert "내 설정" in settings[0] and "SC:wk" in _callbacks(settings[1])
    assert "이용 가이드" in help_[0] and "SC:set" in _callbacks(help_[1])
    # nav callbacks
    bot.handle_update({"callback_query": {"id": "c1", "data": "SC:set", "message": {"message_id": 3, "chat": {"id": chat}}}})
    assert ch.last()[0] == settings[0]
    bot.handle_update({"callback_query": {"id": "c2", "data": "SC:hlp", "message": {"message_id": 3, "chat": {"id": chat}}}})
    assert ch.last()[0] == help_[0]


def test_settings_and_help_dedicated_routes_yolo_bot(yolo_bot):
    from yolo_brief.models import SoloArchetype

    bot, ch, db = yolo_bot
    chat = "yolo-1"

    def send(text):
        bot.handle_update({"message": {"chat": {"id": chat}, "text": text}})
        return _yolo_last(ch)

    onboarding = send("/start")
    assert send("/menu") == onboarding  # unconfigured: Home == onboarding
    db.set_user_archetype(chat, SoloArchetype.URBAN_HIPSTER)
    home = send("/start")
    assert home[0] != onboarding[0] and "yolo:more" in _callbacks(home[1])
    home_title = home[0].splitlines()[0]  # items rotate (seen-item tracking): compare the card identity
    for alias in ("/menu@KwYoloBot", "/curation", "/weekend"):  # `/curation` = hidden /weekend alias
        text, kb = send(alias)
        assert text.splitlines()[0] == home_title and "yolo:more" in _callbacks(kb), alias
    settings, help_ = send("/settings"), send("/help")
    assert "설정·더보기" in settings[0] and "yolo:view:weekend" in _callbacks(settings[1])
    assert "이용 가이드" in help_[0] and "yolo:more" in _callbacks(help_[1])
    for text, kb in (settings, help_):
        assert text != home[0]
        _assert_callbacks_ok(kb)


def test_settings_and_help_dedicated_routes_admission_bot():
    from admission_brief.channels.telegram import TelegramChannel
    from admission_brief.interactive_bot import AdmissionInteractiveBot, build_main_menu_inline_keyboard
    from admission_brief.models import TargetGrade, legacy_target_grade_to_stage_level
    from admission_brief.storage.db import AdmissionDatabase

    db = AdmissionDatabase(db_path=":memory:")
    ch = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=ch, db=db)

    def send(text):
        ch.reset_mock()
        bot.handle_update({"message": {"chat": {"id": 31, "first_name": "A"}, "text": text}})
        return ch.send_message.call_args[0][1], ch.send_message.call_args[1].get("reply_markup")

    onboarding = send("/start")
    assert "자녀분의 현재 학년" in onboarding[0]
    menu = send("/menu@KwEduBot")
    assert menu[1] == build_main_menu_inline_keyboard() and "메인 메뉴" in menu[0]
    settings, help_ = send("/settings"), send("/help")
    assert "맞춤 알림 설정 현황" in settings[0] and "간편 사용 안내" in help_[0]
    for text, kb in (settings, help_):
        assert text != menu[0]
        _assert_callbacks_ok(kb)
    profile = db.get_subscriber("31")
    profile.target_grade = TargetGrade.MIDDLE
    profile.education_stage, profile.grade_level = legacy_target_grade_to_stage_level(TargetGrade.MIDDLE)
    db.upsert_subscriber(profile)
    assert send("/start") == menu  # configured parent -> Home


def test_settings_and_help_dedicated_routes_chungyak_bot():
    from chungyak_brief.channels.telegram import ChungyakTelegramChannel
    from chungyak_brief.interactive_bot import HELP_TEXT, ChungyakInteractiveBot
    from chungyak_brief.storage.db import ChungyakDatabase

    db = ChungyakDatabase(":memory:")
    try:
        ch = ChungyakTelegramChannel(token="", dry_run=True)
        bot = ChungyakInteractiveBot(db=db, channel=ch)

        def send(text):
            bot.handle_update({"message": {"chat": {"id": "c1", "type": "private"}, "text": text}})
            view = [p for m, p in ch.call_log if m in ("editMessageText", "sendMessage")][-1]
            return view["text"], view.get("reply_markup")

        home = send("/start")
        assert send("/menu") == home
        settings, help_ = send("/settings"), send("/help")
        assert help_[0] == HELP_TEXT
        for text, kb in (settings, help_):
            assert text != home[0]
            assert _callbacks(kb)
            _assert_callbacks_ok(kb)
    finally:
        db.close()


def test_settings_and_help_dedicated_routes_travel_bot(tmp_path: Path):
    from travel_brief.interactive import TravelInteractiveHandler
    from travel_brief.storage.db import TravelBriefDatabase

    db = TravelBriefDatabase(db_path=str(tmp_path / "travel.sqlite3"))
    with patch("travel_brief.interactive.TelegramChannel"):
        h = TravelInteractiveHandler(bot_token="dummy_token", db=db)
    h.tg = MagicMock()
    h.tg.send_text.return_value = "77"
    try:
        assert h.handle_text_message("c9", 1, "u9", "/start") == (True, "travel_start")  # first visit
        assert h.handle_text_message("c9", 1, "u9", "/settings") == (True, "travel_settings")
        assert h.handle_text_message("c9", 1, "u9", "/help") == (True, "travel_help")
        assert h.handle_text_message("c9", 1, "u9", "/menu") == (True, "travel_menu")
        db.set_weekly_brief_enabled("c9", True)  # saved preference -> configured user
        assert h.handle_text_message("c9", 1, "u9", "/start") == (True, "travel_start_home")
    finally:
        h.shutdown()
