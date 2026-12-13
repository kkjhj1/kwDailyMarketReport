"""FastAPI Admin Console for Multi-Bot Subscription Platform & Daily Market Brief v2.0."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import hmac
import json
import secrets
import os
import sqlite3
import shutil
import sys
from datetime import datetime
from typing import Any
from pathlib import Path
import urllib.request
import urllib.error
from zoneinfo import ZoneInfo

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
import uvicorn

from market_brief.admin_ui import ADMIN_DASHBOARD_HTML
from market_brief.channels.telegram import TelegramChannel
from market_brief.channels.telegram_limiter import SafeTelegramDispatcher, TelegramRateLimiter, sync_telegram_updates
from market_brief.market_data import CompositeMarketDataProvider, FixtureProvider, NaverFinanceProvider
from market_brief.market_data.naver_provider import fetch_naver_market_news
from market_brief.multi_bot_manager import DynamicBotManager, MultiBotInteractionRouter, TelegramBotTransport
from market_brief.pipeline import MarketBriefingPipeline, DEFAULT_SYMBOLS
from market_brief.briefing_scheduler import (
    SCHEDULER_MODE_INTERNAL,
    InternalBriefingScheduler,
    resolve_scheduler_mode,
)
from market_brief.web_report import resolve_reports_dir
from market_brief.ops_watchdog import AdminTelegramNotifier, OpsWatchdog, OpsWatchdogRunner
from market_brief.schedule_manager import (
    STATUS_HTTP as SCHEDULE_STATUS_HTTP,
    LinuxCrontabDriver,
    ScheduleManager,
    UnavailableCrontabDriver,
)
from market_brief.storage.db import DEFAULT_THRESHOLDS, MarketBriefDatabase, resolve_dr_data_path
from market_brief.storage.models import JobFinalStatus, Recipient
from market_brief.bot_visibility import is_public_bot_id, is_wip_bot_id
from market_brief.name_resolution import is_placeholder_name, resolve_telegram_display_name
from market_brief.briefing_service import generate_bot_briefing, send_bot_test_message
from market_brief.subscription_engine import SubscriptionEngine
from channel_hub.models import GROUP_A_CHANNELS as CHANNEL_HUB_GROUP_A
from channel_hub.publisher import build_item_markup as channel_hub_item_markup
from channel_hub.storage import ChannelHubDatabase
from channel_hub.telegram import validate_channel_html as channel_hub_validate_html
from channel_hub.telegram import visible_length as channel_hub_visible_length
from kids_compass.storage.db import (
    KidsCompassDatabase,
    read_catalog_item_readonly,
    resolve_kids_db_path,
)
from kids_compass.web_guide import (
    CONTENT_ID_RE,
    render_guide_html,
    render_not_found_html,
    validate_catalog_import_payload,
)

try:
    from travel_brief.flight_engine import FlightEngine
    from travel_brief.budget_calculator import BudgetCalculator
    from travel_bot_runner import run_briefing as run_travel_briefing, format_telegram_briefing
    _HAS_TRAVEL_MODULE = True
except ImportError:
    _HAS_TRAVEL_MODULE = False

try:
    from admission_brief.models import (
        AdmissionBriefing,
        AdmissionEvent,
        BriefingType,
        EventCategory,
        ParentUserProfile,
        TargetGrade,
        TargetRegion,
    )
    from admission_brief.storage.db import AdmissionDatabase
    from admission_brief.ai_curator import AICurator
    from admission_brief.collector import AdmissionCollector
    from admission_brief.channels.telegram import TelegramChannel as AdmissionTelegramChannel, format_admission_html
    from admission_brief.channels.telegram_limiter import SafeTelegramDispatcher as AdmissionSafeDispatcher
    _HAS_ADMISSION_MODULE = True
except ImportError:
    _HAS_ADMISSION_MODULE = False

import time

ROOT = Path(__file__).resolve().parent
KST = ZoneInfo("Asia/Seoul")
_DISPATCH_COOLDOWN_SEC: float = 5.0
_dispatch_last_sent: dict[tuple[str, str], float] = {}


# =========================================================================
# Admin Authentication (password login session + legacy X-Admin-Token)
# =========================================================================
ADMIN_SESSION_COOKIE = "admin_session"
ADMIN_SESSION_TTL_SEC = 90 * 24 * 60 * 60  # 7776000 (90 days)
ADMIN_LOGIN_MAX_FAILURES = 5
ADMIN_LOGIN_LOCK_SEC = 60
ADMIN_PUBLIC_API_PATHS = frozenset({
    "/api/login",
    "/api/logout",
    "/api/auth/status",
    "/api/chungyak/calendar",
    "/api/chungyak/listings",
    "/api/status",  # public non-PII status (telegram_bot_runner health probe)
})
_ADMIN_ENV_KEYS = (
    "ADMIN_PASSWORD",
    "ADMIN_API_TOKEN",
    "ADMIN_SESSION_SECRET",
    "ADMIN_COOKIE_SECURE",
    "ADMIN_ALLOWED_ORIGINS",
)
_DEFAULT_AUTH_ORIGINS = [
    "http://127.0.0.1:8002",
    "http://localhost:8002",
    "http://161.33.196.211:8002",
]
# Per-IP login failure tracking: ip -> (consecutive_failures, lock_until_epoch)
_LOGIN_FAILURES: dict[str, tuple[int, float]] = {}


def _load_env_vars_from_file(env_file: Path | None, keys: tuple[str, ...] = _ADMIN_ENV_KEYS) -> None:
    """Load selected admin auth keys from a dotenv file. OS env always takes precedence."""
    if env_file is None or not Path(env_file).exists():
        return
    try:
        lines = Path(env_file).read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    wanted = set(keys)
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[len("export "):].strip()
        key, val = s.split("=", 1)
        key = key.strip()
        if key not in wanted or os.environ.get(key, "").strip():
            continue
        val = val.strip().strip('"').strip("'")
        if val:
            os.environ[key] = val


def _get_admin_secrets() -> tuple[str, str]:
    return (
        os.environ.get("ADMIN_PASSWORD", "").strip(),
        os.environ.get("ADMIN_API_TOKEN", "").strip(),
    )


def _is_auth_configured() -> bool:
    admin_password, admin_token = _get_admin_secrets()
    return bool(admin_password or admin_token)


def _secret_equals(supplied: str, expected: str) -> bool:
    if not supplied or not expected:
        return False
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _get_session_signing_key() -> bytes:
    configured = os.environ.get("ADMIN_SESSION_SECRET", "").strip()
    if configured:
        return configured.encode("utf-8")
    admin_password, admin_token = _get_admin_secrets()
    return hashlib.sha256(f"mb-admin-session:{admin_password or admin_token}".encode("utf-8")).digest()


def _create_session_cookie_value(ttl_sec: int = ADMIN_SESSION_TTL_SEC) -> str:
    exp = int(time.time()) + ttl_sec
    payload = f"{exp}:admin"
    sig = hmac.new(_get_session_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session_cookie_value(raw: str | None) -> bool:
    if not raw or not isinstance(raw, str) or "." not in raw:
        return False
    if not _is_auth_configured():
        return False
    try:
        payload, sig = raw.rsplit(".", 1)
        parts = payload.split(":")
        if len(parts) != 2:
            return False
        exp_str, role = parts
        if role != "admin" or not exp_str.isdigit():
            return False
        if int(exp_str) <= int(time.time()):
            return False
        expected_sig = hmac.new(_get_session_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return secrets.compare_digest(sig.encode("utf-8"), expected_sig.encode("utf-8"))
    except Exception:
        return False


def _has_valid_session(request: Request) -> bool:
    cookies = getattr(request, "cookies", None) or {}
    return _verify_session_cookie_value(cookies.get(ADMIN_SESSION_COOKIE))


def _header_token_valid(request: Request) -> bool:
    admin_password, admin_token = _get_admin_secrets()
    headers = getattr(request, "headers", None) or {}
    supplied = (headers.get("X-Admin-Token") or "").strip()
    if not supplied:
        return False
    if admin_token:
        return _secret_equals(supplied, admin_token)
    return _secret_equals(supplied, admin_password)


def _query_token_valid(request: Request) -> bool:
    # Never accept the password via URL query; only the API token.
    _admin_password, admin_token = _get_admin_secrets()
    params = getattr(request, "query_params", None) or {}
    supplied = (params.get("admin_token") or "").strip()
    return bool(admin_token) and _secret_equals(supplied, admin_token)


def _is_request_authenticated(request: Request) -> bool:
    if _has_valid_session(request):
        return True
    if _header_token_valid(request):
        return True
    return _query_token_valid(request)


def _client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    trusted = {p.strip() for p in os.environ.get("ADMIN_TRUSTED_PROXIES", "").split(",") if p.strip()}
    if trusted and host in trusted:
        forwarded = request.headers.get("X-Forwarded-For", "")
        first = forwarded.split(",")[0].strip() if forwarded else ""
        if first:
            return first
    return host


def _login_lock_remaining(ip: str) -> int:
    count, lock_until = _LOGIN_FAILURES.get(ip, (0, 0.0))
    remaining = lock_until - time.time()
    if remaining > 0:
        return max(1, int(remaining + 0.999))
    if lock_until and remaining <= 0:
        _LOGIN_FAILURES.pop(ip, None)
    return 0


def _record_login_failure(ip: str) -> None:
    count, _lock_until = _LOGIN_FAILURES.get(ip, (0, 0.0))
    count += 1
    lock_until = time.time() + ADMIN_LOGIN_LOCK_SEC if count >= ADMIN_LOGIN_MAX_FAILURES else 0.0
    _LOGIN_FAILURES[ip] = (count, lock_until)


def verify_admin_token(request: Request, fail_closed: bool = False) -> None:
    """Accepts a valid admin_session cookie, X-Admin-Token header, or ?admin_token= (API token only).
    Fails-open (no-op) if neither ADMIN_PASSWORD nor ADMIN_API_TOKEN is configured, unless
    `fail_closed=True` (PII endpoints), in which case an unconfigured server rejects with 503."""
    if not _is_auth_configured():
        if fail_closed:
            raise HTTPException(status_code=503, detail="ADMIN_API_TOKEN 미설정: 개인정보 API는 토큰 설정 후에만 조회할 수 있습니다.")
        return
    if not _is_request_authenticated(request):
        raise HTTPException(status_code=401, detail="유효한 관리자 인증 토큰(X-Admin-Token)이 필요합니다.")


def verify_admission_admin_token(request: Request) -> None:
    """Fail-closed auth dependency for all Admission admin API routes."""
    if not _is_auth_configured():
        raise HTTPException(status_code=503, detail="입시 관리자 API 토큰이 설정되지 않았습니다.")
    if not _is_request_authenticated(request):
        raise HTTPException(status_code=401, detail="유효한 관리자 인증 토큰(X-Admin-Token)이 필요합니다.")


def _require_strict_admin_token(request: Request) -> None:
    """Require a configured credential carried by a session cookie or the X-Admin-Token header.

    The legacy ``verify_admin_token`` intentionally remains backward-compatible
    for existing routes.  Kids catalogue administration is newer and must fail
    closed when the server has no configured credential (no query-string token).
    """
    if not _is_auth_configured():
        raise HTTPException(status_code=503, detail="관리자 API 토큰이 설정되지 않았습니다.")
    if not (_has_valid_session(request) or _header_token_valid(request)):
        raise HTTPException(status_code=401, detail="유효한 X-Admin-Token 헤더가 필요합니다.")


class AdminLoginRequest(BaseModel):
    password: str = ""
    remember: bool = True


# =========================================================================
# Request Schemas (Legacy + Travel + Multi-Bot Platform v2.0)
# =========================================================================


class DispatchRequest(BaseModel):
    topic: str = "FINANCE"
    kind: str = "morning"  # morning, closing, urgent
    is_forced: bool = False
    force_reason: str | None = None


class RecipientRequest(BaseModel):
    chat_id: str
    name: str
    channel: str = "TELEGRAM"
    group_tag: str = "GENERAL"
    subscribed_topics: str = "FINANCE"


class ScheduleConfigRequest(BaseModel):
    """Client schedule payload. No command / cron-expression fields are accepted (extra=forbid)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    times_kst: list[str]
    days_mode: str = "DAILY"
    weekdays: list[int] = []
    confirm_migration: bool = False


class SchedulePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    enabled: bool = True
    times_kst: list[str]
    days_mode: str = "DAILY"
    weekdays: list[int] = []
    count: int = 3


class RecipientNameUpdateRequest(BaseModel):
    name: str


class TravelDispatchRequest(BaseModel):
    dry_run: bool = False
    dest_code: str | None = None
    max_budget: int | None = None
    recipients: list[str] | None = None
    live_naver: bool = False


class AdmissionEventCreateRequest(BaseModel):
    title: str
    organizer: str
    target_grade: str = "MIDDLE"
    target_region: str = "ALL"
    is_online_live: bool = False
    event_type: str = "TICKETING_ALERT"
    category: str = "BRIEFING"
    event_date_str: str
    booking_url: str | None = None
    is_first_come: bool = False
    summary_3lines: list[str] = []
    so_what: str = ""
    action_todos: list[str] = []


class AdmissionDispatchRequest(BaseModel):
    event_id: str | None = None
    target_grade: str = "MIDDLE"
    target_region: str = "ALL"
    dry_run: bool = False
    silent: bool | None = None
    confirm_live: bool = False


class ThresholdRequest(BaseModel):
    thresholds: dict


