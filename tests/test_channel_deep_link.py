"""Group A Phase C: strict `/start <payload>` deep-link parsing (no DB, no network)."""
from __future__ import annotations

import pytest

from market_brief.deep_link import (
    StartCommand,
    parse_group_a_payload,
    parse_start_command,
    resolve_group_a_context,
    resolve_start_context_for_bot,
)


def test_plain_start_has_no_payload():
    cmd = parse_start_command("/start")
    assert cmd == StartCommand("/start", None, None, False)


def test_start_with_bot_mention_only():
    cmd = parse_start_command("/start@kw_brief_bot")
    assert cmd is not None
    assert cmd.command == "/start"
    assert cmd.bot_username == "kw_brief_bot"
    assert cmd.payload is None and cmd.is_valid_payload is False


def test_start_with_brief_payload():
    cmd = parse_start_command("/start from_ch_brief_20261214_am")
    assert cmd == StartCommand("/start", None, "from_ch_brief_20261214_am", True)
    assert parse_group_a_payload(cmd.payload) == ("brief_ch", "brief_bot", "20261214_am")


def test_start_with_mention_and_travel_payload():
    cmd = parse_start_command("/start@kw_travel_bot from_ch_travel_abc")
    assert cmd is not None
    assert cmd.bot_username == "kw_travel_bot"
    assert cmd.payload == "from_ch_travel_abc" and cmd.is_valid_payload is True
    assert parse_group_a_payload(cmd.payload) == ("travel_ch", "travel_bot", "abc")


def test_chungyak_payload_mapping():
    assert parse_group_a_payload("from_ch_chungyak_n_0123456789ab") == (
        "chungyak_ch", "chungyak_bot", "n_0123456789ab"
    )


@pytest.mark.parametrize(
    "text",
    [
        "/start " + "a" * 65,                       # overlong (> 64 bytes)
        "/start from_ch_brief_<script>",            # invalid chars
        "/start from_ch_brief_x extra",             # multi-token argument
        "/start from_ch_brief_한글",                 # non-ASCII
        "/start from_ch_brief_x.y",                 # dot not allowed
    ],
)
def test_strict_payload_rejection_never_raises(text):
    cmd = parse_start_command(text)
    assert cmd is not None
    assert cmd.command == "/start"
    assert cmd.payload is None
    assert cmd.is_valid_payload is False


def test_exactly_64_char_payload_is_valid():
    payload = "from_ch_brief_" + "x" * (64 - len("from_ch_brief_"))
    assert len(payload) == 64
    cmd = parse_start_command(f"/start {payload}")
    assert cmd is not None and cmd.is_valid_payload is True
    assert parse_group_a_payload(payload) == ("brief_ch", "brief_bot", "x" * 50)


@pytest.mark.parametrize("text", [None, "", "   ", "/menu", "start", "/started x", "/start@bad-name! x", 123])
def test_non_start_inputs_return_none(text):
    assert parse_start_command(text) is None


@pytest.mark.parametrize(
    "payload",
    [None, "", "portal", "from_ch_brief_", "from_ch_unknown_x", "from_ch_travelx", "FROM_CH_BRIEF_x",
     "from_ch_brief_" + "x" * 60, "from_ch_brief_a b"],
)
def test_unknown_or_bad_group_a_payload_returns_none(payload):
    assert parse_group_a_payload(payload) is None


def test_resolve_ignores_non_group_a_payloads(tmp_path):
    db = tmp_path / "channel_hub.sqlite3"
    assert resolve_group_a_context("/start portal", db_path=db) is None
    assert resolve_group_a_context("/start", db_path=db) is None
    assert resolve_group_a_context(None, db_path=db) is None
    assert resolve_group_a_context("/start from_ch_x_y z", db_path=db) is None
    assert not db.exists()


def test_resolve_for_bot_rejects_payload_for_other_bot(tmp_path):
    db = tmp_path / "channel_hub.sqlite3"
    assert resolve_start_context_for_bot("/start from_ch_brief_20261214_am", "travel_bot", db_path=db) is None
    ctx = resolve_start_context_for_bot("/start from_ch_brief_20261214_am", "brief_bot", db_path=db)
    assert ctx is not None and ctx.bot_id == "brief_bot" and ctx.slug == "20261214_am"
    assert not db.exists()


def test_portal_extract_command_contract_preserved():
    import portal_bot_runner

    assert portal_bot_runner.extract_command("/start from_ch_brief_x") == "/start"
    assert portal_bot_runner.extract_command("/start@kw_brief_bot from_ch_brief_x") == "/start"
    assert portal_bot_runner.extract_command("/start") == "/start"
    assert portal_bot_runner.match_menu_action("/start from_ch_travel_abc") == "START"
