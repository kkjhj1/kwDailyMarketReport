"""Unit tests for Admission Telegram Bot transport and interactive handlers."""
import io
import json
from pathlib import Path
from unittest.mock import MagicMock
from admission_brief.ai_curator import AICurator
from admission_brief.channels.telegram import (
    TG_MAX_HTML_LEN,
    TG_MAX_VISIBLE_LEN,
    TelegramChannel,
    format_admission_html,
    measure_message,
)
from admission_brief.collector import AdmissionCollector
from admission_brief.interactive_bot import (
    AdmissionInteractiveBot,
    build_events_category_keyboard,
    build_events_page_keyboard,
    build_grade_inline_keyboard,
    LEGACY_REPLY_KEYBOARD_TEXTS,
    build_main_menu_inline_keyboard,
    build_persistent_reply_keyboard,
    build_remove_reply_keyboard,
    format_events_page_html,
)
from admission_brief.models import (
    AdmissionBriefing,
    AdmissionEvent,
    BriefingType,
    EventCategory,
    ParentUserProfile,
    TargetGrade,
    TargetRegion,
)
from admission_brief.storage.db import AdmissionDatabase


def test_format_admission_html():
    briefing = AdmissionBriefing(
        briefing_id="b_test",
        briefing_type=BriefingType.TICKETING_ALERT,
        target_grade=TargetGrade.MIDDLE,
        headline="시대인재 윈터스쿨 접수 오픈",
        summary_3lines=[
            "2028 수능 개편 후 통합사회·통합과학 1등급 컷 분석",
            "주요 자사고 합격생 시간표 공개",
            "수학(상/하) 심화 가이드",
        ],
        so_what="첫 중간고사 성적이 대입의 70%를 결정합니다.",
        action_todos=["14:00 선착순 접수 1분 내 완료", "수학 결손 진단"],
        booking_url="https://sdij.com/test",
    )

    html_out = format_admission_html(briefing)
    assert "⚡ <b>[선착순 예약 마감 임박 알람]</b>" in html_out
    assert "📘 [중등/예비고1]" in html_out
    assert "시대인재 윈터스쿨 접수 오픈" in html_out
    assert "<b>1.</b> 2028 수능 개편 후" in html_out
    assert "학부모 득실 분석" in html_out
    assert "이번 주 필수 행동 지침" in html_out


def test_build_grade_inline_keyboard():
    kb = build_grade_inline_keyboard()
    buttons = [row[0] for row in kb["inline_keyboard"]]
    callbacks = [b["callback_data"] for b in buttons]
    assert "grade:MIDDLE" in callbacks
    assert "grade:HIGH_1_2" in callbacks
    assert "grade:HIGH_3_N" in callbacks
    assert "grade:ALL" in callbacks


def test_interactive_bot_start_command():
    db = AdmissionDatabase(db_path=":memory:")
    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    update = {
        "update_id": 100,
        "message": {
            "message_id": 1,
            "chat": {"id": 12345, "first_name": "영희맘", "username": "yh_mom"},
            "text": "/start",
        },
    }

    bot.handle_update(update)

    # 1. Subscriber registered in DB
    sub = db.get_subscriber("12345")
    assert sub is not None
    assert sub.first_name == "영희맘"

    # 2. Welcome message with inline keyboard sent
    mock_channel.send_message.assert_called_once()
    args, kwargs = mock_channel.send_message.call_args
    assert args[0] == "12345"
    assert "영희맘" in args[1]
    assert "inline_keyboard" in kwargs.get("reply_markup", {})


def test_interactive_bot_callback_query_grade_and_region_selection():
    db = AdmissionDatabase(db_path=":memory:")
    # Pre-register user with ALL
    db.upsert_subscriber(ParentUserProfile(chat_id="12345", target_grade=TargetGrade.ALL))

    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    # 1. Grade selection callback
    callback_update_grade = {
        "update_id": 101,
        "callback_query": {
            "id": "cb_query_999",
            "data": "grade:HIGH_1_2",
            "message": {
                "message_id": 42,
                "chat": {"id": 12345},
            },
        },
    }

    bot.handle_update(callback_update_grade)

    # DB should now have HIGH_1_2
    sub = db.get_subscriber("12345")
    assert sub.target_grade == TargetGrade.HIGH_1_2

    # Acknowledge callback and edit message with region keyboard
    mock_channel.answer_callback_query.assert_called_with("cb_query_999", text="✅ 고1 ~ 고2 설정 완료!")
    args, kwargs = mock_channel.edit_message_text.call_args
    assert args[0] == "12345"
    assert args[1] == 42
    assert "고1~고2" in args[2]
    assert "inline_keyboard" in kwargs.get("reply_markup", {})

    # 2. Region selection callback
    callback_update_region = {
        "update_id": 102,
        "callback_query": {
            "id": "cb_query_1000",
            "data": "region:ONLINE",
            "message": {
                "message_id": 42,
                "chat": {"id": 12345},
            },
        },
    }

    bot.handle_update(callback_update_region)
    sub = db.get_subscriber("12345")
    assert sub.target_region.value == "ONLINE"
    mock_channel.answer_callback_query.assert_called_with("cb_query_1000", text="✅ 🌐 온라인/유튜브 라이브만 설정 완료!")


