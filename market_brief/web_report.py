"""Generates intuitive, mobile-responsive standalone HTML reports and HMAC signed URLs."""
from datetime import datetime
import hashlib
import hmac
import html
import os
from pathlib import Path
from market_brief.core import Briefing, format_briefing
from market_brief.market_data.models import Quote
from market_brief.market_data.naver_provider import NewsItem
from market_brief.report_engine import ASSET_LABELS, DISPLAY_NAMES, format_movement, deterministic_keyword


def generate_signed_report_url(base_url: str, report_id: str, secret_key: str) -> str:
    sig = hmac.new(secret_key.encode("utf-8"), report_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return f"{base_url.rstrip('/')}/reports/{report_id}.html?sig={sig}"


def resolve_latest_brief_report_url(
    base_url: str | None = None,
    default_base: str = "http://161.33.196.211:8002",
) -> str:
    """Normalizes REPORT_BASE_URL (origin or /reports) to the latest brief HTML report URL (never admin root `/`)."""
    raw = (os.environ.get("REPORT_BASE_URL", "") if base_url is None else base_url).strip() or default_base
    if raw.lower().endswith(".html"):
        return raw
    trimmed = raw.rstrip("/")
    if trimmed.endswith("/reports"):
        return f"{trimmed}/latest.html"
    return f"{trimmed}/reports/latest.html"


def verify_signed_report_token(report_id: str, sig: str, secret_key: str) -> bool:
    expected = hmac.new(secret_key.encode("utf-8"), report_id.encode("utf-8"), hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(expected, sig or "")


class HTMLReportRenderer:
    """Renders a self-contained, intuitive HTML dashboard file for mobile & PC browsers."""

    def render(
        self,
        briefing: Briefing,
        quotes: list[Quote],
        news: list[NewsItem] | None = None,
        *,
        output_path: str | Path | None = None,
    ) -> str:
        news = news or []
        kind_badge = {
            "morning": ("07:50 장전 브리핑", "#2563eb", "#dbeafe"),
            "closing": ("15:40 장마감 브리핑", "#059669", "#d1fae5"),
            "urgent": ("±3% 급변동 경보", "#dc2626", "#fee2e2"),
        }.get(briefing.kind, ("시황 리포트", "#475569", "#f1f5f9"))

        quotes_map = {q.symbol: q for q in quotes}

        # 4 distinct asset zones matching Telegram message (All 12 indicators)
        zones = [
            ("■ 🇰🇷 국내 증시 (종가)", ["KOSPI", "KOSDAQ", "KOSPI200"]),
            ("■ 🇺🇸 글로벌 증시 (종가)", ["SP500", "NASDAQ_COMPOSITE"]),
            ("■ 🏦 금리 & 채권 (종가)", ["KR3Y", "KR10Y", "US10Y", "US2Y"]),
            ("■ 💵 환율 & 원자재 (종가/고시)", ["USDKRW", "WTI", "GOLD"]),
        ]

        def _fmt_row(sym: str) -> str:
            if sym not in quotes_map:
                return ""
            q = quotes_map[sym]
            name = html.escape(DISPLAY_NAMES.get(q.symbol, q.symbol))
            mov = format_movement(q)
            is_up = mov.startswith("+") and mov not in {"+0.00%", "+0.0bp"}
            is_down = mov.startswith("-") and mov not in {"-0.00%", "-0.0bp"}
            pill_cls = "up" if is_up else ("down" if is_down else "steady")

            if q.unit == "PERCENT_YIELD":
                val_str = f"{q.value:.3f}%"
                diff_display = mov
            elif q.unit == "FX":
                val_str = f"{q.value:,.1f}원"
                d = (q.value - q.previous_close) if q.previous_close is not None else None
                diff_display = f"{mov} ({d:+,.1f}원)" if d is not None else mov
            elif q.unit == "PRICE":
                val_str = f"${q.value:,.2f}"
                diff_display = mov
            else:  # INDEX
                val_str = f"{q.value:,.2f} pt"
                d = (q.value - q.previous_close) if q.previous_close is not None else None
                diff_display = f"{mov} ({d:+,.2f}pt)" if d is not None else mov

            icon = "🔴" if is_up else ("🔵" if is_down else "⚪")

            return f"""
            <div class="asset-item">
              <div class="asset-row">
                <span class="symbol-name">{icon} {name}</span>
                <div class="row-right">
                  <span class="price-val">{val_str}</span>
                  <span class="pill-chg {pill_cls}">{html.escape(diff_display)}</span>
                </div>
              </div>
            </div>
            """

        zones_html = []
        for zone_title, syms in zones:
            rows = [_fmt_row(s) for s in syms if s in quotes_map]
            if rows:
                zones_html.append(f"""
                <div class="zone-card">
                  <div class="zone-header">
                    <span>{html.escape(zone_title)}</span>
                  </div>
                  <div class="zone-body">
                    {''.join(rows)}
                  </div>
                </div>
                """)

        # 1. Spread Analysis Cards (each card rendered independently; omitted when its pair is incomplete)
        us10y = quotes_map.get("US10Y")
        kr10y = quotes_map.get("KR10Y")
        us2y = quotes_map.get("US2Y")
        kr3y = quotes_map.get("KR3Y")
        macro_cards = []

        def _has_value(q) -> bool:
            return q is not None and q.value is not None

        def _leg_row(label: str, q) -> str:
            bp = q.change_bp
            chg = f"{bp:+.1f} bp" if bp is not None else "—"
            return f"""
                <div class="macro-row">
                  <span class="name">{html.escape(label)}</span>
                  <span class="val">{q.value:.3f}%</span>
                  <span class="chg">{chg}</span>
                </div>"""

        def _spread_card(title: str, tag: str, formula: str, spread, legs, badges) -> str:
            pos, neg, flat = badges
            cls, desc = pos if spread > 0 else (neg if spread < 0 else flat)
            rows = "".join(_leg_row(label, q) for label, q in legs)
            return f"""
            <div class="macro-card">
              <div class="macro-title">
                <span class="macro-name">{html.escape(title)}</span>
                <span class="macro-tag">{html.escape(tag)}</span>
              </div>
              <div class="macro-val">{spread:+.1f} bp <span class="macro-formula">{html.escape(formula)}</span></div>
              <div class="macro-compare-box">{rows}
              </div>
              <span class="macro-desc {cls}">{html.escape(desc)}</span>
            </div>
            """

        if _has_value(us10y) and _has_value(kr10y):
            spread_10y = (us10y.value - kr10y.value) * 100
            macro_cards.append(_spread_card(
                "한·미 10년물 금리차", "외환 / 외국인 수급", "(미 10Y - 국고 10Y)", spread_10y,
                [("한국 10Y", kr10y), ("미국 10Y", us10y)],
                (("alert", "⚠️ 한·미 금리 역전 지속 (외환 변동성 주의)"),
                 ("ok", "🟢 정상 스프레드 (외환 안정권)"),
                 ("ok", "⚪ 스프레드 평탄 (0.0 bp)")),
            ))

        if _has_value(us10y) and _has_value(us2y):
            spread_2_10 = (us10y.value - us2y.value) * 100
            macro_cards.append(_spread_card(
                "미국 장단기 금리차 (10Y - 2Y)", "경기 선행 지표", "(미 10Y - 미 2Y)", spread_2_10,
                [("미 10Y (장기)", us10y), ("미  2Y (단기)", us2y)],
                (("ok", "🟢 정상 수익률 곡선 (연착륙 시그널)"),
                 ("alert", "🔴 장단기 금리 역전 (경기 침체 주의)"),
                 ("ok", "⚪ 일드커브 평탄 (0.0 bp)")),
            ))

        if _has_value(kr10y) and _has_value(kr3y):
            spread_3_10 = (kr10y.value - kr3y.value) * 100
            macro_cards.append(_spread_card(
                "국내 장단기 금리차 (10Y - 3Y)", "국내 통화 / 경기", "(국고 10Y - 국고 3Y)", spread_3_10,
                [("국고 10Y", kr10y), ("국고  3Y", kr3y)],
                (("ok", "🟢 정상 수익률 곡선 (경기 연착륙)"),
                 ("alert", "⚠️ 장단기 금리 역전 (경기 둔화 경계)"),
                 ("ok", "⚪ 일드커브 평탄 (0.0 bp)")),
            ))

        macro_html = ""
        if macro_cards:
            macro_html = f"""
            <div class="macro-section">
              <div class="section-title">⚡ 스프레드 분석</div>
              <div class="macro-grid">
                {''.join(macro_cards)}
              </div>
            </div>
            """

        # 2. Rich News Items with 3-line Summary
        news_html = []
        for n in news[:3]:
            title = html.escape(n.title)
            src = html.escape(n.source)
            url = html.escape(n.url)
            pub = html.escape(n.published_at[:16].replace('T', ' '))
            summary_txt = html.escape(getattr(n, "summary", "") or "")
            summary_block = f'<div class="news-summary-txt">{summary_txt}</div>' if summary_txt else ""

            news_html.append(
                f"""
                <div class="news-card">
                  <a href="{url}" target="_blank" rel="noopener" class="news-card-title">{title}</a>
                  {summary_block}
                  <div class="news-meta-row">
                    <div class="news-tags">
                      <span class="tag-badge">#{html.escape(getattr(n, "asset_class", "시황"))}</span>
                    </div>
                    <span>{src} · {pub}</span>
                  </div>
                </div>
                """
            )

        # 3. 3-Point Summary Box (주가, 채권, 기타)
        if briefing.three_line_summary:
            stock_txt = html.escape(briefing.three_line_summary[0])
            bond_txt = html.escape(briefing.three_line_summary[1])
            other_txt = html.escape(briefing.three_line_summary[2])
            summary_html = f"""
            <div class="summary-box">
              <div class="summary-label">📌 오늘의 3줄 핵심 요약</div>
              <ul class="summary-list" id="summaryList">
                <li class="summary-item"><b>주가:</b> {stock_txt}</li>
                <li class="summary-item"><b>채권:</b> {bond_txt}</li>
                <li class="summary-item"><b>기타:</b> {other_txt}</li>
              </ul>
            </div>
            """
        elif briefing.one_line_summary:
            summary_html = f"""
            <div class="summary-box">
              <div class="summary-label">📌 오늘의 핵심 요약</div>
              <div class="summary-item">{html.escape(briefing.one_line_summary)}</div>
            </div>
            """
        else:
            summary_html = ""

        # 4. Extras synced with Telegram: session notice, economic events, investor flow & leading sectors
        def _esc(value) -> str:
            return html.escape(str(value or ""), quote=True)

        notice_txt = str(getattr(briefing, "session_notice", "") or "").strip()
        notice_html = (
            f'<div class="session-notice" role="note">{_esc(notice_txt)}</div>' if notice_txt else ""
        )

        extras_cards: list[str] = []
        events = [str(e) for e in (getattr(briefing, "economic_events", ()) or ()) if str(e or "").strip()]
        if briefing.kind == "morning" and events:
            ev_items = "".join(f'<li class="extra-item">{_esc(e)}</li>' for e in events)
            extras_cards.append(f"""
            <div class="extra-card">
              <div class="extra-title">🗓️ 오늘의 주요 경제 일정</div>
              <ul class="extra-list">{ev_items}</ul>
            </div>
            """)

        trend = getattr(briefing, "investor_trend", None)
        sectors = [s for s in (getattr(briefing, "leading_sectors", ()) or ()) if getattr(s, "name", "")]
        if briefing.kind == "closing" and (trend or sectors):
            body_parts: list[str] = []
            if trend:
                flows = [
                    ("개인", getattr(trend, "personal", "")),
                    ("외국인", getattr(trend, "foreign", "")),
                    ("기관", getattr(trend, "institutional", "")),
                ]
                flow_items = "".join(
                    f'<div class="flow-item"><span class="flow-label">{_esc(lbl)}</span>'
                    f'<span class="flow-val">{_esc(val) if str(val or "").strip() else "—"}</span></div>'
                    for lbl, val in flows
                )
                bizdate = str(getattr(trend, "bizdate", "") or "").strip()
                date_txt = f' <span class="extra-sub">({_esc(bizdate)})</span>' if bizdate else ""
                body_parts.append(
                    f'<div class="extra-subtitle">👥 코스피 투자자별 순매수{date_txt}</div>'
                    f'<div class="flow-grid">{flow_items}</div>'
                )
            if sectors:
                sec_items = "".join(
                    f'<li class="extra-item"><span class="sector-name">{_esc(s.name)}</span> '
                    f'<span class="sector-chg">{_esc(getattr(s, "change_rate", ""))}</span></li>'
                    for s in sectors
                )
                body_parts.append(
                    f'<div class="extra-subtitle">🚀 주도 업종</div><ul class="extra-list">{sec_items}</ul>'
                )
            extras_cards.append(f"""
            <div class="extra-card">
              <div class="extra-title">📈 수급 & 주도 업종</div>
              {''.join(body_parts)}
            </div>
            """)
        extras_html = f'<div class="extras-section">{"".join(extras_cards)}</div>' if extras_cards else ""

        doc = f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
  <title>{html.escape(briefing.headline)} - 상세 시황 리포트</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --card-bg: #ffffff;
      --card-border: #e2e8f0;
      --text-main: #0f172a;
      --text-muted: #64748b;
      --text-sub: #334155;
      --primary: #2563eb;
      --primary-bg: #eff6ff;
      --up-color: #dc2626;
      --up-bg: #fef2f2;
      --down-color: #2563eb;
      --down-bg: #eff6ff;
      --steady-color: #64748b;
      --steady-bg: #f1f5f9;
      --summary-border: #2563eb;
      --summary-bg: #f1f5f9;
      --shadow-sm: 0 1px 2px rgba(0,0,0,0.03);
    }}

    [data-theme="dark"] {{
      --bg: #0b0f19;
      --card-bg: #151d2f;
      --card-border: #223049;
      --text-main: #f1f5f9;
      --text-muted: #94a3b8;
      --text-sub: #cbd5e1;
      --primary: #3b82f6;
      --primary-bg: #1e293b;
      --up-color: #f87171;
      --up-bg: rgba(239, 68, 68, 0.15);
      --down-color: #60a5fa;
      --down-bg: rgba(59, 130, 246, 0.15);
      --steady-color: #94a3b8;
      --steady-bg: #1e293b;
      --summary-border: #3b82f6;
      --summary-bg: #152238;
      --shadow-sm: 0 1px 3px rgba(0,0,0,0.4);
    }}

    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Pretendard", "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text-main);
      line-height: 1.5;
      padding: 16px 12px 56px;
      transition: background 0.2s ease, color 0.2s ease;
      word-break: keep-all;
    }}
    .container {{
      width: 100%;
      max-width: 680px;
      margin: 0 auto;
    }}

    .top-nav {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 12px;
      padding: 2px 2px;
    }}
    .hist-nav {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .nav-btn {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      color: var(--text-sub);
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      transition: all 0.15s ease;
      text-decoration: none;
    }}
    .nav-btn:hover {{
      border-color: var(--primary);
      color: var(--primary);
    }}
    .curr-date {{
      font-size: 13px;
      font-weight: 700;
      color: var(--text-main);
      padding: 0 4px;
    }}
    .util-actions {{
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .theme-toggle-btn {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      color: var(--text-sub);
      width: 34px;
      height: 34px;
      border-radius: 8px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      font-size: 15px;
      transition: all 0.15s ease;
    }}
    .theme-toggle-btn:hover {{
      border-color: var(--primary);
    }}

    .header-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      padding: 18px 18px 16px;
      margin-bottom: 14px;
      box-shadow: var(--shadow-sm);
    }}
    .badge {{
      display: inline-block;
      padding: 3px 10px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
      color: {kind_badge[1]};
      background: {kind_badge[2]};
      margin-bottom: 8px;
    }}
    h1 {{
      font-size: 18px;
      font-weight: 800;
      margin-bottom: 4px;
      color: var(--text-main);
      line-height: 1.35;
    }}
    .as-of {{
      font-size: 12px;
      color: var(--text-muted);
      margin-bottom: 12px;
    }}
    .summary-box {{
      padding: 12px 14px;
      background: var(--summary-bg);
      border-left: 3px solid var(--summary-border);
      border-radius: 8px;
    }}
    .summary-label {{
      font-size: 11px;
      font-weight: 700;
      color: var(--primary);
      margin-bottom: 6px;
      display: flex;
      align-items: center;
      gap: 4px;
    }}
    .summary-list {{
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 5px;
    }}
    .summary-item {{
      font-size: 13px;
      font-weight: 500;
      color: var(--text-sub);
      line-height: 1.5;
      display: flex;
      align-items: baseline;
      gap: 6px;
    }}
    .summary-item::before {{
      content: "•";
      color: var(--primary);
      font-size: 15px;
      font-weight: 800;
      line-height: 1;
    }}
    .summary-item b {{
      font-weight: 700;
      color: var(--text-main);
      flex-shrink: 0;
    }}

    .macro-section {{
      margin-bottom: 16px;
    }}
    .macro-grid {{
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 10px;
    }}
    @media (max-width: 659px) {{
      .macro-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    }}
    @media (max-width: 439px) {{
      .macro-grid {{ grid-template-columns: minmax(0, 1fr); }}
    }}
    .macro-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 12px 14px;
      box-shadow: var(--shadow-sm);
      min-width: 0;
    }}
    .macro-title {{
      font-size: 12px;
      font-weight: 700;
      color: var(--text-main);
      margin-bottom: 6px;
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 6px;
      flex-wrap: wrap;
    }}
    .macro-title .macro-name {{
      min-width: 0;
    }}
    .macro-title .macro-tag {{
      font-size: 10px;
      font-weight: 600;
      color: var(--text-muted);
      white-space: nowrap;
    }}
    .macro-val {{
      font-size: 18px;
      font-weight: 800;
      color: var(--text-main);
      margin-bottom: 6px;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }}
    .macro-val .macro-formula {{
      font-size: 10px;
      font-weight: 500;
      color: var(--text-muted);
      margin-left: 4px;
      white-space: nowrap;
    }}
    .macro-compare-box {{
      background: #f8fafc;
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 6px 8px;
      margin-bottom: 8px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    [data-theme="dark"] .macro-compare-box {{
      background: rgba(255, 255, 255, 0.04);
    }}
    .macro-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto auto;
      gap: 8px;
      align-items: center;
      font-size: 11px;
    }}
    .macro-row .name {{
      color: var(--text-muted);
      font-weight: 600;
      white-space: pre;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .macro-row .val {{
      color: var(--text-main);
      font-weight: 700;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }}
    .macro-row .chg {{
      color: var(--text-muted);
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
      min-width: 52px;
      text-align: right;
    }}
    .macro-desc {{
      font-size: 11px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 5px;
      display: inline-block;
    }}
    .macro-desc.alert {{
      color: #b91c1c;
      background: #fee2e2;
    }}
    [data-theme="dark"] .macro-desc.alert {{
      color: #f87171;
      background: rgba(239, 68, 68, 0.2);
    }}
    .macro-desc.ok {{
      color: #047857;
      background: #d1fae5;
    }}
    [data-theme="dark"] .macro-desc.ok {{
      color: #34d399;
      background: rgba(16, 185, 129, 0.2);
    }}

    .section-title {{
      font-size: 14px;
      font-weight: 700;
      margin: 18px 0 10px;
      color: var(--text-sub);
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .zones-grid {{
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .zone-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 14px;
      padding: 14px 16px;
      box-shadow: var(--shadow-sm);
    }}
    .zone-header {{
      font-size: 13px;
      font-weight: 700;
      color: var(--text-sub);
      padding-bottom: 8px;
      border-bottom: 1px solid var(--card-border);
      margin-bottom: 12px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }}
    .zone-body {{
      display: flex;
      flex-direction: column;
      gap: 14px;
    }}
    .asset-item {{
      display: flex;
      flex-direction: column;
      gap: 6px;
    }}
    .asset-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
    }}
    .symbol-name {{
      font-weight: 700;
      color: var(--text-main);
      font-size: 14px;
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .row-right {{
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .price-val {{
      font-weight: 700;
      font-size: 14px;
      color: var(--text-main);
    }}
    .pill-chg {{
      padding: 2px 7px;
      border-radius: 6px;
      font-weight: 700;
      font-size: 12px;
      white-space: nowrap;
    }}
    .pill-chg.up {{ color: var(--up-color); background: var(--up-bg); }}
    .pill-chg.down {{ color: var(--down-color); background: var(--down-bg); }}
    .pill-chg.steady {{ color: var(--steady-color); background: var(--steady-bg); }}

    .news-list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .news-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 14px;
      box-shadow: var(--shadow-sm);
    }}
    .news-card-title {{
      font-size: 14px;
      font-weight: 700;
      color: var(--text-main);
      text-decoration: none;
      display: block;
      margin-bottom: 6px;
      line-height: 1.4;
    }}
    .news-card-title:hover {{
      color: var(--primary);
    }}
    .news-summary-txt {{
      font-size: 12px;
      color: var(--text-sub);
      line-height: 1.5;
      margin-bottom: 8px;
      background: var(--summary-bg);
      padding: 8px 10px;
      border-radius: 6px;
    }}
    .news-meta-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 11px;
      color: var(--text-muted);
    }}
    .news-tags {{
      display: flex;
      gap: 4px;
    }}
    .tag-badge {{
      background: var(--primary-bg);
      color: var(--primary);
      padding: 1px 6px;
      border-radius: 4px;
      font-weight: 600;
      font-size: 10px;
    }}

    .session-notice {{
      font-size: 12px;
      font-weight: 600;
      color: var(--text-main);
      background: var(--summary-bg);
      border: 1px solid var(--card-border);
      border-radius: 8px;
      padding: 8px 10px;
      margin-bottom: 10px;
      min-width: 0;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .extras-section {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-bottom: 16px;
      min-width: 0;
    }}
    .extra-card {{
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 12px 14px;
      box-shadow: var(--shadow-sm);
      min-width: 0;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .extra-title {{
      font-size: 13px;
      font-weight: 700;
      color: var(--text-main);
      margin-bottom: 8px;
    }}
    .extra-subtitle {{
      font-size: 12px;
      font-weight: 700;
      color: var(--text-sub);
      margin: 8px 0 6px;
    }}
    .extra-sub {{
      font-weight: 500;
      color: var(--text-muted);
    }}
    .extra-list {{
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }}
    .extra-item {{
      font-size: 13px;
      color: var(--text-sub);
      min-width: 0;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .sector-chg {{
      font-weight: 700;
      color: var(--text-main);
    }}
    .flow-grid {{
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 6px;
    }}
    @media (max-width: 439px) {{
      .flow-grid {{ grid-template-columns: minmax(0, 1fr); }}
    }}
    .flow-item {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      background: var(--summary-bg);
      border-radius: 8px;
      padding: 6px 10px;
      min-width: 0;
      overflow-wrap: anywhere;
      word-break: break-word;
    }}
    .flow-label {{
      font-size: 12px;
      color: var(--text-muted);
      font-weight: 600;
    }}
    .flow-val {{
      font-size: 13px;
      font-weight: 700;
      color: var(--text-main);
      min-width: 0;
      text-align: right;
    }}

    .footer {{
      text-align: center;
      margin-top: 36px;
      font-size: 11px;
      color: var(--text-muted);
    }}
  </style>
</head>
<body>
  <div class="container">
    <div class="top-nav">
      <div class="hist-nav">
        <span class="curr-date">📅 {html.escape(briefing.as_of[:10])}</span>
      </div>
      <div class="util-actions">
        <button class="nav-btn" onclick="copySummary()" title="요약 복사">📋 요약 복사</button>
        <button class="theme-toggle-btn" onclick="toggleTheme()" id="themeBtn" title="다크/라이트 모드">🌙</button>
      </div>
    </div>

    <div class="header-card">
      <span class="badge">{html.escape(kind_badge[0])}</span>
      <h1>{html.escape(briefing.headline)}</h1>
      <div class="as-of">기준: {html.escape(briefing.as_of)} (전 지표 종가 기준)</div>
      {notice_html}
      {summary_html}
    </div>

    {extras_html}

    {macro_html}

    <div class="section-title">📊 5대 자산군 전 지표 종합 (종가 기준)</div>
    <div class="zones-grid">
      {''.join(zones_html)}
    </div>

    <div class="section-title">📰 주요 시황 뉴스 & 변동 요인</div>
    <div class="news-list">
      {''.join(news_html) if news_html else '<div class="news-card"><p style="font-size:13px;color:var(--text-muted);">등록된 주요 시황 뉴스가 없습니다.</p></div>'}
    </div>

    <div class="footer">
      © 2026 Daily Market Brief Bot · Automated Intelligence Pipeline
    </div>
  </div>

  <script>
    function toggleTheme() {{
      const current = document.documentElement.getAttribute('data-theme');
      const target = current === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', target);
      document.getElementById('themeBtn').textContent = target === 'dark' ? '☀️' : '🌙';
    }}

    function copySummary() {{
      const listEl = document.getElementById('summaryList');
      if (listEl) {{
        const items = Array.from(listEl.querySelectorAll('.summary-item')).map(el => el.textContent.trim());
        const txt = "📌 [오늘의 3줄 핵심 요약]\\n" + items.map(i => "• " + i).join("\\n");
        navigator.clipboard.writeText(txt).then(() => {{
          alert('3줄 핵심 요약이 클립보드에 복사되었습니다! 팀 채널이나 카톡에 바로 붙여넣기 하세요.');
        }}).catch(() => {{
          alert('복사 실패');
        }});
      }}
    }}
  </script>
</body>
</html>"""
        if output_path is not None:
            out = Path(output_path)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(doc, encoding="utf-8")
        return doc