class BotUpsertRequest(BaseModel):
    bot_id: str
    name: str
    bot_type: str = "INFO"  # 'MENU' | 'INFO'
    telegram_username: str = ""
    token: str | None = None
    clear_token: bool = False
    category: str = "일반"
    icon_emoji: str = "🤖"
    description: str = ""
    topic_code: str = "GENERAL"
    is_active: bool = True
    sort_order: int = 10


class PlatformUserCreateRequest(BaseModel):
    telegram_user_id: str
    full_name: str
    username: str = ""
    tier: str = "WHITE"
    tier_expires_at: str | None = None
    status: str = "ACTIVE"
    memo: str = ""


class PlatformUserUpdateRequest(BaseModel):
    full_name: str | None = None
    username: str | None = None
    status: str | None = None
    memo: str | None = None


class UserBotDispatchRequest(BaseModel):
    bot_id: str


class PlatformTierUpdateRequest(BaseModel):
    tier: str
    tier_expires_at: str | None = None
    downgrade_mode: str = "GRACE"  # 'GRACE' | 'KEEP_RECENT' | 'KEEP_SELECTED' | 'CANCEL_ALL'
    keep_bot_ids: list[str] | None = None
    memo: str | None = None


class UpgradeRequestRejectPayload(BaseModel):
    reason: str = "운영 정책 기준 미달"


class SubscriptionActionRequest(BaseModel):
    telegram_user_id: str
    bot_id: str
    bypass_quota: bool = False


class SubscriptionSwapRequest(BaseModel):
    telegram_user_id: str
    cancel_bot_id: str
    new_bot_id: str


class SimulateInteractionRequest(BaseModel):
    bot_id: str
    telegram_user_id: str
    full_name: str = ""
    username: str = ""
    text: str | None = None
    callback_data: str | None = None


class BotBroadcastRequest(BaseModel):
    bot_id: str
    message_html: str


class BriefingPreviewRequest(BaseModel):
    preset: str | None = None


class BriefingTestDispatchRequest(BaseModel):
    content_html: str
    inline_keyboard: list[list[dict[str, str]]] | None = None
    target_chat_id: str | None = None


class BriefingSubscriberDispatchRequest(BaseModel):
    content_html: str
    inline_keyboard: list[list[dict[str, str]]] | None = None
    target_tiers: list[str] | None = None
    target_chat_ids: list[str] | None = None
    async_mode: bool = False
    source_job_id: str | None = None
    include_unknown: bool = False


class TargetPreviewRequest(BaseModel):
    target_tiers: list[str] | None = None
    target_chat_ids: list[str] | None = None
    source_job_id: str | None = None
    include_unknown: bool = False


class HandleBlockedUsersRequest(BaseModel):
    chat_ids: list[str]
    action: str
    bot_id: str | None = None


def fetch_telegram_profile_name(token: str, chat_id: str) -> str:
    if not token or not chat_id:
        return f"수신자_{str(chat_id)[-4:]}" if chat_id else "수신자"
    url = f"https://api.telegram.org/bot{token}/getChat?chat_id={chat_id}"
    req = urllib.request.Request(url, headers={"User-Agent": "MarketBriefAdmin"})
    try:
        with urllib.request.urlopen(req, timeout=5) as res:
            data = json.loads(res.read().decode())
            r = data.get("result", {})
            first = r.get("first_name", "")
            last = r.get("last_name", "")
            title = (r.get("title") or "").strip()
            username = r.get("username", "")
            if title:
                return title
            name, _ = resolve_telegram_display_name(first, last, username, chat_id)
            return name
    except Exception:
        return f"수신자_{str(chat_id)[-4:]}"


