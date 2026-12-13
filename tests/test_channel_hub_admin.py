"""Admin Console coverage for the Group A 1:N Channel Hub (offline; no Telegram traffic)."""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from admin_server import create_admin_app
from channel_hub.models import KST
from channel_hub.storage import ChannelHubDatabase
from market_brief.storage.db import MarketBriefDatabase

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "k3y"
HDR = {"X-Admin-Token": TOKEN}
T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=KST)

GET_ENDPOINTS = (
    "/api/channel-hub/channels",
    "/api/channel-hub/items",
    "/api/channel-hub/deliveries",
    "/api/channel-hub/delivery-events",
    "/api/channel-hub/reactions",
    "/api/channel-hub/funnel",
)


def _seed_hub(tmp: str) -> dict:
    hub = ChannelHubDatabase(Path(tmp) / "channel_hub.sqlite3")
    hub.upsert_item("brief_ch", "it1", slug="s1", source_kind="TEST", source_key="k1", content_hash="h1",
                    text_html="<b>오늘의 시황</b> <script>x</script>")
    row, _ = hub.enqueue_delivery("brief_ch", "it1")
    claimed, reason = hub.claim_next_auto_live_delivery("brief_ch", now_kst=T0, lease_owner="t")
    assert reason == "CLAIMED"
    hub.mark_delivery_sent(claimed["delivery_id"], claimed["lease_token"], 77, sent_at=T0)
    hub.record_reaction_snapshot("brief_ch", 77, {"👍": 4}, observed_at=T0)
    hub.increment_funnel_count("brief_ch", "s1", item_id="it1", now_kst=T0)
    return {"delivery_id": row["delivery_id"]}


class ChannelHubAdminTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.alerts = str(Path(self.tmp) / "alerts.sqlite3")

    def tearDown(self):
        self._tmp.cleanup()

    def _client(self) -> TestClient:
        return TestClient(create_admin_app(db_path=self.alerts, env_path=Path(self.tmp) / "empty.env"))

    def test_readers_are_empty_and_never_create_sidecar(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADMIN_API_TOKEN", None)
            os.environ.pop("ADMIN_PASSWORD", None)
            client = self._client()
            for path in GET_ENDPOINTS:
                with self.subTest(path=path):
                    res = client.get(path)
                    self.assertEqual((res.status_code, res.json()), (200, []))
            self.assertEqual(client.get("/api/channel-hub/preview/brief_ch/s1").status_code, 404)
            # pause/resume refuse rather than creating the sidecar ([ADMIN-SYNC-04])
            self.assertEqual(client.post("/api/channel-hub/channels/brief_ch/pause").status_code, 409)
            self.assertEqual(client.post("/api/channel-hub/channels/brief_ch/resume").status_code, 409)
        self.assertFalse((Path(self.tmp) / "channel_hub.sqlite3").exists())
        mdb = MarketBriefDatabase(self.alerts)
        self.assertIsNone(mdb.get_channel_hub_preview("brief_ch", "s1"))
        self.assertEqual(mdb.list_channel_hub_channels(), [])

    def test_auth_enforced_and_endpoints_return_hub_data(self):
        seeded = _seed_hub(self.tmp)
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": TOKEN}):
            os.environ.pop("ADMIN_PASSWORD", None)
            client = self._client()
            for path in (*GET_ENDPOINTS, "/api/channel-hub/preview/brief_ch/s1"):
                with self.subTest(path=path, auth="missing"):
                    self.assertEqual(client.get(path).status_code, 401)
                with self.subTest(path=path, auth="valid"):
                    self.assertEqual(client.get(path, headers=HDR).status_code, 200)
            self.assertEqual(client.post("/api/channel-hub/channels/brief_ch/pause").status_code, 401)
            self.assertEqual(client.post("/api/channel-hub/channels/brief_ch/resume").status_code, 401)

            channels = client.get("/api/channel-hub/channels", headers=HDR).json()
            self.assertEqual([c["channel_key"] for c in channels], ["brief_ch", "travel_ch", "chungyak_ch"])
            brief = channels[0]
            self.assertEqual((brief["daily_cap"], brief["paused"]), (50, 0))
            self.assertIn("today_sent_count", brief)
            self.assertIn("today_cap_used", brief)

            mdb = MarketBriefDatabase(self.alerts)
            on_t0 = {c["channel_key"]: c for c in mdb.list_channel_hub_channels(today_kst="2026-12-14")}
            self.assertEqual((on_t0["brief_ch"]["today_sent_count"], on_t0["brief_ch"]["today_cap_used"]), (1, 1))
            self.assertEqual(on_t0["travel_ch"]["today_sent_count"], 0)

            items = client.get("/api/channel-hub/items?channel_key=brief_ch", headers=HDR).json()
            self.assertEqual([(i["slug"], i["content_revision"]) for i in items], [("s1", 1)])
            self.assertEqual(client.get("/api/channel-hub/items?channel_key=nope", headers=HDR).status_code, 404)

            preview = client.get("/api/channel-hub/preview/brief_ch/s1", headers=HDR).json()
            self.assertFalse(preview["sent"])
            self.assertIn("<script>", preview["text_html"])  # raw; the UI escapes with esc()
            self.assertEqual(preview["reply_markup"]["inline_keyboard"][0][0]["url"],
                             "https://t.me/kw_brief_bot?start=ch_s1")
            self.assertEqual(client.get("/api/channel-hub/preview/brief_ch/missing", headers=HDR).status_code, 404)
            self.assertEqual(client.get("/api/channel-hub/preview/other_ch/s1", headers=HDR).status_code, 404)

            deliveries = client.get("/api/channel-hub/deliveries?status=sent", headers=HDR).json()
            self.assertEqual([(d["delivery_id"], d["status"], d["provider_message_id"]) for d in deliveries],
                             [(seeded["delivery_id"], "SENT", 77)])
            self.assertNotIn("message_text_html", deliveries[0])
            events = client.get(f"/api/channel-hub/delivery-events?delivery_id={seeded['delivery_id']}",
                                headers=HDR).json()
            self.assertEqual([e["to_status"] for e in events], ["SENT", "SENDING", "PENDING"])
            reactions = client.get("/api/channel-hub/reactions", headers=HDR).json()
            self.assertEqual([(r["emoji"], r["total_count"]) for r in reactions], [("👍", 4)])
            funnel = client.get("/api/channel-hub/funnel?channel_key=brief_ch", headers=HDR).json()
            self.assertEqual([(f["slug"], f["entry_count"]) for f in funnel], [("s1", 1)])

    def test_pause_resume_updates_config_and_writes_audit(self):
        _seed_hub(self.tmp)
        with patch.dict(os.environ, {"ADMIN_API_TOKEN": TOKEN}):
            os.environ.pop("ADMIN_PASSWORD", None)
            app = create_admin_app(db_path=self.alerts, env_path=Path(self.tmp) / "empty.env")
            client = TestClient(app)
            res = client.post("/api/channel-hub/channels/brief_ch/pause", headers=HDR, json={"reason": "점검"})
            self.assertEqual(res.status_code, 200)
            self.assertEqual((res.json()["channel"]["paused"], res.json()["channel"]["pause_reason"]), (1, "점검"))
            hub = ChannelHubDatabase(Path(self.tmp) / "channel_hub.sqlite3")
            self.assertEqual(hub.get_channel("brief_ch")["paused"], 1)
            self.assertEqual(hub.get_channel("brief_ch")["updated_by"], "ADMIN_WEB")
            logs = app.state.sub_engine.list_audit_logs(action="CHANNEL_PAUSE")["logs"]
            self.assertEqual(len(logs), 1)
            self.assertEqual((logs[0]["bot_id"], logs[0]["actor"], logs[0]["detail"]["channel_key"]),
                             ("channel_hub", "ADMIN", "brief_ch"))

            res = client.post("/api/channel-hub/channels/brief_ch/resume", headers=HDR)
            self.assertEqual((res.status_code, res.json()["channel"]["paused"]), (200, 0))
            self.assertEqual(hub.get_channel("brief_ch")["paused"], 0)
            self.assertEqual(len(app.state.sub_engine.list_audit_logs(action="CHANNEL_RESUME")["logs"]), 1)

            self.assertEqual(client.post("/api/channel-hub/channels/bogus_ch/pause", headers=HDR).status_code, 404)
            # pause without a JSON body is accepted
            self.assertEqual(client.post("/api/channel-hub/channels/travel_ch/pause", headers=HDR).status_code, 200)

    def test_admin_ui_card_is_safe(self):
        from market_brief.admin_ui import ADMIN_DASHBOARD_HTML as html

        for marker in ('id="channelHubCard"', "📢 1:N 채널 허브 (Group A)", "/api/channel-hub/channels",
                       "/api/channel-hub/items", "/api/channel-hub/deliveries", "/api/channel-hub/reactions",
                       "/api/channel-hub/funnel", "/api/channel-hub/preview/", "loadChannelHub();",
                       'data-action="${esc(action)}"', 'data-channel-key="${esc(c.channel_key)}"',
                       "${esc(p.text_html)}", ".channel-hub-panel .btn, #channelHubRefreshBtn { min-height: 44px;"):
            with self.subTest(marker=marker):
                self.assertIn(marker, html)
        # The overview pane of this console is `#pane-dashboard` (the SilverCare card lives there too).
        dashboard = html[html.index('id="pane-dashboard"'):html.index('id="pane-history"')]
        self.assertLess(dashboard.index('id="silverOverviewCard"'), dashboard.index('id="channelHubCard"'))
        js = html[html.index("async function loadChannelHub("):html.index("(function bindChannelHubUi()")]
        bind = html[html.index("(function bindChannelHubUi()"):]
        bind = bind[:bind.index("})();") + 5]
        for chunk in (js, bind):
            self.assertNotIn("onclick", chunk)
        self.assertIn("addEventListener('click'", bind)
        card = html[html.index('id="channelHubCard"'):html.index("<!-- Collapsible Advanced Settings -->")]
        self.assertNotIn("onclick", card)


if __name__ == "__main__":
    unittest.main()
