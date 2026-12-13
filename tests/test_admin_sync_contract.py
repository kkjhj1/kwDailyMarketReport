"""Contract: every bot DB table is either surfaced in the Admin Console or explicitly exempted ([ADMIN-SYNC])."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from market_brief.admin_sync_registry import (
    ADMIN_USER_CONTEXT_REGISTRY,
    ADMIN_EXEMPT_TABLES,
    ADMIN_SYNC_REGISTRY,
    SCHEMA_SOURCES,
    all_registered_tables,
)

ROOT = Path(__file__).resolve().parents[1]
_CREATE_RE = re.compile(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)

MUST_BE_COVERED = (
    "market_volatility_watches",
    "market_watch_deliveries",
    "travel_price_watches",
    "travel_watch_deliveries",
    "travel_user_prefs",
    "chungyak_notices",
    "chungyak_user_profiles",
    "chungyak_regular_subs",
    "chungyak_deliveries",
)
KIDS_CATALOG_SCHEMA_SOURCE = "kids_compass/storage/db.py"

CHUNGYAK_TABLES = MUST_BE_COVERED[-4:]


def _schema_tables() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for rel in (*SCHEMA_SOURCES, KIDS_CATALOG_SCHEMA_SOURCE):
        text = (ROOT / rel).read_text(encoding="utf-8")
        tables = set(_CREATE_RE.findall(text))
        # Kids Compass has many user-state tables that are intentionally outside
        # the legacy Market/Travel admin contract. Part B adds only the shared
        # content catalogue to this contract; its Admin coverage is registered
        # in ADMIN_SYNC_REGISTRY above.
        found[rel] = tables if rel != KIDS_CATALOG_SCHEMA_SOURCE else {"kids_content_catalog", "kids_collect_runs"} & tables
    return found


class AdminSyncContractTests(unittest.TestCase):
    def test_user_context_registry_covers_new_bot_tables(self):
        expected = {
            "admission_subscribers",
            "kids_user_profiles",
            "kids_children",
            "kids_pregnancy_profiles",
            "kids_dose_timers",
            "yolo_users",
            "silver_parents",
            "chungyak_user_profiles",
            "chungyak_regular_subs",
        }
        self.assertEqual(expected, set(ADMIN_USER_CONTEXT_REGISTRY))
        for table, meta in ADMIN_USER_CONTEXT_REGISTRY.items():
            with self.subTest(table=table):
                self.assertTrue(str(meta.get("bot_id", "")).strip())
                self.assertTrue(str(meta.get("db_file", "")).strip())
                self.assertEqual(meta.get("admin_api"), ["GET /api/platform/users/{user_id}/bot-context"])
                self.assertEqual(meta.get("db_reader"), "MarketBriefDatabase.get_user_bot_context")
                self.assertTrue(str(meta.get("description", "")).strip())

    def test_schema_sources_parse_non_empty(self):
        per_file = _schema_tables()
        for rel, tables in per_file.items():
            self.assertTrue(tables, f"{rel}: CREATE TABLE 선언을 하나도 찾지 못했습니다.")

    def test_every_schema_table_is_registered_or_exempt(self):
        registered = all_registered_tables()
        missing = sorted(
            f"{rel}:{t}" for rel, tables in _schema_tables().items() for t in tables if t not in registered
        )
        self.assertEqual(
            missing,
            [],
            "Admin 미커버 테이블 발견 — market_brief/admin_sync_registry.py의 ADMIN_SYNC_REGISTRY 또는 "
            "ADMIN_EXEMPT_TABLES(사유 필수)에 등록하세요 (.agents/rules/admin-sync.md).",
        )

    def test_every_registered_table_exists_in_schemas(self):
        all_tables = set().union(*_schema_tables().values())
        stale = sorted(t for t in all_registered_tables() if t not in all_tables)
        self.assertEqual(stale, [], "레지스트리에 실제 스키마에 없는 테이블이 등록되어 있습니다.")

    def test_registry_and_exemptions_are_disjoint(self):
        self.assertEqual(sorted(set(ADMIN_SYNC_REGISTRY) & set(ADMIN_EXEMPT_TABLES)), [])

    def test_registry_entries_are_described(self):
        for table, meta in ADMIN_SYNC_REGISTRY.items():
            with self.subTest(table=table):
                self.assertTrue(str(meta.get("description", "")).strip(), "description 누락")
                self.assertTrue(str(meta.get("db_reader", "")).strip(), "db_reader 누락")
                apis = meta.get("admin_api")
                self.assertIsInstance(apis, list)
                self.assertTrue(apis and all(str(a).strip() for a in apis), "admin_api 누락")

    def test_exemptions_have_reasons(self):
        for table, reason in ADMIN_EXEMPT_TABLES.items():
            with self.subTest(table=table):
                self.assertIsInstance(reason, str)
                self.assertGreaterEqual(len(reason.strip()), 10, "예외 사유가 비어 있거나 너무 짧습니다.")

    def test_custom_watch_tables_are_covered_not_exempt(self):
        for table in MUST_BE_COVERED:
            with self.subTest(table=table):
                self.assertIn(table, ADMIN_SYNC_REGISTRY)
                self.assertNotIn(table, ADMIN_EXEMPT_TABLES)

    def test_chungyak_tables_registered_from_sidecar_schema(self):
        self.assertIn("chungyak_brief/storage/db.py", SCHEMA_SOURCES)
        self.assertEqual(_schema_tables()["chungyak_brief/storage/db.py"], set(CHUNGYAK_TABLES))
        for table in CHUNGYAK_TABLES:
            with self.subTest(table=table):
                meta = ADMIN_SYNC_REGISTRY[table]
                self.assertEqual(meta["bot_id"], "chungyak_bot")
                self.assertEqual(meta["db_file"], "chungyak_brief.sqlite3")
                self.assertTrue(all(a.startswith("GET /api/chungyak/") for a in meta["admin_api"]))
                self.assertTrue(meta["db_reader"].startswith("MarketBriefDatabase.list_chungyak_"))
                from market_brief.storage.db import MarketBriefDatabase

                self.assertTrue(callable(getattr(MarketBriefDatabase, meta["db_reader"].split(".", 1)[1], None)))

    def test_chungyak_regular_sub_migrated_columns_are_surfaced(self):
        """Additive ALTER TABLE columns on chungyak_regular_subs must be exposed by the Admin reader + UI."""
        from chungyak_brief.storage.db import REGULAR_SUB_MIGRATIONS

        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        ui = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        self.assertTrue(REGULAR_SUB_MIGRATIONS)
        for col, ddl in REGULAR_SUB_MIGRATIONS:
            with self.subTest(col=col):
                self.assertTrue(ddl.startswith(f"ALTER TABLE chungyak_regular_subs ADD COLUMN {col} "))
                self.assertIn(f'"{col}"', reader)
                self.assertIn(f"r.{col}", ui)

    def test_chungyak_profile_migrated_columns_are_surfaced(self):
        """Additive ALTER TABLE columns on chungyak_user_profiles (맞춤 자격) must reach the Admin reader + UI."""
        from chungyak_brief.storage.db import PROFILE_MIGRATIONS

        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        ui = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        self.assertEqual({c for c, _ in PROFILE_MIGRATIONS},
                         {"birth_year", "account_type", "chungyak_score", "recognized_amount_manwon"})
        for col, ddl in PROFILE_MIGRATIONS:
            with self.subTest(col=col):
                self.assertTrue(ddl.startswith(f"ALTER TABLE chungyak_user_profiles ADD COLUMN {col} "))
                self.assertIn("DEFAULT NULL", ddl)
                self.assertIn(f'"{col}"', reader)
                self.assertIn(f"p.{col}", ui)
        js = ui[ui.index("function chungyakCustomLine("):ui.index("async function loadChungyakPanel(")]
        self.assertNotIn("Number(", js)
        self.assertNotIn("parseFloat", js)
        self.assertIn("esc(chungyakCustomLine(p))", ui)

    def test_chungyak_admin_readers_old_and_new_sidecar(self):
        """Old sidecar (no new columns) -> None/전국 fallback; new sidecar -> parsed values. Never migrates."""
        import sqlite3
        import tempfile
        from decimal import Decimal

        from chungyak_brief.models import AccountType
        from chungyak_brief.storage.db import ChungyakDatabase
        from market_brief.storage.db import MarketBriefDatabase

        with tempfile.TemporaryDirectory() as tmp:
            alerts = str(Path(tmp) / "alerts.sqlite3")
            sidecar = Path(tmp) / "chungyak_brief.sqlite3"
            conn = sqlite3.connect(sidecar)
            conn.execute("""CREATE TABLE chungyak_user_profiles (chat_id TEXT PRIMARY KEY, residence_sido TEXT,
                residence_sigungu TEXT, residence_years INTEGER, is_homeless INTEGER, is_household_head INTEGER,
                account_months INTEGER, deposit_manwon INTEGER, payment_count INTEGER, preferred_regions TEXT,
                max_price_eok TEXT, desired_area_m2 TEXT, special_types TEXT, include_officetel INTEGER,
                custom_alert_enabled INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.execute("""CREATE TABLE chungyak_regular_subs (chat_id TEXT PRIMARY KEY,
                is_enabled INTEGER NOT NULL DEFAULT 1, send_time_kst TEXT NOT NULL DEFAULT '08:00',
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            conn.execute("INSERT INTO chungyak_user_profiles (chat_id, residence_sido, created_at, updated_at) "
                         "VALUES ('111111111', '서울', 't', 't')")
            conn.execute("INSERT INTO chungyak_regular_subs VALUES ('111111111', 1, '08:00', 't', 't')")
            conn.commit()
            conn.close()
            mdb = MarketBriefDatabase(alerts)
            prof = mdb.list_chungyak_user_profiles()[0]
            self.assertEqual((prof["birth_year"], prof["account_type"], prof["chungyak_score"],
                              prof["recognized_amount_manwon"]), (None, None, None, None))
            self.assertEqual((prof["regular"]["sub_regions"], prof["regular"]["sub_max_price_eok"]), (None, None))
            sub = mdb.list_chungyak_regular_subs()[0]
            self.assertEqual((sub["sub_regions"], sub["sub_regions_json"], sub["sub_max_price_eok"]),
                             (None, None, None))
            conn = sqlite3.connect(sidecar)
            try:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(chungyak_user_profiles)").fetchall()}
            finally:
                conn.close()
            self.assertNotIn("birth_year", cols)  # admin reader never migrates

            cdb = ChungyakDatabase(sidecar)  # bot-side migration
            cdb.update_profile("111111111", birth_year=1990, account_type=AccountType.DEPOSIT, chungyak_score=65,
                               recognized_amount_manwon=1200, deposit_manwon=600)
            cdb.update_regular_prefs("111111111", regions=["경기", "서울"], max_price_eok=Decimal("9.50"))
            cdb.close()
            prof = mdb.list_chungyak_user_profiles()[0]
            self.assertEqual((prof["birth_year"], prof["account_type"], prof["chungyak_score"],
                              prof["recognized_amount_manwon"], prof["deposit_manwon"]),
                             (1990, "DEPOSIT", 65, 1200, 600))
            self.assertEqual((prof["regular"]["sub_regions"], prof["regular"]["sub_max_price_eok"]),
                             (["서울", "경기"], "9.5"))
            ctx_user = mdb.list_chungyak_regular_subs()[0]
            self.assertEqual(ctx_user["sub_max_price_eok"], "9.5")
            self.assertIsInstance(ctx_user["sub_max_price_eok"], str)

    def test_chungyak_pii_endpoint_is_fail_closed(self):
        import os
        import tempfile
        from unittest.mock import patch

        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.admin_sync_registry import ADMIN_FAIL_CLOSED_PII_APIS

        self.assertIn("GET /api/chungyak/subscribers", ADMIN_FAIL_CLOSED_PII_APIS)
        self.assertIn("GET /api/chungyak/subscribers", ADMIN_SYNC_REGISTRY["chungyak_regular_subs"]["admin_api"])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADMIN_API_TOKEN", None)
                app = create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"), env_path=Path(tmp) / "empty.env")
                client = TestClient(app)
                for api in ADMIN_FAIL_CLOSED_PII_APIS:
                    path = api.split(" ", 1)[1]
                    with self.subTest(api=api, token="unset"):
                        self.assertEqual(client.get(path).status_code, 503)
                    with patch.dict(os.environ, {"ADMIN_API_TOKEN": "k3y"}):
                        with self.subTest(api=api, token="missing"):
                            self.assertEqual(client.get(path).status_code, 401)
                        with self.subTest(api=api, token="valid"):
                            res = client.get(path, headers={"X-Admin-Token": "k3y"})
                            self.assertEqual((res.status_code, res.json()), (200, []))
                # Non-PII chungyak endpoints: 200 + [] with no sidecar, and the sidecar is never created.
                for ep in ("notices", "watches", "deliveries"):
                    with self.subTest(ep=ep):
                        res = client.get(f"/api/chungyak/{ep}")
                        self.assertEqual((res.status_code, res.json()), (200, []))
                self.assertFalse((Path(tmp) / "chungyak_brief.sqlite3").exists())

    def test_chungyak_calendar_api_registered_readonly_and_empty_without_sidecar(self):
        import os
        import tempfile
        from unittest.mock import patch

        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.admin_sync_registry import ADMIN_FAIL_CLOSED_PII_APIS
        from market_brief.storage.db import MarketBriefDatabase

        self.assertIn("GET /api/chungyak/calendar", ADMIN_SYNC_REGISTRY["chungyak_notices"]["admin_api"])
        self.assertNotIn("GET /api/chungyak/calendar", ADMIN_FAIL_CLOSED_PII_APIS)  # public notice fields only
        self.assertTrue(callable(getattr(MarketBriefDatabase, "list_chungyak_calendar_events", None)))
        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        start = reader.index("def list_chungyak_calendar_events")
        body = reader[start:reader.index("\n    def ", start + 10)]
        self.assertIn("_open_readonly_sidecar", body)
        self.assertIn('_table_exists(conn, "chungyak_notices")', body)
        self.assertNotIn("ChungyakDatabase", body)
        self.assertNotIn("float(", body)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADMIN_API_TOKEN", None)
                client = TestClient(create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"),
                                                     env_path=Path(tmp) / "empty.env"))
                res = client.get("/api/chungyak/calendar?month=2026-12")
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json(), {"month": "2026-12", "items": [], "events_by_date": {}})
                page = client.get("/chungyak/calendar")
                self.assertEqual(page.status_code, 200)
                self.assertIn("text/html", page.headers["content-type"])
            self.assertFalse((Path(tmp) / "chungyak_brief.sqlite3").exists())

    def test_chungyak_listings_api_registered_readonly_and_empty_without_sidecar(self):
        import os
        import tempfile
        from unittest.mock import patch

        from fastapi.testclient import TestClient

        from admin_server import create_admin_app
        from market_brief.admin_sync_registry import ADMIN_FAIL_CLOSED_PII_APIS
        from market_brief.storage.db import MarketBriefDatabase

        self.assertIn("GET /api/chungyak/listings", ADMIN_SYNC_REGISTRY["chungyak_notices"]["admin_api"])
        self.assertNotIn("GET /api/chungyak/listings", ADMIN_FAIL_CLOSED_PII_APIS)  # public notice fields only
        self.assertTrue(callable(getattr(MarketBriefDatabase, "list_chungyak_listings", None)))
        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        start = reader.index("def list_chungyak_listings")
        body = reader[start:reader.index("\n    def ", start + 10)]
        self.assertIn("_open_readonly_sidecar", body)
        self.assertIn('_table_exists(conn, "chungyak_notices")', body)
        self.assertNotIn("ChungyakDatabase", body)
        self.assertNotIn("float(", body)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ADMIN_API_TOKEN", None)
                client = TestClient(create_admin_app(db_path=str(Path(tmp) / "a.sqlite3"),
                                                     env_path=Path(tmp) / "empty.env"))
                res = client.get("/api/chungyak/listings")
                self.assertEqual(res.status_code, 200)
                body_json = res.json()
                self.assertEqual((body_json["items"], body_json["regions"], body_json["truncated"]), ([], [], False))
                self.assertEqual(client.get("/api/chungyak/listings?status=nope").status_code, 400)
                self.assertEqual(client.get("/api/chungyak/listings?notice_type=nope").status_code, 400)
                page = client.get("/chungyak")
                self.assertEqual(page.status_code, 200)
                self.assertIn("text/html", page.headers["content-type"])
                self.assertEqual(client.get("/chungyak/calendar").status_code, 200)
            self.assertFalse((Path(tmp) / "chungyak_brief.sqlite3").exists())

    def test_silver_tables_registered_from_sidecar_schema(self):
        self.assertIn("silver_care/storage/db.py", SCHEMA_SOURCES)
        silver = _schema_tables()["silver_care/storage/db.py"]
        self.assertEqual(silver, {
            "silver_benefits", "silver_parents", "silver_bookmarks", "silver_missions", "silver_sessions",
            "silver_dispatch_log", "silver_benefit_exclusions", "silver_gov24_sync_runs", "silver_notification_events",
        })
        self.assertIn("silver_sessions", ADMIN_EXEMPT_TABLES)
        from market_brief.storage.db import MarketBriefDatabase

        for table in silver - {"silver_sessions"}:
            with self.subTest(table=table):
                meta = ADMIN_SYNC_REGISTRY[table]
                self.assertEqual((meta["bot_id"], meta["db_file"]), ("silver_bot", "silver_care.sqlite3"))
                self.assertEqual(meta["admin_api"], ["GET /api/platform/silver/overview"])
                self.assertEqual(meta["db_reader"], "MarketBriefDatabase.get_silver_overview")
                self.assertTrue(callable(getattr(MarketBriefDatabase, "get_silver_overview", None)))

    def test_channel_hub_tables_registered_from_sidecar_schema(self):
        self.assertIn("channel_hub/storage.py", SCHEMA_SOURCES)
        hub = _schema_tables()["channel_hub/storage.py"]
        internal = {"channel_hub_leases", "channel_hub_poll_state"}
        visible = {"channel_config", "channel_items", "channel_deliveries", "channel_delivery_events",
                   "channel_reactions", "channel_funnel_counts"}
        self.assertEqual(hub, visible | internal)
        for table in internal:
            with self.subTest(table=table):
                self.assertIn(table, ADMIN_EXEMPT_TABLES)
        from market_brief.storage.db import MarketBriefDatabase

        for table in visible:
            with self.subTest(table=table):
                meta = ADMIN_SYNC_REGISTRY[table]
                self.assertEqual((meta["bot_id"], meta["db_file"]), ("channel_hub", "channel_hub.sqlite3"))
                self.assertTrue(all(" /api/channel-hub/" in a for a in meta["admin_api"]))
                self.assertTrue(meta["db_reader"].startswith("MarketBriefDatabase.list_channel_hub_"))
                self.assertTrue(callable(getattr(MarketBriefDatabase, meta["db_reader"].split(".", 1)[1], None)))

    def test_silver_migrated_columns_are_surfaced(self):
        """Additive silver_benefits / silver_parents columns read by the Admin overview (old sidecar -> 0 counts)."""
        from silver_care.storage.db import BENEFIT_MIGRATIONS, PARENT_MIGRATIONS

        reader = (ROOT / "market_brief/storage/db.py").read_text(encoding="utf-8")
        body = reader[reader.index("def get_silver_overview"):]
        for col in ("source", "review_status", "application_end", "first_seen_at"):
            self.assertIn(col, {c for c, _ in BENEFIT_MIGRATIONS})
            self.assertIn(col, body[:6000])
        self.assertEqual([c for c, _ in PARENT_MIGRATIONS], ["birth_month"])
        self.assertIn("birth_month", body[:6000])

    def test_registered_admin_apis_exist_on_app(self):
        import tempfile

        from admin_server import create_admin_app

        with tempfile.TemporaryDirectory() as tmp:
            app = create_admin_app(db_path=str(Path(tmp) / "c.sqlite3"), env_path=Path(tmp) / "empty.env")
            routes = {
                f"{m} {r.path}" for r in app.routes for m in (getattr(r, "methods", None) or ()) if m != "HEAD"
            }
        for table, meta in ADMIN_SYNC_REGISTRY.items():
            for api in meta["admin_api"]:
                if api.startswith("GET /api/travel/") and not any("/api/travel/" in r for r in routes):
                    continue  # travel module optional in this environment
                with self.subTest(table=table, api=api):
                    self.assertIn(api, routes)

    def test_admin_watch_list_exposes_travel_time_window_with_legacy_null_fallback(self):
        import sqlite3
        import tempfile

        from market_brief.storage.db import MarketBriefDatabase
        from travel_brief.storage.db import TravelBriefDatabase

        with tempfile.TemporaryDirectory() as tmp:
            # new schema: time columns present
            path = str(Path(tmp) / "new.sqlite3")
            tdb = TravelBriefDatabase(db_path=path)
            tdb.upsert_travel_watch("c1", "FUK", 250_000, dep_time_from_min=540, dep_time_to_min=720,
                                    ret_arr_from_min=1320, ret_arr_to_min=120)
            tdb.upsert_travel_watch("c2", "NRT", 300_000)
            items = {w["target"]: w for w in MarketBriefDatabase(path).list_all_watches("travel_bot")["items"]
                     if w["bot_id"] == "travel_bot"}
            fuk, nrt = items["FUK"], items["NRT"]
            self.assertEqual((fuk["dep_time_from_min"], fuk["dep_time_to_min"],
                              fuk["ret_arr_from_min"], fuk["ret_arr_to_min"]), (540, 720, 1320, 120))
            self.assertEqual(fuk["time_window_text"], "출국 09:00~12:00 · 귀국도착 22:00~02:00")
            self.assertEqual((nrt["dep_time_from_min"], nrt["time_window_text"]), (None, ""))

            # pre-migration schema: columns absent -> NULL fallback, never an error
            old = str(Path(tmp) / "old.sqlite3")
            conn = sqlite3.connect(old)
            conn.execute("""CREATE TABLE travel_price_watches (
                watch_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, dest_code TEXT NOT NULL,
                target_price_krw INTEGER NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
                last_seen_price_krw INTEGER, last_seen_at TEXT, created_at TEXT, updated_at TEXT)""")
            conn.execute("INSERT INTO travel_price_watches (chat_id, dest_code, target_price_krw) VALUES ('c', 'KIX', 1)")
            conn.commit()
            conn.close()
            rows = [w for w in MarketBriefDatabase(old).list_all_watches("travel_bot")["items"]
                    if w["bot_id"] == "travel_bot"]
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["ret_arr_to_min"])
            self.assertEqual(rows[0]["time_window_text"], "")

        ui = (Path(__file__).resolve().parent.parent / "market_brief" / "admin_ui.py").read_text(encoding="utf-8")
        self.assertIn("w.time_window_text", ui)

    def test_admin_surfaces_travel_nudge_kind_and_muted_flag_with_legacy_fallback(self):
        import sqlite3
        import tempfile
        from datetime import datetime, timezone

        from market_brief.storage.db import MarketBriefDatabase
        from travel_brief.storage.db import TravelBriefDatabase

        for table, token in (("travel_watch_deliveries", "NUDGE"), ("travel_price_watches", "nudge_muted")):
            with self.subTest(table=table):
                self.assertIn(token, ADMIN_SYNC_REGISTRY[table]["description"])
        ui = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        self.assertIn("k === 'NUDGE'", ui)
        self.assertIn("w.nudge_muted", ui)
        self.assertIn("${esc(watchConditionText(w))}", ui)

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "n.sqlite3")
            tdb = TravelBriefDatabase(db_path=path)
            tdb.add_recipient("c1", name="u", topic="TRAVEL")
            w = tdb.upsert_travel_watch("c1", "FUK", 150_000)
            tdb.upsert_travel_watch("c2", "NRT", 300_000)
            tdb.set_watch_nudge_muted("c1", "FUK", True)
            with tdb._connect() as conn:
                conn.execute("UPDATE travel_price_watches SET updated_at = '2026-01-01 00:00:00'")
            claim = tdb.claim_watch_nudge_delivery(
                w["watch_id"], "c1", "FUK", "2027-01-14", "2027-01-17", 250_000, "T",
                now=datetime(2026, 12, 10, 3, 30, tzinfo=timezone.utc),
            )
            self.assertEqual(claim.reason, "nudge_muted")
            tdb.set_watch_nudge_muted("c1", "FUK", False)
            claim = tdb.claim_watch_nudge_delivery(
                w["watch_id"], "c1", "FUK", "2027-01-14", "2027-01-17", 250_000, "T",
                now=datetime(2026, 12, 10, 3, 30, tzinfo=timezone.utc),
            )
            self.assertTrue(claim.claimed)
            tdb.finalize_watch_delivery(claim.delivery_key, claim.lease_token, "SENT", 1)
            tdb.set_watch_nudge_muted("c1", "FUK", True)

            mdb = MarketBriefDatabase(path)
            items = {x["target"]: x for x in mdb.list_all_watches("travel_bot")["items"]
                     if x["bot_id"] == "travel_bot"}
            self.assertEqual((items["FUK"]["nudge_muted"], items["NRT"]["nudge_muted"]), (1, 0))
            rows, _has_more = mdb.list_custom_watch_deliveries(bot_id="travel_bot")
            self.assertEqual([(r["delivery_kind"], r["status"]) for r in rows], [("NUDGE", "SENT")])

            # pre-migration schema: no nudge_muted column -> 0, never an error
            old = str(Path(tmp) / "old.sqlite3")
            conn = sqlite3.connect(old)
            conn.execute("""CREATE TABLE travel_price_watches (
                watch_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, dest_code TEXT NOT NULL,
                target_price_krw INTEGER NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
                last_seen_price_krw INTEGER, last_seen_at TEXT, created_at TEXT, updated_at TEXT)""")
            conn.execute("INSERT INTO travel_price_watches (chat_id, dest_code, target_price_krw) VALUES ('c', 'KIX', 1)")
            conn.commit()
            conn.close()
            rows = [x for x in MarketBriefDatabase(old).list_all_watches("travel_bot")["items"]
                    if x["bot_id"] == "travel_bot"]
            self.assertEqual([r["nudge_muted"] for r in rows], [0])

    def test_admin_surfaces_travel_per_watch_pause_with_legacy_fallback(self):
        import sqlite3
        import tempfile

        from market_brief.storage.db import MarketBriefDatabase
        from travel_brief.storage.db import TravelBriefDatabase

        self.assertIn("is_paused", ADMIN_SYNC_REGISTRY["travel_price_watches"]["description"])
        ui = (ROOT / "market_brief/admin_ui.py").read_text(encoding="utf-8")
        self.assertIn("w.is_paused", ui)
        self.assertIn("일시중지(watch)", ui)

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "p.sqlite3")
            tdb = TravelBriefDatabase(db_path=path)
            tdb.add_recipient("c1", name="u", topic="TRAVEL")
            tdb.upsert_travel_watch("c1", "FUK", 150_000)
            tdb.upsert_travel_watch("c1", "NRT", 300_000)
            tdb.set_watch_paused("c1", "FUK", True)
            mdb = MarketBriefDatabase(path)
            items = {x["target"]: x for x in mdb.list_all_watches("travel_bot")["items"]
                     if x["bot_id"] == "travel_bot"}
            self.assertEqual((items["FUK"]["is_paused"], items["NRT"]["is_paused"]), (1, 0))
            self.assertTrue(items["FUK"]["is_active"])

            # pre-migration schema: no is_paused column -> 0, never an error
            old = str(Path(tmp) / "old.sqlite3")
            conn = sqlite3.connect(old)
            conn.execute("""CREATE TABLE travel_price_watches (
                watch_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, dest_code TEXT NOT NULL,
                target_price_krw INTEGER NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
                last_seen_price_krw INTEGER, last_seen_at TEXT, created_at TEXT, updated_at TEXT)""")
            conn.execute("INSERT INTO travel_price_watches (chat_id, dest_code, target_price_krw) VALUES ('c', 'KIX', 1)")
            conn.commit()
            conn.close()
            rows = [x for x in MarketBriefDatabase(old).list_all_watches("travel_bot")["items"]
                    if x["bot_id"] == "travel_bot"]
            self.assertEqual([r["is_paused"] for r in rows], [0])


if __name__ == "__main__":
    unittest.main()
