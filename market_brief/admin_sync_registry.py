"""Admin Console sync registry (SSOT for Admin coverage of bot DB tables).

Every `CREATE TABLE IF NOT EXISTS <name>` declared in a `SCHEMA_SOURCES` file (market, travel, chungyak
sidecar) MUST appear in exactly one of:

- `ADMIN_SYNC_REGISTRY`: the table is surfaced in the Admin Console (API endpoint(s) + DB reader).
- `ADMIN_EXEMPT_TABLES`: the table is internal operational state, with an explicit non-empty reason.

`tests/test_admin_sync_contract.py` enforces this so that a new watch / delivery / prefs table cannot ship
without Admin visibility or a recorded exemption (see `.agents/rules/admin-sync.md`).
"""
from __future__ import annotations

from typing import Any

SCHEMA_SOURCES: tuple[str, ...] = (
    "market_brief/storage/db.py",
    "travel_brief/storage/db.py",
    "chungyak_brief/storage/db.py",
    "admission_brief/storage/db.py",
    # chungyak V2 additive tables: DDL lives in the domain modules, executed by ChungyakDatabase._init_schema.
    "chungyak_brief/lh_collector.py",
    "chungyak_brief/address_resolver.py",
    "chungyak_brief/market_data.py",
    "chungyak_brief/watch_radar.py",
    "silver_care/storage/db.py",
    "channel_hub/storage.py",
)

