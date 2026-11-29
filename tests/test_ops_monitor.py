"""Offline tests for the ops incident -> deduplicated auto_factory ticket loop (no network, no env)."""
from __future__ import annotations

import json
import sqlite3
import urllib.error
from pathlib import Path

import pytest

import auto_factory.ops_monitor as ops_mod
import auto_factory.supervisor as supervisor_mod
from auto_factory.db import CoordinatorDB, OPS_DEDUPE_TERMINAL_STATES, sha256_text
from auto_factory.ops_monitor import (
    MAX_HEALTHZ_BYTES,
    OpsHealthMonitor,
    default_fetcher,
    parse_healthz_incidents,
    validate_healthz_url,
)
from auto_factory.presets import PRESET_POLICY_VERSION, PRESETS

ADMIN = 424242
URL = "http://127.0.0.1:8002/healthz"


@pytest.fixture(autouse=True)
def _no_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeFetcher:
    def __init__(self, result=None):
        self.result = result if result is not None else healthy()
        self.calls: list[str] = []

    def __call__(self, url: str):
        self.calls.append(url)
        return self.result


def healthy(failed=(), crashed=False, enabled=True, status=None):
    payload = {"status": "HEALTHY", "failed_workers": list(failed), "bot_workers_enabled": enabled,
               "briefing_scheduler": {"is_running": True, "has_crashed": crashed}}
    code = status if status is not None else (503 if failed or crashed else 200)
    return code, payload, None


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def db(tmp_path, clock):
    d = CoordinatorDB(tmp_path / "coord.db", clock=clock)
    yield d
    d.close()


def make_monitor(db, fetcher, unlocked=(), wakes=None, **kw):
    kw.setdefault("interval_s", 0.0)
    kw.setdefault("cooldown_s", 100.0)
    return OpsHealthMonitor(db, ADMIN, unlocked_presets=unlocked, healthz_url=URL, fetcher=fetcher,
                            on_wake=(lambda: wakes.append(1)) if wakes is not None else None, **kw)


def set_task_state(db, tid, state):
    con = sqlite3.connect(db.path)
    try:
        con.execute("UPDATE tasks SET state=? WHERE id=?", (state, tid))
        con.commit()
    finally:
        con.close()


def set_qa_status(db, qa_id, status):
    con = sqlite3.connect(db.path)
    try:
        con.execute("UPDATE qa_requests SET status=? WHERE id=?", (status, qa_id))
        con.commit()
    finally:
        con.close()


def incident_state(db, key):
    raw = db.get_kv(f"ops_incident:{key}")
    return json.loads(raw) if raw is not None else None


# ------------------------------------------------------------------ 1. URL validation
@pytest.mark.parametrize("bad", ["file:///etc/passwd", "http://", "https:///healthz", "ftp://h/healthz", "",
                                 "javascript:alert(1)", "127.0.0.1:8002/healthz"])
def test_invalid_url_rejected(bad, db):
    with pytest.raises(ValueError):
        validate_healthz_url(bad)
    with pytest.raises(ValueError):
        OpsHealthMonitor(db, ADMIN, healthz_url=bad, fetcher=FakeFetcher())


def test_valid_urls_accepted():
    assert validate_healthz_url("http://127.0.0.1:8002/healthz") == "http://127.0.0.1:8002/healthz"
    assert validate_healthz_url("https://example.invalid/healthz") == "https://example.invalid/healthz"


# ------------------------------------------------------------------ 2. payload validation
class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_default_fetcher_parses_200_and_503_json(monkeypatch):
    body = json.dumps({"bot_workers_enabled": True}).encode()
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", lambda req, timeout: _Resp(200, body))
    assert default_fetcher(URL) == (200, {"bot_workers_enabled": True}, None)

    import io

    def raise_503(req, timeout):
        raise urllib.error.HTTPError(URL, 503, "x", {}, io.BytesIO(body))
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", raise_503)
    assert default_fetcher(URL) == (503, {"bot_workers_enabled": True}, None)

    def raise_503_html(req, timeout):
        raise urllib.error.HTTPError(URL, 503, "x", {}, io.BytesIO(b"<html>down</html>"))
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", raise_503_html)
    assert default_fetcher(URL) == (503, None, "invalid_json")


