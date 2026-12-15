"""Unit tests for SilverCare (실버케어): age/region matching, A/B/C grades, TG-01/02/04 rules,
storage, wizard flow, weekly idempotent dispatch. All DBs are ':memory:' ([TG-06])."""
from __future__ import annotations
import html
import io
import json
import urllib.error
from datetime import date

import pytest

from market_brief.channels.tg_ui_style import NAV_SETTINGS
from silver_care.channels.telegram import (
    SafeTelegramDispatcher,
    SilverTelegramChannel,
    TelegramAPIError,
    TelegramRateLimiter,
)
from silver_care.channels.telegram_card import (
    TG_MAX_HTML_LEN,
    TG_MAX_VISIBLE_LEN,
    format_benefit_card,
    format_candidate_list,
    format_kakao_share_html,
    format_kakao_share_text,
    format_main_menu,
    format_parent_peace_card,
    format_parent_peace_text,
    format_proxy_action_kit,
    format_single_mission_card,
    format_phone_script,
    format_weekly_briefing,
    measure_message,
)
from silver_care.fixtures.seed_benefits import SEED_BENEFITS
from silver_care.interactive import (
    MAX_CALLBACK_BYTES,
    SilverCareInteractiveBot,
    build_detail_keyboard,
    build_list_keyboard,
    build_main_menu_keyboard,
    build_mission_keyboard,
    build_mission_status_keyboard,
    build_settings_keyboard,
    build_wizard_keyboard,
    cb,
)
from silver_care.matching import evaluate_benefit, match_benefits, rank_missions, select_primary_mission
from silver_care.models import (
    MissionStatus,
    ParentProfile,
    ReliabilityGrade,
    SilverBenefit,
    normalize_sido_code,
)
from silver_care.storage.db import SilverCareDatabase
from silver_care.weekly import build_weekly_messages, rotate_matches, weekly_dispatch_key

YEAR = 2026
BY_ID = {b.id: b for b in SEED_BENEFITS}


def _parent(**kw) -> ParentProfile:
    base = dict(id=1, chat_id=100, alias="엄마", birth_year=1954, sido_code="51", sigungu_name="원주시",
                living_type="ALONE", is_pension_receiver=-1, is_low_income=-1)
    base.update(kw)
    return ParentProfile(**base)


def _benefit(**kw) -> SilverBenefit:
    base = dict(id=999, title="테스트", jurisdiction_type="NATIONAL", category="MEDICAL", min_age=65,
                target_income="ALL", target_living="ANY", support_amount="1만원",
                is_pre_approval_required=False, requires_prescription=False, region_code="ALL",
                agency_name="주민센터", application_period="상시", detail_guide="안내",
                phone_script="문의", parent_msg_template="{alias}, 안내")
    base.update(kw)
    return SilverBenefit(**base)


def _all_callbacks(markup: dict) -> list[str]:
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row if "callback_data" in b]


@pytest.fixture
def db():
    d = SilverCareDatabase(":memory:")
    d.upsert_benefits(SEED_BENEFITS)
    yield d
    d.close()


# ── Seed data facts ──────────────────────────────────────────
class TestSeedFacts:
    def test_seed_count_and_unique_ids(self):
        assert len(SEED_BENEFITS) >= 30
        assert len(BY_ID) == len(SEED_BENEFITS)

    def test_gpt_audited_figures(self):
        assert BY_ID[1].min_age == 65 and "2개" in BY_ID[1].support_amount and "30%" in BY_ID[1].support_amount
        assert BY_ID[2].min_age == 65 and "7년" in BY_ID[2].support_amount  # 틀니 65세 (70세 아님)
        knee = BY_ID[5]
        assert knee.min_age == 60 and knee.is_pre_approval_required and knee.target_income == "LOW_INCOME"
        assert "120만원" in knee.support_amount
        assert "349,700" in BY_ID[13].support_amount and "559,520" in BY_ID[13].support_amount
        assert "12,100" in BY_ID[14].support_amount
        massage = BY_ID[10]
        assert massage.requires_prescription and massage.is_local and massage.min_age == 60

    def test_templates_have_alias_placeholder(self):
        assert all("{alias}" in b.parent_msg_template for b in SEED_BENEFITS)


# ── Age / region ─────────────────────────────────────────────
class TestAgeAndRegion:
    def test_age_in_year(self):
        assert _parent(birth_year=1954).age_in(YEAR) == 72

    def test_too_young_excluded(self):
        assert evaluate_benefit(_benefit(min_age=65), _parent(birth_year=1962), YEAR) is None  # 64 at most

    def test_exact_threshold_year_is_grade_b(self):
        # 1961년생 → 2026년 생일 이후 만 65세: 생일 미도래 가능성 → B
        m = evaluate_benefit(_benefit(min_age=65), _parent(birth_year=1961), YEAR)
        assert m is not None and m.grade == ReliabilityGrade.GRADE_B
        assert any(ok is None for _, ok in m.checks)

    def test_one_year_past_threshold_is_grade_a(self):
        m = evaluate_benefit(_benefit(min_age=65), _parent(birth_year=1960), YEAR)
        assert m.grade == ReliabilityGrade.GRADE_A

    @pytest.mark.parametrize("raw,expected", [("42", "51"), ("45", "52"), ("51", "51"), ("all", "ALL"), ("11", "11")])
    def test_sido_normalization(self, raw, expected):
        assert normalize_sido_code(raw) == expected

    def test_legacy_code_matches_new_code(self):
        b = _benefit(jurisdiction_type="LOCAL", region_code="42")
        assert evaluate_benefit(b, _parent(sido_code="51"), YEAR) is not None

    def test_other_region_excluded(self):
        assert evaluate_benefit(BY_ID[11], _parent(sido_code="51"), YEAR) is None  # 서울 전용
        assert evaluate_benefit(BY_ID[11], _parent(sido_code="11"), YEAR) is not None


# ── Grade engine ─────────────────────────────────────────────
class TestGrades:
    def test_national_all_conditions_is_a(self):
        assert evaluate_benefit(BY_ID[1], _parent(), YEAR).grade == ReliabilityGrade.GRADE_A

    def test_unknown_income_is_b(self):
        assert evaluate_benefit(BY_ID[13], _parent(is_pension_receiver=-1), YEAR).grade == ReliabilityGrade.GRADE_B

    def test_pension_receiver_is_a(self):
        assert evaluate_benefit(BY_ID[13], _parent(is_pension_receiver=1), YEAR).grade == ReliabilityGrade.GRADE_A

    def test_low_income_no_excludes(self):
        assert evaluate_benefit(BY_ID[5], _parent(is_low_income=0), YEAR) is None

    def test_prescription_forces_b_and_caution(self):
        m = evaluate_benefit(BY_ID[5], _parent(is_low_income=1, is_pension_receiver=1), YEAR)
        assert m.grade == ReliabilityGrade.GRADE_B
        assert any("사전신청" in c for c in m.cautions) and any("진단서" in c for c in m.cautions)

    def test_nationwide_local_is_c(self):
        assert evaluate_benefit(BY_ID[9], _parent(), YEAR).grade == ReliabilityGrade.GRADE_C

    def test_region_specific_local_is_at_most_b(self):
        m = evaluate_benefit(BY_ID[11], _parent(sido_code="11"), YEAR)
        assert m.grade == ReliabilityGrade.GRADE_B

    def test_alone_only_excludes_couple(self):
        assert evaluate_benefit(BY_ID[21], _parent(living_type="COUPLE"), YEAR) is None
        assert evaluate_benefit(BY_ID[21], _parent(living_type="ALONE"), YEAR) is not None

    def test_sorted_by_grade(self):
        ranks = [m.grade.rank for m in match_benefits(SEED_BENEFITS, _parent(), YEAR)]
        assert ranks == sorted(ranks)


# ── TG-04 callbacks ──────────────────────────────────────────
class TestCallbacks:
    def test_cb_rejects_oversize(self):
        with pytest.raises(ValueError):
            cb("x" * 70)

    def test_all_keyboards_within_64_bytes(self):
        big = 2_147_483_647
        parent = _parent(id=big)
        matches = match_benefits(SEED_BENEFITS, parent, YEAR)
        markups = [
            build_main_menu_keyboard([parent], True),
            build_list_keyboard(parent, matches, 0),
            build_list_keyboard(parent, matches, 3),
            build_detail_keyboard(big, 999, 99, True),
        ]
        markups += [build_wizard_keyboard(s, {"decade": 1950}) for s in
                    ("alias", "decade", "year", "region", "sigungu", "living", "income")]
        for mk in markups:
            for data in _all_callbacks(mk):
                assert len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES
                assert data.startswith("SC:") and data.isascii()


# ── TG-01 / TG-02 formatting ─────────────────────────────────
class TestFormatting:
    def _assert_limits(self, text: str):
        html_len, visible_len = measure_message(text)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN

    def test_all_cards_within_limits(self):
        for parent in (_parent(), _parent(sido_code="11", is_low_income=1, is_pension_receiver=1)):
            matches = match_benefits(SEED_BENEFITS, parent, YEAR)
            self._assert_limits(format_candidate_list(parent, matches, 0, YEAR))
            for m in matches:
                self._assert_limits(format_benefit_card(parent, m, True, YEAR))
                self._assert_limits(format_phone_script(m.benefit, parent))
                self._assert_limits(format_kakao_share_html(m.benefit, parent.alias))

    def test_html_escape(self):
        evil = _benefit(title="<script>x</script>", support_amount="A & B", detail_guide="<b>bad</b>")
        parent = _parent(alias="<엄마>", sigungu_name="<i>구</i>")
        m = evaluate_benefit(evil, parent, YEAR)
        card = format_benefit_card(parent, m, False, YEAR)
        assert "<script>" not in card and "&lt;script&gt;" in card and "A &amp; B" in card
        assert "<b>bad</b>" not in card
        assert "&lt;엄마&gt;" in card
        script = format_phone_script(evil, parent)
        assert "<i>구</i>" not in script
        assert "<script>" not in format_kakao_share_html(evil, "<엄마>")
        assert "<엄마>" not in format_main_menu([parent])

    def test_only_allowed_tags(self):
        import re
        parent = _parent()
        m = match_benefits(SEED_BENEFITS, parent, YEAR)[0]
        for text in (format_benefit_card(parent, m), format_phone_script(m.benefit, parent),
                     format_kakao_share_html(m.benefit, "엄마"), format_single_mission_card(parent, m)):
            tags = {t.lower() for t in re.findall(r"</?([a-zA-Z]+)", text)}
            assert tags <= {"b", "i", "code", "pre", "a", "blockquote"}
            assert re.search(r"<blockquote\s", text) is None  # [TG-02] plain <blockquote> only
            assert "━━━━━━━━━━━━━━━" not in text and "───────────────" not in text  # 14-char divider

    def test_kakao_text_substitutes_alias(self):
        text = format_kakao_share_text(BY_ID[5], "아빠")
        assert text.startswith("아빠,") and "{alias}" not in text
        assert "먼저 신청" in text  # pre-approval reminder

    def test_phone_script_pre_approval_question(self):
        assert "승인" in format_phone_script(BY_ID[5])
        assert "승인까지" not in format_phone_script(BY_ID[1])

    def test_card_includes_proxy_docs_and_prescription(self):
        parent = _parent(is_low_income=1, is_pension_receiver=1)
        card = format_benefit_card(parent, evaluate_benefit(BY_ID[5], parent, YEAR))
        for doc in ("부모님 신분증", "가족관계증명서", "위임장", "진단서"):
            assert doc in card

    def test_weekly_briefing_within_limits(self):
        parents = [_parent(id=i, alias=f"부모{i}") for i in range(5)]
        sections = [(p, match_benefits(SEED_BENEFITS, p, YEAR)) for p in parents]
        self._assert_limits(format_weekly_briefing(sections, [b.title for b in SEED_BENEFITS], "11월 8일", YEAR))


