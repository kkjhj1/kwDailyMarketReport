"""Chungyak Bot (아파트 청약 알림봇) runner.

Flags:
  --demo           Token-free console walkthrough on `:memory:` (no file / network writes, [TG-06]).
  --seed-sample    Seed sample notices (is_sample=1; never delivered by live dispatch).
  --collect        Fetch 청약홈 OpenAPI notices into the sidecar DB (needs CHUNGYAK_API_KEY), then (V2) the LH
                   공고 supplement and the 실거래가 enrichment. Each stage is isolated (one failing never blocks the
                   others); a stage whose API key is unset is skipped without network access. Collection never
                   sends: new LH rows are SUPPRESS_INITIAL_BACKFILL / HOLD_PENDING_OPT_IN only ([PROD-LIVE]).
  --no-lh          Skip the LH 공고 stage of --collect.
  --no-market      Skip the 실거래가 enrichment stage of --collect.
  --poll           Interactive long-polling loop.
  --dispatch       One alert tick (custom match / 08:00 bundle / regular digest).
                   Default is DRY-RUN (plan only). Real sends need `--confirm-live` ([PROD-LIVE]).
  --confirm-live   Explicit approval for real Telegram delivery (requires token + alerts.sqlite3 gate).
  --dry-run        Force dry-run even with --confirm-live.
  --trigger        CRON_TICK (default) | STARTUP_INIT (never sends) | MANUAL.
  --watch-collect  주거 레이더 수집 (국토부 매매 실거래 -> observation SSOT -> FRESH scope only event 판정).
                   Never sends. Key unset -> skipped without network.
  --watch-dispatch 주거 레이더 발송 (08:00~08:15 KST 윈도우, 하루 3건/chat, 자체 원장 chungyak_watch_deliveries).
                   Default DRY-RUN; real sends need `--confirm-live` (token + alerts.sqlite3 gate). Separate from
                   `--collect` / `--dispatch` (never touches chungyak_deliveries).
Token: APTAPP_TELEGRAM_BOT_TOKEN -> CHUNGYAK_TELEGRAM_BOT_TOKEN -> TELEGRAM_BOT_TOKEN (never printed).
"""
from __future__ import annotations

import argparse
from datetime import datetime
import logging
import os
from pathlib import Path
import sys
import time
from typing import Optional
from zoneinfo import ZoneInfo

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))


def _load_env_file() -> None:
    env_file = BASE_DIR / ".env"
    if not env_file.exists():
        return
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'").strip('"'))


from chungyak_brief import DB_FILENAME  # noqa: E402
from chungyak_brief.channels.telegram import (  # noqa: E402
    ChungyakTelegramChannel,
    measure_message,
    resolve_bot_token,
    resolve_default_chat_id,
)
from chungyak_brief.collector import (  # noqa: E402
    ChungyakCollector,
    build_mdl_index,
    sample_competition_index,
    sample_notices,
)
from chungyak_brief.lh_collector import LhCollector, sample_lh_payload  # noqa: E402
from chungyak_brief.market_data import (  # noqa: E402
    MarketDataService,
    market_items_from_notices,
    sample_fetch_xml,
)
from chungyak_brief.interactive_bot import (  # noqa: E402
    ChungyakAlertService,
    ChungyakInteractiveBot,
    build_demo_dispatcher,
)
from chungyak_brief.models import TriggerContext  # noqa: E402
from chungyak_brief.channels.watch_telegram import WatchRadarUI, b36  # noqa: E402
from chungyak_brief.watch_radar import (  # noqa: E402
    SAMPLE_APT_SEQ,
    SAMPLE_LAWD_CD,
    WatchRadar,
    _sample_trade,
    sample_watch_fetcher,
)
from chungyak_brief.storage.db import (  # noqa: E402
    ChungyakDatabase,
    SubscriptionGateBlocked,
    load_active_chat_ids,
)

KST = ZoneInfo("Asia/Seoul")
DEFAULT_ALERTS_DB = BASE_DIR / "alerts.sqlite3"


