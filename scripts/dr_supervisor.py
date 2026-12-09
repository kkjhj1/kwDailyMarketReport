#!/usr/bin/env python3
"""DR supervisor: runs ``TASK_CATALOG`` structured TaskSpecs against an isolated ``DR_DATA_DIR`` stage.

Safety model (fail-closed, see scratch/gpt_architecture_dr_design.md items 3/5/6/7):

- **Dry-run by default.** Live mode needs ``--live`` AND ``--confirm-fenced``. Dry-run executes only
  ``TaskSpec.dry_run_argv`` (never ``--confirm-live``) with every ``*TOKEN*`` env var blanked.
- **Fencing gate.** Oracle ``/healthz`` is probed first; ANY HTTP answer (200 healthy, 503 degraded, ...)
  means the primary is alive -> ``SPLIT_BRAIN_RISK`` abort. Only an unreachable primary passes.
- **Snapshot gate.** ``manifest.json`` must be ``COMPLETE`` and every DB must match its SHA-256.
- **UNKNOWN_WINDOW gate (live sends).** Needs ``--outage-start-kst``. A send slot overlapping the blind
  interval ``(snapshot finished_at_kst, outage start)`` or a bot whose stage ledger holds UNKNOWN/PARTIAL/
  FAILED rows for the outage day is blocked: the primary may already have sent it.
- **On-time window only.** Live sends run only inside the task's 15-minute (or explicit ``kst_window``)
  slot; never compensatory. ``--loop`` additionally never fires a slot that opened before the loop
  started (no STARTUP_INIT catch-up).
- **Scheduler ownership.** ``DR_SCHEDULER_MODE``: ``disabled`` -> nothing runs; ``internal`` ->
  brief_bot (internal-daemon) tasks are refused; ``external`` -> all tasks allowed. Invalid -> abort.

Commands are ``[sys.executable, <repo>/<runner>.py, *args]`` (``shell=False``, zero bash parsing), so a
new bot task added to ``TASK_CATALOG`` is discovered automatically.

Usage:
    python scripts/dr_supervisor.py --manifest dr_backups/<ts>/manifest.json --dr-data-dir dr_stage
    python scripts/dr_supervisor.py ... --task travel_watches            # dry-run one task
    python scripts/dr_supervisor.py ... --loop                           # dry-run scheduler loop
    python scripts/dr_supervisor.py ... --loop --live --confirm-fenced --outage-start-kst 2026-12-09T07:40
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dr_backup  # noqa: E402
from market_brief.bot_runtime_registry import ALERTS_DB_FILENAME, BOT_RUNTIME_REGISTRY  # noqa: E402
from market_brief.schedule_manager import (  # noqa: E402
    KST,
    SETTING_KEY,
    TASK_CATALOG,
    CronExpr,
    TaskSpec,
    compile_cron_exprs,
    default_config,
    validate_task_catalog,
)

DEFAULT_ORACLE_HEALTHZ_URL = "http://161.33.196.211:8002/healthz"
VALID_SCHEDULER_MODES = ("internal", "external", "disabled")

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BLOCKED = 3
EXIT_TASK_FAILED = 4

# Stage-ledger tables per bot (status column, time column). Mirrors market_brief.ops_watchdog.LEDGERS.
LEDGER_SPECS: tuple[tuple[str, Optional[str], str, str, str], ...] = (
    ("brief_bot", None, "delivery_jobs", "status", "started_at"),
    ("brief_bot", None, "delivery_job_recipients", "status", "updated_at"),
    ("brief_bot", None, "market_watch_deliveries", "status", "updated_at"),
    ("travel_bot", None, "travel_watch_deliveries", "status", "updated_at"),
    ("admission_bot", None, "admission_dispatch_logs", "status", "dispatched_at"),
    ("chungyak_bot", "chungyak_brief.sqlite3", "chungyak_deliveries", "status", "updated_at"),
    ("kids_bot", "kids_compass.sqlite3", "kids_notification_deliveries", "status", "delivered_at"),
    ("silver_bot", "silver_care.sqlite3", "silver_dispatch_log", "status", "sent_at"),
    ("yolo_bot", "yolo_brief.sqlite3", "yolo_dispatch_logs", "sent_status", "sent_at"),
)
_TOKEN_ENV_RE = re.compile(r"TOKEN", re.IGNORECASE)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class GateError(RuntimeError):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


# =========================================================================
# Scheduler mode
# =========================================================================


def resolve_mode(environ: Optional[Mapping[str, str]] = None) -> str:
    """Same contract as ``market_brief.briefing_scheduler.resolve_scheduler_mode`` (unset -> internal)."""
    env = os.environ if environ is None else environ
    raw = str(env.get("DR_SCHEDULER_MODE", "") or "").strip().lower()
    if not raw:
        return "internal"
    if raw not in VALID_SCHEDULER_MODES:
        raise GateError("INVALID_SCHEDULER_MODE", f"DR_SCHEDULER_MODE={raw!r} (expected {', '.join(VALID_SCHEDULER_MODES)})")
    return raw


# =========================================================================
# Fencing
# =========================================================================


@dataclass
class FenceResult:
    reachable: bool
    status: Optional[int]
    detail: str


def probe_oracle_health(url: str, timeout: float = 5.0, opener: Callable[..., Any] = urllib.request.urlopen) -> FenceResult:
    req = urllib.request.Request(url, headers={"User-Agent": "dr-supervisor/1.0"}, method="GET")
    try:
        with opener(req, timeout=timeout) as resp:
            return FenceResult(True, int(getattr(resp, "status", 200) or 200), "HTTP answer")
    except urllib.error.HTTPError as exc:  # 503 DEGRADED etc.: the primary is still alive
        return FenceResult(True, int(exc.code), f"HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return FenceResult(False, None, f"unreachable: {exc}")


def fencing_gate(url: str, probe: Callable[[str], FenceResult] = probe_oracle_health) -> FenceResult:
    result = probe(url)
    if result.reachable:
        raise GateError(
            "SPLIT_BRAIN_RISK",
            f"Oracle primary answered {url} (HTTP {result.status}); fence/stop it before running DR",
        )
    return result


# =========================================================================
# Snapshot / UNKNOWN_WINDOW
# =========================================================================


def parse_kst(text: str) -> datetime:
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty KST timestamp")
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00") if raw.endswith("Z") else raw)
    return dt.replace(tzinfo=KST) if dt.tzinfo is None else dt.astimezone(KST)


@dataclass
class SnapshotInfo:
    manifest_path: Path
    finished_at: datetime
    snapshot_id: str


def load_snapshot(manifest_path: Path) -> SnapshotInfo:
    manifest_path = Path(manifest_path)
    errors = dr_backup.verify_manifest(manifest_path)
    if errors:
        raise GateError("MANIFEST_INVALID", "; ".join(errors))
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    try:
        finished = parse_kst(data.get("finished_at_kst", ""))
    except ValueError as exc:
        raise GateError("MANIFEST_INVALID", f"finished_at_kst: {exc}") from exc
    return SnapshotInfo(manifest_path, finished, str(data.get("snapshot_id", "")))


def _ro_connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)


def scan_delivery_ledgers(data_dir: Path, since_kst: datetime) -> dict[str, dict[str, int]]:
    """Per-bot status counts on the stage ledgers since ``since_kst``.

    The lower bound is the UTC rendering of ``since_kst`` (9h earlier than a KST rendering), so rows are
    included whether a ledger stores UTC or KST text -> conservative (over-inclusive) by design.
    """
    bound = (since_kst.astimezone(KST) - timedelta(hours=9)).strftime("%Y-%m-%d %H:%M:%S")
    out: dict[str, dict[str, int]] = {}
    for bot_id, db_file, table, status_col, time_col in LEDGER_SPECS:
        if not all(_IDENT_RE.match(x) for x in (table, status_col, time_col)):
            continue
        path = Path(data_dir) / (db_file or ALERTS_DB_FILENAME)
        if not path.is_file():
            continue
        try:
            conn = _ro_connect(path)
        except sqlite3.Error:
            continue
        try:
            exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            if not exists:
                continue
            cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
            if status_col not in cols or time_col not in cols:
                continue
            rows = conn.execute(
                f'SELECT UPPER(COALESCE("{status_col}", \'\')), COUNT(*) FROM "{table}" '
                f'WHERE REPLACE(COALESCE("{time_col}", \'\'), \'T\', \' \') >= ? GROUP BY 1',
                (bound,),
            ).fetchall()
        except sqlite3.Error:
            continue
        finally:
            conn.close()
        bucket = out.setdefault(bot_id, {})
        for status, count in rows:
            bucket[str(status)] = bucket.get(str(status), 0) + int(count)
    return out


def ledger_block_reason(bot_id: str, ledgers: Mapping[str, Mapping[str, int]]) -> Optional[str]:
    counts = ledgers.get(bot_id) or {}
    unknown = {s: c for s, c in counts.items() if ("UNKNOWN" in s or "PARTIAL" in s) and c}
    if unknown:
        return f"UNKNOWN_WINDOW: {bot_id} stage ledger has {unknown} on the outage day"
    failed = {s: c for s, c in counts.items() if "FAIL" in s and c}
    if failed:
        return f"LEDGER_FAILED: {bot_id} stage ledger has {failed} (no compensatory resend)"
    return None


# =========================================================================
# Schedule configs & on-time slots
# =========================================================================


def load_schedule_configs(data_dir: Path) -> Optional[dict[str, dict[str, Any]]]:
    """Admin canonical ``bot_schedules`` from the stage platform DB (None if absent/unreadable)."""
    path = Path(data_dir) / ALERTS_DB_FILENAME
    if not path.is_file():
        return None
    try:
        conn = _ro_connect(path)
        try:
            row = conn.execute("SELECT setting_value FROM system_settings WHERE setting_key = ?", (SETTING_KEY,)).fetchone()
        finally:
            conn.close()
        data = json.loads(row[0]) if row and row[0] else None
    except (sqlite3.Error, ValueError, TypeError):
        return None
    tasks = data.get("tasks") if isinstance(data, dict) else None
    return {k: v for k, v in tasks.items() if isinstance(v, dict)} if isinstance(tasks, dict) else None


def effective_config(spec: TaskSpec, canonical: Optional[Mapping[str, Mapping[str, Any]]]) -> Optional[dict[str, Any]]:
    """Enabled schedule for ``spec`` or None. Admin-editable tasks follow the stage canonical (absent -> OFF,
    exactly like production where catalog tasks default to OFF); internal-daemon dual-path tasks fall back
    to their catalog defaults. MANUAL_ONLY tasks never have an automatic schedule."""
    if spec.delivery_mode == "manual":
        return None
    cfg = (canonical or {}).get(spec.task_id)
    if cfg is not None:
        return dict(cfg) if cfg.get("enabled") else None
    if spec.control_mode == "READ_ONLY_DUAL_PATH":
        return default_config(spec, enabled=True)
    return None


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime


def due_slot(spec: TaskSpec, cfg: Optional[Mapping[str, Any]], now: datetime) -> Optional[Slot]:
    """The on-time slot containing ``now`` (KST), honouring the cron day fields and ``kst_window``."""
    now = now.astimezone(KST)
    exprs = compile_cron_exprs(dict(cfg)) if cfg else []
    if not exprs and spec.delivery_mode == "manual" and spec.kst_window is not None:
        # Manual tasks: explicit window on its catalog days only.
        lo, hi = spec.kst_window
        day_ok = now.weekday() < 5 if spec.days_mode == "WEEKDAYS" else True
        start = now.replace(hour=lo // 60, minute=lo % 60, second=0, microsecond=0)
        end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=hi)
        return Slot(start, end) if day_ok and start <= now < end else None
    best: Optional[Slot] = None
    for expr in exprs:
        try:
            ce = CronExpr.parse(expr)
        except ValueError:
            continue
        for back in range(0, 16):
            cand = (now - timedelta(minutes=back)).replace(second=0, microsecond=0)
            if cand.date() != now.date() or not ce.matches_date(cand.date()):
                continue
            if cand.hour not in ce.hours or cand.minute not in ce.minutes:
                continue
            minute_of_day = cand.hour * 60 + cand.minute
            if spec.kst_window is not None:
                lo, hi = spec.kst_window
                if not (lo <= minute_of_day < hi):
                    continue
                end_min = min(minute_of_day + 15, hi)
            else:
                end_min = minute_of_day + 15
            start = cand
            end = cand.replace(hour=0, minute=0) + timedelta(minutes=end_min)
            if start <= now < end and (best is None or start > best.start):
                best = Slot(start, end)
    return best


# =========================================================================
# Decisions
# =========================================================================


@dataclass
class Decision:
    task_id: str
    allowed: bool
    code: str
    detail: str = ""
    slot: Optional[Slot] = None

    def to_public(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "allowed": self.allowed,
            "code": self.code,
            "detail": self.detail,
            "slot_start_kst": self.slot.start.isoformat(timespec="minutes") if self.slot else None,
        }


def evaluate_task(
    spec: TaskSpec,
    *,
    now: datetime,
    live: bool,
    mode: str,
    snapshot: Optional[SnapshotInfo],
    outage_start: Optional[datetime],
    ledgers: Mapping[str, Mapping[str, int]],
    canonical: Optional[Mapping[str, Mapping[str, Any]]],
    loop_started_at: Optional[datetime] = None,
) -> Decision:
    tid = spec.task_id
    if mode == "disabled":
        return Decision(tid, False, "MODE_DISABLED", "DR_SCHEDULER_MODE=disabled")
    if mode == "internal" and spec.internal_managed:
        return Decision(tid, False, "INTERNAL_MANAGED", "DR_SCHEDULER_MODE=internal: the in-process daemon owns this task")
    in_loop = loop_started_at is not None
    if in_loop and spec.delivery_mode == "manual":
        return Decision(tid, False, "MANUAL_ONLY", "manual task is never auto-run by --loop")

    slot: Optional[Slot] = None
    if in_loop:
        slot = due_slot(spec, effective_config(spec, canonical), now)
        if slot is None:
            return Decision(tid, False, "NOT_DUE")
        if slot.start < loop_started_at:
            return Decision(tid, False, "STARTUP_INIT_SUPPRESSED", "slot opened before the supervisor started", slot)

    if not live:
        return Decision(tid, True, "DRY_RUN", "dry_run_argv only, tokens blanked", slot)
    if snapshot is None:
        return Decision(tid, False, "UNKNOWN_WINDOW", "verified manifest required for live runs", slot)
    if spec.delivery_mode == "collect":
        return Decision(tid, True, "LIVE_COLLECT", "no Telegram sends", slot)

    if slot is None:
        live_cfg = (canonical or {}).get(tid)
        if live_cfg is not None and not live_cfg.get("enabled"):
            return Decision(tid, False, "SCHEDULE_DISABLED", "task is disabled in the snapshot's admin schedule")
        cfg = effective_config(spec, canonical) or default_config(spec, enabled=True)
        slot = due_slot(spec, cfg, now)
        if slot is None:
            return Decision(tid, False, "OUT_OF_WINDOW", "outside the on-time window (no compensatory send)")
    if outage_start is None:
        return Decision(tid, False, "UNKNOWN_WINDOW", "--outage-start-kst is required for live sends", slot)
    if outage_start > now:
        return Decision(tid, False, "UNKNOWN_WINDOW", "outage start is in the future", slot)
    if snapshot.finished_at > outage_start:
        return Decision(tid, False, "UNKNOWN_WINDOW", "snapshot finished after the declared outage start", slot)
    if slot.start < outage_start and slot.end > snapshot.finished_at:
        return Decision(
            tid,
            False,
            "UNKNOWN_WINDOW",
            f"slot {slot.start:%H:%M} overlaps the blind interval {snapshot.finished_at:%m-%d %H:%M}~{outage_start:%m-%d %H:%M} KST",
            slot,
        )
    reason = ledger_block_reason(spec.bot_id, ledgers)
    if reason:
        return Decision(tid, False, reason.split(":", 1)[0], reason, slot)
    return Decision(tid, True, "LIVE_OK", "", slot)


# =========================================================================
# Execution
# =========================================================================


def resolve_binding_env(data_dir: Path, spec: Optional[TaskSpec] = None) -> dict[str, str]:
    """Every registry DB env var + the task's ``db_bindings`` -> absolute paths inside ``data_dir``."""
    data_dir = Path(data_dir).resolve()
    env: dict[str, str] = {"ALERTS_DB_PATH": str(data_dir / ALERTS_DB_FILENAME)}
    for rspec in BOT_RUNTIME_REGISTRY.values():
        if rspec.db_env_var:
            env[rspec.db_env_var] = str(data_dir / (rspec.db_filename or ALERTS_DB_FILENAME))
    for binding in (spec.db_bindings if spec else ()):
        key, _, fname = binding.partition("=")
        if key and fname and Path(fname).name == fname:
            env[key] = str(data_dir / fname)
    return env


