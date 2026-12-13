"""Comprehensive Unit & End-to-End Integration Tests for Portal Hub Menu Bot.
Verifies complete subscription connection across alerts.sqlite3, brief_bot, travel_bot, and admission_bot.
"""
import gc
import html
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from market_brief.storage.db import MarketBriefDatabase
from portal_hub.db import PortalDatabase
from portal_hub.interactive import (
    _get_admin_console_url,
    _sync_domain_alerts,
    build_slot_gauge,
    build_swap_callback_data,
    handle_callback_query,
    render_catalog_all_view,
    render_category_home_view,
    render_category_view,
    render_help_view,
    render_main_menu,
    render_search_results_view,
    render_subscription_view,
    render_tier_benefits_view,
    send_admin_new_user_alert,
    send_admin_tier_upgrade_alert,
)
from portal_hub import models as portal_models
from portal_hub.models import BotCategory, BotServiceType, UserProfile, UserTier
from portal_hub.telegram import TelegramPortalClient


def _simulate_wip_bots(*bots: BotServiceType):
    """No Menu Bot service is WIP any more (all 7 are PUBLIC). Generic hidden/WIP-bot guards are still
    exercised by re-classifying the given bots as non-public via `portal_hub.models.PUBLIC_BOT_SERVICES`
    (read by `BotServiceType.is_public` at call time). Usable as a decorator or context manager."""
    return patch.object(
        portal_models, "PUBLIC_BOT_SERVICES", portal_models.PUBLIC_BOT_SERVICES - frozenset(bots)
    )

# Real domain runners
from travel_bot_runner import run_briefing as run_travel_briefing


class PortalHubUnitTests(unittest.TestCase):
    """Unit Tests: Models, Gauges, Views, Navigation."""

    def test_tier_specifications(self):
        """Validate all tier slot quotas matching alerts.sqlite3 tier_policies."""
        self.assertEqual(UserTier.WHITE.max_slots, 1)
        self.assertEqual(UserTier.FREE.max_slots, 1)
        self.assertEqual(UserTier.GREEN.max_slots, 3)
        self.assertEqual(UserTier.RED.max_slots, 5)
        self.assertGreater(UserTier.BLACK.max_slots, 100)

        self.assertEqual(UserTier.WHITE.gauge_char, "◽")
        self.assertEqual(UserTier.GREEN.gauge_char, "🟩")
        self.assertEqual(UserTier.RED.gauge_char, "🟥")
        self.assertEqual(UserTier.BLACK.gauge_char, "⬛")

    def test_slot_gauge_formatting(self):
        """Test graphical gauge strings across counts and tiers."""
        # 0 of 1
        self.assertEqual(build_slot_gauge(0, UserTier.WHITE), "[ ◽ ] 0/1개 사용 중")
        # 1 of 1 (FULL)
        self.assertEqual(build_slot_gauge(1, UserTier.WHITE), "[ ◽ ] 1/1개 사용 중 (FULL)")
        # 1 of 3
        self.assertEqual(build_slot_gauge(1, UserTier.GREEN), "[ 🟩 ◽ ◽ ] 1/3개 사용 중")
        # 3 of 3 (FULL)
        self.assertEqual(build_slot_gauge(3, UserTier.GREEN), "[ 🟩 🟩 🟩 ] 3/3개 사용 중 (FULL)")
        # 2 of 5
        self.assertEqual(build_slot_gauge(2, UserTier.RED), "[ 🟥 🟥 ◽ ◽ ◽ ] 2/5개 사용 중")
        # BLACK unlimited
        self.assertEqual(build_slot_gauge(3, UserTier.BLACK), "[ ⬛ ⬛ ⬛ ★ ] 3개 활성화 (무제한)")

    def test_all_seven_bots_are_public(self):
        """All 7 enum members are public (yolo_bot = 여가 promoted to PUBLIC; no WIP bots remain)."""
        self.assertEqual(
            {b.value for b in BotServiceType},
            {"brief_bot", "admission_bot", "travel_bot", "silver_bot", "kids_bot", "yolo_bot", "chungyak_bot"},
        )
        public = {b for b in BotServiceType if b.is_public}
        self.assertEqual(
            public,
            {BotServiceType.BRIEF, BotServiceType.TRAVEL, BotServiceType.KIDS, BotServiceType.YOLO,
             BotServiceType.ADMISSION, BotServiceType.CHUNGYAK, BotServiceType.SILVER},
        )
        self.assertTrue(BotServiceType.SILVER.is_public)
        self.assertTrue(BotServiceType.YOLO.is_public)
        self.assertEqual(BotServiceType.YOLO.title, "🏄 여가 (주말·OTT·전시)")
        self.assertEqual(BotServiceType.YOLO.short_name, "여가")
        self.assertEqual(BotServiceType.ADMISSION.title, "🎓 대입/수시 입시")
        self.assertEqual(BotServiceType.ADMISSION.short_name, "입시 정보")
        self.assertEqual(BotServiceType.KIDS.title, "🍼 키즈 (체험 & 응급육아)")
        self.assertEqual(BotServiceType.KIDS.short_name, "키즈")
        for b in BotServiceType:
            self.assertNotIn("나침반", b.title)
            self.assertNotIn("나침반", b.short_name)
            self.assertNotIn("욜로", b.title)
            self.assertNotIn("욜로", b.short_name)
        mock_db = PortalDatabase(":memory:")
        self.assertEqual(mock_db.get_bots_by_category(BotCategory.EDU), [BotServiceType.ADMISSION])
        self.assertEqual(
            mock_db.get_bots_by_category(BotCategory.FINANCE), [BotServiceType.BRIEF, BotServiceType.CHUNGYAK]
        )
        self.assertEqual(
            mock_db.get_bots_by_category(BotCategory.LIFE),
            [BotServiceType.TRAVEL, BotServiceType.SILVER, BotServiceType.KIDS, BotServiceType.YOLO],
        )
        # chungyak_bot is seeded active with its public handle (no BOT_NOT_FOUND / BOT_INACTIVE)
        with mock_db._get_conn() as conn:
            row = conn.execute(
                "SELECT is_active, telegram_username FROM bots WHERE bot_id = 'chungyak_bot'"
            ).fetchone()
        self.assertEqual(tuple(row), (1, "KwAptApply_bot"))

    def test_public_views_omit_legacy_bot_names(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="t", tier=UserTier.BLACK)
        subs = {b: b.is_public for b in BotServiceType}
        # Legacy display names retired by the 여가·입시·키즈 rename must never surface in Menu Bot views.
        hidden_names = ("욜로", "욜로 라이프", "나침반")
        views = {
            "main": render_main_menu(user, subs)[0],
            "cat_home": render_category_home_view()[0],
            "help": render_help_view()[0],
            "catalog": render_catalog_all_view(user, subs)[0],
            "search_empty": render_search_results_view("없음", [], user, subs)[0],
        }
        for key, text in views.items():
            for name in hidden_names:
                self.assertNotIn(name, text, f"{key} leaks {name}")
            self.assertNotIn("6대", text, key)
        self.assertIn("준비중", views["cat_home"])  # BIZ is still a placeholder category
        self.assertIn("(여행 특가, 부모님 복지, 키즈, 여가)", views["cat_home"])
        self.assertIn("(입시 정보)", views["cat_home"])
        self.assertIn("(시황 브리핑, 청약 알림)", views["cat_home"])
        self.assertIn("전체 구독 한눈에 보기", views["catalog"])
        for name in ("입시 정보", "청약 알림", "부모님 복지", "키즈", "여가"):
            self.assertIn(name, views["catalog"])

        # All 7 bots are public: main-menu chips and subscription rows include 여가 (yolo_bot)
        all_subs = {b: True for b in BotServiceType}
        main_text, _ = render_main_menu(user, all_subs)
        self.assertIn("내 활성 구독 (7개)", main_text)
        self.assertIn("부모님 복지", main_text)
        self.assertIn("여가", main_text)
        self.assertIn(
            "📊 <b>구독 슬롯</b>: <b>[ ⬛ ⬛ ⬛ ★ ] 7개 활성화 (무제한)</b>",
            main_text,
        )
        for name in hidden_names:
            self.assertNotIn(name, main_text)
        _, sub_markup = render_subscription_view(user, all_subs)
        cbs = [b.get("callback_data", "") for row in sub_markup["inline_keyboard"] for b in row]
        self.assertTrue(any("yolo_bot" in cb for cb in cbs), "yolo_bot")

        edu_text, edu_markup = render_category_view(BotCategory.EDU, user, subs)
        self.assertNotIn("현재 준비 중인 카테고리입니다", edu_text)
        self.assertIn("입시 정보", edu_text)
        biz_text, _ = render_category_view(BotCategory.BIZ, user, subs)
        self.assertIn("현재 준비 중인 카테고리입니다", biz_text)

        _, search_markup = render_search_results_view("x", list(BotServiceType), user, subs)
        cbs = [b.get("callback_data", "") for row in search_markup["inline_keyboard"] for b in row]
        for public in ("admission_bot", "chungyak_bot", "silver_bot", "yolo_bot"):
            self.assertTrue(any(public in cb for cb in cbs), public)

    def test_html_safety_and_xss_escaping(self):
        """Ensure special characters in user names are escaped and HTML is valid."""
        user = UserProfile(
            user_id=1001,
            chat_id=1001,
            username="tester_kim",
            first_name="김테스터<VIP>",
            tier=UserTier.WHITE,
        )
        subs = {bot: False for bot in BotServiceType}
        views_with_username = [
            render_main_menu(user),
            render_subscription_view(user, subs),
        ]
        all_views = views_with_username + [
            render_category_view(BotCategory.FINANCE, user, subs),
            render_category_home_view(),
            render_tier_benefits_view(user),
            render_help_view(),
        ]
        for text, markup in all_views:
            self.assertLess(len(text), 4096, "View text exceeds Telegram 4096 limit")
            self.assertNotIn("<VIP>", text, "Raw unescaped tag found!")
            self.assertIn("inline_keyboard", markup)

        for text, _ in views_with_username:
            self.assertIn("&lt;VIP&gt;", text, "Escaped tag expected in views rendering user name")

    def test_instant_search_and_keyword_discovery(self):
        """Test zero-scroll instant search: public bots match (여가 + legacy 욜로 alias)."""
        mock_db = PortalDatabase(":memory:")
        self.assertEqual(mock_db.search_bots("환율"), [BotServiceType.BRIEF])
        self.assertEqual(mock_db.search_bots("항공"), [BotServiceType.TRAVEL])
        self.assertEqual(mock_db.search_bots("수시"), [BotServiceType.ADMISSION])
        self.assertEqual(mock_db.search_bots("입시"), [BotServiceType.ADMISSION])
        self.assertEqual(mock_db.search_bots("청약"), [BotServiceType.CHUNGYAK])
        self.assertEqual(mock_db.search_bots("실버"), [BotServiceType.SILVER])
        self.assertEqual(mock_db.search_bots("여가"), [BotServiceType.YOLO])
        self.assertEqual(mock_db.search_bots("욜로"), [BotServiceType.YOLO])  # legacy keyword alias
        self.assertEqual(mock_db.search_bots("없는키워드123"), [])

        user = UserProfile(user_id=1001, chat_id=1001, first_name="테스터", tier=UserTier.WHITE)
        subs = {bot: False for bot in BotServiceType}
        results_text, markup = render_search_results_view("항공", [BotServiceType.TRAVEL], user, subs)
        self.assertIn("트래블 패스파인더", results_text)
        self.assertIn("inline_keyboard", markup)

    def test_all_navigation_callbacks(self):
        """Test routing for nav:main, nav:subs, cat:home, cat:view:FINANCE, nav:tiers, nav:help."""
        mock_client = MagicMock(spec=TelegramPortalClient)
        mock_db = MagicMock(spec=PortalDatabase)
        user = UserProfile(user_id=1001, chat_id=1001, first_name="김테스터", tier=UserTier.WHITE)
        mock_db.get_or_create_user.return_value = user
        mock_db.get_user_subscriptions.return_value = {bot: False for bot in BotServiceType}

        nav_targets = [
            "nav:main",
            "nav:subs",
            "cat:home",
            "cat:view:FINANCE",
            "cat:view:LIFE",
            "nav:tiers",
            "nav:help",
        ]
        for target in nav_targets:
            mock_client.reset_mock()
            cq = {
                "id": f"cq_{target}",
                "data": target,
                "from": {"id": 1001, "first_name": "김테스터"},
                "message": {"message_id": 50, "chat": {"id": 1001}},
            }
            handle_callback_query(cq, mock_db, mock_client)
            mock_client.edit_message_text.assert_called_once()
            mock_client.answer_callback_query.assert_called_once_with(f"cq_{target}")