def default_db_path(alerts_db: Path) -> Path:
    return Path(alerts_db).resolve().with_name(DB_FILENAME)


def run_demo(now_kst: Optional[datetime] = None) -> int:
    """[TG-06] Token-free walkthrough on `:memory:`: no file writes, no network."""
    db = ChungyakDatabase(":memory:")
    channel = ChungyakTelegramChannel(token="", dry_run=True)
    bot = ChungyakInteractiveBot(db=db, channel=channel, include_samples=True,
                                 today_provider=lambda: datetime(2026, 11, 24).date())
    demo_notices = sample_notices()
    ChungyakCollector.apply_competition(demo_notices, sample_competition_index())  # offline fixture, no network
    # Offline 주택형(HOUSE_TY = 전용면적) fixture -> area_basis EXCLUSIVE_M2 for the 실거래 면적 매칭 demo.
    ChungyakCollector.apply_mdl(demo_notices, build_mdl_index([
        {"HOUSE_MANAGE_NO": "2026910001", "PBLANC_NO": "2026910001", "HOUSE_TY": "059.9000A"},
        {"HOUSE_MANAGE_NO": "2026910001", "PBLANC_NO": "2026910001", "HOUSE_TY": "084.9000A"},
    ]))
    stored = ChungyakCollector.store(db, demo_notices)
    with_rate = sum(1 for n in demo_notices if n.cmpet_summary)
    print("=" * 72)
    print(f"🏠 [Chungyak Demo] :memory: 샘플 공고 NEW={len(stored['NEW'])} 경쟁률={with_rate}건 (오프라인 샘플)")
    print("=" * 72)

    chat = "demo_chat_1"
    bot.handle_update({"message": {"chat": {"id": chat}, "text": "/start"}})
    home = channel.call_log[-1][1]["text"]
    print(f"[1] /start (visible={measure_message(home)[0]}, html={measure_message(home)[1]})\n{home}")
    for i, data in enumerate(["cy:sido:SEL", "cy:hl:Y", "cy:hh:Y", "cy:acct:24", "cy:dep:600",
                              "cy:ry:2", "cy:price:10", "cy:sp:NW", "cy:at:C", "cy:sc:60", "cy:sc:65",
                              "cy:by:1990", "cy:ram:600"], start=1):
        bot.handle_update({"callback_query": {"id": f"cb{i}", "data": data,
                                              "message": {"chat": {"id": chat}, "message_id": 10}}})
    bot.handle_update({"message": {"chat": {"id": chat}, "text": "/custom"}})
    custom = channel.call_log[-1][1]["text"]
    print("-" * 72)
    print(f"[1b] /custom 맞춤알림 (visible={measure_message(custom)[0]})\n{custom}")
    for i, data in enumerate(["cy:rr:SEL", "cy:rr:GGI", "cy:rp:15", "cy:ra:84"], start=1):
        bot.handle_update({"callback_query": {"id": f"rcb{i}", "data": data,
                                              "message": {"chat": {"id": chat}, "message_id": 10}}})
    bot.handle_update({"message": {"chat": {"id": chat}, "text": "/regular"}})
    regular = channel.call_log[-1][1]["text"]
    print("-" * 72)
    print(f"[1c] /regular 정기알림 (visible={measure_message(regular)[0]})\n{regular}")
    bot.handle_update({"callback_query": {"id": "cb_list", "data": "cy:list",
                                          "message": {"chat": {"id": chat}, "message_id": 10}}})
    listing = channel.call_log[-1][1]["text"]
    print("-" * 72)
    print(f"[2] 진행중 공고 (visible={measure_message(listing)[0]}, html={measure_message(listing)[1]})\n{listing}")
    list_cbs = [b.get("callback_data") or "url" for row in channel.call_log[-1][1]["reply_markup"]["inline_keyboard"]
                for b in row]
    print(f"    buttons={list_cbs}")
    bot.handle_update({"callback_query": {"id": "cb_card", "data": "cy:card:0",
                                          "message": {"chat": {"id": chat}, "message_id": 10}}})
    card = channel.call_log[-1][1]
    card_cbs = [b.get("callback_data") or "url" for row in card["reply_markup"]["inline_keyboard"] for b in row]
    print("-" * 72)
    print(f"[2a] 1건씩 크게 보기 cy:card:0 (visible={measure_message(card['text'])[0]}) buttons={card_cbs}\n"
          f"{card['text']}")
    bot.handle_update({"message": {"chat": {"id": chat, "type": "private"}, "text": "서울 경기 84 10억 무주택 신혼"}})
    preview = channel.call_log[-1][1]
    save_cb = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    print("-" * 72)
    print(f"[2b] 한 줄 입력 미리보기 (저장 전, {save_cb})\n{preview['text']}")
    bot.handle_update({"callback_query": {"id": "cb_save", "data": save_cb,
                                          "message": {"chat": {"id": chat}, "message_id": 10}}})
    print(f"[2c] 저장 후 (맞춤만) 관심지역={db.get_profile(chat).preferred_regions} "
          f"정기 면적={db.get_regular_prefs(chat).areas} (정기는 '정기알림에도 적용' 선택 시에만 변경)")
    bot.handle_update({"message": {"chat": {"id": chat}, "text": "/cal"}})
    cal = channel.call_log[-1][1]
    cal_cbs = [b.get("callback_data") or "url" for row in cal["reply_markup"]["inline_keyboard"] for b in row]
    print("-" * 72)
    print(f"[2d] /cal 청약 캘린더 (visible={measure_message(cal['text'])[0]}, html={measure_message(cal['text'])[1]}) "
          f"buttons={cal_cbs}\n{cal['text']}")
    run_demo_v2(db, bot, channel, chat, demo_notices)

    db.set_regular_sub(chat, True)
    db.ensure_profile("demo_chat_2")  # empty profile -> PARTIAL_UNKNOWN only (no custom alert)
    active = {chat, "demo_chat_2"}
    service = ChungyakAlertService(db=db, channel=channel, dispatcher=build_demo_dispatcher(),
                                   active_chat_ids_provider=lambda: active, include_samples=True)
    base = now_kst or datetime(2026, 11, 24, 23, 10, tzinfo=KST)
    night = service.run_tick(TriggerContext.CRON_TICK, now=base)
    print("-" * 72)
    print(f"[3] 23:10 CRON_TICK (quiet hours) custom={night['custom']}")
    restart = service.run_tick(TriggerContext.STARTUP_INIT, now=base.replace(hour=23, minute=40))
    print(f"[4] STARTUP_INIT → sends=0, custom={restart['custom']}")
    morning = service.run_tick(TriggerContext.CRON_TICK, now=datetime(2026, 11, 25, 8, 1, tzinfo=KST))
    print(f"[5] 08:01 CRON_TICK morning_bundle={morning['morning_bundle']} regular={morning['regular_daily']}")
    again = service.run_tick(TriggerContext.CRON_TICK, now=datetime(2026, 11, 25, 8, 5, tzinfo=KST))
    print(f"[6] 08:05 재실행 (멱등) morning={again['morning_bundle']} regular={again['regular_daily']} custom={again['custom']}")
    statuses: dict[str, int] = {}
    for row in db.list_deliveries():
        statuses[row["status"]] = statuses.get(row["status"], 0) + 1
    print(f"[7] 원장 상태 집계: {statuses}")
    sends = [p for m, p in channel.call_log if m == "sendMessage"]
    if sends:
        print("-" * 72)
        print(f"[8] 마지막 발송 미리보기 (visible={measure_message(sends[-1]['text'])[0]})\n{sends[-1]['text']}")
    run_demo_watch(db, bot, channel, chat)
    print("=" * 72)
    db.close()
    return 0


