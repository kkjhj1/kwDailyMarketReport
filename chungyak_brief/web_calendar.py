"""Standalone mobile web calendar for chungyak notices (`GET /chungyak/calendar`).

- Data: `fetch('/api/chungyak/calendar?month=YYYY-MM[&region=..&notice_type=..&event_type=..]')` (read-only
  sidecar, public notice fields only). Uses the grouped `notices` list (1 card per notice) and falls back to
  `items` + `events_by_date` for older/empty API payloads.
- [web-report-ui] 360px zero horizontal overflow (`overflow-x: hidden`, `box-sizing: border-box`,
  `minmax(0, 1fr)` grid columns; day cells use `min-width: 0` so 7 columns fit 320~360px) and 44px minimum
  touch targets (height for day cells, both axes for other buttons).
- [ADMIN-SYNC-04] every dynamic string goes through `esc()`; interaction via `data-*` + `addEventListener`
  only (no inline handlers); Decimal TEXT (`min_price_eok`) is rendered as the exact string (never re-parsed).
- Server-side values (initial month / today) are injected only as escaped `data-*` attributes, never into JS.
"""
from __future__ import annotations

from datetime import datetime
import html
import re
from typing import Optional
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

NOTICE_TYPE_FILTERS: tuple[tuple[str, str], ...] = (
    ("", "전체"), ("APT_GENERAL", "일반"), ("MOOSUNWI", "무순위"), ("PUBLIC", "공공"), ("IMUI", "임의"),
    ("CANCEL_RE", "취소"),
)
EVENT_TYPE_FILTERS: tuple[tuple[str, str], ...] = (
    ("", "전체"), ("receipt_start", "접수시작"), ("receipt_end", "접수마감"), ("winner_date", "당첨발표"),
)


def current_kst_month(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(KST)).astimezone(KST).strftime("%Y-%m")


def _valid_month(value: Optional[str], now: Optional[datetime] = None) -> str:
    raw = (value or "").strip()
    return raw if MONTH_RE.fullmatch(raw) else current_kst_month(now)


