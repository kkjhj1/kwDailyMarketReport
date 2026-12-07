"""Mobile 360px button-width guard for all 8 Telegram bots.

Rule (GPT-confirmed spec):
  display_units: Hangul / full-width / emoji (ord > 0x2600) = 2, ASCII = 1,
                 FE0F (variation selector) / ZWJ = 0.
  per-button: cols 1 -> 34u, 2 -> 16u, 3 -> 10u, 4 -> 6u, 5 -> 6u.
  row total (sum of display_units): 1 -> 34u, 2 -> 32u, 3 -> 30u, 4 -> 24u, 5 -> 26u.
  cols >= 6 forbidden. callback_data <= 64 bytes.

Two layers:
  1. Static AST scan of every literal keyboard row in the 8 bot packages.
  2. Runtime scan of keyboards produced by the main screens of each bot.
"""
from __future__ import annotations

import ast
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Optional

import pytest

ROOT = Path(__file__).resolve().parents[1]
BOT_PACKAGES = (
    "portal_hub",
    "market_brief",
    "travel_brief",
    "kids_compass",
    "chungyak_brief",
    "admission_brief",
    "silver_care",
    "yolo_brief",
)
LIMITS = {1: 34, 2: 16, 3: 10, 4: 6, 5: 6}
ROW_TOTAL_LIMITS = {1: 34, 2: 32, 3: 30, 4: 24, 5: 26}
MAX_COLS = 5
MAX_CALLBACK_BYTES = 64
# Width assumed for an unknown f-string placeholder in the static scan
# (≈ one Hangul syllable). Runtime checks cover real values.
PLACEHOLDER_UNITS = 2
BUTTON_FUNCS = {"_btn", "_url_btn", "tg_btn", "tg_url_btn", "InlineKeyboardButton", "KeyboardButton"}
_ZERO_WIDTH = {0xFE0F, 0xFE0E, 0x200D, 0x200B}


def display_units(text: str) -> int:
    units = 0
    for ch in text:
        code = ord(ch)
        if code in _ZERO_WIDTH or unicodedata.combining(ch):
            continue
        if code > 0x2600 or unicodedata.east_asian_width(ch) in ("W", "F"):
            units += 2
        else:
            units += 1
    return units


def limit_for_cols(cols: int) -> int:
    return LIMITS.get(cols, 0)


def row_total_limit(cols: int) -> int:
    return ROW_TOTAL_LIMITS.get(cols, 0)


def row_violations(row: list[Any], where: str = "") -> list[str]:
    """Validate one rendered keyboard row of button dicts."""
    out: list[str] = []
    cols = len(row)
    if cols > MAX_COLS:
        out.append(f"{where} cols={cols} > {MAX_COLS}: {[b.get('text') for b in row]}")
        return out
    limit = limit_for_cols(cols)
    total = 0
    for btn in row:
        text = str(btn.get("text", ""))
        units = display_units(text)
        total += units
        if units > limit:
            out.append(f"{where} cols={cols} {units}u > {limit}u: {text!r}")
        data = btn.get("callback_data")
        if data is not None and len(str(data).encode("utf-8")) > MAX_CALLBACK_BYTES:
            out.append(f"{where} callback_data > {MAX_CALLBACK_BYTES}B: {data!r}")
    total_limit = row_total_limit(cols)
    if total > total_limit:
        out.append(
            f"{where} cols={cols} row total {total}u > {total_limit}u: {[b.get('text') for b in row]}"
        )
    return out


def markup_violations(markup: Any, where: str = "") -> list[str]:
    out: list[str] = []
    for kb in _iter_keyboards(markup):
        for row in kb:
            out.extend(row_violations(list(row), where))
    return out


def _iter_keyboards(obj: Any) -> Iterable[list]:
    if isinstance(obj, dict):
        for key in ("inline_keyboard", "keyboard"):
            kb = obj.get(key)
            if isinstance(kb, list):
                yield kb
        for key, value in obj.items():
            if key not in ("inline_keyboard", "keyboard"):
                yield from _iter_keyboards(value)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_keyboards(item)


# --------------------------------------------------------------------------
# 1. Static AST scan
# --------------------------------------------------------------------------