class PortalHubSubscriptionIntegrationTests(unittest.TestCase):
    """End-to-End Integration Tests: Subscription lifecycle and domain bot dispatch connection."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_alerts.sqlite3"
        # 1. Initialize full schema via MarketBriefDatabase (creates users, subscriptions, bots, recipients)
        self.mb_db = MarketBriefDatabase(db_path=str(self.db_path))
        # 2. Add admission_bot into bots table so join works
        with self.mb_db._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO bots (bot_id, bot_type, name, category, icon_emoji, is_active)
                   VALUES ('admission_bot', 'INFO', '입시정보 나침반', '교육', '🎓', 1)"""
            )
        # 3. Connect PortalDatabase to the same alerts.sqlite3
        self.portal_db = PortalDatabase(self.db_path)
        self.mock_client = MagicMock(spec=TelegramPortalClient)

    def tearDown(self):
        del self.mb_db
        del self.portal_db
        gc.collect()
        try:
            self.tmp_dir.cleanup()
        except PermissionError:
            pass

    def test_e2e_white_tier_subscription_lifecycle_and_recipients_sync(self):
        """E2E Test: User starts as WHITE -> subscribes brief_bot -> syncs to recipients -> quota block -> swaps to travel_bot."""
        uid = 80001
        chat_id = 80001

        # 1. Onboarding via /start
        user = self.portal_db.get_or_create_user(uid, chat_id, username="white_user", first_name="신규회원")
        self.assertEqual(user.tier, UserTier.WHITE)
        self.assertEqual(user.status, "ACTIVE")

        # 2. Toggle brief_bot ON -> Success!
        cb_brief_on = {
            "id": "cb_b_on",
            "data": "sub:toggle:brief_bot",
            "from": {"id": uid, "first_name": "신규회원"},
            "message": {"message_id": 10, "chat": {"id": chat_id}},
        }
        handle_callback_query(cb_brief_on, self.portal_db, self.mock_client)
        self.mock_client.answer_callback_query.assert_called_with("cb_b_on", "✅ [📈 스마트 시황 브리핑] 구독이 시작되었습니다!", show_alert=False)

        # Verify DB state: subscriptions has active brief_bot
        subs = self.portal_db.get_user_subscriptions(uid)
        self.assertTrue(subs[BotServiceType.BRIEF])

        # Verify Legacy Recipients Sync: brief_bot subscriber MUST be in active recipients!
        active_finance = [r.chat_id for r in self.mb_db.get_active_recipients("FINANCE")]
        self.assertIn(str(chat_id), active_finance, "Subscribed user must be synced into recipients table for FINANCE")

        # 3. Try to subscribe to travel_bot while at 1/1 slot -> QUOTA EXCEEDED (Show native alert!)
        self.mock_client.reset_mock()
        cb_trv_fail = {
            "id": "cb_t_fail",
            "data": "sub:toggle:travel_bot",
            "from": {"id": uid, "first_name": "신규회원"},
            "message": {"message_id": 10, "chat": {"id": chat_id}},
        }
        handle_callback_query(cb_trv_fail, self.portal_db, self.mock_client)
        self.mock_client.answer_callback_query.assert_called_with(
            "cb_t_fail",
            "⚠️ 프리 (WHITE) 등급은 최대 1개까지 구독 가능합니다.\n기존 구독을 해지하거나 등급을 업그레이드해 주세요!",
            show_alert=True,
        )
        # travel_bot must remain False
        subs_after_fail = self.portal_db.get_user_subscriptions(uid)
        self.assertFalse(subs_after_fail[BotServiceType.TRAVEL])

        # 4. Toggle brief_bot OFF -> Success!
        cb_brief_off = {
            "id": "cb_b_off",
            "data": "sub:toggle:brief_bot",
            "from": {"id": uid, "first_name": "신규회원"},
            "message": {"message_id": 10, "chat": {"id": chat_id}},
        }
        handle_callback_query(cb_brief_off, self.portal_db, self.mock_client)
        # Verify legacy recipients updated (inactivated)
        active_finance_after = [r.chat_id for r in self.mb_db.get_active_recipients("FINANCE")]
        self.assertNotIn(str(chat_id), active_finance_after)

        # 5. Now Toggle travel_bot ON -> Success!
        cb_trv_on = {
            "id": "cb_t_on",
            "data": "sub:toggle:travel_bot",
            "from": {"id": uid, "first_name": "신규회원"},
            "message": {"message_id": 10, "chat": {"id": chat_id}},
        }
        handle_callback_query(cb_trv_on, self.portal_db, self.mock_client)
        subs_trv = self.portal_db.get_user_subscriptions(uid)
        self.assertTrue(subs_trv[BotServiceType.TRAVEL])

        # 6. Real Travel Briefing Runner Dispatch Integration:
        from travel_brief.storage.db import TravelBriefDatabase
        trv_db = TravelBriefDatabase(db_path=str(self.db_path))
        travel_active = [r.chat_id for r in trv_db.get_active_recipients(topic="TRAVEL")]
        self.assertIn(str(chat_id), travel_active, "User subscribed to travel_bot via portal_hub must appear in travel_brief active recipients!")

        # Pass the subscribed user's chat_id to run_travel_briefing
        trv_ok = run_travel_briefing(
            dry_run=True,
            db_path=str(self.db_path),
        )
        self.assertTrue(trv_ok, "travel_bot_runner must successfully run with Portal Hub subscribed chat_id")

    def test_e2e_green_tier_multi_subscription_expansion(self):
        """E2E Test: Upgrade user to GREEN (3 slots) -> activate all 3 bots (brief, travel, admission)."""
        uid = 80002
        chat_id = 80002
        self.portal_db.get_or_create_user(uid, chat_id, first_name="그린회원")

        # 1. Admin upgrades user to GREEN tier
        self.portal_db.set_user_tier(uid, UserTier.GREEN)
        user = self.portal_db.get_or_create_user(uid, chat_id)
        self.assertEqual(user.tier, UserTier.GREEN)
        self.assertEqual(user.tier.max_slots, 3)

        # 2. Subscribe to all 3 bots sequentially
        for bot in [BotServiceType.BRIEF, BotServiceType.TRAVEL, BotServiceType.ADMISSION]:
            ok, is_active, msg = self.portal_db.toggle_subscription(uid, bot)
            self.assertTrue(ok)
            self.assertTrue(is_active)

        # 3. Verify all 3 subscriptions are ACTIVE in database
        subs = self.portal_db.get_user_subscriptions(uid)
        self.assertTrue(subs[BotServiceType.BRIEF])
        self.assertTrue(subs[BotServiceType.TRAVEL])
        self.assertTrue(subs[BotServiceType.ADMISSION])
        self.assertEqual(sum(1 for v in subs.values() if v), 3)

        # 4. Fourth subscription would be blocked under GREEN (max 3)
        # Add dummy 4th bot
        with self.mb_db._connect() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO bots (bot_id, bot_type, name, category, icon_emoji, is_active)
                   VALUES ('music_bot', 'INFO', '노래봇', '음악', '🎵', 1)"""
            )
        # Attempt to toggle 4th bot (simulated via db logic)
        with self.portal_db._get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT COUNT(*) as cnt FROM subscriptions s
                JOIN bots b ON s.bot_id = b.bot_id
                WHERE s.telegram_user_id = ? AND s.status = 'ACTIVE' AND b.bot_type = 'INFO'
                """,
                (str(uid),),
            )
            cnt = cur.fetchone()["cnt"]
            self.assertEqual(cnt, 3)
            self.assertGreaterEqual(cnt, user.tier.max_slots, "Slot quota strictly reached")