def run_demo_watch(db: ChungyakDatabase, bot: ChungyakInteractiveBot, channel: ChungyakTelegramChannel,
                   chat: str) -> None:
    """Offline 주거 레이더 walkthrough on the same `:memory:` DB (RTMS 매매 fixture, dry-run channel, no network)."""
    utc = ZoneInfo("UTC")
    print("-" * 72)
    # Fixed demo clock: rule registered 2026-11-24 12:00 KST (effective_at; backfill policy NONE).
    bot.watch_ui = WatchRadarUI(WatchRadar(db), now_provider=lambda: datetime(2026, 11, 24, 12, 0, tzinfo=KST))
    bot.handle_update({"message": {"chat": {"id": chat}, "text": f"/radar add {SAMPLE_LAWD_CD} 84 9.6 {SAMPLE_APT_SEQ}"}})
    created = channel.call_log[-1][1]
    print(f"[9] /radar add (visible={measure_message(created['text'])[0]})\n{created['text']}")
    rule = bot.watch_ui.radar.list_rules(chat)[0]
    # Day 1 07:35: first FRESH load of the scope = initial backfill (no event).
    day1 = WatchRadar(db, fetch_xml=sample_watch_fetcher())
    s1 = day1.collect(now=datetime(2026, 11, 25, 7, 35, tzinfo=KST).astimezone(utc))
    # Day 2 07:35: two new trades (budget-below drop + new high) and the cancel mark of a day-1 trade.
    new_items = {"202611": [
        _sample_trade(24, "202611", "84.80", "84,000", floor=11),
        _sample_trade(25, "202611", "84.60", "112,000", floor=15),
        _sample_trade(5, "202611", "84.50", "100,000", floor=7, cancel=True),
    ]}
    day2 = WatchRadar(db, fetch_xml=sample_watch_fetcher(new_items))
    s2 = day2.collect(now=datetime(2026, 11, 26, 7, 35, tzinfo=KST).astimezone(utc))
    print(f"[10] 수집 1일차 FRESH={s1['fresh']} 초기백필={s1['initial_backfill']} 이벤트={s1['events']} · "
          f"2일차 신규관측={s2['new_observations']} 해제={s2['revoked']} 이벤트={s2['events']}")
    events = day2.list_all_events()
    print(f"     이벤트: {[(e['event_type'], e['state'], e['delta_pct']) for e in events]}")
    active = {chat}
    startup = day2.dispatch(channel, active_chat_ids_provider=lambda: active, dispatcher=build_demo_dispatcher(),
                            trigger="STARTUP_INIT", now=datetime(2026, 11, 26, 8, 2, tzinfo=KST))
    live = day2.dispatch(channel, active_chat_ids_provider=lambda: active, dispatcher=build_demo_dispatcher(),
                         trigger="CRON_TICK", now=datetime(2026, 11, 26, 8, 5, tzinfo=KST))
    again = day2.dispatch(channel, active_chat_ids_provider=lambda: active, dispatcher=build_demo_dispatcher(),
                          trigger="CRON_TICK", now=datetime(2026, 11, 26, 8, 7, tzinfo=KST))
    print(f"[11] STARTUP_INIT sent={startup['sent']} · 08:05 sent={live['sent']} quota초과={live['suppressed_quota']}"
          f" · 08:07 재실행 sent={again['sent']} (멱등)")
    sends = [p for m, p in channel.call_log if m == "sendMessage"]
    if live["sent"] and sends:
        print(f"[12] 레이더 알림 미리보기 (visible={measure_message(sends[-1]['text'])[0]})\n{sends[-1]['text']}")
    bot.handle_update({"callback_query": {"id": "cb_wr", "data": "cy:wr:r:" + b36(int(rule["rule_id"])),
                                          "message": {"chat": {"id": chat}, "message_id": 10}}})
    view = channel.call_log[-1][1]
    cbs = [b.get("callback_data") or "url" for row in view["reply_markup"]["inline_keyboard"] for b in row]
    print(f"[13] cy:wr:r 규칙 상세 buttons={cbs}\n{view['text']}")
    leak = WatchRadarUI(day2).handle_callback("someone_else", ["r", b36(int(rule["rule_id"]))])[0]
    print(f"[14] 타 chat 소유권 검증: {'차단' if '찾을 수 없' in leak else '노출!'}")


