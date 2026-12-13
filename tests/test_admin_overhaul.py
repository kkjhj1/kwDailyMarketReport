from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from admin_server import create_admin_app
from market_brief.storage.db import MarketBriefDatabase


class UserBotContextDatabaseTests(unittest.TestCase):
    def setUp(self):
        fd, name = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.db_path = Path(name)
        self.root = self.db_path.parent
        self.db = MarketBriefDatabase(str(self.db_path))

    def tearDown(self):
        for name in ("kids_compass.sqlite3", "yolo_brief.sqlite3", "silver_care.sqlite3"):
            (self.root / name).unlink(missing_ok=True)
        self.db_path.unlink(missing_ok=True)

    def test_missing_sidecars_are_empty_without_file_creation(self):
        context = self.db.get_user_bot_context("missing-user")
        self.assertEqual(context["kids_bot"]["available"], False)
        self.assertEqual(context["yolo_bot"]["available"], False)
        self.assertEqual(context["silver_bot"]["available"], False)
        for name in ("kids_compass.sqlite3", "yolo_brief.sqlite3", "silver_care.sqlite3"):
            self.assertFalse((self.root / name).exists())

    def test_memory_database_skips_sidecar_lookup(self):
        db = MarketBriefDatabase(":memory:")
        with patch.object(db, "_open_readonly_sidecar", side_effect=AssertionError("sidecar lookup")):
            context = db.get_user_bot_context("memory-user")
        self.assertFalse(context["kids_bot"]["available"])

    def test_wal_sidecar_reads_committed_rows_while_writer_is_open(self):
        sidecar = self.root / "yolo_brief.sqlite3"
        writer = sqlite3.connect(sidecar)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE yolo_users (chat_id TEXT PRIMARY KEY, profile_state TEXT, archetype TEXT)")
        writer.execute("INSERT INTO yolo_users VALUES ('wal-user', 'ACTIVE', 'URBAN_HIPSTER')")
        writer.commit()
        writer.execute("BEGIN")
        writer.execute("UPDATE yolo_users SET archetype='ROAD_NOMAD' WHERE chat_id='wal-user'")
        context = self.db.get_user_bot_context("wal-user")
        self.assertEqual(context["yolo_bot"]["profile"]["archetype"], "URBAN_HIPSTER")
        writer.rollback()
        writer.close()

    def test_kids_active_dose_timer_count(self):
        sidecar = self.root / "kids_compass.sqlite3"
        conn = sqlite3.connect(sidecar)
        conn.executescript(
            """
            CREATE TABLE kids_user_profiles (telegram_user_id TEXT PRIMARY KEY, default_region TEXT);
            CREATE TABLE kids_dose_timers (telegram_user_id TEXT, status TEXT);
            INSERT INTO kids_user_profiles VALUES ('kid-user', '서울');
            INSERT INTO kids_dose_timers VALUES ('kid-user', 'PENDING');
            INSERT INTO kids_dose_timers VALUES ('kid-user', 'IN_FLIGHT');
            INSERT INTO kids_dose_timers VALUES ('kid-user', 'SENT');
            INSERT INTO kids_dose_timers VALUES ('other', 'PENDING');
            """
        )
        conn.commit()
        conn.close()
        self.assertEqual(self.db.get_user_bot_context("kid-user")["kids_bot"]["active_dose_timers"], 2)

    def test_travel_prefs_defaults_without_row(self):
        with self.db._connect() as conn:
            conn.execute(
                "CREATE TABLE travel_user_prefs (chat_id TEXT PRIMARY KEY, weekly_brief_enabled INTEGER, watches_paused INTEGER)"
            )
        prefs = self.db.get_user_bot_context("travel-user")["travel_bot"]["prefs"]
        self.assertEqual(prefs, {"weekly_enabled": True, "drop_paused": False})


_CHUNGYAK_PROFILES_DDL = """
CREATE TABLE chungyak_user_profiles (
    chat_id TEXT PRIMARY KEY, residence_sido TEXT, residence_sigungu TEXT, residence_years INTEGER,
    is_homeless INTEGER, is_household_head INTEGER, account_months INTEGER, deposit_manwon INTEGER,
    payment_count INTEGER, preferred_regions TEXT, max_price_eok TEXT, desired_area_m2 TEXT,
    special_types TEXT, include_officetel INTEGER, custom_alert_enabled INTEGER,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)"""