def test_interactive_bot_todo_command():
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="555", target_grade=TargetGrade.MIDDLE))

    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    update = {
        "update_id": 102,
        "message": {
            "message_id": 2,
            "chat": {"id": 555},
            "text": "/todo",
        },
    }

    bot.handle_update(update)

    # channel.send should be invoked with MIDDLE grade briefing
    mock_channel.send.assert_called_once()
    chat_id, briefing = mock_channel.send.call_args[0]
    assert chat_id == "555"
    assert briefing.target_grade == TargetGrade.MIDDLE
    assert briefing.briefing_type == BriefingType.WEEKLY_TODO


def test_reply_keyboard_removed_and_deprecated_alias_safe():
    assert build_remove_reply_keyboard() == {"remove_keyboard": True}
    # Deprecated alias must never re-pin a bottom reply keyboard
    assert build_persistent_reply_keyboard() == {"remove_keyboard": True}


def test_main_menu_inline_keyboard_routes_to_known_callbacks():
    kb = build_main_menu_inline_keyboard()
    assert "keyboard" not in kb
    cbs = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row if "callback_data" in btn]
    # 3 pillars (필수 / 일정 / 지식) + settings & help
    assert cbs == ["adm:essentials", "adm:menu", "adm:knowledge", "adm:settings", "adm:help"]
    assert all(len(row) <= 2 for row in kb["inline_keyboard"])
    # Row 4: standard portal URL button
    assert len(kb["inline_keyboard"]) == 4
    assert kb["inline_keyboard"][-1] == [{"text": "🧭 통합 구독", "url": "https://t.me/KwMenu_bot?start=from_sub"}]
    assert all(len(cb.encode("utf-8")) <= 64 for cb in cbs)


def _pillar_bot(chat_id="321", grade=TargetGrade.HIGH_1_2):
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id=chat_id, target_grade=grade))
    channel = MagicMock(spec=TelegramChannel)
    channel.edit_message_text.return_value = True
    return AdmissionInteractiveBot(channel=channel, db=db), channel


def _pillar_cb(data, chat_id=321):
    return {"callback_query": {"id": f"cb_{data}", "data": data, "from": {"id": chat_id},
                               "message": {"message_id": 9, "chat": {"id": chat_id}}}}


def test_essentials_pillar_sends_active_todo_with_guide_and_grade_shortcuts():
    bot, channel = _pillar_bot()
    bot.handle_update(_pillar_cb("adm:essentials"))
    channel.answer_callback_query.assert_called_once()
    channel.send.assert_called_once()
    chat_id, briefing = channel.send.call_args[0]
    assert chat_id == "321"
    assert briefing.briefing_type == BriefingType.WEEKLY_TODO
    assert briefing.target_grade == TargetGrade.HIGH_1_2
    cbs = _all_callback_data(channel.send.call_args[1]["reply_markup"])
    assert "adm:guide:menu" in cbs and "menu:grade" in cbs and "adm:main" in cbs


def test_knowledge_pillar_sends_factcheck_with_glossary_shortcut():
    bot, channel = _pillar_bot()
    bot.handle_update(_pillar_cb("adm:knowledge"))
    channel.answer_callback_query.assert_called_once()
    channel.send.assert_called_once()
    _, briefing = channel.send.call_args[0]
    assert briefing.briefing_type == BriefingType.POLICY_TRANSLATE
    cbs = _all_callback_data(channel.send.call_args[1]["reply_markup"])
    assert "adm:gl:menu" in cbs and "adm:main" in cbs


def test_legacy_callbacks_still_route_after_pillar_redesign():
    for data in ("adm:todo", "adm:fact"):
        bot, channel = _pillar_bot()
        bot.handle_update(_pillar_cb(data))
        channel.send.assert_called_once()
    for data in ("adm:menu", "adm:gl:menu", "adm:guide:menu"):
        bot, channel = _pillar_bot()
        bot.handle_update(_pillar_cb(data))
        assert channel.edit_message_text.called or channel.send_message.called, data
    bot, channel = _pillar_bot()
    bot.handle_update(_pillar_cb("adm:hot"))  # no events -> clean empty state
    channel.send_message.assert_called_once()


