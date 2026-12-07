"""`TelegramBotTransport` keep-alive lifecycle + `DynamicBotManager` per-bot transport reuse.

Offline only: sessions are injected through `TelegramBotTransport._new_session` (no network, no real token).
"""
from __future__ import annotations

import asyncio
import io
import json
import sys
import threading
import types
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from market_brief import multi_bot_manager as mbm  # noqa: E402
from market_brief.multi_bot_manager import DynamicBotManager, TelegramBotTransport  # noqa: E402


class _FakeSessionResp:
    def __init__(self, status: int, payload: dict, reason: str = "OK", headers: dict | None = None):
        self.status_code, self.reason = status, reason
        self.headers = headers or {"Content-Type": "application/json"}
        self.content = json.dumps(payload).encode("utf-8")


class _FakeHTTPResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _ok(result) -> _FakeSessionResp:
    return _FakeSessionResp(200, {"ok": True, "result": result})


class _SessionFactory:
    """Records every session the transport creates; each session answers with `responder(method)`."""

    def __init__(self, responder=None):
        self.created: list[MagicMock] = []
        self.responder = responder or (lambda method: _ok([]))

    def __call__(self, _transport_self):
        sess = MagicMock()

        def _post(url, **_kw):
            return self.responder(url.rsplit("/", 1)[1])

        sess.post.side_effect = _post
        sess.get.side_effect = lambda url, **_kw: self.responder(url.rsplit("/", 1)[1])
        self.created.append(sess)
        return sess


def _fake_manager(token: str = "111:AAA", last_offset: int = 5):
    engine = MagicMock()
    bot = SimpleNamespace(bot_id="trend_bot", bot_type="INFO", token=token, last_offset=last_offset)
    engine.get_bot.side_effect = lambda bot_id: bot
    return DynamicBotManager(engine, router=MagicMock()), bot


