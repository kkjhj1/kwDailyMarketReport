#!/usr/bin/env python3
"""DR snapshot of every bot DB (WAL-safe ``sqlite3.Connection.backup()``) + ``manifest.json``.

The DB list is NEVER hardcoded: it is resolved from ``BOT_RUNTIME_REGISTRY`` + core DBs via
``market_brief.bot_runtime_registry.discover_active_db_paths`` (fails closed on ``UNMAPPED_ACTIVE_BOT``).

Usage:
    python scripts/dr_backup.py [--root PATH] [--out-dir PATH] [--keep 48]
    python scripts/dr_backup.py --verify-only <snapshot_dir>/manifest.json

Publishing is atomic: snapshots are staged in ``<out_dir>/.tmp_<ts>_<pid>/``, ``manifest.json`` (status
``COMPLETE``) is written via ``os.replace``, then the staging dir is renamed to ``<out_dir>/<ts_kst>/``.
Read-only for source DBs; never writes outside ``--out-dir``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from market_brief.bot_runtime_registry import (  # noqa: E402
    BOT_RUNTIME_REGISTRY,
    BotRuntimeSpec,
    bots_for_db_path,
    discover_active_db_paths,
    resolve_alerts_db_path,
    resolve_data_dir,
)

KST = ZoneInfo("Asia/Seoul")
MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA_VERSION = 1
SNAPSHOT_DIR_RE = re.compile(r"^\d{8}T\d{6}(?:_\d+)?$")
CORE_COUNT_TABLES: tuple[str, ...] = ("bots", "users", "subscriptions")


class DrBackupError(RuntimeError):
    pass


def _now_kst() -> datetime:
    return datetime.now(KST)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _ro_connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def integrity_check(path: Path) -> str:
    conn = _ro_connect(path)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    return "; ".join(str(r[0]) for r in rows) if rows else "EMPTY"


def snapshot_db(src: Path, dest: Path) -> None:
    """WAL-safe online copy. The snapshot is converted to a single self-contained file (journal_mode=DELETE)."""
    src_conn = sqlite3.connect(str(src))
    try:
        dest_conn = sqlite3.connect(str(dest))
        try:
            src_conn.backup(dest_conn)
            dest_conn.execute("PRAGMA journal_mode=DELETE")
            dest_conn.commit()
        finally:
            dest_conn.close()
    finally:
        src_conn.close()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def count_rows(path: Path, tables: list[str]) -> dict[str, Optional[int]]:
    out: dict[str, Optional[int]] = {}
    conn = _ro_connect(path)
    try:
        for t in tables:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t) or not _table_exists(conn, t):
                out[t] = None
                continue
            out[t] = int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
    finally:
        conn.close()
    return out


def read_bots_last_offset(path: Path) -> dict[str, int]:
    conn = _ro_connect(path)
    try:
        if not _table_exists(conn, "bots"):
            return {}
        rows = conn.execute("SELECT bot_id, last_offset FROM bots ORDER BY bot_id").fetchall()
    finally:
        conn.close()
    return {str(b): int(o or 0) for b, o in rows}


def git_head(root: Path) -> Optional[str]:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    head = res.stdout.strip()
    return head if res.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", head) else None


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _snapshot_name(src: Path, used: set[str]) -> str:
    name = src.name
    if name.lower() in used:
        raise DrBackupError(f"SNAPSHOT_NAME_COLLISION: {name} resolved from multiple directories")
    used.add(name.lower())
    return name


def create_snapshot(
    root: Path,
    out_dir: Path,
    *,
    environ: Optional[Mapping[str, str]] = None,
    registry: Optional[Mapping[str, BotRuntimeSpec]] = None,
    alerts_db_path: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> Path:
    """Create and atomically publish a snapshot. Returns the published snapshot directory."""
    env = os.environ if environ is None else environ
    reg = BOT_RUNTIME_REGISTRY if registry is None else registry
    root = Path(root).resolve()
    out_dir = Path(out_dir)
    started = now or _now_kst()
    ts = started.strftime("%Y%m%dT%H%M%S")

    warnings: list[str] = []
    db_paths = discover_active_db_paths(root, alerts_db_path, env, registry=reg, warnings_out=warnings)
    alerts_path = resolve_alerts_db_path(root, alerts_db_path, env)
    data_dir = resolve_data_dir(root, env)

    out_dir.mkdir(parents=True, exist_ok=True)
    staging = out_dir / f".tmp_{ts}_{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()

    try:
        databases: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        row_counts: dict[str, dict[str, Optional[int]]] = {}
        bots_last_offset: dict[str, int] = {}
        used_names: set[str] = set()

        for src in db_paths:
            is_alerts = os.path.normcase(str(src.resolve())) == os.path.normcase(str(alerts_path.resolve()))
            bots = bots_for_db_path(src, alerts_path, env, data_dir, reg)
            if not src.exists():
                missing.append({"source_path": str(src), "bots": bots})
                continue
            name = _snapshot_name(src, used_names)
            dest = staging / name
            snapshot_db(src, dest)
            check = integrity_check(dest)
            if check.lower() != "ok":
                raise DrBackupError(f"INTEGRITY_CHECK_FAILED: {name}: {check}")

            tables: list[str] = []
            if is_alerts:
                tables.extend(CORE_COUNT_TABLES)
                bots_last_offset = read_bots_last_offset(dest)
            for b in bots:
                tables.extend(t for t in reg[b].delivery_tables if t not in tables)
            if tables:
                row_counts[name] = count_rows(dest, tables)

            databases.append(
                {
                    "name": name,
                    "source_path": str(src),
                    "snapshot_file": name,
                    "size_bytes": dest.stat().st_size,
                    "sha256": sha256_file(dest),
                    "integrity_check": check,
                    "bots": bots,
                }
            )

        if not any(os.path.normcase(str(Path(d["source_path"]).resolve())) == os.path.normcase(str(alerts_path.resolve())) for d in databases):
            warnings.append(f"ALERTS_DB_MISSING: {alerts_path} (bots_last_offset empty)")

        finished = _now_kst()
        manifest: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "status": "COMPLETE",
            "snapshot_id": ts,
            "git_head": git_head(root),
            "host": socket.gethostname(),
            "root": str(root),
            "started_at_kst": started.isoformat(timespec="seconds"),
            "finished_at_kst": finished.isoformat(timespec="seconds"),
            "registry_bot_ids": sorted(reg.keys()),
            "databases": databases,
            "missing_databases": missing,
            "bots_last_offset": bots_last_offset,
            "row_counts": row_counts,
            "warnings": warnings,
        }
        _atomic_write_json(staging / MANIFEST_NAME, manifest)

        final = out_dir / ts
        suffix = 1
        while final.exists():
            final = out_dir / f"{ts}_{suffix}"
            suffix += 1
        os.rename(staging, final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return final


def list_complete_snapshots(out_dir: Path) -> list[Path]:
    if not Path(out_dir).is_dir():
        return []
    snaps: list[Path] = []
    for d in Path(out_dir).iterdir():
        if not d.is_dir() or d.name.startswith(".") or not SNAPSHOT_DIR_RE.match(d.name):
            continue
        try:
            data = json.loads((d / MANIFEST_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("status") == "COMPLETE":
            snaps.append(d)
    return sorted(snaps, key=lambda p: p.name)


def prune_snapshots(out_dir: Path, keep: int) -> list[Path]:
    if keep < 1:
        raise DrBackupError("--keep must be >= 1")
    snaps = list_complete_snapshots(out_dir)
    doomed = snaps[:-keep] if len(snaps) > keep else []
    for d in doomed:
        shutil.rmtree(d)
    return doomed


def verify_manifest(manifest_path: Path) -> list[str]:
    """Returns a list of errors (empty == verified)."""
    manifest_path = Path(manifest_path)
    errors: list[str] = []
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"MANIFEST_UNREADABLE: {exc}"]
    if data.get("status") != "COMPLETE":
        errors.append(f"STATUS_NOT_COMPLETE: {data.get('status')!r}")
    dbs = data.get("databases")
    if not isinstance(dbs, list) or not dbs:
        errors.append("NO_DATABASES")
        return errors
    base = manifest_path.parent
    for entry in dbs:
        fname = str(entry.get("snapshot_file", ""))
        if not fname or Path(fname).name != fname:
            errors.append(f"BAD_SNAPSHOT_FILE: {fname!r}")
            continue
        p = base / fname
        if not p.is_file():
            errors.append(f"MISSING_FILE: {fname}")
            continue
        actual = sha256_file(p)
        if actual != entry.get("sha256"):
            errors.append(f"SHA256_MISMATCH: {fname} expected={entry.get('sha256')} actual={actual}")
            continue
        try:
            check = integrity_check(p)
        except sqlite3.Error as exc:
            errors.append(f"INTEGRITY_CHECK_ERROR: {fname}: {exc}")
            continue
        if check.lower() != "ok":
            errors.append(f"INTEGRITY_CHECK_FAILED: {fname}: {check}")
    return errors


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="DR snapshot of all bot SQLite DBs (registry-driven)")
    parser.add_argument("--root", default=str(REPO_ROOT))
    parser.add_argument("--out-dir", default=None, help="default: <root>/backups/dr_snapshots")
    parser.add_argument("--keep", type=int, default=48)
    parser.add_argument("--verify-only", metavar="MANIFEST", default=None)
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass

    if args.verify_only:
        errors = verify_manifest(Path(args.verify_only))
        if errors:
            for e in errors:
                print(f"❌ {e}")
            print("VERIFY_FAILED")
            return 1
        print(f"✅ VERIFIED: {args.verify_only}")
        return 0

    root = Path(args.root).resolve()
    out_dir = Path(args.out_dir) if args.out_dir else root / "backups" / "dr_snapshots"
    if args.keep < 1:
        print("❌ --keep must be >= 1")
        return 2
    try:
        final = create_snapshot(root, out_dir)
    except (RuntimeError, sqlite3.Error, OSError) as exc:
        print(f"❌ DR_BACKUP_FAILED: {exc}")
        return 1
    manifest = json.loads((final / MANIFEST_NAME).read_text(encoding="utf-8"))
    for w in manifest.get("warnings", []):
        print(f"⚠️ {w}")
    print(f"✅ COMPLETE: {final} ({len(manifest['databases'])} DBs)")
    pruned = prune_snapshots(out_dir, args.keep)
    if pruned:
        print(f"🧹 pruned {len(pruned)} old snapshot(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