def run_demo_v2(db: ChungyakDatabase, bot: ChungyakInteractiveBot, channel: ChungyakTelegramChannel, chat: str,
                demo_notices: list) -> None:
    """Offline V2 walkthrough (LH fixture + RTMS XML fixture) on the same `:memory:` DB. No network, no sends."""
    today = datetime(2026, 11, 24).date()
    now = datetime(2026, 11, 24, 0, 0, tzinfo=ZoneInfo("UTC"))
    before = len(db.list_deliveries())
    lh = db.store_lh_notices(LhCollector(fetch_json=sample_lh_payload).fetch(today), now=now)
    service = MarketDataService(db, fetch_xml=sample_fetch_xml)
    counts = service.enrich(market_items_from_notices(demo_notices, today=today, include_samples=True),
                            as_of=today, now=now)
    again = MarketDataService(db, fetch_xml=sample_fetch_xml)
    again.enrich(market_items_from_notices(demo_notices, today=today, include_samples=True), as_of=today, now=now)
    mapping = db.verify_source_mapping()
    print("-" * 72)
    print(f"[2e] V2 LH 보완 수집: NEW={lh['NEW']} MERGED={lh['MERGED']} 초기백필 억제={lh['SUPPRESSED']} "
          f"발송예약 증가={len(db.list_deliveries()) - before} (0이어야 함)")
    print(f"     실거래 통계: {counts} API호출={service.api_calls} 재실행 API호출={again.api_calls} (캐시) "
          f"원천매핑 ok={mapping['ok']} ({mapping['applyhome_sources']}/{mapping['notices']})")
    chat = f"{chat}_v2"  # empty profile (all regions) so both preview notices are listed
    items = bot.list_items(db.ensure_profile(chat))
    for want, action in (("2026910001", "mk"), ("2026910003", "lh")):
        idx = next((i for i, (n, _r) in enumerate(items) if n.house_manage_no == want), None)
        if idx is None:
            print(f"     ({want} 공고는 현재 조건 목록에 없어 {action} 미리보기 생략)")
            continue
        bot.handle_update({"callback_query": {"id": f"cb_v2_{action}", "data": f"cy:card:{idx}",
                                              "message": {"chat": {"id": chat}, "message_id": 10}}})
        card = channel.call_log[-1][1]
        cbs = [b.get("callback_data") or "url" for row in card["reply_markup"]["inline_keyboard"] for b in row]
        bot.handle_update({"callback_query": {"id": f"cb_v2_{action}_view", "data": f"cy:{action}:{idx}",
                                              "message": {"chat": {"id": chat}, "message_id": 10}}})
        view = channel.call_log[-1][1]["text"]
        print(f"[2f] cy:card:{idx} buttons={cbs}\n     cy:{action}:{idx} (visible={measure_message(view)[0]}, "
              f"html={measure_message(view)[1]})\n{view}")