def test_default_fetcher_errors(monkeypatch):
    big = b'{"a": "' + b"x" * (MAX_HEALTHZ_BYTES + 10) + b'"}'
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", lambda req, timeout: _Resp(200, big))
    assert default_fetcher(URL) == (200, None, "payload_too_large")
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", lambda req, timeout: _Resp(200, b"[1, 2]"))
    assert default_fetcher(URL) == (200, None, "invalid_json")

    def boom(req, timeout):
        raise urllib.error.URLError("refused")
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", boom)
    assert default_fetcher(URL) == (0, None, "URLError")

    def timeout(req, timeout):
        raise TimeoutError()
    monkeypatch.setattr(ops_mod.urllib.request, "urlopen", timeout)
    assert default_fetcher(URL) == (0, None, "TimeoutError")


def _sched(crashed=False):
    return {"has_crashed": crashed}


@pytest.mark.parametrize("status,payload,err", [
    (0, None, "URLError"),                                   # network error
    (503, None, "invalid_json"),                             # 503 HTML
    (200, None, "payload_too_large"),                        # oversized
    (200, [1, 2], None),                                     # non-dict JSON
    (500, {"bot_workers_enabled": True, "failed_workers": [], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": "true", "failed_workers": [], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": 1, "failed_workers": [], "briefing_scheduler": _sched()}, None),
    (200, {"failed_workers": [], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": "brief_bot", "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": [1], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": [""], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": ["x" * 65], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": ["bad id!"], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": ["a:b"], "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": ["b"] * 51, "briefing_scheduler": _sched()}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": []}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": [], "briefing_scheduler": {}}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": [], "briefing_scheduler": {"has_crashed": 0}}, None),
    (200, {"bot_workers_enabled": True, "failed_workers": [], "briefing_scheduler": "ok"}, None),
])
def test_invalid_probe_is_unreachable(status, payload, err):
    incidents = parse_healthz_incidents(status, payload, err)
    assert [k for k, _ in incidents] == ["unreachable"]


def test_parse_valid_payloads():
    assert parse_healthz_incidents(*healthy()) == []
    assert parse_healthz_incidents(*healthy(enabled=False, failed=["brief_bot"], crashed=True)) == []
    keys = [k for k, _ in parse_healthz_incidents(*healthy(failed=["brief_bot", "brief_bot", "x.y-z"],
                                                           crashed=True))]
    assert keys == ["worker_down:brief_bot", "worker_down:x.y-z", "scheduler_crashed"]


# ------------------------------------------------------------------ 3. threshold & throttle
def test_two_consecutive_failures_and_interval_throttle(db, clock):
    f = FakeFetcher(healthy(crashed=True))
    m = make_monitor(db, f, interval_s=300.0)
    r1 = m.tick()
    assert r1["incidents"] == ["scheduler_crashed"] and r1["tickets"] == []
    assert incident_state(db, "scheduler_crashed")["consecutive_failures"] == 1
    assert db.list_qa_requests() == []
    clock.t += 299
    assert m.tick() == {"skipped": "interval"}
    assert len(f.calls) == 1
    clock.t += 1
    r2 = m.tick()
    assert len(f.calls) == 2
    assert len(r2["tickets"]) == 1 and r2["tickets"][0]["kind"] == "qa" and r2["tickets"][0]["created"]
    assert incident_state(db, "scheduler_crashed")["consecutive_failures"] == 2


def test_recovery_between_failures_resets_streak(db, clock):
    f = FakeFetcher(healthy(crashed=True))
    m = make_monitor(db, f)
    m.tick()
    f.result = healthy()
    m.tick()
    assert incident_state(db, "scheduler_crashed")["consecutive_failures"] == 0
    f.result = healthy(crashed=True)
    m.tick()
    assert db.list_qa_requests() == []


# ------------------------------------------------------------------ 4. routing
@pytest.mark.parametrize("bot_id,alias", sorted(ops_mod._BOT_ID_TO_PRESET.items()))
def test_unlocked_worker_down_creates_exact_preset_task(db, bot_id, alias):
    assert alias in PRESETS
    m = make_monitor(db, FakeFetcher(healthy(failed=[bot_id])), unlocked=[alias])
    m.tick()
    r = m.tick()
    [t] = r["tickets"]
    assert t["kind"] == "task" and t["created"] is True
    task = db.get_task(t["id"])
    p = PRESETS[alias]
    assert task["risk_level"] == "L2" == p.min_risk
    assert task["state"] == "RECEIVED"
    assert task["allowed_paths"] == list(p.allowed_paths)
    assert task["acceptance_spec"] == {"pytest": list(p.tests), "preset": p.alias,
                                       "preset_policy": PRESET_POLICY_VERSION}
    from auto_factory.worker import PipelineWorker
    assert PipelineWorker._preset_binding_error(task) == ""
    assert db.list_qa_requests() == []
    assert task["request_hash"] == sha256_text(f"ops:worker_down:{bot_id}:ep1")


