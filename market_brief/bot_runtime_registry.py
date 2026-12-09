"""Central bot runtime inventory (SSOT) for DR backup / restore tooling.

Every bot row that can be ``is_active = 1`` in ``alerts.sqlite3`` ``bots`` MUST be registered in
``BOT_RUNTIME_REGISTRY``. ``discover_active_db_paths`` fails closed with ``UNMAPPED_ACTIVE_BOT`` when an
active bot has no mapping, so a newly added bot can never be silently skipped by ``scripts/dr_backup.py``.

DB path resolution mirrors the runtime code:

- shared bots (``db_filename is None``) live in ``alerts.sqlite3`` (``portal_hub.db.DEFAULT_DB_PATH``,
  ``telegram_bot_runner``, ``travel_bot_runner``, ``admission_brief.storage.db``);
- sidecar bots use ``<alerts dir>/<db_filename>`` (chungyak/kids/silver/yolo resolve siblings of the
  platform DB), unless their ``db_env_var`` (e.g. ``KIDS_DB_PATH``) is set;
- ``DR_DATA_DIR`` (when set) replaces the repo root as the base data directory.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

ALERTS_DB_FILENAME = "alerts.sqlite3"
QUOTES_DB_FILENAME = "quotes.sqlite3"
CORE_DB_FILENAMES: tuple[str, ...] = (ALERTS_DB_FILENAME, QUOTES_DB_FILENAME)
ALERTS_DB_ENV_VAR = "ALERTS_DB_PATH"
DR_DATA_DIR_ENV_VAR = "DR_DATA_DIR"


@dataclass(frozen=True)
class BotRuntimeSpec:
    bot_id: str
    db_filename: Optional[str]  # None -> shared alerts.sqlite3
    db_env_var: Optional[str]
    runner_script: str
    tasks: tuple[str, ...]
    supports_dry_run: bool
    delivery_tables: tuple[str, ...]
    report_dir: Optional[str]


_SPECS: tuple[BotRuntimeSpec, ...] = (
    BotRuntimeSpec(
        bot_id="menu_bot",
        db_filename=None,  # portal_hub.db.DEFAULT_DB_PATH = <root>/alerts.sqlite3
        db_env_var=None,
        runner_script="portal_bot_runner.py",
        tasks=(),
        supports_dry_run=True,
        delivery_tables=("users", "subscriptions"),
        report_dir=None,
    ),
    BotRuntimeSpec(
        bot_id="brief_bot",
        db_filename=None,  # alerts.sqlite3 (+ core quotes.sqlite3)
        db_env_var=None,
        runner_script="telegram_bot_runner.py",
        tasks=("market_auto", "market_morning", "market_closing", "market_check_urgent"),
        supports_dry_run=True,
        delivery_tables=(
            "delivery_jobs",
            "delivery_job_recipients",
            "market_volatility_watches",
            "market_watch_deliveries",
        ),
        report_dir="reports",
    ),
    BotRuntimeSpec(
        bot_id="travel_bot",
        db_filename=None,
        db_env_var=None,
        runner_script="travel_bot_runner.py",
        tasks=("travel_weekly", "travel_watches", "travel_info"),
        supports_dry_run=True,
        delivery_tables=("travel_price_watches", "travel_watch_deliveries"),
        report_dir="reports/travel",
    ),
    BotRuntimeSpec(
        bot_id="admission_bot",
        db_filename=None,
        db_env_var="ADMISSION_DB_PATH",
        runner_script="admission_bot_runner.py",
        tasks=("admission_collect", "admission_weekly", "admission_dday", "admission_policy"),
        supports_dry_run=True,
        delivery_tables=("admission_subscribers", "admission_dispatch_logs"),
        report_dir=None,
    ),
    BotRuntimeSpec(
        bot_id="chungyak_bot",
        db_filename="chungyak_brief.sqlite3",
        db_env_var="CHUNGYAK_DB_PATH",
        runner_script="chungyak_bot_runner.py",
        tasks=("chungyak_collect", "chungyak_dispatch", "chungyak_watch_collect", "chungyak_watch_dispatch"),
        supports_dry_run=True,
        delivery_tables=("chungyak_regular_subs", "chungyak_deliveries"),
        report_dir=None,
    ),
    BotRuntimeSpec(
        bot_id="kids_bot",
        db_filename="kids_compass.sqlite3",
        db_env_var="KIDS_DB_PATH",
        runner_script="kids_bot_runner.py",
        tasks=("kids_milestone", "kids_weekend", "kids_dday", "kids_collect", "kids_dday_daily"),
        supports_dry_run=True,
        delivery_tables=("kids_user_profiles", "kids_notification_deliveries"),
        report_dir=None,
    ),
    BotRuntimeSpec(
        bot_id="silver_bot",
        db_filename="silver_care.sqlite3",
        db_env_var="SILVER_DB_PATH",
        runner_script="silver_bot_runner.py",
        tasks=("silver_weekly", "silver_collect", "silver_smart_dispatch"),
        supports_dry_run=True,
        delivery_tables=("silver_parents", "silver_dispatch_log"),
        report_dir="reports",
    ),
    BotRuntimeSpec(
        bot_id="yolo_bot",
        db_filename="yolo_brief.sqlite3",  # NOT the legacy yolo_bot.sqlite3
        db_env_var="YOLO_DB_PATH",
        runner_script="yolo_bot_runner.py",
        tasks=("yolo_weekly",),
        supports_dry_run=True,
        delivery_tables=("yolo_users", "yolo_dispatch_logs"),
        report_dir="reports",
    ),
)

BOT_RUNTIME_REGISTRY: dict[str, BotRuntimeSpec] = {spec.bot_id: spec for spec in _SPECS}

# Root-level *.sqlite3 files that are known non-production / legacy and must not trigger warnings.
_IGNORED_EXACT_NAMES = frozenset({"yolo_bot.sqlite3"})
_IGNORED_PREFIXES = ("demo", "test_", "temp_")
_IGNORED_SUBSTRINGS = ("_backup", "_test", "_dev")


def _env_path(value: str, base_dir: Path) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base_dir / p)


def resolve_data_dir(root: Path, environ: Mapping[str, str]) -> Path:
    raw = str(environ.get(DR_DATA_DIR_ENV_VAR, "") or "").strip()
    return _env_path(raw, Path(root)) if raw else Path(root)


def resolve_alerts_db_path(
    root: Path, alerts_db_path: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None
) -> Path:
    env = os.environ if environ is None else environ
    data_dir = resolve_data_dir(root, env)
    if alerts_db_path is not None:
        return Path(alerts_db_path)
    raw = str(env.get(ALERTS_DB_ENV_VAR, "") or "").strip()
    return _env_path(raw, data_dir) if raw else data_dir / ALERTS_DB_FILENAME


def resolve_bot_db_path(spec: BotRuntimeSpec, alerts_path: Path, environ: Mapping[str, str], data_dir: Path) -> Path:
    if spec.db_env_var:
        raw = str(environ.get(spec.db_env_var, "") or "").strip()
        if raw and raw != ":memory:":
            return _env_path(raw, data_dir)
    if spec.db_filename is None:
        return alerts_path
    return alerts_path.parent / spec.db_filename


def read_active_bot_ids(alerts_path: Path) -> Optional[list[str]]:
    """Active bot ids from ``bots`` (None if the DB file or the table does not exist)."""
    if not Path(alerts_path).exists():
        return None
    conn = sqlite3.connect(str(alerts_path))
    try:
        rows = conn.execute("SELECT bot_id FROM bots WHERE is_active = 1 ORDER BY bot_id").fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            logger.warning("alerts DB has no bots table: %s", alerts_path)
            return None
        raise
    finally:
        conn.close()
    return [str(r[0]) for r in rows]


def _is_ignored_db_name(name: str) -> bool:
    low = name.lower()
    if low in _IGNORED_EXACT_NAMES:
        return True
    if low.startswith(_IGNORED_PREFIXES):
        return True
    return any(s in low for s in _IGNORED_SUBSTRINGS)


def scan_unexpected_sqlite(root: Path, known_paths: Iterable[Path]) -> list[str]:
    """Warning-only: root-level *.sqlite3 files that are neither mapped nor known-ignored.

    Only the top level is scanned, so ``backups/``, ``scratch/``, ``dr_backups/`` are excluded by construction.
    """
    known = {_norm(p) for p in known_paths}
    out: list[str] = []
    for p in sorted(Path(root).glob("*.sqlite3")):
        if not p.is_file() or _is_ignored_db_name(p.name):
            continue
        if _norm(p) in known:
            continue
        out.append(f"UNEXPECTED_SQLITE: {p.name} is not mapped in BOT_RUNTIME_REGISTRY/core DBs (not backed up)")
    return out


def _norm(p: Path) -> str:
    return os.path.normcase(str(Path(p).resolve()))


def discover_active_db_paths(
    root: Path,
    alerts_db_path: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    *,
    registry: Optional[Mapping[str, BotRuntimeSpec]] = None,
    warnings_out: Optional[list[str]] = None,
) -> list[Path]:
    """Resolve every DB that a DR snapshot must contain (core + bot DBs), deduplicated, in stable order.

    Raises ``RuntimeError("UNMAPPED_ACTIVE_BOT: ...")`` when ``bots`` has an active row without a registry entry.
    All registered bots' DBs are included (active or not) so a temporarily disabled bot keeps its data in DR.
    """
    env = os.environ if environ is None else environ
    reg = BOT_RUNTIME_REGISTRY if registry is None else registry
    root = Path(root)
    data_dir = resolve_data_dir(root, env)
    alerts_path = resolve_alerts_db_path(root, alerts_db_path, env)

    active = read_active_bot_ids(alerts_path)
    if active is not None:
        unmapped = sorted(b for b in active if b not in reg)
        if unmapped:
            raise RuntimeError(
                "UNMAPPED_ACTIVE_BOT: active bots without BOT_RUNTIME_REGISTRY mapping: " + ", ".join(unmapped)
            )

    candidates: list[Path] = [alerts_path, alerts_path.parent / QUOTES_DB_FILENAME]
    ordered_ids = list(active or []) + [b for b in reg if b not in (active or [])]
    for bot_id in ordered_ids:
        candidates.append(resolve_bot_db_path(reg[bot_id], alerts_path, env, data_dir))

    seen: set[str] = set()
    result: list[Path] = []
    for p in candidates:
        key = _norm(p)
        if key in seen:
            continue
        seen.add(key)
        result.append(p)

    warns = scan_unexpected_sqlite(data_dir, result)
    for w in warns:
        logger.warning(w)
    if warnings_out is not None:
        warnings_out.extend(warns)
    return result


def bots_for_db_path(
    db_path: Path,
    alerts_path: Path,
    environ: Optional[Mapping[str, str]] = None,
    data_dir: Optional[Path] = None,
    registry: Optional[Mapping[str, BotRuntimeSpec]] = None,
) -> list[str]:
    env = os.environ if environ is None else environ
    reg = BOT_RUNTIME_REGISTRY if registry is None else registry
    base = data_dir if data_dir is not None else Path(alerts_path).parent
    key = _norm(db_path)
    return [b for b, spec in reg.items() if _norm(resolve_bot_db_path(spec, Path(alerts_path), env, base)) == key]