_CSS = """
*,*::before,*::after{box-sizing:border-box}
html,body{margin:0;padding:0;max-width:100%;overflow-x:hidden}
body{font-family:-apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;
  background:#f5f6f8;color:#1f2329;font-size:15px;line-height:1.45;word-break:keep-all;overflow-wrap:anywhere}
.wrap{width:100%;max-width:560px;margin:0 auto;padding:12px 8px}
h1{font-size:18px;margin:4px 0 10px}
.bar{display:grid;grid-template-columns:minmax(0,auto) minmax(0,1fr) minmax(0,auto);align-items:center;gap:8px}
.bar .title{text-align:center;font-weight:700;font-size:17px;min-width:0}
button,a.btn{min-height:44px;min-width:44px;border:1px solid #d0d5dd;background:#fff;border-radius:10px;
  font-size:15px;color:inherit;cursor:pointer;-webkit-tap-highlight-color:transparent}
button:focus-visible,a.btn:focus-visible,select:focus-visible{outline:3px solid #1570ef;outline-offset:2px}
.nav{padding:0 12px}
.quick{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin:10px 0 0}
.quick button{font-weight:600}
.quick button[aria-pressed="true"]{background:#1570ef;border-color:#1570ef;color:#fff}
.filters{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:8px 0 0}
.filters label{display:flex;flex-direction:column;font-size:11px;color:#667085;min-width:0}
.filters select{width:100%;min-width:0;min-height:44px;border:1px solid #d0d5dd;border-radius:10px;background:#fff;
  font-size:14px;color:#1f2329;padding:0 4px}
.summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin:10px 0;font-size:12px}
.summary div{background:#fff;border-radius:10px;padding:8px 4px;text-align:center;min-width:0}
.summary b{font-size:16px}
.grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px;width:100%}
.dow{text-align:center;font-size:12px;color:#667085;padding:4px 0}
.dow.sun,.day.sun .num{color:#d92d20}.dow.sat,.day.sat .num{color:#1570ef}
.day{min-width:0;min-height:58px;padding:3px 1px;display:flex;flex-direction:column;align-items:center;
  justify-content:flex-start;border-radius:8px;overflow:hidden;width:100%}
.day.blank{visibility:hidden}
.day.today{border-color:#344054;border-width:2px}
.day.sel{background:#eef4ff;border-color:#1570ef}
.day.has{background:#fcfcfd}
.day.sel.has{background:#eef4ff}
.day .num{font-size:14px;font-weight:600}
.day .bd{display:flex;flex-direction:column;align-items:center;gap:1px;max-width:100%}
.b{display:inline-block;font-size:10px;line-height:1.2;font-weight:700;border-radius:4px;padding:0 3px;
  white-space:nowrap;max-width:100%;overflow:hidden}
.b.rs{background:#dcfae6;color:#067647}.b.re{background:#fee4e2;color:#b42318}.b.wd{background:#f4ebff;color:#6941c6}
.legend{display:flex;flex-wrap:wrap;gap:6px 10px;font-size:12px;color:#475467;margin:8px 0 0}
.detail h2{font-size:16px;margin:16px 0 8px}
.card{background:#fff;border-radius:12px;padding:12px;margin:0 0 10px;min-width:0}
.card .head{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:0 0 6px}
.card .name{font-size:16px;font-weight:700;margin:0;min-width:0}
.tag{font-size:12px;font-weight:700;border-radius:6px;padding:1px 6px;background:#f2f4f7;color:#344054}
.tag.t-MOOSUNWI{background:#fff4ed;color:#b93815}.tag.t-PUBLIC{background:#eff8ff;color:#175cd3}
.card .region{font-size:13px;color:#475467}
.sched{list-style:none;margin:6px 0;padding:0}
.sched li{display:grid;grid-template-columns:minmax(0,5.5em) minmax(0,1fr);gap:6px;font-size:14px;padding:3px 0;
  border-bottom:1px dashed #eaecf0}
.sched li:last-child{border-bottom:0}
.sched .k{color:#667085}
.sched li.hit{font-weight:700}
.sched li.hit .k{color:#1570ef}
.card .meta{font-size:13px;color:#475467;margin:4px 0 0}
.card a.btn{display:flex;align-items:center;justify-content:center;margin-top:8px;text-decoration:none;
  color:#1570ef;font-weight:600}
.empty,.status{text-align:center;color:#667085;padding:16px 0}
.note{font-size:12px;color:#667085;margin:16px 0 8px}
"""

