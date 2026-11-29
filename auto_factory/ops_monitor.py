"""Ops incident -> deduplicated auto_factory ticket loop.

Polls the production admin `/healthz` (read-only GET), turns failed bot workers / a crashed
briefing scheduler / an unreachable or malformed endpoint into incident keys, and lets
`CoordinatorDB.record_ops_incident()` open at most ONE ticket per incident episode:

- `worker_down:<bot_id>` of an UNLOCKED preset -> L2 preset task (audit + human Start/Merge gates
  still apply; the worker re-binds the preset at preflight).
- everything else (locked/unknown bot, scheduler crash, unreachable) -> read-only Q&A request.

Nothing here sends Telegram messages, restarts services, or touches product DBs / `.env`.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterable

from .presets import PRESET_POLICY_VERSION, PRESETS

MAX_HEALTHZ_BYTES = 65536
DEFAULT_INTERVAL_S = 300.0
DEFAULT_COOLDOWN_S = 21600.0
DEFAULT_MIN_FAILURES = 2
DEFAULT_HEALTHZ_URL = "http://127.0.0.1:8002/healthz"
MAX_FAILED_WORKERS = 50
_WORKER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_BOT_ID_TO_PRESET = {
    "brief_bot": "brief",
    "travel_bot": "travel",
    "admission_bot": "admission",
    "kids_bot": "kids",
    "chungyak_bot": "chungyak",
    "silver_bot": "silver",
    "yolo_bot": "yolo",
}

Fetcher = Callable[[str], "tuple[int, dict[str, Any] | None, str | None]"]


def validate_healthz_url(url: str) -> str:
    """Only absolute http(s) URLs with a host; anything else (file://, empty host...) fails closed."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("healthz url must be a non-empty string")
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("healthz url must be http(s) with a host")
    return url.strip()


def _decode_payload(status: int, raw: bytes) -> tuple[int, dict[str, Any] | None, str | None]:
    if len(raw) > MAX_HEALTHZ_BYTES:
        return status, None, "payload_too_large"
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return status, None, "invalid_json"
    if not isinstance(payload, dict):
        return status, None, "invalid_json"
    return status, payload, None


def default_fetcher(url: str, timeout: float = 10.0) -> tuple[int, dict[str, Any] | None, str | None]:
    """GET `url` -> (status, json_dict | None, error | None). 503 JSON bodies are read normally."""
    url = validate_healthz_url(url)
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json",
                                                             "User-Agent": "auto_factory-ops-monitor"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - scheme validated above
            return _decode_payload(int(resp.status), resp.read(MAX_HEALTHZ_BYTES + 1))
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(MAX_HEALTHZ_BYTES + 1)
        except Exception as read_exc:  # body unreadable -> treat like a network failure
            return 0, None, type(read_exc).__name__
        finally:
            exc.close()
        return _decode_payload(int(exc.code), raw)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, None, type(exc).__name__


def parse_healthz_incidents(status: int, payload: Any, fetch_err: str | None) -> list[tuple[str, str]]:
    """Map one /healthz probe to `[(incident_key, summary), ...]`; any doubt -> `unreachable`."""
    if fetch_err or status not in (200, 503) or not isinstance(payload, dict):
        reason = fetch_err or (f"http {status}" if status not in (200, 503) else "non-dict payload")
        return [("unreachable", f"healthz unreachable: {reason}"[:300])]
    enabled = payload.get("bot_workers_enabled")
    if type(enabled) is not bool:
        return [("unreachable", "invalid bot_workers_enabled")]
    if enabled is False:
        return []
    failed = payload.get("failed_workers")
    sched = payload.get("briefing_scheduler")
    schema_ok = (
        isinstance(failed, list)
        and len(failed) <= MAX_FAILED_WORKERS
        and all(isinstance(w, str) and _WORKER_ID_RE.fullmatch(w) for w in failed)
        and isinstance(sched, dict)
        and type(sched.get("has_crashed")) is bool
    )
    if not schema_ok:
        return [("unreachable", "invalid healthz schema")]
    incidents: list[tuple[str, str]] = []
    seen: set[str] = set()
    for bot_id in failed:
        if bot_id in seen:
            continue
        seen.add(bot_id)
        incidents.append((f"worker_down:{bot_id}", f"bot worker {bot_id} not running (healthz {status})"))
    if sched["has_crashed"]:
        incidents.append(("scheduler_crashed", f"briefing scheduler crashed (healthz {status})"))
    return incidents


class OpsHealthMonitor:
    def __init__(
        self,
        db: Any,
        admin_chat_id: int,
        unlocked_presets: Iterable[str] = (),
        healthz_url: str = DEFAULT_HEALTHZ_URL,
        interval_s: float = DEFAULT_INTERVAL_S,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        min_consecutive_failures: int = DEFAULT_MIN_FAILURES,
        fetcher: Fetcher | None = None,
        on_wake: Callable[[], None] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.db = db
        self.admin_chat_id = int(admin_chat_id)
        self.unlocked_presets = frozenset(unlocked_presets or ())
        self.healthz_url = validate_healthz_url(healthz_url)
        self.interval_s = float(interval_s)
        self.cooldown_s = float(cooldown_s)
        self.min_consecutive_failures = int(min_consecutive_failures)
        self.fetcher = fetcher or default_fetcher
        self.on_wake = on_wake
        self.log = log or (lambda msg: None)
        self._last_probe_at: float | None = None

    # ---------------------------------------------------------- tickets
    def _ticket_builder(self, incident_key: str, summary: str) -> Callable[[str], tuple[str, dict[str, Any]]]:
        def build(idem_key: str) -> tuple[str, dict[str, Any]]:
            alias = None
            if incident_key.startswith("worker_down:"):
                bot_id = incident_key.split(":", 1)[1]
                alias = _BOT_ID_TO_PRESET.get(bot_id)
                if alias in PRESETS and alias in self.unlocked_presets:
                    preset = PRESETS[alias]
                    request = (
                        f"[ops {idem_key}] Production /healthz reports bot worker '{bot_id}' is not running "
                        f"({summary}). Find and fix the root cause of the worker crash within the "
                        f"'{preset.alias}' preset scope and add a regression test. Do not touch .env, "
                        f"*.sqlite3, reports/ or send any live Telegram message."
                    )
                    return "task", {
                        "request": request,
                        "risk_level": "L2",
                        "allowed_paths": list(preset.allowed_paths),
                        "acceptance_spec": {"pytest": list(preset.tests), "preset": preset.alias,
                                            "preset_policy": PRESET_POLICY_VERSION},
                    }
            question = (
                f"[ops {idem_key}] Production /healthz incident '{incident_key}': {summary}. "
                f"Read-only: list the most likely root causes in the codebase, the files to inspect, "
                f"and the safe manual recovery steps (no restart/redelivery is performed automatically)."
            )
            return "qa", {"chat_id": self.admin_chat_id,
                          "preset_alias": alias if alias in PRESETS else None,
                          "question": question}

        return build

    # ------------------------------------------------------------- tick
    def tick(self, *, stop_requested: bool = False) -> dict[str, Any]:
        if stop_requested:
            return {"skipped": "stopped"}
        now = self.db.clock()
        if self._last_probe_at is not None and now - self._last_probe_at < self.interval_s:
            return {"skipped": "interval"}
        self._last_probe_at = now
        status, payload, err = self.fetcher(self.healthz_url)
        incidents = parse_healthz_incidents(status, payload, err)
        reset = self.db.reset_ops_incidents([k for k, _ in incidents])
        tickets: list[dict[str, Any]] = []
        any_created = False
        for key, summary in incidents:
            tid, kind, created = self.db.record_ops_incident(
                key, summary,
                min_consecutive_failures=self.min_consecutive_failures,
                cooldown_s=self.cooldown_s,
                ticket_builder=self._ticket_builder(key, summary),
            )
            if tid is not None:
                tickets.append({"incident": key, "id": tid, "kind": kind, "created": created})
                if created:
                    any_created = True
                    self.log(f"ops incident {key}: opened {kind} {tid}")
        if any_created and self.on_wake is not None:
            self.on_wake()  # after every DB transaction above has committed
        return {"status": status, "incidents": [k for k, _ in incidents], "reset": reset, "tickets": tickets}
