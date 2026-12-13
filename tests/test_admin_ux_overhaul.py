"""Unified admin UX overhaul: paginated users API + 4-tab IA / action queue / drawer / subtab UI contracts.

All DBs are temp files; no Telegram delivery is performed ([TG-06]).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from admin_server import create_admin_app


class _AppCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "ux.sqlite3"
        env = {k: v for k, v in os.environ.items() if k != "ADMIN_API_TOKEN"}
        self._env = patch.dict(os.environ, env, clear=True)
        self._env.start()
        self.app = create_admin_app(db_path=str(self.db_path), env_path=Path(self.tmp.name) / "empty.env")
        self.client = TestClient(self.app)
        self.eng = self.app.state.sub_engine

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()


class PaginatedUsersApiTests(_AppCase):
    def setUp(self):
        super().setUp()
        # 5 users: 3 GREEN (one BLOCKED), 2 WHITE; brief_bot subs on a subset
        specs = [
            ("70001", "Alice Kim", "GREEN", "ACTIVE"),
            ("70002", "Bob Lee", "GREEN", "BLOCKED"),
            ("70003", "Carol Park", "WHITE", "ACTIVE"),
            ("70004", "Dave Choi", "GREEN", "ACTIVE"),
            ("70005", "Erin Jung", "WHITE", "ACTIVE"),
        ]
        for uid, name, tier, status in specs:
            self.eng.upsert_user(telegram_user_id=uid, full_name=name, tier=tier, status=status)
        for uid in ("70001", "70003", "70004"):
            res = self.eng.attempt_subscribe(uid, "brief_bot", actor="ADMIN", bypass_quota=True)
            self.assertTrue(res.get("success"), res)
        self.full = self.client.get("/api/platform/users").json()["users"]
        self.full_ids = [u["telegram_user_id"] for u in self.full]

    def test_unpaginated_contract_is_unchanged(self):
        res = self.client.get("/api/platform/users")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(set(data.keys()), {"users", "tier_counts"})
        self.assertEqual(len(data["users"]), 5)
        direct = self.eng.list_users_with_subscriptions()
        self.assertEqual(data["users"], json.loads(json.dumps(direct)))

    def test_pages_slice_total_and_has_more(self):
        p1 = self.client.get("/api/platform/users?limit=2&offset=0").json()
        p2 = self.client.get("/api/platform/users?limit=2&offset=2").json()
        p3 = self.client.get("/api/platform/users?limit=2&offset=4").json()
        self.assertEqual([u["telegram_user_id"] for u in p1["users"]], self.full_ids[0:2])
        self.assertEqual([u["telegram_user_id"] for u in p2["users"]], self.full_ids[2:4])
        self.assertEqual([u["telegram_user_id"] for u in p3["users"]], self.full_ids[4:5])
        for page in (p1, p2, p3):
            self.assertEqual(page["total"], 5)
            self.assertEqual(page["limit"], 2)
            self.assertIn("tier_counts", page)
        self.assertTrue(p1["has_more"])
        self.assertTrue(p2["has_more"])
        self.assertFalse(p3["has_more"])
        self.assertEqual(p2["offset"], 2)
        # page rows carry identical subscription data to the unpaginated listing
        by_id = {u["telegram_user_id"]: u for u in self.full}
        for u in p1["users"] + p2["users"] + p3["users"]:
            self.assertEqual(u["active_subscriptions"], by_id[u["telegram_user_id"]]["active_subscriptions"])
            self.assertEqual(u["used_slots"], by_id[u["telegram_user_id"]]["used_slots"])

    def test_filters_status_tier_and_query(self):
        blocked = self.client.get("/api/platform/users?status=BLOCKED&limit=10").json()
        self.assertEqual([u["telegram_user_id"] for u in blocked["users"]], ["70002"])
        self.assertEqual(blocked["total"], 1)
        self.assertFalse(blocked["has_more"])

        green = self.client.get("/api/platform/users?tier=GREEN&limit=2").json()
        self.assertEqual(green["total"], 3)
        self.assertTrue(green["has_more"])
        self.assertTrue(all(u["tier"] == "GREEN" for u in green["users"]))

        green_active = self.client.get("/api/platform/users?tier=GREEN&status=ACTIVE&limit=10").json()
        self.assertEqual({u["telegram_user_id"] for u in green_active["users"]}, {"70001", "70004"})
        self.assertEqual(green_active["total"], 2)

        q = self.client.get("/api/platform/users?q=Carol&limit=5").json()
        self.assertEqual([u["telegram_user_id"] for u in q["users"]], ["70003"])
        self.assertEqual(q["total"], 1)
        self.assertEqual(self.eng.count_users(q="Carol"), 1)
        self.assertEqual(self.eng.count_users(tier_filter="green", status_filter="active"), 2)

    def test_limit_and_offset_clamping(self):
        big = self.client.get("/api/platform/users?limit=500").json()
        self.assertEqual(big["limit"], 200)
        self.assertEqual(len(big["users"]), 5)
        zero = self.client.get("/api/platform/users?limit=0").json()
        self.assertEqual(zero["limit"], 1)
        self.assertEqual(len(zero["users"]), 1)
        self.assertTrue(zero["has_more"])
        neg = self.client.get("/api/platform/users?limit=2&offset=-5").json()
        self.assertEqual(neg["offset"], 0)
        self.assertEqual([u["telegram_user_id"] for u in neg["users"]], self.full_ids[0:2])
        beyond = self.client.get("/api/platform/users?limit=2&offset=50").json()
        self.assertEqual(beyond["users"], [])
        self.assertEqual(beyond["total"], 5)
        self.assertFalse(beyond["has_more"])
        # engine-level clamp mirrors the API
        self.assertEqual(len(self.eng.list_users_with_subscriptions(limit=0, offset=-3)), 1)

    def test_paginated_query_loads_subscriptions_only_for_page_users(self):
        statements: list[str] = []
        original = self.eng._read_conn

        @contextlib.contextmanager
        def traced():
            with original() as conn:
                conn.set_trace_callback(statements.append)
                yield conn

        with patch.object(self.eng, "_read_conn", traced):
            page = self.eng.list_users_with_subscriptions(limit=2, offset=0)
        page_ids = [u["telegram_user_id"] for u in page]
        sub_sql = [s for s in statements if "FROM subscriptions" in s and "JOIN bots" in s]
        self.assertEqual(len(sub_sql), 1, statements)
        self.assertIn("IN (", sub_sql[0])
        for uid in page_ids:
            self.assertIn(f"'{uid}'", sub_sql[0])
        for uid in set(self.full_ids) - set(page_ids):
            self.assertNotIn(f"'{uid}'", sub_sql[0])
        user_sql = [s for s in statements if s.lstrip().upper().startswith("SELECT * FROM USERS")]
        self.assertTrue(user_sql and "LIMIT 2 OFFSET 0" in user_sql[0], statements)

        statements.clear()
        with patch.object(self.eng, "_read_conn", traced):
            self.eng.list_users_with_subscriptions()
        sub_sql = [s for s in statements if "FROM subscriptions" in s and "JOIN bots" in s]
        self.assertEqual(len(sub_sql), 1)
        self.assertNotIn("IN (", sub_sql[0])
        self.assertFalse(any("LIMIT" in s for s in statements if "FROM users" in s))

    def test_auth_required_when_token_configured(self):
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "ux-secret"}):
            for url in ("/api/platform/users", "/api/platform/users?limit=2", "/api/platform/upgrade-requests",
                        "/api/platform/upgrade-requests?status=PENDING"):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 401)
                    self.assertEqual(self.client.get(url, headers={"X-Admin-Token": "nope"}).status_code, 401)
                    self.assertEqual(self.client.get(url, headers={"X-Admin-Token": "ux-secret"}).status_code, 200)
        # dev/test mode (token unset) stays open
        self.assertEqual(self.client.get("/api/platform/upgrade-requests").status_code, 200)
        self.assertIn("requests", self.client.get("/api/platform/upgrade-requests").json())


class AdminUiUxContractTests(_AppCase):
    def setUp(self):
        super().setUp()
        self.html = self.client.get("/").text

    def _between(self, start: str, end: str) -> str:
        s = self.html.index(start)
        return self.html[s:self.html.index(end, s)]

    def _extract_fn(self, name: str) -> str:
        start = self.html.index(f"function {name}(")
        end = self.html.index("\n    }\n", start) + len("\n    }\n")
        return self.html[start:end]

    def test_four_main_tabs_dashboard_first(self):
        tab_bar = self._between('<nav class="tab-bar"', "</nav>")
        tabs = re.findall(r'data-tab="([a-z]+)"', tab_bar)
        self.assertEqual(tabs, ["dashboard", "users", "bots", "history"])
        self.assertIn('class="tab-btn active" data-tab="dashboard"', tab_bar)
        for label in ("📊 운영", "👥 회원", "🤖 서비스·발송", "📜 이력·감사"):
            self.assertIn(label, tab_bar)
        self.assertNotRegex(tab_bar, r"[123]\. ")
        self.assertIn('id="userPendingBadge"', tab_bar)
        self.assertNotIn("onclick", tab_bar)
        self.assertIn('<section id="pane-dashboard" class="tab-pane active">', self.html)
        self.assertIn('<section id="pane-users" class="tab-pane">', self.html)
        self.assertIn("activeTab: 'dashboard'", self.html)
        self.assertEqual(self.html.count('class="tab-pane active"'), 1)

    def test_bottom_nav_four_buttons_without_kids_or_simulator(self):
        nav = self._between('<nav class="bottom-nav"', "</nav>")
        self.assertEqual(re.findall(r'data-bnav="([a-z]+)"', nav), ["dashboard", "users", "bots", "history"])
        self.assertEqual(nav.count('class="bnav-btn'), 4)
        self.assertNotIn("키즈", nav)
        self.assertNotIn("시뮬레이터", nav)
        self.assertNotIn("onclick", nav)
        self.assertIn('id="bnavPendingBadge"', nav)
        self.assertIn(".bnav-btn { min-height: 44px;", self.html)

    def test_kids_pane_nested_in_bots_with_alias(self):
        bots = self._between('<section id="pane-bots"', '<section id="pane-dashboard"')
        self.assertIn('id="pane-kids" class="bot-subpane"', bots)
        self.assertNotIn('id="pane-kids" class="tab-pane', self.html)
        self.assertIn('id="kidsCatalogList"', bots)
        switch = self._extract_fn("switchTab")
        self.assertIn("if (tab === 'kids')", switch)
        self.assertIn("switchTab('bots')", switch)
        self.assertIn("switchBotSubTab('kids')", switch)
        # schedule card still below the bot inspector inside #pane-bots
        self.assertLess(bots.index('id="botDetailInspector"'), bots.index('id="scheduleManagerCard"'))

    def test_bot_subtabs_and_simulator_button(self):
        bots = self._between('<section id="pane-bots"', '<section id="pane-dashboard"')
        self.assertEqual(re.findall(r'data-bot-subtab="([a-z]+)"', bots), ["status", "schedules", "kids"])
        for label in ("📡 서비스 현황 &amp; 발송", "⏰ 자동 실행 주기", "👶 콘텐츠 카탈로그", "🧪 시뮬레이터"):
            self.assertIn(label, bots)
        self.assertIn('data-bot-action="open-sim"', bots)
        self.assertIn(".bot-subtab-btn { min-height: 44px;", self.html)
        self.assertIn(".bot-sim-btn { min-height: 44px;", self.html)
        self.assertIn("function switchBotSubTab(", self.html)

    def test_health_strip_hidden_by_default_with_popover_override(self):
        self.assertRegex(self.html, r"#botHealthStrip \{\s*display: none !important;\s*\}")
        self.assertRegex(self.html, r"#botHealthStrip\.is-popover \{\s*display: flex !important;")
        header = self._between('<div class="header-actions">', "</header>")
        self.assertIn('id="headerMiniHealth"', header)
        self.assertIn('data-health-action="toggle"', header)
        self.assertIn("classList.toggle('is-popover'", self.html)
        self.assertIn(".header-health-chip { min-height: 44px;", self.html)
        self.assertIn("🟢 정상", self.html)
        poll = self._extract_fn("healthPollAllowed")
        self.assertIn("!document.hidden", poll)
        self.assertIn("document.hasFocus()", poll)
        init = self._extract_fn("initBotHealthStrip")
        self.assertIn("window.addEventListener('focus'", init)
        self.assertIn("'visibilitychange'", init)

    def test_ops_action_queue_above_kpis(self):
        dash = self._between('<section id="pane-dashboard"', "</section>")
        self.assertIn('id="opsActionQueue"', dash)
        self.assertLess(dash.index('id="opsActionQueue"'), dash.index('id="dmKpiDashboard"'))
        self.assertLess(dash.index('id="opsActionQueue"'), dash.index('id="kpiUsers"'))
        fn = self._between("async function loadOpsActionQueue(", "async function handleOpsAction(")
        self.assertIn("Promise.allSettled(", fn)
        for url in ("/api/platform/delivery-monitor?hours=24", "/api/platform/upgrade-requests?status=PENDING",
                    "/api/platform/schedules"):
            self.assertIn(url, fn)
        for state in ("MIGRATION_REQUIRED", "DRIFT", "SYNC_FAILED"):
            self.assertIn(state, fn)
        self.assertIn("✅ 처리 필요한 운영 이슈 없음", fn)
        self.assertIn('data-ops-action="${esc(c.action)}"', fn)
        self.assertNotIn("onclick", fn)
        handler = self._extract_fn("handleOpsAction")
        self.assertIn("jumpToFailureView()", handler)
        self.assertIn("switchUserSubTab('upgrades')", handler)
        self.assertIn("switchBotSubTab('schedules')", handler)
        self.assertIn("loadOpsActionQueue();", self._extract_fn("loadDashboard"))
        self.assertIn(".ops-queue-card .btn { min-height: 44px;", self.html)

    def test_user_status_filter_and_pagination(self):
        users = self._between('<section id="pane-users"', "</section>")
        self.assertIn('id="userStatusFilter"', users)
        for opt in ('value="ACTIVE"', 'value="BLOCKED"', "🟢 정상 (ACTIVE)", "🚫 차단 (BLOCKED)"):
            self.assertIn(opt, users)
        self.assertIn('id="userPaginationBar"', users)
        self.assertIn('data-user-page="prev"', users)
        self.assertIn('data-user-page="next"', users)
        for key in ("userPageLimit: 30", "userPageOffset: 0", "userTotal: 0", "userLoadEpoch: 0"):
            self.assertIn(key, self.html)
        load = self._extract_fn("loadUsers")
        self.assertIn("p.set('limit'", load)
        self.assertIn("p.set('offset'", load)
        self.assertIn("p.set('status'", load)
        self.assertIn("epoch !== S.userLoadEpoch", load)
        for fn in ("filterTier", "filterUserStatus", "debouncedSearchUsers"):
            self.assertIn("S.userPageOffset = 0", self._extract_fn(fn))
        self.assertIn("/ 총 ${total}명", self._extract_fn("renderUserPagination"))
        self.assertIn(".user-pagination-bar .btn { min-height: 44px;", self.html)
        self.assertIn(".user-status-select { min-height: 44px;", self.html)

    def test_smart_drawer_groups_empty_bots(self):
        render = self._extract_fn("renderUserBotContext")
        self.assertIn('<details class="ctx-empty-wrap">', render)
        self.assertIn("미구독·빈 서비스 설정 (${emptyCount}개) 보기", render)
        self.assertIn("userBotContextHasData(userId, ctx)", render)
        has = self._extract_fn("userBotContextHasData")
        self.assertNotIn(".available", has)
        self.assertIn("prefs.weekly_enabled === false", has)
        self.assertIn("prefs.drop_paused === true", has)
        self.assertIn(".ctx-empty-wrap > summary { min-height: 44px;", self.html)

    def test_schedule_summary_with_dirty_state(self):
        card = self._between('id="scheduleManagerCard"', 'id="pane-kids"')
        self.assertIn('id="schedSummary"', card)
        self.assertIn('id="schedStatusBanner"', card)
        self.assertIn('id="schedTaskList"', card)
        summary = self._extract_fn("renderScheduleSummary")
        for col in ("작업명", "서비스", "활성", "다음 실행", "상태"):
            self.assertIn(f"<th>{col}</th>", summary)
        self.assertIn('data-sched-focus="${esc(r.focusId)}"', summary)
        states = self._extract_fn("schedTaskStates")
        for st in ("MIGRATION_REQUIRED", "DRIFT", "SYNC_FAILED", "MIGRATION_CONFLICT", "READ_ONLY", "'dirty'"):
            self.assertIn(st, states)
        self.assertIn("schedIsDirty(t)", states)
        self.assertIn("renderScheduleSummary();", self._extract_fn("schedChanged"))
        self.assertIn("norm(d) !== norm(t.config)", self._extract_fn("schedIsDirty"))
        self.assertIn(".sched-summary-card { min-height: 44px;", self.html)

    def test_history_kpi_deduplicated_and_failure_feed_kept(self):
        hist = self._between('<section id="pane-history"', "</section>")
        self.assertNotIn("24h 발송 모니터링", hist)
        self.assertIn('id="dmKpiHistory"', hist)
        legacy = self._between('id="dmHistoryLegacyHost"', 'class="hist-subtabs"')
        self.assertIn('style="display:none;"', legacy)
        self.assertIn('id="dmFailureFeed"', hist)
        self.assertIn("function jumpToFailureView(", self.html)
        self.assertIn("loadDeliveryMonitor('history')", self.html)

    def test_custom_dispatch_domain_segments_lazy_load(self):
        sub = self._between('<div id="subpane-custom-dispatch"', "</section>")
        self.assertEqual(re.findall(r'data-cd-domain="([a-z]+)"', sub), ["market", "travel", "chungyak"])
        for label in ("📈 시황", "✈️ 여행", "🏠 청약"):
            self.assertIn(label, sub)
        self.assertIn('data-cd-group="watch"', sub)
        self.assertIn('data-cd-group="chungyak"', sub)
        self.assertNotIn("onclick", sub)
        self.assertIn(".cd-domain-btn { min-height: 44px;", self.html)
        self.assertIn("customLoadedDomains: {}", self.html)
        fn = self._extract_fn("switchCustomDomain")
        self.assertIn("if (!force && S.customLoadedDomains[domain]) return;", fn)
        self.assertIn("S.customLoadedDomains[domain] = true;", fn)
        hist_switch = self._extract_fn("switchHistorySubpane")
        self.assertIn("switchCustomDomain(", hist_switch)
        self.assertNotIn("loadChungyakPanel();", hist_switch)

    def test_chungyak_bot_and_user_blocked_registered_in_ui(self):
        health = self._between("const HEALTH_BOTS = [", "];")
        self.assertIn("{ ids: ['chungyak_bot'], label: '🏠 청약' }", health)
        self.assertEqual(health.count("ids: ["), 8)
        labels = self._between("const BOT_TOPIC_LABELS = {", "};")
        self.assertIn("chungyak_bot: '🏠 청약 나침반'", labels)
        self.assertIn("CHUNGYAK: '🏠 청약 나침반'", labels)
        audit = self._between('id="auditActionSel"', "</select>")
        self.assertIn('<option value="USER_BLOCKED">USER_BLOCKED (유저 차단)</option>', audit)

    def test_new_ui_uses_delegation_and_responsive_rules(self):
        nav = self._extract_fn("initNavDelegation")
        for attr in ("data-tab", "data-bnav", "data-bot-subtab", "data-health-action", "data-ops-action",
                     "data-user-page", "data-sched-focus", "data-cd-domain"):
            self.assertIn(attr, nav)
        self.assertIn("document.addEventListener('click'", nav)
        self.assertIn("initNavDelegation();", self.html)
        for frag in (
            self._between('<nav class="tab-bar"', '<main class="container">'),
            self._between('id="userStatusFilter"', "</select>"),
            self._between('id="userPaginationBar"', "</div>"),
            self._between('<div class="bot-subtabs"', 'id="botSubPaneStatus"'),
            self._between("function renderScheduleSummary(", "function focusScheduleTask("),
            self._between("function userBotContextHasData(", "async function loadUserBotContext("),
        ):
            self.assertNotIn("onclick", frag)
            self.assertNotIn("onchange", frag)
        overhaul_css = self._between("/* ===== Unified UX overhaul", "</style>")
        self.assertIn("minmax(0, 1fr)", overhaul_css)
        self.assertIn("min-height: 44px", overhaul_css)

    def test_header_logout_icon_button_hides_text_on_mobile(self):
        header = self._between('<div class="header-actions">', "</header>")
        self.assertIn('<span>🔓</span> <span class="btn-text">로그아웃</span></button>', header)
        self.assertIn('id="btnAdminLogout"', header)
        self.assertIn('min-height:44px;', header)
        self.assertRegex(self.html, r"\.header-actions \.btn \.btn-text \{\s*display: none !important;")
        self.assertRegex(self.html, r"#headerMiniHealth \{\s*min-height: 44px;")
        self.assertIn('class="hmh-word"', self._extract_fn("renderHeaderMiniHealth"))

    def test_ops_queue_status_chips_refresh_and_plain_korean(self):
        dash = self._between('<section id="pane-dashboard"', "</section>")
        self.assertIn("🔄 다시 점검", self._between('id="opsActionQueue"', 'id="dmKpiDashboard"'))
        fn = self._between("async function loadOpsActionQueue(", "async function handleOpsAction(")
        self.assertIn("🚦 운영 점검", fn)
        self.assertIn('data-ops-action="refresh"', fn)
        self.assertIn("🔄 다시 점검", fn)
        for label in ("'발송'", "'등업'", "'스케줄'"):
            self.assertIn(label, fn)
        for btn in ("오류 바로 확인", "심사하기", "스케줄 점검"):
            self.assertIn(btn, fn)
        self.assertIn("recent_failures", fn)
        self.assertIn("requested_tier", fn)
        self.assertNotIn("onclick", fn)
        flag_map = self._between("const OPS_SCHED_FLAG_TEXT = {", "};")
        for code, text in (("MIGRATION_REQUIRED", "서버 수동 크론 이관 필요"),
                           ("MIGRATION_CONFLICT", "수동 크론 충돌 확인 필요"),
                           ("DRIFT", "서버 크론과 설정 불일치"),
                           ("SYNC_FAILED", "크론 동기화 실패")):
            self.assertIn(f"{code}: '{text}'", flag_map)
        self.assertNotIn("🚦 대응 큐", dash)
        self.assertIn(".ops-queue-head .btn { min-height: 44px;", self.html)

    def test_bot_visibility_filter_and_mobile_horizontal_strip(self):
        status = self._between('id="botSubPaneStatus"', 'id="botDetailInspector"')
        self.assertEqual(re.findall(r'data-bot-vis-filter="([A-Z]+)"', status), ["ALL", "PUBLIC", "WIP"])
        self.assertLess(status.index("data-bot-vis-filter"), status.index('id="botMasterStrip"'))
        self.assertNotIn("onclick", self._between('class="bot-vis-filter"', 'id="botMasterStrip"'))
        self.assertIn(".bot-vis-chip { min-height: 44px;", self.html)
        self.assertIn("data-bot-vis-filter", self._extract_fn("initNavDelegation"))
        self.assertIn("BOT_VIS_FILTER", self._extract_fn("renderBotMasterStrip"))
        self.assertRegex(self.html, r"\.bot-master-strip \{\s*display: flex !important;\s*flex-wrap: nowrap !important;\s*overflow-x: auto;")
        self.assertRegex(self.html, r"\.bot-master-tile \{\s*flex: 0 0 auto;\s*width: auto !important;\s*min-width: 112px;")
        self.assertRegex(self.html, r"\.bot-inspector-actions \{\s*display: grid !important;\s*grid-template-columns: repeat\(2, minmax\(0, 1fr\)\) !important;")
        inspector = self._extract_fn("renderBotDetailInspector")
        self.assertIn('<details class="bot-preview-details"', inspector)
        self.assertIn('id="botInlinePreviewBox"', inspector)
        self.assertIn("#botInlinePreviewBox { max-height: 200px; }", self.html)

    def test_schedule_single_task_editor_toggle(self):
        self.assertIn("selectedTaskId: null, showAllTasks: false", self.html)
        cards = self._extract_fn("renderScheduleCards")
        self.assertIn('data-sched-toggle-all="1"', cards)
        self.assertIn("전체 태스크 펼치기", cards)
        self.assertIn("선택만 보기", cards)
        self.assertIn("SCH.showAllTasks ? editable : editable.filter(t => t.task_id === sel)", cards)
        self.assertNotIn("onclick", cards)
        self.assertIn("SCH.selectedTaskId = id;", self._extract_fn("focusScheduleTask"))
        self.assertIn("SCH.showAllTasks = !SCH.showAllTasks;", self._extract_fn("schedToggleShowAll"))
        self.assertIn("data-sched-toggle-all", self._extract_fn("initNavDelegation"))
        self.assertIn(".sched-toggle-bar .btn { min-height: 44px;", self.html)

    def _run_node(self, script: str) -> subprocess.CompletedProcess:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.js"
            path.write_text(script, encoding="utf-8")
            return subprocess.run([node, str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)

    def test_inline_script_parses_in_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js = self.html[self.html.index("<script>") + len("<script>"):self.html.rindex("</script>")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin.js"
            path.write_text(js, encoding="utf-8")
            proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, encoding="utf-8",
                                  timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_has_data_ignores_available_flag_and_default_prefs(self):
        fn = self._extract_fn("userBotContextHasData")
        default_ctx = {
            "brief_bot": {"available": True, "watches": []},
            "travel_bot": {"available": True, "watches": [], "prefs": {"weekly_enabled": True, "drop_paused": False}},
            "admission_bot": {"available": True, "subscribers": [], "subscriptions": []},
            "kids_bot": {"available": True, "profile": None, "children": [], "pregnancy": None, "active_dose_timers": 0},
            "yolo_bot": {"available": True, "profile": None},
            "silver_bot": {"available": True, "parents": []},
            "chungyak_bot": {"available": True, "profile": None, "regular_sub": None},
        }
        rich_ctx = json.loads(json.dumps(default_ctx))
        rich_ctx["travel_bot"]["prefs"]["drop_paused"] = True
        rich_ctx["kids_bot"]["active_dose_timers"] = 2
        rich_ctx["silver_bot"]["parents"] = [{"alias": "엄마"}]
        rich_ctx["chungyak_bot"]["regular_sub"] = {"enabled": True}
        users = [{"telegram_user_id": "u1", "active_subscriptions": [{"bot_id": "brief_bot"}, {"bot_id": "edu_bot"}]},
                 {"telegram_user_id": "u2", "active_subscriptions": []}]
        script = f"""
const S = {{ users: {json.dumps(users)} }};
{fn}
const a = userBotContextHasData('u2', {json.dumps(default_ctx)});
const b = userBotContextHasData('u1', {json.dumps(default_ctx)});
const c = userBotContextHasData('u2', {json.dumps(rich_ctx)});
process.stdout.write(JSON.stringify({{ a, b, c }}));
"""
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertFalse(any(out["a"].values()), out["a"])
        self.assertTrue(out["b"]["brief_bot"])
        self.assertTrue(out["b"]["admission_bot"])  # legacy edu_bot alias
        self.assertFalse(out["b"]["travel_bot"])
        self.assertEqual({k for k, v in out["c"].items() if v}, {"travel_bot", "kids_bot", "silver_bot", "chungyak_bot"})


if __name__ == "__main__":
    unittest.main()