def run_lh_stage(db: ChungyakDatabase, today, collector: Optional[LhCollector] = None) -> Optional[dict]:
    """LH 공고 보완 수집 (isolated). Key unset -> skipped without network. Never creates delivery reservations."""
    lh = collector or LhCollector()
    if not lh.available():
        print("[Chungyak] LH 수집 생략: API 키 미설정 (CHUNGYAK_LH_API_KEY / DATA_GO_KR_SERVICE_KEY)")
        return None
    try:
        counts = db.store_lh_notices(lh.fetch(today))
    except Exception as exc:  # stage isolation: LH failure never blocks 청약홈 / 실거래 stages
        logging.warning("LH 공고 수집 실패 (Fail-Open, 다른 단계 계속): %s", type(exc).__name__)
        print(f"[Chungyak] LH 수집 실패: {type(exc).__name__} (다른 단계는 계속)")
        return None
    print(f"[Chungyak] LH 수집: NEW={counts['NEW']} UPDATED={counts['UPDATED']} UNCHANGED={counts['UNCHANGED']} "
          f"MERGED={counts['MERGED']} 초기백필억제={counts['SUPPRESSED']} 보류(옵트인 대기)={counts['HELD']} · 발송 예약 없음")
    return counts


def run_market_stage(db: ChungyakDatabase, notices: list, today,
                     service: Optional[MarketDataService] = None, limit: int = 40) -> Optional[dict]:
    """실거래가 enrichment for this run's open 청약홈 notices (isolated). Key unset -> skipped without network."""
    svc = service or MarketDataService(db)
    if not svc.available():
        print("[Chungyak] 실거래가 생략: API 키 미설정 (CHUNGYAK_MARKET_API_KEY / DATA_GO_KR_SERVICE_KEY)")
        return None
    try:
        counts = svc.enrich(market_items_from_notices(notices, today=today), as_of=today, limit=limit)
    except Exception as exc:  # stage isolation
        logging.warning("실거래가 단계 실패 (Fail-Open): %s", type(exc).__name__)
        print(f"[Chungyak] 실거래가 실패: {type(exc).__name__}")
        return None
    print(f"[Chungyak] 실거래가: {counts} API호출={svc.api_calls}")
    return counts