def _static_units(node: Optional[ast.AST]) -> Optional[int]:
    """Max plausible display units of a text expression; None if unknown."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return display_units(node.value)
    if isinstance(node, ast.JoinedStr):
        total = 0
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                total += display_units(part.value)
            else:
                inner = getattr(part, "value", None)
                inner_units = _static_units(inner)
                total += inner_units if inner_units is not None else PLACEHOLDER_UNITS
        return total
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _static_units(node.left), _static_units(node.right)
        return (left if left is not None else PLACEHOLDER_UNITS) + (
            right if right is not None else PLACEHOLDER_UNITS
        )
    if isinstance(node, ast.IfExp):
        branches = [u for u in (_static_units(node.body), _static_units(node.orelse)) if u is not None]
        return max(branches) if branches else None
    return None


def _button_text_node(node: ast.AST) -> tuple[bool, Optional[ast.AST]]:
    if isinstance(node, ast.Dict):
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and key.value == "text":
                return True, value
        return False, None
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name in BUTTON_FUNCS:
            for kw in node.keywords:
                if kw.arg == "text":
                    return True, kw.value
            return True, node.args[0] if node.args else None
    return False, None


def static_violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    rel = path.relative_to(ROOT).as_posix()
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        parsed = [_button_text_node(elt) for elt in node.elts]
        if not all(is_btn for is_btn, _ in parsed):
            continue
        cols = len(parsed)
        where = f"{rel}:{node.lineno}"
        if cols > MAX_COLS:
            out.append(f"{where} cols={cols} > {MAX_COLS}")
            continue
        limit = limit_for_cols(cols)
        total = 0
        total_known = True
        for _, text_node in parsed:
            units = _static_units(text_node)
            if units is None:
                total_known = False
                continue
            total += units
            if units > limit:
                out.append(f"{where} cols={cols} {units}u > {limit}u: {ast.unparse(text_node)}")
        total_limit = row_total_limit(cols)
        if total_known and total > total_limit:
            out.append(f"{where} cols={cols} row total {total}u > {total_limit}u")
    return out


def _bot_sources() -> list[Path]:
    files: list[Path] = []
    for pkg in BOT_PACKAGES:
        files.extend(sorted((ROOT / pkg).rglob("*.py")))
    return files


def test_display_units_rule():
    assert display_units("abc") == 3
    assert display_units("가나") == 4
    assert display_units("⚙️") == 2  # gear + FE0F
    assert display_units("🇯🇵") == 4  # two regional indicators
    assert limit_for_cols(4) == 6
    assert limit_for_cols(5) == 6
    assert limit_for_cols(6) == 0
    assert row_total_limit(2) == 32
    assert row_total_limit(6) == 0
    # 6 columns are always rejected, even with 1-unit labels.
    assert row_violations([{"text": "a"}] * 6)
    # 4 columns of 6u pass individually but the 24u row total is the cap.
    assert not row_violations([{"text": "가나다"}] * 4)
    assert row_violations([{"text": "가나다"}] * 3 + [{"text": "가나다a"}])


def test_static_keyboard_rows_fit_360px():
    violations: list[str] = []
    for path in _bot_sources():
        violations.extend(static_violations(path))
    assert not violations, "Button width overflow:\n" + "\n".join(violations)


# --------------------------------------------------------------------------
# 2. Runtime scan: drive every bot's real handlers on :memory: DBs with
#    recording channels, then breadth-first click every emitted callback.
# --------------------------------------------------------------------------

MAX_CLICKS_PER_BOT = 80
CHAT_ID = 4242


def _looks_like_keyboard(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(row, (list, tuple)) for row in value)
        and any(isinstance(b, dict) and "text" in b for row in value for b in row)
    )


class _KeyboardSink:
    """Collects every keyboard row emitted by any channel call."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, list[dict]]] = []
        self.callbacks: list[str] = []

    def capture(self, where: str, *payloads: Any) -> None:
        for payload in payloads:
            keyboards = list(_iter_keyboards(payload))
            if _looks_like_keyboard(payload):
                keyboards.append(payload)
            if isinstance(payload, (list, tuple, dict)):
                values = payload.values() if isinstance(payload, dict) else payload
                keyboards.extend(v for v in values if _looks_like_keyboard(v))
            for kb in keyboards:
                for row in kb:
                    row = [b for b in row if isinstance(b, dict)]
                    if not row:
                        continue
                    self.rows.append((where, row))
                    for btn in row:
                        data = btn.get("callback_data")
                        if isinstance(data, str) and data:
                            self.callbacks.append(data)

    def violations(self) -> list[str]:
        out: list[str] = []
        for where, row in self.rows:
            out.extend(row_violations(row, where))
        return out