def build_child_env(
    data_dir: Path, spec: TaskSpec, *, dry_run: bool, base_env: Optional[Mapping[str, str]] = None
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    data_dir = Path(data_dir).resolve()
    env["DR_DATA_DIR"] = str(data_dir)
    if not env.get("REPORTS_DIR", "").strip():
        env["REPORTS_DIR"] = str(data_dir / "reports")
    env.update(resolve_binding_env(data_dir, spec))
    env["PYTHONIOENCODING"] = "utf-8"
    if dry_run:
        for key in list(env):
            if _TOKEN_ENV_RE.search(key):
                env[key] = ""
        env["TELEGRAM_BOT_TOKEN"] = ""
        env["OPS_WATCHDOG_DRY_RUN"] = "1"
    return env


def build_commands(spec: TaskSpec, *, dry_run: bool, python: str = sys.executable) -> list[list[str]]:
    main = spec.dry_run_argv if dry_run else spec.argv
    if not main:
        raise GateError("TASK_SPEC_INVALID", f"{spec.task_id}: missing {'dry_run_argv' if dry_run else 'argv'}")
    cmds = [[python, str(REPO_ROOT / a[0]), *a[1:]] for a in (*spec.pre_argv, main)]
    if dry_run and any("--confirm-live" in c for c in cmds):
        raise GateError("TASK_SPEC_INVALID", f"{spec.task_id}: dry-run command contains --confirm-live")
    return cmds


def run_task(
    spec: TaskSpec,
    *,
    data_dir: Path,
    dry_run: bool,
    run_fn: Callable[..., Any] = subprocess.run,
    timeout: float = 1800.0,
) -> int:
    env = build_child_env(data_dir, spec, dry_run=dry_run)
    for cmd in build_commands(spec, dry_run=dry_run):
        _emit({"event": "RUN", "task_id": spec.task_id, "dry_run": dry_run, "argv": cmd[1:]})
        proc = run_fn(cmd, cwd=str(REPO_ROOT), env=env, shell=False, timeout=timeout, check=False)
        rc = int(getattr(proc, "returncode", 1))
        if rc != 0:
            _emit({"event": "TASK_FAILED", "task_id": spec.task_id, "returncode": rc})
            return rc
    return 0


def _emit(payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=True, default=str), flush=True)