_CHUNGYAK_SUBS_DDL = """
CREATE TABLE chungyak_regular_subs (
    chat_id TEXT PRIMARY KEY, is_enabled INTEGER NOT NULL DEFAULT 1,
    send_time_kst TEXT NOT NULL DEFAULT '08:00', sub_moosunwi INTEGER NOT NULL DEFAULT 1,
    sub_public INTEGER NOT NULL DEFAULT 1, sub_general INTEGER NOT NULL DEFAULT 1,
    sub_areas_json TEXT, sub_deadline_d1 INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)"""


class ChungyakAndTravelUserContextTests(unittest.TestCase):
    """Isolated temp dir per test so stale sidecars from other tests can never leak in."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "alerts.sqlite3"
        self.db = MarketBriefDatabase(str(self.db_path))
        self.sidecar = self.root / MarketBriefDatabase.CHUNGYAK_DB_FILE

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_chungyak_sidecar_is_unavailable_without_file_creation(self):
        context = self.db.get_user_bot_context("cy-user")
        self.assertEqual(
            context["chungyak_bot"], {"available": False, "profile": None, "regular_sub": None}
        )
        self.assertFalse(self.sidecar.exists())

    def test_memory_database_skips_chungyak_sidecar_lookup(self):
        db = MarketBriefDatabase(":memory:")
        with patch.object(db, "_open_readonly_sidecar", side_effect=AssertionError("sidecar lookup")):
            context = db.get_user_bot_context("memory-user")
        self.assertFalse(context["chungyak_bot"]["available"])

    def test_chungyak_partial_schema_is_unavailable(self):
        for ddl in (_CHUNGYAK_PROFILES_DDL, _CHUNGYAK_SUBS_DDL):
            with self.subTest(ddl=ddl.split("(")[0].strip()):
                self.sidecar.unlink(missing_ok=True)
                conn = sqlite3.connect(self.sidecar)
                conn.execute(ddl)
                conn.commit()
                conn.close()
                context = self.db.get_user_bot_context("cy-user")
                self.assertEqual(
                    context["chungyak_bot"], {"available": False, "profile": None, "regular_sub": None}
                )

    def test_chungyak_wal_sidecar_returns_normalized_profile_and_regular_sub(self):
        writer = sqlite3.connect(self.sidecar)
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(_CHUNGYAK_PROFILES_DDL)
            writer.execute(_CHUNGYAK_SUBS_DDL)
            writer.execute(
                "INSERT INTO chungyak_user_profiles (chat_id, residence_sido, residence_sigungu, is_homeless, "
                "preferred_regions, max_price_eok, desired_area_m2, special_types, custom_alert_enabled, "
                "created_at, updated_at) VALUES ('cy-user', '서울', '마포구', 1, '[\"서울\", \"경기\"]', "
                "'7.50', '84', '[\"신혼부부\"]', NULL, '2026-11-01', '2026-11-02')"
            )
            writer.execute(
                "INSERT INTO chungyak_user_profiles (chat_id, residence_sido, created_at, updated_at) "
                "VALUES ('other', '부산', 'x', 'x')"
            )
            writer.execute(
                "INSERT INTO chungyak_regular_subs (chat_id, is_enabled, sub_moosunwi, sub_public, sub_general, "
                "sub_areas_json, sub_deadline_d1, created_at, updated_at) "
                "VALUES ('cy-user', 1, 1, 0, 1, '[\"84\", \"bogus\"]', 1, 'x', 'x')"
            )
            writer.commit()
            # Uncommitted writer change must stay invisible to the read-only reader.
            writer.execute("BEGIN")
            writer.execute("UPDATE chungyak_user_profiles SET residence_sido='제주' WHERE chat_id='cy-user'")

            ctx = self.db.get_user_bot_context("cy-user")["chungyak_bot"]
        finally:
            writer.rollback()
            writer.close()

        self.assertTrue(ctx["available"])
        profile = ctx["profile"]
        self.assertEqual(profile["residence_sido"], "서울")
        self.assertEqual(profile["residence_sigungu"], "마포구")
        self.assertEqual(profile["preferred_regions"], ["서울", "경기"])
        self.assertEqual(profile["special_types"], ["신혼부부"])
        self.assertIs(profile["is_homeless"], True)
        self.assertEqual(profile["max_price_eok"], "7.50")
        self.assertEqual(profile["desired_area_m2"], "84")
        self.assertIs(profile["alert_enabled"], True)
        self.assertEqual(profile["updated_at"], "2026-11-02")
        reg = ctx["regular_sub"]
        self.assertIs(reg["enabled"], True)
        self.assertIs(reg["sub_moosunwi"], True)
        self.assertIs(reg["sub_public"], False)
        self.assertIs(reg["sub_general"], True)
        self.assertEqual(reg["sub_areas_json"], ["84"])
        self.assertIs(reg["sub_deadline_d1"], True)

    def test_chungyak_user_without_rows_is_available_but_empty(self):
        conn = sqlite3.connect(self.sidecar)
        conn.execute(_CHUNGYAK_PROFILES_DDL)
        conn.execute(_CHUNGYAK_SUBS_DDL)
        conn.commit()
        conn.close()
        ctx = self.db.get_user_bot_context("nobody")["chungyak_bot"]
        self.assertEqual(ctx, {"available": True, "profile": None, "regular_sub": None})

    def test_travel_watch_time_window_text(self):
        with self.db._connect() as conn:
            conn.execute(
                "CREATE TABLE travel_price_watches (id INTEGER PRIMARY KEY, chat_id TEXT, dest_code TEXT, "
                "target_price_krw INTEGER, is_active INTEGER, dep_time_from_min INTEGER, dep_time_to_min INTEGER, "
                "ret_arr_from_min INTEGER, ret_arr_to_min INTEGER)"
            )
            conn.execute(
                "INSERT INTO travel_price_watches VALUES (1, 'tw-user', 'NRT', 300000, 1, 540, 720, 1080, 1439)"
            )
            conn.execute(
                "INSERT INTO travel_price_watches VALUES (2, 'tw-user', 'KIX', 250000, 1, NULL, NULL, NULL, NULL)"
            )
        watches = {w["id"]: w for w in self.db.get_user_bot_context("tw-user")["travel_bot"]["watches"]}
        self.assertEqual(watches[1]["time_window_text"], "출국 09:00~12:00 · 귀국도착 18:00~23:59")
        self.assertEqual(watches[1]["dep_time_from_min"], 540)
        self.assertEqual(watches[1]["ret_arr_to_min"], 1439)
        self.assertEqual(watches[2]["time_window_text"], "")
        self.assertNotIn("nudge_muted", watches[1])  # legacy schema without the column

    def test_travel_watch_nudge_muted_is_returned(self):
        with self.db._connect() as conn:
            conn.execute(
                "CREATE TABLE travel_price_watches (id INTEGER PRIMARY KEY, chat_id TEXT, dest_code TEXT, "
                "target_price_krw INTEGER, is_active INTEGER, nudge_muted INTEGER NOT NULL DEFAULT 0)"
            )
            conn.execute("INSERT INTO travel_price_watches VALUES (1, 'nm-user', 'NRT', 90000, 1, 1)")
            conn.execute("INSERT INTO travel_price_watches VALUES (2, 'nm-user', 'KIX', 250000, 1, 0)")
        watches = {w["id"]: w for w in self.db.get_user_bot_context("nm-user")["travel_bot"]["watches"]}
        self.assertEqual(watches[1]["nudge_muted"], 1)
        self.assertEqual(watches[2]["nudge_muted"], 0)


class AdminOverhaulApiTests(unittest.TestCase):
    def setUp(self):
        fd, name = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.db_path = Path(name)
        self.app = create_admin_app(db_path=str(self.db_path), env_path=self.db_path.with_name("empty.env"))
        self.client = TestClient(self.app)

    def tearDown(self):
        self.db_path.unlink(missing_ok=True)

    def test_bot_visibility_is_additive(self):
        response = self.client.get("/api/platform/bots")
        self.assertEqual(response.status_code, 200)
        by_id = {bot["bot_id"]: bot for bot in response.json()["bots"]}
        # yolo_bot (여가) promoted to PUBLIC: all 7 INFO bots are public, no WIP bots remain.
        public_ids = {"brief_bot", "travel_bot", "kids_bot", "yolo_bot", "admission_bot", "chungyak_bot", "silver_bot"}
        wip_ids: set[str] = set()
        self.assertEqual(len(public_ids), 7)
        for bot_id in public_ids:
            self.assertIn(bot_id, by_id)
            self.assertEqual(by_id[bot_id]["visibility"], "PUBLIC")
        for bot_id in wip_ids:
            self.assertIn(bot_id, by_id)
            self.assertEqual(by_id[bot_id]["visibility"], "WIP")
        self.assertEqual({b for b, v in by_id.items() if v["visibility"] == "PUBLIC"}, public_ids)
        self.assertEqual({b for b, v in by_id.items() if v["visibility"] == "WIP"}, wip_ids)
        self.assertEqual(by_id["menu_bot"]["visibility"], "CUSTOM")
        self.assertIn("name", by_id["brief_bot"])

    def test_user_context_route_auth_and_success(self):
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": "context-secret"}):
            self.assertEqual(self.client.get("/api/platform/users/context-user/bot-context").status_code, 401)
            self.assertEqual(
                self.client.get(
                    "/api/platform/users/context-user/bot-context", headers={"X-Admin-Token": "wrong"}
                ).status_code,
                401,
            )
            response = self.client.get(
                "/api/platform/users/context-user/bot-context", headers={"X-Admin-Token": "context-secret"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user_id"], "context-user")
        self.assertIn("kids_bot", response.json())

    def test_admin_ui_static_contract(self):
        html = self.client.get("/").text
        self.assertNotIn("github-sync-status", html)
        self.assertNotIn("GitHub Actions 크론", html)
        for marker in (
            "user-bot-ctx-box",
            "data-bot-visibility",
            "min(280px, 100%)",
            ".drawer-actions .btn",
            "min-height: 44px",
            "addEventListener",
            "data-ctx-deactivate-bot",
            "🏠 청약 설정",
            "w.time_window_text",
            "esc(w.time_window_text)",
            "unavailable(ctx.chungyak_bot)",
            'href="/chungyak/calendar"',
            'id="chungyakCalendarLink"',
            "bot.bot_id === 'chungyak_bot'",
            "w.nudge_muted === 1",
            "🔕 안내끔(muted)",
        ):
            self.assertIn(marker, html)
        self.assertIn("visibility", html)



class SilverOverviewAdminTests(unittest.TestCase):
    """[ADMIN-SYNC] SilverCare overview: read-only sidecar aggregate, no chat ids, missing DB -> zero counts."""

    def test_missing_sidecar_is_empty_and_never_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = MarketBriefDatabase(str(Path(tmp) / "alerts.sqlite3"))
            out = db.get_silver_overview()
            self.assertFalse(out["available"])
            self.assertEqual(out["benefits"]["active"], 0)
            self.assertIsNone(out["latest_sync"])
            self.assertFalse((Path(tmp) / "silver_care.sqlite3").exists())
            self.assertFalse(MarketBriefDatabase(":memory:").get_silver_overview()["available"])

    def test_overview_counts_from_bot_written_sidecar_without_pii(self):
        from datetime import date

        from silver_care.fixtures.seed_benefits import SEED_BENEFITS
        from silver_care.models import ParentProfile, SilverBenefit
        from silver_care.storage.db import SilverCareDatabase

        def gov(sid: str, **kw) -> SilverBenefit:
            base = dict(id=0, title=f"보조금24 {sid}", jurisdiction_type="NATIONAL", category="SOCIAL", min_age=65,
                        target_income="ALL", target_living="ANY", support_amount="월 1만원",
                        is_pre_approval_required=False, requires_prescription=False, region_code="ALL",
                        agency_name="보건복지부", application_period="상시", detail_guide="안내",
                        phone_script="문의", parent_msg_template="{alias}", source="GOV24_API",
                        external_service_id=sid, content_hash=sid)
            base.update(kw)
            return SilverBenefit(**base)

        with tempfile.TemporaryDirectory() as tmp:
            sdb = SilverCareDatabase(str(Path(tmp) / "silver_care.sqlite3"))
            sdb.upsert_benefits(SEED_BENEFITS)
            pid = sdb.save_parent(ParentProfile(id=0, chat_id=987654321, alias="", birth_year=1950, sido_code="11",
                                                birth_month=3))
            sdb.save_parent(ParentProfile(id=0, chat_id=987654321, alias="", birth_year=1958, sido_code="ALL"))
            sdb.upsert_gov24_benefits([gov("A")])
            sdb.upsert_gov24_benefits([gov("B"), gov("C", review_status="REVIEW_REQUIRED")])
            sdb.add_exclusion(987654321, pid, 13)
            sdb.set_mission_status(987654321, pid, 8, "DOCS_PREPARING")
            sdb.record_sync_run("SUCCESS", pages_fetched=1, fetched_count=2, inserted_count=2)
            sdb.log_dispatch(f"smart:{date.today().isoformat()}", 987654321, "SUCCESS")
            sdb.close()

            mdb = MarketBriefDatabase(str(Path(tmp) / "alerts.sqlite3"))
            out = mdb.get_silver_overview()
            self.assertTrue(out["available"])
            self.assertEqual(out["benefits"]["gov24"], 3)
            self.assertEqual(out["benefits"]["curated"], len(SEED_BENEFITS))
            self.assertEqual(out["benefits"]["review_required"], 1)
            self.assertEqual((out["parents"]["total"], out["parents"]["age_only"], out["parents"]["regional"],
                              out["parents"]["with_birth_month"], out["parents"]["chats"]), (2, 1, 1, 1, 1))
            self.assertEqual(out["exclusions"], {"total": 1, "by_reason": {"NOT_ELIGIBLE": 1}})
            self.assertEqual(out["missions"], {"DOCS_PREPARING": 1})
            self.assertEqual(out["events"]["pending"], 1)  # B (APPROVED, non-baseline) only
            self.assertEqual(out["latest_sync"]["status"], "SUCCESS")
            self.assertEqual(out["dispatch"][0]["success"], 1)
            self.assertEqual(len(out["recent_gov24"]), 3)
            self.assertNotIn("987654321", repr(out))  # PII-zero aggregate

            with patch.dict(os.environ, {"ADMIN_API_TOKEN": "k3y"}):
                client = TestClient(create_admin_app(db_path=str(Path(tmp) / "alerts.sqlite3"),
                                                     env_path=Path(tmp) / "empty.env"))
                self.assertEqual(client.get("/api/platform/silver/overview").status_code, 401)
                res = client.get("/api/platform/silver/overview", headers={"X-Admin-Token": "k3y"})
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["benefits"]["gov24"], 3)

    def test_reader_is_guarded_and_ui_card_is_safe(self):
        root = Path(__file__).resolve().parents[1]
        reader = (root / "market_brief/storage/db.py").read_text(encoding="utf-8")
        start = reader.index("def get_silver_overview")
        body = reader[start:reader.index("\n    def ", start + 10)]
        self.assertIn("_open_readonly_sidecar", body)
        self.assertIn('_table_exists(conn, "silver_benefit_exclusions")', body)
        self.assertNotIn("SilverCareDatabase(", body)
        from market_brief.admin_ui import ADMIN_DASHBOARD_HTML as html
        for marker in ('id="silverOverviewCard"', "/api/platform/silver/overview", "loadSilverOverview();",
                       "#silverRefreshBtn { min-height: 44px;", "addEventListener('click', () => loadSilverOverview())",
                       "${esc(g.title)}", "${esc(sr.error_message)}"):
            self.assertIn(marker, html)
        js = html[html.index("async function loadSilverOverview("):html.index("(function bindSilverUi()")]
        self.assertNotIn("onclick", js)
        self.assertNotIn("Number(", js)


if __name__ == "__main__":
    unittest.main()