ADMIN_SYNC_REGISTRY: dict[str, dict[str, Any]] = {
    # --- Platform / subscription master data ---------------------------------------------------------
    "recipients": {
        "bot_id": "all",
        "admin_api": ["GET /api/recipients"],
        "db_reader": "MarketBriefDatabase.get_all_recipients",
        "description": "수신자 마스터(토픽별 구독·활성 상태) — 수신자 관리 탭",
    },
    "users": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/users"],
        "db_reader": "SubscriptionEngine.list_users_with_subscriptions",
        "description": "플랫폼 사용자(등급·상태·실명) — 사용자 탭",
    },
    "subscriptions": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/users", "GET /api/platform/matrix"],
        "db_reader": "SubscriptionEngine.list_users_with_subscriptions",
        "description": "사용자별 서비스 구독 관계 — 사용자 탭 구독 배지/매트릭스",
    },
    "tier_policies": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/tiers"],
        "db_reader": "SubscriptionEngine.get_tiers",
        "description": "등급 정책(최대 구독 서비스 수) — 플랫폼 개요",
    },
    "bots": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/bots"],
        "db_reader": "SubscriptionEngine.list_bots",
        "description": "서비스 레지스트리(토큰·활성 여부) — 서비스·발송 탭",
    },
    "upgrade_requests": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/upgrade-requests"],
        "db_reader": "SubscriptionEngine.get_upgrade_requests",
        "description": "등급 업그레이드 신청 — 승인 대기 큐",
    },
    "subscription_audit_logs": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/audit-logs", "GET /api/platform/users/{user_id}/history"],
        "db_reader": "SubscriptionEngine.list_audit_logs",
        "description": "플랫폼 감사 이력(구독·등급·관리자 조치) — 이력 센터 > 플랫폼 감사 이력",
    },
    "system_settings": {
        "bot_id": "brief_bot",
        "admin_api": ["GET /api/settings", "GET /api/platform/schedules"],
        "db_reader": "MarketBriefDatabase.get_setting",
        "description": "긴급 임계치·스케줄 설정 SSOT — 설정/스케줄 화면",
    },
    "bot_schedules_pending": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/schedules"],
        "db_reader": "MarketBriefDatabase.get_latest_schedule_journal",
        "description": "크론 스케줄 동기화 저널(PENDING/APPLIED/SYNC_FAILED) — 스케줄 화면 상태 표시",
    },
    "ops_watchdog_events": {
        "bot_id": "all",
        "admin_api": ["GET /api/platform/watchdog"],
        "db_reader": "MarketBriefDatabase.get_watchdog_events",
        "description": "24/7 운영 워치독 경보 원장(정시 누락·실패/미확인·중복·과거자료·워커/스케줄러 장애, 6h 쿨다운·복구 1회) — 대시보드 > 운영 점검",
    },
    # --- Regular broadcast delivery ledger ------------------------------------------------------------
    "delivery_batches": {
        "bot_id": "all",
        "admin_api": ["GET /api/history"],
        "db_reader": "MarketBriefDatabase.get_recent_jobs",
        "description": "정기/긴급 배치 마스터 — 이력 센터 > 서비스 발송 이력",
    },
    "delivery_jobs": {
        "bot_id": "all",
        "admin_api": ["GET /api/history"],
        "db_reader": "MarketBriefDatabase.get_recent_jobs",
        "description": "배치 실행 잡(성공/실패 카운트) — 이력 센터 > 서비스 발송 이력",
    },
    "delivery_job_recipients": {
        "bot_id": "all",
        "admin_api": ["GET /api/history/{job_id}/details", "GET /api/platform/users/{user_id}/history"],
        "db_reader": "MarketBriefDatabase.get_job_recipients",
        "description": "잡별 수신자 스냅샷 — 발송 상세 모달",
    },
    # --- Custom watches / custom deliveries / prefs (Admin Sync v1) ----------------------------------
    "market_volatility_watches": {
        "bot_id": "brief_bot",
        "admin_api": [
            "GET /api/platform/watches",
            "POST /api/platform/watches/{bot_id}/{watch_id}/deactivate",
            "GET /api/status",
        ],
        "db_reader": "MarketBriefDatabase.list_all_watches",
        "description": "시황 서비스 사용자 맞춤 변동성 감시 — 이력 센터 > 맞춤 발송 이력 > 맞춤 감시 현황",
    },
    "market_watch_deliveries": {
        "bot_id": "brief_bot",
        "admin_api": ["GET /api/platform/custom-deliveries", "GET /api/status"],
        "db_reader": "MarketBriefDatabase.list_custom_watch_deliveries",
        "description": "시황 서비스 맞춤 감시 발송 원장 — 이력 센터 > 맞춤 발송 이력",
    },
    "travel_price_watches": {
        "bot_id": "travel_bot",
        "admin_api": [
            "GET /api/platform/watches",
            "POST /api/platform/watches/{bot_id}/{watch_id}/deactivate",
            "GET /api/travel/status",
        ],
        "db_reader": "MarketBriefDatabase.list_all_watches",
        "description": "여행 서비스 목적지 특가 감시(nudge_muted 미도달 안내 끔 · is_paused 감시별 일시중지 포함) — 이력 센터 > 맞춤 발송 이력 > 맞춤 감시 현황",
    },
    "travel_watch_deliveries": {
        "bot_id": "travel_bot",
        "admin_api": ["GET /api/platform/custom-deliveries", "GET /api/travel/status"],
        "db_reader": "MarketBriefDatabase.list_custom_watch_deliveries",
        "description": "여행 서비스 특가(DROP/DAILY/NUDGE 미도달 안내) 발송 원장 — 이력 센터 > 맞춤 발송 이력",
    },
    "travel_user_prefs": {
        "bot_id": "travel_bot",
        "admin_api": ["GET /api/platform/watches", "GET /api/travel/status"],
        "db_reader": "MarketBriefDatabase.list_all_watches",
        "description": "여행 서비스 2-Track 선호(정기 ON/OFF·특가 일시중지) — 맞춤 감시·선호 현황",
    },
    "travel_advisory_snapshots": {
        "bot_id": "travel_bot",
        "admin_api": ["GET /api/travel/status"],
        "db_reader": "MarketBriefDatabase.list_travel_info_snapshots",
        "description": "여행 서비스 MOFA·IIAC·날씨 공공정보 캐시와 만료 상태 — 여행 정보 현황",
    },
    "travel_info_deliveries": {
        "bot_id": "travel_bot",
        "admin_api": ["GET /api/travel/status"],
        "db_reader": "MarketBriefDatabase.list_travel_info_deliveries",
        "description": "여행 서비스 공공정보 요약·경보 발송 원장(SENT/UNKNOWN 멱등성) — 여행 정보 현황",
    },
    "kids_content_catalog": {
        "bot_id": "kids_bot",
        "admin_api": ["GET /api/kids/catalog", "POST /api/kids/catalog/import"],
        "db_reader": "KidsCompassDatabase.list_catalog_items",
        "description": "키즈 놀이·발달·먹거리 콘텐츠 카탈로그 — 관리자 조회·JSON 임포트",
    },
    "kids_collect_runs": {
        "bot_id": "kids_bot",
        "admin_api": ["GET /api/kids/collect-runs"],
        "db_reader": "KidsCompassDatabase.list_collect_runs",
        "description": "키즈 공공기관 OpenAPI 수집 실행 이력 — 관리자 수집 상태·건수·오류 조회",
    },
    # --- Chungyak bot (sidecar `chungyak_brief.sqlite3`, read-only from Admin) -------------------------
    "chungyak_notices": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/notices", "GET /api/chungyak/calendar", "GET /api/chungyak/listings"],
        "db_reader": "MarketBriefDatabase.list_chungyak_notices",
        "description": "청약 서비스 청약홈 공고(정정 revision·content_hash) — 맞춤 발송 이력 > 청약 알림 현황",
    },
    "chungyak_user_profiles": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/watches"],
        "db_reader": "MarketBriefDatabase.list_chungyak_user_profiles",
        "description": "청약 서비스 사용자 맞춤 자격 조건(마스킹 chat_id) — 맞춤 발송 이력 > 청약 알림 현황",
    },
    "chungyak_regular_subs": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/subscribers"],
        "db_reader": "MarketBriefDatabase.list_chungyak_regular_subs",
        "description": "청약 서비스 08:00 정기 다이제스트 구독(PII, Fail-Closed 토큰) — 청약 알림 현황",
    },
    "chungyak_deliveries": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/deliveries"],
        "db_reader": "MarketBriefDatabase.list_chungyak_deliveries",
        "description": "청약 서비스 발송 원장(CUSTOM_MATCH/REGULAR_DAILY, QUEUED_MORNING vs UNKNOWN) — 청약 알림 현황",
    },
    # --- Chungyak V2 (실거래가 + LH 보완 수집), same read-only sidecar --------------------------------------
    "chungyak_notice_sources": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/sources"],
        "db_reader": "MarketBriefDatabase.list_chungyak_sources",
        "description": "청약 서비스 원천 공고(APPLYHOME 1:1 매핑 · LH:{PAN_ID} program_type · 알림정책 SUPPRESS_INITIAL_BACKFILL/HOLD_PENDING_OPT_IN) — 청약 알림 현황 > V2 원천",
    },
    "chungyak_canonical_projects": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/projects"],
        "db_reader": "MarketBriefDatabase.list_chungyak_projects",
        "description": "청약 서비스 표시용 논리 프로젝트(원천 묶음 · MERGED/SINGLE, 발송키 아님) — 청약 알림 현황 > V2 원천",
    },
    "chungyak_address_resolutions": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/address-resolutions"],
        "db_reader": "MarketBriefDatabase.list_chungyak_address_resolutions",
        "description": "청약 서비스 주소→LAWD_CD 해석(PENDING/EXACT/SIGUNGU_ONLY/AMBIGUOUS/UNKNOWN) — 청약 알림 현황 > 실거래가",
    },
    "chungyak_lawd_codes": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/market-health"],
        "db_reader": "MarketBriefDatabase.get_chungyak_market_health",
        "description": "청약 서비스 버전 관리 정적 법정동(LAWD_CD) 참조표(버전·행수) — 청약 알림 현황 > 실거래가 상태",
    },
    "chungyak_market_stats": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/market-summaries", "GET /api/chungyak/listings"],
        "db_reader": "MarketBriefDatabase.list_chungyak_market_summaries",
        "description": "청약 서비스 공고별 실거래 매매·전월세 Decimal 통계(FRESH/STALE/UNAVAILABLE · 전세가율 COMPUTED만) — 청약 알림 현황 > 실거래가",
    },
    # --- Chungyak 주거 통합 레이더 V1 (DDL `chungyak_brief/watch_radar.py`), same read-only sidecar ------------
    "chungyak_watch_rules": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/watch-rules"],
        "db_reader": "MarketBriefDatabase.list_chungyak_watch_rules",
        "description": "청약 서비스 주거 레이더 감시 규칙(APT/REGION · aptSeq · ±2㎡ · 예산 · rule_version · backfill NONE, 마스킹 chat_id) — 청약 알림 현황 > 주거 레이더",
    },
    "chungyak_market_observations": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/watch-observations"],
        "db_reader": "MarketBriefDatabase.list_chungyak_watch_observations",
        "description": "청약 서비스 주거 레이더 매매 실거래 관측 SSOT(source_row_key · ACTIVE/REVOKED 공식 해제만) — 청약 알림 현황 > 주거 레이더",
    },
    "chungyak_watch_events": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/watch-events"],
        "db_reader": "MarketBriefDatabase.list_chungyak_watch_events",
        "description": "청약 서비스 주거 레이더 이벤트(BUDGET_BELOW/NEW_HIGH/SHARP_DROP · FRESH 전용 · 멱등키 · QUEUED_MORNING/WINDOW_MISSED) — 청약 알림 현황 > 주거 레이더",
    },
    "chungyak_watch_deliveries": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/watch-deliveries"],
        "db_reader": "MarketBriefDatabase.list_chungyak_watch_deliveries",
        "description": "청약 서비스 주거 레이더 발송 원장(하루 3슬롯 quota · SENT/UNKNOWN/FAILED, chungyak_deliveries와 분리) — 청약 알림 현황 > 주거 레이더",
    },
    "chungyak_market_collection_runs": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/chungyak/watch-health"],
        "db_reader": "MarketBriefDatabase.get_chungyak_watch_health",
        "description": "청약 서비스 주거 레이더 수집 배치 manifest(RUNNING/FRESH/STALE/UNAVAILABLE/ERROR · 초기백필) — 청약 알림 현황 > 주거 레이더 상태",
    },
    # --- SilverCare (sidecar `silver_care.sqlite3`, read-only aggregate from Admin) -------------------
    "silver_benefits": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 혜택 카탈로그(CURATED 1~31 + GOV24_API 보조금24 수집 · review_status · 신청기한) — 대시보드 > 실버케어 현황",
    },
    "silver_parents": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 부모 프로필 수(1-클릭 전국/지역 승격/생월 입력) 집계 — 대시보드 > 실버케어 현황",
    },
    "silver_missions": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 자녀 대리신청 미션 상태별 집계 — 대시보드 > 실버케어 현황",
    },
    "silver_bookmarks": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 찜한 혜택 수 집계 — 대시보드 > 실버케어 현황",
    },
    "silver_dispatch_log": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 주간(weekly:)·스마트(smart:) 발송 원장 키별 성공 집계 — 대시보드 > 실버케어 현황",
    },
    "silver_benefit_exclusions": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 영구 제외(NOT_ELIGIBLE/REJECTED/DO_NOT_SUGGEST) 사유별 집계 — 대시보드 > 실버케어 현황",
    },
    "silver_gov24_sync_runs": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 보조금24 OpenAPI 동기화 실행 이력(SUCCESS/FAILED/SKIPPED_NO_API_KEY) — 대시보드 > 실버케어 현황",
    },
    "silver_notification_events": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/silver/overview"],
        "db_reader": "MarketBriefDatabase.get_silver_overview",
        "description": "실버케어 서비스 스마트 알림 이벤트 원장(D-7·신규 공고·연령 마일스톤·미션 리마인드, PENDING/DISPATCHED) — 대시보드 > 실버케어 현황",
    },
    # --- Admission personalized push state ----------------------------------------------------------
    "admission_subscribers": {
        "bot_id": "admission_bot",
        "db_file": "alerts.sqlite3",
        "admin_api": ["GET /api/admission/subscribers"],
        "db_reader": "AdmissionDatabase.list_subscribers",
        "description": "입시 서비스 활성/비활성 구독자와 세 스트림 선호도",
    },
    "admission_events": {
        "bot_id": "admission_bot",
        "db_file": "alerts.sqlite3",
        "admin_api": ["GET /api/admission/events"],
        "db_reader": "AdmissionDatabase.list_all_events",
        "description": "입시 설명회·박람회·정책 이벤트 원장",
    },
    "admission_dispatch_logs": {
        "bot_id": "admission_bot",
        "db_file": "alerts.sqlite3",
        "admin_api": ["GET /api/admission/status"],
        "db_reader": "AdmissionDatabase.personalized_ack_summary",
        "description": "입시 맞춤 발송 슬롯의 SENT/UNKNOWN/FAILED 상태 요약",
    },
    "admission_card_acks": {
        "bot_id": "admission_bot",
        "db_file": "alerts.sqlite3",
        "admin_api": ["GET /api/admission/status", "GET /api/admission/subscribers"],
        "db_reader": "AdmissionDatabase.personalized_ack_summary",
        "description": "학부모별 맞춤 카드 확인(ACK) 요약",
    },
    "admission_content_sent_history": {
        "bot_id": "admission_bot",
        "db_file": "alerts.sqlite3",
        "admin_api": ["GET /api/admission/status", "GET /api/admission/subscribers"],
        "db_reader": "AdmissionDatabase.personalized_ack_summary",
        "description": "성공한 카드·이벤트의 스트림별 재발송 방지 이력 요약",
    },
    # --- Group A 1:N Channel Hub (sidecar `channel_hub.sqlite3`; reads read-only, pause/resume via hub DB) -----
    "channel_config": {
        "bot_id": "channel_hub",
        "db_file": "channel_hub.sqlite3",
        "admin_api": [
            "GET /api/channel-hub/channels",
            "POST /api/channel-hub/channels/{channel_key}/pause",
            "POST /api/channel-hub/channels/{channel_key}/resume",
        ],
        "db_reader": "MarketBriefDatabase.list_channel_hub_channels",
        "description": "1:N 채널 허브 Group A 채널 설정(일시중지·daily_cap 50·조용한 시간 22:00~08:00·간격) — 대시보드 > 1:N 채널 허브",
    },
    "channel_items": {
        "bot_id": "channel_hub",
        "db_file": "channel_hub.sqlite3",
        "admin_api": ["GET /api/channel-hub/items", "GET /api/channel-hub/preview/{channel_key}/{slug}"],
        "db_reader": "MarketBriefDatabase.list_channel_hub_items",
        "description": "1:N 채널 허브 게시 아이템(slug·content_revision·content_hash) 및 발송 없는 미리보기 — 대시보드 > 1:N 채널 허브",
    },
    "channel_deliveries": {
        "bot_id": "channel_hub",
        "db_file": "channel_hub.sqlite3",
        "admin_api": ["GET /api/channel-hub/deliveries"],
        "db_reader": "MarketBriefDatabase.list_channel_hub_deliveries",
        "description": "1:N 채널 허브 발송 원장(AUTO_LIVE/DEMO/DRY_RUN/ADMIN_PREVIEW · SENT/FAILED/UNKNOWN 종결) — 대시보드 > 1:N 채널 허브",
    },
    "channel_delivery_events": {
        "bot_id": "channel_hub",
        "db_file": "channel_hub.sqlite3",
        "admin_api": ["GET /api/channel-hub/delivery-events"],
        "db_reader": "MarketBriefDatabase.list_channel_hub_delivery_events",
        "description": "1:N 채널 허브 발송 상태 전이 이벤트(PENDING→SENDING→SENT/FAILED/UNKNOWN) — 대시보드 > 1:N 채널 허브",
    },
    "channel_reactions": {
        "bot_id": "channel_hub",
        "db_file": "channel_hub.sqlite3",
        "admin_api": ["GET /api/channel-hub/reactions"],
        "db_reader": "MarketBriefDatabase.list_channel_hub_reactions",
        "description": "1:N 채널 허브 채널 게시물 이모지 반응 스냅샷 — 대시보드 > 1:N 채널 허브",
    },
    "channel_funnel_counts": {
        "bot_id": "channel_hub",
        "db_file": "channel_hub.sqlite3",
        "admin_api": ["GET /api/channel-hub/funnel"],
        "db_reader": "MarketBriefDatabase.list_channel_hub_funnel_counts",
        "description": "1:N 채널 허브 CTA 딥링크 유입(slug·KST 일자별 진입 수) — 대시보드 > 1:N 채널 허브",
    },
}

