"""Group A channel hub (Phase B2) schedule contract: `TASK_CATALOG` channel_* entries <-> `run_cron.sh` cases.

Offline / static only: no crontab, no subprocess, no Telegram.
"""
from __future__ import annotations

from pathlib import Path
import re
import unittest

from market_brief import schedule_manager as sm
from market_brief.schedule_manager import TASK_CATALOG, command_for, compile_cron_exprs, validate_task_catalog

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = "/home/ubuntu/kwDailyMarketReport"
GROUP_A_TASKS = (
    "channel_brief_am",
    "channel_brief_pm",
    "channel_travel_deal",
    "channel_chungyak_daily",
    "channel_chungyak_check",
    "channel_reactions_poll",
)
PUBLISH_TASKS = GROUP_A_TASKS[:-1]
# channel_hub.models DEFAULT_QUIET_START_KST / DEFAULT_QUIET_END_KST: 22:00 <= t < 08:00 KST is quiet.
QUIET_HOURS = frozenset({22, 23, 0, 1, 2, 3, 4, 5, 6, 7})
EXPECTED_DB_BINDINGS = {
    "channel_brief_am": ("CHANNEL_HUB_DB_PATH=channel_hub.sqlite3",),
    "channel_brief_pm": ("CHANNEL_HUB_DB_PATH=channel_hub.sqlite3",),
    "channel_travel_deal": ("CHANNEL_HUB_DB_PATH=channel_hub.sqlite3",),
    "channel_chungyak_daily": ("CHANNEL_HUB_DB_PATH=channel_hub.sqlite3", "CHUNGYAK_DB_PATH=chungyak_brief.sqlite3"),
    "channel_chungyak_check": ("CHANNEL_HUB_DB_PATH=channel_hub.sqlite3", "CHUNGYAK_DB_PATH=chungyak_brief.sqlite3"),
    "channel_reactions_poll": ("CHANNEL_HUB_DB_PATH=channel_hub.sqlite3",),
}
EXPECTED_ARGV = {
    "channel_brief_am": "channel_publisher_runner.py --collect-and-publish --channel brief_ch --slot am --trigger CRON_TICK",
    "channel_brief_pm": "channel_publisher_runner.py --collect-and-publish --channel brief_ch --slot pm --trigger CRON_TICK",
    "channel_travel_deal": "channel_publisher_runner.py --collect-and-publish --channel travel_ch --trigger CRON_TICK",
    "channel_chungyak_daily": "channel_publisher_runner.py --collect-and-publish --channel chungyak_ch --trigger CRON_TICK",
    "channel_chungyak_check": "channel_publisher_runner.py --collect-and-publish --channel chungyak_ch --trigger CRON_TICK",
    "channel_reactions_poll": "channel_reaction_poller.py --poll --trigger CRON_TICK",
}


def run_cron_text() -> str:
    return (ROOT / "run_cron.sh").read_text(encoding="utf-8")


def case_block(script: str, task_id: str) -> str:
    """Body of `    <task_id>)` up to its terminating `;;`."""
    m = re.search(rf"^    {re.escape(task_id)}\)\n(?P<body>.*?)^\s*;;\s*$", script, flags=re.M | re.S)
    if m is None:
        raise AssertionError(f"run_cron.sh has no case block for {task_id}")
    return m.group("body")


def cron_hours(exprs: list[str]) -> set[int]:
    hours: set[int] = set()
    for expr in exprs:
        hours |= set(sm.CronExpr.parse(expr).hours)
    return hours


