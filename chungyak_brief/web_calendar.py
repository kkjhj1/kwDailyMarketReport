"""Standalone mobile web calendar for chungyak notices (`GET /chungyak/calendar`).

- Data: `fetch('/api/chungyak/calendar?month=YYYY-MM')` (read-only sidecar, public notice fields only).
- [web-report-ui] 360px zero horizontal overflow (`overflow-x: hidden`, `box-sizing: border-box`,
  `minmax(0, 1fr)` grid columns) and 44px minimum touch targets.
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
.nav{padding:0 12px}
.summary{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:10px 0;font-size:13px}
.summary div{background:#fff;border-radius:10px;padding:8px 6px;text-align:center;min-width:0}
.grid{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px;width:100%}
.dow{text-align:center;font-size:12px;color:#667085;padding:4px 0}
.dow.sun,.day.sun .num{color:#d92d20}.dow.sat,.day.sat .num{color:#1570ef}
.day{min-height:52px;min-width:44px;padding:3px 1px;display:flex;flex-direction:column;align-items:center;
  justify-content:flex-start;border-radius:8px;overflow:hidden}
.day.blank{visibility:hidden}
.day.today{border-color:#344054;border-width:2px}
.day.sel{background:#eef4ff;border-color:#1570ef}
.day .num{font-size:14px;font-weight:600}
.day .dots{font-size:9px;line-height:1.1;white-space:nowrap;overflow:hidden;max-width:100%}
.detail h2{font-size:16px;margin:16px 0 8px}
.card{background:#fff;border-radius:12px;padding:12px;margin:0 0 10px;min-width:0}
.card .ev{font-size:13px;font-weight:700;margin-bottom:4px}
.card .name{font-size:16px;font-weight:700;margin:0 0 4px}
.card .meta{font-size:13px;color:#475467;margin:2px 0}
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
  var TODAY = root.getAttribute('data-today') || '';
  var KINDS = {
    receipt_start: '🟢 접수시작',
    receipt_end: '🔴 접수마감',
    winner_date: '🎉 당첨발표'
  };
  var DOTS = {receipt_start: '🟢', receipt_end: '🔴', winner_date: '🎉'};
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
  function dayLabel(iso) {
    var d = new Date(iso + 'T00:00:00');
    var w = ['일', '월', '화', '수', '목', '금', '토'][d.getDay()];
    return iso.slice(5, 7) + '.' + iso.slice(8, 10) + ' (' + w + ')';
  }

  function renderSummary() {
    var counts = {receipt_start: 0, receipt_end: 0, winner_date: 0};
    var ebd = (state.data && state.data.events_by_date) || {};
    Object.keys(ebd).forEach(function (d) {
      (ebd[d] || []).forEach(function (e) { if (counts.hasOwnProperty(e.type)) counts[e.type] += 1; });
    });
    summaryEl.innerHTML = Object.keys(KINDS).map(function (k) {
      return '<div>' + esc(KINDS[k]) + '<br><b>' + esc(counts[k]) + '</b>건</div>';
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
    var ebd = (state.data && state.data.events_by_date) || {};
    var html = ['일', '월', '화', '수', '목', '금', '토'].map(function (w, i) {
      return '<div class="dow' + (i === 0 ? ' sun' : (i === 6 ? ' sat' : '')) + '">' + esc(w) + '</div>';
    }).join('');
    for (var b = 0; b < lead; b += 1) html += '<div class="day blank" aria-hidden="true"></div>';
    for (var d = 1; d <= days; d += 1) {
      var iso = ym + '-' + pad2(d);
      var col = (lead + d - 1) % 7;
      var evs = ebd[iso] || [];
      var seen = {};
      var dots = '';
      evs.forEach(function (e) { if (!seen[e.type]) { seen[e.type] = 1; dots += DOTS[e.type] || ''; } });
      var cls = 'day' + (col === 0 ? ' sun' : (col === 6 ? ' sat' : '')) +
        (iso === TODAY ? ' today' : '') + (iso === state.selected ? ' sel' : '');
      html += '<button type="button" class="' + cls + '" data-date="' + esc(iso) + '" aria-label="' +
        esc(iso + ' 일정 ' + evs.length + '건') + '"><span class="num">' + esc(d) + '</span>' +
        '<span class="dots">' + esc(dots) + '</span></button>';
    }
    gridEl.innerHTML = html;
  }

  function renderDetail() {
    var data = state.data || {items: [], events_by_date: {}};
    var byKey = {};
    (data.items || []).forEach(function (it) { byKey[it.notice_key] = it; });
    var ebd = data.events_by_date || {};
    var dates = state.selected ? [state.selected] : Object.keys(ebd).sort();
    var out = [];
    dates.forEach(function (iso) {
      var evs = ebd[iso] || [];
      out.push('<h2>' + esc(dayLabel(iso)) + ' · ' + esc(evs.length) + '건</h2>');
      if (!evs.length) { out.push('<div class="empty">이 날은 일정이 없어요.</div>'); return; }
      evs.forEach(function (e) {
        var it = byKey[e.notice_key];
        if (!it) return;
        var loc = [it.region_sido, it.region_sigungu].filter(function (x) { return x; }).join(' ');
        var card = '<div class="card"><div class="ev">' + esc(KINDS[e.type] || e.type) + '</div>' +
          '<p class="name">' + esc(it.house_name) + '</p>' +
          '<p class="meta">🏷 ' + esc(it.notice_type_label || it.notice_type) +
          (loc ? ' · 📍 ' + esc(loc) : '') + '</p>' +
          '<p class="meta">🗓 접수 ' + esc(it.receipt_start || '미정') + ' ~ ' + esc(it.receipt_end || '미정') +
          ' · 발표 ' + esc(it.winner_date || '미정') + '</p>';
        if (it.min_price_eok) card += '<p class="meta">💰 최저 <b>' + esc(it.min_price_eok) + '억</b></p>';
        if (it.cmpet_summary) card += '<p class="meta">📊 경쟁률 <b>' + esc(it.cmpet_summary) + '</b></p>';
        var link = safeHttps(it.homepage_url);
        if (link) {
          card += '<a class="btn" href="' + esc(link) + '" target="_blank" rel="noopener noreferrer">' +
            '🔗 청약홈 공고 보기</a>';
        }
        out.push(card + '</div>');
      });
    });
    if (!out.length) out.push('<div class="empty">이 달에는 접수·마감·발표 일정이 없어요.</div>');
    detailEl.innerHTML = out.join('');
  }

  function render() { renderSummary(); renderGrid(); renderDetail(); }

  function load(month) {
    state.month = month;
    state.selected = (TODAY.slice(0, 7) === month) ? TODAY : '';
    state.data = null;
    renderGrid();
    detailEl.innerHTML = '<div class="status">불러오는 중…</div>';
    fetch('/api/chungyak/calendar?month=' + encodeURIComponent(month), {headers: {'Accept': 'application/json'}})
      .then(function (res) { if (!res.ok) throw new Error('HTTP ' + res.status); return res.json(); })
      .then(function (data) { if (state.month === month) { state.data = data; render(); } })
      .catch(function () {
        if (state.month === month) {
          state.data = {items: [], events_by_date: {}};
          renderSummary(); renderGrid();
          detailEl.innerHTML = '<div class="status">일정을 불러오지 못했어요. 잠시 후 다시 시도해 주세요.</div>';
        }
      });
  }

  prevBtn.addEventListener('click', function () { load(prevBtn.getAttribute('data-month')); });
  nextBtn.addEventListener('click', function () { load(nextBtn.getAttribute('data-month')); });
  gridEl.addEventListener('click', function (ev) {
    var btn = ev.target && ev.target.closest ? ev.target.closest('[data-date]') : null;
    if (!btn) return;
    var iso = btn.getAttribute('data-date');
    state.selected = (state.selected === iso) ? '' : iso;
    renderGrid();
    renderDetail();
  });
  load(state.month);
})();
"""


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
        "<div class=\"title\" id=\"cal-title\"></div>"
        "<button type=\"button\" class=\"nav\" id=\"cal-next\" data-month=\"\" aria-label=\"다음 달\">▶</button>"
        "</div>\n"
        "<div class=\"summary\" id=\"cal-summary\"></div>\n"
        "<div class=\"grid\" id=\"cal-grid\"></div>\n"
        "<section class=\"detail\" id=\"cal-detail\"></section>\n"
        "<p class=\"note\">ℹ️ 최종 일정·자격은 입주자모집공고 원문으로 확인하세요. 날짜를 누르면 해당 일정만 보여요.</p>\n"
        f"</main>\n<script>{_JS}</script>\n</body>\n</html>\n"
    )


__all__ = ["current_kst_month", "render_chungyak_calendar_html"]