class _Spy:
    """Transparent proxy that records every method call's args/kwargs into the sink."""

    def __init__(self, delegate: Any, sink: _KeyboardSink, tag: str) -> None:
        object.__setattr__(self, "_delegate", delegate)
        object.__setattr__(self, "_sink", sink)
        object.__setattr__(self, "_tag", tag)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._delegate, name)
        if not callable(attr):
            return attr

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            self._sink.capture(f"{self._tag}.{name}", list(args), kwargs)
            return attr(*args, **kwargs)

        return _wrapped

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._delegate, name, value)


def _explore(sink: _KeyboardSink, click, seed_callbacks: Iterable[str] = ()) -> int:
    """BFS over discovered callback_data (deterministic order, bounded)."""
    queue: list[str] = list(seed_callbacks)
    seen: set[str] = set()
    clicks = 0
    scanned = 0
    while clicks < MAX_CLICKS_PER_BOT:
        queue.extend(sink.callbacks[scanned:])
        scanned = len(sink.callbacks)
        nxt = next((d for d in queue if d not in seen), None)
        if nxt is None:
            break
        seen.add(nxt)
        click(nxt, clicks)
        clicks += 1
    return clicks


def _cq(data: str, n: int) -> dict[str, Any]:
    return {
        "id": f"cq{n}",
        "data": data,
        "from": {"id": CHAT_ID, "first_name": "테스터"},
        "message": {"message_id": 55, "chat": {"id": CHAT_ID}},
    }


def _msg(text: str) -> dict[str, Any]:
    return {
        "message": {
            "message_id": 1,
            "chat": {"id": CHAT_ID},
            "from": {"id": CHAT_ID, "first_name": "테스터"},
            "text": text,
        }
    }


def _mock_channel(**returns: Any):
    from unittest.mock import MagicMock

    ch = MagicMock()
    for name, value in returns.items():
        getattr(ch, name).return_value = value
    return ch


def _run_portal_hub(sink: _KeyboardSink) -> None:
    from portal_hub.db import PortalDatabase
    from portal_hub.interactive import USER_STATES, handle_callback_query

    db = PortalDatabase(":memory:")
    db.get_or_create_user(user_id=CHAT_ID, chat_id=CHAT_ID, username="t", first_name="테스터")
    client = _Spy(
        _mock_channel(
            send_message={"ok": True, "result": {"message_id": 999}},
            edit_message_text=True,
            answer_callback_query=True,
        ),
        sink,
        "portal_hub",
    )
    USER_STATES.clear()
    try:
        _explore(sink, lambda d, n: handle_callback_query(_cq(d, n), db, client), ["menu:home"])
    finally:
        USER_STATES.clear()


def _run_router(sink: _KeyboardSink) -> None:
    from market_brief.multi_bot_manager import MultiBotInteractionRouter
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    import tempfile

    # SubscriptionEngine opens its own connections by path, so a shared
    # :memory: handle would lose the schema; use a throwaway temp file.
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    try:
        _drive_router(sink, SubscriptionEngine(MarketBriefDatabase(db_path=str(Path(tmp.name) / "r.sqlite3"))))
    finally:
        import gc

        gc.collect()
        tmp.cleanup()


def _drive_router(sink: _KeyboardSink, engine: Any) -> None:
    from market_brief.multi_bot_manager import MultiBotInteractionRouter

    router = MultiBotInteractionRouter(engine)
    bot_ids = sorted(b["bot_id"] for b in engine.list_bots())
    assert bot_ids, "router has no registered bots"
    for bot_id in bot_ids:
        local = _KeyboardSink()

        def emit(where: str, res: dict[str, Any]) -> None:
            sink.capture(where, res.get("inline_keyboard"))
            local.capture(where, res.get("inline_keyboard"))

        for text in ("/start", "/help", "/menu"):
            emit(
                f"router:{bot_id}:{text}",
                router.handle_interaction(bot_id, str(CHAT_ID), full_name="테스터", text=text),
            )

        def click(data: str, n: int, bot_id: str = bot_id, emit=emit) -> None:
            emit(
                f"router:{bot_id}:{data}",
                router.handle_interaction(bot_id, str(CHAT_ID), full_name="테스터", callback_data=data),
            )

        _explore(local, click)


