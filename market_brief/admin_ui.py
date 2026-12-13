"""Modern, Simple & Intuitive 3-Tab Admin Console UI (Alternative A).

Tab Structure:
1. 👥 유저 & 등급 관리 (Default Tab - Search, 1-Click Tier Dropdown, Slot Gauge, Bot Subscriptions)
2. 🤖 봇 목록 & 발송 (Integrated Hub - Menu Bot Card, Info Bot Cards with direct [📢 메시지 발송] & [⚙️ 설정])
3. 📊 운영 현황 (Clean KPI Cards, Tier Distribution, Bot Popularity, Activity Log, Collapsible Advanced Settings)
+ Floating Simulator Modal [🧪 대화 시뮬레이터] for instant testing without page clutter.
"""

ADMIN_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="theme-color" content="#0f172a" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <title>텔레그램 구독 서비스 관리자</title>
  <style>
    :root {
      --bg: #f8fafc;
      --surface: #ffffff;
      --surface-sub: #f1f5f9;
      --border: #e2e8f0;
      --border-dark: #cbd5e1;
      --text: #0f172a;
      --text-muted: #64748b;
      --primary: #2563eb;
      --primary-hover: #1d4ed8;
      --primary-soft: #eff6ff;
      --success: #10b981;
      --success-soft: #ecfdf5;
      --warning: #f59e0b;
      --warning-soft: #fffbeb;
      --danger: #ef4444;
      --danger-soft: #fef2f2;
      --radius: 12px;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.05), 0 6px 16px rgba(15, 23, 42, 0.03);
    }

    * { box-sizing: border-box; }
    html, body {
      overflow-x: hidden;
      max-width: 100vw;
      width: 100%;
    }
    body {
      margin: 0;
      font-family: 'Pretendard', -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    .desktop-only { display: inline; }
    .mobile-only { display: none; }
    .desktop-only-cell { display: table-cell; }
    .mobile-only-flex { display: none; }

    /* Clean Minimal Header */
    .header {
      background: #0f172a;
      color: #fff;
      padding: 14px 28px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 12px;
      position: sticky;
      top: 0;
      z-index: 100;
    }
    .header-brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .header-logo {
      font-size: 24px;
      background: linear-gradient(135deg, #3b82f6, #6366f1);
      width: 38px;
      height: 38px;
      border-radius: 9px;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .header-title {
      font-size: 17px;
      font-weight: 800;
      letter-spacing: -0.3px;
    }
    .header-sub {
      font-size: 12px;
      color: #94a3b8;
    }
    .header-actions {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .header-actions .btn {
      min-height: 44px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 4px;
      white-space: nowrap;
    }
    .header-actions #btnAdminLogout { min-height: 44px; }
    .pill {
      background: rgba(255, 255, 255, 0.08);
      color: #e2e8f0;
      font-size: 12px;
      font-weight: 600;
      padding: 5px 12px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: #10b981; }

    /* 3 Intuitive Tabs */
    .tab-bar {
      background: #fff;
      border-bottom: 1px solid var(--border);
      padding: 0 28px;
      display: flex;
      gap: 8px;
    }
    .tab-btn {
      padding: 15px 22px;
      border: none;
      background: transparent;
      font-size: 15px;
      font-weight: 700;
      color: var(--text-muted);
      cursor: pointer;
      border-bottom: 3px solid transparent;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      transition: all 0.15s;
    }
    .tab-btn:hover { color: var(--text); background: var(--surface-sub); }
    .tab-btn.active {
      color: var(--primary);
      border-bottom-color: var(--primary);
      background: var(--primary-soft);
    }

    /* Container */
    .container {
      max-width: 1240px;
      margin: 24px auto;
      padding: 0 24px 80px;
    }
    .tab-pane { display: none; }
    .tab-pane.active { display: block; animation: fadeIn 0.18s ease; }
    @keyframes fadeIn { from { opacity: 0; transform: translateY(3px); } to { opacity: 1; transform: translateY(0); } }

    /* Cards */
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 22px;
      box-shadow: var(--shadow);
      margin-bottom: 20px;
    }
    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 18px;
      flex-wrap: wrap;
    }
    .card-title {
      font-size: 16px;
      font-weight: 800;
      margin: 0;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .card-desc {
      font-size: 13px;
      color: var(--text-muted);
      margin: 4px 0 0;
    }

    /* Buttons */
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      border: 1px solid var(--border);
      background: #fff;
      color: var(--text);
      transition: all 0.14s;
      min-height: 44px;
      min-width: 44px;
      touch-action: manipulation;
      box-sizing: border-box;
      text-decoration: none;
      max-width: 100%;
      overflow-wrap: anywhere;
    }
    a.btn { text-decoration: none; }
    .btn:hover { background: var(--surface-sub); border-color: var(--border-dark); }
    .btn:disabled, .btn[disabled] { opacity: 0.55; cursor: not-allowed; }
    /* [ADMIN-SYNC-04] compact visual size, but touch target stays >= 44px */
    .btn-sm { padding: 5px 10px; font-size: 12px; border-radius: 6px; min-height: 44px; min-width: 44px; }
    .btn-xs { padding: 4px 8px; font-size: 11.5px; border-radius: 6px; min-height: 44px; min-width: 44px; }
    .btn-secondary { background: var(--surface-sub); color: var(--text); border-color: var(--border-dark); }
    .btn-secondary:hover { background: #e2e8f0; }
    .btn-outline { background: transparent; color: var(--primary); border-color: var(--primary); }
    .btn-outline:hover { background: var(--primary-soft); }
    .btn-ghost { background: transparent; border-color: transparent; color: inherit; }
    .btn-ghost:hover { background: rgba(148, 163, 184, 0.16); border-color: transparent; }
    .btn-icon { width: 44px; height: 44px; min-width: 44px; min-height: 44px; padding: 0; flex: 0 0 auto; }
    .btn-primary { background: var(--primary); color: #fff; border-color: var(--primary); }
    .btn-primary:hover { background: var(--primary-hover); color: #fff; }
    .btn-success { background: var(--success); color: #fff; border-color: var(--success); }
    .btn-success:hover { background: #059669; color: #fff; }
    .btn-danger { background: var(--danger-soft); color: var(--danger); border-color: #fecaca; }
    .btn-danger:hover { background: var(--danger); color: #fff; }
    .btn-dark { background: #1e293b; color: #fff; border-color: #1e293b; }
    .btn-dark:hover { background: #0f172a; }

    /* Form Controls */
    .form-input, .form-select, .form-textarea {
      width: 100%;
      padding: 9px 12px;
      border: 1px solid var(--border);
      border-radius: 8px;
      font-size: 13.5px;
      font-family: inherit;
      background: #fff;
      color: var(--text);
    }
    .form-input:focus, .form-select:focus, .form-textarea:focus {
      outline: none;
      border-color: var(--primary);
      box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.12);
    }
    .form-label { display: block; font-size: 12px; font-weight: 700; color: #334155; margin-bottom: 5px; }
    .form-group { margin-bottom: 14px; }

    /* Tables */
    .table-wrap { overflow-x: auto; border: 1px solid var(--border); border-radius: 10px; }
    table { width: 100%; border-collapse: collapse; font-size: 13.5px; background: #fff; }
    th {
      background: var(--surface-sub);
      color: #475569;
      font-weight: 700;
      text-align: left;
      padding: 12px 14px;
      border-bottom: 1px solid var(--border);
      white-space: nowrap;
    }
    td {
      padding: 13px 14px;
      border-bottom: 1px solid var(--border);
      vertical-align: middle;
    }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: #fbfdff; }

    /* Tier Badge */
    .tier-badge {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 800;
    }
    .tier-WHITE { background: #f1f5f9; color: #334155; border: 1px solid #cbd5e1; }
    .tier-GREEN { background: #dcfce7; color: #065f46; border: 1px solid #86efac; }
    .tier-RED { background: #fee2e2; color: #991b1b; border: 1px solid #fca5a5; }
    .tier-BLACK { background: #0f172a; color: #f8fafc; border: 1px solid #334155; }

    /* Bot Chips */
    .bot-chip {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      background: #eff6ff;
      color: #1e40af;
      border: 1px solid #bfdbfe;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 700;
      margin: 2px;
    }
    .bot-chip-del {
      cursor: pointer;
      color: #ef4444;
      font-weight: 900;
      margin-left: 3px;
      padding: 0 4px;
      border-radius: 4px;
      border: none;
      background: transparent;
      font-family: inherit;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 44px;
      min-height: 44px;
      touch-action: manipulation;
    }
    .bot-chip-del:hover { background: #fee2e2; }

    /* Slot Progress */
    .slot-bar {
      width: 100px;
      height: 6px;
      background: #e2e8f0;
      border-radius: 999px;
      overflow: hidden;
      margin-top: 4px;
    }
    .slot-bar-fill { height: 100%; border-radius: 999px; }

    /* Filter & Search Bar */
    .user-filter-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      margin-bottom: 16px;
    }
    .user-search-wrap { width: 260px; }
    .filter-chips { display: flex; gap: 6px; flex-wrap: wrap; }
    .filter-btn {
      padding: 6px 13px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: #fff;
      font-size: 12.5px;
      font-weight: 700;
      cursor: pointer;
      color: var(--text-muted);
      transition: all 0.12s;
      min-height: 44px;
      min-width: 44px;
      touch-action: manipulation;
    }
    .filter-btn:hover { background: var(--surface-sub); color: var(--text); }
    .filter-btn.active { background: var(--primary); color: #fff; border-color: var(--primary); }

    /* KPI Grid & Dashboard 2-Col */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 16px;
      margin-bottom: 20px;
    }
    .dash-grid-2col {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 20px;
      margin-bottom: 20px;
    }

    /* Modal Form Grids */
    .form-grid-2col {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }
    .form-grid-bot-meta {
      display: grid;
      grid-template-columns: 80px 1fr 120px;
      gap: 10px;
    }
    .dispatch-actions-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }
    .sim-actions-row {
      display: flex;
      gap: 6px;
      margin-bottom: 10px;
      flex-wrap: wrap;
    }

    /* Bot Card Actions */
    .bot-card-actions {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      border-top: 1px solid var(--border);
      padding-top: 12px;
    }
    .bot-card-sub-actions {
      display: flex;
      gap: 4px;
    }

    /* Menu Bot Box */
    .menu-bot-box {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 14px;
      padding: 6px 0;
    }
    .menu-bot-info {
      display: flex;
      align-items: center;
      gap: 14px;
    }
    .menu-bot-btns {
      display: flex;
      gap: 8px;
    }

    /* 🚥 Bot Health Strip Visually Hidden for Maximum Open Screen */
    #botHealthStrip {
      display: none !important;
    }
    /* Header mini health chip toggles the strip as a compact popover */
    #botHealthStrip.is-popover {
      display: flex !important;
      position: sticky;
      top: 0;
      z-index: 190;
      border-bottom: 1px solid rgba(255, 255, 255, 0.12);
    }

    /* 🔑 Admin Token Button Visually Hidden */
    #btnAdminToken {
      display: none !important;
    }

    /* 👥 User Subtabs (44px Accessible Touch Target) */
    .user-subtabs {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 12px;
    }
    .user-subtab-btn {
      min-height: 44px;
      padding: 0 16px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: #fff;
      font-size: 13.5px;
      font-weight: 700;
      color: var(--text-muted);
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      transition: all 0.15s ease;
      touch-action: manipulation;
      user-select: none;
    }
    .user-subtab-btn:hover {
      background: #f8fafc;
      color: var(--text);
      border-color: #cbd5e1;
    }
    .user-subtab-btn.active {
      background: #eff6ff;
      color: var(--primary);
      border-color: var(--primary);
      box-shadow: 0 0 0 1px var(--primary);
      font-weight: 800;
    }
    .user-subpane {
      width: 100%;
    }

    /* 📡 7-Bot Master-Detail Dashboard (1/4 Size Ultra-Compact Strip) */
    .bot-master-strip {
      display: grid;
      grid-template-columns: repeat(7, minmax(0, 1fr));
      gap: 6px;
      margin-top: 6px;
    }
    .bot-master-tile {
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 0 10px;
      display: flex;
      flex-direction: row;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      cursor: pointer;
      transition: all 0.15s ease;
      height: auto;
      min-height: 44px;
      touch-action: manipulation;
      text-align: left;
      box-shadow: 0 1px 2px rgba(0,0,0,0.03);
      user-select: none;
      min-width: 0;
      width: 100%;
      box-sizing: border-box;
    }
    .bot-master-tile:hover {
      border-color: #93c5fd;
      background: #f8fafc;
    }
    .bot-master-tile.is-selected {
      border-color: var(--primary);
      background: #eff6ff;
      box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.22);
    }
    .bot-master-tile-main {
      display: flex;
      align-items: center;
      gap: 5px;
      min-width: 0;
      overflow: hidden;
    }
    .bot-master-tile-emoji {
      font-size: 15px;
      flex-shrink: 0;
    }
    .bot-master-tile-name {
      font-size: 13px;
      font-weight: 800;
      color: var(--text);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .bot-master-tile-meta {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-shrink: 0;
      font-size: 11px;
      font-weight: 700;
      color: var(--text-muted);
    }
    .bot-detail-inspector {
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
      box-shadow: var(--shadow);
      margin-top: 10px;
    }
    .bot-inspector-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 12px;
    }
    .bot-inspector-actions {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      align-items: center;
    }
    .bot-inline-preview {
      background: #f8fafc;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      font-family: monospace;
      font-size: 12.5px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-all;
      overflow-wrap: anywhere;
      max-height: 220px;
      overflow-y: auto;
    }

    /* 📊 1-Row Compact KPI Banner */
    .kpi-compact-strip {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 16px;
      align-items: center;
    }
    .kpi-compact-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .kpi-compact-label {
      font-size: 13px;
      font-weight: 700;
      color: var(--text-muted);
    }
    .kpi-compact-val {
      font-size: 20px;
      font-weight: 800;
      color: var(--text);
    }

    /* Bot Cards Grid */
    .bot-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
      gap: 16px;
    }
    .bot-card {
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 18px;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
      gap: 14px;
      box-shadow: var(--shadow);
    }
    .bot-card.menu-portal {
      background: linear-gradient(135deg, #eff6ff 0%, #ffffff 70%);
      border: 2px solid #93c5fd;
    }

    /* Floating Simulator Button */
    .float-sim-btn {
      position: fixed;
      bottom: 24px;
      right: 24px;
      background: #0f172a;
      color: #fff;
      border: 2px solid #334155;
      padding: 11px 18px;
      border-radius: 999px;
      font-size: 13.5px;
      font-weight: 800;
      cursor: pointer;
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.25);
      z-index: 150;
      display: flex;
      align-items: center;
      gap: 8px;
      transition: all 0.15s;
      min-height: 44px;
      min-width: 44px;
      touch-action: manipulation;
    }
    .float-sim-btn:hover {
      background: #1e293b;
      transform: translateY(-2px);
      box-shadow: 0 12px 28px rgba(15, 23, 42, 0.32);
    }

    /* Modal Backdrop */
    .modal-backdrop {
      display: none;
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.55);
      z-index: 200;
      align-items: center;
      justify-content: center;
      padding: 16px;
    }
    .modal-backdrop.open { display: flex; }
    .modal-box {
      background: #fff;
      border-radius: 14px;
      width: 100%;
      max-width: 520px;
      max-height: 90vh;
      overflow-y: auto;
      padding: 24px;
      box-shadow: 0 20px 40px rgba(15, 23, 42, 0.25);
    }

    /* Chat Simulator Window */
    .sim-chat-box {
      background: #e5ddd5;
      border-radius: 10px;
      padding: 16px;
      min-height: 280px;
      max-height: 380px;
      overflow-y: auto;
      border: 1px solid var(--border);
      margin-bottom: 12px;
    }
    .sim-bubble {
      background: #fff;
      border-radius: 10px 10px 10px 2px;
      padding: 10px 14px;
      max-width: 90%;
      font-size: 13px;
      margin-bottom: 8px;
      box-shadow: 0 1px 2px rgba(0,0,0,0.08);
      white-space: pre-wrap;
    }
    .sim-user-bubble {
      background: #dcf8c6;
      border-radius: 10px 10px 2px 10px;
      padding: 8px 12px;
      margin-left: auto;
      margin-bottom: 8px;
      width: fit-content;
      max-width: 80%;
      font-size: 12.5px;
      font-weight: 700;
    }
    .sim-kb-btn {
      display: block;
      width: 100%;
      min-height: 44px;
      min-width: 0;
      touch-action: manipulation;
      overflow-wrap: anywhere;
      box-sizing: border-box;
      background: #fff;
      border: 1px solid #cbd5e1;
      border-radius: 6px;
      padding: 7px 10px;
      font-size: 12px;
      font-weight: 700;
      color: #1d4ed8;
      cursor: pointer;
      text-align: center;
      margin-top: 4px;
    }
    .sim-kb-btn:hover { background: #eff6ff; }

    /* Toast */
    #toastWrap {
      position: fixed;
      bottom: 24px;
      left: 24px;
      z-index: 300;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .toast {
      background: #0f172a;
      color: #fff;
      padding: 11px 16px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 600;
      box-shadow: 0 4px 12px rgba(0,0,0,0.18);
    }
    /* Mobile Bottom Navigation Bar (App Style) */
    .bottom-nav {
      display: none;
      position: fixed;
      bottom: 0;
      left: 0;
      right: 0;
      background: #ffffff;
      border-top: 1px solid var(--border);
      height: 60px;
      z-index: 180;
      justify-content: space-around;
      align-items: center;
      padding-bottom: env(safe-area-inset-bottom, 0px);
      box-shadow: 0 -2px 10px rgba(0, 0, 0, 0.05);
    }
    .bnav-btn {
      flex: 1;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      height: 100%;
      background: transparent;
      border: none;
      color: var(--text-muted);
      cursor: pointer;
      gap: 3px;
      padding: 0;
      -webkit-tap-highlight-color: transparent;
    }
    .bnav-btn.active {
      color: var(--primary);
    }
    .bnav-icon {
      font-size: 19px;
      line-height: 1;
    }
    .bnav-label {
      font-size: 11px;
      font-weight: 700;
    }

    /* Pending Upgrade Badges (Desktop Tab & Mobile Bottom Nav) */
    .tab-badge,
    .bnav-badge {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 18px;
      height: 18px;
      padding: 0 5px;
      border-radius: 9px;
      background: #ef4444;
      color: #fff;
      font-size: 11px;
      font-weight: 800;
      line-height: 1;
      box-sizing: border-box;
    }
    .tab-badge {
      margin-left: 6px;
      vertical-align: middle;
    }
    .bnav-btn {
      position: relative;
    }
    .bnav-badge {
      position: absolute;
      top: 4px;
      left: calc(50% + 6px);
      min-width: 16px;
      height: 16px;
      font-size: 10px;
      border: 1.5px solid #fff;
    }

    /* Deep-link Gold Pulse Highlight (3s) */
    @keyframes pulseGold {
      0%   { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0.0); }
      25%  { box-shadow: 0 0 0 4px rgba(245, 158, 11, 0.4); }
      50%  { box-shadow: 0 0 0 8px rgba(245, 158, 11, 0.15); }
      75%  { box-shadow: 0 0 0 4px rgba(245, 158, 11, 0.4); }
      100% { box-shadow: 0 0 0 0 rgba(245, 158, 11, 0.0); }
    }
    .req-card-highlight {
      animation: pulseGold 1s ease-in-out 3;
      border-color: #f59e0b !important;
    }

    /* 7-Bot Traffic Light & Scheduler Countdown Strip */
    .bot-health-strip {
      background: #1e293b;
      color: #e2e8f0;
      padding: 6px 28px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 6px 12px;
      font-size: 12px;
      max-width: 100%;
      box-sizing: border-box;
    }
    .bot-traffic-lights {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
      min-width: 0;
    }
    .bot-light-chip {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      padding: 2px 7px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.08);
      font-weight: 700;
      white-space: nowrap;
    }
    .bot-light-chip.down {
      background: rgba(239, 68, 68, 0.18);
      color: #fecaca;
    }
    .scheduler-timer-wrap {
      font-weight: 700;
      color: #fde68a;
      min-width: 0;
      overflow-wrap: anywhere;
    }

    /* History Center (Dispatch & Audit) */
    .hist-subtabs {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 6px;
      background: var(--surface-sub);
      padding: 4px;
      border-radius: 10px;
      margin-bottom: 14px;
    }
    .hist-subtab-btn {
      min-height: 44px;
      min-width: 0;
      border: none;
      border-radius: 8px;
      background: transparent;
      font-size: 13px;
      font-weight: 700;
      color: var(--text-muted);
      cursor: pointer;
      padding: 6px 8px;
      overflow-wrap: anywhere;
    }
    .hist-subtab-btn.active { background: #fff; color: var(--primary); box-shadow: 0 1px 3px rgba(15, 23, 42, 0.08); }
    .hist-subpane { display: none; }
    .hist-subpane.active { display: block; }
    .hist-filter-bar {
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 220px) auto;
      gap: 8px;
      align-items: center;
      margin-bottom: 12px;
    }
    #subpane-dispatch .hist-filter-bar { grid-template-columns: minmax(0, 1fr) auto; }
    .hist-touch { min-height: 44px; min-width: 44px; }
    .hist-close-btn { min-width: 44px; min-height: 44px; font-size: 16px; flex-shrink: 0; }
    .hist-modal-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
    }
    .hist-table td { overflow-wrap: anywhere; word-break: break-word; }
    .hist-badge {
      display: inline-block;
      font-size: 11px;
      font-weight: 800;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--border-dark);
      background: var(--surface-sub);
      color: #334155;
      white-space: nowrap;
    }
    .hist-badge.ok { background: var(--success-soft); color: #047857; border-color: #a7f3d0; }
    .hist-badge.warn { background: var(--warning-soft); color: #b45309; border-color: #fcd34d; }
    .hist-badge.bad { background: var(--danger-soft); color: #b91c1c; border-color: #fecaca; }
    .hist-badge.info { background: var(--primary-soft); color: #1d4ed8; border-color: #bfdbfe; }
    .hist-diff-line { font-size: 12.5px; line-height: 1.5; overflow-wrap: anywhere; }
    .hist-diff-from { color: #b91c1c; text-decoration: line-through; }
    .hist-diff-to { color: #047857; font-weight: 700; }
    .hist-pager {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-top: 12px;
    }
    .hist-card-list { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; }
    .hist-card {
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      background: #fff;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .hist-card-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 4px;
    }
    .hist-meta { font-size: 11.5px; color: var(--text-muted); }
    #pane-history .hist-subtabs { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    #pane-history .hist-subtab-btn { min-width: 0; min-height: 44px; }
    #subpane-custom-dispatch .hist-filter-bar { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto; }
    .watch-panel {
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 12px;
      margin-bottom: 14px;
      background: var(--surface-sub);
      min-width: 0;
    }
    .watch-panel-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 8px;
    }
    .watch-panel-title { font-size: 14px; font-weight: 800; margin: 0; }
    .watch-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; margin-bottom: 10px; }
    .watch-stat {
      background: #fff;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 6px 8px;
      min-width: 0;
      overflow-wrap: anywhere;
    }
    .watch-stat b { display: block; font-size: 16px; }
    .watch-stat span { font-size: 11px; color: var(--text-muted); }
    .watch-section-label { font-size: 12px; font-weight: 800; color: var(--text-muted); margin: 10px 0 6px; }
    .watch-card-actions { display: flex; justify-content: flex-end; margin-top: 6px; }
    .watch-card-actions .btn { min-height: 44px; min-width: 44px; }
    #subpane-custom-dispatch .chungyak-filter-bar { grid-template-columns: minmax(0, 1fr); }
    .chungyak-panel .hist-card { min-width: 0; overflow-wrap: anywhere; }
    .silver-panel { min-width: 0; overflow-wrap: anywhere; }
    .silver-panel .hist-card { min-width: 0; overflow-wrap: anywhere; }
    #silverRefreshBtn { min-height: 44px; min-width: 44px; }
    .channel-hub-panel { min-width: 0; overflow-wrap: anywhere; }
    .channel-hub-panel .hist-card { min-width: 0; overflow-wrap: anywhere; }
    .channel-hub-panel .btn, #channelHubRefreshBtn { min-height: 44px; min-width: 44px; }
    .channel-hub-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 6px; }
    .channel-hub-preview { white-space: pre-wrap; word-break: break-word; max-width: 100%; overflow-x: hidden; font-size: 13px; background: var(--bg-soft, #f6f7f9); border-radius: 8px; padding: 10px; }
    .chungyak-panel .form-select, #chungyakRefreshBtn { min-height: 44px; }

    /* Mobile Responsive Overrides */
    @media (max-width: 768px) {
      .desktop-only { display: none !important; }
      .mobile-only { display: inline !important; }
      .desktop-only-cell { display: none !important; }
      .mobile-only-flex { display: flex !important; }

      html, body {
        overflow-x: hidden !important;
        max-width: 100vw !important;
        width: 100% !important;
      }

      .header {
        padding: 8px 12px;
        flex-wrap: nowrap;
        gap: 8px;
        max-width: 100vw;
        box-sizing: border-box;
      }
      .header-brand {
        display: flex;
        align-items: center;
        gap: 8px;
        min-width: 0;
        flex: 1 1 auto;
        overflow: hidden;
      }
      .header-logo {
        width: 32px;
        height: 32px;
        font-size: 18px;
        border-radius: 8px;
        flex-shrink: 0;
      }
      .header-title {
        font-size: 14px;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
        min-width: 0;
      }
      .header-sub {
        display: none;
      }
      .header-actions {
        gap: 6px;
        margin-left: auto;
        flex-shrink: 0;
        flex-wrap: nowrap;
        display: flex;
        align-items: center;
      }
      .pill {
        padding: 4px 6px;
        font-size: 11px;
        gap: 4px;
        flex-shrink: 0;
      }
      .pill #topStatusText {
        display: none;
      }
      .header-actions .btn {
        width: 44px;
        height: 44px;
        min-height: 44px;
        min-width: 44px;
        padding: 0;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        font-size: 17px;
        border-radius: 8px;
        flex-shrink: 0;
        touch-action: manipulation;
      }
      .header-actions .btn .btn-text {
        display: none !important;
      }
      #headerMiniHealth {
        min-height: 44px;
        padding: 0 8px;
        font-size: 11.5px;
        white-space: nowrap;
        flex-shrink: 0;
      }
      #headerMiniHealth .hmh-word {
        display: none;
      }

      .bot-health-strip {
        padding: 5px 12px;
        font-size: 11px;
        max-width: 100vw;
      }
      .bot-light-chip {
        padding: 2px 5px;
      }

      /* Hide Desktop Top Tab Bar on Mobile */
      .tab-bar {
        display: none !important;
      }

      /* Show Mobile App Bottom Navigation Bar */
      .bottom-nav {
        display: flex;
      }

      /* Container spacing for bottom nav & safe-area */
      .container {
        margin: 10px auto;
        padding: 0 10px calc(80px + env(safe-area-inset-bottom, 0px));
        max-width: 100vw;
        box-sizing: border-box;
      }

      /* Floating sim button hidden (integrated in bottom nav) */
      .float-sim-btn {
        display: none !important;
      }

      /* Cards on mobile */
      .card {
        padding: 14px;
        border-radius: 12px;
        margin-bottom: 12px;
        max-width: 100%;
        box-sizing: border-box;
      }
      .card-header {
        display: flex;
        flex-direction: column;
        align-items: stretch;
        gap: 10px;
        margin-bottom: 12px;
      }
      .card-header > .btn {
        width: 100%;
        min-height: 44px;
        font-size: 13px;
        justify-content: center;
      }
      .card-title {
        font-size: 15px;
      }
      .card-desc {
        font-size: 12px;
      }

      /* User Filter Bar on Mobile - Segmented Grid (Zero Horizontal Slide) */
      .user-filter-bar {
        flex-direction: column-reverse;
        align-items: stretch;
        gap: 8px;
        margin-bottom: 14px;
        width: 100%;
        box-sizing: border-box;
      }
      .user-search-wrap {
        width: 100%;
      }
      .filter-chips {
        display: grid;
        grid-template-columns: repeat(5, minmax(0, 1fr));
        gap: 4px;
        width: 100%;
        overflow-x: visible;
        padding-bottom: 0;
        box-sizing: border-box;
      }
      .filter-btn {
        white-space: nowrap;
        padding: 7px 2px;
        font-size: 11px;
        text-align: center;
        justify-content: center;
        border-radius: 8px;
        min-width: 0;
        width: 100%;
        box-sizing: border-box;
        font-weight: 700;
      }
      @media (max-width: 350px) {
        .filter-btn {
          font-size: 10px;
          padding: 6px 1px;
        }
      }

      /* User Table -> Mobile Card View Transformation */
      .table-wrap {
        border: none;
        background: transparent;
        border-radius: 0;
        overflow: visible;
      }
      .user-table,
      .user-table thead,
      .user-table tbody,
      .user-table th,
      .user-table td,
      .user-table tr {
        display: block;
      }
      .user-table thead {
        display: none;
      }
      .user-table tr {
        background: #ffffff;
        border: 1px solid var(--border);
        border-radius: 12px;
        margin-bottom: 10px;
        padding: 10px 12px;
        box-shadow: 0 1px 4px rgba(15, 23, 42, 0.04);
      }
      .user-table td {
        padding: 5px 0;
        border: none;
        border-bottom: 1px dashed #f1f5f9;
        display: flex;
        justify-content: space-between;
        align-items: center;
        font-size: 13px;
        flex-wrap: wrap;
        gap: 6px;
      }
      .user-table td::before {
        content: attr(data-label);
        font-weight: 700;
        color: var(--text-muted);
        font-size: 12px;
        flex-shrink: 0;
      }
      .user-table td.user-header-td {
        padding-top: 0;
        padding-bottom: 8px;
        border-bottom: 1px solid #e2e8f0;
        flex-direction: row;
        justify-content: space-between;
        align-items: center;
        width: 100%;
        flex-wrap: nowrap;
      }
      .user-table td.user-header-td::before {
        display: none;
      }
      .user-tier-select-mobile {
        width: auto;
        min-width: 95px;
        font-size: 11.5px;
        font-weight: 700;
        padding: 3px 6px;
        border-radius: 6px;
        border: 1px solid #cbd5e1;
        background-color: #f8fafc;
        color: #1e293b;
      }
      .user-table td.user-subs-cell {
        flex-direction: column;
        align-items: flex-start;
        padding: 6px 0;
      }
      .user-table td.user-subs-cell > div {
        width: 100%;
        margin-top: 2px;
      }
      .user-table td.user-expiry-cell {
        display: inline-flex;
        width: auto;
        border-bottom: none;
        padding: 3px 0;
        font-size: 11.5px;
      }
      .user-table td.user-actions-cell {
        border-bottom: none;
        border-top: 1px solid #f1f5f9;
        padding-top: 6px;
        padding-bottom: 0;
        margin-top: 2px;
        justify-content: space-between;
        align-items: center;
        width: 100%;
      }
      .user-table td.user-actions-cell::before {
        display: none;
      }
      .user-table td.user-actions-cell .btn {
        min-height: 44px;
        min-width: 44px;
        padding: 4px 10px;
        font-size: 11.5px;
      }
      .user-table td.empty-cell {
        display: block !important;
        width: 100% !important;
        border: none !important;
        text-align: center !important;
      }
      .bot-chip {
        padding: 4px 10px;
        font-size: 12.5px;
      }
      .bot-chip-del {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 44px;
        min-height: 44px;
        font-size: 14px;
        margin-left: 5px;
        border-radius: 50%;
        touch-action: manipulation;
        cursor: pointer;
      }

      /* Bot Master-Detail Mobile (1/4 Size Compact Strip) */
      .bot-master-strip {
        display: flex !important;
        flex-wrap: nowrap !important;
        overflow-x: auto;
        -webkit-overflow-scrolling: touch;
        gap: 6px;
        padding-bottom: 4px;
        max-width: 100%;
      }
      .bot-master-tile {
        flex: 0 0 auto;
        width: auto !important;
        min-width: 112px;
        min-height: 44px !important;
        padding: 0 8px !important;
      }
      .bot-inspector-header {
        flex-direction: column !important;
        align-items: stretch !important;
      }
      .bot-inspector-actions {
        display: grid !important;
        grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
        gap: 6px !important;
        width: 100% !important;
      }
      .bot-inspector-actions .btn {
        min-height: 44px !important;
        font-size: 13px !important;
        width: 100% !important;
      }
      .kpi-compact-strip {
        grid-template-columns: 1fr !important;
        gap: 8px !important;
      }

      /* Bot Grid 1-column on mobile */
      .bot-grid {
        grid-template-columns: 1fr;
        gap: 12px;
      }
      .bot-card-actions {
        flex-direction: column;
        gap: 8px;
        align-items: stretch;
      }
      .btn-dispatch-center {
        width: 100%;
        padding: 10px 14px;
        font-size: 13.5px;
        min-height: 44px;
      }
      .bot-card-sub-actions {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 8px;
        width: 100%;
      }
      .bot-card-sub-actions .btn {
        min-height: 44px;
        min-width: 0;
        font-size: 13px;
        overflow-wrap: anywhere;
      }

      /* Bot Grid Mobile */
      .bot-grid {
        grid-template-columns: 1fr !important;
        gap: 12px !important;
      }

      /* Menu Bot Mobile */
      .menu-bot-box {
        flex-direction: column;
        align-items: stretch;
        gap: 12px;
      }
      .menu-bot-btns {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 8px;
        width: 100%;
      }
      .menu-bot-btns .btn {
        min-height: 44px;
        min-width: 0;
        font-size: 12.5px;
        overflow-wrap: anywhere;
      }

      /* Dashboard & Grids on Mobile */
      .kpi-grid {
        grid-template-columns: 1fr !important;
        gap: 10px !important;
        margin-bottom: 12px !important;
      }
      .dash-grid-2col {
        grid-template-columns: 1fr !important;
        gap: 12px !important;
        margin-bottom: 12px !important;
      }

      /* Bottom Sheet Modal on Mobile */
      .modal-backdrop {
        align-items: flex-end;
        padding: 0;
      }
      .modal-box {
        border-radius: 20px 20px 0 0;
        width: 100% !important;
        max-width: 100% !important;
        max-height: 88vh;
        overflow-y: auto;
        animation: slideUpModal 0.22s ease-out;
        padding: 18px 16px calc(24px + env(safe-area-inset-bottom, 0px));
      }
      @keyframes slideUpModal {
        from { transform: translateY(100%); }
        to { transform: translateY(0); }
      }

      /* Form Grids on Mobile */
      .form-grid-2col {
        grid-template-columns: 1fr !important;
        gap: 0 !important;
      }
      .form-grid-bot-meta {
        grid-template-columns: 70px 1fr !important;
        gap: 8px !important;
      }
      .form-grid-bot-meta .form-bot-category {
        grid-column: 1 / -1;
      }
      .dispatch-actions-grid {
        grid-template-columns: 1fr !important;
        gap: 10px !important;
      }
      .dispatch-actions-grid .btn {
        width: 100%;
        padding: 12px 14px !important;
        font-size: 13.5px;
        min-height: 44px;
      }
      .sim-actions-row {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 8px;
      }
      .sim-actions-row button:last-child {
        grid-column: 1 / -1;
      }
      .sim-actions-row .btn {
        min-height: 44px;
        min-width: 0;
        font-size: 13px;
        overflow-wrap: anywhere;
      }
      .sim-chat-box {
        min-height: 200px;
        max-height: 280px;
      }

      /* Form controls iOS Zoom Prevention */
      .form-input, .form-select, .form-textarea {
        font-size: 16px;
      }

      /* Tier Specs on Mobile */
      #tierSpecGrid {
        grid-template-columns: 1fr 1fr !important;
        gap: 8px !important;
      }

      /* History Center -> Mobile Card View (360px zero overflow) */
      .hist-filter-bar,
      #subpane-dispatch .hist-filter-bar,
      #subpane-custom-dispatch .hist-filter-bar {
        grid-template-columns: minmax(0, 1fr);
      }
      #pane-history .hist-subtab-btn { font-size: 12px; padding: 6px 4px; }
      .watch-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .hist-table,
      .hist-table thead,
      .hist-table tbody,
      .hist-table th,
      .hist-table td,
      .hist-table tr {
        display: block;
      }
      .hist-table thead { display: none; }
      .hist-table tr {
        background: #ffffff;
        border: 1px solid var(--border);
        border-radius: 12px;
        margin-bottom: 10px;
        padding: 8px 12px;
      }
      .hist-table td {
        display: grid;
        grid-template-columns: 84px minmax(0, 1fr);
        gap: 8px;
        align-items: center;
        padding: 5px 0;
        border: none;
        border-bottom: 1px dashed #f1f5f9;
        font-size: 13px;
      }
      .hist-table td:last-child { border-bottom: none; }
      .hist-table td::before {
        content: attr(data-label);
        font-weight: 700;
        color: var(--text-muted);
        font-size: 12px;
      }
      .hist-table td.empty-cell {
        display: block !important;
        text-align: center !important;
      }
      .hist-table td.empty-cell::before { display: none; }
      .hist-table .btn { min-height: 44px; }
      .user-table td.user-actions-cell .btn.user-history-btn { min-height: 44px; }
    }

    /* 👥 User 44px Slim 1-Line Accordion Hybrid Redesign */
    .user-accordion-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin-top: 10px;
    }
    .user-accordion-item {
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      transition: border-color 0.2s, box-shadow 0.2s, background-color 0.2s;
    }
    .user-accordion-item:hover {
      border-color: #cbd5e1;
      box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05);
    }
    .user-accordion-item.is-open {
      border-color: #3b82f6;
      box-shadow: 0 4px 14px rgba(59, 130, 246, 0.12);
    }
    .user-row-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 10px 14px;
      min-height: 44px;
      cursor: pointer;
      user-select: none;
      gap: 8px;
      box-sizing: border-box;
      transition: background 0.15s;
    }
    .user-row-header:hover {
      background: #f8fafc;
    }
    .user-row-left {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      flex: 1 1 auto;
    }
    .user-status-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .user-row-name {
      font-weight: 800;
      font-size: 14px;
      color: var(--text);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      min-width: 0;
    }
    .user-row-uname {
      font-size: 12px;
      color: var(--text-muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      flex-shrink: 1;
    }
    .user-source-tag {
      font-size: 10.5px;
      padding: 1px 5px;
      border-radius: 4px;
      font-weight: 700;
      flex-shrink: 0;
    }
    .user-row-right {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }
    .user-accordion-arrow {
      font-size: 11px;
      color: var(--text-muted);
      transition: transform 0.25s cubic-bezier(0.4, 0, 0.2, 1);
      width: 16px;
      text-align: center;
      display: inline-block;
    }
    .user-accordion-item.is-open .user-accordion-arrow {
      transform: rotate(180deg);
      color: #2563eb;
    }
    .user-row-drawer {
      display: none;
      padding: 14px 16px;
      border-top: 1px solid #e2e8f0;
      background: #f8fafc;
      animation: drawerSlide 0.2s ease-out;
    }
    .user-accordion-item.is-open .user-row-drawer {
      display: block;
    }
    @keyframes drawerSlide {
      from { opacity: 0; transform: translateY(-4px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .drawer-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(280px, 100%), 1fr));
      gap: 12px;
      margin-bottom: 12px;
    }
    .drawer-card {
      background: #ffffff;
      border: 1px solid #e2e8f0;
      border-radius: 8px;
      padding: 10px 12px;
      box-sizing: border-box;
    }
    .drawer-card-title {
      font-size: 11.5px;
      font-weight: 700;
      color: var(--text-muted);
      margin-bottom: 6px;
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .drawer-actions {
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
      justify-content: flex-end;
      padding-top: 8px;
      border-top: 1px solid #e2e8f0;
      margin-top: 6px;
    }
    .drawer-actions .btn {
      min-height: 44px;
      padding: 8px 14px;
      font-size: 12px;
      border-radius: 6px;
    }

    /* 🚀 Fullscreen App Splash & Cold-Start Loader */
    .app-splash-loader {
      position: fixed;
      inset: 0;
      z-index: 999999;
      background: radial-gradient(circle at 50% 30%, #1e293b 0%, #0b1120 100%);
      display: flex;
      justify-content: center;
      align-items: center;
      padding: 16px;
      box-sizing: border-box;
      transition: opacity 0.4s ease, visibility 0.4s ease;
      overflow-y: auto;
    }
    .app-splash-loader.fade-out {
      opacity: 0;
      visibility: hidden;
      pointer-events: none;
    }
    .splash-card {
      width: 100%;
      max-width: 380px;
      margin: auto;
      background: rgba(15, 23, 42, 0.78);
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 24px;
      padding: 20px 18px 22px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.6), 0 0 35px rgba(56, 189, 248, 0.18);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      display: flex;
      flex-direction: column;
      align-items: center;
      text-align: center;
      box-sizing: border-box;
      animation: splashCardEnter 0.5s cubic-bezier(0.16, 1, 0.3, 1);
    }
    @keyframes splashCardEnter {
      from { transform: scale(0.92) translateY(12px); opacity: 0; }
      to { transform: scale(1) translateY(0); opacity: 1; }
    }
    .splash-img-wrap {
      position: relative;
      width: 100%;
      max-width: 270px;
      margin-bottom: 14px;
    }
    .splash-img {
      width: 100%;
      height: auto;
      max-height: 310px;
      border-radius: 18px;
      object-fit: cover;
      display: block;
      box-shadow: 0 10px 25px rgba(0, 0, 0, 0.5);
      animation: splashPulse 3.5s ease-in-out infinite;
    }
    @keyframes splashPulse {
      0%, 100% { transform: translateY(0); box-shadow: 0 8px 24px rgba(0, 0, 0, 0.4), 0 0 15px rgba(56, 189, 248, 0.12); }
      50% { transform: translateY(-4px); box-shadow: 0 14px 30px rgba(0, 0, 0, 0.55), 0 0 25px rgba(56, 189, 248, 0.28); }
    }
    .splash-title {
      font-size: 18px;
      font-weight: 800;
      color: #ffffff;
      letter-spacing: -0.3px;
      margin-bottom: 6px;
      text-shadow: 0 2px 10px rgba(0,0,0,0.5);
    }
    .splash-badge-row {
      display: flex;
      gap: 6px;
      justify-content: center;
      margin-bottom: 16px;
      flex-wrap: wrap;
    }
    .splash-pill {
      background: rgba(255, 255, 255, 0.08);
      color: #94a3b8;
      border: 1px solid rgba(255, 255, 255, 0.12);
      font-size: 11px;
      font-weight: 700;
      padding: 3px 9px;
      border-radius: 9999px;
    }
    .splash-spinner-wrap {
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 9px;
      margin-bottom: 10px;
    }
    .splash-spinner {
      width: 16px;
      height: 16px;
      border: 2.5px solid rgba(255, 255, 255, 0.15);
      border-top-color: #38bdf8;
      border-radius: 50%;
      animation: spin 0.75s linear infinite;
    }
    @keyframes spin {
      to { transform: rotate(360deg); }
    }
    .splash-status-text {
      font-size: 13px;
      font-weight: 700;
      color: #e2e8f0;
      letter-spacing: -0.2px;
    }
    .splash-progress-wrap {
      width: 100%;
      margin-top: 4px;
      margin-bottom: 10px;
      animation: fadeIn 0.4s ease;
    }
    .splash-progress-bar {
      width: 100%;
      height: 6px;
      background: rgba(255, 255, 255, 0.1);
      border-radius: 9999px;
      overflow: hidden;
      margin-bottom: 7px;
    }
    .splash-progress-fill {
      width: 15%;
      height: 100%;
      background: linear-gradient(90deg, #38bdf8, #818cf8, #34d399);
      border-radius: 9999px;
      animation: progressIndeterminate 8s ease-out forwards;
    }
    @keyframes progressIndeterminate {
      0% { width: 15%; }
      30% { width: 45%; }
      70% { width: 75%; }
      90% { width: 92%; }
      100% { width: 98%; }
    }
    .splash-sub-text {
      font-size: 11.5px;
      color: #cbd5e1;
      line-height: 1.45;
    }
    .splash-footer {
      font-size: 10.5px;
      color: #64748b;
      margin-top: 8px;
      font-weight: 600;
    }
    @keyframes fadeIn {
      from { opacity: 0; transform: translateY(4px); }
      to { opacity: 1; transform: translateY(0); }
    }

    /* ⏰ 자동 실행 주기 관리 (360px zero-overflow, 44px touch targets) */
    #scheduleManagerCard, #scheduleManagerCard * { box-sizing: border-box; }
    #scheduleManagerCard { margin-top: 16px; max-width: 100%; overflow-wrap: anywhere; }
    .sched-grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }
    @media (min-width: 900px) { .sched-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .sched-task { border: 1px solid var(--border); border-radius: 10px; padding: 14px; min-width: 0; background: #fff; }
    .sched-task.sched-featured { grid-column: 1 / -1; border-color: #93c5fd; background: var(--primary-soft); }
    .sched-task.sched-readonly { background: var(--surface-sub); }
    .sched-task-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 10px; }
    .sched-task-title { font-size: 14.5px; font-weight: 800; min-width: 0; }
    .sched-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin: 8px 0; min-width: 0; }
    .sched-row-label { width: 100%; font-size: 12px; font-weight: 700; color: #334155; }
    .sched-touch { min-height: 44px; min-width: 44px; }
    .sched-chip { min-height: 44px; min-width: 44px; padding: 6px 12px; border-radius: 999px; border: 1px solid var(--border-dark); background: #fff; font-size: 13px; font-weight: 700; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px; max-width: 100%; }
    .sched-chip.active { background: var(--primary); color: #fff; border-color: var(--primary); }
    .sched-time-chip { cursor: default; background: #fff; }
    .sched-time-del { min-height: 44px; min-width: 44px; border: none; background: transparent; color: var(--danger); font-size: 15px; cursor: pointer; margin-right: -10px; }
    .sched-switch { min-height: 44px; min-width: 88px; border-radius: 999px; border: 1px solid var(--border-dark); font-weight: 800; cursor: pointer; padding: 6px 14px; }
    .sched-switch.on { background: var(--success); color: #fff; border-color: var(--success); }
    .sched-switch.off { background: #e2e8f0; color: #475569; }
    .sched-time-input { min-height: 44px; flex: 1 1 120px; min-width: 0; max-width: 180px; }
    .sched-pre { white-space: pre-wrap; word-break: break-all; overflow-x: auto; max-width: 100%; background: #0f172a; color: #e2e8f0; border-radius: 8px; padding: 10px; font-size: 11.5px; margin: 6px 0; }
    .sched-preview { border-top: 1px dashed var(--border-dark); margin-top: 10px; padding-top: 8px; font-size: 12.5px; min-width: 0; }
    .sched-banner { border-radius: 10px; padding: 10px 12px; margin-bottom: 10px; font-size: 13px; font-weight: 600; }
    .sched-banner.ok { background: var(--success-soft); color: #047857; }
    .sched-banner.warn { background: var(--warning-soft); color: #b45309; }
    .sched-banner.err { background: var(--danger-soft); color: #b91c1c; }
    .sched-badge { display: inline-flex; align-items: center; font-size: 11px; font-weight: 800; padding: 3px 8px; border-radius: 999px; background: #e2e8f0; color: #334155; }
    .sched-badge.warn { background: #fef3c7; color: #b45309; }
    .sched-badge.ok { background: #d1fae5; color: #047857; }
    .sched-msg-warn { color: #b45309; }
    .sched-msg-err { color: #b91c1c; font-weight: 700; }

    /* 📡 Delivery monitor KPI cards + Dispatch Studio targeting (360px-safe, 44px touch targets) */
    .dm-card { padding: 12px 14px; min-width: 0; }
    .dm-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; min-width: 0; }
    .dm-title { font-size: 14px; font-weight: 800; min-width: 0; overflow-wrap: anywhere; }
    .dm-kpi-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; min-width: 0; }
    @media (min-width: 720px) { .dm-kpi-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
    .dm-kpi { min-height: 44px; min-width: 0; display: flex; flex-direction: column; align-items: flex-start; gap: 2px; padding: 8px 10px; border-radius: 10px; border: 1px solid var(--border); background: var(--surface-sub, #f8fafc); cursor: pointer; text-align: left; font: inherit; color: inherit; overflow-wrap: anywhere; }
    .dm-kpi.alert { border-color: #fecaca; background: #fef2f2; }
    .dm-kpi-label { font-size: 11.5px; font-weight: 700; color: var(--text-muted); }
    .dm-kpi-val { font-size: 17px; font-weight: 800; }
    .dm-alert-banner { margin-top: 8px; padding: 8px 10px; border-radius: 8px; background: #fef2f2; color: #b91c1c; font-size: 12.5px; font-weight: 700; overflow-wrap: anywhere; }
    .dm-touch { min-height: 44px; min-width: 44px; }
    .dm-filter-row { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-bottom: 10px; min-width: 0; }
    .dm-filter-row select { min-height: 44px; min-width: 0; width: 100%; }
    .dm-feed-label { font-size: 13px; font-weight: 800; margin: 14px 0 8px; }
    .bf-target-box { border: 1px solid var(--border); border-radius: 8px; padding: 10px; margin-bottom: 10px; min-width: 0; }
    .bf-chip-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px; min-width: 0; }
    .bf-chip { min-height: 44px; min-width: 0; display: flex; align-items: center; gap: 6px; padding: 6px 10px; border: 1px solid var(--border-dark, #cbd5e1); border-radius: 10px; font-size: 13px; font-weight: 700; cursor: pointer; background: #fff; overflow-wrap: anywhere; }
    .bf-chip input { width: 18px; height: 18px; flex: 0 0 auto; }
    .bf-target-count { margin-top: 8px; font-size: 12.5px; font-weight: 700; color: #0f172a; overflow-wrap: anywhere; }
    .bf-retry-badge { margin-bottom: 8px; padding: 8px 10px; border-radius: 8px; background: #eff6ff; color: #1d4ed8; font-size: 12.5px; font-weight: 700; overflow-wrap: anywhere; }
    .bf-warn { margin-top: 6px; padding: 8px 10px; border-radius: 8px; background: #fffbeb; color: #b45309; font-size: 12px; font-weight: 700; overflow-wrap: anywhere; }
    .bf-edit-area { width: 100%; min-height: 160px; margin-top: 8px; font-family: ui-monospace, monospace; font-size: 12px; box-sizing: border-box; }
    .bf-progress { height: 10px; border-radius: 999px; background: #e2e8f0; overflow: hidden; margin-top: 8px; }
    .bf-progress-bar { height: 100%; width: 0; background: var(--primary, #2563eb); transition: width 0.3s ease; }
    .bf-progress-text { margin-top: 6px; font-size: 12px; font-weight: 700; color: #334155; overflow-wrap: anywhere; }
    .jd-actions { border: 1px solid var(--border); border-radius: 8px; padding: 10px; margin-bottom: 10px; min-width: 0; }
    .jd-btn-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr)); gap: 8px; margin-top: 8px; min-width: 0; }
    .jd-btn-grid .btn { min-height: 44px; min-width: 0; white-space: normal; }
    .jd-pick { width: 22px; height: 22px; min-width: 22px; margin-right: 6px; vertical-align: middle; }
    .jd-pick-label { display: inline-flex; align-items: center; min-height: 44px; min-width: 44px; cursor: pointer; }

    /* ===== Unified UX overhaul (4-tab IA, ops action queue, pagination, subtabs) ===== */
    .bnav-btn { min-height: 44px; min-width: 0; }
    .ux-touch { min-height: 44px; min-width: 44px; }
    .header-health-chip { min-height: 44px; min-width: 44px; display: inline-flex; align-items: center; gap: 4px; padding: 0 10px; border-radius: 999px; border: 1px solid var(--border); background: #fff; font: inherit; font-size: 12px; font-weight: 800; color: #047857; cursor: pointer; white-space: nowrap; }
    .header-health-chip.is-down { color: #b91c1c; border-color: #fecaca; background: #fef2f2; }
    .header-health-chip.is-unknown { color: var(--text-muted); }
    .ops-queue { display: grid; grid-template-columns: minmax(0, 1fr); gap: 8px; margin-bottom: 12px; min-width: 0; }
    @media (min-width: 720px) { .ops-queue { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
    .ops-queue-card { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 8px; padding: 10px 12px; border-radius: 10px; border: 1px solid #fecaca; background: #fef2f2; min-width: 0; overflow-wrap: anywhere; }
    .ops-queue-card.warn { border-color: #fde68a; background: #fffbeb; }
    .ops-queue-card .ops-queue-title { font-size: 13px; font-weight: 800; }
    .ops-queue-card .ops-queue-sub { font-size: 11.5px; color: var(--text-muted); }
    .ops-queue-card .btn { min-height: 44px; min-width: 44px; white-space: nowrap; }
    .ops-queue-head { grid-column: 1 / -1; display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; min-width: 0; }
    .ops-queue-head-title { font-size: 14px; font-weight: 800; margin-right: auto; white-space: nowrap; }
    .ops-queue-chips { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; }
    .ops-chip { display: inline-flex; align-items: center; gap: 3px; padding: 3px 8px; border-radius: 999px; font-size: 11.5px; font-weight: 800; border: 1px solid #bbf7d0; background: #f0fdf4; color: #047857; white-space: nowrap; }
    .ops-chip.bad { border-color: #fecaca; background: #fef2f2; color: #b91c1c; }
    .ops-chip.unknown { border-color: var(--border); background: #f8fafc; color: var(--text-muted); }
    .ops-queue-head .btn { min-height: 44px; min-width: 44px; white-space: nowrap; }
    .ops-queue-preview { font-size: 12px; font-weight: 700; color: var(--text); margin-top: 2px; overflow-wrap: anywhere; }
    .ops-queue-code { font-size: 10.5px; color: var(--text-muted); font-family: monospace; }
    .bot-vis-filter { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; min-width: 0; }
    .bot-vis-chip { min-height: 44px; min-width: 44px; padding: 0 12px; border-radius: 999px; border: 1px solid var(--border); background: #fff; font: inherit; font-size: 12.5px; font-weight: 800; color: var(--text-muted); cursor: pointer; white-space: nowrap; }
    .bot-vis-chip.active { color: var(--primary); border-color: var(--primary); background: var(--primary-soft, #eff6ff); }
    .bot-preview-details { margin-top: 10px; min-width: 0; }
    .bot-preview-details > summary { min-height: 44px; display: flex; align-items: center; cursor: pointer; font-size: 13.5px; font-weight: 800; color: var(--text); user-select: none; overflow-wrap: anywhere; }
    #botInlinePreviewBox { max-height: 200px; }
    .sched-toggle-bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 8px; margin-bottom: 10px; min-width: 0; }
    .sched-toggle-bar .btn { min-height: 44px; white-space: nowrap; }
    .sched-toggle-note { font-size: 12px; color: var(--text-muted); font-weight: 700; min-width: 0; overflow-wrap: anywhere; }
    .sched-summary-row.sched-selected, .sched-summary-card.sched-selected { background: var(--primary-soft, #eff6ff); outline: 2px solid rgba(37, 99, 235, 0.35); }
    @media (max-width: 768px) {
      .bot-inspector-actions .btn { white-space: normal; overflow-wrap: anywhere; line-height: 1.25; }
      .bot-vis-chip { flex: 1 1 0; padding: 0 8px; }
    }
    .ops-queue-clear { grid-column: 1 / -1; min-height: 44px; display: flex; align-items: center; padding: 8px 12px; border-radius: 10px; border: 1px solid #bbf7d0; background: #f0fdf4; color: #047857; font-size: 13px; font-weight: 800; overflow-wrap: anywhere; }
    .user-status-select { min-height: 44px; min-width: 0; max-width: 100%; }
    .user-pagination-bar { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center; gap: 8px; margin-top: 10px; min-width: 0; }
    .user-pagination-bar .btn { min-height: 44px; min-width: 44px; }
    .user-page-info { text-align: center; font-size: 12.5px; font-weight: 700; color: var(--text-muted); overflow-wrap: anywhere; min-width: 0; }
    .ctx-empty-wrap { margin-top: 8px; min-width: 0; }
    .ctx-empty-wrap > summary { min-height: 44px; display: flex; align-items: center; cursor: pointer; font-size: 12.5px; font-weight: 700; color: var(--text-muted); user-select: none; }
    .bot-subtabs { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)) auto; gap: 6px; margin-bottom: 12px; min-width: 0; }
    .bot-subtab-btn { min-height: 44px; min-width: 0; padding: 6px 8px; border-radius: 10px; border: 1px solid var(--border); background: #fff; font: inherit; font-size: 12.5px; font-weight: 800; color: var(--text-muted); cursor: pointer; overflow-wrap: anywhere; }
    .bot-subtab-btn.active { color: var(--primary); border-color: var(--primary); background: var(--primary-soft, #eff6ff); }
    .bot-sim-btn { min-height: 44px; min-width: 44px; }
    .bot-subpane { min-width: 0; }
    @media (max-width: 520px) { .bot-subtabs { grid-template-columns: repeat(3, minmax(0, 1fr)); } .bot-sim-btn { grid-column: 1 / -1; } }
    .sched-summary { margin-bottom: 12px; min-width: 0; }
    .sched-summary-table { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 12.5px; }
    .sched-summary-table th, .sched-summary-table td { padding: 6px 6px; border-bottom: 1px solid var(--border); text-align: left; overflow-wrap: anywhere; vertical-align: middle; }
    .sched-summary-row { cursor: pointer; min-height: 44px; }
    .sched-summary-row td:first-child { font-weight: 800; }
    .sched-summary-row:hover { background: var(--surface-sub, #f8fafc); }
    .sched-summary-cards { display: none; grid-template-columns: minmax(0, 1fr); gap: 6px; }
    .sched-summary-card { min-height: 44px; width: 100%; display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 8px; align-items: center; padding: 8px 10px; border: 1px solid var(--border); border-radius: 10px; background: #fff; font: inherit; text-align: left; cursor: pointer; overflow-wrap: anywhere; }
    .sched-task.sched-focus { box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.35); }
    @media (max-width: 640px) { .sched-summary-table { display: none; } .sched-summary-cards { display: grid; } }
    .cd-domain-seg { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; margin-bottom: 12px; min-width: 0; }
    .cd-domain-btn { min-height: 44px; min-width: 0; border-radius: 10px; border: 1px solid var(--border); background: #fff; font: inherit; font-size: 13px; font-weight: 800; color: var(--text-muted); cursor: pointer; overflow-wrap: anywhere; }
    .cd-domain-btn.active { color: var(--primary); border-color: var(--primary); background: var(--primary-soft, #eff6ff); }

    /* 🔒 Admin Entry Login Gate (server-injected body state → zero FOUC) */
    .login-gate { display: none; }
    body[data-auth-required="true"][data-authenticated="false"] #adminLoginGate {
      display: flex; position: fixed; inset: 0; z-index: 1000000;
      background: radial-gradient(circle at 50% 30%, #1e293b 0%, #020617 100%);
      align-items: center; justify-content: center; padding: 16px; box-sizing: border-box; overflow-y: auto;
    }
    body[data-auth-required="true"][data-authenticated="false"] .header,
    body[data-auth-required="true"][data-authenticated="false"] .tab-bar,
    body[data-auth-required="true"][data-authenticated="false"] .bottom-nav,
    body[data-auth-required="true"][data-authenticated="false"] #botHealthStrip,
    body[data-auth-required="true"][data-authenticated="false"] main.container,
    body[data-auth-required="true"][data-authenticated="false"] #appSplashLoader { display: none !important; }
    .login-gate-card {
      width: 100%; max-width: 400px; padding: 24px; box-sizing: border-box; min-width: 0;
      background: #0f172a; border: 1px solid #334155; border-radius: 16px;
      box-shadow: 0 20px 50px rgba(0,0,0,0.6); color: #f8fafc;
    }
    .login-gate-title { font-size: 18px; font-weight: 800; margin-bottom: 6px; }
    .login-gate-sub { font-size: 12.5px; color: #94a3b8; line-height: 1.5; margin-bottom: 16px; overflow-wrap: anywhere; }
    .login-gate-card .form-input { width: 100%; box-sizing: border-box; font-size: 16px; margin-bottom: 10px; }
    .login-gate-remember { display: flex; align-items: center; gap: 8px; min-height: 44px; font-size: 13px; color: #cbd5e1; cursor: pointer; margin-bottom: 10px; }
    .login-gate-remember input { width: 20px; height: 20px; margin: 0; }
    .login-gate-error { color: var(--danger); font-size: 12.5px; min-height: 18px; margin-top: 10px; overflow-wrap: anywhere; }
  </style>
</head>
<body>

  <!-- 🔒 Admin Entry Login Gate (visible only when auth required && not authenticated) -->
  <div id="adminLoginGate" class="login-gate" role="dialog" aria-modal="true" aria-labelledby="loginGateTitle">
    <form id="adminLoginForm" class="login-gate-card" autocomplete="on" novalidate>
      <div id="loginGateTitle" class="login-gate-title">🔒 관리자 로그인</div>
      <div class="login-gate-sub">관리자 비밀번호를 입력해 주세요. 로그인 시 90일간 유지됩니다.</div>
      <input type="text" name="username" value="admin" autocomplete="username" style="display:none;" aria-hidden="true" tabindex="-1" />
      <input type="password" id="loginPasswordInput" name="password" class="form-input" autocomplete="current-password" placeholder="관리자 비밀번호 입력" style="min-height:44px;" required />
      <label class="login-gate-remember" style="min-height:44px;"><input type="checkbox" id="loginRememberCheck" checked /> 로그인 상태 유지 (90일)</label>
      <button type="submit" id="loginSubmitBtn" class="btn btn-primary" style="width:100%; min-height:44px; justify-content:center;">로그인</button>
      <div id="loginErrorMsg" class="login-gate-error" role="alert" aria-live="polite"></div>
    </form>
  </div>

  <!-- 🚀 Fullscreen App Splash & Cold-Start Loader -->
  <div id="appSplashLoader" class="app-splash-loader">
    <div class="splash-card">
      <div class="splash-img-wrap">
        <img src="/static/splash.jpg" alt="Multi-Bot Intelligence Platform" class="splash-img" data-fallback-src="/reports/assets/splash.jpg" />
      </div>
      <div class="splash-title">Multi-Bot Intelligence</div>
      <div class="splash-badge-row">
        <span class="splash-pill">📈 시황</span>
        <span class="splash-pill">✈️ 여행</span>
        <span class="splash-pill">🎓 입시</span>
        <span class="splash-pill">👵 실버</span>
        <span class="splash-pill">👶 키즈</span>
        <span class="splash-pill">🏄 여가</span>
      </div>
      
      <div class="splash-spinner-wrap">
        <div class="splash-spinner"></div>
        <span id="splashStatusText" class="splash-status-text">⚡ 플랫폼 데이터를 불러오는 중...</span>
      </div>

      <!-- 스마트 콜드스타트 프로그레스바 (서버 지연 시 자동 활성화) -->
      <div id="splashProgressWrap" class="splash-progress-wrap" style="display:none;">
        <div class="splash-progress-bar">
          <div id="splashProgressFill" class="splash-progress-fill"></div>
        </div>
        <div class="splash-sub-text">⚡ 플랫폼 데이터 응답 대기 중입니다<br><span style="color:#94a3b8; font-size:10.5px;">(초기 연결 시 잠시만 기다려주세요)</span></div>
      </div>

      <div class="splash-footer">Daily Market Brief &amp; Multi-Bot Platform v2.0</div>
    </div>
  </div>

  <!-- 🔑 Admin API Token Modal -->
  <div id="adminTokenModal" style="display:none; position:fixed; inset:0; z-index:1000050; background:rgba(2,6,23,0.78); backdrop-filter:blur(6px); align-items:center; justify-content:center; padding:16px;">
    <div style="background:#0f172a; border:1px solid #334155; border-radius:14px; width:100%; max-width:410px; padding:20px; box-shadow:0 20px 50px rgba(0,0,0,0.65);">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
        <div style="font-size:15px; font-weight:800; color:#f8fafc;">🔑 관리자 인증키 (X-Admin-Token) 설정</div>
        <button type="button" class="btn btn-xs btn-ghost btn-icon" data-ui-action="token-close" aria-label="닫기">✕</button>
      </div>
      <div id="adminTokenModalSub" style="font-size:12px; color:#94a3b8; line-height:1.5; margin-bottom:12px;">
        보호된 관리자 기능(일괄 승인, 개별 발송, 실명 동기화, 감사 이력 조회 등)을 실행하려면 서버의 <code>ADMIN_API_TOKEN</code>을 입력하세요. 브라우저 <code>localStorage</code>에 안전하게 보관됩니다.
      </div>
      <input type="password" id="adminTokenInput" class="input" placeholder="관리자 인증키 입력..." style="width:100%; margin-bottom:12px; font-family:monospace;" data-ui-enter="token-save" />
      <div style="display:flex; justify-content:space-between; gap:8px;">
        <button type="button" class="btn btn-xs btn-danger" data-ui-action="token-clear">저장된 키 삭제</button>
        <div style="display:flex; gap:6px;">
          <button type="button" class="btn btn-xs btn-ghost" data-ui-action="token-close">취소</button>
          <button type="button" class="btn btn-xs btn-primary" data-ui-action="token-save">💾 저장 및 적용</button>
        </div>
      </div>
    </div>
  </div>

  <!-- Top Minimal Header -->
  <header class="header">
    <div class="header-brand">
      <div class="header-logo">🤖</div>
      <div style="min-width:0; overflow:hidden;">
        <div class="header-title">
          <span class="desktop-only">텔레그램 구독 서비스 통합 관리자</span>
          <span class="mobile-only">구독 서비스 관리자</span>
        </div>
        <div class="header-sub">Daily Market Brief &amp; Multi-Bot Tier Platform v2.0</div>
      </div>
    </div>
    <div class="header-actions">
      <button type="button" id="headerMiniHealth" class="header-health-chip is-unknown" data-health-action="toggle" aria-controls="botHealthStrip" aria-expanded="false" title="서비스 가동 상태 보기">⚪ 확인 중</button>
      <button class="btn btn-sm btn-ghost" id="btnAdminToken" style="display:none;" aria-hidden="true" data-ui-action="token-open" title="관리자 API 인증키 설정" aria-label="관리자 API 인증키 설정">
        <span>🔑</span> <span class="btn-text" id="adminTokenBtnLabel">인증키</span>
      </button>
      <button type="button" class="btn btn-sm btn-dark" data-ui-action="sync-all-bots" title="텔레그램 서버 대화 즉시 수신" aria-label="텔레그램 서버 대화 즉시 수신">
        <span>📥</span> <span class="btn-text">대화 수신</span>
      </button>
      <button type="button" class="btn btn-sm btn-primary" data-ui-action="refresh-tab" title="관리자 화면 새로고침" aria-label="관리자 화면 새로고침">
        <span>🔄</span> <span class="btn-text">새로고침</span>
      </button>
      <button type="button" id="btnAdminLogout" class="btn btn-sm btn-ghost" style="display:none; min-height:44px;" data-auth-action="logout" title="관리자 로그아웃" aria-label="관리자 로그아웃"><span>🔓</span> <span class="btn-text">로그아웃</span></button>
    </div>
  </header>

  <!-- 7-Bot Traffic Lights (Visually Hidden for Open Screen) -->
  <div id="botHealthStrip" class="bot-health-strip" style="display:none;" aria-hidden="true">
    <div id="botTrafficLights" class="bot-traffic-lights"></div>
    <div id="schedulerTimer" style="display:none;" aria-hidden="true"></div>
  </div>

  <!-- 4 Core Tabs (운영 · 회원 · 서비스·발송 · 이력·감사) -->
  <nav class="tab-bar" aria-label="관리자 메인 탭">
    <button type="button" class="tab-btn active" data-tab="dashboard">📊 운영</button>
    <button type="button" class="tab-btn" data-tab="users">
      👥 회원<span id="userPendingBadge" class="tab-badge" style="display:none;"></span>
    </button>
    <button type="button" class="tab-btn" data-tab="bots">🤖 서비스·발송</button>
    <button type="button" class="tab-btn" data-tab="history">📜 이력·감사</button>
  </nav>

  <!-- Mobile Bottom Navigation Bar (4 buttons, 44px touch targets) -->
  <nav class="bottom-nav" aria-label="모바일 메인 탭">
    <button type="button" class="bnav-btn active" data-bnav="dashboard">
      <span class="bnav-icon">📊</span>
      <span class="bnav-label">운영</span>
    </button>
    <button type="button" class="bnav-btn" data-bnav="users">
      <span class="bnav-icon">👥</span>
      <span class="bnav-label">회원</span>
      <span id="bnavPendingBadge" class="bnav-badge" style="display:none;"></span>
    </button>
    <button type="button" class="bnav-btn" data-bnav="bots">
      <span class="bnav-icon">🤖</span>
      <span class="bnav-label">서비스·발송</span>
    </button>
    <button type="button" class="bnav-btn" data-bnav="history">
      <span class="bnav-icon">📜</span>
      <span class="bnav-label">이력·감사</span>
    </button>
  </nav>

  <main class="container">

    <!-- =================================================================== -->
    <!-- TAB 1: USERS & TIER MANAGEMENT (DEFAULT FIRST TAB)                  -->
    <!-- =================================================================== -->
    <section id="pane-users" class="tab-pane">
      <!-- User Subtabs Switcher (44px Touch Target) -->
      <div class="user-subtabs">
        <button class="user-subtab-btn active" data-user-subtab="users" data-ui-action="user-subtab" type="button" aria-selected="true" aria-controls="userSubPaneUsers">
          <span>👤 유저 현황</span>
        </button>
        <button class="user-subtab-btn" data-user-subtab="upgrades" data-ui-action="user-subtab" type="button" aria-selected="false" aria-controls="userSubPaneUpgrades">
          <span>⭐ 등업 관리</span>
          <span id="userSubTabUpgradeBadge" class="tab-badge" style="display:none;"></span>
        </button>
      </div>

      <!-- Subpane 1: User Status & Directory -->
      <div id="userSubPaneUsers" class="user-subpane">
        <div class="card">
          <div class="card-header" style="margin-bottom:12px;">
            <div>
              <h2 class="card-title">👥 회원 등급 및 구독 현황</h2>
              <span style="display:none;" aria-hidden="true">유저 실명 (별칭) / ID</span>
            </div>
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              <button type="button" class="btn btn-primary" data-ui-action="new-user">➕ 신규 유저 등록</button>
            </div>
          </div>

          <!-- Search & Filter Bar -->
          <div class="user-filter-bar">
            <div class="filter-chips">
              <button class="filter-btn active" data-tier="" data-ui-action="filter-tier" type="button">전체<span class="desktop-only"> 보기</span></button>
              <button class="filter-btn" data-tier="WHITE" data-ui-action="filter-tier" type="button">⚪ 화이트<span class="desktop-only"> (1슬롯)</span></button>
              <button class="filter-btn" data-tier="GREEN" data-ui-action="filter-tier" type="button">🟢 그린<span class="desktop-only"> (3슬롯)</span></button>
              <button class="filter-btn" data-tier="RED" data-ui-action="filter-tier" type="button">🔴 레드<span class="desktop-only"> (5슬롯)</span></button>
              <button class="filter-btn" data-tier="BLACK" data-ui-action="filter-tier" type="button">⚫ 블랙<span class="desktop-only"> (무제한)</span></button>
            </div>
            <div class="user-search-wrap">
              <input type="text" id="userSearch" class="form-input" placeholder="🔍 이름, ID, 메모 검색..." data-ui-input="search-users" />
            </div>
            <select id="userStatusFilter" class="form-select user-status-select" aria-label="회원 상태 필터">
              <option value="">전체</option>
              <option value="ACTIVE">🟢 정상 (ACTIVE)</option>
              <option value="BLOCKED">🚫 차단 (BLOCKED)</option>
            </select>
          </div>

          <!-- Accordion User List (44px Slim 1-Line Header + Drawer) -->
          <div id="userAccordionContainer" class="user-accordion-list">
            <div style="text-align:center; padding:32px; color:var(--text-muted);">회원 목록을 불러오는 중...</div>
          </div>
          <div id="userPaginationBar" class="user-pagination-bar" aria-label="회원 목록 페이지">
            <button type="button" class="btn btn-sm" data-user-page="prev" disabled>◀ 이전</button>
            <span id="userPageInfo" class="user-page-info">-</span>
            <button type="button" class="btn btn-sm" data-user-page="next" disabled>다음 ▶</button>
          </div>
        </div>
      </div>

      <!-- Subpane 2: Dedicated Upgrade Requests Management -->
      <div id="userSubPaneUpgrades" class="user-subpane" style="display:none;">
        <div class="card">
          <div class="card-header" style="margin-bottom:12px;">
            <div>
              <h2 class="card-title">⭐ 회원 등급 업그레이드 심사 관리</h2>
              <p class="card-desc" style="font-size:12.5px; color:var(--text-muted); margin:4px 0 0 0;">구독에서 접수된 회원의 등급 상향 신청을 심사하여 승인 또는 반려합니다.</p>
            </div>
          </div>

          <!-- 🔔 등급 업그레이드 신청 대기 큐 섹션 -->
          <div id="upgradeRequestsSection"></div>
        </div>
      </div>
    </section>

    <!-- =================================================================== -->
    <!-- TAB 2: BOTS & DIRECT BROADCAST HUB                                  -->
    <!-- =================================================================== -->
    <section id="pane-bots" class="tab-pane">
      <!-- Bot Subtabs (44px): 서비스 현황 & 발송 | 자동 실행 주기 | 콘텐츠 카탈로그 + 시뮬레이터 -->
      <div class="bot-subtabs" role="tablist" aria-label="서비스·발송 하위 메뉴">
        <button type="button" class="bot-subtab-btn active" data-bot-subtab="status" aria-selected="true">📡 서비스 현황 &amp; 발송</button>
        <button type="button" class="bot-subtab-btn" data-bot-subtab="schedules" aria-selected="false">⏰ 자동 실행 주기</button>
        <button type="button" class="bot-subtab-btn" data-bot-subtab="kids" aria-selected="false">👶 콘텐츠 카탈로그</button>
        <button type="button" class="btn btn-sm bot-sim-btn" data-bot-action="open-sim">🧪 시뮬레이터</button>
      </div>

      <div id="botSubPaneStatus" class="bot-subpane" data-bot-subpane="status">
      <!-- 📡 7대 서비스 실시간 통합 상황판 (Master Status Strip) -->
      <div class="card" style="margin-bottom:16px;">
        <div class="card-header" style="margin-bottom:0; padding-bottom:6px;">
          <div>
            <h2 class="card-title">📡 7대 서비스 실시간 통합 상황판 &amp; 원클릭 즉시 발송 센터</h2>
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-ui-action="new-bot">➕ 새 정보 서비스 추가</button>
        </div>
        <div class="bot-vis-filter" role="group" aria-label="서비스 공개 상태 필터">
          <button type="button" class="bot-vis-chip active" data-bot-vis-filter="ALL" aria-pressed="true">전체</button>
          <button type="button" class="bot-vis-chip" data-bot-vis-filter="PUBLIC" aria-pressed="false">🟢 공개</button>
          <button type="button" class="bot-vis-chip" data-bot-vis-filter="WIP" aria-pressed="false">🚧 준비중</button>
        </div>
        <div id="botMasterStrip" class="bot-master-strip">
          <div style="grid-column: 1 / -1; text-align:center; padding:20px; color:var(--text-muted);">서비스 상태를 불러오는 중...</div>
        </div>
      </div>

      <!-- 🔍 선택 서비스 전용 상세 제어 센터 (Detail Inspector) -->
      <div id="botDetailInspector" class="bot-detail-inspector">
        <div style="text-align:center; padding:32px; color:var(--text-muted);">서비스를 선택해주세요.</div>
      </div>
      </div>

      <!-- ⏰ 자동 실행 주기 관리 (ADMIN-MANAGED crontab, 저장 시 즉시 실행·발송 없음) -->
      <div id="botSubPaneSchedules" class="bot-subpane" data-bot-subpane="schedules" style="display:none;">
      <div id="scheduleManagerCard" class="card">
        <div class="card-header">
          <div style="min-width:0;">
            <h2 class="card-title">⏰ 자동 실행 주기 관리</h2>
            <p class="card-desc">OS cron 자동 실행 시각을 관리합니다. 저장해도 작업이 즉시 실행·발송되지 않습니다.</p>
          </div>
          <button type="button" class="btn sched-touch" data-ui-action="load-schedules">🔄 새로고침</button>
        </div>
        <div id="schedStatusBanner"></div>
        <div id="schedSummary" class="sched-summary"></div>
        <div id="schedTaskList" class="sched-grid">
          <div style="grid-column: 1 / -1; text-align:center; padding:16px; color:var(--text-muted);">실행 주기를 불러오는 중...</div>
        </div>
      </div>
      </div>

      <!-- 👶 Kids Compass 콘텐츠 카탈로그 (bot sub-pane; id kept for legacy lookups) -->
      <div id="pane-kids" class="bot-subpane" data-bot-subpane="kids" style="display:none;">
        <div class="card">
          <div class="card-header" style="margin-bottom:12px;">
            <div>
              <h2 class="card-title">👶 Kids Compass 콘텐츠 카탈로그</h2>
              <p class="card-desc">놀이·발달·먹거리 가이드를 조회하고 검증된 JSON만 임포트합니다.</p>
            </div>
            <button class="btn btn-primary hist-touch" type="button" data-ui-action="kids-catalog-load">🔃 목록 새로고침</button>
          </div>
          <div class="hist-filter-bar" style="grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;">
            <select id="kidsCatalogDomain" class="form-select hist-touch" aria-label="카탈로그 영역">
              <option value="">전체 영역</option>
              <option value="PLAY">놀이</option>
              <option value="DEV_GUIDE">발달 가이드</option>
              <option value="FOOD">먹거리</option>
            </select>
            <input id="kidsCatalogStage" class="form-input" placeholder="stage_code 필터" maxlength="64" />
            <button class="btn hist-touch" type="button" data-ui-action="kids-catalog-load">🔍 조회</button>
          </div>
          <div id="kidsCatalogList" class="hist-card-list">
            <div class="hist-meta">카탈로그를 불러오는 중...</div>
          </div>
        </div>
        <div class="card">
          <div class="card-header" style="margin-bottom:10px;">
            <div>
              <h3 class="card-title">⬆️ JSON 카탈로그 임포트</h3>
              <p class="card-desc">최대 512KB · 서버가 content_id·HTML 유사 마크업·세부 필드를 검증합니다.</p>
            </div>
          </div>
          <textarea id="kidsCatalogImportJson" class="form-textarea" rows="10" spellcheck="false" placeholder='{"items":[{"content_id":"custom_play","domain":"PLAY","stage_code":"M0_11","title":"제목","summary":"요약","detail":{}}]}'></textarea>
          <div style="display:flex; justify-content:flex-end; gap:8px; flex-wrap:wrap; margin-top:10px;">
            <button class="btn hist-touch" type="button" data-ui-action="kids-catalog-clear">지우기</button>
            <button class="btn btn-primary hist-touch" type="button" data-ui-action="kids-catalog-import">✅ 검증 후 임포트</button>
          </div>
          <div id="kidsCatalogImportStatus" class="hist-meta" style="margin-top:8px;"></div>
        </div>
        <div class="card">
          <div class="card-header" style="margin-bottom:10px;">
            <div>
              <h3 class="card-title">📡 OpenAPI 수집 실행 이력</h3>
              <p class="card-desc">키즈 공공기관 데이터 수집 결과와 오류를 최근 실행순으로 확인합니다.</p>
            </div>
            <button class="btn btn-primary hist-touch" type="button" data-kids-action="load-collect-runs">🔃 이력 새로고침</button>
          </div>
          <div id="kidsCollectRunsList" class="hist-card-list">
            <div class="hist-meta">수집 이력을 불러오는 중...</div>
          </div>
        </div>
      </div>
    </section>

    <!-- =================================================================== -->
    <!-- TAB 3: CLEAN DASHBOARD & OPERATIONS                                 -->
    <!-- =================================================================== -->
    <section id="pane-dashboard" class="tab-pane active">
      <!-- 🚦 운영 점검: 처리 필요한 운영 이슈 (발송 실패 · 등업 대기 · 스케줄 이상) -->
      <div class="card" style="margin-bottom:12px; padding:12px 14px;">
        <div id="opsActionQueue" class="ops-queue" aria-live="polite">
          <div class="ops-queue-head">
            <span class="ops-queue-head-title">🚦 운영 점검</span>
            <button type="button" class="btn btn-sm ux-touch" data-ops-action="refresh" aria-label="운영 점검 다시 실행">🔄 다시 점검</button>
          </div>
          <div class="hist-meta" style="grid-column:1 / -1;">확인 중...</div>
        </div>
      </div>

      <!-- 24h Delivery Monitoring KPI & Alert Card -->
      <div class="card dm-card" style="margin-bottom:12px;">
        <div class="dm-head">
          <span class="dm-title">📡 24h 발송 모니터링</span>
          <button type="button" class="btn btn-sm dm-touch" data-dm-action="refresh" data-dm-host="dashboard">🔃</button>
        </div>
        <div id="dmKpiDashboard" class="dm-kpi-grid"><div class="hist-meta">불러오는 중...</div></div>
        <div id="dmAlertDashboard"></div>
      </div>

      <!-- 1-Row 3-Stat Compact KPI Card -->
      <div class="card" style="margin-bottom:12px; padding:12px 18px;">
        <div class="kpi-compact-strip">
          <div class="kpi-compact-item">
            <span class="kpi-compact-label">👥 전체 회원 수</span>
            <span class="kpi-compact-val" id="kpiUsers">0명</span>
            <span id="kpiUsersSub" style="display:none;" aria-hidden="true"></span>
          </div>
          <div class="kpi-compact-item">
            <span class="kpi-compact-label">⚡ 총 활성 구독 연결</span>
            <span class="kpi-compact-val" id="kpiSubs">0건</span>
          </div>
          <div class="kpi-compact-item">
            <span class="kpi-compact-label">🤖 운영 중 정보 서비스</span>
            <span class="kpi-compact-val" id="kpiBots">0개</span>
            <span id="kpiBotsSub" style="display:none;" aria-hidden="true"></span>
          </div>
        </div>
      </div>

      <!-- Tier Distribution Bar & Bot Popularity -->
      <div class="dash-grid-2col">
        <div class="card" style="margin-bottom:0;">
          <h3 class="card-title" style="margin-bottom:12px;">👑 회원 등급별 현황</h3>
          <div id="tierDistList"></div>
        </div>
        <div class="card" style="margin-bottom:0;">
          <h3 class="card-title" style="margin-bottom:12px;">📡 서비스별 구독자 순위</h3>
          <div id="botRankList"></div>
        </div>
      </div>

      <!-- Recent Audit Activity Log -->
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">⚡ 최근 구독 및 등급 변경 이력</h3>
          <span style="font-size:12px; color:var(--text-muted);">최근 15건</span>
        </div>
        <div id="auditLogList" style="max-height:280px; overflow-y:auto;"></div>
      </div>

      <!-- SilverCare (sidecar silver_care.sqlite3, read-only aggregate · no chat ids) -->
      <div class="card silver-panel" id="silverOverviewCard">
        <div class="watch-panel-head">
          <h3 class="card-title">👵 실버케어 현황 (보조금24 · 스마트 알림)</h3>
          <button class="btn btn-sm hist-touch" id="silverRefreshBtn" type="button">🔃 새로고침</button>
        </div>
        <div class="watch-stats" id="silverStats"></div>
        <div class="watch-section-label">📥 보조금24 최근 동기화 · 알림 이벤트</div>
        <div id="silverSyncInfo" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
        <div class="watch-section-label">🆕 최근 보조금24 공고</div>
        <div id="silverGov24List" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
        <div class="watch-section-label">📨 최근 발송 원장 (주간 weekly: · 스마트 smart:)</div>
        <div id="silverDispatchList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
      </div>

      <!-- Group A 1:N Channel Hub (sidecar channel_hub.sqlite3 · read-only except pause/resume · never sends) -->
      <div class="card channel-hub-panel" id="channelHubCard">
        <div class="watch-panel-head">
          <h3 class="card-title">📢 1:N 채널 허브 (Group A)</h3>
          <button class="btn btn-sm hist-touch" id="channelHubRefreshBtn" type="button">🔃 새로고침</button>
        </div>
        <div class="watch-section-label">📡 채널 상태 · 오늘 발송 한도 · 조용한 시간</div>
        <div id="channelHubChannels" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
        <div class="watch-section-label">🧾 최근 아이템 (미리보기는 발송하지 않습니다)</div>
        <div id="channelHubItems" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
        <div id="channelHubPreview" class="hist-card-list"></div>
        <div class="watch-section-label">📨 최근 발송 원장</div>
        <div id="channelHubDeliveries" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
        <div class="watch-section-label">❤️ 반응 · 🔗 유입 퍼널</div>
        <div id="channelHubEngagement" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
      </div>

      <!-- Collapsible Advanced Settings -->
      <details class="card">
        <summary style="font-size:14px; font-weight:800; cursor:pointer; user-select:none;">
          ⚙️ 고급 시스템 설정 (긴급 알림 임계치)
        </summary>
        <div style="margin-top:16px;">
          <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
            <div style="font-size:13px; font-weight:700;">자산군별 급변동 긴급 알림 임계치</div>
            <button type="button" class="btn btn-sm btn-primary" data-ui-action="save-thresholds">임계치 저장</button>
          </div>
          <div id="thresholdEditor" style="display:grid; grid-template-columns:repeat(auto-fit, minmax(200px, 1fr)); gap:10px; margin-bottom:16px;"></div>
        </div>
      </details>
    </section>

    <!-- =================================================================== -->
    <!-- TAB 4: HISTORY CENTER (DISPATCH & PLATFORM AUDIT)                   -->
    <!-- =================================================================== -->
    <section id="pane-history" class="tab-pane">
      <div class="card">
        <div class="card-header" style="margin-bottom:10px;">
          <div>
            <h2 class="card-title">📜 이력·감사 (발송 및 플랫폼 감사)</h2>
          </div>
        </div>

        <!-- Legacy KPI hosts kept hidden (24h KPI lives on 📊 운영 tab; no visual duplication) -->
        <div id="dmHistoryLegacyHost" style="display:none;" aria-hidden="true">
          <div id="dmKpiHistory" class="dm-kpi-grid"></div>
          <div id="dmAlertHistory"></div>
        </div>

        <div class="hist-subtabs">
          <button class="hist-subtab-btn active" data-subpane="dispatch" data-ui-action="history-subpane" type="button">📨 서비스 발송 이력</button>
          <button class="hist-subtab-btn" data-subpane="audit" data-ui-action="history-subpane" type="button">👥 플랫폼 감사 이력</button>
          <button class="hist-subtab-btn" data-subpane="custom-dispatch" data-ui-action="history-subpane" type="button">🎯 맞춤 발송 이력</button>
        </div>

        <!-- Sub-pane: Dispatch History -->
        <div id="subpane-dispatch" class="hist-subpane active">
          <div class="hist-filter-bar">
            <span style="font-size:12px; color:var(--text-muted);">최근 발송 50건</span>
            <button type="button" class="btn btn-sm hist-touch" data-ui-action="load-dispatch-history">🔃 새로고침</button>
          </div>
          <div class="dm-filter-row">
            <select id="dispatchBotFilter" class="form-select" aria-label="서비스별 필터">
              <option value="">전체 서비스</option>
              <option value="brief_bot">📈 시황</option>
              <option value="travel_bot">✈️ 여행</option>
              <option value="admission_bot">🎓 입시</option>
              <option value="silver_bot">👵 실버케어</option>
              <option value="kids_bot">👶 키즈</option>
              <option value="yolo_bot">🏄 여가</option>
              <option value="chungyak_bot">🏠 청약</option>
              <option value="menu_bot">🧭 통합 구독</option>
            </select>
            <select id="dispatchStatusFilter" class="form-select" aria-label="상태 필터">
              <option value="">전체</option>
              <option value="failures">🚨 실패·부분실패만</option>
            </select>
          </div>
          <div class="table-wrap">
            <table class="hist-table">
              <thead>
                <tr>
                  <th>발송 일시</th>
                  <th>발송 서비스 / 토픽</th>
                  <th>유형</th>
                  <th>성공률 (성공/전체)</th>
                  <th>상태</th>
                  <th>상세</th>
                </tr>
              </thead>
              <tbody id="dispatchHistoryBody">
                <tr><td colspan="6" class="empty-cell" style="text-align:center; padding:28px;">불러오는 중...</td></tr>
              </tbody>
            </table>
          </div>
          <div class="dm-feed-label" id="dmFailureFeedAnchor">🚨 최근 발송 오류 통합 피드 <span class="hist-meta">(24h · 정기/수동 + 시황·여행 맞춤 + 청약)</span></div>
          <div id="dmFailureFeed" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
        </div>

        <!-- Sub-pane: Platform Audit Logs -->
        <div id="subpane-audit" class="hist-subpane">
          <div class="hist-filter-bar">
            <input type="text" id="auditSearch" class="form-input" placeholder="🔍 유저 ID, 실명, 별칭 검색..." data-ui-input="search-audit" />
            <select id="auditActionSel" class="form-select" data-ui-change="load-audit-logs">
              <option value="">전체 구분</option>
              <option value="USER_UPDATED">USER_UPDATED (정보 수정)</option>
              <option value="INDIVIDUAL_DISPATCH">INDIVIDUAL_DISPATCH (개별 서비스 발송)</option>
              <option value="BATCH_UPGRADE_APPROVED">BATCH_UPGRADE_APPROVED (일괄 등급 승인)</option>
              <option value="TIER_CHANGE">TIER_CHANGE (등급 변경)</option>
              <option value="SUBSCRIBE">SUBSCRIBE (구독)</option>
              <option value="UNSUBSCRIBE">UNSUBSCRIBE (구독 해지)</option>
              <option value="SWAP">SWAP (서비스 교체)</option>
              <option value="UPGRADE_REQUESTED">UPGRADE_REQUESTED (등급 신청)</option>
              <option value="QUOTA_REJECTED">QUOTA_REJECTED (한도 초과)</option>
              <option value="TIER_EXPIRED">TIER_EXPIRED (등급 만료)</option>
              <option value="USER_CREATED">USER_CREATED (유저 등록)</option>
              <option value="USER_JOINED">USER_JOINED (유저 가입)</option>
              <option value="USER_DELETED">USER_DELETED (유저 삭제)</option>
              <option value="USER_BLOCKED">USER_BLOCKED (유저 차단)</option>
            </select>
            <button type="button" class="btn btn-sm hist-touch" data-ui-action="load-audit-logs">🔃 새로고침</button>
          </div>
          <div class="table-wrap">
            <table class="hist-table">
              <thead>
                <tr>
                  <th>일시</th>
                  <th>대상 유저</th>
                  <th>구분</th>
                  <th>변경 상세</th>
                  <th>작업자</th>
                </tr>
              </thead>
              <tbody id="auditHistoryBody">
                <tr><td colspan="5" class="empty-cell" style="text-align:center; padding:28px;">불러오는 중...</td></tr>
              </tbody>
            </table>
          </div>
          <div class="hist-pager">
            <button class="btn btn-sm hist-touch" id="auditPrevBtn" type="button" data-ui-action="audit-page" data-audit-page="prev">◀ 이전</button>
            <span id="auditPageInfo" style="font-size:12px; color:var(--text-muted);"></span>
            <button class="btn btn-sm hist-touch" id="auditNextBtn" type="button" data-ui-action="audit-page" data-audit-page="next">다음 ▶</button>
          </div>
        </div>

        <!-- Sub-pane: Custom Watch Deliveries + Watches & Travel 2-Track Prefs -->
        <div id="subpane-custom-dispatch" class="hist-subpane">
          <div class="cd-domain-seg" id="customDomainSeg" role="tablist" aria-label="맞춤 발송 도메인">
            <button type="button" class="cd-domain-btn active" data-cd-domain="market" aria-pressed="true">📈 시황</button>
            <button type="button" class="cd-domain-btn" data-cd-domain="travel" aria-pressed="false">✈️ 여행</button>
            <button type="button" class="cd-domain-btn" data-cd-domain="chungyak" aria-pressed="false">🏠 청약</button>
          </div>
          <div data-cd-group="watch">
          <div class="watch-panel" id="watchPanel">
            <div class="watch-panel-head">
              <h3 class="watch-panel-title">🛰️ 맞춤 감시·선호 현황</h3>
              <button class="btn btn-sm hist-touch" id="watchPanelRefreshBtn" type="button">🔃 새로고침</button>
            </div>
            <div class="watch-stats" id="watchStats"></div>
            <div class="watch-section-label">📈 시황 · ✈️ 여행 활성 감시</div>
            <div id="watchList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">✈️ 여행 2-Track 선호 (정기 / 특가)</div>
            <div id="watchPrefsList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">🛂 여행 공공정보 캐시·발송 원장</div>
            <div id="travelInfoList" class="hist-card-list"><div class="hist-meta">구형 DB에서는 표시할 데이터가 없습니다.</div></div>
          </div>

          <div class="hist-filter-bar">
            <select id="customDispatchBotSel" class="form-select hist-touch" aria-label="서비스 필터">
              <option value="all">전체 서비스</option>
              <option value="brief_bot">📈 시황 브리핑</option>
              <option value="travel_bot">✈️ 여행 특가</option>
            </select>
            <select id="customDispatchStatusSel" class="form-select hist-touch" aria-label="상태 필터">
              <option value="">전체 상태</option>
              <option value="SENT">SENT (성공)</option>
              <option value="FAILED">FAILED (실패)</option>
              <option value="UNKNOWN">UNKNOWN (불명)</option>
              <option value="IN_FLIGHT">IN_FLIGHT (진행 중)</option>
            </select>
            <button class="btn btn-sm hist-touch" id="customDispatchRefreshBtn" type="button">🔃 새로고침</button>
          </div>
          <div class="table-wrap">
            <table class="hist-table">
              <thead>
                <tr>
                  <th>발송 일시</th>
                  <th>서비스 / 유형</th>
                  <th>수신자</th>
                  <th>대상</th>
                  <th>관측값</th>
                  <th>상태</th>
                </tr>
              </thead>
              <tbody id="customDispatchBody">
                <tr><td colspan="6" class="empty-cell" style="text-align:center; padding:28px;">불러오는 중...</td></tr>
              </tbody>
            </table>
          </div>
          <div class="hist-meta" id="customDispatchMore" style="margin-top:8px;"></div>
          </div>

          <!-- Chungyak bot (sidecar, read-only): notices / masked profiles / ledger (QUEUED_MORNING vs UNKNOWN) -->
          <div data-cd-group="chungyak" style="display:none;">
          <div class="watch-panel chungyak-panel" id="chungyakPanel" style="margin-top:14px;">
            <div class="watch-panel-head">
              <h3 class="watch-panel-title">🏠 청약 알림 현황</h3>
              <span style="display:flex; gap:6px; flex-wrap:wrap; min-width:0;">
                <button class="btn btn-sm hist-touch" id="chungyakRefreshBtn" type="button">🔃 새로고침</button>
                <a class="btn btn-sm hist-touch" id="chungyakCalendarLink" href="/chungyak/calendar" target="_blank" rel="noopener noreferrer" style="min-width:0; display:inline-flex; align-items:center;">📅 청약 캘린더</a>
              </span>
            </div>
            <div class="watch-stats" id="chungyakStats"></div>
            <div class="hist-filter-bar chungyak-filter-bar">
              <select id="chungyakStatusSel" class="form-select hist-touch" aria-label="청약 발송 상태 필터">
                <option value="">전체 상태</option>
                <option value="SENT">SENT (성공)</option>
                <option value="QUEUED_MORNING">QUEUED_MORNING (야간 대기)</option>
                <option value="UNKNOWN">UNKNOWN (결과 불명)</option>
                <option value="PENDING">PENDING (발송 중)</option>
                <option value="FAILED">FAILED (실패)</option>
              </select>
            </div>
            <div class="watch-section-label">📨 청약 발송 원장</div>
            <div id="chungyakDeliveryList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">🎯 맞춤 자격 조건 (chat_id 마스킹)</div>
            <div id="chungyakProfileList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">📋 최근 공고</div>
            <div id="chungyakNoticeList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">📈 실거래가 · 주소 해석 상태 (V2, read-only)</div>
            <div class="watch-stats" id="chungyakV2Stats"></div>
            <div id="chungyakMarketList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">🏛 원천 공고 (청약홈 1:1 · LH 보완, 알림정책)</div>
            <div id="chungyakSourceList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div class="watch-section-label">🛰 주거 레이더 (실거래 감시 · 하루 3건 · read-only)</div>
            <div class="watch-stats" id="chungyakWatchStats"></div>
            <div id="chungyakWatchRunList" class="hist-card-list"><div class="hist-meta">불러오는 중...</div></div>
            <div id="chungyakWatchRuleList" class="hist-card-list"></div>
            <div id="chungyakWatchEventList" class="hist-card-list"></div>
          </div>
          </div>
        </div>
      </div>
    </section>

  </main>

  <!-- ===================================================================== -->
  <!-- FLOATING SIMULATOR BUTTON & MODAL                                     -->
  <!-- ===================================================================== -->
  <button type="button" class="float-sim-btn" data-ui-action="open-sim">
    🧪 구독 대화 &amp; 쿼터 시뮬레이터
  </button>

  <div class="modal-backdrop" id="simModal">
    <div class="modal-box" style="max-width:540px;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
        <h3 style="margin:0; font-size:16px;">🧪 텔레그램 구독 대화 &amp; 등급 검증 시뮬레이터</h3>
        <button type="button" class="btn btn-sm" data-ui-action="close-modal" data-modal-id="simModal">닫기 ✕</button>
      </div>

      <div class="form-grid-2col" style="margin-bottom:10px;">
        <div>
          <label class="form-label">테스트 유저</label>
          <select id="simUserSel" class="form-select"></select>
        </div>
        <div>
          <label class="form-label">대화 상대 서비스</label>
          <select id="simBotSel" class="form-select"></select>
        </div>
      </div>

      <div class="sim-actions-row">
        <button type="button" class="btn btn-sm btn-primary" data-ui-action="run-sim" data-sim-cmd="/start">/start (진입·구독검증)</button>
        <button type="button" class="btn btn-sm btn-danger" data-ui-action="run-sim" data-sim-cmd="/stop">/stop (탈퇴·슬롯반환)</button>
        <button type="button" class="btn btn-sm" data-ui-action="clear-sim">대화창 비우기</button>
      </div>

      <div class="sim-chat-box" id="simChatBox">
        <div style="text-align:center; color:#64748b; font-size:12px; padding:40px 10px;">
          위에서 유저와 서비스를 선택하고 <b>[/start]</b>를 누르면<br/>등급 한도 검증 및 원클릭 교체(Swap) 동작을 확인할 수 있습니다.
        </div>
      </div>
    </div>
  </div>

  <!-- ===================================================================== -->
  <!-- MODAL: SMART REAL-TIME BRIEFING DISPATCH CENTER                       -->
  <!-- ===================================================================== -->
  <div class="modal-backdrop" id="briefingModal">
    <div class="modal-box" style="max-width: 620px;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
        <h3 style="margin:0; font-size:17px;" id="bfModalTitle">🚀 정규 브리핑 생성 &amp; 발송 센터</h3>
        <button type="button" class="btn btn-sm btn-icon" data-ui-action="close-modal" data-modal-id="briefingModal" aria-label="닫기">✕</button>
      </div>
      <input type="hidden" id="bfBotId" />

      <!-- STEP 1: PRESET SELECTION -->
      <div style="background:var(--surface-sub); border:1px solid var(--border); border-radius:8px; padding:12px; margin-bottom:14px;">
        <div style="font-size:12px; font-weight:800; color:var(--text-muted); margin-bottom:8px;">
          1단계: 정해진 정규 브리핑 유형 선택 (클릭 시 실시간 데이터 수집 &amp; 생성)
        </div>
        <div id="bfPresetButtons" style="display:flex; gap:8px; flex-wrap:wrap;"></div>
      </div>

      <!-- STEP 2: TELEGRAM HTML PREVIEW BOX -->
      <div style="margin-bottom:14px;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
          <span style="font-size:12px; font-weight:800; color:var(--text-muted);">2단계: 텔레그램 실제 수신 미리보기 (HTML 서식 적용)</span>
          <span id="bfGeneratedAt" style="font-size:11px; color:#64748b;"></span>
        </div>
        <div id="bfPreviewBox" style="background:#f0fdf4; border:1px solid #bbf7d0; border-radius:10px; padding:14px; max-height:220px; overflow-y:auto; font-size:13px; line-height:1.6; color:#0f172a; white-space:pre-wrap; word-break:break-word;">
          데이터 생성 중...
        </div>
        <div id="bfPreviewButtons" style="display:flex; gap:6px; margin-top:8px; flex-wrap:wrap;"></div>
        <button type="button" class="btn btn-sm btn-outline dm-touch" id="bfEditToggle" data-bf-action="toggle-edit" style="margin-top:8px;">✏️ 메시지 직접 편집</button>
        <div id="bfEditWrap" hidden>
          <textarea id="bfEditHtml" class="form-textarea bf-edit-area" spellcheck="false" aria-label="텔레그램 HTML 편집"></textarea>
          <div class="hist-meta">허용 태그: b, strong, i, em, u, ins, s, strike, del, code, pre, a(http/https/tg 링크), blockquote · 그 외 태그·속성은 자동 제거됩니다.</div>
        </div>
      </div>

      <!-- STEP 3: DISPATCH ACTIONS -->
      <div style="background:#fff; border:1px solid var(--border); border-radius:8px; padding:12px; margin-bottom:14px;">
        <div style="font-size:12px; font-weight:800; color:var(--text-muted); margin-bottom:8px;">
          3단계: 안전 발송 실행
        </div>
        <div class="bf-target-box" id="bfTargetBox">
          <div style="font-size:12px; font-weight:800; margin-bottom:6px;">🎯 발송 대상 선택</div>
          <div id="bfRetryBadge" class="bf-retry-badge" hidden></div>
          <div id="bfTargetModeBox">
            <div class="bf-chip-grid">
              <label class="bf-chip"><input type="radio" name="bfTargetMode" value="all" data-bf-target-mode checked /> 전체 활성 구독자</label>
              <label class="bf-chip"><input type="radio" name="bfTargetMode" value="tiers" data-bf-target-mode /> 등급 선택 발송</label>
            </div>
            <div id="bfTierBox" class="bf-chip-grid" style="margin-top:6px;" hidden>
              <label class="bf-chip"><input type="checkbox" value="WHITE" data-bf-tier /> ⚪ WHITE</label>
              <label class="bf-chip"><input type="checkbox" value="GREEN" data-bf-tier /> 🟢 GREEN</label>
              <label class="bf-chip"><input type="checkbox" value="RED" data-bf-tier /> 🔴 RED</label>
              <label class="bf-chip"><input type="checkbox" value="BLACK" data-bf-tier /> ⚫ BLACK</label>
            </div>
          </div>
          <div id="bfTargetCount" class="bf-target-count">예상 발송 대상: -</div>
          <div id="bfUnknownWarn" class="bf-warn" hidden>⚠️ UNKNOWN(전송 여부 불확실) 수신자가 포함되어 있습니다. 이미 메시지를 받은 사용자에게 중복 발송될 수 있습니다.</div>
        </div>
        <div class="dispatch-actions-grid">
          <button type="button" class="btn btn-dark" data-ui-action="bf-test" style="padding:10px;">
            📱 관리자 나에게만 테스트 발송 (1건)
          </button>
          <button type="button" class="btn btn-primary" data-ui-action="bf-subscribers" style="padding:10px;" id="bfSubDispatchBtn">
            🚀 <span id="bfSubBtnLabel">전체 활성 구독자 일괄 발송</span> (<span id="bfSubCountText">0</span>명)
          </button>
        </div>
        <div id="bfProgressWrap" hidden>
          <div class="bf-progress"><div class="bf-progress-bar" id="bfProgressBar"></div></div>
          <div class="bf-progress-text" id="bfProgressText"></div>
        </div>
        <div style="font-size:11.5px; color:#64748b; margin-top:8px;">
          💡 <strong>테스트 발송 권장:</strong> 관리자 텔레그램으로 먼저 1건 전송하여 스마트폰 앱에서 서식과 버튼 링크가 깨지지 않는지 확인한 후 전체 발송을 실행하세요.
        </div>
      </div>

      <!-- OPTIONAL ACCORDION: MANUAL TEXT BROADCAST -->
      <details style="border-top:1px dashed var(--border); padding-top:10px;">
        <summary style="font-size:12px; font-weight:700; color:var(--text-muted); cursor:pointer;">
          📝 직접 작성한 긴급 공지 전송 (선택사항)
        </summary>
        <div style="margin-top:8px;">
          <textarea id="bfCustomText" class="form-textarea" rows="3" placeholder="서버 점검 등 직접 텍스트 공지가 필요한 경우에만 입력하세요..."></textarea>
          <button class="btn btn-sm btn-outline" style="margin-top:6px;" type="button" data-ui-action="bf-custom-notice">이 수동 메시지로 구독자 발송</button>
        </div>
      </details>
    </div>
  </div>

  <!-- ===================================================================== -->
  <!-- MODAL: BOT EDIT / CREATE                                              -->
  <!-- ===================================================================== -->
  <div class="modal-backdrop" id="botModal">
    <div class="modal-box">
      <h3 style="margin:0 0 16px; font-size:17px;" id="botModalTitle">⚙️ 서비스 설정</h3>
      <div class="form-grid-2col">
        <div class="form-group">
          <label class="form-label">서비스 고유 ID</label>
          <input type="text" id="bmId" class="form-input" />
        </div>
        <div class="form-group">
          <label class="form-label">서비스 역할</label>
          <select id="bmType" class="form-select">
            <option value="INFO">정보 서비스 (유저 구독 콘텐츠)</option>
            <option value="MENU">통합 구독 안내 (가입 포털)</option>
          </select>
        </div>
      </div>
      <div class="form-grid-bot-meta">
        <div class="form-group">
          <label class="form-label">아이콘</label>
          <input type="text" id="bmEmoji" class="form-input" value="🤖" />
        </div>
        <div class="form-group">
          <label class="form-label">서비스 이름</label>
          <input type="text" id="bmName" class="form-input" />
        </div>
        <div class="form-group form-bot-category">
          <label class="form-label">카테고리</label>
          <input type="text" id="bmCategory" class="form-input" value="일반" />
        </div>
      </div>
      <div class="form-group">
        <label class="form-label">텔레그램 @봇유저네임 (선택)</label>
        <input type="text" id="bmUsername" class="form-input" placeholder="예: my_info_bot" />
      </div>
      <div class="form-group">
        <label class="form-label">텔레그램 Bot API Token (@BotFather 발급 토큰)</label>
        <input type="password" id="bmToken" class="form-input" placeholder="변경 시에만 입력하세요" />
        <div id="bmTokenHint" style="font-size:11.5px; color:var(--text-muted); margin-top:3px;"></div>
      </div>
      <div class="form-group">
        <label class="form-label">서비스 소개 설명문 (통합 구독 안내에서 유저에게 노출)</label>
        <textarea id="bmDesc" class="form-textarea" rows="3"></textarea>
      </div>
      <div style="display:flex; justify-content:space-between; align-items:center; margin-top:16px;">
        <label style="display:inline-flex; align-items:center; gap:6px; font-size:13px; font-weight:700;">
          <input type="checkbox" id="bmActive" checked /> 서비스 활성화
        </label>
        <div style="display:flex; gap:8px;">
          <button type="button" class="btn" data-ui-action="close-modal" data-modal-id="botModal">취소</button>
          <button type="button" class="btn btn-primary" data-ui-action="save-bot">저장</button>
        </div>
      </div>
    </div>
  </div>

  <!-- ===================================================================== -->
  <!-- MODAL: USER EDIT / CREATE                                             -->
  <!-- ===================================================================== -->
  <div class="modal-backdrop" id="userModal">
    <div class="modal-box">
      <h3 style="margin:0 0 16px; font-size:17px;" id="userModalTitle">👤 유저 상세 관리</h3>
      <div class="form-grid-2col">
        <div class="form-group">
          <label class="form-label">텔레그램 User ID <span style="color:var(--danger)">*</span></label>
          <input type="text" id="umId" class="form-input" placeholder="숫자 ID (예: 12345678)" />
        </div>
        <div class="form-group">
          <label class="form-label">실명 <span style="color:var(--danger)">*</span></label>
          <input type="text" id="umName" class="form-input" placeholder="예: 홍길동" />
        </div>
      </div>
      <div class="form-grid-2col">
        <div class="form-group">
          <label class="form-label">별칭 (텔레그램 @username)</label>
          <input type="text" id="umUsername" class="form-input" placeholder="예: @kildong (선택)" />
        </div>
        <div class="form-group">
          <label class="form-label">회원 등급</label>
          <select id="umTier" class="form-select">
            <option value="WHITE">⚪ 화이트 (1슬롯)</option>
            <option value="GREEN">🟢 그린 (3슬롯)</option>
            <option value="RED">🔴 레드 (5슬롯)</option>
            <option value="BLACK">⚫ 블랙 (무제한)</option>
          </select>
        </div>
      </div>
      <div class="form-grid-2col">
        <div class="form-group">
          <label class="form-label">등급 만료일 (비워두면 무기한)</label>
          <input type="date" id="umExp" class="form-input" />
        </div>
        <div class="form-group">
          <label class="form-label">관리자 메모</label>
          <input type="text" id="umMemo" class="form-input" placeholder="메모 입력" />
        </div>
      </div>
      <div style="display:flex; justify-content:flex-end; gap:8px; margin-top:16px;">
        <button type="button" class="btn" data-ui-action="close-modal" data-modal-id="userModal">취소</button>
        <button type="button" class="btn btn-primary" data-ui-action="save-user">저장</button>
      </div>
    </div>
  </div>

  <!-- ===================================================================== -->
  <!-- MODAL: ADD SUBSCRIPTION                                               -->
  <!-- ===================================================================== -->
  <div class="modal-backdrop" id="addSubModal">
    <div class="modal-box" style="max-width:400px;">
      <h3 style="margin:0 0 10px; font-size:16px;">➕ 구독 추가</h3>
      <div id="addSubLabel" style="font-size:13px; color:var(--text-muted); margin-bottom:12px;"></div>
      <input type="hidden" id="asUserId" />
      <div class="form-group">
        <label class="form-label">구독할 정보 서비스</label>
        <select id="asBotSel" class="form-select"></select>
      </div>
      <div style="display:flex; justify-content:flex-end; gap:8px;">
        <button type="button" class="btn" data-ui-action="close-modal" data-modal-id="addSubModal">취소</button>
        <button type="button" class="btn btn-primary" data-ui-action="confirm-add-sub">구독 추가</button>
      </div>
    </div>
  </div>

  <!-- ===================================================================== -->
  <!-- MODAL: DISPATCH JOB RECIPIENT BREAKDOWN                               -->
  <!-- ===================================================================== -->
  <div class="modal-backdrop" id="jobDetailModal">
    <div class="modal-box" style="max-width:620px;">
      <div class="hist-modal-head">
        <h3 style="margin:0; font-size:16px; min-width:0; overflow-wrap:anywhere;" id="jobDetailTitle">📨 발송 상세</h3>
        <button type="button" class="btn btn-sm hist-close-btn" data-ui-action="close-modal" data-modal-id="jobDetailModal" aria-label="닫기">✕</button>
      </div>
      <div id="jobDetailSummary" style="font-size:12.5px; color:var(--text-muted); margin-bottom:10px; overflow-wrap:anywhere;"></div>
      <div id="jobDetailActions" class="jd-actions" hidden>
        <label class="bf-chip"><input type="checkbox" id="jdIncludeUnknown" data-jd-include-unknown /> ⚠️ UNKNOWN도 재발송 대상에 포함</label>
        <div id="jdUnknownWarn" class="bf-warn" hidden>⚠️ UNKNOWN은 실제로 전송됐을 수 있습니다. 포함 시 중복 수신이 발생할 수 있으니 신중히 선택하세요.</div>
        <div class="jd-btn-grid">
          <button type="button" class="btn btn-primary" data-jd-action="retry">🔁 실패자 선택 재발송 (<span id="jdRetryCount">0</span>명)</button>
          <button type="button" class="btn btn-outline" data-jd-action="blocked">🚫 차단 유저 일괄 정리 (<span id="jdBlockedCount">0</span>명)</button>
        </div>
        <div id="jdBlockedPanel" hidden style="margin-top:8px;">
          <div class="bf-chip-grid">
            <label class="bf-chip"><input type="radio" name="jdBlockedAction" value="UNSUBSCRIBE_BOT" data-jd-blocked-action checked /> 이 서비스 구독 해지</label>
            <label class="bf-chip"><input type="radio" name="jdBlockedAction" value="BLOCK_USER" data-jd-blocked-action /> 전체 차단 (모든 서비스)</label>
          </div>
          <div class="jd-btn-grid">
            <button type="button" class="btn btn-dark" data-jd-action="blocked-apply">선택한 조치 실행 (텔레그램 발송 없음)</button>
          </div>
        </div>
      </div>
      <div id="jobDetailList" class="hist-card-list"></div>
    </div>
  </div>

  <!-- ===================================================================== -->
  <!-- MODAL: PER-USER HISTORY (AUDIT TIMELINE + DELIVERY HISTORY)           -->
  <!-- ===================================================================== -->
  <div class="modal-backdrop" id="userHistoryModal">
    <div class="modal-box" style="max-width:620px;">
      <div class="hist-modal-head">
        <h3 style="margin:0; font-size:16px; min-width:0; overflow-wrap:anywhere;" id="userHistoryTitle">📜 유저 이력</h3>
        <button type="button" class="btn btn-sm hist-close-btn" data-ui-action="close-modal" data-modal-id="userHistoryModal" aria-label="닫기">✕</button>
      </div>
      <div class="hist-subtabs">
        <button class="hist-subtab-btn uh-tab-btn active" data-uhtab="audit" data-ui-action="user-history-tab" type="button">정보 &amp; 등급 변경 이력</button>
        <button class="hist-subtab-btn uh-tab-btn" data-uhtab="delivery" data-ui-action="user-history-tab" type="button">메시지 수신 이력</button>
      </div>
      <div id="uhPaneAudit" class="hist-card-list"></div>
      <div id="uhPaneDelivery" class="hist-card-list" style="display:none;"></div>
    </div>
  </div>

  <div id="toastWrap"></div>

  <script>
    // State
    let S = {
      users: [],
      bots: [],
      selectedBotId: null,
      previewRequestVersion: 0,
      upgradeRequests: [],
      overview: null,
      tierFilter: '',
      userStatusFilter: '',
      activeTab: 'dashboard',
      thresholds: {},
      userBotContexts: {},
      userBotContextEpochs: {},
      kidsCatalog: [],
      userPageLimit: 30,
      userPageOffset: 0,
      userTotal: 0,
      userLoadEpoch: 0,
      botSubTab: 'status',
      customDomain: 'market',
      customLoadedDomains: {},
    };
    let searchDebounce = null;

    function esc(s) {
      if (s === null || s === undefined) return '';
      return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    const escapeHtml = esc;

    function toast(msg) {
      const w = document.getElementById('toastWrap');
      const el = document.createElement('div');
      el.className = 'toast';
      el.textContent = msg;
      w.appendChild(el);
      setTimeout(() => el.remove(), 3200);
    }

    let _adminTokenWaiters = [];

    function updateAdminTokenBadge() {
      const btn = document.getElementById('btnAdminToken');
      const lbl = document.getElementById('adminTokenBtnLabel');
      if (!btn || !lbl) return;
      const hasToken = !!(localStorage.getItem('admin_api_token') || '').trim();
      lbl.textContent = hasToken ? '인증됨' : '인증키';
      btn.style.borderColor = hasToken ? 'rgba(16,185,129,0.5)' : '';
      btn.style.color = hasToken ? '#34d399' : '';
    }

    function openAdminTokenModal(reasonMsg = '') {
      hideSplashLoader();
      const modal = document.getElementById('adminTokenModal');
      const input = document.getElementById('adminTokenInput');
      const sub = document.getElementById('adminTokenModalSub');
      if (!modal || !input) return Promise.resolve(false);
      if (sub && reasonMsg) {
        sub.innerHTML = `<span style="color:#fbbf24; font-weight:700;">🔒 ${esc(reasonMsg)}</span><br>서버에 설정된 <code>ADMIN_API_TOKEN</code>을 입력하면 브라우저에 저장되고 방금 요청이 즉시 재시도됩니다.`;
      }
      input.value = localStorage.getItem('admin_api_token') || '';
      modal.style.display = 'flex';
      setTimeout(() => input.focus(), 50);
      return new Promise(resolve => {
        _adminTokenWaiters.push(resolve);
      });
    }

    function closeAdminTokenModal(saved = false) {
      const modal = document.getElementById('adminTokenModal');
      if (modal) modal.style.display = 'none';
      const waiters = _adminTokenWaiters.splice(0, _adminTokenWaiters.length);
      waiters.forEach(fn => { try { fn(!!saved); } catch (e) {} });
    }

    function saveAdminTokenFromModal() {
      const input = document.getElementById('adminTokenInput');
      const val = (input ? input.value : '').trim();
      if (!val) {
        alert('관리자 인증키를 입력해주세요.');
        return;
      }
      localStorage.setItem('admin_api_token', val);
      updateAdminTokenBadge();
      toast('🔑 관리자 인증키가 저장되었습니다.');
      closeAdminTokenModal(true);
    }

    function clearAdminTokenFromModal() {
      localStorage.removeItem('admin_api_token');
      const input = document.getElementById('adminTokenInput');
      if (input) input.value = '';
      updateAdminTokenBadge();
      toast('🗑️ 저장된 관리자 인증키를 삭제했습니다.');
      closeAdminTokenModal(false);
    }

    async function req(url, opts = {}) {
      const headers = { ...(opts.headers || {}) };
      const token = (localStorage.getItem('admin_api_token') || new URLSearchParams(window.location.search).get('token') || new URLSearchParams(window.location.search).get('admin_token') || '').trim();
      if (token) {
        headers['X-Admin-Token'] = token;
      }
      let bodyPayload = opts.body;
      if (bodyPayload && typeof bodyPayload === 'object') {
        headers['Content-Type'] = 'application/json';
        bodyPayload = JSON.stringify(bodyPayload);
      }
      const res = await fetch(url, { ...opts, headers, body: bodyPayload });
      if (res.status === 401) {
        showAdminLoginGate('로그인이 만료되었거나 인증이 필요합니다. 다시 로그인해 주세요.');
        const data401 = await res.json().catch(() => ({}));
        throw new Error(data401.detail || '관리자 로그인이 필요합니다.');
      }
      if (res.status === 503 && !opts._retriedAuth) {
        const saved = await openAdminTokenModal('관리자 인증이 필요한 작업입니다.');
        if (saved) {
          return req(url, { ...opts, _retriedAuth: true });
        }
      }
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || data.message || `HTTP ${res.status}`);
      return data;
    }

    const MAIN_TABS = ['dashboard', 'users', 'bots', 'history'];

    function switchTab(tab) {
      // Legacy alias: 키즈 카탈로그 is now a sub-pane of 🤖 서비스·발송
      if (tab === 'kids') {
        const loading = switchTab('bots');
        switchBotSubTab('kids');
        return loading;
      }
      if (!MAIN_TABS.includes(tab)) tab = 'dashboard';
      S.activeTab = tab;
      document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
      document.querySelectorAll('.bnav-btn').forEach(b => b.classList.toggle('active', b.dataset.bnav === tab));
      document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === `pane-${tab}`));
      if (tab === 'users') return loadUsers();
      if (tab === 'bots') {
        if (S.botSubTab === 'kids') { loadKidsCatalog(); loadKidsCollectRuns(); }
        return loadBots();
      }
      if (tab === 'dashboard') return loadDashboard();
      if (tab === 'history') return loadHistoryCenter();
    }

    function switchBotSubTab(sub) {
      if (!['status', 'schedules', 'kids'].includes(sub)) sub = 'status';
      const changed = S.botSubTab !== sub;
      S.botSubTab = sub;
      document.querySelectorAll('.bot-subtab-btn').forEach(b => {
        const on = b.dataset.botSubtab === sub;
        b.classList.toggle('active', on);
        b.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      document.querySelectorAll('#pane-bots .bot-subpane').forEach(p => {
        p.style.display = p.dataset.botSubpane === sub ? '' : 'none';
      });
      if (sub === 'kids' && changed) { loadKidsCatalog(); loadKidsCollectRuns(); }
      if (sub === 'schedules' && changed && !SCH.data) loadSchedules();
    }

    // Delegated navigation (tabs, bottom nav, bot subtabs, simulator, health chip) — no inline handlers
    function initNavDelegation() {
      document.addEventListener('click', event => {
        const t = event.target;
        if (!t || !t.closest) return;
        const tabBtn = t.closest('.tab-bar [data-tab], .bottom-nav [data-bnav]');
        if (tabBtn) { switchTab(tabBtn.dataset.tab || tabBtn.dataset.bnav); return; }
        const botSub = t.closest('[data-bot-subtab]');
        if (botSub) { switchBotSubTab(botSub.dataset.botSubtab); return; }
        const botAct = t.closest('[data-bot-action="open-sim"]');
        if (botAct) { openSimModal(); return; }
        const healthBtn = t.closest('[data-health-action="toggle"]');
        if (healthBtn) { toggleHealthPopover(); return; }
        const opsBtn = t.closest('[data-ops-action]');
        if (opsBtn) { handleOpsAction(opsBtn); return; }
        const pageBtn = t.closest('[data-user-page]');
        if (pageBtn && !pageBtn.disabled) { pageUsers(pageBtn.dataset.userPage === 'next' ? 1 : -1); return; }
        const visBtn = t.closest('[data-bot-vis-filter]');
        if (visBtn) { setBotVisFilter(visBtn.dataset.botVisFilter); return; }
        const schedAll = t.closest('[data-sched-toggle-all]');
        if (schedAll) { schedToggleShowAll(); return; }
        const schedRow = t.closest('[data-sched-focus]');
        if (schedRow) { focusScheduleTask(schedRow.dataset.schedFocus); return; }
        const cdBtn = t.closest('[data-cd-domain]');
        if (cdBtn) { switchCustomDomain(cdBtn.dataset.cdDomain); }
        const kidsAction = t.closest('[data-kids-action]');
        if (kidsAction && kidsAction.dataset.kidsAction === 'load-collect-runs') { loadKidsCollectRuns(); }
      });
      const statusSel = document.getElementById('userStatusFilter');
      if (statusSel) statusSel.addEventListener('change', () => filterUserStatus(statusSel.value));
    }

    function toggleHealthPopover(force) {
      const strip = document.getElementById('botHealthStrip');
      const chip = document.getElementById('headerMiniHealth');
      if (!strip) return;
      const open = strip.classList.toggle('is-popover', force);
      strip.setAttribute('aria-hidden', open ? 'false' : 'true');
      if (chip) chip.setAttribute('aria-expanded', open ? 'true' : 'false');
      if (open) refreshBotHealth();
    }

    function refreshCurrentTab() {
      toast('🔄 관리자 화면 새로고침');
      switchTab(S.activeTab);
    }

    async function loadKidsCatalog() {
      const list = document.getElementById('kidsCatalogList');
      if (!list) return;
      const params = new URLSearchParams();
      const domain = (document.getElementById('kidsCatalogDomain') || {}).value || '';
      const stage = ((document.getElementById('kidsCatalogStage') || {}).value || '').trim();
      if (domain) params.set('domain', domain);
      if (stage) params.set('stage_code', stage);
      list.innerHTML = '<div class="hist-meta">카탈로그를 불러오는 중...</div>';
      try {
        const result = await req('/api/kids/catalog?' + params.toString());
        const items = Array.isArray(result.items) ? result.items : [];
        S.kidsCatalog = items;
        if (!items.length) {
          list.innerHTML = '<div class="hist-meta">조건에 맞는 카탈로그가 없습니다.</div>';
          return;
        }
        list.innerHTML = items.map(item => {
          const detail = item.detail && typeof item.detail === 'object' ? JSON.stringify(item.detail, null, 2) : '{}';
          const guideHref = '/kids/guide/' + encodeURIComponent(String(item.content_id || ''));
          return `<article class="hist-card">
            <div class="hist-card-top"><span><b>${esc(item.title || '-')}</b> <span class="hist-badge info">${esc(item.domain || '-')}</span></span>
              <a class="btn btn-sm hist-touch" href="${esc(guideHref)}" target="_blank" rel="noopener">상세 보기</a></div>
            <div class="hist-diff-line">${esc(item.summary || '-')}</div>
            <div class="hist-meta"><code>${esc(item.content_id || '-')}</code> · stage ${esc(item.stage_code || '-')} · source ${esc(item.source || '-')}</div>
            <details style="margin-top:8px;"><summary class="hist-touch" style="cursor:pointer;">세부 JSON</summary><pre class="sched-pre">${esc(detail)}</pre></details>
          </article>`;
        }).join('');
      } catch (e) {
        list.innerHTML = `<div style="color:var(--danger);">카탈로그 로드 실패: ${esc(e.message)}</div>`;
      }
    }

    async function loadKidsCollectRuns() {
      const list = document.getElementById('kidsCollectRunsList');
      if (!list) return;
      list.innerHTML = '<div class="hist-meta">수집 이력을 불러오는 중...</div>';
      try {
        const result = await req('/api/kids/collect-runs');
        const runs = Array.isArray(result.runs) ? result.runs : [];
        if (!runs.length) {
          list.innerHTML = '<div class="hist-meta">수집 실행 이력이 없습니다.</div>';
          return;
        }
        list.innerHTML = runs.map(run => `<article class="hist-card">
          <div class="hist-card-top"><span><b>${escapeHtml(run.source || '-')}</b> <span class="hist-badge info">${escapeHtml(run.status || '-')}</span></span>
            <span class="hist-meta">#${escapeHtml(run.run_id || '-')}</span></div>
          <div class="hist-diff-line">수집 ${escapeHtml(run.fetched_count || 0)} · 채택 ${escapeHtml(run.accepted_count || 0)} · 필터 제외 ${escapeHtml(run.filtered_out_count || 0)} · 비활성화 ${escapeHtml(run.deactivated_count || 0)}</div>
          <div class="hist-meta">시작 ${escapeHtml(run.started_at || '-')} · 종료 ${escapeHtml(run.finished_at || '-')}</div>
          ${run.error_message ? `<div class="hist-meta" style="color:var(--danger);">오류: ${escapeHtml(run.error_message)}</div>` : ''}
        </article>`).join('');
      } catch (e) {
        list.innerHTML = `<div style="color:var(--danger);">수집 이력 로드 실패: ${escapeHtml(e.message)}</div>`;
      }
    }

    async function importKidsCatalog() {
      const input = document.getElementById('kidsCatalogImportJson');
      const status = document.getElementById('kidsCatalogImportStatus');
      const raw = input ? input.value.trim() : '';
      if (!raw) {
        alert('임포트할 JSON을 입력하세요.');
        return;
      }
      let payload;
      try {
        payload = JSON.parse(raw);
      } catch (e) {
        alert('JSON 문법을 확인하세요: ' + e.message);
        return;
      }
      if (status) status.textContent = '서버 검증 및 임포트 중...';
      try {
        const result = await req('/api/kids/catalog/import', { method: 'POST', body: payload });
        if (status) status.textContent = `완료: 신규 ${esc(result.inserted || 0)} · 수정 ${esc(result.updated || 0)}`;
        toast('✅ 키즈 카탈로그 임포트 완료');
        await loadKidsCatalog();
      } catch (e) {
        if (status) status.textContent = '임포트 실패: ' + String(e.message || '알 수 없는 오류');
        alert('카탈로그 임포트 실패: ' + e.message);
      }
    }

    function closeModal(id) {
      document.getElementById(id).classList.remove('open');
    }

    function tierBadge(tier) {
      const t = (tier || 'WHITE').toUpperCase();
      const icons = { WHITE: '⚪', GREEN: '🟢', RED: '🔴', BLACK: '⚫' };
      const names = { WHITE: '화이트(1)', GREEN: '그린(3)', RED: '레드(5)', BLACK: '블랙(무제한)' };
      return `<span class="tier-badge tier-${t}">${icons[t] || '⚪'} ${names[t] || t}</span>`;
    }

    // =========================================================================
    // TAB 1: USERS & SUBTABS
    // =========================================================================
    function switchUserSubTab(subtab) {
      const isUsers = (subtab === 'users');
      const paneUsers = document.getElementById('userSubPaneUsers');
      const paneUpgrades = document.getElementById('userSubPaneUpgrades');
      if (paneUsers) paneUsers.style.display = isUsers ? 'block' : 'none';
      if (paneUpgrades) paneUpgrades.style.display = isUsers ? 'none' : 'block';

      document.querySelectorAll('.user-subtab-btn').forEach(btn => {
        const active = (btn.dataset.userSubtab === subtab);
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
      });
    }

    function filterTier(t) {
      S.tierFilter = t;
      S.userPageOffset = 0;
      document.querySelectorAll('.filter-btn').forEach(b => b.classList.toggle('active', b.dataset.tier === t));
      loadUsers();
    }

    function filterUserStatus(status) {
      S.userStatusFilter = ['ACTIVE', 'BLOCKED'].includes(status) ? status : '';
      S.userPageOffset = 0;
      loadUsers();
    }

    function debouncedSearchUsers() {
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => { S.userPageOffset = 0; loadUsers(); }, 200);
    }

    function pageUsers(dir) {
      const next = S.userPageOffset + dir * S.userPageLimit;
      if (next < 0 || (dir > 0 && next >= S.userTotal)) return;
      S.userPageOffset = next;
      loadUsers();
    }

    function renderUserPagination(shown) {
      const bar = document.getElementById('userPaginationBar');
      if (!bar) return;
      const info = document.getElementById('userPageInfo');
      const prev = bar.querySelector('[data-user-page="prev"]');
      const next = bar.querySelector('[data-user-page="next"]');
      const total = Number(S.userTotal || 0);
      const from = total > 0 && shown > 0 ? S.userPageOffset + 1 : 0;
      const to = S.userPageOffset + shown;
      if (info) info.textContent = total > 0 ? `${from}–${to} / 총 ${total}명` : '총 0명';
      if (prev) prev.disabled = S.userPageOffset <= 0;
      if (next) next.disabled = to >= total;
    }

    function updateTierFilterCounts(counts) {
      if (!counts) return;
      const btnAll = document.querySelector('.filter-btn[data-tier=""]');
      if (btnAll) btnAll.innerHTML = `전체 (${counts.ALL || 0})<span class="desktop-only"> 보기</span>`;
      const btnWhite = document.querySelector('.filter-btn[data-tier="WHITE"]');
      if (btnWhite) btnWhite.innerHTML = `⚪ 화이트 (${counts.WHITE || 0})<span class="desktop-only"> (1슬롯)</span>`;
      const btnGreen = document.querySelector('.filter-btn[data-tier="GREEN"]');
      if (btnGreen) btnGreen.innerHTML = `🟢 그린 (${counts.GREEN || 0})<span class="desktop-only"> (3슬롯)</span>`;
      const btnRed = document.querySelector('.filter-btn[data-tier="RED"]');
      if (btnRed) btnRed.innerHTML = `🔴 레드 (${counts.RED || 0})<span class="desktop-only"> (5슬롯)</span>`;
      const btnBlack = document.querySelector('.filter-btn[data-tier="BLACK"]');
      if (btnBlack) btnBlack.innerHTML = `⚫ 블랙 (${counts.BLACK || 0})<span class="desktop-only"> (무제한)</span>`;
    }

    async function handleBatchApproveClick(count) {
      if (!confirm(`대기 중인 ${count}건의 등급 업그레이드 신청을 모두 승인하시겠습니까?\n(회원 등급이 즉시 갱신되며 각 회원에게 텔레그램 축하 알림이 발송됩니다)`)) {
        return;
      }
      toast('⏳ 등급 업그레이드 일괄 승인 처리 중...');
      try {
        const res = await req('/api/platform/upgrade-requests/batch-approve', { method: 'POST' });
        toast(`✅ 총 ${res.approved_count || 0}건 등업 일괄 승인 완료!`);
        await loadUsers();
      } catch (e) {
        toast('❌ 일괄 승인 실패: ' + e.message);
      }
    }

    async function dispatchBotToUser(userId, botId, botName, userName) {
      if (!confirm(`[${userName}] 님에게 [${botName}] 최신 브리핑을 1:1로 즉시 개별 발송하시겠습니까?`)) {
        return;
      }
      toast(`⏳ [${userName}] 님에게 [${botName}] 발송 중...`);
      try {
        await req(`/api/platform/users/${encodeURIComponent(userId)}/dispatch-bot`, {
          method: 'POST',
          body: { bot_id: botId }
        });
        toast(`✅ [${userName}] 님에게 [${botName}] 브리핑 발송 완료!`);
      } catch (e) {
        toast(`❌ 발송 실패: ` + e.message);
      }
    }

    function toggleUserAccordion(userId, forceOpen) {
      const item = findUserAccordionItem(userId);
      if (!item) return;
      if (forceOpen === true) {
        item.classList.add('is-open');
      } else if (forceOpen === false) {
        item.classList.remove('is-open');
      } else {
        item.classList.toggle('is-open');
      }
      const isOpen = item.classList.contains('is-open');
      S.userBotContextEpochs[userId] = (S.userBotContextEpochs[userId] || 0) + 1;
      if (isOpen) loadUserBotContext(userId, S.userBotContextEpochs[userId]);
    }

    function findUserBotContextCard(userId) {
      return Array.from(document.querySelectorAll('.user-bot-ctx-box')).find(
        card => String(card.dataset.ctxUid || '') === String(userId)
      );
    }

    function findUserAccordionItem(userId) {
      return Array.from(document.querySelectorAll('[data-user-card-id]')).find(
        item => String(item.dataset.userCardId || '') === String(userId)
      );
    }

    function botContextValue(value, fallback = '-') {
      return value === null || value === undefined || value === '' ? fallback : esc(value);
    }

    function renderUserBotContext(userId, ctx) {
      const card = findUserBotContextCard(userId);
      if (!card) return;
      const section = (botId, title, body) => `
        <div class="drawer-card" data-ctx-section="${esc(botId)}">
          <div class="drawer-card-title">${esc(title)}</div>${body}
        </div>`;
      const unavailable = (bot) => bot && bot.available === false
        ? '<div style="font-size:12px; color:var(--text-muted);">sidecar DB를 사용할 수 없습니다.</div>' : '';
      const brief = ctx.brief_bot || {};
      const briefRows = (brief.watches || []).map(w => `
        <div style="display:flex; justify-content:space-between; gap:8px; align-items:center; flex-wrap:wrap;">
          <span><b>${botContextValue(w.symbol)}</b> · 기준 ${botContextValue(w.threshold_pct)}%</span>
          <span style="display:flex; gap:5px; align-items:center;">
            <span>${w.is_active ? '🟢 활성' : '⚪ 중지'}</span>
            ${w.is_active ? `<button class="btn btn-sm btn-danger" data-ctx-deactivate-bot="brief_bot" data-ctx-deactivate-watch="${esc(w.watch_id ?? w.id)}" data-ctx-uid="${esc(userId)}">비활성화</button>` : ''}
          </span>
        </div>`).join('') || '<div style="font-size:12px; color:var(--text-muted);">등록된 시황 감시가 없습니다.</div>';
      const travel = ctx.travel_bot || {};
      const travelRows = (travel.watches || []).map(w => `
        <div style="display:flex; justify-content:space-between; gap:8px; align-items:center; flex-wrap:wrap;">
          <span><b>${botContextValue(w.destination || w.dest_code)}</b> · 목표 ${botContextValue(w.target_price || w.target_price_krw)}원${w.time_window_text ? ` · ${esc(w.time_window_text)}` : ''}${(w.nudge_muted === 1 || w.nudge_muted === '1' || w.nudge_muted === true) ? ' · 🔕 안내끔(muted)' : ''}${(w.is_paused === 1 || w.is_paused === '1' || w.is_paused === true) ? ' · ⏸️ 일시중지(watch)' : ''}</span>
          <span style="display:flex; gap:5px; align-items:center;">
            <span>${w.is_active ? '🟢 활성' : '⚪ 중지'}</span>
            ${w.is_active ? `<button class="btn btn-sm btn-danger" data-ctx-deactivate-bot="travel_bot" data-ctx-deactivate-watch="${esc(w.watch_id ?? w.id)}" data-ctx-uid="${esc(userId)}">비활성화</button>` : ''}
          </span>
        </div>`).join('') || '<div style="font-size:12px; color:var(--text-muted);">등록된 여행 감시가 없습니다.</div>';
      const kids = ctx.kids_bot || {};
      const profile = kids.profile || {};
      const children = (kids.children || []).map(child =>
        `<div>${botContextValue(child.nickname)} · ${botContextValue(child.birth_date)} · ${botContextValue(child.weight_kg, '체중 미입력')}kg</div>`
      ).join('') || '<div>등록된 자녀가 없습니다.</div>';
      const pregnancy = kids.pregnancy
        ? `${botContextValue(kids.pregnancy.nickname)} · 예정일 ${botContextValue(kids.pregnancy.due_date)}`
        : '임신 프로필 없음';
      const admissionRows = (ctx.admission_bot?.subscribers || []).map(s =>
        `<div>${botContextValue(s.target_grade)} · ${botContextValue(s.target_region)} · ${s.is_active === false || s.alert_enabled === 0 ? '⚪ 중지' : '🟢 활성'}</div>`
      ).join('') || '<div>입시 맞춤 설정이 없습니다.</div>';
      const yolo = ctx.yolo_bot?.profile || {};
      const parents = (ctx.silver_bot?.parents || []).map(p =>
        `<div>${botContextValue(p.alias)} · ${botContextValue(p.sido_code)} ${botContextValue(p.sigungu_name, '')}</div>`
      ).join('') || '<div>등록된 부모 프로필이 없습니다.</div>';
      const chungyak = ctx.chungyak_bot || {};
      const cyProfile = chungyak.profile;
      const cyList = (v) => Array.isArray(v) && v.length ? v.map(x => esc(x)).join(', ') : '-';
      const cyProfileHtml = cyProfile
        ? `<div>거주: <b>${botContextValue(cyProfile.residence_sido)} ${botContextValue(cyProfile.residence_sigungu, '')}</b></div>`
          + `<div>선호 지역: ${cyList(cyProfile.preferred_regions)}</div>`
          + `<div>무주택: ${cyProfile.is_homeless === true ? '예' : cyProfile.is_homeless === false ? '아니오' : '-'}</div>`
          + `<div>최대 분양가: ${botContextValue(cyProfile.max_price_eok)}억 · 희망 면적: ${botContextValue(cyProfile.desired_area_m2)}㎡</div>`
          + `<div>🎯 ${esc(chungyakCustomLine(cyProfile))}</div>`
          + `<div>맞춤 알림: <b>${cyProfile.alert_enabled === false ? 'OFF' : 'ON'}</b></div>`
        : '<div>맞춤 조건 설정이 없습니다.</div>';
      const cySub = chungyak.regular_sub;
      const cySubHtml = cySub
        ? `<div>정기 다이제스트: <b>${cySub.enabled ? 'ON' : 'OFF'}</b></div><div style="font-size:12px; color:var(--text-muted);">${esc(chungyakRegularLine(cySub))}</div>`
        : '<div>정기 다이제스트 미구독</div>';

      const hasData = userBotContextHasData(userId, ctx);
      const sections = [
        ['brief_bot', section('brief_bot', '📈 시황 감시', briefRows + unavailable(brief))],
        ['travel_bot', section('travel_bot', '✈️ 여행 감시·2-Track', travelRows + `<div style="margin-top:6px; color:var(--text-muted);">정기 브리핑: <b>${travel.prefs?.weekly_enabled === false ? 'OFF' : 'ON'}</b> · 특가 감시: <b>${travel.prefs?.drop_paused ? 'PAUSE' : 'ON'}</b></div>` + unavailable(travel))],
        ['kids_bot', section('kids_bot', '👶 키즈 설정', `<div>지역: <b>${botContextValue(profile.default_region)}</b></div><div>알림: 주말 ${profile.alert_weekend_brief === 0 ? 'OFF' : 'ON'} · D-day ${profile.alert_dday_reserve === 0 ? 'OFF' : 'ON'}</div><div>자녀: ${children}</div><div>임신: ${pregnancy}</div><div>활성 복약 타이머: <b>${botContextValue(kids.active_dose_timers, '0')}건</b></div>${unavailable(kids)}`)],
        ['admission_bot', section('admission_bot', '🎓 입시 설정', admissionRows + unavailable(ctx.admission_bot))],
        ['yolo_bot', section('yolo_bot', '🏄 여가 프로필', yolo.archetype ? `<div>아키타입: <b>${botContextValue(yolo.archetype)}</b></div><div>상태: ${botContextValue(yolo.profile_state)}</div>` : '<div>프로필 설정이 없습니다.</div>' + unavailable(ctx.yolo_bot))],
        ['silver_bot', section('silver_bot', '👵 실버케어 부모 프로필', parents + unavailable(ctx.silver_bot))],
        ['chungyak_bot', section('chungyak_bot', '🏠 청약 설정', cyProfileHtml + cySubHtml + unavailable(ctx.chungyak_bot))],
      ];
      const filled = sections.filter(([botId]) => hasData[botId]).map(([, html]) => html);
      const empty = sections.filter(([botId]) => !hasData[botId]).map(([, html]) => html);
      const emptyCount = empty.length;
      card.innerHTML = `
        <div class="drawer-card-title">🤖 서비스별 맞춤 설정 &amp; 감시 현황</div>
        ${filled.length
          ? `<div class="drawer-grid" style="margin-bottom:0;">${filled.join('')}</div>`
          : '<div style="font-size:12px; color:var(--text-muted);">구독 중이거나 설정이 저장된 서비스가 없습니다.</div>'}
        ${emptyCount ? `<details class="ctx-empty-wrap"><summary>미구독·빈 서비스 설정 (${emptyCount}개) 보기</summary>
          <div class="drawer-grid" style="margin-bottom:0;">${empty.join('')}</div>
        </details>` : ''}`;
    }

    // Per-bot "has real data" decision: active subscription OR genuinely stored user data.
    // `available: true` and default travel prefs alone never count as data.
    function userBotContextHasData(userId, ctx) {
      const c = ctx || {};
      const u = (S.users || []).find(x => String(x.telegram_user_id) === String(userId));
      const subs = new Set(((u && u.active_subscriptions) || []).map(s => String(s.bot_id)));
      const subscribed = (...ids) => ids.some(id => subs.has(id));
      const nonEmpty = v => Array.isArray(v) && v.length > 0;
      const brief = c.brief_bot || {};
      const travel = c.travel_bot || {};
      const prefs = travel.prefs || {};
      const kids = c.kids_bot || {};
      const adm = c.admission_bot || {};
      const yolo = c.yolo_bot || {};
      const silver = c.silver_bot || {};
      const cy = c.chungyak_bot || {};
      const kidsProfile = kids.profile && typeof kids.profile === 'object' && Object.keys(kids.profile).length > 0;
      const yoloProfile = yolo.profile && typeof yolo.profile === 'object' && Object.keys(yolo.profile).length > 0;
      return {
        brief_bot: subscribed('brief_bot') || nonEmpty(brief.watches),
        travel_bot: subscribed('travel_bot') || nonEmpty(travel.watches) || prefs.weekly_enabled === false || prefs.drop_paused === true,
        kids_bot: subscribed('kids_bot') || kidsProfile || nonEmpty(kids.children) || !!kids.pregnancy || Number(kids.active_dose_timers || 0) > 0,
        admission_bot: subscribed('admission_bot', 'edu_bot') || nonEmpty(adm.subscribers),
        yolo_bot: subscribed('yolo_bot') || yoloProfile,
        silver_bot: subscribed('silver_bot') || nonEmpty(silver.parents),
        chungyak_bot: subscribed('chungyak_bot') || !!cy.profile || !!cy.regular_sub,
      };
    }

    async function loadUserBotContext(userId, epoch) {
      const card = findUserBotContextCard(userId);
      if (!card || !findUserAccordionItem(userId)?.classList.contains('is-open')) return;
      if (S.userBotContexts[userId]) {
        renderUserBotContext(userId, S.userBotContexts[userId]);
        return;
      }
      card.innerHTML = '<div class="drawer-card-title">🤖 서비스별 맞춤 설정 &amp; 감시 현황</div><div style="font-size:12px; color:var(--text-muted);">불러오는 중...</div>';
      const requestEpoch = epoch ?? (S.userBotContextEpochs[userId] || 0);
      try {
        const result = await req(`/api/platform/users/${encodeURIComponent(userId)}/bot-context`);
        if (S.userBotContextEpochs[userId] !== requestEpoch) return;
        const { user_id: _ignored, ...ctx } = result;
        S.userBotContexts[userId] = ctx;
        if (findUserAccordionItem(userId)?.classList.contains('is-open')) {
          renderUserBotContext(userId, ctx);
        }
      } catch (e) {
        if (S.userBotContextEpochs[userId] !== requestEpoch) return;
        card.innerHTML = `<div class="drawer-card-title">🤖 서비스별 맞춤 설정 &amp; 감시 현황</div><div style="font-size:12px; color:var(--danger);">컨텍스트 로드 실패: ${esc(e.message)}</div>`;
      }
    }

    function initUserBotContextDelegation() {
      document.addEventListener('click', async event => {
        const button = event.target.closest('[data-ctx-deactivate-bot][data-ctx-deactivate-watch][data-ctx-uid]');
        if (!button) return;
        event.stopPropagation();
        const { ctxUid: userId, ctxDeactivateBot: botId, ctxDeactivateWatch: watchId } = button.dataset;
        if (!userId || !botId || !watchId || !confirm('이 맞춤 감시를 비활성화할까요? 사용자에게 알림은 발송되지 않습니다.')) return;
        button.disabled = true;
        try {
          const result = await req(`/api/platform/watches/${encodeURIComponent(botId)}/${encodeURIComponent(watchId)}/deactivate`, { method: 'POST' });
          toast(result.deactivated ? '✅ 맞춤 감시를 비활성화했습니다.' : 'ℹ️ 이미 비활성화된 감시입니다.');
          delete S.userBotContexts[userId];
          S.userBotContextEpochs[userId] = (S.userBotContextEpochs[userId] || 0) + 1;
          loadUserBotContext(userId, S.userBotContextEpochs[userId]);
        } catch (e) {
          button.disabled = false;
          toast(`❌ 비활성화 실패: ${e.message}`);
        }
      });
    }

    async function loadUsers() {
      const q = document.getElementById('userSearch').value.trim();
      const p = new URLSearchParams();
      if (q) p.set('q', q);
      if (S.tierFilter) p.set('tier', S.tierFilter);
      if (S.userStatusFilter) p.set('status', S.userStatusFilter);
      p.set('limit', String(S.userPageLimit));
      p.set('offset', String(S.userPageOffset));
      const epoch = ++S.userLoadEpoch;

      try {
        const [uRes, bRes, reqRes] = await Promise.all([
          req('/api/platform/users?' + p.toString()),
          req('/api/platform/bots'),
          req('/api/platform/upgrade-requests')
        ]);
        // Drop stale responses (a newer search/filter/page request superseded this one)
        if (epoch !== S.userLoadEpoch) return;
        S.users = uRes.users || [];
        S.bots = bRes.bots || [];
        S.upgradeRequests = reqRes.requests || [];
        S.userTotal = Number(uRes.total ?? S.users.length);
        if (S.users.length === 0 && S.userPageOffset > 0 && S.userTotal > 0) {
          // Page emptied (e.g. after delete) -> step back to the last valid page
          S.userPageOffset = Math.max(0, Math.floor((S.userTotal - 1) / S.userPageLimit) * S.userPageLimit);
          return loadUsers();
        }

        updateTierFilterCounts(uRes.tier_counts);
        renderUpgradeRequests(S.upgradeRequests);
        renderUserPagination(S.users.length);

        const container = document.getElementById('userAccordionContainer');
        if (!container) return;

        if (S.users.length === 0) {
          container.innerHTML = '<div style="text-align:center; padding:32px; color:var(--text-muted); background:#fff; border:1px dashed var(--border); border-radius:10px;">해당 조건의 유저가 없습니다.</div>';
          return;
        }

        container.innerHTML = S.users.map(u => {
          const slotShort = u.is_unlimited ? `${u.used_slots}/∞` : `${u.used_slots}/${u.max_slots}`;
          const isBlocked = u.status === 'BLOCKED';
          const dotColor = isBlocked ? '#ef4444' : '#10b981';
          const cleanUname = (u.username || '').trim().replace(/^@/, '');

          const pendingReq = (S.upgradeRequests || []).find(r => r.telegram_user_id === u.telegram_user_id && r.status === 'PENDING');
          const pendingBadge = pendingReq
            ? `<span class="pill" style="background:#fef3c7; color:#b45309; border:1px solid #fcd34d; font-size:11px; font-weight:800; padding:2px 7px;" title="승인 대기 중">🔔 ${esc(pendingReq.requested_tier)}</span>`
            : '';

          const botChips = (u.active_subscriptions || []).map(s => `
            <span class="bot-chip" style="display:inline-flex; align-items:center; gap:4px;">
              <span>${esc(s.icon_emoji)} ${esc(s.bot_name)}</span>
              <button class="btn btn-sm" style="background:#2563eb; color:#fff; border:none; padding:1px 6px; font-size:10.5px; font-weight:700; border-radius:4px; margin-left:2px;" title="이 유저에게 최신 브리핑 즉시 1:1 발송" type="button" data-ui-action="dispatch-bot-to-user" data-uid="${esc(u.telegram_user_id)}" data-bot-id="${esc(s.bot_id)}" data-bot-name="${esc(s.bot_name)}" data-user-name="${esc(u.full_name)}">🚀 발송</button>
              <button type="button" class="bot-chip-del" title="탈퇴 처리" aria-label="탈퇴 처리" data-ui-action="unsub-user" data-uid="${esc(u.telegram_user_id)}" data-bot-id="${esc(s.bot_id)}" data-bot-name="${esc(s.bot_name)}">✕</button>
            </span>
          `).join('');

          const suspChips = (u.suspended_subscriptions || []).map(s => `
            <span class="bot-chip" style="background:#fee2e2; color:#991b1b; border-color:#fca5a5;">
              ⏸️ ${esc(s.icon_emoji)} ${esc(s.bot_name)}
              <button type="button" class="bot-chip-del" title="탈퇴 처리" aria-label="탈퇴 처리" data-ui-action="unsub-user" data-uid="${esc(u.telegram_user_id)}" data-bot-id="${esc(s.bot_id)}" data-bot-name="${esc(s.bot_name)}">✕</button>
            </span>
          `).join('');

          const quickApproveBtn = pendingReq
            ? `<button class="btn btn-sm" style="background:#10b981; color:#fff; font-size:11.5px; font-weight:800; padding:3px 9px; border-radius:6px;" type="button" data-ui-action="approve-upgrade" data-req-id="${esc(pendingReq.id)}" data-user-name="${esc(u.full_name)}" data-requested-tier="${esc(pendingReq.requested_tier)}">✅ 승인</button>`
            : '';

          return `
            <div class="user-accordion-item" data-user-card-id="${esc(u.telegram_user_id)}">
              <!-- 44px Slim 1-Line Row Header -->
              <div class="user-row-header" role="button" tabindex="0" data-ui-action="toggle-user" data-uid="${esc(u.telegram_user_id)}">
                <div class="user-row-left">
                  <span class="user-status-dot" style="background:${dotColor};" title="${isBlocked ? '차단됨' : '정상 가동'}"></span>
                  <span class="user-row-name">${esc(u.full_name)}</span>
                </div>
                <div class="user-row-right">
                  ${tierBadge(u.tier)}
                  <span class="pill" style="background:#f1f5f9; color:#475569; font-size:11px; font-weight:700; border:1px solid #cbd5e1; padding:2px 6px;">구독 ${slotShort}</span>
                  ${pendingBadge}
                  <span class="user-accordion-arrow">▼</span>
                </div>
              </div>

              <!-- Accordion Drawer (Expanded on Click) -->
              <div class="user-row-drawer">
                <div class="drawer-grid">
                  <!-- 식별 및 계정 정보 -->
                  <div class="drawer-card">
                    <div class="drawer-card-title">🆔 계정 및 식별 정보</div>
                    <div style="font-size:12.5px; display:flex; flex-direction:column; gap:4px;">
                      <div>ID: <code style="font-weight:700;">${esc(u.telegram_user_id)}</code> <button type="button" class="btn btn-sm" style="padding:1px 6px; font-size:10.5px; margin-left:4px;" data-ui-action="copy-uid" data-uid="${esc(u.telegram_user_id)}">복사</button></div>
                      <div>사용자명: <b>${cleanUname ? `@${esc(cleanUname)}` : '<span style="color:var(--text-muted); font-weight:normal;">(사용자명 없음)</span>'}</b></div>
                      <div>가입일시: <span style="color:var(--text-muted); font-size:11.5px;">${esc(u.created_at || '-')}</span></div>
                    </div>
                  </div>

                  <!-- 등급 및 슬롯 관리 -->
                  <div class="drawer-card">
                    <div class="drawer-card-title">🏅 회원 등급 및 만료일</div>
                    <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                      <select class="form-select user-tier-select" style="min-width:140px; font-weight:700; font-size:12px; padding:4px 8px;" data-ui-change="change-tier" data-uid="${esc(u.telegram_user_id)}">
                        <option value="WHITE" ${u.tier === 'WHITE' ? 'selected' : ''}>⚪ 화이트 (1슬롯)</option>
                        <option value="GREEN" ${u.tier === 'GREEN' ? 'selected' : ''}>🟢 그린 (3슬롯)</option>
                        <option value="RED" ${u.tier === 'RED' ? 'selected' : ''}>🔴 레드 (5슬롯)</option>
                        <option value="BLACK" ${u.tier === 'BLACK' ? 'selected' : ''}>⚫ 블랙 (무제한)</option>
                      </select>
                      ${quickApproveBtn}
                    </div>
                    <div style="margin-top:6px; font-size:12px; color:var(--text-muted);">
                      유효기한: ${u.tier_expires_at ? `<code>${esc(u.tier_expires_at.slice(0,10))}</code>` : '<span style="font-weight:600;">무기한</span>'}
                    </div>
                  </div>
                </div>

                <!-- 구독 중인 서비스 목록 -->
                <div class="drawer-card" style="margin-bottom:10px;">
                  <div class="drawer-card-title" style="justify-content:space-between;">
                    <span>🤖 구독 중인 정보 서비스 (${slotShort} 슬롯)</span>
                    <button class="btn btn-sm btn-primary" style="padding:2px 8px; font-size:11.5px;" type="button" data-ui-action="add-sub" data-uid="${esc(u.telegram_user_id)}">+ 구독 추가</button>
                  </div>
                  <div style="display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-top:6px;">
                    ${botChips || '<span style="color:var(--text-muted); font-size:12px;">구독 중인 서비스가 없습니다.</span>'}
                    ${suspChips}
                  </div>
                </div>

                <!-- 서비스별 맞춤 설정 및 감시 현황 (drawer open 시 lazy-load) -->
                <div class="drawer-card user-bot-ctx-box" data-ctx-uid="${esc(u.telegram_user_id)}">
                  <div class="drawer-card-title">🤖 서비스별 맞춤 설정 &amp; 감시 현황</div>
                  <div style="font-size:12px; color:var(--text-muted);">드로어를 열면 사용자별 설정을 불러옵니다.</div>
                </div>

                <!-- 관리자 메모 (있을 때만) -->
                ${u.memo ? `
                  <div class="drawer-card" style="margin-bottom:10px; background:#fffbeb; border-color:#fde68a;">
                    <div class="drawer-card-title" style="color:#b45309;">📝 관리자 메모</div>
                    <div style="font-size:12.5px; color:#92400e; white-space:pre-wrap;">${esc(u.memo)}</div>
                  </div>
                ` : ''}

                <!-- 드로어 하단 액션 버튼 바 -->
                <div class="drawer-actions">
                  <button type="button" class="btn btn-sm" data-ui-action="edit-user" data-uid="${esc(u.telegram_user_id)}">✏️ 실명/메모 수정</button>
                  <button type="button" class="btn btn-sm user-history-btn" data-ui-action="user-history" data-uid="${esc(u.telegram_user_id)}">📜 변경·수신 이력</button>
                  <button type="button" class="btn btn-sm btn-danger" data-ui-action="delete-user" data-uid="${esc(u.telegram_user_id)}">🗑️ 회원 삭제</button>
                </div>
              </div>
            </div>
          `;
        }).join('');
      } catch (e) {
        if (epoch === S.userLoadEpoch) toast('유저 목록 로드 오류: ' + e.message);
      } finally {
        hideSplashLoader();
      }
    }

    function renderUpgradeRequests(requests) {
      const wrap = document.getElementById('upgradeRequestsSection');
      if (!wrap) return;

      const allReqs = requests || [];
      const pending = allReqs.filter(r => r.status === 'PENDING');
      const history = allReqs.filter(r => r.status !== 'PENDING');
      updatePendingBadges(pending.length);

      const tierColors = {
        WHITE: { bg: '#f1f5f9', fg: '#475569' },
        GREEN: { bg: '#ecfdf5', fg: '#047857' },
        RED: { bg: '#fef2f2', fg: '#b91c1c' },
        BLACK: { bg: '#0f172a', fg: '#f8fafc' },
      };

      let pendingHtml = '';
      if (pending.length === 0) {
        pendingHtml = `
          <div style="background:var(--surface-sub); border:1px dashed var(--border); border-radius:10px; padding:12px 18px; display:flex; justify-content:space-between; align-items:center; font-size:12.5px; color:var(--text-muted); flex-wrap:wrap; gap:8px;">
            <span>✅ <b>대기 중인 등급 업그레이드 신청이 없습니다.</b></span>
            <span style="font-size:11.5px;">구독에서 신청이 접수되면 이곳에 1-클릭 승인 카드가 즉시 나타납니다.</span>
          </div>
        `;
      } else {
        pendingHtml = `
          <div style="background:linear-gradient(135deg, #fffbeb 0%, #fef3c7 100%); border:1.5px solid #fcd34d; border-radius:12px; padding:16px 20px; box-shadow:0 4px 12px rgba(245, 158, 11, 0.12);">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; flex-wrap:wrap; gap:8px;">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:20px;">🔔</span>
                <span style="font-weight:800; font-size:15px; color:#92400e;">등급 업그레이드 신청 대기</span>
                <span class="pill" style="background:#f59e0b; color:#fff; font-size:11px; padding:2px 8px; font-weight:800;">${pending.length}건 대기</span>
              </div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                <button class="btn btn-sm" style="background:#059669; color:#fff; border-color:#047857; font-weight:800; padding:5px 12px; border-radius:6px; font-size:12px; box-shadow:0 2px 6px rgba(5, 150, 105, 0.2);" type="button" data-ui-action="batch-approve" data-pending-count="${esc(pending.length)}">⚡ ${pending.length}건 전체 일괄 승인</button>
                <span style="font-size:12px; color:#b45309;">👉 클릭 시 등급 즉시 변경 및 축하 알림 발송</span>
              </div>
            </div>
            <div style="display:flex; flex-direction:column; gap:8px;">
              ${pending.map(r => {
                const reqColor = tierColors[r.requested_tier] || { bg: '#ecfdf5', fg: '#047857' };
                return `
                  <div data-req-card-id="${esc(r.id)}" style="background:#ffffff; border:1px solid #fde68a; border-radius:8px; padding:12px 16px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px;">
                    <div>
                      <div style="display:flex; align-items:center; gap:6px;">
                        <span style="font-weight:800; font-size:14.5px;">${esc(r.full_name)}</span>
                        <span style="font-size:12px; color:var(--text-muted);">(ID: <code>${esc(r.telegram_user_id)}</code> ${r.username ? `· @${esc(r.username)}` : ''})</span>
                      </div>
                      <div style="margin-top:5px; font-size:13px; display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                        <span class="pill" style="background:#e2e8f0; color:#475569; font-size:11px;">현재: ${esc(r.current_tier)}</span>
                        <span>➔</span>
                        <span class="pill" style="background:${reqColor.bg}; color:${reqColor.fg}; font-size:11px; font-weight:800; border:1px solid ${reqColor.fg};">신청: ${esc(r.requested_tier)}</span>
                        <span style="font-size:11.5px; color:#94a3b8; margin-left:6px;">접수: <code>${esc(r.requested_at)}</code></span>
                      </div>
                    </div>
                    <div style="display:flex; gap:8px;">
                      <button class="btn btn-sm" style="background:#10b981; color:#fff; border-color:#059669; font-weight:800; padding:6px 16px; border-radius:6px; font-size:13px;" type="button" data-ui-action="approve-upgrade" data-req-id="${esc(r.id)}" data-user-name="${esc(r.full_name)}" data-requested-tier="${esc(r.requested_tier)}">
                        ✅ 즉시 승인
                      </button>
                      <button class="btn btn-sm btn-outline" style="color:#64748b; padding:6px 12px; border-radius:6px; font-size:12px;" type="button" data-ui-action="reject-upgrade" data-req-id="${esc(r.id)}" data-user-name="${esc(r.full_name)}">
                        ✕ 반려
                      </button>
                    </div>
                  </div>
                `;
              }).join('')}
            </div>
          </div>
        `;
      }

      let historyHtml = '';
      if (history.length > 0) {
        historyHtml = `
          <div style="margin-top:12px; background:#ffffff; border:1px solid var(--border); border-radius:10px; padding:12px 18px; box-shadow:0 1px 3px rgba(0,0,0,0.04);">
            <div style="display:flex; justify-content:space-between; align-items:center; cursor:pointer; min-height:44px;" role="button" tabindex="0" data-ui-action="toggle-upgrade-history">
              <div style="display:flex; align-items:center; gap:8px;">
                <span style="font-size:15px;">📜</span>
                <span style="font-weight:700; font-size:13.5px; color:var(--text);">최근 심사 처리 이력 (${history.length}건)</span>
                <span style="font-size:11.5px; color:var(--text-muted);">(승인·반려 완료된 신청 내역)</span>
              </div>
              <span id="upgHistoryArrow" style="font-size:12px; font-weight:700; color:var(--primary); background:var(--surface-sub); padding:3px 8px; border-radius:4px;">펼치기 ▼</span>
            </div>
            <div id="upgHistoryList" style="display:none; margin-top:12px; border-top:1px solid var(--border); padding-top:10px; overflow-x:auto;">
              <table style="width:100%; border-collapse:collapse; font-size:12px;">
                <thead>
                  <tr style="color:var(--text-muted); text-align:left; border-bottom:1px solid var(--border); background:var(--surface-sub);">
                    <th style="padding:8px 10px;">ID</th>
                    <th style="padding:8px 10px;">신청 회원</th>
                    <th style="padding:8px 10px;">신청 등급</th>
                    <th style="padding:8px 10px;">처리 결과</th>
                    <th style="padding:8px 10px;">신청 일시</th>
                    <th style="padding:8px 10px;">심사 완료일시</th>
                    <th style="padding:8px 10px;">심사자</th>
                  </tr>
                </thead>
                <tbody>
                  ${history.map(h => {
                    const isApproved = h.status === 'APPROVED';
                    const badge = isApproved
                      ? '<span class="pill" style="background:#ecfdf5; color:#047857; font-weight:800; border:1px solid #10b981; font-size:11px;">✅ 승인 완료</span>'
                      : '<span class="pill" style="background:#fef2f2; color:#b91c1c; font-weight:800; border:1px solid #ef4444; font-size:11px;">❌ 반려됨</span>';
                    return `
                      <tr style="border-bottom:1px dashed var(--border);">
                        <td style="padding:8px 10px; color:var(--text-muted);">#${h.id}</td>
                        <td style="padding:8px 10px;">
                          <b>${esc(h.full_name)}</b> <span style="color:var(--text-muted); font-size:11px;">(<code>${esc(h.telegram_user_id)}</code>)</span>
                        </td>
                        <td style="padding:8px 10px;">
                          ${esc(h.current_tier)} ➔ <b>${esc(h.requested_tier)}</b>
                        </td>
                        <td style="padding:8px 10px;">${badge}</td>
                        <td style="padding:8px 10px; color:var(--text-muted);"><code>${esc(h.requested_at || '-')}</code></td>
                        <td style="padding:8px 10px; color:var(--text); font-weight:600;"><code>${esc(h.reviewed_at || '-')}</code></td>
                        <td style="padding:8px 10px;"><code style="background:#f1f5f9; padding:2px 6px; border-radius:4px;">${esc(h.reviewed_by || 'ADMIN')}</code></td>
                      </tr>
                    `;
                  }).join('')}
                </tbody>
              </table>
            </div>
          </div>
        `;
      }

      wrap.innerHTML = pendingHtml + historyHtml;
    }

    function toggleUpgradeHistory() {
      const el = document.getElementById('upgHistoryList');
      const arrow = document.getElementById('upgHistoryArrow');
      if (!el) return;
      if (el.style.display === 'none' || el.style.display === '') {
        el.style.display = 'block';
        if (arrow) arrow.textContent = '접기 ▲';
      } else {
        el.style.display = 'none';
        if (arrow) arrow.textContent = '펼치기 ▼';
      }
    }

    function handleApproveBtnClick(btn) {
      const id = btn.dataset.reqId;
      const userName = btn.dataset.userName;
      const requestedTier = btn.dataset.requestedTier;
      approveUpgradeRequest(id, userName, requestedTier);
    }

    function handleRejectBtnClick(btn) {
      const id = btn.dataset.reqId;
      const userName = btn.dataset.userName;
      rejectUpgradeRequest(id, userName);
    }

    async function approveUpgradeRequest(requestId, userName, requestedTier) {
      if (!confirm(`[${userName}] 님의 ${requestedTier} 등급 업그레이드를 승인하시겠습니까?\n승인 시 유저 등급이 즉시 상향되고 텔레그램으로 완료 안내가 자동 발송됩니다.`)) {
        return;
      }
      try {
        await req(`/api/platform/upgrade-requests/${requestId}/approve`, { method: 'POST' });
        toast(`🎉 [${userName}] 님의 ${requestedTier} 등급 승인이 완료되었습니다!`);
        await loadUsers();
      } catch (err) {
        alert('승인 처리 실패: ' + err.message);
        await loadUsers();
      }
    }

    async function rejectUpgradeRequest(requestId, userName) {
      const reason = prompt(`[${userName}] 님의 등급 업그레이드를 반려하시겠습니까?\n반려 사유를 입력하세요 (선택):`, '운영 정책 기준 미달');
      if (reason === null) return;
      try {
        await req(`/api/platform/upgrade-requests/${requestId}/reject`, {
          method: 'POST',
          body: { reason: reason || '운영 정책 기준 미달' }
        });
        toast(`반려 처리되었습니다.`);
        await loadUsers();
      } catch (err) {
        alert('반려 처리 실패: ' + err.message);
        await loadUsers();
      }
    }

    async function changeTier(userId, newTier) {
      const u = S.users.find(x => x.telegram_user_id === userId);
      const limits = { WHITE: 1, GREEN: 3, RED: 5, BLACK: 999999 };
      let mode = 'GRACE';
      if (u && u.used_slots > limits[newTier]) {
        const keep = confirm(`⚠️ [${u.full_name}]님은 현재 ${u.used_slots}개 서비스를 구독 중입니다.\n새 등급 한도(${limits[newTier]}개)를 초과하여 최근 ${limits[newTier]}개만 남기고 나머지를 자동 탈퇴 처리할까요?`);
        mode = keep ? 'KEEP_RECENT' : 'GRACE';
      }
      try {
        await req(`/api/platform/users/${encodeURIComponent(userId)}/tier`, {
          method: 'PUT',
          body: { tier: newTier, downgrade_mode: mode }
        });
        toast(`✅ 등급이 ${newTier}(으)로 변경되었습니다.`);
        loadUsers();
      } catch (e) {
        alert(e.message);
        loadUsers();
      }
    }

    async function unsubUser(userId, botId, botName) {
      if (!confirm(`[${botName}] 구독을 탈퇴(해지) 처리하시겠습니까?`)) return;
      try {
        const res = await req('/api/platform/subscriptions/unsubscribe', {
          method: 'POST',
          body: { telegram_user_id: userId, bot_id: botId }
        });
        toast(res.message);
        loadUsers();
      } catch (e) {
        alert(e.message);
      }
    }

    function openAddSubModal(userId) {
      const u = S.users.find(x => x.telegram_user_id === userId);
      if (!u) return;
      document.getElementById('asUserId').value = userId;
      document.getElementById('addSubLabel').innerHTML = `대상: <b>${esc(u.full_name)}</b> (${tierBadge(u.tier)} · 슬롯 ${u.used_slots}/${u.is_unlimited ? '∞' : u.max_slots})`;
      const infoBots = S.bots.filter(b => b.bot_type === 'INFO');
      document.getElementById('asBotSel').innerHTML = infoBots.map(b =>
        `<option value="${esc(b.bot_id)}">${esc(b.icon_emoji)} ${esc(b.name)} (${esc(b.category)})</option>`
      ).join('');
      document.getElementById('addSubModal').classList.add('open');
    }

    async function confirmAddSub() {
      const uid = document.getElementById('asUserId').value;
      const bid = document.getElementById('asBotSel').value;
      try {
        const res = await req('/api/platform/subscriptions/subscribe', {
          method: 'POST',
          body: { telegram_user_id: uid, bot_id: bid }
        });
        if (!res.success && res.code === 'QUOTA_EXCEEDED') {
          const first = (res.active_subscriptions || [])[0];
          if (first && confirm(`🚫 ${res.message}\n\n기존 [${first.bot_name}]을 탈퇴하고 선택한 서비스로 즉시 교체(Swap)하시겠습니까?`)) {
            await req('/api/platform/subscriptions/swap', {
              method: 'POST',
              body: { telegram_user_id: uid, cancel_bot_id: first.bot_id, new_bot_id: bid }
            });
            closeModal('addSubModal');
            toast('🔄 구독 교체 완료!');
            loadUsers();
            return;
          }
          return;
        }
        closeModal('addSubModal');
        toast(res.message);
        loadUsers();
      } catch (e) {
        alert(e.message);
      }
    }

    function openNewUserModal() {
      document.getElementById('userModalTitle').textContent = '➕ 신규 유저 등록';
      document.getElementById('umId').value = '';
      document.getElementById('umId').disabled = false;
      document.getElementById('umName').value = '';
      document.getElementById('umUsername').value = '';
      document.getElementById('umTier').value = 'WHITE';
      document.getElementById('umExp').value = '';
      document.getElementById('umMemo').value = '';
      document.getElementById('userModal').classList.add('open');
    }

    function openEditUserModal(userId) {
      const u = S.users.find(x => x.telegram_user_id === userId);
      if (!u) return;
      document.getElementById('userModalTitle').textContent = `👤 [${u.full_name}] 유저 관리`;
      document.getElementById('umId').value = u.telegram_user_id;
      document.getElementById('umId').disabled = true;
      document.getElementById('umName').value = u.full_name || '';
      document.getElementById('umUsername').value = u.username ? ('@' + u.username.replace(/^@/, '')) : '';
      document.getElementById('umTier').value = u.tier || 'WHITE';
      document.getElementById('umExp').value = u.tier_expires_at ? u.tier_expires_at.slice(0,10) : '';
      document.getElementById('umMemo').value = u.memo || '';
      document.getElementById('userModal').classList.add('open');
    }

    async function saveUser() {
      const uid = document.getElementById('umId').value.trim();
      const name = document.getElementById('umName').value.trim();
      const uname = document.getElementById('umUsername').value.trim().replace(/^@/, '');
      const tier = document.getElementById('umTier').value;
      const exp = document.getElementById('umExp').value || null;
      const memo = document.getElementById('umMemo').value.trim();

      if (!uid || !name) {
        alert('User ID와 이름은 필수입니다.');
        return;
      }
      try {
        if (!document.getElementById('umId').disabled) {
          await req('/api/platform/users', {
            method: 'POST',
            body: { telegram_user_id: uid, full_name: name, username: uname, tier, tier_expires_at: exp, memo }
          });
        } else {
          await req(`/api/platform/users/${encodeURIComponent(uid)}`, {
            method: 'PUT',
            body: { full_name: name, username: uname, memo }
          });
          await req(`/api/platform/users/${encodeURIComponent(uid)}/tier`, {
            method: 'PUT',
            body: { tier, tier_expires_at: exp, memo }
          });
        }
        closeModal('userModal');
        toast('✅ 유저 정보가 저장되었습니다.');
        loadUsers();
      } catch (e) {
        alert(e.message);
      }
    }

    async function deleteUser(userId) {
      if (!confirm(`유저(${userId})를 삭제하시겠습니까?`)) return;
      try {
        await req(`/api/platform/users/${encodeURIComponent(userId)}`, { method: 'DELETE' });
        toast('🗑️ 삭제되었습니다.');
        loadUsers();
      } catch (e) {
        alert(e.message);
      }
    }

    // =========================================================================
    // TAB 2: 7-BOT MASTER-DETAIL STATUS DASHBOARD & DIRECT BROADCAST
    // =========================================================================
    const FIXED_7_BOT_SLOTS = [
      { id: 'menu_bot', aliases: ['menu_bot', 'portal_bot'], label: '메뉴', emoji: '🧭' },
      { id: 'brief_bot', aliases: ['brief_bot'], label: '시황', emoji: '📈' },
      { id: 'travel_bot', aliases: ['travel_bot'], label: '여행', emoji: '✈️' },
      { id: 'admission_bot', aliases: ['admission_bot', 'edu_bot'], label: '입시', emoji: '🎓' },
      { id: 'silver_bot', aliases: ['silver_bot'], label: '실버', emoji: '👵' },
      { id: 'kids_bot', aliases: ['kids_bot'], label: '키즈', emoji: '👶' },
      { id: 'yolo_bot', aliases: ['yolo_bot'], label: '여가', emoji: '🏄' },
    ];

    let currentBriefingData = {
      bot_id: '',
      preset: '',
      content_html: '',
      inline_keyboard: []
    };

    function getBotStatusSpec(b) {
      if (!b) return { text: '⚪ 미등록', color: 'var(--text-muted)', up: false };
      if (b.is_active === false) return { text: '⚪ 비활성', color: 'var(--text-muted)', up: false };
      if (!b.has_token) return { text: '🟠 토큰 필요', color: 'var(--warning)', up: false };
      if (!b.worker_running) return { text: '🔴 중단됨', color: 'var(--danger)', up: false };
      return { text: '🟢 폴링 정상', color: 'var(--success)', up: true };
    }

    function getBotVisibilitySpec(bot) {
      const visibility = String((bot && bot.visibility) || 'CUSTOM').toUpperCase();
      if (visibility === 'PUBLIC') return { code: 'PUBLIC', label: '🟢 공개 운영' };
      if (visibility === 'WIP') return { code: 'WIP', label: '🚧 준비중·비공개' };
      return { code: 'CUSTOM', label: '⚙️ 기타' };
    }

    let BOT_VIS_FILTER = 'ALL';
    function setBotVisFilter(code) {
      BOT_VIS_FILTER = ['ALL', 'PUBLIC', 'WIP'].includes(code) ? code : 'ALL';
      renderBotMasterStrip();
    }

    function renderBotMasterStrip() {
      const container = document.getElementById('botMasterStrip');
      if (!container) return;

      if (!S.bots || S.bots.length === 0) {
        container.innerHTML = '<div style="grid-column: 1 / -1; text-align:center; padding:20px; color:var(--text-muted);">등록된 서비스가 없습니다.</div>';
        return;
      }

      // Map fixed 7 slots to actual bot objects in DB
      const renderedIds = new Set();
      const slots = FIXED_7_BOT_SLOTS.map(slot => {
        const b = S.bots.find(x => slot.aliases.includes(x.bot_id));
        if (b) renderedIds.add(b.bot_id);
        return { slot, bot: b };
      });

      // Extra dynamic info bots if any
      const extras = S.bots.filter(b => !renderedIds.has(b.bot_id)).map(b => ({
        slot: { id: b.bot_id, aliases: [b.bot_id], label: b.name, emoji: b.icon_emoji || '🤖' },
        bot: b
      }));

      const allItems = [...slots, ...extras];
      const visFilter = BOT_VIS_FILTER;
      const shownItems = visFilter === 'ALL'
        ? allItems
        : allItems.filter(({ bot }) => getBotVisibilitySpec(bot).code === visFilter);
      document.querySelectorAll('[data-bot-vis-filter]').forEach(el => {
        const on = el.dataset.botVisFilter === visFilter;
        el.classList.toggle('active', on);
        el.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      if (!shownItems.length) {
        container.innerHTML = '<div style="grid-column: 1 / -1; text-align:center; padding:12px; color:var(--text-muted);">조건에 맞는 서비스가 없습니다.</div>';
        return;
      }

      container.innerHTML = shownItems.map(({ slot, bot }) => {
        const botId = bot ? bot.bot_id : slot.id;
        const name = bot ? (bot.name || slot.label) : slot.label;
        const emoji = bot ? (bot.icon_emoji || slot.emoji) : slot.emoji;
        const status = getBotStatusSpec(bot);
        const subCount = bot ? Number(bot.active_subscribers || 0) : 0;
        const isSelected = S.selectedBotId === botId;
        const isMenu = bot && bot.bot_type === 'MENU';
        const visibility = getBotVisibilitySpec(bot);

        const dotEmoji = status.up ? '🟢' : (status.text.includes('토큰') ? '🟠' : '🔴');
        const shortLabel = slot.label || (name.length > 4 ? name.slice(0, 4) : name);
        return `
          <button class="bot-master-tile ${isSelected ? 'is-selected' : ''}"
                  data-bot-id="${esc(botId)}"
                  type="button"
                  aria-pressed="${isSelected ? 'true' : 'false'}"
                  data-ui-action="select-bot"
                  title="${esc(name)} (${status.text}, ${isMenu ? '포털' : subCount + '명'})">
            <span class="bot-master-tile-main">
              <span class="bot-master-tile-emoji">${esc(emoji)}</span>
              <span class="bot-master-tile-name">${esc(shortLabel)}</span>
            </span>
            <span class="bot-master-tile-meta">
              <span title="${esc(visibility.code)}">${esc(visibility.label)}</span>
              <span>${dotEmoji}</span>
              <span>${isMenu ? '포털' : `${subCount}명`}</span>
            </span>
          </button>
        `;
      }).join('');
    }

    async function selectBot(botId) {
      if (!botId) return;
      S.selectedBotId = botId;

      // Update active tile highlight
      document.querySelectorAll('.bot-master-tile').forEach(el => {
        const matches = el.getAttribute('data-bot-id') === botId;
        el.classList.toggle('is-selected', matches);
        el.setAttribute('aria-pressed', matches ? 'true' : 'false');
      });

      renderBotDetailInspector(botId);
      await loadInlineBriefingPreview(botId);
    }

    function renderBotDetailInspector(botId) {
      const inspector = document.getElementById('botDetailInspector');
      if (!inspector) return;

      const bot = S.bots.find(b => b.bot_id === botId);
      if (!bot) {
        inspector.innerHTML = `<div style="text-align:center; padding:24px; color:var(--text-muted);">선택된 서비스 정보를 찾을 수 없습니다 (${esc(botId)}).</div>`;
        return;
      }

      const status = getBotStatusSpec(bot);
      const visibility = getBotVisibilitySpec(bot);
      const isMenu = bot.bot_type === 'MENU';
      const uname = bot.telegram_username ? `@${esc(bot.telegram_username)}` : '토큰 미설정';
      const subBadge = isMenu
        ? `<span class="badge" style="background:#dbeafe; color:#1e40af; font-size:12px; padding:3px 8px; border-radius:6px; font-weight:700;">🧭 가입·안내 통합 포털 허브</span>`
        : `<span class="badge" style="background:#dbeafe; color:#1e40af; font-size:12px; padding:3px 8px; border-radius:6px; font-weight:700;">👥 활성 구독자 ${bot.active_subscribers || 0}명</span>`;

      inspector.innerHTML = `
        <div class="bot-inspector-header">
          <div style="display:flex; align-items:center; gap:10px; min-width:0;">
            <span style="font-size:26px; flex-shrink:0;">${esc(bot.icon_emoji)}</span>
            <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
              <h3 style="font-size:16px; font-weight:800; margin:0;">${esc(bot.name)}</h3>
              <span style="font-size:12px; font-weight:700; color:var(--primary);">${uname}</span>
              <span style="font-size:12px; font-weight:700; color:${status.color};">${esc(status.text)}</span>
              <span class="badge" data-bot-visibility="${esc(visibility.code)}" style="font-size:12px; font-weight:700;">${esc(visibility.label)}</span>
              ${subBadge}
            </div>
          </div>
          <div class="bot-inspector-actions">
            <button type="button" class="btn btn-sm btn-primary btn-dispatch-center" data-ui-action="open-briefing" data-bot-id="${esc(bot.bot_id)}">
              🚀 ${isMenu ? '포털 카탈로그' : '정규 브리핑'} 발송 센터
            </button>
            <button type="button" class="btn btn-sm btn-dark" data-ui-action="open-sim" data-bot-id="${esc(bot.bot_id)}">
              🧪 시뮬레이터
            </button>
            <button type="button" class="btn btn-sm" data-ui-action="edit-bot" data-bot-id="${esc(bot.bot_id)}">
              ⚙️ 서비스 설정
            </button>
            ${bot.bot_id === 'chungyak_bot' ? `<a class="btn btn-sm" href="/chungyak/calendar" target="_blank" rel="noopener noreferrer" style="min-height:44px; display:inline-flex; align-items:center;">📅 청약 캘린더</a>` : ''}
          </div>
        </div>

        <!-- 📄 Inline Live Briefing Preview Section -->
        <details class="bot-preview-details" ${window.matchMedia && window.matchMedia('(max-width: 768px)').matches ? '' : 'open'}>
          <summary>📄 [${esc(bot.name)}] 실시간 브리핑 미리보기</summary>
          <div id="botInlinePresetBar" style="display:flex; gap:6px; align-items:center; flex-wrap:wrap; margin-bottom:8px;">
            <span style="font-size:12px; color:var(--text-muted);">프리셋 로딩 중...</span>
          </div>
          <div id="botInlinePreviewBox" class="bot-inline-preview">
            <div style="text-align:center; padding:24px; color:var(--text-muted);">실시간 콘텐츠를 불러오는 중입니다...</div>
          </div>
          <div id="botInlinePreviewButtons" style="display:flex; flex-wrap:wrap; gap:6px; margin-top:8px;"></div>
        </details>
      `;
    }

    async function loadInlineBriefingPreview(botId, presetId = null) {
      const pBox = document.getElementById('botInlinePresetBar');
      const box = document.getElementById('botInlinePreviewBox');
      const bBox = document.getElementById('botInlinePreviewButtons');
      if (!box) return;

      const currentReqVer = ++S.previewRequestVersion;

      try {
        // Fetch presets
        const pRes = await req(`/api/platform/bots/${botId}/presets`);
        if (currentReqVer !== S.previewRequestVersion || S.selectedBotId !== botId) return;

        const presets = pRes.presets || [];
        const activePreset = presetId || (presets[0] ? presets[0].id : null);

        if (pBox) {
          pBox.innerHTML = presets.length > 0 ? presets.map(p => `
            <button type="button" class="btn btn-xs ${p.id === activePreset ? 'btn-primary' : 'btn-outline'}"
                    data-ui-action="inline-preview" data-bot-id="${esc(botId)}" data-preset-id="${esc(p.id)}">
              ${esc(p.label)}
            </button>
          `).join('') : '<span style="font-size:11.5px; color:var(--text-muted);">(기본 템플릿)</span>';
        }

        // Fetch live preview content
        const payload = activePreset ? { preset: activePreset } : {};
        const prevRes = await req(`/api/platform/bots/${botId}/preview`, {
          method: 'POST',
          body: payload
        });
        if (currentReqVer !== S.previewRequestVersion || S.selectedBotId !== botId) return;

        currentBriefingData = {
          bot_id: botId,
          preset: activePreset || '',
          content_html: prevRes.content_html || '',
          inline_keyboard: prevRes.inline_keyboard || []
        };

        box.innerHTML = prevRes.content_html || '<span style="color:var(--text-muted);">미리보기 내용이 없습니다.</span>';

        if (bBox) {
          const kb = prevRes.inline_keyboard || [];
          bBox.innerHTML = kb.flatMap(row => row.map(btn => `
            <span class="btn btn-xs" style="background:#e2e8f0; color:#334155; border:1px solid #cbd5e1; pointer-events:none;">
              ${esc(btn.text)}
            </span>
          `)).join('');
        }
      } catch (e) {
        if (currentReqVer !== S.previewRequestVersion || S.selectedBotId !== botId) return;
        box.innerHTML = `<span style="color:var(--danger);">미리보기 생성 실패: ${esc(e.message)}</span>`;
        if (bBox) bBox.innerHTML = '';
      }
    }

    async function loadBots() {
      try {
        const res = await req('/api/platform/bots');
        S.bots = res.bots || [];

        // Reconcile selectedBotId: preserve if in list, fallback to brief_bot or first bot
        const botIds = S.bots.map(b => b.bot_id);
        if (!S.selectedBotId || !botIds.includes(S.selectedBotId)) {
          if (botIds.includes('brief_bot')) {
            S.selectedBotId = 'brief_bot';
          } else {
            const firstActive = S.bots.find(b => b.is_active !== false);
            S.selectedBotId = firstActive ? firstActive.bot_id : (botIds[0] || null);
          }
        }

        renderBotMasterStrip();
        if (S.selectedBotId) {
          await selectBot(S.selectedBotId);
        }
      } catch (e) {
        toast('서비스 목록 로드 실패: ' + e.message);
      }
      loadSchedules();
    }

    // =====================================================================
    // ⏰ 자동 실행 주기 관리 (cron 0=일 .. 6=토)
    // =====================================================================
    const SCH = { data: null, drafts: {}, previews: {}, previewTimers: {}, pendingMigration: null, lastStatus: {}, selectedTaskId: null, showAllTasks: false };
    const SCH_DOW_LABELS = ['일', '월', '화', '수', '목', '금', '토'];
    const SCH_PRESETS = [
      { id: 'basic3', label: '기본 3회 (07:30·12:30·18:30)', times: ['07:30', '12:30', '18:30'] },
      { id: 'every4h', label: '4시간 간격', times: ['07:30', '11:30', '15:30', '19:30'] },
      { id: 'every2h', label: '2시간 간격 (7회)', times: ['08:00', '10:00', '12:00', '14:00', '16:00', '18:00', '20:00'] },
    ];
    const SCH_NL = String.fromCharCode(10);

    async function schedReq(url, opts = {}) {
      const headers = { 'Content-Type': 'application/json' };
      const token = (localStorage.getItem('admin_api_token') || new URLSearchParams(window.location.search).get('token') || new URLSearchParams(window.location.search).get('admin_token') || '').trim();
      if (token) headers['X-Admin-Token'] = token;
      const res = await fetch(url, { method: opts.method || 'GET', headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
      if (res.status === 401) {
        showAdminLoginGate('로그인이 만료되었거나 인증이 필요합니다. 다시 로그인해 주세요.');
      }
      const data = await res.json().catch(() => ({}));
      return { ok: res.ok, status: res.status, data };
    }

    async function loadSchedules() {
      const list = document.getElementById('schedTaskList');
      if (!list) return;
      try {
        const r = await schedReq('/api/platform/schedules');
        if (!r.ok) throw new Error(r.data.detail || ('HTTP ' + r.status));
        SCH.data = r.data;
        SCH.drafts = {};
        SCH.previews = {};
        (r.data.tasks || []).forEach(t => {
          if (t.editable) SCH.drafts[t.task_id] = JSON.parse(JSON.stringify(t.config));
        });
        renderScheduleBanner();
        renderScheduleCards();
      } catch (e) {
        list.innerHTML = `<div class="sched-banner err" style="grid-column: 1 / -1;">실행 주기 로드 실패: ${esc(e.message)}</div>`;
      }
    }

    function renderScheduleBanner() {
      const box = document.getElementById('schedStatusBanner');
      const d = SCH.data;
      if (!box || !d) return;
      const parts = [];
      if (d.db_backup_protected) parts.push('<div class="sched-banner ok">🛡️ 04:00 DB 백업 보호됨 (관리 블록 밖 라인은 그대로 유지)</div>');
      if (d.crontab_status !== 'OK') {
        parts.push('<div class="sched-banner err">⛔ CRONTAB_UNAVAILABLE: 이 서버에서는 OS crontab을 읽거나 쓸 수 없습니다. 미리보기만 가능하며 저장되지 않습니다.</div>');
      }
      if (d.diverged) {
        parts.push('<div class="sched-banner err">🚨 DIVERGED: 이전 동기화에서 crontab과 DB가 어긋났습니다. 서버 crontab을 수동 점검하기 전까지 저장이 차단됩니다.</div>');
      }
      if (d.migration_state === 'MIGRATION_CONFLICT') {
        parts.push(`<div class="sched-banner err">⛔ MIGRATION_CONFLICT: ${esc(d.conflict_reason || '관리 마커 손상')} — 자동 덮어쓰기를 거부합니다.</div>`);
      } else if (d.migration_state === 'MIGRATION_REQUIRED') {
        const lines = (d.unmanaged_task_lines || []).map(u => u.line).join(SCH_NL);
        parts.push(`<div class="sched-banner warn">📦 MIGRATION_REQUIRED: 관리되지 않은 기존 cron ${(d.unmanaged_task_lines || []).length}줄이 있습니다. 첫 저장 시 현재 운영 시각 그대로 관리 블록으로 편입됩니다.<pre class="sched-pre">${esc(lines)}</pre></div>`);
      } else if (d.sync_state === 'DRIFT') {
        parts.push('<div class="sched-banner warn">⚠️ crontab 관리 블록이 DB 설정과 다릅니다 (DRIFT).</div>');
      }
      (d.policy_warnings || []).forEach(w => parts.push(`<div class="sched-banner warn">⚠️ ${esc(w)}</div>`));
      if (SCH.pendingMigration) {
        const pm = SCH.pendingMigration;
        parts.push(`<div class="sched-banner warn">🔁 [${esc(pm.taskId)}] 저장 전 기존 크론 편입 승인이 필요합니다.<pre class="sched-pre">${esc((pm.diff || []).join(SCH_NL))}</pre><button type="button" class="btn btn-primary sched-touch" data-ui-action="sched-save" data-task-id="${esc(pm.taskId)}" data-migrate="1">기존 크론 편입 후 저장</button> <button type="button" class="btn sched-touch" data-ui-action="sched-cancel-migration">취소</button></div>`);
      }
      box.innerHTML = parts.join('');
    }

    function renderScheduleCards() {
      const list = document.getElementById('schedTaskList');
      const d = SCH.data;
      if (!list || !d) return;
      const tasks = d.tasks || [];
      const editable = tasks.filter(t => t.editable);
      const readonly = tasks.filter(t => !t.editable);
      const validIds = editable.map(t => t.task_id).concat(readonly.length ? ['ReadOnlyDualPath'] : []);
      if (!validIds.includes(SCH.selectedTaskId)) SCH.selectedTaskId = validIds[0] || null;
      const sel = SCH.selectedTaskId;
      const shownEditable = SCH.showAllTasks ? editable : editable.filter(t => t.task_id === sel);
      const showReadonly = readonly.length && (SCH.showAllTasks || sel === 'ReadOnlyDualPath');
      const selTask = editable.find(t => t.task_id === sel);
      const selLabel = selTask ? selTask.label : (sel === 'ReadOnlyDualPath' ? '시황 (읽기 전용)' : '-');
      const toggleBar = validIds.length > 1 ? `<div class="sched-toggle-bar" style="grid-column: 1 / -1;">
          <span class="sched-toggle-note">${SCH.showAllTasks ? `전체 ${validIds.length}개 태스크 표시 중` : `✏️ 선택: ${esc(selLabel)} · 위 요약표에서 다른 작업을 누르세요`}</span>
          <button type="button" class="btn btn-sm" data-sched-toggle-all="1" aria-pressed="${SCH.showAllTasks ? 'true' : 'false'}">${SCH.showAllTasks ? '🎯 선택만 보기' : '📂 전체 태스크 펼치기'}</button>
        </div>` : '';
      let html = toggleBar + shownEditable.map(t => renderScheduleEditor(t)).join('');
      if (showReadonly) html += renderScheduleReadOnly(readonly);
      list.innerHTML = html;
      shownEditable.forEach(t => renderSchedulePreview(t.task_id));
      renderScheduleSummary();
    }

    // "전체 태스크 펼치기 / 선택만 보기" toggle (data-sched-toggle-all, delegated)
    function schedToggleShowAll() {
      SCH.showAllTasks = !SCH.showAllTasks;
      renderScheduleCards();
    }

    // Normalized draft-vs-loaded comparison (key order independent)
    function schedIsDirty(t) {
      if (!t || !t.editable) return false;
      const d = SCH.drafts[t.task_id];
      if (!d || !t.config) return false;
      const norm = c => JSON.stringify({
        enabled: !!c.enabled,
        times_kst: (c.times_kst || []).slice().sort(),
        days_mode: c.days_mode || '',
        weekdays: (c.weekdays || []).slice().sort((a, b) => a - b),
      });
      return norm(d) !== norm(t.config);
    }

    // Status chips per task: global crontab state + per-task source/save result + dirty draft
    function schedTaskStates(t) {
      const d = SCH.data || {};
      const out = [];
      if (!t.editable) out.push(['READ_ONLY', '']);
      if (d.crontab_status && d.crontab_status !== 'OK') out.push(['CRONTAB_UNAVAILABLE', 'err']);
      if (d.migration_state === 'MIGRATION_CONFLICT') out.push(['MIGRATION_CONFLICT', 'err']);
      else if (d.migration_state === 'MIGRATION_REQUIRED' && (t.source === 'CRONTAB_UNMANAGED' || !t.editable)) out.push(['MIGRATION_REQUIRED', 'warn']);
      if (d.sync_state === 'DRIFT') out.push(['DRIFT', 'warn']);
      if (d.diverged || SCH.lastStatus[t.task_id] === 'SYNC_FAILED') out.push(['SYNC_FAILED', 'err']);
      if (schedIsDirty(t)) out.push(['dirty', 'warn']);
      if (!out.length) out.push(['OK', 'ok']);
      return out;
    }

    function renderScheduleSummary() {
      const box = document.getElementById('schedSummary');
      const d = SCH.data;
      if (!box) return;
      const tasks = (d && d.tasks) || [];
      if (!tasks.length) { box.innerHTML = ''; return; }
      const rows = tasks.map(t => {
        const cfg = (t.editable && SCH.drafts[t.task_id]) || t.config || {};
        const enabled = t.editable ? (cfg.enabled ? 'ON' : 'OFF') : '읽기 전용';
        const next = (t.next_runs_kst && t.next_runs_kst.length) ? t.next_runs_kst[0] : '-';
        const states = schedTaskStates(t).map(([label, cls]) =>
          `<span class="sched-badge ${esc(cls)}">${label === 'dirty' ? '✏️ 미저장(dirty)' : esc(label)}</span>`).join(' ');
        const focusId = t.editable ? t.task_id : 'ReadOnlyDualPath';
        return { t, enabled, next, states, focusId };
      });
      box.innerHTML = `
        <table class="sched-summary-table" aria-label="자동 실행 주기 요약">
          <thead><tr><th>작업명</th><th>서비스</th><th>활성</th><th>다음 실행</th><th>상태</th></tr></thead>
          <tbody>${rows.map(r => `
            <tr class="sched-summary-row${r.focusId === SCH.selectedTaskId ? ' sched-selected' : ''}" data-sched-focus="${esc(r.focusId)}" tabindex="0">
              <td>${esc(r.t.label)}</td><td>${esc(r.t.bot_id || '-')}</td><td>${esc(r.enabled)}</td>
              <td>${esc(r.next)}</td><td>${r.states}</td>
            </tr>`).join('')}</tbody>
        </table>
        <div class="sched-summary-cards">${rows.map(r => `
          <button type="button" class="sched-summary-card${r.focusId === SCH.selectedTaskId ? ' sched-selected' : ''}" data-sched-focus="${esc(r.focusId)}">
            <span><b>${esc(r.t.label)}</b><br><span class="hist-meta">${esc(r.t.bot_id || '-')} · ${esc(r.enabled)} · 다음 ${esc(r.next)}</span></span>
            <span>${r.states}</span>
          </button>`).join('')}</div>`;
    }

    function focusScheduleTask(id) {
      if (id && id !== SCH.selectedTaskId) {
        SCH.selectedTaskId = id;
        renderScheduleCards();
      }
      const card = document.getElementById(id === 'ReadOnlyDualPath' ? 'schedReadOnlyDualPath' : 'schedTask-' + id);
      if (!card) return;
      document.querySelectorAll('#schedTaskList .sched-task.sched-focus').forEach(el => el.classList.remove('sched-focus'));
      card.classList.add('sched-focus');
      if (card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    function renderScheduleEditor(t) {
      const id = t.task_id;
      const dr = SCH.drafts[id] || t.config;
      const featured = id === 'travel_watches';
      const srcBadge = t.source === 'CATALOG_DEFAULT' ? '<span class="sched-badge warn">미등록</span>' : (t.source === 'CRONTAB_UNMANAGED' ? '<span class="sched-badge warn">기존 cron</span>' : '<span class="sched-badge ok">관리 중</span>');
      const presets = featured ? `<div class="sched-row"><div class="sched-row-label">프리셋</div>${SCH_PRESETS.map(p => `<button type="button" class="sched-chip" data-ui-action="sched-preset" data-task-id="${esc(id)}" data-preset-id="${esc(p.id)}">${esc(p.label)}</button>`).join('')}</div>` : '';
      const modes = [['DAILY', '매일'], ['WEEKDAYS', '평일'], ['CUSTOM', '직접 요일']];
      const modeChips = modes.map(m => `<button type="button" class="sched-chip ${dr.days_mode === m[0] ? 'active' : ''}" data-ui-action="sched-days" data-task-id="${esc(id)}" data-days-mode="${esc(m[0])}">${m[1]}</button>`).join('');
      const dowChips = dr.days_mode === 'CUSTOM' ? `<div class="sched-row">${SCH_DOW_LABELS.map((lbl, dow) => `<button type="button" class="sched-chip ${(dr.weekdays || []).includes(dow) ? 'active' : ''}" data-ui-action="sched-weekday" data-task-id="${esc(id)}" data-dow="${esc(dow)}">${lbl}</button>`).join('')}</div>` : '';
      const timeChips = (dr.times_kst || []).map(tm => `<span class="sched-chip sched-time-chip">${esc(tm)}<button type="button" class="sched-time-del" aria-label="${esc(tm)} 삭제" data-ui-action="sched-remove-time" data-task-id="${esc(id)}" data-time="${esc(tm)}">✕</button></span>`).join('') || '<span class="sched-msg-warn">실행 시각이 없습니다.</span>';
      return `<div class="sched-task ${featured ? 'sched-featured' : ''}" id="schedTask-${id}">
        <div class="sched-task-head">
          <div class="sched-task-title">${featured ? '⭐ ' : ''}${esc(t.label)} ${srcBadge}</div>
          <button type="button" class="sched-switch ${dr.enabled ? 'on' : 'off'}" data-ui-action="sched-toggle" data-task-id="${esc(id)}" aria-pressed="${dr.enabled ? 'true' : 'false'}">${dr.enabled ? 'ON' : 'OFF'}</button>
        </div>
        <div class="card-desc">${esc(t.description)}</div>
        ${presets}
        <div class="sched-row"><div class="sched-row-label">요일</div>${modeChips}</div>
        ${dowChips}
        <div class="sched-row"><div class="sched-row-label">실행 시각 (KST)</div>${timeChips}</div>
        <div class="sched-row">
          <input type="time" class="form-input sched-time-input" id="schedTimeInput-${id}" step="60" />
          <button type="button" class="btn sched-touch" data-ui-action="sched-add-time" data-task-id="${esc(id)}">➕ 시각 추가</button>
        </div>
        <div class="sched-row">
          <button type="button" class="btn sched-touch" data-ui-action="sched-preview" data-task-id="${esc(id)}">👁️ 미리보기</button>
          <button type="button" class="btn btn-primary sched-touch" data-ui-action="sched-save" data-task-id="${esc(id)}" data-migrate="0" ${SCH.data && SCH.data.crontab_status !== 'OK' ? 'disabled title="CRONTAB_UNAVAILABLE"' : ''}>💾 저장</button>
        </div>
        <div class="sched-preview" id="schedPreview-${id}"></div>
      </div>`;
    }

    function renderScheduleReadOnly(tasks) {
      const rows = tasks.map(t => {
        const exprs = (t.live_cron_exprs && t.live_cron_exprs.length) ? t.live_cron_exprs : t.cron_exprs;
        const badge = t.mismatch ? '<span class="sched-badge warn">기본값과 불일치</span>' : '<span class="sched-badge ok">일치</span>';
        const warn = (t.policy_warnings || []).map(w => `<div class="sched-msg-warn">⚠️ ${esc(w)}</div>`).join('');
        return `<div style="margin:8px 0; min-width:0;">
          <div style="font-weight:800; font-size:13px;">${esc(t.label)} ${badge}</div>
          <div class="card-desc">${esc(t.internal_scheduler_note)}</div>
          <pre class="sched-pre">${esc((exprs || []).join(SCH_NL) || '(OS cron 미등록)')}</pre>
          ${warn}
        </div>`;
      }).join('');
      return `<div class="sched-task sched-readonly" id="schedReadOnlyDualPath">
        <div class="sched-task-head"><div class="sched-task-title">📈 시황 (읽기 전용 · 이중 경로)</div><span class="sched-badge">READ_ONLY_DUAL_PATH</span></div>
        <div class="card-desc">시황 서비스는 내부 데몬(multibot.service)과 OS cron fallback이 함께 동작합니다. 이 화면에서는 OS cron만 단독으로 끄거나 시간을 변경할 수 없습니다.</div>
        ${rows}
      </div>`;
    }

    function schedDraft(id) {
      return SCH.drafts[id];
    }

    function schedChanged(id) {
      const card = document.getElementById('schedTask-' + id);
      const t = (SCH.data.tasks || []).find(x => x.task_id === id);
      if (card && t) card.outerHTML = renderScheduleEditor(t);
      renderScheduleSummary();
      clearTimeout(SCH.previewTimers[id]);
      SCH.previewTimers[id] = setTimeout(() => schedPreview(id), 300);
    }

    function schedToggle(id) { const d = schedDraft(id); d.enabled = !d.enabled; schedChanged(id); }
    function schedApplyPreset(id, presetId) {
      const p = SCH_PRESETS.find(x => x.id === presetId);
      if (!p) return;
      schedDraft(id).times_kst = p.times.slice();
      schedChanged(id);
    }
    function schedSetDays(id, mode) {
      const d = schedDraft(id);
      d.days_mode = mode;
      if (mode === 'DAILY') d.weekdays = [0, 1, 2, 3, 4, 5, 6];
      else if (mode === 'WEEKDAYS') d.weekdays = [1, 2, 3, 4, 5];
      else if (!d.weekdays || !d.weekdays.length || d.weekdays.length === 7) d.weekdays = [1, 2, 3, 4, 5];
      schedChanged(id);
    }
    function schedToggleWeekday(id, dow) {
      const d = schedDraft(id);
      const set = new Set(d.weekdays || []);
      if (set.has(dow)) set.delete(dow); else set.add(dow);
      d.weekdays = Array.from(set).sort((a, b) => a - b);
      schedChanged(id);
    }
    function schedRemoveTime(id, tm) {
      const d = schedDraft(id);
      d.times_kst = (d.times_kst || []).filter(x => x !== tm);
      schedChanged(id);
    }
    function schedAddTime(id) {
      const input = document.getElementById('schedTimeInput-' + id);
      const v = (input && input.value || '').slice(0, 5);
      if (!/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(v)) { toast('HH:MM 형식의 시각을 입력하세요.'); return; }
      const d = schedDraft(id);
      const set = new Set(d.times_kst || []);
      set.add(v);
      d.times_kst = Array.from(set).sort();
      schedChanged(id);
    }

    async function schedPreview(id) {
      const d = schedDraft(id);
      if (!d) return;
      const r = await schedReq('/api/platform/schedules/preview', { method: 'POST', body: { task_id: id, enabled: !!d.enabled, times_kst: d.times_kst || [], days_mode: d.days_mode, weekdays: d.weekdays || [], count: 3 } });
      SCH.previews[id] = r.data;
      renderSchedulePreview(id);
    }

    function renderSchedulePreview(id) {
      const box = document.getElementById('schedPreview-' + id);
      const p = SCH.previews[id];
      if (!box) return;
      if (!p) {
        const t = (SCH.data.tasks || []).find(x => x.task_id === id);
        if (!t) { box.innerHTML = ''; return; }
        box.innerHTML = `<div><b>현재 cron</b><pre class="sched-pre">${esc((t.cron_lines || []).join(SCH_NL) || '(없음)')}</pre></div>
          <div><b>다음 실행 (KST)</b>: ${t.next_runs_kst && t.next_runs_kst.length ? t.next_runs_kst.map(esc).join(' · ') : '없음 (OFF)'}</div>`;
        return;
      }
      const errs = (p.errors || []).map(e => `<div class="sched-msg-err">⛔ ${esc(typeof e === 'string' ? e : JSON.stringify(e))}</div>`).join('');
      const detailErrs = Array.isArray(p.detail) ? p.detail.map(e => `<div class="sched-msg-err">⛔ ${esc(e.msg || JSON.stringify(e))}</div>`).join('') : '';
      const warns = (p.warnings || []).map(w => `<div class="sched-msg-warn">⚠️ ${esc(w)}</div>`).join('');
      box.innerHTML = `${errs}${detailErrs}${warns}
        <div><b>생성될 cron</b><pre class="sched-pre">${esc((p.cron_lines || []).join(SCH_NL) || '(없음)')}</pre></div>
        <div><b>다음 실행 3회 (KST)</b>: ${p.next_runs_kst && p.next_runs_kst.length ? p.next_runs_kst.map(esc).join(' · ') : '없음'}</div>`;
    }

    async function schedSave(id, confirmMigration) {
      const d = schedDraft(id);
      if (!d) return;
      const r = await schedReq('/api/platform/schedules/' + encodeURIComponent(id), { method: 'PUT', body: { enabled: !!d.enabled, times_kst: d.times_kst || [], days_mode: d.days_mode, weekdays: d.weekdays || [], confirm_migration: !!confirmMigration } });
      const st = (r.data && r.data.status) || ('HTTP ' + r.status);
      if (r.status === 200 && st === 'APPLIED') {
        SCH.pendingMigration = null;
        delete SCH.lastStatus[id];
        toast('✅ 실행 주기 저장 완료 (즉시 실행·발송 없음)');
        await loadSchedules();
        return;
      }
      if (st === 'MIGRATION_REQUIRED') {
        SCH.pendingMigration = { taskId: id, diff: r.data.diff || [] };
        renderScheduleBanner();
        toast('📦 기존 크론 편입 승인이 필요합니다.');
        return;
      }
      SCH.lastStatus[id] = st;
      renderScheduleSummary();
      SCH.previews[id] = r.data;
      renderSchedulePreview(id);
      const msg = (r.data && (r.data.errors || []).join(' / ')) || (r.data && typeof r.data.detail === 'string' ? r.data.detail : '');
      toast('⛔ 저장 실패 [' + st + '] ' + msg);
    }

    // ---------------------------------------------------------------------
    // 🎯 Dispatch Studio: targeting / editing / async progress
    //   New elements use data-* + delegated addEventListener (no inline handlers), esc() for all values.
    // ---------------------------------------------------------------------
    const BF = { retry: null, edited: false, pollTimer: null, previewSeq: 0, previewTimer: null };
    const TG_ALLOWED_TAGS = new Set(['B', 'STRONG', 'I', 'EM', 'U', 'INS', 'S', 'STRIKE', 'DEL', 'CODE', 'PRE', 'A', 'BLOCKQUOTE']);
    const TG_DROP_TAGS = new Set(['SCRIPT', 'STYLE', 'IFRAME', 'OBJECT', 'EMBED', 'TEMPLATE', 'NOSCRIPT', 'SVG', 'MATH', 'LINK', 'META']);

    function isSafeTgHref(href) {
      const h = String(href || '').trim().toLowerCase();
      return h.indexOf('http://') === 0 || h.indexOf('https://') === 0 || h.indexOf('tg://') === 0;
    }

    // Strict Telegram allowlist sanitizer: unknown tags are unwrapped (text kept), dangerous tags dropped,
    // every attribute removed except a safe http(s)/tg href on <a>. Parsing happens in an inert <template>.
    function sanitizeTelegramHtml(raw) {
      const tpl = document.createElement('template');
      tpl.innerHTML = String(raw || '');
      const out = document.createElement('div');
      const walk = (src, dst) => {
        Array.from(src.childNodes).forEach(n => {
          if (n.nodeType === 3) { dst.appendChild(document.createTextNode(n.nodeValue)); return; }
          if (n.nodeType !== 1) return;
          const tag = String(n.tagName || '').toUpperCase();
          if (TG_DROP_TAGS.has(tag)) return;
          if (!TG_ALLOWED_TAGS.has(tag)) { walk(n, dst); return; }
          const el = document.createElement(tag.toLowerCase());
          if (tag === 'A') {
            const href = n.getAttribute('href') || '';
            if (isSafeTgHref(href)) {
              el.setAttribute('href', href.trim());
              el.setAttribute('target', '_blank');
              el.setAttribute('rel', 'noopener noreferrer');
            }
          }
          walk(n, el);
          dst.appendChild(el);
        });
      };
      walk(tpl.content, out);
      return out.innerHTML;
    }

    // Telegram-safe outbound HTML (sanitized; browser-only entities like &nbsp; normalized to numeric form).
    function telegramOutboundHtml(raw) {
      return sanitizeTelegramHtml(raw)
        .split(' target="_blank" rel="noopener noreferrer"').join('')
        .split('&nbsp;').join('&#160;');
    }

    function bfSelectedTiers() {
      return Array.from(document.querySelectorAll('#bfTierBox [data-bf-tier]')).filter(c => c.checked).map(c => c.value);
    }

    function bfTargetMode() {
      const r = document.querySelector('input[name="bfTargetMode"]:checked');
      return r ? r.value : 'all';
    }

    function bfTargetPayload() {
      if (BF.retry) {
        return {
          source_job_id: BF.retry.sourceJobId,
          target_chat_ids: BF.retry.targetChatIds,
          include_unknown: !!BF.retry.includeUnknown,
        };
      }
      if (bfTargetMode() === 'tiers') return { target_tiers: bfSelectedTiers() };
      return {};
    }

    function scheduleTargetPreview() {
      clearTimeout(BF.previewTimer);
      BF.previewTimer = setTimeout(refreshTargetPreview, 200);
    }

    async function refreshTargetPreview() {
      const bid = document.getElementById('bfBotId').value;
      const countEl = document.getElementById('bfTargetCount');
      if (!bid || !countEl) return;
      const payload = bfTargetPayload();
      if (!BF.retry && bfTargetMode() === 'tiers' && (!payload.target_tiers || payload.target_tiers.length === 0)) {
        countEl.textContent = '예상 발송 대상: 0명 (등급을 1개 이상 선택하세요)';
        document.getElementById('bfSubCountText').textContent = '0';
        return;
      }
      const seq = ++BF.previewSeq;
      countEl.textContent = '예상 발송 대상 계산 중...';
      try {
        const res = await req(`/api/platform/bots/${encodeURIComponent(bid)}/target-preview`, { method: 'POST', body: payload });
        if (seq !== BF.previewSeq) return;
        const tc = res.tier_counts || {};
        const parts = ['WHITE', 'GREEN', 'RED', 'BLACK'].filter(t => Number(tc[t] || 0) > 0).map(t => `${t} ${Number(tc[t] || 0)}`);
        countEl.textContent = `예상 발송 대상: ${Number(res.total_targets || 0)}명` + (parts.length ? ` (${parts.join(' · ')})` : '');
        document.getElementById('bfSubCountText').textContent = String(Number(res.total_targets || 0));
      } catch (e) {
        if (seq !== BF.previewSeq) return;
        countEl.textContent = '예상 발송 대상 계산 실패: ' + e.message;
      }
    }

    function bfRenderPreviewFromHtml(raw) {
      document.getElementById('bfPreviewBox').innerHTML = sanitizeTelegramHtml(raw);
    }

    function bfStopPolling() {
      if (BF.pollTimer) { clearTimeout(BF.pollTimer); BF.pollTimer = null; }
    }

    function bfShowProgress(job, fallbackTotal) {
      const wrap = document.getElementById('bfProgressWrap');
      const bar = document.getElementById('bfProgressBar');
      const txt = document.getElementById('bfProgressText');
      if (!wrap || !bar || !txt) return;
      wrap.hidden = false;
      const total = Number((job && job.total_targets) || fallbackTotal || 0);
      const ok = Number((job && job.success_count) || 0);
      const fail = Number((job && job.fail_count) || 0);
      const unk = Number((job && job.unknown_count) || 0);
      const done = ok + fail + unk;
      const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
      bar.style.width = pct + '%';
      const st = String((job && job.status) || 'RUNNING').toUpperCase();
      txt.textContent = `${st} · ${done}/${total} (${pct}%) · 성공 ${ok} · 실패 ${fail} · UNKNOWN ${unk}`;
    }

    function bfPollJob(jobId, total) {
      bfStopPolling();
      const startedAt = Date.now();
      const tick = async () => {
        try {
          const res = await req(`/api/history/${encodeURIComponent(jobId)}/details`);
          const job = res.job || {};
          bfShowProgress(job, total);
          const st = String(job.status || '').toUpperCase();
          if (['SENT', 'PARTIAL', 'FAILED', 'UNKNOWN'].includes(st)) {
            BF.pollTimer = null;
            toast(`📨 발송 완료: ${st} · 성공 ${Number(job.success_count || 0)} / 전체 ${Number(job.total_targets || total || 0)}`);
            if (S.activeTab === 'history') loadDispatchHistory();
            return;
          }
        } catch (e) {
          document.getElementById('bfProgressText').textContent = '진행률 조회 실패: ' + e.message;
        }
        if (Date.now() - startedAt > 30 * 60 * 1000) { BF.pollTimer = null; return; }
        BF.pollTimer = setTimeout(tick, 1200);
      };
      BF.pollTimer = setTimeout(tick, 600);
    }

    function bfResetStudio(opts) {
      bfStopPolling();
      BF.retry = (opts && opts.sourceJobId) ? {
        sourceJobId: String(opts.sourceJobId),
        targetChatIds: Array.isArray(opts.targetChatIds) ? opts.targetChatIds.map(String) : [],
        includeUnknown: !!opts.includeUnknown,
      } : null;
      BF.edited = false;
      document.getElementById('bfEditWrap').hidden = true;
      document.getElementById('bfEditHtml').value = '';
      document.getElementById('bfEditToggle').textContent = '✏️ 메시지 직접 편집';
      document.getElementById('bfProgressWrap').hidden = true;
      document.getElementById('bfProgressBar').style.width = '0';
      document.getElementById('bfProgressText').textContent = '';
      const allRadio = document.querySelector('input[name="bfTargetMode"][value="all"]');
      if (allRadio) allRadio.checked = true;
      document.querySelectorAll('#bfTierBox [data-bf-tier]').forEach(c => { c.checked = false; });
      document.getElementById('bfTierBox').hidden = true;
      const badge = document.getElementById('bfRetryBadge');
      const modeBox = document.getElementById('bfTargetModeBox');
      const warn = document.getElementById('bfUnknownWarn');
      if (BF.retry) {
        badge.hidden = false;
        badge.textContent = `🔁 실패자 재발송 모드 · 원본 잡 ${BF.retry.sourceJobId} · 선택 ${BF.retry.targetChatIds.length}명 (잡당 1회만 허용)`;
        modeBox.hidden = true;
        warn.hidden = !BF.retry.includeUnknown;
        document.getElementById('bfSubBtnLabel').textContent = '실패자 재발송';
      } else {
        badge.hidden = true;
        badge.textContent = '';
        modeBox.hidden = false;
        warn.hidden = true;
        document.getElementById('bfSubBtnLabel').textContent = '전체 활성 구독자 일괄 발송';
      }
    }

    (function bindDispatchStudioUi() {
      const modal = document.getElementById('briefingModal');
      if (!modal) return;
      modal.addEventListener('click', (ev) => {
        const btn = ev.target.closest('[data-bf-action]');
        if (!btn) return;
        if (btn.dataset.bfAction === 'toggle-edit') {
          const wrap = document.getElementById('bfEditWrap');
          const ta = document.getElementById('bfEditHtml');
          const opening = wrap.hidden;
          wrap.hidden = !opening;
          btn.textContent = opening ? '👁️ 편집 닫기 (미리보기 유지)' : '✏️ 메시지 직접 편집';
          if (opening && !BF.edited) ta.value = (currentBriefingData && currentBriefingData.content_html) || '';
          if (opening) ta.focus();
        }
      });
      modal.addEventListener('input', (ev) => {
        if (ev.target && ev.target.id === 'bfEditHtml') {
          BF.edited = true;
          const raw = ev.target.value;
          bfRenderPreviewFromHtml(raw);
          if (currentBriefingData) currentBriefingData.content_html = telegramOutboundHtml(raw);
        }
      });
      modal.addEventListener('change', (ev) => {
        const t = ev.target;
        if (!t) return;
        if (t.hasAttribute('data-bf-target-mode')) {
          document.getElementById('bfTierBox').hidden = bfTargetMode() !== 'tiers';
          document.getElementById('bfSubBtnLabel').textContent = bfTargetMode() === 'tiers' ? '선택 등급 구독자 발송' : '전체 활성 구독자 일괄 발송';
          scheduleTargetPreview();
        } else if (t.hasAttribute('data-bf-tier')) {
          scheduleTargetPreview();
        }
      });
    })();

    async function openBriefingModal(botId, opts = null) {
      let bot = S.bots.find(b => b.bot_id === botId);
      if (!bot && opts && opts.sourceJobId) {
        try {
          const bRes = await req('/api/platform/bots');
          S.bots = bRes.bots || [];
          bot = S.bots.find(b => b.bot_id === botId);
        } catch (e) { /* handled below */ }
      }
      if (!bot) { if (opts && opts.sourceJobId) toast('재발송 대상 서비스를 찾을 수 없습니다: ' + botId); return; }
      document.getElementById('bfBotId').value = botId;
      document.getElementById('bfModalTitle').textContent = `🚀 [${bot.name}] 정규 브리핑 생성 & 발송 센터`;
      document.getElementById('bfSubCountText').textContent = bot.active_subscribers || 0;
      document.getElementById('bfCustomText').value = '';
      bfResetStudio(opts);
      refreshTargetPreview();

      try {
        const pRes = await req(`/api/platform/bots/${botId}/presets`);
        const presets = pRes.presets || [];
        const pBox = document.getElementById('bfPresetButtons');
        pBox.innerHTML = presets.map((p, idx) => `
          <button type="button" class="btn btn-sm ${idx === 0 ? 'btn-primary' : 'btn-outline'}" data-ui-action="preset-preview" data-bot-id="${esc(botId)}" data-preset-id="${esc(p.id)}">
            ${esc(p.label)}
          </button>
        `).join('');

        document.getElementById('briefingModal').classList.add('open');
        if (presets.length > 0) {
          loadPresetPreview(botId, presets[0].id);
        }
      } catch (e) {
        toast('프리셋 로드 실패: ' + e.message);
      }
    }

    async function loadPresetPreview(botId, presetId, btnElem = null) {
      if (btnElem) {
        document.querySelectorAll('#bfPresetButtons button').forEach(b => {
          b.className = 'btn btn-sm btn-outline';
        });
        btnElem.className = 'btn btn-sm btn-primary';
      }
      document.getElementById('bfPreviewBox').textContent = '데이터 수집 및 실시간 브리핑 생성 중...';
      try {
        const res = await req(`/api/platform/bots/${botId}/preview`, {
          method: 'POST',
          body: { preset: presetId }
        });
        currentBriefingData = res;
        document.getElementById('bfGeneratedAt').textContent = `생성시각: ${res.generated_at}`;
        bfRenderPreviewFromHtml(res.content_html);
        BF.edited = false;
        document.getElementById('bfEditHtml').value = res.content_html || '';

        const btnBox = document.getElementById('bfPreviewButtons');
        if (res.inline_keyboard && res.inline_keyboard.length > 0) {
          btnBox.innerHTML = res.inline_keyboard.flat().map(b => `
            <span class="btn btn-sm" style="background:#e0f2fe; color:#0369a1; border:1px solid #bae6fd; font-size:11.5px; cursor:default;">
              🔗 ${esc(b.text)}
            </span>
          `).join('');
        } else {
          btnBox.innerHTML = '';
        }
      } catch (e) {
        document.getElementById('bfPreviewBox').textContent = '브리핑 생성 실패: ' + e.message;
      }
    }

    async function dispatchBriefingTest() {
      const bid = document.getElementById('bfBotId').value;
      if (!currentBriefingData.content_html) {
        alert('먼저 브리핑 내용을 생성해 주세요.');
        return;
      }
      try {
        toast('📱 관리자 텔레그램으로 테스트 발송 중...');
        const res = await req(`/api/platform/bots/${bid}/dispatch-test`, {
          method: 'POST',
          body: {
            content_html: currentBriefingData.content_html,
            inline_keyboard: currentBriefingData.inline_keyboard
          }
        });
        alert(res.message || '✅ 관리자 텔레그램으로 테스트 발송 완료!');
      } catch (e) {
        alert('테스트 발송 실패: ' + e.message);
      }
    }

    async function dispatchBriefingSubscribers() {
      const bid = document.getElementById('bfBotId').value;
      if (!currentBriefingData.content_html) {
        alert('먼저 브리핑 내용을 생성해 주세요.');
        return;
      }
      const subCount = document.getElementById('bfSubCountText').textContent;
      const targeting = bfTargetPayload();
      if (!BF.retry && bfTargetMode() === 'tiers' && (!targeting.target_tiers || targeting.target_tiers.length === 0)) {
        alert('발송할 등급을 1개 이상 선택하세요.');
        return;
      }
      let confirmMsg = `정말로 활성 구독자 (${subCount}명) 전체에게 이 정규 브리핑을 발송하시겠습니까?`;
      if (BF.retry) {
        confirmMsg = `원본 잡 ${BF.retry.sourceJobId}의 실패자 ${subCount}명에게 재발송하시겠습니까? (잡당 1회만 허용)`;
        if (BF.retry.includeUnknown) confirmMsg += '\\n\\n⚠️ UNKNOWN 수신자가 포함되어 중복 수신이 발생할 수 있습니다.';
      } else if (targeting.target_tiers) {
        confirmMsg = `선택 등급(${targeting.target_tiers.join(', ')}) 구독자 ${subCount}명에게 발송하시겠습니까?`;
      }
      if (!confirm(confirmMsg)) return;

      const btn = document.getElementById('bfSubDispatchBtn');
      if (btn) btn.disabled = true;
      try {
        toast('🚀 구독자 발송 잡을 생성 중...');
        const content = BF.edited ? telegramOutboundHtml(document.getElementById('bfEditHtml').value) : currentBriefingData.content_html;
        const res = await req(`/api/platform/bots/${encodeURIComponent(bid)}/dispatch-subscribers`, {
          method: 'POST',
          body: {
            content_html: content,
            inline_keyboard: currentBriefingData.inline_keyboard,
            async_mode: true,
            ...targeting,
          }
        });
        if (res.async && res.job_id) {
          toast(res.message || '🚀 발송을 시작했습니다.');
          bfShowProgress({ status: 'RUNNING', total_targets: res.total_targets }, res.total_targets);
          bfPollJob(res.job_id, res.total_targets);
        } else {
          alert(res.message || '✅ 구독자 발송 완료!');
        }
      } catch (e) {
        alert('구독자 발송 실패: ' + e.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function dispatchCustomNotice() {
      const bid = document.getElementById('bfBotId').value;
      const text = document.getElementById('bfCustomText').value.trim();
      if (!text) {
        alert('발송할 수동 메시지를 입력하세요.');
        return;
      }
      if (!confirm('입력하신 수동 메시지를 전체 구독자에게 발송하시겠습니까?')) return;
      try {
        const res = await req(`/api/platform/bots/${bid}/dispatch-subscribers`, {
          method: 'POST',
          body: { content_html: text }
        });
        alert(res.message || '✅ 발송 완료!');
        closeModal('briefingModal');
      } catch (e) {
        alert('수동 발송 실패: ' + e.message);
      }
    }

    // Compatibility shim
    function openBroadcastModal(botId) {
      openBriefingModal(botId);
    }

    function openNewBotModal() {
      document.getElementById('botModalTitle').textContent = '➕ 새 정보 서비스 추가';
      document.getElementById('bmId').value = '';
      document.getElementById('bmId').disabled = false;
      document.getElementById('bmType').value = 'INFO';
      document.getElementById('bmEmoji').value = '🤖';
      document.getElementById('bmName').value = '';
      document.getElementById('bmCategory').value = '일반';
      document.getElementById('bmUsername').value = '';
      document.getElementById('bmToken').value = '';
      document.getElementById('bmTokenHint').textContent = '@BotFather 발급 토큰 입력 시 자동 연동됩니다.';
      document.getElementById('bmDesc').value = '';
      document.getElementById('bmActive').checked = true;
      document.getElementById('botModal').classList.add('open');
    }

    function openEditBotModal(botId) {
      const b = S.bots.find(x => x.bot_id === botId);
      if (!b) return;
      document.getElementById('botModalTitle').textContent = `⚙️ [${b.name}] 설정`;
      document.getElementById('bmId').value = b.bot_id;
      document.getElementById('bmId').disabled = true;
      document.getElementById('bmType').value = b.bot_type;
      document.getElementById('bmEmoji').value = b.icon_emoji || '🤖';
      document.getElementById('bmName').value = b.name || '';
      document.getElementById('bmCategory').value = b.category || '';
      document.getElementById('bmUsername').value = b.telegram_username || '';
      document.getElementById('bmToken').value = '';
      document.getElementById('bmTokenHint').textContent = b.has_token ? `저장된 토큰: ${b.token_masked} (비워두면 유지)` : '토큰 미등록';
      document.getElementById('bmDesc').value = b.description || '';
      document.getElementById('bmActive').checked = !!b.is_active;
      document.getElementById('botModal').classList.add('open');
    }

    async function saveBot() {
      const payload = {
        bot_id: document.getElementById('bmId').value.trim(),
        bot_type: document.getElementById('bmType').value,
        icon_emoji: document.getElementById('bmEmoji').value.trim() || '🤖',
        name: document.getElementById('bmName').value.trim(),
        category: document.getElementById('bmCategory').value.trim() || '일반',
        telegram_username: document.getElementById('bmUsername').value.trim(),
        token: document.getElementById('bmToken').value.trim() || '__KEEP__',
        description: document.getElementById('bmDesc').value.trim(),
        is_active: document.getElementById('bmActive').checked,
      };
      if (!payload.bot_id || !payload.name) {
        alert('서비스 ID와 이름은 필수입니다.');
        return;
      }
      try {
        await req('/api/platform/bots', { method: 'POST', body: payload });
        closeModal('botModal');
        toast('✅ 서비스 정보가 저장되었습니다.');
        loadBots();
      } catch (e) {
        alert(e.message);
      }
    }

    // =========================================================================
    // TAB 3: DASHBOARD
    // =========================================================================
    // 🚦 Ops action queue: only actionable issues, each with a one-tap jump (data-* + delegated listener)
    let opsQueueEpoch = 0;
    const OPS_SCHED_FLAG_TEXT = {
      MIGRATION_REQUIRED: '서버 수동 크론 이관 필요',
      MIGRATION_CONFLICT: '수동 크론 충돌 확인 필요',
      DRIFT: '서버 크론과 설정 불일치',
      SYNC_FAILED: '크론 동기화 실패',
    };
    async function loadOpsActionQueue() {
      const box = document.getElementById('opsActionQueue');
      if (!box) return;
      const epoch = ++opsQueueEpoch;
      const quiet = { _retriedAuth: true };  // background panel: never pop the token modal
      const [dm, ups, sch, wdr] = await Promise.allSettled([
        req('/api/platform/delivery-monitor?hours=24', quiet),
        req('/api/platform/upgrade-requests?status=PENDING', quiet),
        req('/api/platform/schedules', quiet),
        req('/api/platform/watchdog?limit=20', quiet),
      ]);
      if (epoch !== opsQueueEpoch) return;
      const cards = [];
      const errors = [];
      // chip state per check: 'ok' | 'bad' | 'unknown'
      const chips = { delivery: 'unknown', upgrades: 'unknown', schedules: 'unknown', watchdog: 'unknown' };
      if (wdr.status === 'fulfilled') {
        const wd = wdr.value || {};
        const openEvents = (Array.isArray(wd.events) ? wd.events : []).filter(ev => ev && ev.state === 'OPEN');
        chips.watchdog = openEvents.length ? 'bad' : 'ok';
        if (openEvents.length) {
          const ev0 = openEvents[0] || {};
          const evd = ev0.evidence || {};
          const titles = [];
          openEvents.forEach(ev => {
            const t = (ev.evidence || {}).title || ev.dedupe_key || '';
            if (t && !titles.includes(t)) titles.push(t);
          });
          const preview = `${titles.slice(0, 2).join(', ')}${titles.length > 2 ? ` 외 ${titles.length - 2}` : ''}`;
          cards.push({ cls: '', title: '🐕 워치독 경보', sub: `미해소 ${openEvents.length}건 · ${evd.detail || ''}`, preview, code: ev0.dedupe_key || '', action: 'failures', btn: '경보 확인' });
        }
      } else errors.push('워치독');
      if (dm.status === 'fulfilled') {
        const d = dm.value || {};
        const bad = Number(d.failed_jobs || 0) + Number(d.partial_jobs || 0);
        const unk = Number((d.error_counts || {}).UNKNOWN_DELIVERY || 0);
        chips.delivery = (bad > 0 || unk > 0) ? 'bad' : 'ok';
        if (bad > 0 || unk > 0) {
          const parts = [];
          if (bad > 0) parts.push(`최근 ${Number(d.window_hours || 24)}h 실패·부분실패 ${bad}건`);
          if (unk > 0) parts.push(`전달 확인 불가 ${unk}건`);
          const fails = Array.isArray(d.recent_failures) ? d.recent_failures : [];
          const topics = [];
          fails.forEach(f => {
            const key = f.bot_id || f.topic || '';
            const slot = FIXED_7_BOT_SLOTS.find(x => x.aliases.includes(f.bot_id));
            const known = (S.bots || []).find(b => b.bot_id === f.bot_id);
            const label = slot ? slot.label : ((known && known.name) || key);
            if (label && !topics.includes(label)) topics.push(label);
          });
          const preview = topics.length ? `${topics.slice(0, 2).join(', ')}${topics.length > 2 ? ` 외 ${topics.length - 2}` : ''}` : '';
          cards.push({ cls: '', title: '🚨 발송 실패', sub: parts.join(' · '), preview, code: unk > 0 ? 'UNKNOWN_DELIVERY' : '', action: 'failures', btn: '오류 바로 확인' });
        }
      } else errors.push('발송 모니터');
      if (ups.status === 'fulfilled') {
        const reqs = ((ups.value || {}).requests || []).filter(r => !r.status || r.status === 'PENDING');
        const pending = reqs.length;
        updatePendingBadges(pending);
        chips.upgrades = pending > 0 ? 'bad' : 'ok';
        if (pending > 0) {
          const r0 = reqs[0] || {};
          const who = r0.full_name || r0.telegram_user_id || '';
          const preview = who ? `${who} (${r0.current_tier || '?'} → ${r0.requested_tier || '?'})${pending > 1 ? ` 외 ${pending - 1}명` : ''}` : '';
          cards.push({ cls: 'warn', title: '⭐ 등업 승인 대기', sub: `${pending}건 대기 중`, preview, code: '', action: 'upgrades', btn: '심사하기' });
        }
      } else errors.push('등업 신청');
      if (sch.status === 'fulfilled') {
        const s = sch.value || {};
        const flags = [];
        if (s.migration_state === 'MIGRATION_REQUIRED') flags.push('MIGRATION_REQUIRED');
        if (s.migration_state === 'MIGRATION_CONFLICT') flags.push('MIGRATION_CONFLICT');
        if (s.sync_state === 'DRIFT') flags.push('DRIFT');
        if (s.diverged) flags.push('SYNC_FAILED');
        chips.schedules = flags.length ? 'bad' : 'ok';
        if (flags.length) {
          const plain = flags.map(f => OPS_SCHED_FLAG_TEXT[f] || f);
          cards.push({ cls: 'warn', title: '⏰ 실행 주기 이상', sub: plain.join(' · '), preview: '', code: flags.join(' · '), action: 'schedules', btn: '스케줄 점검' });
        }
      } else errors.push('실행 주기');
      const chipHtml = [['delivery', '발송'], ['upgrades', '등업'], ['schedules', '스케줄'], ['watchdog', '워치독']].map(([k, label]) => {
        const st = chips[k];
        const icon = st === 'ok' ? '🟢' : (st === 'bad' ? '🔴' : '⚪');
        const word = st === 'ok' ? '정상' : (st === 'bad' ? '확인 필요' : '조회 실패');
        return `<span class="ops-chip ${st === 'ok' ? '' : esc(st)}" data-ops-chip="${esc(k)}" title="${esc(label)} ${esc(word)}">${icon} ${esc(label)}</span>`;
      }).join('');
      const head = `<div class="ops-queue-head">
          <span class="ops-queue-head-title">🚦 운영 점검</span>
          <span class="ops-queue-chips">${chipHtml}</span>
          <button type="button" class="btn btn-sm ux-touch" data-ops-action="refresh" aria-label="운영 점검 다시 실행">🔄 다시 점검</button>
        </div>`;
      const errNote = errors.length ? `<div class="hist-meta" style="grid-column:1 / -1;">⚠️ 조회 실패: ${esc(errors.join(', '))}</div>` : '';
      if (!cards.length) {
        box.innerHTML = `${head}<div class="ops-queue-clear">✅ 처리 필요한 운영 이슈 없음</div>${errNote}`;
        return;
      }
      box.innerHTML = head + cards.map(c => `
        <div class="ops-queue-card ${esc(c.cls)}">
          <div style="min-width:0;">
            <div class="ops-queue-title">${esc(c.title)}</div>
            <div class="ops-queue-sub">${esc(c.sub)}</div>
            ${c.preview ? `<div class="ops-queue-preview">${esc(c.preview)}</div>` : ''}
            ${c.code ? `<div class="ops-queue-code">(${esc(c.code)})</div>` : ''}
          </div>
          <button type="button" class="btn btn-sm btn-primary" data-ops-action="${esc(c.action)}">${esc(c.btn)}</button>
        </div>`).join('') + errNote;
    }

    async function handleOpsAction(btn) {
      const action = btn.dataset.opsAction;
      if (action === 'refresh') { loadOpsActionQueue(); return; }
      if (action === 'failures') { jumpToFailureView(); return; }
      if (action === 'upgrades') {
        await switchTab('users');
        switchUserSubTab('upgrades');
        return;
      }
      if (action === 'schedules') {
        const loading = switchTab('bots');
        switchBotSubTab('schedules');
        await loading;
        const card = document.getElementById('scheduleManagerCard');
        if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    }

    async function loadDashboard() {
      loadOpsActionQueue();
      loadDeliveryMonitor('dashboard');
      loadSilverOverview();
      loadChannelHub();
      try {
        const [ov, setRes] = await Promise.all([
          req('/api/platform/overview'),
          req('/api/settings'),
        ]);
        S.overview = ov;
        document.getElementById('kpiUsers').textContent = `${ov.total_users}명`;
        document.getElementById('kpiUsersSub').textContent = ov.over_quota_users > 0 ? `⚠️ 초과 정리 필요: ${ov.over_quota_users}명` : '모든 유저 한도 준수 중';
        document.getElementById('kpiSubs').textContent = `${ov.total_active_subscriptions}건`;
        const infoBotsCount = ov.info_bots_count ?? (ov.bot_rankings ? ov.bot_rankings.length : 6);
        document.getElementById('kpiBots').textContent = `${infoBotsCount}개`;
        const kpiBotsSubEl = document.getElementById('kpiBotsSub');
        if (kpiBotsSubEl) {
          kpiBotsSubEl.textContent = `정보 서비스 ${infoBotsCount}개 (통합 구독 안내 1개 별도)`;
        }

        // Tier Bars: Slim Badge + Gauge + Pct (Verbose Description Removed)
        const totalU = Number(ov.total_users || 0);
        document.getElementById('tierDistList').innerHTML = ov.tier_distribution.map(t => {
          const pct = totalU > 0 ? Math.round((t.user_count / totalU) * 100) : 0;
          return `
            <div style="display:flex; align-items:center; gap:10px; padding:6px 0; border-bottom:1px solid var(--border); font-size:12.5px;">
              <span style="min-width:74px; flex-shrink:0;">${tierBadge(t.tier_code)}</span>
              <div style="flex:1; background:#f1f5f9; height:7px; border-radius:4px; overflow:hidden;">
                <div style="width:${pct}%; height:100%; background:var(--primary); border-radius:4px;"></div>
              </div>
              <span style="font-weight:800; min-width:65px; text-align:right;">${t.user_count}명 <span style="font-size:11px; color:var(--text-muted); font-weight:600;">(${pct}%)</span></span>
            </div>
          `;
        }).join('');

        // Bot Rankings
        document.getElementById('botRankList').innerHTML = ov.bot_rankings.map(b => `
          <div style="display:flex; justify-content:space-between; align-items:center; padding:8px 0; border-bottom:1px solid var(--border);">
            <span>${esc(b.icon_emoji)} <b>${esc(b.name)}</b></span>
            <span style="font-weight:800; color:var(--primary); font-size:13.5px;">${b.active_subscribers}명</span>
          </div>
        `).join('');

        // Audit Logs
        document.getElementById('auditLogList').innerHTML = (ov.recent_audit_logs || []).map(l => `
          <div style="padding:8px 0; border-bottom:1px solid var(--border); font-size:12.5px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px;">
            <div><b>${esc(l.action)}</b> · ${esc(l.user_name)} ${l.bot_name ? `→ <span style="color:var(--primary); font-weight:700;">${esc(l.bot_name)}</span>` : ''}</div>
            <span style="color:var(--text-muted); font-size:11.5px; flex-shrink:0;">${esc((l.logged_at || '').slice(5, 16))}</span>
          </div>
        `).join('') || '<div style="color:var(--text-muted);">이력 없음</div>';

        // Advanced Settings
        S.thresholds = setRes.thresholds || {};
        document.getElementById('thresholdEditor').innerHTML = Object.entries(S.thresholds).map(([sym, cfg]) => `
          <div style="border:1px solid var(--border); border-radius:6px; padding:8px; background:#fff;">
            <div style="font-size:12px; font-weight:700;">${esc(sym)}</div>
            <input type="number" step="0.1" class="form-input" style="padding:4px 8px; font-size:12px; margin-top:4px;" value="${esc(cfg.threshold)}" data-ui-change="threshold" data-sym="${esc(sym)}" />
          </div>
        `).join('');

      } catch (e) {
        toast('대시보드 로드 실패: ' + e.message);
      } finally {
        hideSplashLoader();
      }
    }

    // =========================================================================
    // TAB 4: HISTORY CENTER (DISPATCH & PLATFORM AUDIT)
    // =========================================================================
    const HIST = { subpane: 'dispatch', auditOffset: 0, auditLimit: 30, auditTotal: 0 };
    let auditSearchDebounce = null;

    // delivery_* timestamps are stored as SQLite CURRENT_TIMESTAMP (UTC) -> render as KST
    function utcToKst(s) {
      if (!s) return '';
      const d = new Date(String(s).replace(' ', 'T') + 'Z');
      if (isNaN(d.getTime())) return String(s);
      return new Date(d.getTime() + 9 * 3600000).toISOString().slice(0, 16).replace('T', ' ');
    }

    function dispatchKindLabel(kind, isForced) {
      const k = String(kind || '').toLowerCase();
      let label = esc(kind || '-');
      let cls = '';
      if (k === 'morning' || k === 'closing' || k === 'weekly' || k === 'regular') { label = '정기'; cls = 'ok'; }
      else if (k === 'urgent') { label = '긴급'; cls = 'bad'; }
      else if (k === 'manual') { label = '수동'; cls = 'info'; }
      const forced = (isForced && k !== 'manual') ? ' <span class="hist-badge warn">강제</span>' : '';
      return `<span class="hist-badge ${cls}">${label}</span>${forced}`;
    }

    function deliveryStatusBadge(status) {
      const s = String(status || 'PENDING').toUpperCase();
      const map = { SENT: ['ok', '✅ 성공'], PARTIAL: ['warn', '⚠️ 부분'], FAILED: ['bad', '❌ 실패'], UNKNOWN: ['warn', '❔ 불명'], PENDING: ['', '⏳ 대기'], RATE_LIMITED: ['warn', '⏱️ 제한'] };
      const [cls, label] = map[s] || ['', esc(s)];
      return `<span class="hist-badge ${cls}">${label}</span>`;
    }

    function auditActionBadge(action) {
      const a = String(action || '').toUpperCase();
      let cls = '';
      if (a === 'USER_UPDATED' || a === 'TIER_CHANGE' || a === 'SWAP') cls = 'info';
      else if (a === 'SUBSCRIBE' || a === 'USER_CREATED' || a === 'USER_JOINED') cls = 'ok';
      else if (a === 'UNSUBSCRIBE' || a === 'USER_DELETED' || a === 'QUOTA_REJECTED' || a.indexOf('EXPIRED') >= 0 || a.indexOf('DOWNGRADE') >= 0) cls = 'bad';
      else if (a.indexOf('UPGRADE') >= 0) cls = 'warn';
      return `<span class="hist-badge ${cls}">${esc(a || '-')}</span>`;
    }

    const AUDIT_FIELD_LABELS = { full_name: '실명', username: '별칭', status: '상태', memo: '메모' };

    function fmtDiffVal(field, v) {
      const s = (v === null || v === undefined) ? '' : String(v);
      if (field === 'username' && s) return '@' + s.replace(/^@/, '');
      return s;
    }

    function formatAuditDetail(log) {
      const d = log.detail;
      if (d === null || d === undefined || d === '') return '<span class="hist-meta">-</span>';
      if (typeof d !== 'object') return `<div class="hist-diff-line">${esc(d)}</div>`;

      if (d.changes && typeof d.changes === 'object') {
        const lines = Object.entries(d.changes).map(([field, ch]) => {
          const label = esc(AUDIT_FIELD_LABELS[field] || field);
          const from = fmtDiffVal(field, ch && ch.from);
          const to = fmtDiffVal(field, ch && ch.to);
          if (!from) return `<div class="hist-diff-line"><b>${label}:</b> <span class="hist-diff-to">"${esc(to)}"</span></div>`;
          if (!to) return `<div class="hist-diff-line"><b>${label}:</b> <span class="hist-diff-from">"${esc(from)}"</span> ➔ <span class="hist-meta">(삭제)</span></div>`;
          return `<div class="hist-diff-line"><b>${label}:</b> <span class="hist-diff-from">"${esc(from)}"</span> ➔ <span class="hist-diff-to">"${esc(to)}"</span></div>`;
        });
        return lines.join('') || '<span class="hist-meta">-</span>';
      }

      const parts = [];
      if (d.old_tier !== undefined || d.new_tier !== undefined) {
        parts.push(`<div class="hist-diff-line"><b>등급:</b> <span class="hist-diff-from">${esc(d.old_tier || '-')}</span> ➔ <span class="hist-diff-to">${esc(d.new_tier || '-')}</span></div>`);
      }
      Object.entries(d).forEach(([k, v]) => {
        if (k === 'old_tier' || k === 'new_tier') return;
        const val = (v !== null && typeof v === 'object') ? JSON.stringify(v) : String(v);
        parts.push(`<div class="hist-diff-line"><span class="hist-meta">${esc(k)}:</span> ${esc(val.length > 120 ? val.slice(0, 120) + '…' : val)}</div>`);
      });
      if (log.bot_name) parts.unshift(`<div class="hist-diff-line"><b>서비스:</b> ${esc(log.bot_name)}</div>`);
      return parts.join('') || '<span class="hist-meta">-</span>';
    }

    function auditUserLabel(log) {
      const name = log.user_name || log.telegram_user_id || '-';
      const uname = (log.username || '').replace(/^@/, '');
      const alias = (uname && uname !== name) ? ` <span class="hist-meta">(@${esc(uname)})</span>` : '';
      return `<b>${esc(name)}</b>${alias}<div class="hist-meta"><code>${esc(log.telegram_user_id)}</code></div>`;
    }

    function loadHistoryCenter() {
      switchHistorySubpane(HIST.subpane);
    }

    function switchHistorySubpane(sp) {
      HIST.subpane = sp;
      document.querySelectorAll('#pane-history .hist-subtab-btn').forEach(b => b.classList.toggle('active', b.dataset.subpane === sp));
      document.querySelectorAll('#pane-history .hist-subpane').forEach(p => p.classList.toggle('active', p.id === `subpane-${sp}`));
      if (sp === 'dispatch') loadDispatchHistory();
      if (sp === 'audit') loadAuditLogs();
      if (sp === 'custom-dispatch') switchCustomDomain(S.customDomain || 'market');
    }

    // 🎯 맞춤 발송 도메인 세그먼트: only the active domain's API is fetched; loaded domains are cached
    // until an explicit refresh (existing 🔃 buttons call the loaders directly).
    // 📈 시황 / ✈️ 여행 share the watch + custom-delivery DOM (filtered by bot), 🏠 청약 has its own panel.
    const CD_DOMAINS = {
      market: { group: 'watch', bot: 'brief_bot' },
      travel: { group: 'watch', bot: 'travel_bot' },
      chungyak: { group: 'chungyak' },
    };

    function switchCustomDomain(domain, force) {
      if (!CD_DOMAINS[domain]) domain = 'market';
      const cfg = CD_DOMAINS[domain];
      S.customDomain = domain;
      document.querySelectorAll('#customDomainSeg [data-cd-domain]').forEach(b => {
        const on = b.dataset.cdDomain === domain;
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      document.querySelectorAll('#subpane-custom-dispatch [data-cd-group]').forEach(g => {
        g.style.display = g.dataset.cdGroup === cfg.group ? '' : 'none';
      });
      if (!force && S.customLoadedDomains[domain]) return;
      if (cfg.group === 'watch') {
        const sel = document.getElementById('customDispatchBotSel');
        if (sel) sel.value = cfg.bot;
        // Shared DOM now shows this domain only -> invalidate sibling watch-domain cache
        Object.keys(CD_DOMAINS).forEach(k => { if (CD_DOMAINS[k].group === 'watch') delete S.customLoadedDomains[k]; });
        loadWatchPanel();
        loadCustomDispatchHistory();
      } else {
        loadChungyakPanel();
      }
      S.customLoadedDomains[domain] = true;
    }

    // ---------------------------------------------------------------------
    // 🎯 Custom watch deliveries + watches & travel 2-track prefs
    //   Numeric values are server-formatted strings (Decimal-safe) -> rendered as-is, never Number().
    //   All dynamic values go through esc(); actions use data-* + addEventListener (no inline JS values).
    // ---------------------------------------------------------------------
    const WATCH_BOT_LABELS = { brief_bot: '📈 시황', travel_bot: '✈️ 여행' };

    function customKindLabel(item) {
      const k = String(item.delivery_kind || '').toUpperCase();
      if (item.bot_id === 'travel_bot') {
        if (k === 'DAILY') return '<span class="hist-badge info">일일 특가</span>';
        if (k === 'NUDGE') return '<span class="hist-badge info">미도달 안내(NUDGE)</span>';
        return '<span class="hist-badge warn">특가 하락</span>';
      }
      return '<span class="hist-badge bad">변동성 감시</span>';
    }

    function customStatusBadge(status) {
      const s = String(status || '').toUpperCase();
      if (s === 'IN_FLIGHT') return '<span class="hist-badge info">🚚 진행 중</span>';
      return deliveryStatusBadge(s);
    }

    async function loadCustomDispatchHistory() {
      const tbody = document.getElementById('customDispatchBody');
      const more = document.getElementById('customDispatchMore');
      if (!tbody) return;
      const p = new URLSearchParams();
      p.set('bot_id', document.getElementById('customDispatchBotSel').value || 'all');
      const st = document.getElementById('customDispatchStatusSel').value;
      if (st) p.set('status', st);
      p.set('limit', '50');
      try {
        const res = await req('/api/platform/custom-deliveries?' + p.toString());
        const items = Array.isArray(res.items) ? res.items : [];
        more.textContent = res.has_more ? `최근 ${items.length}건 표시 (이전 이력 더 있음)` : `총 ${items.length}건`;
        if (items.length === 0) {
          tbody.innerHTML = '<tr><td colspan="6" class="empty-cell" style="text-align:center; padding:28px; color:var(--text-muted);">맞춤 발송 이력이 없습니다.</td></tr>';
          return;
        }
        tbody.innerHTML = items.map(it => {
          const name = it.display_name || it.chat_id || '-';
          let target = esc(it.target || '-');
          if (it.bot_id === 'travel_bot' && it.dep_date) target += ` <span class="hist-meta">${esc(it.dep_date)}~${esc(it.ret_date || '')}</span>`;
          if (it.bot_id === 'brief_bot' && it.trigger_side) target += ` <span class="hist-meta">${esc(it.trigger_side)}</span>`;
          return `
            <tr>
              <td data-label="발송 일시">${esc(utcToKst(it.created_at))}</td>
              <td data-label="서비스 / 유형"><b>${esc(WATCH_BOT_LABELS[it.bot_id] || it.bot_id)}</b> ${customKindLabel(it)}</td>
              <td data-label="수신자"><b>${esc(name)}</b><div class="hist-meta"><code>${esc(it.chat_id)}</code></div></td>
              <td data-label="대상">${target}</td>
              <td data-label="관측값">${esc(it.value_text || '-')}</td>
              <td data-label="상태">${customStatusBadge(it.status)}${it.error_detail ? `<div class="hist-meta" style="color:var(--danger);">${esc(it.error_detail)}</div>` : ''}</td>
            </tr>`;
        }).join('');
      } catch (e) {
        more.textContent = '';
        tbody.innerHTML = `<tr><td colspan="6" class="empty-cell" style="text-align:center; padding:28px; color:var(--danger);">맞춤 발송 이력 로드 실패: ${esc(e.message)}</td></tr>`;
      }
    }

    function watchConditionText(w) {
      if (w.bot_id === 'travel_bot') {
        const parts = [`목표 ${w.target_price_text || '-'}`];
        if (w.last_seen_price_text) parts.push(`최근 ${w.last_seen_price_text}`);
        if (w.watch_mode) parts.push(w.watch_mode);
        if (w.notify_mode) parts.push(w.notify_mode);
        if (w.time_window_text) parts.push(`⏱ ${w.time_window_text}`);
        if (w.nudge_muted === 1 || w.nudge_muted === '1' || w.nudge_muted === true) parts.push('🔕 안내끔(muted)');
        if (w.is_paused === 1 || w.is_paused === '1' || w.is_paused === true) parts.push('⏸️ 일시중지(watch)');
        return parts.join(' · ');
      }
      const parts = [`${w.condition_type || '-'} ${w.direction || ''} ${w.threshold_value || '-'} ${w.threshold_unit || ''}`.trim()];
      if (w.last_observed_value) parts.push(`최근 ${w.last_observed_value}`);
      return parts.join(' · ');
    }

    async function loadWatchPanel() {
      const listEl = document.getElementById('watchList');
      const prefsEl = document.getElementById('watchPrefsList');
      const statsEl = document.getElementById('watchStats');
      if (!listEl) return;
      try {
        const res = await req('/api/platform/watches?bot_id=all&active_only=true');
        const items = Array.isArray(res.items) ? res.items : [];
        const prefs = Array.isArray(res.user_prefs) ? res.user_prefs : [];
        const nMarket = items.filter(w => w.bot_id === 'brief_bot').length;
        const nTravel = items.filter(w => w.bot_id === 'travel_bot').length;
        const nPaused = prefs.filter(p => p.watches_paused).length;
        const nWeeklyOff = prefs.filter(p => !p.weekly_brief_enabled).length;
        statsEl.innerHTML = [
          ['📈 시황 감시', nMarket], ['✈️ 여행 감시', nTravel], ['⏸️ 특가 일시중지', nPaused], ['📭 정기 OFF', nWeeklyOff],
        ].map(([label, n]) => `<div class="watch-stat"><b>${esc(n)}</b><span>${esc(label)}</span></div>`).join('');

        listEl.innerHTML = items.map(w => `
          <div class="hist-card">
            <div class="hist-card-top">
              <span><b>${esc(WATCH_BOT_LABELS[w.bot_id] || w.bot_id)}</b> · <b>${esc(w.target || '-')}</b></span>
              <span class="hist-meta">#${esc(w.watch_id)}</span>
            </div>
            <div class="hist-diff-line">${esc(watchConditionText(w))}</div>
            <div class="hist-meta">${esc(w.display_name || w.chat_id)} · <code>${esc(w.chat_id)}</code> · ${esc(utcToKst(w.created_at))}</div>
            <div class="watch-card-actions">
              <button type="button" class="btn btn-sm btn-danger watch-deactivate-btn" data-bot-id="${esc(w.bot_id)}" data-watch-id="${esc(w.watch_id)}" data-target="${esc(w.target || '')}">비활성화</button>
            </div>
          </div>`).join('') || '<div class="hist-meta">활성 맞춤 감시가 없습니다.</div>';

        prefsEl.innerHTML = prefs.map(p => `
          <div class="hist-card">
            <div class="hist-card-top">
              <span><b>${esc(p.display_name || p.chat_id)}</b> <span class="hist-meta"><code>${esc(p.chat_id)}</code></span></span>
              <span>
                <span class="hist-badge ${p.weekly_brief_enabled ? 'ok' : 'bad'}">정기 ${p.weekly_brief_enabled ? 'ON' : 'OFF'}</span>
                <span class="hist-badge ${p.watches_paused ? 'warn' : 'ok'}">특가 ${p.watches_paused ? '일시중지' : '수신'}</span>
              </span>
            </div>
            <div class="hist-meta">${p.is_default ? '기본값 (설정 이력 없음)' : esc(utcToKst(p.updated_at))}</div>
          </div>`).join('') || '<div class="hist-meta">여행 선호 설정 대상이 없습니다 (전원 기본값: 정기 ON · 특가 수신).</div>';
      } catch (e) {
        statsEl.innerHTML = '';
        listEl.innerHTML = `<div style="color:var(--danger);">맞춤 감시 로드 실패: ${esc(e.message)}</div>`;
        prefsEl.innerHTML = '';
      }
    }

    async function deactivateWatchFromButton(btn) {
      const botId = btn.dataset.botId;
      const watchId = btn.dataset.watchId;
      const target = btn.dataset.target || '';
      if (!botId || !watchId) return;
      if (!confirm(`${target} 맞춤 감시(#${watchId})를 비활성화할까요? 사용자에게 알림은 발송되지 않습니다.`)) return;
      btn.disabled = true;
      try {
        const res = await req(`/api/platform/watches/${encodeURIComponent(botId)}/${encodeURIComponent(watchId)}/deactivate`, { method: 'POST' });
        toast(res.deactivated ? '✅ 맞춤 감시를 비활성화했습니다.' : 'ℹ️ 이미 비활성화된 감시입니다.');
        loadWatchPanel();
      } catch (e) {
        btn.disabled = false;
        toast(`❌ 비활성화 실패: ${e.message}`);
      }
    }

    (function bindCustomDispatchUi() {
      const listEl = document.getElementById('watchList');
      if (listEl) {
        listEl.addEventListener('click', ev => {
          const btn = ev.target.closest('.watch-deactivate-btn');
          if (btn && listEl.contains(btn)) deactivateWatchFromButton(btn);
        });
      }
      const bind = (id, evt, fn) => { const el = document.getElementById(id); if (el) el.addEventListener(evt, fn); };
      bind('watchPanelRefreshBtn', 'click', () => loadWatchPanel());
      bind('customDispatchRefreshBtn', 'click', () => loadCustomDispatchHistory());
      bind('customDispatchBotSel', 'change', () => loadCustomDispatchHistory());
      bind('customDispatchStatusSel', 'change', () => loadCustomDispatchHistory());
    })();

    // ---------------------------------------------------------------------
    // 🏠 Chungyak bot panel (read-only sidecar). Decimal TEXT rendered as-is (never Number()); esc() everywhere.
    //   QUEUED_MORNING (야간 대기, 08:00 예약) and UNKNOWN (결과 불명, 재발송 금지) are distinct badges.
    // ---------------------------------------------------------------------
    function chungyakStatusBadge(status) {
      const s = String(status || '').toUpperCase();
      if (s === 'QUEUED_MORNING') return '<span class="hist-badge info">🌙 야간 대기 (08:00)</span>';
      if (s === 'UNKNOWN') return '<span class="hist-badge warn">❔ 결과 불명 · 재발송 금지</span>';
      if (s === 'PENDING') return '<span class="hist-badge">⏳ 발송 중</span>';
      return deliveryStatusBadge(s);
    }

    function chungyakTri(v, yes, no) {
      if (v === null || v === undefined) return '미입력';
      return v ? yes : no;
    }

    // Regular (08:00) digest filters: parsed area buckets only (never raw JSON); every value esc()'d.
    const CHUNGYAK_AREA_LABELS = { '59': '~59㎡', '84': '60~84㎡', '85+': '85㎡+' };
    function chungyakRegularLine(r) {
      if (!r) return '정기 미구독';
      const types = [['무순위', r.sub_moosunwi], ['공공', r.sub_public], ['일반APT', r.sub_general]]
        .filter(([, on]) => on).map(([label]) => label);
      const areas = Array.isArray(r.sub_areas_json) && r.sub_areas_json.length
        ? r.sub_areas_json.map(a => CHUNGYAK_AREA_LABELS[a] || String(a)).join(', ') : '전체';
      // 정기알림 시장 필터: 지역(NULL=전국) · 금액(서버 Decimal 텍스트 그대로, 숫자 변환 금지)
      const regions = Array.isArray(r.sub_regions_json) && r.sub_regions_json.length
        ? r.sub_regions_json.map(String).join(', ') : '전국';
      const price = r.sub_max_price_eok ? String(r.sub_max_price_eok) + '억 이하' : '제한없음';
      return `정기 ${r.is_enabled ? 'ON' : 'OFF'} · 지역 ${regions} · 금액 ${price} · 유형 ${types.join(', ') || '없음'} · 평형 ${areas}${r.sub_deadline_d1 ? ' · 마감 D-1' : ''}`;
    }

    // Custom (맞춤) qualification details — separate from the regular market filters. Plain text; caller esc()'s.
    const CHUNGYAK_ACCOUNT_LABELS = {
      COMPREHENSIVE: '주택청약종합저축', SAVINGS: '청약저축', DEPOSIT: '청약예금', INSTALLMENT: '청약부금',
    };
    function chungyakCustomLine(p) {
      if (!p) return '맞춤 미설정';
      const atype = p.account_type ? (CHUNGYAK_ACCOUNT_LABELS[p.account_type] || String(p.account_type)) : '미입력';
      const score = (p.chungyak_score === null || p.chungyak_score === undefined) ? '미입력' : String(p.chungyak_score) + '점';
      const ramt = (p.recognized_amount_manwon === null || p.recognized_amount_manwon === undefined)
        ? '미입력' : String(p.recognized_amount_manwon) + '만';
      const birth = (p.birth_year === null || p.birth_year === undefined) ? '미입력' : String(p.birth_year) + '년생';
      return `통장종류 ${atype} · 가점 ${score} · 인정금액 ${ramt} · 출생 ${birth}`;
    }

    async function loadChungyakPanel() {
      const statsEl = document.getElementById('chungyakStats');
      const delivEl = document.getElementById('chungyakDeliveryList');
      const profEl = document.getElementById('chungyakProfileList');
      const noticeEl = document.getElementById('chungyakNoticeList');
      if (!delivEl) return;
      const sel = document.getElementById('chungyakStatusSel');
      const st = sel ? sel.value : '';
      try {
        const [deliveries, profiles, notices] = await Promise.all([
          req('/api/chungyak/deliveries?limit=50' + (st ? '&status=' + encodeURIComponent(st) : '')),
          req('/api/chungyak/watches?limit=100'),
          req('/api/chungyak/notices?limit=20'),
        ]);
        const dl = Array.isArray(deliveries) ? deliveries : [];
        const pf = Array.isArray(profiles) ? profiles : [];
        const nt = Array.isArray(notices) ? notices : [];
        const nQueued = dl.filter(d => d.status === 'QUEUED_MORNING').length;
        const nUnknown = dl.filter(d => d.status === 'UNKNOWN').length;
        statsEl.innerHTML = [
          ['📋 공고', nt.length], ['🎯 조건 등록', pf.length], ['🌙 야간 대기', nQueued], ['❔ 결과 불명', nUnknown],
        ].map(([label, n]) => `<div class="watch-stat"><b>${esc(n)}</b><span>${esc(label)}</span></div>`).join('');

        delivEl.innerHTML = dl.map(d => `
          <div class="hist-card" data-status="${esc(d.status)}">
            <div class="hist-card-top">
              <span><b>${esc(d.house_name || d.notice_key || '-')}</b> <span class="hist-meta">${esc(d.channel_type || '')}</span></span>
              <span>${chungyakStatusBadge(d.status)}</span>
            </div>
            <div class="hist-meta"><code>${esc(d.chat_id_masked)}</code> · ${esc(utcToKst(d.created_at))}${d.scheduled_at_kst ? ' · 예약 ' + esc(d.scheduled_at_kst) + ' KST' : ''} · ${esc(d.trigger_context || '-')}</div>
            ${d.error_detail ? `<div class="hist-meta" style="color:var(--danger);">${esc(d.error_detail)}</div>` : ''}
          </div>`).join('') || '<div class="hist-meta">청약 발송 이력이 없습니다.</div>';

        profEl.innerHTML = pf.map(p => {
          const regions = Array.isArray(p.preferred_regions) && p.preferred_regions.length ? p.preferred_regions.join(', ') : '전국';
          const specials = Array.isArray(p.special_types) && p.special_types.length ? p.special_types.join(', ') : '-';
          return `
          <div class="hist-card" data-regular="${esc(p.regular ? (p.regular.is_enabled ? 'on' : 'off') : 'none')}">
            <div class="hist-card-top">
              <span><code>${esc(p.chat_id_masked)}</code> · 거주 <b>${esc(p.residence_sido || '미입력')}</b></span>
              <span class="hist-badge ${p.custom_alert_enabled ? 'ok' : 'bad'}">맞춤 ${p.custom_alert_enabled ? 'ON' : 'OFF'}</span>
            </div>
            <div class="hist-diff-line">무주택 ${esc(chungyakTri(p.is_homeless, '예', '아니오'))} · 세대주 ${esc(chungyakTri(p.is_household_head, '예', '아니오'))} · 예산 ${esc(p.max_price_eok ? p.max_price_eok + '억' : '제한없음')}</div>
            <div class="hist-meta">관심지역 ${esc(regions)} · 특공 ${esc(specials)} · 입력 ${esc(p.answered_fields)}항목${p.is_empty ? ' (미입력 → 정보 부족)' : ''}</div>
            <div class="hist-meta chungyak-custom">🎯 ${esc(chungyakCustomLine(p))} · 예치금 ${esc(p.deposit_manwon === null || p.deposit_manwon === undefined ? '미입력' : String(p.deposit_manwon) + '만')}</div>
            <div class="hist-meta chungyak-regular">📰 ${esc(chungyakRegularLine(p.regular))}</div>
          </div>`;
        }).join('') || '<div class="hist-meta">등록된 맞춤 조건이 없습니다.</div>';

        noticeEl.innerHTML = nt.map(n => `
          <div class="hist-card">
            <div class="hist-card-top">
              <span><b>${esc(n.house_name)}</b> <span class="hist-meta">${esc(n.notice_type)}</span></span>
              <span class="hist-meta">rev ${esc(n.revision)}</span>
            </div>
            <div class="hist-meta">${esc(n.region_sido || '-')} · 접수 ${esc(n.receipt_start || '미정')}~${esc(n.receipt_end || '미정')} · 최저 ${esc(n.min_price_eok ? n.min_price_eok + '억' : '-')}${n.cmpet_summary ? ' · 경쟁률 ' + esc(n.cmpet_summary) : ''}${n.move_in_ym ? ' · 입주 ' + esc(n.move_in_ym) : ''}${n.is_regulated === true ? ' · 🔒 규제' : ''}</div>
          </div>`).join('') || '<div class="hist-meta">수집된 청약 공고가 없습니다.</div>';
        loadChungyakV2Panel();
        loadChungyakWatchPanel();
      } catch (e) {
        statsEl.innerHTML = '';
        delivEl.innerHTML = `<div style="color:var(--danger);">청약 현황 로드 실패: ${esc(e.message)}</div>`;
        profEl.innerHTML = '';
        noticeEl.innerHTML = '';
      }
    }

    // Chungyak V2: 실거래가 통계 / 주소 해석 / 원천(LH 알림정책). Server-formatted Decimal text only; esc() everywhere.
    //   STALE 은 '캐시 자료'로만 표기(최신 표기 금지), 전세가율은 COMPUTED 일 때만 서버가 값을 내려준다.
    function chungyakCountLine(obj) {
      const o = obj && typeof obj === 'object' ? obj : {};
      return Object.keys(o).map(k => `${k} ${o[k]}`).join(' · ') || '-';
    }

    async function loadChungyakV2Panel() {
      const statsEl = document.getElementById('chungyakV2Stats');
      const marketEl = document.getElementById('chungyakMarketList');
      const srcEl = document.getElementById('chungyakSourceList');
      if (!marketEl || !srcEl) return;
      try {
        const [health, markets, sources] = await Promise.all([
          req('/api/chungyak/market-health'),
          req('/api/chungyak/market-summaries?limit=20'),
          req('/api/chungyak/sources?limit=30'),
        ]);
        const h = health || {};
        const cache = h.cache || {};
        const lawd = Array.isArray(h.lawd_table) && h.lawd_table.length ? h.lawd_table[0] : null;
        if (statsEl) {
          statsEl.innerHTML = [
            ['🧭 LAWD 표', lawd ? `${lawd.version} (${lawd.rows})` : '-'],
            ['🗄 캐시', `${cache.entries || 0} (유효 ${cache.fresh || 0})`],
            ['⛔ 실패 캐시', cache.negative || 0],
            ['🏛 LH 원천', (h.sources && h.sources.LH) || 0],
          ].map(([label, n]) => `<div class="watch-stat"><b>${esc(n)}</b><span>${esc(label)}</span></div>`).join('');
        }
        const ml = Array.isArray(markets) ? markets : [];
        marketEl.innerHTML = `<div class="hist-meta">주소 해석: ${esc(chungyakCountLine(h.resolutions))} · 통계: ${esc(chungyakCountLine(h.stats))} · 실패코드: ${esc(chungyakCountLine(cache.errors))}</div>` + (ml.map(m => `
          <div class="hist-card" data-freshness="${esc(m.freshness)}">
            <div class="hist-card-top">
              <span><b>${esc(m.house_name || m.source_key)}</b> <span class="hist-meta">${esc(m.lawd_cd || m.resolution_status || '-')}</span></span>
              <span class="hist-badge ${m.freshness === 'FRESH' ? 'ok' : (m.freshness === 'STALE' ? 'warn' : 'bad')}">${esc(m.freshness_label)}</span>
            </div>
            <div class="hist-meta">매매 ${esc(m.trade_count === null || m.trade_count === undefined ? '-' : m.trade_count)}건 중앙 ${esc(m.trade_median_text || '-')} · 전세 ${esc(m.jeonse_count === null || m.jeonse_count === undefined ? '-' : m.jeonse_count)}건 중앙 ${esc(m.jeonse_median_text || '-')} · 전세가율 ${esc(m.jeonse_ratio_pct ? m.jeonse_ratio_pct + '%' : '미산출(' + (m.ratio_status || '-') + ')')}</div>
            <div class="hist-meta">면적 ${esc(m.area_basis || '-')} / ${esc(m.area_match_status || '-')}${m.stale_reason ? ' · 사유 ' + esc(m.stale_reason) : ''}</div>
          </div>`).join('') || '<div class="hist-meta">실거래 통계가 아직 없습니다.</div>');
        const sl = Array.isArray(sources) ? sources : [];
        srcEl.innerHTML = `<div class="hist-meta">LH 알림정책: ${esc(chungyakCountLine(h.lh_policies))}</div>` + (sl.map(s => `
          <div class="hist-card" data-provider="${esc(s.source_provider)}">
            <div class="hist-card-top">
              <span><b>${esc(s.title || s.source_key)}</b> <span class="hist-meta">${esc(s.source_provider)} · ${esc(s.program_label || s.program_type || '-')}</span></span>
              <span class="hist-badge ${s.alert_policy === 'APPLYHOME_LEGACY' ? 'ok' : 'warn'}">${esc(s.alert_policy || '-')}</span>
            </div>
            <div class="hist-meta"><code>${esc(s.source_key)}</code> · ${esc(s.region_sido || s.region_name || '-')} · 공고 ${esc(s.announce_date || '-')} · 마감 ${esc(s.receipt_end || '-')} · 프로젝트 <code>${esc(s.canonical_project_id || '-')}</code></div>
          </div>`).join('') || '<div class="hist-meta">원천 공고가 없습니다.</div>');
      } catch (e) {
        if (statsEl) statsEl.innerHTML = '';
        marketEl.innerHTML = `<div style="color:var(--danger);">V2 현황 로드 실패: ${esc(e.message)}</div>`;
        srcEl.innerHTML = '';
      }
    }

    // 🛰 주거 통합 레이더 (read-only sidecar). Decimal 값은 문자열 그대로 esc() 출력 (float 변환 금지).
    async function loadChungyakWatchPanel() {
      const statsEl = document.getElementById('chungyakWatchStats');
      const runEl = document.getElementById('chungyakWatchRunList');
      const ruleEl = document.getElementById('chungyakWatchRuleList');
      const evEl = document.getElementById('chungyakWatchEventList');
      if (!runEl || !ruleEl || !evEl) return;
      try {
        const [health, rules, events, deliveries] = await Promise.all([
          req('/api/chungyak/watch-health?limit=10'),
          req('/api/chungyak/watch-rules?limit=30'),
          req('/api/chungyak/watch-events?limit=20'),
          req('/api/chungyak/watch-deliveries?limit=20'),
        ]);
        const h = health || {};
        const q = h.quota_today || {};
        const rs = h.rules || {};
        if (statsEl) {
          statsEl.innerHTML = [
            ['📌 활성 규칙', `${rs.active || 0}/${rs.total || 0}`],
            ['🟢 FRESH 배치', (h.run_status && h.run_status.FRESH) || 0],
            ['🧾 관측(ACTIVE)', (h.observations && h.observations.ACTIVE) || 0],
            ['📨 오늘 quota', `${q.used || 0} (${q.chats || 0}명)`],
          ].map(([label, n]) => `<div class="watch-stat"><b>${esc(n)}</b><span>${esc(label)}</span></div>`).join('');
        }
        const runs = Array.isArray(h.runs) ? h.runs : [];
        runEl.innerHTML = `<div class="hist-meta">배치: ${esc(chungyakCountLine(h.run_status))} · 이벤트: ${esc(chungyakCountLine(h.events))} · 발송: ${esc(chungyakCountLine(h.deliveries))} · 해제: ${esc((h.observations && h.observations.REVOKED) || 0)}</div>` + (runs.map(r => `
          <div class="hist-card" data-run-status="${esc(r.status)}">
            <div class="hist-card-top">
              <span><b>LAWD ${esc(r.scope_key)}</b> <span class="hist-meta">${esc(r.as_of_kst || '-')} · ${esc(r.months || '-')}개월</span></span>
              <span class="hist-badge ${r.status === 'FRESH' ? 'ok' : (r.status === 'RUNNING' ? 'warn' : 'bad')}">${esc(r.status)}</span>
            </div>
            <div class="hist-meta">페이지 ${esc(r.successful_pages ?? '-')}/${esc(r.required_pages ?? '-')} · 행 ${esc(r.row_count ?? '-')} · 신규 ${esc(r.new_observations ?? '-')} · 해제 ${esc(r.revoked_observations ?? '-')} · 이벤트 ${esc(r.events_created ?? '-')}${r.initial_backfill ? ' · 초기백필(무발송)' : ''}${r.error_detail ? ' · 사유 ' + esc(r.error_detail) : ''}</div>
          </div>`).join('') || '<div class="hist-meta">수집 배치가 아직 없습니다.</div>');
        const rl = Array.isArray(rules) ? rules : [];
        ruleEl.innerHTML = rl.map(w => `
          <div class="hist-card" data-rule-active="${w.is_active ? '1' : '0'}">
            <div class="hist-card-top">
              <span><b>${esc(w.label || w.apt_name || w.apt_seq || ('LAWD ' + w.lawd_cd))}</b> <span class="hist-meta">${esc(w.chat_id_masked)} · ${esc(w.target_kind)} v${esc(w.rule_version)}</span></span>
              <span class="hist-badge ${w.is_active ? 'ok' : 'bad'}">${w.is_active ? 'ACTIVE' : 'OFF'}</span>
            </div>
            <div class="hist-meta">LAWD ${esc(w.lawd_cd)}${w.apt_seq ? ' · aptSeq <code>' + esc(w.apt_seq) + '</code>' : ''} · 면적 ${esc(w.area_min_m2 || '-')}~${esc(w.area_max_m2 || '-')}㎡ ±${esc(w.area_tolerance_m2 || '-')} · 예산 ${esc(w.budget_manwon ? w.budget_manwon + '만' : '-')} · ${[w.notify_budget ? '예산' : '', w.notify_new_high ? '신고가' : '', w.notify_sharp_drop ? '급락' : ''].filter(Boolean).map(esc).join('/') || '-'}</div>
          </div>`).join('') || '<div class="hist-meta">주거 레이더 규칙이 없습니다.</div>';
        const el = Array.isArray(events) ? events : [];
        const dl = Array.isArray(deliveries) ? deliveries : [];
        const slotByEvent = {};
        dl.forEach(d => { slotByEvent[d.event_id] = d; });
        evEl.innerHTML = el.map(ev => {
          const d = slotByEvent[ev.event_id];
          return `
          <div class="hist-card" data-event-state="${esc(ev.state)}">
            <div class="hist-card-top">
              <span><b>${esc(ev.event_type)}</b> <span class="hist-meta">${esc(ev.chat_id_masked)} · rule ${esc(ev.rule_id)} v${esc(ev.rule_version)}</span></span>
              <span class="hist-badge ${ev.state === 'SENT' ? 'ok' : (ev.state === 'QUEUED_MORNING' || ev.state === 'PENDING' ? 'warn' : 'bad')}">${esc(ev.state)}</span>
            </div>
            <div class="hist-meta">거래가 ${esc(ev.metric_value || '-')}만 · 기준 ${esc(ev.baseline_value || '-')}만 · Δ ${esc(ev.delta_value || '-')}만${ev.delta_pct ? ' (' + esc(ev.delta_pct) + '%)' : ''} · 표본 ${esc(ev.sample_count ?? '-')} · ${esc(ev.source_freshness)} ${esc(ev.source_as_of_kst || '-')} · 예정 ${esc(ev.scheduled_at_kst || '-')}${d ? ' · 슬롯 ' + esc(d.quota_slot) + ' ' + esc(d.status) : ''}</div>
          </div>`;
        }).join('') || '<div class="hist-meta">감지된 레이더 이벤트가 없습니다.</div>';
      } catch (e) {
        if (statsEl) statsEl.innerHTML = '';
        runEl.innerHTML = `<div style="color:var(--danger);">주거 레이더 현황 로드 실패: ${esc(e.message)}</div>`;
        ruleEl.innerHTML = '';
        evEl.innerHTML = '';
      }
    }

    // 👵 SilverCare overview (read-only sidecar aggregate). All dynamic values go through esc().
    async function loadSilverOverview() {
      const statsEl = document.getElementById('silverStats');
      const syncEl = document.getElementById('silverSyncInfo');
      const govEl = document.getElementById('silverGov24List');
      const dispEl = document.getElementById('silverDispatchList');
      if (!statsEl || !syncEl || !govEl || !dispEl) return;
      try {
        const o = await req('/api/platform/silver/overview?limit=10');
        if (!o || !o.available) {
          statsEl.innerHTML = '';
          syncEl.innerHTML = '<div class="hist-meta">실버케어 DB(silver_care.sqlite3)가 아직 없습니다.</div>';
          govEl.innerHTML = '';
          dispEl.innerHTML = '';
          return;
        }
        const b = o.benefits || {}, p = o.parents || {}, ev = o.events || {}, ex = o.exclusions || {};
        statsEl.innerHTML = [
          ['📚 혜택(활성)', b.active], ['🆕 보조금24', b.gov24], ['👵 부모 프로필', p.total], ['📍 지역 승격', p.regional],
          ['🔎 검수 대기', b.review_required], ['✖ 영구 제외', ex.total], ['⏳ 알림 대기', ev.pending], ['✅ 알림 발송', ev.dispatched],
        ].map(([label, n]) => `<div class="watch-stat"><b>${esc(n ?? 0)}</b><span>${esc(label)}</span></div>`).join('');
        const sr = o.latest_sync;
        const types = Object.entries(ev.by_type || {}).map(([k, n]) => `${k} ${n}`).join(' · ');
        const missions = Object.entries(o.missions || {}).map(([k, n]) => `${k} ${n}`).join(' · ');
        syncEl.innerHTML = `
          <div class="hist-card" data-status="${esc(sr ? sr.status : 'NONE')}">
            <div class="hist-card-top"><span><b>${esc(sr ? sr.status : '동기화 이력 없음')}</b></span>
              <span class="hist-meta">${esc(sr ? sr.finished_at : '-')}</span></div>
            ${sr ? `<div class="hist-meta">페이지 ${esc(sr.pages_fetched)} · 수집 ${esc(sr.fetched_count)} · 신규 ${esc(sr.inserted_count)} · 갱신 ${esc(sr.updated_count)}</div>` : ''}
            ${sr && sr.error_message ? `<div class="hist-meta" style="color:var(--danger);">${esc(sr.error_message)}</div>` : ''}
            <div class="hist-meta">이벤트: ${esc(types || '-')}</div>
            <div class="hist-meta">미션: ${esc(missions || '-')} · 찜 ${esc(o.bookmarks ?? 0)} · 생월 입력 ${esc(p.with_birth_month ?? 0)}</div>
          </div>`;
        govEl.innerHTML = (o.recent_gov24 || []).map(g => `
          <div class="hist-card" data-status="${esc(g.review_status)}">
            <div class="hist-card-top"><span><b>${esc(g.title)}</b></span><span class="hist-meta">${esc(g.review_status)}</span></div>
            <div class="hist-meta">${esc(g.jurisdiction_type)} · ${esc(g.region_code)} · 마감 ${esc(g.application_end || '상시/미상')} (${esc(g.deadline_confidence)}) · 첫 수집 ${esc(g.first_seen_at || '-')}</div>
          </div>`).join('') || '<div class="hist-meta">수집된 보조금24 공고가 없습니다.</div>';
        dispEl.innerHTML = (o.dispatch || []).map(d => `
          <div class="hist-card" data-status="${esc(d.success === d.total ? 'SUCCESS' : 'PARTIAL')}">
            <div class="hist-card-top"><span><code>${esc(d.dispatch_key)}</code></span><span class="hist-meta">${esc(d.success)}/${esc(d.total)} 성공</span></div>
            <div class="hist-meta">${esc(d.last_sent_at)}</div>
          </div>`).join('') || '<div class="hist-meta">발송 이력이 없습니다.</div>';
      } catch (e) {
        statsEl.innerHTML = '';
        syncEl.innerHTML = `<div style="color:var(--danger);">실버케어 현황 로드 실패: ${esc(e.message)}</div>`;
        govEl.innerHTML = '';
        dispEl.innerHTML = '';
      }
    }

    (function bindSilverUi() {
      const btn = document.getElementById('silverRefreshBtn');
      if (btn) btn.addEventListener('click', () => loadSilverOverview());
    })();

    async function loadChannelHub() {
      const chEl = document.getElementById('channelHubChannels');
      const itEl = document.getElementById('channelHubItems');
      const dlEl = document.getElementById('channelHubDeliveries');
      const enEl = document.getElementById('channelHubEngagement');
      if (!chEl || !itEl || !dlEl || !enEl) return;
      try {
        const [channels, items, deliveries, reactions, funnel] = await Promise.all([
          req('/api/channel-hub/channels'),
          req('/api/channel-hub/items?limit=10'),
          req('/api/channel-hub/deliveries?limit=10'),
          req('/api/channel-hub/reactions?limit=10'),
          req('/api/channel-hub/funnel?limit=10'),
        ]);
        if (!Array.isArray(channels) || !channels.length) {
          chEl.innerHTML = '<div class="hist-meta">채널 허브 DB(channel_hub.sqlite3)가 아직 없습니다.</div>';
        } else {
          chEl.innerHTML = channels.map(c => {
            const paused = String(c.paused) === '1' || c.paused === true;
            const enabled = !(String(c.enabled) === '0' || c.enabled === false);
            const state = !enabled ? '⛔ 비활성' : (paused ? '⏸️ 일시중지' : '🟢 운영 중');
            const action = paused ? 'resume' : 'pause';
            const label = paused ? '▶️ 재개' : '⏸️ 일시중지';
            return `<div class="hist-card">
              <div><b>${esc(c.channel_key)}</b> · ${esc(state)} · CTA @${esc(c.cta_bot_username)}</div>
              <div class="hist-meta">오늘 ${esc(c.today_cap_used ?? 0)}/${esc(c.daily_cap)} (SENT ${esc(c.today_sent_count ?? 0)}) · 조용한 시간 ${esc(c.quiet_start_kst)}~${esc(c.quiet_end_kst)} KST · 간격 ${esc(c.min_spacing_seconds)}초</div>
              ${paused && c.pause_reason ? `<div class="hist-meta">사유: ${esc(c.pause_reason)}</div>` : ''}
              <div class="channel-hub-actions">
                <button type="button" class="btn btn-sm" data-channel-key="${esc(c.channel_key)}" data-action="${esc(action)}">${esc(label)}</button>
              </div>
            </div>`;
          }).join('');
        }
        itEl.innerHTML = (Array.isArray(items) && items.length) ? items.map(it => `<div class="hist-card">
            <div><b>${esc(it.channel_key)}</b> · ${esc(it.slug)} · rev ${esc(it.content_revision)}${String(it.is_sample) === '1' ? ' · 샘플' : ''}</div>
            <div class="hist-meta">${esc(it.source_kind)}:${esc(it.source_key)} · ${esc(it.updated_at)}</div>
            <div class="channel-hub-actions">
              <button type="button" class="btn btn-sm" data-channel-key="${esc(it.channel_key)}" data-slug="${esc(it.slug)}" data-action="preview">👁️ 미리보기</button>
            </div>
          </div>`).join('') : '<div class="hist-meta">아이템이 없습니다.</div>';
        dlEl.innerHTML = (Array.isArray(deliveries) && deliveries.length) ? deliveries.map(d => `<div class="hist-card">
            <div><b>${esc(d.status)}</b> · ${esc(d.channel_key)} · ${esc(d.dispatch_mode)} · rev ${esc(d.content_revision)}</div>
            <div class="hist-meta">${esc(d.item_id)} · 시도 ${esc(d.attempt_no)} · ${esc(d.sent_at || d.updated_at)}${d.error_code ? ' · ' + esc(d.error_code) : ''}</div>
          </div>`).join('') : '<div class="hist-meta">발송 원장이 비어 있습니다.</div>';
        const rx = (Array.isArray(reactions) ? reactions : []).map(r => `<div class="hist-card"><div>${esc(r.emoji)} ${esc(r.total_count)} · ${esc(r.channel_key)} #${esc(r.message_id)}</div></div>`);
        const fn = (Array.isArray(funnel) ? funnel : []).map(f => `<div class="hist-card"><div>🔗 ${esc(f.channel_key)} · ${esc(f.slug)} · ${esc(f.entry_date_kst)} · 진입 ${esc(f.entry_count)}</div></div>`);
        enEl.innerHTML = (rx.length || fn.length) ? rx.concat(fn).join('') : '<div class="hist-meta">반응·유입 기록이 없습니다.</div>';
      } catch (e) {
        chEl.innerHTML = `<div class="hist-meta">채널 허브 조회 실패: ${esc(e.message)}</div>`;
        itEl.innerHTML = '';
        dlEl.innerHTML = '';
        enEl.innerHTML = '';
      }
    }

    async function channelHubPreview(channelKey, slug) {
      const box = document.getElementById('channelHubPreview');
      if (!box) return;
      try {
        const p = await req(`/api/channel-hub/preview/${encodeURIComponent(channelKey)}/${encodeURIComponent(slug)}`);
        const btn = (p.reply_markup && p.reply_markup.inline_keyboard && p.reply_markup.inline_keyboard[0] && p.reply_markup.inline_keyboard[0][0]) || null;
        box.innerHTML = `<div class="hist-card">
          <div><b>미리보기</b> · ${esc(p.channel_key)} · ${esc(slug)} · 표시 ${esc(p.visible_length)}자 · ${esc(p.validation)}</div>
          <div class="channel-hub-preview">${esc(p.text_html)}</div>
          ${btn ? `<div class="hist-meta">버튼: ${esc(btn.text)} → ${esc(btn.url)}</div>` : '<div class="hist-meta">CTA 버튼 없음</div>'}
          <div class="hist-meta">※ 미리보기는 텔레그램으로 발송되지 않습니다.</div>
        </div>`;
      } catch (e) {
        box.innerHTML = `<div class="hist-meta">미리보기 실패: ${esc(e.message)}</div>`;
      }
    }

    async function channelHubSetPaused(channelKey, action) {
      try {
        const opts = { method: 'POST' };
        if (action === 'pause') {
          const reason = window.prompt('일시중지 사유 (선택)', '') || '';
          opts.body = { reason };
        }
        await req(`/api/channel-hub/channels/${encodeURIComponent(channelKey)}/${action}`, opts);
        toast(action === 'pause' ? '채널을 일시중지했습니다.' : '채널을 재개했습니다.');
      } catch (e) {
        toast(`채널 상태 변경 실패: ${e.message}`);
      }
      loadChannelHub();
    }

    (function bindChannelHubUi() {
      const refresh = document.getElementById('channelHubRefreshBtn');
      if (refresh) refresh.addEventListener('click', () => loadChannelHub());
      const card = document.getElementById('channelHubCard');
      if (!card) return;
      card.addEventListener('click', (ev) => {
        const btn = ev.target.closest('button[data-channel-key][data-action]');
        if (!btn) return;
        const key = btn.dataset.channelKey;
        const action = btn.dataset.action;
        if (action === 'preview') channelHubPreview(key, btn.dataset.slug || '');
        else if (action === 'pause' || action === 'resume') channelHubSetPaused(key, action);
      });
    })();

    (function bindChungyakUi() {
      const bind = (id, evt, fn) => { const el = document.getElementById(id); if (el) el.addEventListener(evt, fn); };
      bind('chungyakRefreshBtn', 'click', () => loadChungyakPanel());
      bind('chungyakStatusSel', 'change', () => loadChungyakPanel());
    })();

    async function loadDispatchHistory() {
      const tbody = document.getElementById('dispatchHistoryBody');
      loadDeliveryMonitor('history');
      try {
        const hp = new URLSearchParams();
        hp.set('limit', '50');
        const botF = document.getElementById('dispatchBotFilter');
        const stF = document.getElementById('dispatchStatusFilter');
        if (botF && botF.value) hp.set('bot_id', botF.value);
        if (stF && stF.value === 'failures') hp.set('only_failures', 'true');
        const jobs = await req('/api/history?' + hp.toString());
        if (!Array.isArray(jobs) || jobs.length === 0) {
          tbody.innerHTML = '<tr><td colspan="6" class="empty-cell" style="text-align:center; padding:28px; color:var(--text-muted);">발송 이력이 없습니다.</td></tr>';
          return;
        }
        const BOT_TOPIC_LABELS = {
          brief_bot: '📈 시황 브리핑',
          travel_bot: '✈️ 여행 특가',
          admission_bot: '🎓 입시',
          silver_bot: '👵 실버케어',
          kids_bot: '🍼 키즈',
          yolo_bot: '🏄 여가',
          menu_bot: '🧭 통합 구독',
          chungyak_bot: '🏠 청약 나침반',
          FINANCE: '📈 시황 브리핑',
          TRAVEL: '✈️ 여행 특가',
          EDUCATION: '🎓 입시',
          ADMISSION: '🎓 입시',
          SILVER: '👵 실버케어',
          KIDS: '🍼 키즈',
          YOLO: '🏄 여가',
          PORTAL: '🧭 통합 구독',
          CHUNGYAK: '🏠 청약 나침반',
        };
        tbody.innerHTML = jobs.map(j => {
          const total = Number(j.total_targets || 0);
          const ok = Number(j.success_count || 0);
          const pct = total > 0 ? Math.round((ok / total) * 100) : 0;
          const bk = String(j.batch_key || '');
          const manualBot = bk.indexOf('MANUAL:') === 0 ? bk.split(':')[1] : '';
          const rawKey = manualBot || j.topic || '-';
          const friendlyBot = BOT_TOPIC_LABELS[rawKey] || rawKey;
          return `
            <tr>
              <td data-label="발송 일시">${esc(utcToKst(j.finished_at || j.started_at))}</td>
              <td data-label="서비스 / 토픽"><b>${esc(friendlyBot)}</b>${manualBot ? ` <span class="hist-meta">(${esc(manualBot)})</span>` : ` <span class="hist-meta">${esc(j.topic || '')}</span>`}</td>
              <td data-label="유형">${dispatchKindLabel(j.kind, j.is_forced)}</td>
              <td data-label="성공률"><b>${pct}%</b> <span class="hist-meta">(${ok}/${total})</span></td>
              <td data-label="상태">${deliveryStatusBadge(j.status)}</td>
              <td data-label="상세"><button class="btn btn-sm hist-touch" type="button" data-ui-action="open-job-detail" data-job-id="${esc(j.job_id)}">상세보기</button></td>
            </tr>`;
        }).join('');
      } catch (e) {
        tbody.innerHTML = `<tr><td colspan="6" class="empty-cell" style="text-align:center; padding:28px; color:var(--danger);">발송 이력 로드 실패: ${esc(e.message)}</td></tr>`;
      }
    }

    // ---------------------------------------------------------------------
    // 📡 Delivery failure monitoring (KPI cards, unified failure feed, job-detail actions)
    // ---------------------------------------------------------------------
    const ERR_CAT_BADGES = {
      BOT_BLOCKED: ['🚫 403 차단', 'bad'],
      TRANSIENT_ERROR: ['⏳ 일시 오류', 'warn'],
      UNKNOWN_DELIVERY: ['⚠️ UNKNOWN', 'warn'],
      RATE_LIMIT: ['⏱️ 429 제한', 'info'],
    };
    const TOPIC_TO_BOT = { FINANCE: 'brief_bot', TRAVEL: 'travel_bot', ADMISSION: 'admission_bot', EDUCATION: 'admission_bot', KIDS: 'kids_bot', YOLO: 'yolo_bot', SILVER: 'silver_bot', CHUNGYAK: 'chungyak_bot', PORTAL: 'menu_bot' };
    const JD = { jobId: null, botId: null, rows: [] };

    function errorCategoryBadge(cat) {
      const b = ERR_CAT_BADGES[String(cat || '').toUpperCase()];
      return b ? `<span class="hist-badge ${b[1]}">${esc(b[0])}</span>` : '';
    }

    function jobBotId(job) {
      if (!job) return '';
      const bk = String(job.batch_key || '');
      if (bk.indexOf('MANUAL:') === 0) return bk.split(':')[1] || '';
      const fr = String(job.force_reason || '');
      if (fr.indexOf('MANUAL_BROADCAST:') === 0) return fr.slice('MANUAL_BROADCAST:'.length);
      return TOPIC_TO_BOT[String(job.topic || '').toUpperCase()] || '';
    }

    function renderDeliveryMonitor(host, d) {
      const box = document.getElementById(host === 'dashboard' ? 'dmKpiDashboard' : 'dmKpiHistory');
      const alertBox = document.getElementById(host === 'dashboard' ? 'dmAlertDashboard' : 'dmAlertHistory');
      if (!box) return;
      const rate = Number(d.success_rate_pct ?? 100);
      const badJobs = Number(d.failed_jobs || 0) + Number(d.partial_jobs || 0);
      const unk = Number((d.error_counts || {}).UNKNOWN_DELIVERY || 0);
      const blocked = Number(d.blocked_count || 0);
      const cards = [
        ['✅ 성공률', `${rate.toFixed(1)}%`, rate < 95],
        ['🚨 실패·부분실패 잡', `${badJobs}건`, badJobs > 0],
        ['⚠️ UNKNOWN', `${unk}건`, unk > 0],
        ['🚫 403 차단 감지', `${blocked}명`, blocked > 0],
      ];
      box.innerHTML = cards.map(c => `
        <button type="button" class="dm-kpi${c[2] ? ' alert' : ''}" data-dm-action="jump-failures">
          <span class="dm-kpi-label">${esc(c[0])}</span>
          <span class="dm-kpi-val">${esc(c[1])}</span>
        </button>`).join('');
      if (alertBox) {
        const msgs = [];
        if (badJobs > 0) msgs.push(`실패·부분실패 잡 ${badJobs}건`);
        if (blocked > 0) msgs.push(`봇 차단(403) ${blocked}명 정리 필요`);
        if (unk > 0) msgs.push(`UNKNOWN ${unk}건 확인 필요`);
        alertBox.innerHTML = msgs.length ? `<div class="dm-alert-banner">🚨 최근 ${esc(d.window_hours || 24)}시간 경보: ${esc(msgs.join(' · '))}</div>` : '';
      }
    }

    function renderFailureFeed(d) {
      const feed = document.getElementById('dmFailureFeed');
      if (!feed) return;
      const items = Array.isArray(d.recent_failures) ? d.recent_failures : [];
      if (items.length === 0) {
        feed.innerHTML = '<div class="hist-meta">최근 24시간 발송 오류가 없습니다. ✅</div>';
        return;
      }
      feed.innerHTML = items.map(f => {
        const src = f.source === 'JOB' ? '정기/수동' : (f.source === 'CHUNGYAK' ? '청약' : '맞춤 알림');
        const who = f.display_name || f.chat_id || '-';
        const jobBtn = f.job_id ? `<button type="button" class="btn btn-sm hist-touch" data-dm-action="open-job" data-job-id="${esc(f.job_id)}">상세</button>` : '';
        return `
          <div class="hist-card">
            <div class="hist-card-top">
              <span><b>${esc(who)}</b> <span class="hist-meta"><code>${esc(f.chat_id || '')}</code></span></span>
              <span>${errorCategoryBadge(f.error_category)} ${deliveryStatusBadge(f.status)}</span>
            </div>
            <div class="hist-meta">${esc(src)} · ${esc(f.bot_id || f.topic || '-')} · ${esc(utcToKst(f.occurred_at))}</div>
            ${f.error_detail ? `<div class="hist-diff-line" style="color:var(--danger);">${esc(f.error_detail)}</div>` : ''}
            ${jobBtn}
          </div>`;
      }).join('');
    }

    async function loadDeliveryMonitor(host) {
      const box = document.getElementById(host === 'dashboard' ? 'dmKpiDashboard' : 'dmKpiHistory');
      try {
        // _retriedAuth: never pop the token modal from a background KPI refresh.
        const d = await req('/api/platform/delivery-monitor?hours=24&limit=30', { _retriedAuth: true });
        renderDeliveryMonitor(host, d);
        if (host === 'history') renderFailureFeed(d);
      } catch (e) {
        if (box) box.innerHTML = `<div class="hist-meta">발송 모니터링 로드 실패: ${esc(e.message)}</div>`;
        const feed = document.getElementById('dmFailureFeed');
        if (host === 'history' && feed) feed.innerHTML = `<div class="hist-meta">오류 피드 로드 실패: ${esc(e.message)}</div>`;
      }
    }

    function jumpToFailureView() {
      const stF = document.getElementById('dispatchStatusFilter');
      if (stF) stF.value = 'failures';
      HIST.subpane = 'dispatch';
      switchTab('history');
      setTimeout(() => {
        const anchor = document.getElementById('dispatchHistoryBody');
        if (anchor && anchor.scrollIntoView) anchor.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }, 150);
    }

    function jdRefreshCounts() {
      const picks = Array.from(document.querySelectorAll('#jobDetailList .jd-pick'));
      const inclUnknown = document.getElementById('jdIncludeUnknown').checked;
      picks.forEach(p => {
        if (p.dataset.status === 'UNKNOWN') {
          p.disabled = !inclUnknown;
          if (!inclUnknown) p.checked = false;
        }
      });
      document.getElementById('jdUnknownWarn').hidden = !inclUnknown;
      document.getElementById('jdRetryCount').textContent = String(picks.filter(p => p.checked && !p.disabled).length);
    }

    function jdBlockedTargets() {
      return JD.rows.filter(r => r.error_category === 'BOT_BLOCKED' && String(r.user_status || '').toUpperCase() !== 'BLOCKED').map(r => String(r.chat_id));
    }

    async function openJobDetail(jobId) {
      document.getElementById('jobDetailTitle').textContent = `📨 발송 상세 · ${jobId}`;
      document.getElementById('jobDetailSummary').textContent = '';
      document.getElementById('jobDetailActions').hidden = true;
      document.getElementById('jdBlockedPanel').hidden = true;
      document.getElementById('jdIncludeUnknown').checked = false;
      JD.jobId = jobId; JD.botId = null; JD.rows = [];
      const list = document.getElementById('jobDetailList');
      list.innerHTML = '<div class="hist-meta">불러오는 중...</div>';
      document.getElementById('jobDetailModal').classList.add('open');
      try {
        const res = await req(`/api/history/${encodeURIComponent(jobId)}/details`);
        const rows = res.recipients || [];
        JD.rows = rows;
        JD.botId = jobBotId(res.job);
        const cnt = { SENT: 0, FAILED: 0, UNKNOWN: 0, OTHER: 0 };
        rows.forEach(r => { const s = String(r.status || '').toUpperCase(); if (s === 'SENT') cnt.SENT++; else if (s === 'FAILED') cnt.FAILED++; else if (s === 'UNKNOWN') cnt.UNKNOWN++; else cnt.OTHER++; });
        document.getElementById('jobDetailSummary').textContent = `총 ${rows.length}명 · 성공 ${cnt.SENT} · 실패 ${cnt.FAILED} · UNKNOWN ${cnt.UNKNOWN} · 기타 ${cnt.OTHER}` + (JD.botId ? ` · 서비스 ${JD.botId}` : '');
        list.innerHTML = rows.map(r => {
          const s = String(r.status || '').toUpperCase();
          const pick = (s === 'FAILED' || s === 'UNKNOWN')
            ? `<label class="jd-pick-label"><input type="checkbox" class="jd-pick" data-chat-id="${esc(r.chat_id)}" data-status="${esc(s)}" ${s === 'FAILED' ? 'checked' : 'disabled'} /></label>`
            : '';
          const blockedTag = String(r.user_status || '').toUpperCase() === 'BLOCKED' ? ' <span class="hist-badge bad">차단됨</span>' : '';
          return `
          <div class="hist-card">
            <div class="hist-card-top">
              <span>${pick}<b>${esc(r.name || '-')}</b> <span class="hist-meta"><code>${esc(r.chat_id)}</code></span>${blockedTag}</span>
              <span>${errorCategoryBadge(r.error_category)} ${deliveryStatusBadge(r.status)}</span>
            </div>
            ${r.error_detail ? `<div class="hist-diff-line" style="color:var(--danger);">${esc(r.error_detail)}</div>` : ''}
            <div class="hist-meta">${esc(utcToKst(r.updated_at))}</div>
          </div>`;
        }).join('') || '<div class="hist-meta">수신자 스냅샷이 없습니다.</div>';
        const hasActions = (cnt.FAILED + cnt.UNKNOWN) > 0 || jdBlockedTargets().length > 0;
        document.getElementById('jobDetailActions').hidden = !hasActions;
        document.getElementById('jdBlockedCount').textContent = String(jdBlockedTargets().length);
        const unsubRadio = document.querySelector('input[name="jdBlockedAction"][value="UNSUBSCRIBE_BOT"]');
        const blockRadio = document.querySelector('input[name="jdBlockedAction"][value="BLOCK_USER"]');
        if (unsubRadio && blockRadio) {
          unsubRadio.disabled = !JD.botId;
          if (!JD.botId) blockRadio.checked = true; else unsubRadio.checked = true;
        }
        jdRefreshCounts();
      } catch (e) {
        list.innerHTML = `<div style="color:var(--danger);">상세 로드 실패: ${esc(e.message)}</div>`;
      }
    }

    async function jdApplyBlocked() {
      const chatIds = jdBlockedTargets();
      if (chatIds.length === 0) { toast('정리할 차단 유저가 없습니다.'); return; }
      const sel = document.querySelector('input[name="jdBlockedAction"]:checked');
      const action = sel ? sel.value : 'UNSUBSCRIBE_BOT';
      if (action === 'UNSUBSCRIBE_BOT' && !JD.botId) { alert('이 잡의 서비스를 확인할 수 없어 구독 해지를 할 수 없습니다. 전체 차단을 선택하세요.'); return; }
      const label = action === 'BLOCK_USER' ? '전체 차단(모든 서비스 구독 해지 + 차단 상태)' : `${JD.botId} 구독 해지`;
      if (!confirm(`403 차단 유저 ${chatIds.length}명을 ${label} 처리하시겠습니까?\\n(텔레그램 메시지는 발송되지 않습니다)`)) return;
      try {
        const res = await req('/api/platform/users/handle-blocked', {
          method: 'POST',
          body: { chat_ids: chatIds, action, bot_id: JD.botId || null },
        });
        toast(`🚫 차단 유저 정리: 성공 ${Number(res.succeeded || 0)} / 실패 ${Number(res.failed || 0)}`);
        openJobDetail(JD.jobId);
        loadDeliveryMonitor('history');
      } catch (e) {
        alert('차단 유저 정리 실패: ' + e.message);
      }
    }

    function jdStartRetry() {
      const picks = Array.from(document.querySelectorAll('#jobDetailList .jd-pick')).filter(p => p.checked && !p.disabled);
      if (picks.length === 0) { toast('재발송할 실패자를 선택하세요.'); return; }
      if (!JD.botId) { alert('이 잡의 발송 서비스를 확인할 수 없어 재발송할 수 없습니다.'); return; }
      const includeUnknown = document.getElementById('jdIncludeUnknown').checked && picks.some(p => p.dataset.status === 'UNKNOWN');
      const targetChatIds = picks.map(p => p.dataset.chatId);
      closeModal('jobDetailModal');
      openBriefingModal(JD.botId, { sourceJobId: JD.jobId, targetChatIds, includeUnknown });
    }

    (function bindDeliveryMonitorUi() {
      document.addEventListener('click', (ev) => {
        const el = ev.target.closest('[data-dm-action]');
        if (!el) return;
        const act = el.dataset.dmAction;
        if (act === 'jump-failures') jumpToFailureView();
        else if (act === 'refresh') loadDeliveryMonitor(el.dataset.dmHost || 'history');
        else if (act === 'open-job' && el.dataset.jobId) openJobDetail(el.dataset.jobId);
      });
      const jdModal = document.getElementById('jobDetailModal');
      if (jdModal) {
        jdModal.addEventListener('click', (ev) => {
          const el = ev.target.closest('[data-jd-action]');
          if (!el) return;
          const act = el.dataset.jdAction;
          if (act === 'retry') jdStartRetry();
          else if (act === 'blocked') document.getElementById('jdBlockedPanel').hidden = !document.getElementById('jdBlockedPanel').hidden;
          else if (act === 'blocked-apply') jdApplyBlocked();
        });
        jdModal.addEventListener('change', (ev) => {
          const t = ev.target;
          if (!t) return;
          if (t.hasAttribute('data-jd-include-unknown') || t.classList.contains('jd-pick')) jdRefreshCounts();
        });
      }
      ['dispatchBotFilter', 'dispatchStatusFilter'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('change', () => loadDispatchHistory());
      });
    })();

    function debouncedLoadAuditLogs() {
      clearTimeout(auditSearchDebounce);
      auditSearchDebounce = setTimeout(() => { HIST.auditOffset = 0; loadAuditLogs(); }, 250);
    }

    function pageAuditLogs(dir) {
      const next = HIST.auditOffset + dir * HIST.auditLimit;
      if (next < 0 || next >= Math.max(HIST.auditTotal, 1)) return;
      HIST.auditOffset = next;
      loadAuditLogs();
    }

    async function loadAuditLogs() {
      const tbody = document.getElementById('auditHistoryBody');
      const p = new URLSearchParams();
      const q = document.getElementById('auditSearch').value.trim();
      const action = document.getElementById('auditActionSel').value;
      if (q) p.set('q', q);
      if (action) p.set('action', action);
      p.set('limit', HIST.auditLimit);
      p.set('offset', HIST.auditOffset);
      try {
        const res = await req('/api/platform/audit-logs?' + p.toString());
        const logs = res.logs || [];
        HIST.auditTotal = Number(res.total || 0);
        const start = HIST.auditTotal === 0 ? 0 : HIST.auditOffset + 1;
        document.getElementById('auditPageInfo').textContent = `${start}–${HIST.auditOffset + logs.length} / 총 ${HIST.auditTotal}건`;
        document.getElementById('auditPrevBtn').disabled = HIST.auditOffset <= 0;
        document.getElementById('auditNextBtn').disabled = HIST.auditOffset + HIST.auditLimit >= HIST.auditTotal;
        if (logs.length === 0) {
          tbody.innerHTML = '<tr><td colspan="5" class="empty-cell" style="text-align:center; padding:28px; color:var(--text-muted);">해당 조건의 감사 이력이 없습니다.</td></tr>';
          return;
        }
        tbody.innerHTML = logs.map(l => `
          <tr>
            <td data-label="일시" style="white-space:nowrap;">${esc((l.logged_at || '').slice(0, 16))}</td>
            <td data-label="대상 유저"><div>${auditUserLabel(l)}</div></td>
            <td data-label="구분">${auditActionBadge(l.action)}</td>
            <td data-label="변경 상세"><div>${formatAuditDetail(l)}</div></td>
            <td data-label="작업자">${esc(l.actor || '-')}</td>
          </tr>`).join('');
      } catch (e) {
        tbody.innerHTML = `<tr><td colspan="5" class="empty-cell" style="text-align:center; padding:28px; color:var(--danger);">감사 이력 로드 실패: ${esc(e.message)}</td></tr>`;
      }
    }

    function switchUserHistoryTab(tab) {
      document.querySelectorAll('#userHistoryModal .uh-tab-btn').forEach(b => b.classList.toggle('active', b.dataset.uhtab === tab));
      document.getElementById('uhPaneAudit').style.display = tab === 'audit' ? '' : 'none';
      document.getElementById('uhPaneDelivery').style.display = tab === 'delivery' ? '' : 'none';
    }

    async function openUserHistoryModal(userId) {
      const u = (S.users || []).find(x => String(x.telegram_user_id) === String(userId));
      document.getElementById('userHistoryTitle').textContent = `📜 ${u ? (u.full_name || userId) : userId} 이력`;
      const auditEl = document.getElementById('uhPaneAudit');
      const delivEl = document.getElementById('uhPaneDelivery');
      auditEl.innerHTML = '<div class="hist-meta">불러오는 중...</div>';
      delivEl.innerHTML = '<div class="hist-meta">불러오는 중...</div>';
      switchUserHistoryTab('audit');
      document.getElementById('userHistoryModal').classList.add('open');
      try {
        const res = await req(`/api/platform/users/${encodeURIComponent(userId)}/history`);
        auditEl.innerHTML = (res.audit_logs || []).map(l => `
          <div class="hist-card">
            <div class="hist-card-top">
              ${auditActionBadge(l.action)}
              <span class="hist-meta">${esc((l.logged_at || '').slice(0, 16))} · ${esc(l.actor || '-')}</span>
            </div>
            ${formatAuditDetail(l)}
          </div>`).join('') || '<div class="hist-meta">정보·등급 변경 이력이 없습니다.</div>';
        delivEl.innerHTML = (res.delivery_history || []).map(h => `
          <div class="hist-card">
            <div class="hist-card-top">
              <span><b>${esc(h.topic || '-')}</b> ${dispatchKindLabel(h.kind, h.is_forced)}</span>
              ${deliveryStatusBadge(h.recipient_status)}
            </div>
            ${h.error_detail ? `<div class="hist-diff-line" style="color:var(--danger);">${esc(h.error_detail)}</div>` : ''}
            <div class="hist-meta">${esc(utcToKst(h.finished_at || h.started_at || h.updated_at))} · <code>${esc(h.job_id)}</code></div>
          </div>`).join('') || '<div class="hist-meta">메시지 수신 이력이 없습니다.</div>';
      } catch (e) {
        auditEl.innerHTML = `<div style="color:var(--danger);">이력 로드 실패: ${esc(e.message)}</div>`;
        delivEl.innerHTML = '';
      }
    }

    async function saveThresholds() {
      try {
        await req('/api/settings', { method: 'POST', body: { thresholds: S.thresholds } });
        toast('✅ 임계치가 저장되었습니다.');
      } catch (e) {
        alert(e.message);
      }
    }

    // =========================================================================
    // FLOATING SIMULATOR
    // =========================================================================
    async function openSimModal(defaultBotId = null) {
      const [uRes, bRes] = await Promise.all([req('/api/platform/users'), req('/api/platform/bots')]);
      S.users = uRes.users || [];
      S.bots = bRes.bots || [];

      const uSel = document.getElementById('simUserSel');
      uSel.innerHTML = S.users.map(u =>
        `<option value="${esc(u.telegram_user_id)}">${esc(u.full_name)} [${u.tier} · ${u.used_slots}/${u.is_unlimited ? '∞' : u.max_slots}]</option>`
      ).join('') || '<option value="99001">테스트유저</option>';

      const bSel = document.getElementById('simBotSel');
      bSel.innerHTML = S.bots.map(b =>
        `<option value="${esc(b.bot_id)}">${esc(b.icon_emoji)} ${esc(b.name)}</option>`
      ).join('');
      if (defaultBotId) bSel.value = defaultBotId;

      document.getElementById('simModal').classList.add('open');
      if (defaultBotId) runSim('/start');
    }

    function clearSim() {
      document.getElementById('simChatBox').innerHTML = '';
    }

    async function runSim(cmd, callbackData = null, targetBotId = null) {
      const uid = document.getElementById('simUserSel').value || '99001';
      const bid = targetBotId || document.getElementById('simBotSel').value;
      if (targetBotId) document.getElementById('simBotSel').value = targetBotId;

      const box = document.getElementById('simChatBox');
      if (box.querySelector('div[style*="text-align:center"]')) box.innerHTML = '';

      if (cmd) {
        const ub = document.createElement('div');
        ub.className = 'sim-user-bubble';
        ub.textContent = `[${bid}] ${cmd}`;
        box.appendChild(ub);
      }

      try {
        const res = await req('/api/platform/simulate', {
          method: 'POST',
          body: { bot_id: bid, telegram_user_id: uid, text: cmd, callback_data: callbackData }
        });
        if (res.callback_toast) toast(res.callback_toast);

        const bb = document.createElement('div');
        bb.className = 'sim-bubble';
        bb.innerHTML = res.reply_html;
        box.appendChild(bb);

        if (res.inline_keyboard && res.inline_keyboard.length > 0) {
          res.inline_keyboard.forEach(row => {
            row.forEach(btn => {
              const b = document.createElement('button');
              b.type = 'button';
              b.className = 'sim-kb-btn';
              b.textContent = btn.text;
              b.addEventListener('click', () => {
                if (btn.callback_data) runSim(null, btn.callback_data, bid);
                else if (btn.url) window.open(btn.url, '_blank', 'noopener');
              });
              box.appendChild(b);
            });
          });
        }
        box.scrollTop = box.scrollHeight;
        if (S.activeTab === 'users') loadUsers();
      } catch (e) {
        toast('시뮬레이션 에러: ' + e.message);
      }
    }

    async function syncAllBots() {
      toast('📥 텔레그램 최신 대화 동기화 중...');
      try {
        const res = await req('/api/platform/bots/sync-all', { method: 'POST' });
        toast(`✅ 대화 동기화 완료 (${res.total_processed}건 처리)`);
        refreshCurrentTab();
      } catch (e) {
        toast(e.message);
      }
    }

    // Splash Loader Control
    let splashTimer = null;
    let splashHidden = false;

    function initSplashLoader() {
      // If server takes more than 2.5s (Cold Start on Render), show helpful message and progress bar
      splashTimer = setTimeout(() => {
        if (!splashHidden) {
          const wrap = document.getElementById('splashProgressWrap');
          const txt = document.getElementById('splashStatusText');
          if (wrap) wrap.style.display = 'block';
          if (txt) txt.textContent = '⚡ 데이터 응답 대기 중...';
        }
      }, 2500);

      // Maximum 8s safety fallback to prevent UI block if an endpoint fails
      setTimeout(hideSplashLoader, 8000);
    }

    function hideSplashLoader() {
      if (splashHidden) return;
      splashHidden = true;
      if (splashTimer) clearTimeout(splashTimer);
      const el = document.getElementById('appSplashLoader');
      if (el) {
        el.classList.add('fade-out');
        setTimeout(() => { el.style.display = 'none'; }, 450);
      }
    }

    // =========================================================================
    // PENDING UPGRADE BADGES
    // =========================================================================
    function updatePendingBadges(count) {
      ['userPendingBadge', 'bnavPendingBadge', 'userSubTabUpgradeBadge'].forEach(id => {
        const badge = document.getElementById(id);
        if (!badge) return;
        if (count > 0) {
          badge.textContent = count > 99 ? '99+' : String(count);
          badge.style.display = 'inline-flex';
        } else {
          badge.textContent = '';
          badge.style.display = 'none';
        }
      });
    }

    // =========================================================================
    // TELEGRAM DEEP-LINK (?tab=users&req_id=123)
    // =========================================================================
    const DEEPLINK_TABS = ['users', 'bots', 'dashboard', 'history', 'kids'];

    function highlightRequestCard(reqId) {
      switchUserSubTab('upgrades');
      const safeId = String(reqId).replace(/[^0-9A-Za-z_-]/g, '');
      if (!safeId) return;
      let card = document.querySelector('[data-req-card-id="' + safeId + '"]');
      if (!card) {
        const btn = document.querySelector('[data-req-id="' + safeId + '"]');
        card = btn ? (btn.closest('[data-req-card-id]') || btn.closest('tr') || btn) : null;
      }
      if (!card) {
        toast('ℹ️ 해당 등업 신청은 이미 처리되었거나 찾을 수 없습니다.');
        return;
      }
      card.scrollIntoView({ behavior: 'smooth', block: 'center' });
      card.classList.remove('req-card-highlight');
      void card.offsetWidth;
      card.classList.add('req-card-highlight');
      setTimeout(() => card.classList.remove('req-card-highlight'), 3000);

      // Auto-expand and highlight corresponding user accordion item
      const reqObj = (S.upgradeRequests || []).find(r => String(r.id) === String(safeId));
      if (reqObj && reqObj.telegram_user_id) {
        toggleUserAccordion(reqObj.telegram_user_id, true);
        const userItem = document.querySelector(`[data-user-card-id="${reqObj.telegram_user_id}"]`);
        if (userItem) {
          userItem.classList.remove('req-card-highlight');
          void userItem.offsetWidth;
          userItem.classList.add('req-card-highlight');
          setTimeout(() => userItem.classList.remove('req-card-highlight'), 3000);
        }
      }
    }

    async function applyDeepLink() {
      const params = new URLSearchParams(window.location.search);
      const urlToken = (params.get('token') || params.get('admin_token') || '').trim();
      if (urlToken) {
        localStorage.setItem('admin_api_token', urlToken);
      }
      updateAdminTokenBadge();

      let tab = (params.get('tab') || '').toLowerCase();
      const reqId = params.get('req_id');
      const isUpgradeTarget = (tab === 'upgrade' || Boolean(reqId));
      if (isUpgradeTarget) tab = 'users';
      if (!DEEPLINK_TABS.includes(tab)) tab = 'dashboard';

      // Strip one-shot deep-link & token params so they don't remain exposed in URL bar
      if (params.has('tab') || params.has('req_id') || params.has('token') || params.has('admin_token')) {
        params.delete('tab');
        params.delete('req_id');
        params.delete('token');
        params.delete('admin_token');
        const qs = params.toString();
        try {
          window.history.replaceState(null, '', window.location.pathname + (qs ? '?' + qs : '') + window.location.hash);
        } catch (e) { /* ignore */ }
      }

      await switchTab(tab);
      if (isUpgradeTarget) {
        switchUserSubTab('upgrades');
      }
      if (tab === 'users' && reqId) highlightRequestCard(reqId);
    }

    // =========================================================================
    // 7-BOT TRAFFIC LIGHTS & SCHEDULER COUNTDOWN
    // =========================================================================
    const HEALTH_BOTS = [
      { ids: ['menu_bot'], label: '🧭 메뉴' },
      { ids: ['brief_bot'], label: '📈 시황' },
      { ids: ['travel_bot'], label: '✈️ 여행' },
      { ids: ['admission_bot', 'edu_bot'], label: '🎓 입시' },
      { ids: ['silver_bot'], label: '👵 실버' },
      { ids: ['kids_bot'], label: '👶 키즈' },
      { ids: ['yolo_bot'], label: '🏄 여가' },
      { ids: ['chungyak_bot'], label: '🏠 청약' },
    ];
    const HEALTH_POLL_MS = 20000;
    const WEEKDAYS_KO = ['일', '월', '화', '수', '목', '금', '토'];
    const H = { nextTargetMs: null, nextLabel: '', clockOffsetMs: 0, schedulerState: 'loading', refreshing: false, lastFetchMs: 0 };

    function parseKstToMs(s) {
      if (!s) return null;
      const clean = String(s).replace(' KST', '').trim().replace(' ', 'T');
      const ms = Date.parse(clean + '+09:00');
      return isNaN(ms) ? null : ms;
    }

    function buildScheduleLabel(s) {
      const clean = String(s).replace(' KST', '').trim();
      const [datePart, timePart] = clean.split(' ');
      const [y, m, d] = (datePart || '').split('-').map(Number);
      const hhmm = (timePart || '').slice(0, 5);
      const wd = (y && m && d) ? WEEKDAYS_KO[new Date(Date.UTC(y, m - 1, d)).getUTCDay()] : '';
      const kind = hhmm.startsWith('06') ? '장전 시황 브리핑' : (hhmm.startsWith('15') ? '마감 시황 브리핑' : '시황 브리핑');
      return `${m}/${d}(${wd}) ${hhmm} ${kind}`;
    }

    function renderTrafficLights(data) {
      const wrap = document.getElementById('botTrafficLights');
      if (!wrap) return;
      const active = new Set((data && data.active_workers) || []);
      wrap.innerHTML = HEALTH_BOTS.map(b => {
        const up = b.ids.some(id => active.has(id));
        return `<span class="bot-light-chip${up ? '' : ' down'}" title="${up ? '실시간 폴링 가동 중' : '중단 또는 토큰 없음'}">${up ? '🟢' : '🔴'} ${esc(b.label)}</span>`;
      }).join('');
      renderHeaderMiniHealth(data);
    }

    function renderHeaderMiniHealth(data) {
      const chip = document.getElementById('headerMiniHealth');
      if (!chip) return;
      const total = HEALTH_BOTS.length;
      chip.classList.remove('is-down', 'is-unknown');
      if (!data) {
        chip.classList.add('is-unknown');
        chip.textContent = '⚪ 상태 확인 불가';
        return;
      }
      const active = new Set(data.active_workers || []);
      const up = HEALTH_BOTS.filter(b => b.ids.some(id => active.has(id))).length;
      if (up < total) chip.classList.add('is-down');
      const down = up < total;
      // Mobile hides .hmh-word → compact "🟢 8/8"; desktop shows "🟢 정상 8/8"
      chip.innerHTML = `<span>${down ? '🔴' : '🟢'}</span> <span class="hmh-word">${down ? '이상' : '정상'}</span> <span>${Number(up)}/${Number(total)}</span>`;
      chip.title = `${down ? '🔴 이상' : '🟢 정상'} ${up}/${total} — 서비스 가동 상태 보기`;
    }

    function tickSchedulerTimer() {
      const el = document.getElementById('schedulerTimer');
      if (!el) return;
      if (H.schedulerState === 'loading') { el.textContent = '⏰ 다음 발송: 확인 중...'; return; }
      if (H.schedulerState === 'error') { el.textContent = '⏰ 다음 발송: 상태 조회 실패'; return; }
      if (H.schedulerState === 'off' || !H.nextTargetMs) { el.textContent = '⏰ 다음 발송: 스케줄러 비활성'; return; }

      const remainSec = Math.floor((H.nextTargetMs - (Date.now() + H.clockOffsetMs)) / 1000);
      if (remainSec <= 0) {
        el.textContent = `⏰ ${H.nextLabel} 발송 진행 중...`;
        if (remainSec < -5 && Date.now() - H.lastFetchMs > 10000) refreshBotHealth();
        return;
      }
      const days = Math.floor(remainSec / 86400);
      const rest = remainSec % 86400;
      const pad = n => String(n).padStart(2, '0');
      const hms = `${pad(Math.floor(rest / 3600))}:${pad(Math.floor((rest % 3600) / 60))}:${pad(rest % 60)}`;
      el.textContent = `⏰ 다음 발송: ${H.nextLabel} (D-${days} ${hms} 남음)`;
    }

    async function refreshBotHealth() {
      if (H.refreshing) return;
      H.refreshing = true;
      H.lastFetchMs = Date.now();
      try {
        // /healthz returns 503 with a valid JSON body when DEGRADED, so read it regardless of status
        const res = await fetch('/healthz', { cache: 'no-store' });
        const data = await res.json();
        renderTrafficLights(data);

        const serverNow = parseKstToMs(data.timestamp_kst);
        if (serverNow) H.clockOffsetMs = serverNow - Date.now();

        const sched = data.briefing_scheduler || {};
        const nextStr = sched.next_scheduled_kst;
        H.nextTargetMs = parseKstToMs(nextStr);
        H.nextLabel = nextStr ? buildScheduleLabel(nextStr) : '';
        H.schedulerState = (sched.is_running && H.nextTargetMs) ? 'on' : 'off';
      } catch (e) {
        renderTrafficLights(null);
        H.schedulerState = 'error';
      } finally {
        H.refreshing = false;
        tickSchedulerTimer();
      }
    }

    // Poll only while the console is visible AND focused (saves server load from idle background tabs)
    function healthPollAllowed() {
      return !document.hidden && (typeof document.hasFocus !== 'function' || document.hasFocus());
    }

    function initBotHealthStrip() {
      refreshBotHealth();
      setInterval(() => { if (healthPollAllowed()) refreshBotHealth(); }, HEALTH_POLL_MS);
      setInterval(tickSchedulerTimer, 1000);
      document.addEventListener('visibilitychange', () => { if (healthPollAllowed()) refreshBotHealth(); });
      window.addEventListener('focus', () => { if (healthPollAllowed() && Date.now() - H.lastFetchMs > 5000) refreshBotHealth(); });
    }

    // =========================================================================
    // 🔒 ADMIN ENTRY LOGIN GATE
    // =========================================================================
    let _adminConsoleStarted = false;

    function isAuthRequired() {
      return document.body.dataset.authRequired === 'true';
    }

    function updateLogoutButton() {
      const btn = document.getElementById('btnAdminLogout');
      if (!btn) return;
      const show = isAuthRequired() && document.body.dataset.authenticated === 'true';
      btn.style.display = show ? '' : 'none';
    }

    function showAdminLoginGate(message = '') {
      document.body.dataset.authRequired = 'true';
      document.body.dataset.authenticated = 'false';
      hideSplashLoader();
      updateLogoutButton();
      const err = document.getElementById('loginErrorMsg');
      if (err) err.textContent = message || '';
      const input = document.getElementById('loginPasswordInput');
      if (input) setTimeout(() => input.focus(), 50);
    }

    function startAdminConsole() {
      if (_adminConsoleStarted) {
        refreshCurrentTab();
        return;
      }
      _adminConsoleStarted = true;
      initBotHealthStrip();
      applyDeepLink();
    }

    async function submitAdminLogin(ev) {
      if (ev) ev.preventDefault();
      const input = document.getElementById('loginPasswordInput');
      const remember = document.getElementById('loginRememberCheck');
      const btn = document.getElementById('loginSubmitBtn');
      const err = document.getElementById('loginErrorMsg');
      const password = input ? input.value : '';
      if (!password.trim()) {
        if (err) err.textContent = '비밀번호를 입력해 주세요.';
        return;
      }
      if (btn) { btn.disabled = true; btn.textContent = '로그인 중...'; }
      if (err) err.textContent = '';
      try {
        const res = await fetch('/api/login', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password, remember: !!(remember && remember.checked) }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 429) {
          const wait = res.headers.get('Retry-After') || '60';
          if (err) err.textContent = '로그인 시도가 너무 많습니다. ' + wait + '초 후 다시 시도해 주세요.';
          return;
        }
        if (!res.ok) {
          if (err) err.textContent = data.detail || '비밀번호가 올바르지 않습니다.';
          if (input) { input.select(); }
          return;
        }
        if (input) input.value = '';
        document.body.dataset.authRequired = data.auth_required === false ? 'false' : 'true';
        document.body.dataset.authenticated = 'true';
        updateLogoutButton();
        toast('🔓 관리자 로그인되었습니다.');
        startAdminConsole();
      } catch (e) {
        if (err) err.textContent = '로그인 요청 실패: ' + (e && e.message ? e.message : '네트워크 오류');
      } finally {
        if (btn) { btn.disabled = false; btn.textContent = '로그인'; }
      }
    }

    async function logoutAdmin() {
      if (!confirm('관리자 콘솔에서 로그아웃하시겠습니까?')) return;
      try {
        await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' });
      } catch (e) { /* ignore */ }
      showAdminLoginGate('로그아웃되었습니다.');
    }

    // [ADMIN-SYNC-04] CSP-safe delegated UI actions — no inline on* handlers.
    // Dynamic values travel only through esc()-escaped data-* attributes and are read via element.dataset.
    const UI_CLICK_ACTIONS = {
      'token-open': () => openAdminTokenModal(),
      'token-close': () => closeAdminTokenModal(false),
      'token-save': () => saveAdminTokenFromModal(),
      'token-clear': () => clearAdminTokenFromModal(),
      'sync-all-bots': () => syncAllBots(),
      'refresh-tab': () => refreshCurrentTab(),
      'user-subtab': el => switchUserSubTab(el.dataset.userSubtab),
      'new-user': () => openNewUserModal(),
      'filter-tier': el => filterTier(el.dataset.tier || ''),
      'new-bot': () => openNewBotModal(),
      'load-schedules': () => loadSchedules(),
      'kids-catalog-load': () => loadKidsCatalog(),
      'kids-catalog-clear': () => { const ta = document.getElementById('kidsCatalogImportJson'); if (ta) ta.value = ''; },
      'kids-catalog-import': () => importKidsCatalog(),
      'save-thresholds': () => saveThresholds(),
      'history-subpane': el => switchHistorySubpane(el.dataset.subpane),
      'load-dispatch-history': () => loadDispatchHistory(),
      'load-audit-logs': () => loadAuditLogs(),
      'audit-page': el => pageAuditLogs(el.dataset.auditPage === 'prev' ? -1 : 1),
      'open-sim': el => openSimModal(el.dataset.botId || undefined),
      'close-modal': el => closeModal(el.dataset.modalId),
      'run-sim': el => runSim(el.dataset.simCmd),
      'clear-sim': () => clearSim(),
      'bf-test': () => dispatchBriefingTest(),
      'bf-subscribers': () => dispatchBriefingSubscribers(),
      'bf-custom-notice': () => dispatchCustomNotice(),
      'save-bot': () => saveBot(),
      'save-user': () => saveUser(),
      'confirm-add-sub': () => confirmAddSub(),
      'user-history-tab': el => switchUserHistoryTab(el.dataset.uhtab),
      'dispatch-bot-to-user': el => dispatchBotToUser(el.dataset.uid, el.dataset.botId, el.dataset.botName, el.dataset.userName),
      'unsub-user': el => unsubUser(el.dataset.uid, el.dataset.botId, el.dataset.botName),
      'approve-upgrade': el => handleApproveBtnClick(el),
      'reject-upgrade': el => handleRejectBtnClick(el),
      'batch-approve': el => handleBatchApproveClick(parseInt(el.dataset.pendingCount, 10) || 0),
      'toggle-upgrade-history': () => toggleUpgradeHistory(),
      'toggle-user': el => toggleUserAccordion(el.dataset.uid),
      'copy-uid': el => {
        const uid = el.dataset.uid || '';
        if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(uid);
        toast('ID가 복사되었습니다');
      },
      'add-sub': el => openAddSubModal(el.dataset.uid),
      'edit-user': el => openEditUserModal(el.dataset.uid),
      'user-history': el => openUserHistoryModal(el.dataset.uid),
      'delete-user': el => deleteUser(el.dataset.uid),
      'select-bot': el => selectBot(el.dataset.botId),
      'open-briefing': el => openBriefingModal(el.dataset.botId),
      'edit-bot': el => openEditBotModal(el.dataset.botId),
      'inline-preview': el => loadInlineBriefingPreview(el.dataset.botId, el.dataset.presetId),
      'preset-preview': el => loadPresetPreview(el.dataset.botId, el.dataset.presetId, el),
      'sched-save': el => schedSave(el.dataset.taskId, el.dataset.migrate === '1'),
      'sched-cancel-migration': () => { SCH.pendingMigration = null; renderScheduleBanner(); },
      'sched-preset': el => schedApplyPreset(el.dataset.taskId, el.dataset.presetId),
      'sched-days': el => schedSetDays(el.dataset.taskId, el.dataset.daysMode),
      'sched-weekday': el => schedToggleWeekday(el.dataset.taskId, parseInt(el.dataset.dow, 10)),
      'sched-remove-time': el => schedRemoveTime(el.dataset.taskId, el.dataset.time),
      'sched-toggle': el => schedToggle(el.dataset.taskId),
      'sched-add-time': el => schedAddTime(el.dataset.taskId),
      'sched-preview': el => schedPreview(el.dataset.taskId),
      'open-job-detail': el => { if (el.dataset.jobId) openJobDetail(el.dataset.jobId); },
    };
    const UI_CHANGE_ACTIONS = {
      'load-audit-logs': () => loadAuditLogs(),
      'change-tier': el => changeTier(el.dataset.uid, el.value),
      'threshold': el => {
        const sym = el.dataset.sym;
        if (sym && S.thresholds && S.thresholds[sym]) S.thresholds[sym].threshold = parseFloat(el.value);
      },
    };
    const UI_INPUT_ACTIONS = {
      'search-users': () => debouncedSearchUsers(),
      'search-audit': () => debouncedLoadAuditLogs(),
    };
    const UI_ENTER_ACTIONS = {
      'token-save': () => saveAdminTokenFromModal(),
    };

    function initUiActionDelegation() {
      document.addEventListener('click', ev => {
        const el = ev.target && ev.target.closest ? ev.target.closest('[data-ui-action]') : null;
        if (!el || el.disabled) return;
        const fn = UI_CLICK_ACTIONS[el.dataset.uiAction];
        if (fn) fn(el, ev);
      });
      document.addEventListener('keydown', ev => {
        const el = ev.target;
        if (!el || !el.dataset) return;
        if (ev.key === 'Enter' && el.dataset.uiEnter) {
          const fn = UI_ENTER_ACTIONS[el.dataset.uiEnter];
          if (fn) { ev.preventDefault(); fn(el, ev); }
          return;
        }
        // role="button" containers (non-<button>) get keyboard activation
        if ((ev.key === 'Enter' || ev.key === ' ') && el.dataset.uiAction && el.getAttribute('role') === 'button') {
          const fn = UI_CLICK_ACTIONS[el.dataset.uiAction];
          if (fn) { ev.preventDefault(); fn(el, ev); }
        }
      });
      document.addEventListener('change', ev => {
        const el = ev.target && ev.target.closest ? ev.target.closest('[data-ui-change]') : null;
        if (!el) return;
        const fn = UI_CHANGE_ACTIONS[el.dataset.uiChange];
        if (fn) fn(el, ev);
      });
      document.addEventListener('input', ev => {
        const el = ev.target && ev.target.closest ? ev.target.closest('[data-ui-input]') : null;
        if (!el) return;
        const fn = UI_INPUT_ACTIONS[el.dataset.uiInput];
        if (fn) fn(el, ev);
      });
      // Splash image fallback (replaces inline onerror)
      document.querySelectorAll('img[data-fallback-src]').forEach(img => {
        const applyFallback = () => {
          const fb = img.dataset.fallbackSrc;
          if (!fb || img.dataset.fallbackApplied === '1') return;
          img.dataset.fallbackApplied = '1';
          img.src = fb;
        };
        img.addEventListener('error', applyFallback, { once: true });
        if (img.complete && img.naturalWidth === 0 && img.getAttribute('src')) applyFallback();
      });
    }

    function initAdminAuthBindings() {
      const form = document.getElementById('adminLoginForm');
      if (form) form.addEventListener('submit', submitAdminLogin);
      document.addEventListener('click', (ev) => {
        const target = ev.target && ev.target.closest ? ev.target.closest('[data-auth-action]') : null;
        if (!target) return;
        if (target.dataset.authAction === 'logout') {
          ev.preventDefault();
          logoutAdmin();
        }
      });
    }

    async function bootAdminConsole() {
      initSplashLoader();
      initUiActionDelegation();
      initUserBotContextDelegation();
      initNavDelegation();
      initAdminAuthBindings();

      let required = isAuthRequired();
      let authenticated = document.body.dataset.authenticated !== 'false';
      try {
        const res = await fetch('/api/auth/status', { credentials: 'same-origin' });
        if (res.ok) {
          const st = await res.json();
          required = !!st.auth_required;
          authenticated = !!st.authenticated;
        }
      } catch (e) { /* fall back to server-injected body state */ }

      document.body.dataset.authRequired = required ? 'true' : 'false';
      document.body.dataset.authenticated = (!required || authenticated) ? 'true' : 'false';

      if (required && !authenticated) {
        showAdminLoginGate('');
        return;
      }
      updateLogoutButton();
      startAdminConsole();
    }

    // Initial load
    bootAdminConsole();
  </script>
</body>
</html>
"""