# ── Storage ──────────────────────────────────────────────────
class TestStorage:
    def test_seed_roundtrip(self, db):
        assert db.count_benefits() == len(SEED_BENEFITS)
        assert db.get_benefit(5) == BY_ID[5]
        db.upsert_benefits(SEED_BENEFITS)  # idempotent
        assert db.count_benefits() == len(SEED_BENEFITS)

    def test_parent_crud_and_ownership(self, db):
        pid = db.save_parent(_parent(id=0, sido_code="42"))
        assert db.get_parent(pid).sido_code == "51"
        assert db.get_parent(pid, chat_id=100) is not None
        assert db.get_parent(pid, chat_id=999) is None
        assert db.delete_parent(pid, 999) is False
        db.toggle_bookmark(100, pid, 1)
        assert db.delete_parent(pid, 100) is True
        assert db.list_bookmarks(100) == []

    def test_bookmark_toggle(self, db):
        assert db.toggle_bookmark(1, 1, 5) is True
        assert db.is_bookmarked(1, 1, 5)
        assert db.toggle_bookmark(1, 1, 5) is False
        assert not db.is_bookmarked(1, 1, 5)

    def test_weekly_opt_out(self, db):
        db.save_parent(_parent(id=0, chat_id=1))
        db.save_parent(_parent(id=0, chat_id=2))
        db.set_weekly_opt_in(2, False)
        assert db.list_weekly_chat_ids() == [1]

    def test_dispatch_log(self, db):
        assert not db.has_dispatched("k", 1)
        db.log_dispatch("k", 1, "FAILED_429")
        assert not db.has_dispatched("k", 1)  # failures may be retried
        db.log_dispatch("k", 1, "SUCCESS")
        assert db.has_dispatched("k", 1)


# ── Interactive flow ─────────────────────────────────────────
class FakeChannel:
    def __init__(self):
        self.calls: list[tuple] = []

    def send_message(self, chat_id, text, reply_markup=None, disable_notification=False):
        self.calls.append(("send", chat_id, text, reply_markup))
        return len(self.calls)

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.calls.append(("edit", chat_id, text, reply_markup))
        return True

    def answer_callback_query(self, cq_id, text=""):
        self.calls.append(("ack", cq_id, text))
        return True


def _tap(bot, data, chat_id=7, n=0):
    bot.handle_update({"callback_query": {"id": f"cb{n}", "data": data,
                                          "message": {"message_id": 55, "chat": {"id": chat_id}}}})


