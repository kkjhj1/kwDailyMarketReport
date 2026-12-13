"""auto_factory Step 2: admin-only Telegram dev bot, outbox dispatcher and merge gateway.

Usage:
    python -m auto_factory.dev_bot --demo                       # offline, zero network/env/DB access
    python -m auto_factory.dev_bot --check  [--env-file F] --repo PATH   # read-only preflight + getMe
    python -m auto_factory.dev_bot --status [--db PATH] --repo PATH      # read-only (mode=ro) DB view
    python -m auto_factory.dev_bot --status --task TID | --logs TID [--lines N] --repo PATH
    python -m auto_factory.dev_bot --poll-once [--db PATH] --repo PATH
    python -m auto_factory.dev_bot --run [--db PATH] --repo PATH

Credentials may come from a strict allowlisted env file (`--env-file`, default `<repo>/.env`
if present): only AUTO_FACTORY_DEV_BOT_TOKEN / AUTO_FACTORY_ADMIN_CHAT_ID (and the optional
AUTO_FACTORY_UNLOCKED_PRESETS allowlist for `/do`, default: none) are extracted, the
process environment overrides the file, and a dev token equal to ANY other `*TOKEN*` value
(file or process env) is refused. Live modes hold `supervisor.lock` (exit 4 if held).

Security model (fail closed everywhere):
- Credentials come ONLY from AUTO_FACTORY_DEV_BOT_TOKEN / AUTO_FACTORY_ADMIN_CHAT_ID. There is
  no fallback to TELEGRAM_BOT_TOKEN or any product token. Live modes exit non-zero on a
  missing/malformed value before touching the network or the DB. `--demo` is decided first.
- Every update must satisfy `from.id == chat.id == admin_chat_id`; anything else is
  silently ignored (no reply, no data leak).
- Callback data is `af2|<op>|<22-char token>` (28 ASCII bytes). Tokens live server side
  (`tg_actions`) and bind chat/user, op, task state + state_version + target/diff SHA and an
  expiry. `answerCallbackQuery` is called FIRST; if it fails nothing else happens.
- Button-first UI (`/start`, `/menu`, `/sessions`): `af3|<op>|<arg>` callbacks. Views/prompts are
  stateless; pause / resume / task cancel / session kill consume single-use `af3_actions` tokens.
  Task cancel never releases a lease (active -> CANCEL_REQUESTED, finalized by the lease holder);
  session kill re-verifies pid + creation time + image + ownership and terminates ONE process.
- Mutations are two-step (prompt -> confirm). Merge only runs through `MergeCoordinator`
  (merge intent journal -> live re-verification -> `git merge --ff-only` -> `finalize_merge`).
- Notifications use the transactional `tg_outbox`; only 429 is retried, timeout / reset / 5xx
  become UNKNOWN and are never resent; stale rows from a previous boot are not redelivered.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .db import (
    ACTIVE_STATES,
    BULK_DISCARD_STATES,
    MAX_BULK_DISCARD,
    ActionRejected,
    CoordinatorDB,
    CoordinatorError,
    TERMINAL_STATES,
    read_db_summary_readonly,
)
from .guardrails import GuardrailChecker, is_forbidden
from .live_progress import (
    REDACTION_HOLDOUT,
    RuntimeSnapshot,
    fmt_age,
    read_live_log_tail,
    read_live_sidecar,
    runtime_snapshots,
)
from .projects import (
    DEFAULT_PROJECT_ID,
    PROJECT_ID_RE,
    ProjectContextError,
    ProjectContextResolver,
    ProjectRegistry,
    ProjectRegistryError,
    ProjectSpec,
    _git,
    inspect_project_git,
    load_registry,
    registry_fingerprint,
    risk_exceeds,
    scan_workspace_projects,
)
from .win_job import SESSION_KILL_IMAGES, SESSION_MONITOR_IMAGES, ProcessInspector, ProcessSample
from .presets import (
    PRESET_ALIAS_RE,
    PRESET_POLICY_VERSION,
    PRESETS,
    Preset,
    decode_preset_token,
    encode_preset_token,
    parse_unlocked_presets,
    validate_unlocked,
)
from .worktree import (
    MergeConflictError,
    MergeError,
    SupervisorLocked,
    UnsafePathError,
    WorktreeInfo,
    WorktreeManager,
    _FileLock,
    assert_supervisor_lock_held,
    safe_read_bytes,
    safe_unlink,
    safe_write_atomic,
    same_path,
)

TOKEN_ENV = "AUTO_FACTORY_DEV_BOT_TOKEN"
CHAT_ENV = "AUTO_FACTORY_ADMIN_CHAT_ID"
UNLOCKED_PRESETS_ENV = "AUTO_FACTORY_UNLOCKED_PRESETS"
BOT_TOKEN_RE = re.compile(r"^\d{8,10}:[A-Za-z0-9_-]{35}$")
CALLBACK_PREFIX = "af2"
CALLBACK_RE = re.compile(r"^af2\|([scdrRmMxXpqez])\|([A-Za-z0-9_-]{22})$")
# Stateless read-only views (no tg_actions token): v = live status / refresh, l = live.log tail.
STATELESS_TASK_CB_RE = re.compile(r"^af2\|([vl])\|([A-Za-z0-9][A-Za-z0-9._-]{0,57})$")
# Button-first UI. Lower-case `nav`/`pz`/`tc` are stateless, non-mutating views/prompts; upper-case
# `PZ`/`RS`/`TC`/`SK` and the kill prompt `sk` carry a single-use server-side token (`af3_actions`).
AF3_PREFIX = "af3"
AF3_CALLBACK_RE = re.compile(r"^af3\|([A-Za-z0-9_]{1,8})\|([A-Za-z0-9_-]{1,48})$")
AF3_NAV_TARGETS = frozenset({"hub", "tasks", "sess", "bots", "help", "proj", "board", "blog"})
# BK = bulk discard of a rendered BLOCKED snapshot (prompt: stateless `bk`); ES = create a task
# from a recommended edit scope (prompt is the plain-text reply card).
AF3_TOKEN_OPS = frozenset({"PZ", "RS", "TC", "sk", "SK", "BS", "BD", "BH", "BK", "ES"})
# Multi-project management plane (Phase A). Stateless views: pp=projects page, pf=focus project,
# ps=scan page, bp=backlog page, bs=backlog start prompt. BS/BD/BH consume single-use tokens.
AF3_PROJECT_VIEW_OPS = frozenset({"pp", "pf", "ps", "bp", "bs"})
PROJECTS_PAGE_SIZE = 5
BACKLOG_PAGE_SIZE = 5
SCAN_PAGE_SIZE = 10
BOARD_MAX_PROJECTS = 8
PROJECT_FOCUS_KEY = "focus_project:{chat_id}"
_PAGE_ARG_RE = re.compile(r"^[0-9]{1,3}$")
_ITEM_ARG_RE = re.compile(r"^[0-9]{1,12}$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SESSION_QUIET_WINDOW = 120.0  # zero CPU-time delta for this long => 🔴 무응답 멈춤 의심
SESSION_CPU_EPSILON = 0.05  # seconds of CPU time
SESSION_SHORT_SAMPLE = 1.0  # first sighting: one short second sample (never enough to call it stalled)
MAX_SESSION_ROWS = 12
MAX_SESSION_SCAN = 512  # hard cap on raw OS samples inspected per refresh (ownership matched before display cut)
SESSION_AI_IMAGES = frozenset({"codex.exe", "claude.exe", "gemini.exe", "agy.exe"})
SESSION_NOISE_IMAGES = frozenset({"python.exe", "pythonw.exe"})  # unowned ones are summarized, never listed
MAX_PENDING_QA_PER_CHAT = 5
MAX_CALLBACK_BYTES = 64
LOGS_DEFAULT_LINES = 20
LOGS_MAX_LINES = 80
MAX_VISIBLE = 1800
MAX_HTML = 3500
MAX_REQUEST_BYTES = 2048
MAX_PATHS = 20
CIRCUIT = "global"  # mirrors worker.CIRCUIT (kept local so the bot does not import the worker)
QA_CIRCUIT = "qa_provider"  # mirrors worker.QA_CIRCUIT
FOCUS_TTL = 900.0  # a /bots pick keeps the chat focused on that preset for 15 minutes (refreshed on use)
DRAFT_TTL = 600.0  # ambiguous message -> 질문/수정 choice buttons stay valid for 10 minutes
QA_REQUEST_TTL = 1800.0
STOP_FLAG_NAME = "STOP.flag"
START_APPROVAL_TTL = 24 * 3600.0
REVIEW_APPROVAL_TTL = 24 * 3600.0
MERGE_APPROVAL_TTL = 600.0
# Product code / data the dev bot may never target (in addition to guardrails.FORBIDDEN_PATTERNS).
PROTECTED_PATHS = (
    "market_brief/", "travel_brief/", "admission_brief/", "portal_hub/", "silver_care/",
    "kids_compass/", "yolo_brief/", "data/", "reports/", "holdout_eval/", ".git/", ".github/",
    "admin_server.py", "telegram_bot_runner.py", "travel_bot_runner.py", "admission_bot_runner.py",
    "portal_bot_runner.py", "run_cron.sh", "deploy_to_oracle.ps1", "AGENTS.md",
)
PRODUCT_DB_SUFFIXES = (".sqlite3", ".sqlite", ".db", ".db-wal", ".db-shm")
_PATH_CHARS_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_GLOB_CHARS = set("*?[]")
_SHELL_CHARS = set("&|;<>`$'\"!%~(){}^ \t")


# ====================================================================== config
class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class BotConfig:
    token: str
    admin_chat_id: int
    unlocked_presets: frozenset[str] = frozenset()

    def __repr__(self) -> str:  # never leak the token into logs/tracebacks
        return (f"BotConfig(token='***', admin_chat_id={self.admin_chat_id}, "
                f"unlocked_presets={sorted(self.unlocked_presets)})")


def _load_unlocked(raw: Any) -> frozenset[str]:
    try:
        return parse_unlocked_presets(raw)
    except ValueError as exc:  # messages carry aliases only, never raw secret values
        raise ConfigError(f"{UNLOCKED_PRESETS_ENV}: {exc}") from None


def load_config(env: dict[str, str] | None = None) -> BotConfig:
    """Read ONLY the dedicated dev-bot variables. No product-token fallback, ever."""
    env = os.environ if env is None else env
    unlocked = _load_unlocked(env.get(UNLOCKED_PRESETS_ENV))
    token = (env.get(TOKEN_ENV) or "").strip()
    if not BOT_TOKEN_RE.match(token):
        raise ConfigError(f"{TOKEN_ENV} is missing or malformed")
    raw_chat = (env.get(CHAT_ENV) or "").strip()
    try:
        chat_id = int(raw_chat)
    except ValueError:
        raise ConfigError(f"{CHAT_ENV} is missing or not an integer") from None
    if chat_id == 0:
        raise ConfigError(f"{CHAT_ENV} must be non-zero")
    return BotConfig(token, chat_id, unlocked)


MAX_ENV_BYTES = 1024 * 1024
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _env_value(raw: str, lineno: int) -> str:
    v = raw.strip()
    if "${" in v or "$(" in v or "`" in v:
        raise ConfigError(f"env line {lineno}: interpolation/command substitution is not allowed")
    if v[:1] in ("'", '"'):
        q = v[0]
        if len(v) < 2 or v[-1] != q or q in v[1:-1]:
            raise ConfigError(f"env line {lineno}: unmatched quote")
        return v[1:-1]
    if '"' in v or "'" in v:
        raise ConfigError(f"env line {lineno}: stray quote")
    return v


def parse_env_text(text: str) -> dict[str, str]:
    """Strict `KEY=VALUE` / blank / `#` comment lines only. Errors never include values."""
    out: dict[str, str] = {}
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if re.match(r"^export\s", s):
            raise ConfigError(f"env line {n}: 'export' is not supported")
        key, sep, raw = s.partition("=")
        if not sep or not _ENV_KEY_RE.match(key):
            raise ConfigError(f"env line {n}: malformed (expected KEY=VALUE)")
        if key in out:
            raise ConfigError(f"env line {n}: duplicate key {key}")
        out[key] = _env_value(raw, n)
    return out


def _norm_env(v: Any) -> str:
    s = str(v or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    return s


def load_dev_env_file(env_path: str | os.PathLike | None, process_env: Mapping[str, str] | None = None) -> BotConfig:
    """Strict allowlisted loader: extracts ONLY the dev-bot keys; never mutates os.environ.

    Keys: AUTO_FACTORY_DEV_BOT_TOKEN, AUTO_FACTORY_ADMIN_CHAT_ID, AUTO_FACTORY_UNLOCKED_PRESETS
    (the latter optional; unset or "" unlocks nothing).

    - file: no-follow regular file, <= 1 MiB, UTF-8 (BOM ok), no NUL, strict grammar
    - a key present in `process_env` (even as "") overrides the file (fail closed, no fallback)
    - the effective dev token AND the file's dev token must differ from every other `*TOKEN*`
      value in both the file and `process_env` (same unquote/strip normalization)
    """
    penv = dict(os.environ if process_env is None else process_env)
    file_vals: dict[str, str] = {}
    if env_path is not None:
        try:
            raw = safe_read_bytes(env_path, MAX_ENV_BYTES)
        except FileNotFoundError:
            raise ConfigError("env file not found") from None
        except UnsafePathError as exc:
            raise ConfigError(f"env file rejected: {exc}") from None
        except OSError as exc:
            raise ConfigError(f"env file unreadable: {type(exc).__name__}") from None
        if b"\x00" in raw:
            raise ConfigError("env file contains NUL bytes")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ConfigError("env file is not valid UTF-8") from None
        file_vals = parse_env_text(text)
    merged: dict[str, str] = {}
    for key in (TOKEN_ENV, CHAT_ENV, UNLOCKED_PRESETS_ENV):
        if key in penv:
            merged[key] = penv[key]
        elif key in file_vals:
            merged[key] = file_vals[key]
    cfg = load_config(merged)
    others: set[str] = set()
    for src in (file_vals, penv):
        for k, v in src.items():
            if "TOKEN" in k.upper() and k.upper() != TOKEN_ENV:
                nv = _norm_env(v)
                if nv:
                    others.add(nv)
    mine = {_norm_env(cfg.token)}
    if _norm_env(file_vals.get(TOKEN_ENV)):
        mine.add(_norm_env(file_vals[TOKEN_ENV]))
    if mine & others:
        raise ConfigError(f"{TOKEN_ENV} reuses the value of another *TOKEN* variable (refused)")
    return cfg


# ================================================================ /task parse
class TaskParseError(ValueError):
    pass


@dataclass(frozen=True)
class TaskSpec:
    risk_level: str
    allowed_paths: tuple[str, ...]
    tests: tuple[str, ...]
    request: str


_TASK_RE = re.compile(
    r"^/task(?:@[A-Za-z0-9_]{1,64})?[ \t]+(L[0-3])[ \t]+(\S+)(?:[ \t]+--tests=(\S+))?[ \t]+--[ \t\r\n]+(.+)$",
    re.S,
)


def sanitize_repo_path(raw: str, repo_root: str | os.PathLike, protected: Iterable[str] = PROTECTED_PATHS) -> str:
    """Return a canonical relative POSIX path inside `repo_root`, or raise TaskParseError."""
    if not raw:
        raise TaskParseError("empty path")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise TaskParseError("control character in path")
    if "\\" in raw:
        raise TaskParseError("backslash in path")
    if raw.startswith("/"):
        raise TaskParseError("absolute/UNC path")
    if re.match(r"^[A-Za-z]:", raw):
        raise TaskParseError("drive-letter path")
    if any(ch in _GLOB_CHARS for ch in raw):
        raise TaskParseError("wildcard/glob in path")
    if any(ch in _SHELL_CHARS for ch in raw):
        raise TaskParseError("shell metacharacter in path")
    if not _PATH_CHARS_RE.match(raw):
        raise TaskParseError("path must be ASCII [A-Za-z0-9._/-]")
    is_dir = raw.endswith("/")
    segments = raw[:-1].split("/") if is_dir else raw.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise TaskParseError("empty, '.' or '..' path segment")
        if seg.startswith("-"):
            raise TaskParseError("path segment may not start with '-'")
    rel = "/".join(segments)
    lowered = rel.lower()
    if lowered.endswith(PRODUCT_DB_SUFFIXES):
        raise TaskParseError("database files are off limits")
    for probe in (rel, rel + "/"):
        if is_forbidden(probe):
            raise TaskParseError(f"forbidden path: {rel}")
    for prot in protected:
        p = prot.rstrip("/").lower()
        if lowered == p or lowered.startswith(p + "/") or (not prot.endswith("/") and lowered == p):
            raise TaskParseError(f"protected product path: {rel}")
    root = Path(repo_root).resolve()
    resolved = (root / rel).resolve()
    try:
        canon = resolved.relative_to(root).as_posix()
    except ValueError:
        raise TaskParseError("path escapes the repository") from None
    if canon != rel:  # symlink / case games: the canonical target must be the same path
        if is_forbidden(canon) or is_forbidden(canon + "/"):
            raise TaskParseError("path resolves to a forbidden location")
        raise TaskParseError("path is not canonical (symlink or alias)")
    return rel + ("/" if is_dir else "")


def _split_paths(blob: str, repo_root, protected) -> tuple[str, ...]:
    parts = blob.split(",")
    if len(parts) > MAX_PATHS:
        raise TaskParseError(f"at most {MAX_PATHS} paths")
    return tuple(sorted({sanitize_repo_path(p, repo_root, protected) for p in parts}))


def parse_task_command(
    text: str, repo_root: str | os.PathLike, protected: Iterable[str] = PROTECTED_PATHS
) -> TaskSpec:
    """`/task <L0|L1|L2|L3> <path>[,<path>...] [--tests=p1,p2] -- <request>`.

    The request is stored as data only; it is never passed to a shell or subprocess.
    """
    if "\x00" in text:
        raise TaskParseError("NUL byte")
    m = _TASK_RE.match(text)
    if not m:
        raise TaskParseError("usage: /task <L0|L1|L2|L3> <path>[,<path>...] [--tests=a,b] -- <request>")
    risk, paths_blob, tests_blob, request = m.groups()
    request = request.strip()
    if not request:
        raise TaskParseError("empty request")
    if len(request.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise TaskParseError(f"request exceeds {MAX_REQUEST_BYTES} UTF-8 bytes")
    if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in request):
        raise TaskParseError("control character in request")
    paths = _split_paths(paths_blob, repo_root, protected)
    tests = _split_paths(tests_blob, repo_root, protected) if tests_blob else ()
    return TaskSpec(risk, paths, tests, request)


# ================================================================== /do parse
_DO_RE = re.compile(r"^/do(?:@[A-Za-z0-9_]{1,64})?\s+(\S+)(?:\s+(.*))?$", re.S)
_SEPARATOR_RE = re.compile(r"(?:^|\s)--(?:\s|$)")
_SMUGGLE_CHARS = set("/\\,*?[]")
_FILE_LIKE_RE = re.compile(r"^[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,5}$")


def _smuggle_token(tok: str) -> bool:
    """A token that looks like an option flag, a path, a glob or a file name."""
    return (
        tok.startswith("-") or "--tests" in tok or any(ch in _SMUGGLE_CHARS for ch in tok)
        or bool(_FILE_LIKE_RE.match(tok))
    )


def _check_no_smuggling(request: str) -> None:
    """`/do` has no path/flag syntax; reject `/task`-style smuggling (`--tests=`, `x.py --`, `*.py`)."""
    tokens = request.split()
    first = tokens[0]
    if first.startswith("-") or "--tests" in first or any(ch in "*?[]\\" for ch in first) \
            or _FILE_LIKE_RE.match(first) or (first.isascii() and any(ch in "/," for ch in first)):
        raise TaskParseError("/do takes no paths or flags: write the request as plain prose")
    sep = _SEPARATOR_RE.search(request)
    if sep:
        head = request[: sep.start()].split()
        if any(_smuggle_token(t) for t in head):
            raise TaskParseError("/do takes no paths or flags before '--' (paths come from the preset)")


def _verify_preset_paths(preset: Preset, repo_root: str | os.PathLike) -> None:
    """Every preset path must resolve canonically inside `repo_root` and never be forbidden.

    Mirrors `sanitize_repo_path` symlink/case safety without requiring the file to exist.
    """
    root = Path(repo_root).resolve()
    for rel in preset.allowed_paths + preset.tests:
        if is_forbidden(rel) or is_forbidden(rel + "/"):
            raise TaskParseError(f"preset {preset.alias}: forbidden path {rel}")
        resolved = (root / rel).resolve()
        try:
            canon = resolved.relative_to(root).as_posix()
        except ValueError:
            raise TaskParseError(f"preset {preset.alias}: path escapes the repository") from None
        if canon != rel:
            raise TaskParseError(f"preset {preset.alias}: path is not canonical (symlink or alias)")


def parse_do_command(
    text: str, repo_root: str | os.PathLike, unlocked_presets: Iterable[str]
) -> tuple[Preset, str]:
    """`/do <alias> <request>`: scope (paths, tests, L2) comes ONLY from the code registry."""
    if "\x00" in text:
        raise TaskParseError("NUL byte")
    m = _DO_RE.match(text)
    if not m:
        raise TaskParseError("usage: /do <preset> <request>  (see /bots)")
    alias, request = m.group(1), (m.group(2) or "").strip()
    if not PRESET_ALIAS_RE.match(alias) or alias not in PRESETS:
        raise TaskParseError("unknown preset (see /bots)")
    if alias not in frozenset(unlocked_presets):
        raise TaskParseError(f"preset {alias} is locked (add it to {UNLOCKED_PRESETS_ENV})")
    if not request:
        raise TaskParseError("empty request")
    if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in request):
        raise TaskParseError("control character in request")
    if len(request.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise TaskParseError(f"request exceeds {MAX_REQUEST_BYTES} UTF-8 bytes")
    _check_no_smuggling(request)
    preset = PRESETS[alias]
    _verify_preset_paths(preset, repo_root)
    return preset, request


# ======================================================= conversational text
_FLAG_INJECTION_RE = re.compile(r"(?:^|\s)--(?=\s|$|[A-Za-z])")
_ASK_CUES_KO = ("뭐", "무엇", "무슨", "왜", "어떻게", "어디", "언제", "누가", "어느", "몇", "알려", "설명", "궁금",
                "인가", "인지", "나요", "까요", "니까", "는지", "을까", "ㄴ가", "있어?", "있나", "되나", "맞아", "맞나")
_EDIT_CUES_KO = ("수정", "고쳐", "고치", "바꿔", "바꾸", "변경", "추가", "삭제", "제거", "만들어", "구현", "개선",
                 "리팩", "적용", "넣어", "빼줘", "빼 줘", "다듬", "업데이트", "교체", "정리해")
_ASK_CUES_EN = re.compile(r"\b(what|why|how|where|when|which|who|explain|does|is there)\b", re.I)
_EDIT_CUES_EN = re.compile(r"\b(fix|change|add|remove|delete|implement|update|refactor|rename|replace)\b", re.I)


def validate_conversational_text(text: str) -> str:
    """Normalize a plain chat message; reject control chars, oversize text and CLI-flag smuggling.

    Natural punctuation (`?`, `,`, `/`, `()`) is fine: this text is data, never a command line.
    """
    if not isinstance(text, str):
        raise ValueError("text required")
    if "\x00" in text:
        raise ValueError("NUL byte")
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    if any((ord(ch) < 32 and ch not in "\n\t") or ord(ch) == 127 for ch in s):
        raise ValueError("control character in message")
    s = s.strip()
    if not s:
        raise ValueError("empty message")
    if len(s.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise ValueError(f"message exceeds {MAX_REQUEST_BYTES} UTF-8 bytes")
    if "--tests=" in s.lower():
        raise ValueError("--tests= is not allowed (scope comes from the preset)")
    if _FLAG_INJECTION_RE.search(s):
        raise ValueError("'--' flags are not allowed in chat messages")
    return s


def classify_intent(text: str) -> str:
    """Deterministic routing: `ask` (read-only Q&A), `edit` (L2 preset task) or `ambiguous`."""
    s = (text or "").strip()
    ask = s.endswith(("?", "？")) or any(c in s for c in _ASK_CUES_KO) or bool(_ASK_CUES_EN.search(s))
    edit = any(c in s for c in _EDIT_CUES_KO) or bool(_EDIT_CUES_EN.search(s))
    if edit and not ask:
        return "edit"
    if ask and not edit:
        return "ask"
    return "ambiguous"


_LIVE_QUERY_CUES_KO = ("진단세션", "세션", "프로세스", "진행상태", "진행 상태", "진행현황", "진행 현황",
                       "진행중", "진행 중", "작업현황", "작업 현황", "보드")
_LIVE_QUERY_ACTION_KO = ("수정", "고쳐", "구현", "추가", "삭제", "변경", "만들어", "리팩토링",
                         "취소", "중지", "종료")
_LIVE_QUERY_SESSION_KO = ("진단세션", "세션", "프로세스")


def classify_live_query(text: str) -> str | None:
    """Read-only routing for live-status questions: `sessions` | `board` | `tasks` | None.

    Answered instantly from the bot's own views (never codex Q&A, never a task). Any edit/action
    word disqualifies the match so "진행상태 화면 수정해줘" still follows classify_intent().
    """
    s = (text or "").strip().replace("키보드", "")  # "키보드" must not read as "보드"
    if not s or not any(c in s for c in _LIVE_QUERY_CUES_KO):
        return None
    if any(c in s for c in _LIVE_QUERY_ACTION_KO):
        return None
    if any(c in s for c in _LIVE_QUERY_SESSION_KO):
        return "sessions"
    if "보드" in s:
        return "board"
    return "tasks"


# ============================================= edit-scope suggestion (read-only)
HUB_GIT_TIMEOUT = 1.5  # hub dirty check / `git ls-files`: fail-soft, never blocks /menu
MAX_SUGGESTED_PATHS = 5
MAX_TRACKED_FILES = 5000
# Keyword -> preset alias (home project only). Korean cues match as substrings, ASCII cues as words.
PRESET_KEYWORDS: Mapping[str, tuple[str, ...]] = {
    "travel": ("트래블", "항공", "환율", "여행", "travel", "flight"),
    "brief": ("시황", "브리핑", "증시", "briefing"),
    "kids": ("키즈", "해열제", "소아과", "어린이", "kids"),
    "admission": ("입시", "대학", "수시", "정시모집", "admission"),
    "silver": ("실버", "어르신", "복지", "silver"),
    "yolo": ("여가", "욜로", "1인", "날씨", "yolo"),
    "portal": ("포털", "허브", "구독", "portal"),
}
# Text that contains a keyword without meaning that bot (e.g. GitHub = 깃허브 ⊃ 허브).
_KEYWORD_NOISE = ("깃허브", "github", "키보드")
_SUGGEST_BANNED_TOP = frozenset({"data", "reports", "holdout_eval", "tests", "test", ".git", ".github"})
_SUGGEST_SKIP_STEMS = frozenset({"__init__", "__main__", "setup", "conftest"})
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")


def match_preset_keywords(text: str, unlocked_presets: Iterable[str]) -> list[str]:
    """Unlocked preset aliases whose keywords occur in `text` (registry order, no duplicates)."""
    low = (text or "").lower()
    for noise in _KEYWORD_NOISE:
        low = low.replace(noise, " ")
    words = set(_ASCII_WORD_RE.findall(low))
    unlocked = frozenset(unlocked_presets)
    hits: list[str] = []
    for alias, cues in PRESET_KEYWORDS.items():
        if alias not in PRESETS or alias not in unlocked:
            continue
        if any((c in words) if c.isascii() else (c in low) for c in cues):
            hits.append(alias)
    return hits


def is_safe_suggested_path(rel_path: str, project: ProjectSpec, protected: Iterable[str] = PROTECTED_PATHS) -> bool:
    """Pure (lexical) gate for an auto-suggested write path: an ASCII relative `.py` file that is
    never protected / forbidden / env / DB / data / reports / holdout / tests / runner / admin."""
    if not isinstance(rel_path, str) or not rel_path or len(rel_path) > 200:
        return False
    if not rel_path.endswith(".py") or not _PATH_CHARS_RE.match(rel_path):
        return False
    segs = rel_path.split("/")
    if any(s in ("", ".", "..") or s.startswith((".", "-")) for s in segs):
        return False
    low = rel_path.lower()
    lsegs = low.split("/")
    name = lsegs[-1]
    if any(".env" in s or ".sqlite" in s or ".db" in s for s in lsegs):
        return False
    if lsegs[0] in _SUGGEST_BANNED_TOP or "tests" in lsegs[:-1]:
        return False
    if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
        return False
    if name.endswith("bot_runner.py") or name == "admin_server.py":
        return False
    if is_forbidden(rel_path) or is_forbidden(rel_path + "/"):
        return False
    for prot in tuple(protected) + tuple(project.protected_paths) + ("AGENTS.md",):
        p = prot.rstrip("/").lower()
        if p and (low == p or low.startswith(p + "/")):
            return False
    return True


def suggest_scope(
    clean_text: str,
    focus_project: ProjectSpec,
    unlocked_presets: frozenset[str],
    tracked_py_files: Iterable[str] = (),
    protected: Iterable[str] = PROTECTED_PATHS,
) -> dict[str, Any] | None:
    """Read-only edit-scope recommendation for a bot-free edit message, or None (no safe match).

    1. Home project only: exactly ONE unlocked preset keyword match -> that preset's code-registry
       scope. Two or more matches are ambiguous and never auto-picked (None).
    2. Otherwise (any writable git project): tracked `.py` files whose path / file stem / module dir
       is named in the text, filtered through `is_safe_suggested_path`. More than
       MAX_SUGGESTED_PATHS equally good candidates is too broad (None).
    Nothing is created here; the caller shows a confirmation card first.
    """
    if not isinstance(clean_text, str) or not clean_text.strip() or not isinstance(focus_project, ProjectSpec):
        return None
    if not focus_project.writable or risk_exceeds("L2", focus_project.max_risk):
        return None
    if focus_project.project_id == DEFAULT_PROJECT_ID:
        hits = match_preset_keywords(clean_text, unlocked_presets)
        if len(hits) == 1:
            preset = PRESETS[hits[0]]
            return {"match_kind": "preset", "alias": preset.alias, "allowed_paths": list(preset.allowed_paths),
                    "acceptance_tests": list(preset.tests)}
        if len(hits) > 1:
            return None
    low = clean_text.lower()
    words = set(_ASCII_WORD_RE.findall(low))
    best: dict[str, int] = {}
    for n, rel in enumerate(tracked_py_files):
        if n >= MAX_TRACKED_FILES:
            break
        if not is_safe_suggested_path(rel, focus_project, protected):
            continue
        segs = rel.lower().split("/")
        stem = segs[-1][:-3]
        if stem in _SUGGEST_SKIP_STEMS:
            continue
        if rel.lower() in low:
            score = 3
        elif len(stem) >= 3 and (stem in words or f"{stem}.py" in low):
            score = 2
        elif any(len(d) >= 4 and d in words for d in segs[:-1]):
            score = 1
        else:
            continue
        best[rel] = max(score, best.get(rel, 0))
    if not best:
        return None
    top = max(best.values())
    picked = sorted(r for r, s in best.items() if s == top)
    if len(picked) > MAX_SUGGESTED_PATHS:
        return None  # too broad to recommend safely
    return {"match_kind": "path", "alias": None, "allowed_paths": picked,
            "acceptance_tests": list(focus_project.default_tests)}


def _default_git_dirty(root: Path) -> int | None:
    """Number of `git status --porcelain` lines (None on error). Bounded by HUB_GIT_TIMEOUT."""
    st = _git(Path(root), "status", "--porcelain", timeout=HUB_GIT_TIMEOUT)
    if st.returncode != 0:
        return None
    return sum(1 for line in st.stdout.splitlines() if line.strip())


def _default_tracked_py_files(project: ProjectSpec) -> list[str]:
    """`git ls-files *.py` of the project (bounded by HUB_GIT_TIMEOUT and MAX_TRACKED_FILES)."""
    st = _git(project.root_path, "ls-files", "-z", "--", "*.py", timeout=HUB_GIT_TIMEOUT)
    if st.returncode != 0:
        return []
    return [x for x in st.stdout.split("\0") if x][:MAX_TRACKED_FILES]


# ================================================================ formatting
class MessageTooLong(ValueError):
    pass


def validate_callback_data(data: str) -> str:
    try:
        raw = data.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("callback_data must be ASCII") from None
    if len(raw) > MAX_CALLBACK_BYTES:
        raise ValueError(f"callback_data is {len(raw)} bytes (> {MAX_CALLBACK_BYTES})")
    if not (CALLBACK_RE.match(data) or STATELESS_TASK_CB_RE.match(data) or AF3_CALLBACK_RE.match(data)):
        raise ValueError("callback_data does not match af2|<op>|<token> or af3|<op>|<arg>")
    return data


def stateless_task_button(label: str, op: str, task_id: str) -> dict[str, str] | None:
    """`af2|v|<tid>` / `af2|l|<tid>` button, or None if the task id would not fit in 64 bytes."""
    data = f"{CALLBACK_PREFIX}|{op}|{task_id}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES or not STATELESS_TASK_CB_RE.match(data):
        return None
    return {"text": label, "callback_data": validate_callback_data(data)}


def af3_button(label: str, op: str, arg: str) -> dict[str, str] | None:
    """`af3|<op>|<arg>` button (<= 64 ASCII bytes), or None if `arg` does not fit the grammar."""
    data = f"{AF3_PREFIX}|{op}|{arg}"
    if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES or not AF3_CALLBACK_RE.match(data):
        return None
    return {"text": label, "callback_data": validate_callback_data(data)}


# ------------------------------------------------- human-readable status badges
# (emoji, short Korean label, one-line explanation). State wins over liveness so CANCELLED is
# never shown as a failure and gated states always read as "approval pending".
_STATE_BADGES: dict[str, tuple[str, str, str]] = {
    "CANCEL_REQUESTED": ("⛔", "중지 요청됨", "워커가 현재 단계를 안전하게 끝내고 취소로 마무리합니다 (재시도·대체 AI 없음)."),
    "CANCELLED": ("⚪", "취소됨", "사람이 취소한 작업입니다 (실패 아님)."),
    "FAILED": ("❌", "실패", "작업이 실패로 끝났습니다."),
    "MERGED": ("✅", "완료", "main 에 병합되었습니다."),
    "DISCARDED": ("\U0001f5d1", "폐기됨", "후보 변경을 폐기했습니다 (patch 보존)."),
    "AWAITING_START_AUTH": ("\U0001f7e3", "승인 대기", "▶️ Start 를 눌러야 코드 작업이 시작됩니다."),
    "SINGLE_PROVIDER_REVIEW_REQUIRED": ("\U0001f7e3", "승인 대기", "독립 리뷰어가 없어 사람의 코드 확인이 필요합니다."),
    "AWAITING_MERGE": ("\U0001f7e3", "승인 대기", "검증·리뷰 통과 — 병합 승인을 기다립니다."),
    "BLOCKED": ("\U0001f7e0", "차단됨", "안전 게이트에서 멈췄습니다. 아래 사유 확인 후 정리(/status)하세요."),
    "GUARDRAIL_BLOCKED": ("\U0001f7e0", "차단됨", "안전 규칙 위반이 감지되어 멈췄습니다. 사유 확인 후 폐기하세요."),
}
_LIVENESS_BADGES: dict[str, tuple[str, str, str]] = {
    "ACTIVE": ("\U0001f7e2", "작업 중", "AI/검증이 실행 중입니다."),
    "QUIET": ("\U0001f7e1", "응답 대기 중", "실행 중이지만 최근 출력이 없습니다 (생각 중일 수 있음)."),
    "STALLED": ("\U0001f534", "멈춤 의심", "하트비트가 끊겼습니다. 워커/프로세스를 확인하세요."),
    "WAITING_HUMAN": ("\U0001f7e3", "승인 대기", "사람의 결정을 기다립니다."),
    "QUEUED": ("\U0001f535", "대기열", "워커가 곧 처리합니다."),
    "DONE": ("✅", "완료", "작업이 끝났습니다."),
    "FAILED": ("❌", "실패", "작업이 실패로 끝났습니다."),
}
_STATE_STEP_KO: dict[str, str] = {
    "RECEIVED": "접수", "PREFLIGHTED": "사전 점검", "CLASSIFIED": "분류", "PLANNING": "계획·감사",
    "AUDITED": "감사 완료", "PLAN_READY": "계획 확정", "AWAITING_START_AUTH": "시작 승인 대기",
    "WORKTREE_READY": "작업 공간 준비", "IMPLEMENTING": "코드 작성", "CHECKPOINTED": "체크포인트",
    "VERIFYING": "테스트 검증", "REVIEWING": "교차 리뷰", "AWAITING_MERGE": "병합 승인 대기",
    "MERGED": "병합 완료", "RETRY_WAIT": "재시도 대기", "RECOVERY_PENDING": "복구 대기",
    "SINGLE_PROVIDER_REVIEW_REQUIRED": "사람 리뷰 대기", "CANCEL_REQUESTED": "중지 요청",
    "BLOCKED": "진행 차단(확인 필요)", "GUARDRAIL_BLOCKED": "안전 규칙 차단", "FAILED": "실패",
    "CANCELLED": "취소됨", "DISCARDED": "폐기됨",
}
# States whose card should explain *why* the task stopped (plain Korean, 1 line).
_REASON_STATES = frozenset({"BLOCKED", "GUARDRAIL_BLOCKED", "FAILED"})
_DISCARD_HINT_STATES = frozenset({"BLOCKED", "GUARDRAIL_BLOCKED"})
_INBOX_AWAITING_STATES = frozenset({"AWAITING_START_AUTH", "SINGLE_PROVIDER_REVIEW_REQUIRED", "AWAITING_MERGE"})
_REASON_MAX = 90
_PATHLIKE_RE = re.compile(r"(?:[A-Za-z]:)?(?:[\\/][^\s\\/'\"]+){1,}[\\/]?|[^\s'\"]+[\\/][^\s'\"]+")
_REASON_RULES: tuple[tuple[Callable[[str], bool], str], ...] = (
    (lambda s: "AUDIT_BLOCKED" in s and any(k in s.lower() for k in ("permission", "inaccessible")),
     "사전 감사에서 저장소 접근 권한 문제로 차단됨"),
    (lambda s: "AUDIT_BLOCKED" in s and any(k in s.lower() for k in ("ambiguous", "allowed_paths", "outside")),
     "요청이 모호하거나 허용 범위 밖 파일이 포함되어 차단됨"),
    (lambda s: "AUDIT_BLOCKED" in s, "사전 AI 감사에서 안전상 보류됨"),
    (lambda s: re.search(r"\bL3\b", s) is not None, "고위험(배포·DB) 작업이라 자동 실행이 제한됨"),
    (lambda s: "BACKLOG_SCOPE_REQUIRED" in s or "scope" in s.lower(), "수정할 파일 범위가 지정되지 않아 대기/차단됨"),
    (lambda s: any(k in s for k in ("PROJECT_", "registry_fingerprint", "allow_write")),
     "프로젝트 설정이 변경되었거나 쓰기가 잠겨 차단됨"),
    (lambda s: "guardrail" in s.lower() or any(k in s for k in ("SKIP_ADDED", "FORBIDDEN")),
     "금지된 경로 수정 또는 테스트 약화가 감지되어 차단됨"),
)


def _friendly_reason(task: dict[str, Any], events: Iterable[dict[str, Any]] = ()) -> str:
    """One short plain-Korean line explaining why `task` stopped ("" if nothing is recorded).

    Sources: the newest event reason that entered the current state, then `last_error`. Known
    technical codes are translated; otherwise the first line is normalized, paths are masked and
    the result is truncated (never a raw stack trace). Plain text — the caller escapes it."""
    state = task.get("state")
    ev_reason = ""
    try:
        for e in reversed(list(events or ())):
            if e.get("reason") and (e.get("to_state") == state or not ev_reason):
                ev_reason = str(e["reason"])
                if e.get("to_state") == state:
                    break
    except Exception:
        ev_reason = ""
    last_error = str(task.get("last_error") or "")
    combined = f"{last_error}\n{ev_reason}".strip()
    if not combined:
        return ""
    for match, text in _REASON_RULES:
        if match(combined):
            return text
    raw = ev_reason or last_error
    first = ""
    for ln in SafeHtmlFormatter.normalize_plain(raw).split("\n"):
        ln = ln.strip()
        if ln and not ln.startswith(("Traceback", "File \"")):
            first = ln
            break
    first = re.sub(r"\s+", " ", _PATHLIKE_RE.sub("…", first)).strip()
    if not first:
        return "자세한 사유는 진행 로그에서 확인하세요"
    return first if len(first) <= _REASON_MAX else first[:_REASON_MAX - 1] + "…"


def _short_request(task: dict[str, Any], limit: int) -> str:
    """First non-empty line of the task request (plain text, truncated; caller escapes)."""
    raw = task.get("request_text") or task.get("request") or ""
    for ln in SafeHtmlFormatter.normalize_plain(raw).split("\n"):
        ln = re.sub(r"\s+", " ", ln).strip()
        if ln:
            return ln if len(ln) <= limit else ln[:limit - 1] + "…"
    return ""


def status_badge(state: str, liveness: str | None = None) -> tuple[str, str, str]:
    """(emoji, label, explanation) for a task. CANCELLED (⚪ 취소됨) is never rendered as FAILED."""
    if state in _STATE_BADGES:
        return _STATE_BADGES[state]
    if liveness in _LIVENESS_BADGES:
        return _LIVENESS_BADGES[liveness]
    return ("\U0001f535", "대기열", "워커가 곧 처리합니다.")


def cancellable_state(state: str) -> bool:
    return state not in TERMINAL_STATES and state != "CANCEL_REQUESTED"


# Telegram UI style (kept in sync with market_brief/channels/tg_ui_style.py; auto_factory stays
# independent of market_brief, so the values are duplicated here on purpose).
TG_DIVIDER = "──────────────"
TG_BULLET = "•"
NAV_HOME = "\U0001f3e0 홈"
NAV_BACK = "◀ 이전"


class SafeHtmlFormatter:
    """[TG-01]/[TG-02]: escape every dynamic value; allow only b/i/code/pre/a/blockquote; enforce limits.

    `<blockquote>` is allowed only in its plain form (attributes such as `expandable` are rejected)."""

    ALLOWED_TAGS = frozenset({"b", "i", "code", "pre", "a", "blockquote"})
    _TAG_RE = re.compile(r"<(/?)([A-Za-z0-9]+)((?:\s[^>]*)?)>")
    _HREF_RE = re.compile(r'^\s+href="https://[^"\s<>]+"$')

    def __init__(self, max_visible: int = MAX_VISIBLE, max_html: int = MAX_HTML):
        self.max_visible = max_visible
        self.max_html = max_html

    @staticmethod
    def esc(value: Any, limit: int | None = None) -> str:
        """Truncate the *plain text* first, then escape (never cuts an entity or a tag)."""
        s = "" if value is None else str(value)
        if limit is not None and len(s) > limit:
            s = s[: max(0, limit - 1)] + "…"
        return html.escape(s, quote=True)

    @staticmethod
    def normalize_plain(value: Any) -> str:
        """Unify newlines and drop C0/DEL control characters (keeps `\\n` and `\\t`)."""
        s = "" if value is None else str(value)
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        return "".join(ch for ch in s if ch in "\n\t" or not (ord(ch) < 32 or ord(ch) == 127))

    @classmethod
    def esc_html_budget(cls, value: Any, max_visible: int, max_html: int) -> str:
        """Longest escaped prefix (+ "…" when cut) within BOTH the visible and the HTML budget.

        The plain text is cut before escaping, so an entity like `&lt;` is never split.
        """
        s = cls.normalize_plain(value)

        def candidate(k: int) -> str:
            return s[:k] + ("…" if k < len(s) else "")

        def fits(k: int) -> bool:
            cand = candidate(k)
            return len(cand) <= max_visible and len(html.escape(cand, quote=True)) <= max_html

        if fits(len(s)):
            return html.escape(s, quote=True)
        if not fits(0):
            return ""
        lo, hi = 0, len(s) - 1
        while lo < hi:  # escaped length is monotonic in k
            mid = (lo + hi + 1) // 2
            if fits(mid):
                lo = mid
            else:
                hi = mid - 1
        return html.escape(candidate(lo), quote=True)

    def b(self, v: Any, limit: int = 200) -> str:
        return f"<b>{self.esc(v, limit)}</b>"

    def i(self, v: Any, limit: int = 300) -> str:
        return f"<i>{self.esc(v, limit)}</i>"

    def code(self, v: Any, limit: int = 200) -> str:
        return f"<code>{self.esc(v, limit)}</code>"

    def pre(self, v: Any, limit: int = 1000) -> str:
        return f"<pre>{self.esc(v, limit)}</pre>"

    def quote(self, v: Any, limit: int = 300) -> str:
        """Plain `<blockquote>` around escaped text (no attributes, [TG-02])."""
        return f"<blockquote>{self.esc(v, limit)}</blockquote>"

    def link(self, href: str, label: Any) -> str:
        if not re.match(r"^https://[^\s\"<>]+$", href or ""):
            raise ValueError("only plain https links are allowed")
        return f'<a href="{html.escape(href, quote=True)}">{self.esc(label, 100)}</a>'

    @staticmethod
    def visible_len(text: str) -> int:
        return len(html.unescape(re.sub(r"<[^>]+>", "", text)))

    def finalize(self, text: str) -> str:
        for closing, name, attrs in self._TAG_RE.findall(text):
            if name.lower() not in self.ALLOWED_TAGS:
                raise ValueError(f"tag <{name}> not allowed")
            if attrs and not (name.lower() == "a" and not closing and self._HREF_RE.match(attrs)):
                raise ValueError(f"attributes not allowed on <{name}>")
        if self.visible_len(text) > self.max_visible:
            raise MessageTooLong(f"visible length {self.visible_len(text)} > {self.max_visible}")
        if len(text) > self.max_html:
            raise MessageTooLong(f"html length {len(text)} > {self.max_html}")
        return text

    @staticmethod
    def button(label: str, op: str, token: str) -> dict[str, str]:
        return {"text": label, "callback_data": validate_callback_data(f"{CALLBACK_PREFIX}|{op}|{token}")}

    @staticmethod
    def markup(rows: list[list[dict[str, str]]]) -> dict[str, Any] | None:
        rows = [r for r in rows if r]
        for row in rows:
            for btn in row:
                validate_callback_data(btn["callback_data"])
        return {"inline_keyboard": rows} if rows else None


# =============================================================== rate limit
class RateLimiter:
    """[TG-04]: <= 25 msg/s globally and >= 1 s between messages to the same chat.

    Shared by outbox dispatch, interactive replies AND callback answers.
    """

    def __init__(
        self,
        global_per_sec: int = 25,
        per_chat_interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.global_per_sec = global_per_sec
        self.per_chat_interval = per_chat_interval
        self.clock = clock
        self.sleep = sleep
        self._global: deque[float] = deque()
        self._chat: dict[int, float] = {}

    def wait(self, chat_id: int | None = None) -> float:
        waited = 0.0
        while True:
            now = self.clock()
            while self._global and self._global[0] <= now - 1.0:
                self._global.popleft()
            delay = 0.0
            if len(self._global) >= self.global_per_sec:
                delay = self._global[0] + 1.0 - now
            if chat_id is not None and chat_id in self._chat:
                delay = max(delay, self._chat[chat_id] + self.per_chat_interval - now)
            if delay <= 0:
                self._global.append(now)
                if chat_id is not None:
                    self._chat[chat_id] = now
                return waited
            self.sleep(delay)
            waited += delay


# ================================================================ transport
class TgError(Exception):
    pass


class TgRetryAfter(TgError):
    """HTTP 429: definitely not delivered; safe to retry after `retry_after` seconds."""

    def __init__(self, retry_after: float):
        super().__init__(f"429 retry after {retry_after}")
        self.retry_after = float(retry_after)


class TgUnknown(TgError):
    """Timeout / connection reset / 5xx: the message may or may not have been delivered."""


class TgRejected(TgError):
    """4xx (not 429): definitively rejected, never delivered."""


class HttpTransport:
    """Minimal Bot API client (stdlib only). Error texts never include the token/URL."""

    def __init__(self, token: str, timeout: float = 15.0):
        if not BOT_TOKEN_RE.match(token or ""):
            raise ConfigError("invalid dev bot token")
        self._base = f"https://api.telegram.org/bot{token}/"
        self.timeout = timeout

    def _call(self, method: str, payload: dict[str, Any], timeout: float | None = None) -> Any:
        req = urllib.request.Request(
            self._base + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except Exception:
                body = {}
            if exc.code == 429:
                retry = (body.get("parameters") or {}).get("retry_after") or exc.headers.get("Retry-After") or 1
                raise TgRetryAfter(float(retry)) from None
            if exc.code >= 500:
                raise TgUnknown(f"HTTP {exc.code}") from None
            raise TgRejected(f"HTTP {exc.code}: {str(body.get('description', ''))[:200]}") from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            raise TgUnknown(type(exc).__name__) from None
        except ValueError:
            raise TgUnknown("unparseable response") from None
        if not body.get("ok"):
            raise TgRejected(str(body.get("description", "not ok"))[:200])
        return body.get("result")

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None,
                     reply_to_message_id: int | None = None) -> int:
        payload: dict[str, Any] = {
            "chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {"message_id": int(reply_to_message_id),
                                           "allow_sending_without_reply": True}
        return int((self._call("sendMessage", payload) or {}).get("message_id", 0))

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self._call("editMessageText", payload)

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> bool:
        return self._call("answerCallbackQuery", {"callback_query_id": callback_query_id, "text": text[:180]}) is True

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict[str, Any]]:
        payload = {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        return list(self._call("getUpdates", payload, timeout=timeout + 10) or [])

    def get_me(self) -> dict[str, Any]:
        me = self._call("getMe", {})
        if not isinstance(me, dict):
            raise TgRejected("getMe returned no bot object")
        return me

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        return self._call("setMyCommands", {"commands": list(commands)}) is True

    def set_chat_menu_button(self, menu_button: dict[str, str] | None = None) -> bool:
        payload: dict[str, Any] = {"menu_button": menu_button or {"type": "commands"}}
        return self._call("setChatMenuButton", payload) is True


class FakeTransport:
    """Offline transport for `--demo` and tests. Scripts are lists of exceptions / return values."""

    def __init__(self) -> None:
        self.send_script: list[Any] = []
        self.answer_script: list[Any] = []
        self.edit_script: list[Any] = []
        self.sent: list[dict[str, Any]] = []
        self.send_attempts = 0
        self.edits: list[dict[str, Any]] = []
        self.answers: list[str] = []
        self.updates: list[dict[str, Any]] = []
        self._mid = 1000

    @staticmethod
    def _step(script: list[Any]) -> Any:
        step = script.pop(0) if script else None
        if isinstance(step, BaseException):
            raise step
        return step

    def send_message(self, chat_id, text, reply_markup=None, reply_to_message_id: int | None = None) -> int:
        self.send_attempts += 1
        self._step(self.send_script)
        self._mid += 1
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup, "message_id": self._mid,
                          "reply_to_message_id": reply_to_message_id})
        return self._mid

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None) -> None:
        self._step(self.edit_script)
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup})

    def answer_callback_query(self, callback_query_id, text="") -> bool:
        step = self._step(self.answer_script)
        if step is False:
            return False
        self.answers.append(callback_query_id)
        return True

    def get_updates(self, offset, timeout=0) -> list[dict[str, Any]]:
        return [u for u in list(self.updates) if u["update_id"] >= offset]

    def get_me(self) -> dict[str, Any]:
        self.get_me_calls = getattr(self, "get_me_calls", 0) + 1
        return {"id": 1, "is_bot": True, "username": "af_fake_bot"}

    def set_my_commands(self, commands) -> bool:
        self.commands = [dict(c) for c in commands]
        return True

    def set_chat_menu_button(self, menu_button=None) -> bool:
        self.menu_button = dict(menu_button or {"type": "commands"})
        return True

    def buttons(self, index: int = -1, source: str = "sent") -> dict[str, str]:
        """Map op -> token for the inline keyboard of a sent/edited message (test helper)."""
        msg = (self.sent if source == "sent" else self.edits)[index]
        out: dict[str, str] = {}
        for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
            for btn in row:
                _, op, token = btn["callback_data"].split("|")
                out[op] = token
        return out


# ============================================================ merge gateway
@dataclass
class MergeOutcome:
    ok: bool
    code: str
    detail: str = ""
    intent_id: str | None = None
    head: str | None = None
    cleanup_ok: bool | None = None


class MergeCoordinator:
    """The only path to MERGED: intent journal -> project re-verification -> live verification ->
    ff-only -> finalize -> cleanup. Every step runs against the task's OWN project repository."""

    RETRYABLE = frozenset({"MAIN_DIRTY", "MERGE_LOCKED"})
    RETRYABLE_CONTEXT = frozenset({"STOPPED"})  # kill switch: refuse now, never park the task

    def __init__(self, db: CoordinatorDB, wtm: WorktreeManager, guard: GuardrailChecker,
                 artifacts_dir: str | os.PathLike, require_supervisor_lock: bool = False,
                 resolver: ProjectContextResolver | None = None, stop_flag: str | os.PathLike | None = None):
        self.db = db
        self.wtm = wtm
        self.guard = guard
        self.artifacts_dir = Path(artifacts_dir)
        self.require_supervisor_lock = require_supervisor_lock
        # Without an explicit resolver only the home project is known (default registry, process env
        # ignored): any other project's task fails closed (PROJECT_UNKNOWN -> BLOCKED).
        self.resolver = resolver or ProjectContextResolver(
            lambda: load_registry(wtm.repo_root, None, env={}), wtm.worktrees_dir, home_wtm=wtm, home_guard=guard,
        )
        self.stop_flag = Path(stop_flag) if stop_flag else None

    def _block_task(self, task_id: str, reason: str) -> None:
        task = self.db.get_task(task_id)
        if task["state"] not in TERMINAL_STATES and task["state"] != "BLOCKED":
            self.db.transition(task_id, task["state_version"], "BLOCKED", "merge-coordinator", reason[:500])

    def _context(self, task: dict[str, Any]):
        """Fresh registry + policy + fingerprint + root + STOP + candidate slot. Never touches Git state."""
        ctx = self.resolver.resolve(task.get("project_id") or DEFAULT_PROJECT_ID, risk_level=task["risk_level"],
                                    fingerprint=task.get("registry_fingerprint"))
        if (self.stop_flag is not None and os.path.lexists(self.stop_flag)) or ctx.stop_requested():
            raise ProjectContextError("STOPPED", "STOP.flag present (global or project-local)")
        wt = task.get("worktree_path")
        if wt and not same_path(wt, ctx.wtm.path_for(task["id"])):
            raise ProjectContextError("CANDIDATE_PATH_MISMATCH", "worktree_path is not this project's slot")
        return ctx

    def merge(self, task_id: str, actor: str) -> MergeOutcome:
        if self.require_supervisor_lock:  # lock order: supervisor.lock -> merge.lock
            assert_supervisor_lock_held()
        try:
            intent = self.db.begin_merge_intent(task_id, actor)
        except (CoordinatorError, KeyError) as exc:
            return MergeOutcome(False, "INTENT_REJECTED", str(exc))
        task = self.db.get_task(task_id)
        try:
            try:
                ctx = self._context(task)
            except ProjectContextError:
                raise
            except Exception as exc:  # unexpected resolver failure: fail closed, Git untouched
                raise ProjectContextError("PROJECT_ERROR", type(exc).__name__) from None
        except ProjectContextError as exc:
            retryable = exc.code in self.RETRYABLE_CONTEXT
            self.db.abort_merge_intent(intent, f"PROJECT_CONTEXT: {exc}", "ABORTED" if retryable else "BLOCKED")
            if not retryable:
                self._block_task(task_id, f"MERGE_PROJECT_{exc.code}: {exc}")
            return MergeOutcome(False, exc.code, str(exc), intent)
        wtm = ctx.wtm
        try:
            head = wtm.merge_candidate(task, ctx.guard)
        except MergeError as exc:
            retryable = exc.code in self.RETRYABLE
            self.db.abort_merge_intent(
                intent, str(exc), "ABORTED" if retryable or isinstance(exc, MergeConflictError) else "BLOCKED"
            )
            if not retryable:
                self._block_task(task_id, f"MERGE_{exc.code}: {exc}")
            return MergeOutcome(False, exc.code, str(exc), intent)
        except Exception as exc:  # unexpected: decide from Git's actual state, never guess
            if wtm.head_sha() != task["target_sha"]:
                self.db.abort_merge_intent(intent, f"unexpected: {exc}", "BLOCKED")
                self._block_task(task_id, f"MERGE_ERROR: {type(exc).__name__}")
                return MergeOutcome(False, "MERGE_ERROR", str(exc), intent)
            head = task["target_sha"]
        self.db.mark_merge_intent_git_merged(intent)
        self.db.finalize_merge(intent, head)
        cleanup_ok = True
        try:
            info = WorktreeInfo(task_id, task["worktree_path"], wtm.branch_for(task_id), task["base_sha"])
            wtm.cleanup(info, self.artifacts_dir, delete_branch=True)
        except Exception as exc:  # the merge is committed; record, never roll back
            self.db.mark_orphan_cleanup(intent, f"cleanup failed: {exc}")
            cleanup_ok = False
        return MergeOutcome(True, "MERGED", "", intent, head, cleanup_ok)


