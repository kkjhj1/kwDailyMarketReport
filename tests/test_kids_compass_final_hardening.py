from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

import kids_bot_runner
import kids_compass.interactive_bot as kids_ib
from kids_compass.channels.telegram import fits_limits, format_combined_milestone_push_html
from kids_compass.collector import seed_all
from kids_compass.interactive_bot import (
    KidsCompassInteractiveBot,
    build_daily_open_dday_push_messages,
    build_dday_push_messages,
    build_home_play_keyboard,
    build_weekend_push_messages,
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


# ---------- no silent 서울 fallback for users without a region ----------
REGION_TODAY = datetime(2026, 11, 19).date()      # Thursday
REGION_NOW = datetime(2026, 11, 19, 9, 0)


def _region_db():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, REGION_TODAY)
    # Two seeded Seoul reservations open inside the daily D-1/D-Day window.
    db.conn.execute("UPDATE kids_booking_events SET open_datetime = CASE booking_id "
                    "WHEN 1 THEN '2026-11-20 10:00' WHEN 2 THEN '2026-11-19 10:00' "
                    "ELSE '2027-01-15 10:00' END")
    db.conn.commit()
    for uid in (7, 8, 9):
        db.add_child(uid, "콩이", "2021-03-01", 18.0)
    db.set_default_region(7, "서울")
    return db


def _blank_region_targets(monkeypatch, blank):
    """uid 8/9 carry an unset region (None or blank); uid 7 keeps 서울 as the positive control."""
    real = kids_ib._push_targets

    def targets(db, kind):
        out = []
        for prof in real(db, kind):
            prof = dict(prof)
            if str(prof["telegram_user_id"]) != "7":
                prof["default_region"] = blank
            out.append(prof)
        return out

    monkeypatch.setattr(kids_ib, "_push_targets", targets)


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_weekend_push_skips_users_without_region(monkeypatch, blank):
    db = _region_db()
    _blank_region_targets(monkeypatch, blank)
    calls = []

    def fetcher(region, day):
        calls.append(region)
        return []

    msgs = build_weekend_push_messages(db, REGION_TODAY, weather_fetcher=fetcher, now=REGION_NOW)
    assert [m.chat_id for m in msgs] == ["7"]
    assert calls == ["서울"]
    db.close()


@pytest.mark.parametrize("blank", [None, ""])
def test_dday_pushes_skip_users_without_region(monkeypatch, blank):
    db = _region_db()
    _blank_region_targets(monkeypatch, blank)
    daily = build_daily_open_dday_push_messages(db, REGION_NOW)
    assert daily and {m.chat_id for m in daily} == {"7"}
    db.close()

    db = _region_db()
    _blank_region_targets(monkeypatch, blank)
    weekly = build_dday_push_messages(db, REGION_NOW)
    assert weekly and {m.chat_id for m in weekly} == {"7"}
    db.close()


@pytest.mark.parametrize("blank", ["", "  "])
def test_settings_shows_unset_region_instead_of_seoul(blank):
    db = KidsCompassDatabase(":memory:")
    db.add_child(7, "콩이", "2021-03-01", 18.0)
    db.conn.execute("UPDATE kids_user_profiles SET default_region = ? WHERE telegram_user_id = '7'", (blank,))
    db.conn.commit()
    channel = FakeChannel()
    bot = KidsCompassInteractiveBot(channel, db)
    bot._show_settings(7, None)
    text = channel.sent[-1][1]
    assert "📍 기본 지역: <b>미설정 (지역 선택 필요)</b>" in text
    assert "기본 지역: <b>서울</b>" not in text

    db.set_default_region(7, "인천")
    bot._show_settings(7, None)
    assert "📍 기본 지역: <b>인천</b>" in channel.sent[-1][1]
    db.close()


def test_hub_without_region_prompts_region_choice_instead_of_seoul():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, REGION_TODAY)
    db.add_child(7, "콩이", "2021-03-01", 18.0)
    db.conn.execute("UPDATE kids_user_profiles SET default_region = '' WHERE telegram_user_id = '7'")
    db.conn.commit()
    channel = FakeChannel()
    bot = KidsCompassInteractiveBot(channel, db)
    bot._route_hub(7, None, "out", ["out"])
    _, text, markup = channel.sent[-1]
    assert "지역 선택 필요" in text and "서울" not in text
    datas = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert {"k:set:r:SEL", "k:set:r:GGI", "k:set:r:ICN"} <= set(datas)
    db.close()