class TestInteractive:
    def _register(self, bot, chat_id=7):
        _tap(bot, cb("new"), chat_id)
        _tap(bot, cb("a", "M"), chat_id)
        _tap(bot, cb("dc", 1950), chat_id)
        _tap(bot, cb("y", 1954), chat_id)
        _tap(bot, cb("r", "42"), chat_id)
        bot.handle_update({"message": {"chat": {"id": chat_id}, "text": "원주<b>시"}})
        _tap(bot, cb("l", "ALONE"), chat_id)
        _tap(bot, cb("i", "UNK"), chat_id)

    def test_full_wizard_creates_parent(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        self._register(bot)
        parents = db.list_parents(7)
        assert len(parents) == 1
        p = parents[0]
        assert (p.alias, p.birth_year, p.sido_code, p.sigungu_name, p.living_type) == ("엄마", 1954, "51", "원주시", "ALONE")
        assert "자녀가 대신 신청할 1순위 복지" in ch.calls[-1][2]  # mission card, not the 28-item list
        assert "기초연금" in ch.calls[-1][2]
        assert db.get_draft(7) == {}

    def test_ack_is_first_call(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("m"))
        assert ch.calls[0][0] == "ack"

    def test_detail_bookmark_and_script(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        self._register(bot)
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("b", pid, 1, 0))
        assert db.is_bookmarked(7, pid, 1)
        assert "⭐ 찜 해제" in json.dumps(ch.calls[-1][3], ensure_ascii=False)
        _tap(bot, cb("t", pid, 1, 0))
        assert "통화 대본" in ch.calls[-1][2]
        _tap(bot, cb("k", pid, 1, 0))
        assert "<pre>이번에 " in ch.calls[-1][2] and "엄마" not in ch.calls[-1][2]

    def test_other_chat_cannot_access_parent(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        self._register(bot, chat_id=7)
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("d", pid, 1, 0), chat_id=8)
        assert "부모님 복지 대리신청 비서" in ch.calls[-1][2]  # bounced to menu
        _tap(bot, cb("b", pid, 1, 0), chat_id=8)
        assert db.list_bookmarks(8) == [] and db.list_bookmarks(7) == []
        _tap(bot, cb("xy", pid), chat_id=8)
        assert db.get_parent(pid) is not None

    def test_delete_requires_confirm(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        self._register(bot)
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("x", pid))
        assert db.get_parent(pid) is not None and "삭제할까요" in ch.calls[-1][2]
        _tap(bot, cb("xy", pid))
        assert db.get_parent(pid) is None

    def test_malformed_and_stale_callbacks(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        for data in ("SC:d:abc", "SC:y:1954", "SC:zz", "XX:m", "SC:L:1:x"):
            _tap(bot, data)
        acks = [c for c in ch.calls if c[0] == "ack"]
        assert len(acks) == 5
        assert db.list_parents(7) == []

    def test_stale_pager_is_clamped(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        self._register(bot)
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("all", pid, 99))
        assert "페이지" in ch.calls[-1][2] and "받을 수 있는 혜택" in ch.calls[-1][2]


# ── Weekly dispatch ──────────────────────────────────────────
class _Opener:
    """Fake urlopen returning queued responses (dict → 200 OK, int → HTTPError)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, req, timeout=0):
        self.requests.append(json.loads(req.data.decode("utf-8")))
        r = self.responses.pop(0)
        if isinstance(r, int):
            body = json.dumps({"ok": False, "description": "x", "parameters": {"retry_after": 1}}).encode()
            raise urllib.error.HTTPError(req.full_url, r, "err", {}, io.BytesIO(body))
        return io.BytesIO(json.dumps(r).encode())


class TestWeekly:
    def test_dispatch_key(self):
        assert weekly_dispatch_key(date(2026, 11, 8)) == "weekly:2026-W45"

    def test_rotation_changes_weekly(self):
        matches = match_benefits(SEED_BENEFITS, _parent(), YEAR)
        a, b = rotate_matches(matches, 1), rotate_matches(matches, 2)
        assert len(a) == 3 and [m.benefit.id for m in a] != [m.benefit.id for m in b]

    def test_build_and_idempotent_dispatch(self, db):
        db.save_parent(_parent(id=0, chat_id=1))
        db.save_parent(_parent(id=0, chat_id=2, alias="아빠"))
        key, messages = build_weekly_messages(db, date(2026, 11, 8))
        assert [c for c, _ in messages] == [1, 2]
        ok = {"ok": True, "result": {"message_id": 1}}
        channel = SilverTelegramChannel("T", opener=_Opener([ok, 429, ok]))
        sleeps: list[float] = []
        dispatcher = SafeTelegramDispatcher(TelegramRateLimiter(sleep=lambda s: None), sleep=sleeps.append)
        stats = dispatcher.dispatch(channel, db, key, messages)
        assert stats["success"] == 2 and stats["failed"] == 0 and sleeps  # 429 backed off
        again = dispatcher.dispatch(channel, db, key, messages)
        assert again["skipped"] == 2 and again["success"] == 0

    def test_blocked_user_not_counted_as_failure(self, db):
        channel = SilverTelegramChannel("T", opener=_Opener([403]))
        dispatcher = SafeTelegramDispatcher(TelegramRateLimiter(sleep=lambda s: None), sleep=lambda s: None)
        stats = dispatcher.dispatch(channel, db, "k", [(1, "hi")])
        assert stats["blocked"] == 1 and stats["failed"] == 0

    def test_api_error_carries_retry_after(self):
        channel = SilverTelegramChannel("T", opener=_Opener([429]))
        with pytest.raises(TelegramAPIError) as ei:
            channel.send_message(1, "x")
        assert ei.value.code == 429 and ei.value.retry_after == 1.0

    def test_edit_not_modified_is_success(self):
        class _NotModified(_Opener):
            def __call__(self, req, timeout=0):
                body = json.dumps({"ok": False, "description": "Bad Request: message is not modified"}).encode()
                raise urllib.error.HTTPError(req.full_url, 400, "err", {}, io.BytesIO(body))
        assert SilverTelegramChannel("T", opener=_NotModified([])).edit_message_text(1, 2, "x") is True


def test_rate_limiter_per_chat_interval():
    t = [0.0]
    waits: list[float] = []

    def sleep(s):
        waits.append(s)
        t[0] += s

    lim = TelegramRateLimiter(sleep=sleep, clock=lambda: t[0])
    lim.wait_before_send(1)
    lim.wait_before_send(1)
    assert waits and waits[-1] == pytest.approx(1.0)
    lim.wait_before_send(2)
    assert waits[-1] == pytest.approx(0.04)


def test_demo_runs_without_file_writes(tmp_path, monkeypatch, capsys):
    import silver_bot_runner
    monkeypatch.chdir(tmp_path)
    silver_bot_runner.run_demo()
    out = capsys.readouterr().out
    assert "통화 대본" in out and "강원 원주시" in out
    assert list(tmp_path.iterdir()) == []


# ── Step 1: High-Density Field Guides & Web Report Tests ───────
class TestStep1FieldGuides:
    def test_top10_field_guides_present(self):
        guides = [b for b in SEED_BENEFITS if b.has_field_guide]
        assert len(guides) == 10
        expected_ids = {1, 2, 3, 5, 7, 8, 10, 13, 14, 25}
        assert {b.id for b in guides} == expected_ids

    def test_field_guide_structure(self):
        for b in SEED_BENEFITS:
            if not b.has_field_guide:
                continue
            assert len(b.documents) >= 1
            for doc in b.documents:
                assert "name" in doc and "issuer" in doc and "required" in doc
            assert len(b.application_steps) >= 3
            assert len(b.rejection_response) > 10
            if b.source_url:
                assert b.source_url.startswith("https://")

    def test_knee_surgery_strict_pre_approval_warning(self):
        knee = BY_ID[5]
        assert knee.is_pre_approval_required is True
        assert any("수술 전" in w for w in knee.warning_notes)
        assert "소급" in knee.rejection_response or "승인" in knee.rejection_response

    def test_database_preserves_field_guides(self, db):
        knee = db.get_benefit(5)
        assert knee is not None
        assert knee.has_field_guide is True
        assert len(knee.documents) >= 1
        assert len(knee.application_steps) >= 3
        assert len(knee.warning_notes) >= 1


class TestWebReport:
    def test_generate_web_report(self, tmp_path):
        from silver_care.web_report import generate_silver_web_report
        out_path = tmp_path / "reports" / "silver_latest.html"
        res = generate_silver_web_report(SEED_BENEFITS, out_path)
        assert res.exists()
        content = res.read_text(encoding="utf-8")

        # HTML validity & responsiveness
        assert "<!DOCTYPE html>" in content
        assert '<meta name="viewport" content="width=device-width, initial-scale=1.0' in content
        assert "2026 대한민국" in content
        assert "부모님 복지 대백과" in content

        # 10 core guides rendered
        for gid in [1, 2, 3, 5, 7, 8, 10, 13, 14, 25]:
            assert f'id="benefit-{gid}"' in content

        # PII-Zero Invariant: No user personal data, chat IDs, or private tokens
        for forbidden in ["chat_id", "7820975792", "SILVER_TELEGRAM_BOT_TOKEN", "bot_token"]:
            assert forbidden not in content

        # All URLs are HTTPS
        import re
        urls = re.findall(r'href="(http[^"]+)"', content)
        for u in urls:
            assert u.startswith("https://"), f"Non-HTTPS URL found: {u}"

    def test_gov24_benefit_is_rendered_with_dynamic_catalog_metadata(self, tmp_path):
        from silver_care.web_report import generate_silver_web_report

        gov24 = _gov24(
            id=100001,
            title="서울 어르신 교통비 지원",
            jurisdiction_type="LOCAL",
            region_code="11",
            agency_name="서울시 접수기관",
            source_agency="서울특별시",
            application_end="2026-12-31",
        )
        out_path = tmp_path / "reports" / "silver_latest.html"
        content = generate_silver_web_report([*SEED_BENEFITS, gov24], out_path).read_text(encoding="utf-8")

        assert gov24.title in content
        assert "[보조금24]" in content
        assert "소관기관: 서울특별시" in content
        assert "지역: 서울" in content
        assert "마감: 2026-12-31" in content
        assert f"전체 {len(SEED_BENEFITS) + 1}개 복지 카탈로그" in content
        for forbidden in ("7820975792", "chat_id", "SILVER_TELEGRAM_BOT_TOKEN", "bot_token"):
            assert forbidden not in content

    def test_detail_keyboard_has_web_report_button(self):
        kb = build_detail_keyboard(pid=1, bid=5, page=0, bookmarked=False)
        buttons = [b for row in kb["inline_keyboard"] for b in row]
        url_btns = [b for b in buttons if "url" in b]
        assert len(url_btns) == 1
        assert "silver_latest.html" in url_btns[0]["url"]
        assert "상세 리포트" in url_btns[0]["text"]


# ── 실버케어 2.0: 자녀 대리신청 1순위 미션 ─────────────────────
class TestMissionSelection:
    def test_basic_pension_is_primary_for_non_receiver(self):
        parent = _parent(is_pension_receiver=-1)
        primary = select_primary_mission(match_benefits(SEED_BENEFITS, parent, YEAR), parent)
        assert primary.benefit.id == 13

    def test_pension_receiver_skips_basic_pension(self):
        parent = _parent(is_pension_receiver=1, is_low_income=1)
        ids = [m.benefit.id for m in rank_missions(match_benefits(SEED_BENEFITS, parent, YEAR), parent)]
        assert 13 not in ids
        assert ids[:4] == [8, 5, 7, 14]  # 장기요양 → 무릎 → 치매 → 통신비(수급자)

    def test_telecom_requires_known_pension_receiver(self):
        parent = _parent(is_pension_receiver=-1)
        ids = [m.benefit.id for m in rank_missions(match_benefits(SEED_BENEFITS, parent, YEAR), parent, 10)]
        assert 14 not in ids and ids[:4] == [13, 8, 5, 7]

    def test_under_65_falls_back_to_60s_benefits(self):
        parent = _parent(birth_year=1964)  # 만 61~62세
        ids = [m.benefit.id for m in rank_missions(match_benefits(SEED_BENEFITS, parent, YEAR), parent)]
        assert 13 not in ids and 8 not in ids
        assert ids[:2] == [5, 7]

    def test_rest_ordered_grade_a_first_and_capped_at_five(self):
        parent = _parent()
        matches = match_benefits(SEED_BENEFITS, parent, YEAR)
        ranked = rank_missions(matches, parent)
        assert len(ranked) == 5 and len({m.benefit.id for m in ranked}) == 5
        tail = [m.grade.rank for m in rank_missions(matches, parent, 10)[4:]]
        assert tail == sorted(tail)

    def test_no_matches_returns_none(self):
        assert select_primary_mission([], _parent()) is None
        assert rank_missions([], _parent()) == []


class TestMissionStorage:
    def test_default_none_then_upsert(self, db):
        pid = db.save_parent(_parent(id=0))
        assert db.get_mission(100, pid, 13) is None
        m = db.set_mission_status(100, pid, 13, "CONSENT_NEEDED")
        assert m.status == "CONSENT_NEEDED" and m.status_label == "부모님 확인" and m.status_badge == "🟡"
        m2 = db.set_mission_status(100, pid, 13, MissionStatus.RECEIVING.value)
        assert m2.id == m.id and m2.status_label == "수급 중" and m2.status_badge == "🟢"
        assert [x.benefit_id for x in db.list_missions(100, pid)] == [13]

    def test_full_status_transition(self, db):
        for s in MissionStatus:
            assert db.set_mission_status(1, 1, 5, s.value).status == s.value
        assert len(db.list_missions(1, 1)) == 1

    def test_invalid_status_rejected(self, db):
        with pytest.raises(ValueError):
            db.set_mission_status(1, 1, 5, "HACKED")
        assert db.get_mission(1, 1, 5) is None

    def test_missions_isolated_by_chat(self, db):
        db.set_mission_status(1, 1, 5, "SUBMITTED")
        assert db.get_mission(2, 1, 5) is None
        assert db.list_missions(2, 1) == []

    def test_delete_parent_cascades_missions(self, db):
        pid = db.save_parent(_parent(id=0))
        db.set_mission_status(100, pid, 13, "SUBMITTED")
        db.set_mission_status(100, pid, 8, "DOCS_PREPARING")
        assert db.delete_parent(pid, 100) is True
        assert db.list_missions(100, pid) == []


class TestMissionFormatting:
    def _assert_limits(self, text: str):
        html_len, visible_len = measure_message(text)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN

    def test_single_mission_card_content(self):
        parent = _parent()
        matches = match_benefits(SEED_BENEFITS, parent, YEAR)
        card = format_single_mission_card(parent, matches[0], None, 1, 5, len(matches), YEAR)
        assert "자녀가 대신 신청할 1순위 복지" in card and "(1/5)" in card
        assert "미착수" in card and "⚪" in card
        assert f"<b>{len(matches)}개</b>" in card
        assert "대신 신청할 수 있어요" in card

    def test_mission_card_shows_status_and_pre_approval(self, db):
        parent = _parent(is_low_income=1, is_pension_receiver=1)
        knee = evaluate_benefit(BY_ID[5], parent, YEAR)
        mission = db.set_mission_status(100, 1, 5, "SUBMITTED")
        card = format_single_mission_card(parent, knee, mission, 2, 5, 28, YEAR)
        assert "대리접수 완료" in card and "🟣" in card and "사전승인" in card
        assert "사전승인" not in format_single_mission_card(parent, evaluate_benefit(BY_ID[7], parent, YEAR))

    def test_proxy_kit_docs_and_consent_warning(self):
        parent = _parent(is_low_income=1, is_pension_receiver=1)
        kit = format_proxy_action_kit(parent, BY_ID[13])
        for doc in ("부모님 신분증 원본", "자녀(신청인) 신분증", "가족관계증명서", "위임장"):
            assert doc in kit
        assert "금융정보등 제공동의서" in kit and "자필" in kit
        assert "읍면동 주민센터 복지팀" in kit
        # 소득 무관 혜택에는 금융정보 동의서 경고를 띄우지 않는다
        assert "금융정보등 제공동의서" not in format_proxy_action_kit(parent, BY_ID[7])
        knee_kit = format_proxy_action_kit(parent, BY_ID[5])
        assert "진단서" in knee_kit and "사전승인" in knee_kit

    def test_peace_card_finance_vs_other(self):
        fin = format_parent_peace_text(BY_ID[13])
        assert fin.startswith("이번에 기초연금 알아보고") and "매달 통장으로" in fin
        other = format_parent_peace_text(BY_ID[7])
        assert other.startswith(f"이번에 {BY_ID[7].title} 알아봤는데 제가 신청해둘게요.") and "통장" not in other
        assert len(fin.splitlines()) == 2 and len(other.splitlines()) == 2
        assert "병원 가시기 전에 제가 미리 신청" in format_parent_peace_text(BY_ID[5])  # pre-approval

    def test_peace_text_has_no_honorific(self):
        for b in SEED_BENEFITS:
            text = format_parent_peace_text(b)
            assert text.startswith(f"이번에 {b.title} ")
            for alias in ("엄마", "아빠", "어머님", "아버님", "{alias}"):
                assert alias not in text

    def test_peace_card_pii_zero(self):
        parent = _parent(id=424242, chat_id=7820975792, birth_year=1954, sigungu_name="원주시")
        for b in SEED_BENEFITS:
            card = format_parent_peace_card(b)
            for forbidden in ("1954", "원주", "강원", "7820975792", "424242", "chat_id", "위임장", "금융정보"):
                assert forbidden not in card

    def test_new_cards_escape_and_limits(self):
        import re
        evil = _benefit(title="<script>x</script>", support_amount="A & B", agency_name="<b>기관</b>",
                        target_income="PENSION_70", category="FINANCE")
        parent = _parent(alias="<엄마>", sigungu_name="<i>구</i>", is_pension_receiver=1)
        m = evaluate_benefit(evil, parent, YEAR)
        for text in (format_single_mission_card(parent, m), format_proxy_action_kit(parent, evil),
                     format_parent_peace_card(evil)):
            assert "<script>" not in text and "<엄마>" not in text and "<b>기관</b>" not in text
            assert {t.lower() for t in re.findall(r"</?([a-zA-Z]+)", text)} <= {"b", "i", "code", "pre", "a", "blockquote"}
            assert re.search(r"<blockquote\s", text) is None  # [TG-02] plain <blockquote> only
        for p in (_parent(), _parent(sido_code="11", is_low_income=1, is_pension_receiver=1)):
            for m in match_benefits(SEED_BENEFITS, p, YEAR):
                self._assert_limits(format_single_mission_card(p, m, None, 5, 5, 31, YEAR))
                self._assert_limits(format_proxy_action_kit(p, m.benefit))
                self._assert_limits(format_parent_peace_card(m.benefit))

    def test_mission_keyboards_within_64_bytes(self):
        big = 2_147_483_647
        for mk in (build_mission_keyboard(big, 999, 4, 5), build_mission_status_keyboard(big, 999, "CONSENT_NEEDED")):
            for data in _all_callbacks(mk):
                assert len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES
                assert data.startswith("SC:") and data.isascii()


class TestMissionInteractive:
    def _bot(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        TestInteractive()._register(bot)
        return ch, bot, db.list_parents(7)[0].id

    def test_L_shows_primary_mission_not_list(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("L", pid, 0))
        text = ch.calls[-1][2]
        assert "1순위 복지" in text and "기초연금" in text and "페이지" not in text
        datas = _all_callbacks(ch.calls[-1][3])
        assert cb("prx", pid, 13) in datas and cb("all", pid, 0) in datas and cb("nxt", pid, 13, 1) in datas

    def test_next_mission_cycles_up_to_five(self, db):
        ch, bot, pid = self._bot(db)
        seen = []
        for idx in range(6):
            _tap(bot, cb("nxt", pid, 0, idx))
            seen.append(ch.calls[-1][2])
        assert "(1/5)" in seen[0] and "(5/5)" in seen[4]
        assert "(5/5)" in seen[5]  # out-of-range index is clamped
        nxt_btns = [d for d in _all_callbacks(ch.calls[-1][3]) if d.startswith("SC:nxt:")]
        assert nxt_btns and nxt_btns[0].endswith(":0")  # wraps back to the first mission

    def test_status_picker_and_save(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("mst", pid, 13))
        assert "진행 상태를 골라주세요" in ch.calls[-1][2]
        assert len([d for d in _all_callbacks(ch.calls[-1][3]) if d.startswith("SC:mss:")]) == 5
        _tap(bot, cb("mss", pid, 13, "DOCS_PREPARING"))
        assert db.get_mission(7, pid, 13).status == "DOCS_PREPARING"
        assert "서류 준비" in ch.calls[-1][2] and "기초연금" in ch.calls[-1][2]  # back on the same mission
        assert ch.calls[-2] == ("ack", "cb0", "📌 진행 상태를 저장했어요")

    def test_invalid_status_and_foreign_chat_rejected(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("mss", pid, 13, "BOGUS"))
        assert db.get_mission(7, pid, 13) is None
        _tap(bot, cb("mss", pid, 13, "SUBMITTED"), chat_id=8)
        assert db.get_mission(8, pid, 13) is None and db.get_mission(7, pid, 13) is None

    def test_mission_tools_return_to_mission_card(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("prx", pid, 13))
        assert "자녀 대리신청 키트" in ch.calls[-1][2] and "금융정보등 제공동의서" in ch.calls[-1][2]
        assert _all_callbacks(ch.calls[-1][3])[0] == cb("mc", pid, 13)
        _tap(bot, cb("t", pid, 13))
        assert "통화 대본" in ch.calls[-1][2] and _all_callbacks(ch.calls[-1][3])[0] == cb("mc", pid, 13)
        _tap(bot, cb("k", pid, 13))
        assert "<pre>이번에 기초연금" in ch.calls[-1][2] and "매달 통장으로" in ch.calls[-1][2]
        _tap(bot, cb("mc", pid, 13))
        assert "1순위 복지" in ch.calls[-1][2]

    def test_legacy_three_arg_callbacks_return_to_detail(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("t", pid, 1, 2))
        assert _all_callbacks(ch.calls[-1][3])[0] == cb("d", pid, 1, 2)
        _tap(bot, cb("k", pid, 1, 2))
        assert _all_callbacks(ch.calls[-1][3])[0] == cb("d", pid, 1, 2)

    def test_all_list_and_detail_back_use_all(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("all", pid, 0))
        datas = _all_callbacks(ch.calls[-1][3])
        assert "페이지" in ch.calls[-1][2]
        assert cb("all", pid, 1) in datas and cb("L", pid, 0) in datas
        _tap(bot, cb("d", pid, 1, 1))
        assert cb("all", pid, 1) in _all_callbacks(ch.calls[-1][3])

    def test_delete_parent_cleans_missions_via_bot(self, db):
        ch, bot, pid = self._bot(db)
        _tap(bot, cb("mss", pid, 13, "SUBMITTED"))
        _tap(bot, cb("x", pid))
        assert "진행 상태" in ch.calls[-1][2]
        _tap(bot, cb("xy", pid))
        assert db.list_missions(7, pid) == []



# ── 실버케어 3.0: 연령대 1-클릭 (호칭·설문 제로) ─────────────
class TestAgeQuickStart:
    def test_main_menu_offers_two_age_buttons_and_utility_row(self):
        mk = build_main_menu_keyboard([_parent()], True, YEAR)
        assert _all_callbacks(mk) == [cb("age", 65), cb("age", 60), cb("set"), cb("hlp")]
        assert len(mk["inline_keyboard"]) == 4 and len(mk["inline_keyboard"][2]) == 2
        assert mk["inline_keyboard"][3] == [{"text": "🧭 통합 구독", "url": "https://t.me/KwMenu_bot?start=from_sub"}]
        labels = json.dumps(mk, ensure_ascii=False)
        assert "1961년 이전" in labels and "1962~1966년생" in labels
        # 찜한 혜택(SC:bm)·주간 알림(SC:wk)은 설정 화면으로 이동 — callback 계약 유지
        settings = build_settings_keyboard([_parent()], True, YEAR)
        assert cb("bm") in _all_callbacks(settings) and cb("wk") in _all_callbacks(settings)
        assert "🔔 주간 알림 ON" in json.dumps(settings, ensure_ascii=False)
        assert "🔔 주간 알림 OFF" in json.dumps(build_settings_keyboard([], False, YEAR), ensure_ascii=False)
        menu = format_main_menu([_parent()], YEAR)
        assert "부모님 복지 대리신청 비서" in menu and "엄마" not in menu

    def test_start_shows_age_menu_without_wizard(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        bot.handle_update({"message": {"chat": {"id": 7}, "text": "/start"}})
        assert "연령대를 선택" in ch.calls[-1][2] and "1/6" not in ch.calls[-1][2]
        assert _all_callbacks(ch.calls[-1][3]) == [cb("age", 65), cb("age", 60), cb("set"), cb("hlp")]

    def test_age_65_jumps_to_basic_pension(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        text = ch.calls[-1][2]
        assert "만 65세 이상 자녀가 대신 신청할 1순위 복지" in text and "기초연금" in text
        assert "엄마" not in text and "년생" not in text
        p = db.list_parents(7)[0]
        assert (p.alias, p.birth_year, p.sido_code) == ("", 1958, "ALL") and p.is_age_only
        datas = _all_callbacks(ch.calls[-1][3])
        assert cb("prx", p.id, 13) in datas and cb("m") in datas
        assert NAV_SETTINGS in json.dumps(ch.calls[-1][3], ensure_ascii=False)
        _tap(bot, cb("age", 65))  # second tap reuses the same profile
        assert len(db.list_parents(7)) == 1

    def test_age_60_jumps_to_knee_surgery(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 60))
        text = ch.calls[-1][2]
        assert "만 60~64세 자녀가 대신 신청할 1순위 복지" in text and BY_ID[5].title in text
        assert "기초연금" not in text
        p = db.list_parents(7)[0]
        assert (p.alias, p.birth_year, p.sido_code) == ("", 1964, "ALL")
        _tap(bot, cb("age", 65))
        assert len(db.list_parents(7)) == 2

    def test_age_tools_have_no_honorific(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("k", pid, 13))
        assert "<pre>이번에 기초연금" in ch.calls[-1][2]
        _tap(bot, cb("t", pid, 13))
        script = ch.calls[-1][2]
        assert "만 65세 이상 어르신 자녀" in script and "ALL" not in script and "전국 사시는" not in script
        _tap(bot, cb("prx", pid, 13))
        assert "</b> · " not in ch.calls[-1][2].splitlines()[1]
        _tap(bot, cb("all", pid, 0))
        assert "만 65세 이상" in ch.calls[-1][2] and "전국 공통" in ch.calls[-1][2]

    def test_invalid_age_band_falls_back_to_menu(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, "SC:age:70")
        assert db.list_parents(7) == [] and "연령대를 선택" in ch.calls[-1][2]


# ── 실버케어 3.1: 신청 완료까지 이끄는 비서 (GPT UX·리텐션 4종) ─────
def _urls(markup: dict) -> list[str]:
    return [b["url"] for row in markup["inline_keyboard"] for b in row if "url" in b]


def _assert_balanced_tags(text: str):
    import re
    for tag in ("b", "i", "pre", "code", "blockquote"):
        assert len(re.findall(rf"<{tag}>", text)) == len(re.findall(rf"</{tag}>", text)), tag


class TestProxyKitFieldGuide:
    def test_kit_shows_real_documents_steps_and_rejection(self):
        kit = format_proxy_action_kit(_parent(alias="", sido_code="ALL"), BY_ID[13])
        for d in BY_ID[13].documents:
            assert html.escape(d["name"], quote=False) in kit
        assert "동주민센터 또는 복지로 온라인" in kit and "금융기관" in kit  # 발급처
        assert "📋 <b>신청 4단계</b>" in kit and "1. 만 65세 생일이" in kit and "1단계:" not in kit
        assert "⚠️ <b>거절/반려 시 대처법</b>" in kit and "수급희망 이력관리제" in kit
        assert "위임장" in kit and "가족관계증명서" in kit  # 자녀 대리 공통 지참물 유지
        assert kit.index("필수 서류") < kit.index("신청 4단계") < kit.index("거절/반려")

    def test_kit_without_field_guide_falls_back_to_four_docs(self):
        kit = format_proxy_action_kit(_parent(), _benefit())
        assert "✅ <b>4대 준비물</b>" in kit and "📋" not in kit
        assert "거절/반려" not in kit and "필수 서류" not in kit

    def test_all_field_guides_within_tg01_limits(self):
        guided = [b for b in SEED_BENEFITS if b.has_field_guide]
        assert len(guided) >= 10
        for parent in (_parent(alias="", sido_code="ALL"), _parent(is_low_income=1, is_pension_receiver=1)):
            for b in guided:
                kit = format_proxy_action_kit(parent, b)
                html_len, visible_len = measure_message(kit)
                assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN, b.id
                assert "신청 4단계" in kit and "거절/반려" in kit
                _assert_balanced_tags(kit)

    def test_oversized_field_guide_is_compacted_without_breaking_html(self):
        huge = _benefit(
            target_income="PENSION_70", is_pre_approval_required=True, requires_prescription=True,
            documents=[{"name": "<서류>&" * 60, "issuer": "발급처 " * 80, "required": "필수"} for _ in range(12)],
            application_steps=[f"{i}단계: " + "긴 설명 & <태그> " * 60 for i in range(1, 11)],
            rejection_response="반려 대처 & <b>근거</b> " * 300,
        )
        kit = format_proxy_action_kit(_parent(), huge)
        html_len, visible_len = measure_message(kit)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN
        assert "<서류>" not in kit and "<태그>" not in kit and "<b>근거</b>" not in kit
        assert "…" in kit and "거절/반려" in kit and "사전승인" in kit
        _assert_balanced_tags(kit)


class TestMissionCompletionFlow:
    def _age_bot(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        return ch, bot, db.list_parents(7)[0].id

    def test_mission_keyboard_has_web_report_url_and_skip_for_pension_only(self):
        mk = build_mission_keyboard(1, 13, 0, 5)
        assert _urls(mk) == ["http://161.33.196.211:8002/reports/silver_latest.html"]
        assert cb("skp", 1, 13) in _all_callbacks(mk)
        other = build_mission_keyboard(1, 8, 1, 5, report_url="https://example.test/r.html")
        assert _urls(other) == ["https://example.test/r.html"]
        assert not [d for d in _all_callbacks(other) if d.startswith("SC:skp:")]
        big = build_mission_keyboard(2_147_483_647, 13, 4, 5)
        assert all(len(d.encode()) <= MAX_CALLBACK_BYTES for d in _all_callbacks(big))

    def test_rank_missions_pushes_completed_back_and_falls_back_when_all_done(self):
        parent = _parent(alias="", sido_code="ALL", birth_year=1958)
        matches = match_benefits(SEED_BENEFITS, parent, YEAR)
        base = [m.benefit.id for m in rank_missions(matches, parent)]
        assert base[0] == 13
        pending = [m.benefit.id for m in rank_missions(matches, parent, completed_ids=[13, 8])]
        assert pending[:2] == [5, 7] and 13 not in pending and 8 not in pending and len(pending) == 5
        all_ids = [m.benefit.id for m in matches]
        assert [m.benefit.id for m in rank_missions(matches, parent, completed_ids=all_ids)] == base

    def test_age_only_card_has_notice(self, db):
        ch, bot, pid = self._age_bot(db)
        assert "연령 기준 추천입니다. 소득·수급 여부에 따라 달라질 수 있어요." in ch.calls[-1][2]
        assert _urls(ch.calls[-1][3]) and _urls(ch.calls[-1][3])[0].endswith("silver_latest.html")
        wizard = _parent()
        card = format_single_mission_card(wizard, match_benefits(SEED_BENEFITS, wizard, YEAR)[0])
        assert "연령 기준 추천" not in card

    def test_submitted_moves_to_next_unfinished_mission(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("mss", pid, 13, "SUBMITTED"))
        assert db.get_mission(7, pid, 13).status == "SUBMITTED"
        text, kb = ch.calls[-1][2], ch.calls[-1][3]
        assert text.startswith("✅ <b>기초연금</b> 상태를 <b>대리접수 완료</b>로 저장하고 다음 추천으로 이동했어요.")
        assert BY_ID[8].title in text and cb("prx", pid, 8) in _all_callbacks(kb)
        _tap(bot, cb("mss", pid, 8, "RECEIVING"))
        text, kb = ch.calls[-1][2], ch.calls[-1][3]
        assert "<b>수급 중</b>으로 저장하고" in text and cb("prx", pid, 5) in _all_callbacks(kb)
        _tap(bot, cb("L", pid, 0))  # 1순위는 미완료 미션
        assert cb("prx", pid, 5) in _all_callbacks(ch.calls[-1][3]) and "저장하고" not in ch.calls[-1][2]
        _tap(bot, cb("mc", pid, 13))  # 명시 bid는 완료 상태여도 유지
        assert "기초연금" in ch.calls[-1][2] and "대리접수 완료" in ch.calls[-1][2]

    def test_in_progress_status_stays_on_current_card(self, db):
        ch, bot, pid = self._age_bot(db)
        for status in ("CONSENT_NEEDED", "DOCS_PREPARING", "NOT_STARTED"):
            _tap(bot, cb("mss", pid, 13, status))
            assert cb("prx", pid, 13) in _all_callbacks(ch.calls[-1][3])
            assert "이동했어요" not in ch.calls[-1][2]

    def test_skip_basic_pension_marks_receiver_and_moves_on(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("skp", pid, 13))
        parent = db.get_parent(pid, 7)
        assert parent.is_pension_receiver == 1 and db.get_mission(7, pid, 13).status == "RECEIVING"
        text, kb = ch.calls[-1][2], ch.calls[-1][3]
        assert text.startswith("✔ <b>기초연금</b>은 이미 받고 계신 것으로 저장하고 다음 추천으로 이동했어요.")
        assert cb("prx", pid, 8) in _all_callbacks(kb)
        ranked = [m.benefit.id for m in rank_missions(db.match_for_parent(parent, YEAR), parent)]
        assert 13 not in ranked and 14 in ranked  # 통신비감면이 추천 큐에 합류
        assert ch.calls[-2] == ("ack", "cb0", "✔ 이미 받는 혜택으로 저장했어요")

    def test_skip_other_benefit_and_foreign_chat(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("skp", pid, 8))
        assert db.get_mission(7, pid, 8).status == "RECEIVING"
        assert db.get_parent(pid, 7).is_pension_receiver == -1  # 기초연금 외에는 프로필 불변
        _tap(bot, cb("skp", pid, 13), chat_id=8)
        assert db.get_mission(8, pid, 13) is None and db.get_parent(pid, 7).is_pension_receiver == -1

    def test_all_missions_done_shows_celebration(self, db):
        ch, bot, pid = self._age_bot(db)
        parent = db.get_parent(pid, 7)
        for m in db.match_for_parent(parent, YEAR):
            if m.benefit.id != 1:
                db.set_mission_status(7, pid, m.benefit.id, "SUBMITTED")
        _tap(bot, cb("mss", pid, 1, "SUBMITTED"))
        assert "추천 미션을 모두 마쳤어요" in ch.calls[-1][2]
        html_len, visible_len = measure_message(ch.calls[-1][2])
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN

    def test_menu_utility_buttons_work(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        bot.handle_update({"message": {"chat": {"id": 7}, "text": "/start"}})
        _tap(bot, cb("set"))  # 찜한 혜택·주간 알림 utility buttons live on the Settings screen
        assert "주간 알림 " in json.dumps(ch.calls[-1][3], ensure_ascii=False)
        before = db.is_weekly_opt_in(7)
        _tap(bot, cb("wk"))
        assert db.is_weekly_opt_in(7) is (not before)
        label = "ON" if not before else "OFF"
        assert f"🔔 주간 알림 {label}" in json.dumps(ch.calls[-1][3], ensure_ascii=False)
        _tap(bot, cb("bm"))
        assert "찜한 혜택" in ch.calls[-1][2] and cb("m") in _all_callbacks(ch.calls[-1][3])


class TestWeeklyMissionReminder:
    def test_weekly_includes_active_missions(self, db):
        pid = db.save_parent(_parent(id=0, chat_id=1))
        db.set_mission_status(1, pid, 13, "DOCS_PREPARING")
        db.set_mission_status(1, pid, 8, "SUBMITTED")
        db.set_mission_status(1, pid, 7, "CONSENT_NEEDED")
        db.set_mission_status(1, pid, 5, "RECEIVING")
        db.set_mission_status(1, pid, 1, "NOT_STARTED")
        _, messages = build_weekly_messages(db, date(2026, 11, 8))
        (chat_id, text), = messages
        assert chat_id == 1 and "📌 <b>진행 중인 대리신청 미션</b>" in text
        reminder = text.split("📌 <b>진행 중인 대리신청 미션</b>")[1].split("👵")[0]
        assert "🔵 <b>기초연금</b> (서류 준비) — 이번 주 계속 진행해보세요!" in reminder
        assert "🟣 <b>노인장기요양 등급 신청</b> (대리접수 완료)" in reminder
        assert "🟡 <b>치매 조기검진</b> (부모님 확인)" in reminder
        assert BY_ID[5].title not in reminder and BY_ID[1].title not in reminder
        html_len, visible_len = measure_message(text)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN

    def test_weekly_without_missions_has_no_reminder(self, db):
        db.save_parent(_parent(id=0, chat_id=1))
        _, messages = build_weekly_messages(db, date(2026, 11, 8))
        assert "진행 중인 대리신청 미션" not in messages[0][1]

    def test_weekly_briefing_with_missions_stays_within_limits(self):
        parents = [_parent(id=i, alias=f"부모{i}") for i in range(5)]
        sections = [(p, match_benefits(SEED_BENEFITS, p, YEAR)) for p in parents]
        active = [(b.title * 3, "🔵", "서류 준비") for b in SEED_BENEFITS]
        text = format_weekly_briefing(sections, [b.title * 5 for b in SEED_BENEFITS], "11월 8일", YEAR, active)
        html_len, visible_len = measure_message(text)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN
        assert "진행 중인 대리신청 미션" in text
        _assert_balanced_tags(text)


# ── 보조금24 OpenAPI 연동 · 영구 제외 · 스마트 알림 (Silence Rule) ─────
from silver_care import collector_gov24  # noqa: E402
from silver_care.weekly import (  # noqa: E402
    build_smart_digest,
    build_smart_digest_messages,
    collect_smart_events,
    mark_digest_dispatched,
)

TODAY = date(2026, 12, 6)


def _gov24(**kw) -> SilverBenefit:
    base = dict(source="GOV24_API", external_service_id="SVC1", content_hash="h1", jurisdiction_type="NATIONAL",
                title="보조금24 어르신 지원", agency_name="보건복지부", min_age=65)
    base.update(kw)
    return _benefit(**base)


def _svc(sid, name, target="만 65세 이상 어르신", agency="보건복지부", agency_type="중앙행정기관",
         period="2026.12.01 ~ 2026.12.10", field="보건·의료"):
    return {"서비스ID": sid, "서비스명": name, "지원대상": target, "소관기관명": agency, "소관기관유형": agency_type,
            "신청기한": period, "서비스분야": field, "지원내용": "월 10만원", "상세조회URL": "https://www.gov.kr/x"}


class _Gov24Opener:
    """Fake urlopen for api.odcloud.kr: serviceList returns `services`, supportConditions returns `conds`."""

    def __init__(self, services, conds=None, fail=False):
        self.services, self.conds, self.fail, self.urls = services, conds or {}, fail, []

    def __call__(self, req, timeout=0):
        import urllib.parse as up
        self.urls.append(req.full_url)
        if self.fail:
            raise urllib.error.URLError("boom serviceKey=SECRETKEY")
        query = up.parse_qs(up.urlparse(req.full_url).query)
        if "/supportConditions" in req.full_url:
            sid = query.get("cond[서비스ID::EQ]", [""])[0]
            data = [dict(self.conds[sid], 서비스ID=sid)] if sid in self.conds else []
        else:
            data = self.services if query.get("page") == ["1"] else []
        return io.BytesIO(json.dumps({"data": data, "matchCount": len(data)}, ensure_ascii=False).encode())


class TestGov24Models:
    def test_backward_compatible_defaults(self):
        b = _benefit()
        assert (b.source, b.external_service_id, b.review_status, b.max_age, b.deadline_confidence) == (
            "CURATED", "", "APPROVED", None, "NONE")
        assert not b.is_gov24 and not b.is_regional and b.deadline_date() is None
        assert _parent().birth_month == 0 and _parent(birth_month=13).birth_month == 0
        assert _parent(birth_month=7).birth_month == 7

    def test_regional_flag(self):
        assert _benefit(jurisdiction_type="LOCAL", region_code="11").is_regional
        assert not _benefit(jurisdiction_type="LOCAL", region_code="ALL").is_regional  # 전국 시군구별 (큐레이션)
        assert _gov24(jurisdiction_type="LOCAL", region_code="ALL").is_regional


class TestGov24Matching:
    def test_age_only_profile_blocks_regional_benefits(self):
        age_only = _parent(alias="", sido_code="ALL", birth_year=1958)
        assert evaluate_benefit(_gov24(jurisdiction_type="LOCAL", region_code="ALL"), age_only, YEAR) is None
        assert evaluate_benefit(_gov24(), age_only, YEAR) is not None  # 전국 GOV24 공고는 노출
        promoted = _parent(alias="", sido_code="11", birth_year=1958)
        assert evaluate_benefit(_gov24(jurisdiction_type="LOCAL", region_code="11"), promoted, YEAR) is not None

    def test_gov24_capped_at_grade_b_and_max_age(self):
        m = evaluate_benefit(_gov24(), _parent(is_pension_receiver=1), YEAR)
        assert m.grade == ReliabilityGrade.GRADE_B and any("보조금24" in c for c in m.cautions)
        assert evaluate_benefit(_gov24(max_age=70), _parent(birth_year=1950), YEAR) is None  # 75~76세
        assert evaluate_benefit(_gov24(max_age=75), _parent(birth_year=1950), YEAR) is not None  # 생일 전 75세

    def test_review_required_excluded_by_default_and_grade_c_when_included(self):
        b = _gov24(review_status="REVIEW_REQUIRED")
        assert evaluate_benefit(b, _parent(), YEAR) is None
        assert evaluate_benefit(b, _parent(), YEAR, include_review=True).grade == ReliabilityGrade.GRADE_C
        assert evaluate_benefit(_gov24(review_status="DUPLICATE"), _parent(), YEAR, include_review=True) is None

    def test_excluded_ids_filter_match_and_rank_without_fallback(self):
        parent = _parent(alias="", sido_code="ALL", birth_year=1958)
        matches = match_benefits(SEED_BENEFITS, parent, YEAR, excluded_ids=[13])
        assert 13 not in [m.benefit.id for m in matches]
        full = match_benefits(SEED_BENEFITS, parent, YEAR)
        all_ids = [m.benefit.id for m in full]
        ranked = rank_missions(full, parent, completed_ids=all_ids, excluded_ids=[13])
        assert 13 not in [m.benefit.id for m in ranked]


class TestGov24Storage:
    def test_migrates_legacy_db(self, tmp_path):
        import sqlite3
        path = tmp_path / "legacy.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("""CREATE TABLE silver_benefits (id INTEGER PRIMARY KEY, title TEXT NOT NULL,
            jurisdiction_type TEXT NOT NULL, category TEXT NOT NULL, min_age INTEGER NOT NULL,
            target_income TEXT NOT NULL, target_living TEXT NOT NULL, support_amount TEXT NOT NULL,
            is_pre_approval_required INTEGER NOT NULL DEFAULT 0, requires_prescription INTEGER NOT NULL DEFAULT 0,
            region_code TEXT NOT NULL DEFAULT 'ALL', agency_name TEXT NOT NULL, application_period TEXT NOT NULL,
            detail_guide TEXT NOT NULL, phone_script TEXT NOT NULL, parent_msg_template TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE silver_parents (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            alias TEXT NOT NULL, birth_year INTEGER NOT NULL, sido_code TEXT NOT NULL,
            sigungu_name TEXT NOT NULL DEFAULT '', living_type TEXT NOT NULL,
            is_pension_receiver INTEGER NOT NULL DEFAULT -1, is_low_income INTEGER NOT NULL DEFAULT -1,
            created_at TEXT NOT NULL)""")
        conn.execute("INSERT INTO silver_parents (chat_id, alias, birth_year, sido_code, living_type, created_at) "
                     "VALUES (1, '엄마', 1950, '11', 'ALONE', 't')")
        conn.commit()
        conn.close()
        d = SilverCareDatabase(str(path))
        try:
            d.upsert_benefits(SEED_BENEFITS)
            assert d.list_benefits()[0].source == "CURATED"
            assert d.list_parents(1)[0].birth_month == 0
            cols = {r[1] for r in d._conn.execute("PRAGMA table_info(silver_benefits)").fetchall()}
            assert {"source", "external_service_id", "content_hash", "application_end", "review_status",
                    "max_age", "first_seen_at", "last_seen_at", "raw_payload_json"} <= cols
            SilverCareDatabase(str(path)).close()  # second open: migrations are idempotent
        finally:
            d.close()

    def test_exclusions_crud_expiry_and_parent_cleanup(self, db):
        pid = db.save_parent(_parent(id=0, chat_id=1))
        db.add_exclusion(1, pid, 13)
        db.add_exclusion(1, pid, 8, "REJECTED", expires_at="2026-12-01")
        assert db.excluded_benefit_ids(1, pid, TODAY) == {13}  # 만료된 반려 제외는 무시
        assert db.excluded_benefit_ids(1, pid, date(2026, 11, 30)) == {13, 8}
        with pytest.raises(ValueError):
            db.add_exclusion(1, pid, 7, "BOGUS")
        assert [e["reason_code"] for e in db.list_exclusions(1, pid)] == ["NOT_ELIGIBLE", "REJECTED"]
        assert db.remove_exclusion(1, pid, 13) == 1 and db.excluded_benefit_ids(1, pid, TODAY) == set()
        db.add_exclusion(1, pid, 13)
        db.upsert_notification_event("k", 1, pid, 13, "MISSION_REMINDER")
        db.delete_parent(pid, 1)
        assert db.list_exclusions(1) == [] and db.list_pending_events(1) == []

    def test_upsert_gov24_baseline_silent_then_new_notice_event(self, db):
        db.save_parent(_parent(id=0, chat_id=1, birth_year=1950))
        first = db.upsert_gov24_benefits([_gov24(external_service_id="A")], emit_events=True)
        assert (first["inserted"], first["events"]) == (1, 0)  # baseline → 무알림
        assert db.list_pending_events(1) == []
        gid = db.list_benefits()[-1].id
        assert gid >= 100000 and db.get_benefit(gid).is_gov24
        second = db.upsert_gov24_benefits(
            [_gov24(external_service_id="A"), _gov24(external_service_id="B", title="신규 공고", content_hash="h2")]
        )
        assert (second["inserted"], second["unchanged"], second["events"]) == (1, 1, 1)
        (ev,) = db.list_pending_events(1, "NEW_GOV24_NOTICE")
        assert ev["event_key"] == "NEW:GOV24_API:B" and ev["title"] == "신규 공고"
        third = db.upsert_gov24_benefits([_gov24(external_service_id="A", content_hash="changed")])
        assert third["updated"] == 1 and len(db.list_pending_events(1)) == 1  # 갱신은 알림 없음

    def test_curated_duplicate_kept_as_representative(self, db):
        dup = _gov24(external_service_id="D", title=BY_ID[13].title, agency_name=BY_ID[13].agency_name)
        stats = db.upsert_gov24_benefits([dup, _gov24(external_service_id="E")])
        assert stats["duplicate"] == 1
        titles = [b.title for b in db.list_benefits() if b.is_gov24]
        assert BY_ID[13].title not in titles and db.count_benefits("GOV24_API") == 1

    def test_sync_run_records(self, db):
        assert db.get_latest_sync_run() is None
        db.record_sync_run("SUCCESS", pages_fetched=2, fetched_count=5, inserted_count=3)
        run = db.get_latest_sync_run()
        assert (run["status"], run["pages_fetched"], run["inserted_count"]) == ("SUCCESS", 2, 3)


class TestGov24Collector:
    @pytest.mark.parametrize("text,expected", [
        ("2026.01.02 ~ 2026.12.31", ("2026-01-02", "2026-12-31", "HIGH")),
        ("2026-03-01~2026-02-01", ("2026-02-01", "2026-03-01", "HIGH")),
        ("2026년 5월 31일까지", ("", "2026-05-31", "MEDIUM")),
        ("상시신청", ("", "", "NONE")),
        ("2026.13.45", ("", "", "NONE")),
    ])
    def test_parse_application_period(self, text, expected):
        assert collector_gov24.parse_application_period(text) == expected

    def test_senior_filter(self):
        senior = collector_gov24.is_senior_service
        assert senior(_svc("1", "어르신 안경 지원"))
        assert senior(_svc("2", "생활지원", target="저소득층"), {"JA0110": 65})
        assert not senior(_svc("3", "청년 창업 지원", target="만 19~39세"))
        assert not senior(_svc("4", "아동수당", target="아동 및 노인 가구"))
        assert not senior(_svc("5", "건강검진", target="노인"), {"JA0111": 39})
        assert not senior(_svc("6", "주거 지원", target="저소득층", field="주거·자립"))

    def test_to_silver_benefit_mapping(self):
        b = collector_gov24.to_silver_benefit(
            _svc("S1", "서울 어르신 교통비", agency="서울특별시 종로구", agency_type="지자체", field="생활안정"),
            {"JA0110": 70, "JA0111": 200},
        )
        assert (b.source, b.external_service_id, b.min_age, b.max_age) == ("GOV24_API", "S1", 70, None)
        assert (b.jurisdiction_type, b.region_code, b.category) == ("LOCAL", "11", "FINANCE")
        assert (b.application_end, b.deadline_confidence, b.review_status) == ("2026-12-10", "HIGH", "APPROVED")
        weak = collector_gov24.to_silver_benefit(_svc("S2", "생활지원 사업", target="노인 가구"))
        assert weak.review_status == "REVIEW_REQUIRED" and weak.min_age == 65
        assert collector_gov24.to_silver_benefit(_svc("", "어르신")) is None

    def test_sync_without_key_makes_no_call(self, db, monkeypatch):
        for k in ("GOV24_API_KEY", "DATA_GO_KR_API_KEY", "DATA_GO_KR_SERVICE_KEY"):
            monkeypatch.delenv(k, raising=False)
        opener = _Gov24Opener([])
        result = collector_gov24.sync_gov24_benefits(db, opener=opener)
        assert result["status"] == "SKIPPED_NO_API_KEY" and opener.urls == []
        assert db.get_latest_sync_run()["status"] == "SKIPPED_NO_API_KEY"

    def test_sync_baseline_then_incremental(self, db):
        db.save_parent(_parent(id=0, chat_id=1, birth_year=1950, sido_code="11"))
        services = [_svc("S1", "어르신 안경 지원"), _svc("S2", "청년 월세 지원", target="청년")]
        opener = _Gov24Opener(services, {"S1": {"JA0110": 65}})
        r1 = collector_gov24.sync_gov24_benefits(db, api_key="K%2BEY", opener=opener, max_pages=1,
                                                 keywords=("어르신",))
        assert (r1["status"], r1["baseline"], r1["inserted"], r1["events"]) == ("SUCCESS", True, 1, 0)
        assert "serviceKey=K%2BEY" in opener.urls[0] and "supportConditions" in opener.urls[1]
        services.append(_svc("S3", "서울 경로당 냉난방비", agency="서울특별시", agency_type="지자체"))
        r2 = collector_gov24.sync_gov24_benefits(db, api_key="KEY", opener=opener, max_pages=1, keywords=("어르신",))
        assert (r2["baseline"], r2["inserted"], r2["unchanged"], r2["events"]) == (False, 1, 1, 1)
        assert db.get_latest_sync_run()["inserted_count"] == 1

    def test_sync_failure_recorded_without_key_leak(self, db):
        result = collector_gov24.sync_gov24_benefits(db, api_key="SECRETKEY", opener=_Gov24Opener([], fail=True))
        run = db.get_latest_sync_run()
        assert result["status"] == run["status"] == "FAILED"
        assert "SECRETKEY" not in run["error_message"] and "***" in run["error_message"]


class TestSmartDigest:
    def _setup(self, db, **kw):
        pid = db.save_parent(_parent(id=0, chat_id=1, **kw))
        return pid

    def test_silence_rule_no_events_no_message(self, db):
        self._setup(db)
        key, messages = build_smart_digest_messages(db, TODAY)
        assert key == "smart:2026-12-06" and messages == []

    def test_priority_order_and_all_four_triggers(self, db):
        pid = self._setup(db, birth_year=1956, birth_month=12, sido_code="11")  # 2026년 만 70세
        db.upsert_gov24_benefits([_gov24(external_service_id="BASE")])  # baseline
        db.upsert_gov24_benefits([
            _gov24(external_service_id="D7", title="마감 임박 공고", content_hash="d", application_end="2026-12-10"),
            _gov24(external_service_id="FAR", title="먼 마감", content_hash="f", application_end="2027-01-30"),
        ])
        db.set_mission_status(1, pid, 13, "DOCS_PREPARING")
        db._exec("UPDATE silver_missions SET updated_at = '2026-11-20 09:00:00'")
        key, messages, events = build_smart_digest(db, TODAY)
        types = [e["event_type"] for e in events[1]]
        assert types[0] == "DEADLINE_D7" and types.index("NEW_GOV24_NOTICE") < types.index("AGE_MILESTONE")
        assert types[-1] == "MISSION_REMINDER" and set(types) == {
            "DEADLINE_D7", "NEW_GOV24_NOTICE", "AGE_MILESTONE", "MISSION_REMINDER"}
        assert [e["title"] for e in events[1] if e["event_type"] == "DEADLINE_D7"] == ["마감 임박 공고"]
        merged = [e for e in events[1] if e.get("merged")]
        assert [(e["event_type"], e["title"]) for e in merged] == [("NEW_GOV24_NOTICE", "마감 임박 공고")]
        (chat_id, text), = messages
        assert text.count("마감 임박 공고") == 1 and "먼 마감" in text  # D-7과 겹친 신규 공고는 한 번만
        assert chat_id == 1 and "D-4" in text and "올해 만 70세" in text and "기초연금" in text
        html_len, visible_len = measure_message(text)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN
        _assert_balanced_tags(text)

    def test_age_milestone_requires_real_profile_and_month(self, db):
        self._setup(db, birth_year=1956, birth_month=11)  # 다른 달
        assert collect_smart_events(db, 1, TODAY) == []
        db.save_parent(_parent(id=0, chat_id=2, alias="", sido_code="ALL", birth_year=1956, birth_month=12))
        assert collect_smart_events(db, 2, TODAY) == []  # 1-클릭 가상 프로필은 마일스톤 없음

    def test_fresh_mission_not_reminded_and_excluded_benefit_silenced(self, db):
        pid = self._setup(db)
        db.set_mission_status(1, pid, 13, "CONSENT_NEEDED")  # 오늘 갱신 → 리마인드 없음
        assert collect_smart_events(db, 1, date.today()) == []
        db.upsert_gov24_benefits([_gov24(external_service_id="BASE")])
        db.upsert_gov24_benefits([_gov24(external_service_id="N", title="새 공고", content_hash="n")])
        ev = collect_smart_events(db, 1, date.today())
        assert [e["event_type"] for e in ev] == ["NEW_GOV24_NOTICE"]
        db.add_exclusion(1, pid, ev[0]["benefit_id"])
        assert collect_smart_events(db, 1, date.today()) == []

    def test_dispatch_marks_events_and_rerun_is_silent(self, db):
        pid = self._setup(db)
        db.upsert_gov24_benefits([_gov24(external_service_id="BASE")])
        db.upsert_gov24_benefits([_gov24(external_service_id="N", content_hash="n", application_end="2026-12-08")])
        key, messages, events = build_smart_digest(db, TODAY)
        assert len(messages) == 1 and len(events[1]) == 2  # D-7 + 신규 공고
        ok = {"ok": True, "result": {"message_id": 1}}
        channel = SilverTelegramChannel("T", opener=_Opener([ok]))
        dispatcher = SafeTelegramDispatcher(TelegramRateLimiter(sleep=lambda s: None), sleep=lambda s: None)
        assert dispatcher.dispatch(channel, db, key, messages)["success"] == 1
        assert mark_digest_dispatched(db, key, events) == 2
        assert db.list_pending_events(1) == []
        assert build_smart_digest(db, TODAY)[1] == []  # 같은 이벤트 재발송 없음
        assert build_smart_digest(db, date(2026, 12, 7))[1] == []  # 다음 날도 D-7 반복 없음

    def test_weekly_skips_excluded_and_receiving(self, db):
        pid = self._setup(db)
        db.add_exclusion(1, pid, 13)
        db.set_mission_status(1, pid, 8, "RECEIVING")
        for week_day in range(0, 70, 7):
            _, messages = build_weekly_messages(db, date(2026, 11, 1 + week_day % 28))
            body = messages[0][1].split("👵", 1)[1]
            assert BY_ID[13].title not in body and BY_ID[8].title not in body


class TestExclusionAndRegionUpgradeFlow:
    def _age_bot(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        return ch, bot, db.list_parents(7)[0].id

    def test_mission_card_buttons(self, db):
        ch, bot, pid = self._age_bot(db)
        datas = _all_callbacks(ch.calls[-1][3])
        assert cb("exc", pid, 13) in datas and cb("loc", pid) in datas
        labels = json.dumps(ch.calls[-1][3], ensure_ascii=False)
        assert "✖ 해당없음 · 다시 안 보기" in labels and "📍 우리 지역 공고도 받기" in labels
        wizard_kb = build_mission_keyboard(1, 8, 0, 5)
        assert not [d for d in _all_callbacks(wizard_kb) if d.startswith("SC:loc:")]
        assert cb("exc", 1, 5, 2) in _all_callbacks(build_detail_keyboard(1, 5, 2, False))

    def test_exclude_from_mission_card_moves_to_next_and_persists(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("exc", pid, 13))
        assert db.excluded_benefit_ids(7, pid) == {13}
        text, kb = ch.calls[-1][2], ch.calls[-1][3]
        assert text.startswith("✖ <b>기초연금</b>은 다시 추천하지 않을게요.")
        assert cb("prx", pid, 8) in _all_callbacks(kb)
        assert ch.calls[-2] == ("ack", "cb0", "✖ 다시 추천하지 않을게요")
        _tap(bot, cb("L", pid, 0))
        assert "기초연금" not in ch.calls[-1][2]
        _tap(bot, cb("all", pid, 0))
        assert "기초연금</b>" not in ch.calls[-1][2]

    def test_exclude_from_detail_returns_to_list_and_foreign_chat_blocked(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("exc", pid, 1, 0), chat_id=8)
        assert db.excluded_benefit_ids(7, pid) == set() and db.list_exclusions(8) == []
        _tap(bot, cb("exc", pid, 1, 0))
        assert db.excluded_benefit_ids(7, pid) == {1} and "받을 수 있는 혜택" in ch.calls[-1][2]

    def test_region_upgrade_flow(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("loc", pid))
        assert "우리 지역 공고도 받기" in ch.calls[-1][2]
        assert cb("lset", pid, "11") in _all_callbacks(ch.calls[-1][3])
        _tap(bot, cb("lset", pid, "42"))  # 구 강원 코드 → 51
        p = db.get_parent(pid, 7)
        assert p.sido_code == "51" and not p.is_age_only and p.is_alias_less
        assert "강원" in ch.calls[-1][2] and cb("bmth", pid, 12) in _all_callbacks(ch.calls[-1][3])
        _tap(bot, cb("bmth", pid, 3))
        assert db.get_parent(pid, 7).birth_month == 3
        years = [d for d in _all_callbacks(ch.calls[-1][3]) if d.startswith(f"SC:byr:{pid}:")]
        assert cb("byr", pid, 1956) in years and cb("byr", pid, 0) in years
        _tap(bot, cb("byr", pid, 1956))
        p = db.get_parent(pid, 7)
        assert (p.birth_year, p.birth_month, p.sido_code) == (1956, 3, "51")
        text = ch.calls[-1][2]
        assert "강원</b> 지자체 공고까지" in text and "1956년 3월생" in text and "1순위 복지" in text
        assert not [d for d in _all_callbacks(ch.calls[-1][3]) if d.startswith("SC:loc:")]
        _tap(bot, cb("age", 65))  # 같은 연령대 재선택 → 승격 프로필 재사용
        assert len(db.list_parents(7)) == 1
        _tap(bot, cb("all", pid, 0))
        assert "강원" in ch.calls[-1][2] and "<b></b>" not in ch.calls[-1][2]

    def test_region_upgrade_skip_year_clears_month_and_guards(self, db):
        ch, bot, pid = self._age_bot(db)
        _tap(bot, cb("bmth", pid, 3))  # 지역 선택 전 생월 → 거부
        assert db.get_parent(pid, 7).birth_month == 0
        _tap(bot, cb("lset", pid, "11"))
        _tap(bot, cb("bmth", pid, 5))
        _tap(bot, cb("byr", pid, 1990))  # 연령대 밖 연도 → 거부 (메뉴)
        assert db.get_parent(pid, 7).birth_year == 1958
        _tap(bot, cb("byr", pid, 0))
        p = db.get_parent(pid, 7)
        assert (p.birth_month, p.birth_year, p.sido_code) == (0, 1958, "11")
        _tap(bot, cb("lset", pid, "99"))
        assert db.get_parent(pid, 7).sido_code == "11"
        _tap(bot, cb("lset", pid, "26"), chat_id=8)
        assert db.get_parent(pid, 7).sido_code == "11"

    def test_wizard_profile_not_upgradable(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        TestInteractive()._register(bot)
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("lset", pid, "11"))
        assert db.get_parent(pid, 7).sido_code == "51"

    def test_new_keyboards_fit_callback_and_width(self):
        from silver_care.interactive import (
            build_birth_month_keyboard,
            build_birth_year_keyboard,
            build_region_upgrade_keyboard,
        )
        big = 2_147_483_647
        for mk in (build_region_upgrade_keyboard(big), build_birth_month_keyboard(big),
                   build_birth_year_keyboard(big, 65, YEAR), build_birth_year_keyboard(big, 60, YEAR),
                   build_mission_keyboard(big, 999999, 4, 5, age_only=True)):
            for data in _all_callbacks(mk):
                assert len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES and data.isascii()
            assert all(len(row) <= 5 for row in mk["inline_keyboard"])


class TestSmartRunner:
    def test_dispatch_smart_gates(self, monkeypatch, capsys):
        import silver_bot_runner as runner
        from datetime import datetime
        d = SilverCareDatabase(":memory:")
        d.upsert_benefits(SEED_BENEFITS)
        in_window = datetime(2026, 12, 6, 7, 55, tzinfo=runner.KST)
        outside = datetime(2026, 12, 6, 9, 0, tzinfo=runner.KST)
        assert runner.in_smart_window(in_window) and not runner.in_smart_window(outside)
        assert runner.run_dispatch_smart(d, "T", dry_run=False, confirm_live=False, now=in_window) == 1
        assert runner.run_dispatch_smart(d, "T", dry_run=False, confirm_live=True, now=outside) == 0
        assert "윈도우" in capsys.readouterr().out
        assert runner.run_dispatch_smart(d, "", dry_run=True, confirm_live=False, now=outside) == 0
        assert "DRY-RUN" in capsys.readouterr().out
        assert runner.run_dispatch_smart(d, "T", dry_run=False, confirm_live=True, now=in_window) == 0
        assert "Silence Rule" in capsys.readouterr().out
        d.close()


class TestRefineLivingIncomeFlow:
    def _upgraded_bot(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("lset", pid, "11"))
        _tap(bot, cb("bmth", pid, 0))
        return ch, bot, pid

    def test_refine_button_on_plain_card_and_after_region_upgrade(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        pid = db.list_parents(7)[0].id
        # 90+ R1: 순수 1-클릭 카드에서도 미보완이면 바로 노출 (2탭으로 UNKNOWN 해소)
        assert cb("uliv", pid) in _all_callbacks(ch.calls[-1][3])
        assert cb("loc", pid) in _all_callbacks(ch.calls[-1][3])  # 지역 승격 버튼은 그대로 유지
        _tap(bot, cb("lset", pid, "11"))
        _tap(bot, cb("bmth", pid, 0))
        assert cb("uliv", pid) in _all_callbacks(ch.calls[-1][3])
        assert "생활·소득 조건 보완" in json.dumps(ch.calls[-1][3], ensure_ascii=False)
        assert cb("uliv", 1) not in _all_callbacks(build_mission_keyboard(1, 8, 0, 5))

    def test_refine_two_taps_update_profile_and_hide_button(self, db):
        ch, bot, pid = self._upgraded_bot(db)
        _tap(bot, cb("uliv", pid))
        assert "(1/2)" in ch.calls[-1][2]
        assert cb("uliv", pid, "WITH_FAMILY") in _all_callbacks(ch.calls[-1][3])
        _tap(bot, cb("uliv", pid, "WITH_FAMILY"))
        assert db.get_parent(pid, 7).living_type == "FAM"
        assert "(2/2)" in ch.calls[-1][2]
        assert cb("uinc", pid, "LOW") in _all_callbacks(ch.calls[-1][3])
        _tap(bot, cb("uinc", pid, "LOW"), n=3)
        p = db.get_parent(pid, 7)
        assert (p.is_pension_receiver, p.is_low_income, p.sido_code) == (1, 1, "11")
        text, kb = ch.calls[-1][2], ch.calls[-1][3]
        assert text.startswith("🔎 <b>가족과 함께 · 기초수급·차상위</b> 조건으로 추천을 다시 골랐어요.")
        assert "1순위 복지" in text and cb("uliv", pid) not in _all_callbacks(kb)
        assert ("ack", "cb3", "🔎 생활·소득 조건을 반영했어요") in ch.calls

    def test_refine_income_codes_map_like_wizard(self, db):
        for code, expected in (("PENSION", (1, -1)), ("GENERAL", (0, 0))):
            d = SilverCareDatabase(":memory:")
            d.upsert_benefits(SEED_BENEFITS)
            ch, bot, pid = self._upgraded_bot(d)
            _tap(bot, cb("uliv", pid, "ALONE"))
            _tap(bot, cb("uinc", pid, code))
            p = d.get_parent(pid, 7)
            assert (p.living_type, p.is_pension_receiver, p.is_low_income) == ("ALONE", *expected)
            d.close()

    def test_refine_skip_keeps_values(self, db):
        ch, bot, pid = self._upgraded_bot(db)
        before = db.get_parent(pid, 7)
        _tap(bot, cb("uliv", pid, "SKIP"))
        assert "(2/2)" in ch.calls[-1][2]
        _tap(bot, cb("uinc", pid, "SKIP"))
        p = db.get_parent(pid, 7)
        assert (p.living_type, p.is_pension_receiver, p.is_low_income) == (
            before.living_type, before.is_pension_receiver, before.is_low_income)
        assert ch.calls[-1][2].startswith("🔎 소득·수급 정보는 건너뛰었어요.")
        assert cb("uliv", pid) in _all_callbacks(ch.calls[-1][3])  # 미보완 → 버튼 유지

    def test_refine_ownership_and_invalid_codes(self, db):
        ch, bot, pid = self._upgraded_bot(db)
        _tap(bot, cb("uliv", pid, "WITH_FAMILY"), chat_id=8)
        _tap(bot, cb("uinc", pid, "LOW"), chat_id=8)
        p = db.get_parent(pid, 7)
        assert (p.living_type, p.is_pension_receiver, p.is_low_income) == ("ALONE", -1, -1)
        _tap(bot, cb("uliv", pid, "COUPLEX"))
        _tap(bot, cb("uinc", pid, "RICH"))
        p = db.get_parent(pid, 7)
        assert (p.living_type, p.is_pension_receiver, p.is_low_income) == ("ALONE", -1, -1)
        wizard = FakeChannel()
        wbot = SilverCareInteractiveBot(wizard, db, ref_year=YEAR)
        TestInteractive()._register(wbot, chat_id=9)
        wp = db.list_parents(9)[0]
        _tap(wbot, cb("uliv", wp.id, "WITH_FAMILY"), chat_id=9)
        _tap(wbot, cb("uinc", wp.id, "GENERAL"), chat_id=9)
        after = db.get_parent(wp.id, 9)
        assert (after.living_type, after.is_pension_receiver, after.is_low_income) == (
            wp.living_type, wp.is_pension_receiver, wp.is_low_income)

    def test_refine_keyboards_fit_callback_and_width(self):
        from silver_care.interactive import build_refine_income_keyboard, build_refine_living_keyboard
        big = 2_147_483_647
        for mk in (build_refine_living_keyboard(big), build_refine_income_keyboard(big),
                   build_mission_keyboard(big, 999999, 4, 5, refine=True)):
            for data in _all_callbacks(mk):
                assert len(data.encode("utf-8")) <= MAX_CALLBACK_BYTES and data.isascii()
            assert all(len(row) <= 2 for row in mk["inline_keyboard"])

    def test_plain_card_refine_two_taps_keeps_age_only_profile(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        pid = db.list_parents(7)[0].id
        _tap(bot, cb("uliv", pid, "ALONE"))
        assert "(2/2)" in ch.calls[-1][2]
        _tap(bot, cb("uinc", pid, "PENSION"))
        p = db.get_parent(pid, 7)
        assert p.is_age_only and (p.living_type, p.is_pension_receiver) == ("ALONE", 1)
        text, kb = ch.calls[-1][2], ch.calls[-1][3]
        assert "1순위 복지" in text
        assert cb("uliv", pid) not in _all_callbacks(kb)        # 보완 완료 → 버튼 숨김
        assert cb("loc", pid) in _all_callbacks(kb)             # 지역 승격은 여전히 가능


class TestGradeSplit:
    def test_format_grade_split_counts_a_vs_bc(self):
        from silver_care.interactive import REFINE_LABEL, format_grade_split
        parent = _parent()
        matches = match_benefits(SEED_BENEFITS, parent, YEAR)
        sure = sum(1 for m in matches if m.grade == ReliabilityGrade.GRADE_A)
        check = len(matches) - sure
        assert check > 0  # UNKNOWN 소득·수급 → 확인 필요 매칭 존재
        line = format_grade_split(matches)
        assert line == f"🟢 확실(A) <b>{sure}</b> · 🟡🔵 확인 필요(B/C) <b>{check}</b>"
        assert REFINE_LABEL in format_grade_split(matches, refine=True)
        sure_only = [m for m in matches if m.grade == ReliabilityGrade.GRADE_A]
        assert REFINE_LABEL not in format_grade_split(sure_only, refine=True)  # 확인 필요 0건 → 안내 없음
        assert format_grade_split([]) == "🟢 확실(A) <b>0</b> · 🟡🔵 확인 필요(B/C) <b>0</b>"

    def test_mission_card_shows_grade_split_within_limits(self, db):
        ch = FakeChannel()
        bot = SilverCareInteractiveBot(ch, db, ref_year=YEAR)
        _tap(bot, cb("age", 65))
        text = ch.calls[-1][2]
        assert "확실(A)" in text and "확인 필요(B/C)" in text
        assert "생활·소득 조건 보완" in text  # 미보완 1-클릭 → 보완 안내 문구
        html_len, visible_len = measure_message(text)
        assert html_len <= TG_MAX_HTML_LEN and visible_len <= TG_MAX_VISIBLE_LEN