class TelegramBotTransportSessionTests(unittest.TestCase):
    def test_default_path_reuses_thread_local_session_and_closes_cleanly(self):
        factory = _SessionFactory(lambda m: _ok({"username": "kw_bot"} if m == "getMe" else True))
        tr = TelegramBotTransport(" 123:abc ")
        with patch.object(TelegramBotTransport, "_new_session", autospec=True, side_effect=factory):
            self.assertEqual(tr.get_me(), {"username": "kw_bot"})
            tr.answer_callback("cq1", text="ok")
            self.assertEqual(len(factory.created), 1)  # same thread -> one session (TLS reused)
            sess = factory.created[0]
            self.assertTrue(sess.get.call_args[0][0].endswith("/bot123:abc/getMe"))  # GET for payload-less calls
            args, kwargs = sess.post.call_args
            self.assertTrue(args[0].endswith("/answerCallbackQuery"))
            self.assertEqual(json.loads(kwargs["data"].decode("utf-8"))["callback_query_id"], "cq1")
            self.assertEqual(kwargs["headers"], {"Content-Type": "application/json"})
            self.assertEqual(kwargs["timeout"], 5)

            out: list = []
            t = threading.Thread(target=lambda: out.append(tr.get_me()))
            t.start()
            t.join(5)
            self.assertEqual(out, [{"username": "kw_bot"}])
            self.assertEqual(len(factory.created), 2)  # another thread never shares the mutable Session

            tr.close()
            for s in factory.created:
                s.close.assert_called_once()
            self.assertIsNone(tr._get_session())  # closed transport never re-creates a session
            tr.close()  # idempotent
            for s in factory.created:
                s.close.assert_called_once()

    def test_http_errors_are_reconstructed_as_urllib_httperror(self):
        def responder(method):
            if method == "getUpdates":
                return _FakeSessionResp(409, {"ok": False, "description": "Conflict: terminated by other getUpdates"},
                                        reason="Conflict")
            if method == "sendMessage":
                return _FakeSessionResp(502, {}, reason="Bad Gateway")
            return _FakeSessionResp(200, {"ok": False, "description": "nope"})

        factory = _SessionFactory(responder)
        tr = TelegramBotTransport("123:abc")
        with patch.object(TelegramBotTransport, "_new_session", autospec=True, side_effect=factory):
            with self.assertRaises(urllib.error.HTTPError) as cm409:
                tr.get_updates(offset=1, timeout=1)
            self.assertEqual(cm409.exception.code, 409)
            self.assertEqual(str(cm409.exception), "HTTP Error 409: Conflict")
            self.assertIn(b"Conflict", cm409.exception.read())

            with self.assertRaises(urllib.error.HTTPError) as cm502:
                tr.send_html("c1", "<b>x</b>")
            self.assertEqual((cm502.exception.code, str(cm502.exception)), (502, "HTTP Error 502: Bad Gateway"))

            # HTTP 200 + ok=false keeps the RuntimeError contract
            with self.assertRaises(RuntimeError) as cm:
                tr.get_me()
            self.assertEqual(str(cm.exception), "Telegram API error (getMe): nope")

        # identical contract on the legacy urllib path (injected opener raising HTTPError)
        def opener(req, timeout=10):
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, io.BytesIO(b"{}"))

        with self.assertRaises(urllib.error.HTTPError) as legacy:
            TelegramBotTransport("123:abc", opener=opener).get_updates(offset=1, timeout=1)
        self.assertEqual(str(legacy.exception), str(cm409.exception))

    def test_ok_false_conflict_on_get_updates_still_backs_off(self):
        factory = _SessionFactory(lambda m: _FakeSessionResp(200, {"ok": False, "description": "Conflict: 409"}))
        tr = TelegramBotTransport("123:abc")
        with patch.object(TelegramBotTransport, "_new_session", autospec=True, side_effect=factory):
            self.assertEqual(tr.get_updates(offset=1, timeout=1), [])

    def test_network_errors_keep_urllib_taxonomy(self):
        class _Timeout(Exception):
            pass

        class _ConnErr(Exception):
            pass

        fake_requests = types.SimpleNamespace(exceptions=types.SimpleNamespace(Timeout=_Timeout, ConnectionError=_ConnErr))
        sess = MagicMock()
        tr = TelegramBotTransport("123:abc")
        with patch.object(TelegramBotTransport, "_new_session", autospec=True, return_value=sess), \
             patch.object(mbm, "_import_requests", return_value=(fake_requests, object)):
            sess.post.side_effect = _Timeout("Read timed out. (read timeout=10)")
            with self.assertRaises(TimeoutError) as cm:  # dispatcher -> UNKNOWN (never a duplicate resend)
                tr.send_html("c1", "x")
            self.assertIn("timed out", str(cm.exception))
            sess.post.side_effect = _ConnErr("Connection aborted")
            with self.assertRaises(urllib.error.URLError):
                tr.send_html("c1", "x")

    def test_injected_opener_and_patched_urlopen_bypass_sessions(self):
        calls: list = []

        def opener(req, timeout=10):
            calls.append(req.full_url.rsplit("/", 1)[1])
            return _FakeHTTPResp(json.dumps({"ok": True, "result": {"id": 1}}).encode("utf-8"))

        with patch.object(TelegramBotTransport, "_new_session", side_effect=AssertionError("no session")):
            tr = TelegramBotTransport("123:abc", opener=opener)
            self.assertTrue(tr._has_custom_opener)
            self.assertEqual(tr.get_me(), {"id": 1})
            self.assertEqual(calls, ["getMe"])

            late = TelegramBotTransport("123:abc")  # created BEFORE the urlopen patch
            self.assertFalse(late._has_custom_opener)
            with patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")) as guard:
                with self.assertRaises(AssertionError):
                    late.get_me()  # a later patch is honoured (resolved at call time), session never used
                with self.assertRaises(AssertionError):
                    TelegramBotTransport("123:abc").get_me()
            self.assertEqual(guard.call_count, 2)


