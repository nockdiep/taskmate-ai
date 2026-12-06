"""Theme redesign (bảng màu, sidebar mới, thành phần Dashboard) — nạp SAU CSS hiện có của ui/views/theme.py.

GIỮ NGUYÊN TYPOGRAPHY của TaskMate AI: file này KHÔNG @import font, KHÔNG đổi --tm-font / font-family / font-weight /
cỡ chữ cơ sở của .stApp, h1–h4, label, p. Font, fallback và cỡ chữ cơ bản vẫn do ui/views/theme.py +
ui/.streamlit/config.toml quyết định. Chỉ đặt cỡ chữ cục bộ cho các class MỚI (sidebar, KPI, biểu đồ, Dashboard).
"""
from __future__ import annotations

import streamlit as st

# ----------------------------------------------------------------------------- tokens (màu)

COLOR = {
    'page_bg': '#F4F7FD', 'card_bg': '#FFFFFF', 'border': '#E3E8F2', 'border_strong': '#CBD5E1',
    'text': '#0F172A', 'text_muted': '#64748B', 'text_body': '#334155', 'kpi_label': '#475569',
    'primary': '#2563EB', 'primary_hover': '#1D4ED8',
    'sidebar_bg': "#131926", 'sidebar_text': '#CBD5E1', 'sidebar_group': '#8E9BAE',
    'sidebar_divider': 'rgba(255,255,255,0.08)', 'sidebar_hover': 'rgba(255,255,255,0.06)',
    'sidebar_active_bg':'rgba(37, 99, 235, 0.22)', 'sidebar_active_text': '#60A5FA',
    'sidebar_card_bg': '#1B2232',
}

# Màu ngữ nghĩa (nền, chữ) — dùng thống nhất cho mọi trạng thái.
TONE = {
    'primary': ('#DBEAFE', '#1D4ED8'),
    'success': ('#DCFCE7', '#166534'),
    'warning': ('#FEF3C7', '#92400E'),
    'danger': ('#FEE2E2', '#B91C1C'),
    'neutral': ('#F1F5F9', '#334155'),
}

RADIUS = {'card': '12px', 'button': '8px'}
SIDEBAR_WIDTH = '264px'
CONTENT_MAX_WIDTH = '1320px'

_C = COLOR