_JS = r"""
(function () {
  'use strict';
  var root = document.getElementById('cal-root');
  var gridEl = document.getElementById('cal-grid');
  var titleEl = document.getElementById('cal-title');
  var detailEl = document.getElementById('cal-detail');
  var summaryEl = document.getElementById('cal-summary');
  var prevBtn = document.getElementById('cal-prev');
  var nextBtn = document.getElementById('cal-next');
  var todayBtn = document.getElementById('cal-today');
  var allBtn = document.getElementById('cal-all');
  var regionSel = document.getElementById('cal-region');
  var typeSel = document.getElementById('cal-type');
  var eventSel = document.getElementById('cal-event');
  var TODAY = root.getAttribute('data-today') || '';
  var ISO_RE = /^\d{4}-\d{2}-\d{2}$/;
  var KIND_ORDER = ['receipt_start', 'receipt_end', 'winner_date'];
  var KINDS = {receipt_start: '접수 시작', receipt_end: '접수 마감', winner_date: '당첨 발표'};
  var BADGE = {receipt_start: '시', receipt_end: '마', winner_date: '발'};
  var BADGE_CLS = {receipt_start: 'rs', receipt_end: 're', winner_date: 'wd'};
  var WEEK = ['일', '월', '화', '수', '목', '금', '토'];
  var state = {month: root.getAttribute('data-month') || '', data: null, selected: ''};

  function esc(v) {
    return String(v === null || v === undefined ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function pad2(n) { return (n < 10 ? '0' : '') + n; }
  function shiftMonth(ym, delta) {
    var y = parseInt(ym.slice(0, 4), 10);
    var m = parseInt(ym.slice(5, 7), 10) - 1 + delta;
    y += Math.floor(m / 12);
    m = ((m % 12) + 12) % 12;
    return y + '-' + pad2(m + 1);
  }
  function safeHttps(url) {
    var u = String(url || '').trim();
    return /^https:\/\//i.test(u) ? u : '';
  }
  function isoOf(v) {
    var s = String(v || '').slice(0, 10);
    return ISO_RE.test(s) ? s : '';
  }
  function weekday(iso) { return WEEK[new Date(iso + 'T00:00:00').getDay()] || ''; }
  // `12.02 (수)`; the year is prefixed (`2026.12.02 (수)`) only when it differs from the shown month's year.
  function fmtDate(iso) {
    if (!iso) return '미정';
    var md = iso.slice(5, 7) + '.' + iso.slice(8, 10) + ' (' + weekday(iso) + ')';
    return iso.slice(0, 4) === state.month.slice(0, 4) ? md : iso.slice(0, 4) + '.' + md;
  }
  function dayLabel(iso) {
    return parseInt(iso.slice(5, 7), 10) + '월 ' + parseInt(iso.slice(8, 10), 10) + '일 (' + weekday(iso) + ')';
  }
  function eventsByDate() { return (state.data && state.data.events_by_date) || {}; }

  // Grouped notices (1 per notice). Older payloads without `notices` are grouped client-side from items.
  function noticeList() {
    var data = state.data || {};
    if (Array.isArray(data.notices)) return data.notices;
    var seen = {};
    var ebd = data.events_by_date || {};
    Object.keys(ebd).forEach(function (d) {
      (ebd[d] || []).forEach(function (e) { (seen[e.notice_key] = seen[e.notice_key] || []).push(e.type); });
    });
    return (data.items || []).map(function (it) {
      return {notice_key: it.notice_key, house_name: it.house_name, notice_type: it.notice_type,
        notice_type_label: it.notice_type_label, region_sido: it.region_sido, receipt_start: it.receipt_start,
        receipt_end: it.receipt_end, winner_date: it.winner_date, min_price_eok: it.min_price_eok,
        cmpet_summary: it.cmpet_summary, homepage_url: it.homepage_url, events: seen[it.notice_key] || []};
    });
  }

  function smartSelect() {
    var ebd = eventsByDate();
    if (TODAY && (ebd[TODAY] || []).length) return TODAY;
    var dates = Object.keys(ebd).sort();
    for (var i = 0; i < dates.length; i += 1) {
      if (dates[i] >= TODAY && (ebd[dates[i]] || []).length) return dates[i];
    }
    return '';
  }

  function renderSummary(loading) {
    var counts = {receipt_start: 0, receipt_end: 0, winner_date: 0};
    var notices = 0;
    if (!loading) {
      var ebd = eventsByDate();
      Object.keys(ebd).forEach(function (d) {
        (ebd[d] || []).forEach(function (e) { if (counts.hasOwnProperty(e.type)) counts[e.type] += 1; });
      });
      notices = noticeList().length;
    }
    var cell = function (label, n) {
      return '<div>' + esc(label) + '<br><b>' + (loading ? '…' : esc(n)) + '</b></div>';
    };
    summaryEl.innerHTML = cell('단지', notices) + KIND_ORDER.map(function (k) {
      return cell(KINDS[k], counts[k]);
    }).join('');
  }

  function renderQuick() {
    todayBtn.setAttribute('aria-pressed', state.selected && state.selected === TODAY ? 'true' : 'false');
    allBtn.setAttribute('aria-pressed', state.selected ? 'false' : 'true');
  }

  function renderRegions() {
    var regions = (state.data && Array.isArray(state.data.regions)) ? state.data.regions.slice() : [];
    var cur = regionSel.value;
    if (cur && regions.indexOf(cur) < 0) regions.unshift(cur);
    regionSel.innerHTML = '<option value="">전체</option>' + regions.map(function (r) {
      return '<option value="' + esc(r) + '"' + (r === cur ? ' selected' : '') + '>' + esc(r) + '</option>';
    }).join('');
  }

  function renderGrid() {
    var ym = state.month;
    titleEl.textContent = ym.slice(0, 4) + '년 ' + parseInt(ym.slice(5, 7), 10) + '월';
    prevBtn.setAttribute('data-month', shiftMonth(ym, -1));
    nextBtn.setAttribute('data-month', shiftMonth(ym, 1));
    var first = new Date(ym + '-01T00:00:00');
    var lead = first.getDay();
    var days = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
    var ebd = eventsByDate();
    var html = WEEK.map(function (w, i) {
      return '<div class="dow' + (i === 0 ? ' sun' : (i === 6 ? ' sat' : '')) + '" aria-hidden="true">' +
        esc(w) + '</div>';
    }).join('');
    for (var b = 0; b < lead; b += 1) html += '<div class="day blank" aria-hidden="true"></div>';
    for (var d = 1; d <= days; d += 1) {
      var iso = ym + '-' + pad2(d);
      var col = (lead + d - 1) % 7;
      var evs = ebd[iso] || [];
      var cnt = {receipt_start: 0, receipt_end: 0, winner_date: 0};
      evs.forEach(function (e) { if (cnt.hasOwnProperty(e.type)) cnt[e.type] += 1; });
      var badges = '';
      var spoken = [];
      KIND_ORDER.forEach(function (k) {
        if (!cnt[k]) return;
        badges += '<span class="b ' + BADGE_CLS[k] + '">' + esc(BADGE[k] + (cnt[k] > 9 ? '9+' : cnt[k])) + '</span>';
        spoken.push(KINDS[k] + ' ' + cnt[k] + '건');
      });
      var isToday = iso === TODAY;
      var isSel = iso === state.selected;
      var cls = 'day' + (col === 0 ? ' sun' : (col === 6 ? ' sat' : '')) + (evs.length ? ' has' : '') +
        (isToday ? ' today' : '') + (isSel ? ' sel' : '');
      html += '<button type="button" class="' + cls + '" data-date="' + esc(iso) + '"' +
        (isToday ? ' aria-current="date"' : '') + ' aria-pressed="' + (isSel ? 'true' : 'false') + '"' +
        ' aria-label="' + esc(dayLabel(iso) + (isToday ? ' 오늘' : '') + ', ' +
          (spoken.length ? spoken.join(', ') : '일정 없음')) + '">' +
        '<span class="num">' + esc(d) + '</span><span class="bd">' + badges + '</span></button>';
    }
    gridEl.innerHTML = html;
  }

  function scheduleLine(kind, iso, hitIso) {
    var hit = iso && hitIso && iso === hitIso;
    return '<li class="' + (hit ? 'hit' : '') + '"><span class="k">' + esc(KINDS[kind]) + '</span>' +
      '<span>' + esc(fmtDate(iso)) + '</span></li>';
  }

  function card(it, hitIso) {
    var type = String(it.notice_type || '');
    var out = '<article class="card"><div class="head"><p class="name">' + esc(it.house_name) + '</p>' +
      '<span class="tag t-' + esc(type) + '">' + esc(it.notice_type_label || type) + '</span>' +
      (it.region_sido ? '<span class="region">📍 ' + esc(it.region_sido) + '</span>' : '') + '</div>' +
      '<ul class="sched">' +
      scheduleLine('receipt_start', isoOf(it.receipt_start), hitIso) +
      scheduleLine('receipt_end', isoOf(it.receipt_end), hitIso) +
      scheduleLine('winner_date', isoOf(it.winner_date), hitIso) + '</ul>';
    var meta = [];
    if (it.min_price_eok) meta.push('💰 최저 <b>' + esc(it.min_price_eok) + '억</b>');
    if (it.cmpet_summary) meta.push('📊 경쟁률 <b>' + esc(it.cmpet_summary) + '</b>');
    if (meta.length) out += '<p class="meta">' + meta.join(' · ') + '</p>';
    var link = safeHttps(it.homepage_url);
    if (link) {
      out += '<a class="btn" href="' + esc(link) + '" target="_blank" rel="noopener noreferrer">' +
        '🔗 청약홈 공고</a>';
    }
    return out + '</article>';
  }

  function firstEventIso(it) {
    var best = '';
    KIND_ORDER.forEach(function (k) {
      var iso = isoOf(it[k]);
      if (iso && iso.slice(0, 7) === state.month && (!best || iso < best)) best = iso;
    });
    return best || '9999-12-31';
  }

  function renderDetail() {
    var notices = noticeList();
    var out = [];
    if (state.selected) {
      var keys = {};
      (eventsByDate()[state.selected] || []).forEach(function (e) { keys[e.notice_key] = 1; });
      var picked = notices.filter(function (it) { return keys[it.notice_key]; });
      out.push('<h2>' + esc(dayLabel(state.selected)) + ' · ' + esc(picked.length) + '개 단지</h2>');
      if (!picked.length) {
        out.push('<div class="empty">이 날은 일정이 없어요. [전체 일정]으로 이 달 공고를 볼 수 있어요.</div>');
      }
      picked.forEach(function (it) { out.push(card(it, state.selected)); });
    } else {
      var sorted = notices.slice().sort(function (a, b) {
        var x = firstEventIso(a), y = firstEventIso(b);
        return x < y ? -1 : (x > y ? 1 : 0);
      });
      out.push('<h2>' + esc(parseInt(state.month.slice(5, 7), 10) + '월 전체 일정') + ' · ' +
        esc(sorted.length) + '개 단지</h2>');
      if (!sorted.length) out.push('<div class="empty">조건에 맞는 접수·마감·발표 일정이 없어요.</div>');
      sorted.forEach(function (it) { out.push(card(it, '')); });
    }
    if (state.data && state.data.truncated) {
      out.push('<p class="note">⚠️ 일정이 많아 일부만 표시했어요. 지역·유형 필터로 좁혀 보세요.</p>');
    }
    detailEl.innerHTML = out.join('');
  }

  function render() { renderSummary(false); renderRegions(); renderGrid(); renderQuick(); renderDetail(); }

  function filterQuery() {
    var q = '';
    if (regionSel.value) q += '&region=' + encodeURIComponent(regionSel.value);
    if (typeSel.value) q += '&notice_type=' + encodeURIComponent(typeSel.value);
    if (eventSel.value) q += '&event_type=' + encodeURIComponent(eventSel.value);
    return q;
  }
  function query(month) { return encodeURIComponent(month) + filterQuery(); }

  function load(month, wantSelect) {
    state.month = month;
    state.selected = '';
    state.data = null;
    renderSummary(true);
    renderGrid();
    renderQuick();
    detailEl.innerHTML = '<div class="status">불러오는 중…</div>';
    var q = query(month);
    fetch('/api/chungyak/calendar?month=' + q, {headers: {'Accept': 'application/json'}})
      .then(function (res) { if (!res.ok) throw new Error('HTTP ' + res.status); return res.json(); })
      .then(function (data) {
        if (state.month !== month || query(month) !== q) return;
        state.data = data || {};
        state.selected = (wantSelect !== undefined) ? wantSelect : smartSelect();
        render();
      })
      .catch(function () {
        if (state.month !== month || query(month) !== q) return;
        state.data = {items: [], events_by_date: {}};
        renderSummary(false); renderGrid(); renderQuick();
        detailEl.innerHTML = '<div class="status">일정을 불러오지 못했어요. 잠시 후 다시 시도해 주세요.</div>';
      });
  }

  prevBtn.addEventListener('click', function () { load(prevBtn.getAttribute('data-month')); });
  nextBtn.addEventListener('click', function () { load(nextBtn.getAttribute('data-month')); });
  todayBtn.addEventListener('click', function () {
    if (!TODAY) return;
    if (TODAY.slice(0, 7) !== state.month || !state.data) { load(TODAY.slice(0, 7), TODAY); return; }
    state.selected = TODAY;
    renderGrid(); renderQuick(); renderDetail();
  });
  allBtn.addEventListener('click', function () {
    state.selected = '';
    renderGrid(); renderQuick(); renderDetail();
  });
  [regionSel, typeSel, eventSel].forEach(function (sel) {
    sel.addEventListener('change', function () { load(state.month); });
  });
  gridEl.addEventListener('click', function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest('[data-date]') : null;
    if (!btn) return;
    var iso = btn.getAttribute('data-date');
    state.selected = (state.selected === iso) ? '' : iso;
    renderGrid();
    renderQuick();
    renderDetail();
  });
  load(state.month);
})();
"""