def run_watch_collect_stage(db: ChungyakDatabase, radar: Optional[WatchRadar] = None,
                            trigger: str = "CRON_TICK") -> Optional[dict]:
    """주거 레이더 수집 (never sends). Key unset -> skipped without network ([DATA-01] Silence Rule)."""
    svc = radar or WatchRadar(db)
    if not svc.available():
        print("[Chungyak] 주거 레이더 수집 생략: API 키 미설정 (CHUNGYAK_API_KEY / DATA_GO_KR_SERVICE_KEY)")
        return None
    try:
        stats = svc.collect(trigger=trigger)
    except Exception as exc:
        logging.warning("주거 레이더 수집 실패: %s", type(exc).__name__)
        print(f"[Chungyak] 주거 레이더 수집 실패: {type(exc).__name__}")
        return None
    print(f"[Chungyak] 주거 레이더 수집: 범위={stats['scopes']} FRESH={stats['fresh']} 침묵={stats['silenced']} "
          f"신규관측={stats['new_observations']} 해제={stats['revoked']} 이벤트={stats['events']} "
          f"초기백필={stats['initial_backfill']} API호출={svc.api_calls} · 발송 없음")
    return stats


def run_watch_dispatch_stage(db: ChungyakDatabase, alerts_db: Path, db_path: Path, *, live: bool,
                             trigger: str = "CRON_TICK", radar: Optional[WatchRadar] = None) -> int:
    """주거 레이더 발송. DRY-RUN unless `live` (= --confirm-live). Live needs a token + alerts.sqlite3 gate."""
    token = resolve_bot_token()
    if live and not token:
        print("[Chungyak] BLOCKED: --confirm-live 이지만 봇 토큰이 설정되지 않았습니다. (주거 레이더)")
        return 2
    channel = ChungyakTelegramChannel(token=token if live else "", dry_run=not live)
    svc = radar or WatchRadar(db)
    stats = svc.dispatch(channel, active_chat_ids_provider=_gate_provider(alerts_db), trigger=trigger,
                         dry_run=not live, lock_dir=Path(db_path).resolve().parent if live else None)
    print(f"[Chungyak] 주거 레이더 dispatch {'LIVE' if live else 'DRY-RUN'} trigger={stats['trigger']} "
          f"in_window={stats['in_window']} blocked={stats['blocked']} sent={stats['sent']} "
          f"unknown={stats['unknown']} failed={stats['failed']} quota초과={stats['suppressed_quota']} "
          f"window_missed={stats['window_missed']} planned={len(stats['planned'])}")
    return 3 if stats["blocked"] else 0