# ---------- new interactive users start with an unset region; existing rows are preserved ----------
def _msg(uid, text):
    return {"message": {"message_id": 1, "chat": {"id": uid}, "text": text}}


def test_start_creates_new_user_without_region_and_preserves_existing_rows():
    db = KidsCompassDatabase(":memory:")
    db.set_default_region(8, "부산")          # existing user with a chosen region
    db.ensure_user(9)                          # legacy row created with the historical 서울 default
    channel = FakeChannel()
    bot = KidsCompassInteractiveBot(channel, db)
    for uid in (7, 8, 9):
        bot.handle_update(_msg(uid, "/start"))
    assert db.get_user_profile(7)["default_region"] == ""      # new interactive user: no silent 서울
    assert db.get_user_profile(8)["default_region"] == "부산"   # INSERT OR IGNORE never overwrites
    assert db.get_user_profile(9)["default_region"] == "서울"
    db.close()


def test_home_shows_unset_region_label_instead_of_seoul():
    from kids_compass.channels.telegram import format_home_html

    db = KidsCompassDatabase(":memory:")
    db.add_child(7, "콩이", "2021-03-01", 18.0)
    kids = db.list_children(7)
    today = REGION_TODAY
    for blank in (None, "", "  "):
        text = format_home_html(kids, {"default_region": blank}, today=today)
        assert "📍 기본 지역 <b>미설정</b>" in text and "<b>서울</b>" not in text
    assert "📍 기본 지역 <b>인천</b>" in format_home_html(kids, {"default_region": "인천"}, today=today)
    db.close()