def _options(pairs: tuple[tuple[str, str], ...]) -> str:
    return "".join(
        f"<option value=\"{html.escape(v, quote=True)}\">{html.escape(label)}</option>" for v, label in pairs
    )


def render_chungyak_calendar_html(initial_month: str, today: Optional[str] = None) -> str:
    """Full standalone HTML page. `initial_month` must be `YYYY-MM` (anything else -> current KST month)."""
    month = _valid_month(initial_month)
    today_iso = today if (today and DATE_RE.fullmatch(today)) else datetime.now(KST).strftime("%Y-%m-%d")
    return (
        "<!doctype html>\n<html lang=\"ko\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<meta name=\"robots\" content=\"noindex\">\n"
        "<title>📅 청약 캘린더</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n"
        f"<main class=\"wrap\" id=\"cal-root\" data-month=\"{html.escape(month, quote=True)}\" "
        f"data-today=\"{html.escape(today_iso, quote=True)}\">\n"
        "<h1>📅 청약 캘린더</h1>\n"
        "<div class=\"bar\">"
        "<button type=\"button\" class=\"nav\" id=\"cal-prev\" data-month=\"\" aria-label=\"이전 달\">◀</button>"
        "<div class=\"title\" id=\"cal-title\" aria-live=\"polite\"></div>"
        "<button type=\"button\" class=\"nav\" id=\"cal-next\" data-month=\"\" aria-label=\"다음 달\">▶</button>"
        "</div>\n"
        "<div class=\"quick\">"
        "<button type=\"button\" id=\"cal-today\" aria-pressed=\"false\">오늘</button>"
        "<button type=\"button\" id=\"cal-all\" aria-pressed=\"false\">전체 일정</button>"
        "</div>\n"
        "<div class=\"filters\">"
        "<label>지역<select id=\"cal-region\" aria-label=\"지역 필터\"><option value=\"\">전체</option></select></label>"
        f"<label>공고 유형<select id=\"cal-type\" aria-label=\"공고 유형 필터\">{_options(NOTICE_TYPE_FILTERS)}</select></label>"
        f"<label>일정 종류<select id=\"cal-event\" aria-label=\"일정 종류 필터\">{_options(EVENT_TYPE_FILTERS)}</select></label>"
        "</div>\n"
        "<div class=\"summary\" id=\"cal-summary\"></div>\n"
        "<div class=\"grid\" id=\"cal-grid\"></div>\n"
        "<div class=\"legend\" aria-label=\"달력 표시 안내\">"
        "<span><span class=\"b rs\">시</span> 접수 시작</span>"
        "<span><span class=\"b re\">마</span> 접수 마감</span>"
        "<span><span class=\"b wd\">발</span> 당첨 발표</span>"
        "<span>숫자 = 해당 단지 수</span>"
        "</div>\n"
        "<section class=\"detail\" id=\"cal-detail\" aria-live=\"polite\"></section>\n"
        "<p class=\"note\">ℹ️ 최종 일정·자격은 입주자모집공고 원문으로 확인하세요. 날짜를 누르면 그날 일정만, "
        "[전체 일정]을 누르면 이 달 공고를 모두 보여요.</p>\n"
        f"</main>\n<script>{_JS}</script>\n</body>\n</html>\n"
    )


__all__ = ["current_kst_month", "render_chungyak_calendar_html"]