def create_admin_app(
    db_path: str = "alerts.sqlite3",
    env_path: Path | None = None,
    enable_bot_workers: bool = False,
    crontab_driver: Any | None = None,
) -> FastAPI:
    env_file = env_path or (ROOT / ".env")
    # [DR] Fail-closed scheduler ownership: invalid DR_SCHEDULER_MODE raises before anything starts.
    scheduler_mode = resolve_scheduler_mode()
    run_internal_scheduler = enable_bot_workers and scheduler_mode == SCHEDULER_MODE_INTERNAL
    db_path = resolve_dr_data_path(db_path)  # [DR] bare default -> DR_DATA_DIR (unchanged when unset)
    db = MarketBriefDatabase(db_path=db_path, env_path=env_file)
    if crontab_driver is None:
        # [VERIFY-02] Real OS crontab only on the Linux service host, never under pytest / Windows dev.
        if sys.platform.startswith("linux") and "pytest" not in sys.modules and shutil.which("crontab"):
            crontab_driver = LinuxCrontabDriver(ROOT)
        else:
            crontab_driver = UnavailableCrontabDriver()
    schedule_app_dir = getattr(crontab_driver, "app_dir", None) or ROOT.as_posix()
    schedule_manager = ScheduleManager(db, crontab_driver, app_dir=schedule_app_dir)
    sub_engine = SubscriptionEngine(db)
    router = MultiBotInteractionRouter(sub_engine)
    bot_manager = DynamicBotManager(sub_engine, router)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_bot_workers:
            await bot_manager.start()
            if run_internal_scheduler and briefing_scheduler is not None:
                await briefing_scheduler.start()
            else:
                print(f"⏸️ [DR_SCHEDULER_MODE={scheduler_mode}] 내부 브리핑 스케줄러를 시작하지 않습니다.")
            if OpsWatchdogRunner.is_enabled():
                await ops_watchdog_runner.start()
        try:
            yield
        finally:
            if enable_bot_workers:
                await ops_watchdog_runner.stop()
                if briefing_scheduler is not None:
                    await briefing_scheduler.stop()
                await bot_manager.stop()

    app = FastAPI(title="Multi-Bot Subscription & Market Brief Admin Console", version="2.0.0", lifespan=lifespan)

    @app.middleware("http")
    async def admin_api_auth_guard(request: Request, call_next):
        # Registered before CORSMiddleware so CORS wraps (and decorates) 401 responses too.
        path = request.url.path
        if (
            request.method != "OPTIONS"
            and path.startswith("/api/")
            and path not in ADMIN_PUBLIC_API_PATHS
            and _is_auth_configured()
            and not _is_request_authenticated(request)
        ):
            return JSONResponse(status_code=401, content={"detail": "관리자 로그인이 필요합니다."})
        return await call_next(request)

    configured_origins = [o.strip() for o in os.environ.get("ADMIN_ALLOWED_ORIGINS", "").split(",") if o.strip()]
    if configured_origins:
        cors_origins = configured_origins
    elif _is_auth_configured():
        cors_origins = list(_DEFAULT_AUTH_ORIGINS)
    else:
        cors_origins = ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    reports_dir = resolve_reports_dir(ROOT)  # [DR] REPORTS_DIR > DR_DATA_DIR/reports > ROOT/reports
    reports_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/reports", StaticFiles(directory=str(reports_dir)), name="reports")

    static_dir = ROOT / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.state.db = db
    app.state.engine = sub_engine
    app.state.sub_engine = sub_engine
    app.state.router = router
    app.state.bot_manager = bot_manager
    app.state.schedule_manager = schedule_manager
    # Kids Compass has its own SQLite SSOT. Keep this on app.state so tests and
    # embedders can inject an isolated file without rebuilding the app.
    kids_db_path = resolve_kids_db_path(db_path)
    app.state.kids_db_path = kids_db_path

    adm_db = AdmissionDatabase(db_path=db_path) if _HAS_ADMISSION_MODULE else None
    adm_curator = AICurator() if _HAS_ADMISSION_MODULE else None
    if adm_db:
        app.state.adm_db = adm_db

    def get_bot_token() -> str:
        brief_bot = sub_engine.get_bot("brief_bot")
        if brief_bot and brief_bot.token and brief_bot.token.strip():
            return brief_bot.token.strip()
        token = ("" if env_path else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        if not token and env_file.exists():
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                if line.startswith("TELEGRAM_BOT_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip('"').strip("'")
        return token

    def get_report_base_url() -> str:
        configured = os.environ.get("REPORT_BASE_URL", "").strip()
        if not configured and env_file.exists():
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                if line.startswith("REPORT_BASE_URL="):
                    configured = line.split("=", 1)[1].strip().strip('"').strip("'")
        return configured or "http://161.33.196.211:8002"

    # [DR] external/disabled: the internal daemon is never created, so it can never start or send.
    briefing_scheduler: InternalBriefingScheduler | None = None
    if scheduler_mode == SCHEDULER_MODE_INTERNAL:
        briefing_scheduler = InternalBriefingScheduler(
            db=db,
            sub_engine=sub_engine,
            root_dir=ROOT,
            get_bot_token=get_bot_token,
            get_report_base_url=get_report_base_url,
        )
    app.state.briefing_scheduler = briefing_scheduler
    app.state.scheduler_mode = scheduler_mode

    def _scheduler_status() -> dict[str, Any]:
        if run_internal_scheduler and briefing_scheduler is not None:
            return briefing_scheduler.get_status()
        return {"is_running": False, "scheduler_mode": scheduler_mode}

    if briefing_scheduler is not None:
        scheduler_calendar = briefing_scheduler.calendar
    else:
        from market_brief.calendar_manager import MarketCalendar

        scheduler_calendar = MarketCalendar()

    def get_watchdog_bot_token() -> str:
        """Admin alert token: TELEGRAM_BOT_TOKEN -> DB menu_bot -> DB brief_bot (single admin chat only)."""
        token = ("" if env_path else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        if token:
            return token
        for bid in ("menu_bot", "brief_bot"):
            bot = sub_engine.get_bot(bid)
            if bot and bot.token and bot.token.strip():
                return bot.token.strip()
        return ""

    ops_watchdog = OpsWatchdog(
        db,
        notifier=AdminTelegramNotifier(get_watchdog_bot_token),
        calendar=scheduler_calendar,
        scheduler_status_provider=(briefing_scheduler.get_status if run_internal_scheduler and briefing_scheduler else None),
        worker_status_provider=(bot_manager.get_worker_statuses if enable_bot_workers else None),
    )
    ops_watchdog_runner = OpsWatchdogRunner(ops_watchdog)
    app.state.ops_watchdog = ops_watchdog
    app.state.ops_watchdog_runner = ops_watchdog_runner

    def get_github_repo() -> str:
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
        if not repo and env_file.exists():
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                if line.startswith("GITHUB_REPOSITORY="):
                    repo = line.split("=", 1)[1].strip().strip('"').strip("'")
        return repo or "kkjhj1/kwDailyMarketReport"

    def get_github_token() -> str:
        token = ("" if env_path else os.environ.get("GITHUB_TOKEN", "")).strip()
        if not token and env_file.exists():
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                if line.startswith("GITHUB_TOKEN="):
                    token = line.split("=", 1)[1].strip().strip('"').strip("'")
        return token

    def get_github_variable(var_name: str) -> tuple[bool, str | None, str]:
        gh_token = get_github_token()
        if not gh_token:
            return False, None, "GITHUB_TOKEN이 설정되지 않았습니다."
        repo = get_github_repo()
        url = f"https://api.github.com/repos/{repo}/actions/variables/{var_name}"
        headers = {
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "MarketBriefAdmin",
        }
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                if res.status == 200:
                    data = json.loads(res.read().decode())
                    return True, str(data.get("value", "")), "조회 성공"
                return False, None, f"상태 코드: {res.status}"
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False, None, "변수 없음(404)"
            err_body = e.read().decode(errors="replace")
            return False, None, f"GitHub API 오류 ({e.code}): {err_body}"
        except Exception as exc:
            return False, None, f"연결 오류: {exc}"

    def sync_github_variable(var_name: str, value: str) -> tuple[bool, str]:
        gh_token = get_github_token()
        if not gh_token:
            return False, "GITHUB_TOKEN이 설정되지 않았습니다."
        repo = get_github_repo()
        headers = {
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "MarketBriefAdmin",
            "Content-Type": "application/json",
        }
        exists, _, _ = get_github_variable(var_name)
        if exists:
            url = f"https://api.github.com/repos/{repo}/actions/variables/{var_name}"
            payload = json.dumps({"name": var_name, "value": value}).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers, method="PATCH")
        else:
            url = f"https://api.github.com/repos/{repo}/actions/variables"
            payload = json.dumps({"name": var_name, "value": value}).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                if res.status in (201, 204):
                    return True, "GitHub 크론 수신자 변수(TELEGRAM_CHAT_ID) 동기화 완료"
                return False, f"GitHub 응답 코드: {res.status}"
        except urllib.error.HTTPError as e:
            err_body = e.read().decode(errors="replace")
            return False, f"GitHub API 오류 ({e.code}): {err_body}"
        except Exception as exc:
            return False, f"연결 오류: {exc}"

    def dispatch_github_workflow(kind: str, recipients: list[str] | None = None) -> tuple[bool, str]:
        gh_token = get_github_token()
        if not gh_token:
            return False, "GITHUB_TOKEN이 설정되지 않았습니다."
        repo = get_github_repo()
        url = f"https://api.github.com/repos/{repo}/actions/workflows/market_briefing_cron.yml/dispatches"
        headers = {
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "MarketBriefAdmin",
            "Content-Type": "application/json",
        }
        recipients_str = ",".join(recipients) if recipients else ""
        payload = json.dumps(
            {
                "ref": "main",
                "inputs": {
                    "mode": kind,
                    "recipients": recipients_str,
                },
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                if res.status in (200, 204):
                    return True, "GitHub Actions 워크플로우 원격 실행 요청 성공 (HTTP 204)"
                return False, f"GitHub 응답 코드: {res.status}"
        except urllib.error.HTTPError as e:
            err_body = e.read().decode(errors="replace")
            return False, f"GitHub API 오류 ({e.code}): {err_body}"
        except Exception as exc:
            return False, f"연결 오류: {exc}"

    # =========================================================================
    # Multi-Bot Platform API Routes (`/api/platform/*`)
    # =========================================================================

    @app.get("/api/platform/overview")
    def get_platform_overview():
        metrics = sub_engine.get_overview_metrics()
        worker_statuses = bot_manager.get_worker_statuses()
        metrics["active_workers"] = [bid for bid, st in worker_statuses.items() if st.get("worker_running")]
        return metrics

    @app.get("/api/platform/tiers")
    def get_platform_tiers():
        return {"tiers": sub_engine.get_tiers()}

    @app.get("/api/platform/bots")
    def list_platform_bots():
        bots = sub_engine.list_bots(include_raw_token=False)
        worker_statuses = bot_manager.get_worker_statuses()
        for b in bots:
            b["worker_running"] = bool(worker_statuses.get(b["bot_id"], {}).get("worker_running"))
            b["visibility"] = (
                "PUBLIC" if is_public_bot_id(b["bot_id"])
                else "WIP" if is_wip_bot_id(b["bot_id"])
                else "CUSTOM"
            )
        return {"bots": bots}

    @app.post("/api/platform/bots")
    async def upsert_platform_bot(req: BotUpsertRequest):
        username = req.telegram_username.strip().lstrip("@")
        if req.token and req.token.strip() and req.token.strip() != "__KEEP__" and not username:
            try:
                me = TelegramBotTransport(req.token.strip()).get_me()
                username = me.get("username") or ""
            except Exception:
                pass

        try:
            saved = sub_engine.upsert_bot(
                bot_id=req.bot_id,
                name=req.name,
                bot_type=req.bot_type,
                telegram_username=username,
                token=req.token,
                clear_token=req.clear_token,
                category=req.category,
                icon_emoji=req.icon_emoji,
                description=req.description,
                topic_code=req.topic_code,
                is_active=req.is_active,
                sort_order=req.sort_order,
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

        await bot_manager.reload_bots()
        return {"success": True, "bot": saved}

    @app.post("/api/platform/bots/{bot_id}/toggle")
    async def toggle_platform_bot(bot_id: str):
        try:
            res = sub_engine.toggle_bot(bot_id)
        except KeyError as err:
            raise HTTPException(status_code=404, detail=str(err))
        await bot_manager.reload_bots()
        return {"success": True, **res}

    @app.post("/api/platform/bots/{bot_id}/test")
    def test_platform_bot(bot_id: str):
        bot = sub_engine.get_bot(bot_id)
        if not bot:
            raise HTTPException(status_code=404, detail="서비스를 찾을 수 없습니다.")
        if not bot.token or not bot.token.strip():
            raise HTTPException(status_code=400, detail="해당 서비스에 등록된 토큰이 없습니다. 먼저 토큰을 입력해 주세요.")
        try:
            me = TelegramBotTransport(bot.token).get_me()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"텔레그램 getMe 실패: {exc}")

        resolved_uname = (me.get("username") or "").strip()
        if resolved_uname and resolved_uname != (bot.telegram_username or "").lstrip("@"):
            sub_engine.upsert_bot(
                bot_id=bot.bot_id,
                name=bot.name,
                bot_type=bot.bot_type,
                telegram_username=resolved_uname,
                token="__KEEP__",
                category=bot.category,
                icon_emoji=bot.icon_emoji,
                description=bot.description,
                topic_code=bot.topic_code,
                is_active=bot.is_active,
                sort_order=bot.sort_order,
            )
        return {"success": True, "bot_profile": me}

    @app.post("/api/platform/bots/sync-all")
    def sync_all_platform_bots(request: Request):
        verify_admin_token(request)
        bots = sub_engine.list_bots(include_raw_token=True)
        total_processed = 0
        details = []
        for b in bots:
            if b["is_active"] and b.get("token") and b["token"].strip():
                try:
                    r = bot_manager.sync_bot_updates_once(b["bot_id"])
                    total_processed += r.get("processed", 0)
                    details.append(r)
                except Exception as exc:
                    details.append({"bot_id": b["bot_id"], "error": str(exc)})
        return {"success": True, "total_processed": total_processed, "details": details}

    @app.post("/api/platform/bots/{bot_id}/sync")
    def sync_single_platform_bot(bot_id: str, request: Request):
        verify_admin_token(request)
        bot = sub_engine.get_bot(bot_id)
        if not bot:
            raise HTTPException(status_code=404, detail="서비스를 찾을 수 없습니다.")
        if not bot.token or not bot.token.strip():
            raise HTTPException(status_code=400, detail="토큰이 등록되지 않은 서비스입니다.")
        try:
            return bot_manager.sync_bot_updates_once(bot_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"텔레그램 업데이트 동기화 실패: {exc}")

    @app.delete("/api/platform/bots/{bot_id}")
    async def delete_platform_bot(bot_id: str, request: Request):
        verify_admin_token(request)
        try:
            deleted = sub_engine.delete_bot(bot_id)
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))
        await bot_manager.reload_bots()
        return {"success": deleted}

    @app.get("/api/platform/users")
    def list_platform_users(
        request: Request,
        q: str = "",
        tier: str = "",
        status: str = "",
        limit: int | None = None,
        offset: int = 0,
    ):
        verify_admin_token(request)
        tier_counts = sub_engine.get_tier_counts()
        if limit is None:
            users = sub_engine.list_users_with_subscriptions(q=q, tier_filter=tier, status_filter=status)
            return {"users": users, "tier_counts": tier_counts}
        limit_val = max(1, min(int(limit), 200))
        offset_val = max(0, int(offset or 0))
        total = sub_engine.count_users(q=q, tier_filter=tier, status_filter=status)
        users = sub_engine.list_users_with_subscriptions(
            q=q, tier_filter=tier, status_filter=status, limit=limit_val, offset=offset_val
        )
        return {
            "users": users,
            "tier_counts": tier_counts,
            "total": total,
            "limit": limit_val,
            "offset": offset_val,
            "has_more": (offset_val + len(users)) < total,
        }

    @app.post("/api/platform/users")
    def create_platform_user(req: PlatformUserCreateRequest, request: Request):
        verify_admin_token(request)
        try:
            user = sub_engine.upsert_user(
                telegram_user_id=req.telegram_user_id,
                full_name=req.full_name,
                username=req.username,
                tier=req.tier,
                tier_expires_at=req.tier_expires_at,
                status=req.status,
                memo=req.memo,
                actor="ADMIN",
            )
            return {"success": True, "user": user}
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

    @app.put("/api/platform/users/{user_id}")
    def update_platform_user(user_id: str, req: PlatformUserUpdateRequest, request: Request):
        verify_admin_token(request)
        try:
            user = sub_engine.update_user_details(
                telegram_user_id=user_id,
                full_name=req.full_name,
                username=req.username,
                status=req.status,
                memo=req.memo,
            )
            return {"success": True, "user": user}
        except KeyError as err:
            raise HTTPException(status_code=404, detail=str(err))

    @app.put("/api/platform/users/{user_id}/tier")
    def change_platform_user_tier(user_id: str, req: PlatformTierUpdateRequest, request: Request):
        verify_admin_token(request)
        try:
            user = sub_engine.update_user_tier(
                telegram_user_id=user_id,
                new_tier=req.tier,
                tier_expires_at=req.tier_expires_at,
                downgrade_mode=req.downgrade_mode,
                keep_bot_ids=req.keep_bot_ids,
                memo=req.memo,
                actor="ADMIN",
            )
            return {"success": True, "user": user}
        except KeyError as err:
            raise HTTPException(status_code=404, detail=str(err))
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

    @app.delete("/api/platform/users/{user_id}")
    def remove_platform_user(user_id: str, request: Request):
        verify_admin_token(request)
        return {"success": sub_engine.delete_user(user_id)}

    @app.get("/api/platform/users/{user_id}/history")
    def get_platform_user_history(user_id: str, request: Request):
        verify_admin_token(request)
        uid = str(user_id).strip()
        return {
            "user_id": uid,
            "audit_logs": sub_engine.list_audit_logs(user_id=uid, limit=30)["logs"],
            "delivery_history": sub_engine.get_user_delivery_history(chat_id=uid, limit=20),
        }

    @app.get("/api/platform/users/{user_id}/bot-context")
    def get_platform_user_bot_context(user_id: str, request: Request):
        verify_admin_token(request)
        uid = str(user_id).strip()
        return {"user_id": uid, **db.get_user_bot_context(uid)}

    @app.get("/api/platform/audit-logs")
    def list_platform_audit_logs(
        request: Request, user_id: str = "", action: str = "", q: str = "", limit: int = 50, offset: int = 0
    ):
        verify_admin_token(request)
        return sub_engine.list_audit_logs(
            user_id=user_id or None, action=action or None, limit=limit, offset=offset, q=q or None
        )

    @app.post("/api/platform/users/sync-telegram-names")
    def sync_telegram_profile_names(request: Request):
        verify_admin_token(request)
        token = os.getenv("TELEGRAM_BOT_TOKEN") or ""
        if not token:
            brief_bot = sub_engine.get_bot("brief_bot")
            if brief_bot and getattr(brief_bot, "token", None):
                token = brief_bot.token
        if not token:
            raise HTTPException(status_code=400, detail="텔레그램 봇 토큰이 설정되지 않았습니다.")

        users = sub_engine.list_users_with_subscriptions()
        total = len(users)
        updated = 0
        skipped_custom = 0
        unchanged = 0
        failed = 0

        for u in users:
            uid = str(u.get("telegram_user_id") or "").strip()
            if not uid:
                continue
            # Invariant: Never overwrite admin custom names
            if int(u.get("is_name_custom") or 0) == 1:
                skipped_custom += 1
                continue

            try:
                name = fetch_telegram_profile_name(token, uid)
                if name and not is_placeholder_name(name) and name != u.get("full_name"):
                    sub_engine.update_user_details(
                        telegram_user_id=uid,
                        full_name=name,
                        is_name_custom=0,
                        name_source="TELEGRAM",
                    )
                    updated += 1
                elif name and is_placeholder_name(u.get("full_name")) and not is_placeholder_name(name):
                    sub_engine.update_user_details(
                        telegram_user_id=uid,
                        full_name=name,
                        is_name_custom=0,
                        name_source="TELEGRAM",
                    )
                    updated += 1
                else:
                    unchanged += 1
            except Exception:
                failed += 1

        return {
            "success": True,
            "total": total,
            "updated": updated,
            "synced_count": updated,
            "skipped_custom": skipped_custom,
            "unchanged": unchanged,
            "failed": failed,
        }

    @app.post("/api/platform/users/{user_id}/reset-name")
    def reset_platform_user_name(user_id: str, request: Request):
        verify_admin_token(request)
        uid = str(user_id).strip()
        token = os.getenv("TELEGRAM_BOT_TOKEN") or ""
        if not token:
            brief_bot = sub_engine.get_bot("brief_bot")
            if brief_bot and getattr(brief_bot, "token", None):
                token = brief_bot.token
        if not token:
            raise HTTPException(status_code=400, detail="텔레그램 봇 토큰이 설정되지 않았습니다.")

        name = fetch_telegram_profile_name(token, uid)
        user = sub_engine.update_user_details(
            telegram_user_id=uid,
            full_name=name,
            is_name_custom=0,
            name_source="TELEGRAM",
        )
        return {"success": True, "user_id": uid, "name": name, "user": user}

    @app.get("/api/platform/upgrade-requests")
    def list_platform_upgrade_requests(request: Request, status: str | None = None):
        verify_admin_token(request)
        return {"requests": sub_engine.get_upgrade_requests(status=status)}

    @app.post("/api/platform/upgrade-requests/batch-approve")
    def batch_approve_platform_upgrade_requests(request: Request):
        verify_admin_token(request)
        return sub_engine.batch_approve_upgrade_requests(actor="ADMIN")

    @app.post("/api/platform/users/{user_id}/dispatch-bot")
    def dispatch_bot_to_user(user_id: str, req: UserBotDispatchRequest, request: Request):
        verify_admin_token(request)
        uid = str(user_id).strip()
        bot_id = str(req.bot_id).strip()

        profile = sub_engine.get_user_profile(uid)
        if not profile:
            raise HTTPException(status_code=404, detail="유저를 찾을 수 없습니다.")
        if profile.get("status") == "BLOCKED":
            raise HTTPException(status_code=400, detail="차단된 유저에게는 발송할 수 없습니다.")

        active_subs = [s["bot_id"] for s in profile.get("active_subscriptions", [])]
        if bot_id not in active_subs:
            raise HTTPException(status_code=400, detail=f"유저가 [{bot_id}] 서비스를 구독하고 있지 않습니다.")

        now_mono = time.monotonic()
        last_ts = _dispatch_last_sent.get((uid, bot_id), 0.0)
        if _DISPATCH_COOLDOWN_SEC > 0 and last_ts > 0 and (now_mono - last_ts) < _DISPATCH_COOLDOWN_SEC:
            remain = max(1, int(_DISPATCH_COOLDOWN_SEC - (now_mono - last_ts) + 0.99))
            raise HTTPException(
                status_code=429,
                detail=f"연속 발송 쿨다운 중입니다 ({remain}초 후 다시 시도해주세요).",
            )

        try:
            briefing = generate_bot_briefing(bot_id, db=sub_engine)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"브리핑 생성 실패: {exc}")

        res = send_bot_test_message(
            bot_id=bot_id,
            content_html=briefing["content_html"],
            inline_keyboard=briefing.get("inline_keyboard"),
            target_chat_id=uid,
            db=sub_engine,
        )
        if not res.get("success"):
            raise HTTPException(status_code=502, detail=res.get("error", "텔레그램 발송 실패"))

        _dispatch_last_sent[(uid, bot_id)] = time.monotonic()
        sub_engine.log_audit(
            user_id=uid,
            bot_id=bot_id,
            action="INDIVIDUAL_DISPATCH",
            actor="ADMIN",
            detail={"bot_id": bot_id, "message_id": res.get("message_id")},
        )

        return {
            "success": True,
            "user_id": uid,
            "bot_id": bot_id,
            "delivery": res,
        }

    @app.post("/api/platform/upgrade-requests/{request_id}/approve")
    def approve_platform_upgrade_request(request_id: int, request: Request):
        verify_admin_token(request)
        try:
            return sub_engine.approve_upgrade_request(request_id, actor="ADMIN")
        except KeyError as err:
            raise HTTPException(status_code=404, detail=str(err))
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

    @app.post("/api/platform/upgrade-requests/{request_id}/reject")
    def reject_platform_upgrade_request(request_id: int, request: Request, payload: UpgradeRequestRejectPayload | None = None):
        verify_admin_token(request)
        try:
            reason = payload.reason if payload else "운영 정책 기준 미달"
            return sub_engine.reject_upgrade_request(request_id, actor="ADMIN", reason=reason)
        except KeyError as err:
            raise HTTPException(status_code=404, detail=str(err))
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

    @app.post("/api/platform/subscriptions/subscribe")
    def platform_subscribe(req: SubscriptionActionRequest, request: Request):
        verify_admin_token(request)
        return sub_engine.attempt_subscribe(
            telegram_user_id=req.telegram_user_id,
            bot_id=req.bot_id,
            actor="ADMIN",
            bypass_quota=req.bypass_quota,
        )

    @app.post("/api/platform/subscriptions/unsubscribe")
    def platform_unsubscribe(req: SubscriptionActionRequest, request: Request):
        verify_admin_token(request)
        return sub_engine.unsubscribe_bot(
            telegram_user_id=req.telegram_user_id,
            bot_id=req.bot_id,
            actor="ADMIN",
            reason="ADMIN_UNSUBSCRIBE",
        )

    @app.post("/api/platform/subscriptions/swap")
    def platform_swap(req: SubscriptionSwapRequest, request: Request):
        verify_admin_token(request)
        try:
            return sub_engine.atomic_swap_subscription(
                telegram_user_id=req.telegram_user_id,
                cancel_bot_id=req.cancel_bot_id,
                new_bot_id=req.new_bot_id,
                actor="ADMIN",
            )
        except ValueError as err:
            raise HTTPException(status_code=400, detail=str(err))

    @app.get("/api/platform/matrix")
    def get_platform_matrix():
        return sub_engine.get_subscription_matrix()

    @app.post("/api/platform/simulate")
    def simulate_platform_bot_interaction(req: SimulateInteractionRequest):
        return router.handle_interaction(
            bot_id=req.bot_id,
            telegram_user_id=req.telegram_user_id,
            full_name=req.full_name,
            username=req.username,
            text=req.text,
            callback_data=req.callback_data,
        )

    @app.post("/api/platform/broadcast")
    def broadcast_to_bot_subscribers(req: BotBroadcastRequest):
        bot = sub_engine.get_bot(req.bot_id)
        if not bot:
            raise HTTPException(status_code=404, detail="서비스를 찾을 수 없습니다.")
        if not bot.token or not bot.token.strip():
            raise HTTPException(status_code=400, detail=f"[{bot.name}]에 텔레그램 토큰이 등록되어 있지 않습니다.")

        subscribers = sub_engine.get_bot_active_recipients(req.bot_id)
        if not subscribers:
            raise HTTPException(status_code=400, detail=f"[{bot.name}]을 현재 구독 중인 활성 유저가 없습니다.")

        from market_brief.briefing_service import (
            finish_manual_broadcast_job,
            open_manual_broadcast_job,
            record_manual_broadcast_result,
        )

        transport = TelegramBotTransport(bot.token)
        limiter = TelegramRateLimiter(max_global_rate=25.0, min_chat_interval=1.0)
        sent = 0
        failed = 0
        errors = []
        job_id = open_manual_broadcast_job(
            sub_engine, req.bot_id, [r.chat_id for r in subscribers], topic=bot.topic_code or req.bot_id
        )

        for r in subscribers:
            limiter.wait_before_send(r.chat_id)
            try:
                transport.send_html(r.chat_id, req.message_html)
                sent += 1
                record_manual_broadcast_result(sub_engine, job_id, r.chat_id, "SENT")
            except Exception as exc:
                failed += 1
                err_str = str(exc)
                errors.append({"chat_id": r.chat_id, "error": err_str})
                record_manual_broadcast_result(sub_engine, job_id, r.chat_id, "FAILED", error_detail=err_str)
                if "403" in err_str and "blocked" in err_str.lower():
                    sub_engine.unsubscribe_bot(r.chat_id, req.bot_id, actor="SYSTEM", reason="USER_BLOCKED_BOT")

        finish_manual_broadcast_job(sub_engine, job_id, total=len(subscribers), success=sent, fail=failed)

        return {
            "success": True,
            "job_id": job_id,
            "bot_id": req.bot_id,
            "total": len(subscribers),
            "sent": sent,
            "failed": failed,
            "errors": errors[:10],
        }

    # =========================================================================
    # Real-Time Domain Briefing Center Routes (Engine Integration)
    # =========================================================================

    @app.get("/api/platform/bots/{bot_id}/presets")
    def get_platform_bot_presets(bot_id: str):
        from market_brief.briefing_service import get_bot_presets
        return {"bot_id": bot_id, "presets": get_bot_presets(bot_id)}

    @app.post("/api/platform/bots/{bot_id}/preview")
    def preview_platform_bot_briefing(bot_id: str, req: BriefingPreviewRequest):
        from market_brief.briefing_service import generate_bot_briefing
        return generate_bot_briefing(bot_id=bot_id, preset=req.preset, db=sub_engine)

    @app.post("/api/platform/bots/{bot_id}/dispatch-test")
    def dispatch_test_briefing(bot_id: str, req: BriefingTestDispatchRequest):
        from market_brief.briefing_service import send_bot_test_message
        res = send_bot_test_message(
            bot_id=bot_id,
            content_html=req.content_html,
            inline_keyboard=req.inline_keyboard,
            target_chat_id=req.target_chat_id,
            db=sub_engine,
        )
        if not res.get("success"):
            raise HTTPException(status_code=400, detail=res.get("error", "테스트 발송 실패"))
        return res

    @app.post("/api/platform/bots/{bot_id}/target-preview")
    def preview_broadcast_targets(bot_id: str, req: TargetPreviewRequest, request: Request):
        verify_admin_token(request)
        from market_brief.briefing_service import resolve_broadcast_targets
        res = resolve_broadcast_targets(
            sub_engine,
            bot_id,
            target_tiers=req.target_tiers,
            target_chat_ids=req.target_chat_ids,
            source_job_id=req.source_job_id,
            include_unknown=req.include_unknown,
        )
        return {"bot_id": bot_id, "total_targets": res["total_targets"], "tier_counts": res["tier_counts"]}

    @app.post("/api/platform/bots/{bot_id}/dispatch-subscribers")
    def dispatch_subscribers_briefing(bot_id: str, req: BriefingSubscriberDispatchRequest):
        from market_brief.briefing_service import send_bot_broadcast_message
        res = send_bot_broadcast_message(
            bot_id=bot_id,
            content_html=req.content_html,
            inline_keyboard=req.inline_keyboard,
            db=sub_engine,
            target_tiers=req.target_tiers,
            target_chat_ids=req.target_chat_ids,
            async_mode=req.async_mode,
            source_job_id=(req.source_job_id or "").strip() or None,
            include_unknown=req.include_unknown,
        )
        if res.get("conflict"):
            raise HTTPException(status_code=409, detail=res.get("error", "이미 진행 중인 발송이 있습니다."))
        if not res.get("success"):
            raise HTTPException(status_code=400, detail=res.get("error", "구독자 발송 실패"))
        return res

    _BLOCKED_ACTIONS = ("BLOCK_USER", "UNSUBSCRIBE_BOT")

    @app.post("/api/platform/users/handle-blocked")
    def handle_blocked_users(req: HandleBlockedUsersRequest, request: Request):
        verify_admin_token(request)
        action = (req.action or "").strip().upper()
        if action not in _BLOCKED_ACTIONS:
            raise HTTPException(status_code=400, detail=f"action은 {', '.join(_BLOCKED_ACTIONS)} 중 하나여야 합니다.")
        bot_id = (req.bot_id or "").strip()
        if action == "UNSUBSCRIBE_BOT" and not bot_id:
            raise HTTPException(status_code=400, detail="UNSUBSCRIBE_BOT 작업에는 bot_id가 필요합니다.")
        chat_ids: list[str] = []
        for c in req.chat_ids or []:
            cid = str(c).strip()
            if cid and cid not in chat_ids:
                chat_ids.append(cid)
        if not chat_ids:
            raise HTTPException(status_code=400, detail="처리할 chat_id가 없습니다.")
        if len(chat_ids) > 500:
            raise HTTPException(status_code=400, detail="한 번에 최대 500명까지 처리할 수 있습니다.")
        results = []
        ok = 0
        for cid in chat_ids:
            try:
                if action == "BLOCK_USER":
                    r = sub_engine.block_user(cid, actor="ADMIN", reason="BOT_BLOCKED")
                else:
                    r = sub_engine.unsubscribe_bot(cid, bot_id, actor="ADMIN", reason="BOT_BLOCKED")
                success = bool(r.get("success"))
                results.append({"chat_id": cid, "success": success, "code": r.get("code")})
            except KeyError:
                success = False
                results.append({"chat_id": cid, "success": False, "code": "USER_NOT_FOUND"})
            except Exception as exc:
                success = False
                results.append({"chat_id": cid, "success": False, "code": "ERROR", "error": str(exc)[:200]})
            ok += 1 if success else 0
        return {
            "success": ok > 0,
            "action": action,
            "bot_id": bot_id or None,
            "processed": len(chat_ids),
            "succeeded": ok,
            "failed": len(chat_ids) - ok,
            "results": results,
        }

    @app.get("/api/platform/delivery-monitor")
    def get_delivery_monitor(request: Request, hours: int = 24, limit: int = 30):
        verify_admin_token(request)
        return db.get_delivery_monitor_summary(hours=hours, failure_limit=limit)

    # =========================================================================
    # Legacy Zero-Breaking API Routes (100% Backward Compatible)
    # =========================================================================

    @app.get("/api/status")
    def get_system_status():
        now_kst = datetime.now(KST)
        today_str = now_kst.date().isoformat()
        token = get_bot_token()

        bot_info = None
        bot_online = False
        if token:
            try:
                tg = TelegramChannel(token)
                bot_info = tg.get_me()
                bot_online = True
            except Exception:
                bot_online = False

        morning_sent = db.is_regular_briefing_sent("morning", now_kst.date())
        closing_sent = db.is_regular_briefing_sent("closing", now_kst.date())
        active_recipients = db.get_active_recipients("FINANCE")
        watch_stats = db.get_custom_watch_stats_24h()

        return {
            "current_time_kst": now_kst.strftime("%Y-%m-%d %H:%M:%S"),
            "today": today_str,
            "bot_online": bot_online,
            "bot_username": bot_info.get("username") if bot_info else None,
            "morning_status": "COMPLETED" if morning_sent else "NOT_SENT",
            "closing_status": "COMPLETED" if closing_sent else "NOT_SENT",
            "active_recipients_count": len(active_recipients),
            "report_base_url": get_report_base_url(),
            "github_connected": bool(get_github_token()),
            "briefing_scheduler": _scheduler_status() if enable_bot_workers else {"is_running": False},
            "active_market_watches_count": watch_stats["active_market_watches_count"],
            "recent_market_watch_deliveries_24h": watch_stats["recent_market_watch_deliveries_24h"],
        }

    @app.get("/api/recipients")
    def list_recipients():
        return [r.to_dict() for r in db.get_all_recipients()]

    @app.post("/api/recipients")
    def save_recipient(req: RecipientRequest):
        token = get_bot_token()
        name = req.name.strip()
        if not name or name.startswith("수신자_"):
            name = fetch_telegram_profile_name(token, req.chat_id)
        success = db.add_recipient(
            chat_id=req.chat_id,
            name=name,
            channel=req.channel,
            group_tag=req.group_tag,
            subscribed_topics=req.subscribed_topics,
        )
        return {"success": success, "name": name}

    @app.post("/api/recipients/{chat_id}/name")
    @app.put("/api/recipients/{chat_id}/name")
    def update_recipient_name(chat_id: str, req: RecipientNameUpdateRequest):
        new_name = req.name.strip()
        if not new_name:
            raise HTTPException(status_code=400, detail="이름을 공백으로 설정할 수 없습니다.")
        success = db.update_recipient_name(chat_id, new_name)
        if not success:
            raise HTTPException(status_code=404, detail="수신자를 찾을 수 없습니다.")
        return {"success": True, "chat_id": chat_id, "name": new_name}

    @app.post("/api/recipients/{chat_id}/reset-name")
    def reset_recipient_name_from_bot(chat_id: str):
        token = get_bot_token()
        bot_name = fetch_telegram_profile_name(token, chat_id)
        db.update_recipient_name(chat_id, bot_name)
        return {"success": True, "chat_id": chat_id, "name": bot_name}

    @app.post("/api/recipients/{chat_id}/toggle")
    def toggle_recipient(chat_id: str):
        recipients = [r for r in db.get_all_recipients() if r.chat_id == chat_id]
        if not recipients:
            raise HTTPException(status_code=404, detail="수신자를 찾을 수 없습니다.")
        r = recipients[0]
        if r.is_active:
            db.deactivate_recipient(chat_id, reason="ADMIN_TOGGLE_OFF")
        else:
            db.add_recipient(chat_id, r.name, r.channel, r.group_tag, r.subscribed_topics)
        return {"success": True, "chat_id": chat_id, "is_active": not r.is_active}

    @app.delete("/api/recipients/{chat_id}")
    def remove_recipient(chat_id: str):
        success = db.delete_recipient(chat_id)
        return {"success": success}

    @app.post("/api/recipients/discover")
    def discover_telegram_users():
        token = get_bot_token()
        if not token:
            raise HTTPException(status_code=400, detail="TELEGRAM_BOT_TOKEN이 설정되지 않았습니다.")
        tg = TelegramChannel(token)
        discovered = tg.discover_chat_ids()
        existing = {r.chat_id: r for r in db.get_all_recipients()}
        results = []
        for d in discovered:
            cid = d["chat_id"]
            bot_profile_name = fetch_telegram_profile_name(token, cid)
            name_to_use = bot_profile_name or d.get("title") or f"수신자_{cid[-4:]}"
            if cid not in existing:
                db.add_recipient(cid, name=name_to_use)
            results.append(
                {
                    **d,
                    "title": name_to_use,
                    "is_registered": cid in existing,
                }
            )
        return {"candidates": results}

    @app.post("/api/recipients/sync-updates")
    def sync_updates():
        token = get_bot_token()
        res = sync_telegram_updates(token, db)
        return res

    @app.get("/api/recipients/github-sync-status")
    def get_github_sync_status():
        gh_token = get_github_token()
        if not gh_token:
            return {
                "github_connected": False,
                "is_synced": False,
                "message": "GITHUB_TOKEN이 설정되지 않아 깃허브 크론 상태를 확인할 수 없습니다.",
                "local_count": 0,
                "github_count": 0,
                "local_chat_ids": [],
                "github_chat_ids": [],
            }

        active_recipients = db.get_active_recipients("FINANCE")
        local_ids = sorted([r.chat_id for r in active_recipients])

        exists, gh_val, _ = get_github_variable("TELEGRAM_CHAT_ID")
        if not exists:
            return {
                "github_connected": True,
                "is_synced": False,
                "message": "GitHub에 TELEGRAM_CHAT_ID 변수가 아직 생성되지 않았습니다 (미동기화 상태).",
                "local_count": len(local_ids),
                "github_count": 0,
                "local_chat_ids": local_ids,
                "github_chat_ids": [],
            }

        gh_ids = sorted([x.strip() for x in (gh_val or "").split(",") if x.strip()])
        is_synced = local_ids == gh_ids

        return {
            "github_connected": True,
            "is_synced": is_synced,
            "message": "GitHub 크론 수신자 목록과 100% 일치합니다."
            if is_synced
            else "관리자 설정과 GitHub 크론 수신자 목록이 불일치합니다. [동기화] 버튼을 눌러주세요.",
            "local_count": len(local_ids),
            "github_count": len(gh_ids),
            "local_chat_ids": local_ids,
            "github_chat_ids": gh_ids,
        }

    @app.post("/api/recipients/sync-github")
    def sync_recipients_to_github():
        gh_token = get_github_token()
        if not gh_token:
            raise HTTPException(status_code=400, detail="GITHUB_TOKEN이 설정되지 않았습니다.")

        active_recipients = db.get_active_recipients("FINANCE")
        local_ids = [r.chat_id for r in active_recipients]
        if not local_ids:
            raise HTTPException(status_code=400, detail="활성화된 수신자가 0명입니다. 최소 1명 이상 활성화해야 합니다.")

        value_str = ",".join(local_ids)
        ok, msg = sync_github_variable("TELEGRAM_CHAT_ID", value_str)
        if not ok:
            raise HTTPException(status_code=502, detail=f"GitHub 동기화 실패: {msg}")

        names_summary = ", ".join([f"{r.name}({r.chat_id})" for r in active_recipients])
        return {
            "success": True,
            "message": f"✅ GitHub 크론 수신자(TELEGRAM_CHAT_ID) 동기화 완료! 총 {len(local_ids)}명 ({names_summary})",
            "synced_chat_ids": local_ids,
        }

    @app.get("/api/recipients/github-sync-status-all")
    def get_github_sync_status_all():
        gh_token = get_github_token()
        if not gh_token:
            return {"github_connected": False, "message": "GITHUB_TOKEN 미설정"}

        def _check_bot(var_name: str, local_ids: list[str]) -> dict:
            exists, gh_val, _ = get_github_variable(var_name)
            gh_ids = sorted([x.strip() for x in (gh_val or "").split(",") if x.strip()])
            return {
                "var_name": var_name,
                "exists": exists,
                "local_count": len(local_ids),
                "github_count": len(gh_ids),
                "is_synced": sorted(local_ids) == gh_ids,
            }

        finance_ids = [r.chat_id for r in db.get_active_recipients("FINANCE")]
        travel_ids = [r.chat_id for r in db.get_active_recipients("TRAVEL")]
        edu_ids = [s.chat_id for s in adm_db.list_subscribers(active_only=True)] if _HAS_ADMISSION_MODULE else []
        silver_ids = [r.chat_id for r in sub_engine.get_bot_active_recipients("silver_bot")]
        kids_ids = [r.chat_id for r in sub_engine.get_bot_active_recipients("kids_bot")]
        yolo_ids = [r.chat_id for r in sub_engine.get_bot_active_recipients("yolo_bot")]

        bots_status = {
            "finance": _check_bot("TELEGRAM_CHAT_ID", finance_ids),
            "travel": _check_bot("TRAVEL_TELEGRAM_CHAT_ID", travel_ids),
            "admission": _check_bot("EDU_TELEGRAM_CHAT_ID", edu_ids),
            "silver": _check_bot("SILVER_TELEGRAM_CHAT_ID", silver_ids),
            "kids": _check_bot("KIDS_TELEGRAM_CHAT_ID", kids_ids),
            "yolo": _check_bot("YOLO_TELEGRAM_CHAT_ID", yolo_ids),
        }
        all_synced = all(b["is_synced"] for b in bots_status.values())

        return {
            "github_connected": True,
            "all_synced": all_synced,
            "bots": bots_status,
        }

    @app.post("/api/recipients/sync-github-all")
    def sync_all_recipients_to_github():
        gh_token = get_github_token()
        if not gh_token:
            raise HTTPException(status_code=400, detail="GITHUB_TOKEN이 설정되지 않았습니다.")

        results = {}
        # 1. Finance (시황)
        finance_ids = [r.chat_id for r in db.get_active_recipients("FINANCE")]
        if finance_ids:
            ok, msg = sync_github_variable("TELEGRAM_CHAT_ID", ",".join(finance_ids))
            results["finance"] = {"success": ok, "count": len(finance_ids), "message": msg}

        # 2. Travel (여행)
        travel_ids = [r.chat_id for r in db.get_active_recipients("TRAVEL")]
        if travel_ids:
            ok, msg = sync_github_variable("TRAVEL_TELEGRAM_CHAT_ID", ",".join(travel_ids))
            results["travel"] = {"success": ok, "count": len(travel_ids), "message": msg}

        # 3. Admission (입시)
        if _HAS_ADMISSION_MODULE:
            adm_subs = adm_db.list_subscribers(active_only=True)
            edu_ids = [s.chat_id for s in adm_subs]
            if edu_ids:
                ok, msg = sync_github_variable("EDU_TELEGRAM_CHAT_ID", ",".join(edu_ids))
                results["admission"] = {"success": ok, "count": len(edu_ids), "message": msg}

        # 4. Silver Care (실버케어)
        silver_ids = [r.chat_id for r in sub_engine.get_bot_active_recipients("silver_bot")]
        if silver_ids:
            ok, msg = sync_github_variable("SILVER_TELEGRAM_CHAT_ID", ",".join(silver_ids))
            results["silver"] = {"success": ok, "count": len(silver_ids), "message": msg}

        # 5. Kids Compass (키즈)
        kids_ids = [r.chat_id for r in sub_engine.get_bot_active_recipients("kids_bot")]
        if kids_ids:
            ok, msg = sync_github_variable("KIDS_TELEGRAM_CHAT_ID", ",".join(kids_ids))
            results["kids"] = {"success": ok, "count": len(kids_ids), "message": msg}

        # 6. YOLO Bot (여가)
        yolo_ids = [r.chat_id for r in sub_engine.get_bot_active_recipients("yolo_bot")]
        if yolo_ids:
            ok, msg = sync_github_variable("YOLO_TELEGRAM_CHAT_ID", ",".join(yolo_ids))
            results["yolo"] = {"success": ok, "count": len(yolo_ids), "message": msg}

        return {
            "success": True,
            "message": "✅ 6대 전문 정보 서비스(시황·여행·입시·실버·키즈·여가) 전체 수신자 변수 동기화 완료!",
            "details": results,
        }

    @app.get("/api/dispatch/preview")
    def preview_dispatch(kind: str = "morning"):
        now_kst = datetime.now(KST)
        fixture_p = FixtureProvider(str(ROOT / "fixtures/market_snapshot.json"))
        prov = CompositeMarketDataProvider(NaverFinanceProvider(), fixture_p)
        quotes = prov.fetch(DEFAULT_SYMBOLS)

        try:
            news = fetch_naver_market_news(3)
        except Exception:
            news = []

        from market_brief.report_engine import BriefingBuilder
        from market_brief.channels.telegram import format_telegram_html

        builder = BriefingBuilder()
        briefing = builder.build(
            quotes,
            kind=kind,
            as_of_label=f"{now_kst.strftime('%Y-%m-%d %H:%M')} KST",
            report_url=f"{get_report_base_url()}/reports/latest.html",
            news=news,
        )
        msg_text = format_telegram_html(briefing)
        return {
            "kind": kind,
            "headline": briefing.headline,
            "as_of": briefing.as_of,
            "telegram_html": msg_text,
            "quotes_count": len(quotes),
        }

    @app.post("/api/dispatch/send")
    def trigger_dispatch(req: DispatchRequest):
        token = get_bot_token()
        if not token:
            raise HTTPException(status_code=400, detail="텔레그램 봇 토큰이 없습니다.")

        now_kst = datetime.now(KST)
        today_str = now_kst.date().isoformat()
        batch_key = f"{req.topic.upper()}:{today_str}:{req.kind}"

        acquired, reason, job = db.acquire_batch_lease(
            batch_key=batch_key,
            topic=req.topic.upper(),
            kind=req.kind,
            scheduled_date=today_str,
            runner_id="admin_web_console",
            is_forced=req.is_forced,
            force_reason=req.force_reason,
        )

        if not acquired:
            if reason == "ALREADY_COMPLETED":
                raise HTTPException(
                    status_code=409,
                    detail=f"금일({today_str}) {req.kind} 브리핑은 이미 발송이 완료되었습니다. 재발송이 필요한 경우 '강제 재발송'을 체크하고 사유를 입력하세요.",
                )
            raise HTTPException(status_code=423, detail=f"작업 잠금 획득 실패: {reason}")

        gh_token = get_github_token()
        recipients = db.get_active_recipients(topic=req.topic.upper())
        if not recipients:
            db.fail_job(job.job_id, "활성 수신자가 0명입니다.")
            raise HTTPException(status_code=400, detail="해당 토픽을 구독하는 활성 수신자가 없습니다. 관리자 화면에서 최소 1명 이상 활성화하세요.")

        active_chat_ids = [r.chat_id for r in recipients]

        if gh_token:
            ok, msg = dispatch_github_workflow(kind=req.kind, recipients=active_chat_ids)
            if not ok:
                db.fail_job(job.job_id, f"GitHub Actions 트리거 실패: {msg}")
                raise HTTPException(status_code=502, detail=f"GitHub 원격 트리거 실패: {msg}")

            db.snapshot_job_recipients(job.job_id, recipients)
            db.complete_job(
                job.job_id,
                status=JobFinalStatus.SENT,
                total=len(recipients),
                success=len(recipients),
                fail=0,
                unknown=0,
                report_path="reports/latest.html",
            )
            names_summary = ", ".join([f"{r.name}({r.chat_id})" for r in recipients])
            return {
                "success": True,
                "mode": "GITHUB_ACTIONS_REMOTE",
                "job_id": job.job_id,
                "target_recipients": active_chat_ids,
                "message": f"🚀 [선택 발송] 활성 수신자 {len(recipients)}명({names_summary})에게만 {req.kind} 브리핑 배포 & 텔레그램 발송이 시작되었습니다! (비활성자 100% 제외)",
                "actions_url": "https://github.com/kkjhj1/kwDailyMarketReport/actions",
            }

        db.snapshot_job_recipients(job.job_id, recipients)

        fixture_p = FixtureProvider(str(ROOT / "fixtures/market_snapshot.json"))
        prov = CompositeMarketDataProvider(NaverFinanceProvider(), fixture_p)
        quotes = prov.fetch(DEFAULT_SYMBOLS)

        news = []
        try:
            news = fetch_naver_market_news(5)
        except Exception:
            pass

        from market_brief.report_engine import BriefingBuilder
        from market_brief.web_report import HTMLReportRenderer, generate_signed_report_url

        builder = BriefingBuilder()
        report_id = f"briefing_{now_kst.strftime('%Y%m%d_%H%M')}_{req.kind}"
        report_url = generate_signed_report_url(get_report_base_url(), report_id, "market-brief-secret-2026")
        as_of_label = f"{now_kst.strftime('%Y-%m-%d %H:%M')} KST"

        briefing = builder.build(
            quotes,
            kind=req.kind,
            as_of_label=as_of_label,
            report_url=report_url,
            news=news,
        )

        report_dir = reports_dir
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"{report_id}.html"
        renderer = HTMLReportRenderer()
        renderer.render(briefing, quotes, news, output_path=report_path)

        tg = TelegramChannel(token, include_inline_button=True, use_html=True)
        dispatcher = SafeTelegramDispatcher(rate_limiter=TelegramRateLimiter(max_global_rate=25.0, min_chat_interval=1.0))

        success_count = 0
        fail_count = 0
        unknown_count = 0

        for r in recipients:
            status, msg_id, err_detail = dispatcher.send_to_recipient(tg, r, briefing, db=db)
            db.record_recipient_result(job.job_id, r.chat_id, status, provider_msg_id=msg_id, error_detail=err_detail)
            if status == "SENT":
                success_count += 1
            elif status == "UNKNOWN":
                unknown_count += 1
            else:
                fail_count += 1

        final_status = JobFinalStatus.SENT
        if fail_count > 0 or unknown_count > 0:
            final_status = JobFinalStatus.PARTIAL if success_count > 0 else JobFinalStatus.FAILED

        db.complete_job(
            job.job_id,
            status=final_status,
            total=len(recipients),
            success=success_count,
            fail=fail_count,
            unknown=unknown_count,
            report_path=str(report_path.relative_to(ROOT)),
        )

        return {
            "success": True,
            "job_id": job.job_id,
            "status": final_status.value,
            "total": len(recipients),
            "success_count": success_count,
            "fail_count": fail_count,
            "unknown_count": unknown_count,
            "report_path": str(report_path.name),
        }

    @app.get("/api/history")
    def get_history(limit: int = 15, bot_id: str = "", status: str = "", only_failures: bool = False):
        return db.get_recent_jobs(
            limit=limit,
            bot_id=(bot_id or "").strip() or None,
            status=(status or "").strip() or None,
            only_failures=only_failures,
        )

    @app.get("/api/history/{job_id}/details")
    def get_history_details(job_id: str):
        recipients = db.get_job_recipients(job_id)
        return {"job_id": job_id, "recipients": recipients, "job": db.get_job_summary(job_id)}

    # =========================================================================
    # 🎯 Custom Watches & Custom Deliveries (Admin Sync; read-only except admin deactivate)
    # =========================================================================

    _WATCH_BOT_FILTERS = ("all", "brief_bot", "travel_bot")
    _WATCH_BOT_IDS = ("brief_bot", "travel_bot")
    _CUSTOM_DELIVERY_STATUSES = ("SENT", "FAILED", "UNKNOWN", "IN_FLIGHT")

    @app.get("/api/platform/custom-deliveries")
    def list_platform_custom_deliveries(request: Request, bot_id: str = "all", status: str = "", limit: int = 50):
        verify_admin_token(request)
        if bot_id not in _WATCH_BOT_FILTERS:
            raise HTTPException(status_code=400, detail=f"bot_id는 {', '.join(_WATCH_BOT_FILTERS)} 중 하나여야 합니다.")
        status_norm = (status or "").strip().upper()
        if status_norm and status_norm not in _CUSTOM_DELIVERY_STATUSES:
            raise HTTPException(
                status_code=400, detail=f"status는 {', '.join(_CUSTOM_DELIVERY_STATUSES)} 중 하나여야 합니다."
            )
        limit = max(1, min(int(limit), 100))
        items, has_more = db.list_custom_watch_deliveries(bot_id=bot_id, status=status_norm or None, limit=limit)
        return {"items": items, "limit": limit, "has_more": has_more}

    @app.get("/api/platform/watches")
    def list_platform_watches(request: Request, bot_id: str = "all", active_only: bool = True):
        verify_admin_token(request)
        if bot_id not in _WATCH_BOT_FILTERS:
            raise HTTPException(status_code=400, detail=f"bot_id는 {', '.join(_WATCH_BOT_FILTERS)} 중 하나여야 합니다.")
        return db.list_all_watches(bot_id=bot_id, active_only=active_only)

    @app.post("/api/platform/watches/{bot_id}/{watch_id}/deactivate")
    def deactivate_platform_watch(bot_id: str, watch_id: int, request: Request):
        verify_admin_token(request)
        if bot_id not in _WATCH_BOT_IDS:
            raise HTTPException(status_code=400, detail=f"bot_id는 {', '.join(_WATCH_BOT_IDS)} 중 하나여야 합니다.")
        res = db.deactivate_watch_admin(bot_id, watch_id, reason="ADMIN_DISABLED")
        if not res["found"]:
            raise HTTPException(status_code=404, detail="해당 맞춤 감시를 찾을 수 없습니다.")
        if res["deactivated"]:
            sub_engine.log_audit(
                user_id=str(res["owner_id"] or ""),
                bot_id=bot_id,
                action="WATCH_ADMIN_DEACTIVATED",
                actor="ADMIN",
                detail={"watch_id": res["watch_id"], "target": res["target"], "reason": "ADMIN_DISABLED"},
            )
        return {
            "success": True,
            "bot_id": bot_id,
            "watch_id": res["watch_id"],
            "deactivated": res["deactivated"],
            "already_inactive": not res["deactivated"],
        }

    # =========================================================================
    # 🏠 Chungyak bot (sidecar chungyak_brief.sqlite3; read-only, 200 + [] when DB/table absent)
    # =========================================================================

    @app.get("/api/chungyak/notices")
    def list_chungyak_notices_api(request: Request, limit: int = 50):
        verify_admin_token(request)
        limit = max(1, min(int(limit), 200))
        return db.list_chungyak_notices(limit=limit)

    @app.get("/api/chungyak/watches")
    def list_chungyak_watches_api(request: Request, limit: int = 100):
        verify_admin_token(request)
        limit = max(1, min(int(limit), 500))
        return db.list_chungyak_user_profiles(limit=limit)

    @app.get("/api/chungyak/subscribers")
    def list_chungyak_subscribers_api(request: Request, limit: int = 200):
        verify_admin_token(request, fail_closed=True)  # raw chat_id list (PII)
        limit = max(1, min(int(limit), 1000))
        return db.list_chungyak_regular_subs(limit=limit)

    @app.get("/api/chungyak/deliveries")
    def list_chungyak_deliveries_api(request: Request, status: str = "", limit: int = 50):
        verify_admin_token(request)
        status_norm = (status or "").strip().upper()
        allowed = MarketBriefDatabase.CHUNGYAK_DELIVERY_STATUSES
        if status_norm and status_norm not in allowed:
            raise HTTPException(status_code=400, detail=f"status는 {', '.join(allowed)} 중 하나여야 합니다.")
        limit = max(1, min(int(limit), 100))
        items, _has_more = db.list_chungyak_deliveries(status=status_norm or None, limit=limit)
        return items

    # Chungyak V2 (실거래가 + LH): read-only sidecar readers; missing DB / table -> 200 + empty.
    @app.get("/api/chungyak/sources")
    def list_chungyak_sources_api(request: Request, provider: str = "", limit: int = 100):
        verify_admin_token(request)
        prov = (provider or "").strip().upper()
        if prov and prov not in ("APPLYHOME", "LH"):
            raise HTTPException(status_code=400, detail="provider는 APPLYHOME, LH 중 하나여야 합니다.")
        return db.list_chungyak_sources(limit=max(1, min(int(limit), 500)), provider=prov)

    @app.get("/api/chungyak/projects")
    def list_chungyak_projects_api(request: Request, limit: int = 100):
        verify_admin_token(request)
        return db.list_chungyak_projects(limit=max(1, min(int(limit), 500)))

    @app.get("/api/chungyak/address-resolutions")
    def list_chungyak_address_resolutions_api(request: Request, status: str = "", limit: int = 100):
        verify_admin_token(request)
        st = (status or "").strip().upper()
        allowed = ("PENDING", "EXACT", "SIGUNGU_ONLY", "AMBIGUOUS", "UNKNOWN")
        if st and st not in allowed:
            raise HTTPException(status_code=400, detail=f"status는 {', '.join(allowed)} 중 하나여야 합니다.")
        return db.list_chungyak_address_resolutions(limit=max(1, min(int(limit), 500)), status=st)

    @app.get("/api/chungyak/market-summaries")
    def list_chungyak_market_summaries_api(request: Request, limit: int = 100):
        verify_admin_token(request)
        return db.list_chungyak_market_summaries(limit=max(1, min(int(limit), 500)))

    @app.get("/api/chungyak/market-health")
    def get_chungyak_market_health_api(request: Request):
        verify_admin_token(request)
        return db.get_chungyak_market_health()

    # Chungyak 주거 통합 레이더 V1: GET-only read-only sidecar readers (no edit / resend / lease-release API in V1).
    def _watch_filter(value: str, allowed: tuple[str, ...], name: str) -> str:
        norm = (value or "").strip().upper()
        if norm and norm not in allowed:
            raise HTTPException(status_code=400, detail=f"{name}는 {', '.join(allowed)} 중 하나여야 합니다.")
        return norm

    @app.get("/api/chungyak/watch-rules")
    def list_chungyak_watch_rules_api(request: Request, limit: int = 100):
        verify_admin_token(request)
        return db.list_chungyak_watch_rules(limit=max(1, min(int(limit), 500)))

    @app.get("/api/chungyak/watch-observations")
    def list_chungyak_watch_observations_api(request: Request, status: str = "", limit: int = 100):
        verify_admin_token(request)
        st = _watch_filter(status, MarketBriefDatabase.CHUNGYAK_WATCH_OBS_STATUSES, "status")
        return db.list_chungyak_watch_observations(limit=max(1, min(int(limit), 500)), status=st)

    @app.get("/api/chungyak/watch-events")
    def list_chungyak_watch_events_api(request: Request, state: str = "", limit: int = 100):
        verify_admin_token(request)
        st = _watch_filter(state, MarketBriefDatabase.CHUNGYAK_WATCH_EVENT_STATES, "state")
        return db.list_chungyak_watch_events(limit=max(1, min(int(limit), 500)), state=st)

    @app.get("/api/chungyak/watch-deliveries")
    def list_chungyak_watch_deliveries_api(request: Request, status: str = "", limit: int = 100):
        verify_admin_token(request)
        st = _watch_filter(status, MarketBriefDatabase.CHUNGYAK_WATCH_DELIVERY_STATUSES, "status")
        return db.list_chungyak_watch_deliveries(limit=max(1, min(int(limit), 500)), status=st)

    @app.get("/api/chungyak/watch-health")
    def get_chungyak_watch_health_api(request: Request, limit: int = 20):
        verify_admin_token(request)
        return db.get_chungyak_watch_health(limit=max(1, min(int(limit), 100)))

    # 🐕 Ops watchdog: incident ledger + last tick result (read-only; never triggers or retries a delivery).
    @app.get("/api/platform/watchdog")
    def get_ops_watchdog_api(request: Request, limit: int = 50):
        verify_admin_token(request)
        events = db.get_watchdog_events(limit=max(1, min(int(limit), 200)))
        for ev in events:
            try:
                ev["evidence"] = json.loads(ev.pop("evidence_json") or "{}")
            except (TypeError, ValueError):
                ev["evidence"] = {}
        open_events = [e for e in events if e.get("state") == "OPEN"]
        return {
            "status": "ALERT" if open_events else "OK",
            "open_count": len(open_events),
            "events": events,
            "watchdog": ops_watchdog.get_status(),
            "runner_enabled": bool(enable_bot_workers and OpsWatchdogRunner.is_enabled()),
        }

    # 👵 SilverCare (sidecar silver_care.sqlite3; read-only aggregate, no chat ids). Missing DB -> zero counts.
    @app.get("/api/platform/silver/overview")
    def get_silver_overview_api(request: Request, limit: int = 10):
        verify_admin_token(request)
        return db.get_silver_overview(recent_limit=max(1, min(int(limit), 50)))

    # --- Group A 1:N Channel Hub (sidecar channel_hub.sqlite3) ---------------------------------------------
    # Reads go through MarketBriefDatabase read-only sidecar readers (never create the file). Only pause/resume
    # open ChannelHubDatabase for writing. No endpoint here sends Telegram messages.
    channel_hub_db_path = (
        None if str(db.db_path).strip() == ":memory:"
        else Path(db.db_path).resolve().parent / MarketBriefDatabase.CHANNEL_HUB_DB_FILE
    )
    app.state.channel_hub_db_path = channel_hub_db_path

    def _channel_hub_key(channel_key: str) -> str:
        key = str(channel_key or "").strip()
        if key not in CHANNEL_HUB_GROUP_A:
            raise HTTPException(status_code=404, detail="알 수 없는 채널입니다.")
        return key

    def _channel_hub_optional_key(channel_key: str | None) -> str | None:
        if channel_key is None or not str(channel_key).strip():
            return None
        return _channel_hub_key(channel_key)

    async def _channel_hub_set_paused(request: Request, channel_key: str, paused: bool) -> dict[str, Any]:
        verify_admin_token(request)
        key = _channel_hub_key(channel_key)
        if app.state.channel_hub_db_path is None:
            raise HTTPException(status_code=503, detail="채널 허브 DB 경로를 확인할 수 없습니다.")
        # [ADMIN-SYNC-04] Admin never creates another bot's sidecar DB: refuse until the hub has initialised it.
        if not Path(app.state.channel_hub_db_path).is_file():
            raise HTTPException(status_code=409, detail="채널 허브 DB(channel_hub.sqlite3)가 아직 생성되지 않았습니다.")
        reason = None
        if paused:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if isinstance(body, dict) and body.get("reason") is not None:
                reason = str(body.get("reason")).strip()[:200] or None
        hub = ChannelHubDatabase(app.state.channel_hub_db_path)
        row = hub.set_channel_paused(key, paused, reason=reason, updated_by="ADMIN_WEB")
        sub_engine.log_audit(
            user_id="0", bot_id="channel_hub", action="CHANNEL_PAUSE" if paused else "CHANNEL_RESUME",
            actor="ADMIN", detail={"channel_key": key, "reason": reason},
        )
        return {"ok": True, "channel": row}

    @app.get("/api/channel-hub/channels")
    def get_channel_hub_channels_api(request: Request):
        verify_admin_token(request)
        return db.list_channel_hub_channels()

    @app.post("/api/channel-hub/channels/{channel_key}/pause")
    async def pause_channel_hub_channel_api(channel_key: str, request: Request):
        return await _channel_hub_set_paused(request, channel_key, True)

    @app.post("/api/channel-hub/channels/{channel_key}/resume")
    async def resume_channel_hub_channel_api(channel_key: str, request: Request):
        return await _channel_hub_set_paused(request, channel_key, False)

    @app.get("/api/channel-hub/items")
    def get_channel_hub_items_api(request: Request, channel_key: str = "", limit: int = 50):
        verify_admin_token(request)
        return db.list_channel_hub_items(channel_key=_channel_hub_optional_key(channel_key), limit=limit)

    @app.get("/api/channel-hub/preview/{channel_key}/{slug}")
    def get_channel_hub_preview_api(channel_key: str, slug: str, request: Request):
        verify_admin_token(request)
        key = _channel_hub_key(channel_key)
        item = db.get_channel_hub_preview(key, slug)
        if item is None:
            raise HTTPException(status_code=404, detail="미리보기할 아이템을 찾을 수 없습니다.")
        try:
            markup = channel_hub_item_markup({"cta_bot_username": item.get("cta_bot_username") or ""}, item)
        except ValueError:
            markup = None
        ok, reason = channel_hub_validate_html(item.get("text_html") or "")
        return {
            "channel_key": key,
            "item": item,
            "text_html": item.get("text_html") or "",
            "reply_markup": markup,
            "visible_length": channel_hub_visible_length(item.get("text_html") or ""),
            "valid": ok,
            "validation": reason,
            "sent": False,
        }

    @app.get("/api/channel-hub/deliveries")
    def get_channel_hub_deliveries_api(request: Request, channel_key: str = "", status: str = "", limit: int = 50):
        verify_admin_token(request)
        return db.list_channel_hub_deliveries(channel_key=_channel_hub_optional_key(channel_key),
                                              status=status or None, limit=limit)

    @app.get("/api/channel-hub/delivery-events")
    def get_channel_hub_delivery_events_api(request: Request, delivery_id: str = "", limit: int = 50):
        verify_admin_token(request)
        return db.list_channel_hub_delivery_events(delivery_id=delivery_id or None, limit=limit)

    @app.get("/api/channel-hub/reactions")
    def get_channel_hub_reactions_api(request: Request, channel_key: str = "", limit: int = 50):
        verify_admin_token(request)
        return db.list_channel_hub_reactions(channel_key=_channel_hub_optional_key(channel_key), limit=limit)

    @app.get("/api/channel-hub/funnel")
    def get_channel_hub_funnel_api(request: Request, channel_key: str = "", limit: int = 50):
        verify_admin_token(request)
        return db.list_channel_hub_funnel_counts(channel_key=_channel_hub_optional_key(channel_key), limit=limit)

    # Public mobile calendar (linked from the chungyak bot's /cal): public notice fields only, zero PII,
    # read-only sidecar. Missing DB / table -> 200 + {"items": []}.
    @app.get("/api/chungyak/calendar")
    def get_chungyak_calendar_api(month: str = "", region: str = "", notice_type: str = "", event_type: str = ""):
        try:
            month_norm = MarketBriefDatabase.normalize_calendar_month(month)
        except ValueError:
            raise HTTPException(status_code=400, detail="month는 YYYY-MM 형식이어야 합니다.")
        try:
            region_f, type_f, event_f = MarketBriefDatabase.normalize_calendar_filters(region, notice_type, event_type)
        except ValueError:
            raise HTTPException(status_code=400, detail="region/notice_type/event_type 필터 값이 올바르지 않습니다.")
        return db.list_chungyak_calendar_events(month_norm, region=region_f, notice_type=type_f, event_type=event_f)

    # Public mobile card-view portal (linked from the chungyak bot's /today): public notice fields only,
    # zero PII, read-only sidecar. Missing DB / table -> 200 + {"items": []}.
    @app.get("/api/chungyak/listings")
    def get_chungyak_listings_api(
        region: str = "",
        notice_type: str = "",
        status: str = "open",
        limit: int = 120,
        regions: str = "",
        max_price: str = "",
        include_unknown_price: bool = False,
    ):
        try:
            region_f, type_f, status_f = MarketBriefDatabase.normalize_listing_filters(region, notice_type, status)
            regions_f = MarketBriefDatabase.normalize_listing_regions(regions)
            MarketBriefDatabase.normalize_listing_max_price(max_price)  # positive Decimal or 400 (no binary float)
        except ValueError:
            raise HTTPException(
                status_code=400, detail="region/regions/notice_type/status/max_price 필터 값이 올바르지 않습니다."
            )
        limit = max(1, min(int(limit), 300))
        return db.list_chungyak_listings(
            region=region_f, notice_type=type_f, status=status_f, limit=limit,
            regions=",".join(regions_f), max_price=(max_price or "").strip(),
            include_unknown_price=bool(include_unknown_price),
        )

    @app.get("/chungyak", response_class=HTMLResponse)
    def get_chungyak_portal_page(month: str = "", tab: str = "listings"):
        from chungyak_brief.web_portal import render_chungyak_portal_html

        try:
            month_norm = MarketBriefDatabase.normalize_calendar_month(month)
        except ValueError:
            month_norm = MarketBriefDatabase.normalize_calendar_month(None)
        tab_norm = tab if tab in ("listings", "calendar") else "listings"
        return HTMLResponse(content=render_chungyak_portal_html(month_norm, tab_norm))

    @app.get("/chungyak/calendar", response_class=HTMLResponse)
    def get_chungyak_calendar_page(month: str = ""):
        from chungyak_brief.web_calendar import render_chungyak_calendar_html

        try:
            month_norm = MarketBriefDatabase.normalize_calendar_month(month)
        except ValueError:
            month_norm = MarketBriefDatabase.normalize_calendar_month(None)
        return HTMLResponse(content=render_chungyak_calendar_html(month_norm))

    @app.get("/api/settings")
    def get_settings():
        thresholds_raw = db.get_setting("thresholds")
        thresholds = json.loads(thresholds_raw) if thresholds_raw else DEFAULT_THRESHOLDS
        schedules_raw = db.get_setting("schedules")
        schedules = json.loads(schedules_raw) if schedules_raw else {"morning": "07:50", "closing": "15:40"}
        return {"thresholds": thresholds, "schedules": schedules}

    @app.post("/api/settings")
    def save_settings(req: ThresholdRequest):
        db.set_setting("thresholds", json.dumps(req.thresholds, ensure_ascii=False), updated_by="ADMIN_WEB")
        return {"success": True}

    # =========================================================================
    # ⏰ Admin Cron Schedule Management ([PROD-LIVE]: save never executes / dispatches)
    # =========================================================================

    @app.get("/api/platform/schedules")
    def get_platform_schedules(request: Request):
        verify_admin_token(request)
        return schedule_manager.get_overview()

    @app.post("/api/platform/schedules/preview")
    def preview_platform_schedule(req: SchedulePreviewRequest, request: Request):
        verify_admin_token(request)
        payload = req.model_dump(exclude={"task_id", "count"})
        result = schedule_manager.preview(req.task_id, payload, count=req.count)
        if result["status"] in ("UNKNOWN_TASK", "READ_ONLY"):
            return JSONResponse(status_code=SCHEDULE_STATUS_HTTP[result["status"]], content=result)
        return result

    @app.put("/api/platform/schedules/{task_id}")
    def update_platform_schedule(task_id: str, req: ScheduleConfigRequest, request: Request):
        verify_admin_token(request)
        if os.environ.get("SCHEDULE_REQUIRE_TOKEN", "").lower() == "true" and not os.environ.get("ADMIN_API_TOKEN", "").strip():
            raise HTTPException(status_code=503, detail="SCHEDULE_REQUIRE_TOKEN=true 이지만 ADMIN_API_TOKEN이 설정되지 않아 저장을 거부합니다.")
        payload = req.model_dump(exclude={"confirm_migration"})
        result = schedule_manager.apply(task_id, payload, confirm_migration=req.confirm_migration, updated_by="ADMIN_WEB")
        return JSONResponse(status_code=SCHEDULE_STATUS_HTTP.get(result["status"], 500), content=result)

    # =========================================================================
    # Travel Brief Bot APIs (Multi-Bot Integration)
    # =========================================================================

    if _HAS_TRAVEL_MODULE:
        @app.get("/api/travel/status")
        def get_travel_status():
            f_engine = FlightEngine()
            recipients = db.get_active_recipients(topic="TRAVEL")
            travel_report_latest = reports_dir / "travel_latest.html"
            watch_stats = db.get_custom_watch_stats_24h()
            return {
                "status": "ONLINE",
                "bot_topic": "TRAVEL",
                "destinations_count": len(f_engine.destinations),
                "subscribers_total": len(recipients),
                "reports_available": travel_report_latest.exists(),
                "report_url": f"{get_report_base_url()}/reports/travel_latest.html",
                "active_watches_count": watch_stats["active_travel_watches_count"],
                "paused_users_count": watch_stats["paused_users_count"],
                "weekly_disabled_count": watch_stats["weekly_disabled_count"],
                "recent_watch_deliveries_24h": watch_stats["recent_travel_watch_deliveries_24h"],
            }

        @app.get("/api/travel/destinations")
        def list_travel_destinations():
            f_engine = FlightEngine()
            return [
                {
                    "code": d.code,
                    "name": d.name,
                    "country": d.country,
                    "region": d.region,
                    "flight_time_hours": d.flight_time_hours,
                    "visa_info": d.visa_info,
                    "best_months": d.best_months,
                    "caution_months": d.caution_months,
                    "flight_baseline_krw": d.flight_baseline_krw,
                    "flight_deal_threshold_krw": d.flight_deal_threshold_krw,
                    "hotel_night_avg_krw": d.hotel_night_avg_krw,
                    "currency": d.currency,
                    "tips": d.tips,
                }
                for d in f_engine.list_destinations()
            ]

        @app.get("/api/travel/preview")
        def preview_travel_briefing(
            dest_code: str | None = None,
            max_budget: int | None = None,
            live_naver: bool = False,
        ):
            eff_live = bool(live_naver or (not env_path and os.environ.get("TRAVEL_LIVE_NAVER", "1").strip() != "0"))
            f_engine = FlightEngine(live_naver=eff_live)
            all_deals = f_engine.search_deals(dest_code=dest_code, months_ahead=6)
            recommendations = BudgetCalculator.rank_recommendations(
                destinations=f_engine.destinations,
                deals=all_deals,
                max_budget_per_person=max_budget,
                top_n=5,
            )
            report_url = f"{get_report_base_url()}/reports/travel_latest.html"
            text = format_telegram_briefing(recommendations, web_report_url=report_url, engine=f_engine)
            return {
                "recommendations_count": len(recommendations),
                "top_recommendations": [
                    {
                        "destination": r.destination.name,
                        "code": r.destination.code,
                        "price_krw": r.best_deal.price_krw,
                        "total_per_person_krw": r.budget.total_per_person_krw,
                        "departure": r.best_deal.departure_date,
                        "season_status": r.season_status,
                    }
                    for r in recommendations[:3]
                ],
                "formatted_message": text,
            }

        @app.post("/api/travel/dispatch")
        def dispatch_travel_briefing(req: TravelDispatchRequest):
            recipients_override = req.recipients if req.recipients else None
            res = run_travel_briefing(
                dest_code=req.dest_code,
                max_budget=req.max_budget,
                dry_run=req.dry_run,
                recipients_override=recipients_override,
                web_report_url=f"{get_report_base_url()}/reports/travel_latest.html",
                db_path=db_path,
                live_naver=req.live_naver,
            )
            return {"success": res, "dry_run": req.dry_run}

    if _HAS_ADMISSION_MODULE and adm_db and adm_curator:
        @app.get("/api/admission/status")
        def get_admission_status(_auth: None = Depends(verify_admission_admin_token)):
            subscribers = adm_db.list_subscribers(active_only=True)
            events = adm_db.list_all_events()
            token = os.environ.get("ADMISSION_TELEGRAM_BOT_TOKEN") or get_bot_token()
            ack_summary = adm_db.personalized_ack_summary()
            return {
                "status": "ONLINE",
                "subscribers_total": len(subscribers),
                "events_total": len(events),
                "has_token": bool(token),
                "preference_summary": {
                    "weekly_guide_enabled": sum(bool(s.weekly_guide_enabled) for s in subscribers),
                    "event_dday_enabled": sum(bool(s.event_dday_enabled) for s in subscribers),
                    "policy_breaking_enabled": sum(bool(s.policy_breaking_enabled) for s in subscribers),
                },
                "ack_summary": ack_summary,
                "grade_breakdown": {
                    "MIDDLE": len([s for s in subscribers if s.target_grade == TargetGrade.MIDDLE]),
                    "HIGH_1_2": len([s for s in subscribers if s.target_grade == TargetGrade.HIGH_1_2]),
                    "HIGH_3_N": len([s for s in subscribers if s.target_grade == TargetGrade.HIGH_3_N]),
                    "ALL": len([s for s in subscribers if s.target_grade == TargetGrade.ALL]),
                },
                "region_breakdown": {
                    "ONLINE": len([s for s in subscribers if s.target_region == TargetRegion.ONLINE]),
                    "SEOUL": len([s for s in subscribers if s.target_region == TargetRegion.SEOUL]),
                    "GYEONGGI": len([s for s in subscribers if s.target_region == TargetRegion.GYEONGGI]),
                    "LOCAL": len([s for s in subscribers if s.target_region == TargetRegion.LOCAL]),
                    "ALL": len([s for s in subscribers if s.target_region == TargetRegion.ALL]),
                },
            }

        @app.get("/api/admission/subscribers")
        def list_admission_subscribers(_auth: None = Depends(verify_admission_admin_token)):
            result = []
            for subscriber in adm_db.list_subscribers(active_only=False):
                item = subscriber.to_dict()
                item["personalized_ack_summary"] = adm_db.personalized_user_summary(subscriber.chat_id)
                result.append(item)
            return {"subscribers": result}

        @app.get("/api/admission/events")
        def list_admission_events(_auth: None = Depends(verify_admission_admin_token)):
            return {"events": [e.to_dict() for e in adm_db.list_all_events()]}

        @app.post("/api/admission/events")
        def create_admission_event(req: AdmissionEventCreateRequest, _auth: None = Depends(verify_admission_admin_token)):
            event = AdmissionEvent(
                event_id=f"evt_adm_{datetime.now().strftime('%Y%m%d%H%M%S')}",
                title=req.title,
                organizer=req.organizer,
                target_grade=TargetGrade(req.target_grade),
                target_region=TargetRegion(req.target_region),
                is_online_live=req.is_online_live,
                event_type=BriefingType(req.event_type),
                category=EventCategory(req.category),
                event_date_str=req.event_date_str,
                booking_url=req.booking_url,
                is_first_come=req.is_first_come,
                summary_3lines=req.summary_3lines or ["설명회 핵심 요약", "전형 변화 팩트체크", "방학 로드맵"],
                so_what=req.so_what or "학생부 세특 및 심화 학습 준비가 필수적입니다.",
                action_todos=req.action_todos or ["설명회 사전 예약 신청", "학생부 점검"],
            )
            adm_db.save_event(event)
            return {"success": True, "event": event.to_dict()}

        @app.post("/api/admission/collect")
        def collect_admission_events(_auth: None = Depends(verify_admission_admin_token)):
            collector = AdmissionCollector(db=adm_db, curator=adm_curator)
            results = collector.run_collection()
            return {"success": True, **results}

        @app.post("/api/admission/dispatch")
        def dispatch_admission_briefing(req: AdmissionDispatchRequest, _auth: None = Depends(verify_admission_admin_token)):
            if not req.dry_run and req.confirm_live is not True:
                raise HTTPException(status_code=400, detail="실사용자 발송에는 confirm_live=true가 필요합니다.")
            target_grade = TargetGrade(req.target_grade)
            target_region = TargetRegion(req.target_region)
            if req.event_id:
                evt = adm_db.get_event(req.event_id)
                if not evt:
                    raise HTTPException(status_code=404, detail="입시 이벤트를 찾을 수 없습니다.")
                briefing = adm_curator.curate_event_briefing(evt)
            else:
                briefing = adm_curator.generate_weekly_todo_briefing(target_grade)

            briefing.target_region = target_region
            if req.silent is not None:
                briefing.silent = req.silent

            if req.dry_run:
                subs = adm_db.list_subscribers(
                    grade=target_grade,
                    region=target_region,
                    is_online_live=briefing.is_online_live,
                    active_only=True,
                )
                return {
                    "success": True,
                    "dry_run": True,
                    "target_subscribers_count": len(subs),
                    "formatted_html": format_admission_html(briefing),
                    "briefing": {
                        "headline": briefing.headline,
                        "grade": briefing.target_grade.value,
                        "region": briefing.target_region.value,
                        "silent": briefing.silent,
                    },
                }

            token = os.environ.get("ADMISSION_TELEGRAM_BOT_TOKEN") or get_bot_token()
            if not token:
                raise HTTPException(status_code=400, detail="ADMISSION_TELEGRAM_BOT_TOKEN이 설정되지 않았습니다.")

            channel = AdmissionTelegramChannel(bot_token=token)
            dispatcher = AdmissionSafeDispatcher()
            stats = dispatcher.dispatch(channel=channel, briefing=briefing, db=adm_db)
            return {"success": True, "dry_run": False, "stats": stats}

    def _kids_db_path_for_request(request: Request) -> str:
        return str(getattr(request.app.state, "kids_db_path", kids_db_path))

    @app.get("/kids/guide/{content_id}", response_class=HTMLResponse)
    def get_kids_guide(content_id: str, request: Request):
        if not CONTENT_ID_RE.fullmatch(content_id):
            return HTMLResponse(content=render_not_found_html(), status_code=404)
        item = read_catalog_item_readonly(_kids_db_path_for_request(request), content_id)
        if item is None:
            return HTMLResponse(content=render_not_found_html(), status_code=404)
        username = os.environ.get("KIDS_BOT_USERNAME", "").strip().lstrip("@")
        bot_url = f"https://t.me/{username}" if username else ""
        return HTMLResponse(content=render_guide_html(item, bot_url=bot_url), status_code=200)

    @app.get("/api/kids/catalog")
    def list_kids_catalog(request: Request, domain: str = "", stage_code: str = ""):
        _require_strict_admin_token(request)
        db = KidsCompassDatabase(_kids_db_path_for_request(request))
        try:
            return {
                "items": db.list_catalog_items(
                    domain=domain.strip() or None,
                    stage_code=stage_code.strip() or None,
                    active_only=False,
                )
            }
        finally:
            db.close()

    @app.get("/api/kids/collect-runs")
    def list_kids_collect_runs(request: Request, limit: int = 20):
        _require_strict_admin_token(request)
        kids_path = _kids_db_path_for_request(request)
        # Do not instantiate KidsCompassDatabase here: its constructor creates the
        # schema, while an absent sidecar must remain absent for a read-only Admin view.
        if kids_path != ":memory:" and not Path(kids_path).exists():
            return {"runs": []}
        db = KidsCompassDatabase(kids_path)
        try:
            return {"runs": db.list_collect_runs(limit=limit)}
        finally:
            db.close()

    @app.post("/api/kids/catalog/import")
    async def import_kids_catalog(request: Request):
        _require_strict_admin_token(request)
        raw_body = await request.body()
        if len(raw_body) > 512 * 1024:
            raise HTTPException(status_code=413, detail="카탈로그 임포트 본문은 512KB 이하만 허용됩니다.")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
            rows = validate_catalog_import_payload(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"카탈로그 임포트 payload가 올바르지 않습니다: {exc}") from exc

        db = KidsCompassDatabase(_kids_db_path_for_request(request))
        try:
            # Part A deliberately protects SEED rows. Preflight the whole batch
            # so a mixed request cannot partially import before returning 400.
            content_ids = [row["content_id"] for row in rows]
            if content_ids:
                placeholders = ",".join("?" for _ in content_ids)
                existing = db.conn.execute(
                    f"SELECT content_id, source FROM kids_content_catalog WHERE content_id IN ({placeholders})",
                    content_ids,
                ).fetchall()
                protected = [row["content_id"] for row in existing if row["source"] != "IMPORT"]
                if protected:
                    raise HTTPException(
                        status_code=400,
                        detail=f"SEED 콘텐츠는 덮어쓸 수 없습니다: {', '.join(protected)}",
                    )
            try:
                result = db.import_catalog_items(rows)
            except (ValueError, sqlite3.Error, OSError) as exc:
                raise HTTPException(status_code=400, detail=f"카탈로그 임포트에 실패했습니다: {exc}") from exc
            if result.get("rejected"):
                raise HTTPException(status_code=400, detail="보호된 SEED 콘텐츠가 포함되어 임포트가 거부되었습니다.")
            return {"success": True, **result}
        finally:
            db.close()

    @app.get("/healthz")
    def healthz_check():
        """Lightweight health check endpoint for UptimeRobot / cron-job.org pings.
        Returns 200 OK if active workers are running, or 503 if bot workers have crashed."""
        worker_statuses = bot_manager.get_worker_statuses() if enable_bot_workers else {}
        failed_workers = [bid for bid, st in worker_statuses.items() if not st.get("worker_running")]
        sched_status = _scheduler_status() if enable_bot_workers else {"is_running": False}
        sched_crashed = bool(enable_bot_workers and sched_status.get("has_crashed"))
        status_code = 503 if (failed_workers or sched_crashed) and enable_bot_workers else 200
        return JSONResponse(
            content={
                "status": "HEALTHY" if status_code == 200 else "DEGRADED",
                "active_workers": [bid for bid, st in worker_statuses.items() if st.get("worker_running")],
                "failed_workers": failed_workers,
                "bot_workers_enabled": enable_bot_workers,
                "briefing_scheduler": sched_status,
                "timestamp_kst": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            },
            status_code=status_code,
        )

    def _auth_state(request: Request) -> tuple[bool, bool]:
        required = _is_auth_configured()
        authenticated = (not required) or _is_request_authenticated(request)
        return required, authenticated

    @app.get("/api/auth/status")
    def get_admin_auth_status(request: Request):
        required, authenticated = _auth_state(request)
        return {"auth_required": required, "authenticated": authenticated}

    @app.post("/api/login")
    def admin_login(req: AdminLoginRequest, request: Request):
        ip = _client_ip(request)
        retry_after = _login_lock_remaining(ip)
        if retry_after:
            return JSONResponse(
                status_code=429,
                content={"detail": f"로그인 시도가 너무 많습니다. {retry_after}초 후 다시 시도해 주세요."},
                headers={"Retry-After": str(retry_after)},
            )
        admin_password, admin_token = _get_admin_secrets()
        expected = admin_password or admin_token
        if not expected:
            return {"success": True, "auth_required": False, "authenticated": True}
        if not _secret_equals((req.password or "").strip(), expected):
            _record_login_failure(ip)
            raise HTTPException(status_code=401, detail="비밀번호가 올바르지 않습니다.")
        _LOGIN_FAILURES.pop(ip, None)
        response = JSONResponse(content={"success": True, "auth_required": True, "authenticated": True})
        response.set_cookie(
            key=ADMIN_SESSION_COOKIE,
            value=_create_session_cookie_value(),
            max_age=ADMIN_SESSION_TTL_SEC if req.remember else None,
            path="/",
            httponly=True,
            samesite="lax",
            secure=os.environ.get("ADMIN_COOKIE_SECURE", "").strip().lower() == "true",
        )
        return response

    @app.post("/api/logout")
    def admin_logout():
        response = JSONResponse(content={"success": True})
        response.delete_cookie(key=ADMIN_SESSION_COOKIE, path="/")
        return response

    @app.get("/", response_class=HTMLResponse)
    def render_admin_dashboard(request: Request):
        required, authenticated = _auth_state(request)
        body_tag = (
            f'<body data-auth-required="{"true" if required else "false"}" '
            f'data-authenticated="{"true" if authenticated else "false"}">'
        )
        return HTMLResponse(content=ADMIN_DASHBOARD_HTML.replace("<body>", body_tag, 1))

    return app


def find_available_port(preferred_port: int = 8002, max_attempts: int = 20) -> int:
    """Checks if preferred_port is available; if occupied, finds the next free port automatically."""
    import socket

    for port_candidate in range(preferred_port, preferred_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port_candidate))
                return port_candidate
            except OSError:
                continue
    return preferred_port


