"""Unit tests for Travel Pathfinder on-demand interactive poller, cooldown manager, and worker decoupling."""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from travel_brief.flight_engine import FlightEngine
from travel_brief.interactive import (
    GLOBAL_REFRESH_COOLDOWN_SECONDS,
    USER_COOLDOWN_SECONDS,
    TravelInteractiveHandler,
    UserCooldownManager,
)


class TestTravelInteractive(unittest.TestCase):
    def test_user_cooldown_manager_basic_and_debounce(self):
        cd = UserCooldownManager(cooldown_sec=1.0)
        # 1. First click succeeds
        allowed1, toast1 = cd.check_and_acquire("user_100")
        self.assertTrue(allowed1)
        self.assertIn("조회 중", toast1)

        # 2. Immediate second click is blocked by in-progress lock
        allowed2, toast2 = cd.check_and_acquire("user_100")
        self.assertFalse(allowed2)
        self.assertIn("이미 최신 정보를 수집 중입니다", toast2)

        # 3. Another user is independent and allowed
        allowed_other, _ = cd.check_and_acquire("user_200")
        self.assertTrue(allowed_other)
        cd.release("user_200")

        # 4. Release in-progress lock for user_100
        cd.release("user_100")

        # 5. Immediate re-click is blocked by 1.0s cooldown
        allowed3, toast3 = cd.check_and_acquire("user_100")
        self.assertFalse(allowed3)
        self.assertIn("방금 조회되었습니다", toast3)

        # 6. Wait for cooldown to expire
        time.sleep(1.05)
        allowed4, toast4 = cd.check_and_acquire("user_100")
        self.assertTrue(allowed4)
        cd.release("user_100")

    def test_global_force_refresh_cooldown_for_admin_vs_normal_user(self):
        cd = UserCooldownManager(cooldown_sec=0.1)

        # Normal user first refresh allowed
        allowed1, _ = cd.check_and_acquire("user_normal", is_force_refresh=True, is_admin=False)
        self.assertTrue(allowed1)
        cd.release("user_normal")

        # Normal user second refresh within 5 min is blocked
        time.sleep(0.12)
        allowed2, toast2 = cd.check_and_acquire("user_normal", is_force_refresh=True, is_admin=False)
        self.assertFalse(allowed2)
        self.assertIn("전체 새로고침은", toast2)

        # Admin user bypasses global refresh cooldown
        allowed_admin, _ = cd.check_and_acquire("user_admin", is_force_refresh=True, is_admin=True)
        self.assertTrue(allowed_admin)
        cd.release("user_admin")

    def test_inline_keyboard_structure_and_callback_data_length(self):
        handler = TravelInteractiveHandler(bot_token="dummy_token")
        try:
            kb = handler.build_inline_keyboard()
            self.assertIn("inline_keyboard", kb)
            rows = kb["inline_keyboard"]
            self.assertGreaterEqual(len(rows), 4)

            # Check that all callback_data strings are <= 64 bytes (TG-04 rule)
            for row in rows:
                for btn in row:
                    cb = btn.get("callback_data")
                    if cb:
                        self.assertLessEqual(len(cb.encode("utf-8")), 64)
                        self.assertTrue(cb.startswith("trv:"))
        finally:
            handler.shutdown()

    @patch("travel_brief.interactive.TelegramChannel")
    def test_handle_callback_query_immediate_ack_tg04(self, mock_tg_cls):
        mock_tg = MagicMock()
        mock_tg_cls.return_value = mock_tg

        handler = TravelInteractiveHandler(bot_token="dummy_token")
        handler.tg = mock_tg

        try:
            # 1. Normal callback trigger
            handler.handle_callback_query(
                cq_id="cq_12345",
                chat_id="chat_999",
                message_id=42,
                callback_data="trv:q:NRT",
                from_user={"id": 999, "first_name": "Tester"},
            )

            # Assert answer_callback called immediately (TG-04)
            mock_tg.answer_callback.assert_called_once_with(
                "cq_12345", text="✈️ 최신 실시간 항공권을 조회 중입니다...", show_alert=False
            )

            # 2. Immediate second click gets rejected toast immediately
            mock_tg.reset_mock()
            handler.handle_callback_query(
                cq_id="cq_67890",
                chat_id="chat_999",
                message_id=42,
                callback_data="trv:q:NRT",
                from_user={"id": 999, "first_name": "Tester"},
            )
            mock_tg.answer_callback.assert_called_once()
            args, kwargs = mock_tg.answer_callback.call_args
            self.assertEqual(args[0], "cq_67890")
            self.assertIn("수집 중", kwargs.get("text", ""))
        finally:
            handler.shutdown()

    def test_async_execute_and_update_end_to_end_real_engine(self):
        """Validates that _async_execute_and_update actually runs with real FlightEngine methods (C-A verification)."""
        engine = FlightEngine(live_naver=False)
        handler = TravelInteractiveHandler(bot_token="dummy_token", engine=engine)

        edited_payloads = []

        def mock_edit(chat_id, message_id, text, reply_markup=None):
            edited_payloads.append((chat_id, message_id, text, reply_markup))

        handler._safe_edit_message = mock_edit

        try:
            # Pre-acquire lock as handle_callback_query would do
            allowed, _ = handler.cooldown.check_and_acquire("user_test")
            self.assertTrue(allowed)

            # Run worker method synchronously
            handler._async_execute_and_update(
                chat_id="chat_777",
                message_id=123,
                target_city="NRT",
                user_id="user_test",
            )

            # Lock must be released cleanly
            self.assertNotIn("user_test", handler.cooldown._in_progress_users)

            # Message must have been edited with formatted travel briefing
            self.assertEqual(len(edited_payloads), 1)
            chat_id, msg_id, text, markup = edited_payloads[0]
            self.assertEqual(chat_id, "chat_777")
            self.assertEqual(msg_id, 123)
            self.assertIn("도쿄", text)
            self.assertIsNotNone(markup)
        finally:
            handler.shutdown()

    def test_force_refresh_invalidates_disk_cache_real_trigger(self):
        """Validates that trv:r:ALL invalidates the fresh disk cache (keeping only an emergency backup)
        and triggers uncached collection without mocks (M-F)."""
        import tempfile
        from datetime import date, timedelta
        from travel_brief.models import FlightDeal
        from travel_brief.naver_live import (
            CACHE_TTL_SECONDS,
            STALE_FALLBACK_SECONDS,
            NaverFlightLiveClient,
            _CACHE_LOCK,
            _MEM_CACHE,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            custom_cache = Path(tmp_dir) / "test_live_cache.json"
            live_client = NaverFlightLiveClient(cache_path=custom_cache)
            engine = FlightEngine(live_naver=True)
            engine._live_client = live_client

            # 1. Pre-seed disk cache
            dest = engine.destinations["NRT"]
            today = date(2026, 11, 20)
            slots = [(today, today + timedelta(days=3), "목", "일", 3)]
            mock_deal = FlightDeal(
                destination_code="NRT",
                destination_name="도쿄",
                origin_code="ICN",
                departure_date="2026-11-20",
                return_date="2026-11-23",
                departure_day_of_week="목",
                return_day_of_week="일",
                nights=3,
                airline="티웨이항공",
                price_krw=300000,
                baseline_krw=350000,
                is_peak_holiday=False,
                holiday_name="",
                data_source="LIVE_PG",
            )
            disk_key = "2026-11-20:6:NRT"
            live_client._save_disk_cache(disk_key, [mock_deal])
            self.assertTrue(custom_cache.exists())

            # Clear memory cache
            with _CACHE_LOCK:
                _MEM_CACHE.clear()

            # First fetch should read from disk cache (uncached collection not called)
            collect_count = 0

            def mock_collect(*args, **kwargs):
                nonlocal collect_count
                collect_count += 1
                return [mock_deal]

            with patch.object(live_client, "_collect_live_deals_uncached", side_effect=mock_collect):
                deals1 = live_client.fetch_all_weekend_deals(
                    {"NRT": dest}, slots, lambda d1, d2: (False, "", 1.0), ref_date=today
                )
                self.assertEqual(len(deals1), 1)
                self.assertEqual(collect_count, 0)  # Hit disk cache!

            # 2. Trigger on-demand force refresh callback
            handler = TravelInteractiveHandler(bot_token="dummy_token", engine=engine)
            handler._async_execute_and_update = MagicMock()
            try:
                handler.handle_callback_query(
                    cq_id="cq_ref_real",
                    chat_id="chat_adm",
                    message_id=55,
                    callback_data="trv:r:ALL",
                    from_user={"id": 111},
                )
                # Fresh disk lookup must miss after refresh ...
                self.assertIsNone(live_client._load_disk_cache(disk_key, max_age_sec=CACHE_TTL_SECONDS))
                # ... while the emergency backup survives for upstream-outage STALE fallback.
                backup = live_client._load_disk_cache(
                    disk_key, max_age_sec=STALE_FALLBACK_SECONDS, allow_backup=True
                )
                self.assertIsNotNone(backup)
                self.assertEqual(backup[0].price_krw, 300000)

                # 3. Next fetch must actually trigger uncached live scraper!
                with patch.object(live_client, "_collect_live_deals_uncached", side_effect=mock_collect):
                    deals2 = live_client.fetch_all_weekend_deals(
                        {"NRT": dest}, slots, lambda d1, d2: (False, "", 1.0), ref_date=today
                    )
                    self.assertEqual(len(deals2), 1)
                    self.assertEqual(collect_count, 1)  # Scraper executed!
            finally:
                handler.shutdown()


    @patch("travel_brief.interactive.TelegramChannel")
    def test_dispatch_travel_bot_message_update_sends_welcome_card(self, mock_tg_cls):
        from market_brief.multi_bot_manager import DynamicBotManager, SubscriptionEngine, MultiBotInteractionRouter
        from market_brief.storage.db import MarketBriefDatabase
        
        mock_tg = MagicMock()
        mock_tg_cls.return_value = mock_tg
        
        import tempfile
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
        tmp.close()
        db = MarketBriefDatabase(db_path=tmp.name)
        engine = SubscriptionEngine(db)
        router = MultiBotInteractionRouter(engine)
        manager = DynamicBotManager(engine, router)
        
        item = {
            "update_id": 999,
            "message": {
                "message_id": 1,
                "chat": {"id": 12345},
                "text": "/start",
                "from": {"id": 12345, "first_name": "여행자"}
            }
        }
        
        try:
            handled, reason = manager._dispatch_travel_bot_update("fake_travel_token", item)
            self.assertTrue(handled)
            self.assertEqual(reason, "travel_message_handled")
            # P0: the real TelegramChannel API is send_text (send_message never existed)
            mock_tg.send_message.assert_not_called()
            mock_tg.send_text.assert_called_once()
            args, kwargs = mock_tg.send_text.call_args
            self.assertEqual(args[0], "12345")
            self.assertIn("트래블 패스파인더", args[1])
            self.assertEqual(kwargs["parse_mode"], "HTML")
            self.assertIn("inline_keyboard", kwargs["reply_markup"])
        finally:
            manager._travel_handler.shutdown()


def _mk_deal(code: str, dep: str, ret: str, price: int, source: str = "LIVE_PG", name: str = ""):
    from travel_brief.models import FlightDeal

    return FlightDeal(
        destination_code=code,
        destination_name=name or code,
        origin_code="ICN",
        departure_date=dep,
        return_date=ret,
        departure_day_of_week="목",
        return_day_of_week="일",
        nights=3,
        airline="네이버 직항 최저가",
        price_krw=price,
        baseline_krw=price + 50000,
        is_peak_holiday=False,
        holiday_name="",
        data_source=source,
    )


class TestTravelCacheAndSequenceGuards(unittest.TestCase):
    """Regression tests for GPT audit items: city cache isolation, superset slicing, refresh epoch,
    per-message sequence guard, loading-card ordering, SSE re-rank, and on-demand formatter modes."""

    def setUp(self):
        import tempfile
        import travel_brief.naver_live as nl

        self.nl = nl
        with nl._CACHE_LOCK:
            nl._MEM_CACHE.clear()
            nl._IN_FLIGHT.clear()
            nl._FAIL_CACHE.clear()
            nl._STALE_BACKUP.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.cache_path = Path(self._tmp.name) / "live_cache.json"
        self.client = nl.NaverFlightLiveClient(cache_path=self.cache_path)
        self.engine = FlightEngine()
        self.holiday_fn = lambda d1, d2: (False, "", 1.0)
        from datetime import date, timedelta

        self.ref = date(2026, 11, 20)
        self.slots = [(self.ref, self.ref + timedelta(days=3), "목", "일", 3)]

    def tearDown(self):
        with self.nl._CACHE_LOCK:
            self.nl._MEM_CACHE.clear()
            self.nl._IN_FLIGHT.clear()
            self.nl._FAIL_CACHE.clear()
            self.nl._STALE_BACKUP.clear()
        self._tmp.cleanup()

    def _dests(self, *codes):
        return {c: self.engine.destinations[c] for c in codes}

    def _fake_collect(self, calls):
        def _collect(destinations, slots, holiday_fn):
            calls.append(tuple(sorted(destinations)))
            return [_mk_deal(c, "2026-11-20", "2026-11-23", 300000 + i * 1000) for i, c in enumerate(sorted(destinations))]
        return _collect

    def test_fast_mode_skips_heavy_sse_batch(self):
        from datetime import date, timedelta

        dests = dict(self.engine.destinations)
        start = date(2026, 11, 20)
        slots = [
            (start + timedelta(days=7 * w), start + timedelta(days=7 * w + 3), "금", "월", 3)
            for w in range(24)  # ~6 months of weekends -> full mode would queue dozens of SSE targets
        ]

        def fake_pg(code, slots_arg):
            base = 200000 + sorted(dests).index(code) * 10000
            return {
                (dep.isoformat(), ret.isoformat()): (base + i * 1000, base + i * 1000 + 20000)
                for i, (dep, ret, _, _, _) in enumerate(slots_arg)
            }

        sse_calls: list = []

        def fake_sse(code, dep_i, ret_i, cookie_header=""):
            sse_calls.append((code, dep_i))
            return None  # SSE miss keeps LIVE_PG; we only count targets here

        def run(fast: bool):
            sse_calls.clear()
            with patch.object(self.client, "fetch_city_batch_pg", side_effect=fake_pg),                  patch.object(self.client, "_fetch_session_cookie_header", return_value=""),                  patch.object(self.client, "fetch_live_sse_slot", side_effect=fake_sse):
                t0 = time.monotonic()
                deals = self.client.fetch_all_weekend_deals(
                    dests, slots, self.holiday_fn, ref_date=start, months_ahead=6, fast_mode=fast
                )
                return deals, list(sse_calls), time.monotonic() - t0

        fast_deals, fast_sse, fast_elapsed = run(True)
        self.assertEqual(len(fast_deals), len(dests) * len(slots))  # full PG matrix still returned
        self.assertLessEqual(len(fast_sse), 6)
        self.assertEqual(len({c for c, _ in fast_sse}), len(fast_sse))  # at most 1 SSE per destination
        self.assertTrue(all(dep == start.isoformat() for _, dep in fast_sse))  # cheapest slot per city
        self.assertLess(fast_elapsed, 2.0)

        # Fast entries live in their own namespace: a full (06:30 batch) request must re-collect
        full_deals, full_sse, _ = run(False)
        self.assertGreater(len(full_sse), len(fast_sse))
        self.assertEqual(len(full_deals), len(fast_deals))

        # ...while a later fast request reuses the fresh full-batch entry without any network I/O
        with patch.object(self.client, "_collect_live_deals_uncached", side_effect=AssertionError("must hit cache")):
            reused = self.client.fetch_all_weekend_deals(
                dests, slots, self.holiday_fn, ref_date=start, months_ahead=6, fast_mode=True
            )
        self.assertEqual(len(reused), len(full_deals))

    def test_on_demand_all_refresh_uses_fast_live_and_verifies_hero(self):
        engine = MagicMock()
        engine.destinations = self.engine.destinations
        engine.live_naver = True
        engine.search_deals = MagicMock(return_value=[_mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")])
        engine.ensure_deals_sse_verified = MagicMock(side_effect=lambda deals, **kw: list(deals))
        handler = TravelInteractiveHandler(bot_token="test", engine=engine)
        handler._finish_with_card = MagicMock()
        handler.fx_client = MagicMock()
        handler.fx_client.get_many.return_value = {}
        try:
            t0 = time.monotonic()
            with patch("travel_bot_runner.format_telegram_briefing", return_value="ok"):
                handler._async_execute_and_update("c1", 1, "ALL", "u1", request_seq=1)
            engine.search_deals.assert_called_once()
            kw = engine.search_deals.call_args.kwargs
            deadline = kw.pop("live_deadline")
            self.assertEqual(kw, {"dest_code": None, "months_ahead": 6, "fast_live": True})
            self.assertAlmostEqual(deadline - t0, 15.0, delta=1.0)  # LIVE_SEARCH_BUDGET_SECONDS
            engine.ensure_deals_sse_verified.assert_called()  # ALL hero is SSE-verified too
            # the SAME deadline is shared with the hero SSE re-rank
            self.assertEqual(engine.ensure_deals_sse_verified.call_args.kwargs.get("live_deadline"), deadline)
            handler._finish_with_card.assert_called_once()
        finally:
            handler.shutdown()

    def test_city_cache_isolation_nrt_then_kix_fuk(self):
        calls: list = []
        with patch.object(self.client, "_collect_live_deals_uncached", side_effect=self._fake_collect(calls)):
            nrt = self.client.fetch_all_weekend_deals(self._dests("NRT"), self.slots, self.holiday_fn, ref_date=self.ref)
            kix = self.client.fetch_all_weekend_deals(self._dests("KIX"), self.slots, self.holiday_fn, ref_date=self.ref)
            fuk = self.client.fetch_all_weekend_deals(self._dests("FUK"), self.slots, self.holiday_fn, ref_date=self.ref)
        self.assertEqual({d.destination_code for d in nrt}, {"NRT"})
        self.assertEqual({d.destination_code for d in kix}, {"KIX"})
        self.assertEqual({d.destination_code for d in fuk}, {"FUK"})
        self.assertEqual(calls, [("NRT",), ("KIX",), ("FUK",)])

    def test_superset_cache_slicing_memory_and_disk(self):
        calls: list = []
        with patch.object(self.client, "_collect_live_deals_uncached", side_effect=self._fake_collect(calls)):
            full = self.client.fetch_all_weekend_deals(
                self._dests("NRT", "KIX", "FUK"), self.slots, self.holiday_fn, ref_date=self.ref
            )
            self.assertEqual(len(full), 3)
            kix = self.client.fetch_all_weekend_deals(self._dests("KIX"), self.slots, self.holiday_fn, ref_date=self.ref)
            self.assertEqual([d.destination_code for d in kix], ["KIX"])
            self.assertEqual(len(calls), 1)  # served from memory superset, no network

            # Disk superset (e.g. separate cron process warmed the file): clear memory only
            with self.nl._CACHE_LOCK:
                self.nl._MEM_CACHE.clear()
            fuk = self.client.fetch_all_weekend_deals(self._dests("FUK"), self.slots, self.holiday_fn, ref_date=self.ref)
            self.assertEqual([d.destination_code for d in fuk], ["FUK"])
            self.assertEqual(len(calls), 1)

            # A destination absent from the superset data must NOT be sliced to an empty list
            tpe = self.client.fetch_all_weekend_deals(self._dests("TPE"), self.slots, self.holiday_fn, ref_date=self.ref)
            self.assertEqual([d.destination_code for d in tpe], ["TPE"])
            self.assertEqual(calls[-1], ("TPE",))

    def test_sse_upgrade_syncs_all_cache_keys(self):
        calls: list = []
        dests = self._dests("NRT", "KIX")
        with patch.object(self.client, "_collect_live_deals_uncached", side_effect=self._fake_collect(calls)):
            self.client.fetch_all_weekend_deals(dests, self.slots, self.holiday_fn, ref_date=self.ref)
            self.client.fetch_all_weekend_deals(self._dests("NRT", "KIX", "FUK"), self.slots, self.holiday_fn, ref_date=self.ref)
        sse = {
            "cheapest": {
                "airline": "제주항공", "dep_time": "08:00", "ret_dep_time": "20:00",
                "ret_arr_time": "22:10", "next_day_arrival": False,
                "min_card": 287000, "min_general": 290000,
            },
            "popular": None,
        }
        target = _mk_deal("NRT", "2026-11-20", "2026-11-23", 300000)
        with patch.object(self.client, "fetch_live_sse_slot", return_value=sse), \
             patch.object(self.client, "_fetch_session_cookie_header", return_value=""):
            out = self.client.ensure_deals_sse_verified([target], self.engine.destinations)
        self.assertEqual(out[0].data_source, "LIVE_SSE")
        with self.nl._CACHE_LOCK:
            for key in [("2026-11-20", 6, ("KIX", "NRT")), ("2026-11-20", 6, ("FUK", "KIX", "NRT"))]:
                nrt = [d for d in self.nl._MEM_CACHE[key][1] if d.destination_code == "NRT"][0]
                self.assertEqual(nrt.data_source, "LIVE_SSE", key)
        for disk_key in ["2026-11-20:6:KIX,NRT", "2026-11-20:6:FUK,KIX,NRT"]:
            disk = self.client._load_disk_cache(disk_key, max_age_sec=self.nl.CACHE_TTL_SECONDS)
            nrt = [d for d in disk if d.destination_code == "NRT"][0]
            self.assertEqual(nrt.price_krw, 287000, disk_key)

    def test_refresh_during_inflight_does_not_reuse_or_cache_old_result(self):
        import threading

        dests = self._dests("NRT")
        gate = threading.Event()
        started = threading.Event()
        calls: list = []

        def slow_old(destinations, slots, holiday_fn):
            calls.append("old")
            started.set()
            gate.wait(5)
            return [_mk_deal("NRT", "2026-11-20", "2026-11-23", 111111)]

        def fresh_new(destinations, slots, holiday_fn):
            calls.append("new")
            return [_mk_deal("NRT", "2026-11-20", "2026-11-23", 222222)]

        result_old: list = []
        with patch.object(self.client, "_collect_live_deals_uncached", side_effect=slow_old):
            t = threading.Thread(
                target=lambda: result_old.extend(
                    self.client.fetch_all_weekend_deals(dests, self.slots, self.holiday_fn, ref_date=self.ref)
                )
            )
            t.start()
            self.assertTrue(started.wait(5))
            self.client.invalidate_cache()
            with patch.object(self.client, "_collect_live_deals_uncached", side_effect=fresh_new):
                new = self.client.fetch_all_weekend_deals(dests, self.slots, self.holiday_fn, ref_date=self.ref)
            gate.set()
            t.join(5)

        self.assertEqual(new[0].price_krw, 222222)  # did not join the pre-refresh flight
        self.assertEqual(result_old[0].price_krw, 111111)
        self.assertEqual(calls, ["old", "new"])
        # Old leader finished after invalidate -> must not overwrite the fresh post-refresh cache
        cached = self.client.fetch_all_weekend_deals(dests, self.slots, self.holiday_fn, ref_date=self.ref)
        self.assertEqual(cached[0].price_krw, 222222)

    def _make_handler(self):
        handler = TravelInteractiveHandler(bot_token="dummy_token", engine=FlightEngine(live_naver=False))
        handler.tg = MagicMock()
        self.edits: list = []
        self.loading_edits: list = []
        handler._safe_edit_message = lambda chat_id, message_id, text, reply_markup=None: self.edits.append(text)
        handler._edit_in_place_only = lambda chat_id, message_id, text, reply_markup=None: self.loading_edits.append(text)
        return handler

    def test_sequence_guard_latest_click_wins(self):
        handler = self._make_handler()
        try:
            seq_tokyo = handler._next_request_seq("c1", 7)
            seq_osaka = handler._next_request_seq("c1", 7)
            # Osaka (newer) finishes first, Tokyo (older, slower) finishes later
            handler._async_execute_and_update("c1", 7, "KIX", "u2", request_seq=seq_osaka)
            handler._async_execute_and_update("c1", 7, "NRT", "u1", request_seq=seq_tokyo)
            self.assertEqual(len(self.edits), 1)
            self.assertIn("오사카", self.edits[0])
            # Other messages are independent
            seq_other = handler._next_request_seq("c1", 8)
            handler._async_execute_and_update("c1", 8, "NRT", "u3", request_seq=seq_other)
            self.assertEqual(len(self.edits), 2)
        finally:
            handler.shutdown()

    def test_loading_card_never_overwrites_final_result(self):
        handler = self._make_handler()
        try:
            seq = handler._next_request_seq("c1", 9)
            handler._async_execute_and_update("c1", 9, "FUK", "u1", request_seq=seq)
            # Delayed loading edit of the same request arrives after the final result
            issued = handler._edit_if_latest("c1", 9, seq, "loading", None, is_loading=True)
            self.assertFalse(issued)
            self.assertEqual(self.loading_edits, [])
            self.assertEqual(len(self.edits), 1)
        finally:
            handler.shutdown()

    def test_callback_shows_loading_card_then_result_and_s_increments_seq(self):
        handler = self._make_handler()
        try:
            handler.handle_callback_query("cq1", "c9", 11, "trv:q:FUK", {"id": 901})
            handler.tg.answer_callback.assert_called_once()
            handler.worker_pool.shutdown(wait=True)
            handler.ui_pool.shutdown(wait=True)
            self.assertEqual(len(self.edits), 1)
            self.assertIn("후쿠오카", self.edits[0])
            self.assertLessEqual(len(self.loading_edits), 1)
            if self.loading_edits:
                self.assertIn("실시간 특가 검색 중", self.loading_edits[0])
            self.assertEqual(handler._msg_states[("c9", 11)].generation, 1)
            self.assertEqual(handler._msg_states[("c9", 11)].phase, "DONE")
            self.assertEqual(handler._msg_states[("c9", 11)].active_workers, 0)
            # Blocked click (cooldown / in-progress) must not bump the sequence
            handler.handle_callback_query("cq2", "c9", 11, "trv:q:NRT", {"id": 901})
            self.assertEqual(handler._msg_states[("c9", 11)].generation, 1)
        finally:
            handler.shutdown()

    def test_empty_results_and_exceptions_end_in_error_card(self):
        handler = self._make_handler()
        try:
            handler.engine.search_deals = MagicMock(return_value=[])
            seq = handler._next_request_seq("c1", 21)
            handler._async_execute_and_update("c1", 21, "DAD", "u1", request_seq=seq)
            self.assertIn("특가 조회 실패", self.edits[-1])
            self.assertNotIn("u1", handler.cooldown._in_progress_users)

            handler.engine.search_deals = MagicMock(side_effect=RuntimeError("boom <x>"))
            seq = handler._next_request_seq("c1", 21)
            handler._async_execute_and_update("c1", 21, "DAD", "u1", request_seq=seq)
            self.assertIn("일시적인 오류", self.edits[-1])
            self.assertNotIn("<x>", self.edits[-1])
        finally:
            handler.shutdown()

    def test_hero_sse_rerank_promotes_and_verifies_next_deal(self):
        from dataclasses import replace

        handler = self._make_handler()
        try:
            a = _mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")
            b = _mk_deal("NRT", "2026-12-10", "2026-12-13", 260000, name="도쿄")
            calls: list = []

            def fake_verify(deals):
                d = deals[0]
                calls.append(d.departure_date)
                surged = 420000 if d.departure_date == "2026-12-03" else 262000
                return [replace(d, data_source="LIVE_SSE", price_krw=surged, price_min_krw=surged, airline="제주항공")]

            handler.engine.live_naver = True
            handler.engine.ensure_deals_sse_verified = fake_verify
            from travel_brief.budget_calculator import BudgetCalculator

            recs = BudgetCalculator.rank_recommendations(handler.engine.destinations, [a, b], top_n=3)
            self.assertEqual(recs[0].best_deal.departure_date, "2026-12-03")
            out = handler._verify_hero_with_rerank([a, b], recs)
            self.assertEqual(calls, ["2026-12-03", "2026-12-10"])
            self.assertEqual(out[0].best_deal.departure_date, "2026-12-10")
            self.assertEqual(out[0].best_deal.data_source, "LIVE_SSE")
            self.assertIn("20261210", out[0].naver_flight_url)

            # SSE timeout/empty -> stays LIVE_PG and formatter discloses price-graph source
            calls.clear()
            handler.engine.ensure_deals_sse_verified = lambda deals: list(deals)
            out2 = handler._verify_hero_with_rerank([a, b], recs)
            self.assertEqual(out2[0].best_deal.data_source, "LIVE_PG")
            from travel_bot_runner import format_telegram_briefing

            msg = format_telegram_briefing(out2, engine=handler.engine, target_city="NRT")
            self.assertIn("가격그래프", msg)
            self.assertNotIn("네이버 실시간 관측", msg)
        finally:
            handler.shutdown()

    def test_formatter_modes_skip_heavy_paths(self):
        from datetime import date
        from travel_bot_runner import format_telegram_briefing
        from travel_brief.budget_calculator import BudgetCalculator

        engine = FlightEngine(live_naver=False)
        deals = engine.search_deals(dest_code="KIX", months_ahead=6, ref_date=date(2026, 11, 20))
        recs = BudgetCalculator.rank_recommendations(engine.destinations, deals, top_n=3)
        with patch.object(engine, "get_6month_matrix", side_effect=AssertionError("matrix must be skipped")), \
             patch.object(engine, "ensure_deals_sse_verified", side_effect=AssertionError("SSE must be skipped")):
            single = format_telegram_briefing(recs, engine=engine, target_city="KIX")
            self.assertIn("오사카 주말 특가 나침반", single)
            self.assertIn("추천 최저가 일정 TOP 1", single)
            self.assertNotIn("월별 주말 최저가", single)

            engine.live_naver = True  # ALL on-demand must not run the monthly SSE loop even in live mode
            all_recs = BudgetCalculator.rank_recommendations(
                engine.destinations, FlightEngine(live_naver=False).search_deals(months_ahead=6), top_n=3
            )
            with patch.object(engine, "search_deals", wraps=engine.search_deals) as spy_search:
                all_msg = format_telegram_briefing(all_recs, engine=engine, target_city="ALL")
            # Monthly picks come from the caller-warmed cache key (ref_date=None), not get_6month_matrix
            spy_search.assert_called_once_with(months_ahead=6, fast_live=True)
            self.assertIn("주말 해외여행 6개월 특가 나침반", all_msg.split("\n")[0])  # not single-city header
        for msg in (single, all_msg):
            import re

            self.assertLessEqual(len(msg), 3500)
            self.assertLessEqual(len(re.sub(r"<[^>]+>", "", msg)), 1800)


class TestHonestPriceSourceDisclosure(unittest.TestCase):
    """Header/card must name the real price source (SSE vs price-graph) and disclose STALE cache fallbacks."""

    def setUp(self):
        self.engine = FlightEngine(live_naver=False)

    def _recs(self, source: str, freshness: str = "FRESH"):
        import dataclasses
        from datetime import date
        from travel_brief.budget_calculator import BudgetCalculator

        deals = self.engine.search_deals(months_ahead=6, ref_date=date(2026, 11, 20))
        recs = BudgetCalculator.rank_recommendations(self.engine.destinations, deals, top_n=3)
        self.assertTrue(recs)
        return [
            dataclasses.replace(r, best_deal=dataclasses.replace(r.best_deal, data_source=source, freshness=freshness))
            for r in recs
        ]

    def _fmt(self, recs, target):
        from travel_bot_runner import format_telegram_briefing

        return format_telegram_briefing(recs, engine=self.engine, target_city=target)

    def test_multi_city_pg_only_header_names_price_graph(self):
        recs = self._recs("LIVE_PG")
        for target in ("ALL", None):
            msg = self._fmt(recs, target)
            title = msg.split("\n")[0]
            self.assertIn("네이버 가격그래프", title)
            self.assertNotIn("네이버 실시간 관측", msg)
            self.assertIn("네이버 가격그래프 최근값", msg)
            self.assertNotIn("⏳", msg)

    def test_multi_city_sse_header_keeps_live_observation(self):
        msg = self._fmt(self._recs("LIVE_SSE"), "ALL")
        self.assertIn("네이버 실시간 관측", msg.split("\n")[0])
        self.assertNotIn("⏳", msg.split("\n")[0])

    def test_stale_deals_disclosed_on_header_and_cards(self):
        recs = self._recs("LIVE_PG", freshness="STALE")
        msg = self._fmt(recs, "ALL")
        title = msg.split("\n")[0]
        self.assertIn("네이버 가격그래프 · ⏳ 캐시", title)
        self.assertIn("최근 가격그래프 · ⏳ 직전 캐시", msg)

        sse_msg = self._fmt(self._recs("LIVE_SSE", freshness="STALE"), "ALL")
        self.assertIn("네이버 실시간 관측 · ⏳ 캐시", sse_msg.split("\n")[0])
        self.assertIn("⏳ 직전 캐시)", sse_msg)

    def test_single_city_stale_header(self):
        recs = self._recs("LIVE_PG", freshness="STALE")
        code = recs[0].destination.code
        msg = self._fmt(recs, code)
        self.assertIn("(네이버 가격그래프 · ⏳ 캐시)", msg.split("\n")[0])
        self.assertIn("⏳ 직전 캐시", msg)


# ----------------------------------------------------------------------
# v2.3 integration: CityCatalog / scope cache / FX / TG-01 / Zero-Stuck / routing
# ----------------------------------------------------------------------
class _FakeResp:
    def __init__(self, payload):
        self._b = payload if isinstance(payload, bytes) else __import__("json").dumps(payload).encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fx_opener(routes: dict, calls: list | None = None):
    """routes: {(CUR, "spot"|"chart"): payload | Exception}"""

    def opener(req, timeout=None):
        url = req.full_url
        kind = "spot" if "productDetail" in url else "chart"
        cur = url.split("FX_", 1)[1][:3]
        if calls is not None:
            calls.append((cur, kind, timeout))
        val = routes.get((cur, kind))
        if val is None:
            raise AssertionError(f"unexpected FX url {url}")
        if isinstance(val, BaseException):
            raise val
        return _FakeResp(val)

    return opener


def _spot(close, full_name, ratio="-0.49"):
    return {"result": {"closePrice": close, "fluctuationsRatio": ratio, "fullName": full_name,
                       "localTradedAt": "2026-11-11T10:00:00+09:00"}}


def _chart(*closes):
    return {"result": {"priceInfos": [{"localDate": f"2026-0{8 + i % 2}-01", "closePrice": c} for i, c in enumerate(closes)]}}


FX_ROUTES_OK = {
    ("JPY", "spot"): _spot("912.34", "일본 JPY 100"),
    ("JPY", "chart"): _chart(940.0, 930.0, 950.0),  # avg 940 -> -2.94% GREEN
    ("VND", "spot"): _spot("5.42", "베트남 VND 100"),
    ("VND", "chart"): _chart(5.40, 5.44),  # avg 5.42 -> 0% YELLOW
    ("IDR", "spot"): _spot("8.70", "인도네시아 IDR 100"),
    ("IDR", "chart"): _chart(8.50),  # +2.35% ORANGE
    ("USD", "spot"): _spot("1,339.40", None),
    ("USD", "chart"): _chart(1339.40),
}


def _make_manager():
    import tempfile
    from market_brief.multi_bot_manager import DynamicBotManager, SubscriptionEngine, MultiBotInteractionRouter
    from market_brief.storage.db import MarketBriefDatabase

    tmp = tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False)
    tmp.close()
    db = MarketBriefDatabase(db_path=tmp.name)
    sub_engine = SubscriptionEngine(db)
    return DynamicBotManager(sub_engine, MultiBotInteractionRouter(sub_engine))


class TestTravelV23Integration(unittest.TestCase):
    def setUp(self):
        import tempfile
        import travel_brief.naver_live as nl

        self.nl = nl
        with nl._CACHE_LOCK:
            nl._MEM_CACHE.clear()
            nl._IN_FLIGHT.clear()
            nl._FAIL_CACHE.clear()
            nl._STALE_BACKUP.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.client = nl.NaverFlightLiveClient(cache_path=Path(self._tmp.name) / "live_cache.json")
        self.engine = FlightEngine(live_naver=False)
        self.handlers: list = []

    def tearDown(self):
        for h in self.handlers:
            h.shutdown()
        with self.nl._CACHE_LOCK:
            self.nl._MEM_CACHE.clear()
            self.nl._IN_FLIGHT.clear()
            self.nl._FAIL_CACHE.clear()
            self.nl._STALE_BACKUP.clear()
        self._tmp.cleanup()

    def _handler(self, engine=None, capture=True):
        h = TravelInteractiveHandler(bot_token="dummy_token", engine=engine or self.engine)
        h.tg = MagicMock()
        h.tg.send_text.return_value = "501"
        self.handlers.append(h)
        self.edits: list = []
        self.loading_edits: list = []
        if capture:
            h._safe_edit_message = lambda chat_id, message_id, text, reply_markup=None: self.edits.append((message_id, text))
            h._edit_in_place_only = lambda chat_id, message_id, text, reply_markup=None: self.loading_edits.append((message_id, text))
        return h

    def _catalog(self):
        from travel_brief.city_catalog import CityCatalog

        return CityCatalog(self.engine.destinations)

    # 1. NFKC / whitespace / punctuation / case normalization
    def test_01_catalog_normalization(self):
        cat = self._catalog()
        for q in ("ＣＴＳ", "cts", " 삿  포로 ", "삿​포로", "SAPPORO", "Sap-poro", "(삿포로)", "삿포로 여행"):
            self.assertEqual(cat.resolve(q).code, "CTS", q)
        for q in ("호찌민", "호치민", "Ho Chi Minh", "ho.chi.minh", "사이공"):
            self.assertEqual(cat.resolve(q).code, "SGN", q)
        self.assertEqual(cat.resolve("나뜨랑").code, "CXR")
        self.assertEqual(cat.resolve("TYO").code, "NRT")
        self.assertEqual(cat.resolve("오사카").metadata_quality, "CURATED")

    # 2. 삿포로 / 신치토세 / CTS -> CTS
    def test_02_sapporo_aliases_resolve_to_cts(self):
        cat = self._catalog()
        for q in ("삿포로", "신치토세", "CTS"):
            res = cat.resolve(q)
            self.assertEqual(res.code, "CTS")
            self.assertEqual(res.metadata_quality, "FALLBACK")
            self.assertIn("삿포로", res.display_name)
        self.assertGreaterEqual(len(cat.fallback_codes), 25)
        for code in ("OKA", "NGO", "MYJ", "CEB", "KLO", "HAN", "SGN", "BKI", "PQC", "CNX", "HNL", "SPN",
                     "HKG", "MFM", "KHH", "TAO", "PVG", "PEK", "CDG", "LHR", "FCO", "SYD"):
            self.assertTrue(cat.is_known_code(code), code)

    # 3. Unregistered 3-letter codes are rejected
    def test_03_unknown_iata_rejected(self):
        cat = self._catalog()
        # LAX is a catalog city since the 8-region expansion; LGA / ORY stay unregistered
        for q in ("XYZ", "abc", "QQQ", "LGA", "ORY"):
            self.assertIsNone(cat.resolve(q), q)
        self.assertEqual(cat.resolve("LAX").code, "LAX")
        h = self._handler()
        self.assertIsNone(h.normalize_filter("XYZ"))
        h.worker_pool.submit = MagicMock()
        h.handle_callback_query("cq", "c1", 3, "trv:q:XYZ", {"id": 7})
        h.worker_pool.submit.assert_not_called()
        self.assertIn("지원하지 않는", h.tg.answer_callback.call_args[1]["text"])
        self.assertEqual(h.build_inline_keyboard("XYZ")["inline_keyboard"][0][0]["callback_data"], "trv:r:ALL")

    # 4. Custom city never leaks into ALL results / engine / cache keys
    def test_04_custom_city_isolated_from_all(self):
        from datetime import date

        cat = self._catalog()
        custom = cat.custom_destinations_for("CTS")
        offline_cts = self.engine.search_deals(dest_code="CTS", custom_destinations=custom, ref_date=date(2026, 11, 20))
        self.assertTrue(offline_cts)
        self.assertEqual({d.destination_code for d in offline_cts}, {"CTS"})
        self.assertNotIn("CTS", self.engine.destinations)
        self.assertEqual(self.engine.search_deals(dest_code="CTS", ref_date=date(2026, 11, 20)), [])
        offline_all = self.engine.search_deals(custom_destinations=custom, ref_date=date(2026, 11, 20))
        self.assertNotIn("CTS", {d.destination_code for d in offline_all})

        live = FlightEngine(live_naver=True)
        live._live_client = self.client
        calls: list = []

        def fake_collect(destinations, slots, holiday_fn, fast_mode=False):
            calls.append(tuple(sorted(destinations)))
            return [_mk_deal(c, "2026-11-26", "2026-11-29", 300000) for c in sorted(destinations)]

        with patch.object(self.client, "_collect_live_deals_uncached", side_effect=fake_collect):
            cts = live.search_deals(dest_code="CTS", custom_destinations=custom, ref_date=date(2026, 11, 20), fast_live=True)
            all_deals = live.search_deals(ref_date=date(2026, 11, 20), fast_live=True)
        self.assertEqual({d.destination_code for d in cts}, {"CTS"})
        self.assertNotIn("CTS", {d.destination_code for d in all_deals})
        self.assertEqual(calls[0], ("CTS",))
        self.assertNotIn("CTS", calls[1])
        with self.nl._CACHE_LOCK:
            for key in self.nl._MEM_CACHE:
                self.assertFalse("CTS" in key[2] and len(key[2]) > 1, key)
        self.assertNotIn("CTS", live.destinations)

    # 5. trv:r:CTS cooldown + scope-only cache invalidation
    def test_05_refresh_scope_cooldown_and_invalidation(self):
        engine = FlightEngine(live_naver=False)
        engine._live_client = self.client
        curated = tuple(sorted(engine.destinations))
        all_key = ("2026-11-20", 6, curated)
        cts_key = ("2026-11-20#fast", 6, ("CTS",))
        all_deals = [_mk_deal(c, "2026-11-26", "2026-11-29", 300000) for c in curated]
        cts_deals = [_mk_deal("CTS", "2026-11-26", "2026-11-29", 410000)]
        with self.nl._CACHE_LOCK:
            self.nl._MEM_CACHE[all_key] = (time.time(), all_deals)
            self.nl._MEM_CACHE[cts_key] = (time.time(), cts_deals)
        self.client._save_disk_cache(self.nl._disk_key_for(all_key), all_deals)
        self.client._save_disk_cache(self.nl._disk_key_for(cts_key), cts_deals)

        h = self._handler(engine=engine)
        h._async_execute_and_update = MagicMock()
        h.handle_callback_query("cq1", "c1", 5, "trv:r:CTS", {"id": 1001})
        with self.nl._CACHE_LOCK:
            self.assertIn(all_key, self.nl._MEM_CACHE)  # ALL untouched
            self.assertNotIn(cts_key, self.nl._MEM_CACHE)
            self.assertIn(cts_key, self.nl._STALE_BACKUP)
        ttl = self.nl.CACHE_TTL_SECONDS
        self.assertIsNotNone(self.client._load_disk_cache(self.nl._disk_key_for(all_key), max_age_sec=ttl))
        self.assertIsNone(self.client._load_disk_cache(self.nl._disk_key_for(cts_key), max_age_sec=ttl))
        self.assertIsNotNone(self.client._load_disk_cache(
            self.nl._disk_key_for(cts_key), max_age_sec=self.nl.STALE_FALLBACK_SECONDS, allow_backup=True))
        # Refresh button keeps its scope
        self.assertEqual(h.build_inline_keyboard("CTS")["inline_keyboard"][0][0]["callback_data"], "trv:r:CTS")

        # Per-scope cooldown: another user's CTS refresh is throttled, ALL refresh is not
        h.handle_callback_query("cq2", "c2", 6, "trv:r:CTS", {"id": 1002})
        self.assertIn("CTS 새로고침은", h.tg.answer_callback.call_args[1]["text"])
        with self.nl._CACHE_LOCK:
            self.nl._MEM_CACHE[cts_key] = (time.time(), cts_deals)
        h.handle_callback_query("cq3", "c3", 7, "trv:r:ALL", {"id": 1003})
        self.assertIn("조회 중", h.tg.answer_callback.call_args[1]["text"])
        with self.nl._CACHE_LOCK:
            self.assertNotIn(all_key, self.nl._MEM_CACHE)
            self.assertIn(cts_key, self.nl._MEM_CACHE)  # ALL refresh never touches custom scope

    # 6. Every callback_data <= 64 UTF-8 bytes
    def test_06_all_callbacks_within_64_bytes(self):
        h = self._handler()
        cat = h.catalog
        boards = [h.build_inline_keyboard("ALL"), h.build_onboarding_keyboard()]
        for code in sorted(cat.curated_codes | cat.fallback_codes):
            boards.append(h.build_inline_keyboard(code))
            boards.append(h.build_selected_target_keyboard(code))
        seen_guide = False
        for kb in boards:
            for row in kb["inline_keyboard"]:
                for btn in row:
                    cb = btn.get("callback_data")
                    if cb:
                        self.assertLessEqual(len(cb.encode("utf-8")), 64, cb)
                        self.assertTrue(cb.startswith("trv:"))
                        seen_guide = seen_guide or cb == "trv:c:guide"
        self.assertTrue(seen_guide)
        self.assertEqual(h.build_inline_keyboard("ALL")["inline_keyboard"][-2][0]["callback_data"], "trv:c:guide")

    # 7. JPY/VND/IDR are 100-unit quotes, others 1-unit
    def test_07_fx_hundred_unit_parsing(self):
        from travel_brief.fx_client import FXClient, parse_spot_payload, quote_unit_for

        self.assertEqual(parse_spot_payload("USD", _spot("1,339.40", None))["spot"], 1339.40)
        client = FXClient(opener=_fx_opener(FX_ROUTES_OK))
        out = client.get_many(["JPY", "VND", "IDR"])
        self.assertEqual({c: q.quote_unit for c, q in out.items()}, {"JPY": 100, "VND": 100, "IDR": 100})
        self.assertAlmostEqual(out["JPY"].spot, 912.34)
        self.assertAlmostEqual(out["VND"].per_10k_krw, 542.0)
        self.assertEqual(out["JPY"].full_name, "일본 JPY 100")
        usd = FXClient(opener=_fx_opener(FX_ROUTES_OK)).get("USD")
        self.assertEqual(usd.quote_unit, 1)
        self.assertEqual(quote_unit_for("THB"), 1)
        self.assertIsNone(usd.per_10k_krw)

    # 8. 3M average + signal boundaries (same quote unit)
    def test_08_fx_average_and_signal_boundaries(self):
        from travel_brief.fx_client import FXClient, build_quote, classify_signal, parse_chart_average

        self.assertEqual(classify_signal(-1.5), "GREEN")
        self.assertEqual(classify_signal(-1.4999), "GREEN")  # rounds to -1.50
        self.assertEqual(classify_signal(-1.49), "YELLOW")
        self.assertEqual(classify_signal(1.49), "YELLOW")
        self.assertEqual(classify_signal(1.5), "ORANGE")
        self.assertEqual(build_quote("JPY", {"spot": 98.5}, 100.0).signal, "GREEN")
        self.assertEqual(build_quote("JPY", {"spot": 101.5}, 100.0).signal, "ORANGE")
        self.assertEqual(build_quote("JPY", {"spot": 100.0}, 100.0).signal, "YELLOW")
        self.assertAlmostEqual(parse_chart_average(_chart(940.0, 930.0, 950.0)), 940.0)
        out = FXClient(opener=_fx_opener(FX_ROUTES_OK)).get_many(["JPY", "VND", "IDR"])
        self.assertAlmostEqual(out["JPY"].avg_3m, 940.0)
        self.assertEqual(out["JPY"].diff_vs_3m_pct, round((912.34 / 940.0 - 1) * 100, 2))
        self.assertEqual([out[c].signal for c in ("JPY", "VND", "IDR")], ["GREEN", "YELLOW", "ORANGE"])

    # 9. Timeout / malformed / partial failure + TTL cache + 3-currency parallel cap
    def test_09_fx_failures_and_cache(self):
        from travel_brief.fx_client import FXClient

        routes = dict(FX_ROUTES_OK)
        routes[("VND", "spot")] = TimeoutError("timed out")
        routes[("THB", "spot")] = b"<html>not json"
        routes[("IDR", "chart")] = {"result": {"priceInfos": "broken"}}
        calls: list = []
        client = FXClient(opener=_fx_opener(routes, calls))
        out = client.get_many(["JPY", "VND", "THB"])
        self.assertEqual(set(out), {"JPY"})
        self.assertTrue(all(t == 2.0 for _, _, t in calls))
        partial = client.get_many(["IDR"])["IDR"]  # chart malformed -> spot only, no signal
        self.assertIsNone(partial.signal)
        self.assertAlmostEqual(partial.spot, 8.70)
        n = len(calls)
        client.get_many(["JPY", "IDR"])
        self.assertEqual(len(calls), n)  # TTL hit
        self.assertEqual(len(client.get_many(["JPY", "KRW", "IDR", "USD", "VND"])), 3)  # <= 3 currencies
        self.assertEqual(FXClient(opener=_fx_opener({})).get_many(["JPY"]), {})  # total failure -> empty

    # 10. FX unavailable -> briefing renders normally
    def test_10_briefing_without_fx(self):
        from travel_bot_runner import fits_tg01, format_telegram_briefing
        from travel_brief.fx_client import FXClient

        h = self._handler()
        h.fx_enabled = True
        h.fx_client = FXClient(opener=_fx_opener({}))
        seq = h._next_request_seq("c1", 30)
        h._async_execute_and_update("c1", 30, "FUK", "u1", request_seq=seq)
        self.assertEqual(len(self.edits), 1)
        self.assertIn("후쿠오카 주말 특가 나침반", self.edits[0][1])
        self.assertNotIn("환율", self.edits[0][1])

        h.fx_client = MagicMock()
        h.fx_client.get_many.side_effect = RuntimeError("fx down")
        seq = h._next_request_seq("c1", 30)
        h._async_execute_and_update("c1", 30, "FUK", "u1", request_seq=seq)
        self.assertIn("후쿠오카 주말 특가 나침반", self.edits[-1][1])

        recs = self._recs("FUK")
        for fx in (None, {}):
            msg = format_telegram_briefing(recs, engine=self.engine, target_city="FUK", fx_map=fx)
            self.assertTrue(fits_tg01(msg))
            self.assertNotIn("💱", msg)

        h.fx_client = FXClient(opener=_fx_opener(FX_ROUTES_OK))
        seq = h._next_request_seq("c1", 30)
        h._async_execute_and_update("c1", 30, "FUK", "u1", request_seq=seq)
        self.assertIn("100엔 = 912.3원", self.edits[-1][1])
        self.assertIn("🟢 환율 꿀구간", self.edits[-1][1])

    def _recs(self, code, **deal_kwargs):
        from datetime import date
        from travel_brief.budget_calculator import BudgetCalculator

        deals = self.engine.search_deals(dest_code=code, months_ahead=6, ref_date=date(2026, 11, 20))
        return BudgetCalculator.rank_recommendations(self.engine.destinations, deals, top_n=3)

    def _live_rec(self, code, price, baseline):
        from travel_brief.budget_calculator import BudgetCalculator

        deal = _mk_deal(code, "2026-12-03", "2026-12-06", price, source="LIVE_SSE")
        deal.baseline_krw = baseline
        meta = self.engine.destinations.get(code) or self._catalog().get(code).meta
        return BudgetCalculator.evaluate_deal(meta, deal)

    # 11. Savings < 30,000원 are not displayed
    def test_11_savings_threshold(self):
        from travel_bot_runner import build_motivation_parts, format_telegram_briefing

        below = self._live_rec("NRT", 351000, 380000)  # 29,000
        exact = self._live_rec("NRT", 350000, 380000)  # 30,000
        self.assertFalse(any("💸" in p for p in build_motivation_parts(below.destination, below.best_deal)))
        self.assertTrue(any("💸" in p for p in build_motivation_parts(exact.destination, exact.best_deal)))
        self.assertNotIn("💸", format_telegram_briefing([below], engine=self.engine, target_city="NRT"))
        self.assertIn("💸 평소 시세보다 약 3만 원 저렴", format_telegram_briefing([exact], engine=self.engine, target_city="NRT"))
        # Offline estimates never claim savings (DATA-01)
        off = self._recs("NRT")[0]
        self.assertFalse(any("💸" in p for p in build_motivation_parts(off.destination, off.best_deal)))

    # 12. Short-haul (<= 2.5h) motivation
    def test_12_short_haul_motivation(self):
        from travel_bot_runner import build_motivation_parts

        fuk = self._live_rec("FUK", 250000, 260000)
        dad = self._live_rec("DAD", 380000, 400000)
        tpe = self._live_rec("TPE", 330000, 340000)  # exactly 2.5h
        self.assertTrue(any("단거리" in p for p in build_motivation_parts(fuk.destination, fuk.best_deal)))
        self.assertTrue(any("단거리" in p for p in build_motivation_parts(tpe.destination, tpe.best_deal)))
        self.assertFalse(any("단거리" in p for p in build_motivation_parts(dad.destination, dad.best_deal)))

    # 13. CURATED vs FALLBACK hook / honesty
    def test_13_curated_vs_fallback_hooks(self):
        from travel_bot_runner import build_motivation_parts, format_telegram_briefing

        fuk = self._live_rec("FUK", 200000, 260000)
        self.assertTrue(fuk.destination.experience_hook)
        self.assertTrue(any("🎯" in p for p in build_motivation_parts(fuk.destination, fuk.best_deal)))
        cts = self._live_rec("CTS", 200000, 380000)
        self.assertEqual(cts.destination.metadata_quality, "FALLBACK")
        parts = build_motivation_parts(cts.destination, cts.best_deal)
        self.assertFalse(any("🎯" in p or "💸" in p for p in parts))
        msg = format_telegram_briefing([cts], engine=self.engine, target_city="CTS")
        for needle in ("삿포로 주말 특가 나침반", "입국 조건 확인 필요", "실시간 요금·재고 확인 필요", "시내 3성급 호텔 기준", "기본 메타 기준"):
            self.assertIn(needle, msg)
        meta = cts.destination
        self.assertEqual((meta.best_months, meta.caution_months, meta.caution_note), ([], [], "계절 정보 확인 필요"))
        self.assertTrue(meta.flight_baseline_krw > 0 and meta.hotel_night_avg_krw > 0 and meta.daily_meal_transit_krw > 0)

    # 13b. Theme-aware hotel query/label + honest 1실·2인 disclosure (Naver URL uses rooms=1&adults=2)
    def test_13b_theme_aware_hotel_query_and_label(self):
        import urllib.parse
        from dataclasses import replace
        from travel_bot_runner import format_telegram_briefing
        from travel_brief.budget_calculator import resolve_hotel_style_label

        pqc = self._live_rec("PQC", 300000, 420000)
        prg = self._live_rec("PRG", 900000, 1200000)
        self.assertEqual(pqc.destination.theme, "resort")
        self.assertEqual(prg.destination.theme, "city")
        self.assertIn("destination=" + urllib.parse.quote("푸꾸옥 리조트") + "&", pqc.hotel_search_url)
        self.assertIn("destination=" + urllib.parse.quote("프라하 호텔") + "&", prg.hotel_search_url)
        for rec in (pqc, prg):
            self.assertIn("rooms=1&adults=2", rec.hotel_search_url)

        self.assertEqual(resolve_hotel_style_label(pqc.destination), "해변·리조트형 참고")
        self.assertEqual(resolve_hotel_style_label(prg.destination), "시내·역세권 실속형 (3성 기준)")
        # RESORT preference never relabels a pure city; customized segments are kept otherwise.
        self.assertEqual(resolve_hotel_style_label(prg.destination, "RESORT"), "시내·역세권 실속형 (3성 기준)")
        both = replace(prg.destination, theme="both", hotel_budget_segment="료칸 포함 온천형")
        self.assertEqual(resolve_hotel_style_label(both, "RESORT"), "해변·리조트형 참고")
        self.assertEqual(resolve_hotel_style_label(both), "료칸 포함 온천형")

        msg = format_telegram_briefing([pqc], engine=self.engine, target_city="PQC")
        self.assertIn("숙소 예산: <b>해변·리조트형 참고</b>", msg)
        self.assertIn("(1실·2인 기준)", msg)
        self.assertEqual(msg.count("[🏨 숙소 실시간 요금]"), 1)

        # Curated cities keep the curated hotel-name query.
        fuk = self._live_rec("FUK", 200000, 260000)
        clean = fuk.destination.recommended_hotel_name.split("(")[0].strip()
        self.assertTrue(clean)
        self.assertNotIn(urllib.parse.quote("후쿠오카 호텔") + "&", fuk.hotel_search_url)

    def _worst_case_recs(self, url_len=600):
        from dataclasses import replace
        from travel_brief.budget_calculator import BudgetCalculator

        recs = []
        for i, code in enumerate(("FUK", "NRT", "KIX")):
            meta = replace(
                self.engine.destinations[code],
                name=f"<b>도시&'\"{i}" * 30,
                recommended_hotel_name="그랜드<호텔>&리조트" * 40,
                recommended_hotel_grade="5성<급>&" * 20,
                tips="팁<>&설명" * 60,
                visa_info="비자<>&규정" * 40,
                experience_hook="체험<>&" * 50,
                hotel_budget_segment="세그먼트" * 10,
            )
            deal = _mk_deal(code, "2026-12-03", "2026-12-06", 250000 + i, source="LIVE_SSE")
            deal.airline = "항공<사>&" * 20
            deal.popular_fare_krw = 400000
            deal.popular_airline = "인기<항공>" * 10
            deal.is_peak_holiday = True
            deal.holiday_name = "연휴<>&" * 30
            rec = BudgetCalculator.evaluate_deal(meta, deal)
            rec.naver_flight_url = "https://m-flight.naver.com/x?" + "a=1&" * (url_len // 4)
            rec.hotel_search_url = "https://m-hotel.naver.com/x?" + "b=2&" * (url_len // 4)
            recs.append(rec)
        return recs

    # 14. Worst-case HTML <= 3500 & visible <= 1800 with escaping
    def test_14_tg01_worst_case_limits(self):
        import re
        from travel_bot_runner import fits_tg01, format_telegram_briefing, visible_text_len
        from travel_brief.fx_client import FXClient

        fx = FXClient(opener=_fx_opener(FX_ROUTES_OK)).get_many(["JPY", "VND", "IDR"])
        for url_len in (100, 600, 6000):
            recs = self._worst_case_recs(url_len)
            for target in (None, "ALL", "FUK"):
                msg = format_telegram_briefing(recs, engine=self.engine, target_city=target, fx_map=fx)
                self.assertLessEqual(len(msg), 3500, (url_len, target))
                self.assertLessEqual(visible_text_len(msg), 1800, (url_len, target))
                self.assertTrue(fits_tg01(msg))
                tags = set(re.findall(r"</?([a-zA-Z]+)", msg))
                self.assertTrue(tags <= {"b", "i", "a", "code"}, tags)
                self.assertNotIn("<호텔>", msg)
                self.assertNotIn("<b>도시", msg)

    # 15. Compact formatter preserves TOP 3 (city · price · schedule · flight link)
    def test_15_compact_preserves_top3(self):
        import re
        from travel_bot_runner import format_telegram_briefing

        # Realistic Naver deep-link length (~200 chars); absurd URLs are covered by test_14's hard cap.
        msg = format_telegram_briefing(self._worst_case_recs(200), engine=self.engine, target_city="ALL")
        visible = re.sub(r"<[^>]+>", "", msg)
        for i in (1, 2, 3):
            self.assertIn(f"\n{i}. ", visible)
        for code in ("FUK", "NRT", "KIX"):
            self.assertIn(f"({code})", visible)
        self.assertEqual(msg.count("[✈️ 항공권 최저가]"), 3)
        self.assertEqual(msg.count("2026-12-03(목)"), 3)
        self.assertGreaterEqual(msg.count("250,00"), 3)

    # 16. BudgetCalculator & hotel total invariants (also for FALLBACK meta)
    def test_16_budget_invariants(self):
        from travel_brief.models import BudgetBreakdown

        cat = self._catalog()
        for meta in (self.engine.destinations["FUK"], cat.get("CTS").meta, cat.get("CDG").meta):
            for mult in (1.0, 1.30):
                b = BudgetBreakdown.calculate(meta, 412345, nights=3, hotel_multiplier=mult)
                self.assertEqual(b.days, 4)
                self.assertEqual(b.hotel_night_krw * b.nights, b.hotel_total_krw)
                self.assertEqual(b.meal_transit_total_krw, meta.daily_meal_transit_krw * 4)
                self.assertEqual(b.total_per_person_krw, 412345 + b.hotel_total_krw + b.meal_transit_total_krw)
                self.assertEqual(b.estimated_for_two_krw, 412345 * 2 + b.hotel_total_krw + b.meal_transit_total_krw * 2)
                if mult == 1.0:
                    self.assertEqual(b.hotel_total_krw, meta.hotel_night_avg_krw * 3)

    def _http_error(self, code, desc):
        import io
        import urllib.error

        return urllib.error.HTTPError(
            "https://api.telegram.org/x", code, desc, {}, io.BytesIO(('{"description": "%s"}' % desc).encode())
        )

    # 17. editMessageText 400 / timeout -> HTML send fallback
    def test_17_edit_failure_falls_back_to_html_send(self):
        h = self._handler(capture=False)
        for err in (self._http_error(400, "Bad Request: can't parse entities"), TimeoutError("timed out")):
            h.tg.reset_mock()
            h.tg.send_text.return_value = "900"
            with patch("travel_brief.interactive.urllib.request.urlopen", side_effect=err):
                ok = h._safe_edit_message("c1", 44, "<b>결과</b>", {"inline_keyboard": []})
            self.assertTrue(ok)
            h.tg.send_text.assert_called_once()
            self.assertEqual(h.tg.send_text.call_args[1]["parse_mode"], "HTML")
        # "not modified" is success without any send
        h.tg.reset_mock()
        with patch("travel_brief.interactive.urllib.request.urlopen",
                   side_effect=self._http_error(400, "Bad Request: message is not modified")):
            self.assertTrue(h._safe_edit_message("c1", 44, "x"))
        h.tg.send_text.assert_not_called()
        # Loading cards never send new messages
        with patch("travel_brief.interactive.urllib.request.urlopen", side_effect=TimeoutError("t")):
            self.assertFalse(h._edit_in_place_only("c1", 44, "loading"))
        h.tg.send_text.assert_not_called()

    # 18. HTML send fallback failure -> plain-text fallback
    def test_18_html_send_failure_falls_back_to_plain(self):
        h = self._handler(capture=False)
        h.tg.send_text.side_effect = [RuntimeError("Telegram HTTP 400 (sendMessage): can't parse"), "901"]
        with patch("travel_brief.interactive.urllib.request.urlopen", side_effect=self._http_error(400, "Bad Request")):
            ok = h._safe_edit_message("c1", 45, "<b>요금 &amp; 일정</b>")
        self.assertTrue(ok)
        second = h.tg.send_text.call_args_list[1]
        self.assertEqual(second[1]["parse_mode"], "")
        self.assertEqual(second[0][1], "요금 & 일정")
        h.tg.send_text.side_effect = RuntimeError("down")
        with patch("travel_brief.interactive.urllib.request.urlopen", side_effect=TimeoutError("t")):
            self.assertFalse(h._safe_edit_message("c1", 45, "<b>x</b>"))

    def _wait_for(self, cond, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.02)
        return cond()

    # 19. Worker submit failure -> immediate error card; watchdog -> timeout card (latest generation only)
    def test_19_submit_failure_and_watchdog(self):
        import concurrent.futures

        h = self._handler()
        h.worker_pool.submit = MagicMock(side_effect=RuntimeError("pool down"))
        h.handle_callback_query("cq1", "c1", 50, "trv:q:FUK", {"id": 2001})
        self.assertTrue(any("특가 조회 실패" in t and "시작하지 못했습니다" in t for _, t in self.edits))
        st = h._msg_states[("c1", 50)]
        self.assertEqual((st.active_workers, st.phase, st.watchdog), (0, "DONE", None))
        self.assertNotIn("2001", h.cooldown._in_progress_users)

        h2 = self._handler()
        h2.watchdog_seconds = 0.15
        h2.worker_pool.submit = MagicMock(return_value=concurrent.futures.Future())  # never completes
        h2.handle_callback_query("cq2", "c2", 60, "trv:q:FUK", {"id": 2002})
        h2.handle_callback_query("cq3", "c2", 60, "trv:q:NRT", {"id": 2003})  # newer generation
        self.assertTrue(self._wait_for(lambda: any("조회 시간 초과" in t for _, t in self.edits)))
        time.sleep(0.3)
        timeouts = [t for _, t in self.edits if "조회 시간 초과" in t]
        self.assertEqual(len(timeouts), 1)
        self.assertIn("도쿄", timeouts[0])
        self.assertEqual(h2._msg_states[("c2", 60)].phase, "TIMEOUT")
        self.assertNotIn("2003", h2.cooldown._in_progress_users)

    # 20. Messages with active workers are never LRU-evicted
    def test_20_active_worker_not_evicted(self):
        h = self._handler()
        h.max_tracked_messages = 2
        h._next_request_seq("c", 1)
        lock_a = h._get_msg_lock("c", 1)
        h._worker_enter(("c", 1))
        for mid in (2, 3, 4):
            h._next_request_seq("c", mid)
        self.assertIn(("c", 1), h._msg_states)
        self.assertNotIn(("c", 2), h._msg_states)
        self.assertIs(h._get_msg_lock("c", 1), lock_a)
        h._worker_exit(("c", 1))
        h._next_request_seq("c", 5)
        self.assertNotIn(("c", 1), h._msg_states)
        self.assertLessEqual(len(h._msg_states), 2)

    # 21. Older generation never overwrites a newer result
    def test_21_older_generation_cannot_overwrite(self):
        from travel_brief.interactive import MessageState

        self.assertEqual(
            set(MessageState.__dataclass_fields__) >= {"generation", "phase", "lock", "active_workers", "deadline"}, True
        )
        h = self._handler()
        old = h._next_request_seq("c1", 70)
        new = h._next_request_seq("c1", 70)
        self.assertTrue(h._edit_if_latest("c1", 70, new, "NEW"))
        self.assertFalse(h._edit_if_latest("c1", 70, old, "OLD"))
        self.assertFalse(h._edit_if_latest("c1", 70, new, "LOADING", is_loading=True))
        self.assertEqual([t for _, t in self.edits], ["NEW"])
        self.assertGreater(h._msg_states[("c1", 70)].deadline, time.monotonic())

    # 22. Standalone runner & manager route text through the identical entry
    def test_22_standalone_and_manager_routing_identical(self):
        import inspect
        import travel_bot_runner
        from market_brief.multi_bot_manager import DynamicBotManager
        from travel_brief.interactive import dispatch_travel_update

        item = {"update_id": 5, "message": {"message_id": 9, "chat": {"id": 777, "type": "private", "first_name": "여행자"},
                                            "from": {"id": 777, "first_name": "여행자"}, "text": "삿포로"}}
        calls: list = []

        def fake(self_, *args, **kwargs):
            calls.append((args, kwargs.get("sender_name")))
            return True, "travel_search_started"

        manager = _make_manager()
        with patch.object(TravelInteractiveHandler, "handle_text_message", autospec=True, side_effect=fake), \
             patch("travel_brief.interactive.TelegramChannel"):
            self.assertEqual(manager._dispatch_travel_bot_update("tok", item), (True, "travel_message_handled"))
            standalone = self._handler()
            dispatch_travel_update(standalone, item, on_subscribe=lambda *_: None, on_unsubscribe=lambda *_: None)
        manager._travel_handler.shutdown()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][0][:4], ("777", 9, "777", "삿포로"))
        self.assertIn("dispatch_travel_update(", inspect.getsource(travel_bot_runner.run_polling_mode))
        self.assertNotIn("send_message", inspect.getsource(DynamicBotManager._dispatch_travel_bot_update))
        # Manager without an unsubscribe hook delegates /stop back to its router
        with patch("travel_brief.interactive.TelegramChannel"):
            stop_item = dict(item, message=dict(item["message"], text="/stop"))
            self.assertEqual(manager._dispatch_travel_bot_update("tok", stop_item), (False, "travel_stop_delegated"))
        manager._travel_handler.shutdown()

    # 23. /start@BotName, trv:c:guide → AWAITING_CITY, direct city input → loading send → edit
    def test_23_commands_guide_and_direct_city(self):
        from travel_brief.interactive import STATE_AWAITING_CITY, STATE_IDLE

        h = self._handler()
        subs: list = []
        self.assertEqual(
            h.handle_text_message("c1", 1, "u1", "/start@KwTravelBot", {}, on_subscribe=lambda c, n: subs.append(c)),
            (True, "travel_start"),
        )
        self.assertEqual(subs, ["c1"])
        args, kwargs = h.tg.send_text.call_args
        self.assertIn("트래블 패스파인더", args[1])
        self.assertIn("trv:c:guide", str(kwargs["reply_markup"]))
        self.assertEqual(h.handle_text_message("c1", 2, "u1", "/HELP@KwTravelBot", {}), (True, "travel_help"))

        h.handle_callback_query("cq", "c1", 3, "trv:c:guide", {"id": "u1"})
        self.assertEqual(h.get_chat_state("c1"), STATE_AWAITING_CITY)
        h.ui_pool.shutdown(wait=True)
        self.assertIn("기타 지역 직접 검색", h.tg.send_text.call_args[0][1])

        h.tg.send_text.reset_mock()
        self.assertEqual(h.handle_text_message("c1", 4, "u1", "몰디브 여행", {}), (True, "travel_help_unknown_city"))
        self.assertIn("아직 지원하지 않는", h.tg.send_text.call_args[0][1])
        self.assertEqual(h.handle_text_message("c1", 4, "u1", "XYZ", {}), (True, "travel_help_unknown_city"))
        self.assertEqual(h.get_chat_state("c1"), STATE_AWAITING_CITY)

        h.tg.send_text.reset_mock()
        h.tg.send_text.return_value = "501"
        self.assertEqual(h.handle_text_message("c1", 5, "u1", "@KwTravelBot  신치토세", {}), (True, "travel_search_started"))
        self.assertEqual(h.get_chat_state("c1"), STATE_IDLE)
        loading = h.tg.send_text.call_args_list[0]
        self.assertIn("삿포로 실시간 특가 검색 중", loading[0][1])
        self.assertEqual(loading[1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "trv:r:CTS")
        h.worker_pool.shutdown(wait=True)
        final = [(mid, t) for mid, t in self.edits if mid == 501]
        self.assertEqual(len(final), 1)
        self.assertIn("삿포로 주말 특가 나침반", final[0][1])
        self.assertIn("(CTS)", final[0][1])
        self.assertEqual(h._msg_states[("c1", 501)].phase, "DONE")
        self.assertNotIn("CTS", h.engine.destinations)


class TestTravelMenuCommands(unittest.TestCase):
    def test_official_travel_commands_match_handled_commands(self):
        from market_brief.multi_bot_manager import OFFICIAL_BOT_COMMANDS

        cmds = OFFICIAL_BOT_COMMANDS["travel_bot"]
        self.assertEqual([c["command"] for c in cmds], ["start", "menu", "search", "watch", "settings", "help"])
        self.assertEqual(
            {c["command"]: c["description"] for c in cmds},
            {"start": "🏠 여행 구독 시작·온보딩", "menu": "🧭 메인 메뉴", "search": "🔍 국가·도시 검색",
             "watch": "🔔 내 알림 관리", "settings": "⚙️ 발송 설정", "help": "❓ 도움말"},
        )
        for c in cmds:
            self.assertRegex(c["command"], r"^[a-z0-9_]{1,32}$")
            self.assertTrue(1 <= len(c["description"]) <= 256)

        # every advertised command has a dedicated handler (never the unknown-command fallback)
        with patch("travel_brief.interactive.TelegramChannel"):
            h = TravelInteractiveHandler(bot_token="dummy_token")
        h.tg = MagicMock()
        h.tg.send_text.return_value = "77"
        try:
            expected = {
                "start": "travel_start", "menu": "travel_menu", "search": "travel_guide",
                "watch": "travel_watch_unavailable", "settings": "travel_watch_unavailable", "help": "travel_help",
            }
            for c in cmds:
                self.assertEqual(h.handle_text_message("c1", 1, "u1", f"/{c['command']}"), (True, expected[c["command"]]))
        finally:
            h.shutdown()


class _FakeSessionResp:
    def __init__(self, status: int, payload: dict, reason: str = "Bad Request"):
        import json as _json

        self.status_code, self.reason, self._payload = status, reason, payload
        self.content = _json.dumps(payload).encode("utf-8")

    def json(self):
        return self._payload


class TestTravelTelegramChannelKeepAlive(unittest.TestCase):
    """`TelegramChannel`: injected opener untouched (tests), thread-local keep-alive Session in production."""

    def test_injected_opener_is_used_untouched_and_never_opens_a_session(self):
        import io
        import json as _json
        from travel_brief.channels.telegram import TelegramChannel

        calls: list = []

        def opener(req, timeout=10):
            calls.append((req.full_url.rsplit("/", 1)[1], _json.loads(req.data.decode("utf-8"))))
            return io.BytesIO(_json.dumps({"ok": True, "result": {"message_id": 7}}).encode("utf-8"))

        tg = TelegramChannel("123:abc", opener=opener)
        self.assertIs(tg._opener, opener)
        with patch.object(TelegramChannel, "_new_session", side_effect=AssertionError("no session with an opener")):
            self.assertEqual(tg.send_text("c1", "hi"), "7")
            self.assertTrue(tg.answer_callback("cq1", text="ok"))
        self.assertEqual([m for m, _ in calls], ["sendMessage", "answerCallbackQuery"])
        self.assertEqual(calls[1][1]["callback_query_id"], "cq1")
        self.assertIs(tg._opener, opener)  # never replaced

    def test_default_transport_reuses_thread_local_sessions_and_keeps_error_contract(self):
        import json as _json
        import threading
        from travel_brief.channels.telegram import TelegramChannel

        created: list = []

        def factory(_self):
            sess = MagicMock()
            sess.post.return_value = _FakeSessionResp(200, {"ok": True, "result": {"message_id": 11}})
            created.append(sess)
            return sess

        tg = TelegramChannel("123:abc")
        with patch.object(TelegramChannel, "_new_session", autospec=True, side_effect=factory):
            self.assertEqual(tg.send_text("c1", "a"), "11")
            self.assertEqual(tg.send_text("c1", "b"), "11")
            self.assertEqual(len(created), 1)  # same thread -> one session, TLS connection reused
            self.assertEqual(created[0].post.call_count, 2)
            args, kwargs = created[0].post.call_args
            self.assertTrue(args[0].endswith("/bot123:abc/sendMessage"))
            self.assertEqual(_json.loads(kwargs["data"].decode("utf-8"))["text"], "b")
            self.assertEqual(kwargs["headers"], {"Content-Type": "application/json"})
            self.assertEqual(kwargs["timeout"], 10)

            # another thread never shares the mutable Session: it gets its own
            out: list = []
            t = threading.Thread(target=lambda: out.append(tg.answer_callback("cq9", text="x")))
            t.start()
            t.join(5)
            self.assertEqual(out, [True])
            self.assertEqual(len(created), 2)
            self.assertIsNot(created[0], created[1])
            self.assertTrue(created[1].post.call_args[0][0].endswith("/answerCallbackQuery"))

            # exact error contract (same strings as the urllib path)
            cases = [
                (_FakeSessionResp(400, {"ok": False, "description": "Bad Request: can't parse entities"}),
                 "Telegram HTTP 400 (sendMessage): Bad Request: can't parse entities"),
                (_FakeSessionResp(429, {"ok": False, "description": "Too Many Requests: retry after 3"}),
                 "Telegram HTTP 429 (sendMessage): Too Many Requests: retry after 3"),
                (_FakeSessionResp(200, {"ok": False, "description": "nope"}), "Telegram API error (sendMessage): nope"),
            ]
            bad_gateway = _FakeSessionResp(502, {}, reason="Bad Gateway")
            bad_gateway.content = b"<html>gateway</html>"
            cases.append((bad_gateway, "Telegram HTTP 502 (sendMessage): HTTP Error 502: Bad Gateway"))
            for resp, msg in cases:
                created[0].post.return_value = resp
                with self.assertRaises(RuntimeError) as cm:
                    tg.send_text("c1", "<b>x</b>")
                self.assertEqual(str(cm.exception), msg)
            # answer_callback keeps swallowing errors
            created[0].post.return_value = _FakeSessionResp(400, {"ok": False, "description": "query is too old"})
            self.assertFalse(tg.answer_callback("cq-old"))
            # network errors propagate unchanged (dispatcher classifies "timed out" as UNKNOWN)
            created[0].post.side_effect = RuntimeError("HTTPSConnectionPool: Read timed out. (read timeout=10)")
            with self.assertRaises(RuntimeError) as cm:
                tg.send_text("c1", "x")
            self.assertIn("timed out", str(cm.exception))
            self.assertEqual(len(created), 2)  # no extra session per call

        tg.close()
        created[0].close.assert_called_once()
        created[1].close.assert_called_once()
        self.assertIsNone(tg._get_session())  # closed channel never re-creates a session

    def test_patched_urlopen_keeps_urllib_transport_and_offline_guards(self):
        from travel_brief.channels.telegram import TelegramChannel

        late = TelegramChannel("123:abc")  # created BEFORE the guard is installed
        with patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")) as guard, \
             patch.object(TelegramChannel, "_new_session", side_effect=AssertionError("session must not be used")):
            early = TelegramChannel("123:abc")
            self.assertFalse(early.answer_callback("cq"))  # guard raised (swallowed by answer_callback)
            with self.assertRaises(AssertionError):
                late.send_text("c1", "x")  # a later patch is honoured too: never bypassed by a session
        self.assertEqual(guard.call_count, 2)


class TestTravelLiveBudgetCacheAndTerminalGuard(unittest.TestCase):
    """15s shared live budget, freshness-safe handler cache, and the watchdog terminal-state guard."""

    def setUp(self):
        self.handlers: list = []
        self.edits: list = []
        self.loading_edits: list = []
        self.dests = FlightEngine(live_naver=False).destinations

    def tearDown(self):
        for h in self.handlers:
            h.shutdown()

    def _live_engine(self, deals):
        engine = MagicMock()
        engine.destinations = self.dests
        engine.live_naver = True
        engine.search_deals = MagicMock(return_value=list(deals))
        engine.ensure_deals_sse_verified = MagicMock(side_effect=lambda deals, **kw: list(deals))
        return engine

    def _handler(self, engine):
        h = TravelInteractiveHandler(bot_token="dummy_token", engine=engine)
        h.tg = MagicMock()
        h.fx_enabled = False  # never touch the FX network in tests
        h._safe_edit_message = lambda chat_id, message_id, text, reply_markup=None: self.edits.append((message_id, text))
        h._edit_in_place_only = (
            lambda chat_id, message_id, text, reply_markup=None: self.loading_edits.append((message_id, text))
        )
        self.handlers.append(h)
        return h

    @staticmethod
    def _wait_for(cond, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return cond()

    # --- 15s shared budget -------------------------------------------------
    def test_exhausted_budget_skips_hero_rerank_and_delivers_pg_deals(self):
        from travel_brief.interactive import HERO_RERANK_MIN_REMAINING_SECONDS, LIVE_SEARCH_BUDGET_SECONDS

        self.assertEqual((LIVE_SEARCH_BUDGET_SECONDS, HERO_RERANK_MIN_REMAINING_SECONDS), (15.0, 1.0))
        engine = self._live_engine([_mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")])
        seen: list = []

        def slow_search(**kw):
            seen.append(kw["live_deadline"])
            time.sleep(0.3)  # collection eats the budget: ~0.9s left <= 1.0s threshold
            return [_mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")]

        engine.search_deals.side_effect = slow_search
        h = self._handler(engine)
        h.live_search_budget_seconds = 1.2
        h.watchdog_seconds = 0.5  # would fire if the worker overran; it must not
        seq = h._next_request_seq("c1", 1)
        h._arm_watchdog("c1", 1, seq, "NRT", "u1")
        with patch("travel_bot_runner.format_telegram_briefing", return_value="PG-BRIEF"):
            h._async_execute_and_update("c1", 1, "NRT", "u1", request_seq=seq)
        engine.ensure_deals_sse_verified.assert_not_called()  # hero SSE skipped, no error card
        self.assertEqual([t for _, t in self.edits], ["PG-BRIEF"])
        self.assertEqual(h._msg_states[("c1", 1)].phase, "DONE")
        time.sleep(0.6)
        self.assertFalse(any("조회 시간 초과" in t for _, t in self.edits))  # watchdog never fired
        self.assertEqual(len(seen), 1)

    def test_rerank_receives_shared_deadline_and_stops_when_spent(self):
        a = _mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")
        engine = self._live_engine([a])
        h = self._handler(engine)
        from travel_brief.budget_calculator import BudgetCalculator

        recs = BudgetCalculator.rank_recommendations(self.dests, [a], top_n=3)
        spent = time.monotonic() - 0.01
        out = h._verify_hero_with_rerank([a], recs, live_deadline=spent)
        engine.ensure_deals_sse_verified.assert_not_called()
        self.assertEqual(out[0].best_deal.data_source, "LIVE_PG")

        ok_deadline = time.monotonic() + 10
        h._verify_hero_with_rerank([a], recs, live_deadline=ok_deadline)
        self.assertEqual(engine.ensure_deals_sse_verified.call_args.kwargs, {"live_deadline": ok_deadline})
        engine.ensure_deals_sse_verified.reset_mock()
        h._verify_hero_with_rerank([a], recs)  # legacy call shape: no deadline kwarg forwarded
        self.assertEqual(engine.ensure_deals_sse_verified.call_args.kwargs, {})

    # --- freshness-safe cache ---------------------------------------------
    def test_fresh_result_cached_and_hit_skips_loading_watchdog_and_photo(self):
        engine = self._live_engine([_mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")])
        h = self._handler(engine)
        h._submit_city_photo = MagicMock(return_value=True)
        n = [0]

        def fmt(**kw):
            n[0] += 1
            return f"BRIEF-{n[0]}"

        with patch("travel_bot_runner.format_telegram_briefing", side_effect=fmt):
            h._launch_search("c1", 10, "NRT", "u1", show_loading=True)
            self.assertTrue(self._wait_for(
                lambda: "NRT" in h._search_cache and h._submit_city_photo.call_count == 1  # photo follows the edit
            ))
            self.assertIn("BRIEF-1", [t for _, t in self.edits])
            self.assertEqual(h._submit_city_photo.call_count, 1)  # live miss keeps send_photo=True
            loading_before = len(self.loading_edits)

            h._arm_watchdog = MagicMock(side_effect=AssertionError("cache hit must not arm the watchdog"))
            h._launch_search("c1", 11, "NRT", "u2", show_loading=True)
            self.assertTrue(self._wait_for(lambda: any(mid == 11 for mid, _ in self.edits)))
            hit = [t for mid, t in self.edits if mid == 11][0]
            self.assertIn("BRIEF-1", hit)
            self.assertIn("조회 시각:", hit)
            self.assertIn("캐시 제공", hit)
            self.assertEqual(engine.search_deals.call_count, 1)  # no second live collection
            self.assertEqual(len(self.loading_edits), loading_before)  # no loading card on a hit
            self.assertEqual(h._submit_city_photo.call_count, 1)  # no photo on a hit
            st = h._msg_states[("c1", 11)]
            self.assertEqual((st.generation, st.phase, st.watchdog), (1, "DONE", None))
            self.assertNotIn("u2", h.cooldown._in_progress_users)

            # refresh: epoch bump + invalidate -> live again (no photo on refresh), new entry stored
            del h._arm_watchdog
            h._launch_search("c1", 11, "NRT", "u3", is_refresh=True, show_loading=True)
            self.assertTrue(self._wait_for(lambda: any(t == "BRIEF-2" for _, t in self.edits)))
            self.assertEqual(engine.search_deals.call_count, 2)
            self.assertEqual(h._search_cache_epoch["NRT"], 1)
            self.assertEqual(h._submit_city_photo.call_count, 1)
            self.assertTrue(self._wait_for(lambda: "NRT" in h._search_cache and h._search_cache["NRT"].text == "BRIEF-2"))

    def test_stale_empty_and_error_results_are_never_cached(self):
        from dataclasses import replace

        stale = replace(_mk_deal("FUK", "2026-12-03", "2026-12-06", 210000), freshness="STALE")
        engine = self._live_engine([stale])
        h = self._handler(engine)
        with patch("travel_bot_runner.format_telegram_briefing", return_value="STALE-BRIEF"):
            h._async_execute_and_update("c1", 30, "FUK", "u1", request_seq=h._next_request_seq("c1", 30),
                                        cache_epoch=h._search_cache_current_epoch("FUK"))
            self.assertIn("STALE-BRIEF", [t for _, t in self.edits])
            self.assertNotIn("FUK", h._search_cache)

            engine.search_deals.return_value = []
            h._async_execute_and_update("c1", 31, "FUK", "u1", request_seq=h._next_request_seq("c1", 31), cache_epoch=0)
            engine.search_deals.side_effect = RuntimeError("boom")
            h._async_execute_and_update("c1", 32, "FUK", "u1", request_seq=h._next_request_seq("c1", 32), cache_epoch=0)
        self.assertEqual(h._search_cache, {})
        self.assertIsNone(h._search_cache_lookup("FUK"))

    def test_refresh_epoch_blocks_older_inflight_store_and_all_clears_curated(self):
        engine = self._live_engine([_mk_deal("NRT", "2026-12-03", "2026-12-06", 250000, name="도쿄")])
        h = self._handler(engine)
        old_all = h._search_cache_current_epoch("ALL")
        h._search_cache["NRT"] = MagicMock()
        h._invalidate_search_cache("ALL")
        self.assertNotIn("NRT", h._search_cache)  # ALL refresh clears curated single-city entries too
        self.assertEqual((h._search_cache_epoch["ALL"], h._search_cache_epoch["NRT"]), (1, 1))
        with patch("travel_bot_runner.format_telegram_briefing", return_value="OLD-WORKER"):
            h._async_execute_and_update("c1", 40, "ALL", "u1", request_seq=h._next_request_seq("c1", 40),
                                        cache_epoch=old_all)
        self.assertIn("OLD-WORKER", [t for _, t in self.edits])  # still delivered to its own message
        self.assertNotIn("ALL", h._search_cache)  # but never stored after the epoch bump

        h._invalidate_search_cache("KIX")  # single-city refresh only touches that city
        self.assertEqual(h._search_cache_epoch["ALL"], 1)

    def test_expired_entry_and_offline_engine_bypass_cache(self):
        from travel_brief.interactive import SEARCH_CACHE_TTL_ALL_SECONDS, SEARCH_CACHE_TTL_CITY_SECONDS, SearchCacheEntry
        from datetime import datetime

        self.assertEqual((SEARCH_CACHE_TTL_ALL_SECONDS, SEARCH_CACHE_TTL_CITY_SECONDS), (900.0, 600.0))
        engine = self._live_engine([])
        h = self._handler(engine)
        h._search_cache["NRT"] = SearchCacheEntry("X", datetime(2026, 11, 18, 9, 5), time.monotonic() - 601, 600.0)
        self.assertIsNone(h._search_cache_lookup("NRT"))
        self.assertNotIn("NRT", h._search_cache)
        h._search_cache["NRT"] = SearchCacheEntry("X", datetime(2026, 11, 18, 9, 5), time.monotonic(), 600.0)
        self.assertTrue(h._search_cache_lookup("NRT").startswith("🗂 <i>조회 시각: 09:05 · 캐시 제공"))

        offline = self._handler(FlightEngine(live_naver=False))
        seq = offline._next_request_seq("c9", 1)
        offline._async_execute_and_update("c9", 1, "FUK", "u1", request_seq=seq, cache_epoch=0)
        self.assertEqual(offline._search_cache, {})
        offline._search_cache["FUK"] = SearchCacheEntry("X", datetime(2026, 11, 18, 9, 5), time.monotonic(), 600.0)
        self.assertIsNone(offline._search_cache_lookup("FUK"))  # live_naver=False never serves the cache

    # --- terminal-state guard ---------------------------------------------
    def test_late_worker_cannot_overwrite_timeout_card(self):
        h = self._handler(FlightEngine(live_naver=False))
        seq = h._next_request_seq("c1", 80)
        h._watchdog_fire("c1", 80, seq, "FUK", "u1")
        self.assertEqual(len(self.edits), 1)
        self.assertIn("조회 시간 초과", self.edits[0][1])
        st = h._msg_states[("c1", 80)]
        self.assertEqual((st.phase, st.timed_out_generation), ("TIMEOUT", seq))

        h._async_execute_and_update("c1", 80, "FUK", "u1", request_seq=seq)  # late worker, same generation
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(h._msg_states[("c1", 80)].phase, "TIMEOUT")
        self.assertFalse(h._edit_if_latest("c1", 80, seq, "loading", None, is_loading=True))

        newer = h._next_request_seq("c1", 80)  # a new request on the same message still works
        self.assertTrue(h._edit_if_latest("c1", 80, newer, "NEW"))
        self.assertEqual(self.edits[-1][1], "NEW")

    def test_office_helper_line_on_telegram_card_and_slim_fallback(self):
        import dataclasses
        from datetime import date
        from travel_bot_runner import format_telegram_briefing
        from travel_brief.budget_calculator import BudgetCalculator
        from travel_brief.city_catalog import CityCatalog

        engine = FlightEngine(live_naver=False)
        deals = engine.search_deals(dest_code="FUK", months_ahead=3, ref_date=date(2026, 11, 20))
        recs = BudgetCalculator.rank_recommendations(engine.destinations, deals, top_n=1)
        # 0.0 leave days must NOT be dropped as falsy!
        sse_rec = dataclasses.replace(
            recs[0],
            best_deal=dataclasses.replace(
                recs[0].best_deal,
                data_source="LIVE_SSE",
                freshness="FRESH",
                exact_dep_time="08:30",
                office_fare_krw=298000,
                office_airline="대한항공",
                office_dep_time="19:20",
                office_ret_arr_time="18:10",
                office_leave_days=0.0,
            ),
        )
        msg = format_telegram_briefing([sse_rec], engine=engine, target_city="FUK")
        self.assertIn("💼 연차 0일 가능: 19:20 출발 · 18:10 인천도착 (298,000원~)", msg)

        # STALE / LIVE_PG / long-haul must NOT render the office helper line
        stale_rec = dataclasses.replace(sse_rec, best_deal=dataclasses.replace(sse_rec.best_deal, freshness="STALE"))
        self.assertNotIn("💼 연차", format_telegram_briefing([stale_rec], engine=engine, target_city="FUK"))
        pg_rec = dataclasses.replace(sse_rec, best_deal=dataclasses.replace(sse_rec.best_deal, data_source="LIVE_PG"))
        self.assertNotIn("💼 연차", format_telegram_briefing([pg_rec], engine=engine, target_city="FUK"))
        cdg_meta = CityCatalog(engine.destinations).get("CDG").meta
        lh_rec = dataclasses.replace(sse_rec, destination=cdg_meta)
        self.assertNotIn("💼 연차", format_telegram_briefing([lh_rec], engine=engine, target_city="CDG"))


# ----------------------------------------------------------------------
# Time-window watch UI: `9-12` parser, 2-tap hour grid, AWAITING_WATCH_TIME
# ----------------------------------------------------------------------
import pytest  # noqa: E402

from travel_brief.interactive import (  # noqa: E402
    STATE_AWAITING_WATCH_TIME,
    STATE_IDLE,
    parse_time_window_text,
)
from travel_brief.storage.db import TravelBriefDatabase  # noqa: E402


@pytest.mark.parametrize("raw, expected", [
    ("9-12", (540, 720)), ("09-12", (540, 720)), ("9~12", (540, 720)), ("9 12", (540, 720)),
    ("9시-12시", (540, 720)), ("9시부터 12시까지", (540, 720)), ("09:30-13:00", (570, 780)),
    ("09:30~13:00", (570, 780)), ("0930-1330", (570, 810)), ("18-24", (1080, 1439)),
    ("18-24:00", (1080, 1439)), ("22-02", (1320, 120)), ("0-24", (0, 1439)), ("９－１２", (540, 720)),
])
def test_parse_time_window_text_accepts(raw, expected):
    assert parse_time_window_text(raw) == expected


@pytest.mark.parametrize("raw", [
    "9-9", "24:30", "9", "25-26", "24-3", "9-24:01", "09:60-10", "9-10:75", "abc", "", "912", "12", "9-12-15",
    "0930", "9:5-10",
])
def test_parse_time_window_text_rejects(raw):
    with pytest.raises(ValueError):
        parse_time_window_text(raw)


@pytest.fixture
def tw_handler():
    db = TravelBriefDatabase(db_path=":memory:")
    db.add_recipient("c1", name="u", topic="TRAVEL")
    h = TravelInteractiveHandler(bot_token="dummy", db=db)
    h.tg = MagicMock()
    h.tg.send_text.return_value = "900"
    h._submit_ui = lambda fn, *a: fn(*a)
    h.edits = []

    def fake_edit(chat_id, message_id, text, reply_markup=None):
        h.edits.append((message_id, text, reply_markup))
        return True

    h._safe_edit_message = fake_edit
    yield h, db
    h.shutdown()
    db.close()


def _tw_cb(h, data, user="u1", mid=900):
    n = h.tg.answer_callback.call_count
    h.handle_callback_query("cq", "c1", mid, data, {"id": user})
    assert h.tg.answer_callback.call_count == n + 1  # exactly one immediate ack (TG-04)


def _cbs(markup):
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


def _last(h):
    if h.edits:
        return h.edits[-1][1], h.edits[-1][2]
    return h.tg.send_text.call_args[0][1], h.tg.send_text.call_args[1]["reply_markup"]


def test_time_picker_two_tap_grid_presets_and_save(tw_handler):
    h, db = tw_handler
    _tw_cb(h, "trv:w:s:FUK")
    _tw_cb(h, "trv:w:a:FUK")
    text, markup = _last(h)
    assert "⏱ 시간 조건" in text and "무관" in text
    assert {"trv:w:q:FUK:D", "trv:w:q:FUK:R"} <= set(_cbs(markup))

    _tw_cb(h, "trv:w:q:FUK:D")
    text, markup = _last(h)
    cbs = _cbs(markup)
    kb = markup["inline_keyboard"]
    preset_keys = ("M", "2206", "0610", "1014", "1418", "1822")
    # 6 presets in 2 rows of 3, then [직접 입력 | 돌아가기]; no 00..23 hour grid
    assert [[b["callback_data"] for b in r] for r in kb[:2]] == [
        [f"trv:w:tp:FUK:D:{k}" for k in preset_keys[:3]],
        [f"trv:w:tp:FUK:D:{k}" for k in preset_keys[3:]],
    ]
    assert [b["callback_data"] for b in kb[-1]] == ["trv:w:tc:FUK:D", "trv:w:s:FUK"] and len(kb) == 3
    assert not any(c.startswith(("trv:w:tf:", "trv:w:tt:")) for c in cbs)
    assert "1/2 시작 시각" not in text
    assert kb[0][0]["text"] == "✅ 무관"  # nothing set yet -> 무관 active
    assert sum(b["text"].startswith("✅ ") for r in kb for b in r) == 1

    # direct input entry
    _tw_cb(h, "trv:w:tc:FUK:D")
    text, markup = _last(h)
    assert "직접 입력" in text and _cbs(markup) == ["trv:w:q:FUK:D"]

    # 1-tap preset 06-10 -> active marker moves to it
    _tw_cb(h, "trv:w:tp:FUK:D:0610")
    assert "06:00 ━━━━ 10:00" in _last(h)[0]
    _tw_cb(h, "trv:w:q:FUK:D")
    kb = _last(h)[1]["inline_keyboard"]
    active = [b["callback_data"] for r in kb for b in r if b["text"].startswith("✅ ")]
    assert active == ["trv:w:tp:FUK:D:0610"]

    # [TG-06] legacy 2-tap tf/tt callbacks from old messages still work
    _tw_cb(h, "trv:w:tf:FUK:D:9")
    _tw_cb(h, "trv:w:tt:FUK:D:12")
    text, _markup = _last(h)
    assert "09:00 ━━━━ 12:00" in text and "저장 버튼" in text
    assert db.get_travel_watch("c1", "FUK") is None  # nothing persisted before an explicit save

    _tw_cb(h, "trv:w:tp:FUK:R:1822")
    assert "18:00 ━━━━ 22:00" in _last(h)[0]
    _tw_cb(h, "trv:w:k:FUK:1")
    w = db.get_travel_watch("c1", "FUK")
    assert (w["dep_time_from_min"], w["dep_time_to_min"], w["ret_arr_from_min"], w["ret_arr_to_min"]) == \
        (540, 720, 1080, 1320)
    assert "⏱ 시간 조건" in _last(h)[0]

    # edit (reload from DB) -> clear departure with the 무관 preset -> save clears to NULL
    _tw_cb(h, "trv:w:e:FUK")
    assert h._get_draft("c1", "u1", "FUK").dep_time_from_min == 540
    _tw_cb(h, "trv:w:tp:FUK:D:M")
    _tw_cb(h, "trv:w:k:FUK:1")
    w = db.get_travel_watch("c1", "FUK")
    assert (w["dep_time_from_min"], w["dep_time_to_min"], w["ret_arr_from_min"]) == (None, None, 1080)

    # overnight wrap via the 2206 preset (22:00 -> 06:00)
    _tw_cb(h, "trv:w:tp:FUK:D:2206")
    d = h._get_draft("c1", "u1", "FUK")
    assert (d.dep_time_from_min, d.dep_time_to_min) == (1320, 360)
    _tw_cb(h, "trv:w:q:FUK:D")
    kb = _last(h)[1]["inline_keyboard"]
    assert [b["callback_data"] for r in kb for b in r if b["text"].startswith("✅ ")] == ["trv:w:tp:FUK:D:2206"]

    # [TG-06] legacy preset code still accepted
    _tw_cb(h, "trv:w:tp:FUK:D:1824")
    d = h._get_draft("c1", "u1", "FUK")
    assert (d.dep_time_from_min, d.dep_time_to_min) == (1080, 1439)

    # legacy overnight wrap via tf/tt: 22 -> 02
    _tw_cb(h, "trv:w:q:FUK:R")
    _tw_cb(h, "trv:w:tf:FUK:R:22")
    _tw_cb(h, "trv:w:tt:FUK:R:2")
    d = h._get_draft("c1", "u1", "FUK")
    assert (d.ret_arr_from_min, d.ret_arr_to_min) == (1320, 120) and "자정 넘김" in _last(h)[0]

    # step 2 without step 1 -> asks for the start hour again (no write)
    _tw_cb(h, "trv:w:tt:FUK:D:12")
    assert "시작 시각을 먼저" in _last(h)[0]

    for mk in [e[2] for e in h.edits if e[2]]:
        for cb in _cbs(mk):
            assert cb.startswith("trv:") and len(cb.encode("utf-8")) <= 64, cb


def test_time_callbacks_strict_allowlist(tw_handler):
    h, db = tw_handler
    for bad in ("trv:w:q:FUK:X", "trv:w:q:FUK", "trv:w:q:FUK:D:1", "trv:w:tf:FUK:D:24", "trv:w:tf:FUK:D:09",
                "trv:w:tf:FUK:D:-1", "trv:w:tt:FUK:D:0", "trv:w:tt:FUK:D:25", "trv:w:tp:FUK:D:0007",
                "trv:w:tp:FUK:D", "trv:w:tc:FUK:D:1", "trv:w:q:ALL:D", "trv:w:q:ZZZ:D"):
        _tw_cb(h, bad)
        assert "지원하지 않는" in h.tg.answer_callback.call_args[1]["text"], bad
    assert h.edits == [] and db.get_travel_watch("c1", "FUK") is None
    for k in ("q", "tp", "tf", "tt", "tc"):
        assert k in h._WATCH_TOASTS and k in h._TIME_WATCH_SUBS


def test_awaiting_watch_time_state_isolation_input_and_cancel(tw_handler):
    h, db = tw_handler
    _tw_cb(h, "trv:w:tc:FUK:R")
    assert "직접 입력" in _last(h)[0]
    assert h.get_chat_state("c1", "u1") == STATE_AWAITING_WATCH_TIME
    ctx = h.get_chat_context("c1", "u1")
    assert (ctx.dest_code, ctx.direction) == ("FUK", "R")
    assert h.get_chat_state("c1", "u2") == STATE_IDLE  # (chat_id, user_id) isolation
    # another member's text never fills u1's prompt
    assert h.handle_text_message("c1", 11, "u2", "9-12")[1] != "travel_watch_time_set"
    assert h.get_chat_state("c1", "u1") == STATE_AWAITING_WATCH_TIME

    assert h.handle_text_message("c1", 12, "u1", "25-26") == (True, "travel_watch_time_invalid")
    assert h.get_chat_state("c1", "u1") == STATE_AWAITING_WATCH_TIME  # invalid keeps the prompt
    assert h.handle_text_message("c1", 13, "u1", "09:30~13:00") == (True, "travel_watch_time_set")
    assert h.get_chat_state("c1", "u1") == STATE_IDLE
    d = h._get_draft("c1", "u1", "FUK")
    assert (d.ret_arr_from_min, d.ret_arr_to_min, d.dep_time_from_min) == (570, 780, None)

    # 무관 clears; /cancel abandons the prompt
    _tw_cb(h, "trv:w:tc:FUK:R")
    assert h.handle_text_message("c1", 14, "u1", "무관") == (True, "travel_watch_time_set")
    assert h._get_draft("c1", "u1", "FUK").ret_arr_from_min is None
    _tw_cb(h, "trv:w:tc:FUK:D")
    assert h.handle_text_message("c1", 15, "u1", "/cancel") == (True, "travel_cancel")
    assert h.get_chat_state("c1", "u1") == STATE_IDLE
    # navigation away (another watch callback) also drops the pending time prompt
    _tw_cb(h, "trv:w:tc:FUK:D")
    _tw_cb(h, "trv:w:q:FUK:D")
    assert h.get_chat_state("c1", "u1") == STATE_IDLE
    # TTL expiry
    _tw_cb(h, "trv:w:tc:FUK:D")
    h._chat_states[("c1", "u1")].expires_at = time.monotonic() - 1
    assert h.get_chat_state("c1", "u1") == STATE_IDLE


_V2_STORED = dict(watch_mode="FLEX", horizon_months=6, weekday_option="WEEKEND", notify_mode="DROP",
                  dep_time_from_min=540, dep_time_to_min=720, ret_arr_from_min=1080, ret_arr_to_min=1320)


def _v2_of(w):
    return {k: w[k] for k in _V2_STORED}


def test_low_target_warning_and_one_tap_raise_preserves_v2_options(tw_handler):
    h, db = tw_handler
    refs = h.watch_reference_prices("FUK")
    assert refs["FLOOR"] > 150_000 and refs["DEAL"] > 150_000
    # stored V2 watch (no live draft: it was dropped on save) with a target far below FLOOR
    w = db.upsert_travel_watch("c1", "FUK", 150_000, preset_kind="CUSTOM", **_V2_STORED)
    text, markup = h.build_watch_saved_card(w, title="✅ 특가 알림이 설정되었습니다")
    assert "⚠️ 설정한 목표가(15만 원)가 시세(" in text and "알림이 거의 오지 않을 수 있어요" in text
    assert f"바닥가 {refs['FLOOR'] // 10_000}만 원" in text
    assert [b["callback_data"] for b in markup["inline_keyboard"][0]] == ["trv:w:p:FUK:F", "trv:w:k:FUK:1"]
    for cb in _cbs(markup):
        assert len(cb.encode("utf-8")) <= 64, cb

    # 🪙 raise to FLOOR -> target updated, every stored V2 option kept
    _tw_cb(h, "trv:w:p:FUK:F")
    w = db.get_travel_watch("c1", "FUK")
    assert w["target_price_krw"] == refs["FLOOR"] and _v2_of(w) == _V2_STORED
    text, markup = _last(h)
    assert "⚠️ 설정한 목표가" not in text and "trv:w:p:FUK:F" not in _cbs(markup)

    # 🎯 raise to DEAL (seeds a draft from the stored watch) -> options kept as well
    db.upsert_travel_watch("c1", "FUK", 150_000, preset_kind="CUSTOM")
    _tw_cb(h, "trv:w:k:FUK:1")
    w = db.get_travel_watch("c1", "FUK")
    assert w["target_price_krw"] == refs["DEAL"] and _v2_of(w) == _V2_STORED
    assert "⚠️ 설정한 목표가" not in _last(h)[0]

    # NRT below FLOOR too
    w = db.upsert_travel_watch("c1", "NRT", 150_000, preset_kind="CUSTOM")
    _text, markup = h.build_watch_saved_card(w, title="t")
    assert {"trv:w:p:NRT:F", "trv:w:k:NRT:1"} <= set(_cbs(markup))


def test_watch_list_low_target_indicator(tw_handler):
    h, db = tw_handler
    refs = h.watch_reference_prices("NRT")
    db.upsert_travel_watch("c1", "FUK", 150_000, preset_kind="CUSTOM")                  # < FLOOR
    kix = db.upsert_travel_watch("c1", "KIX", 300_000, preset_kind="CUSTOM")          # >= FLOOR ...
    db.update_watch_observation(kix["watch_id"], 500_000, "s1")                         # ... but < 70% of seen
    db.upsert_travel_watch("c1", "NRT", 150_000, preset_kind="CUSTOM", notify_mode="DAILY")  # DAILY: no warn
    db.upsert_travel_watch("c1", "CTS", 900_000, preset_kind="CUSTOM")                  # normal target
    text, _markup = h.build_watch_list_card("c1")
    by_label = {
        line.split(" · ")[0].split(". ", 1)[1].replace("<b>", "").replace("</b>", ""): line
        for line in text.splitlines() if ". " in line[:4]
    }
    assert "⚠️ 목표가 낮음" in by_label[h.label_for("FUK")]
    assert "⚠️ 목표가 낮음" in by_label[h.label_for("KIX")]
    assert "⚠️ 목표가 낮음" not in by_label[h.label_for("NRT")]
    assert "⚠️ 목표가 낮음" not in by_label[h.label_for("CTS")]
    assert text.count("⚠️ 목표가 낮음") == 2

    # helper boundaries: DAILY never, exactly-FLOOR / exactly-70% are not low, missing seen is ignored
    assert h._low_target_reason({"dest_code": "NRT", "target_price_krw": 1, "notify_mode": "daily"}) is None
    assert h._low_target_reason({"dest_code": "NRT", "target_price_krw": refs["FLOOR"]}) is None
    assert h._low_target_reason(
        {"dest_code": "NRT", "target_price_krw": 350_000, "last_seen_price_krw": 500_000}) is None
    assert h._low_target_reason(
        {"dest_code": "NRT", "target_price_krw": 349_000, "last_seen_price_krw": 500_000}) == "최근 관측 50만 원"
    assert h._low_target_reason(
        {"dest_code": "NRT", "target_price_krw": 350_000, "last_seen_price_krw": 0}) is None


# ----------------------------------------------------------------------
# 7-day low-target nudge controls: trv:w:ny / nm / nu
# ----------------------------------------------------------------------
_NUDGE_KEEP = ("target_price_krw", "preset_kind", "day_pattern", "include_peak", "watch_mode", "horizon_months",
               "weekday_option", "fixed_dep_date", "fixed_ret_date", "initial_price_krw", "dep_time_from_min",
               "dep_time_to_min", "ret_arr_from_min", "ret_arr_to_min", "is_active")


def test_nudge_callbacks_switch_daily_and_mute_preserve_options(tw_handler):
    h, db = tw_handler
    w0 = db.upsert_travel_watch("c1", "FUK", 150_000, preset_kind="CUSTOM", **_V2_STORED)
    db.set_watch_initial_price_if_null(w0["watch_id"], 250_000)
    w0 = db.get_travel_watch("c1", "FUK")
    assert w0["nudge_muted"] == 0

    # 🔕 mute: only nudge_muted changes (updated_at too stays, so the nudge window is not reset)
    _tw_cb(h, "trv:w:nm:FUK")
    assert "목표가 미도달 안내" in h.tg.answer_callback.call_args[1]["text"]
    w = db.get_travel_watch("c1", "FUK")
    assert w["nudge_muted"] == 1 and w["notify_mode"] == "DROP" and w["updated_at"] == w0["updated_at"]
    assert all(w[k] == w0[k] for k in _NUDGE_KEEP)
    text, _markup = _last(h)
    assert "미도달 안내를 껐어요" in text and "미도달 안내: 꺼짐" in text

    # setup card (advanced) offers 🔔 unmute only while muted
    h._get_draft("c1", "u1", "FUK").show_advanced = True
    _text, markup = h.build_watch_setup_card("c1", "u1", "FUK")
    assert "trv:w:nu:FUK" in _cbs(markup)
    _tw_cb(h, "trv:w:nu:FUK")
    w = db.get_travel_watch("c1", "FUK")
    assert w["nudge_muted"] == 0 and all(w[k] == w0[k] for k in _NUDGE_KEEP)
    text, markup = _last(h)
    assert "다시 받아요" in text and "trv:w:nu:FUK" not in _cbs(markup)

    # 📰 switch to DAILY: every other stored option preserved
    _tw_cb(h, "trv:w:ny:FUK")
    w = db.get_travel_watch("c1", "FUK")
    assert w["notify_mode"] == "DAILY" and all(w[k] == w0[k] for k in _NUDGE_KEEP)
    text, markup = _last(h)
    assert "매일 아침 브리핑으로 전환" in text
    for cb in _cbs(markup):
        assert len(cb.encode("utf-8")) <= 64, cb


def test_nudge_callbacks_strict_allowlist_and_inactive_watch(tw_handler):
    h, db = tw_handler
    for bad in ("trv:w:ny:FUK:1", "trv:w:nm", "trv:w:nu:FUK:x", "trv:w:nm:ALL", "trv:w:ny:ZZZ", "trv:w:nx:FUK"):
        _tw_cb(h, bad)
        assert "지원하지 않는" in h.tg.answer_callback.call_args[1]["text"], bad
    assert h.edits == [] and db.get_travel_watch("c1", "FUK") is None
    for k in ("ny", "nm", "nu"):
        assert k in h._WATCH_TOASTS and k in h._NUDGE_WATCH_SUBS
        assert len(f"trv:w:{k}:@JP".encode("utf-8")) <= 64
    # no active watch -> no row is created, manage card with a notice
    _tw_cb(h, "trv:w:nm:FUK")
    assert db.get_travel_watch("c1", "FUK") is None
    assert "활성화된 알림이 없어" in _last(h)[0]
    assert db.set_watch_notify_mode("c1", "FUK", "DAILY") is None
    db.upsert_travel_watch("c1", "FUK", 150_000)
    with pytest.raises(ValueError):
        db.set_watch_notify_mode("c1", "FUK", "WEEKLY")



# ----------------------------------------------------------------------
# UX polish: advanced auto-expand, 2-line watch list, mixed-source header, trimming-safe 💼 line
# ----------------------------------------------------------------------
import html  # noqa: E402
import re  # noqa: E402


@pytest.mark.parametrize("opts", [
    dict(notify_mode="DAILY"),
    dict(weekday_option="OFFICE"),
    dict(weekday_option="WEEKEND"),
    dict(weekday_option="WEEKDAY"),
    dict(horizon_months=6),
    dict(horizon_months=1),
    dict(dep_time_from_min=540, dep_time_to_min=720),
    dict(ret_arr_from_min=1080, ret_arr_to_min=1320),
])
def test_edit_draft_auto_expands_advanced_when_stored_watch_has_options(tw_handler, opts):
    h, db = tw_handler
    db.upsert_travel_watch("c1", "FUK", 300_000, preset_kind="CUSTOM", **opts)
    assert h._get_draft("c1", "u1", "FUK", reset=True).show_advanced is True


def test_edit_draft_plain_flex_drop_any_stays_collapsed_and_muted_expands(tw_handler):
    h, db = tw_handler
    db.upsert_travel_watch("c1", "FUK", 300_000, preset_kind="CUSTOM")
    draft = h._get_draft("c1", "u1", "FUK", reset=True)
    assert (draft.watch_mode, draft.notify_mode, draft.weekday_option) == ("FLEX", "DROP", "ANY")
    assert draft.horizon_months == 3
    assert draft.show_advanced is False
    assert h._get_draft("c1", "u1", "ICN_NONE", reset=True).show_advanced is False  # new watch
    db.set_watch_nudge_muted("c1", "FUK", True)
    assert h._get_draft("c1", "u1", "FUK", reset=True).show_advanced is True


def test_watch_list_card_two_line_layout(tw_handler):
    h, db = tw_handler
    w = db.upsert_travel_watch("c1", "FUK", 150_000, preset_kind="CUSTOM")  # < FLOOR -> low warning
    db.update_watch_observation(w["watch_id"], 250_000, "s1")
    db.set_watch_nudge_muted("c1", "FUK", True)
    db.upsert_travel_watch("c1", "CTS", 900_000, preset_kind="CUSTOM")
    text, _markup = h.build_watch_list_card("c1")
    lines = text.splitlines()
    i1 = next(i for i, ln in enumerate(lines) if ln.startswith("1. "))
    first, second = lines[i1], lines[i1 + 1]
    assert first == f"1. <b>{html.escape(h.label_for('FUK'))}</b> · 15만 원 이하 · ⚠️ 목표가 낮음"
    assert second.startswith("   └ ") and "최근 25만 원" in second and second.endswith(" · 🔕 안내끔")
    assert "⚠️" not in second and "이하" not in second
    i2 = next(i for i, ln in enumerate(lines) if ln.startswith("2. "))
    assert lines[i2] == f"2. <b>{html.escape(h.label_for('CTS'))}</b> · 90만 원 이하"
    assert lines[i2 + 1].startswith("   └ ") and "🔕" not in lines[i2 + 1]
    assert len(text) <= 3500 and len(re.sub(r"<[^>]+>", "", text)) <= 1800


def _office_sse_rec():
    import dataclasses
    from datetime import date
    from travel_brief.budget_calculator import BudgetCalculator

    engine = FlightEngine(live_naver=False)
    deals = engine.search_deals(dest_code="FUK", months_ahead=3, ref_date=date(2026, 11, 20))
    rec = BudgetCalculator.rank_recommendations(engine.destinations, deals, top_n=1)[0]
    return engine, dataclasses.replace(rec, best_deal=dataclasses.replace(
        rec.best_deal, data_source="LIVE_SSE", freshness="FRESH", exact_dep_time="08:30",
        office_fare_krw=298000, office_airline="대한항공", office_dep_time="19:20",
        office_ret_arr_time="18:10", office_leave_days=1.0,
        popular_fare_krw=rec.best_deal.price_krw + 50_000,
    ))


def test_office_line_survives_banner_note_trimming(monkeypatch):
    import travel_bot_runner as tbr

    engine, rec = _office_sse_rec()
    full = tbr.format_telegram_briefing([rec], engine=engine, target_city="FUK")
    assert "상단 배너 대신" in full and "💼 연차 1일 가능: 19:20 출발 · 18:10 인천도착 (298,000원~)" in full

    calls = {"n": 0}
    real_fits = tbr.fits_tg01

    def reject_first(text):  # force the ladder past stage ① (include_banner_note=False)
        calls["n"] += 1
        return False if calls["n"] == 1 else real_fits(text)

    monkeypatch.setattr(tbr, "fits_tg01", reject_first)
    trimmed = tbr.format_telegram_briefing([rec], engine=engine, target_city="FUK")
    assert calls["n"] >= 2
    assert "상단 배너 대신" not in trimmed  # optional banner note trimmed ...
    assert "💼 연차 1일 가능: 19:20 출발 · 18:10 인천도착 (298,000원~)" in trimmed  # ... core 💼 line kept


def test_mixed_sse_pg_header_does_not_claim_pure_realtime():
    import dataclasses
    from datetime import date
    from travel_bot_runner import format_telegram_briefing
    from travel_brief.budget_calculator import BudgetCalculator

    engine = FlightEngine(live_naver=False)
    deals = engine.search_deals(months_ahead=6, ref_date=date(2026, 11, 20))
    recs = BudgetCalculator.rank_recommendations(engine.destinations, deals, top_n=3)
    assert len(recs) >= 2
    srcs = ["LIVE_SSE"] + ["LIVE_PG"] * (len(recs) - 1)
    recs = [dataclasses.replace(r, best_deal=dataclasses.replace(r.best_deal, data_source=s, freshness="FRESH"))
            for r, s in zip(recs, srcs)]
    msg = format_telegram_briefing(recs, engine=engine, target_city="ALL")
    title = msg.split("\n")[0]
    assert "실시간·그래프 혼합" in title and "실시간 관측)" not in title
    assert "카드별 출처 표기" in msg
    assert "네이버 실시간 관측 최저가" in msg and "최근 가격그래프" in msg  # per-card exact labels


# ----------------------------------------------------------------------
# Per-watch pause/resume: trv:w:pw:<CODE>
# ----------------------------------------------------------------------
def test_per_watch_pause_toggle_preserves_options_and_updates_ui(tw_handler):
    h, db = tw_handler
    w0 = db.upsert_travel_watch("c1", "FUK", 150_000, preset_kind="CUSTOM", **_V2_STORED)
    db.upsert_travel_watch("c1", "CTS", 900_000, preset_kind="CUSTOM")
    w0 = db.get_travel_watch("c1", "FUK")
    assert w0["is_paused"] == 0

    # list card: per-row [⚙️ label][⏸️][🗑️]
    _text, markup = h.build_watch_list_card("c1")
    fuk_row = next(r for r in markup["inline_keyboard"] if r[0]["callback_data"] == "trv:w:m:FUK")
    assert [b["text"] for b in fuk_row[1:]] == ["⏸️", "🗑️"]
    assert [b["callback_data"] for b in fuk_row] == ["trv:w:m:FUK", "trv:w:pw:FUK", "trv:w:x:FUK"]

    # ⏸️ pause FUK only: every other stored option (and updated_at) untouched, CTS unaffected
    _tw_cb(h, "trv:w:pw:FUK")
    assert h.tg.answer_callback.call_args[1]["text"] == h._WATCH_TOASTS["pw"]
    w = db.get_travel_watch("c1", "FUK")
    assert w["is_paused"] == 1 and w["updated_at"] == w0["updated_at"]
    assert all(w[k] == w0[k] for k in _NUDGE_KEEP)
    assert db.get_travel_watch("c1", "CTS")["is_paused"] == 0
    text, markup = _last(h)
    assert "일시중지했어요" in text
    lines = text.splitlines()
    i1 = next(i for i, ln in enumerate(lines) if ln.startswith("1. "))
    assert lines[i1 + 1].endswith(" · ⏸️ 일시중지")
    fuk_row = next(r for r in markup["inline_keyboard"] if r[0]["callback_data"] == "trv:w:m:FUK")
    assert fuk_row[1] == {"text": "▶️", "callback_data": "trv:w:pw:FUK"}
    cts_row = next(r for r in markup["inline_keyboard"] if r[0]["callback_data"] == "trv:w:m:CTS")
    assert cts_row[1]["text"] == "⏸️"

    # manage + setup cards: badge + ▶️ resume button while paused
    m_text, m_markup = h.build_watch_manage_card("c1", "FUK")
    assert "⏸️ 일시중지" in m_text
    assert {"text": "▶️ 이 알림 다시 받기", "callback_data": "trv:w:pw:FUK"} in [
        b for row in m_markup["inline_keyboard"] for b in row]
    s_text, s_markup = h.build_watch_setup_card("c1", "u1", "FUK")
    assert "⏸️ 일시중지" in s_text and "▶️ 이 알림 다시 받기" in [
        b["text"] for row in s_markup["inline_keyboard"] for b in row]

    # ▶️ resume
    _tw_cb(h, "trv:w:pw:FUK")
    w = db.get_travel_watch("c1", "FUK")
    assert w["is_paused"] == 0 and all(w[k] == w0[k] for k in _NUDGE_KEEP)
    assert "다시 받아요" in _last(h)[0]
    _m_text, m_markup = h.build_watch_manage_card("c1", "FUK")
    assert "⏸️ 이 알림만 중지" in [b["text"] for row in m_markup["inline_keyboard"] for b in row]
    for cb in _cbs(m_markup) + _cbs(h.build_watch_list_card("c1")[1]):
        assert len(cb.encode("utf-8")) <= 64, cb


def test_per_watch_pause_strict_allowlist_and_inactive_watch(tw_handler):
    h, db = tw_handler
    for bad in ("trv:w:pw", "trv:w:pw:FUK:1", "trv:w:pw:ALL", "trv:w:pw:ZZZ"):
        _tw_cb(h, bad)
        assert "지원하지 않는" in h.tg.answer_callback.call_args[1]["text"], bad
    assert h.edits == []
    assert "pw" in h._WATCH_TOASTS and len("trv:w:pw:@JP".encode("utf-8")) <= 64
    # no active watch -> nothing created, list card with a notice
    _tw_cb(h, "trv:w:pw:FUK")
    assert db.get_travel_watch("c1", "FUK") is None
    assert "활성화된 알림이 없어요" in _last(h)[0]
    assert db.set_watch_paused("c1", "FUK", True) is None


def test_onboarding_card_mentions_regular_briefing_can_be_stopped():
    h = TravelInteractiveHandler(bot_token="dummy")
    try:
        text = h.build_onboarding_card()
    finally:
        h.shutdown()
    assert "구독이 시작되었습니다" in text
    assert "정기발송은 지금부터 켜져 있어요" in text and "/stop" in text and "[📰 정기발송 설정]" in text


def test_briefing_contains_weather_icon_legend():
    from datetime import date
    from travel_bot_runner import WEATHER_ICON_LEGEND, format_telegram_briefing
    from travel_brief.budget_calculator import BudgetCalculator

    engine = FlightEngine(live_naver=False)
    deals = engine.search_deals(dest_code="KIX", months_ahead=6, ref_date=date(2026, 11, 20))
    recs = BudgetCalculator.rank_recommendations(engine.destinations, deals, top_n=3)
    msg = format_telegram_briefing(recs, engine=engine, target_city="KIX")
    assert "✨ 최적기 · 🌤️ 무난 · ⚠️ 우기/기상주의" in WEATHER_ICON_LEGEND
    assert msg.count(WEATHER_ICON_LEGEND) == 1
    # sits right under the TOP title, before card #1
    assert msg.index(WEATHER_ICON_LEGEND) < msg.index("\n<b>1. ")
    assert WEATHER_ICON_LEGEND not in format_telegram_briefing([], engine=engine, target_city="KIX")


if __name__ == "__main__":
    unittest.main()