def resolve_include_officetel(db: ChungyakDatabase) -> bool:
    """오피스텔·도시형 수집 여부: env `CHUNGYAK_INCLUDE_OFFICETEL=1` OR 맞춤 프로필 옵트인 1명 이상 (profile-driven).
    DB 조회 실패 시 env 값만 사용 (수집 자체는 막지 않는다)."""
    if os.environ.get("CHUNGYAK_INCLUDE_OFFICETEL", "").strip() == "1":
        return True
    try:
        return bool(db.has_any_officetel_opt_in())
    except Exception as exc:  # defensive: an opt-in lookup failure must never block notice collection
        logging.warning("오피스텔 옵트인 조회 실패 (env 기준으로 계속): %s", type(exc).__name__)
        return False


def _gate_provider(alerts_db: Path):
    return lambda: load_active_chat_ids(alerts_db)


def resolve_update_start_context(update: dict, **kwargs):
    """Group A `/start from_ch_chungyak_<slug>` context for a private message update (None otherwise).
    Funnel attribution happens at most once per update; never raises, never creates `channel_hub.sqlite3`.
    FREE onboarding / subscription stays on the DynamicBotManager path (no access-gate bypass here)."""
    msg = (update or {}).get("message") or {}
    if (msg.get("chat") or {}).get("type", "private") != "private":
        return None
    try:
        from market_brief.deep_link import resolve_start_context_for_bot

        return resolve_start_context_for_bot(str(msg.get("text") or ""), "chungyak_bot", **kwargs)
    except Exception as exc:
        logging.warning("chungyak start context skipped: %s", type(exc).__name__)
        return None


