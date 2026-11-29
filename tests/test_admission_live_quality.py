"""Regression tests: live notice quality, D-Day safety, onboarding/nav and multi-ACK."""
import sqlite3
import urllib.error
from datetime import datetime, timedelta
from email.message import Message
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from admission_brief.ai_curator import AICurator
from admission_brief.catalog import KnowledgeCatalog
from admission_brief.channels.telegram import TelegramChannel, format_admission_html
from admission_brief.channels.telegram_limiter import SafeTelegramDispatcher, TelegramRateLimiter
from admission_brief.collector import MOE_LIST_URL, SEN_LIST_URL, AdmissionCollector, is_excluded_official_title
from admission_brief.interactive_bot import (
    AdmissionInteractiveBot,
    build_glossary_detail_keyboard,
    build_glossary_menu_keyboard,
)
from admission_brief.fixtures.glossary import get_glossary_entry
from admission_brief.models import (
    AdmissionEvent,
    BriefingType,
    ChildProfile,
    EducationStage,
    EventCategory,
    GradeLevel,
    ParentUserProfile,
    TargetGrade,
)
from admission_brief.push_engine import (
    build_event_dday_pushes,
    build_policy_pushes,
    build_weekly_personalized_pushes,
)
from admission_brief.storage.db import AdmissionDatabase

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 26, 9, 0, tzinfo=KST)
WEEKLY_NOW = datetime(2026, 11, 22, 20, 0, tzinfo=KST)


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body
        self.headers = Message()
        self.headers["Content-Type"] = "text/html; charset=utf-8"

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _opener(pages):
    def call(req, timeout=None):
        body = pages.get(req.full_url)
        if body is None:
            raise urllib.error.URLError("no fixture")
        return _FakeResp(body)
    return call


SEN_HTML = """<table><tbody>
<tr><td>1</td><td><a href="/user/bbs/BD_selectBbs.do?q_bbsSn=1069&amp;q_bbsDocNo=20261124000000001">2027 정시 대입 설명회 안내</a></td><td>2026-11-24</td></tr>
<tr><td>2</td><td><a href="/user/bbs/BD_selectBbs.do?q_bbsSn=1069&amp;q_bbsDocNo=20261124000000002">진로진학 강사  인력풀 모집</a></td><td>2026-11-24</td></tr>
<tr><td>3</td><td><a href="/user/bbs/BD_selectBbs.do?q_bbsSn=1069&amp;q_bbsDocNo=20261124000000003">대입 지진 대비 수험생 안내</a></td><td>2026-11-24</td></tr>
</tbody></table>""".encode("utf-8")

MOE_HTML = """<table><tbody>
<tr><td>1</td><td><a href="#" onclick="goView('294','90001')">2027학년도 수능 응시수수료 환불 안내</a></td><td>대입정책과</td><td>2026-11-24</td></tr>
<tr><td>2</td><td><a href="#" onclick="goView('294','90002')">수능 부정행위 심의 결과 발표</a></td><td>대입정책과</td><td>2026-11-24</td></tr>
<tr><td>3</td><td><a href="#" onclick="goView('294','90003')">교원 임용 시험 입학 관련 입법예고</a></td><td>교원정책과</td><td>2026-11-24</td></tr>
</tbody></table>""".encode("utf-8")


def _collector(db=None):
    pages = {SEN_LIST_URL.format(bbs_sn="1069"): SEN_HTML, MOE_LIST_URL.format(board_id="294"): MOE_HTML}
    return AdmissionCollector(db=db or AdmissionDatabase(":memory:"), curator=AICurator(), opener=_opener(pages))


# ---------------------------------------------------------------- 1. live filter / topic / D-Day
def test_negative_keywords_filter_sen_and_moe_with_whitespace_normalization():
    assert is_excluded_official_title("강사　인력풀 모집")  # full-width space (NFKC)
    assert not is_excluded_official_title("2027 정시 대입 설명회 안내")
    collector = _collector()
    sen = collector.collect_sen_board("1069", TargetGrade.HIGH_3_N, EventCategory.BRIEFING, now_kst=NOW)
    assert [e.title for e in sen] == ["2027 정시 대입 설명회 안내"]
    moe = collector.collect_moe_press("294", now_kst=NOW)
    assert [e.title for e in moe] == ["2027학년도 수능 응시수수료 환불 안내"]


