"""Group A channel reaction poller (Phase B2): `channel_hub/reaction_poller.py` + `channel_reaction_poller.py` CLI.

Offline only: every Telegram call goes through a fake transport; no network, no real bot token.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import channel_reaction_poller as cli
from channel_hub.reaction_poller import (
    ALLOWED_UPDATES,
    POLLER_NAME,
    TOKEN_ENV,
    ReactionPoller,
    reaction_counts,
)
from channel_hub.storage import ChannelHubDatabase

ROOT = Path(__file__).resolve().parents[1]
ENV = {"CHANNEL_BOT_TOKEN": "test-token", "CHANNEL_ID_BRIEF": "-1001", "CHANNEL_ID_TRAVEL": "-1002",
       "CHANNEL_ID_CHUNGYAK": "-1003"}


def emoji(e: str, n: int) -> dict:
    return {"type": {"type": "emoji", "emoji": e}, "total_count": n}


def mrc_update(update_id: int, chat_id: int, message_id: int, reactions: list) -> dict:
    return {"update_id": update_id, "message_reaction_count": {
        "chat": {"id": chat_id, "type": "channel"}, "message_id": message_id, "date": 0, "reactions": reactions}}


class FakeTransport:
    def __init__(self, responses=None):
        self.calls: list[tuple[str, dict, float]] = []
        self.responses = list(responses or [])

    def __call__(self, url, payload, timeout):
        self.calls.append((url, dict(payload), timeout))
        if self.responses:
            return self.responses.pop(0)
        return 200, {"ok": True, "result": []}


class FailTransport:
    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, url, payload, timeout):
        self.calls.append(url)
        raise AssertionError(f"network must not be touched: {url}")


class PollerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self._tmp.name) / "channel_hub.sqlite3"
        self.hub = ChannelHubDatabase(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def reactions(self, channel_key: str | None = None) -> dict[tuple[str, int], dict[str, int]]:
        conn = sqlite3.connect(self.db_path)
        try:
            sql = "SELECT channel_key, message_id, emoji, total_count FROM channel_reactions"
            params: tuple = ()
            if channel_key:
                sql += " WHERE channel_key = ?"
                params = (channel_key,)
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        out: dict[tuple[str, int], dict[str, int]] = {}
        for ch, mid, emo, total in rows:
            out.setdefault((ch, int(mid)), {})[emo] = int(total)
        return out


# ------------------------------------------------------------------------------------------- poll_once
class ReactionPollerTests(PollerTestBase):
    def test_missing_token_blocks_without_calling_transport(self):
        for env in ({}, {TOKEN_ENV: "   "}, {k: v for k, v in ENV.items() if k != TOKEN_ENV}):
            with self.subTest(env=sorted(env)):
                transport = FailTransport()
                res = ReactionPoller(self.hub, transport=transport, env=env).poll_once()
                self.assertEqual(res, {"status": "BLOCKED", "reason": "MISSING_CHANNEL_BOT_TOKEN", "advanced": False})
                self.assertEqual(transport.calls, [])
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 0)
        self.assertEqual(self.reactions(), {})

    def test_get_updates_request_shape_and_offset_cursor(self):
        self.assertEqual(ALLOWED_UPDATES, ("message_reaction_count",))
        transport = FakeTransport()
        poller = ReactionPoller(self.hub, transport=transport, env=ENV)
        # never polled -> no offset param at all
        self.assertEqual(poller.poll_once()["status"], "OK")
        url, payload, _timeout = transport.calls[0]
        self.assertEqual(url, "https://api.telegram.org/bottest-token/getUpdates")
        self.assertEqual(payload["allowed_updates"], ["message_reaction_count"])
        self.assertNotIn("offset", payload)
        self.assertEqual(payload["timeout"], 0)
        # cursor stored -> offset = last_update_id + 1
        self.hub.set_poll_offset(POLLER_NAME, 41)
        poller.poll_once()
        _url, payload2, _ = transport.calls[1]
        self.assertEqual(payload2["offset"], 42)
        self.assertEqual(payload2["allowed_updates"], ["message_reaction_count"])
        # limit is clamped to Telegram's 1..100
        poller.poll_once(limit=500)
        poller.poll_once(limit=0)
        self.assertEqual([c[1]["limit"] for c in transport.calls[2:]], [100, 1])

    def test_never_calls_delete_webhook_and_not_registered_in_dynamic_bot_manager(self):
        transport = FakeTransport([
            (200, {"ok": True, "result": [mrc_update(5, -1001, 10, [emoji("👍", 1)])]}),
            (409, {"ok": False, "description": "Conflict: can't use getUpdates method while webhook is active"}),
            (500, {"ok": False}),
        ])
        poller = ReactionPoller(self.hub, transport=transport, env=ENV)
        statuses = [poller.poll_once()["status"] for _ in range(3)]
        self.assertEqual(statuses, ["OK", "CONFLICT_BACKOFF", "ERROR"])
        self.assertEqual(len(transport.calls), 3)
        self.assertTrue(all(url.endswith("/getUpdates") for url, _p, _t in transport.calls))
        self.assertFalse(any("deleteWebhook" in url or "setWebhook" in url for url, _p, _t in transport.calls))
        self.assertFalse(any("drop_pending_updates" in p for _u, p, _t in transport.calls))
        # Static: outside docstrings, neither module references deleteWebhook as code / string literal.
        for rel in ("channel_hub/reaction_poller.py", "channel_reaction_poller.py"):
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                          if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                          and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
            literals = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
                        and id(n) not in docstrings]
            names = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name)]
            self.assertFalse(any("deleteWebhook" in s for s in literals), rel)
            self.assertNotIn("DynamicBotManager", names, rel)
        manager_src = (ROOT / "market_brief" / "multi_bot_manager.py").read_text(encoding="utf-8")
        self.assertNotIn("reaction_poller", manager_src)
        self.assertNotIn("ReactionPoller", manager_src)
        self.assertNotIn("CHANNEL_BOT_TOKEN", manager_src)

    def test_reaction_counts_map_chat_ids_and_advance_cursor(self):
        updates = [
            mrc_update(101, -1001, 7, [emoji("👍", 3), emoji("❤", 1),
                                       {"type": {"type": "custom_emoji", "custom_emoji_id": "555"}, "total_count": 2}]),
            mrc_update(102, -1002, 8, [emoji("🔥", 4)]),
            mrc_update(103, -1003, 9, [emoji("👍", 2), {"type": {"type": "paid"}, "total_count": 1}]),
            mrc_update(104, -1999, 9, [emoji("👍", 9)]),  # unknown chat -> ignored, still consumed
            {"update_id": 105, "message": {"text": "not a reaction"}},  # non-reaction update -> ignored
        ]
        transport = FakeTransport([(200, {"ok": True, "result": updates})])
        res = ReactionPoller(self.hub, transport=transport, env=ENV).poll_once()
        self.assertEqual((res["status"], res["advanced"], res["updates"], res["recorded"], res["ignored"],
                          res["last_update_id"]), ("OK", True, 5, 3, 2, 105))
        self.assertEqual(self.reactions(), {
            ("brief_ch", 7): {"👍": 3, "❤": 1, "custom:555": 2},
            ("travel_ch", 8): {"🔥": 4},
            ("chungyak_ch", 9): {"👍": 2, "paid": 1},
        })
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 105)
        # next poll asks for 106 onward
        transport.responses.append((200, {"ok": True, "result": []}))
        empty = ReactionPoller(self.hub, transport=transport, env=ENV).poll_once()
        self.assertEqual((empty["status"], empty["advanced"]), ("OK", False))
        self.assertEqual(transport.calls[-1][1]["offset"], 106)
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 105)

    def test_explicit_chat_map_overrides_env(self):
        transport = FakeTransport([(200, {"ok": True, "result": [mrc_update(1, -100777, 3, [emoji("👍", 5)])]})])
        poller = ReactionPoller(self.hub, transport=transport, env={TOKEN_ENV: "t"},
                                channel_chat_map={"-100777": "travel_ch"})
        self.assertEqual(poller.chat_map(), {"-100777": "travel_ch"})
        res = poller.poll_once()
        self.assertEqual((res["status"], res["recorded"]), ("OK", 1))
        self.assertEqual(self.reactions(), {("travel_ch", 3): {"👍": 5}})
        # without explicit map and without CHANNEL_ID_* env nothing is mapped
        self.assertEqual(ReactionPoller(self.hub, env={TOKEN_ENV: "t"}).chat_map(), {})

    def test_empty_reactions_clears_prior_counts_for_that_message(self):
        transport = FakeTransport([
            (200, {"ok": True, "result": [mrc_update(1, -1001, 7, [emoji("👍", 3), emoji("❤", 1)]),
                                          mrc_update(2, -1001, 8, [emoji("🔥", 2)])]}),
            (200, {"ok": True, "result": [mrc_update(3, -1001, 7, [])]}),
        ])
        poller = ReactionPoller(self.hub, transport=transport, env=ENV)
        poller.poll_once()
        self.assertEqual(self.reactions("brief_ch")[("brief_ch", 7)], {"👍": 3, "❤": 1})
        res = poller.poll_once()
        self.assertEqual((res["status"], res["recorded"], res["last_update_id"]), ("OK", 1, 3))
        after = self.reactions("brief_ch")
        self.assertNotIn(("brief_ch", 7), after)  # cleared
        self.assertEqual(after[("brief_ch", 8)], {"🔥": 2})  # other message untouched
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 3)

    def test_snapshot_replaces_previous_counts(self):
        transport = FakeTransport([
            (200, {"ok": True, "result": [mrc_update(1, -1002, 4, [emoji("👍", 3), emoji("❤", 1)])]}),
            (200, {"ok": True, "result": [mrc_update(2, -1002, 4, [emoji("👍", 6)])]}),
        ])
        poller = ReactionPoller(self.hub, transport=transport, env=ENV)
        poller.poll_once()
        poller.poll_once()
        self.assertEqual(self.reactions("travel_ch"), {("travel_ch", 4): {"👍": 6}})  # aggregate, not delta

    def test_http_409_conflict_backs_off_without_advancing_cursor(self):
        self.hub.set_poll_offset(POLLER_NAME, 10)
        body = {"ok": True, "result": [mrc_update(11, -1001, 7, [emoji("👍", 3)])]}  # ignored on 409
        transport = FakeTransport([(409, body)])
        res = ReactionPoller(self.hub, transport=transport, env=ENV).poll_once()
        self.assertEqual(res, {"status": "CONFLICT_BACKOFF", "reason": "WEBHOOK_OR_POLLER_CONFLICT", "advanced": False})
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 10)
        self.assertEqual(self.reactions(), {})
        self.assertEqual(transport.calls[0][1]["offset"], 11)

    def test_transport_error_and_non_ok_body_keep_cursor(self):
        self.hub.set_poll_offset(POLLER_NAME, 20)

        def raising(url, payload, timeout):
            raise TimeoutError("slow")

        res = ReactionPoller(self.hub, transport=raising, env=ENV).poll_once()
        self.assertEqual((res["status"], res["reason"], res["detail"], res["advanced"]),
                         ("ERROR", "TRANSPORT_ERROR", "TimeoutError", False))
        res2 = ReactionPoller(self.hub, transport=FakeTransport([(200, {"ok": False})]), env=ENV).poll_once()
        self.assertEqual((res2["status"], res2["reason"]), ("ERROR", "HTTP_200"))
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 20)

    def test_reaction_counts_helper_ignores_garbage(self):
        counts = reaction_counts([
            emoji("👍", 2), emoji("👍", 1), "junk", {"type": None, "total_count": 4},
            {"type": {"type": "emoji", "emoji": "❤"}, "total_count": "x"},
            {"type": {"type": "emoji", "emoji": "🔥"}, "total_count": -3},
        ])
        self.assertEqual(counts, {"👍": 3, "🔥": 0})
        self.assertEqual(reaction_counts(None), {})


# ------------------------------------------------------------------------------------------------- CLI
def run_cli(argv, **kw) -> tuple[int, list[dict]]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(argv, **kw)
    return code, [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]


class ReactionPollerCliTests(PollerTestBase):
    def test_demo_uses_temp_db_and_fake_transport(self):
        transport = FailTransport()
        code, out = run_cli(["--demo"], hub=self.hub, env=ENV, transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["mode"], out[0]["status"], out[0]["recorded"], out[0]["last_update_id"]),
                         ("DEMO", "OK", 1, 1))
        self.assertEqual(transport.calls, [])
        # real hub untouched
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 0)
        self.assertEqual(self.reactions(), {})

    def test_dry_run_reports_readiness_without_network(self):
        self.hub.set_poll_offset(POLLER_NAME, 77)
        transport = FailTransport()
        code, out = run_cli(["--dry-run"], hub=self.hub, env=ENV, transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual(out, [{"status": "DRY_RUN", "poller": POLLER_NAME, "offset": 77,
                                "token_configured": True, "channels_mapped": 3}])
        self.assertEqual(transport.calls, [])
        code, out = run_cli(["--dry-run"], hub=self.hub, env={}, transport=transport)
        self.assertEqual((code, out[0]["token_configured"], out[0]["channels_mapped"]), (0, False, 0))
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 77)

    def test_dry_run_on_missing_db_never_creates_the_file(self):
        missing = Path(self._tmp.name) / "missing.sqlite3"
        transport = FailTransport()
        code, out = run_cli(["--dry-run", "--db", str(missing)], env=ENV, transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual(out, [{"status": "DRY_RUN", "poller": POLLER_NAME, "offset": 0, "token_configured": True,
                                "channels_mapped": 3, "db_exists": False}])
        self.assertEqual(transport.calls, [])
        self.assertFalse(missing.exists())
        self.assertFalse(Path(str(missing) + "-wal").exists())
        self.assertFalse(Path(str(missing) + "-shm").exists())

    def test_dry_run_on_existing_db_is_strictly_read_only(self):
        self.hub.set_poll_offset(POLLER_NAME, 42)
        before = self.db_path.read_bytes()
        transport = FailTransport()
        code, out = run_cli(["--dry-run", "--db", str(self.db_path)], env=ENV, transport=transport)
        self.assertEqual(code, 0)
        self.assertEqual(out, [{"status": "DRY_RUN", "poller": POLLER_NAME, "offset": 42, "token_configured": True,
                                "channels_mapped": 3, "db_exists": True}])
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.db_path.read_bytes(), before)
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 42)
        # pre-schema SQLite file: offset 0, file not schema-initialized
        raw = Path(self._tmp.name) / "raw.sqlite3"
        sqlite3.connect(raw).close()
        raw_before = raw.read_bytes()
        code, out = run_cli(["--dry-run", "--db", str(raw)], env={}, transport=transport)
        self.assertEqual((code, out[0]["offset"], out[0]["channels_mapped"], out[0]["db_exists"]), (0, 0, 0, True))
        self.assertEqual(raw.read_bytes(), raw_before)

    def test_startup_init_trigger_is_refused_for_every_mode(self):
        for mode in ("--poll", "--dry-run", "--demo"):
            with self.subTest(mode=mode):
                transport = FailTransport()
                code, out = run_cli([mode, "--trigger", "STARTUP_INIT"], hub=self.hub, env=ENV, transport=transport)
                self.assertEqual(code, 0)
                self.assertEqual(out, [{"status": "REFUSED", "reason": "STARTUP_INIT_NOT_ALLOWED"}])
                self.assertEqual(transport.calls, [])
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 0)

    def test_poll_cron_tick_and_exit_codes(self):
        transport = FakeTransport([(200, {"ok": True, "result": [mrc_update(9, -1003, 2, [emoji("👍", 1)])]}),
                                   (409, {"ok": False}), (502, {"ok": False})])
        code, out = run_cli(["--poll", "--trigger", "CRON_TICK"], hub=self.hub, env=ENV, transport=transport)
        self.assertEqual((code, out[0]["status"], out[0]["recorded"]), (0, "OK", 1))
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 9)
        code, out = run_cli(["--poll", "--trigger", "CRON_TICK"], hub=self.hub, env=ENV, transport=transport)
        self.assertEqual((code, out[0]["status"]), (0, "CONFLICT_BACKOFF"))
        code, out = run_cli(["--poll", "--trigger", "CRON_TICK"], hub=self.hub, env=ENV, transport=transport)
        self.assertEqual((code, out[0]["status"]), (1, "ERROR"))
        self.assertEqual(self.hub.get_poll_offset(POLLER_NAME), 9)
        blocked = FailTransport()
        code, out = run_cli(["--poll"], hub=self.hub, env={}, transport=blocked)
        self.assertEqual((code, out[0]["status"], out[0]["reason"]), (0, "BLOCKED", "MISSING_CHANNEL_BOT_TOKEN"))
        self.assertEqual(blocked.calls, [])

    def test_mode_is_required_and_exclusive(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as none_ctx:
                cli.main([], hub=self.hub, env=ENV, transport=FailTransport())
            with self.assertRaises(SystemExit) as both_ctx:
                cli.main(["--poll", "--demo"], hub=self.hub, env=ENV, transport=FailTransport())
        self.assertEqual(none_ctx.exception.code, 2)
        self.assertEqual(both_ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