def test_slash_commands_strip_bot_suffix_and_briefing_falls_back_to_essentials():
    bot, channel = _pillar_bot()
    bot.handle_update({"message": {"chat": {"id": 321}, "text": "/todo@EduBriefBot"}})
    channel.send.assert_called_once()
    assert channel.send.call_args[0][1].briefing_type == BriefingType.WEEKLY_TODO

    bot, channel = _pillar_bot()
    bot.handle_update({"message": {"chat": {"id": 321}, "text": "/briefing"}})
    channel.send.assert_called_once()
    assert channel.send.call_args[0][1].briefing_type == BriefingType.WEEKLY_TODO
    assert "menu:grade" in _all_callback_data(channel.send.call_args[1]["reply_markup"])

    bot, channel = _pillar_bot()
    bot.handle_update({"message": {"chat": {"id": 321}, "text": "/glossary@EduBriefBot"}})
    assert "용어" in channel.send_message.call_args[0][1]
    assert any(d.startswith("adm:gl:") for d in _all_callback_data(channel.send_message.call_args[1]["reply_markup"]))

    bot, channel = _pillar_bot()
    bot.handle_update({"message": {"chat": {"id": 321}, "text": "/unknowncmd"}})
    assert channel.send_message.call_args[1]["reply_markup"] == build_main_menu_inline_keyboard()


def test_admission_command_ssot_shared_by_standalone_and_manager():
    from admission_brief.channels.telegram import ADMISSION_BOT_COMMANDS, admission_bot_commands
    from market_brief.multi_bot_manager import OFFICIAL_BOT_COMMANDS

    assert isinstance(ADMISSION_BOT_COMMANDS, tuple)
    names = [c["command"] for c in ADMISSION_BOT_COMMANDS]
    # [BOT-STD-02] Phase A: core 4 + todo/events/guide; `/glossary` is a hidden working alias.
    assert names == ["start", "menu", "todo", "events", "guide", "settings", "help"]
    assert "briefing" not in names
    assert OFFICIAL_BOT_COMMANDS["admission_bot"] == list(ADMISSION_BOT_COMMANDS)
    assert admission_bot_commands() == list(ADMISSION_BOT_COMMANDS)

    channel = TelegramChannel(bot_token="t")
    channel._api_call = MagicMock(return_value={"ok": True})
    assert channel.set_my_commands() is True
    method, payload = channel._api_call.call_args[0]
    assert method == "setMyCommands"
    assert payload["commands"] == list(ADMISSION_BOT_COMMANDS)


def test_legacy_reply_keyboard_texts_still_listed():
    assert "📋 이번 주 필수 To-Do" in LEGACY_REPLY_KEYBOARD_TEXTS
    assert "⚡ 긴급 속보 & 핫 행사 TOP 3" in LEGACY_REPLY_KEYBOARD_TEXTS
    assert "💡 1분 입시 팩트체크 (So-What)" in LEGACY_REPLY_KEYBOARD_TEXTS
    assert "🎪 설명회·박람회 전체보기" in LEGACY_REPLY_KEYBOARD_TEXTS
    assert "🎓 학년/지역 설정" in LEGACY_REPLY_KEYBOARD_TEXTS
    assert "❓ 이용 도움말" in LEGACY_REPLY_KEYBOARD_TEXTS
    assert "📖 1초 입시용어 사전" in LEGACY_REPLY_KEYBOARD_TEXTS


def test_interactive_bot_korean_text_touch_buttons():
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="777", target_grade=TargetGrade.HIGH_1_2))

    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    # 1. Tap "📋 이번 주 필수 To-Do"
    bot.handle_update({
        "update_id": 201,
        "message": {"message_id": 10, "chat": {"id": 777}, "text": "📋 이번 주 필수 To-Do"},
    })
    mock_channel.send.assert_called_once()
    chat_id, briefing = mock_channel.send.call_args[0]
    assert chat_id == "777"
    assert briefing.target_grade == TargetGrade.HIGH_1_2

    # 2. Tap "⚡ 긴급 속보 & 핫 행사 TOP 3" (empty state when DB has no current events)
    bot.handle_update({
        "update_id": 202,
        "message": {"message_id": 11, "chat": {"id": 777}, "text": "⚡ 긴급 속보 & 핫 행사 TOP 3"},
    })
    assert mock_channel.send.call_count == 1
    mock_channel.send_message.assert_called_once()

    # 3. Tap "💡 1분 입시 팩트체크 (So-What)"
    bot.handle_update({
        "update_id": 203,
        "message": {"message_id": 12, "chat": {"id": 777}, "text": "💡 1분 입시 팩트체크 (So-What)"},
    })
    assert mock_channel.send.call_count == 2
    last_chat_id, last_briefing = mock_channel.send.call_args[0]
    assert last_chat_id == "777"
    assert last_briefing.briefing_type == BriefingType.POLICY_TRANSLATE


# --- Events menu (박람회 / 대형설명회 / 테마세미나) ---

def _future_event(event_id, category, day, grade=TargetGrade.HIGH_3_N, title=None):
    return AdmissionEvent(
        event_id=event_id,
        title=title or f"행사 {event_id}",
        organizer="종로학원",
        target_grade=grade,
        target_region=TargetRegion.SEOUL,
        is_online_live=True,
        event_type=BriefingType.BRIEFING_RECAP,
        event_date_str=f"2099-01-{day:02d} 14:00",
        booking_url="https://www.jongro.co.kr",
        category=category,
    )