# =========================================================================
# Supervisor
# =========================================================================


@dataclass
class Supervisor:
    data_dir: Path
    live: bool
    mode: str
    snapshot: Optional[SnapshotInfo]
    outage_start: Optional[datetime]
    healthz_url: str = DEFAULT_ORACLE_HEALTHZ_URL
    probe: Callable[[str], FenceResult] = probe_oracle_health
    run_fn: Callable[..., Any] = subprocess.run
    now_fn: Callable[[], datetime] = lambda: datetime.now(KST)
    catalog: Mapping[str, TaskSpec] = field(default_factory=lambda: TASK_CATALOG)
    _ran: set[tuple[str, str]] = field(default_factory=set)

    def _context(self) -> tuple[dict[str, dict[str, int]], Optional[dict[str, dict[str, Any]]]]:
        since = (self.outage_start or self.now_fn()).astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
        return scan_delivery_ledgers(self.data_dir, since), load_schedule_configs(self.data_dir)

    def decide(self, spec: TaskSpec, *, loop_started_at: Optional[datetime] = None) -> Decision:
        ledgers, canonical = self._context()
        return evaluate_task(
            spec,
            now=self.now_fn(),
            live=self.live,
            mode=self.mode,
            snapshot=self.snapshot,
            outage_start=self.outage_start,
            ledgers=ledgers,
            canonical=canonical,
            loop_started_at=loop_started_at,
        )

    def run_once(self, task_id: str) -> int:
        spec = self.catalog.get(task_id)
        if spec is None:
            _emit({"event": "BLOCKED", "task_id": task_id, "code": "UNKNOWN_TASK"})
            return EXIT_USAGE
        fencing_gate(self.healthz_url, self.probe)
        decision = self.decide(spec)
        _emit({"event": "DECISION", **decision.to_public()})
        if not decision.allowed:
            return EXIT_BLOCKED
        rc = run_task(spec, data_dir=self.data_dir, dry_run=not self.live, run_fn=self.run_fn)
        return EXIT_OK if rc == 0 else EXIT_TASK_FAILED

    def tick(self, loop_started_at: datetime) -> list[Decision]:
        fencing_gate(self.healthz_url, self.probe)  # primary came back -> stop immediately
        fired: list[Decision] = []
        for task_id in sorted(self.catalog, key=lambda t: self.catalog[t].priority):
            spec = self.catalog[task_id]
            decision = self.decide(spec, loop_started_at=loop_started_at)
            if decision.code == "NOT_DUE":
                continue
            key = (task_id, decision.slot.start.isoformat() if decision.slot else "")
            if key in self._ran:
                continue
            self._ran.add(key)  # one attempt per slot, success or not (never retried/compensated)
            _emit({"event": "DECISION", **decision.to_public()})
            if decision.allowed:
                run_task(spec, data_dir=self.data_dir, dry_run=not self.live, run_fn=self.run_fn)
                fired.append(decision)
        return fired

    def loop(self, *, interval: float = 30.0, max_ticks: Optional[int] = None, sleep_fn: Callable[[float], None] = time.sleep) -> int:
        started = self.now_fn()
        _emit({"event": "LOOP_START", "live": self.live, "mode": self.mode, "started_kst": started.isoformat(timespec="seconds")})
        ticks = 0
        while max_ticks is None or ticks < max_ticks:
            self.tick(started)
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break
            sleep_fn(interval)
        return EXIT_OK