# Admin endpoints exposing raw chat_id lists (PII): token is REQUIRED (503 when ADMIN_API_TOKEN is unset).
ADMIN_FAIL_CLOSED_PII_APIS: tuple[str, ...] = ("GET /api/chungyak/subscribers",)

ADMIN_USER_CONTEXT_REGISTRY: dict[str, dict[str, Any]] = {
    "admission_subscribers": {
        "bot_id": "admission_bot",
        "db_file": "alerts.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "입시 서비스 사용자의 대상 학년·지역 및 활성 구독 설정",
    },
    "kids_user_profiles": {
        "bot_id": "kids_bot",
        "db_file": "kids_compass.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "자녀 서비스 사용자 지역·주말·D-day 알림 맞춤 설정",
    },
    "kids_children": {
        "bot_id": "kids_bot",
        "db_file": "kids_compass.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "자녀 서비스 사용자별 등록 자녀 및 주요 자녀 정보",
    },
    "kids_pregnancy_profiles": {
        "bot_id": "kids_bot",
        "db_file": "kids_compass.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "자녀 서비스 임신 프로필의 태명·출산 예정일 설정",
    },
    "kids_dose_timers": {
        "bot_id": "kids_bot",
        "db_file": "kids_compass.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "자녀 서비스 복약 알림 중 PENDING·IN_FLIGHT 타이머 현황",
    },
    "yolo_users": {
        "bot_id": "yolo_bot",
        "db_file": "yolo_brief.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "여가 서비스 사용자의 아키타입·프로필 진행 상태",
    },
    "silver_parents": {
        "bot_id": "silver_bot",
        "db_file": "silver_care.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "실버케어 서비스 사용자의 부모 대상자별 맞춤 프로필",
    },
    "chungyak_user_profiles": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "청약 서비스 사용자의 거주지·선호지역·무주택·분양가/면적 맞춤 조건 (read-only sidecar)",
    },
    "chungyak_regular_subs": {
        "bot_id": "chungyak_bot",
        "db_file": "chungyak_brief.sqlite3",
        "admin_api": ["GET /api/platform/users/{user_id}/bot-context"],
        "db_reader": "MarketBriefDatabase.get_user_bot_context",
        "description": "청약 서비스 사용자의 정기 다이제스트 구독 ON/OFF·유형·면적 필터 (read-only sidecar)",
    },
}