def _cb(data, cb_id="cb_evt", chat_id=888, message_id=77):
    return {
        "update_id": 900,
        "callback_query": {
            "id": cb_id,
            "data": data,
            "message": {"message_id": message_id, "chat": {"id": chat_id}},
        },
    }


def _all_callback_data(markup):
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


def test_events_menu_keyboard_and_callback_byte_limit():
    kb = build_events_category_keyboard()
    assert _all_callback_data(kb) == ["adm:cat:EXPO:0", "adm:cat:BRIEF:0", "adm:cat:SEMI:0", "adm:hot"]
    for cat in EventCategory:
        for page in (0, 5, 999):
            for data in _all_callback_data(build_events_page_keyboard(cat, page, 10_000)):
                assert data.isascii()
                assert len(data.encode("utf-8")) <= 64


def test_events_menu_text_routing():
    db = AdmissionDatabase(db_path=":memory:")
    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    for text in ("🎪 설명회·박람회 전체보기", "박람회", "설명회 일정", "세미나", "행사 전체", "/events"):
        mock_channel.reset_mock()
        bot.handle_update({"update_id": 1, "message": {"chat": {"id": 888}, "text": text}})
        mock_channel.send_message.assert_called_once()
        _, kwargs = mock_channel.send_message.call_args
        assert _all_callback_data(kwargs["reply_markup"]) == ["adm:cat:EXPO:0", "adm:cat:BRIEF:0", "adm:cat:SEMI:0", "adm:hot", "adm:main"]

    # Existing hot-events button still routes to TOP 3; with no current data it returns a clean empty state.
    mock_channel.reset_mock()
    bot.handle_update({"update_id": 2, "message": {"chat": {"id": 888}, "text": "⚡ 긴급 속보 & 핫 행사 TOP 3"}})
    mock_channel.send.assert_not_called()
    mock_channel.send_message.assert_called_once()


def test_callback_answer_precedes_db_access():
    db = AdmissionDatabase(db_path=":memory:")
    order = []
    real_get = db.get_subscriber
    db.get_subscriber = lambda cid: (order.append("db"), real_get(cid))[1]
    mock_channel = MagicMock(spec=TelegramChannel)
    mock_channel.answer_callback_query.side_effect = lambda *a, **k: order.append("ack")
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    for data in ("adm:cat:BRIEF:0", "grade:MIDDLE", "region:SEOUL", "menu:grade", "adm:menu"):
        order.clear()
        bot.handle_update(_cb(data))
        assert order[0] == "ack", data
        assert order.count("ack") == 1, data


def test_category_page_navigation_in_place():
    db = AdmissionDatabase(db_path=":memory:")
    for i in range(1, 8):
        db.save_event(_future_event(f"b{i}", EventCategory.BRIEFING, i))
    db.save_event(_future_event("x1", EventCategory.EXPO, 1))
    mock_channel = MagicMock(spec=TelegramChannel)
    mock_channel.edit_message_text.return_value = True
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    # Page 0: 3 cards, only "다음" + category list
    bot.handle_update(_cb("adm:cat:BRIEF:0"))
    args, kwargs = mock_channel.edit_message_text.call_args
    assert args[0] == "888" and args[1] == 77
    text = args[2]
    assert "5대 대형 입시기관 설명회" in text and "1/3쪽" in text
    assert "행사 b1" in text and "행사 b3" in text and "행사 b4" not in text
    assert "행사 x1" not in text
    assert _all_callback_data(kwargs["reply_markup"]) == ["adm:cat:BRIEF:1", "adm:menu"]
    mock_channel.send_message.assert_not_called()

    # Middle page: both directions
    bot.handle_update(_cb("adm:cat:BRIEF:1"))
    args, kwargs = mock_channel.edit_message_text.call_args
    assert "<b>4. 행사 b4</b>" in args[2]
    assert _all_callback_data(kwargs["reply_markup"]) == ["adm:cat:BRIEF:0", "adm:cat:BRIEF:2", "adm:menu"]

    # Last page: only "이전"
    bot.handle_update(_cb("adm:cat:BRIEF:2"))
    args, kwargs = mock_channel.edit_message_text.call_args
    assert "행사 b7" in args[2] and "3/3쪽" in args[2]
    assert _all_callback_data(kwargs["reply_markup"]) == ["adm:cat:BRIEF:1", "adm:menu"]

    # Stale page beyond range clamps to last page
    bot.handle_update(_cb("adm:cat:BRIEF:9"))
    args, _ = mock_channel.edit_message_text.call_args
    assert "3/3쪽" in args[2]

    # Back to category list
    bot.handle_update(_cb("adm:menu"))
    _, kwargs = mock_channel.edit_message_text.call_args
    assert _all_callback_data(kwargs["reply_markup"]) == ["adm:cat:EXPO:0", "adm:cat:BRIEF:0", "adm:cat:SEMI:0", "adm:hot", "adm:main"]


