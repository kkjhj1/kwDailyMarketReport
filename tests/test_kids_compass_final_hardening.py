from __future__ import annotations

import re
import subprocess
import sys
from datetime import datetime, timedelta

import kids_bot_runner
from kids_compass.channels.telegram import fits_limits, format_combined_milestone_push_html
from kids_compass.interactive_bot import (
    KidsCompassInteractiveBot,
    build_home_play_keyboard,
    dispatch_due_dose_timers,
)
from kids_compass.models import PushMessage
from kids_compass.storage.db import KidsCompassDatabase


class FakeChannel:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.sent.append((str(chat_id), text, reply_markup))
        return len(self.sent)

    def edit_message_text(self, *args, **kwargs):
        return True

    def set_my_commands(self):
        return True


def _insert_timer(db, uid, child_id, due_at):
    stamp = datetime(2026, 11, 21, 21, 0).strftime("%Y-%m-%d %H:%M:%S")
    cur = db.conn.execute(
        """INSERT INTO kids_dose_timers
           (dose_event_id, telegram_user_id, child_id, given_ingredient, suggested_ingredient,
            due_at, expires_at, status, created_at, updated_at)
           VALUES (NULL, ?, ?, 'ACETAMINOPHEN', 'IBUPROFEN', ?, ?, 'PENDING', ?, ?)""",
        (str(uid), child_id, due_at.strftime("%Y-%m-%d %H:%M:%S"),
         (due_at + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"), stamp, stamp),
    )
    db.conn.commit()
    return int(cur.lastrowid)


def test_live_dispatch_requires_confirm_live():
    result = subprocess.run(
        [sys.executable, "kids_bot_runner.py", "--dispatch-timers", "--db-path", ":memory:"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert "[PROD-LIVE]" in result.stdout


def test_run_poll_passes_fixed_startup_cutoff(monkeypatch):
    calls = []

    class FakeBot:
        def __init__(self, **kwargs):
            pass

        def poll_once(self, offset):
            if calls:
                raise KeyboardInterrupt
            calls.append("poll")
            return offset

    monkeypatch.setattr(kids_bot_runner, "KidsCompassInteractiveBot", FakeBot)
    monkeypatch.setattr(kids_bot_runner, "dispatch_due_dose_timers",
                        lambda *args, **kwargs: calls.append(kwargs["startup_cutoff"]))
    ticks = iter((0.0, 31.0))
    monkeypatch.setattr(kids_bot_runner.time, "monotonic", lambda: next(ticks))
    kids_bot_runner.run_poll(KidsCompassDatabase(":memory:"), FakeChannel())
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", calls[-1])


def test_delete_primary_promotes_oldest_remaining_child():
    db = KidsCompassDatabase(":memory:")
    first = db.add_child("u1", "첫째", "2020-01-01")
    second = db.add_child("u1", "둘째", "2022-01-01")
    assert db.delete_child(first, "u1")
    assert db.get_child(second, "u1").is_primary
    assert db.conn.execute("PRAGMA index_list(kids_children)").fetchall()
    db.close()


def test_second_child_onboarding_preserves_existing_region():
    db = KidsCompassDatabase(":memory:")
    db.add_child(7, "첫째", "2020-01-01")
    db.set_default_region(7, "인천")
    bot = KidsCompassInteractiveBot(FakeChannel(), db)
    bot._finish_onboarding(7, None, {
        "step": "CHILD_REGION", "payload": {"nickname": "둘째", "birth_date": "2022-01-01"}
    }, "서울")
    assert db.get_user_profile(7)["default_region"] == "인천"
    db.close()


def test_two_child_timers_are_one_message_with_each_child_actions():
    db = KidsCompassDatabase(":memory:")
    first = db.add_child("u1", "첫째", "2020-01-01")
    second = db.add_child("u1", "둘째", "2022-01-01")
    now = datetime(2026, 11, 21, 21, 0)
    _insert_timer(db, "u1", first, now - timedelta(seconds=1))
    _insert_timer(db, "u1", second, now - timedelta(seconds=1))
    channel = FakeChannel()
    stats = dispatch_due_dose_timers(db, channel, now=now)
    assert stats["sent"] == 2
    assert len(channel.sent) == 1
    text, markup = channel.sent[0][1:]
    assert "첫째" in text and "둘째" in text
    buttons = [button for row in markup["inline_keyboard"] for button in row]
    assert any("첫째 열 내렸어요" in button["text"] for button in buttons)
    assert any("둘째 열 내렸어요" in button["text"] for button in buttons)
    assert db.conn.execute("SELECT COUNT(*) FROM kids_dose_timers WHERE status='SENT'").fetchone()[0] == 2
    db.close()


def test_home_play_cycle_uses_full_stage_catalogue():
    db = KidsCompassDatabase(":memory:")
    rows = [{
        "content_id": f"play_{i}", "domain": "PLAY", "stage_code": "M0_11",
        "title": f"놀이 {i}", "summary": "해 보기", "detail": {"materials": "없음"},
    } for i in range(5)]
    db.seed_content_catalog(rows)
    markup = build_home_play_keyboard("M0_11", 0, db=db)
    next_data = markup["inline_keyboard"][0][0]["callback_data"]
    assert next_data.endswith(":2")
    assert build_home_play_keyboard("M0_11", 4, db=db)["inline_keyboard"][0][0]["callback_data"].endswith(":1")
    db.close()


def test_food_search_and_merged_milestones_stay_within_limits():
    db = KidsCompassDatabase(":memory:")
    channel = FakeChannel()
    bot = KidsCompassInteractiveBot(channel, db)
    bot._show_food_search(7, None, "  " + "꿀" * 100 + "  ")
    assert fits_limits(channel.sent[-1][1])
    d14 = "🩺 제목\n" + "\n".join(f"{i}. <b>{'x' * 700}</b>" for i in range(1, 7))
    weekly = "🩺 제목\n" + "\n".join(f"{i}. <b>{'y' * 700}</b>" for i in range(1, 7))
    assert fits_limits(format_combined_milestone_push_html(d14, weekly))
    db.close()