def _run_travel(sink: _KeyboardSink) -> None:
    from travel_brief.flight_engine import FlightEngine
    from travel_brief.interactive import TravelInteractiveHandler
    from travel_brief.storage.db import TravelBriefDatabase

    db = TravelBriefDatabase(db_path=":memory:")
    db.add_recipient(str(CHAT_ID), name="u", topic="TRAVEL")
    h = TravelInteractiveHandler(
        bot_token="dummy_token", engine=FlightEngine(live_naver=False), fx_enabled=False, db=db
    )
    try:
        h.cooldown.cooldown_sec = 0
        h.tg = _Spy(_mock_channel(send_text="900", answer_callback=True), sink, "travel.tg")
        h._submit_ui = lambda fn, *a: fn(*a)

        def fake_edit(chat_id, message_id, text, reply_markup=None):
            sink.capture("travel.edit", reply_markup)
            return True

        h._safe_edit_message = fake_edit
        h._edit_in_place_only = fake_edit
        user = {"id": CHAT_ID, "first_name": "테스터"}
        h.handle_text_message(str(CHAT_ID), 1, str(CHAT_ID), "/start", user)
        _explore(
            sink,
            lambda d, n: h.handle_callback_query(f"cq{n}", str(CHAT_ID), 900, d, user),
        )
    finally:
        h.shutdown()
        db.close()


def _run_kids(sink: _KeyboardSink) -> None:
    from datetime import datetime

    from kids_compass.collector import seed_all
    from kids_compass.interactive_bot import KidsCompassInteractiveBot
    from kids_compass.storage.db import KidsCompassDatabase

    now = datetime(2026, 11, 9, 9, 0)
    db = KidsCompassDatabase(":memory:")
    try:
        seed_all(db, now.date())
        ch = _Spy(
            _mock_channel(send_message=1, edit_message_text=True, answer_callback_query=True),
            sink,
            "kids",
        )
        bot = KidsCompassInteractiveBot(ch, db, clock=lambda: now)
        bot.handle_update(_msg("/start"))
        _explore(sink, lambda d, n: bot.handle_update({"callback_query": _cq(d, n)}))
    finally:
        db.close()


def _run_chungyak(sink: _KeyboardSink) -> None:
    from datetime import date

    from chungyak_brief.channels.telegram import ChungyakTelegramChannel
    from chungyak_brief.collector import sample_notices
    from chungyak_brief.interactive_bot import ChungyakInteractiveBot
    from chungyak_brief.storage.db import ChungyakDatabase

    db = ChungyakDatabase(":memory:")
    try:
        for notice in sample_notices():
            db.upsert_notice(notice)
        ch = _Spy(ChungyakTelegramChannel(token="", dry_run=True), sink, "chungyak")
        bot = ChungyakInteractiveBot(
            db=db, channel=ch, include_samples=True, today_provider=lambda: date(2026, 11, 24)
        )
        for cmd in ("/start", "/help"):
            bot.handle_update(_msg(cmd))
        _explore(sink, lambda d, n: bot.handle_update({"callback_query": _cq(d, n)}))
    finally:
        db.close()


def _run_admission(sink: _KeyboardSink) -> None:
    from admission_brief.interactive_bot import AdmissionInteractiveBot
    from admission_brief.storage.db import AdmissionDatabase

    db = AdmissionDatabase(db_path=":memory:")
    ch = _Spy(
        _mock_channel(send_message=1, edit_message_text=True, answer_callback_query=True),
        sink,
        "admission",
    )
    bot = AdmissionInteractiveBot(channel=ch, db=db)
    bot.handle_update(_msg("/start"))
    _explore(sink, lambda d, n: bot.handle_update({"callback_query": _cq(d, n)}))


