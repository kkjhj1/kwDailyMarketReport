---
description: "봇 DB 테이블·발송 채널·스케줄 잡 변경 시 관리자 콘솔(Admin) 동기화 의무 및 예외 등록 규약"
trigger: "glob"
globs: "**/storage/db.py, **/*_bot_runner.py, market_brief/admin_sync_registry.py, admin_server.py, market_brief/admin_ui.py, market_brief/briefing_scheduler.py, market_brief/schedule_manager.py, market_brief/multi_bot_manager.py, market_brief/briefing_service.py, market_brief/bot_visibility.py, market_brief/subscription_engine.py, portal_hub/*.py, run_cron.sh"
---

# 관리자 콘솔 동기화 규약 ([ADMIN-SYNC])

> 목적: 봇에 신규 감시·발송·선호 기능이 추가됐는데 관리자 페이지에서 보이지 않는 "Admin Drift"를 차단한다.

## [ADMIN-SYNC-01] 적용 대상 (L2 이상)
- 봇 DB 테이블 추가·변경: 특히 `*_watches`, `*_deliveries`, `*_prefs`, 그 외 사용자별 상태/원장 테이블
- 신규 발송 채널(맞춤 알림·특가·긴급 등) 또는 신규 정기/스케줄 잡
- 신규 봇(INFO/MENU)은 봇 시드·공개 가시성과 메뉴봇(@KwMenu_bot)의 카탈로그·명령어·구독 온보딩/미리보기·업데이트 라우팅을 함께 연결한다.
- 동시에 관리자 목록·발송 스튜디오(프리셋/렌더러/대상)·스케줄 카탈로그 및 `run_cron.sh` 실행 경로를 연결한다.
- 봇 전용 DB 테이블 추가 시 `admin_sync_registry.py`에 `admin_api`·`db_reader`·설명을 등록하고 계약 테스트를 갱신한다. 단순 `bots` 행 추가는 기존 `bots` 레지스트리로 갈음한다.

## [ADMIN-SYNC-02] Phase 1 감사 의무
- 위 변경은 Phase 1 GPT 감사(`scratch/gpt_architecture*.md`)에서 **Admin Console 커버리지**를 반드시 판정한다.
  - 조회 API(`admin_server.py`) + UI 노출 위치(`market_brief/admin_ui.py`) + DB 리더 메서드
- 감사 산출물에 Admin 커버리지 판정이 없으면 `AUDIT_INCOMPLETE` — 계획 승인 요청·Phase 2 착수 금지.

## [ADMIN-SYNC-03] 레지스트리 등록 (SSOT)
- `market_brief/admin_sync_registry.py`에 둘 중 하나로 반드시 등록한다.
  - `ADMIN_SYNC_REGISTRY`: `admin_api`, `db_reader`, 비어 있지 않은 `description`
  - `ADMIN_EXEMPT_TABLES`: 내부 운영 상태(락·리스·offset·append-only 저널 등)만 허용, **비어 있지 않은 구체적 사유** 필수
- `tests/test_admin_sync_contract.py`가 `CREATE TABLE` 전수 대조로 강제한다. 테스트를 우회(삭제/skip/assert 축소)하는 변경은 금지.

## [ADMIN-SYNC-04] Admin 구현 불변조건
- Admin은 `MarketBriefDatabase`만 생성한다. 타 봇 DB 클래스(`TravelBriefDatabase` 등)를 Admin에서 생성 금지(빈 DB에 테이블을 만들어 버림).
- 타 봇 테이블 조회는 `_table_exists()` 가드 필수: 테이블 부재 시 `200` + 빈 목록 / `0` 카운트.
- Decimal TEXT 수치는 `float()` 변환 금지(`Decimal(str(v))`), UI에서도 `Number()` 재변환 금지.
- 기존 응답 필드는 additive로만 확장(제로 브레이킹). PII 포함 목록·변경 API는 `verify_admin_token`, 변경 시 `sub_engine.log_audit(...)`.
- UI는 `esc()` 처리 + `data-*` & `addEventListener`(inline JS 값 삽입 금지), 360px 무오버플로우·44px 터치 타깃(`web-report-ui.md`).
- Admin 조치(비활성화 등)는 사용자에게 텔레그램 실발송을 유발하지 않는다([PROD-LIVE]).

## [ADMIN-SYNC-05] 신규 봇 통합 체크리스트
신규 봇 또는 기존 봇의 채널·스케줄·DB·가시성을 변경할 때 아래 항목을 모두 확인하며, 해당되지 않는 항목도 `N/A` 사유를 기록한다.
- 봇 Runner, 봇 식별자, 공개 가시성 및 구독 상태
- 신규 DB 테이블 또는 컬럼
- `admin_sync_registry.py`의 `admin_api`, `db_reader`, `description`
- Admin API, Admin UI, DB reader 및 계약 테스트
- 발송 채널, 프리셋, 렌더러, 대상 및 발송 스튜디오
- 스케줄 카탈로그(`schedule_manager.py`)와 `run_cron.sh` 실행 경로
- 메뉴봇 `@KwMenu_bot` 및 `multi_bot_manager.py`: 봇 카탈로그 · 명령어/메뉴 항목 · 구독 온보딩 · 미리보기 · 업데이트 라우팅
- Phase 1 GPT 감사 문서에 Admin Console 영향 범위가 포함되었는지
- 최종 diff와 관련 계약 테스트가 일치하는지