def test_category_page_empty_and_edit_fallback():
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="888", target_grade=TargetGrade.MIDDLE))
    db.save_event(_future_event("s1", EventCategory.SEMINAR, 1, grade=TargetGrade.HIGH_3_N))
    mock_channel = MagicMock(spec=TelegramChannel)
    mock_channel.edit_message_text.return_value = False  # e.g. message too old to edit
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    bot.handle_update(_cb("adm:cat:SEMI:0"))
    mock_channel.send_message.assert_called_once()
    args, kwargs = mock_channel.send_message.call_args
    assert "예정 행사가 없습니다" in args[1]
    assert _all_callback_data(kwargs["reply_markup"]) == ["adm:menu"]

    # Unknown category code falls back to the category menu
    mock_channel.reset_mock()
    mock_channel.edit_message_text.return_value = True
    bot.handle_update(_cb("adm:cat:NOPE:0"))
    _, kwargs = mock_channel.edit_message_text.call_args
    assert _all_callback_data(kwargs["reply_markup"])[0] == "adm:cat:EXPO:0"


def test_events_page_html_escape_and_limits():
    malicious = _future_event("m1", EventCategory.BRIEFING, 1, title="<script>alert(1)</script> & 설명회")
    out = format_events_page_html(EventCategory.BRIEFING, [malicious], 0, 1, TargetGrade.ALL, TargetRegion.ALL)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out

    # Every collector page (3 cards) stays within [TG-01] limits
    db = AdmissionDatabase(db_path=":memory:")
    events = AdmissionCollector(db=db, curator=AICurator()).collect_public_education_notices()
    events += AdmissionCollector(db=db, curator=AICurator()).collect_major_academy_seminars()
    for cat in EventCategory:
        cat_events = [e for e in events if e.category == cat]
        for page in range(0, len(cat_events), 3):
            out = format_events_page_html(cat, cat_events[page:page + 3], page // 3, len(cat_events),
                                          TargetGrade.ALL, TargetRegion.ALL)
            html_len, visible_len = measure_message(out)
            assert html_len <= TG_MAX_HTML_LEN
            assert visible_len <= TG_MAX_VISIBLE_LEN


def test_format_admission_html_category_badge_and_limits():
    curator = AICurator()
    events = AdmissionCollector(db=AdmissionDatabase(db_path=":memory:"), curator=curator).collect_public_education_notices()
    expo = next(e for e in events if e.category == EventCategory.EXPO)
    briefing = curator.curate_event_briefing(expo)
    assert briefing.category == EventCategory.EXPO
    out = format_admission_html(briefing)
    assert "🎪 [대입박람회]" in out.splitlines()[0]
    html_len, visible_len = measure_message(out)
    assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN

    # Non-event briefings (weekly To-Do) carry no category badge
    todo = format_admission_html(curator.generate_weekly_todo_briefing(TargetGrade.MIDDLE))
    assert "[대형설명회]" not in todo and "[대입박람회]" not in todo


def test_curator_get_events_by_category():
    db = AdmissionDatabase(db_path=":memory:")
    db.save_event(_future_event("e1", EventCategory.EXPO, 2))
    db.save_event(_future_event("b1", EventCategory.BRIEFING, 1))
    briefings = AICurator().get_events_by_category(EventCategory.EXPO, TargetGrade.HIGH_3_N, TargetRegion.SEOUL, db=db)
    assert [b.briefing_id for b in briefings] == ["brief_e1"]
    assert briefings[0].category == EventCategory.EXPO
    assert AICurator().get_events_by_category(EventCategory.EXPO, db=None) == []


def test_onboarding_region_completion_sends_welcome_todo():
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="888", target_grade=TargetGrade.HIGH_3_N))
    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    bot.handle_update(_cb("region:SEOUL"))

    # Summary edit in place + persistent reply keyboard registration message
    summary = mock_channel.edit_message_text.call_args[0][2]
    assert "설정이 완료" in summary
    mock_channel.send_message.assert_called_once()
    assert "reply_markup" in mock_channel.send_message.call_args[1]

    mock_channel.send.assert_called_once()
    args, kwargs = mock_channel.send.call_args
    chat_id, briefing = args
    assert chat_id == "888"
    assert briefing.briefing_type == BriefingType.WEEKLY_TODO
    assert briefing.target_grade == TargetGrade.HIGH_3_N
    assert briefing.silent is True
    markup = kwargs["reply_markup"]
    assert _all_callback_data(markup) == ["adm:hot", "adm:menu"]
    assert db.has_dispatched(briefing.briefing_id, "888") is True

    # Re-selecting region in the same ISO week does not resend the same briefing
    bot.handle_update(_cb("region:ONLINE"))
    mock_channel.send.assert_called_once()


def test_onboarding_welcome_send_failure_is_not_logged():
    db = AdmissionDatabase(db_path=":memory:")
    mock_channel = MagicMock(spec=TelegramChannel)
    mock_channel.send.side_effect = RuntimeError("network down")
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    bot.handle_update(_cb("region:ALL"))

    briefing = AICurator().generate_weekly_todo_briefing(db.get_subscriber("888").target_grade)
    assert db.has_dispatched(briefing.briefing_id, "888") is False