def _sync_latest_brief_report_on_startup() -> None:
    """Production startup only: repairs stale/missing reports/latest.html (never runs under pytest)."""
    if os.environ.get("PYTEST_CURRENT_TEST") is not None:
        return
    try:
        from market_brief.web_report import sync_latest_brief_report

        synced = sync_latest_brief_report(resolve_reports_dir(ROOT))
        if synced is not None:
            print(f"🔄 [REPORT SYNC] latest.html refreshed from newest briefing report: {synced}")
    except Exception as exc:  # never block server startup
        print(f"⚠️ [REPORT SYNC] latest.html sync skipped: {exc}")


if __name__ == "__main__":
    _load_env_vars_from_file(ROOT / ".env")
    _sync_latest_brief_report_on_startup()
    is_cloud = bool(os.environ.get("PORT") or os.environ.get("ORACLE_CLOUD") or os.environ.get("OCI"))
    if is_cloud:
        port = int(os.environ.get("PORT", "8002"))
        default_host = "0.0.0.0"
    else:
        configured_port = int(os.environ.get("ADMIN_PORT", 8002))
        port = find_available_port(configured_port)
        if port != configured_port:
            print(f"⚠️ [PORT FALLBACK: {configured_port} -> {port}] 포트 {configured_port}번 충돌로 인해 가용 포트 {port}번으로 안전 전환되었습니다.")
        default_host = "127.0.0.1"

    host = os.environ.get("ADMIN_HOST", default_host)
    print(f"🚀 [Multi-Bot Subscription Admin Console] Local: http://127.0.0.1:{port} | Host: http://{host}:{port}")
    print(f"🔒 [Admin Auth] login gate {'ENABLED' if _is_auth_configured() else 'DISABLED (ADMIN_PASSWORD/ADMIN_API_TOKEN unset)'}")
    default_workers = "true" if is_cloud else "false"
    enable_workers = os.environ.get("ENABLE_BOT_WORKERS", default_workers).lower() in ("true", "1")
    app = create_admin_app(enable_bot_workers=enable_workers)
    uvicorn.run(app, host=host, port=port)
