"""Unified mobile web portal for chungyak notices (`GET /chungyak`).

Two top tabs:
- `📋 청약 물건` (`listings`):
  `fetch('/api/chungyak/listings?status=..[&region=..|&regions=a,b][&notice_type=..][&max_price=..]')` -> clean cards
  (server-computed D-day badge, 🔒 규제 / 🏗 입주예정월 tags, 단지명, 지역·세대수, 접수기간·발표일, 최저분양가·면적,
  경쟁률, 청약홈 링크, V2 `market` 실거래 요약 row when the server attached one). The page URL's `?region=` / `?regions=` / `?max_price=` (personalized link from the bot's
  `🌐 웹에서 크게 보기`) pre-select the 지역 / 예산 filters (string compare only, never numeric parsing).
  With a 예산 set, 분양가 미공개 notices are hidden unless `가격 미공개 포함` (`include_unknown_price=true`, synced to
  the page URL) is checked; the checkbox is disabled/dimmed while 예산 is `전체`.
- `📅 청약 캘린더` (`calendar`): `fetch('/api/chungyak/calendar?month=YYYY-MM')` -> date-grouped agenda of the month
  (+ link to the full grid calendar `/chungyak/calendar`). Loaded lazily on first open.

- [web-report-ui] 360px zero horizontal overflow (`box-sizing: border-box`, `min-width: 0`, `minmax(0, 1fr)`)
  and 44px minimum touch targets (`min-height: 44px`).
- [ADMIN-SYNC-04] every dynamic string goes through `esc()`; interaction via `data-*` + `addEventListener` only
  (no inline handlers); Decimal TEXT (`min_price_eok`, areas, rates) is rendered as the exact string (never re-parsed).
- Server-side values (initial month / tab / today) are injected only as escaped `data-*` attributes, never into JS.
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
TABS: tuple[str, ...] = ("listings", "calendar")

NOTICE_TYPE_FILTERS: tuple[tuple[str, str], ...] = (
    ("", "전체"), ("APT_GENERAL", "일반"), ("MOOSUNWI", "무순위"), ("PUBLIC", "공공"), ("IMUI", "임의"),
    ("CANCEL_RE", "취소"),
)
STATUS_FILTERS: tuple[tuple[str, str], ...] = (("open", "접수·예정"), ("all", "전체"))
# 예산 (최저 분양가 상한, 억). Values are Decimal text sent verbatim as `max_price` (server compares with Decimal).
PRICE_FILTERS: tuple[tuple[str, str], ...] = (
    ("", "전체"), ("5", "5억 이하"), ("7", "7억 이하"), ("10", "10억 이하"), ("15", "15억 이하"),
)


def _valid_month(value: Optional[str]) -> str:
    raw = (value or "").strip()
    return raw if MONTH_RE.fullmatch(raw) else datetime.now(KST).strftime("%Y-%m")


_CSS = """
*,*::before,*::after{box-sizing:border-box}
html,body{margin:0;padding:0;max-width:100%;overflow-x:hidden}
body{font-family:-apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;
  background:#f5f6f8;color:#1f2329;font-size:15px;line-height:1.45;word-break:keep-all;overflow-wrap:anywhere}
.wrap{width:100%;max-width:560px;margin:0 auto;padding:12px 8px;min-width:0}
h1{font-size:18px;margin:4px 0 10px}
button,a.btn,select{min-height:44px;min-width:44px;border:1px solid #d0d5dd;background:#fff;border-radius:10px;
  font-size:15px;color:inherit;cursor:pointer;-webkit-tap-highlight-color:transparent}
button:focus-visible,a.btn:focus-visible,select:focus-visible{outline:3px solid #1570ef;outline-offset:2px}
.tabs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;position:sticky;top:0;z-index:2;
  background:#f5f6f8;padding:4px 0 8px}
.tabs button{font-weight:700;min-width:0}
.tabs button[aria-selected="true"]{background:#1570ef;border-color:#1570ef;color:#fff}
.panel[hidden]{display:none}
.filters{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin:0 0 8px}
.filters label{display:flex;flex-direction:column;font-size:11px;color:#667085;min-width:0}
.filters select{width:100%;min-width:0;font-size:14px;color:#1f2329;padding:0 4px}
.filters label.chk{grid-column:1/-1;flex-direction:row;align-items:center;gap:8px;min-height:44px;font-size:14px;
  color:#1f2329;cursor:pointer;padding:0 4px;-webkit-tap-highlight-color:transparent}
.filters label.chk input{width:22px;height:22px;min-width:22px;margin:0;cursor:pointer}
.filters label.chk.off{opacity:.45;cursor:not-allowed}
.filters label.chk.off input{cursor:not-allowed}
.count{font-size:13px;color:#475467;margin:4px 2px 8px}
.card{background:#fff;border-radius:12px;padding:12px;margin:0 0 10px;min-width:0}
.card .head{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:0 0 4px;min-width:0}
.card .name{font-size:16px;font-weight:700;margin:2px 0 4px;min-width:0}
.badge{font-size:12px;font-weight:700;border-radius:6px;padding:2px 7px;white-space:nowrap}
.badge.open{background:#dcfae6;color:#067647}.badge.urgent{background:#fee4e2;color:#b42318}
.badge.upcoming{background:#eff8ff;color:#175cd3}.badge.closed{background:#f2f4f7;color:#667085}
.tag{font-size:12px;font-weight:700;border-radius:6px;padding:2px 6px;background:#f2f4f7;color:#344054}
.tag.t-MOOSUNWI{background:#fff4ed;color:#b93815}.tag.t-PUBLIC{background:#eff8ff;color:#175cd3}
.tag.reg{background:#fef0c7;color:#93370d}.tag.movein{background:#ecfdf3;color:#05603a}
.rows{list-style:none;margin:4px 0 0;padding:0}
.rows li{display:grid;grid-template-columns:minmax(0,4.5em) minmax(0,1fr);gap:6px;font-size:14px;padding:3px 0;
  border-bottom:1px dashed #eaecf0;min-width:0}
.rows li:last-child{border-bottom:0}
.rows .k{color:#667085}
.mk-note{display:block;font-size:12px;color:#667085;min-width:0}
.card a.btn{display:flex;align-items:center;justify-content:center;margin-top:8px;text-decoration:none;
  color:#1570ef;font-weight:600;width:100%}
.mbar{display:grid;grid-template-columns:minmax(0,auto) minmax(0,1fr) minmax(0,auto);align-items:center;gap:8px;
  margin:0 0 8px}
.mbar .title{text-align:center;font-weight:700;font-size:17px;min-width:0}
.mbar button{padding:0 12px}
.day h2{font-size:15px;margin:14px 2px 6px;color:#344054}
.ev{font-size:12px;font-weight:700;border-radius:4px;padding:1px 5px;margin-right:4px;white-space:nowrap}
.ev.receipt_start{background:#dcfae6;color:#067647}.ev.receipt_end{background:#fee4e2;color:#b42318}
.ev.winner_date{background:#f4ebff;color:#6941c6}
a.full{display:flex;align-items:center;justify-content:center;text-decoration:none;color:#1570ef;font-weight:600;
  width:100%;margin:8px 0}
.empty,.status{text-align:center;color:#667085;padding:16px 0}
.note{font-size:12px;color:#667085;margin:16px 0 8px}
"""

_JS = r"""
(function () {
  'use strict';
  var root = document.getElementById('cy-root');
  var TODAY = root.getAttribute('data-today') || '';
  var ISO_RE = /^\d{4}-\d{2}-\d{2}$/;
  var WEEK = ['일', '월', '화', '수', '목', '금', '토'];
  var KINDS = {receipt_start: '접수 시작', receipt_end: '접수 마감', winner_date: '당첨 발표'};
  var KIND_ORDER = ['receipt_start', 'receipt_end', 'winner_date'];
  var tabBtns = Array.prototype.slice.call(document.querySelectorAll('[data-tab]'));
  var panels = {listings: document.getElementById('panel-listings'), calendar: document.getElementById('panel-calendar')};
  var listEl = document.getElementById('ls-list');
  var countEl = document.getElementById('ls-count');
  var regionSel = document.getElementById('ls-region');
  var typeSel = document.getElementById('ls-type');
  var statusSel = document.getElementById('ls-status');
  var priceSel = document.getElementById('ls-price');
  var unkChk = document.getElementById('ls-unknown');
  var unkWrap = document.getElementById('ls-unknown-wrap');
  var PRICE_RE = /^\d{1,4}(\.\d{1,2})?$/;
  var REGION_BAD_RE = /[<>"'%;\\,]/;
  var calEl = document.getElementById('cal-list');
  var calTitle = document.getElementById('cal-title');
  var calPrev = document.getElementById('cal-prev');
  var calNext = document.getElementById('cal-next');
  var calFull = document.getElementById('cal-full');
  var state = {tab: '', month: root.getAttribute('data-month') || '', calLoaded: false, lsSeq: 0, calSeq: 0};

  function esc(v) {
    return String(v === null || v === undefined ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function pad2(n) { return (n < 10 ? '0' : '') + n; }
  function safeHttps(url) {
    var u = String(url || '').trim();
    return /^https:\/\//i.test(u) ? u : '';
  }
  function isoOf(v) {
    var s = String(v || '').slice(0, 10);
    return ISO_RE.test(s) ? s : '';
  }
  function weekday(iso) { return WEEK[new Date(iso + 'T00:00:00').getDay()] || ''; }
  function md(v) {
    var iso = isoOf(v);
    return iso ? iso.slice(5, 7) + '.' + iso.slice(8, 10) + ' (' + weekday(iso) + ')' : '미정';
  }
  function shiftMonth(ym, delta) {
    var y = parseInt(ym.slice(0, 4), 10);
    var m = parseInt(ym.slice(5, 7), 10) - 1 + delta;
    y += Math.floor(m / 12);
    m = ((m % 12) + 12) % 12;
    return y + '-' + pad2(m + 1);
  }
  function linkBtn(url) {
    var link = safeHttps(url);
    return link ? '<a class="btn" href="' + esc(link) + '" target="_blank" rel="noopener noreferrer">🔗 청약홈 공고</a>' : '';
  }
  function row(k, v) { return '<li><span class="k">' + esc(k) + '</span><span>' + v + '</span></li>'; }

  // ---------------------------------------------------------------- tabs
  function selectTab(tab) {
    if (!panels[tab]) tab = 'listings';
    state.tab = tab;
    tabBtns.forEach(function (b) {
      var on = b.getAttribute('data-tab') === tab;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    Object.keys(panels).forEach(function (k) { panels[k].hidden = (k !== tab); });
    if (tab === 'calendar' && !state.calLoaded) loadCalendar(state.month);
  }
  tabBtns.forEach(function (b) {
    b.addEventListener('click', function () { selectTab(b.getAttribute('data-tab')); });
  });

  // ---------------------------------------------------------------- listings
  function badgeCls(it) {
    if (it.status === 'open') return (it.d_day !== null && it.d_day <= 1) ? 'urgent' : 'open';
    return it.status === 'upcoming' ? 'upcoming' : 'closed';
  }
  function listingCard(it) {
    var type = String(it.notice_type || '');
    var loc = [it.region_sido, it.region_sigungu].filter(function (x) { return x; }).join(' ') || '지역 미상';
    var hh = (it.supply_households !== null && it.supply_households !== undefined && it.supply_households !== '')
      ? ' · <b>' + esc(it.supply_households) + '</b>세대' : '';
    var out = '<article class="card"><div class="head">' +
      '<span class="badge ' + badgeCls(it) + '">' + esc(it.badge || '') + '</span>' +
      '<span class="tag t-' + esc(type) + '">' + esc(it.notice_type_label || type) + '</span>' +
      (it.is_regulated === true ? '<span class="tag reg">🔒 규제</span>' : '') +
      (it.move_in_ym ? '<span class="tag movein">🏗 ' + esc(String(it.move_in_ym).slice(0, 10)) + ' 입주</span>' : '') +
      '</div>' +
      '<p class="name">' + esc(it.house_name) + '</p><ul class="rows">' +
      row('지역', '📍 ' + esc(loc) + hh) +
      row('접수', esc(md(it.receipt_start)) + ' ~ ' + esc(md(it.receipt_end))) +
      row('발표', esc(md(it.winner_date)));
    var money = [];
    if (it.min_price_eok) money.push('최저 <b>' + esc(it.min_price_eok) + '억</b>');
    if (it.min_area_m2 || it.max_area_m2) {
      var area = it.min_area_m2 && it.max_area_m2 && it.min_area_m2 !== it.max_area_m2
        ? esc(it.min_area_m2) + '~' + esc(it.max_area_m2) + '㎡' : esc(it.min_area_m2 || it.max_area_m2) + '㎡';
      money.push(area);
    }
    if (money.length) out += row('분양', money.join(' · '));
    if (it.cmpet_summary) out += row('경쟁률', '📊 <b>' + esc(it.cmpet_summary) + '</b>');
    out += marketRow(it.market);
    return out + '</ul>' + linkBtn(it.homepage_url) + '</article>';
  }
  // V2 실거래 요약: server-formatted text only (never re-parsed); STALE shows the server's '캐시 자료' label;
  // 전세가율 is present only when the server computed it (NULL != 0).
  function marketRow(m) {
    if (!m || typeof m !== 'object' || m.freshness === 'UNAVAILABLE') return '';
    var parts = [];
    if (m.trade_median_text) parts.push('매매 중앙 <b>' + esc(m.trade_median_text) + '</b> (' + esc(m.trade_count) + '건)');
    if (m.jeonse_median_text) parts.push('전세 중앙 <b>' + esc(m.jeonse_median_text) + '</b>');
    if (m.jeonse_ratio_pct) parts.push('전세가율 ' + esc(m.jeonse_ratio_pct) + '%');
    if (!parts.length) parts.push('최근 거래 없음');
    return row('실거래', '📈 ' + parts.join(' · ') + '<span class="mk-note">' + esc(m.freshness_label || '') + '</span>');
  }
  // 관심지역 2곳 이상은 하나의 콤마 결합 option 값으로 유지한다 (서버 region 값에는 콤마가 없다).
  function regionLabel(v) {
    return v.indexOf(',') >= 0 ? '⭐ ' + v.split(',').join('·') : v;
  }
  function regionOption(v, selected) {
    return '<option value="' + esc(v) + '"' + (selected ? ' selected' : '') + '>' + esc(regionLabel(v)) + '</option>';
  }
  function renderRegions(regions) {
    var cur = regionSel.value;
    var list = Array.isArray(regions) ? regions.slice() : [];
    if (cur && list.indexOf(cur) < 0) list.unshift(cur);
    regionSel.innerHTML = '<option value="">전체</option>' + list.map(function (r) {
      return regionOption(String(r), r === cur);
    }).join('');
  }
  function hasOption(sel, v) {
    return Array.prototype.some.call(sel.options, function (o) { return o.value === v; });
  }
  function cleanRegion(v) {
    var s = String(v || '').trim();
    return (s && s.length <= 20 && !REGION_BAD_RE.test(s)) ? s : '';
  }
  // 텔레그램 `🌐 웹에서 크게 보기` 개인화 링크: ?region= / ?regions=a,b / ?max_price= 로 필터를 미리 선택한다.
  // 문자열 값만 비교·대입한다 (숫자 변환 없음); 형식이 어긋난 값은 조용히 무시한다.
  function applyQueryPreset() {
    var params;
    try { params = new URLSearchParams(window.location.search); } catch (e) { return; }
    var many = String(params.get('regions') || '').split(',').map(cleanRegion)
      .filter(function (r, i, arr) { return r && arr.indexOf(r) === i; }).slice(0, 17);
    var one = cleanRegion(params.get('region'));
    var initRegion = many.length >= 2 ? many.join(',') : (many[0] || one);
    if (initRegion) {
      regionSel.innerHTML = '<option value="">전체</option>' + regionOption(initRegion, true);
      regionSel.value = initRegion;
    }
    var mp = String(params.get('max_price') || '').trim();
    if (PRICE_RE.test(mp)) {
      if (!hasOption(priceSel, mp)) {
        priceSel.insertAdjacentHTML('beforeend', '<option value="' + esc(mp) + '">' + esc(mp + '억 이하') + '</option>');
      }
      priceSel.value = mp;
    }
    var iu = String(params.get('include_unknown_price') || '').trim().toLowerCase();
    unkChk.checked = (iu === 'true' || iu === '1');
  }
  // 가격 미공개 포함: 예산(max_price)이 선택됐을 때만 의미가 있으므로 그 외에는 비활성·흐리게 표시한다.
  function syncUnknown() {
    var on = !!(priceSel.value && PRICE_RE.test(priceSel.value));
    unkChk.disabled = !on;
    unkWrap.classList.toggle('off', !on);
    unkWrap.setAttribute('aria-disabled', on ? 'false' : 'true');
  }
  function syncUrl() {
    if (!window.history || !window.history.replaceState) return;
    var params;
    try { params = new URLSearchParams(window.location.search); } catch (e) { return; }
    if (unkChk.checked) params.set('include_unknown_price', 'true');
    else params.delete('include_unknown_price');
    var qs = params.toString();
    window.history.replaceState(null, '', window.location.pathname + (qs ? '?' + qs : '') + window.location.hash);
  }
  function loadListings() {
    var seq = ++state.lsSeq;
    var q = 'status=' + encodeURIComponent(statusSel.value || 'open');
    var rv = regionSel.value;
    if (rv && rv.indexOf(',') >= 0) q += '&regions=' + encodeURIComponent(rv);
    else if (rv) q += '&region=' + encodeURIComponent(rv);
    if (typeSel.value) q += '&notice_type=' + encodeURIComponent(typeSel.value);
    if (priceSel.value && PRICE_RE.test(priceSel.value)) {
      q += '&max_price=' + encodeURIComponent(priceSel.value);
      if (unkChk.checked) q += '&include_unknown_price=true';
    }
    listEl.innerHTML = '<div class="status">불러오는 중…</div>';
    countEl.textContent = '';
    fetch('/api/chungyak/listings?' + q, {headers: {'Accept': 'application/json'}})
      .then(function (res) { if (!res.ok) throw new Error('HTTP ' + res.status); return res.json(); })
      .then(function (data) {
        if (seq !== state.lsSeq) return;
        data = data || {};
        var items = Array.isArray(data.items) ? data.items : [];
        renderRegions(data.regions);
        countEl.textContent = '총 ' + items.length + '건' + (data.today ? ' · 기준일 ' + data.today : '');
        var html = items.map(listingCard).join('');
        if (!items.length) html = '<div class="empty">조건에 맞는 청약 공고가 없어요.</div>';
        if (data.truncated) html += '<p class="note">⚠️ 공고가 많아 일부만 표시했어요. 지역·유형·예산 필터로 좁혀 보세요.</p>';
        listEl.innerHTML = html;
      })
      .catch(function () {
        if (seq !== state.lsSeq) return;
        listEl.innerHTML = '<div class="status">공고를 불러오지 못했어요. 잠시 후 다시 시도해 주세요.</div>';
      });
  }
  priceSel.addEventListener('change', syncUnknown);
  [regionSel, typeSel, statusSel, priceSel].forEach(function (sel) { sel.addEventListener('change', loadListings); });
  unkChk.addEventListener('change', function () { syncUrl(); loadListings(); });

  // ---------------------------------------------------------------- calendar (date-grouped agenda)
  function calCard(it, kinds) {
    var type = String(it.notice_type || '');
    var evs = kinds.map(function (k) { return '<span class="ev ' + esc(k) + '">' + esc(KINDS[k] || k) + '</span>'; });
    var meta = [];
    if (it.region_sido) meta.push('📍 ' + esc(it.region_sido));
    if (it.min_price_eok) meta.push('최저 <b>' + esc(it.min_price_eok) + '억</b>');
    if (it.cmpet_summary) meta.push('📊 <b>' + esc(it.cmpet_summary) + '</b>');
    return '<article class="card"><div class="head">' + evs.join('') +
      '<span class="tag t-' + esc(type) + '">' + esc(it.notice_type_label || type) + '</span></div>' +
      '<p class="name">' + esc(it.house_name) + '</p>' +
      (meta.length ? '<div class="count">' + meta.join(' · ') + '</div>' : '') + linkBtn(it.homepage_url) + '</article>';
  }
  function renderCalendar(data) {
    var byKey = {};
    var notices = Array.isArray(data.notices) ? data.notices : (Array.isArray(data.items) ? data.items : []);
    notices.forEach(function (n) { byKey[n.notice_key] = n; });
    var ebd = data.events_by_date || {};
    var dates = Object.keys(ebd).filter(function (d) { return ISO_RE.test(d); }).sort();
    if (!dates.length) { calEl.innerHTML = '<div class="empty">이 달에는 접수·마감·발표 일정이 없어요.</div>'; return; }
    var out = [];
    dates.forEach(function (d) {
      var kindsBy = {};
      var order = [];
      (ebd[d] || []).forEach(function (e) {
        if (!byKey[e.notice_key]) return;
        if (!kindsBy[e.notice_key]) { kindsBy[e.notice_key] = []; order.push(e.notice_key); }
        kindsBy[e.notice_key].push(e.type);
      });
      if (!order.length) return;
      var label = parseInt(d.slice(5, 7), 10) + '월 ' + parseInt(d.slice(8, 10), 10) + '일 (' + weekday(d) + ')' +
        (d === TODAY ? ' · 오늘' : '');
      out.push('<section class="day"><h2>' + esc(label) + '</h2>' + order.map(function (k) {
        var kinds = kindsBy[k].slice().sort(function (a, b) { return KIND_ORDER.indexOf(a) - KIND_ORDER.indexOf(b); });
        return calCard(byKey[k], kinds);
      }).join('') + '</section>');
    });
    if (data.truncated) out.push('<p class="note">⚠️ 일정이 많아 일부만 표시했어요.</p>');
    calEl.innerHTML = out.join('') || '<div class="empty">이 달에는 일정이 없어요.</div>';
  }
  function loadCalendar(month) {
    var seq = ++state.calSeq;
    state.month = month;
    state.calLoaded = true;
    calTitle.textContent = month.slice(0, 4) + '년 ' + parseInt(month.slice(5, 7), 10) + '월';
    calPrev.setAttribute('data-month', shiftMonth(month, -1));
    calNext.setAttribute('data-month', shiftMonth(month, 1));
    calFull.setAttribute('href', '/chungyak/calendar?month=' + encodeURIComponent(month));
    calEl.innerHTML = '<div class="status">불러오는 중…</div>';
    fetch('/api/chungyak/calendar?month=' + encodeURIComponent(month), {headers: {'Accept': 'application/json'}})
      .then(function (res) { if (!res.ok) throw new Error('HTTP ' + res.status); return res.json(); })
      .then(function (data) { if (seq === state.calSeq) renderCalendar(data || {}); })
      .catch(function () {
        if (seq !== state.calSeq) return;
        calEl.innerHTML = '<div class="status">일정을 불러오지 못했어요. 잠시 후 다시 시도해 주세요.</div>';
      });
  }
  calPrev.addEventListener('click', function () { loadCalendar(calPrev.getAttribute('data-month')); });
  calNext.addEventListener('click', function () { loadCalendar(calNext.getAttribute('data-month')); });

  selectTab(root.getAttribute('data-tab') || 'listings');
  applyQueryPreset();
  syncUnknown();
  loadListings();
})();
"""


def _options(pairs: tuple[tuple[str, str], ...]) -> str:
    return "".join(
        f"<option value=\"{html.escape(v, quote=True)}\">{html.escape(label)}</option>" for v, label in pairs
    )


def render_chungyak_portal_html(initial_month: str = "", initial_tab: str = "listings",
                                today: Optional[str] = None) -> str:
    """Full standalone HTML page. Invalid month -> current KST month; invalid tab -> `listings`."""
    month = _valid_month(initial_month)
    tab = initial_tab if initial_tab in TABS else "listings"
    today_iso = today if (today and DATE_RE.fullmatch(today)) else datetime.now(KST).strftime("%Y-%m-%d")
    e = lambda v: html.escape(v, quote=True)  # noqa: E731
    return (
        "<!doctype html>\n<html lang=\"ko\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<meta name=\"robots\" content=\"noindex\">\n"
        "<title>🏠 청약 공고 모아보기</title>\n"
        f"<style>{_CSS}</style>\n</head>\n<body>\n"
        f"<main class=\"wrap\" id=\"cy-root\" data-month=\"{e(month)}\" data-tab=\"{e(tab)}\" "
        f"data-today=\"{e(today_iso)}\">\n"
        "<h1>🏠 청약 공고 모아보기</h1>\n"
        "<div class=\"tabs\" role=\"tablist\">"
        "<button type=\"button\" role=\"tab\" id=\"tab-listings\" data-tab=\"listings\" aria-controls=\"panel-listings\" "
        "aria-selected=\"false\" aria-pressed=\"false\">📋 청약 물건</button>"
        "<button type=\"button\" role=\"tab\" id=\"tab-calendar\" data-tab=\"calendar\" aria-controls=\"panel-calendar\" "
        "aria-selected=\"false\" aria-pressed=\"false\">📅 청약 캘린더</button>"
        "</div>\n"
        "<section class=\"panel\" id=\"panel-listings\" role=\"tabpanel\" aria-labelledby=\"tab-listings\">\n"
        "<div class=\"filters\">"
        "<label>지역<select id=\"ls-region\" aria-label=\"지역 필터\"><option value=\"\">전체</option></select></label>"
        f"<label>유형<select id=\"ls-type\" aria-label=\"공고 유형 필터\">{_options(NOTICE_TYPE_FILTERS)}</select></label>"
        f"<label>상태<select id=\"ls-status\" aria-label=\"접수 상태 필터\">{_options(STATUS_FILTERS)}</select></label>"
        f"<label>예산<select id=\"ls-price\" aria-label=\"예산 필터 (최저 분양가)\">{_options(PRICE_FILTERS)}</select></label>"
        "<label class=\"chk off\" id=\"ls-unknown-wrap\" for=\"ls-unknown\" aria-disabled=\"true\">"
        "<input type=\"checkbox\" id=\"ls-unknown\" name=\"include_unknown_price\" value=\"true\" disabled>"
        "<span>가격 미공개 포함</span></label>"
        "</div>\n"
        "<div class=\"count\" id=\"ls-count\" aria-live=\"polite\"></div>\n"
        "<div id=\"ls-list\" aria-live=\"polite\"></div>\n"
        "</section>\n"
        "<section class=\"panel\" id=\"panel-calendar\" role=\"tabpanel\" aria-labelledby=\"tab-calendar\" hidden>\n"
        "<div class=\"mbar\">"
        "<button type=\"button\" id=\"cal-prev\" data-month=\"\" aria-label=\"이전 달\">◀</button>"
        "<div class=\"title\" id=\"cal-title\" aria-live=\"polite\"></div>"
        "<button type=\"button\" id=\"cal-next\" data-month=\"\" aria-label=\"다음 달\">▶</button>"
        "</div>\n"
        f"<a class=\"btn full\" id=\"cal-full\" href=\"/chungyak/calendar?month={e(month)}\">🗓 달력으로 크게 보기</a>\n"
        "<div id=\"cal-list\" aria-live=\"polite\"></div>\n"
        "</section>\n"
        "<p class=\"note\">ℹ️ 최종 일정·자격은 입주자모집공고 원문으로 확인하세요.</p>\n"
        f"</main>\n<script>{_JS}</script>\n</body>\n</html>\n"
    )


__all__ = ["render_chungyak_portal_html"]