def _run_silver(sink: _KeyboardSink) -> None:
    from silver_care.fixtures.seed_benefits import SEED_BENEFITS
    from silver_care.interactive import SilverCareInteractiveBot
    from silver_care.storage.db import SilverCareDatabase

    db = SilverCareDatabase(":memory:")
    try:
        db.upsert_benefits(SEED_BENEFITS)
        ch = _Spy(
            _mock_channel(send_message=1, edit_message_text=True, answer_callback_query=True),
            sink,
            "silver_care",
        )
        bot = SilverCareInteractiveBot(ch, db, ref_year=2026)
        bot.handle_update(_msg("/start"))
        _explore(sink, lambda d, n: bot.handle_update({"callback_query": _cq(d, n)}))
    finally:
        db.close()


def _run_yolo(sink: _KeyboardSink) -> None:
    from yolo_brief.channels.telegram import YoloTelegramChannel
    from yolo_brief.fixtures.seed_curations import SEED_CURATIONS
    from yolo_brief.interactive import YoloInteractiveBot
    from yolo_brief.storage.db import YoloDatabase
    from yolo_brief.weather_client import unknown_snapshot

    db = YoloDatabase(":memory:")
    try:
        db.seed_curations(SEED_CURATIONS)
        ch = _Spy(YoloTelegramChannel(token="", dry_run=True), sink, "yolo")
        bot = YoloInteractiveBot(db=db, channel=ch, default_weather=unknown_snapshot("11"))
        bot.handle_update(_msg("/start"))
        _explore(sink, lambda d, n: bot.handle_update({"callback_query": _cq(d, n)}))
    finally:
        db.close()


RUNTIME_DRIVERS = {
    "portal_hub": _run_portal_hub,
    "multi_bot_manager": _run_router,
    "travel_brief": _run_travel,
    "kids_compass": _run_kids,
    "chungyak_brief": _run_chungyak,
    "admission_brief": _run_admission,
    "silver_care": _run_silver,
    "yolo_brief": _run_yolo,
}


