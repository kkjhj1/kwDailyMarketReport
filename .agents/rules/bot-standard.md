---
description: "신규 봇 생성 및 기존 봇 개편 시 필수 준수해야 하는 아키텍처·메뉴 IA·UI·Runner·안전 표준 템플릿"
trigger: "glob"
globs: "**/*_bot_runner.py, **/interactive*.py, **/models.py, **/storage/db.py, **/channels/telegram*.py, market_brief/multi_bot_manager.py, market_brief/channels/tg_ui_style.py, market_brief/channels/http_keepalive.py"
---

# 신규 봇 표준 템플릿 및 플랫폼 규격 ([BOT-STD])

> 목적: 신규 봇 생성 및 기존 봇 개편 시 동일한 사용자 경험(메뉴·버튼)과 운영 안전성(무오염·멱등·재시도·관리자 연동)을 강제한다.

## [BOT-STD-01] 표준 패키지 구조
- 실행 진입점: `<bot>_bot_runner.py` (루트)
- 도메인 패키지 `<pkg>/`:
  - `models.py` (데이터 모델·상수)
  - `storage/db.py` (SQLite 사이드카 DB 및 멱등 발송 원장)
  - `channels/telegram.py` (카드 렌더러·HTTP keep-alive 전송)
  - `interactive.py` (명령어·콜백 핸들러 및 키보드 빌더)

## [BOT-STD-02] 표준 명령어 & 메뉴 IA 계약
- 명령·홈 IA는 봇별 SSOT(`OFFICIAL_BOT_COMMANDS` / 렌더러)를 기준으로 관리한다.
- 모든 봇은 `/start`·`/help`를 공통 필수로 포함하고, **신규 봇 및 개편 봇**은 `OFFICIAL_BOT_COMMANDS` **최대 7개**(공통 4개 `/start`, `/menu`, `/settings`, `/help` + 도메인 단축키 최대 3개)를 따른다(기존 레거시 예외는 개편 시 점진 정렬).
  - `/start`: 최초 진입 시 온보딩, 재방문 시 홈
  - `/menu`: 항상 메인 홈 화면 (idempotent)
  - `/settings`: 프로필·지역·알림 설정 전용 화면 (fallback 금지)
  - `/help`: 이용 안내·문의·홈 이동 전용 화면 (fallback 금지)
- 등록된 모든 명령은 실제 런타임 핸들러가 존재해야 하며, 신규·개편 봇의 홈 키보드 Blueprint는 **최대 4행**으로 구성한다(`1~2행` 핵심 도메인 행동 최대 4개 / `3행` 내 정보·알림 · `⚙️ 설정·더보기` / `4행` `❓ 도움말` · `🧭 통합 메뉴봇` `NAV_PORTAL`; 부가기능은 더보기로 분리).

## [BOT-STD-03] 공통 UI & 버튼 계약 (`tg_ui_style.py`)
- 모든 인라인 버튼·URL 버튼·footer·페이지네이션·확인 행은 `market_brief/channels/tg_ui_style.py`의 `tg_btn`, `tg_url_btn`, `tg_footer`, `tg_pager`, `tg_confirm_row`, `tg_fit_rows` 및 `NAV_*` 상수를 사용한다.
- `callback_data`는 UTF-8 **1~64바이트**를 생성 시점에 fail-fast 검증한다(`[:64]` silent truncation 금지, `[TG-04]`).
- 360px 모바일 폭 제한(1열 `34u`, 2열 `16u`, 3열 `10u`, 4~5열 `6u`, 최대 5열; `test_button_width_guard.py`로 검증)과 연결 웹 리포트 터치 타깃 **44px 이상**(`web-report-ui.md`)을 준수한다.
- 파괴적 액션(삭제·구독해지·초기화)은 반드시 `tg_confirm_row` 2단계 확인을 거친다.

## [BOT-STD-04] CLI Runner & 무오염 계약 (`[VERIFY-02]`, `[PROD-LIVE]`)
- 모든 `*_bot_runner.py`는 `--demo`(무토큰 `:memory:` 데모), `--dry-run`(실발송 **및 운영 DB 상태 변경 금지**), `--db-path`, `--poll`, `--dispatch-*` 표준 플래그를 지원한다.
- 정기 푸시는 `delivery_batches.batch_key` + `delivery_jobs` + `delivery_job_recipients(job_id, chat_id)` SSOT 멱등 원장(`SENT`/`FAILED`/`UNKNOWN`)과 정시 윈도우 가드를 구현하며, 서비스 재기동 시 보상 발송을 금지한다.
- `/stop` 또는 해지 시 도메인 설정 비활성화와 함께 플랫폼 `subscriptions` 해지 및 `SubscriptionEngine`의 `subscription_audit_logs` 기록까지 보장한다.

## [BOT-STD-05] 통신 & API 키 표준
- Telegram 전송은 `http_keepalive`, `429` Retry-After 백오프, 일시 네트워크 오류(`Errno 101`/5xx·유휴 소켓 단절) 재시도, `403` 차단 사용자 자동 정리를 포함한다.
- 단, **`TimeoutError`는 중복 발송 방지를 위해 재시도 없이 `UNKNOWN`으로 격리**한다(`telegram-safety.md` `[TG-05]`).
- 공공데이터포털(`data.go.kr`) OpenAPI는 신규 `.env` 변수를 추가하지 않고 공통 상수 `DATA_GO_KR_SERVICE_KEY` 1개만 기본 사용한다.

## [BOT-STD-06] 플랫폼 통합 & 검증 게이트 (`[ADMIN-SYNC-05]`)
- 신규 봇 추가 및 개편 시 `@KwMenu_bot`(`multi_bot_manager.py` · `portal_hub`), `schedule_manager.py`, `run_cron.sh`, `admin_sync_registry.py`, `admin_server.py`, `market_brief/admin_ui.py`(API·DB reader·발송 스튜디오)를 `[ADMIN-SYNC-05]` 체크리스트에 따라 동시 점검·등록한다.
- 계약 테스트(`tests/test_button_width_guard.py`, `tests/test_all_menus_exhaustive.py`, `tests/test_admin_sync_contract.py`) 대상 목록에 신규 봇을 편입해 통과해야 한다.