# ================================================================= renderer
_STATE_BUTTONS = {
    "AWAITING_START_AUTH": (("s", "▶️ Start"), ("c", "❌ Cancel")),
    "SINGLE_PROVIDER_REVIEW_REQUIRED": (("d", "\U0001f50d Diff"), ("r", "✅ Manual review"), ("x", "\U0001f5d1 Discard")),
    "AWAITING_MERGE": (("d", "\U0001f50d Diff"), ("m", "\U0001f500 Merge"), ("x", "\U0001f5d1 Discard")),
    "BLOCKED": (("d", "\U0001f50d Diff"), ("x", "\U0001f5d1 Discard")),
    "GUARDRAIL_BLOCKED": (("d", "\U0001f50d Diff"), ("x", "\U0001f5d1 Discard")),
}


class TaskRenderer:
    def __init__(self, db: CoordinatorDB, fmt: SafeHtmlFormatter, admin_id: int, wtm: WorktreeManager,
                 artifacts_dir: str | os.PathLike, wtm_for: Callable[[str], WorktreeManager] | None = None):
        self.db = db
        self.fmt = fmt
        self.admin_id = admin_id
        self.wtm = wtm
        self.artifacts_dir = Path(artifacts_dir)
        self.wtm_for = wtm_for  # project_id -> that project's WorktreeManager (raises if unavailable)

    def _task_wtm(self, task: dict[str, Any]) -> WorktreeManager | None:
        """The task's own project WorktreeManager, or None if the project cannot be resolved."""
        if self.wtm_for is None:
            return self.wtm
        try:
            return self.wtm_for(task.get("project_id") or DEFAULT_PROJECT_ID)
        except Exception:
            return None

    def task_card(self, task: dict[str, Any], reason: str = "", with_buttons: bool = True,
                  extra_lines: Iterable[str] = ()) -> tuple[str, dict | None]:
        """`extra_lines` must already be escaped HTML (built with `self.fmt`)."""
        f = self.fmt
        lines = [
            f"<b>auto_factory</b> · {f.code(task['id'], 64)}",
            f"State: {f.b(task['state'], 40)} (v{int(task['state_version'])}) · {f.esc(task['risk_level'], 4)}",
            f"Request: {f.esc(task['request'], 300)}",
            f"Paths: {f.code(', '.join(task['allowed_paths']), 300)}",
        ]
        if reason:
            lines.append(f"Reason: {f.i(reason, 300)}")
        if task.get("target_sha"):
            lines.append(f"target {f.code(task['target_sha'][:12], 12)} · diff {f.code((task.get('diff_sha256') or '')[:12], 12)}")
        lines.extend(extra_lines)
        markup = None
        if with_buttons:
            row = []
            for op, label in _STATE_BUTTONS.get(task["state"], ()):
                if op == "d" and not self._has_diff(task):
                    continue
                token = self.db.issue_action_token(
                    task["id"], op, self.admin_id, self.admin_id, expected_version=task["state_version"]
                )
                row.append(f.button(label, op, token))
            markup = f.markup([row])
        return f.finalize("\n".join(lines)), markup

    def _has_diff(self, task: dict[str, Any]) -> bool:
        wt = task.get("worktree_path")
        return bool(task.get("base_sha")) and (
            bool(wt and Path(wt).is_dir()) or (self.artifacts_dir / f"{task['id']}.patch").is_file()
        )

    def diff_view(self, task: dict[str, Any]) -> str:
        f = self.fmt
        wt, base = task.get("worktree_path"), task.get("base_sha")
        stat, patch = "", ""
        wtm = self._task_wtm(task) if (wt and Path(wt).is_dir() and base) else None
        if wtm is not None and same_path(wt, wtm.path_for(task["id"])):
            stat = wtm.git("diff", "--stat", base, "HEAD", cwd=wt, check=False)
            patch = wtm.diff_bytes(wt, base).decode("utf-8", "replace")
        else:
            p = self.artifacts_dir / f"{task['id']}.patch"
            if p.is_file():
                patch = p.read_text(encoding="utf-8", errors="replace")
        head = (
            f"<b>Diff</b> {f.code(task['id'], 64)} · target {f.code((task.get('target_sha') or '-')[:12], 12)}"
        )
        return f.finalize("\n".join([head, f.pre(stat or "(no stat)", 400), f.pre(patch or "(empty)", 1100)]))