class DynamicBotManagerTransportReuseTests(unittest.TestCase):
    def test_transport_and_session_reused_across_polls_then_closed(self):
        factory = _SessionFactory(lambda m: _ok([]))
        mgr, bot = _fake_manager()
        with patch.object(TelegramBotTransport, "_new_session", autospec=True, side_effect=factory):
            res1 = mgr.sync_bot_updates_once("trend_bot", timeout=1)
            first = mgr._transports["trend_bot"][1]
            res2 = mgr.sync_bot_updates_once("trend_bot", timeout=1)
            self.assertIs(mgr._transports["trend_bot"][1], first)  # one transport per (bot_id, token)
            self.assertEqual((res1["processed"], res2["processed"]), (0, 0))
            self.assertEqual(len(factory.created), 1)  # same poll thread -> the keep-alive session is reused
            self.assertEqual(factory.created[0].post.call_count, 2)
            self.assertTrue(all(c[0][0].endswith("/bot111:AAA/getUpdates") for c in factory.created[0].post.call_args_list))

            # token change -> new transport, the old one's sessions are closed
            bot.token = "222:BBB"
            mgr.sync_bot_updates_once("trend_bot", timeout=1)
            second = mgr._transports["trend_bot"][1]
            self.assertIsNot(second, first)
            self.assertEqual(mgr._transports["trend_bot"][0], "222:BBB")
            factory.created[0].close.assert_called_once()
            self.assertTrue(first._closed)
            self.assertEqual(len(factory.created), 2)

            # stop() closes every cached transport
            asyncio.run(mgr.stop())
            factory.created[1].close.assert_called_once()
            self.assertTrue(second._closed)
            self.assertEqual(mgr._transports, {})

    def test_reload_bots_closes_removed_or_token_changed_transports(self):
        mgr, _bot = _fake_manager()
        keep, drop, changed = TelegramBotTransport("1:A"), TelegramBotTransport("2:B"), TelegramBotTransport("3:C")
        mgr._transports = {"keep_bot": ("1:A", keep), "gone_bot": ("2:B", drop), "chg_bot": ("3:C", changed)}
        mgr._close_transports(keep={"keep_bot": "1:A", "chg_bot": "3:NEW"})
        self.assertEqual(set(mgr._transports), {"keep_bot"})
        self.assertFalse(keep._closed)
        self.assertTrue(drop._closed and changed._closed)

    def test_injected_opener_polls_are_never_cached(self):
        calls: list = []

        def opener(req, timeout=10):
            calls.append(req.full_url.rsplit("/", 1)[1])
            return _FakeHTTPResp(json.dumps({"ok": True, "result": []}).encode("utf-8"))

        mgr, _bot = _fake_manager()
        with patch.object(TelegramBotTransport, "_new_session", side_effect=AssertionError("no session")):
            mgr.sync_bot_updates_once("trend_bot", opener=opener, timeout=1)
            mgr.sync_bot_updates_once("trend_bot", opener=opener, timeout=1)
        self.assertEqual(calls, ["getUpdates", "getUpdates"])
        self.assertEqual(mgr._transports, {})


def _http_error(code: int, body: dict | None = None, headers: dict | None = None) -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    return urllib.error.HTTPError("https://api.telegram.org/botX/getUpdates", code, "Too Many Requests",
                                  headers or {}, io.BytesIO(raw))