def test_grade_change_offers_todo_preview_button():
    db = AdmissionDatabase(db_path=":memory:")
    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    bot.handle_update(_cb("grade:HIGH_1_2"))

    markup = mock_channel.edit_message_text.call_args[1]["reply_markup"]
    data = _all_callback_data(markup)
    assert "adm:todo" in data
    assert "region:SEOUL" in data


def test_adm_hot_and_todo_callbacks_route():
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="888", target_grade=TargetGrade.MIDDLE))
    mock_channel = MagicMock(spec=TelegramChannel)
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)
    bot._cmd_hot_events = MagicMock()

    bot.handle_update(_cb("adm:hot"))
    bot._cmd_hot_events.assert_called_once_with("888")

    mock_channel.reset_mock()
    bot.handle_update(_cb("adm:todo"))
    mock_channel.answer_callback_query.assert_called_once()
    mock_channel.send.assert_called_once()
    chat_id, briefing = mock_channel.send.call_args[0]
    assert chat_id == "888"
    assert briefing.briefing_type == BriefingType.WEEKLY_TODO
    # Manual preview is not recorded as a scheduled dispatch
    assert db.has_dispatched(briefing.briefing_id, "888") is False


def test_send_reply_markup_overrides_booking_button():
    sent = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout=15):
        sent.update(json.loads(req.data.decode("utf-8")))
        return _Resp(b'{"ok": true, "result": {"message_id": 1}}')

    channel = TelegramChannel("tok", opener=opener)
    briefing = AdmissionBriefing(
        briefing_id="b_markup",
        briefing_type=BriefingType.TICKETING_ALERT,
        target_grade=TargetGrade.MIDDLE,
        headline="h",
        summary_3lines=["a", "b", "c"],
        booking_url="https://sdij.com/test",
    )
    custom = {"inline_keyboard": [[{"text": "x", "callback_data": "adm:hot"}]]}
    channel.send("1", briefing, reply_markup=custom)
    assert sent["reply_markup"] == custom

    channel.send("1", briefing)
    assert sent["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://sdij.com/test"


def _msg(text, chat_id=888):
    return {
        "update_id": 901,
        "message": {
            "message_id": 50,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "first_name": "학부모"},
            "text": text,
        },
    }


def test_menu_grade_edits_message_in_place_with_back_button():
    """Tapping '🎓 학년 변경하기' (menu:grade) must edit message in place and offer back button."""
    mock_channel = MagicMock(spec=TelegramChannel)
    db = AdmissionDatabase(db_path=":memory:")
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    bot.handle_update(_cb("menu:grade", cb_id="cb_test_id", chat_id="888", message_id=555))
    mock_channel.answer_callback_query.assert_called_once_with("cb_test_id", text="🎓 학년 선택 메뉴를 불러옵니다.")
    mock_channel.edit_message_text.assert_called_once()
    args, kwargs = mock_channel.edit_message_text.call_args
    assert args[0] == "888" and args[1] == 555
    assert "자녀분의 현재 학년" in args[2]

    # Verify grade options and back button are included
    kb = kwargs["reply_markup"]
    callbacks = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
    assert "grade:MIDDLE" in callbacks
    assert "grade:HIGH_3_N" in callbacks
    assert "adm:settings" in callbacks


def test_info_retarget_edits_message_in_place():
    """Tapping '🔄 자녀 학년 다시 선택하기' (info:retarget:admission_bot) must edit in place."""
    mock_channel = MagicMock(spec=TelegramChannel)
    db = AdmissionDatabase(db_path=":memory:")
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    bot.handle_update(_cb("info:retarget:admission_bot", cb_id="cb_test_id", chat_id="888", message_id=777))
    mock_channel.answer_callback_query.assert_called_once_with("cb_test_id", text="🎓 학년 선택 메뉴를 불러옵니다.")
    mock_channel.edit_message_text.assert_called_once()
    args, kwargs = mock_channel.edit_message_text.call_args
    assert args[0] == "888" and args[1] == 777
    assert "자녀분의 현재 학년" in args[2]


def test_grade_change_messages_and_touch_keyboard():
    """Touch buttons like '🎓 학년/지역 설정' and text '학년변경' must present the appropriate menu."""
    mock_channel = MagicMock(spec=TelegramChannel)
    db = AdmissionDatabase(db_path=":memory:")
    bot = AdmissionInteractiveBot(channel=mock_channel, db=db)

    # 1. '🎓 학년/지역 설정' opens settings
    bot.handle_update(_msg("🎓 학년/지역 설정", chat_id="888"))
    mock_channel.send_message.assert_called_once()
    args, kwargs = mock_channel.send_message.call_args
    assert args[0] == "888" and "맞춤 알림 설정 현황" in args[1]

    # 2. '학년변경' presents grade keyboard
    mock_channel.reset_mock()
    bot.handle_update(_msg("학년변경", chat_id="888"))
    mock_channel.send_message.assert_called_once()
    args, kwargs = mock_channel.send_message.call_args
    assert args[0] == "888" and "자녀분의 현재 학년" in args[1]