def test_official_events_are_not_dday_eligible_and_have_topic_summary():
    moe = _collector().collect_moe_press("294", now_kst=NOW)[0]
    assert moe.dday_eligible is False
    assert moe.to_dict()["dday_eligible"] is False
    assert "대입" in moe.summary_3lines[1]
    assert all("마감" not in line for line in moe.summary_3lines)


def test_summarize_official_notice_topics_are_deterministic():
    curator = AICurator()
    cases = {
        "후기고 배정 안내": "고교 입학",
        "고교학점제 운영 개선": "고교학점제",
        "국가장학금 2차 신청": "장학",
        "초등 돌봄 입학 안내": "입학·진학",
    }
    for title, expected in cases.items():
        result = curator.summarize_official_notice(title, "교육부", "2026-11-24")
        assert expected in result["summary_3lines"][1], title
        assert result == curator.summarize_official_notice(title, "교육부", "2026-11-24")


def test_dday_eligible_roundtrip_and_legacy_migration(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE admission_events (event_id TEXT PRIMARY KEY, title TEXT NOT NULL, organizer TEXT NOT NULL, "
        "target_grade TEXT NOT NULL, event_type TEXT NOT NULL, event_date_str TEXT NOT NULL, booking_opens_at TEXT, "
        "is_first_come INTEGER NOT NULL DEFAULT 0, booking_url TEXT, summary_3lines_json TEXT, so_what TEXT, "
        "action_todos_json TEXT, pdf_attachment_path TEXT, credibility_score INTEGER NOT NULL DEFAULT 80, "
        "status TEXT NOT NULL DEFAULT 'SCHEDULED', created_at TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO admission_events (event_id, title, organizer, target_grade, event_type, "
                 "event_date_str, created_at) VALUES ('old', 't', 'o', 'ALL', 'BRIEFING_RECAP', '2026-11-29', "
                 "'2026-11-01T00:00:00')")
    conn.commit()
    conn.close()
    db = AdmissionDatabase(str(path))
    assert db.get_event("old").dday_eligible is True
    db.save_event(AdmissionEvent(event_id="new", title="t", organizer="o", target_grade=TargetGrade.ALL,
                                 event_type=BriefingType.BRIEFING_RECAP, event_date_str="2026-11-29",
                                 dday_eligible=False))
    assert db.get_event("new").dday_eligible is False


def test_dday_skips_publication_dated_and_policy_events():
    db = AdmissionDatabase(":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="p", target_grade=TargetGrade.HIGH_1_2))
    base = dict(organizer="o", target_grade=TargetGrade.HIGH_1_2, event_date_str="2026-11-25 10:00")
    db.save_event(AdmissionEvent(event_id="ok", title="행사", event_type=BriefingType.BRIEFING_RECAP, **base))
    db.save_event(AdmissionEvent(event_id="post", title="게시", event_type=BriefingType.BRIEFING_RECAP,
                                 dday_eligible=False, **base))
    db.save_event(AdmissionEvent(event_id="pol", title="정책", event_type=BriefingType.POLICY_TRANSLATE, **base))
    pushes = build_event_dday_pushes(db, WEEKLY_NOW)
    assert len(pushes) == 1 and pushes[0].item_ids == ("ok",)


def test_policy_stream_includes_live_policy_translate_events_once():
    db = AdmissionDatabase(":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="p", target_grade=TargetGrade.HIGH_3_N))
    for event in _collector().collect_moe_press("294", now_kst=NOW):
        db.save_event(event)
    db.save_event(AdmissionEvent(event_id="stale", title="만료 공지", organizer="교육부",
                                 target_grade=TargetGrade.ALL, event_type=BriefingType.POLICY_TRANSLATE,
                                 event_date_str="2026-01-01", expires_at=NOW - timedelta(days=1)))
    catalog = MagicMock()
    catalog.filter.return_value = ()
    pushes = build_policy_pushes(db, catalog, NOW)
    assert len(pushes) == 1
    assert pushes[0].item_ids == ("moe_294_90001",)
    assert pushes[0].briefing.urgency == "NORMAL"
    assert "긴급" not in pushes[0].briefing.headline
    db.record_content_sent("p", "moe_294_90001", "EVENT", "policy")
    assert build_policy_pushes(db, catalog, NOW) == []
    db2 = AdmissionDatabase(":memory:")
    db2.upsert_subscriber(ParentUserProfile(chat_id="q", target_grade=TargetGrade.HIGH_3_N))
    db2.update_alert_preferences("q", policy=False)
    db2.save_event(db.get_event("moe_294_90001"))
    assert build_policy_pushes(db2, catalog, NOW) == []


# ---------------------------------------------------------------- 2. onboarding & navigation
def _bot():
    channel = MagicMock(spec=TelegramChannel)
    channel.edit_message_text.return_value = True
    channel.edit_message_reply_markup.return_value = True
    channel.send.return_value = "1"
    db = AdmissionDatabase(":memory:")
    return AdmissionInteractiveBot(channel, db), channel, db


def _callbacks(markup):
    return [b.get("callback_data") for row in markup["inline_keyboard"] for b in row]


def test_start_uses_stage_keyboard_and_broad_copy():
    bot, channel, _ = _bot()
    bot.handle_update({"message": {"chat": {"id": 10}, "from": {"id": 10, "first_name": "A"}, "text": "/start"}})
    text = channel.send_message.call_args[0][1]
    markup = channel.send_message.call_args[1]["reply_markup"]
    assert "초·중·고 자녀 맞춤형 학업·입시 비서" in text and "대치동" not in text
    callbacks = _callbacks(markup)
    assert callbacks[0] == "adm:stage:ELEMENTARY" and "adm:stage:HIGH" in callbacks
    assert "adm:settings" not in callbacks  # include_back=False on first contact


def test_legacy_grade_callback_still_works():
    bot, channel, db = _bot()
    bot.handle_update({"callback_query": {"id": "c", "data": "grade:HIGH_1_2", "from": {"id": 10},
                                          "message": {"message_id": 3, "chat": {"id": 10}}}})
    assert db.get_subscriber("10").get_active_child().grade == TargetGrade.HIGH_1_2


def test_glossary_back_goes_to_knowledge_and_home():
    assert _callbacks(build_glossary_menu_keyboard())[-2:] == ["adm:knowledge", "adm:main"]
    detail = _callbacks(build_glossary_detail_keyboard(get_glossary_entry("NAPCHI")))
    assert "adm:menu" not in detail and "adm:knowledge" in detail and "adm:main" in detail


def test_todo_factcheck_and_hot_events_have_home_button():
    for data in ("adm:todo", "adm:fact", "adm:hot"):
        bot, channel, db = _bot()
        db.upsert_subscriber(ParentUserProfile(chat_id="10", target_grade=TargetGrade.HIGH_3_N))
        bot.handle_update({"callback_query": {"id": "c", "data": data, "from": {"id": 10},
                                              "message": {"message_id": 3, "chat": {"id": 10}}}})
        markups = [c[1].get("reply_markup") for c in channel.send.call_args_list]
        markups += [c[1].get("reply_markup") for c in channel.send_message.call_args_list]
        last = [m for m in markups if m][-1]
        assert "adm:main" in _callbacks(last), data


# ---------------------------------------------------------------- 3. multi-child labels & multi-ACK
def _two_child_db():
    db = AdmissionDatabase(":memory:")
    profile = ParentUserProfile(chat_id="10", children=[
        ChildProfile(alias="첫째", education_stage=EducationStage.HIGH, grade_level=GradeLevel.H1),
        ChildProfile(alias="둘째", education_stage=EducationStage.MIDDLE, grade_level=GradeLevel.M2),
    ])
    db.upsert_subscriber(profile)
    db.add_child("10", ChildProfile(alias="둘째", education_stage=EducationStage.MIDDLE, grade_level=GradeLevel.M2))
    return db


def test_weekly_multichild_lines_keep_child_labels_and_titled_ack_buttons():
    db = _two_child_db()
    push = build_weekly_personalized_pushes(db, KnowledgeCatalog(), WEEKLY_NOW)[0]
    assert any(line.startswith("[첫째 · 고1학년]") for line in push.briefing.summary_3lines)
    html_text = format_admission_html(push.briefing)
    assert "[첫째 · 고1학년]" in html_text
    ack = [b for row in push.reply_markup["inline_keyboard"] for b in row if b["callback_data"].startswith("adm:ack:")]
    assert len(ack) >= 2
    assert all("·" in b["text"] and "첫째" not in b["callback_data"] for b in ack)
    assert all(len(b["callback_data"].encode()) <= 64 for b in ack)


def test_dispatcher_saves_message_mapping_and_multi_ack_rebuilds_keyboard():
    db = _two_child_db()
    push = build_weekly_personalized_pushes(db, KnowledgeCatalog(), WEEKLY_NOW)[0]
    send_channel = MagicMock(spec=TelegramChannel)
    send_channel.send.return_value = "555"
    assert SafeTelegramDispatcher(TelegramRateLimiter(1000, 0)).dispatch_personalized([push], db, send_channel)["sent"] == 1
    assert db.get_push_message_items("10", "555") == list(push.item_ids)

    channel = MagicMock(spec=TelegramChannel)
    channel.edit_message_text.return_value = True
    channel.edit_message_reply_markup.return_value = True
    bot = AdmissionInteractiveBot(channel, db)
    items = list(push.item_ids)

    def tap(item):
        bot.handle_update({"callback_query": {"id": f"cb-{item}", "data": f"adm:ack:{item}", "from": {"id": 10},
                                              "message": {"message_id": 555, "chat": {"id": 10}}}})

    tap(items[0])
    assert db.is_card_acked("10", items[0])
    channel.edit_message_text.assert_not_called()
    markup = channel.edit_message_reply_markup.call_args[0][2]
    rows = markup["inline_keyboard"]
    assert rows[0][0]["text"].startswith("✅ 확인됨")
    assert all(r[0]["text"].startswith("✅ 확인 완료") for r in rows[1:len(items)])
    for item in items[1:]:
        tap(item)
    assert "확인 완료" in channel.edit_message_text.call_args[0][2]
    assert "adm:main" in _callbacks(channel.edit_message_text.call_args[1]["reply_markup"])


def test_single_item_ack_keeps_final_screen():
    db = AdmissionDatabase(":memory:")
    db.upsert_subscriber(ParentUserProfile(chat_id="10", target_grade=TargetGrade.HIGH_1_2))
    db.record_content_sent("10", "event-dday", "EVENT", "dday:D3")
    db.save_push_message("10", 7, ["event-dday"], "dday:D3")
    channel = MagicMock(spec=TelegramChannel)
    channel.edit_message_text.return_value = True
    bot = AdmissionInteractiveBot(channel, db)
    bot.handle_update({"callback_query": {"id": "c", "data": "adm:ack:event-dday", "from": {"id": 10},
                                          "message": {"message_id": 7, "chat": {"id": 10}}}})
    channel.edit_message_reply_markup.assert_not_called()
    assert "확인 완료" in channel.edit_message_text.call_args[0][2]


def test_edit_message_reply_markup_treats_not_modified_as_success():
    channel = TelegramChannel("token")
    with patch.object(channel, "_api_call", side_effect=RuntimeError("Bad Request: message is not modified")):
        assert channel.edit_message_reply_markup("1", 2, {"inline_keyboard": []}) is True
    with patch.object(channel, "_api_call", side_effect=RuntimeError("message to edit not found")):
        assert channel.edit_message_reply_markup("1", 2, {"inline_keyboard": []}) is False
    with patch.object(channel, "_api_call", return_value={"ok": True}) as api:
        assert channel.edit_message_reply_markup("1", 2, {"inline_keyboard": []}) is True
    assert api.call_args[0][0] == "editMessageReplyMarkup"


def test_personalized_dispatch_window_policy_is_noon_only_and_unknown_fails_closed():
    from admission_bot_runner import personalized_dispatch_window

    kst = ZoneInfo("Asia/Seoul")
    for hh, mm, expected in ((11, 44, False), (11, 45, True), (12, 0, True), (12, 15, True),
                             (12, 16, False), (9, 0, False), (20, 0, False)):
        assert personalized_dispatch_window("policy", datetime(2026, 12, 1, hh, mm, tzinfo=kst)) is expected, (hh, mm)
    # naive datetimes are interpreted as KST
    assert personalized_dispatch_window("policy", datetime(2026, 12, 1, 12, 5)) is True
    # 03:00 UTC == 12:00 KST
    assert personalized_dispatch_window("policy", datetime(2026, 12, 1, 3, 0, tzinfo=ZoneInfo("UTC"))) is True
    assert personalized_dispatch_window("unknown", datetime(2026, 12, 1, 12, 0, tzinfo=kst)) is False