# =========================================================== outbox dispatch
class OutboxDispatcher:
    def __init__(self, db: CoordinatorDB, transport: Any, limiter: RateLimiter, renderer: TaskRenderer,
                 admin_chat_id: int, boot_id: str | None = None, owner: str | None = None):
        self.db = db
        self.transport = transport
        self.limiter = limiter
        self.renderer = renderer
        self.admin_chat_id = admin_chat_id
        self.boot_id = boot_id or uuid.uuid4().hex
        self.owner = owner or f"dispatch:{uuid.uuid4().hex[:12]}"

    def boot(self) -> dict[str, int]:
        tg = self.db.expire_stale_outbox_on_boot(self.boot_id)
        qa = self.db.expire_stale_qa_outbox_on_boot(self.boot_id)
        return {k: tg.get(k, 0) + qa.get(k, 0) for k in set(tg) | set(qa)}

    def _marks(self, qa: bool) -> dict[str, Callable[..., bool]]:
        d = self.db
        if qa:
            return {"sent": d.mark_qa_outbox_sent, "retry": d.mark_qa_outbox_retry, "unknown": d.mark_qa_outbox_unknown,
                    "failed": d.mark_qa_outbox_failed, "expired": d.mark_qa_outbox_expired}
        return {"sent": d.mark_outbox_sent, "retry": d.mark_outbox_retry, "unknown": d.mark_outbox_unknown,
                "failed": d.mark_outbox_failed, "expired": d.mark_outbox_expired}

    def dispatch_once(self, limit: int = 10) -> dict[str, int]:
        stats = {"sent": 0, "retry": 0, "unknown": 0, "failed": 0, "expired": 0}
        for row in self.db.claim_outbox(self.owner, self.boot_id, limit):
            self._dispatch_tg_row(row, stats)
        for row in self.db.claim_qa_outbox(self.owner, self.boot_id, limit):
            self._dispatch_qa_row(row, stats)
        return stats

    def _dispatch_tg_row(self, row: dict[str, Any], stats: dict[str, int]) -> None:
        marks = self._marks(qa=False)
        rid = row["id"]
        if row["chat_id"] != self.admin_chat_id:
            marks["failed"](rid, self.owner, "chat is not the admin chat")
            stats["failed"] += 1
            return
        try:
            payload = json.loads(row["payload_json"])
            task = self.db.get_task(row["task_id"])
            if task["state_version"] != payload.get("state_version"):
                marks["expired"](rid, self.owner, "superseded by a newer state")
                stats["expired"] += 1
                return
            text, markup = self.renderer.task_card(task, payload.get("reason", ""))
        except Exception as exc:  # render failure: nothing was sent
            marks["failed"](rid, self.owner, f"render: {type(exc).__name__}: {exc}")
            stats["failed"] += 1
            return
        self._deliver(row, text, markup, marks, stats)

    def _dispatch_qa_row(self, row: dict[str, Any], stats: dict[str, int]) -> None:
        """Q&A answers/notices: rendered from the payload alone (never touches `tasks`)."""
        marks = self._marks(qa=True)
        rid = row["id"]
        if row["chat_id"] != self.admin_chat_id:
            marks["failed"](rid, self.owner, "chat is not the admin chat")
            stats["failed"] += 1
            return
        try:
            text = self._format_qa_message(row["payload_json"])
        except Exception as exc:  # render failure: nothing was sent
            marks["failed"](rid, self.owner, f"render: {type(exc).__name__}")
            stats["failed"] += 1
            return
        self._deliver(row, text, None, marks, stats)

    def _deliver(self, row: dict[str, Any], text: str, markup: dict | None,
                 marks: dict[str, Callable[..., bool]], stats: dict[str, int]) -> None:
        rid = row["id"]
        self.limiter.wait(row["chat_id"])
        try:
            self.transport.send_message(row["chat_id"], text, markup)
        except TgRetryAfter as exc:
            marks["retry"](rid, self.owner, exc.retry_after, str(exc))
            stats["retry"] += 1
        except TgRejected as exc:
            marks["failed"](rid, self.owner, str(exc))
            stats["failed"] += 1
        except Exception as exc:  # timeout / reset / 5xx / anything else: may have been sent
            marks["unknown"](rid, self.owner, f"{type(exc).__name__}: {exc}")
            stats["unknown"] += 1
        else:
            marks["sent"](rid, self.owner)
            stats["sent"] += 1

    def _format_qa_message(self, payload_json: str) -> str:
        from .guardrails import redact_secrets

        f = self.renderer.fmt
        payload = json.loads(payload_json)
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        qa_id = str(payload.get("qa_id") or "?")
        alias = payload.get("preset_alias")
        scope = PRESETS[alias].label if isinstance(alias, str) and alias in PRESETS else "저장소 전체"
        question = redact_secrets(payload.get("question") or "")
        if payload.get("kind") == "fail":
            lines = [f"<b>⚠️ 질문 처리 실패</b> · {f.code(qa_id, 24)} · {f.esc(scope, 40)}",
                     f"Q: {f.esc(f.normalize_plain(question), 200)}",
                     f.esc(f.normalize_plain(redact_secrets(payload.get("text") or "")), 500)]
            return f.finalize("\n".join(lines))
        refs = [redact_secrets(r) for r in (payload.get("refs") or []) if isinstance(r, str)][:5]
        header = "\n".join([
            f"<b>\U0001f4ac 답변</b> · {f.code(qa_id, 24)} · {f.esc(scope, 40)}",
            f"Q: {f.esc(f.normalize_plain(question), 200)}",
            "",
        ])
        footer = ("\n\n참고: " + ", ".join(f.code(r, 80) for r in refs)) if refs else ""
        frame = header + footer
        budget_visible = f.max_visible - f.visible_len(frame)
        budget_html = f.max_html - len(frame)
        body = f.esc_html_budget(redact_secrets(payload.get("answer") or ""), max(0, budget_visible),
                                 max(0, budget_html))
        return f.finalize(header + body + footer)


# ===================================================================== bot
HELP_TEXT = (
    "<b>auto_factory dev bot</b>\n"
    "/menu — 버튼 메뉴 (작업·세션·일시정지) · /sessions — 실행 중 AI 프로세스\n"
    "/projects [scan] · /board · /backlog [add &lt;제목&gt;|scope &lt;id&gt; &lt;a,b&gt;] — 멀티 프로젝트\n"
    "/bots — 봇 프리셋 선택 (✅ unlocked / 🔒 locked)\n"
    "자연어 질문=저장소 전체 읽기 전용 답변 · 수정 요청=봇 선택 후 L2 작업\n"
    "/ask [preset] &lt;질문&gt; — 읽기 전용 질문\n"
    "/clear — 선택한 봇 해제\n"
    "/do &lt;preset&gt; &lt;request&gt; — L2 task scoped by the preset\n"
    "/task &lt;L0|L1|L2|L3&gt; &lt;path&gt;[,&lt;path&gt;] [--tests=a,b] -- &lt;request&gt;\n"
    "/status [task_id] — overview or task card\n"
    "/live &lt;id&gt; · /logs &lt;id&gt; [n] — 실시간 진행·로그 (읽기 전용)\n"
    "/kill — write STOP.flag · /resume [clear-circuit]\n"
    "Merges are 2-step and bound to task + target_sha + diff_sha256."
)

# Left-bottom Telegram menu (≡): only the essentials.
BOT_COMMANDS: tuple[dict[str, str], ...] = (
    {"command": "menu", "description": "\U0001f3e0 메인 메뉴 열기"},
    {"command": "status", "description": "\U0001f4ca 진행 현황 보기"},
    {"command": "board", "description": "\U0001f4cb 전체 보드·백로그"},
    {"command": "sessions", "description": "\U0001f5a5 전체 세션 확인"},
)
# Persistent bottom shortcut bar: 1 row, 3 buttons. Tapping sends the label as plain text.
SHORTCUT_STATUS = "\U0001f4ca 현황"
SHORTCUT_SESSIONS = "\U0001f5a5️ 전체 세션"
# Same label without the VS16 variation selector (some clients strip it).
SHORTCUT_SESSIONS_ALT = "\U0001f5a5 전체 세션"
# Legacy bar label still pinned on existing clients until their next /start: keeps routing to /bots.
SHORTCUT_BOTS = "\U0001f916 봇 선택"
SHORTCUT_MENU = NAV_HOME
# Pre-unification label still pinned on existing clients until their next /start.
SHORTCUT_MENU_LEGACY = "\U0001f3e0 메뉴"
SHORTCUT_LABELS: tuple[str, ...] = (SHORTCUT_STATUS, SHORTCUT_SESSIONS, SHORTCUT_MENU)
SHORTCUT_REPLY_KEYBOARD: dict[str, Any] = {
    "keyboard": [[{"text": SHORTCUT_STATUS}, {"text": SHORTCUT_SESSIONS}, {"text": SHORTCUT_MENU}]],
    "resize_keyboard": True,
    "is_persistent": True,
}
SHORTCUT_GREETING = "⌨️ 아래 단축 버튼이나 좌측 메뉴로 바로 이동할 수 있습니다."