def test_multi_bot_manager_dispatches_admission_message_and_callbacks():
    """MultiBotManager must dispatch both messages and callbacks to AdmissionInteractiveBot."""
    from market_brief.multi_bot_manager import DynamicBotManager
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    db_path = Path.cwd() / "admission_manager_test.db"
    if db_path.exists():
        db_path.unlink()
    db = MarketBriefDatabase(db_path=str(db_path))
    engine = SubscriptionEngine(db)
    manager = DynamicBotManager(engine)

    mock_opener = MagicMock()
    mock_resp = MagicMock()
    mock_resp.read.return_value = json.dumps({"ok": True, "result": {"message_id": 100}}).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_opener.return_value = mock_resp

    # 1. Callback dispatch
    cb_item = {
        "update_id": 1,
        "callback_query": {
            "id": "cb1",
            "from": {"id": 12345},
            "message": {"message_id": 99, "chat": {"id": 12345}},
            "data": "menu:grade",
        },
    }
    handled, reason = manager._dispatch_admission_bot_update("fake_token", cb_item, opener=mock_opener)
    assert handled is True
    assert reason == "admission_callback_handled"

    # 2. Message dispatch
    msg_item = {
        "update_id": 2,
        "message": {
            "message_id": 100,
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345, "first_name": "학부모"},
            "text": "🎓 학년/지역 설정",
        },
    }
    handled, reason = manager._dispatch_admission_bot_update("fake_token", msg_item, opener=mock_opener)
    assert handled is True
    assert reason == "admission_message_handled"
    del manager, engine, db
    import gc
    gc.collect()
    if db_path.exists():
        db_path.unlink()



# --- Batch B: admission track focus (track_focus, default "ALL") ---------------

def test_child_track_focus_defaults_all_and_is_backward_compatible():
    from admission_brief.models import ChildProfile

    child = ChildProfile()
    assert child.track_focus == "ALL"
    assert "track_focus" not in child.to_dict()  # legacy serialization unchanged
    assert ChildProfile.from_dict({"alias": "첫째", "grade": "HIGH_3_N"}).track_focus == "ALL"
    assert ChildProfile.from_dict({"alias": "첫째", "track_focus": "bogus"}).track_focus == "ALL"
    tagged = ChildProfile(alias="첫째", track_focus="jeongsi")
    assert tagged.track_focus == "JEONGSI"
    assert ChildProfile.from_dict(tagged.to_dict()).track_focus == "JEONGSI"


def test_event_matches_child_track_filter_keeps_untagged_events():
    from admission_brief.models import ChildProfile
    from admission_brief.push_engine import _event_matches_child

    generic = _future_event("g1", EventCategory.BRIEFING, 5, title="2027 대입 전략 설명회")
    jeongsi = _future_event("j1", EventCategory.BRIEFING, 5, title="정시 배치표 설명회")
    susi = _future_event("s1", EventCategory.BRIEFING, 5, title="학생부종합 수시 전략")
    all_child = ChildProfile(grade=TargetGrade.HIGH_3_N)
    assert all(_event_matches_child(e, all_child) for e in (generic, jeongsi, susi))
    jeongsi_child = ChildProfile(grade=TargetGrade.HIGH_3_N, track_focus="JEONGSI")
    assert _event_matches_child(generic, jeongsi_child)  # no track keyword → never dropped
    assert _event_matches_child(jeongsi, jeongsi_child)
    assert not _event_matches_child(susi, jeongsi_child)


def test_settings_track_cycle_button_persists_active_child_track():
    bot, channel = _pillar_bot(chat_id="321")
    bot.handle_update(_pillar_cb("adm:settings"))
    markup = channel.edit_message_text.call_args.kwargs["reply_markup"]
    callbacks = _all_callback_data(markup)
    assert "adm:track:SUSI" in callbacks
    assert all(len(c.encode("utf-8")) <= 64 for c in callbacks)

    bot.handle_update(_pillar_cb("adm:track:SUSI"))
    profile = bot.db.get_subscriber("321")
    assert profile.get_active_child().track_focus == "SUSI"
    assert len(profile.children) == 1 and profile.children[0].alias == "첫째"
    assert profile.target_grade == TargetGrade.HIGH_1_2  # grade untouched
    text = channel.edit_message_text.call_args.args[2]
    assert "수시·학생부" in text
    assert "adm:track:JEONGSI" in _all_callback_data(channel.edit_message_text.call_args.kwargs["reply_markup"])

    bot.handle_update(_pillar_cb("adm:track:NOPE"))
    assert bot.db.get_subscriber("321").get_active_child().track_focus == "SUSI"


# --- 90+ R1: subject track / 계열 (subject_track, default "ALL") ------------------

