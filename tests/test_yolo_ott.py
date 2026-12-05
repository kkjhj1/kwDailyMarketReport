"""집콕·OTT cross-platform 3-slot recommender (YOLO Bot) contract tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from yolo_brief.channels.telegram import YoloTelegramChannel
from yolo_brief.channels.telegram_card import (
    MAX_CALLBACK_BYTES,
    build_main_keyboard,
    build_more_keyboard,
    measure_message,
    ott_availability_line,
    render_ott_card,
)
from yolo_brief.fixtures.ott_catalog import CATALOG_CHECKED_AT, OTT_AVAILABILITY, OTT_CONTENTS
from yolo_brief.interactive import YoloInteractiveBot
from yolo_brief.models import KST, ProfileState, SoloArchetype, WeatherClass, WeatherSnapshot
from yolo_brief.ott import (
    MOOD_CODES,
    PLATFORM_CODES,
    OttAvailability,
    OttCatalog,
    OttContent,
    TMDBWatchProviderClient,
    _dislike_penalty,
    get_default_catalog,
    get_tmdb_client_from_env,
    recommend_ott_3slots,
    runtime_class,
    search_url_for,
)
from yolo_brief.storage.db import YoloDatabase

CHECKED = datetime.fromisoformat(CATALOG_CHECKED_AT)
FRESH_NOW = CHECKED + timedelta(hours=1)
STALE_NOW = CHECKED + timedelta(hours=49)


def _bot(db: YoloDatabase, now: datetime = STALE_NOW, catalog: OttCatalog | None = None):
    channel = YoloTelegramChannel(token="", dry_run=True)
    bot = YoloInteractiveBot(
        db=db,
        channel=channel,
        default_weather=WeatherSnapshot(weather_class=WeatherClass.CLEAR),
        ott_catalog=catalog,
        ott_clock=lambda: now,
    )
    return bot, channel


def _cb(chat_id: str, data: str, cb_id: str = "cb-ott") -> dict:
    return {"callback_query": {"id": cb_id, "data": data, "message": {"chat": {"id": chat_id}, "message_id": 1}}}


def _callbacks(markup: dict) -> list[str]:
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


def _last_payload(channel: YoloTelegramChannel) -> dict:
    return channel.call_log[-1][1]


def _ott_rows(db: YoloDatabase, chat_id: str, action: str) -> list[sqlite3.Row]:
    with db._connect() as conn:
        return conn.execute(
            "SELECT * FROM yolo_ott_logs WHERE chat_id = ? AND action = ?", (chat_id, action)
        ).fetchall()


# ---------------------------------------------------------------------------
# Catalog & domain model
# ---------------------------------------------------------------------------
def test_catalog_coverage_platforms_moods_runtime_and_anchors() -> None:
    cat = get_default_catalog()
    assert len(cat.contents) >= 24
    platforms = {p for av in OTT_AVAILABILITY.values() for p in av.platforms}
    assert platforms == set(PLATFORM_CODES)
    assert {m for c in OTT_CONTENTS for m in c.moods} == set(MOOD_CODES)
    classes = {runtime_class(c) for c in OTT_CONTENTS}
    assert classes == {"short", "series"}
    anchors = cat.anchors()
    assert len(anchors) == 6
    assert len({a.genres[0] for a in anchors}) >= 4  # diverse anchors
    for c in OTT_CONTENTS:
        av = OTT_AVAILABILITY[c.id]
        assert av.checked_at_dt is not None and av.checked_at_dt.tzinfo is not None
        assert av.ttl_hours == 48
        assert av.search_url.startswith("https://search.naver.com/")
        for cb in (f"yo:f:{c.id}:ok", f"yo:r:{c.id}:g", f"yo:why:{c.id}", f"yo:a:{c.id}"):
            assert len(cb.encode("utf-8")) <= MAX_CALLBACK_BYTES


def test_content_and_availability_validation() -> None:
    with pytest.raises(ValueError):
        OttContent(id="Bad Id!", title="x", runtime_min=10, is_series=False, genres=(), moods=("light",))
    with pytest.raises(ValueError):
        OttContent(id="ok1", title="x", runtime_min=10, is_series=False, genres=(), moods=("sad",))
    with pytest.raises(ValueError):
        OttAvailability(content_id="ok1", platforms=("hulu",))
    with pytest.raises(ValueError):
        OttAvailability(content_id="ok1", platforms=("nf",), search_url="http://example.com")


# ---------------------------------------------------------------------------
# Recommender
# ---------------------------------------------------------------------------
def test_three_distinct_slots_taste_mood_explore() -> None:
    rec = recommend_ott_3slots(PLATFORM_CODES, mood="heal", runtime="all", anchor_id="n04")
    assert [p.pick_type for p in rec.picks] == ["taste", "mood", "explore"]
    ids = [p.content.id for p in rec.picks]
    assert len(set(ids)) == 3
    assert "n04" not in ids  # the anchor itself is never re-recommended
    taste, mood, _ = rec.picks
    assert taste.similar_to == "나의 아저씨"
    assert "heal" in mood.content.moods
    assert rec.anchor is not None and rec.anchor.id == "n04"


def test_platform_hard_filter_dp_short_never_leaks_or_pads() -> None:
    rec = recommend_ott_3slots("dp", runtime="short")
    assert 1 <= len(rec.picks) <= 3
    for pick in rec.picks:
        assert "dp" in pick.availability.platforms
        assert not pick.content.is_series and pick.content.runtime_min <= 120
    assert any(p.content.runtime_min <= 90 for p in rec.picks)
    assert rec.runtime_relaxed is True

    # Coupang Play has no single title <= 120m: empty, never padded with other platforms.
    empty = recommend_ott_3slots("cp", runtime="short")
    assert empty.picks == ()

    # TVING has exactly one 91..120m single title: 1 real item only.
    one = recommend_ott_3slots("tv", runtime="short")
    assert [p.content.id for p in one.picks] == ["t05"]
    assert one.is_partial and one.runtime_relaxed


def test_custom_catalog_returns_only_real_items_for_selected_platform() -> None:
    def mk(cid: str, runtime: int) -> OttContent:
        return OttContent(id=cid, title=f"작품{cid}", runtime_min=runtime, is_series=False,
                          genres=("드라마",), moods=("light",))

    contents = (mk("a1", 80), mk("a2", 85), mk("b1", 70), mk("b2", 60), mk("b3", 75), mk("b4", 100))
    plats = {"a1": ("dp",), "a2": ("dp",), "b1": ("nf",), "b2": ("nf",), "b3": ("nf",), "b4": ("nf",)}
    cat = OttCatalog(
        contents=contents,
        availability={c.id: OttAvailability(content_id=c.id, platforms=plats[c.id]) for c in contents},
    )
    rec = recommend_ott_3slots(["dp"], runtime="short", catalog=cat)
    assert sorted(p.content.id for p in rec.picks) == ["a1", "a2"]
    assert all(p.availability.platforms == ("dp",) for p in rec.picks)
    assert rec.is_partial
    assert recommend_ott_3slots((), catalog=cat).picks == ()


def test_seen_and_disliked_excluded_and_reason_penalty() -> None:
    stats = {"liked": [], "seen": ["d03"], "disliked": {"d04": "genre"}}
    rec = recommend_ott_3slots("dp", runtime="short", stats=stats)
    ids = {p.content.id for p in rec.picks}
    assert "d03" not in ids and "d04" not in ids
    assert ids <= {"d05", "d06"}

    cat = get_default_catalog()
    n02, n03, y04 = cat.get("n02"), cat.get("n03"), cat.get("y04")
    assert _dislike_penalty(n03, [(n02, "genre")]) == pytest.approx(0.30)
    assert _dislike_penalty(n03, [(n02, "pace")]) == pytest.approx(0.15)
    assert _dislike_penalty(n03, [(n02, "mood")]) == pytest.approx(0.30)
    assert _dislike_penalty(y04, [(n02, "genre")]) == 0.0
    assert _dislike_penalty(n03, [(n02, "")]) == 0.0


def test_soft_exclude_rotates_without_dropping_real_items() -> None:
    first = recommend_ott_3slots(PLATFORM_CODES, runtime="all")
    first_ids = [p.content.id for p in first.picks]
    second = recommend_ott_3slots(PLATFORM_CODES, runtime="all", soft_exclude_ids=first_ids)
    assert not set(first_ids) & {p.content.id for p in second.picks}
    # Soft exclusion only tops up: a tiny pool still returns its real items.
    small = recommend_ott_3slots("tv", runtime="short", soft_exclude_ids=["t05"])
    assert [p.content.id for p in small.picks] == ["t05"]


# ---------------------------------------------------------------------------
# Freshness / TTL
# ---------------------------------------------------------------------------
def test_ttl_boundary_fresh_expired_unknown() -> None:
    av = OttAvailability(content_id="x", platforms=("nf",), checked_at="2026-12-05T09:00:00+09:00", ttl_hours=48)
    edge = datetime(2026, 12, 7, 9, 0, 0, tzinfo=KST)
    assert av.is_fresh(edge) is True
    assert av.is_fresh(edge + timedelta(seconds=1)) is False
    assert av.is_fresh(edge.astimezone(timezone.utc)) is True  # aware comparison across zones
    assert OttAvailability(content_id="x", platforms=("nf",), checked_at="").is_fresh(edge) is False
    assert OttAvailability(content_id="x", platforms=("nf",), checked_at="2026-12-05T09:00:00").is_fresh(edge) is False
    assert OttAvailability(content_id="x", platforms=("nf",), checked_at="garbage").is_fresh(edge) is False
    utc = OttAvailability(content_id="x", platforms=("nf",), checked_at="2026-12-05T00:00:00Z")
    assert utc.is_fresh(edge) is True


def test_fresh_vs_stale_rendering() -> None:
    av = OTT_AVAILABILITY["n01"]
    fresh = ott_availability_line(av, ("nf",), FRESH_NOW)
    assert "넷플릭스" in fresh and "12/05 확인" in fresh and "제공 여부 확인 필요" not in fresh
    stale = ott_availability_line(av, ("nf",), STALE_NOW)
    assert "제공 여부 확인 필요" in stale and "검색 결과 확인" in stale
    assert "넷플릭스" not in stale and "공식" not in stale
    assert 'href="https://search.naver.com/' in stale
    unknown = ott_availability_line(OttAvailability(content_id="n01", platforms=("nf",)), ("nf",), FRESH_NOW)
    assert "제공 여부 확인 필요" in unknown and "넷플릭스" not in unknown


# ---------------------------------------------------------------------------
# Card limits & escape
# ---------------------------------------------------------------------------
def test_card_limits_and_html_escape_with_hostile_content() -> None:
    hostile = '<script>alert("x")</script>&'
    contents = tuple(
        OttContent(
            id=f"h{i}", title=hostile + "가" * 2000, runtime_min=80, is_series=False,
            genres=("<b>장르</b>",), moods=("heal",), creators=("<i>감독</i>",),
            tone_tags=("<u>톤</u>",), pairing_snack="<img src=x>" * 80, rating=4.0,
        )
        for i in range(3)
    )
    cat = OttCatalog(
        contents=contents,
        availability={
            c.id: OttAvailability(content_id=c.id, platforms=("nf",), checked_at=CATALOG_CHECKED_AT,
                                  search_url=search_url_for(c.title))
            for c in contents
        },
    )
    db = YoloDatabase(":memory:")
    user = db.set_user_ott_prefs("h", platforms="nf", mood="heal")
    for now in (FRESH_NOW, STALE_NOW):
        rec = recommend_ott_3slots("nf", mood="heal", catalog=cat)
        assert len(rec.picks) == 3
        text, markup = render_ott_card(user, rec, now=now, notice='<b>"주의"</b>')
        visible, raw = measure_message(text)
        assert visible <= 1800 and raw <= 3500
        assert "<script>" not in text and "<img" not in text and "<b>장르</b>" not in text
        assert all(len(cb.encode("utf-8")) <= MAX_CALLBACK_BYTES for cb in _callbacks(markup))

    # Normal catalog card: escaped `&`/quotes, within limits.
    rec = recommend_ott_3slots(PLATFORM_CODES, mood="dopamine", anchor_id="n02")
    text, _ = render_ott_card(user, rec, now=FRESH_NOW, notice="a<b")
    visible, raw = measure_message(text)
    assert visible <= 1800 and raw <= 3500
    assert "a&lt;b" in text


# ---------------------------------------------------------------------------
# Interactive bot flow
# ---------------------------------------------------------------------------
def test_ott_command_entry_and_full_wizard_flow() -> None:
    db = YoloDatabase(":memory:")
    bot, channel = _bot(db)
    bot.handle_update({"message": {"chat": {"id": "w1"}, "text": "/ott@YoloBot"}})
    payload = _last_payload(channel)
    assert "1단계" in payload["text"]
    assert {f"yo:p:{c}" for c in PLATFORM_CODES} <= set(_callbacks(payload["reply_markup"]))

    for i, data in enumerate(("yo:p:dp", "yo:p:nf", "yo:p:go")):
        bot.handle_update(_cb("w1", data, f"w1-{i}"))
    assert "2단계" in _last_payload(channel)["text"]
    assert db.get_user("w1").ott_platforms == "nf,dp"

    bot.handle_update(_cb("w1", "yo:a:d04", "w1-a"))
    assert "3단계" in _last_payload(channel)["text"]
    bot.handle_update(_cb("w1", "yo:m:heal", "w1-m"))
    bot.handle_update(_cb("w1", "yo:t:short", "w1-t"))
    user = db.get_user("w1")
    assert (user.ott_anchor_id, user.ott_mood, user.ott_runtime) == ("d04", "heal", "short")

    bot.handle_update(_cb("w1", "yo:go", "w1-go"))
    card = _last_payload(channel)
    assert "오늘 혼자 볼 3편" in card["text"]
    cbs = _callbacks(card["reply_markup"])
    assert "yo:next" in cbs and "yo:cfg" in cbs
    assert any(cb.startswith("yo:f:") and cb.endswith(":ok") for cb in cbs)

    # Configured user: `/ott` jumps straight to the 3-slot card; archetype is untouched.
    bot.handle_update({"message": {"chat": {"id": "w1"}, "text": "/ott"}})
    assert "오늘 혼자 볼 3편" in _last_payload(channel)["text"]
    assert db.get_user("w1").archetype is None


def test_zero_platform_cannot_proceed() -> None:
    db = YoloDatabase(":memory:")
    bot, channel = _bot(db)
    bot.handle_update(_cb("z", "yo:p:go", "z1"))
    assert "1개 이상" in _last_payload(channel)["text"]
    bot.handle_update(_cb("z", "yo:p:nf", "z2"))
    bot.handle_update(_cb("z", "yo:p:nf", "z3"))
    assert db.get_user("z").ott_platforms == ""
    bot.handle_update(_cb("z", "yo:go", "z4"))
    assert "1개 이상" in _last_payload(channel)["text"]
    bot.handle_update(_cb("z", "yo:menu", "z5"))
    assert "1단계" in _last_payload(channel)["text"]


def test_bot_card_freshness_follows_injected_clock() -> None:
    db = YoloDatabase(":memory:")
    db.set_user_ott_prefs("f", platforms="nf", runtime="all")
    fresh_bot, fresh_ch = _bot(db, now=FRESH_NOW)
    fresh_bot.handle_update(_cb("f", "yo:go", "f1"))
    fresh_text = _last_payload(fresh_ch)["text"]
    assert "(12/05 확인)" in fresh_text and "제공 여부 확인 필요" not in fresh_text
    stale_bot, stale_ch = _bot(db, now=STALE_NOW)
    stale_bot.handle_update(_cb("f", "yo:go", "f2"))
    stale_text = _last_payload(stale_ch)["text"]
    assert "제공 여부 확인 필요" in stale_text and "검색 결과 확인" in stale_text


def test_all_emitted_yo_callbacks_fit_64_bytes_and_are_accepted() -> None:
    db = YoloDatabase(":memory:")
    bot, channel = _bot(db)
    bot.handle_update({"message": {"chat": {"id": "bfs"}, "text": "/ott"}})
    seen: set[str] = set()
    for step in range(80):
        emitted = [
            cb
            for _, payload in channel.call_log
            if "reply_markup" in payload
            for cb in _callbacks(payload["reply_markup"])
        ]
        for cb in emitted:
            assert len(cb.encode("utf-8")) <= MAX_CALLBACK_BYTES, cb
            assert cb.startswith(("yo:", "yolo:")), cb
        nxt = next((cb for cb in emitted if cb.startswith("yo:") and cb not in seen), None)
        if nxt is None:
            break
        seen.add(nxt)
        resp = bot.handle_update(_cb("bfs", nxt, f"bfs-{step}"))
        assert resp is not None, nxt
    for expected in ("yo:p:go", "yo:a:skip", "yo:go", "yo:next", "yo:cfg"):
        assert expected in seen
    assert any(cb.startswith("yo:why:") for cb in seen)
    assert any(cb.startswith("yo:r:") for cb in seen)


def test_ack_precedes_any_db_call_for_every_yo_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    db = YoloDatabase(":memory:")
    db.set_user_ott_prefs("ack", platforms="nf,dp", runtime="all")
    bot, channel = _bot(db)
    events: list[str] = []
    orig_ack = channel.answer_callback

    def _ack(cb_id: str, text: str | None = None) -> bool:
        events.append("ack")
        return orig_ack(cb_id, text)

    monkeypatch.setattr(channel, "answer_callback", _ack)
    for name in (
        "get_user", "upsert_onboarding_user", "set_user_ott_prefs",
        "get_user_ott_stats", "log_ott_feedback", "log_ott_shown",
    ):
        orig = getattr(db, name)

        def _wrapped(*args, _orig=orig, _name=name, **kwargs):
            events.append(f"db:{_name}")
            return _orig(*args, **kwargs)

        monkeypatch.setattr(db, name, _wrapped)

    valid = (
        "yo:menu", "yo:cfg", "yo:p:tv", "yo:p:go", "yo:a:n04", "yo:a:skip", "yo:m:heal",
        "yo:t:short", "yo:t:all", "yo:go", "yo:next", "yo:f:n05:ok", "yo:f:n05:sn",
        "yo:f:d03:bd", "yo:r:d03:g", "yo:why:n01",
    )
    for i, data in enumerate(valid):
        events.clear()
        bot.handle_update(_cb("ack", data, f"ack-{i}"))
        assert events[0] == "ack", (data, events)
        assert any(e.startswith("db:") for e in events), data

    invalid = ("yo:p:xx", "yo:a:n05", "yo:f:zzz:ok", "yo:f:n01:meh", "yo:r:n01:x", "yo:why:", "yo:bogus")
    for i, data in enumerate(invalid):
        events.clear()
        assert bot.handle_update(_cb("ack", data, f"bad-{i}")) is None
        assert events == ["ack"], (data, events)


def test_feedback_is_idempotent_and_reason_updates_in_place() -> None:
    db = YoloDatabase(":memory:")
    db.set_user_ott_prefs("fb", platforms="nf,dp")
    bot, channel = _bot(db)
    bot.handle_update(_cb("fb", "yo:f:n05:ok", "fb-1"))
    bot.handle_update(_cb("fb", "yo:f:n05:ok", "fb-2"))
    assert len(_ott_rows(db, "fb", "LIKED")) == 1
    assert db.get_user_ott_stats("fb")["liked"] == ["n05"]

    bot.handle_update(_cb("fb", "yo:f:d03:bd", "fb-3"))
    reason_cbs = _callbacks(_last_payload(channel)["reply_markup"])
    assert {"yo:r:d03:g", "yo:r:d03:p", "yo:r:d03:m", "yo:go"} <= set(reason_cbs)
    bot.handle_update(_cb("fb", "yo:r:d03:g", "fb-4"))
    bot.handle_update(_cb("fb", "yo:r:d03:g", "fb-5"))
    rows = _ott_rows(db, "fb", "DISLIKED")
    assert len(rows) == 1 and rows[0]["reason"] == "genre"
    assert db.get_user_ott_stats("fb")["disliked"] == {"d03": "genre"}

    assert db.log_ott_feedback("fb", "n01", "SEEN") is True
    assert db.log_ott_feedback("fb", "n01", "SEEN") is False
    stats = db.get_user_ott_stats("fb")
    assert "n01" in stats["seen"]
    with pytest.raises(ValueError):
        db.log_ott_feedback("fb", "n01", "SHOWN")
    with pytest.raises(ValueError):
        db.log_ott_feedback("fb", "n01", "DISLIKED", reason="boring")

    # Latest state wins: a later LIKED replaces SEEN without double counting.
    db.log_ott_feedback("fb", "n01", "LIKED")
    stats = db.get_user_ott_stats("fb")
    assert "n01" in stats["liked"] and "n01" not in stats["seen"]


def test_next_rotates_batches() -> None:
    db = YoloDatabase(":memory:")
    db.set_user_ott_prefs("rot", platforms=",".join(PLATFORM_CODES), runtime="all")
    bot, _ = _bot(db)
    bot.handle_update(_cb("rot", "yo:go", "rot-1"))
    first = db.get_user_ott_stats("rot")["recent_shown"][0]
    bot.handle_update(_cb("rot", "yo:next", "rot-2"))
    second = db.get_user_ott_stats("rot")["recent_shown"][0]
    assert len(first) == 3 and len(second) == 3
    assert not set(first) & set(second)


def test_more_keyboard_has_ott_entry_and_main_board_untouched() -> None:
    db = YoloDatabase(":memory:")
    user = db.set_user_archetype("kb", SoloArchetype.WELLNESS_DEEPDIVER)
    assert "yo:menu" in _callbacks(build_more_keyboard(user))
    assert not any(cb.startswith("yo:") for cb in _callbacks(build_main_keyboard(user)))


# ---------------------------------------------------------------------------
# Network isolation
# ---------------------------------------------------------------------------
def test_zero_network_without_tmdb_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import urllib.request

    calls: list[str] = []

    def _deny(*args, **kwargs):
        calls.append("network")
        raise AssertionError("network access attempted")

    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", _deny)
    monkeypatch.setattr(socket, "create_connection", _deny)
    assert get_tmdb_client_from_env() is None

    db = YoloDatabase(":memory:")
    bot, _ = _bot(db)
    bot.handle_update({"message": {"chat": {"id": "net"}, "text": "/ott"}})
    for i, data in enumerate(("yo:p:nf", "yo:p:go", "yo:a:n02", "yo:m:dopamine", "yo:go", "yo:next", "yo:why:n03")):
        bot.handle_update(_cb("net", data, f"net-{i}"))
    recommend_ott_3slots(PLATFORM_CODES)
    assert calls == []

    monkeypatch.setenv("TMDB_API_KEY", "dummy-key")
    client = get_tmdb_client_from_env()
    assert isinstance(client, TMDBWatchProviderClient)
    recommend_ott_3slots(PLATFORM_CODES)
    assert calls == []  # having a key never triggers implicit lookups


def test_tmdb_client_maps_providers_with_injected_opener() -> None:
    payload = {"results": {"KR": {"flatrate": [{"provider_name": "Netflix"}, {"provider_name": "Disney Plus"}]}}}
    seen_urls: list[str] = []

    class _Resp:
        def read(self) -> bytes:
            return json.dumps(payload).encode("utf-8")

        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _opener(req, timeout=5.0):
        seen_urls.append(req.full_url)
        return _Resp()

    client = TMDBWatchProviderClient("k", opener=_opener)
    av = client.fetch_availability("n02", 93405, media_type="tv", title="오징어 게임")
    assert av is not None and av.platforms == ("nf", "dp")
    assert av.is_fresh() is True
    assert seen_urls and seen_urls[0].startswith("https://api.themoviedb.org/3/tv/93405/watch/providers")
    with pytest.raises(ValueError):
        TMDBWatchProviderClient("")


# ---------------------------------------------------------------------------
# DB migration
# ---------------------------------------------------------------------------
def test_legacy_db_migration_adds_ott_columns_and_log_table(tmp_path) -> None:
    path = tmp_path / "legacy_yolo.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE yolo_users (
            chat_id TEXT PRIMARY KEY,
            profile_state TEXT NOT NULL DEFAULT 'ONBOARDING',
            archetype TEXT NULL,
            weather_area_code TEXT NOT NULL DEFAULT '1100000000',
            weather_fallback_enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO yolo_users VALUES ('legacy', 'ACTIVE', 'URBAN_HIPSTER', '1100000000', 1, ?, ?)",
        ("2026-01-01T00:00:00+09:00", "2026-01-01T00:00:00+09:00"),
    )
    conn.commit()
    conn.close()

    db = YoloDatabase(str(path))
    user = db.get_user("legacy")
    assert user is not None
    assert (user.ott_platforms, user.ott_anchor_id, user.ott_mood, user.ott_runtime) == ("", "", "", "all")
    assert user.archetype == SoloArchetype.URBAN_HIPSTER
    updated = db.set_user_ott_prefs("legacy", platforms="yt,nf,bogus", mood="light", runtime="series")
    assert updated.ott_platforms == "nf,yt"
    assert updated.profile_state == ProfileState.ACTIVE
    assert db.log_ott_feedback("legacy", "y01", "LIKED") is True
    db.close()

    db2 = YoloDatabase(str(path))  # idempotent re-migration
    with db2._connect() as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(yolo_users)").fetchall()}
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    assert {"ott_platforms", "ott_anchor_id", "ott_mood", "ott_runtime"} <= cols
    assert "yolo_ott_logs" in tables
    assert db2.get_user("legacy").ott_runtime == "series"
    assert db2.get_user_ott_stats("legacy")["liked"] == ["y01"]
    with pytest.raises(ValueError):
        db2.set_user_ott_prefs("legacy", mood="sad")


# ---------------------------------------------------------------------------
# MultiBotManager routing
# ---------------------------------------------------------------------------
def _manager(tmp_path):
    from market_brief.multi_bot_manager import DynamicBotManager
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    class _FakeResp:
        def read(self) -> bytes:
            return json.dumps({"ok": True, "result": {"message_id": 1}}).encode("utf-8")

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    mgr = DynamicBotManager(SubscriptionEngine(MarketBriefDatabase(str(tmp_path / "platform.sqlite3"))))
    yolo_db = YoloDatabase(str(tmp_path / "yolo_brief.sqlite3"))
    return mgr, (lambda req, timeout=10: _FakeResp()), yolo_db


def _mgr_cb(chat_id: int, data: str) -> dict:
    return {
        "callback_query": {
            "id": f"cb_{chat_id}_{data}",
            "from": {"id": chat_id},
            "data": data,
            "message": {"chat": {"id": chat_id}, "message_id": 1},
        }
    }


def test_manager_routes_ott_command_and_yo_callbacks_without_assigning_archetype(tmp_path) -> None:
    mgr, opener, yolo_db = _manager(tmp_path)
    chat = 7820979001
    handled, reason = mgr._dispatch_yolo_bot_update(
        "dummy_token", {"message": {"chat": {"id": chat}, "text": "/ott"}}, opener=opener
    )
    assert (handled, reason) == (True, "yolo_message_handled")
    for data in ("yo:menu", "yo:p:nf", "yo:p:go", "yo:a:skip", "yo:go"):
        handled, reason = mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(chat, data), opener=opener)
        assert (handled, reason) == (True, "yolo_callback_handled"), data
    user = yolo_db.get_user(str(chat))
    assert user is not None
    assert user.archetype is None and user.profile_state == ProfileState.ONBOARDING
    assert user.ott_platforms == "nf"

    # Legacy `yolo:` callbacks keep auto-assigning the platform archetype as before.
    mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(chat, "yolo:more"), opener=opener)
    assert yolo_db.get_user(str(chat)).archetype == SoloArchetype.URBAN_HIPSTER

    unrelated = mgr._dispatch_yolo_bot_update("dummy_token", _mgr_cb(chat, "kc:x"), opener=opener)
    assert unrelated == (False, "not_yolo_domain_callback")