class DevBot:
    def __init__(
        self,
        db: CoordinatorDB,
        transport: Any,
        admin_chat_id: int,
        repo_root: str | os.PathLike,
        artifacts_dir: str | os.PathLike,
        worktrees_dir: str | os.PathLike | None = None,
        stop_flag: str | os.PathLike | None = None,
        limiter: RateLimiter | None = None,
        fmt: SafeHtmlFormatter | None = None,
        protected: Iterable[str] = PROTECTED_PATHS,
        boot_id: str | None = None,
        merge_approval_ttl: float = MERGE_APPROVAL_TTL,
        log: Callable[[str], None] | None = None,
        on_wake: Callable[[], None] | None = None,
        require_supervisor_lock: bool = False,
        state_dir: str | os.PathLike | None = None,
        unlocked_presets: Iterable[str] = (),
        process_inspector: Any = None,
        session_clock: Callable[[], float] = time.monotonic,
        session_sleep: Callable[[float], None] = time.sleep,
        session_quiet_window: float = SESSION_QUIET_WINDOW,
        session_short_sample: float = SESSION_SHORT_SAMPLE,
        projects_env: Mapping[str, str] | None = None,
        project_registry_loader: Callable[[], ProjectRegistry] | None = None,
        workspace_dir: str | os.PathLike | None = None,
        git_dirty_checker: Callable[[Path], int | bool | None] | None = None,
        tracked_files_loader: Callable[[ProjectSpec], Iterable[str]] | None = None,
    ):
        if not isinstance(admin_chat_id, int) or isinstance(admin_chat_id, bool) or admin_chat_id == 0:
            raise ConfigError("admin_chat_id must be a non-zero int")
        try:
            self.unlocked_presets: frozenset[str] = validate_unlocked(unlocked_presets)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        self.db = db
        self.transport = transport
        self.admin = admin_chat_id
        self.wtm = WorktreeManager(repo_root, worktrees_dir)
        self.guard = GuardrailChecker(self.wtm)
        self.artifacts_dir = Path(artifacts_dir)
        self.state_dir = Path(state_dir).resolve() if state_dir else None
        self.on_wake = on_wake
        self.require_supervisor_lock = require_supervisor_lock
        self.stop_flag = self._safe_stop_flag(stop_flag)
        self.limiter = limiter or RateLimiter()
        self.fmt = fmt or SafeHtmlFormatter()
        self.protected = tuple(protected)
        self.merge_approval_ttl = merge_approval_ttl
        self.log = log or (lambda msg: None)
        self.owner = f"bot:{uuid.uuid4().hex[:12]}"
        # Multi-project registry: re-loaded per view / task / merge (fail closed on a broken projects.json).
        self.projects_env = projects_env
        self._registry_loader = project_registry_loader
        self.resolver = ProjectContextResolver(self._registry, self.wtm.worktrees_dir, home_wtm=self.wtm,
                                               home_guard=self.guard)
        self.renderer = TaskRenderer(db, self.fmt, admin_chat_id, self.wtm, self.artifacts_dir,
                                     wtm_for=self._project_wtm_for)
        self.dispatcher = OutboxDispatcher(db, transport, self.limiter, self.renderer, admin_chat_id, boot_id)
        self.coordinator = MergeCoordinator(db, self.wtm, self.guard, self.artifacts_dir,
                                            require_supervisor_lock=require_supervisor_lock,
                                            resolver=self.resolver, stop_flag=self.stop_flag)
        # /sessions: read-only process inspector + CPU-time cache {(pid, creation): (cpu, quiet_since)}
        self.inspector = process_inspector if process_inspector is not None else ProcessInspector()
        self.session_clock = session_clock
        self.session_sleep = session_sleep
        self.session_quiet_window = float(session_quiet_window)
        self.session_short_sample = float(session_short_sample)
        self._session_cpu: dict[tuple[int, float], tuple[float, float]] = {}
        self.workspace_dir = Path(workspace_dir) if workspace_dir else self.wtm.repo_root.parent
        # Injectable for fast deterministic tests (defaults run read-only git with a 1.5s timeout).
        self.git_dirty_checker = git_dirty_checker or _default_git_dirty
        self.tracked_files_loader = tracked_files_loader or _default_tracked_py_files

    def _safe_stop_flag(self, stop_flag: str | os.PathLike | None) -> Path:
        """STOP.flag must be named STOP.flag and live in the repo root or the state dir."""
        p = Path(stop_flag) if stop_flag else self.wtm.repo_root / STOP_FLAG_NAME
        p = p.parent.resolve() / p.name
        allowed = {self.wtm.repo_root, self.artifacts_dir.resolve().parent}
        if self.state_dir is not None:
            allowed.add(self.state_dir)
        if p.name != STOP_FLAG_NAME or p.parent not in allowed:
            raise ConfigError("stop flag must be <repo_root or state dir>/STOP.flag")
        return p

    def _fire_wake(self) -> None:
        if self.on_wake is None:
            return
        try:
            self.on_wake()
        except Exception as exc:  # a wake hook must never break the bot
            self.log(f"on_wake failed: {type(exc).__name__}")

    def close(self) -> None:
        """Release the single-poller lease so a successor can poll immediately."""
        try:
            self.db.release_poller_lease(self.owner)
        except Exception as exc:
            self.log(f"poller lease release failed: {type(exc).__name__}")

    # ---------------------------------------------------------------- boot
    def boot(self) -> dict[str, Any]:
        """Register the notify chat, quarantine stale outbox rows, reconcile merge intents."""
        self.db.set_kv("notify_chat_id", self.admin)
        outbox = self.dispatcher.boot()
        merges = self.db.reconcile_merge_intents(
            self.wtm, self.artifacts_dir, require_supervisor_lock=self.require_supervisor_lock,
            wtm_for=self._project_wtm_for,  # each intent is checked against ITS project's HEAD
        )
        self._register_menu()
        return {"outbox": outbox, "merges": merges}

    def _project_wtm_for(self, project_id: str) -> WorktreeManager:
        """Reconcile / diff / discard: the project's own repo. A broken registry never strands home
        tasks (the bot's own repo_root IS the home repository); other projects raise (UNRESOLVED)."""
        try:
            return self.resolver.wtm_for(project_id)
        except ProjectContextError:
            if project_id == DEFAULT_PROJECT_ID:
                return self.wtm
            raise

    def _task_wtm(self, task: dict[str, Any]) -> WorktreeManager:
        """The task's own project WorktreeManager (raises ProjectContextError if unavailable)."""
        return self._project_wtm_for(task.get("project_id") or DEFAULT_PROJECT_ID)

    def _register_menu(self) -> None:
        """Best-effort: setMyCommands + setChatMenuButton. Never fatal; skipped on minimal transports."""
        set_cmds = getattr(self.transport, "set_my_commands", None)
        if callable(set_cmds):
            try:
                set_cmds([dict(c) for c in BOT_COMMANDS])
            except Exception as exc:
                self.log(f"setMyCommands failed: {type(exc).__name__}")
        set_btn = getattr(self.transport, "set_chat_menu_button", None)
        if callable(set_btn):
            try:
                set_btn({"type": "commands"})
            except Exception as exc:
                self.log(f"setChatMenuButton failed: {type(exc).__name__}")

    def dispatch_once(self, limit: int = 10) -> dict[str, int]:
        return self.dispatcher.dispatch_once(limit)

    # ------------------------------------------------------------- polling
    def poll_once(self, timeout: int = 25) -> int:
        if not self.db.acquire_poller_lease(self.owner, ttl=timeout + 60):
            return 0
        offset = self.db.get_update_offset()
        try:
            updates = self.transport.get_updates(offset + 1 if offset else 0, timeout)
        except TgError as exc:
            self.log(f"getUpdates failed: {exc}")
            return 0
        handled = 0
        for upd in sorted(updates, key=lambda u: int(u.get("update_id", 0))):
            uid = int(upd.get("update_id", 0))
            cur = self.db.get_update_offset()
            if uid <= cur:
                continue  # duplicate delivery: harmless no-op
            if not self.db.advance_update_offset(cur, uid):
                continue  # another poller claimed it first (CAS)
            self.handle_update(upd)
            handled += 1
        return handled

    # ------------------------------------------------------------ dispatch
    def _authorized(self, from_id: Any, chat_id: Any) -> bool:
        return (
            isinstance(from_id, int) and not isinstance(from_id, bool)
            and isinstance(chat_id, int) and not isinstance(chat_id, bool)
            and from_id == self.admin and chat_id == self.admin
        )

    def handle_update(self, update: dict[str, Any]) -> str:
        try:
            if "callback_query" in update:
                return self._on_callback(update["callback_query"] or {})
            if "message" in update:
                return self._on_message(update["message"] or {})
            return "ignored:kind"
        except Exception as exc:  # never crash the poll loop; never leak details to non-admins
            self.log(f"handler error: {type(exc).__name__}: {exc}")
            return f"error:{type(exc).__name__}"

    def _send(self, chat_id: int, text: str, markup: dict | None = None, reply_to: int | None = None) -> bool:
        """Interactive reply: one attempt, never retried (UNKNOWN semantics)."""
        self.limiter.wait(chat_id)
        try:
            if isinstance(reply_to, int) and not isinstance(reply_to, bool):
                self.transport.send_message(chat_id, self.fmt.finalize(text), markup, reply_to_message_id=reply_to)
            else:
                self.transport.send_message(chat_id, self.fmt.finalize(text), markup)
            return True
        except Exception as exc:
            self.log(f"reply failed: {type(exc).__name__}")
            return False

    def _edit(self, chat_id: int, message_id: Any, text: str, markup: dict | None = None) -> bool:
        if not isinstance(message_id, int):
            return self._send(chat_id, text, markup)
        self.limiter.wait(chat_id)
        try:
            self.transport.edit_message_text(chat_id, message_id, self.fmt.finalize(text), markup)
            return True
        except Exception as exc:
            self.log(f"edit failed: {type(exc).__name__}")
            return False

    # ------------------------------------------------------------ messages
    def _on_message(self, msg: dict[str, Any]) -> str:
        from_id = (msg.get("from") or {}).get("id")
        chat_id = (msg.get("chat") or {}).get("id")
        if not self._authorized(from_id, chat_id):
            return "ignored:unauthorized"
        text = msg.get("text") or ""
        if not text.startswith("/"):
            if text.lstrip().startswith("/"):
                return "ignored:leading_space_command"  # " /do ..." is never re-parsed as a command
            if not text.strip():
                return "ignored:text"
            shortcut = text.strip()
            if shortcut == SHORTCUT_STATUS:
                return self._cmd_status(chat_id, "")
            if shortcut in (SHORTCUT_SESSIONS, SHORTCUT_SESSIONS_ALT):
                self._send(chat_id, *self._sessions_view(chat_id, from_id))
                return "cmd:sessions"
            if shortcut == SHORTCUT_BOTS:  # legacy pinned bar
                return self._cmd_bots(chat_id)
            if shortcut in (SHORTCUT_MENU, SHORTCUT_MENU_LEGACY):
                self._send(chat_id, *self._hub_view(chat_id, from_id))
                return "cmd:menu"
            return self._on_plain_text(chat_id, text, msg.get("message_id"), user_id=from_id)
        parts = re.split(r"\s+", text, maxsplit=1)
        head, rest = parts[0], (parts[1] if len(parts) > 1 else "")
        cmd = head.split("@", 1)[0].lower()
        arg = rest.strip()
        if cmd == "/help":
            self._send(chat_id, HELP_TEXT, SHORTCUT_REPLY_KEYBOARD)
            return "cmd:help"
        if cmd == "/start":
            self._send(chat_id, SHORTCUT_GREETING, SHORTCUT_REPLY_KEYBOARD)
            self._send(chat_id, *self._hub_view(chat_id, from_id))
            return "cmd:menu"
        if cmd == "/menu":
            self._send(chat_id, *self._hub_view(chat_id, from_id))
            return "cmd:menu"
        if cmd == "/sessions":
            self._send(chat_id, *self._sessions_view(chat_id, from_id))
            return "cmd:sessions"
        if cmd == "/projects":
            return self._cmd_projects(chat_id, arg)
        if cmd == "/board":
            self._send(chat_id, *self._board_view())
            return "cmd:board"
        if cmd == "/backlog":
            return self._cmd_backlog(chat_id, from_id, arg)
        if cmd == "/task":
            return self._cmd_task(chat_id, text)
        if cmd == "/do":
            return self._cmd_do(chat_id, text)
        if cmd == "/bots":
            return self._cmd_bots(chat_id)
        if cmd == "/ask":
            return self._cmd_ask(chat_id, arg)
        if cmd == "/clear":
            self.db.clear_chat_focus(chat_id)
            self._send(chat_id, "\U0001f9f9 선택한 봇을 해제했습니다. /bots 로 다시 선택하세요.",
                       SHORTCUT_REPLY_KEYBOARD)
            return "cmd:clear"
        if cmd == "/status":
            return self._cmd_status(chat_id, arg)
        if cmd == "/live":
            return self._cmd_live(chat_id, arg)
        if cmd == "/logs":
            return self._cmd_logs(chat_id, arg)
        if cmd == "/kill":
            try:  # no-follow atomic write; the bot itself keeps running
                safe_write_atomic(self.stop_flag, f"killed via dev bot at {time.time():.0f}\n")
            except (OSError, UnsafePathError) as exc:
                self.log(f"STOP.flag write refused: {type(exc).__name__}")
                self._send(chat_id, "⚠️ STOP.flag write refused (unsafe path). Stop the worker manually.")
                return "cmd:kill:failed"
            self._send(chat_id, "\U0001f6d1 STOP.flag written. Worker halts at its next checkpoint.")
            return "cmd:kill"
        if cmd == "/resume":
            if arg not in ("", "clear-circuit"):
                self._send(chat_id, "usage: /resume [clear-circuit]")
                return "cmd:resume:bad-arg"
            try:
                safe_unlink(self.stop_flag, missing_ok=True)
            except (OSError, UnsafePathError) as exc:  # fail closed: the worker stays stopped
                self.log(f"STOP.flag removal refused: {type(exc).__name__}")
                self._send(chat_id, "⚠️ STOP.flag removal refused (unsafe path); worker stays stopped.")
                return "cmd:resume:failed"
            if arg == "clear-circuit":
                self.db.circuit_reset(CIRCUIT)
                self.db.circuit_reset(QA_CIRCUIT)
            self._send(chat_id, "▶️ STOP.flag removed" + (" and circuit reset." if arg else "."))
            self._fire_wake()
            return "cmd:resume"
        self._send(chat_id, "Unknown command. /help")
        return "cmd:unknown"

    def _project_protected(self, p: ProjectSpec) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self.protected + tuple(p.protected_paths)))

    def _cmd_task(self, chat_id: int, text: str) -> str:
        """`/task` targets this chat's focused project (default: home); scope is validated against
        THAT project's root_path + protected paths, risk <= its max_risk, spec fingerprint snapshotted."""
        f = self.fmt
        reg, err = self._registry_or_error()
        if reg is None:
            self._send(chat_id, *self._registry_error_view(err))
            return "cmd:task:registry_error"
        p = self._focused_project(chat_id, reg)
        if not p.writable:
            self._send(chat_id, f"⚠️ /task rejected: {f.b(p.label, 32)} is read-only (folder / allow_write=false)")
            return "cmd:task:rejected"
        try:
            spec = parse_task_command(text, p.root_path, self._project_protected(p))
            if spec.risk_level == "L3" or risk_exceeds(spec.risk_level, p.max_risk):
                raise TaskParseError(f"risk {spec.risk_level} exceeds project max_risk {p.max_risk}")
        except TaskParseError as exc:
            self._send(chat_id, f"⚠️ /task rejected: {f.esc(exc, 200)}")
            return "cmd:task:rejected"
        tid, created = self.db.create_task(
            spec.request, spec.risk_level, list(spec.allowed_paths), {"pytest": list(spec.tests)},
            project_id=p.project_id, registry_fingerprint=registry_fingerprint(p),
        )
        if not created:
            self._reply_duplicate(chat_id, tid)
            return f"cmd:task:duplicate:{tid}"
        self._fire_wake()  # after commit
        where = "" if p.project_id == DEFAULT_PROJECT_ID else f" · {f.code(p.project_id, 32)}"
        self._send(
            chat_id,
            f"\U0001f195 Task created {f.code(tid, 64)} ({f.esc(spec.risk_level, 4)}){where}. "
            "Start buttons arrive at AWAITING_START_AUTH.",
        )
        return f"cmd:task:created:{tid}"

    def _reply_duplicate(self, chat_id: int, tid: str) -> None:
        """Same request again: explain terminal/blocked outcomes, or re-show the live card."""
        f = self.fmt
        existing = self.db.get_task(tid)
        state = existing["state"]
        if state in ("BLOCKED", "GUARDRAIL_BLOCKED"):
            self._send(chat_id, f"♻️ 이미 차단({f.esc(state, 40)})된 동일 요청입니다 (자동 재시도 안 함). "
                                f"요청 내용을 수정해 다시 보내주세요.\nTask {f.code(tid, 64)}")
            return
        if state == "MERGED":
            self._send(chat_id, f"♻️ 이미 main에 병합 완료(MERGED)된 동일 요청입니다.\nTask {f.code(tid, 64)}")
            return
        text, markup = self.renderer.task_card(existing, reason=f"duplicate of {state}")
        self._send(chat_id, text, markup)

    def _cmd_do(self, chat_id: int, text: str) -> str:
        f = self.fmt
        focus = self.db.get_kv(self._focus_project_key(chat_id))
        if isinstance(focus, str) and focus != DEFAULT_PROJECT_ID:
            self._send(chat_id, f"⚠️ /do 프리셋은 홈 프로젝트({f.code(DEFAULT_PROJECT_ID, 32)}) 전용입니다. "
                                f"현재 포커스: {f.code(focus, 32)} — /projects 에서 홈으로 전환하거나 /task 를 쓰세요.")
            return "cmd:do:wrong_project"
        try:
            preset, request = parse_do_command(text, self.wtm.repo_root, self.unlocked_presets)
        except TaskParseError as exc:
            self._send(chat_id, f"⚠️ /do rejected: {f.esc(exc, 200)}")
            return "cmd:do:rejected"
        tid, created = self.db.create_task(
            request, preset.min_risk, list(preset.allowed_paths),
            {"pytest": list(preset.tests), "preset": preset.alias, "preset_policy": PRESET_POLICY_VERSION},
        )
        if not created:
            self._reply_duplicate(chat_id, tid)
            return f"cmd:do:duplicate:{tid}"
        self._fire_wake()  # after commit
        self._send(
            chat_id,
            f"\U0001f195 {f.esc(preset.label, 40)} 작업 생성 {f.code(tid, 64)} ({f.esc(preset.min_risk, 4)} · "
            f"파일 {len(preset.allowed_paths)}개 · 테스트 {len(preset.tests)}개).\n"
            "감사(audit) 후 AWAITING_START_AUTH 에서 ▶️ Start 버튼이 도착합니다.",
        )
        return f"cmd:do:created:{tid}"

    def _cmd_bots(self, chat_id: int) -> str:
        f = self.fmt
        unlocked = [p for p in PRESETS.values() if p.alias in self.unlocked_presets]
        locked = [p for p in PRESETS.values() if p.alias not in self.unlocked_presets]
        lines = [f"<b>\U0001f916 봇 프리셋</b> · 사용 가능 {len(unlocked)}/{len(PRESETS)}"]
        if unlocked:
            lines.append("<b>✅ 사용 가능</b>")
            lines += [f"✅ {f.esc(p.label, 40)} {f.code(p.alias, 22)}" for p in unlocked]
        if locked:
            lines.append("<b>\U0001f512 잠김</b>")
            lines += [f"\U0001f512 {f.code(p.alias, 22)} {f.esc(p.label, 40)}" for p in locked]
        if unlocked:
            lines.append("버튼을 누르거나 /do &lt;preset&gt; &lt;요청&gt; 으로 작업을 만드세요.")
        else:
            lines.append(f"잠금 해제: {f.code(UNLOCKED_PRESETS_ENV + '=kids,yolo', 80)} (.env)")
        buttons = [f.button(p.label, "p", encode_preset_token(p.alias)) for p in unlocked]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        self._send(chat_id, "\n".join(lines), f.markup(rows))
        return f"cmd:bots:{len(unlocked)}"

    # --------------------------------------------------- conversational mode
    def _live_focus(self, chat_id: int) -> tuple[str, dict[str, Any]] | None:
        """(raw, focus) of a live, unlocked, registered focus for `chat_id`, else None."""
        raw = self.db.get_kv(f"focus:{int(chat_id)}")
        if raw is None:
            return None
        try:
            focus = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(focus, dict) or not isinstance(focus.get("expires_at"), (int, float)):
            return None
        alias = focus.get("alias")
        if focus["expires_at"] <= self.db.clock() or alias not in PRESETS or alias not in self.unlocked_presets:
            return None
        return raw, focus

    def _prompt_pick_bot(self, chat_id: int) -> None:
        f = self.fmt
        unlocked = [p for p in PRESETS.values() if p.alias in self.unlocked_presets]
        if not unlocked:
            self._send(chat_id, "먼저 대화할 봇을 선택해야 하지만 사용 가능한 프리셋이 없습니다. "
                                f"잠금 해제: {f.code(UNLOCKED_PRESETS_ENV, 40)} (.env)")
            return
        buttons = [f.button(p.label, "p", encode_preset_token(p.alias)) for p in unlocked]
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        self._send(chat_id, "\U0001f916 먼저 대화할 봇을 선택하세요 (또는 /ask &lt;질문&gt;).", f.markup(rows))

    @staticmethod
    def _qa_hash(chat_id: int, alias: str | None, question: str) -> str:
        return hashlib.sha256(json.dumps([int(chat_id), alias, question], ensure_ascii=False).encode("utf-8")).hexdigest()

    def _reply_qa_queued(self, chat_id: int, qa_id: str, alias: str | None, created: bool,
                         reply_to: int | None = None) -> None:
        f = self.fmt
        scope = PRESETS[alias].label if alias in PRESETS else "저장소 전체"
        if created:
            self._send(chat_id, f"\U0001f4ac 질문 접수 {f.code(qa_id, 24)} · {f.esc(scope, 40)}\n"
                                "읽기 전용으로 답변을 준비해 보내드립니다.", reply_to=reply_to)
        else:
            self._send(chat_id, f"♻️ 같은 질문이 이미 처리 중입니다 {f.code(qa_id, 24)}", reply_to=reply_to)

    def _enqueue_qa(self, chat_id: int, alias: str | None, question: str) -> tuple[str, bool]:
        qa_id, created = self.db.create_qa_request(chat_id, alias, question, self._qa_hash(chat_id, alias, question),
                                                   ttl=QA_REQUEST_TTL)
        if created:
            self._fire_wake()  # after commit
        return qa_id, created

    def _cmd_ask(self, chat_id: int, arg: str) -> str:
        f = self.fmt
        alias: str | None = None
        question = arg
        head = arg.split(None, 1)
        if head and head[0] in PRESETS:
            if head[0] not in self.unlocked_presets:
                self._send(chat_id, f"⚠️ /ask rejected: preset {f.code(head[0], 22)} is locked")
                return "cmd:ask:rejected"
            alias, question = head[0], (head[1] if len(head) > 1 else "")
        else:
            live = self._live_focus(chat_id)
            alias = live[1]["alias"] if live else None
        try:
            question = validate_conversational_text(question)
        except ValueError as exc:
            self._send(chat_id, f"⚠️ /ask rejected: {f.esc(exc, 200)}\nusage: /ask [preset] &lt;질문&gt;")
            return "cmd:ask:rejected"
        qa_id, created = self._enqueue_qa(chat_id, alias, question)
        self._reply_qa_queued(chat_id, qa_id, alias, created)
        return f"cmd:ask:{'queued' if created else 'duplicate'}:{qa_id}"

    def _preset_task_fields(self, alias: str, text: str) -> tuple[str, str, list[str], dict[str, Any]]:
        """Same scope policy as `/do`: paths/tests/risk come ONLY from the code registry."""
        if alias not in PRESETS or alias not in self.unlocked_presets:
            raise TaskParseError(f"preset {alias} is locked (add it to {UNLOCKED_PRESETS_ENV})")
        _check_no_smuggling(text)
        preset = PRESETS[alias]
        _verify_preset_paths(preset, self.wtm.repo_root)
        spec = {"pytest": list(preset.tests), "preset": preset.alias, "preset_policy": PRESET_POLICY_VERSION}
        return text, preset.min_risk, list(preset.allowed_paths), spec

    def _reply_preset_task(self, chat_id: int, alias: str, tid: str, created: bool) -> None:
        f = self.fmt
        if not created:
            self._reply_duplicate(chat_id, tid)
            return
        preset = PRESETS[alias]
        self._send(
            chat_id,
            f"\U0001f195 {f.esc(preset.label, 40)} 작업 생성 {f.code(tid, 64)} ({f.esc(preset.min_risk, 4)} · "
            f"파일 {len(preset.allowed_paths)}개 · 테스트 {len(preset.tests)}개).\n"
            "감사(audit) 후 AWAITING_START_AUTH 에서 ▶️ Start 버튼이 도착합니다.",
        )

    def _live_sessions_summary(self) -> str:
        """One-line read-only count of monitored AI sessions ('' when none or on probe failure)."""
        try:
            samples = self._sample_sessions()
        except Exception:
            return ""
        n = sum(1 for s in samples if s.image_name.lower() not in SESSION_NOISE_IMAGES)
        return f"\U0001f5a5️ 실행 중인 AI 세션 {n}개 · 자세히: 세션 진행상태" if n else ""

    def _on_live_query(self, chat_id: int, user_id: int, kind: str) -> str:
        """Instant read-only answer for live-status questions (no Q&A, no task, focus untouched)."""
        if kind == "sessions":
            self._send(chat_id, *self._sessions_view(chat_id, user_id))
        elif kind == "board":
            self._send(chat_id, *self._board_view())
        else:
            text, markup = self._tasks_view()
            extra = self._live_sessions_summary()
            if extra:
                candidate = f"{text}\n{extra}"
                if (SafeHtmlFormatter.visible_len(candidate) <= MAX_VISIBLE
                        and len(candidate) <= MAX_HTML):  # [TG-01]
                    text = candidate
            self._send(chat_id, text, markup)
        return f"text:live:{kind}"

    def _on_plain_text(self, chat_id: int, text: str, message_id: Any, user_id: int | None = None) -> str:
        f = self.fmt
        reply_to = message_id if isinstance(message_id, int) and not isinstance(message_id, bool) else None
        try:
            clean = validate_conversational_text(text)
        except ValueError as exc:
            self._send(chat_id, f"⚠️ 메시지를 처리할 수 없습니다: {f.esc(exc, 200)}", reply_to=reply_to)
            return "text:invalid"
        live_kind = classify_live_query(clean)
        if live_kind is not None:
            # Before focus/intent: a stale preset focus must never turn a status question into codex Q&A.
            return self._on_live_query(chat_id, int(user_id if user_id is not None else chat_id), live_kind)
        live = self._live_focus(chat_id)
        if live is None:
            # Bot-free mode: questions go to repo-wide READ-ONLY Q&A. Edits get a recommended scope
            # card (zero tasks until ✅ is pressed) or, with no safe match, stay fail-closed.
            if classify_intent(clean) != "ask":
                uid = int(user_id if user_id is not None else chat_id)
                if self._suggest_scope_prompt(chat_id, uid, clean, reply_to):
                    return "text:suggest_scope"
                self._prompt_pick_bot(chat_id)
                return "text:no_focus"
            open_qa = sum(1 for r in self.db.list_qa_requests(("PENDING", "RUNNING"))
                          if int(r.get("chat_id") or 0) == int(chat_id))
            if open_qa >= MAX_PENDING_QA_PER_CHAT:
                self._send(chat_id, f"⏳ 답변 대기 중인 질문이 {open_qa}개 있습니다 "
                                    f"(최대 {MAX_PENDING_QA_PER_CHAT}개). 답변이 도착한 뒤 다시 질문해 주세요.",
                           reply_to=reply_to)
                return "text:ask:limit"
            qa_id, created = self._enqueue_qa(chat_id, None, clean)
            self._reply_qa_queued(chat_id, qa_id, None, created, reply_to=reply_to)
            return f"text:ask:{'queued' if created else 'duplicate'}:{qa_id}"
        raw, focus = live
        refreshed = dict(focus, expires_at=self.db.clock() + FOCUS_TTL)
        if not self.db.refresh_focus_cas(chat_id, raw, json.dumps(refreshed, sort_keys=True)):
            self._prompt_pick_bot(chat_id)  # focus changed underneath us: fail closed
            return "text:no_focus"
        alias = focus["alias"]
        intent = classify_intent(clean)
        if intent == "ask":
            qa_id, created = self._enqueue_qa(chat_id, alias, clean)
            self._reply_qa_queued(chat_id, qa_id, alias, created, reply_to=reply_to)
            return f"text:ask:{'queued' if created else 'duplicate'}:{qa_id}"
        if intent == "edit":
            try:
                request, risk, paths, spec = self._preset_task_fields(alias, clean)
            except TaskParseError as exc:
                self._send(chat_id, f"⚠️ 수정 요청 거부: {f.esc(exc, 200)}", reply_to=reply_to)
                return "text:edit:rejected"
            tid, created = self.db.create_task(request, risk, paths, spec)
            if created:
                self._fire_wake()  # after commit
            self._reply_preset_task(chat_id, alias, tid, created)
            return f"text:edit:{'created' if created else 'duplicate'}:{tid}"
        token = secrets.token_urlsafe(16)
        draft = {"token": token, "alias": alias, "focus_ver": focus.get("ver"), "text": clean,
                 "expires_at": self.db.clock() + DRAFT_TTL}
        self.db.set_kv(f"draft:{int(chat_id)}", json.dumps(draft, ensure_ascii=False, sort_keys=True))
        markup = f.markup([
            [f.button("\U0001f4ac 질문 답변", "q", token), f.button("\U0001f6e0 수정 작업", "e", token)],
            [f.button("❌ 취소", "z", token)],
        ])
        self._send(chat_id, f"\U0001f914 {f.esc(PRESETS[alias].label, 40)}: 질문인가요, 수정 요청인가요?\n"
                            f"{f.i(clean, 300)}", markup, reply_to=reply_to)
        return "text:ambiguous"

    def _tracked_py_files(self, p: ProjectSpec) -> list[str]:
        try:
            return list(self.tracked_files_loader(p))[:MAX_TRACKED_FILES]
        except Exception as exc:  # timeout / git error: no path suggestion (fail soft)
            self.log(f"tracked files unavailable: {type(exc).__name__}")
            return []

    def _suggest_scope_prompt(self, chat_id: int, user_id: int, clean: str, reply_to: int | None) -> bool:
        """Step 1 of 2: show a recommended edit scope + single-use ES token. Creates NO task.

        Returns False (caller falls back to the bot picker) on any doubt: registry error, read-only
        project, no / ambiguous match, a scope that fails canonical validation, oversize payload.
        """
        f = self.fmt
        try:
            reg, _err = self._registry_or_error()
            if reg is None:
                return False
            p = self._focused_project(chat_id, reg)
            if not p.writable or risk_exceeds("L2", p.max_risk):
                return False
            preset_hit = p.project_id == DEFAULT_PROJECT_ID and bool(match_preset_keywords(clean, self.unlocked_presets))
            tracked = () if preset_hit else self._tracked_py_files(p)
            sug = suggest_scope(clean, p, self.unlocked_presets, tracked, self.protected)
            if sug is None:
                return False
            if sug["match_kind"] == "preset":
                _, _, paths, spec = self._preset_task_fields(sug["alias"], clean)  # smuggling + path checks
                tests = list(spec["pytest"])
            else:
                paths = self._validate_scope(sug["allowed_paths"], p)  # canonical / symlink / protected
                if paths != sorted(sug["allowed_paths"]):
                    return False
                tests = list(p.default_tests)
            payload = {"project_id": p.project_id, "risk_level": "L2", "allowed_paths": list(paths),
                       "acceptance_tests": tests, "request": clean,
                       "registry_fingerprint": registry_fingerprint(p), "match_kind": sug["match_kind"],
                       "alias": sug.get("alias")}
            tok = self.db.issue_af3_token("ES", chat_id, user_id, payload)
        except (TaskParseError, ValueError) as exc:
            self.log(f"scope suggestion skipped: {type(exc).__name__}")
            return False
        except Exception as exc:  # never break plain-text handling
            self.log(f"scope suggestion error: {type(exc).__name__}")
            return False
        if sug["match_kind"] == "preset":
            how = f"프리셋 {f.esc(PRESETS[sug['alias']].label, 40)} {f.code(sug['alias'], 22)}"
        else:
            how = "파일 이름 일치"
        lines = [
            "<b>\U0001f9ed 수정 범위 추천</b>",
            f.i(clean, 200),
            f"프로젝트 {f.b(p.label, 32)} · L2 · {how}",
            f"\U0001f4c2 수정 파일 {len(paths)}개:",
        ]
        lines += [f"• {f.code(x, 80)}" for x in paths[:MAX_SUGGESTED_PATHS]]
        if len(paths) > MAX_SUGGESTED_PATHS:
            lines.append(f"• … 외 {len(paths) - MAX_SUGGESTED_PATHS}개")
        lines.append(f"\U0001f9ea 테스트 {len(tests)}개")
        lines.append("✅ 버튼을 눌러야 작업이 만들어집니다 (10분 유효). 범위가 다르면 ❌ 후 /bots 또는 /task 를 쓰세요.")
        markup = f.markup([[af3_button("✅ 이 범위로 작업 생성", "ES", tok)], [af3_button("❌ 취소", "nav", "hub")]])
        self._send(chat_id, "\n".join(lines), markup, reply_to=reply_to)
        return True

    def _cmd_status(self, chat_id: int, arg: str) -> str:
        f = self.fmt
        if arg:
            if not TASK_ID_RE.match(arg):
                self._send(chat_id, "invalid task id")
                return "cmd:status:bad-id"
            try:
                task = self.db.get_task(arg)
            except KeyError:
                self._send(chat_id, f"unknown task {f.code(arg, 64)}")
                return "cmd:status:unknown"
            snap = self._runtime(arg).get(arg)
            extra = self._runtime_lines(snap) if snap else [f"Runtime: {f.i('unavailable', 20)}"]
            if snap is None:
                emoji, label, why = status_badge(task["state"])
                extra.insert(0, f"{emoji} {f.b(label, 20)} — {f.esc(why, 80)}")
            extra.extend(self._reason_lines(task))
            gated = task["state"] in _STATE_BUTTONS
            live_markup = None if gated else self._live_markup(arg, state=task["state"])
            if not gated and live_markup is None:
                extra.append(self._long_id_hint(arg))
            text, markup = self.renderer.task_card(task, extra_lines=extra)
            # Human-gated states keep exactly their workflow buttons; others get Refresh/Logs (+ 🛑 stop).
            self._send(chat_id, text, markup if gated else live_markup)
            return "cmd:status:task"
        counts = self.db.outbox_counts()
        tasks = [t for t in self.db.list_tasks() if t["state"] not in TERMINAL_STATES]
        stopped = self.stop_flag.exists()
        lines = [
            *([self._pause_banner()] if stopped else []),
            "<b>auto_factory status</b>",
            f"STOP.flag: {f.b('ON' if self.stop_flag.exists() else 'off', 8)} · "
            f"circuit: {f.b('OPEN' if self.db.circuit_is_open(CIRCUIT) else 'closed', 8)}",
            f"outbox pending {counts['PENDING']} · unknown {counts['UNKNOWN']}",
            f"open tasks: {len(tasks)}",
        ]
        if self.db.circuit_is_open(QA_CIRCUIT):
            lines.insert(3 if stopped else 2, f"qa_circuit: {f.b('OPEN', 8)}")
        runtime = self._runtime() if tasks else {}
        reserve = 40  # room for the "+N more" line
        for idx, t in enumerate(tasks):
            line = self._overview_line(t, runtime.get(t["id"]))
            candidate = "\n".join(lines + [line])
            if (f.visible_len(candidate) > f.max_visible - reserve
                    or len(candidate) > f.max_html - reserve):
                lines.append(f"+{len(tasks) - idx} more (/status &lt;id&gt;)")
                break
            lines.append(line)
        markup = None
        if stopped:
            resume = self._resume_button(chat_id, chat_id, "▶️ 지금 재개하기")
            markup = f.markup([[resume]]) if resume else None
        self._send(chat_id, "\n".join(lines), markup)
        return "cmd:status"

    # ------------------------------------------------------- live progress
    def _runtime(self, task_id: str | None = None) -> dict[str, RuntimeSnapshot]:
        """Strictly read-only (`mode=ro`) runtime snapshots; {} if unavailable (never raises)."""
        try:
            snaps, _ = runtime_snapshots(self.db.path, self.artifacts_dir, self.db.clock(), task_id)
        except Exception as exc:
            self.log(f"runtime snapshot unavailable: {type(exc).__name__}")
            return {}
        return {s.task_id: s for s in snaps}

    def _overview_line(self, t: dict[str, Any], s: RuntimeSnapshot | None) -> str:
        f = self.fmt
        emoji, label, _ = status_badge(t["state"], s.liveness if s is not None else None)
        head = f"{emoji} {f.esc(label, 16)} · {f.code(t['id'], 64)} {f.esc(t['state'], 40)} {f.esc(t['risk_level'], 4)}"
        if s is None:
            return head
        age = s.elapsed if s.elapsed is not None else s.state_age
        return (f"{head} · {f.esc(s.stage, 32)} · {f.b(s.liveness, 16)} · {f.esc(fmt_age(age), 12)}"
                f" · {f.esc(s.attempt, 48)} · hb {f.esc(fmt_age(s.hb_age), 12)}"
                f"/out {f.esc(fmt_age(s.output_age), 12)}")

    def _runtime_lines(self, s: RuntimeSnapshot) -> list[str]:
        f = self.fmt
        emoji, label, why = status_badge(s.state, s.liveness)
        step_ko = _STATE_STEP_KO.get(s.state)
        lines = [
            f"{emoji} {f.b(label, 20)} — {f.esc(why, 80)}" + (f" · 단계: {f.esc(step_ko, 20)}" if step_ko else ""),
            f"Stage: {f.code(s.stage, 40)} · Liveness: {f.b(s.liveness, 16)}",
            f"Elapsed: {f.esc(fmt_age(s.elapsed), 12)} · in state {f.esc(fmt_age(s.state_age), 12)}"
            f" · Attempt: {f.code(s.attempt, 60)}",
            f"hb_age {f.esc(fmt_age(s.hb_age), 12)} · output_age {f.esc(fmt_age(s.output_age), 12)}",
        ]
        if s.step:
            who = "/".join(x for x in (s.provider, s.role) if x)
            lines.append(f"Step: {f.code(s.step, 32)}" + (f" · {f.esc(who, 40)}" if who else ""))
        if s.redaction == REDACTION_HOLDOUT:
            lines.append(f.i("holdout: coarse metadata only", 40))
        return lines

    def _live_markup(self, task_id: str, logs_view: bool = False, state: str | None = None) -> dict[str, Any] | None:
        """Refresh/Logs row; plus `[🛑 이 작업 중지]` (stateless 2-step prompt) for cancellable tasks."""
        if logs_view:
            row = [stateless_task_button("\U0001f4ca Status", "v", task_id),
                   stateless_task_button("\U0001f4cb Refresh Logs", "l", task_id)]
        else:
            row = [stateless_task_button("\U0001f504 새로고침", "v", task_id),
                   stateless_task_button("\U0001f4cb 진행 로그", "l", task_id)]
        if any(b is None for b in row):
            return None
        rows = [row]
        if not logs_view and state is not None and cancellable_state(state) and TASK_ID_RE.match(task_id):
            stop = af3_button("\U0001f6d1 이 작업 중지", "tc", task_id)
            if stop is not None:
                rows.append([stop])
        return self.fmt.markup(rows)

    def _task_reason(self, task: dict[str, Any]) -> str:
        """Plain-Korean stop reason; DB events are read-only and failures degrade to last_error."""
        try:
            events = self.db.events(task["id"])
        except Exception:
            events = []
        try:
            return _friendly_reason(task, events)
        except Exception:
            return ""

    def _reason_lines(self, task: dict[str, Any]) -> list[str]:
        """`사유:` + next-step hint for BLOCKED/GUARDRAIL_BLOCKED/FAILED (escaped HTML)."""
        f = self.fmt
        if task.get("state") not in _REASON_STATES:
            return []
        lines = []
        reason = self._task_reason(task)
        if reason:
            lines.append(f"사유: {f.esc(reason, _REASON_MAX)}")
        if task["state"] in _DISCARD_HINT_STATES:
            lines.append("정리하려면 아래 \U0001f5d1 Discard 버튼을 누르세요.")
        return lines

    def _long_id_hint(self, task_id: str) -> str:
        f = self.fmt
        return f"{f.code('/status ' + task_id, 80)} · {f.code('/logs ' + task_id, 80)}"

    def _live_view(self, task_id: str) -> tuple[str, dict | None] | None:
        """Pure DB read-only runtime card (zero tg_actions rows); None if the task is unknown."""
        f = self.fmt
        s = self._runtime(task_id).get(task_id)
        if s is None:
            return None
        lines = [
            f"<b>live</b> · {f.code(task_id, 64)}",
            f"State: {f.b(s.state, 40)} (v{int(s.state_version)}) · {f.esc(s.risk_level, 4)}",
            *self._runtime_lines(s),
        ]
        try:
            task = self.db.get_task(task_id)
        except Exception:
            task = None
        if task is not None:
            req = _short_request(task, 80)
            if req:
                lines.insert(2, f"요청: {f.esc(req, 80)}")
            lines.extend(self._reason_lines(task))
        markup = self._live_markup(task_id, state=s.state)
        if markup is None:
            lines.append(self._long_id_hint(task_id))
        return "\n".join(lines), markup

    def _logs_view(self, task_id: str, n: int) -> tuple[str, dict | None] | None:
        """Bounded tail of the metadata-only live.log inside <pre>, within [TG-01] budgets."""
        f = self.fmt
        s = self._runtime(task_id).get(task_id)
        if s is None:
            return None
        n = max(1, min(int(n), LOGS_MAX_LINES))
        head = [f"<b>live log</b> · {f.code(task_id, 64)} · last {n}",
                f"{f.esc(s.stage, 32)} · {f.b(s.liveness, 16)}"]
        if s.redaction == REDACTION_HOLDOUT:
            head.append(f.i("holdout: coarse metadata only", 40))
        markup = self._live_markup(task_id, logs_view=True)
        if markup is None:
            head.append(self._long_id_hint(task_id))
        tail = read_live_log_tail(self.artifacts_dir, task_id, n)
        if not tail:
            return "\n".join(head + ["live log unavailable"]), markup
        body = [f.normalize_plain(x)[:300] for x in tail]
        while body:
            text = "\n".join(head) + "\n<pre>" + html.escape("\n".join(body), quote=True) + "</pre>"
            if f.visible_len(text) <= f.max_visible and len(text) <= f.max_html:
                return text, markup
            body.pop(0)  # drop the oldest line first
        return "\n".join(head + ["live log unavailable"]), markup

    def _parse_tid(self, chat_id: int, raw: str, usage: str) -> str | None:
        if not raw:
            self._send(chat_id, f"usage: {self.fmt.esc(usage, 60)}")
            return None
        if not TASK_ID_RE.match(raw):
            self._send(chat_id, "invalid task id")
            return None
        return raw

    def _cmd_live(self, chat_id: int, arg: str) -> str:
        tid = self._parse_tid(chat_id, arg.strip(), "/live <task_id>")
        if tid is None:
            return "cmd:live:bad-id"
        view = self._live_view(tid)
        if view is None:
            self._send(chat_id, f"unknown task {self.fmt.code(tid, 64)}")
            return "cmd:live:unknown"
        self._send(chat_id, *view)
        return "cmd:live"

    def _cmd_logs(self, chat_id: int, arg: str) -> str:
        parts = arg.split()
        if len(parts) > 2:
            self._send(chat_id, "usage: /logs &lt;task_id&gt; [n]")
            return "cmd:logs:bad-arg"
        tid = self._parse_tid(chat_id, parts[0] if parts else "", "/logs <task_id> [n]")
        if tid is None:
            return "cmd:logs:bad-id"
        n = LOGS_DEFAULT_LINES
        if len(parts) == 2:
            if not re.fullmatch(r"\d{1,6}", parts[1]):
                self._send(chat_id, "usage: /logs &lt;task_id&gt; [n]")
                return "cmd:logs:bad-arg"
            n = max(1, min(int(parts[1]), LOGS_MAX_LINES))
        view = self._logs_view(tid, n)
        if view is None:
            self._send(chat_id, f"unknown task {self.fmt.code(tid, 64)}")
            return "cmd:logs:unknown"
        self._send(chat_id, *view)
        return "cmd:logs"

    def _edit_in_place(self, chat_id: int, message_id: Any, text: str, markup: dict | None) -> str:
        """Edit the pressed message; never sends a new one. 'message is not modified' is fine."""
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            return "no_message"
        self.limiter.wait(chat_id)
        try:
            self.transport.edit_message_text(chat_id, message_id, self.fmt.finalize(text), markup)
            return "edited"
        except TgRejected as exc:
            if "message is not modified" in str(exc).lower():
                return "unchanged"
            self.log(f"edit failed: {type(exc).__name__}")
            return "failed"
        except Exception as exc:
            self.log(f"edit failed: {type(exc).__name__}")
            return "failed"

    def _cb_stateless(self, op: str, task_id: str, chat_id: int, message_id: Any) -> str:
        """Read-only refresh (`v`) / logs (`l`): no tg_actions, no task mutation, edit in place."""
        view = self._live_view(task_id) if op == "v" else self._logs_view(task_id, LOGS_DEFAULT_LINES)
        name = "live" if op == "v" else "logs"
        if view is None:
            text = f"unknown task {self.fmt.code(task_id, 64)}"
            return f"callback:{name}:unknown:{self._edit_in_place(chat_id, message_id, text, None)}"
        return f"callback:{name}:{self._edit_in_place(chat_id, message_id, *view)}"

    # ----------------------------------------------------------- callbacks
    def _on_callback(self, cq: dict[str, Any]) -> str:
        from_id = (cq.get("from") or {}).get("id")
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if not self._authorized(from_id, chat_id):
            return "ignored:unauthorized"
        data = cq.get("data") or ""
        is_af3 = isinstance(data, str) and data.startswith(AF3_PREFIX + "|")
        # [TG-03] answer FIRST; if that fails there are zero DB/Git/process side effects.
        # af3 (button-first UI) acks immediately, never queued behind the send limiter.
        if not is_af3:
            self.limiter.wait(None)
        try:
            answered = self.transport.answer_callback_query(str(cq.get("id", "")))
        except Exception:
            answered = False
        if answered is not True:
            return "callback:answer_failed"
        if is_af3:
            return self._on_af3(data, chat_id, from_id, msg.get("message_id"))
        sm = STATELESS_TASK_CB_RE.match(data) if isinstance(data, str) else None
        if sm and len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES:
            return self._cb_stateless(sm.group(1), sm.group(2), chat_id, msg.get("message_id"))
        m = CALLBACK_RE.match(cq.get("data") or "")
        if not m:
            return "callback:malformed"
        op, token = m.groups()
        if op == "p":  # never touches tg_actions / tasks (only the chat focus in bot_kv)
            return self._cb_preset(token, chat_id)
        if op in ("q", "e", "z"):  # ambiguous-message draft: single-tx CAS consume in the DB
            try:
                return self._cb_draft(op, token, chat_id, msg.get("message_id"))
            except ActionRejected as exc:
                self._send(chat_id, f"⚠️ 선택이 만료되었거나 이미 처리되었습니다 ({self.fmt.code(exc.code, 40)}). "
                                    "메시지를 다시 보내주세요.")
                return f"callback:rejected:{exc.code}"
        handler = {
            "s": self._cb_start, "c": self._cb_cancel, "d": self._cb_diff,
            "r": self._cb_prompt, "m": self._cb_prompt, "x": self._cb_prompt,
            "R": self._cb_review_confirm, "M": self._cb_merge_confirm, "X": self._cb_discard_confirm,
        }[op]
        try:
            return handler(op, token, chat_id, from_id, msg.get("message_id"))
        except ActionRejected as exc:
            self._send(chat_id, f"⚠️ Action rejected: {self.fmt.code(exc.code, 40)}. Use /status for fresh buttons.")
            return f"callback:rejected:{exc.code}"

    @staticmethod
    def _actor(user_id: int) -> str:
        return f"human:tg:{user_id}"

    def _cb_draft(self, op: str, token: str, chat_id: int, message_id: Any) -> str:
        f = self.fmt
        raw = self.db.get_kv(f"draft:{int(chat_id)}")
        if raw is None:
            raise ActionRejected("DRAFT_MISSING", "draft already used or cleared")
        if op == "z":
            self.db.consume_draft_cancel(chat_id, raw, token)
            self._edit(chat_id, message_id, "❌ 취소했습니다.")
            return "callback:draft:cancel"
        try:
            draft = json.loads(raw)
        except ValueError:
            raise ActionRejected("DRAFT_INVALID") from None
        if not isinstance(draft, dict):
            raise ActionRejected("DRAFT_INVALID")
        if op == "q":
            alias, question = draft.get("alias"), str(draft.get("text") or "")
            qa_id, alias, created = self.db.consume_draft_for_qa(
                chat_id, raw, token, self.unlocked_presets, question, self._qa_hash(chat_id, alias, question),
                ttl=QA_REQUEST_TTL,
            )
            if created:
                self._fire_wake()  # after commit
            label = "질문 접수" if created else "같은 질문이 이미 처리 중"
            self._edit(chat_id, message_id, f"\U0001f4ac {label} {f.code(qa_id, 24)} · {f.esc(PRESETS[alias].label, 40)}")
            return f"callback:draft:ask:{qa_id}"
        try:
            tid, alias, created = self.db.consume_draft_for_task(
                chat_id, raw, token, self.unlocked_presets, self._preset_task_fields
            )
        except TaskParseError as exc:  # rolled back: the draft is untouched
            self._edit(chat_id, message_id, f"⚠️ 수정 요청 거부: {f.esc(exc, 200)}")
            return "callback:draft:rejected"
        if created:
            self._fire_wake()  # after commit
        self._edit(chat_id, message_id, f"\U0001f6e0 수정 작업 {'생성' if created else '중복'} {f.code(tid, 64)}")
        self._reply_preset_task(chat_id, alias, tid, created)
        return f"callback:draft:edit:{tid}"

    def _cb_preset(self, token: str, chat_id: int) -> str:
        """Preset info card + chat focus: no action token is issued/consumed and no task is created."""
        f = self.fmt
        try:
            alias = decode_preset_token(token)
        except ValueError:
            alias = ""
        if alias not in PRESETS or alias not in self.unlocked_presets:
            self._send(chat_id, "⚠️ 사용할 수 없는 프리셋입니다 (잠김 또는 미등록). /bots 로 다시 확인하세요.")
            return "callback:preset:unavailable"
        p = PRESETS[alias]
        lines = [
            f"<b>{f.esc(p.label, 40)}</b> · {f.code(p.alias, 22)} · {f.esc(p.min_risk, 4)}",
            f.esc(p.description, 200),
            f"파일 {len(p.allowed_paths)}개 · 테스트 스위트:",
        ]
        lines += [f"• {f.code(t, 80)}" for t in p.tests]
        lines.append("이제 이 채팅에 질문이나 수정 요청을 그대로 입력하세요 (15분 유지 · /clear 해제).")
        lines.append("또는 아래 문장을 복사해 내용을 바꿔 보내세요:")
        lines.append(f.code(f"/do {p.alias} 원하는 작업 내용", 120))
        focus = {"alias": alias, "ver": secrets.token_urlsafe(8), "expires_at": self.db.clock() + FOCUS_TTL}
        self.db.set_focus_and_clear_draft(chat_id, json.dumps(focus, sort_keys=True))
        markup = {"force_reply": True, "selective": False,
                  "input_field_placeholder": f"{p.label} · 질문 또는 수정 요청 입력"[:64]}
        self._send(chat_id, "\n".join(lines), markup)
        return f"callback:preset:{alias}"

    def _merge_summary(self, task: dict[str, Any], head: str | None) -> list[str]:
        """Human-friendly `Files:` / `Tests:` lines; any failure degrades to a neutral note."""
        f = self.fmt
        stat = ""
        if task.get("base_sha") and head:
            try:
                stat = self._task_wtm(task).git("diff", "--shortstat", task["base_sha"], head, check=False).strip()
            except Exception as exc:
                self.log(f"merge summary shortstat failed: {type(exc).__name__}")
        gates_txt = "(no gate report)"
        rows = self.db.artifacts(task["id"], "gates")
        if rows:
            try:
                raw = safe_read_bytes(rows[-1]["path"], 64 * 1024)
                if rows[-1].get("sha256") and hashlib.sha256(raw).hexdigest() != rows[-1]["sha256"]:
                    raise ValueError("gate report sha256 mismatch")
                report = json.loads(raw.decode("utf-8"))
                parts = [f"{str(g.get('gate', '?'))[:20]} {'PASS' if g.get('ok') is True else 'FAIL'}"
                         for g in report if isinstance(g, dict)]
                gates_txt = " · ".join(parts[:6]) or gates_txt
            except Exception as exc:
                self.log(f"merge summary gates unreadable: {type(exc).__name__}")
                gates_txt = "(gate report unreadable)"
        return [f"Files: {f.esc(stat or '(no changes)', 200)}", f"Tests: {f.esc(gates_txt, 200)}"]

    def _cb_start(self, op, token, chat_id, user_id, message_id) -> str:
        def effect(c, action, task):
            self.db._insert_approval(
                c, task["id"], "start", ttl=START_APPROVAL_TTL, actor_user_id=user_id, actor_chat_id=chat_id,
                action_token=token, idempotency_key=f"tok:{token}",
            )

        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id, effect)
        self._fire_wake()  # approval committed: let the worker pick it up now
        self._edit(chat_id, message_id, f"▶️ Start approved for {self.fmt.code(task['id'], 64)}.")
        return "callback:start"

    def _cb_cancel(self, op, token, chat_id, user_id, message_id) -> str:
        def effect(c, action, task):
            self.db._transition_in_tx(c, task["id"], task["state_version"], "CANCELLED", self._actor(user_id),
                                      "cancelled via dev bot")

        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id, effect)
        self._edit(chat_id, message_id, f"❌ Cancelled {self.fmt.code(task['id'], 64)}.")
        return "callback:cancel"

    def _cb_diff(self, op, token, chat_id, user_id, message_id) -> str:
        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id)
        self._send(chat_id, self.renderer.diff_view(task))
        return "callback:diff"

    _PROMPTS = {
        "r": ("R", "✅ Confirm manual review", "Confirm you reviewed this exact diff (single-provider candidate)."),
        "m": ("M", "✅ Confirm Merge", "Confirm fast-forward merge of this exact candidate into main."),
        "x": ("X", "\U0001f5d1 Confirm Discard", "Confirm discard (worktree removed, patch preserved)."),
    }

    def _cb_prompt(self, op, token, chat_id, user_id, message_id) -> str:
        """Step 1 of 2: consume the prompt token and edit the message in place with a confirm token."""
        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id)
        confirm_op, label, blurb = self._PROMPTS[op]
        confirm = self.db.issue_action_token(task["id"], confirm_op, chat_id, user_id,
                                             expected_version=task["state_version"])
        f = self.fmt
        text = "\n".join([
            f"<b>{f.esc(blurb, 120)}</b>",
            f"task {f.code(task['id'], 64)} · {f.esc(task['state'], 40)} v{int(task['state_version'])}",
            f"target_sha {f.code(task.get('target_sha') or '-', 40)}",
            f"diff_sha256 {f.code(task.get('diff_sha256') or '-', 64)}",
        ])
        self._edit(chat_id, message_id, text, f.markup([[f.button(label, confirm_op, confirm)]]))
        return f"callback:prompt:{op}"

    def _cb_review_confirm(self, op, token, chat_id, user_id, message_id) -> str:
        def effect(c, action, task):
            self.db._insert_approval(
                c, task["id"], "manual_review", task["target_sha"], task["diff_sha256"], ttl=REVIEW_APPROVAL_TTL,
                actor_user_id=user_id, actor_chat_id=chat_id, action_token=token, idempotency_key=f"tok:{token}",
            )
            self.db._transition_in_tx(c, task["id"], task["state_version"], "AWAITING_MERGE", self._actor(user_id),
                                      "manual review confirmed via dev bot")

        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id, effect)
        self._edit(chat_id, message_id,
                   f"✅ Manual review recorded for {self.fmt.code(task['id'], 64)}; awaiting merge approval.")
        return "callback:review"

    def _cb_merge_confirm(self, op, token, chat_id, user_id, message_id) -> str:
        def effect(c, action, task):
            self.db._insert_approval(
                c, task["id"], "merge", task["target_sha"], task["diff_sha256"], ttl=self.merge_approval_ttl,
                actor_user_id=user_id, actor_chat_id=chat_id, action_token=token, idempotency_key=f"tok:{token}",
            )

        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id, effect)
        outcome = self.coordinator.merge(task["id"], self._actor(user_id))
        f = self.fmt
        if outcome.ok:
            note = "" if outcome.cleanup_ok else " (cleanup pending: ORPHAN_CLEANUP)"
            summary = "\n".join(self._merge_summary(task, outcome.head))
            self._edit(chat_id, message_id,
                       f"\U0001f500 Merged {f.code(task['id'], 64)} → main {f.code((outcome.head or '')[:12], 12)}"
                       f"{f.esc(note, 60)}\n{summary}")
            return "callback:merged"
        self._edit(chat_id, message_id,
                   f"⛔ Merge refused for {f.code(task['id'], 64)}: {f.code(outcome.code, 40)} {f.esc(outcome.detail, 300)}")
        return f"callback:merge_failed:{outcome.code}"

    def _cb_discard_confirm(self, op, token, chat_id, user_id, message_id) -> str:
        def effect(c, action, task):
            self.db._insert_approval(
                c, task["id"], "discard", task["target_sha"], task["diff_sha256"],
                actor_user_id=user_id, actor_chat_id=chat_id, action_token=token, idempotency_key=f"tok:{token}",
            )
            self.db._transition_in_tx(c, task["id"], task["state_version"], "DISCARDED", self._actor(user_id),
                                      "discarded via dev bot")

        _, task, _ = self.db.consume_action_token(token, op, chat_id, user_id, effect)
        patch_note = ""
        if task.get("worktree_path") and task.get("base_sha"):
            try:
                wtm = self._task_wtm(task)
                if not same_path(task["worktree_path"], wtm.path_for(task["id"])):
                    raise ProjectContextError("CANDIDATE_PATH_MISMATCH")
                info = WorktreeInfo(task["id"], task["worktree_path"], wtm.branch_for(task["id"]), task["base_sha"])
                patch = wtm.cleanup(info, self.artifacts_dir, delete_branch=False)
                patch_note = f" Patch preserved: {patch.name}"
            except Exception as exc:
                patch_note = f" Cleanup failed ({type(exc).__name__}); worktree kept."
        self._edit(chat_id, message_id, f"\U0001f5d1 Discarded {self.fmt.code(task['id'], 64)}.{self.fmt.esc(patch_note, 200)}")
        return "callback:discarded"

    # ================================================== af3: button-first UI
    def _show(self, chat_id: int, message_id: Any, text: str, markup: dict | None = None) -> str:
        """Edit the pressed message in place; send a new one only when there is no message id."""
        if isinstance(message_id, int) and not isinstance(message_id, bool):
            return self._edit_in_place(chat_id, message_id, text, markup)
        return "sent" if self._send(chat_id, text, markup) else "failed"

    @staticmethod
    def _pause_banner() -> str:
        return "⏸️ <b>개발봇 일시정지됨</b> — 새 작업이 시작되지 않습니다."

    def _resume_button(self, chat_id: int, user_id: int, label: str, token: str | None = None) -> dict | None:
        tok = token or self.db.issue_af3_token("RS", chat_id, user_id, {"action": "resume"})
        return af3_button(label, "RS", tok)

    def _back_to_hub(self) -> dict[str, str] | None:
        return af3_button("⬅️ 메뉴", "nav", "hub")

    def _hub_git_dirty(self) -> int | None:
        """Uncommitted-change count of the home repo (None on timeout / error: fail soft)."""
        try:
            res = self.git_dirty_checker(self.wtm.repo_root)
        except Exception as exc:  # incl. subprocess.TimeoutExpired: skip the warning, never block /menu
            self.log(f"hub git status skipped: {type(exc).__name__}")
            return None
        if isinstance(res, bool):
            return int(res)
        return res if isinstance(res, int) and res >= 0 else None

    def _hub_inbox_lines(self, open_tasks: list[dict[str, Any]]) -> list[str]:
        """1–2 actionable lines: what waits for the human + health warnings (circuit / dirty tree)."""
        awaiting = sum(1 for t in open_tasks if t["state"] in _INBOX_AWAITING_STATES)
        blocked = sum(1 for t in open_tasks if t["state"] in BULK_DISCARD_STATES)
        if awaiting or blocked:
            parts = []
            if awaiting:
                parts.append(f"\U0001f514 승인 대기 {awaiting}건")
            if blocked:
                parts.append(f"\U0001f7e0 차단 {blocked}건")
            out = [" · ".join(parts) + " → \U0001f4ca 진행 현황"]
        else:
            out = ["✅ 지금 확인할 승인·차단 항목이 없습니다."]
        health = []
        try:
            if self.db.circuit_is_open(CIRCUIT):
                health.append("⚡ circuit OPEN (AI 호출 일시 차단)")
        except Exception as exc:
            self.log(f"hub circuit check skipped: {type(exc).__name__}")
        dirty = self._hub_git_dirty()
        if dirty:
            health.append(f"⚠️ 홈 저장소 미커밋 변경 {dirty}개")
        if health:
            out.append(" · ".join(health))
        return out

    def _hub_view(self, chat_id: int, user_id: int) -> tuple[str, dict | None]:
        f = self.fmt
        stopped = self.stop_flag.exists()
        open_tasks = [t for t in self.db.list_tasks() if t["state"] not in TERMINAL_STATES]
        lines = [self._pause_banner()] if stopped else []
        lines.append("<b>\U0001f3ed auto_factory 개발봇</b>")
        lines += self._hub_inbox_lines(open_tasks)
        lines += [
            f"진행 중 작업 {len(open_tasks)}개",
            "아래 버튼으로 바로 조작하세요 (명령 목록: /help).",
        ]
        # Mobile (~360px): max 2 buttons per row, short labels. Bot picking is no longer a hub entry
        # (plain questions go to repo-wide Q&A); /bots and af3|nav|bots still work.
        if stopped:
            tok = self.db.issue_af3_token("RS", chat_id, user_id, {"action": "resume"})
            control = self._resume_button(chat_id, user_id, "▶️ 지금 재개하기", tok)
        else:
            control = af3_button("⏸️ 전체 일시정지", "pz", "all")
        rows: list[list[dict[str, str] | None]] = [
            [af3_button("\U0001f4ca 진행 현황", "nav", "tasks"), af3_button("\U0001f5a5️ 전체 세션", "nav", "sess")],
            [af3_button("\U0001f4c1 프로젝트", "nav", "proj"), af3_button("\U0001f4cb 보드·백로그", "nav", "board")],
            [af3_button("❓ 도움말", "nav", "help"), control],
        ]
        return "\n".join(lines), f.markup([r for r in ([b for b in r if b] for r in rows) if r])

    def _tasks_view(self) -> tuple[str, dict | None]:
        f = self.fmt
        tasks = [t for t in self.db.list_tasks() if t["state"] not in TERMINAL_STATES]
        runtime = self._runtime() if tasks else {}
        lines = [self._pause_banner()] if self.stop_flag.exists() else []
        lines.append(f"<b>\U0001f4ca 진행 중인 작업</b> · {len(tasks)}개")
        if not tasks:
            lines.append("진행 중인 작업이 없습니다.")
        buttons: list[dict[str, str]] = []
        reserve = 40
        for idx, t in enumerate(tasks):
            s = runtime.get(t["id"])
            emoji, label, _ = status_badge(t["state"], s.liveness if s else None)
            step = _STATE_STEP_KO.get(t["state"], t["state"])
            age = s.state_age if s is not None and s.state_age is not None else None
            if age is None:
                try:
                    age = max(0.0, float(self.db.clock()) - float(t.get("updated_at") or 0))
                except Exception:
                    age = None
            line = (f"{emoji} {f.b(label, 16)} · {f.code(t['id'], 64)} · {f.esc(step, 24)}"
                    + (f" ({f.esc(fmt_age(age), 12)})" if age is not None else ""))
            req = _short_request(t, 42)
            if req:
                line += f"\n   {f.esc(req, 42)}"
            if t["state"] in _REASON_STATES:
                reason = self._task_reason(t)
                if reason:
                    line += f"\n   └ 사유: {f.esc(reason, _REASON_MAX)}"
                elif t["state"] in _DISCARD_HINT_STATES:
                    line += f"\n   └ 조치: {f.code('/status ' + t['id'], 80)} 에서 폐기 가능"
            elif t["state"].startswith("AWAITING_"):
                line += f"\n   └ 조치: {f.code('/status ' + t['id'], 80)} 에서 승인/결정"
            candidate = "\n".join(lines + [line])
            if f.visible_len(candidate) > f.max_visible - reserve or len(candidate) > f.max_html - reserve:
                lines.append(f"+{len(tasks) - idx} more (/status)")
                break
            lines.append(line)
            if len(buttons) < 8:
                b = stateless_task_button(f"{emoji} {t['id'][:16]}", "v", t["id"])
                if b is not None:
                    buttons.append(b)
        if buttons:
            lines.append("작업을 누르면 실시간 카드(새로고침·로그·🛑 중지)가 열립니다.")
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        n_blocked = sum(1 for t in tasks if t["state"] in BULK_DISCARD_STATES)
        if n_blocked:  # stateless prompt; the BK token is bound to a fresh snapshot on press
            bk = af3_button("\U0001f9f9 차단 항목 일괄 정리", "bk", str(min(n_blocked, 999)))
            if bk:
                rows.append([bk])
        rows.append([b for b in (af3_button("\U0001f504 새로고침", "nav", "tasks"), self._back_to_hub()) if b])
        return "\n".join(lines), f.markup(rows)

    def _on_af3(self, data: str, chat_id: int, user_id: int, message_id: Any) -> str:
        m = AF3_CALLBACK_RE.match(data) if len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES else None
        if not m:
            return "callback:malformed"
        op, arg = m.groups()
        try:
            if op == "nav":
                return self._af3_nav(arg, chat_id, user_id, message_id)
            if op == "pz":
                return self._af3_pause_prompt(chat_id, user_id, message_id)
            if op == "tc":
                return self._af3_cancel_prompt(arg, chat_id, user_id, message_id)
            if op == "bk":
                return self._af3_bulk_discard_prompt(arg, chat_id, user_id, message_id)
            if op in AF3_PROJECT_VIEW_OPS:
                return self._af3_project_view(op, arg, chat_id, user_id, message_id)
            if op in ("BD", "BH"):
                return self._af3_backlog_status(op, arg, chat_id, user_id, message_id)
            if op in AF3_TOKEN_OPS:
                handler = {"PZ": self._af3_pause_confirm, "RS": self._af3_resume, "TC": self._af3_cancel_confirm,
                           "sk": self._af3_kill_prompt, "SK": self._af3_kill_confirm,
                           "BS": self._af3_backlog_start_confirm, "BK": self._af3_bulk_discard_confirm,
                           "ES": self._af3_scope_confirm}[op]
                return handler(arg, chat_id, user_id, message_id)
        except ActionRejected as exc:
            f = self.fmt
            text = f"⚠️ 만료되었거나 이미 처리된 버튼입니다 ({f.code(exc.code, 40)}). 최신 화면을 다시 여세요."
            self._show(chat_id, message_id, text, f.markup([[self._back_to_hub()]]))
            return f"callback:af3:rejected:{exc.code}"
        return "callback:malformed"

    def _af3_nav(self, target: str, chat_id: int, user_id: int, message_id: Any) -> str:
        if target not in AF3_NAV_TARGETS:
            return "callback:malformed"
        if target == "hub":
            return f"callback:af3:hub:{self._show(chat_id, message_id, *self._hub_view(chat_id, user_id))}"
        if target == "tasks":
            return f"callback:af3:tasks:{self._show(chat_id, message_id, *self._tasks_view())}"
        if target == "sess":
            return f"callback:af3:sessions:{self._show(chat_id, message_id, *self._sessions_view(chat_id, user_id))}"
        if target == "bots":
            self._cmd_bots(chat_id)
            return "callback:af3:bots"
        if target == "proj":
            return f"callback:af3:projects:{self._show(chat_id, message_id, *self._projects_view(chat_id, 0))}"
        if target == "board":
            return f"callback:af3:board:{self._show(chat_id, message_id, *self._board_view())}"
        if target == "blog":
            view = self._backlog_view(chat_id, user_id, 0)
            return f"callback:af3:backlog:{self._show(chat_id, message_id, *view)}"
        return f"callback:af3:help:{self._show(chat_id, message_id, HELP_TEXT, self.fmt.markup([[self._back_to_hub()]]))}"

    # ------------------------------------------------------- pause / resume
    def _af3_pause_prompt(self, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 1 of 2 (no mutation): confirmation screen with a single-use PZ token."""
        f = self.fmt
        if self.stop_flag.exists():
            return f"callback:af3:pause:already:{self._show(chat_id, message_id, *self._hub_view(chat_id, user_id))}"
        tok = self.db.issue_af3_token("PZ", chat_id, user_id, {"action": "pause"})
        text = "\n".join([
            "<b>⚠️ 전체 일시정지</b>",
            "STOP.flag 를 기록합니다. 실행 중인 작업은 다음 체크포인트에서 멈추고 새 작업은 시작되지 않습니다.",
            "언제든 ▶️ 재개로 되돌릴 수 있습니다.",
        ])
        markup = f.markup([[af3_button("⚠️ 정말 일시정지할까요?", "PZ", tok)], [af3_button("↩️ 취소", "nav", "hub")]])
        return f"callback:af3:pause_prompt:{self._show(chat_id, message_id, text, markup)}"

    def _af3_pause_confirm(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        self.db.consume_af3_token(token, "PZ", chat_id, user_id)
        try:  # no-follow atomic write; the bot itself keeps running
            safe_write_atomic(self.stop_flag, f"paused via dev bot menu at {time.time():.0f}\n")
        except (OSError, UnsafePathError) as exc:
            self.log(f"STOP.flag write refused: {type(exc).__name__}")
            self._show(chat_id, message_id, "⚠️ STOP.flag 기록 거부 (unsafe path). 워커를 수동으로 멈추세요.")
            return "callback:af3:pause:failed"
        self._show(chat_id, message_id, *self._hub_view(chat_id, user_id))
        return "callback:af3:paused"

    def _af3_resume(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        self.db.consume_af3_token(token, "RS", chat_id, user_id)
        try:
            safe_unlink(self.stop_flag, missing_ok=True)
        except (OSError, UnsafePathError) as exc:  # fail closed: the worker stays stopped
            self.log(f"STOP.flag removal refused: {type(exc).__name__}")
            self._show(chat_id, message_id, "⚠️ STOP.flag 삭제 거부 (unsafe path) — 워커는 계속 멈춰 있습니다.")
            return "callback:af3:resume:failed"
        self._fire_wake()
        self._show(chat_id, message_id, *self._hub_view(chat_id, user_id))
        return "callback:af3:resumed"

    # ---------------------------------------------------------- task cancel
    def _af3_cancel_prompt(self, task_id: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 1 of 2 (no task mutation): bind a TC token to the task's current state + version."""
        f = self.fmt
        if not TASK_ID_RE.match(task_id):
            return "callback:malformed"
        try:
            task = self.db.get_task(task_id)
        except KeyError:
            self._show(chat_id, message_id, f"unknown task {f.code(task_id, 64)}")
            return "callback:af3:cancel:unknown"
        back = stateless_task_button("↩️ 취소", "v", task_id) or af3_button("↩️ 취소", "nav", "tasks")
        emoji, label, _ = status_badge(task["state"])
        if not cancellable_state(task["state"]):
            self._show(chat_id, message_id,
                       f"{emoji} {f.code(task_id, 64)} 은(는) 이미 {f.b(label, 20)} 상태입니다.", f.markup([[back]]))
            return "callback:af3:cancel:not_cancellable"
        tok = self.db.issue_af3_token("TC", chat_id, user_id, {
            "task_id": task_id, "state": task["state"], "state_version": int(task["state_version"])})
        running = task["state"] in ACTIVE_STATES or self.db.get_lease(task_id) is not None
        how = ("실행 중: 중지 요청 → 워커가 현재 단계를 안전하게 끝내고 부분 작업을 WIP 커밋으로 보존한 뒤 "
               "⚪ 취소됨으로 마무리합니다." if running else "대기 중: 바로 ⚪ 취소됨으로 바뀝니다.")
        text = "\n".join([
            "<b>⚠️ 이 작업을 중지할까요?</b>",
            f"{f.code(task_id, 64)} · {emoji} {f.esc(label, 20)} ({f.esc(task['state'], 40)} v{int(task['state_version'])})",
            f.esc(how, 200),
            "재시도·다른 AI로 넘기기 없이 끝냅니다.",
        ])
        markup = f.markup([[af3_button("⚠️ 정말 이 작업을 중지할까요?", "TC", tok)], [back]])
        return f"callback:af3:cancel_prompt:{self._show(chat_id, message_id, text, markup)}"

    def _af3_cancel_confirm(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 2: token consume + lease check + transition in ONE tx. The bot never touches a lease."""
        f = self.fmt

        def effect(c, payload):
            tid, st, ver = payload.get("task_id"), payload.get("state"), payload.get("state_version")
            if (not isinstance(tid, str) or not TASK_ID_RE.match(tid) or not isinstance(st, str)
                    or not isinstance(ver, int) or isinstance(ver, bool)):
                raise ActionRejected("BAD_PAYLOAD")
            return tid, self.db.request_cancel_in_tx(c, tid, st, ver, self._actor(user_id))

        _, (tid, target) = self.db.consume_af3_token(token, "TC", chat_id, user_id, effect)
        if target == "CANCEL_REQUESTED":
            self._fire_wake()  # committed: let the lease holder (or next worker) finalize it
        emoji, label, why = status_badge(target)
        self._show(chat_id, message_id, f"{emoji} {f.b(label, 20)} · {f.code(tid, 64)}\n{f.esc(why, 120)}",
                   self._live_markup(tid, state=target))
        return "callback:af3:" + ("cancel_requested" if target == "CANCEL_REQUESTED" else "cancelled")

    # ------------------------------------------------- bulk discard (BLOCKED)
    def _af3_bulk_discard_prompt(self, arg: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 1 of 2 (no task mutation): snapshot BLOCKED/GUARDRAIL_BLOCKED (id, state, version)
        into a single-use BK token. Only this snapshot can ever be discarded by that token."""
        f = self.fmt
        if not _PAGE_ARG_RE.match(arg):
            return "callback:malformed"
        blocked = self.db.list_tasks(sorted(BULK_DISCARD_STATES))
        back = af3_button("↩️ 취소", "nav", "tasks")
        if not blocked:
            self._show(chat_id, message_id, "✅ 정리할 차단 항목이 없습니다.", f.markup([[back]]))
            return "callback:af3:bulk:none"
        batch = blocked[:MAX_BULK_DISCARD]
        items = [[t["id"], t["state"], int(t["state_version"])] for t in batch]
        tok = self.db.issue_af3_token("BK", chat_id, user_id, {"items": items})
        lines = [
            f"<b>\U0001f9f9 차단 항목 {len(batch)}건 일괄 정리</b>",
            "아래 작업을 폐기(DISCARDED)합니다. patch 는 보존되며, 지금 이후 새로 차단된 작업은 포함되지 않습니다.",
        ]
        reserve = 120
        for idx, t in enumerate(batch):
            emoji, label, _ = status_badge(t["state"])
            line = f"{emoji} {f.code(t['id'], 64)} · {f.esc(label, 12)}"
            reason = self._task_reason(t)
            if reason:
                line += f"\n   └ {f.esc(reason, 60)}"
            candidate = "\n".join(lines + [line])
            if f.visible_len(candidate) > f.max_visible - reserve or len(candidate) > f.max_html - reserve:
                lines.append(f"… 외 {len(batch) - idx}건")
                break
            lines.append(line)
        if len(blocked) > len(batch):
            lines.append(f"(나머지 {len(blocked) - len(batch)}건은 다음 정리에서 처리)")
        markup = f.markup([[af3_button(f"⚠️ 차단된 {len(batch)}건 모두 폐기할까요?", "BK", tok)], [back]])
        shown = self._show(chat_id, message_id, "\n".join(lines), markup)
        return f"callback:af3:bulk:prompt:{shown}"

    def _discarded_cleanup(self, task: dict[str, Any]) -> bool | None:
        """Post-commit, idempotent, fail-soft worktree cleanup. None = nothing to clean."""
        if not (task.get("worktree_path") and task.get("base_sha")):
            return None
        try:
            wtm = self._task_wtm(task)
            if not same_path(task["worktree_path"], wtm.path_for(task["id"])):
                raise ProjectContextError("CANDIDATE_PATH_MISMATCH")
            info = WorktreeInfo(task["id"], task["worktree_path"], wtm.branch_for(task["id"]), task["base_sha"])
            wtm.cleanup(info, self.artifacts_dir, delete_branch=False)
            return True
        except Exception as exc:
            self.log(f"bulk discard cleanup failed: {type(exc).__name__}")
            return False

    def _af3_bulk_discard_confirm(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 2: token consume + all-or-nothing CAS discard in ONE tx; worktree cleanup after commit."""
        f = self.fmt

        def effect(c, payload):
            return self.db.bulk_discard_in_tx(c, payload.get("items"), self._actor(user_id))

        _, done = self.db.consume_af3_token(token, "BK", chat_id, user_id, effect)
        cleaned = failed = 0
        for tid in done:
            try:
                res = self._discarded_cleanup(self.db.get_task(tid))
            except Exception:
                res = False
            cleaned += res is True
            failed += res is False
        lines = [f"\U0001f5d1 차단 항목 {len(done)}건을 폐기했습니다 (patch 보존)."]
        if cleaned:
            lines.append(f"작업 공간 정리 {cleaned}건")
        if failed:
            lines.append(f"⚠️ 작업 공간 정리 실패 {failed}건 — worktree 는 남겨 두었습니다.")
        markup = f.markup([[b for b in (af3_button("\U0001f4ca 진행 현황", "nav", "tasks"), self._back_to_hub()) if b]])
        self._show(chat_id, message_id, "\n".join(lines), markup)
        return f"callback:af3:bulk:discarded:{len(done)}"

    # ------------------------------------------- recommended edit scope (ES)
    def _af3_scope_confirm(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 2: fresh registry + full scope re-validation + task create in ONE tx; wake after commit."""
        f = self.fmt
        reg, err = self._registry_or_error()  # loaded (git calls) BEFORE the write tx opens
        if reg is None:
            self._show(chat_id, message_id, *self._registry_error_view(err))
            return "callback:af3:scope:registry_error"

        def effect(c, payload):
            pid, kind, request = payload.get("project_id"), payload.get("match_kind"), payload.get("request")
            paths, tests = payload.get("allowed_paths"), payload.get("acceptance_tests")
            if (not isinstance(pid, str) or not PROJECT_ID_RE.match(pid) or kind not in ("preset", "path")
                    or not isinstance(request, str) or payload.get("risk_level") != "L2"
                    or not isinstance(paths, list) or not paths or len(paths) > MAX_PATHS
                    or any(not isinstance(x, str) for x in paths)
                    or not isinstance(tests, list) or any(not isinstance(x, str) for x in tests)):
                raise ActionRejected("BAD_PAYLOAD")
            try:
                if validate_conversational_text(request) != request:
                    raise ActionRejected("BAD_PAYLOAD")
            except ValueError:
                raise ActionRejected("BAD_PAYLOAD") from None
            project = reg.get(pid)
            if project is None:
                raise ActionRejected("PROJECT_UNKNOWN")
            if project.kind != "git" or project.allow_write is not True:
                raise ActionRejected("READ_ONLY")
            if risk_exceeds("L2", project.max_risk):
                raise ActionRejected("RISK_EXCEEDS")
            fp = registry_fingerprint(project)
            if payload.get("registry_fingerprint") != fp:
                raise ActionRejected("REGISTRY_CHANGED")
            if kind == "preset":
                alias = payload.get("alias")
                if project.project_id != DEFAULT_PROJECT_ID or not isinstance(alias, str):
                    raise ActionRejected("BAD_PAYLOAD")
                try:  # same policy as /do: scope ONLY from the code registry, alias still unlocked
                    _, risk, scope, spec = self._preset_task_fields(alias, request)
                except TaskParseError as exc:
                    raise ActionRejected("SCOPE_INVALID", str(exc)[:120]) from None
                if sorted(scope) != sorted(paths) or list(spec["pytest"]) != tests:
                    raise ActionRejected("SCOPE_CHANGED")
            else:
                if len(paths) > MAX_SUGGESTED_PATHS or not all(
                        is_safe_suggested_path(x, project, self.protected) for x in paths):
                    raise ActionRejected("SCOPE_INVALID")
                try:  # canonical inside root_path, no symlink, never protected / forbidden
                    scope = self._validate_scope(paths, project)
                except TaskParseError as exc:
                    raise ActionRejected("SCOPE_INVALID", str(exc)[:120]) from None
                if scope != sorted(paths) or tests != list(project.default_tests):
                    raise ActionRejected("SCOPE_CHANGED")
                risk, spec = "L2", {"pytest": list(project.default_tests)}
            tid, created = self.db._create_task_in_tx(
                c, request, risk, list(scope), spec, project_id=project.project_id, registry_fingerprint=fp)
            return tid, created, len(scope), len(spec["pytest"])

        _, (tid, created, n_paths, n_tests) = self.db.consume_af3_token(token, "ES", chat_id, user_id, effect)
        if created:
            self._fire_wake()  # after commit
            self._show(chat_id, message_id,
                       f"\U0001f195 작업 생성 {f.code(tid, 64)} (L2 · 파일 {n_paths}개 · 테스트 {n_tests}개).\n"
                       "감사(audit) 후 AWAITING_START_AUTH 에서 ▶️ Start 버튼이 도착합니다.")
            return f"callback:af3:scope:created:{tid}"
        self._show(chat_id, message_id, f"♻️ 같은 요청의 작업이 이미 있습니다 {f.code(tid, 64)}")
        self._reply_duplicate(chat_id, tid)
        return f"callback:af3:scope:duplicate:{tid}"

    # ============================================ multi-project (Phase A)
    # Management plane only: views are read-only (registry, scan, git status); the only writes
    # are the chat's focus key and backlog rows. Nothing here edits projects.json or any repo.
    def _registry(self) -> ProjectRegistry:
        if self._registry_loader is not None:
            return self._registry_loader()
        return load_registry(self.wtm.repo_root, self.state_dir, self.projects_env)

    def _registry_or_error(self) -> tuple[ProjectRegistry | None, str]:
        """(registry, "") or (None, escaped error HTML). A broken projects.json fails closed."""
        try:
            return self._registry(), ""
        except ProjectRegistryError as exc:
            self.log(f"project registry rejected: {exc}")
            detail = self.fmt.esc(exc, 160)
        except Exception as exc:  # unexpected: still fail closed, never crash the poll loop
            self.log(f"project registry error: {type(exc).__name__}")
            detail = self.fmt.esc(type(exc).__name__, 60)
        return None, ("⚠️ <b>프로젝트 레지스트리 오류</b> — 안전을 위해 프로젝트 기능을 멈췄습니다.\n"
                      f"projects.json 을 확인하세요: {detail}")

    def _registry_error_view(self, err: str) -> tuple[str, dict | None]:
        return err, self.fmt.markup([[self._back_to_hub()]])

    @staticmethod
    def _focus_project_key(chat_id: int) -> str:
        return PROJECT_FOCUS_KEY.format(chat_id=int(chat_id))

    def _focused_project(self, chat_id: int, reg: ProjectRegistry) -> ProjectSpec:
        raw = self.db.get_kv(self._focus_project_key(chat_id))
        p = reg.get(raw) if isinstance(raw, str) else None
        return p or reg.get(DEFAULT_PROJECT_ID)  # registry always contains the home project

    @staticmethod
    def _kind_ko(p: ProjectSpec) -> str:
        if p.kind == "folder":
            return "folder(읽기전용)"
        return "git(쓰기 가능)" if p.writable else "git(읽기전용)"

    @staticmethod
    def _page_count(n: int, size: int) -> int:
        return max(1, -(-n // size))

    def _pager(self, op: str, page: int, pages: int) -> list[dict[str, str]]:
        row = []
        if page > 0:
            row.append(af3_button(NAV_BACK, op, str(page - 1)))
        if pages > 1:
            row.append(af3_button(f"{page + 1}/{pages}", op, str(page)))
        if page + 1 < pages:
            row.append(af3_button("다음 ▶️", op, str(page + 1)))
        return [b for b in row if b]

    def _cmd_projects(self, chat_id: int, arg: str) -> str:
        if arg == "":
            self._send(chat_id, *self._projects_view(chat_id, 0))
            return "cmd:projects"
        if arg.lower() == "scan":
            self._send(chat_id, *self._scan_view(0))
            return "cmd:projects:scan"
        self._send(chat_id, "usage: /projects [scan]")
        return "cmd:projects:bad-arg"

    def _projects_view(self, chat_id: int, page: int, notice: str = "") -> tuple[str, dict | None]:
        """`notice` must already be escaped HTML."""
        f = self.fmt
        reg, err = self._registry_or_error()
        if reg is None:
            return self._registry_error_view(err)
        items = list(reg)
        pages = self._page_count(len(items), PROJECTS_PAGE_SIZE)
        page = min(max(0, page), pages - 1)
        focus = self._focused_project(chat_id, reg)
        source = "기본값(홈 프로젝트만)" if reg.source == "default" else "projects.json"
        lines = [f"<b>\U0001f4c1 프로젝트</b> · 등록 {len(items)}개 · 출처: {f.esc(source, 40)}"]
        if notice:
            lines.append(notice)
        lines.append(f"\U0001f3af 현재 포커스: {f.b(focus.label, 40)} {f.code(focus.project_id, 32)}")
        buttons: list[dict[str, str]] = []
        for p in items[page * PROJECTS_PAGE_SIZE:(page + 1) * PROJECTS_PAGE_SIZE]:
            mark = "\U0001f3af" if p.project_id == focus.project_id else "•"
            lines.append(f"{mark} {f.b(p.label, 40)} {f.code(p.project_id, 32)} · {f.esc(self._kind_ko(p), 20)}"
                         f" · 최대 {f.esc(p.max_risk, 4)}")
            prefix = "\U0001f3af " if p.project_id == focus.project_id else ""
            # Project selectors are rendered two-up on mobile. Keep their visible labels
            # short enough that Telegram never has to ellipsize either column.
            name_budget = 16 - len(prefix)
            name = p.label if len(p.label) <= name_budget else p.label[:max(1, name_budget - 1)] + "…"
            b = af3_button(prefix + name, "pf", p.project_id)
            if b:
                buttons.append(b)
        lines.append("버튼을 누르면 /backlog 대상 프로젝트(포커스)가 바뀝니다.")
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append(self._pager("pp", page, pages))
        rows.append([b for b in (af3_button("\U0001f50e 폴더 스캔", "ps", "0"), af3_button("\U0001f4cb 백로그", "nav", "blog")) if b])
        rows.append([b for b in (af3_button("\U0001f4ca 보드", "nav", "board"), self._back_to_hub()) if b])
        return "\n".join(lines), f.markup(rows)

    def _scan_view(self, page: int) -> tuple[str, dict | None]:
        f = self.fmt
        reg, err = self._registry_or_error()
        if reg is None:
            return self._registry_error_view(err)
        found = scan_workspace_projects(self.workspace_dir, reg)
        pages = self._page_count(len(found), SCAN_PAGE_SIZE)
        page = min(max(0, page), pages - 1)
        registered = sum(1 for d in found if d.registered_id)
        lines = [
            f"<b>\U0001f50e 워크스페이스 스캔</b> · {f.code(self.workspace_dir.name, 40)} (읽기 전용)",
            f"폴더 {len(found)}개 · 등록됨 {registered} · 미등록 {len(found) - registered}",
        ]
        if not found:
            lines.append("하위 폴더가 없습니다.")
        for d in found[page * SCAN_PAGE_SIZE:(page + 1) * SCAN_PAGE_SIZE]:
            reg_note = f" {f.code(d.registered_id, 32)}" if d.registered_id else ""
            lines.append(f"• {f.code(d.name, 40)} · {f.esc(d.kind, 8)} · {f.esc(d.status_ko, 20)}{reg_note}")
        lines.append("등록은 projects.json 을 직접 편집하세요 (봇은 파일을 쓰지 않습니다).")
        rows = [self._pager("ps", page, pages),
                [b for b in (af3_button("\U0001f4c1 프로젝트", "nav", "proj"), self._back_to_hub()) if b]]
        return "\n".join(lines), f.markup(rows)

    def _board_view(self) -> tuple[str, dict | None]:
        """Cross-project live summary. One broken project never breaks the whole card."""
        f = self.fmt
        reg, err = self._registry_or_error()
        if reg is None:
            return self._registry_error_view(err)
        lines = [self._pause_banner()] if self.stop_flag.exists() else []
        lines.append("<b>\U0001f4ca 프로젝트 보드</b>")
        try:
            open_tasks = [t for t in self.db.list_tasks() if t["state"] not in TERMINAL_STATES]
        except Exception as exc:
            self.log(f"board task query failed: {type(exc).__name__}")
            open_tasks = []
        runtime = self._runtime() if open_tasks else {}
        by_project: dict[str, list[dict[str, Any]]] = {}
        for t in open_tasks:
            by_project.setdefault(t.get("project_id") or DEFAULT_PROJECT_ID, []).append(t)
        reserve = 120
        shown = 0
        for p in reg:
            if shown >= BOARD_MAX_PROJECTS:
                lines.append(f"+{len(reg) - shown}개 프로젝트 더 있음 (/projects)")
                break
            line = self._board_line(p, by_project.get(p.project_id, []), runtime)
            candidate = "\n".join(lines + [line])
            if f.visible_len(candidate) > f.max_visible - reserve or len(candidate) > f.max_html - reserve:
                lines.append(f"+{len(reg) - shown}개 프로젝트 더 있음 (/projects)")
                break
            lines.append(line)
            shown += 1
        orphans = sum(len(v) for k, v in by_project.items() if k not in reg)
        if orphans:
            lines.append(f"⚠️ 미등록 프로젝트의 열린 작업 {orphans}개")
        rows = [[b for b in (af3_button("\U0001f504 새로고침", "nav", "board"), af3_button("\U0001f4cb 백로그", "nav", "blog")) if b],
                [b for b in (af3_button("\U0001f4c1 프로젝트", "nav", "proj"), self._back_to_hub()) if b]]
        return "\n".join(lines), f.markup(rows)

    def _board_line(self, p: ProjectSpec, tasks: list[dict[str, Any]], runtime: dict[str, RuntimeSnapshot]) -> str:
        f = self.fmt
        head = f"{f.b(p.label, 32)} · {f.esc(self._kind_ko(p), 20)}"
        try:
            parts = [head]
            if p.kind == "git":
                info = inspect_project_git(p)
                if info.get("ok"):
                    parts.append(f"변경 {int(info.get('dirty') or 0)}개")
                else:
                    parts.append(f"⚠️ {f.esc(info.get('error') or 'git 오류', 40)}")
            parts.append(f"작업 {len(tasks)}개")
            backlog = self.db.count_backlog_items(p.project_id, ("TODO", "IN_PROGRESS", "BLOCKED"))
            parts.append(f"백로그 {backlog}개")
            stalled = sum(1 for t in tasks if (runtime.get(t["id"]) is not None
                                               and runtime[t["id"]].liveness == "STALLED"))
            blocked = sum(1 for t in tasks if t["state"] in ("BLOCKED", "GUARDRAIL_BLOCKED"))
            emoji = "\U0001f534" if stalled else ("\U0001f7e0" if blocked else ("\U0001f7e2" if tasks else "⚪"))
            if stalled:
                parts.append(f"\U0001f534 STALLED {stalled}")
            if blocked:
                parts.append(f"\U0001f7e0 차단 {blocked}")
            return f"{emoji} " + " · ".join(parts)
        except Exception as exc:  # per-project isolation
            self.log(f"board line failed for {p.project_id}: {type(exc).__name__}")
            return f"⚠️ {head} · 상태 확인 실패 ({f.esc(type(exc).__name__, 40)})"

    # ------------------------------------------------------------- backlog
    _BACKLOG_BADGES = {"TODO": "\U0001f535", "IN_PROGRESS": "\U0001f7e2", "BLOCKED": "⏸️", "DONE": "✅"}

    def _cmd_backlog(self, chat_id: int, user_id: int, arg: str) -> str:
        f = self.fmt
        if arg == "":
            self._send(chat_id, *self._backlog_view(chat_id, user_id, 0))
            return "cmd:backlog"
        parts = arg.split(None, 1)
        if parts[0].lower() == "scope":
            return self._cmd_backlog_scope(chat_id, user_id, parts[1] if len(parts) > 1 else "")
        if parts[0].lower() != "add":
            self._send(chat_id, "usage: /backlog [add &lt;제목&gt; | scope &lt;id&gt; &lt;path1&gt;,&lt;path2&gt;]")
            return "cmd:backlog:bad-arg"
        title = parts[1].strip() if len(parts) > 1 else ""
        if not title:
            self._send(chat_id, "usage: /backlog add &lt;제목&gt;")
            return "cmd:backlog:bad-arg"
        reg, err = self._registry_or_error()
        if reg is None:
            self._send(chat_id, *self._registry_error_view(err))
            return "cmd:backlog:registry_error"
        project = self._focused_project(chat_id, reg)
        try:
            item_id = self.db.add_backlog_item(project.project_id, title)
        except ValueError as exc:
            self._send(chat_id, f"⚠️ 백로그 추가 거부: {f.esc(exc, 120)}")
            return "cmd:backlog:rejected"
        notice = f"✅ 추가됨 · #{item_id} → {f.b(project.label, 32)}"
        self._send(chat_id, *self._backlog_view(chat_id, user_id, 0, notice))
        return f"cmd:backlog:added:{item_id}"

    def _validate_scope(self, paths: Iterable[str], p: ProjectSpec) -> list[str]:
        """Each path canonical inside `p.root_path`, never forbidden/protected (raises TaskParseError)."""
        items = list(paths)
        if not items or any(not isinstance(x, str) for x in items):
            raise TaskParseError("scope must be a non-empty list of paths")
        if len(items) > MAX_PATHS:
            raise TaskParseError(f"at most {MAX_PATHS} paths")
        protected = self._project_protected(p)
        return sorted({sanitize_repo_path(x, p.root_path, protected) for x in items})

    def _cmd_backlog_scope(self, chat_id: int, user_id: int, rest: str) -> str:
        """`/backlog scope <id> <p1>,<p2>`: write scope of a fresh TODO item in the FOCUSED project."""
        f = self.fmt
        m = re.fullmatch(r"#?([0-9]{1,12})[ \t]+(\S+)", rest.strip())
        if not m:
            self._send(chat_id, "usage: /backlog scope &lt;id&gt; &lt;path1&gt;,&lt;path2&gt;")
            return "cmd:backlog:bad-arg"
        item_id, blob = int(m.group(1)), m.group(2)
        reg, err = self._registry_or_error()
        if reg is None:
            self._send(chat_id, *self._registry_error_view(err))
            return "cmd:backlog:registry_error"
        p = self._focused_project(chat_id, reg)
        try:
            item = self.db.get_backlog_item(item_id)
        except KeyError:
            self._send(chat_id, f"⚠️ 없는 항목 #{item_id}")
            return "cmd:backlog:scope:unknown"
        if item["project_id"] != p.project_id:
            self._send(chat_id, f"⚠️ #{item_id} 은(는) 현재 포커스 프로젝트({f.code(p.project_id, 32)})의 항목이 아닙니다.")
            return "cmd:backlog:scope:wrong_project"
        if not p.writable:
            self._send(chat_id, "⚠️ 읽기 전용 프로젝트에는 수정 범위를 지정할 수 없습니다.")
            return "cmd:backlog:scope:read_only"
        try:
            paths = self._validate_scope(blob.split(","), p)
            saved = self.db.set_backlog_scope_in_tx(item_id, paths, self._actor(user_id))
        except (TaskParseError, ValueError) as exc:
            self._send(chat_id, f"⚠️ 수정 범위 거부: {f.esc(exc, 160)}")
            return "cmd:backlog:scope:rejected"
        except ActionRejected as exc:
            self._send(chat_id, f"⚠️ 수정 범위 거부: {f.code(exc.code, 40)} (이미 시작된 항목)")
            return f"cmd:backlog:scope:rejected:{exc.code}"
        notice = f"\U0001f3af #{item_id} 수정 범위 {len(saved)}개: {f.code(', '.join(saved), 200)}"
        self._send(chat_id, *self._backlog_view(chat_id, user_id, 0, notice))
        return f"cmd:backlog:scope:{item_id}"

    def _backlog_view(self, chat_id: int, user_id: int, page: int, notice: str = "") -> tuple[str, dict | None]:
        """Open items of the focused project. `notice` must already be escaped HTML."""
        f = self.fmt
        reg, err = self._registry_or_error()
        if reg is None:
            return self._registry_error_view(err)
        p = self._focused_project(chat_id, reg)
        open_st = ("TODO", "IN_PROGRESS", "BLOCKED")
        total = self.db.count_backlog_items(p.project_id, open_st)
        pages = self._page_count(total, BACKLOG_PAGE_SIZE)
        page = min(max(0, page), pages - 1)
        items = self.db.list_backlog_items(p.project_id, open_st, limit=BACKLOG_PAGE_SIZE,
                                           offset=page * BACKLOG_PAGE_SIZE)
        lines = [f"<b>\U0001f4cb 백로그</b> · {f.b(p.label, 32)} {f.code(p.project_id, 32)} · 열린 항목 {total}개"]
        if notice:
            lines.append(notice)
        if not p.writable:
            lines.append("\U0001f4d6 읽기 전용 프로젝트 — 작업 시작 불가 (추적만 가능)")
        if not items:
            lines.append("열린 백로그가 없습니다. /backlog add &lt;제목&gt; 으로 추가하세요.")
        rows: list[list[dict[str, str]]] = []
        for it in items:
            iid = int(it["id"])
            badge = self._BACKLOG_BADGES.get(it["status"], "•")
            link = f" · 작업 {f.code(it['linked_task_id'], 40)}" if it["linked_task_id"] else ""
            scope = f" · 범위 {len(it['allowed_paths'])}개" if it.get("allowed_paths") else ""
            lines.append(f"{badge} #{iid} {f.esc(it['title'], 60)} · P{int(it['priority'])}{scope}{link}")
            row: list[dict[str, str] | None] = []
            if p.writable and it["status"] == "TODO" and not it["linked_task_id"]:
                row.append(af3_button(f"▶️ #{iid} 시작", "bs", str(iid)))
            tok = self.db.issue_af3_token("BD", chat_id, user_id,
                                          {"item_id": iid, "expected": it["status"], "to": "DONE"})
            row.append(af3_button(f"✅ #{iid} 완료", "BD", tok))
            if it["status"] != "BLOCKED":
                tok = self.db.issue_af3_token("BH", chat_id, user_id,
                                              {"item_id": iid, "expected": it["status"], "to": "BLOCKED"})
                row.append(af3_button(f"⏸️ #{iid} 보류", "BH", tok))
            elif not it["linked_task_id"]:
                tok = self.db.issue_af3_token("BH", chat_id, user_id,
                                              {"item_id": iid, "expected": "BLOCKED", "to": "TODO"})
                row.append(af3_button(f"↩️ #{iid} 재개", "BH", tok))
            item_buttons = [b for b in row if b]
            rows.extend(item_buttons[i:i + 2] for i in range(0, len(item_buttons), 2))
        rows.append(self._pager("bp", page, pages))
        rows.append([b for b in (af3_button("\U0001f4c1 프로젝트 전환", "nav", "proj"), self._back_to_hub()) if b])
        return "\n".join(lines), f.markup(rows)

    def _af3_project_view(self, op: str, arg: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Stateless project views. Only `pf` writes (this chat's focus key in bot_kv)."""
        f = self.fmt
        if op in ("pp", "ps", "bp"):
            if not _PAGE_ARG_RE.match(arg):
                return "callback:malformed"
            page = int(arg)
            view = {"pp": lambda: self._projects_view(chat_id, page), "ps": lambda: self._scan_view(page),
                    "bp": lambda: self._backlog_view(chat_id, user_id, page)}[op]()
            name = {"pp": "projects", "ps": "scan", "bp": "backlog"}[op]
            return f"callback:af3:{name}:{self._show(chat_id, message_id, *view)}"
        if op == "pf":
            if not PROJECT_ID_RE.match(arg):
                return "callback:malformed"
            reg, err = self._registry_or_error()
            if reg is None:
                self._show(chat_id, message_id, *self._registry_error_view(err))
                return "callback:af3:project:registry_error"
            p = reg.get(arg)
            if p is None:
                notice = f"⚠️ 등록되지 않은 프로젝트입니다 ({f.code(arg, 32)})."
                self._show(chat_id, message_id, *self._projects_view(chat_id, 0, notice))
                return "callback:af3:project:unknown"
            self.db.set_kv(self._focus_project_key(chat_id), p.project_id)
            notice = f"\U0001f3af 포커스 변경 → {f.b(p.label, 32)}"
            return f"callback:af3:project:focus:{self._show(chat_id, message_id, *self._projects_view(chat_id, 0, notice))}"
        # op == "bs": step 1 of 2 (no mutation besides issuing the single-use BS token)
        if not _ITEM_ARG_RE.match(arg):
            return "callback:malformed"
        return self._af3_backlog_start_prompt(int(arg), chat_id, user_id, message_id)

    def _af3_backlog_start_prompt(self, item_id: int, chat_id: int, user_id: int, message_id: Any) -> str:
        f = self.fmt
        reg, err = self._registry_or_error()
        if reg is None:
            self._show(chat_id, message_id, *self._registry_error_view(err))
            return "callback:af3:backlog:registry_error"
        try:
            item = self.db.get_backlog_item(item_id)
        except KeyError:
            self._show(chat_id, message_id, *self._backlog_view(chat_id, user_id, 0, f"⚠️ 없는 항목 #{item_id}"))
            return "callback:af3:backlog:unknown"
        p = reg.get(item["project_id"])
        if p is None or not p.writable:
            notice = "⚠️ 읽기 전용(또는 미등록) 프로젝트라 작업을 시작할 수 없습니다."
            self._show(chat_id, message_id, *self._backlog_view(chat_id, user_id, 0, notice))
            return "callback:af3:backlog:read_only"
        if item["status"] != "TODO" or item["linked_task_id"]:
            notice = f"⚠️ #{item_id} 은(는) 이미 시작되었거나 할 일 상태가 아닙니다."
            self._show(chat_id, message_id, *self._backlog_view(chat_id, user_id, 0, notice))
            return "callback:af3:backlog:not_todo"
        tok = self.db.issue_af3_token("BS", chat_id, user_id, {"item_id": item_id, "project_id": p.project_id})
        lines = [
            "<b>▶️ 백로그 작업을 시작할까요?</b>",
            f"#{item_id} {f.esc(item['title'], 80)}",
            f"프로젝트 {f.b(p.label, 32)} · 위험도 {f.esc(p.max_risk, 4)}",
        ]
        scope = item.get("allowed_paths") or []
        if scope:
            lines.append(f"\U0001f535 수정 범위: {f.code(', '.join(scope), 200)} → 대기열 등록 (저장소: {f.code(p.project_id, 32)})")
        else:
            lines.append("\U0001f7e0 수정 범위(allowed_paths)가 없어 차단됨 상태로 등록됩니다 — "
                         f"/backlog scope {item_id} &lt;경로&gt; 로 먼저 지정하세요.")
        markup = f.markup([[af3_button("⚠️ 정말 시작할까요?", "BS", tok)],
                           [af3_button("↩️ 취소", "bp", "0")]])
        shown = self._show(chat_id, message_id, "\n".join(lines), markup)
        return f"callback:af3:backlog:start_prompt:{shown}"

    def _af3_backlog_start_confirm(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Step 2: token consume + backlog lock + task create + IN_PROGRESS in ONE tx."""
        f = self.fmt
        reg, err = self._registry_or_error()  # loaded (git calls) BEFORE the write tx opens
        if reg is None:
            self._show(chat_id, message_id, *self._registry_error_view(err))
            return "callback:af3:backlog:registry_error"

        def effect(c, payload):
            iid, pid = payload.get("item_id"), payload.get("project_id")
            if (not isinstance(iid, int) or isinstance(iid, bool) or not isinstance(pid, str)
                    or not PROJECT_ID_RE.match(pid)):
                raise ActionRejected("BAD_PAYLOAD")
            project = reg.get(pid)
            if project is None:
                raise ActionRejected("PROJECT_UNKNOWN")
            scope = None
            row = c.execute("SELECT project_id, allowed_paths FROM backlog_items WHERE id=?", (iid,)).fetchone()
            if row is not None and row["project_id"] == project.project_id and project.writable:
                try:  # stored scope is re-validated against the project's CURRENT root / protected paths
                    stored = json.loads(row["allowed_paths"] or "[]")
                    if not isinstance(stored, list):
                        raise TaskParseError("scope is not a list")
                    scope = self._validate_scope(stored, project) if stored else []
                except (TaskParseError, ValueError) as exc:
                    raise ActionRejected("SCOPE_INVALID", str(exc)[:120]) from None
            return self.db.start_backlog_task_in_tx(iid, project, self._actor(user_id), c=c, allowed_paths=scope)

        _, res = self.db.consume_af3_token(token, "BS", chat_id, user_id, effect)
        if res["state"] == "RECEIVED":
            self._fire_wake()
        state_note = "\U0001f535 대기열" if res["state"] == "RECEIVED" else "\U0001f7e0 차단됨(검토 필요)"
        notice = f"▶️ #{res['item_id']} 작업 생성 {f.code(res['task_id'], 40)} · {state_note}"
        self._show(chat_id, message_id, *self._backlog_view(chat_id, user_id, 0, notice))
        return f"callback:af3:backlog:started:{res['state']}"

    def _af3_backlog_status(self, op: str, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        """Single-step ✅ 완료 / ⏸️ 보류 / ↩️ 다시 할 일: CAS on the status seen when rendered."""
        f = self.fmt
        allowed_to = {"BD": ("DONE",), "BH": ("BLOCKED", "TODO")}[op]

        def effect(c, payload):
            iid, exp, to = payload.get("item_id"), payload.get("expected"), payload.get("to")
            if (not isinstance(iid, int) or isinstance(iid, bool) or to not in allowed_to
                    or exp not in ("TODO", "IN_PROGRESS", "BLOCKED")):
                raise ActionRejected("BAD_PAYLOAD")
            if to == "TODO":
                row = c.execute("SELECT linked_task_id FROM backlog_items WHERE id=?", (iid,)).fetchone()
                if row is None or row["linked_task_id"] is not None:
                    raise ActionRejected("STALE")
            if not self.db._set_backlog_status_in_tx(c, iid, to, exp):
                raise ActionRejected("STALE", "backlog item changed")
            return iid, to

        _, (iid, to) = self.db.consume_af3_token(token, op, chat_id, user_id, effect)
        label = {"DONE": "✅ 완료", "BLOCKED": "⏸️ 보류", "TODO": "↩️ 다시 할 일"}[to]
        self._show(chat_id, message_id, *self._backlog_view(chat_id, user_id, 0, f"{label} · #{iid}"))
        return f"callback:af3:backlog:{to.lower()}"

    # -------------------------------------------------------- sessions
    def _owned_children(self) -> list[tuple[str, int, float]]:
        """(task_id, pid, proc_start_time) of every running child recorded by a worker holding a
        live lease in OUR coordinator DB. Computed once per view (not once per process)."""
        out: list[tuple[str, int, float]] = []
        now = self.db.clock()
        for t in self.db.list_tasks():
            if t["state"] in TERMINAL_STATES or not TASK_ID_RE.match(t["id"]):
                continue
            lease = self.db.get_lease(t["id"])
            if not lease or float(lease["expires_at"]) <= now:
                continue
            live = read_live_sidecar(self.artifacts_dir, t["id"])
            if not live or not live.get("running") or live.get("lease_lost"):
                continue
            lp, lct = live.get("pid"), live.get("proc_start_time")
            if (not isinstance(lp, int) or isinstance(lp, bool) or not isinstance(lct, (int, float))
                    or isinstance(lct, bool)):
                continue
            out.append((t["id"], lp, float(lct)))
        return out

    def _session_owner(self, s: ProcessSample,
                       children: list[tuple[str, int, float]] | None = None) -> str | None:
        """Task id whose worker recorded this process (or one of its verified ancestors) as its
        running child, with a live lease in OUR coordinator DB. None = not provably ours."""
        if not s.accessible or s.creation_time is None:
            return None
        ids = [(s.pid, float(s.creation_time))] + [(int(p), float(t)) for p, t in s.ancestry]
        for tid, lp, lct in (self._owned_children() if children is None else children):
            if any(pid == lp and abs(ct - lct) < 0.01 for pid, ct in ids):
                return tid
        return None

    def _order_sessions(self, samples: list[ProcessSample]) -> list[tuple[ProcessSample, str | None]]:
        """[(sample, owner)] owned first, then unowned AI CLI/IDE, then unowned python (noise)."""
        children = self._owned_children()
        pairs = [(s, self._session_owner(s, children)) for s in samples]

        def rank(p: tuple[ProcessSample, str | None]) -> tuple[int, str, int]:
            s, owner = p
            img = s.image_name.lower()
            tier = 0 if owner is not None else (1 if img in SESSION_AI_IMAGES else 2)
            return tier, img, int(s.pid)

        return sorted(pairs, key=rank)

    def _sample_sessions(self) -> list[ProcessSample]:
        """All monitored samples (read-only), ordered: owned by OUR coordinator first, then unowned
        AI CLI/IDE, then unowned python noise. The raw snapshot is filtered by image BEFORE any cap, so
        a flood of unrelated processes can never push an owned session out of view. A first
        sighting gets one short second sample (non-cached delta)."""
        def snap() -> list[ProcessSample]:
            out = []
            for s in list(self.inspector.snapshot() or []):
                if isinstance(s, ProcessSample) and s.image_name.lower() in SESSION_MONITOR_IMAGES:
                    out.append(s)
                    if len(out) >= MAX_SESSION_SCAN:
                        break
            return out

        samples = snap()
        now = self.session_clock()
        fresh = [s for s in samples if s.accessible and s.creation_time is not None and s.cpu_time is not None
                 and (s.pid, s.creation_time) not in self._session_cpu]
        for s in fresh:
            self._session_cpu[(s.pid, s.creation_time)] = (float(s.cpu_time), now)
        if fresh and self.session_short_sample > 0:
            self.session_sleep(self.session_short_sample)
            samples = snap()
        live = {(s.pid, s.creation_time) for s in samples}
        for key in [k for k in self._session_cpu if k not in live]:
            del self._session_cpu[key]
        return [s for s, _ in self._order_sessions(samples)]

    def _classify_session(self, s: ProcessSample, now: float) -> str:
        """ACTIVE | QUIET | STALLED | READONLY from the CPU-time delta over a quiet window."""
        if not s.accessible or s.creation_time is None or s.cpu_time is None:
            return "READONLY"
        key, cpu = (s.pid, s.creation_time), float(s.cpu_time)
        rec = self._session_cpu.get(key)
        if rec is None:
            self._session_cpu[key] = (cpu, now)
            return "QUIET"
        last, since = rec
        if cpu - last > SESSION_CPU_EPSILON:
            self._session_cpu[key] = (cpu, now)
            return "ACTIVE"
        return "STALLED" if now - since >= self.session_quiet_window else "QUIET"

    _SESSION_BADGES = {
        "ACTIVE": "\U0001f7e2 활동 중",
        "QUIET": "\U0001f7e1 조용함 · 측정 중",
        "STALLED": "\U0001f534 무응답 멈춤 의심",
        "READONLY": "⚪ 읽기 전용 · 종료 불가",
    }

    def _sessions_view(self, chat_id: int, user_id: int, notice: str = "") -> tuple[str, dict | None]:
        """`notice` must already be escaped HTML. Never shows command lines or environments."""
        f = self.fmt
        ordered = self._order_sessions(self._sample_sessions())
        now = self.session_clock()
        # Unowned python.exe / pythonw.exe are summarized by image (never listed one by one).
        noise: dict[str, int] = {}
        listed: list[tuple[ProcessSample, str | None]] = []
        for s, owner in ordered:
            img = s.image_name.lower()
            if owner is None and img in SESSION_NOISE_IMAGES:
                noise[img] = noise.get(img, 0) + 1
            else:
                listed.append((s, owner))
        head = ["<b>\U0001f5a5️ 전체 실행 세션 / 프로세스</b>"]
        if notice:
            head.append(notice)
        head.append(f"AI CLI·IDE·Python 읽기 전용 모니터 · CPU 시간 {int(self.session_quiet_window)}초 무변화 시 \U0001f534")
        head.append("강제 종료는 이 개발봇이 실행한 codex/claude 작업만 가능합니다.")
        if not ordered:
            head.append("실행 중인 AI 세션 / Python 프로세스가 없습니다.")
        tail = [f"• {f.code(img, 20)} ×{n} (읽기 전용)" for img, n in sorted(noise.items())]

        def fits(candidate: list[str]) -> bool:  # [TG-01] reserve check while building
            text = "\n".join(candidate)
            return SafeHtmlFormatter.visible_len(text) <= MAX_VISIBLE and len(text) <= MAX_HTML

        body: list[str] = []
        rows: list[list[dict[str, str]]] = []
        shown = 0
        for s, owner in listed[:MAX_SESSION_ROWS]:
            st = self._classify_session(s, now)
            if st == "READONLY":
                owner = None
            parts = [f.code(f"{s.image_name} (PID {int(s.pid)})", 40), self._SESSION_BADGES[st]]
            if st != "READONLY":
                parts.append(f"CPU {float(s.cpu_time):.1f}s")
                if owner is None:
                    parts.append("외부 세션 · 종료 불가")
                else:
                    parts.append(f"작업 {f.code(owner, 64)}")
                    if s.image_name.lower() not in SESSION_KILL_IMAGES:
                        parts.append("읽기 전용")
                    elif not s.can_terminate:
                        parts.append("권한 없음 · 종료 불가")
            line = "• " + " · ".join(parts)
            remaining = len(listed) - shown - 1
            reserve = [f"+{remaining} more"] if remaining > 0 else []
            if not fits(head + body + [line] + tail + reserve):
                break
            body.append(line)
            shown += 1
            if (st == "STALLED" and owner is not None and s.can_terminate
                    and s.image_name.lower() in SESSION_KILL_IMAGES):
                tok = self.db.issue_af3_token("sk", chat_id, user_id, {
                    "pid": int(s.pid), "ct": float(s.creation_time), "img": s.image_name, "tag": owner})
                b = af3_button(f"\U0001f6d1 강제 종료 · PID {int(s.pid)}", "sk", tok)
                if b is not None:
                    rows.append([b])
        lines = head + body
        if len(listed) > shown:
            lines.append(f"+{len(listed) - shown} more")
        if fits(lines + tail):
            lines += tail
        elif noise:
            lines.append(f"Python ×{sum(noise.values())} (읽기 전용)")
        rows.append([b for b in (af3_button("\U0001f504 새로고침", "nav", "sess"), self._back_to_hub()) if b])
        return "\n".join(lines), f.markup(rows)

    def _verify_kill_target(self, payload: dict[str, Any]) -> tuple[ProcessSample, str] | str:
        """Fresh re-sample: same pid + creation_time + image, still ours, still stalled, terminable."""
        pid, ct, img, tag = payload.get("pid"), payload.get("ct"), payload.get("img"), payload.get("tag")
        if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not isinstance(ct, (int, float))
                or isinstance(ct, bool) or not isinstance(img, str) or img not in SESSION_KILL_IMAGES
                or not isinstance(tag, str) or not TASK_ID_RE.match(tag)):
            return "BAD_PAYLOAD"  # python.exe / gemini.exe / agy.exe are monitor-only: never killable
        match = None
        for s in list(self.inspector.snapshot() or []):
            if (isinstance(s, ProcessSample) and s.pid == pid and s.image_name == img
                    and s.creation_time is not None and abs(float(s.creation_time) - float(ct)) < 0.01):
                match = s
                break
        if match is None:
            return "GONE_OR_REUSED"
        if not match.accessible or not match.can_terminate:
            return "NOT_PERMITTED"
        if self._session_owner(match) != tag:
            return "NOT_OWNED"
        if self._classify_session(match, self.session_clock()) != "STALLED":
            return "NOT_STALLED"
        return match, tag

    def _af3_kill_prompt(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        f = self.fmt
        payload, _ = self.db.consume_af3_token(token, "sk", chat_id, user_id)
        target = self._verify_kill_target(payload)
        if isinstance(target, str):
            notice = f"⚠️ 종료 대상 재확인 실패 ({f.code(target, 24)}) — 아무것도 종료하지 않았습니다."
            self._show(chat_id, message_id, *self._sessions_view(chat_id, user_id, notice))
            return f"callback:af3:kill:refused:{target}"
        s, owner = target
        tok = self.db.issue_af3_token("SK", chat_id, user_id, dict(payload))
        text = "\n".join([
            "<b>⚠️ 정말 종료할까요?</b>",
            f"{f.code(f'{s.image_name} (PID {int(s.pid)})', 40)} · 작업 {f.code(owner, 64)}",
            f"CPU 시간이 {int(self.session_quiet_window)}초 이상 변하지 않았습니다.",
            "이 프로세스 1개만 종료합니다 (트리 종료 없음). 워커는 이 실행을 비정상 종료로 처리합니다.",
        ])
        markup = f.markup([[af3_button("⚠️ 정말 종료할까요?", "SK", tok)],
                           [af3_button("↩️ 취소", "nav", "sess")]])
        return f"callback:af3:kill_prompt:{self._show(chat_id, message_id, text, markup)}"

    def _af3_kill_confirm(self, token: str, chat_id: int, user_id: int, message_id: Any) -> str:
        f = self.fmt
        payload, _ = self.db.consume_af3_token(token, "SK", chat_id, user_id)
        target = self._verify_kill_target(payload)  # re-verified right before TerminateProcess
        if isinstance(target, str):
            notice = f"⚠️ 종료 대상 재확인 실패 ({f.code(target, 24)}) — 아무것도 종료하지 않았습니다."
            self._show(chat_id, message_id, *self._sessions_view(chat_id, user_id, notice))
            return f"callback:af3:kill:refused:{target}"
        s, owner = target
        result = str(self.inspector.terminate(int(s.pid), float(s.creation_time), s.image_name))
        self.log(f"session kill pid={int(s.pid)} task={owner} result={result[:20]}")
        self._session_cpu.pop((s.pid, s.creation_time), None)
        notice = ("\U0001f6d1 종료 완료" if result == "TERMINATED" else f"⚠️ 종료 실패 ({f.code(result, 20)})") \
            + f" · {f.code(f'{s.image_name} (PID {int(s.pid)})', 40)}"
        self._show(chat_id, message_id, *self._sessions_view(chat_id, user_id, notice))
        return f"callback:af3:kill:{result}"


# ===================================================================== demo
class _DemoClock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(0.0, s)


class _InstantGates:
    """Demo-only gate stub (the real gates are exercised by `worker --demo` and the tests)."""

    def __init__(self):
        from .guardrails import GateResult

        self._r = GateResult

    def py_compile(self, wt, files):
        return self._r("py_compile", True, 0)

    def pytest(self, wt, targets, name="pytest"):
        return self._r(name, True, 0)

    def holdout(self, wt, holdout_dir):
        return self._r("holdout", True, 0)


def run_demo(out: Callable[[str], None] = print) -> int:
    """Offline end-to-end walkthrough. Zero network, zero env/.env reads, temp sandbox only."""
    from .adapters import MockAdapter
    from .worker import PipelineWorker, build_demo_repo

    started = time.monotonic()
    admin, intruder = 424242424, 999999999
    checks: list[tuple[str, bool]] = []

    def check(name: str, ok: bool) -> None:
        checks.append((name, bool(ok)))
        out(f"[demo] {'ok  ' if ok else 'FAIL'} {name}")

    cwd = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="af_devbot_demo_", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        repo = root / "repo"
        build_demo_repo(repo)
        clock = _DemoClock()
        (root / "state").mkdir()
        db = CoordinatorDB(root / "state" / "coordinator.db", clock=clock)
        tr = FakeTransport()
        bot = DevBot(
            db, tr, admin, repo, artifacts_dir=root / "state" / "artifacts", worktrees_dir=root / "wts",
            stop_flag=repo / STOP_FLAG_NAME, limiter=RateLimiter(clock=clock, sleep=clock.sleep),
        )
        worker = PipelineWorker(
            db, repo, {"claude": MockAdapter("claude", [_demo_fix]),
                       "codex": MockAdapter("codex", is_available=False),
                       "gemini": MockAdapter("gemini", is_available=False)},
            artifacts_dir=root / "state" / "artifacts", worktrees_dir=root / "wts",
            stop_flag=repo / STOP_FLAG_NAME, gate_runner=_InstantGates(), sleep_fn=clock.sleep,
        )
        uid = [0]

        def msg(text: str, frm: int = admin, chat: int = admin) -> str:
            uid[0] += 1
            return bot.handle_update({"update_id": uid[0], "message": {
                "message_id": uid[0], "from": {"id": frm}, "chat": {"id": chat}, "text": text}})

        def press(op: str, token: str, frm: int = admin, message_id: int = 1) -> str:
            uid[0] += 1
            return bot.handle_update({"update_id": uid[0], "callback_query": {
                "id": f"cq{uid[0]}", "from": {"id": frm}, "data": f"af2|{op}|{token}",
                "message": {"message_id": message_id, "chat": {"id": admin}}}})

        try:
            out(f"[demo] sandbox={root} (network=0, env=0, product DB=0)")
            bot.boot()
            check("intruder message ignored silently", msg("/status", frm=intruder) == "ignored:unauthorized"
                  and tr.send_attempts == 0)
            check("traversal path rejected", msg("/task L1 ../etc/passwd -- pwn") == "cmd:task:rejected")
            check("product DB path rejected", msg("/task L1 data/admission_brief.db -- x") == "cmd:task:rejected")
            res = msg("/task L1 calc.py --tests=tests/test_calc.py -- fix add() so tests pass")
            check("valid /task creates task", res.startswith("cmd:task:created:"))
            tid = res.rsplit(":", 1)[1]

            worker.process_task(tid)
            check("worker parks at AWAITING_START_AUTH", db.get_task(tid)["state"] == "AWAITING_START_AUTH")
            check("outbox row enqueued in same tx", len(db.outbox(tid, "PENDING")) == 1)

            tr.send_script = [TgRetryAfter(3)]
            st = bot.dispatch_once()
            check("429 keeps row PENDING with backoff", st["retry"] == 1 and len(db.outbox(tid, "PENDING")) == 1)
            check("no resend before Retry-After", bot.dispatch_once()["sent"] == 0)
            clock.t += 3.5
            check("sent after Retry-After", bot.dispatch_once()["sent"] == 1)
            start_btns = tr.buttons()
            check("start card has s/c buttons <=64B", set(start_btns) == {"s", "c"})

            check("intruder callback ignored", press("s", start_btns["s"], frm=intruder) == "ignored:unauthorized")
            tr.answer_script = [False]
            check("answerCallbackQuery failure => zero mutation",
                  press("s", start_btns["s"]) == "callback:answer_failed" and not db.has_start_approval(tid))
            check("start approved", press("s", start_btns["s"]) == "callback:start" and db.has_start_approval(tid))
            check("replayed start rejected", press("s", start_btns["s"]) == "callback:rejected:REPLAY")

            worker.process_task(tid)
            task = db.get_task(tid)
            check("single provider => SINGLE_PROVIDER_REVIEW_REQUIRED (SHA-bound)",
                  task["state"] == "SINGLE_PROVIDER_REVIEW_REQUIRED" and len(task["target_sha"] or "") == 40)

            tr.send_script = [TgUnknown("timeout")]
            check("timeout => UNKNOWN", bot.dispatch_once()["unknown"] == 1)
            before = tr.send_attempts
            clock.t += 3600
            bot.dispatch_once()
            check("UNKNOWN never auto-resent", tr.send_attempts == before and len(db.outbox(tid, "UNKNOWN")) == 1)

            msg(f"/status {tid}")
            sprr = tr.buttons()
            check("/status re-issues fresh buttons", set(sprr) == {"d", "r", "x"})
            check("diff view rendered", press("d", sprr["d"]) == "callback:diff" and "return a + b" in tr.sent[-1]["text"])
            check("manual-review prompt edits in place", press("r", sprr["r"]) == "callback:prompt:r")
            confirm_r = tr.buttons(source="edits")["R"]
            check("manual review confirmed => AWAITING_MERGE",
                  press("R", confirm_r) == "callback:review" and db.get_task(tid)["state"] == "AWAITING_MERGE")
            check("stale SPRR discard token rejected", press("x", sprr["x"]) == "callback:rejected:STALE")
            check("forged token rejected", press("M", "A" * 22) == "callback:rejected:UNKNOWN_TOKEN")

            check("AWAITING_MERGE notification sent", bot.dispatch_once()["sent"] == 1)
            am = tr.buttons()
            check("merge prompt", press("m", am["m"]) == "callback:prompt:m")
            confirm_m = tr.buttons(source="edits")["M"]
            check("2-step SHA-bound merge", press("M", confirm_m) == "callback:merged")
            task = db.get_task(tid)
            check("task MERGED and main HEAD == target_sha",
                  task["state"] == "MERGED" and bot.wtm.head_sha() == task["target_sha"])
            check("merge intent COMPLETED, worktree cleaned",
                  [i["status"] for i in db.merge_intents(tid)] == ["COMPLETED"]
                  and not Path(task["worktree_path"]).exists())
            check("replayed merge confirm rejected", press("M", confirm_m) == "callback:rejected:REPLAY")
            check("/menu renders the button hub", msg("/menu") == "cmd:menu"
                  and any(b["callback_data"] == "af3|pz|all"
                          for row in tr.sent[-1]["reply_markup"]["inline_keyboard"] for b in row))
            check("/kill writes STOP.flag", msg("/kill") == "cmd:kill" and bot.stop_flag.exists())
            check("/resume removes STOP.flag", msg("/resume") == "cmd:resume" and not bot.stop_flag.exists())
            for m in tr.sent + tr.edits:
                SafeHtmlFormatter().finalize(m["text"])
            check("all messages pass HTML/length validation", True)
        finally:
            db.close()
            os.chdir(cwd)
    elapsed = time.monotonic() - started
    ok = all(c for _, c in checks)
    out(f"[demo] RESULT {'PASS' if ok else 'FAIL'}: {sum(c for _, c in checks)}/{len(checks)} checks in {elapsed:.2f}s")
    return 0 if ok else 1


def _demo_fix(wt: str, contract, role) -> None:
    Path(wt, "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")


# ===================================================================== check
EXIT_OK, EXIT_ERROR, EXIT_LOCAL, EXIT_TELEGRAM, EXIT_LOCKED, EXIT_INTERRUPTED = 0, 1, 2, 3, 4, 130


def default_env_file(repo: str | os.PathLike, explicit: str | os.PathLike | None) -> Path | None:
    """`--env-file` if given, else `<repo>/.env` when present (links are rejected by the loader)."""
    if explicit:
        return Path(explicit)
    candidate = Path(repo) / ".env"
    return candidate if os.path.lexists(candidate) else None


def run_check(
    *,
    repo: str | os.PathLike,
    db: str | os.PathLike | None = None,
    artifacts: str | os.PathLike | None = None,
    worktrees: str | os.PathLike | None = None,
    stop_flag: str | os.PathLike | None = None,
    env_file: str | os.PathLike | None = None,
    process_env: Mapping[str, str] | None = None,
    transport_factory: Callable[[str], Any] | None = None,
    adapters: Mapping[str, Any] | None = None,
    out: Callable[[str], None] = print,
) -> int:
    """Read-only preflight. Local checks first; `getMe` only if they all pass.

    Never opens CoordinatorDB (existing DB is inspected via mode=ro), never boots the bot,
    never sends a message. Exit: 0 pass, 1 unexpected, 2 local failure, 3 getMe failure,
    4 supervisor.lock held, 130 Ctrl+C. Output lines never contain the token.
    """
    from .worker import resolve_state_paths

    warns = [0]

    def emit(level: str, msg: str) -> None:
        if level == "WARN":
            warns[0] += 1
        out(f"CHECK {level} {msg}")

    try:
        try:
            cfg = load_dev_env_file(env_file, process_env)
        except ConfigError as exc:
            emit("FAIL", f"config: {exc}")
            return EXIT_LOCAL
        emit("PASS", f"config admin_chat_id={cfg.admin_chat_id} token=*** env_file={'yes' if env_file else 'no'} "
                     f"token_reuse=none unlocked_presets={len(cfg.unlocked_presets)}")
        try:
            layout = resolve_state_paths(repo, db, artifacts, worktrees, stop_flag)
        except ValueError as exc:
            emit("FAIL", f"state layout: {exc}")
            return EXIT_LOCAL
        emit("PASS", f"state layout state_dir={layout['state_dir']}")
        if _FileLock(layout["lock"], role="supervisor").is_held():
            emit("FAIL", f"supervisor.lock is held: {layout['lock']}")
            return EXIT_LOCKED
        emit("PASS", "supervisor.lock free")
        try:
            wtm = WorktreeManager(repo, layout["worktrees"])
            head = wtm.head_sha()
            dirty = wtm.git("--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all") != ""
        except Exception as exc:
            emit("FAIL", f"git: {type(exc).__name__}")
            return EXIT_LOCAL
        emit("PASS", f"repo HEAD={head[:12]}")
        if dirty:
            emit("WARN", "main worktree is dirty (merges will be refused with MAIN_DIRTY)")
        if os.path.lexists(layout["stop_flag"]):
            emit("WARN", f"STOP.flag present: {layout['stop_flag']}")
        if adapters is None:
            from .adapters import default_adapters

            adapters = default_adapters()
        for name, adapter in adapters.items():
            if adapter.available():
                emit("PASS", f"cli {name} available")
            else:
                emit("WARN", f"cli {name} not available")
        if layout["db"].exists():
            try:
                summary = read_db_summary_readonly(layout["db"])
            except Exception as exc:
                emit("FAIL", f"db: {type(exc).__name__}: {exc}")
                return EXIT_LOCAL
            emit("PASS", f"db read-only tasks={len(summary['tasks'])} "
                         f"open_merge_intents={summary['open_merge_intents']}")
        else:
            emit("WARN", "db not created yet (first --run creates it)")
        factory = transport_factory or HttpTransport
        try:
            me = factory(cfg.token).get_me()
        except TgError as exc:
            emit("FAIL", f"telegram getMe: {type(exc).__name__}: {str(exc)[:120]}")
            return EXIT_TELEGRAM
        except Exception as exc:
            emit("FAIL", f"telegram getMe: {type(exc).__name__}")
            return EXIT_TELEGRAM
        if not isinstance(me, dict) or me.get("is_bot") is not True:
            emit("FAIL", "telegram getMe: not a bot account")
            return EXIT_TELEGRAM
        emit("PASS", f"telegram getMe bot=@{str(me.get('username', '?'))[:64]}")
        out(f"CHECK RESULT PASS warnings={warns[0]}")
        return EXIT_OK
    except KeyboardInterrupt:
        out("CHECK ABORTED (interrupted)")
        return EXIT_INTERRUPTED
    except Exception as exc:
        out(f"CHECK FAIL unexpected: {type(exc).__name__}")
        return EXIT_ERROR


# ====================================================================== CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="auto_factory.dev_bot")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="offline walkthrough (no network, env or DB)")
    mode.add_argument("--check", action="store_true", help="read-only preflight + Telegram getMe")
    mode.add_argument("--status", action="store_true", help="read-only (mode=ro) DB summary")
    mode.add_argument("--poll-once", action="store_true", help="one getUpdates + one outbox dispatch")
    mode.add_argument("--run", action="store_true", help="long-poll loop")
    parser.add_argument("--db", help="coordinator DB (default: external state dir; never *.sqlite3)")
    parser.add_argument("--repo", default=".", help="repository root")
    parser.add_argument("--artifacts", help="artifacts dir (default: <state>/artifacts)")
    parser.add_argument("--worktrees", help="worktrees dir (default: <state>/worktrees)")
    parser.add_argument("--stop-flag", help="STOP.flag path (default: <state>/STOP.flag)")
    parser.add_argument("--env-file", help="strict env file (default: <repo>/.env if present)")
    from .worker import add_status_args, resolve_state_paths, status_from_args

    add_status_args(parser)
    args = parser.parse_args(argv)

    if args.demo:  # decided before any env/token/DB/network access
        return run_demo()

    if args.status:
        try:
            layout = resolve_state_paths(args.repo, args.db, args.artifacts, args.worktrees, args.stop_flag)
        except ValueError as exc:
            print(f"[dev_bot] FAIL-CLOSED: {exc}", file=sys.stderr)
            return EXIT_LOCAL
        return status_from_args(args, layout)
    env_file = default_env_file(args.repo, args.env_file)
    if args.check:
        return run_check(repo=args.repo, db=args.db, artifacts=args.artifacts, worktrees=args.worktrees,
                         stop_flag=args.stop_flag, env_file=env_file)
    try:
        cfg = load_dev_env_file(env_file)
    except ConfigError as exc:
        print(f"[dev_bot] FAIL-CLOSED: {exc}", file=sys.stderr)
        return EXIT_LOCAL
    try:
        layout = resolve_state_paths(args.repo, args.db, args.artifacts, args.worktrees, args.stop_flag)
    except ValueError as exc:
        print(f"[dev_bot] FAIL-CLOSED: {exc}", file=sys.stderr)
        return EXIT_LOCAL
    lock = _FileLock(layout["lock"], role="supervisor")  # before the DB is opened
    try:
        lock.acquire()
    except SupervisorLocked as exc:
        print(f"[dev_bot] {exc}", file=sys.stderr)
        return EXIT_LOCKED
    try:
        db = CoordinatorDB(layout["db"])
        try:
            bot = DevBot(
                db, HttpTransport(cfg.token), cfg.admin_chat_id, args.repo,
                artifacts_dir=layout["artifacts"], worktrees_dir=layout["worktrees"],
                stop_flag=layout["stop_flag"], state_dir=layout["state_dir"], require_supervisor_lock=True,
                log=lambda m: print(f"[dev_bot] {m}", file=sys.stderr), unlocked_presets=cfg.unlocked_presets,
            )
            try:
                bot.boot()
                if args.poll_once:
                    bot.poll_once(timeout=0)
                    bot.dispatch_once()
                    return EXIT_OK
                try:
                    while True:
                        bot.poll_once()
                        bot.dispatch_once()
                except KeyboardInterrupt:
                    return EXIT_OK
            finally:
                bot.close()
        finally:
            db.close()
    finally:
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
