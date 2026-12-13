from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kids_compass.interactive_bot import KidsCompassInteractiveBot
from kids_compass.models import AgeGroup
from kids_compass.storage.db import KidsCompassDatabase
from kids_compass.web_guide import render_guide_html


class Channel:
    def __init__(self):
        self.calls = []

    def answer_callback_query(self, callback_query_id, text=""):
        self.calls.append(("answer", callback_query_id))

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.calls.append(("edit", chat_id, text, reply_markup))
        return True

    def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.calls.append(("send", chat_id, text, reply_markup))

    @property
    def last(self):
        return next(call for call in reversed(self.calls) if call[0] in {"edit", "send"})


def _callbacks(markup):
    return [button["callback_data"] for row in (markup or {}).get("inline_keyboard", [])
            for button in row if "callback_data" in button]


def _tap(bot, data, chat_id=7):
    bot.handle_update({
        "callback_query": {
            "id": "top2-cb",
            "data": data,
            "message": {"message_id": 55, "chat": {"id": chat_id}},
        }
    })


def _say(bot, text, chat_id=7):
    bot.handle_update({"message": {"chat": {"id": chat_id}, "text": text}})


def test_kids_preview_uses_live_callbacks_and_elementary_low_mapping():
    from market_brief.multi_bot_manager import MultiBotInteractionRouter

    router = MultiBotInteractionRouter(SimpleNamespace())
    bot = SimpleNamespace(bot_id="kids_bot")
    seen = []

    def picks(db, age_group, *args, **kwargs):
        seen.append(age_group)
        return []

    with patch("kids_compass.collector.recommend_weekend_picks", side_effect=picks):
        preview = router._render_and_store_briefing(bot, "ELEMENTARY_LOW", "", "", ("test",))

    assert seen == [AgeGroup.ELEMENTARY]
    callbacks = [button["callback_data"] for row in preview["inline_keyboard"] for button in row]
    assert "k:fvr" in callbacks and "k:hsp" in callbacks
    assert "k:fv:m" not in callbacks and "k:hp:m" not in callbacks


def test_manager_start_routes_home_only_for_active_or_profile_user():
    from market_brief.multi_bot_manager import DynamicBotManager

    engine = MagicMock()
    engine.db.db_path = ":memory:"
    engine.is_user_subscribed.return_value = False
    manager = DynamicBotManager(engine, router=MagicMock())
    update = {"message": {"chat": {"id": 7}, "text": "/start"}}

    fake_kids_db = MagicMock()
    fake_kids_db.has_active_profile.return_value = False
    with patch("kids_compass.collector.seed_all"), \
         patch("kids_compass.storage.db.KidsCompassDatabase", return_value=fake_kids_db), \
         patch("kids_compass.interactive_bot.KidsCompassInteractiveBot.handle_update") as handle:
        assert manager._dispatch_kids_bot_update("1:A", update) == (False, "not_kids_interactive_event")
        assert handle.call_count == 0

        engine.is_user_subscribed.return_value = True
        assert manager._dispatch_kids_bot_update("1:A", update) == (True, "kids_home_handled")
        assert handle.call_count == 1
        update["message"]["text"] = "/menu@KidsBot"
        assert manager._dispatch_kids_bot_update("1:A", update) == (True, "kids_home_handled")
        assert handle.call_count == 2

    engine.is_user_subscribed.return_value = False
    fake_kids_db.has_active_profile.return_value = True
    update["message"]["text"] = "/start"
    with patch("kids_compass.collector.seed_all"), \
         patch("kids_compass.storage.db.KidsCompassDatabase", return_value=fake_kids_db), \
         patch("kids_compass.interactive_bot.KidsCompassInteractiveBot.handle_update") as handle:
        assert manager._dispatch_kids_bot_update("1:A", update) == (True, "kids_home_handled")
        assert handle.call_count == 1


def test_child_weight_edit_and_fever_quick_weight_persist():
    db = KidsCompassDatabase(":memory:")
    channel = Channel()
    try:
        child_id = db.add_child(7, "콩이", "2024-01-01")
        bot = KidsCompassInteractiveBot(channel, db)

        _tap(bot, f"k:ch:w:{child_id}")
        assert f"k:ch:ws:{child_id}:5" in _callbacks(channel.last[3])
        assert "1.0 ~ 100.0kg" in channel.last[2]
        _say(bot, "12.4")
        assert db.get_child(child_id, 7).weight_kg == 12.4
        assert "12.4kg" in channel.last[2]

        second_id = db.add_child(7, "별이", "2024-01-01")
        _tap(bot, f"k:fvr:cw:{second_id}:9")
        assert db.get_child(second_id, 7).weight_kg == 9.0
    finally:
        db.close()


def test_guide_bot_return_button_escapes_url_and_dynamic_content():
    item = {"title": "<script>alert(1)</script>", "summary": "A & B", "detail": {}}
    linked = render_guide_html(item, "https://t.me/kids_compass")
    assert '<a href="https://t.me/kids_compass">🤖 키즈 나침반 구독으로 돌아가기</a>' in linked
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in linked
    assert "<script>" not in linked

    fallback = render_guide_html(item, 'javascript:alert("x")')
    assert "history.back()" in fallback
    assert 'javascript:alert("x")' not in fallback