def test_child_subject_track_defaults_all_and_is_backward_compatible():
    from admission_brief.models import ChildProfile

    child = ChildProfile()
    assert child.subject_track == "ALL"
    assert "subject_track" not in child.to_dict()  # legacy serialization unchanged
    assert ChildProfile.from_dict({"alias": "첫째", "grade": "HIGH_3_N"}).subject_track == "ALL"
    assert ChildProfile.from_dict({"alias": "첫째", "subject_track": "bogus"}).subject_track == "ALL"
    tagged = ChildProfile(alias="첫째", subject_track="science", track_focus="JEONGSI")
    assert tagged.subject_track == "SCIENCE"
    restored = ChildProfile.from_dict(tagged.to_dict())
    assert (restored.subject_track, restored.track_focus) == ("SCIENCE", "JEONGSI")


def test_event_matches_child_subject_filter_keeps_untagged_events():
    from admission_brief.models import ChildProfile
    from admission_brief.push_engine import _event_matches_child

    generic = _future_event("g1", EventCategory.BRIEFING, 5, title="2027 대입 전략 설명회")
    science = _future_event("sc", EventCategory.BRIEFING, 5, title="의대·이공계 진학 설명회")
    arts = _future_event("ar", EventCategory.BRIEFING, 5, title="예체능 실기 전형 설명회")
    human = _future_event("hu", EventCategory.BRIEFING, 5, title="인문계열 논술 특강")
    all_child = ChildProfile(grade=TargetGrade.HIGH_3_N)
    assert all(_event_matches_child(e, all_child) for e in (generic, science, arts, human))
    sci_child = ChildProfile(grade=TargetGrade.HIGH_3_N, subject_track="SCIENCE")
    assert _event_matches_child(generic, sci_child)  # untagged → never dropped
    assert _event_matches_child(science, sci_child)
    assert not _event_matches_child(arts, sci_child)
    assert not _event_matches_child(human, sci_child)
    # Combined with track_focus: both filters must allow the event.
    both = ChildProfile(grade=TargetGrade.HIGH_3_N, subject_track="HUMANITIES", track_focus="JEONGSI")
    assert not _event_matches_child(human, both)  # 논술 → SUSI tagged
    assert _event_matches_child(generic, both)


def test_dday_push_carries_track_and_subject_filter_summary():
    from admission_brief.models import ChildProfile
    from admission_brief.push_engine import build_event_dday_pushes, dday_filter_note
    from datetime import datetime
    from zoneinfo import ZoneInfo

    assert dday_filter_note([ChildProfile()]) == ""
    assert dday_filter_note([ChildProfile(track_focus="JEONGSI", subject_track="SCIENCE")]) == (
        "🎯 맞춤 필터: 정시·수능 · 자연계열"
    )
    db = AdmissionDatabase(db_path=":memory:")
    db.upsert_subscriber(ParentUserProfile(
        chat_id="p", children=[ChildProfile(alias="첫째", grade=TargetGrade.HIGH_1_2, subject_track="SCIENCE")],
    ))
    db.save_event(AdmissionEvent(
        event_id="ev-sci", title="이공계 진학 설명회", organizer="주최", target_grade=TargetGrade.HIGH_1_2,
        event_type=BriefingType.BRIEFING_RECAP, event_date_str="2026-11-25 10:00",
    ))
    db.save_event(AdmissionEvent(
        event_id="ev-arts", title="미술 실기 설명회", organizer="주최", target_grade=TargetGrade.HIGH_1_2,
        event_type=BriefingType.BRIEFING_RECAP, event_date_str="2026-11-25 11:00",
    ))
    pushes = build_event_dday_pushes(db, datetime(2026, 11, 22, 20, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    assert len(pushes) == 1
    assert pushes[0].item_ids == ("ev-sci",)
    assert pushes[0].briefing.so_what.startswith("🎯 맞춤 필터: 자연계열")


def test_settings_subject_cycle_button_persists_active_child_subject():
    bot, channel = _pillar_bot(chat_id="321")
    bot.handle_update(_pillar_cb("adm:settings"))
    text = channel.edit_message_text.call_args.args[2]
    assert "계열:</b> 전체" in text and "D-Day 필터:</b> 전체" in text
    callbacks = _all_callback_data(channel.edit_message_text.call_args.kwargs["reply_markup"])
    assert "adm:subj:HUMANITIES" in callbacks
    assert all(len(c.encode("utf-8")) <= 64 for c in callbacks)

    bot.handle_update(_pillar_cb("adm:track:JEONGSI"))
    bot.handle_update(_pillar_cb("adm:subj:HUMANITIES"))
    profile = bot.db.get_subscriber("321")
    child = profile.get_active_child()
    assert (child.subject_track, child.track_focus) == ("HUMANITIES", "JEONGSI")
    assert profile.target_grade == TargetGrade.HIGH_1_2  # grade untouched
    text = channel.edit_message_text.call_args.args[2]
    assert "D-Day 필터:</b> 정시·수능 · 인문계열" in text
    assert "adm:subj:SCIENCE" in _all_callback_data(channel.edit_message_text.call_args.kwargs["reply_markup"])

    bot.handle_update(_pillar_cb("adm:subj:NOPE"))
    assert bot.db.get_subscriber("321").get_active_child().subject_track == "HUMANITIES"