@pytest.mark.parametrize("bot", sorted(RUNTIME_DRIVERS))
def test_runtime_keyboards_fit_360px_and_callback_64b(bot: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    sink = _KeyboardSink()
    RUNTIME_DRIVERS[bot](sink)
    assert sink.rows, f"{bot}: no keyboards were emitted (driver did not exercise the bot)"
    violations = sink.violations()
    assert not violations, f"{bot} runtime keyboard overflow:\n" + "\n".join(sorted(set(violations)))


# --------------------------------------------------------------------------
# 3. Direct selected-state fixtures. The bounded BFS above (80 clicks/bot)
#    rarely reaches the "✅/✔ selected" variants of score, birth-year,
#    region and time-window keyboards, so render every one explicitly.
# --------------------------------------------------------------------------

def _assert_fits(where: str, markups: Iterable[Any]) -> None:
    violations: list[str] = []
    seen = 0
    for idx, markup in enumerate(markups):
        seen += sum(len(kb) for kb in _iter_keyboards(markup))
        violations.extend(markup_violations(markup, f"{where}#{idx}"))
    assert seen, f"{where}: fixture rendered no keyboard rows"
    assert not violations, f"{where} overflow:\n" + "\n".join(sorted(set(violations)))


def _texts(markup: dict[str, Any]) -> list[str]:
    return [str(b.get("text", "")) for row in markup["inline_keyboard"] for b in row]


def test_fixture_chungyak_selected_score_birth_regions_fit_360px() -> None:
    from datetime import date

    from chungyak_brief.channels.telegram import ChungyakTelegramChannel
    from chungyak_brief.interactive_bot import BIRTH_DECADES, SCORE_BANDS, ChungyakInteractiveBot
    from chungyak_brief.models import SIDO_CODES, SPECIAL_SUPPLY_TYPES
    from chungyak_brief.storage.db import ChungyakDatabase

    db = ChungyakDatabase(":memory:")
    try:
        bot = ChungyakInteractiveBot(
            db=db,
            channel=ChungyakTelegramChannel(token="", dry_run=True),
            include_samples=True,
            today_provider=lambda: date(2026, 11, 24),
        )
        chat = str(CHAT_ID)
        markups: list[Any] = []
        # Every score band selected (✅ 10점대 .. ✅ 80점대) plus edge scores.
        for score in [min(b + 5, 84) for b in SCORE_BANDS] + [0, 84]:
            profile = db.update_profile(chat, chungyak_score=score)
            markups.append(bot.render_question(profile, "score")[1])
        # Every birth decade selected (✅1960년대 .. ✅2000년대).
        for year in [d + 5 for d in BIRTH_DECADES]:
            profile = db.update_profile(chat, birth_year=year)
            markups.append(bot.render_question(profile, "birth")[1])
        # All regions / special supplies selected at once (worst-case width).
        profile = db.update_profile(
            chat,
            preferred_regions=list(SIDO_CODES.values()),
            special_types=list(SPECIAL_SUPPLY_TYPES),
        )
        for field in ("rg", "sp", "sido", "atype", "price", "ramt"):
            markups.append(bot.render_question(profile, field)[1])
        for step in ("1", "2", "3"):
            markups.append(bot.render_wizard(profile, step)[1])
        for n, code in enumerate(SIDO_CODES):
            bot.handle_update({"callback_query": _cq(f"cy:rr:{code}", n)})
        markups.append(bot.render_regular_regions(chat)[1])
        markups.append(bot.render_regular_price(chat)[1])
        _assert_fits("chungyak", markups)
        # The fixture is not vacuous: selected states really carry the mark.
        assert "✅ 60점대" in _texts(bot.render_question(db.update_profile(chat, chungyak_score=65), "score")[1])
        assert "✅1990년대" in _texts(bot.render_question(db.update_profile(chat, birth_year=1995), "birth")[1])
        assert any(t.startswith("✅") for t in _texts(bot.render_regular_regions(chat)[1]))
    finally:
        db.close()


def test_fixture_travel_selected_region_freq_and_city_pages_fit_360px() -> None:
    from travel_brief.city_catalog import REGION_CODES
    from travel_brief.flight_engine import FlightEngine
    from travel_brief.interactive import CITY_PAGE_SIZE, WEEKLY_FREQ_CODES, TravelInteractiveHandler
    from travel_brief.storage.db import TravelBriefDatabase

    db = TravelBriefDatabase(db_path=":memory:")
    db.add_recipient(str(CHAT_ID), name="u", topic="TRAVEL")
    h = TravelInteractiveHandler(
        bot_token="dummy_token", engine=FlightEngine(live_naver=False), fx_enabled=False, db=db
    )
    try:
        h.cooldown.cooldown_sec = 0
        h.tg = _mock_channel(send_text="900", answer_callback=True)
        h._submit_ui = lambda fn, *a: fn(*a)
        h._safe_edit_message = lambda *a, **k: True
        h._edit_in_place_only = lambda *a, **k: True
        user = {"id": CHAT_ID, "first_name": "테스터"}
        chat = str(CHAT_ID)
        markups: list[Any] = []
        selected: list[str] = []
        for region in REGION_CODES:
            for fq in WEEKLY_FREQ_CODES:
                h.handle_callback_query("cq", chat, 900, f"trv:w:rgn:{region}", user)
                h.handle_callback_query("cq", chat, 900, f"trv:w:fq:{fq}", user)
                markup = h.build_delivery_settings_card(chat)[1]
                markups.append(markup)
                selected += _texts(markup)
        assert any(t.startswith("✅ ") and "중국" in t for t in selected)
        assert "✅ 화·목 주2회" in selected
        for region in REGION_CODES:
            pages = max(1, -(-len(h.catalog.cities_in_region(region)) // CITY_PAGE_SIZE))
            for page in range(pages):
                for mode in ("s", "w"):
                    markups.append(h.build_city_page_card(mode, region, page, chat_id=chat)[1])
        markups.append(h.build_popular_cities_card()[1])
        # Per-city result keyboards, before and after an active price watch.
        codes = sorted(h.catalog.curated_codes | h.catalog.fallback_codes)
        markups += [h.build_inline_keyboard(code, chat_id=chat) for code in ["ALL", *codes]]
        for code in codes[:4]:
            db.upsert_travel_watch(chat, code, 1_250_000)
            markups.append(h.build_inline_keyboard(code, chat_id=chat))
        _assert_fits("travel", markups)
        # Short Japanese city names keep the 3-column grid.
        jp = h.build_city_page_card("s", "JP", 0, chat_id=chat)[1]["inline_keyboard"]
        assert len(jp[0]) == 3
    finally:
        h.shutdown()
        db.close()


def test_fixture_yolo_selected_time_area_profile_fit_360px() -> None:
    from yolo_brief.channels.telegram_card import (
        AREA_SHORT_CODES,
        build_area_keyboard,
        build_more_keyboard,
        build_profile_keyboard,
    )
    from yolo_brief.models import VALID_MBTI_TYPES, SoloArchetype, TimeSlot
    from yolo_brief.storage.db import YoloDatabase

    db = YoloDatabase(":memory:")
    try:
        chat = str(CHAT_ID)
        db.set_user_archetype(chat, SoloArchetype.URBAN_HIPSTER)
        markups: list[Any] = []
        for slot in TimeSlot:
            more = build_more_keyboard(db.set_preferred_time_slot(chat, slot))
            markups.append(more)
            slot_rows = [
                r for r in more["inline_keyboard"]
                if str(r[0].get("callback_data", "")).startswith("yolo:slot:")
            ]
            assert [len(r) for r in slot_rows] == [2, 2], "time window must be a 2x2 grid"
            assert sum(t.startswith("✔") for r in slot_rows for t in (b["text"] for b in r)) == 1
        for code in AREA_SHORT_CODES.values():
            markups.append(build_area_keyboard(db.set_weather_area_code(chat, code)))
        for lvl, mbti in zip(range(1, 6), VALID_MBTI_TYPES):
            db.set_user_mbti(chat, mbti)
            markups.append(build_profile_keyboard(db.set_user_solo_level(chat, lvl)))
        _assert_fits("yolo", markups)
    finally:
        db.close()


def test_fixture_router_selected_targets_and_swap_fit_360px() -> None:
    import gc
    import tempfile
    from types import SimpleNamespace

    from market_brief.multi_bot_manager import TARGET_SELECTION_CONFIG, MultiBotInteractionRouter
    from market_brief.storage.db import MarketBriefDatabase
    from market_brief.subscription_engine import SubscriptionEngine

    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    try:
        engine = SubscriptionEngine(MarketBriefDatabase(db_path=str(Path(tmp.name) / "f.sqlite3")))
        router = MultiBotInteractionRouter(engine)
        # The menu bot is never a subscription slot, so it is not part of swap prompts.
        bots = [b for b in engine.list_bots() if b["bot_id"] != "menu_bot"]
        by_id = {b["bot_id"]: b for b in bots}
        uid = str(CHAT_ID)
        markups: list[Any] = []
        for bot_id, cfg in TARGET_SELECTION_CONFIG.items():
            meta = by_id.get(bot_id, {"icon_emoji": "🎯", "name": bot_id})
            fake = SimpleNamespace(bot_id=bot_id, name=meta["name"], icon_emoji=meta["icon_emoji"])
            for row in cfg["options"]:
                for opt in row:
                    router._user_targets[(uid, bot_id)] = opt["code"]
                    kb = router._build_target_selection_keyboard(fake, uid, "KwMenu_bot")
                    markups.append({"inline_keyboard": kb})
                    assert any(t.startswith("✅ ") for t in _texts({"inline_keyboard": kb}))
        # Swap prompt: every installed bot is active, every bot is the target.
        active = [{"bot_id": b["bot_id"], "bot_name": b["name"], "icon_emoji": b["icon_emoji"]} for b in bots]
        res = {
            "tier": {"tier_code": "FREE", "name": "FREE"},
            "max_slots": len(active),
            "used_slots": len(active),
            "active_subscriptions": active,
        }
        current = SimpleNamespace(bot_id="menu_bot", name="메뉴", icon_emoji="🧭")
        for target in bots:
            for prefix in ("menu", "info"):
                out = router._render_quota_exceeded_prompt(uid, current, target, res, prefix)
                markups.append({"inline_keyboard": out["inline_keyboard"]})
        _assert_fits("router", markups)
    finally:
        gc.collect()
        tmp.cleanup()