def _resolve_data_dir(raw: Optional[str]) -> Path:
    text = (raw or os.environ.get("DR_DATA_DIR", "")).strip()
    if not text:
        raise GateError("DR_DATA_DIR_REQUIRED", "--dr-data-dir (or DR_DATA_DIR) is required")
    data_dir = Path(text).expanduser().resolve()
    if data_dir == REPO_ROOT.resolve():
        raise GateError("DR_DATA_DIR_IS_REPO_ROOT", "DR stage must not be the repo root (root DB/reports pollution)")
    if not data_dir.is_dir():
        raise GateError("DR_DATA_DIR_MISSING", str(data_dir))
    return data_dir


def main(
    argv: Optional[list[str]] = None,
    *,
    probe: Callable[[str], FenceResult] = probe_oracle_health,
    run_fn: Callable[..., Any] = subprocess.run,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> int:
    parser = argparse.ArgumentParser(description="DR supervisor (fail-closed, dry-run by default)")
    parser.add_argument("--manifest", required=True, help="dr_backups/<ts>/manifest.json (COMPLETE + SHA-256 verified)")
    parser.add_argument("--dr-data-dir", default=None, help="staged DR data dir (default: $DR_DATA_DIR)")
    parser.add_argument("--oracle-healthz-url", default=DEFAULT_ORACLE_HEALTHZ_URL)
    parser.add_argument("--outage-start-kst", default=None, help="ISO time the primary went down (KST if naive)")
    parser.add_argument("--confirm-fenced", action="store_true", help="operator confirms the Oracle primary is fenced")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--task", default=None, help="run a single TASK_CATALOG task id")
    group.add_argument("--loop", action="store_true", help="run the scheduler loop")
    parser.add_argument("--dry-run", action="store_true", default=True, help="default; ignored when --live")
    parser.add_argument("--live", action="store_true", help="real sends (requires --confirm-fenced)")
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--max-ticks", type=int, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass

    try:
        if args.live and not args.confirm_fenced:
            raise GateError("LIVE_REQUIRES_CONFIRM_FENCED", "--live needs --confirm-fenced")
        live = bool(args.live and args.confirm_fenced)
        catalog_errors = validate_task_catalog()
        if catalog_errors:
            raise GateError("TASK_CATALOG_INVALID", "; ".join(catalog_errors))
        mode = resolve_mode()
        if mode == "disabled":
            raise GateError("MODE_DISABLED", "DR_SCHEDULER_MODE=disabled: nothing runs")
        data_dir = _resolve_data_dir(args.dr_data_dir)
        snapshot = load_snapshot(Path(args.manifest))
        outage_start = parse_kst(args.outage_start_kst) if args.outage_start_kst else None
        fence = fencing_gate(args.oracle_healthz_url, probe)
    except GateError as exc:
        _emit({"event": "BLOCKED", "code": exc.code, "detail": exc.detail})
        return EXIT_USAGE if exc.code in ("LIVE_REQUIRES_CONFIRM_FENCED", "INVALID_SCHEDULER_MODE", "TASK_CATALOG_INVALID", "DR_DATA_DIR_REQUIRED") else EXIT_BLOCKED
    except ValueError as exc:
        _emit({"event": "BLOCKED", "code": "BAD_ARGUMENT", "detail": str(exc)})
        return EXIT_USAGE

    sup = Supervisor(
        data_dir=data_dir,
        live=live,
        mode=mode,
        snapshot=snapshot,
        outage_start=outage_start,
        healthz_url=args.oracle_healthz_url,
        probe=probe,
        run_fn=run_fn,
        now_fn=now_fn or (lambda: datetime.now(KST)),
    )
    _emit(
        {
            "event": "PREFLIGHT_OK",
            "live": live,
            "mode": mode,
            "dr_data_dir": str(data_dir),
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_finished_kst": snapshot.finished_at.isoformat(timespec="seconds"),
            "outage_start_kst": outage_start.isoformat(timespec="seconds") if outage_start else None,
            "fence": fence.detail,
            "tasks": sorted(TASK_CATALOG),
        }
    )
    try:
        if args.task:
            return sup.run_once(args.task)
        if args.loop:
            return sup.loop(interval=args.interval, max_ticks=args.max_ticks)
    except GateError as exc:
        _emit({"event": "BLOCKED", "code": exc.code, "detail": exc.detail})
        return EXIT_BLOCKED
    except KeyboardInterrupt:
        _emit({"event": "STOPPED"})
        return EXIT_OK
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