@pytest.mark.parametrize("result,key,alias", [
    (healthy(failed=["brief_bot"]), "worker_down:brief_bot", "brief"),        # locked preset
    (healthy(failed=["mystery_bot"]), "worker_down:mystery_bot", None),      # unknown bot
    (healthy(crashed=True), "scheduler_crashed", None),
    ((0, None, "URLError"), "unreachable", None),
])
def test_other_incidents_create_read_only_qa(db, result, key, alias):
    m = make_monitor(db, FakeFetcher(result), unlocked=["travel"])
    m.tick()
    m.tick()
    assert db.list_tasks() == []
    [qa] = db.list_qa_requests()
    assert qa["chat_id"] == ADMIN and qa["preset_alias"] == alias and qa["status"] == "PENDING"
    assert qa["request_hash"] == sha256_text(f"ops:{key}:ep1")
    assert key in qa["question"]


# ------------------------------------------------------------------ 5. dedupe
@pytest.mark.parametrize("state", ["RECEIVED", "AWAITING_START_AUTH", "AWAITING_MERGE", "GUARDRAIL_BLOCKED",
                                   "CANCEL_REQUESTED", "IMPLEMENTING", "SINGLE_PROVIDER_REVIEW_REQUIRED"])
def test_active_task_dedupes(db, clock, state):
    m = make_monitor(db, FakeFetcher(healthy(failed=["kids_bot"])), unlocked=["kids"])
    m.tick()
    [t] = m.tick()["tickets"]
    set_task_state(db, t["id"], state)
    for _ in range(5):
        clock.t += 10_000  # well past cooldown
        assert m.tick()["tickets"] == []
    assert len(db.list_tasks()) == 1
    st = incident_state(db, "worker_down:kids_bot")
    assert st["episode"] == 1 and st["consecutive_failures"] == 7


@pytest.mark.parametrize("status", ["PENDING", "RUNNING"])
def test_active_qa_dedupes(db, clock, status):
    m = make_monitor(db, FakeFetcher(healthy(crashed=True)))
    m.tick()
    [t] = m.tick()["tickets"]
    set_qa_status(db, t["id"], status)
    for _ in range(3):
        clock.t += 10_000
        assert m.tick()["tickets"] == []
    assert len(db.list_qa_requests()) == 1


# ------------------------------------------------------------------ 6. episodes, crash safety, reset
@pytest.mark.parametrize("state", sorted(OPS_DEDUPE_TERMINAL_STATES))
def test_episode_after_terminal_task_and_cooldown(db, clock, state):
    m = make_monitor(db, FakeFetcher(healthy(failed=["yolo_bot"])), unlocked=["yolo"], cooldown_s=1000.0)
    m.tick()
    [t1] = m.tick()["tickets"]
    set_task_state(db, t1["id"], state)
    clock.t += 999
    assert m.tick()["tickets"] == []  # terminal but cooldown not elapsed
    clock.t += 1
    [t2] = m.tick()["tickets"]
    assert t2["created"] and t2["id"] != t1["id"]
    assert db.get_task(t2["id"])["request_hash"] == sha256_text("ops:worker_down:yolo_bot:ep2")
    assert incident_state(db, "worker_down:yolo_bot")["episode"] == 2


@pytest.mark.parametrize("status", ["ANSWERED", "FAILED", "EXPIRED"])
def test_episode_after_terminal_qa_and_cooldown(db, clock, status):
    m = make_monitor(db, FakeFetcher((0, None, "URLError")), cooldown_s=500.0)
    m.tick()
    [q1] = m.tick()["tickets"]
    set_qa_status(db, q1["id"], status)
    clock.t += 100
    assert m.tick()["tickets"] == []
    clock.t += 400
    [q2] = m.tick()["tickets"]
    assert q2["created"] and q2["id"] != q1["id"]
    assert db.get_qa_request(q2["id"])["request_hash"] == sha256_text("ops:unreachable:ep2")