def _css() -> str:
    tones = ''.join(f'.tm-sbadge--{k} {{ background: {bg}; color: {fg}; }}' for k, (bg, fg) in TONE.items())
    return f"""
:root {{ --tm-brand: {_C['primary']}; --tm-primary: {_C['primary']}; --tm-primary-hover: {_C['primary_hover']}; }}

/* ---------- nền & khung nội dung (không đổi chữ) ---------- */
.stApp, [data-testid="stAppViewContainer"] {{ background: {_C['page_bg']} !important; }}
[data-testid="stMainBlockContainer"] {{ max-width: {CONTENT_MAX_WIDTH}; margin: 0 auto; }}

/* ---------- KPI phẳng (component mới) ---------- */
.tm-kpi2 {{ background: {_C['card_bg']}; border: 1px solid {_C['border']}; border-radius: {RADIUS['card']};
  padding: 18px 22px; min-height: 120px; }}
.tm-kpi2__head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.tm-kpi2__label {{ color: {_C['kpi_label']}; font-weight: 500; font-size: 14px; }}
.tm-kpi2__value {{ margin-top: 8px; font-size: 28px; line-height: 1.2; font-weight: 700; color: {_C['text']}; }}
.tm-kpi2__value--danger {{ color: #B91C1C; }}
.tm-kpi2__value--muted {{ color: {_C['text_muted']}; }}
.tm-kpi2__hint {{ font-size: 0.85rem; color: {_C['text_muted']}; margin-top: 4px; }}

/* ---------- badge ngữ nghĩa ---------- */
.tm-sbadge {{ display: inline-flex; align-items: center; gap: 6px; padding: 2px 10px; border-radius: 999px;
  font-size: 11px; font-weight: 600; line-height: 18px; white-space: nowrap; }}
{tones}

/* ---------- thanh trạng thái chồng ---------- */
.tm-sbar {{ display: flex; height: 12px; border-radius: 999px; overflow: hidden; background: #F1F5F9; gap: 2px; }}
.tm-sbar > span {{ display: block; height: 100%; }}
.tm-sbar-legend {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px 16px;
  margin-top: 16px; }}
.tm-sbar-legend__label {{ display: flex; align-items: center; gap: 8px; font-size: 0.92rem; color: {_C['text_body']}; }}
.tm-sbar-legend__label i {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; }}
.tm-sbar-legend__value {{ font-size: 1.25rem; font-weight: 600; color: {_C['text']}; margin-top: 2px; }}

/* ---------- trạng thái rỗng, breadcrumb, header ---------- */
.tm-empty2 {{ text-align: center; padding: 24px 12px 12px; }}
.tm-empty2__title {{ font-weight: 600; color: {_C['text']}; }}
.tm-empty2__text {{ color: {_C['text_muted']}; margin-top: 4px; }}
.tm-breadcrumb {{ font-size: 0.85rem; color: {_C['text_muted']}; margin-bottom: 4px; }}
.tm-page-head__icon {{ width: 52px; height: 52px; border-radius: 14px; flex: none; display: grid; place-items: center;
  background: linear-gradient(135deg, #DBEAFE 0%, #EFF5FF 100%); color: var(--tm-brand);
  box-shadow: inset 0 0 0 1px rgba(37, 99, 235, 0.10); }}
.tm-page-head__icon--danger {{ background: linear-gradient(135deg, #FEE2E2 0%, #FFF1F2 100%); color: #B91C1C;
  box-shadow: inset 0 0 0 1px rgba(185, 28, 28, 0.12); }}
.tm-header-badges {{ display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; margin-top: 0.1rem; }}
.tm-card-sub {{ color: {_C['text_muted']}; font-size: 0.88rem; margin-bottom: 0.4rem; }}
.tm-alert-list {{ margin: 0.1rem 0 0.6rem 1.1rem; padding: 0; color: {_C['text']}; font-size: 0.92rem; }}
.tm-alert-list li {{ margin: 0.15rem 0; }}
.tm-alert-summary {{ display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 12px; margin: 0.5rem 0 1rem; }}
.tm-alert-stat {{ min-width: 0; padding: 14px 16px; background: #FFFFFF; border: 1px solid {_C['border']};
  border-radius: 12px; }}
.tm-alert-stat__label {{ color: {_C['text_muted']}; font-size: 0.84rem; font-weight: 600; }}
.tm-alert-stat__value {{ color: {_C['text']}; font-size: 1.55rem; line-height: 1.2; font-weight: 700; margin-top: 4px; }}
.tm-alert-stat--high .tm-alert-stat__value {{ color: #B91C1C; }}
.tm-alert-stat--medium .tm-alert-stat__value {{ color: #B45309; }}
.tm-alert-stat--unread .tm-alert-stat__value {{ color: #1D4ED8; }}
.tm-alert-task__head {{ display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  margin-bottom: 10px; }}
.tm-alert-task__project {{ display: inline-flex; align-items: center; min-height: 30px; padding: 4px 11px;
  border-radius: 7px; background: #EAF1FF; color: #1D4ED8; font-size: 0.9rem; font-weight: 700; }}
.tm-alert-task__meta {{ display: flex; align-items: center; gap: 7px; flex-wrap: wrap; color: {_C['text_muted']};
  font-size: 0.82rem; }}
.tm-alert-task__meta .tm-badge, .tm-alert-issue__badges .tm-badge {{ font-size: 12px; line-height: 20px; padding: 3px 9px; }}
.tm-alert-task__title {{ color: {_C['text']}; font-size: 1.25rem; line-height: 1.4; font-weight: 700; margin: 0 0 10px; }}
.tm-alert-state {{ display: inline-flex; vertical-align: middle; margin-left: 7px; padding: 2px 8px; border-radius: 999px;
  background: #F1F5F9; color: #475569; font-size: 0.76rem; font-weight: 600; }}
.tm-alert-issue {{ border-top: 1px solid {_C['border']}; padding: 12px 0 4px; }}
.tm-alert-issue__head {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;
  margin-bottom: 5px; }}
.tm-alert-issue__badges {{ display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }}
.tm-alert-section-label {{ color: {_C['text_muted']}; font-size: 0.83rem; font-weight: 600; margin: 6px 0 2px; }}
.tm-alert-unread {{ color: #1D4ED8; font-size: 0.8rem; font-weight: 600; white-space: nowrap; }}
[class*="st-key-tm_alert_issue_"] .tm-alert-list {{ font-size: 0.96rem; line-height: 1.5; }}
[class*="st-key-tm_al_act_"] button,
[class*="st-key-tm_al_re_"] button,
[class*="st-key-tm_al_read_"] button,
[class*="st-key-tm_al_hide_"] button,
[class*="st-key-tm_al_refresh"] button {{ min-height: 42px; }}
.tm-template-card__top, .tm-template-card__keywords {{ display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }}
.tm-template-card__top {{ margin-bottom: 10px; }}
.tm-template-card__title {{ color: {_C['text']}; font-size: 1.15rem; line-height: 1.4; font-weight: 700;
  margin-bottom: 10px; overflow-wrap: anywhere; }}
.tm-template-card__keywords {{ margin: 0 0 12px; }}
.tm-template-card__meta {{ color: {_C['text_muted']}; font-size: 0.82rem; border-top: 1px solid {_C['border']};
  padding-top: 10px; margin-top: 12px; }}
[class*="st-key-tm_template_card_"] button {{ min-height: 40px; }}
.tm-sb-item--active.tm-sb-item--alerts .tm-sb-item__icon {{ color: #F87171 !important; }}
@media (max-width: 1050px) {{
  .tm-alert-summary {{ grid-template-columns: repeat(3, minmax(0, 1fr)); }}
}}
@media (max-width: 600px) {{
  .tm-alert-summary {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
  .tm-alert-stat {{ padding: 11px 12px; }}
  .tm-alert-task__title {{ font-size: 1.08rem; }}
}}
.tm-scope {{ background: #EFF5FF; border: 1px solid #D6E4FF; border-radius: 12px; padding: 0.6rem 0.9rem;
  color: #1E3A8A; font-size: 0.9rem; line-height: 1.5; }}

/* ---------- thẻ thống kê, dự án, tiến độ, biểu đồ ---------- */
.tm-stat {{ position: relative; overflow: hidden; display: flex; gap: 1rem; align-items: center; min-height: 104px;
  background: {_C['card_bg']}; border-radius: var(--tm-radius-lg); border: 1px solid {_C['border']};
  padding: 1rem 1.15rem; }}
.tm-stat__icon {{ width: 52px; height: 52px; border-radius: 50%; display: grid; place-items: center; flex: none; }}
.tm-stat__body {{ min-width: 0; flex: 1; }}
.tm-stat__value {{ font-size: 28px; font-weight: 700; color: var(--tm-navy); line-height: 1.1; }}
.tm-stat__label {{ color: #334155; font-weight: 600; font-size: 0.92rem; margin-top: 0.15rem; }}
.tm-stat__meta {{ color: var(--tm-muted); font-size: 0.8rem; margin-top: 0.2rem; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }}
.tm-th {{ color: #475569; font-weight: 600; font-size: 0.82rem; white-space: nowrap; }}
.tm-proj {{ display: flex; align-items: center; gap: 0.75rem; min-width: 0; }}
.tm-proj__icon {{ width: 38px; height: 38px; border-radius: 10px; display: grid; place-items: center; flex: none; }}
.tm-proj__name {{ font-weight: 700; color: var(--tm-navy); font-size: 0.95rem; line-height: 1.3; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }}
.tm-proj__sub {{ color: var(--tm-muted); font-size: 0.78rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.tm-proj > div {{ min-width: 0; }}
.tm-prog {{ min-width: 0; }}
.tm-prog__pct {{ font-weight: 700; color: var(--tm-navy); font-size: 0.86rem; }}
.tm-prog__bar {{ height: 7px; border-radius: 99px; background: #E9EEF7; margin-top: 0.3rem; overflow: hidden; }}
.tm-prog__bar > span {{ display: block; height: 100%; border-radius: 99px; }}
.tm-chart {{ width: 100%; }}
.tm-chart svg {{ display: block; }}
.tm-chart-legend {{ display: flex; flex-wrap: wrap; gap: 0.4rem 1rem; color: var(--tm-muted); font-size: 0.85rem; }}
.tm-chart-legend i {{ width: 10px; height: 10px; border-radius: 3px; display: inline-block; margin-right: 6px; }}
.tm-attn {{ display: flex; align-items: center; gap: 0.75rem; padding: 0.65rem 0; border-bottom: 1px solid var(--tm-divider); }}
.tm-attn:last-child {{ border-bottom: none; }}
.tm-attn__icon {{ width: 36px; height: 36px; border-radius: 10px; display: grid; place-items: center; flex: none;
  background: #EEF4FF; color: var(--tm-brand); }}
.tm-attn__body {{ flex: 1; min-width: 0; }}
.tm-attn__name {{ font-weight: 700; color: var(--tm-navy); font-size: 0.9rem; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }}
.tm-attn__sub {{ color: var(--tm-muted); font-size: 0.8rem; }}
.tm-info-row {{ display: flex; gap: 0.8rem; align-items: flex-start; padding: 0.55rem 0; }}
.tm-info-row__icon {{ width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center; flex: none;
  background: #EEF4FF; color: var(--tm-brand); }}
.tm-info-row__label {{ color: var(--tm-muted); font-size: 0.8rem; }}
.tm-info-row__value {{ color: var(--tm-navy); font-weight: 700; font-size: 0.93rem; overflow-wrap: anywhere; }}
.tm-milestones {{ display: grid; grid-auto-flow: column; grid-auto-columns: 1fr; position: relative; padding-top: 0.4rem; }}
.tm-milestones::before {{ content: ''; position: absolute; left: 12%; right: 12%; top: 1.05rem; height: 2px;
  background: linear-gradient(90deg, #2563EB 0%, #93C5FD 100%); }}
.tm-ms {{ text-align: center; position: relative; padding: 0 0.3rem; min-width: 0; }}
.tm-ms__dot {{ width: 26px; height: 26px; border-radius: 50%; margin: 0 auto 0.45rem; display: grid; place-items: center;
  background: #FFFFFF; border: 2px solid #CBD5E1; color: #94A3B8; position: relative; z-index: 1; }}
.tm-ms__dot--done {{ background: #2563EB; border-color: #2563EB; color: #FFFFFF; }}
.tm-ms__dot--late {{ background: #FEF2F2; border-color: #EF4444; color: #EF4444; }}
.tm-ms__title {{ font-weight: 700; color: var(--tm-navy); font-size: 0.85rem; line-height: 1.3; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap; }}
.tm-ms__date {{ color: var(--tm-muted); font-size: 0.8rem; }}

.tm-feed {{ display: flex; flex-direction: column; }}
.tm-feed__row {{ display: grid; grid-template-columns: 110px 14px 1fr; gap: 0.7rem; align-items: start; padding: 0.55rem 0;
  border-bottom: 1px dashed var(--tm-divider); }}
.tm-feed__row:last-child {{ border-bottom: none; }}
.tm-feed__time {{ color: var(--tm-muted); font-size: 0.8rem; white-space: nowrap; }}
.tm-feed__dot {{ width: 10px; height: 10px; border-radius: 50%; margin-top: 0.35rem; }}
.tm-feed__text {{ color: var(--tm-navy); font-size: 0.9rem; line-height: 1.45; min-width: 0; }}
.st-key-tm_back {{ margin-bottom: 4px; }}

/* ---------- F03: thân ứng viên chia mục (dùng chung Chat / Phê duyệt / Chi tiết đề xuất) ---------- */
.tm-cand__sec {{ margin-top: 0.55rem; }}
.tm-cand__sec-title {{ font-weight: 600; color: var(--tm-navy); font-size: 0.88rem; }}
.tm-cand__ul {{ margin: 0.2rem 0 0 1.15rem; padding: 0; }}
.tm-cand__ul li {{ color: var(--tm-text); font-size: 0.88rem; line-height: 1.5; margin: 0.1rem 0; overflow-wrap: anywhere; }}

/* ---------- nút vùng nội dung (màu; không đổi chữ) ---------- */
.stMain [data-testid="stBaseButton-primary"], .stMain [data-testid="stBaseButton-primaryFormSubmit"] {{
  background: {_C['primary']} !important; border: 1px solid {_C['primary']} !important; color: #FFFFFF !important;
  border-radius: {RADIUS['button']} !important; box-shadow: none !important; }}
.stMain [data-testid="stBaseButton-primary"]:hover, .stMain [data-testid="stBaseButton-primaryFormSubmit"]:hover {{
  background: {_C['primary_hover']} !important; border-color: {_C['primary_hover']} !important; }}
.stMain [data-testid="stBaseButton-primary"]:disabled {{ background: #CBD5E1 !important; border-color: #CBD5E1 !important; }}

/* ---------- SIDEBAR (màu, khung) ---------- */
section[data-testid="stSidebar"] {{ background: {_C['sidebar_bg']} !important; width: {SIDEBAR_WIDTH} !important;
  min-width: {SIDEBAR_WIDTH} !important; max-width: {SIDEBAR_WIDTH} !important; border-right: none !important; }}
section[data-testid="stSidebar"] > div {{ background: {_C['sidebar_bg']} !important; }}
section[data-testid="stSidebar"] :is(p, span, label, div, a, svg) {{ color: {_C['sidebar_text']}; }}
section[data-testid="stSidebar"] [data-testid="stIconMaterial"] {{ color: {_C['sidebar_text']} !important; }}
/* Header mặc định của Streamlit (nút thu gọn) đè lên hàng logo → ẩn; sidebar có nút ☰ riêng (như bản redesign). */
section[data-testid="stSidebar"] [data-testid="stSidebarHeader"] {{ display: none !important; }}
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {{ padding: 16px 16px 20px !important; }}
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlock"] {{
  min-height: calc(100vh - 36px); gap: 6px; }}
section[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {{ gap: 6px; }}
[data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"], [data-testid="collapsedControl"],
[data-testid="stSidebarCollapsedControl"] {{ display: none !important; }}
.st-key-tm_sb_top {{ margin-bottom: 10px; }}
.st-key-tm_sb_top [data-testid="stHorizontalBlock"] {{ align-items: center; gap: 6px; }}
.st-key-sb_menu_toggle button {{ width: 40px; min-width: 40px; min-height: 40px; padding: 0 !important;
  justify-content: center; border: none !important; }}
.st-key-sb_menu_toggle button p {{ font-size: 1.3rem !important; }}
.st-key-tm_sb_project {{ margin: 4px 0 6px; }}
.tm-sb-label {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; font-weight: 600;
  margin-bottom: 4px; }}
section[data-testid="stSidebar"] .tm-sb-label {{ color: {_C['sidebar_group']} !important; }}
.tm-sb-project {{ font-weight: 600; line-height: 1.35; white-space: normal; overflow-wrap: anywhere; }}
section[data-testid="stSidebar"] .st-key-tm_sb_project [data-baseweb="select"] span {{
  white-space: normal !important; overflow-wrap: anywhere; line-height: 1.3; }}
.st-key-tm_sb_bottom {{ margin-top: auto; padding-top: 4px; }}
.st-key-tm_sb_bottom .tm-sb-user {{ margin: 6px 0 10px; }}
.st-key-tm_sb_bottom [data-testid="stButton"] {{ margin-bottom: 8px; }}
.st-key-sb_menu_open {{ position: fixed; top: 12px; left: 16px; z-index: 1000; width: auto !important; }}
.stMain .st-key-sb_menu_open [data-testid^="stBaseButton"] {{ width: 44px; min-width: 44px; min-height: 44px;
  padding: 0 !important; background: {_C['sidebar_bg']} !important; border: 1px solid {_C['sidebar_bg']} !important; }}
.stMain .st-key-sb_menu_open [data-testid^="stBaseButton"] p {{ color: #FFFFFF !important; font-size: 1.3rem !important; }}
.tm-sb-brand {{ display: flex; align-items: center; gap: 10px; color: #FFFFFF; font-weight: 700; font-size: 1.15rem;
  white-space: nowrap; }}
.tm-sb-brand__logo {{ width: 36px; height: 36px; border-radius: 8px; background: #FFFFFF; display: grid;
  place-items: center; font-weight: 700; flex: none; }}
section[data-testid="stSidebar"] .tm-sb-brand__logo, section[data-testid="stSidebar"] .tm-sb-brand__logo * {{
  color: {_C['sidebar_bg']} !important; }}
.tm-sb-group {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; font-weight: 600;
  padding: 18px 12px 6px; line-height: 18px; }}
section[data-testid="stSidebar"] .tm-sb-group {{ color: {_C['sidebar_group']} !important; }}
.tm-sb-divider {{ height: 1px; background: {_C['sidebar_divider']}; margin: 12px 0; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] [data-testid="stPageLink-NavLink"] {{
  min-height: 42px; padding: 0 12px; border-radius: 8px; gap: 12px; align-items: center; background: transparent; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] [data-testid="stPageLink-NavLink"]:hover {{
  background: {_C['sidebar_hover']} !important; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] [data-testid="stPageLink-NavLink"] p {{ color: #FFFFFF !important; }}
section[data-testid="stSidebar"] [class*="st-key-nav_"] {{ position: relative; gap: 0 !important; }}
.tm-sb-item--active {{ display: flex; align-items: center; gap: 12px; min-height: 42px; padding: 0 12px;
  border-radius: 8px; background: {_C['sidebar_active_bg']}; font-weight: 600; box-sizing: border-box; margin: 2px 0 4px; }}
section[data-testid="stSidebar"] .tm-sb-item--active, section[data-testid="stSidebar"] .tm-sb-item--active * {{
  color: {_C['sidebar_active_text']} !important; }}
.tm-sb-item__icon {{ font-family: 'Material Symbols Rounded' !important; font-size: 22px; line-height: 1;
  -webkit-font-feature-settings: 'liga'; font-feature-settings: 'liga'; }}
.tm-sb-item__label {{ flex: 1; }}
.tm-sb-badge {{ min-width: 24px; height: 24px; padding: 0 7px; border-radius: 999px; background: #FFFFFF;
  font-size: 0.8rem; font-weight: 700; display: inline-grid; place-items: center; }}
section[data-testid="stSidebar"] .tm-sb-badge {{ color: {_C['sidebar_bg']} !important; }}
section[data-testid="stSidebar"] .tm-sb-item--active .tm-sb-badge {{ background: {_C['sidebar_bg']}; color: #FFFFFF !important; }}
section[data-testid="stSidebar"] .st-key-nav_review [data-testid="stElementContainer"]:has(.tm-sb-badge--overlay) {{
  position: absolute; right: 12px; top: 9px; width: auto !important; z-index: 1; pointer-events: none; }}
section[data-testid="stSidebar"] .st-key-tm_sb_project [data-baseweb="select"] > div {{
  background: rgba(255,255,255,0.10) !important; border: 1px solid rgba(255,255,255,0.25) !important; }}
section[data-testid="stSidebar"] .st-key-tm_sb_project [data-baseweb="select"] * {{ color: #FFFFFF !important; }}
section[data-testid="stSidebar"] .st-key-tm_sb_project label p {{ color: {_C['sidebar_group']} !important;
  text-transform: uppercase; letter-spacing: 0.06em; }}
section[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"],
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {{ border-radius: 8px; color: #FFFFFF !important;
  background: transparent; border: 1px solid rgba(255,255,255,0.25); }}
section[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"]:hover,
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]:hover {{ background: {_C['sidebar_hover']} !important; }}
section[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] p,
section[data-testid="stSidebar"] [data-testid="stBaseButton-tertiary"] p {{ color: #FFFFFF !important; }}
.tm-sb-user {{ display: flex; align-items: center; gap: 12px; padding: 8px 4px; min-width: 0; }}
.tm-sb-user__avatar {{ width: 40px; height: 40px; border-radius: 50%; background: #DBEAFE; display: grid;
  place-items: center; font-weight: 700; flex: none; }}
section[data-testid="stSidebar"] .tm-sb-user__avatar {{ color: {_C['sidebar_bg']} !important; }}
.tm-sb-user__name {{ font-weight: 600; line-height: 1.3; white-space: normal; overflow-wrap: anywhere; }}
.tm-sb-user__role {{ font-size: 0.82rem; opacity: 0.85; line-height: 1.35; overflow-wrap: anywhere; }}
.tm-sb-user > div {{ min-width: 0; }}
/* Ô mô tả chế độ trong sidebar mới: màu theo nền sidebar mới. */
section[data-testid="stSidebar"] .tm-demo-box {{ background: rgba(255,255,255,0.06); border-color: rgba(255,255,255,0.12); }}
@media (max-width: 767px) {{
  .stMain [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap !important; gap: 12px !important; }}
  .stMain [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    flex: 1 1 100% !important; min-width: 100% !important; width: 100% !important; }}
  .tm-table-wrap {{ overflow-x: auto !important; -webkit-overflow-scrolling: touch; }}
}}
"""


def theme_css() -> str:
    """CSS gộp MỘT dòng (Markdown kết thúc khối HTML tại dòng trống)."""
    return ' '.join(line.strip() for line in _css().splitlines() if line.strip())


def inject_theme() -> None:
    """Nạp CSS hiện có (ui/views/theme.py — giữ nguyên font/typography) rồi CSS redesign (màu + thành phần mới)."""
    from ui.views import theme as base
    base.inject_css()
    st.markdown(f'<style>{theme_css()}</style>', unsafe_allow_html=True)