# ---------- 90+ R1: schema default '' + 체험 선호 (exp_pref) ----------
def test_schema_region_default_is_blank_and_legacy_rows_preserved(tmp_path):
    import sqlite3

    path = tmp_path / "legacy_kids.sqlite3"
    legacy = sqlite3.connect(path)
    legacy.execute("""CREATE TABLE kids_user_profiles (
        telegram_user_id TEXT PRIMARY KEY, default_region TEXT NOT NULL DEFAULT '서울',
        alert_weekend_brief INTEGER NOT NULL DEFAULT 1, alert_dday_reserve INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    legacy.execute("INSERT INTO kids_user_profiles (telegram_user_id, default_region) VALUES ('5', '서울'), ('6', '부산')")
    legacy.commit()
    legacy.close()
    db = KidsCompassDatabase(str(path))
    assert db.get_user_profile(5)["default_region"] == "서울"     # existing rows untouched
    assert db.get_user_profile(6)["default_region"] == "부산"
    assert db.get_user_profile(5)["exp_pref"] == "ALL"            # migrated column: no behaviour change
    db.close()

    fresh = KidsCompassDatabase(":memory:")
    fresh.conn.execute("INSERT INTO kids_user_profiles (telegram_user_id) VALUES ('9')")
    row = fresh.get_user_profile(9)
    assert row["default_region"] == "" and row["exp_pref"] == "ALL"   # no silent 서울 for raw new rows
    fresh.ensure_user(10)                                               # API default kept for back-compat
    assert fresh.get_user_profile(10)["default_region"] == "서울"
    with pytest.raises(ValueError):
        fresh.set_exp_pref(9, "BOGUS")
    fresh.close()


def test_exp_pref_helpers_and_free_requires_explicit_fee():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, REGION_TODAY)
    exp = {e.exp_id: e for e in db.list_experiences()}
    assert kids_ib.profile_exp_pref({}) == "ALL"
    assert kids_ib.profile_exp_pref({"exp_pref": "free"}) == "FREE"
    assert kids_ib.profile_exp_pref({"exp_pref": "??"}) == "ALL"
    assert kids_ib.exp_matches_pref(exp["ncsm_kids"], "INDOOR")
    assert not kids_ib.exp_matches_pref(exp["ncsm_kids"], "OUTDOOR")
    assert kids_ib.exp_matches_pref(exp["seoulforest_insect"], "OUTDOOR")
    assert kids_ib.exp_matches_pref(exp["gwangnaru_119"], "FREE")
    assert not kids_ib.exp_matches_pref(exp["ncsm_kids"], "FREE")
    unknown_fee = replace(exp["ncsm_kids"], fee_type="", fee_detail="현장 문의")
    assert not kids_ib.exp_matches_pref(unknown_fee, "FREE")
    assert kids_ib.exp_matches_pref(replace(unknown_fee, fee_detail="무료 (예약)"), "FREE")
    assert kids_ib.exp_matches_pref(None, "ALL") and not kids_ib.exp_matches_pref(None, "FREE")
    db.close()


def test_settings_exp_pref_toggle_cycles_within_limits():
    class CbChannel(FakeChannel):
        def answer_callback_query(self, *args, **kwargs):
            return True

    db = KidsCompassDatabase(":memory:")
    db.add_child(7, "콩이", "2021-03-01", 18.0)
    channel = CbChannel()
    bot = KidsCompassInteractiveBot(channel, db)
    bot._show_settings(7, None)
    _, text, markup = channel.sent[-1]
    assert "🎯 체험 선호: <b>전체</b>" in text
    buttons = [b for row in markup["inline_keyboard"] for b in row]
    pref_btn = next(b for b in buttons if b["text"].startswith("🎯 체험 선호"))
    assert pref_btn["text"] == "🎯 체험 선호: 전체" and pref_btn["callback_data"] == "k:set:e"
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons if "callback_data" in b)
    seen = []
    for n in range(4):
        bot.handle_update({"callback_query": {"id": f"cb{n}", "data": "k:set:e",
                                              "message": {"message_id": 55, "chat": {"id": 7}}}})
        seen.append(db.get_user_profile(7)["exp_pref"])
    assert seen == ["INDOOR", "OUTDOOR", "FREE", "ALL"]
    db.close()


def _sunny(region, day):
    from kids_compass.models import WeatherSnapshot
    return [WeatherSnapshot(region, "2026-11-21", False, False, "맑음", "open-meteo", "", "")]


@pytest.mark.parametrize("pref", ["INDOOR", "OUTDOOR", "FREE"])
def test_weekend_push_applies_exp_pref(pref):
    db = _region_db()
    db.set_exp_pref(7, pref)
    msgs = build_weekend_push_messages(db, REGION_TODAY, weather_fetcher=_sunny, now=REGION_NOW,
                                       issue_tokens=False)
    msg = next(m for m in msgs if m.chat_id == "7")
    picks = [db.get_experience(eid) for eid in msg.entity_ids]
    assert picks and all(kids_ib.exp_matches_pref(e, pref) for e in picks), [e.exp_id for e in picks]
    db.close()


def test_weekend_push_outdoor_pref_yields_to_rain_and_all_is_unchanged():
    db = _region_db()
    base = {m.chat_id: m.entity_ids for m in build_weekend_push_messages(
        db, REGION_TODAY, weather_fetcher=_sunny, now=REGION_NOW, issue_tokens=False)}
    db.set_exp_pref(7, "ALL")   # explicit ALL == legacy (column default)
    again = {m.chat_id: m.entity_ids for m in build_weekend_push_messages(
        db, REGION_TODAY, weather_fetcher=_sunny, now=REGION_NOW, issue_tokens=False)}
    assert again == base
    db.set_exp_pref(7, "OUTDOOR")
    rainy = build_weekend_push_messages(db, REGION_TODAY, weather_fetcher=lambda r, d: [], now=REGION_NOW,
                                        issue_tokens=False)   # unknown forecast -> indoor only
    msg = next(m for m in rainy if m.chat_id == "7")
    assert msg.entity_ids and all(db.get_experience(e).is_indoor for e in msg.entity_ids)
    db.close()


def test_daily_dday_push_orders_by_exp_pref():
    db = _region_db()
    first = next(m for m in build_daily_open_dday_push_messages(db, REGION_NOW) if m.chat_id == "7")
    assert first.entity_ids[0].startswith("2@")      # ALL: legacy order (ncsm_kids opens first, 유료)
    db.close()
    db = _region_db()
    db.set_exp_pref(7, "FREE")
    first = next(m for m in build_daily_open_dday_push_messages(db, REGION_NOW) if m.chat_id == "7")
    assert first.entity_ids[0].startswith("1@")      # FREE: 무료 광나루 119 first
    assert len(first.entity_ids) == 2                # soft preference: nothing dropped
    db.close()