ADMIN_CHAT = "999000"
ADMIN_ENV = {"PORTAL_ADMIN_CHAT_ID": ADMIN_CHAT, "ADMIN_CONSOLE_URL": "http://admin.test:8002/"}


class PortalHubAdminAlertTests(unittest.TestCase):
    """Real-time admin alerts: new signup (one-shot) and tier upgrade requests (DUPLICATE suppressed)."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_alerts.sqlite3"
        self.mb_db = MarketBriefDatabase(db_path=str(self.db_path))
        self.portal_db = PortalDatabase(self.db_path)
        self.mock_client = MagicMock(spec=TelegramPortalClient)
        self.env_patch = patch.dict(os.environ, ADMIN_ENV)
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        del self.mb_db
        del self.portal_db
        gc.collect()
        try:
            self.tmp_dir.cleanup()
        except PermissionError:
            pass

    def _admin_sends(self) -> list:
        return [c for c in self.mock_client.send_message.call_args_list if str(c.args[0]) == ADMIN_CHAT]

    def _click(self, uid: int, data: str) -> None:
        cq = {
            "id": f"cq_{data}",
            "from": {"id": uid, "first_name": "<b>해커</b>", "username": "new_user"},
            "message": {"message_id": 10, "chat": {"id": uid}},
            "data": data,
        }
        handle_callback_query(cq, self.portal_db, self.mock_client)

    def test_new_user_flag_and_single_admin_alert(self):
        uid = 70001
        self._click(uid, "nav:main")
        sends = self._admin_sends()
        self.assertEqual(len(sends), 1)
        text = sends[0].args[1]
        self.assertIn("신규 회원 가입 알림", text)
        self.assertIn("&lt;b&gt;해커&lt;/b&gt;", text)
        self.assertNotIn("<b>해커</b>", text)
        self.assertIn(str(uid), text)
        self.assertLessEqual(len(text), 3500)

        # Re-entry by the same user: no longer new, no additional alert
        self.mock_client.reset_mock()
        user = self.portal_db.get_or_create_user(uid, uid)
        self.assertFalse(user.is_new)
        self._click(uid, "nav:main")
        self.assertEqual(len(self._admin_sends()), 0)

    def test_get_or_create_user_is_new_flag(self):
        first = self.portal_db.get_or_create_user(70002, 70002, first_name="첫방문")
        second = self.portal_db.get_or_create_user(70002, 70002, first_name="첫방문")
        self.assertTrue(first.is_new)
        self.assertFalse(second.is_new)
        self.assertFalse(UserProfile(user_id=1, chat_id=1).is_new)

    def test_request_tier_upgrade_status_codes(self):
        uid = 70003
        self.portal_db.get_or_create_user(uid, uid)
        req_id, s1 = self.portal_db.request_tier_upgrade(uid, "GREEN")
        req_id2, s2 = self.portal_db.request_tier_upgrade(uid, "GREEN")
        req_id3, s3 = self.portal_db.request_tier_upgrade(uid, "RED")
        self.assertEqual((s1, s2, s3), ("CREATED", "DUPLICATE", "CHANGED"))
        self.assertEqual(req_id, req_id2)
        self.assertEqual(req_id, req_id3)
        # Legacy `is_updated` truthiness preserved
        self.assertFalse(s1)
        self.assertTrue(s3)

    def test_upgrade_alerts_created_duplicate_changed(self):
        uid = 70004
        self.portal_db.get_or_create_user(uid, uid)  # pre-register so signup alert is out of scope

        self._click(uid, "support:req_tier:GREEN")
        sends = self._admin_sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("회원 등업 신청 접수", sends[0].args[1])
        markup = sends[0].kwargs["reply_markup"]
        req_id = self.portal_db.get_pending_upgrade_requests()[0]["id"]
        self.assertEqual(
            markup["inline_keyboard"][0][0]["url"], f"http://admin.test:8002/?tab=users&req_id={req_id}"
        )

        self.mock_client.reset_mock()
        self._click(uid, "support:req_tier:GREEN")
        self.assertEqual(len(self._admin_sends()), 0)
        user_text = self.mock_client.edit_message_text.call_args.args[2]
        self.assertIn("이미 신청이 접수되어 운영팀 심사 대기 중입니다", user_text)

        self.mock_client.reset_mock()
        self._click(uid, "support:req_tier:RED")
        sends = self._admin_sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("회원 등업 신청 변경", sends[0].args[1])

        pending = self.portal_db.get_pending_upgrade_requests()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["requested_tier"], "RED")

    def test_admin_alert_network_failure_is_fail_open(self):
        uid = 70005

        def flaky_send(chat_id, text, reply_markup=None, **kwargs):
            if str(chat_id) == ADMIN_CHAT:
                raise RuntimeError("Telegram API sendMessage failed: timeout")
            return {"ok": True}

        self.mock_client.send_message.side_effect = flaky_send
        # New user + upgrade request both hit the failing admin channel without breaking the user flow
        self._click(uid, "support:req_tier:GREEN")
        self.mock_client.edit_message_text.assert_called_once()
        self.assertIn("등급 업그레이드 신청 완료", self.mock_client.edit_message_text.call_args.args[2])
        self.assertEqual(len(self.portal_db.get_pending_upgrade_requests()), 1)

    def test_no_admin_chat_configured_skips_alerts(self):
        with patch.dict(os.environ, {}, clear=True):
            user = UserProfile(user_id=1, chat_id=1, first_name="x", is_new=True)
            self.assertFalse(send_admin_new_user_alert(self.mock_client, user))
            self.assertFalse(send_admin_tier_upgrade_alert(self.mock_client, user, "GREEN", "CREATED"))
        self.mock_client.send_message.assert_not_called()

    def test_admin_console_url_deeplink_query(self):
        with patch.dict(os.environ, {"ADMIN_CONSOLE_URL": "http://admin.test:8002/"}):
            self.assertEqual(_get_admin_console_url(), "http://admin.test:8002/")
            self.assertEqual(
                _get_admin_console_url(tab="users", req_id=123), "http://admin.test:8002/?tab=users&req_id=123"
            )
            self.assertEqual(_get_admin_console_url(tab="users"), "http://admin.test:8002/?tab=users")
        # Base URL with existing query (e.g. token) and no trailing slash is preserved
        with patch.dict(os.environ, {"ADMIN_CONSOLE_URL": "http://admin.test:8002?token=abc&tab=old"}):
            self.assertEqual(
                _get_admin_console_url(tab="users", req_id=7), "http://admin.test:8002/?token=abc&tab=users&req_id=7"
            )

    def test_upgrade_alert_button_carries_req_id(self):
        user = UserProfile(user_id=70006, chat_id=70006, first_name="딥링크")
        self.assertTrue(send_admin_tier_upgrade_alert(self.mock_client, user, "GREEN", "CREATED", req_id=42))
        url = self._admin_sends()[0].kwargs["reply_markup"]["inline_keyboard"][0][0]["url"]
        self.assertIn("tab=users", url)
        self.assertIn("req_id=42", url)


def _all_buttons(markup: dict) -> list[dict]:
    return [b for row in markup["inline_keyboard"] for b in row]


def _visible_len(text: str) -> int:
    return len(re.sub(r"<[^>]+>", "", text))


class PortalHubUxEnhancementTests(unittest.TestCase):
    """Onboarding deep link, 1-click atomic swap, and 7-bot full catalog view."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_alerts.sqlite3"
        self.mb_db = MarketBriefDatabase(db_path=str(self.db_path))
        self.portal_db = PortalDatabase(self.db_path)
        self.mock_client = MagicMock(spec=TelegramPortalClient)
        self.mock_client.edit_message_text.return_value = True
        self.uid = 90001
        self.portal_db.get_or_create_user(self.uid, self.uid, first_name="UX테스터")

    def tearDown(self):
        del self.mb_db
        del self.portal_db
        gc.collect()
        try:
            self.tmp_dir.cleanup()
        except PermissionError:
            pass

    def _click(self, data: str) -> None:
        cq = {
            "id": f"cq_{data}",
            "from": {"id": self.uid, "first_name": "UX테스터"},
            "message": {"message_id": 20, "chat": {"id": self.uid}},
            "data": data,
        }
        handle_callback_query(cq, self.portal_db, self.mock_client)

    def _recipient_topics(self) -> tuple[set[str], int]:
        with self.portal_db._get_conn() as conn:
            row = conn.execute(
                "SELECT subscribed_topics, is_active FROM recipients WHERE chat_id = ?", (str(self.uid),)
            ).fetchone()
        topics = {t.strip() for t in (row["subscribed_topics"] or "").split(",") if t.strip()}
        return topics, int(row["is_active"])

    # --- Priority 1: Deep link ---
    def test_get_start_link_valid_and_invalid_handles(self):
        with patch.dict(os.environ, {"TRAVEL_TELEGRAM_BOT_USERNAME": "@KwTravelLowPrice_bot"}):
            self.assertEqual(
                BotServiceType.TRAVEL.get_start_link(), "https://t.me/KwTravelLowPrice_bot?start=portal"
            )
            self.assertEqual(
                BotServiceType.TRAVEL.get_start_link("swap"), "https://t.me/KwTravelLowPrice_bot?start=swap"
            )
        for bad in ("abc", "bad-handle!", "x" * 33, "한글봇이름입니다"):
            with patch.dict(os.environ, {"TRAVEL_TELEGRAM_BOT_USERNAME": bad}):
                self.assertIsNone(BotServiceType.TRAVEL.get_start_link(), bad)

    def test_do_sub_success_renders_onboarding_card_with_deep_link(self):
        self._click("sub:do_sub:travel_bot:cat:LIFE")
        self.mock_client.answer_callback_query.assert_called_once_with(
            "cq_sub:do_sub:travel_bot:cat:LIFE",
            "🎉 [여행 특가] 알림 구독이 완료되었습니다!",
            show_alert=True,
        )
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.TRAVEL])

        text = self.mock_client.edit_message_text.call_args.args[2]
        markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertIn("구독 완료!", text)
        self.assertIn("트래블 패스파인더", text)
        rows = markup["inline_keyboard"]
        self.assertEqual(rows[0][0]["url"], BotServiceType.TRAVEL.get_start_link())
        self.assertIn("여행 특가 대화방 바로가기", rows[0][0]["text"])
        cbs = [b.get("callback_data") for b in _all_buttons(markup)]
        self.assertIn("nav:subs", cbs)
        self.assertIn("nav:main", cbs)
        self.assertIn("cat:view:LIFE", cbs)

    def test_onboarding_omits_url_button_for_invalid_handle(self):
        with patch.dict(os.environ, {"BRIEF_TELEGRAM_BOT_USERNAME": "bad handle"}):
            self._click("sub:do_sub:brief_bot:subs")
        markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertFalse(any("url" in b for b in _all_buttons(markup)))

    def test_legacy_menu_sub_renders_onboarding_card(self):
        self._click("menu:sub:kids_bot")
        self.assertIn("구독 완료!", self.mock_client.edit_message_text.call_args.args[2])

    def _assert_hidden_blocked(self, data: str) -> None:
        before = self.portal_db.get_user_subscriptions(self.uid)
        self.mock_client.reset_mock()
        self._click(data)
        self.mock_client.answer_callback_query.assert_called_once_with(
            f"cq_{data}", "🚧 현재 서비스 준비 중입니다.", show_alert=True
        )
        self.mock_client.edit_message_text.assert_not_called()
        self.mock_client.send_message.assert_not_called()
        self.assertEqual(self.portal_db.get_user_subscriptions(self.uid), before, data)

    def test_yolo_bot_is_public_and_self_subscribable(self):
        """여가(yolo_bot) left WIP -> Menu Bot self-service subscribe is allowed (no 🚧 alert)."""
        self._click("sub:do_sub:yolo_bot:cat:LIFE")
        self.assertNotEqual(
            self.mock_client.answer_callback_query.call_args.args[1:2],
            ("🚧 현재 서비스 준비 중입니다.",),
        )
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.YOLO])

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_new_subscription_to_hidden_bots_is_blocked_with_single_alert(self):
        for data in (
            "menu:sub:yolo_bot",
            "info:sub:yolo_bot",
            "sub:ask_sub:yolo_bot:subs",
            "sub:ask_sub:yolo_bot:all",
            "sub:do_sub:yolo_bot:subs",
            "sub:do_sub:yolo_bot:cat:LIFE",
            "sub:toggle:yolo_bot",
        ):
            self._assert_hidden_blocked(data)
        self.assertFalse(any(self.portal_db.get_user_subscriptions(self.uid).values()))

    def test_silver_bot_is_public_and_self_subscribable(self):
        """실버케어 3.1: silver_bot left WIP -> Menu Bot self-service subscribe is allowed."""
        self._click("sub:do_sub:silver_bot:cat:LIFE")
        self.assertNotEqual(
            self.mock_client.answer_callback_query.call_args.args[1:2],
            ("🚧 현재 서비스 준비 중입니다.",),
        )
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.SILVER])

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_swap_into_hidden_bot_is_blocked_without_db_mutation(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        for data in (
            "sub:swap:brief_bot:yolo_bot:subs",
            "menu:swap:brief_bot:yolo_bot",
            "info:swap:brief_bot:yolo_bot",
        ):
            self._assert_hidden_blocked(data)
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertTrue(subs[BotServiceType.BRIEF])
        self.assertEqual(sum(1 for v in subs.values() if v), 1)

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_stale_toggle_on_subscribed_hidden_bot_unsubscribes(self):
        self.portal_db.subscribe(self.uid, BotServiceType.YOLO)
        self._click("sub:toggle:yolo_bot")
        self.assertFalse(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.YOLO])

    # --- Priority 2: Atomic swap ---
    def test_quota_exceeded_offers_swap_buttons_within_64_bytes(self):
        self.portal_db.subscribe(self.uid, BotServiceType.TRAVEL)
        self._click("sub:do_sub:brief_bot:subs")
        self.mock_client.answer_callback_query.assert_called_once_with(
            "cq_sub:do_sub:brief_bot:subs",
            "⚠️ 구독 슬롯 초과!\n기존 구독을 교체하거나 등급을 업그레이드해 주세요.",
            show_alert=True,
        )
        self.mock_client.send_message.assert_called_once()
        text = self.mock_client.send_message.call_args.args[1]
        markup = self.mock_client.send_message.call_args.kwargs["reply_markup"]
        self.assertIn("최대 1개까지 구독 가능", text)
        cbs = [b["callback_data"] for b in _all_buttons(markup)]
        self.assertIn("sub:swap:travel_bot:brief_bot:subs", cbs)
        self.assertIn("support:upgrade_menu", cbs)
        self.assertIn("nav:subs", cbs)
        swap_btn = _all_buttons(markup)[0]
        self.assertEqual(swap_btn["text"], "🔄 여행 특가 ➔ 시황 브리핑")
        for cb in cbs:
            self.assertLessEqual(len(cb.encode("utf-8")), 64, cb)

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_quota_swap_view_hides_hidden_bot_swap_buttons(self):
        self.portal_db.subscribe(self.uid, BotServiceType.YOLO)
        self._click("sub:do_sub:brief_bot:subs")
        markup = self.mock_client.send_message.call_args.kwargs["reply_markup"]
        cbs = [b["callback_data"] for b in _all_buttons(markup)]
        self.assertFalse(any(cb.startswith("sub:swap:") for cb in cbs), cbs)
        self.assertIn("support:upgrade_menu", cbs)

    def test_swap_callback_data_falls_back_when_context_too_long(self):
        long_ctx = "search:" + "가" * 30
        cb = build_swap_callback_data(BotServiceType.ADMISSION, BotServiceType.YOLO, long_ctx)
        self.assertEqual(cb, "sub:swap:admission_bot:yolo_bot:subs")
        for old in BotServiceType:
            for new in BotServiceType:
                cb = build_swap_callback_data(old, new, "cat:FINANCE")
                self.assertLessEqual(len(cb.encode("utf-8")), 64, cb)

    def test_atomic_swap_success_updates_subscriptions_and_recipients(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        ok, msg = self.portal_db.atomic_swap_subscription(self.uid, BotServiceType.BRIEF, BotServiceType.TRAVEL)
        self.assertTrue(ok, msg)
        self.assertIn("교체되었습니다", msg)
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertFalse(subs[BotServiceType.BRIEF])
        self.assertTrue(subs[BotServiceType.TRAVEL])
        topics, is_active = self._recipient_topics()
        self.assertEqual(topics, {"TRAVEL"})
        self.assertEqual(is_active, 1)
        with self.portal_db._get_conn() as conn:
            row = conn.execute(
                "SELECT cancelled_at FROM subscriptions WHERE telegram_user_id = ? AND bot_id = 'brief_bot'",
                (str(self.uid),),
            ).fetchone()
        self.assertIsNotNone(row["cancelled_at"])

        # Swap back reactivates the existing (CANCELLED) row instead of inserting a duplicate
        ok, _ = self.portal_db.atomic_swap_subscription(self.uid, BotServiceType.TRAVEL, BotServiceType.BRIEF)
        self.assertTrue(ok)
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertTrue(subs[BotServiceType.BRIEF])
        self.assertFalse(subs[BotServiceType.TRAVEL])
        self.assertEqual(self._recipient_topics()[0], {"FINANCE"})

    def test_atomic_swap_guard_failures(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        cases = [
            (self.uid, BotServiceType.BRIEF, BotServiceType.BRIEF, "동일한 서비스"),
            (99999999, BotServiceType.BRIEF, BotServiceType.TRAVEL, "사용자를 찾을 수 없습니다"),
            (self.uid, BotServiceType.KIDS, BotServiceType.TRAVEL, "활성 상태가 아닙니다"),
        ]
        for uid, old, new, expected in cases:
            ok, msg = self.portal_db.atomic_swap_subscription(uid, old, new)
            self.assertFalse(ok)
            self.assertIn(expected, msg)

        self.portal_db.set_user_tier(self.uid, UserTier.GREEN)
        self.portal_db.subscribe(self.uid, BotServiceType.TRAVEL)
        ok, msg = self.portal_db.atomic_swap_subscription(self.uid, BotServiceType.BRIEF, BotServiceType.TRAVEL)
        self.assertFalse(ok)
        self.assertIn("이미", msg)
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertTrue(subs[BotServiceType.BRIEF], "Failed swap must not cancel the old subscription")
        self.assertTrue(subs[BotServiceType.TRAVEL])

    def test_atomic_swap_rolls_back_on_db_error(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        with self.portal_db._get_conn() as conn:
            conn.execute("DROP TABLE recipients")
            conn.commit()
        ok, msg = self.portal_db.atomic_swap_subscription(self.uid, BotServiceType.BRIEF, BotServiceType.TRAVEL)
        self.assertFalse(ok)
        self.assertIn("취소", msg)
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertTrue(subs[BotServiceType.BRIEF], "Rollback must keep the old subscription ACTIVE")
        self.assertFalse(subs[BotServiceType.TRAVEL], "Rollback must not leave the new subscription ACTIVE")

    def test_sub_swap_callback_success_and_failure(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        self._click("sub:swap:brief_bot:kids_bot:all")
        self.mock_client.answer_callback_query.assert_called_once_with(
            "cq_sub:swap:brief_bot:kids_bot:all",
            "✅ [시황 브리핑] ➔ [키즈] 교체가 완료되었습니다!",
            show_alert=True,
        )
        text = self.mock_client.edit_message_text.call_args.args[2]
        markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertIn("교체되었습니다", text)
        self.assertEqual(markup["inline_keyboard"][0][0]["url"], BotServiceType.KIDS.get_start_link())
        cbs = [b.get("callback_data") for b in _all_buttons(markup)]
        self.assertIn("nav:subs", cbs)
        self.assertIn("nav:main", cbs)
        self.assertIn("cat:all", cbs)
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.KIDS])

        # Replaying the same (now stale) button fails safely with modal alert
        self.mock_client.reset_mock()
        self._click("sub:swap:brief_bot:kids_bot:all")
        self.assertTrue(self.mock_client.answer_callback_query.call_args.kwargs.get("show_alert"))
        text = self.mock_client.edit_message_text.call_args.args[2]
        markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertIn("구독 교체 실패", text)
        self.assertEqual([b.get("callback_data") for b in _all_buttons(markup)], ["nav:subs"])
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertEqual(sum(1 for v in subs.values() if v), 1)

    # --- Priority 3: Full catalog ---
    def test_catalog_all_view_render_and_limits(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="<b>x</b>", tier=UserTier.GREEN)
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.TRAVEL] = True
        text, markup = render_catalog_all_view(user, subs)
        order = [text.index(b.short_name) for b in (
            BotServiceType.BRIEF, BotServiceType.TRAVEL, BotServiceType.KIDS, BotServiceType.YOLO,
            BotServiceType.SILVER, BotServiceType.ADMISSION, BotServiceType.CHUNGYAK,
        )]
        self.assertEqual(order, sorted(order))
        self.assertIn(BotServiceType.YOLO.short_name, text)  # 여가 is PUBLIC
        for legacy in ("욜로", "나침반"):
            self.assertNotIn(legacy, text)
        self.assertIn("전체 구독 한눈에 보기", text)
        self.assertNotIn("7개", text)
        self.assertEqual(text.count("[🟢 구독중]"), 1)
        self.assertEqual(text.count("[⚪ 미구독]"), 6)
        cbs = [b.get("callback_data") for b in _all_buttons(markup) if "callback_data" in b]
        self.assertIn("sub:ask_unsub:travel_bot:all", cbs)
        self.assertIn("sub:ask_sub:brief_bot:all", cbs)
        for nav in ("cat:home", "nav:subs", "nav:main"):
            self.assertIn(nav, cbs)
        self.assertIn("sub:ask_sub:admission_bot:all", cbs)
        self.assertIn("sub:ask_sub:chungyak_bot:all", cbs)
        self.assertIn("sub:ask_sub:yolo_bot:all", cbs)
        # Only the subscribed bot (TRAVEL) exposes its chat-room URL; the other 6 get a single subscribe CTA
        self.assertEqual(sum(1 for b in _all_buttons(markup) if "url" in b), 1)
        self.assertFalse(any(cb.startswith("sub:locked:") for cb in cbs))
        self.assertEqual(sum(1 for cb in cbs if cb.startswith("sub:ask_sub:")), 6)
        for cb in cbs:
            self.assertLessEqual(len(cb.encode("utf-8")), 64)
        self.assertLessEqual(len(text), 3500)
        self.assertLessEqual(_visible_len(text), 1800)

    def test_cat_all_and_nav_catalog_routing_and_entry_buttons(self):
        for data in ("cat:all", "nav:catalog"):
            self.mock_client.reset_mock()
            self._click(data)
            self.mock_client.answer_callback_query.assert_called_once_with(f"cq_{data}")
            self.assertIn("전체 구독 한눈에 보기", self.mock_client.edit_message_text.call_args.args[2])

        user = UserProfile(user_id=1, chat_id=1, first_name="t")
        subs = {b: False for b in BotServiceType}
        self.assertIn("cat:all", [b.get("callback_data") for b in _all_buttons(render_category_home_view()[1])])
        # Subscription center links out to discovery (category home + full catalog)
        sub_cbs = [b.get("callback_data") for b in _all_buttons(render_subscription_view(user, subs)[1])]
        self.assertIn("cat:all", sub_cbs)
        self.assertIn("cat:home", sub_cbs)
        # Main menu splits roles: `nav:subs` (my subscriptions) + `cat:home` (discovery)
        main_cbs = [b.get("callback_data") for b in _all_buttons(render_main_menu(user)[1])]
        self.assertIn("nav:subs", main_cbs)
        self.assertIn("cat:home", main_cbs)

    def test_legacy_catalog_and_category_routes_still_work(self):
        for data, marker in (
            ("cat:all", "전체 구독 한눈에 보기"),
            ("nav:catalog", "전체 구독 한눈에 보기"),
            ("cat:home", "전체 카테고리 탐색"),
            ("menu:cats", "전체 카테고리 탐색"),
            ("menu:categories", "전체 카테고리 탐색"),
        ):
            self.mock_client.reset_mock()
            self._click(data)
            self.assertIn(marker, self.mock_client.edit_message_text.call_args.args[2], data)

    def test_catalog_in_place_unsubscribe_confirmation(self):
        self.portal_db.subscribe(self.uid, BotServiceType.KIDS)
        self._click("sub:ask_unsub:kids_bot:all")
        text = self.mock_client.edit_message_text.call_args.args[2]
        markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertIn("전체 구독 한눈에 보기", text)
        self.assertIn("구독을 정말 해지하시겠습니까", text)
        cbs = [b.get("callback_data") for b in _all_buttons(markup)]
        self.assertIn("sub:do_unsub:kids_bot:all", cbs)
        self.assertIn("sub:cancel_unsub:all", cbs)

        self.mock_client.reset_mock()
        self._click("sub:cancel_unsub:all")
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.KIDS])
        self.assertIn("전체 구독 한눈에 보기", self.mock_client.edit_message_text.call_args.args[2])

        self.mock_client.reset_mock()
        self._click("sub:do_unsub:kids_bot:all")
        self.mock_client.answer_callback_query.assert_called_once_with(
            "cq_sub:do_unsub:kids_bot:all",
            "⚪ [키즈] 구독이 정상적으로 해지되었습니다.",
            show_alert=True,
        )
        self.assertFalse(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.KIDS])
        self.assertIn("전체 구독 한눈에 보기", self.mock_client.edit_message_text.call_args.args[2])

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_stale_hidden_bot_unsubscribe_still_works(self):
        """Stale hidden (WIP-simulated yolo_bot) buttons: ask_unsub renders a standalone confirm card;
        do_unsub cleanly unsubscribes."""
        self.portal_db.subscribe(self.uid, BotServiceType.YOLO)
        self._click("sub:ask_unsub:yolo_bot:subs")
        text = self.mock_client.edit_message_text.call_args.args[2]
        markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertIn("[여가] 구독을 정말 해지하시겠습니까", text)
        self.assertEqual(
            [b.get("callback_data") for b in _all_buttons(markup)],
            ["sub:do_unsub:yolo_bot:subs", "sub:cancel_unsub:subs"],
        )
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.YOLO])

        self.mock_client.reset_mock()
        self._click("sub:do_unsub:yolo_bot:all")
        self.mock_client.answer_callback_query.assert_called_once_with(
            "cq_sub:do_unsub:yolo_bot:all",
            "⚪ [여가] 구독이 정상적으로 해지되었습니다.",
            show_alert=True,
        )
        self.assertFalse(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.YOLO])
        self.assertIn("전체 구독 한눈에 보기", self.mock_client.edit_message_text.call_args.args[2])

    def test_2step_subscribe_confirmation_across_all_contexts(self):
        """Verify sub:ask_sub -> sub:cancel_sub / sub:do_sub across subs, cat, all, and search contexts."""
        contexts = [
            ("subs", "알림을 구독하시겠습니까"),
            ("cat:FINANCE", "알림을 구독하시겠습니까"),
            ("all", "알림을 구독하시겠습니까"),
            ("search:시황", "알림을 구독하시겠습니까"),
        ]
        for ctx, expected_prompt in contexts:
            self.mock_client.reset_mock()
            self._click(f"sub:ask_sub:brief_bot:{ctx}")
            text = self.mock_client.edit_message_text.call_args.args[2]
            markup = self.mock_client.edit_message_text.call_args.kwargs["reply_markup"]
            self.assertIn(expected_prompt, text)
            cbs = [b.get("callback_data") for b in _all_buttons(markup) if "callback_data" in b]
            self.assertIn(f"sub:do_sub:brief_bot:{ctx}", cbs)
            self.assertIn(f"sub:cancel_sub:{ctx}", cbs)

            # Cancel restores view without subscribing
            self.mock_client.reset_mock()
            self._click(f"sub:cancel_sub:{ctx}")
            self.assertFalse(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.BRIEF])
            text_after = self.mock_client.edit_message_text.call_args.args[2]
            self.assertNotIn(expected_prompt, text_after)

    def test_mobile_360px_2column_button_width_bounds(self):
        """Ensure every 2-column button across all Portal Hub views has <= 7 Korean/ASCII characters."""
        from portal_hub.interactive import (
            render_inquiry_prompt_view,
            render_support_center_view,
            render_upgrade_request_view,
        )
        user = UserProfile(user_id=1, chat_id=1, first_name="테스터", tier=UserTier.GREEN)
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.BRIEF] = True

        views = [
            render_main_menu(user, subs),
            render_subscription_view(user, subs),
            render_subscription_view(user, subs, confirming_bot_id="brief_bot"),
            render_subscription_view(user, subs, confirming_sub_bot_id="travel_bot"),
            render_category_view(BotCategory.FINANCE, user, subs),
            render_category_view(BotCategory.FINANCE, user, subs, confirming_bot_id="brief_bot"),
            render_category_view(BotCategory.LIFE, user, subs, confirming_sub_bot_id="travel_bot"),
            render_category_home_view(),
            render_catalog_all_view(user, subs),
            render_catalog_all_view(user, subs, confirming_bot_id="brief_bot"),
            render_catalog_all_view(user, subs, confirming_sub_bot_id="travel_bot"),
            render_search_results_view("시황", [BotServiceType.BRIEF], user, subs),
            render_search_results_view("시황", [BotServiceType.BRIEF], user, subs, confirming_bot_id="brief_bot"),
            render_search_results_view("시황", [BotServiceType.BRIEF], user, subs, confirming_sub_bot_id="brief_bot"),
            render_tier_benefits_view(user),
            render_support_center_view(user),
            render_upgrade_request_view(user),
            render_inquiry_prompt_view(user),
            render_help_view(),
        ]
        for _, markup in views:
            for row in markup["inline_keyboard"]:
                if len(row) >= 2:
                    for btn in row:
                        # Count Korean/ASCII alphanumeric characters (excluding emoji and spaces)
                        core_chars = re.findall(r"[가-힣A-Za-z0-9/]", btn["text"])
                        self.assertLessEqual(
                            len(core_chars),
                            7,
                            f"2-column button '{btn['text']}' has {len(core_chars)} core chars (>7), risking '...' truncation on 360px mobile!",
                        )

    def test_main_menu_personalized_active_subs_chip_and_3row_layout(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="테스터")
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.BRIEF] = True
        subs[BotServiceType.TRAVEL] = True

        text, markup = render_main_menu(user, subs)
        self.assertIn("내 활성 구독 (2개)", text)
        self.assertIn("시황 브리핑", text)
        self.assertIn("여행 특가", text)

        rows = markup["inline_keyboard"]
        # [BOT-STD-02] Row 1: 내 구독 / 구독 찾기
        self.assertEqual(rows[0], [
            {"text": "📋 내 구독 (2)", "callback_data": "nav:subs"},
            {"text": "📂 구독 찾기", "callback_data": "cat:home"},
        ])
        # Row 2: compact 2-column direct entry buttons for the 2 active public bots
        self.assertEqual(len(rows[1]), 2)
        self.assertEqual([b["text"] for b in rows[1]], ["🚀 시황 입장", "🚀 여행 입장"])
        self.assertTrue(all(b["url"].startswith("https://t.me/") for b in rows[1]))
        self.assertTrue(all("callback_data" not in b for b in rows[1]))
        # Row 3: 내 설정 / 이용안내 (등급 혜택·고객센터 moved to the Settings screen)
        self.assertEqual(rows[2], [
            {"text": "⚙️ 내 설정", "callback_data": "nav:settings"},
            {"text": "❓ 이용안내", "callback_data": "nav:help"},
        ])
        self.assertEqual(len(rows), 3)
        cbs = [b.get("callback_data") for b in _all_buttons(markup)]
        self.assertNotIn("cat:all", cbs, "full catalog is reached via 구독 찾기 / 내 구독, not the hub")

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_main_menu_entry_buttons_by_active_count(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="테스터", tier=UserTier.BLACK)
        public_enum_order = [b for b in BotServiceType if b.is_public]
        hidden = [b for b in BotServiceType if not b.is_public]
        self.assertTrue(hidden)
        top_row = lambda n: [  # noqa: E731
            {"text": f"📋 내 구독 ({n})", "callback_data": "nav:subs"},
            {"text": "📂 구독 찾기", "callback_data": "cat:home"},
        ]
        bottom_row = [
            {"text": "⚙️ 내 설정", "callback_data": "nav:settings"},
            {"text": "❓ 이용안내", "callback_data": "nav:help"},
        ]
        # Shortcut URLs are capped at 2 (one row); the rest stay reachable via nav:subs / cat:home.
        expected_entry_shape = {0: [], 1: [1], 2: [2], 3: [2], 4: [2], 5: [2]}
        for n in range(0, 6):
            active = public_enum_order[:n]
            # Hidden bots are always mixed in as "subscribed" and must never count or surface
            subs = {b: (b in active or b in hidden) for b in BotServiceType}
            text, markup = render_main_menu(user, subs)
            rows = markup["inline_keyboard"]
            url_btns = [b for b in _all_buttons(markup) if "url" in b]
            with self.subTest(active=n):
                self.assertLessEqual(len(url_btns), 2)
                self.assertEqual(len(url_btns), min(n, 2))
                n_entry_rows = len(expected_entry_shape[n])
                self.assertEqual(rows[0], top_row(n))
                self.assertEqual([len(r) for r in rows[1:1 + n_entry_rows]], expected_entry_shape[n])
                self.assertEqual(rows[1 + n_entry_rows:], [bottom_row])
                self.assertLessEqual(len(rows), 3)
                cbs = [b.get("callback_data") for b in _all_buttons(markup)]
                self.assertIn("nav:subs", cbs)
                self.assertIn("cat:home", cbs)
                for h in hidden:
                    self.assertNotIn(h.short_name, text)
                    self.assertFalse(any(h.short_name.split()[0] in b["text"] for b in url_btns))
                if n == 1:
                    self.assertEqual(rows[1][0]["text"], f"🚀 {active[0].short_name} 바로가기")
                elif n >= 2:
                    self.assertEqual(
                        [b["text"] for b in url_btns],
                        [f"🚀 {b.short_name.split()[0]} 입장" for b in active[:2]],
                    )
                if n >= 3:
                    for extra in active[2:]:
                        self.assertFalse(any(b["url"] == extra.get_start_link() for b in url_btns))
                        self.assertFalse(any(extra.short_name.split()[0] in b["text"] for b in url_btns))
                if n == 5:
                    self.assertIn("내 활성 구독 (5개)", text)

        # 3 active (explicit) -> only the first 2 shortcuts on Home (키즈 stays reachable via 내 구독)
        three = {b: b in (BotServiceType.BRIEF, BotServiceType.TRAVEL, BotServiceType.KIDS) for b in BotServiceType}
        rows = render_main_menu(user, three)[1]["inline_keyboard"]
        self.assertEqual([b["text"] for b in rows[1]], ["🚀 시황 입장", "🚀 여행 입장"])
        self.assertEqual(rows[0][0]["text"], "📋 내 구독 (3)")
        # Hidden-only subscriptions -> no URL entry, count 0
        hidden_only = {b: not b.is_public for b in BotServiceType}
        _, mh = render_main_menu(user, hidden_only)
        self.assertFalse(any("url" in b for b in _all_buttons(mh)))
        self.assertEqual(mh["inline_keyboard"][0][0]["text"], "📋 내 구독 (0)")
        # No subs dict -> count-less label
        self.assertEqual(render_main_menu(user)[1]["inline_keyboard"][0][0]["text"], "📋 내 구독")

    def test_subscribe_onboarding_view_schedule_and_cta_notice(self):
        from portal_hub.interactive import render_subscribe_onboarding_view
        text, markup = render_subscribe_onboarding_view(BotServiceType.BRIEF)
        self.assertIn("정규 발송 시점", text)
        self.assertIn("매 영업일 아침 07:50", text)
        self.assertIn("시작(START)", text)