class CatalogContractTests(unittest.TestCase):
    def test_validate_task_catalog_has_zero_violations(self):
        self.assertEqual(validate_task_catalog(), [])
        only_group_a = {t: TASK_CATALOG[t] for t in GROUP_A_TASKS}
        self.assertEqual(validate_task_catalog(only_group_a), [])

    def test_all_group_a_tasks_registered_with_channel_hub_bot(self):
        channel_tasks = tuple(t for t in TASK_CATALOG if t.startswith("channel_"))
        self.assertEqual(channel_tasks, GROUP_A_TASKS)  # exact set, catalog order
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                spec = TASK_CATALOG[task_id]
                self.assertEqual(spec.task_id, task_id)
                self.assertEqual(spec.bot_id, "channel_hub")
                self.assertFalse(spec.internal_managed)
                self.assertEqual(command_for(task_id, APP_DIR), f"{APP_DIR}/run_cron.sh {task_id}")
                self.assertEqual(" ".join(spec.argv), EXPECTED_ARGV[task_id])
                self.assertNotIn("--confirm-live", spec.argv)
                self.assertEqual(spec.pre_argv, ())

    def test_db_bindings_point_only_at_channel_hub_and_chungyak_source(self):
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                self.assertEqual(TASK_CATALOG[task_id].db_bindings, EXPECTED_DB_BINDINGS[task_id])
                joined = " ".join(TASK_CATALOG[task_id].db_bindings)
                self.assertNotIn("alerts.sqlite3", joined)
                self.assertNotIn("quotes.sqlite3", joined)

    def test_dry_run_argv_never_publishes(self):
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                dry = TASK_CATALOG[task_id].dry_run_argv
                self.assertIn("--dry-run", dry)
                self.assertNotIn("--collect-and-publish", dry)
                self.assertNotIn("--poll", dry)
                self.assertNotIn("--confirm-live", dry)
                self.assertEqual(dry[0], TASK_CATALOG[task_id].argv[0])

    def test_delivery_mode_and_editability(self):
        for task_id in PUBLISH_TASKS:
            with self.subTest(task_id=task_id):
                spec = TASK_CATALOG[task_id]
                self.assertEqual(spec.delivery_mode, "regular")
                self.assertTrue(spec.editable)
                self.assertEqual(spec.control_mode, "OS_CRON_ONLY")
        poll = TASK_CATALOG["channel_reactions_poll"]
        self.assertEqual(poll.delivery_mode, "collect")
        self.assertFalse(poll.editable)
        self.assertEqual(poll.default_times, ())
        self.assertEqual(poll.raw_cron_expr, "20,50 8-21 * * *")

    def test_priorities_unique_and_ordered(self):
        priorities = [TASK_CATALOG[t].priority for t in GROUP_A_TASKS]
        self.assertEqual(priorities, sorted(priorities))
        self.assertEqual(len(set(priorities)), len(priorities))
        self.assertEqual(priorities, [16, 17, 18, 19, 20, 21])


