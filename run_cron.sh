#!/usr/bin/env bash
APP_DIR="/home/ubuntu/kwDailyMarketReport"
cd "$APP_DIR" || exit 1

# .env 환경변수 로드
if [ -f "$APP_DIR/.env" ]; then
    set -a
    source "$APP_DIR/.env"
    set +a
fi

TASK="$1"
LOG_FILE="$APP_DIR/logs/${TASK}_$(date +\%Y\%m\%d).log"

# [DR] DR_SCHEDULER_MODE mutual exclusion (unset = legacy dual-path behaviour, unchanged).
#   internal -> brief_bot tasks belong to the in-process daemon: refuse them here.
#   external -> OS cron / DR supervisor owns every task.
#   disabled -> nothing runs.   any other value -> fail-closed.
DR_MODE="$(printf '%s' "${DR_SCHEDULER_MODE:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
if [ -n "$DR_MODE" ] && [ "$DR_MODE" != "internal" ] && [ "$DR_MODE" != "external" ] && [ "$DR_MODE" != "disabled" ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] ABORT $TASK: invalid DR_SCHEDULER_MODE='$DR_SCHEDULER_MODE' (fail-closed)" >> "$LOG_FILE"
    exit 2
fi
if [ "$DR_MODE" = "disabled" ]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $TASK: DR_SCHEDULER_MODE=disabled" >> "$LOG_FILE"
    exit 0
fi
if [ "$DR_MODE" = "internal" ]; then
    if [ "$TASK" = "market_auto" ] || [ "$TASK" = "market_morning" ] || [ "$TASK" = "market_closing" ] || [ "$TASK" = "market_check_urgent" ]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $TASK: DR_SCHEDULER_MODE=internal (internal daemon owns it)" >> "$LOG_FILE"
        exit 0
    fi
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Starting task: $TASK" >> "$LOG_FILE"

case "$TASK" in
    market_auto)
        "$APP_DIR/venv/bin/python" telegram_bot_runner.py --auto-schedule --live-naver >> "$LOG_FILE" 2>&1
        ;;
    market_morning)
        "$APP_DIR/venv/bin/python" telegram_bot_runner.py --send-now morning --live-naver >> "$LOG_FILE" 2>&1
        ;;
    market_closing)
        "$APP_DIR/venv/bin/python" telegram_bot_runner.py --send-now closing --live-naver >> "$LOG_FILE" 2>&1
        ;;
    market_check_urgent)
        "$APP_DIR/venv/bin/python" telegram_bot_runner.py --check-urgent --live-naver >> "$LOG_FILE" 2>&1
        ;;
    travel_weekly)
        "$APP_DIR/venv/bin/python" travel_bot_runner.py --live-naver --send-brief >> "$LOG_FILE" 2>&1
        ;;
    travel_watches)
        # 여행 특가 알림 tick: OS cron 전용 (multibot.service 기동 시 자동 실행 금지 [PROD-LIVE])
        "$APP_DIR/venv/bin/python" travel_bot_runner.py --check-watches --live-naver >> "$LOG_FILE" 2>&1
        ;;
    travel_info)
        "$APP_DIR/venv/bin/python" travel_bot_runner.py --check-info >> "$LOG_FILE" 2>&1
        ;;
    admission_collect)
        "$APP_DIR/venv/bin/python" admission_bot_runner.py --collect >> "$LOG_FILE" 2>&1
        ;;
    admission_weekly)
        "$APP_DIR/venv/bin/python" admission_bot_runner.py --collect >> "$LOG_FILE" 2>&1
        "$APP_DIR/venv/bin/python" admission_bot_runner.py --dispatch-personalized --stream weekly --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    admission_dday)
        "$APP_DIR/venv/bin/python" admission_bot_runner.py --dispatch-personalized --stream dday --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    admission_policy)
        # 공식 정책 공지 맞춤 발송: 수집 선행 → 주 1회 사용자별 claim(briefing_id) — 보상 재발송 금지 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" admission_bot_runner.py --collect >> "$LOG_FILE" 2>&1
        "$APP_DIR/venv/bin/python" admission_bot_runner.py --dispatch-personalized --stream policy --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    kids_milestone)
        "$APP_DIR/venv/bin/python" kids_bot_runner.py --dispatch-milestone --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    kids_weekend)
        "$APP_DIR/venv/bin/python" kids_bot_runner.py --dispatch-weekend --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    kids_dday)
        "$APP_DIR/venv/bin/python" kids_bot_runner.py --dispatch-dday --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    kids_collect)
        "$APP_DIR/venv/bin/python" kids_bot_runner.py --collect-openapi >> "$LOG_FILE" 2>&1
        ;;
    kids_dday_daily)
        "$APP_DIR/venv/bin/python" kids_bot_runner.py --dispatch-dday-daily --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    chungyak_collect)
        "$APP_DIR/venv/bin/python" chungyak_bot_runner.py --collect >> "$LOG_FILE" 2>&1
        ;;
    chungyak_dispatch)
        # 정시 윈도우(08:00 <= now < 08:15) 판정은 chungyak 서비스가 강제 — 윈도우 밖 보상 발송 금지 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" chungyak_bot_runner.py --dispatch --confirm-live --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    chungyak_watch_collect)
        # 주거 레이더 수집·판정 전용 (Telegram 호출 없음). FRESH 배치에서만 이벤트 생성 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" chungyak_bot_runner.py --watch-collect --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    chungyak_watch_dispatch)
        # 08:00 <= now < 08:15 KST 윈도우·하루 3건 quota는 WatchRadar가 강제 — 윈도우 밖 보상 발송 금지 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" chungyak_bot_runner.py --watch-dispatch --confirm-live --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    silver_weekly)
        "$APP_DIR/venv/bin/python" silver_bot_runner.py --dispatch-weekly >> "$LOG_FILE" 2>&1
        ;;
    silver_collect)
        "$APP_DIR/venv/bin/python" silver_bot_runner.py --collect-gov24 >> "$LOG_FILE" 2>&1
        ;;
    silver_smart_dispatch)
        # 정시 윈도우(07:50 <= now < 08:05 KST)는 silver_bot_runner가 강제 — 윈도우 밖 보상 발송 금지 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" silver_bot_runner.py --dispatch-smart --confirm-live >> "$LOG_FILE" 2>&1
        ;;
    yolo_weekly)
        "$APP_DIR/venv/bin/python" yolo_bot_runner.py --dispatch-weekly >> "$LOG_FILE" 2>&1
        ;;
    channel_brief_am)
        # Group A 시황 채널 모닝: 08:00 <= now < 08:15 KST 윈도우·15분 stale sweep은 runner가 강제 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" channel_publisher_runner.py --collect-and-publish --channel brief_ch --slot am --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    channel_brief_pm)
        # Group A 시황 채널 마감: 15:40 <= now < 15:55 KST 윈도우 밖 보상 게시 금지 [PROD-LIVE]
        "$APP_DIR/venv/bin/python" channel_publisher_runner.py --collect-and-publish --channel brief_ch --slot pm --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    channel_travel_deal)
        # Group A 트래블 채널: LIVE_SSE + FRESH 실시간 특가만 게시 (추정가·LIVE_PG·STALE 제외)
        "$APP_DIR/venv/bin/python" channel_publisher_runner.py --collect-and-publish --channel travel_ch --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    channel_chungyak_daily)
        # Group A 청약 채널 아침: is_sample=0 공고만, 신규/D-1 네임스페이스 분리
        "$APP_DIR/venv/bin/python" channel_publisher_runner.py --collect-and-publish --channel chungyak_ch --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    channel_chungyak_check)
        "$APP_DIR/venv/bin/python" channel_publisher_runner.py --collect-and-publish --channel chungyak_ch --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    channel_reactions_poll)
        # 리액션 수집 전용 (CHANNEL_BOT_TOKEN getUpdates, message_reaction_count만). deleteWebhook·발송 없음
        "$APP_DIR/venv/bin/python" channel_reaction_poller.py --poll --trigger CRON_TICK >> "$LOG_FILE" 2>&1
        ;;
    *)
        echo "Unknown task: $TASK" >> "$LOG_FILE"
        exit 1
        ;;
esac

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Finished task: $TASK" >> "$LOG_FILE"