def test_ticket_builder_crash_rolls_back(db):
    def bad_builder(idem):
        raise RuntimeError("boom")
    db.record_ops_incident("scheduler_crashed", "x", ticket_builder=bad_builder)
    assert incident_state(db, "scheduler_crashed")["consecutive_failures"] == 1
    with pytest.raises(RuntimeError):
        db.record_ops_incident("scheduler_crashed", "x", ticket_builder=bad_builder)
    st = incident_state(db, "scheduler_crashed")
    assert st["consecutive_failures"] == 1 and st["last_ticket_id"] is None
    assert db.list_tasks() == [] and db.list_qa_requests() == []

    def bad_task(idem):  # invalid spec inside the tx -> nothing persisted
        return "task", {"request": "x", "risk_level": "L9", "allowed_paths": [], "acceptance_spec": {}}
    with pytest.raises(ValueError):
        db.record_ops_incident("scheduler_crashed", "x", ticket_builder=bad_task)
    assert incident_state(db, "scheduler_crashed")["consecutive_failures"] == 1 and db.list_tasks() == []


@pytest.mark.parametrize("raw", ["{not json", "[1,2]", "null", '"str"',
                                 '{"consecutive_failures": "x", "episode": -3}'])
def test_corrupt_kv_is_reset_safely(db, raw):
    db.set_kv("ops_incident:scheduler_crashed", raw)
    m = make_monitor(db, FakeFetcher(healthy(crashed=True)))
    m.tick()
    st = incident_state(db, "scheduler_crashed")
    assert st["consecutive_failures"] == 1 and st["episode"] == 1
    [t] = m.tick()["tickets"]
    assert t["created"] and db.get_qa_request(t["id"])["request_hash"] == sha256_text("ops:scheduler_crashed:ep1")


def test_reset_ops_incidents_across_restart(tmp_path, clock):
    path = tmp_path / "coord.db"
    db1 = CoordinatorDB(path, clock=clock)
    m1 = make_monitor(db1, FakeFetcher(healthy(failed=["weird_new_bot"])))
    m1.tick()
    m1.tick()
    [qa] = db1.list_qa_requests()
    db1.set_kv("ops_incident:corrupt", "{oops")
    db1.close()

    db2 = CoordinatorDB(path, clock=clock)  # "restart"
    try:
        assert set(db2.list_kv("ops_incident:")) == {"ops_incident:worker_down:weird_new_bot",
                                                      "ops_incident:corrupt"}
        m2 = make_monitor(db2, FakeFetcher(healthy()))
        r = m2.tick()
        assert r["reset"] == 2
        st = incident_state(db2, "worker_down:weird_new_bot")
        assert st["consecutive_failures"] == 0
        assert st["episode"] == 1 and st["last_ticket_id"] == qa["id"] and st["last_ticket_kind"] == "qa"
        assert incident_state(db2, "corrupt")["consecutive_failures"] == 0
        assert m2.tick()["reset"] == 0  # idempotent
    finally:
        db2.close()


def test_list_kv_escapes_like_wildcards(db):
    db.set_kv("a_b:1", "x")
    db.set_kv("axb:1", "y")
    db.set_kv("a%b:1", "z")
    db.set_kv("a\\b:1", "w")
    db.set_kv("A_B:1", "upper")
    assert db.list_kv("a_b") == {"a_b:1": "x"}  # no wildcard, no ASCII case-folding
    assert db.list_kv("a%b") == {"a%b:1": "z"}
    assert db.list_kv("a\\b") == {"a\\b:1": "w"}
    assert list(db.list_kv("a")) == sorted(["a_b:1", "axb:1", "a%b:1", "a\\b:1"])


# ------------------------------------------------------------------ 7. on_wake
def test_on_wake_only_when_created(db, clock):
    wakes: list[int] = []
    m = make_monitor(db, FakeFetcher(healthy(failed=["brief_bot"])), unlocked=["brief"], wakes=wakes)
    m.tick()
    assert wakes == []  # below threshold
    m.tick()
    assert wakes == [1]  # created
    m.tick()
    assert wakes == [1]  # deduped, nothing created
    # Pre-existing idempotent ticket (same ep key) -> returned with created=False -> no wake.
    db.create_qa_request(ADMIN, None, "pre-existing", sha256_text("ops:scheduler_crashed:ep1"))
    m.fetcher = FakeFetcher(healthy(crashed=True))
    m.tick()
    m.tick()
    assert incident_state(db, "scheduler_crashed")["last_ticket_id"] is not None
    assert wakes == [1]


def test_on_wake_not_called_when_db_fails(db):
    wakes: list[int] = []
    m = make_monitor(db, FakeFetcher(healthy(crashed=True)), wakes=wakes)

    def broken(*a, **kw):
        raise sqlite3.OperationalError("database is locked")
    m.tick()
    db.record_ops_incident = broken
    with pytest.raises(sqlite3.OperationalError):
        m.tick()
    assert wakes == []