ADMIN_EXEMPT_TABLES: dict[str, str] = {
    "alert_reservations": "정기/긴급 발송 멱등성 예약 키(REGULAR:/URGENT:) — 결과는 delivery_jobs로 이미 노출되는 내부 락 상태",
    "delivery_audit_logs": "레거시 채널 단위 발송 로그(구 AlertStore 호환) — 신규 원장(delivery_job_recipients)으로 대체됨",
    "system_config_history": "설정 변경 버전 이력(append-only) — 운영 롤백 추적용 내부 저널, 현재 값은 system_settings로 노출",
    "telegram_sync_state": "텔레그램 getUpdates offset 싱글톤 — 폴링 커서 내부 상태",
    "travel_watch_tick_leases": "여행 감시 tick 싱글톤 리스(manager vs cron 교차 프로세스 가드) — 단명 락 상태",
    "chungyak_market_cache": "청약 서비스 실거래가 원본 XML 캐시(TTL·negative cache·rate-limit 방어) — 원문 비노출 내부 캐시, 상태 집계만 GET /api/chungyak/market-health로 노출",
    "silver_sessions": "실버케어 서비스 위저드 임시 draft_json·주간 알림 opt-in 싱글톤(채팅별 UI 세션 상태) — 사용자 데이터 원장 아님, 구독 대상은 silver_parents 집계로 노출",
    "admission_push_messages":"입시 서비스 텔레그램 message_id→카드 item_ids 매핑(다중 ACK 버튼 상태 추적) — 결과는 admission_card_acks로 노출되는 내부 상태",
    "channel_hub_leases": "Publisher와 reaction poller의 단일 실행 lease용 내부 운영 락",
    "channel_hub_poll_state": "전용 channel bot getUpdates offset용 내부 cursor이며 사용자 데이터가 아님",
}


def all_registered_tables() -> set[str]:
    return set(ADMIN_SYNC_REGISTRY) | set(ADMIN_EXEMPT_TABLES)