class RetryAfterExtractionTests(unittest.TestCase):
    def test_http_error_header_and_json_body(self):
        self.assertEqual(mbm._extract_retry_after(_http_error(429, headers={"Retry-After": "7"})), 7.0)
        self.assertEqual(mbm._extract_retry_after(_http_error(429, headers={"retry-after": "4"})), 4.0)
        body = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 12",
                "parameters": {"retry_after": 12}}
        exc = _http_error(429, body=body)
        self.assertEqual(mbm._extract_retry_after(exc), 12.0)
        self.assertIn(b"retry_after", exc.read())  # body stays readable for later consumers
        # both present -> never retry earlier than the larger value
        self.assertEqual(mbm._extract_retry_after(_http_error(429, body=body, headers={"Retry-After": "3"})), 12.0)

    def test_missing_or_malformed_values_are_none(self):
        self.assertIsNone(mbm._extract_retry_after(_http_error(502)))
        self.assertIsNone(mbm._extract_retry_after(_http_error(429, headers={"Retry-After": "Wed, 21 Oct 2026"})))
        self.assertIsNone(mbm._extract_retry_after(_http_error(429, body={"parameters": {"retry_after": "x"}})))
        self.assertIsNone(mbm._extract_retry_after(_http_error(429, body={"parameters": {"retry_after": -1}})))
        self.assertIsNone(mbm._extract_retry_after(RuntimeError("plain")))
        self.assertIsNone(mbm._extract_retry_after(urllib.error.URLError("down")))

    def test_ok_false_raises_typed_runtime_error_with_retry_after(self):
        payload = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 9",
                   "parameters": {"retry_after": 9}}
        factory = _SessionFactory(lambda m: _FakeSessionResp(200, payload))
        tr = TelegramBotTransport("123:abc")
        with patch.object(TelegramBotTransport, "_new_session", autospec=True, side_effect=factory):
            with self.assertRaises(mbm.TelegramApiError) as cm:
                tr.send_html("c1", "x")
        self.assertIsInstance(cm.exception, RuntimeError)
        self.assertEqual(cm.exception.retry_after, 9.0)
        self.assertEqual(str(cm.exception), "Telegram API error (sendMessage): Too Many Requests: retry after 9")
        self.assertEqual(mbm._extract_retry_after(cm.exception), 9.0)

        # legacy urllib path (injected opener) carries the same metadata; plain ok=false -> retry_after None
        def opener(req, timeout=10):
            return _FakeHTTPResp(json.dumps(payload).encode("utf-8"))

        with self.assertRaises(mbm.TelegramApiError) as legacy:
            TelegramBotTransport("123:abc", opener=opener).get_me()
        self.assertEqual(legacy.exception.retry_after, 9.0)
        err = mbm.TelegramApiError("Telegram API error (getMe): nope")
        self.assertIsNone(err.retry_after)
        self.assertIsNone(mbm._extract_retry_after(err))

    def test_get_updates_429_http_error_propagates(self):
        def opener(req, timeout=10):
            raise _http_error(429, body={"ok": False, "parameters": {"retry_after": 5}}, headers={"Retry-After": "5"})

        with self.assertRaises(urllib.error.HTTPError) as cm:
            TelegramBotTransport("123:abc", opener=opener).get_updates(offset=1, timeout=1)
        self.assertEqual(cm.exception.code, 429)
        self.assertEqual(mbm._extract_retry_after(cm.exception), 5.0)

    def test_webhook_active_auto_delete_still_works(self):
        calls: list = []
        state = {"webhook": True}

        def opener(req, timeout=10):
            method = req.full_url.rsplit("/", 1)[1]
            calls.append(method)
            if method == "deleteWebhook":
                state["webhook"] = False
                return _FakeHTTPResp(json.dumps({"ok": True, "result": True}).encode("utf-8"))
            if state["webhook"]:
                body = {"ok": False, "description": "Conflict: can't use getUpdates method while webhook is active"}
                return _FakeHTTPResp(json.dumps(body).encode("utf-8"))
            return _FakeHTTPResp(json.dumps({"ok": True, "result": [{"update_id": 1}]}).encode("utf-8"))

        out = TelegramBotTransport("123:abc", opener=opener).get_updates(offset=1, timeout=1)
        self.assertEqual(out, [{"update_id": 1}])
        self.assertEqual(calls, ["getUpdates", "deleteWebhook", "getUpdates"])


