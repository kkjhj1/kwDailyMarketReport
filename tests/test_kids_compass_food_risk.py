from datetime import datetime

from kids_compass.channels.telegram import (
    fits_limits,
    format_food_detail_html,
    format_food_hub_html,
    format_food_list_html,
)
from kids_compass.collector import seed_all
from kids_compass.food_safety import (
    FOOD_ITEMS,
    evaluate_food_for_child,
    get_food,
    list_risk_foods,
)
from kids_compass.interactive_bot import (
    KidsCompassInteractiveBot,
    build_food_hub_keyboard,
    build_food_list_keyboard,
)
from kids_compass.storage.db import KidsCompassDatabase


NOW = datetime(2026, 11, 21, 21, 0, 0)


class FakeChannel:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.acks = []

    def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.sent.append((chat_id, text, reply_markup))
        return len(self.sent)

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edits.append((chat_id, message_id, text, reply_markup))
        return True

    def answer_callback_query(self, callback_query_id, text=""):
        self.acks.append(callback_query_id)
        return True


def _buttons(markup):
    return [button for row in markup["inline_keyboard"] for button in row]


def _tap(bot, data, n=1):
    bot.handle_update({
        "callback_query": {"id": f"risk-{n}", "data": data,
                           "message": {"chat": {"id": 7}, "message_id": 100}},
    })


def test_new_food_risks_separate_child_and_pregnancy_rules():
    assert len(FOOD_ITEMS) == 38
    assert get_food("honey_bakery").risk_level == "FORBIDDEN_UNDER_12M"
    assert get_food("honey_bakery").pregnancy_risk == "SAFE"

    raw = get_food("raw_seafood_meat")
    assert raw.risk_level == "RAW_UNDERCOOKED"
    assert evaluate_food_for_child(raw, 40)[0] == "CAUTION"
    assert evaluate_food_for_child(raw, 40, True)[0] == "BLOCKED"

    alcohol = get_food("alcohol")
    assert evaluate_food_for_child(alcohol, 240)[0] == "BLOCKED"
    assert evaluate_food_for_child(alcohol, 240, True)[0] == "BLOCKED"

    dairy = get_food("unpasteurized_dairy")
    assert dairy.pregnancy_risk == "AVOID"
    assert evaluate_food_for_child(dairy, 40, True)[0] == "BLOCKED"

    mercury = get_food("high_mercury_fish")
    assert mercury.pregnancy_risk == "AVOID"
    assert "저수은" in mercury.safety_warning
    assert evaluate_food_for_child(mercury, 40, True)[0] == "BLOCKED"
    assert evaluate_food_for_child(get_food("white_fish"), 40, True)[0] == "INFO"

    juice = get_food("pure_fruit_juice")
    assert juice.risk_level == "LIMIT"
    assert evaluate_food_for_child(juice, 9)[0] == "BLOCKED"
    assert evaluate_food_for_child(juice, 40, True)[0] == "INFO"


def test_risk_first_hub_and_risk_list_have_multiple_pages_and_fit():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, NOW.date())
    risks = list_risk_foods(9, db=db)
    assert len(risks) > 8

    hub = format_food_hub_html("콩이", 9, db=db)
    assert "🚨 지금(생후 9개월) 먹이면 안 되는 음식 TOP" in hub
    assert risks[0].name in hub
    assert fits_limits(hub)

    first = format_food_list_html("🚫 위험 목록", risks, 9, page=0)
    second = format_food_list_html("🚫 위험 목록", risks, 9, page=1)
    assert fits_limits(first) and fits_limits(second)
    assert risks[0].name in first
    assert any(risk.name in second for risk in risks[8:])

    page_one = build_food_list_keyboard(risks, page=1, list_action="r")
    callbacks = [button.get("callback_data", "") for button in _buttons(page_one)]
    assert "k:fd:r:0" in callbacks
    assert any(callback.startswith("k:fd:r:2") for callback in callbacks)
    assert "k:fd:r:1" not in callbacks  # current page is represented by the rendered list, not a no-op button

    for item in FOOD_ITEMS:
        assert fits_limits(format_food_detail_html(item, "콩이", 9))
    db.close()


def test_food_hub_pregnancy_switch_with_child_and_pregnancy_profiles():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, NOW.date())
    db.add_child(7, "콩이", "2026-02-21")
    db.set_pregnancy(7, "복덩이", "2027-03-15")
    channel = FakeChannel()
    bot = KidsCompassInteractiveBot(channel, db, clock=lambda: NOW)

    _tap(bot, "k:fd", 1)
    buttons = _buttons(channel.edits[-1][3])
    assert any(button.get("callback_data") == "k:fd:p" for button in buttons)

    _tap(bot, "k:fd:p", 2)
    assert "임신기" in channel.edits[-1][2]
    assert "회" in channel.edits[-1][2] or "알코올" in channel.edits[-1][2]
    assert any(button.get("callback_data") == "k:fd" for button in _buttons(channel.edits[-1][3]))
    db.close()


def test_new_food_seed_is_additive_to_existing_food_catalog():
    db = KidsCompassDatabase(":memory:")
    from kids_compass.food_safety import build_food_catalog_seed_rows

    old_rows = build_food_catalog_seed_rows()[:26]
    db.seed_content_catalog(old_rows)
    db.conn.execute("UPDATE kids_content_catalog SET source = 'IMPORT', title = '관리자 보존 꿀' WHERE content_id = 'honey'")
    db.conn.execute("UPDATE kids_content_catalog SET source = 'ADMIN', title = '운영 보존 생우유' WHERE content_id = 'cow_milk'")
    db.conn.commit()

    seed_all(db, NOW.date())
    foods = db.list_catalog_items("FOOD", limit=100)
    assert len(foods) == 38
    assert db.get_catalog_item("honey")["title"] == "관리자 보존 꿀"
    assert db.get_catalog_item("cow_milk")["title"] == "운영 보존 생우유"
    assert db.get_catalog_item("raw_seafood_meat")["source"] == "SEED"
    db.close()