class PortalHubSubscriptionLockTests(unittest.TestCase):
    """Menu bot: un-subscribed bots never expose `🚀 대화방` (URL or gate) and show `🔒 구독필요` instead."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_alerts.sqlite3"
        self.mb_db = MarketBriefDatabase(db_path=str(self.db_path))
        self.portal_db = PortalDatabase(self.db_path)
        self.mock_client = MagicMock(spec=TelegramPortalClient)
        self.mock_client.edit_message_text.return_value = True
        self.uid = 91001
        self.portal_db.get_or_create_user(self.uid, self.uid, first_name="잠금테스터")

    def tearDown(self):
        del self.mb_db
        del self.portal_db
        gc.collect()
        try:
            self.tmp_dir.cleanup()
        except PermissionError:
            pass

    def _click(self, data: str) -> None:
        cq = {
            "id": f"cq_{data}",
            "from": {"id": self.uid, "first_name": "잠금테스터"},
            "message": {"message_id": 30, "chat": {"id": self.uid}},
            "data": data,
        }
        handle_callback_query(cq, self.portal_db, self.mock_client)

    @staticmethod
    def _bot_rows(markup: dict, bot: BotServiceType) -> list[list[dict]]:
        return [
            row for row in markup["inline_keyboard"]
            if any(bot.value in str(b.get("callback_data", "")) for b in row)
        ]

    def _assert_locked_and_open(self, markup: dict, subscribed: BotServiceType, locked: list[BotServiceType]):
        all_btns = _all_buttons(markup)
        for b in locked:
            rows = self._bot_rows(markup, b)
            self.assertEqual(len(rows), 1, f"{b.value} row missing")
            row = rows[0]
            # Single full-width subscribe CTA: no URL, no 🚀, no gate:, no sub:locked:
            self.assertEqual(row, [{
                "text": f"➕ {b.short_name} 구독하기",
                "callback_data": row[0]["callback_data"],
            }])
            self.assertTrue(row[0]["callback_data"].startswith(f"sub:ask_sub:{b.value}:"))
        sub_rows = [r for r in markup["inline_keyboard"]
                    if any(subscribed.value in str(btn.get("callback_data", "")) for btn in r)]
        self.assertEqual(len(sub_rows), 1)
        sub_row = sub_rows[0]
        chip = subscribed.short_name.split()[0]
        self.assertEqual(len(sub_row), 2)
        self.assertEqual(sub_row[0]["text"], f"🚀 {chip} 입장")
        self.assertTrue(sub_row[0]["url"].startswith("https://t.me/"), "subscribed bot must use a direct url")
        self.assertNotIn("callback_data", sub_row[0])
        self.assertEqual(sub_row[1]["text"], f"✖️ {chip} 해지")
        self.assertTrue(sub_row[1]["callback_data"].startswith(f"sub:ask_unsub:{subscribed.value}:"))
        for btn in all_btns:
            cb = btn.get("callback_data", "")
            self.assertFalse(cb.startswith("sub:locked:"), cb)
            self.assertFalse(cb.startswith("gate:"), cb)
            if cb:
                self.assertLessEqual(len(cb.encode("utf-8")), 64)

    def test_all_four_views_render_subscribe_cta_and_direct_entry(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="t", tier=UserTier.GREEN)
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.BRIEF] = True
        others = [b for b in BotServiceType if b.is_public and b != BotServiceType.BRIEF]

        # Subscription center lists ONLY subscribed bots (no subscribe CTAs for others)
        _, m_subs = render_subscription_view(user, subs)
        self._assert_locked_and_open(m_subs, BotServiceType.BRIEF, [])
        for b in others:
            self.assertEqual(self._bot_rows(m_subs, b), [], b.value)

        _, m_all = render_catalog_all_view(user, subs)
        self._assert_locked_and_open(m_all, BotServiceType.BRIEF, others)

        _, m_cat = render_category_view(BotCategory.FINANCE, user, subs)
        self._assert_locked_and_open(m_cat, BotServiceType.BRIEF, [])
        _, m_life = render_category_view(BotCategory.LIFE, user, subs)
        life_bots = [b for b in BotServiceType if b.is_public and b.category == BotCategory.LIFE]
        self.assertTrue(life_bots)
        for b in life_bots:
            flat = [btn for row in self._bot_rows(m_life, b) for btn in row]
            self.assertEqual([btn["text"] for btn in flat], [f"➕ {b.short_name} 구독하기"])
            self.assertFalse(any("🚀" in btn["text"] or "url" in btn for btn in flat))

        _, m_search = render_search_results_view("시황", [BotServiceType.BRIEF, BotServiceType.TRAVEL], user, subs)
        self._assert_locked_and_open(m_search, BotServiceType.BRIEF, [BotServiceType.TRAVEL])

    def test_subscription_view_desc_chips_escape_and_bottom_nav(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="<b>x</b>", tier=UserTier.GREEN)
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.TRAVEL] = True
        text, markup = render_subscription_view(user, subs)
        public = [b for b in BotServiceType if b.is_public]
        for b in public:
            if b == BotServiceType.TRAVEL:
                self.assertIn(html.escape(b.one_line_desc), text)
            else:
                self.assertNotIn(html.escape(b.short_name), text)
        self.assertEqual(text.count("[🟢 구독중]"), 1)
        self.assertEqual(text.count("[⚪ 미구독]"), 0)
        self.assertNotIn("아직 구독 중인 서비스가 없습니다", text)
        self.assertNotIn("<b>x</b>", text)
        rows = markup["inline_keyboard"]
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0][0]["text"], "🚀 여행 입장")
        self.assertEqual(rows[-3], [
            {"text": "📂 구독 찾기", "callback_data": "cat:home"},
            {"text": "📋 전체 구독", "callback_data": "cat:all"},
        ])
        self.assertEqual(rows[-2], [
            {"text": "💎 등급 혜택", "callback_data": "nav:tiers"},
            {"text": "💬 고객센터", "callback_data": "support:home"},
        ])
        self.assertEqual(rows[-1], [{"text": "🏠 홈", "callback_data": "nav:main"}])
        self.assertNotIn("📂 카테고리", [b["text"] for b in _all_buttons(markup)])
        self.assertLessEqual(len(text), 3500)
        self.assertLessEqual(_visible_len(text), 1800)

    @_simulate_wip_bots(BotServiceType.YOLO)
    def test_subscription_view_empty_state(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="t")
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.YOLO] = True  # hidden (WIP-simulated) subscription never surfaces
        text, markup = render_subscription_view(user, subs)
        self.assertIn(
            "<i>아직 구독 중인 서비스가 없습니다.\n아래 [📂 구독 찾기]에서 관심 분야를 탐색해 보세요!</i>", text
        )
        self.assertNotIn("[🟢 구독중]", text)
        self.assertNotIn(BotServiceType.YOLO.short_name, text)
        self.assertEqual(markup["inline_keyboard"], [
            [{"text": "📂 구독 찾기", "callback_data": "cat:home"},
             {"text": "📋 전체 구독", "callback_data": "cat:all"}],
            [{"text": "💎 등급 혜택", "callback_data": "nav:tiers"},
             {"text": "💬 고객센터", "callback_data": "support:home"}],
            [{"text": "🏠 홈", "callback_data": "nav:main"}],
        ])
        self.assertFalse(any("url" in b for b in _all_buttons(markup)))

    def test_subscription_view_stale_ask_sub_renders_exceptional_confirm_row(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="t", tier=UserTier.GREEN)
        subs = {b: False for b in BotServiceType}
        subs[BotServiceType.BRIEF] = True

        # Un-subscribed public bot -> one confirm row appended after subscribed rows
        text, markup = render_subscription_view(user, subs, confirming_sub_bot_id="kids_bot")
        self.assertIn("[키즈] 알림을 구독하시겠습니까", text)
        self.assertNotIn("아직 구독 중인 서비스가 없습니다", text)
        rows = markup["inline_keyboard"]
        self.assertEqual(rows[0][0]["text"], "🚀 시황 입장")
        self.assertEqual(rows[1], [
            {"text": "✅ 구독 확정", "callback_data": "sub:do_sub:kids_bot:subs"},
            {"text": "✖ 취소", "callback_data": "sub:cancel_sub:subs"},
        ])
        cbs = [b.get("callback_data") for b in _all_buttons(markup)]
        self.assertEqual(sum(1 for cb in cbs if cb and cb.startswith("sub:do_sub:")), 1)

        # Works from the empty state as well
        none_subs = {b: False for b in BotServiceType}
        _, m_empty = render_subscription_view(user, none_subs, confirming_sub_bot_id="travel_bot")
        self.assertEqual(m_empty["inline_keyboard"][0], [
            {"text": "✅ 구독 확정", "callback_data": "sub:do_sub:travel_bot:subs"},
            {"text": "✖ 취소", "callback_data": "sub:cancel_sub:subs"},
        ])

        # 여가 (yolo_bot) is PUBLIC -> an un-subscribed confirm target gets the confirm row
        _, m_yolo = render_subscription_view(user, subs, confirming_sub_bot_id="yolo_bot")
        self.assertIn(
            [
                {"text": "✅ 구독 확정", "callback_data": "sub:do_sub:yolo_bot:subs"},
                {"text": "✖ 취소", "callback_data": "sub:cancel_sub:subs"},
            ],
            m_yolo["inline_keyboard"],
        )

        # Hidden (WIP-simulated), unknown, or already-subscribed targets get no confirm row
        with _simulate_wip_bots(BotServiceType.YOLO):
            for target in ("yolo_bot", "nope_bot", "brief_bot"):
                _, m = render_subscription_view(user, subs, confirming_sub_bot_id=target)
                cbs = [b.get("callback_data") or "" for b in _all_buttons(m)]
                self.assertFalse(any(cb.startswith("sub:do_sub:") for cb in cbs), target)

        # Unsubscribe confirm still replaces the subscribed bot's row in place
        _, m_unsub = render_subscription_view(user, subs, confirming_bot_id="brief_bot")
        self.assertEqual(m_unsub["inline_keyboard"][0], [
            {"text": "🔴 해지 확정", "callback_data": "sub:do_unsub:brief_bot:subs"},
            {"text": "✖ 취소", "callback_data": "sub:cancel_unsub:subs"},
        ])

    def test_menu_unsub_ask_compat_renders_confirm_without_db_write(self):
        """Router-style `menu:unsub:ask:<id>` on the portal shows the 2-step confirm row, no DB change."""
        from portal_hub.interactive import handle_callback_query

        db = PortalDatabase(":memory:")
        db.get_or_create_user(user_id=77, chat_id=77, username="u", first_name="t")
        db.subscribe(77, BotServiceType.BRIEF)
        client = MagicMock()
        client.edit_message_text.return_value = True
        cq = {
            "id": "q1",
            "data": "menu:unsub:ask:brief_bot",
            "from": {"id": 77, "first_name": "t"},
            "message": {"message_id": 5, "chat": {"id": 77}},
        }
        handle_callback_query(cq, db, client)
        self.assertTrue(db.get_user_subscriptions(77)[BotServiceType.BRIEF])
        markup = client.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertIn(
            [
                {"text": "🔴 해지 확정", "callback_data": "sub:do_unsub:brief_bot:cat:FINANCE"},
                {"text": "✖ 취소", "callback_data": "sub:cancel_unsub:cat:FINANCE"},
            ],
            markup["inline_keyboard"],
        )

    def test_category_home_dynamic_counts(self):
        text, markup = render_category_home_view()
        rows = markup["inline_keyboard"]
        self.assertEqual(rows[0], [
            {"text": "💰 금융 (2)", "callback_data": "cat:view:FINANCE"},
            {"text": "🎓 교육 (1)", "callback_data": "cat:view:EDU"},
        ])
        self.assertEqual(rows[1], [
            {"text": "✈️ 여가 (4)", "callback_data": "cat:view:LIFE"},
            {"text": "💼 업무 (준비)", "callback_data": "cat:view:BIZ"},
        ])
        cbs = [b.get("callback_data") for b in _all_buttons(markup)]
        self.assertIn("cat:all", cbs)
        self.assertEqual(cbs[-1], "nav:main")
        for cat in BotCategory:
            self.assertIn(html.escape(cat.title), text)
            cat_bots = [b for b in BotServiceType if b.is_public and b.category == cat]
            for b in cat_bots:
                self.assertIn(html.escape(b.short_name), text)
        self.assertIn("(준비중)", text)
        for b in BotServiceType:
            if not b.is_public:
                self.assertNotIn(b.short_name, text)

    def test_catalog_all_order_is_canonical_and_public_only(self):
        from portal_hub.interactive import CATALOG_ALL_ORDER
        self.assertEqual(CATALOG_ALL_ORDER, (
            BotServiceType.BRIEF, BotServiceType.TRAVEL, BotServiceType.KIDS, BotServiceType.YOLO,
            BotServiceType.SILVER, BotServiceType.ADMISSION, BotServiceType.CHUNGYAK,
        ))
        self.assertEqual(len(CATALOG_ALL_ORDER), 7)
        self.assertTrue(all(b.is_public for b in CATALOG_ALL_ORDER))

    def test_all_screens_360px_and_64byte_callback_rules(self):
        from portal_hub.interactive import (
            render_inquiry_prompt_view,
            render_support_center_view,
            render_upgrade_request_view,
        )
        user = UserProfile(user_id=1, chat_id=1, first_name="테스터", tier=UserTier.BLACK)
        public = [b for b in BotServiceType if b.is_public]
        sub_sets = [
            {b: False for b in BotServiceType},
            {b: b == BotServiceType.BRIEF for b in BotServiceType},
            {b: True for b in BotServiceType},
        ]
        views = [render_category_home_view(), render_tier_benefits_view(user), render_help_view(),
                 render_support_center_view(user), render_upgrade_request_view(user),
                 render_inquiry_prompt_view(user)]
        for subs in sub_sets:
            views.append(render_main_menu(user, subs))
            views.append(render_subscription_view(user, subs))
            views.append(render_catalog_all_view(user, subs))
            for b in public:
                views.append(render_subscription_view(user, subs, confirming_bot_id=b.value))
                views.append(render_subscription_view(user, subs, confirming_sub_bot_id=b.value))
            for cat in BotCategory:
                views.append(render_category_view(cat, user, subs))
        for _, markup in views:
            for row in markup["inline_keyboard"]:
                for btn in row:
                    cb = btn.get("callback_data")
                    if cb is not None:
                        self.assertLessEqual(len(cb.encode("utf-8")), 64, cb)
                    if len(row) >= 2:
                        core = re.findall(r"[가-힣A-Za-z0-9/]", btn["text"])
                        self.assertLessEqual(len(core), 7, btn["text"])

    def test_confirm_banners_escape_unknown_target_name(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="t")
        subs = {b: False for b in BotServiceType}
        evil = "<i>x&y</i>"
        views = [
            render_subscription_view(user, subs, confirming_bot_id=evil)[0],
            render_subscription_view(user, subs, confirming_sub_bot_id=evil)[0],
            render_category_view(BotCategory.FINANCE, user, subs, confirming_bot_id=evil)[0],
            render_category_view(BotCategory.FINANCE, user, subs, confirming_sub_bot_id=evil)[0],
            render_catalog_all_view(user, subs, confirming_bot_id=evil)[0],
            render_catalog_all_view(user, subs, confirming_sub_bot_id=evil)[0],
            render_search_results_view("시황", [BotServiceType.BRIEF], user, subs, confirming_bot_id=evil)[0],
            render_search_results_view("시황", [BotServiceType.BRIEF], user, subs, confirming_sub_bot_id=evil)[0],
        ]
        for text in views:
            self.assertNotIn(evil, text)
            self.assertIn(html.escape(evil), text)

    def test_sub_locked_callback_shows_modal_alert_only(self):
        self._click("sub:locked:travel_bot")
        self.mock_client.answer_callback_query.assert_called_once_with(
            "cq_sub:locked:travel_bot",
            "🔒 구독 중인 서비스에만 입장할 수 있습니다.\n먼저 [➕ 구독] 버튼을 눌러 구독을 완료해 주세요.",
            show_alert=True,
        )
        self.mock_client.edit_message_text.assert_not_called()
        self.mock_client.send_message.assert_not_called()

    def test_stale_gate_button_for_unsubscribed_bot_is_locked(self):
        self._click("gate:g:bot_travel")
        self.assertEqual(self.mock_client.answer_callback_query.call_count, 1)
        self.assertTrue(self.mock_client.answer_callback_query.call_args.kwargs.get("show_alert"))
        text = self.mock_client.edit_message_text.call_args.args[2]
        self.assertIn("구독 센터", text)
        self.assertNotIn("페이지 이동 안내", text)

    def test_gate_cancel_resolves_user_without_name_error(self):
        self.portal_db.subscribe(self.uid, BotServiceType.TRAVEL)
        self._click("gate:c:bot_travel")
        self.assertEqual(self.mock_client.answer_callback_query.call_count, 1)
        text = self.mock_client.edit_message_text.call_args.args[2]
        self.assertIn("구독 센터", text)

    def test_banned_or_blocked_user_has_no_active_subscriptions(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.BRIEF])
        for status in ("BANNED", "BLOCKED"):
            with self.portal_db._get_conn() as conn:
                conn.execute("UPDATE users SET status = ? WHERE telegram_user_id = ?", (status, str(self.uid)))
                conn.commit()
            subs = self.portal_db.get_user_subscriptions(self.uid)
            self.assertFalse(any(subs.values()), status)

    def test_grace_user_keeps_active_bot_but_not_suspended(self):
        self.portal_db.subscribe(self.uid, BotServiceType.BRIEF)
        self.portal_db.subscribe(self.uid, BotServiceType.TRAVEL)
        with self.portal_db._get_conn() as conn:
            conn.execute("UPDATE users SET status = 'GRACE_PERIOD' WHERE telegram_user_id = ?", (str(self.uid),))
            conn.execute(
                "UPDATE subscriptions SET status = 'SUSPENDED_OVER_QUOTA' WHERE telegram_user_id = ? AND bot_id = ?",
                (str(self.uid), BotServiceType.TRAVEL.value),
            )
            conn.commit()
        subs = self.portal_db.get_user_subscriptions(self.uid)
        self.assertTrue(subs[BotServiceType.BRIEF])
        self.assertFalse(subs[BotServiceType.TRAVEL])

    def test_search_callback_context_stays_within_64_bytes(self):
        user = UserProfile(user_id=1, chat_id=1, first_name="t")
        subs = {b: False for b in BotServiceType}
        long_q = "아주아주긴한국어검색어테스트입니다정말로길어요" * 2
        for kwargs in ({}, {"confirming_bot_id": "admission_bot"}, {"confirming_sub_bot_id": "admission_bot"}):
            _, markup = render_search_results_view(long_q, list(BotServiceType), user, subs, **kwargs)
            ctxs = set()
            for btn in _all_buttons(markup):
                cb = btn.get("callback_data", "")
                self.assertLessEqual(len(cb.encode("utf-8")), 64, cb)
                if ":search:" in cb:
                    ctxs.add(cb.split(":search:", 1)[1])
            self.assertEqual(len(ctxs), 1, "all search buttons must share one normalized query")
            self.assertTrue(long_q.startswith(next(iter(ctxs))))

    def test_unsubscribe_and_swap_deactivate_domain_alerts(self):
        uid_s = str(self.uid)
        with self.mb_db._connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS admission_subscribers (
                       chat_id TEXT PRIMARY KEY, target_grade TEXT NOT NULL DEFAULT 'ALL',
                       alert_enabled INTEGER NOT NULL DEFAULT 1)"""
            )
            conn.execute("INSERT INTO admission_subscribers (chat_id) VALUES (?)", (uid_s,))
        self.portal_db.subscribe(self.uid, BotServiceType.ADMISSION)
        self._click("sub:do_unsub:admission_bot:subs")
        with self.mb_db._connect() as conn:
            row = conn.execute("SELECT alert_enabled FROM admission_subscribers WHERE chat_id = ?", (uid_s,)).fetchone()
        self.assertEqual(row["alert_enabled"], 0)

        # Menu Bot re-subscribe to the now-public admission_bot succeeds and restores the switch,
        # and swap-out into another public bot clears it again
        self._click("sub:do_sub:admission_bot:subs")
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.ADMISSION])
        with self.mb_db._connect() as conn:
            self.assertEqual(
                conn.execute("SELECT alert_enabled FROM admission_subscribers WHERE chat_id = ?", (uid_s,)).fetchone()[0], 1
            )
        self._click("sub:swap:admission_bot:kids_bot:subs")
        self.assertTrue(self.portal_db.get_user_subscriptions(self.uid)[BotServiceType.KIDS])
        with self.mb_db._connect() as conn:
            self.assertEqual(
                conn.execute("SELECT alert_enabled FROM admission_subscribers WHERE chat_id = ?", (uid_s,)).fetchone()[0], 0
            )


if __name__ == "__main__":
    unittest.main()
