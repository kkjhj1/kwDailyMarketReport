from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, datetime, timedelta

import pytest

from admin_server import create_admin_app
from kids_compass.channels.telegram import SafeTelegramDispatcher
from kids_compass.collector import seed_all
from kids_compass.interactive_bot import (
    STREAM_DDAY,
    STREAM_DDAY_OPEN,
    booking_entity_id,
    build_daily_open_dday_push_messages,
    build_dday_push_messages,
)
from kids_compass.models import BookingEvent
from kids_compass.storage.db import KidsCompassDatabase, resolve_kids_db_path


TODAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 19, 9, 0)


class Channel:
    def __init__(self, error=None):
        self.sent = []
        self.error = error

    def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        if self.error:
            raise self.error
        self.sent.append((str(chat_id), text))
        return len(self.sent)


def _seed():
    db = KidsCompassDatabase(":memory:")
    seed_all(db, TODAY)
    # Make two seeded Seoul preschool reservations land in the daily D-1/D-Day window.
    db.conn.execute("UPDATE kids_booking_events SET open_datetime = CASE booking_id "
                    "WHEN 1 THEN '2026-11-20 10:00' WHEN 2 THEN '2026-11-19 10:00' "
                    "ELSE '2027-01-15 10:00' END")
    db.conn.commit()
    db.add_child(7, "콩이", "2021-03-01", 18.0)
    return db


def _dispatch(db, messages, window, channel=None):
    return SafeTelegramDispatcher(sleep=lambda _: None).dispatch_push_messages(
        channel or Channel(), db, messages, window
    )


def test_daily_then_weekly_dday_share_entity_dedupe():
    db = _seed()
    try:
        daily = build_daily_open_dday_push_messages(db, NOW)
        assert daily and all(m.stream == STREAM_DDAY_OPEN for m in daily)
        assert all(getattr(m, "dispatch_window") == "daily:2026-11-19" for m in daily)
        assert _dispatch(db, daily, "daily:2026-11-19")["sent"] == len(daily)
        assert build_dday_push_messages(db, NOW) == []
    finally:
        db.close()


def test_weekly_then_daily_dday_share_entity_dedupe_and_unknown_is_terminal():
    db = _seed()
    try:
        weekly = build_dday_push_messages(db, NOW)
        assert weekly and weekly[0].stream == STREAM_DDAY_OPEN
        assert _dispatch(db, weekly, "2026-W47")["sent"] == len(weekly)
        assert build_daily_open_dday_push_messages(db, NOW) == []
    finally:
        db.close()

    db = _seed()
    try:
        daily = build_daily_open_dday_push_messages(db, NOW)
        assert _dispatch(db, daily, "daily:2026-11-19", Channel(TimeoutError("ambiguous")))["unknown"] == len(daily)
        assert build_dday_push_messages(db, NOW) == []
        assert db.conn.execute(
            "SELECT COUNT(*) FROM kids_sent_history WHERE status = 'UNKNOWN' AND stream = ?",
            (STREAM_DDAY_OPEN,),
        ).fetchone()[0] > 0
    finally:
        db.close()


def test_booking_entity_id_is_source_external_key_canonical():
    event = BookingEvent(
        booking_id=12, exp_id="SEOUL_OPENAPI:abc", title="체험", open_datetime="2026-11-20 09:00",
        target_date_range="", booking_url="https://example.test", memo="", source="SEOUL_OPENAPI",
        external_key="abc",
    )
    assert booking_entity_id(event) == "SEOUL_OPENAPI:abc@2026-11-20 09:00"


def test_runner_collect_openapi_without_key_exits_zero(tmp_path, monkeypatch):
    monkeypatch.delenv("SEOUL_OPEN_API_KEY", raising=False)
    monkeypatch.delenv("DATA_GO_KR_API_KEY", raising=False)
    monkeypatch.delenv("KIDS_DB_PATH", raising=False)
    db_path = tmp_path / "kids.sqlite3"
    result = subprocess.run(
        [sys.executable, "kids_bot_runner.py", "--collect-openapi", "--db-path", str(db_path)],
        cwd=os.fspath(__import__("pathlib").Path(__file__).resolve().parents[1]),
        env=os.environ.copy(), text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_runner_daily_dispatch_requires_confirm_live():
    result = subprocess.run(
        [sys.executable, "kids_bot_runner.py", "--dispatch-dday-daily", "--dry-run"],
        cwd=os.fspath(__import__("pathlib").Path(__file__).resolve().parents[1]),
        env={**os.environ, "KIDS_DB_PATH": ":memory:"}, text=True, capture_output=True,
    )
    # Dry-run is a valid explicit non-live mode; the missing approval gate is
    # checked by the companion invocation below.
    assert result.returncode == 0
    result = subprocess.run(
        [sys.executable, "kids_bot_runner.py", "--dispatch-dday-daily", "--db-path", ":memory:"],
        cwd=os.fspath(__import__("pathlib").Path(__file__).resolve().parents[1]),
        env={**os.environ, "KIDS_DB_PATH": ""}, text=True, capture_output=True,
    )
    assert result.returncode == 1


def test_collect_runs_admin_api_is_strict_and_read_only(tmp_path, monkeypatch):
    market_path = tmp_path / "market.sqlite3"
    monkeypatch.delenv("KIDS_DB_PATH", raising=False)
    kids_path = resolve_kids_db_path(market_path)
    monkeypatch.setenv("ADMIN_API_TOKEN", "part2-token")
    app = create_admin_app(db_path=str(market_path), env_path=tmp_path / "empty.env")
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        assert client.get("/api/kids/collect-runs").status_code == 401
        assert not os.path.exists(kids_path)

    db = KidsCompassDatabase(kids_path)
    db.record_collect_run("SEOUL_OPENAPI", "SKIPPED_NO_KEY")
    db.close()
    with TestClient(app) as client:
        response = client.get("/api/kids/collect-runs", headers={"X-Admin-Token": "part2-token"})
        assert response.status_code == 200
        assert response.json()["runs"][0]["status"] == "SKIPPED_NO_KEY"