class PollBackoffTests(unittest.TestCase):
    def test_compute_poll_error_delay_progression_and_retry_after(self):
        zero = lambda lo, hi: 0.0  # noqa: E731
        self.assertEqual([mbm.compute_poll_error_delay(s, jitter_fn=zero) for s in range(0, 8)],
                         [2.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0])
        self.assertEqual(mbm.compute_poll_error_delay(1, retry_after=12, jitter_fn=zero), 12.0)
        self.assertEqual(mbm.compute_poll_error_delay(5, retry_after=12, jitter_fn=zero), 30.0)
        self.assertEqual(mbm.compute_poll_error_delay(5, retry_after=45, jitter_fn=zero), 45.0)
        seen: list = []

        def jitter(lo, hi):
            seen.append((lo, hi))
            return 0.7

        self.assertAlmostEqual(mbm.compute_poll_error_delay(2, jitter_fn=jitter), 4.7)
        self.assertEqual(seen, [(0.2, 1.5)])
        for s in range(1, 10):
            d = mbm.compute_poll_error_delay(s)
            self.assertTrue(2.2 <= d <= 31.5, d)

    def test_poll_loop_streak_resets_after_success(self):
        mgr, _bot = _fake_manager()
        mgr._running = True
        outcomes = [
            _http_error(429, headers={"Retry-After": "7"}),
            RuntimeError("boom"),
            {"processed": 0},
            mbm.TelegramApiError("Telegram API error (getUpdates): Too Many Requests", retry_after=3),
            "STOP",
        ]

        def fake_sync(bot_id, **_kw):
            item = outcomes.pop(0)
            if item == "STOP":
                mgr._running = False
                return {"processed": 0}
            if isinstance(item, BaseException):
                raise item
            return item

        delays: list = []
        sleeps: list = []

        def fake_delay(streak, retry_after=None, jitter_fn=None):
            delays.append((streak, retry_after))
            return 100.0 + streak

        async def fake_sleep(sec):
            sleeps.append(sec)

        with patch.object(mgr, "sync_bot_updates_once", side_effect=fake_sync), \
             patch.object(mbm, "compute_poll_error_delay", side_effect=fake_delay), \
             patch.object(mbm.asyncio, "sleep", side_effect=fake_sleep):
            asyncio.run(mgr._poll_loop_for_bot("trend_bot"))
        self.assertEqual(delays, [(1, 7.0), (2, None), (1, 3.0)])
        self.assertEqual(sleeps, [101.0, 102.0, 0.05, 101.0, 0.05])
        self.assertEqual(outcomes, [])
        asyncio.run(mgr.stop())