class WindowAndCapContractTests(unittest.TestCase):
    def test_brief_slots_are_weekday_once_inside_on_time_windows(self):
        expected = {
            "channel_brief_am": ("08:05", (8 * 60, 8 * 60 + 15), "5 8 * * 1-5"),
            "channel_brief_pm": ("15:45", (15 * 60 + 40, 15 * 60 + 55), "45 15 * * 1-5"),
        }
        for task_id, (time_kst, window, expr) in expected.items():
            with self.subTest(task_id=task_id):
                spec = TASK_CATALOG[task_id]
                self.assertEqual(spec.default_times, (time_kst,))
                self.assertEqual(spec.days_mode, "WEEKDAYS")
                self.assertEqual(spec.weekdays, (1, 2, 3, 4, 5))
                self.assertEqual(spec.max_daily_runs, 1)
                self.assertEqual(spec.kst_window, window)
                self.assertEqual(sm.task_kst_windows(spec), [window])
                lo, hi = window
                self.assertTrue(lo <= sm._minutes(time_kst) < hi)
                self.assertEqual(hi - lo, sm.ON_TIME_WINDOW_MIN)
                self.assertEqual(compile_cron_exprs(sm.default_config(spec, enabled=True)), [expr])

    def test_chungyak_daily_once_inside_morning_window(self):
        spec = TASK_CATALOG["channel_chungyak_daily"]
        self.assertEqual((spec.default_times, spec.days_mode, spec.max_daily_runs), (("08:05",), "DAILY", 1))
        self.assertEqual(spec.kst_window, (8 * 60, 8 * 60 + 15))
        self.assertTrue(8 * 60 <= sm._minutes(spec.default_times[0]) < 8 * 60 + 15)
        self.assertEqual(compile_cron_exprs(sm.default_config(spec, enabled=True)), ["5 8 * * *"])

    def test_travel_and_chungyak_check_caps_intervals_and_reject_hours(self):
        travel = TASK_CATALOG["channel_travel_deal"]
        self.assertEqual(travel.default_times, ("08:00", "10:00", "12:00", "14:00", "16:00", "18:00", "20:00"))
        self.assertEqual((travel.max_daily_runs, travel.min_interval_min), (7, 120))
        self.assertEqual(travel.reject_hours, frozenset({0, 1, 2, 3, 4, 5, 6, 7, 21, 22, 23}))
        self.assertEqual(len(travel.default_times), travel.max_daily_runs)
        check = TASK_CATALOG["channel_chungyak_check"]
        self.assertEqual(check.default_times, ("12:05", "16:05", "20:05"))
        self.assertEqual((check.max_daily_runs, check.min_interval_min), (3, 240))
        self.assertEqual(check.reject_hours, frozenset({0, 1, 2, 3, 4, 5, 6, 7, 22, 23}))
        self.assertEqual(len(check.default_times), check.max_daily_runs)
        for spec in (travel, check):
            with self.subTest(task_id=spec.task_id):
                self.assertTrue(QUIET_HOURS <= spec.reject_hours)
                self.assertFalse({int(t[:2]) for t in spec.default_times} & spec.reject_hours)

    def test_default_configs_pass_admin_guardrails(self):
        for task_id in PUBLISH_TASKS:
            with self.subTest(task_id=task_id):
                spec = TASK_CATALOG[task_id]
                cfg = sm.default_config(spec, enabled=True)
                normalized, errors, _warnings = sm.normalize_payload(task_id, cfg)
                self.assertEqual(errors, [])
                self.assertEqual(normalized["times_kst"], sorted(spec.default_times))

    def test_admin_guardrails_reject_night_slots_and_over_cap(self):
        _cfg, errors, _w = sm.normalize_payload("channel_travel_deal", {
            "enabled": True, "times_kst": ["23:00"], "days_mode": "DAILY", "weekdays": []})
        self.assertTrue(any("23:00" in e for e in errors))
        _cfg, errors, _w = sm.normalize_payload("channel_brief_am", {
            "enabled": True, "times_kst": ["08:05", "08:10"], "days_mode": "WEEKDAYS", "weekdays": []})
        self.assertTrue(any("하루 최대 1회" in e for e in errors))
        _cfg, errors, _w = sm.normalize_payload("channel_chungyak_check", {
            "enabled": True, "times_kst": ["12:05", "13:05"], "days_mode": "DAILY", "weekdays": []})
        self.assertTrue(any("최소 240분" in e for e in errors))

    def test_no_default_slot_falls_inside_channel_quiet_hours(self):
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                exprs = compile_cron_exprs(sm.default_config(TASK_CATALOG[task_id], enabled=True))
                self.assertTrue(exprs)
                self.assertFalse(cron_hours(exprs) & QUIET_HOURS)

    def test_reactions_poll_cadence_and_cap(self):
        spec = TASK_CATALOG["channel_reactions_poll"]
        exprs = compile_cron_exprs(sm.default_config(spec, enabled=True))
        self.assertEqual(exprs, ["20,50 8-21 * * *"])
        ce = sm.CronExpr.parse(exprs[0])
        runs_per_day = len(ce.hours) * len(ce.minutes)
        self.assertEqual(runs_per_day, 28)
        self.assertLessEqual(runs_per_day, spec.max_daily_runs)
        self.assertEqual(sm.task_kst_windows(spec), [])  # collect-only: no on-time send window
        self.assertIsNone(spec.kst_window)


class RunCronContractTests(unittest.TestCase):
    def test_every_group_a_task_has_a_case_block_before_default(self):
        script = run_cron_text()
        self.assertIn('case "$TASK" in', script)
        default_idx = script.index("    *)")
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                self.assertEqual(script.count(f"    {task_id})"), 1)
                self.assertLess(script.index(f"    {task_id})"), default_idx)
                self.assertGreater(script.index(f"    {task_id})"), script.index('case "$TASK" in'))

    def test_case_commands_match_catalog_argv(self):
        script = run_cron_text()
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                body = case_block(script, task_id)
                commands = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                self.assertEqual(len(commands), 1)
                expected = f'"$APP_DIR/venv/bin/python" {EXPECTED_ARGV[task_id]} >> "$LOG_FILE" 2>&1'
                self.assertEqual(commands[0], expected)
                self.assertEqual(" ".join(TASK_CATALOG[task_id].argv), EXPECTED_ARGV[task_id])

    def test_case_blocks_never_force_live_or_touch_webhooks(self):
        script = run_cron_text()
        for task_id in GROUP_A_TASKS:
            with self.subTest(task_id=task_id):
                body = case_block(script, task_id)
                code = "\n".join(ln for ln in body.splitlines() if not ln.strip().startswith("#"))
                self.assertNotIn("--confirm-live", code)
                self.assertNotIn("deleteWebhook", code)
                self.assertNotIn("STARTUP_INIT", code)
                self.assertNotIn("--demo", code)
                self.assertIn("--trigger CRON_TICK", code)


if __name__ == "__main__":
    unittest.main()