# ------------------------------------------------------------------ 8. supervisor / demo isolation
def _sup(tmp_path, **kw):
    return supervisor_mod.Supervisor(
        repo=tmp_path, db_path=tmp_path / "state" / "coord.db", artifacts_dir=tmp_path / "a",
        worktrees_dir=tmp_path / "w", stop_flag=tmp_path / "STOP.flag", transport=object(),
        admin_chat_id=ADMIN, adapters={}, **kw)


def test_supervisor_ignores_env_url(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_FACTORY_OPS_HEALTHZ_URL", URL)
    sup = _sup(tmp_path)
    assert sup.ops_healthz_url is None and sup.ops_monitor is None
    sup.ops_tick()  # no monitor -> no-op


def test_run_demo_ignores_env_url(monkeypatch):
    monkeypatch.setenv("AUTO_FACTORY_OPS_HEALTHZ_URL", URL)
    seen: list[supervisor_mod.Supervisor] = []

    class _Abort(Exception):
        pass

    class Recording(supervisor_mod.Supervisor):
        def __init__(self, **kw):
            super().__init__(**kw)
            seen.append(self)
            raise _Abort()

    monkeypatch.setattr(supervisor_mod, "Supervisor", Recording)
    with pytest.raises(_Abort):
        supervisor_mod.run_demo(out=lambda s: None)
    assert len(seen) == 1 and seen[0].ops_healthz_url is None and seen[0].ops_monitor is None


class _FakeWorker:
    max_tasks_per_cycle = 1

    def __init__(self):
        self.cycles = 0

    def run_cycle(self):
        self.cycles += 1
        return {"processed": []}


def _loop_sup(tmp_path, db, fetcher):
    sup = _sup(tmp_path, max_cycles=1, idle_sleep=0.0)
    sup.worker = _FakeWorker()
    sup.ops_monitor = make_monitor(db, fetcher)
    return sup


def test_stop_flag_suppresses_monitor(tmp_path, db):
    f = FakeFetcher(healthy(crashed=True))
    sup = _loop_sup(tmp_path, db, f)
    sup.stop_flag.write_text("stop", encoding="utf-8")
    sup._worker_loop()
    assert sup.worker.cycles == 1 and f.calls == []

    sup.stop_flag.unlink()
    sup2 = _loop_sup(tmp_path, db, f)
    sup2._worker_loop()
    assert sup2.worker.cycles == 1 and f.calls == [URL]


def test_stop_event_suppresses_monitor(tmp_path, db):
    f = FakeFetcher(healthy(crashed=True))
    sup = _loop_sup(tmp_path, db, f)
    sup.stop_event.set()
    sup.ops_tick()
    assert f.calls == []
    assert sup.ops_monitor.tick(stop_requested=True) == {"skipped": "stopped"}


def test_monitor_exception_is_logged_not_raised(tmp_path, db):
    logs: list[str] = []

    def boom(url):
        raise RuntimeError("secret detail")
    sup = _loop_sup(tmp_path, db, boom)
    sup.log = logs.append
    sup._worker_loop()
    assert sup.worker.cycles == 1
    assert logs == ["ops_monitor failed: RuntimeError"]


def test_supervisor_open_wires_monitor(tmp_path, monkeypatch):
    """open() builds the monitor with worker_db / unlocked presets / wake_event (bot+worker stubbed)."""
    class _Stub:
        def __init__(self, *a, **kw):
            pass

        def boot(self):
            return {}

        def recover_on_boot(self):
            return []

        def close(self):
            pass

    monkeypatch.setattr(supervisor_mod, "DevBot", _Stub)
    monkeypatch.setattr(supervisor_mod, "PipelineWorker", _Stub)
    (tmp_path / "state").mkdir()
    f = FakeFetcher(healthy(failed=["travel_bot"]))
    sup = _sup(tmp_path, ops_healthz_url=URL, ops_monitor_interval=0.0, ops_fetcher=f,
               bot_kwargs={"unlocked_presets": frozenset({"travel"})})
    try:
        sup.open()
        mon = sup.ops_monitor
        assert mon is not None and mon.db is sup.worker_db and mon.unlocked_presets == {"travel"}
        assert mon.healthz_url == URL and mon.fetcher is f
        mon.cooldown_s = 0.0
        sup.ops_tick()
        sup.wake_event.clear()
        sup.ops_tick()
        assert sup.wake_event.is_set()
        [t] = sup.worker_db.list_tasks()
        assert t["acceptance_spec"]["preset"] == "travel"
    finally:
        sup.close()