class MenuBotRouterUiTests(unittest.TestCase):
    """Router menu-bot UI: 2-col home grid, compact labels, [📋 목록] footer, 2-step unsubscribe."""

    UID = "9001"

    def setUp(self):
        import tempfile

        from market_brief.storage.db import MarketBriefDatabase
        from market_brief.subscription_engine import SubscriptionEngine

        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.engine = SubscriptionEngine(MarketBriefDatabase(db_path=str(Path(self._tmp.name) / "r.sqlite3")))
        self.router = mbm.MultiBotInteractionRouter(self.engine)

    def tearDown(self):
        self._tmp.cleanup()

    def _cb(self, data: str) -> dict:
        return self.router.handle_interaction("menu_bot", self.UID, full_name="t", callback_data=data)

    def _is_sub(self, bot_id: str) -> bool:
        prof = self.engine.get_user_profile(self.UID) or {}
        return any(s["bot_id"] == bot_id for s in prof.get("active_subscriptions", []))

    @staticmethod
    def _flat(out: dict) -> list[dict]:
        return [b for row in out["inline_keyboard"] for b in row]

    def test_home_is_two_column_grid_with_compact_labels(self):
        out = self._cb("menu:home")
        self.assertEqual(out["result_code"], "MENU_HOME")
        kb = out["inline_keyboard"]
        info = [b for b in self.engine.list_bots() if b["bot_type"] == "INFO" and b["is_active"]]
        n = len(info)
        bot_rows = kb[:-1]
        self.assertEqual([len(r) for r in bot_rows], [2] * (n // 2) + ([1] if n % 2 else []))
        self.assertEqual(kb[-1], [{"text": "📦 구독·탈퇴", "callback_data": "menu:my_subs"},
                                  {"text": "👑 등급 혜택", "callback_data": "menu:tiers"}])
        for row in bot_rows:
            for b in row:
                self.assertTrue(b["callback_data"].startswith("menu:bot:"))
                self.assertLessEqual(mbm._button_units(b["text"]), 16, b["text"])
                self.assertNotIn("선택하기", b["text"])
        if n == 7:
            self.assertEqual([len(r) for r in bot_rows], [2, 2, 2, 1])

    def test_compact_label_marks_subscription_and_truncates_long_names(self):
        self.assertEqual(mbm._menu_compact_label("📈", "시황", True), "✅ 📈 시황")
        self.assertEqual(mbm._menu_compact_label("📈", "시황", False), "📈 시황")
        long_lbl = mbm._menu_compact_label("📈", "아주아주긴정보봇이름입니다", True)
        self.assertTrue(long_lbl.endswith("…"))
        self.assertLessEqual(mbm._button_units(long_lbl), 16)

    def test_unsubscribe_is_two_step_and_legacy_direct_route_still_works(self):
        self.engine.attempt_subscribe(self.UID, "brief_bot", full_name="t")
        self.assertTrue(self._is_sub("brief_bot"))

        detail = self._cb("menu:bot:brief_bot")
        flat = self._flat(detail)
        self.assertIn({"text": "❌ 구독 해지", "callback_data": "menu:unsub:ask:brief_bot"}, flat)
        self.assertEqual(detail["inline_keyboard"][-1], [{"text": "📋 목록", "callback_data": "menu:home"}])
        self.assertFalse(any(b.get("callback_data") == "menu:unsub:brief_bot" for b in flat))

        ask = self._cb("menu:unsub:ask:brief_bot")
        self.assertEqual(ask["result_code"], "MENU_UNSUB_CONFIRM")
        self.assertTrue(self._is_sub("brief_bot"))  # ask never writes
        self.assertEqual(ask["inline_keyboard"][0], [
            {"text": "❌ 구독 해지", "callback_data": "menu:unsub:brief_bot"},
            {"text": "✖ 취소", "callback_data": "menu:bot:brief_bot"},
        ])

        self._cb("menu:unsub:brief_bot")  # legacy direct route = confirm
        self.assertFalse(self._is_sub("brief_bot"))

    def test_my_subs_and_tiers_use_list_footer(self):
        self.engine.attempt_subscribe(self.UID, "brief_bot", full_name="t")
        subs = self._cb("menu:my_subs")
        self.assertEqual(subs["inline_keyboard"][-1], [{"text": "📋 목록", "callback_data": "menu:home"}])
        unsub_btns = [b for b in self._flat(subs) if b["callback_data"].startswith("menu:unsub:")]
        self.assertTrue(unsub_btns)
        self.assertTrue(all(b["callback_data"].startswith("menu:unsub:ask:") for b in unsub_btns))
        self.assertTrue(all(b["text"].startswith("❌ 구독 해지") for b in unsub_btns))
        tiers = self._cb("menu:tiers")
        self.assertEqual(tiers["inline_keyboard"], [[{"text": "📋 목록", "callback_data": "menu:home"}]])

    def test_no_callback_truncation_and_no_verbose_back_label_in_source(self):
        src = (BASE_DIR / "market_brief" / "multi_bot_manager.py").read_text(encoding="utf-8")
        self.assertNotIn("[:64]", src)
        self.assertNotIn("전체 정보봇 목록으로 돌아가기", src)


if __name__ == "__main__":
    unittest.main()