def handle_poll_update(bot: ChungyakInteractiveBot, update: dict, **kwargs):
    """Single update entry of `--poll`: plain updates keep `bot.handle_update(update)` unchanged."""
    start_context = resolve_update_start_context(update, **kwargs)
    if start_context is not None:
        return bot.handle_update(update, start_context=start_context)
    return bot.handle_update(update)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Chungyak Bot (아파트 청약 알림 서비스) Runner")
    parser.add_argument("--demo", action="store_true", help="Token-free :memory: console demo ([TG-06])")
    parser.add_argument("--seed-sample", action="store_true", help="Seed sample notices (is_sample=1)")
    parser.add_argument("--collect", action="store_true", help="Collect 청약홈 OpenAPI notices (+LH, +실거래가)")
    parser.add_argument("--no-lh", action="store_true", help="Skip the LH 공고 stage of --collect")
    parser.add_argument("--no-market", action="store_true", help="Skip the 실거래가 stage of --collect")
    parser.add_argument("--poll", action="store_true", help="Interactive Telegram long-polling")
    parser.add_argument("--dispatch", action="store_true", help="Run one alert tick (default dry-run)")
    parser.add_argument("--confirm-live", action="store_true", help="Explicit approval for real sends")
    parser.add_argument("--dry-run", action="store_true", help="Force dry-run (plan only)")
    parser.add_argument("--trigger", default="CRON_TICK", choices=[t.value for t in TriggerContext])
    parser.add_argument("--watch-collect", action="store_true", help="주거 레이더 실거래 수집·판정 (무발송)")
    parser.add_argument("--watch-dispatch", action="store_true", help="주거 레이더 08:00 발송 (default dry-run)")
    parser.add_argument("--alerts-db", default=os.environ.get("ALERTS_DB_PATH", str(DEFAULT_ALERTS_DB)))
    parser.add_argument("--db-path", default=os.environ.get("CHUNGYAK_DB_PATH", ""))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    if args.demo:
        return run_demo()

    _load_env_file()
    alerts_db = Path(args.alerts_db)
    db_path = Path(args.db_path) if args.db_path else default_db_path(alerts_db)

    if not any((args.seed_sample, args.collect, args.poll, args.dispatch, args.watch_collect, args.watch_dispatch)):
        parser.print_help()
        return 0

    db = ChungyakDatabase(db_path)
    try:
        if args.seed_sample:
            res = ChungyakCollector.store(db, sample_notices())
            print(f"[Chungyak] 샘플 공고 저장: NEW={len(res['NEW'])} AMENDED={len(res['AMENDED'])} "
                  f"UNCHANGED={len(res['UNCHANGED'])} (is_sample=1, 실발송 제외)")

        if args.collect:
            today = datetime.now(KST).date()
            fetched: list = []
            try:
                include_ofc = resolve_include_officetel(db)
                fetched = ChungyakCollector().fetch(include_officetel=include_ofc)
                res = ChungyakCollector.store(db, fetched)
                with_rate = sum(1 for n in fetched if n.cmpet_summary)
                print(f"[Chungyak] 수집: NEW={len(res['NEW'])} AMENDED={len(res['AMENDED'])} "
                      f"UNCHANGED={len(res['UNCHANGED'])} 경쟁률={with_rate}건 오피스텔포함={include_ofc}")
            except Exception as exc:  # stage isolation: LH / 실거래 stages still run
                logging.error("청약홈 수집 실패 (다른 단계는 계속): %s", type(exc).__name__)
                print(f"[Chungyak] 청약홈 수집 실패: {type(exc).__name__}")
            if not args.no_lh:
                run_lh_stage(db, today)
            if not args.no_market:
                run_market_stage(db, fetched, today)
            try:
                mapping = db.verify_source_mapping()
                print(f"[Chungyak] 원천 매핑 ok={mapping['ok']} 청약홈={mapping['applyhome_sources']}/"
                      f"{mapping['notices']} LH={mapping['lh_sources']}")
            except Exception as exc:
                logging.warning("원천 매핑 검증 실패: %s", type(exc).__name__)

        if args.dispatch:
            live = bool(args.confirm_live) and not args.dry_run
            token = resolve_bot_token()
            if live and not token:
                print("[Chungyak] BLOCKED: --confirm-live 이지만 봇 토큰이 설정되지 않았습니다.")
                return 2
            channel = ChungyakTelegramChannel(token=token if live else "", dry_run=not live)
            service = ChungyakAlertService(
                db=db, channel=channel, active_chat_ids_provider=_gate_provider(alerts_db),
                include_samples=False, dry_run=not live,
            )
            stats = service.run_tick(TriggerContext(args.trigger))
            mode = "LIVE" if live else "DRY-RUN"
            ref_chat = resolve_default_chat_id()
            print(f"[Chungyak] dispatch {mode} trigger={stats['trigger']} blocked={stats['blocked']} "
                  f"custom={stats['custom']} morning={stats['morning_bundle']} regular={stats['regular_daily']} "
                  f"planned={len(stats['planned'])} ref_chat_set={bool(ref_chat)}")
            if stats["blocked"]:
                return 3

        if args.watch_collect:
            run_watch_collect_stage(db, trigger=args.trigger)

        if args.watch_dispatch:
            rc = run_watch_dispatch_stage(db, alerts_db, db_path, live=bool(args.confirm_live) and not args.dry_run,
                                          trigger=args.trigger)
            if rc:
                return rc

        if args.poll:
            token = resolve_bot_token()
            channel = ChungyakTelegramChannel(token=token, dry_run=args.dry_run)

            def access(chat_id: str) -> bool:
                try:
                    return chat_id in load_active_chat_ids(alerts_db)
                except SubscriptionGateBlocked:
                    return False  # Fail-Closed

            bot = ChungyakInteractiveBot(db=db, channel=channel, access_checker=access)
            logging.info("Starting Chungyak Bot long-polling (dry_run=%s)", channel.dry_run)
            offset: Optional[int] = None
            while True:
                try:
                    for upd in channel.get_updates(offset=offset, timeout=20):
                        offset = int(upd["update_id"]) + 1
                        handle_poll_update(bot, upd)
                    if channel.dry_run:
                        logging.info("dry-run poll: no token -> exit")
                        break
                except KeyboardInterrupt:
                    break
                except Exception as exc:
                    logging.error("Polling error: %s", type(exc).__name__)
                    time.sleep(3.0)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
