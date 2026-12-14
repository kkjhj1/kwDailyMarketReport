"""Group A Phase C: `/start` deep-link funnel attribution + per-bot routing (offline, temp DBs only)."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

from channel_hub.models import KST
from channel_hub.storage import ChannelHubDatabase
from market_brief.deep_link import (
    GroupAContext,
    render_group_a_context_banner,
    resolve_group_a_context,
)

TRAVEL_SLUG = "t_0123456789ab"
BRIEF_SLUG = "20261214_am"
CHUNGYAK_SLUG = "n_0123456789ab"


@pytest.fixture()
def hub_path(tmp_path):
    path = tmp_path / "channel_hub.sqlite3"
    hub = ChannelHubDatabase(path)
    hub.upsert_item(
        "travel_ch", "ICN-NRT:2026-12-20:2026-12-24", slug=TRAVEL_SLUG, source_kind="travel_deal",
        source_key="ICN-NRT:2026-12-20:2026-12-24", content_hash="h1", text_html="<b>도쿄</b>",
        item_context={"cta_prefix": "from_ch_travel_", "kind": "travel", "route": "ICN-NRT",
                      "price_krw": 189000, "airline": "<b>Jeju</b> Air", "departure_date": "2026-12-20"},
    )
    hub.upsert_item(
        "brief_ch", "brief:2026-12-14:am", slug=BRIEF_SLUG, source_kind="brief", source_key="2026-12-14:am",
        content_hash="h2", text_html="<b>시황</b>",
        item_context={"kind": "brief", "slot": "am", "date_kst": "2026-12-14", "symbols": ["KOSPI"]},
    )
    hub.upsert_item(
        "chungyak_ch", "new:2026000123", slug=CHUNGYAK_SLUG, source_kind="chungyak", source_key="2026000123",
        content_hash="h3", text_html="<b>청약</b>",
        item_context={"kind": "chungyak_new", "notice_key": "2026000123", "receipt_start": "2026-12-20",
                      "receipt_end": "2026-12-22", "secret": "{\"raw\": 1}"},
    )
    return path


def _funnel_rows(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM channel_funnel_counts ORDER BY channel_key, slug")]
    finally:
        conn.close()


def _all_cells(path):
    conn = sqlite3.connect(str(path))
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        cells, columns = [], []
        for t in tables:
            cur = conn.execute(f"SELECT * FROM {t}")
            columns.extend(d[0].lower() for d in cur.description)
            for row in cur.fetchall():
                cells.extend(str(v) for v in row)
        return cells, columns
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------ attribution
def test_valid_item_lookup_increments_with_kst_date_and_item_id(hub_path):
    # 15:30 UTC on 12-14 is already 00:30 KST on 12-15.
    now = datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc)
    ctx = resolve_group_a_context(f"/start from_ch_travel_{TRAVEL_SLUG}", db_path=hub_path, now_kst=now)
    assert ctx is not None and ctx.attributed is True
    assert ctx.item_id == "ICN-NRT:2026-12-20:2026-12-24"
    assert ctx.context == {"route": "ICN-NRT", "price_krw": 189000, "airline": "<b>Jeju</b> Air"}
    rows = _funnel_rows(hub_path)
    assert len(rows) == 1
    assert rows[0]["entry_date_kst"] == "2026-12-15"
    assert rows[0]["item_id"] == "ICN-NRT:2026-12-20:2026-12-24"
    assert rows[0]["entry_count"] == 1

    resolve_group_a_context(f"/start from_ch_travel_{TRAVEL_SLUG}", db_path=hub_path, now_kst=now)
    assert _funnel_rows(hub_path)[0]["entry_count"] == 2


def test_record_attribution_false_does_not_count(hub_path):
    ctx = resolve_group_a_context(f"/start from_ch_brief_{BRIEF_SLUG}", db_path=hub_path, record_attribution=False)
    assert ctx is not None and ctx.attributed is False
    assert ctx.context == {"slot": "am", "date_kst": "2026-12-14"}
    assert _funnel_rows(hub_path) == []


def test_unknown_slug_does_not_increment(hub_path):
    ctx = resolve_group_a_context("/start from_ch_travel_t_doesnotexist", db_path=hub_path)
    assert ctx is not None
    assert ctx.item_id is None and ctx.attributed is False and ctx.context == {}
    assert _funnel_rows(hub_path) == []


def test_missing_hub_db_is_never_created(tmp_path, monkeypatch):
    missing = tmp_path / "nope" / "channel_hub.sqlite3"
    ctx = resolve_group_a_context(f"/start from_ch_brief_{BRIEF_SLUG}", db_path=missing)
    assert ctx is not None and ctx.slug == BRIEF_SLUG and ctx.attributed is False and ctx.context == {}
    assert not missing.exists() and not missing.parent.exists()

    env_missing = tmp_path / "env_hub.sqlite3"
    monkeypatch.setenv("CHANNEL_HUB_DB_PATH", str(env_missing))
    ctx2 = resolve_group_a_context(f"/start from_ch_travel_{TRAVEL_SLUG}")
    assert ctx2 is not None and ctx2.attributed is False
    assert not env_missing.exists()


def test_db_error_fails_open(hub_path):
    with patch("channel_hub.storage.ChannelHubDatabase.get_item_by_slug", side_effect=sqlite3.OperationalError("x")):
        ctx = resolve_group_a_context(f"/start from_ch_travel_{TRAVEL_SLUG}", db_path=hub_path)
    assert ctx is not None and ctx.attributed is False
    assert _funnel_rows(hub_path) == []


def test_no_chat_or_user_id_stored_in_hub(hub_path):
    from market_brief.multi_bot_manager import DynamicBotManager, MultiBotInteractionRouter
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    mgr = _manager(hub_path, hub_path.parent / "alerts.sqlite3", MarketBriefDatabase, SubscriptionEngine,
                   MultiBotInteractionRouter, DynamicBotManager)
    uid = "987654321"
    mgr._process_update(mgr.engine.get_bot("travel_bot"), FakeTransport(), _msg(uid, f"/start from_ch_travel_{TRAVEL_SLUG}"), None)
    cells, columns = _all_cells(hub_path)
    assert _funnel_rows(hub_path)[0]["entry_count"] == 1
    assert not any(uid in c for c in cells)
    # `channel_config.cta_bot_username` is a bot handle, not PII: check identifier columns explicitly.
    assert not any((c in {"chat_id", "user_id"} or c.endswith(("_chat_id", "_user_id"))) for c in columns)


# ------------------------------------------------------------------------------------------------ banner
def test_banner_is_escaped_and_whitelisted(hub_path):
    ctx = resolve_group_a_context(f"/start from_ch_travel_{TRAVEL_SLUG}", db_path=hub_path, record_attribution=False)
    banner = render_group_a_context_banner(ctx)
    assert "ICN→NRT" in banner and "189,000원~" in banner
    assert "&lt;b&gt;Jeju&lt;/b&gt; Air" in banner and "<b>Jeju</b>" not in banner
    assert "{" not in banner and "departure_date" not in banner and "cta_prefix" not in banner


def test_chungyak_banner_never_fabricates_fields(hub_path):
    ctx = resolve_group_a_context(f"/start from_ch_chungyak_{CHUNGYAK_SLUG}", db_path=hub_path,
                                  record_attribution=False)
    assert set(ctx.context) == {"kind", "notice_key", "receipt_start", "receipt_end"}
    banner = render_group_a_context_banner(ctx)
    assert "2026000123" in banner and "2026-12-20" in banner and "2026-12-22" in banner
    assert "secret" not in banner and "raw" not in banner
    for forbidden in ("house_name", "단지", "지역", "📍", "None"):
        assert forbidden not in banner

    bare = render_group_a_context_banner(GroupAContext("chungyak_ch", "chungyak_bot", "x", "from_ch_chungyak_x"))
    assert "채널에서" in bare and "공고번호" not in bare and "접수" not in bare


def test_brief_banner_and_none_context():
    ctx = GroupAContext("brief_ch", "brief_bot", BRIEF_SLUG, f"from_ch_brief_{BRIEF_SLUG}",
                        context={"slot": "pm", "date_kst": "2026-12-14"})
    banner = render_group_a_context_banner(ctx)
    assert "2026-12-14" in banner and "마감 시황" in banner
    assert render_group_a_context_banner(None) == ""


# ------------------------------------------------------------------------------- MultiBotManager routing
class FakeTransport:
    def __init__(self):
        self.sent: list[tuple[str, str, object]] = []
        self.acks: list[str] = []

    def send_html(self, chat_id, html_text, inline_keyboard=None):
        self.sent.append((str(chat_id), html_text, inline_keyboard))

    def answer_callback(self, cq_id, text="", show_alert=False):
        self.acks.append(cq_id)

    def edit_message_text(self, chat_id, message_id, html_text, inline_keyboard=None):
        self.sent.append((str(chat_id), html_text, inline_keyboard))


def _msg(uid: str, text: str, update_id: int = 10) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 5,
            "from": {"id": int(uid), "first_name": "채널"},
            "chat": {"id": int(uid), "type": "private", "first_name": "채널"},
            "text": text,
        },
    }


def _manager(hub_path, alerts_path, MarketBriefDatabase, SubscriptionEngine, Router, Manager):
    db = MarketBriefDatabase(db_path=str(alerts_path), env_path=alerts_path.parent / "empty.env")
    engine = SubscriptionEngine(db)
    mgr = Manager(engine, Router(engine))
    mgr.channel_hub_db_path = str(hub_path)
    return mgr


@pytest.fixture()
def mgr(hub_path):
    from market_brief.multi_bot_manager import DynamicBotManager, MultiBotInteractionRouter
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    return _manager(hub_path, hub_path.parent / "alerts.sqlite3", MarketBriefDatabase, SubscriptionEngine,
                    MultiBotInteractionRouter, DynamicBotManager)


def test_free_user_first_cta_uses_slot_then_second_bot_hits_quota(mgr, hub_path):
    uid = "70001"
    transport = FakeTransport()
    with patch.object(mgr, "_dispatch_travel_bot_update", side_effect=AssertionError("domain reached")), \
            patch.object(mgr.engine, "attempt_subscribe", wraps=mgr.engine.attempt_subscribe) as spy:
        ev = mgr._process_update(mgr.engine.get_bot("travel_bot"), transport,
                                 _msg(uid, f"/start from_ch_travel_{TRAVEL_SLUG}"), None)
        assert spy.call_count == 1  # never called twice for one /start
    assert ev["code"] == "SUBSCRIBED"
    assert mgr.engine.is_user_subscribed(uid, "travel_bot")
    assert "채널에서 바로 오셨네요" in transport.sent[0][1] and "ICN→NRT" in transport.sent[0][1]
    assert {r["channel_key"]: r["entry_count"] for r in _funnel_rows(hub_path)} == {"travel_ch": 1}

    transport2 = FakeTransport()
    ev2 = mgr._process_update(mgr.engine.get_bot("chungyak_bot"), transport2,
                              _msg(uid, f"/start from_ch_chungyak_{CHUNGYAK_SLUG}", 11), None)
    assert ev2["code"] == "QUOTA_EXCEEDED"
    assert not mgr.engine.is_user_subscribed(uid, "chungyak_bot")
    assert "2026000123" in transport2.sent[0][1]
    assert "info:swap:travel_bot:chungyak_bot" in json.dumps(transport2.sent[0][2])
    counts = {r["channel_key"]: r["entry_count"] for r in _funnel_rows(hub_path)}
    assert counts == {"travel_ch": 1, "chungyak_ch": 1}


def test_plain_start_unchanged_and_no_funnel(mgr, hub_path):
    uid = "70002"
    out_plain = mgr.router.handle_interaction("travel_bot", uid, text="/start")
    assert out_plain["result_code"] == "SUBSCRIBED"
    assert "채널에서" not in out_plain["reply_html"]
    transport = FakeTransport()
    with patch.object(mgr, "_dispatch_travel_bot_update", return_value=(True, "travel_message_handled")) as disp:
        mgr._process_update(mgr.engine.get_bot("travel_bot"), transport, _msg(uid, "/start"), None)
    assert disp.call_args.kwargs == {}
    assert _funnel_rows(hub_path) == []


def test_payload_for_other_bot_is_ignored(mgr, hub_path):
    uid = "70003"
    transport = FakeTransport()
    ev = mgr._process_update(mgr.engine.get_bot("travel_bot"), transport,
                             _msg(uid, f"/start from_ch_brief_{BRIEF_SLUG}"), None)
    assert ev["code"] == "SUBSCRIBED"
    assert "채널에서" not in transport.sent[0][1]
    assert _funnel_rows(hub_path) == []


def test_subscribed_travel_and_chungyak_receive_start_context_once(mgr, hub_path):
    uid_t, uid_c = "70004", "70005"
    assert mgr.engine.attempt_subscribe(uid_t, "travel_bot")["code"] == "SUBSCRIBED"
    assert mgr.engine.attempt_subscribe(uid_c, "chungyak_bot")["code"] == "SUBSCRIBED"
    with patch.object(mgr, "_dispatch_travel_bot_update", return_value=(True, "travel_message_handled")) as t_disp, \
            patch.object(mgr, "_dispatch_chungyak_bot_update", return_value=(True, "chungyak_message_handled")) as c_disp:
        mgr._process_update(mgr.engine.get_bot("travel_bot"), FakeTransport(),
                            _msg(uid_t, f"/start from_ch_travel_{TRAVEL_SLUG}"), None)
        mgr._process_update(mgr.engine.get_bot("chungyak_bot"), FakeTransport(),
                            _msg(uid_c, f"/start from_ch_chungyak_{CHUNGYAK_SLUG}"), None)
    t_ctx = t_disp.call_args.kwargs["start_context"]
    c_ctx = c_disp.call_args.kwargs["start_context"]
    assert (t_ctx.bot_id, t_ctx.slug, t_ctx.attributed) == ("travel_bot", TRAVEL_SLUG, True)
    assert (c_ctx.bot_id, c_ctx.slug, c_ctx.attributed) == ("chungyak_bot", CHUNGYAK_SLUG, True)
    counts = {r["channel_key"]: r["entry_count"] for r in _funnel_rows(hub_path)}
    assert counts == {"travel_ch": 1, "chungyak_ch": 1}


# ------------------------------------------------------------------------------------- domain renderers
def test_travel_start_shows_banner_without_creating_watch():
    from travel_brief.flight_engine import FlightEngine
    from travel_brief.interactive import TravelInteractiveHandler, dispatch_travel_update

    h = TravelInteractiveHandler(bot_token="dummy_token", engine=FlightEngine(live_naver=False))
    h.tg = MagicMock()
    h.tg.send_text.return_value = "501"
    try:
        ctx = GroupAContext("travel_ch", "travel_bot", TRAVEL_SLUG, f"from_ch_travel_{TRAVEL_SLUG}",
                            context={"route": "ICN-NRT", "price_krw": 189000, "airline": "<i>X</i>"})
        subs: list = []
        item = _msg("71001", f"/start@KwTravelBot from_ch_travel_{TRAVEL_SLUG}")
        handled = dispatch_travel_update(h, item, on_subscribe=lambda c, n: subs.append(c), start_context=ctx)
        assert handled == (True, "travel_message_handled")
        text = h.tg.send_text.call_args[0][1]
        assert "ICN→NRT" in text and "&lt;i&gt;X&lt;/i&gt;" in text and "트래블 패스파인더" in text
        assert subs == ["71001"]
        markup = h.tg.send_text.call_args.kwargs.get("reply_markup") or {}
        for row in markup.get("inline_keyboard", []):
            for btn in row:
                if "callback_data" in btn:
                    assert len(btn["callback_data"].encode("utf-8")) <= 64
                    assert not btn["callback_data"].startswith("trv:w:add")

        h.tg.send_text.reset_mock()
        assert h.handle_text_message("71001", 2, "71001", "/start", {}) == (True, "travel_start")
        assert "채널에서" not in h.tg.send_text.call_args[0][1]
    finally:
        h.shutdown()


def _chungyak_bot(access=None):
    from chungyak_brief.channels.telegram import ChungyakTelegramChannel
    from chungyak_brief.interactive_bot import ChungyakInteractiveBot
    from chungyak_brief.storage.db import ChungyakDatabase

    channel = ChungyakTelegramChannel(token="", dry_run=True)
    return ChungyakInteractiveBot(db=ChungyakDatabase(":memory:"), channel=channel, access_checker=access), channel


def test_chungyak_start_banner_after_access_check():
    ctx = GroupAContext("chungyak_ch", "chungyak_bot", CHUNGYAK_SLUG, f"from_ch_chungyak_{CHUNGYAK_SLUG}",
                        context={"notice_key": "2026000123", "kind": "chungyak_new"})
    bot, channel = _chungyak_bot()
    upd = {"message": {"chat": {"id": "c1", "type": "private"}, "text": f"/start from_ch_chungyak_{CHUNGYAK_SLUG}"}}
    assert bot.handle_update(upd, start_context=ctx) == "/start"
    text = channel.call_log[-1][1]["text"]
    assert "2026000123" in text and "청약 알림 구독" in text and "접수 " not in text.split("\n\n")[0]
    assert bot.handle_update({"message": {"chat": {"id": "c1"}, "text": "/start"}}) == "/start"
    assert "채널에서" not in channel.call_log[-1][1]["text"]

    locked_bot, locked_channel = _chungyak_bot(access=lambda _cid: False)
    assert locked_bot.handle_update(upd, start_context=ctx) == "locked"
    assert "2026000123" not in locked_channel.call_log[-1][1]["text"]


def test_chungyak_runner_poll_update_resolves_context(hub_path):
    import chungyak_bot_runner

    bot = MagicMock()
    upd = {"update_id": 1, "message": {"chat": {"id": 5, "type": "private"},
                                       "text": f"/start from_ch_chungyak_{CHUNGYAK_SLUG}"}}
    chungyak_bot_runner.handle_poll_update(bot, upd, db_path=hub_path)
    ctx = bot.handle_update.call_args.kwargs["start_context"]
    assert ctx.context["notice_key"] == "2026000123"
    chungyak_bot_runner.handle_poll_update(bot, {"update_id": 2, "message": {"chat": {"id": 5}, "text": "/start"}},
                                           db_path=hub_path)
    assert bot.handle_update.call_args.kwargs == {}
    assert _funnel_rows(hub_path)[0]["entry_count"] == 1


def test_travel_runner_poll_update_resolves_context_and_banner(hub_path):
    import travel_bot_runner
    from travel_brief.flight_engine import FlightEngine
    from travel_brief.interactive import TravelInteractiveHandler

    h = TravelInteractiveHandler(bot_token="dummy_token", engine=FlightEngine(live_naver=False))
    h.tg = MagicMock()
    h.tg.send_text.return_value = "601"
    db = MagicMock()
    try:
        item = _msg("71002", f"/start from_ch_travel_{TRAVEL_SLUG}")
        assert travel_bot_runner.handle_poll_update(h, db, item, channel_hub_db_path=hub_path) == (
            True, "travel_message_handled")
        text = h.tg.send_text.call_args[0][1]
        assert "채널에서" in text and "ICN→NRT" in text and "189,000원~" in text
        assert "&lt;b&gt;Jeju&lt;/b&gt; Air" in text and "<b>Jeju</b>" not in text
        assert db.add_recipient.call_args.kwargs.get("topic") == "TRAVEL"
        assert db.add_recipient.call_args[0][0] == "71002"
        rows = _funnel_rows(hub_path)
        assert [(r["channel_key"], r["entry_count"]) for r in rows] == [("travel_ch", 1)]

        h.tg.send_text.reset_mock()
        travel_bot_runner.handle_poll_update(h, db, _msg("71002", "/start", 11), channel_hub_db_path=hub_path)
        assert "채널에서" not in h.tg.send_text.call_args[0][1]
        travel_bot_runner.handle_poll_update(h, db, _msg("71002", f"/start from_ch_brief_{BRIEF_SLUG}", 12),
                                             channel_hub_db_path=hub_path)
        assert _funnel_rows(hub_path)[0]["entry_count"] == 1  # plain / other-bot payloads never count
        cells, _ = _all_cells(hub_path)
        assert not any("71002" in c for c in cells)
    finally:
        h.shutdown()


# ------------------------------------------------------------------------------------------- portal path
def test_portal_start_banner_and_one_tap_subscribe_with_quota(hub_path):
    import portal_bot_runner
    from portal_hub.db import PortalDatabase
    from portal_hub.interactive import handle_callback_query
    from portal_hub.models import BotServiceType

    db = PortalDatabase(":memory:")
    user = db.get_or_create_user(user_id=72001, chat_id=72001, username="u", first_name="포털")
    subs = db.get_user_subscriptions(72001)
    plain_text, plain_kb = portal_bot_runner.render_start_or_home("/start", user, subs)
    assert portal_bot_runner.render_start_view("/start", user, subs, None) == (plain_text, plain_kb)

    ctx = portal_bot_runner.resolve_portal_start_context(f"/start from_ch_brief_{BRIEF_SLUG}", db_path=hub_path)
    assert ctx is not None and ctx.bot_id == "brief_bot" and ctx.attributed is True
    text, kb = portal_bot_runner.render_start_view(f"/start from_ch_brief_{BRIEF_SLUG}", user, subs, ctx)
    assert text.endswith(plain_text) and "2026-12-14" in text
    callbacks = [b.get("callback_data") for row in kb["inline_keyboard"] for b in row]
    assert callbacks[0] == "info:sub:brief_bot"
    assert all(len(c.encode("utf-8")) <= 64 for c in callbacks if c)
    assert portal_bot_runner.resolve_portal_start_context("/start", db_path=hub_path) is None
    assert portal_bot_runner.resolve_portal_start_context("/menu from_ch_brief_x", db_path=hub_path) is None

    client = MagicMock()
    client.edit_message_text.return_value = True

    def tap(data, n):
        handle_callback_query({"id": f"cq{n}", "data": data, "from": {"id": 72001},
                               "message": {"message_id": n, "chat": {"id": 72001}}}, db, client)

    tap("info:sub:brief_bot", 1)
    assert db.get_user_subscriptions(72001)[BotServiceType.BRIEF] is True
    tap("info:sub:travel_bot", 2)  # WHITE/FREE: 1 slot -> second product refused
    assert db.get_user_subscriptions(72001)[BotServiceType.TRAVEL] is False
    assert client.send_message.called
