"""Stage 3: Telegram setMyName rollout (mocked transport only; zero real network)."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import set_telegram_display_names as rollout  # noqa: E402

EXPECTED = {
    "menu_bot": "🧭 통합 구독 안내",
    "brief_bot": "📈 시황 브리핑 구독",
    "travel_bot": "✈️ 여행 특가 구독",
    "admission_bot": "🎓 입시 나침반 구독",
    "silver_bot": "👵 실버케어 구독",
    "kids_bot": "👶 자녀 나침반 구독",
    "yolo_bot": "🏄 욜로 라이프 구독",
    "chungyak_bot": "🏠 청약 알림 구독",
}


def _token(bot_id: str) -> str:
    return f"999{len(bot_id)}:AAFAKE_{bot_id}_TOKENVALUE"


def _make_db(path: Path, skip: tuple[str, ...] = ()) -> Path:
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE bots (bot_id TEXT PRIMARY KEY, name TEXT, token TEXT)")
        for bot_id in EXPECTED:
            conn.execute("INSERT INTO bots VALUES (?, ?, ?)",
                         (bot_id, bot_id, "" if bot_id in skip else _token(bot_id)))
    conn.close()
    return path


class FakeTransport:
    def __init__(self, fail_on: str | None = None, mode: str = "api"):
        self.calls: list[tuple[str, dict]] = []
        self.fail_on = fail_on
        self.mode = mode

    def __call__(self, url, data, timeout):
        self.calls.append((url, dict(data)))
        if self.fail_on and self.fail_on in url:
            if self.mode == "raise":
                raise ConnectionError(f"boom while calling {url}")
            if self.mode == "http":
                return 429, json.dumps({"ok": False, "error_code": 429,
                                        "description": f"Too Many Requests {url}"})
            return 200, json.dumps({"ok": False, "description": "Bad Request: name invalid"})
        return 200, json.dumps({"ok": True, "result": True})


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    def _blocked(*a, **k):
        raise AssertionError("real network call attempted")
    monkeypatch.setattr(rollout.urllib.request, "urlopen", _blocked)
    monkeypatch.setattr(rollout, "urllib_transport", _blocked)


def _assert_no_tokens(text: str):
    for bot_id in EXPECTED:
        assert _token(bot_id) not in text
    assert "AAFAKE" not in text


def test_mapping_is_exact():
    assert rollout.DISPLAY_NAMES == EXPECTED
    assert all(len(n) <= rollout.TELEGRAM_NAME_MAX for n in EXPECTED.values())


def test_dry_run_default_makes_zero_calls(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    t = FakeTransport()
    assert rollout.main(["--db-path", str(db)], transport=t) == 0
    assert t.calls == []
    out = capsys.readouterr()
    assert "DRY-RUN" in out.out
    for bot_id, name in EXPECTED.items():
        assert bot_id in out.out and name in out.out
    _assert_no_tokens(out.out + out.err)


def test_dry_run_without_db_and_explicit_flag(capsys):
    t = FakeTransport()
    assert rollout.main(["--dry-run", "--bots", "brief_bot"], transport=t) == 0
    assert t.calls == []
    out = capsys.readouterr().out
    assert "brief_bot" in out and "menu_bot" not in out


def test_apply_one_setmyname_per_bot(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    t = FakeTransport()
    assert rollout.main(["--db-path", str(db), "--apply"], transport=t) == 0
    assert len(t.calls) == 8
    for (url, data), (bot_id, name) in zip(t.calls, EXPECTED.items()):
        assert url == f"https://api.telegram.org/bot{_token(bot_id)}/setMyName"
        assert data == {"name": name}
        assert "sendMessage" not in url
    out = capsys.readouterr()
    assert "done 8/8" in out.out
    _assert_no_tokens(out.out + out.err)


def test_apply_bot_filter(tmp_path):
    db = _make_db(tmp_path / "bots.sqlite3")
    t = FakeTransport()
    assert rollout.main(["--db-path", str(db), "--apply", "--bots", "yolo_bot, menu_bot"], transport=t) == 0
    assert [d["name"] for _, d in t.calls] == [EXPECTED["menu_bot"], EXPECTED["yolo_bot"]]


def test_unknown_bot_filter_rejected(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3")
    t = FakeTransport()
    assert rollout.main(["--db-path", str(db), "--apply", "--bots", "evil_bot"], transport=t) == 2
    assert t.calls == []


@pytest.mark.parametrize("mode", ["api", "http", "raise"])
def test_apply_fail_closed_on_error(tmp_path, capsys, mode):
    db = _make_db(tmp_path / "bots.sqlite3")
    t = FakeTransport(fail_on="AAFAKE_travel_bot", mode=mode)
    assert rollout.main(["--db-path", str(db), "--apply"], transport=t) == 1
    # menu, brief succeed; travel fails; nothing after it is attempted
    assert len(t.calls) == 3
    out = capsys.readouterr()
    assert "FAILED" in out.out and "stopped (fail-closed) after 2/8" in out.out
    _assert_no_tokens(out.out + out.err)


def test_apply_missing_token_sends_nothing(tmp_path, capsys):
    db = _make_db(tmp_path / "bots.sqlite3", skip=("kids_bot",))
    t = FakeTransport()
    assert rollout.main(["--db-path", str(db), "--apply"], transport=t) == 2
    assert t.calls == []
    assert "kids_bot" in capsys.readouterr().err


def test_apply_requires_db_path(capsys):
    t = FakeTransport()
    assert rollout.main(["--apply"], transport=t) == 2
    assert t.calls == []


def test_apply_and_dry_run_mutually_exclusive():
    with pytest.raises(SystemExit):
        rollout.main(["--apply", "--dry-run"], transport=FakeTransport())


def test_token_db_opened_read_only(tmp_path):
    db = _make_db(tmp_path / "bots.sqlite3")
    before = db.read_bytes()
    assert rollout.main(["--db-path", str(db), "--apply"], transport=FakeTransport()) == 0
    assert db.read_bytes() == before
