"""Design system TaskMate AI — tokens + CSS toàn cục (phong cách: sidebar navy, xanh dương chủ đạo, card trắng bo lớn).

Mọi màn hình dùng chung một bộ token này (sidebar, header, card, badge, button, spacing, radius, shadow).
`ui/.streamlit/config.toml` giữ phần theme của Streamlit (màu primary, font, sidebar) khớp với các token dưới đây.
"""
from __future__ import annotations

import streamlit as st

# ----------------------------------------------------------------------------- tokens

COLORS = {
    # nền & chữ
    'navy': '#0F172A',            # tiêu đề, số liệu
    'text': '#1E293B',            # nội dung
    'muted': '#64748B',           # chú thích
    'subtle': '#94A3B8',
    'bg': '#F4F7FD',              # nền main
    'surface': '#FFFFFF',
    'border': '#E3E8F2',
    'divider': '#EEF2F8',
    # thương hiệu
    'brand': '#2563EB',
    'brand_2': '#3B82F6',
    'brand_dark': '#1D4ED8',
    'link': '#2563EB',
    # sidebar
    'sidebar_top': '#0E1A3B',
    'sidebar_bottom': '#0B1530',
    'sidebar_text': '#DCE3F2',
    # trạng thái
    'blue': '#2563EB', 'blue_bg': '#EAF1FF',
    'violet': '#7C3AED', 'violet_bg': '#F1EBFF',
    'orange': '#F08A12', 'orange_bg': '#FFF3E4',
    'green': '#16A34A', 'green_bg': '#E6F6EC',
    'red': '#E5484D', 'red_bg': '#FDECEC',
    'gray': '#64748B', 'gray_bg': '#EEF2F7',
}

RADIUS = {'sm': '8px', 'md': '12px', 'lg': '16px', 'pill': '999px'}
SHADOW = {
    'card': '0 6px 22px rgba(15, 23, 42, 0.05)',
    'raised': '0 12px 30px rgba(15, 23, 42, 0.08)',
    'brand': '0 8px 20px rgba(37, 99, 235, 0.30)',
}
SPACE = {'xs': '4px', 'sm': '8px', 'md': '16px', 'lg': '24px', 'xl': '32px'}

# Màu biểu đồ (xanh đậm / xanh lá / cam / xanh nhạt / tím / xám).
CHART = ['#2563EB', '#22A06B', '#F59E0B', '#93C5FD', '#8B5CF6', '#CBD5E1', '#EF4444']

FONT_STACK = ("'Inter', 'Segoe UI', -apple-system, BlinkMacSystemFont, 'Helvetica Neue', Arial, sans-serif")

# ----------------------------------------------------------------------------- CSS

_C = COLORS
CSS = f"""
:root {{
  --tm-navy: {_C['navy']}; --tm-text: {_C['text']}; --tm-muted: {_C['muted']}; --tm-subtle: {_C['subtle']};
  --tm-bg: {_C['bg']}; --tm-surface: {_C['surface']}; --tm-border: {_C['border']}; --tm-divider: {_C['divider']};
  --tm-brand: {_C['brand']}; --tm-brand-2: {_C['brand_2']}; --tm-brand-dark: {_C['brand_dark']}; --tm-link: {_C['link']};
  --tm-indigo: {_C['brand']};
  --tm-radius-sm: {RADIUS['sm']}; --tm-radius-md: {RADIUS['md']}; --tm-radius-lg: {RADIUS['lg']};
  --tm-shadow-card: {SHADOW['card']}; --tm-shadow-raised: {SHADOW['raised']}; --tm-shadow-brand: {SHADOW['brand']};
  --tm-font: {FONT_STACK};
}}

/* ---------- khung app ---------- */
.stApp, [data-testid="stAppViewContainer"] {{
  background: radial-gradient(1200px 320px at 70% -80px, #DCE8FF 0%, rgba(220, 232, 255, 0) 70%),
              linear-gradient(180deg, #EEF3FD 0%, var(--tm-bg) 300px, var(--tm-bg) 100%); }}
[data-testid="stHeader"] {{ background: transparent; }}
[data-testid="stMainBlockContainer"] {{ padding: 1.6rem 2.2rem 3rem; max-width: 1560px; }}
/* Typography đồng bộ (đăng nhập + toàn app): một font family, cỡ chữ và line-height cơ sở cho mọi chữ.
   Icon Material và code giữ font riêng. */
.stApp {{ font-family: var(--tm-font); font-size: 15px; line-height: 1.55; }}
/* Chỉ phần tử chữ — KHÔNG áp lên span/div chung vì icon Material của Streamlit là span chứa tên ligature. */
.stApp :is(p, li, label, input, textarea, td, th, dt, dd, h1, h2, h3, h4, h5) {{ font-family: var(--tm-font); }}
.stApp .tm-mi {{ font-family: 'Material Symbols Rounded' !important; }}
.stApp :is(code, pre, kbd, [data-testid="stCode"] *, [data-testid="stJson"] *) {{
  font-family: 'Source Code Pro', ui-monospace, SFMono-Regular, Consolas, monospace !important; }}
.stApp p, .stApp li {{ color: var(--tm-text); line-height: 1.6; }}
.stApp [data-testid="stMarkdownContainer"] p {{ font-size: 0.95rem; }}
.stApp label p {{ font-weight: 600; font-size: 0.88rem; color: #334155; }}
[data-testid="stHeaderActionElements"] {{ display: none; }}
h1 {{ font-size: 1.7rem !important; font-weight: 800 !important; color: var(--tm-navy) !important;
      letter-spacing: -0.02em; padding: 0 !important; line-height: 1.25 !important; }}
h2, h3, h4 {{ color: var(--tm-navy) !important; letter-spacing: -0.01em; font-weight: 700 !important; }}
h3 {{ font-size: 1.1rem !important; }}
h4 {{ font-size: 1rem !important; }}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p {{ color: var(--tm-muted) !important; }}
code {{ color: #1D4ED8 !important; background: #EEF4FF !important; border-radius: 6px; padding: 0.05rem 0.35rem; }}

/* ---------- sidebar ---------- */
[data-testid="stSidebar"] {{
  background: linear-gradient(180deg, {_C['sidebar_top']} 0%, #0D1836 60%, {_C['sidebar_bottom']} 100%) !important;
  border-right: none; }}
[data-testid="stSidebar"] > div {{ background: transparent; }}
[data-testid="stSidebarHeader"] {{ height: 0.6rem; padding: 0.4rem 1rem 0; min-height: 0; }}
[data-testid="stSidebarUserContent"] {{ padding: 0.2rem 0.95rem 1.4rem; }}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] {{ gap: 0.25rem; }}
[data-testid="stSidebar"] p, [data-testid="stSidebar"] span, [data-testid="stSidebar"] label {{ color: {_C['sidebar_text']}; }}
[data-testid="stSidebar"] [data-testid="stCaptionContainer"],
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p {{ color: #8C9AB8 !important; }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] {{
  padding: 0.62rem 0.95rem; border-radius: 12px; gap: 0.9rem; margin: 0.05rem 0; transition: background 0.15s ease; }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"]:hover {{ background: rgba(255, 255, 255, 0.07); }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] p {{ font-size: 0.98rem; font-weight: 500;
  color: {_C['sidebar_text']} !important; }}
[data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] span[data-testid="stIconMaterial"] {{
  color: #FFFFFF !important; font-size: 1.35rem; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] {{
  background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.12); color: #FFFFFF;
  border-radius: 10px; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"]:hover {{
  background: rgba(255, 255, 255, 0.11); border-color: rgba(255, 255, 255, 0.26); color: #FFFFFF; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-secondary"] p {{ color: #FFFFFF !important; white-space: nowrap;
  font-size: 0.88rem; }}
[data-testid="stSidebar"] [data-testid="stBaseButton-primary"] {{ min-height: 2.8rem; border-radius: 12px; }}
/* Danh sách phiên gần đây: nút dạng dòng (không viền), chữ rút gọn. */
[class*="st-key-tm_side_sess"] [data-testid="stBaseButton-tertiary"] {{
  width: 100%; justify-content: flex-start; padding: 0.42rem 0.6rem; border-radius: 10px; min-height: 0;
  color: {_C['sidebar_text']}; }}
[class*="st-key-tm_side_sess"] [data-testid="stBaseButton-tertiary"]:hover {{ background: rgba(255, 255, 255, 0.07); }}
[class*="st-key-tm_side_sess"] [data-testid="stBaseButton-tertiary"] p {{ color: {_C['sidebar_text']} !important;
  font-size: 0.86rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; text-align: left; }}
[class*="st-key-tm_side_sess"] [data-testid="stBaseButton-tertiary"] [data-testid="stIconMaterial"] {{
  color: #8FA3C7 !important; }}
[class*="st-key-tm_side_sess_active"] [data-testid="stBaseButton-tertiary"] {{ background: rgba(59, 130, 246, 0.18); }}
[class*="st-key-tm_side_sess_active"] [data-testid="stBaseButton-tertiary"] p {{ color: #FFFFFF !important;
  font-weight: 600; }}
.st-key-tm_side_more [data-testid="stBaseButton-tertiary"] p {{ color: #7FA7FF !important; font-size: 0.84rem; }}
.st-key-tm_side_more [data-testid="stBaseButton-tertiary"] {{ justify-content: flex-end; width: 100%; }}

.tm-brand {{ display: flex; align-items: center; gap: 0.8rem; padding: 0.3rem 0.35rem 1.3rem; }}
.tm-brand__logo {{ width: 44px; height: 44px; border-radius: 12px; flex: none; display: grid; place-items: center;
  background: linear-gradient(135deg, #3B82F6 0%, #2563EB 100%); box-shadow: 0 8px 22px rgba(37, 99, 235, 0.45); }}
.tm-brand__name {{ color: #FFFFFF; font-weight: 800; font-size: 1.28rem; letter-spacing: -0.02em; line-height: 1.15;
  white-space: nowrap; }}
.tm-brand__tag {{ display: inline-block; margin-top: 0.2rem; color: #8C9AB8; font-size: 0.74rem; font-weight: 500;
  white-space: nowrap; }}
.tm-nav-active {{ display: flex; align-items: center; gap: 0.9rem; padding: 0.62rem 0.95rem; margin: 0.05rem 0 0.2rem;
  border-radius: 12px; color: #FFFFFF; font-weight: 600; font-size: 0.98rem; margin-bottom: 0.35rem;
  background: linear-gradient(90deg, #2563EB 0%, #3B82F6 100%); box-shadow: var(--tm-shadow-brand); }}
.tm-nav-badge {{ margin-left: auto; min-width: 22px; height: 22px; padding: 0 6px; border-radius: 999px;
  background: #EF4444; color: #FFFFFF; font-size: 0.75rem; font-weight: 700; display: grid; place-items: center; }}
.tm-mi {{ font-family: 'Material Symbols Rounded'; font-weight: normal; font-style: normal; font-size: 1.35rem;
  line-height: 1; letter-spacing: normal; text-transform: none; white-space: nowrap; direction: ltr;
  -webkit-font-feature-settings: 'liga'; font-feature-settings: 'liga'; -webkit-font-smoothing: antialiased; }}
.tm-side-sep {{ height: 1px; background: rgba(255, 255, 255, 0.08); margin: 0.9rem 0.2rem; }}
.tm-side-section {{ display: flex; align-items: center; gap: 0.6rem; padding: 0.1rem 0.4rem 0; color: #FFFFFF;
  font-weight: 700; font-size: 1.02rem; }}
.tm-side-section__sub {{ color: #8C9AB8; font-size: 0.76rem; padding: 0 0.4rem 0.55rem; margin-top: 0.55rem; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }}
.tm-side-label {{ color: #C7D2E8; font-size: 0.82rem; font-weight: 600; padding: 0.7rem 0.4rem 0.2rem; }}
.tm-side-user {{ display: flex; align-items: center; gap: 0.7rem; padding: 0.7rem 0.8rem; border-radius: 12px;
  background: rgba(255, 255, 255, 0.05); margin-bottom: 0.5rem; min-width: 0; overflow: hidden; }}
.tm-side-user__text {{ min-width: 0; flex: 1; }}
.tm-side-user__name, .tm-side-user__meta {{ white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.tm-side-user__name {{ color: #FFFFFF; font-weight: 600; font-size: 0.92rem; line-height: 1.3; }}
.tm-side-user__meta {{ color: #8C9AB8; font-size: 0.76rem; line-height: 1.4; }}
[class*="st-key-tm_nav_parent"] [data-testid="stPageLink-NavLink"] {{
  background: linear-gradient(90deg, #2563EB 0%, #3B82F6 100%); box-shadow: var(--tm-shadow-brand); }}
[class*="st-key-tm_nav_parent"] [data-testid="stPageLink-NavLink"] p {{ font-weight: 600; color: #FFFFFF !important; }}
.tm-demo-box {{ margin-top: 0.9rem; padding: 0.8rem 0.9rem; border-radius: 12px;
  background: rgba(255, 255, 255, 0.05); border: 1px solid rgba(255, 255, 255, 0.07); }}
.tm-demo-box__title {{ display: flex; align-items: center; gap: 0.5rem; color: #FFFFFF; font-weight: 600; font-size: 0.88rem; }}
.tm-demo-box__body {{ color: #9AA8C5; font-size: 0.8rem; line-height: 1.5; margin-top: 0.3rem; }}

/* ---------- header trang ---------- */
.tm-page-head {{ display: flex; align-items: center; gap: 1rem; min-width: 0; }}
.tm-page-head__icon {{ width: 58px; height: 58px; border-radius: 16px; flex: none; display: grid; place-items: center;
  background: linear-gradient(135deg, #DBEAFE 0%, #EFF5FF 100%); color: var(--tm-brand);
  box-shadow: inset 0 0 0 1px rgba(37, 99, 235, 0.10); }}
.st-key-tm_header [data-testid="stHeading"] {{ margin-bottom: 0; }}
.tm-header-badges {{ display: flex; gap: 0.5rem; align-items: center; flex-wrap: wrap; margin-top: 0.1rem; }}
[data-testid="stPopoverButton"] {{ background: #FFFFFF; border: 1px solid var(--tm-border); border-radius: 12px;
  box-shadow: var(--tm-shadow-card); min-height: 2.7rem; padding: 0.4rem 1rem; }}
[data-testid="stPopoverButton"] p {{ font-weight: 500; color: var(--tm-navy) !important; }}
.tm-user-chip {{ display: flex; align-items: center; gap: 0.65rem; justify-content: flex-end; min-height: 2.7rem; min-width: 0; }}
.tm-avatar {{ position: relative; width: 40px; height: 40px; border-radius: 50%; display: grid; place-items: center;
  background: linear-gradient(135deg, #3B82F6 0%, #1D4ED8 100%); color: #FFFFFF; flex: none; font-weight: 700;
  font-size: 1rem; }}
.tm-avatar--soft {{ background: #E8F0FF; color: var(--tm-brand); }}
.tm-user-chip > div {{ min-width: 0; }}
.tm-user-chip--menu {{ justify-content: flex-start; margin-bottom: 0.6rem; }}
.st-key-tm_account [data-testid="stPopoverButton"] {{ border-radius: 999px; padding: 0.35rem 0.9rem 0.35rem 0.5rem;
  justify-content: flex-start; }}
.st-key-tm_account [data-testid="stPopoverButton"] p {{ font-weight: 600; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }}
.st-key-tm_account [data-testid="stPopoverButton"] [data-testid="stIconMaterial"] {{ color: var(--tm-brand) !important;
  font-size: 1.7rem; }}
.tm-user-chip__name {{ font-weight: 600; color: var(--tm-navy); font-size: 0.95rem; line-height: 1.2; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }}
.tm-user-chip__role {{ color: var(--tm-muted); font-size: 0.76rem; }}
.tm-subtitle {{ color: #5B6B86; font-size: 0.97rem; margin: 0.15rem 0 0; }}
.tm-header-gap {{ height: 0.6rem; }}
.st-key-tm_header {{ margin-bottom: 0.2rem; }}

/* ---------- card ---------- */
[class*="st-key-tmcard"] {{ background: var(--tm-surface) !important; border: 1px solid var(--tm-border) !important;
  border-radius: var(--tm-radius-lg) !important; box-shadow: var(--tm-shadow-card); padding: 1.1rem 1.25rem !important;
  min-width: 0; overflow-wrap: anywhere; }}
/* Chống tràn: badge/tên/ID dài không vượt khỏi card. */
.tm-badge {{ max-width: 100%; overflow: hidden; text-overflow: ellipsis; }}
.tm-card-title {{ min-width: 0; overflow-wrap: anywhere; }}
.tm-card-head {{ flex-wrap: wrap; }}
/* Trang chi tiết đề xuất và khu vực chat dùng TOÀN BỘ vùng nội dung chính (không giới hạn bề rộng). */
.st-key-tm_prop_body, .st-key-tm_ws_main {{ width: 100%; }}
.tm-prop-title {{ font-size: 1.3rem; font-weight: 800; color: var(--tm-navy); letter-spacing: -0.01em; line-height: 1.3;
  margin: 0.4rem 0 0.6rem; overflow-wrap: anywhere; }}
.tm-section-label {{ font-size: 0.8rem; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase;
  color: var(--tm-muted); margin: 0.9rem 0 0.4rem; }}
.tm-sum {{ display: flex; gap: 0.8rem; align-items: center; min-width: 0; padding-bottom: 0.35rem; }}
.tm-proposal__meta {{ row-gap: 0.35rem; }}
.tm-sum__icon {{ width: 38px; height: 38px; border-radius: 12px; display: grid; place-items: center; flex: none;
  background: #EAF1FF; color: var(--tm-brand); }}
.tm-sum__body {{ min-width: 0; flex: 1; }}
.tm-hist__title {{ font-weight: 700; color: var(--tm-navy); line-height: 1.4; margin-bottom: 0.3rem;
  overflow-wrap: anywhere; }}
.tm-sum__title {{ font-weight: 700; color: var(--tm-navy); line-height: 1.4; margin-bottom: 0.3rem; overflow-wrap: anywhere; }}
[data-testid="stForm"] {{ background: var(--tm-surface); border: 1px solid var(--tm-border); border-radius: 14px;
  padding: 1rem 1.1rem; }}
[data-testid="stExpander"] details {{ background: var(--tm-surface); border: 1px solid var(--tm-border) !important;
  border-radius: 14px !important; }}
[data-testid="stExpander"] summary p {{ font-weight: 600; color: var(--tm-navy) !important; }}
[data-testid="stMetric"] {{ background: var(--tm-surface); border: 1px solid var(--tm-border); border-radius: 16px;
  padding: 0.8rem 1rem; box-shadow: var(--tm-shadow-card); }}
[data-testid="stMetricLabel"] p {{ color: var(--tm-muted) !important; font-weight: 600; }}
[data-testid="stMetricValue"] {{ color: var(--tm-navy); font-weight: 800; }}
[data-testid="stDataFrame"] {{ border: 1px solid var(--tm-border); border-radius: 12px; overflow: hidden; }}
[data-testid="stAlertContainer"] {{ border-radius: 12px; }}
[data-testid="stChatMessage"] {{ background: transparent; padding: 0.35rem 0.2rem; gap: 0.7rem; }}
/* Tin nhắn của người dùng: căn phải, sát biểu tượng người dùng. */
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {{ flex-direction: row-reverse;
  justify-content: flex-start; }}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] {{
  background: linear-gradient(135deg, #E7F0FF 0%, #DCE8FF 100%); border-radius: 16px 4px 16px 16px;
  padding: 0.7rem 1rem; flex: 0 1 auto; max-width: 78%; margin: 0 0 0 auto !important; width: fit-content; }}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) [data-testid="stChatMessageContent"] p {{
  text-align: left; }}
[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarAssistant"]) [data-testid="stChatMessageContent"] {{
  background: #FFFFFF; border: 1px solid var(--tm-border); border-radius: 4px 16px 16px 16px; padding: 0.7rem 1rem;
  box-shadow: var(--tm-shadow-card); max-width: 92%; }}
[data-testid="stChatMessageAvatarAssistant"] {{ background: var(--tm-brand); color: #FFFFFF; }}
[data-testid="stChatInput"] {{ border-radius: 14px; }}
[data-testid="stChatInput"] > div {{ border-radius: 14px; border-color: #CFDAF0; box-shadow: var(--tm-shadow-card); }}

/* ---------- button ---------- */
[data-testid="stBaseButton-primary"], [data-testid="stBaseButton-primaryFormSubmit"] {{
  background: linear-gradient(90deg, var(--tm-brand) 0%, var(--tm-brand-2) 100%); border: none; border-radius: 10px;
  color: #FFFFFF; font-weight: 600; box-shadow: 0 6px 16px rgba(37, 99, 235, 0.26); }}
[data-testid="stBaseButton-primary"] p, [data-testid="stBaseButton-primaryFormSubmit"] p,
[data-testid="stBaseButton-primary"] [data-testid="stIconMaterial"] {{ color: #FFFFFF !important; }}
[data-testid="stBaseButton-primary"]:disabled p, [data-testid="stBaseButton-primaryFormSubmit"]:disabled p {{
  color: #8A94A8 !important; }}
[data-testid="stBaseButton-primary"]:hover, [data-testid="stBaseButton-primaryFormSubmit"]:hover {{
  filter: brightness(1.06); color: #FFFFFF; }}
[data-testid="stBaseButton-primary"]:disabled, [data-testid="stBaseButton-primaryFormSubmit"]:disabled {{
  background: #D9E0EC; box-shadow: none; color: #8A94A8; }}
.stMain [data-testid="stBaseButton-secondary"], .stMain [data-testid="stBaseButton-secondaryFormSubmit"] {{
  border-radius: 10px; border: 1px solid #D5DEEC; background: #FFFFFF; color: var(--tm-navy); font-weight: 500; }}
.stMain [data-testid="stBaseButton-secondary"]:hover, .stMain [data-testid="stBaseButton-secondaryFormSubmit"]:hover {{
  border-color: var(--tm-brand); color: var(--tm-brand); }}
.stMain [data-testid="stBaseButton-tertiary"] p {{ color: var(--tm-link) !important; font-weight: 600; font-size: 0.88rem; }}
.stMain [data-testid="stBaseButton-tertiary"] [data-testid="stIconMaterial"] {{ color: var(--tm-link) !important; }}
.stMain [data-testid="stPageLink-NavLink"] p {{ color: var(--tm-link) !important; font-weight: 600; font-size: 0.9rem; }}
.stMain [data-testid="stPageLink-NavLink"] {{ justify-content: flex-end; }}
.stMain [data-testid="stPageLink-NavLink"] [data-testid="stIconMaterial"] {{ display: none; }}
.st-key-tm_back [data-testid="stPageLink-NavLink"] {{ justify-content: flex-start; }}
.st-key-tm_back [data-testid="stPageLink-NavLink"] [data-testid="stIconMaterial"] {{ display: inline-block;
  color: var(--tm-navy) !important; }}
.st-key-tm_back [data-testid="stPageLink-NavLink"] p {{ color: var(--tm-navy) !important; font-size: 0.98rem; }}
/* Nút từ chối: viền đỏ. */
[class*="st-key-tm_reject"] [data-testid="stBaseButton-secondary"] {{ border-color: #F5B5B7; color: #DC2626; }}
[class*="st-key-tm_reject"] [data-testid="stBaseButton-secondary"] p {{ color: #DC2626 !important; }}
[class*="st-key-tm_reject"] [data-testid="stBaseButton-secondary"]:hover {{ background: #FEF2F2; border-color: #EF4444; }}
/* Gợi ý (chip) dưới khung chat. */
[class*="st-key-tm_chips"] [data-testid="stBaseButton-secondary"] {{ border-radius: 999px; background: #FFFFFF;
  border: 1px solid #D5DEEC; padding: 0.3rem 0.95rem; min-height: 0; }}
[class*="st-key-tm_chips"] [data-testid="stBaseButton-secondary"] p {{ font-size: 0.85rem; color: #1E3A8A !important;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
/* Thao tác nhanh: ô vuông có icon. */
[class*="st-key-tm_quick"] [data-testid="stBaseButton-secondary"] {{ min-height: 4.6rem; border-radius: 14px;
  background: #F5F8FF; border: 1px solid #DCE6F8; flex-direction: column; gap: 0.25rem; }}
[class*="st-key-tm_quick"] [data-testid="stBaseButton-secondary"] p {{ font-size: 0.8rem; color: #1E3A8A !important;
  font-weight: 600; white-space: normal; line-height: 1.25; text-align: center; }}
[class*="st-key-tm_quick"] [data-testid="stBaseButton-secondary"] > div {{ flex-direction: column; gap: 0.3rem; }}
[class*="st-key-tm_quick"] [data-testid="stBaseButton-secondary"] [data-testid="stIconMaterial"] {{
  color: var(--tm-brand) !important; font-size: 1.4rem; }}

/* ---------- tabs ---------- */
[data-testid="stTabs"] [role="tablist"] {{ gap: 1.6rem; border-bottom: 1px solid var(--tm-border); }}
[data-testid="stTabs"] [role="tab"] p {{ font-weight: 600; color: var(--tm-muted); font-size: 0.95rem; }}
[data-testid="stTabs"] [role="tab"][aria-selected="true"] p {{ color: var(--tm-brand); }}

/* ---------- component HTML (ui_kit) ---------- */
.tm-card-head {{ display: flex; align-items: center; justify-content: space-between; gap: 0.75rem; margin-bottom: 0.35rem; }}
.tm-card-title {{ display: flex; align-items: center; gap: 0.55rem; font-size: 1.08rem; font-weight: 700; color: var(--tm-navy); }}
.tm-card-title svg {{ color: var(--tm-brand); }}
.tm-card-sub {{ color: var(--tm-muted); font-size: 0.84rem; margin: 0 0 0.6rem; }}

.tm-kpi {{ position: relative; overflow: hidden; border-radius: var(--tm-radius-lg); border: 1px solid var(--tm-border);
  padding: 1.05rem 1.2rem 1rem; box-shadow: var(--tm-shadow-card); min-height: 132px; }}
.tm-kpi--blue {{ background: linear-gradient(135deg, #EAF1FF 0%, #FFFFFF 72%); }}
.tm-kpi--violet {{ background: linear-gradient(135deg, #F3EEFF 0%, #FFFFFF 72%); }}
.tm-kpi--orange {{ background: linear-gradient(135deg, #FFF3E4 0%, #FFFFFF 72%); }}
.tm-kpi--green {{ background: linear-gradient(135deg, #E6F6EC 0%, #FFFFFF 72%); }}
.tm-kpi--red {{ background: linear-gradient(135deg, #FDECEC 0%, #FFFFFF 72%); }}
.tm-kpi--gray {{ background: linear-gradient(135deg, #EEF2F7 0%, #FFFFFF 72%); }}
.tm-kpi__head {{ display: flex; align-items: center; gap: 0.7rem; font-weight: 600; color: var(--tm-navy); font-size: 0.98rem; }}
.tm-kpi__icon {{ width: 40px; height: 40px; border-radius: 12px; display: grid; place-items: center; flex: none; }}
.tm-kpi__value {{ font-size: 2.1rem; font-weight: 800; color: var(--tm-navy); letter-spacing: -0.02em;
  margin: 0.55rem 0 0.1rem; line-height: 1.1; }}
.tm-kpi__meta {{ color: var(--tm-muted); font-size: 0.82rem; line-height: 1.45; }}
.tm-kpi__meta b {{ font-weight: 600; }}
.tm-kpi__bar {{ height: 6px; border-radius: 99px; background: rgba(15, 23, 42, 0.06); margin-top: 0.7rem; overflow: hidden; }}
.tm-kpi__bar > span {{ display: block; height: 100%; border-radius: 99px; }}

/* Thẻ thống kê kiểu dashboard: icon tròn bên trái, số lớn, nhãn, ghi chú. */
.tm-stat {{ position: relative; overflow: hidden; display: flex; gap: 1rem; align-items: center; min-height: 104px;
  border-radius: var(--tm-radius-lg); border: 1px solid var(--tm-border); padding: 1rem 1.15rem;
  box-shadow: var(--tm-shadow-card); }}
.tm-stat::after {{ content: ''; position: absolute; right: -2rem; top: -2rem; width: 8rem; height: 8rem;
  border-radius: 50%; opacity: 0.55; pointer-events: none; }}
.tm-stat--blue {{ background: linear-gradient(120deg, #EEF4FF 0%, #FFFFFF 75%); }}
.tm-stat--blue::after {{ background: radial-gradient(circle, #DCE8FF 0%, rgba(220, 232, 255, 0) 70%); }}
.tm-stat--orange {{ background: linear-gradient(120deg, #FFF4E8 0%, #FFFFFF 75%); }}
.tm-stat--orange::after {{ background: radial-gradient(circle, #FFE7CC 0%, rgba(255, 231, 204, 0) 70%); }}
.tm-stat--green {{ background: linear-gradient(120deg, #E9F8EF 0%, #FFFFFF 75%); }}
.tm-stat--green::after {{ background: radial-gradient(circle, #D3F1DF 0%, rgba(211, 241, 223, 0) 70%); }}
.tm-stat--red {{ background: linear-gradient(120deg, #FDEEEE 0%, #FFFFFF 75%); }}
.tm-stat--red::after {{ background: radial-gradient(circle, #FBD9DA 0%, rgba(251, 217, 218, 0) 70%); }}
.tm-stat--violet {{ background: linear-gradient(120deg, #F3EEFF 0%, #FFFFFF 75%); }}
.tm-stat--violet::after {{ background: radial-gradient(circle, #E6DCFF 0%, rgba(230, 220, 255, 0) 70%); }}
.tm-stat--gray {{ background: linear-gradient(120deg, #F1F4F9 0%, #FFFFFF 75%); }}
.tm-stat__icon {{ width: 52px; height: 52px; border-radius: 50%; display: grid; place-items: center; flex: none;
  position: relative; z-index: 1; }}
.tm-stat__body {{ min-width: 0; position: relative; z-index: 1; flex: 1; }}
.tm-stat__value {{ font-size: 1.9rem; font-weight: 800; color: var(--tm-navy); line-height: 1.1; letter-spacing: -0.02em; }}
.tm-stat__label {{ color: #334155; font-weight: 600; font-size: 0.92rem; margin-top: 0.15rem; }}
.tm-stat__meta {{ color: var(--tm-muted); font-size: 0.8rem; margin-top: 0.2rem; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }}
.tm-stat__spark {{ position: absolute; right: 0.9rem; bottom: 0.7rem; z-index: 1; opacity: 0.9; }}

.tm-badge {{ display: inline-flex; align-items: center; gap: 0.3rem; padding: 0.18rem 0.62rem; border-radius: 999px;
  font-size: 0.77rem; font-weight: 600; letter-spacing: 0.01em; line-height: 1.5; white-space: nowrap; }}
.tm-badge--blue {{ background: {_C['blue_bg']}; color: #1D4ED8; }}
.tm-badge--violet {{ background: {_C['violet_bg']}; color: #6D28D9; }}
.tm-badge--orange {{ background: {_C['orange_bg']}; color: #C56A00; }}
.tm-badge--green {{ background: {_C['green_bg']}; color: #15803D; }}
.tm-badge--red {{ background: {_C['red_bg']}; color: #C93338; }}
.tm-badge--gray {{ background: {_C['gray_bg']}; color: #475569; }}
.tm-badge--indigo {{ background: #E8F0FF; color: #1D4ED8; }}
.tm-dot {{ width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }}

.tm-table-wrap {{ width: 100%; overflow-x: auto; }}
table.tm-table {{ width: 100%; border-collapse: separate; border-spacing: 0; font-size: 0.9rem; border: none;
  margin: 0; display: table; }}
table.tm-table th, table.tm-table td {{ border: none; }}
table.tm-table thead th {{ background: #F5F8FD; color: #475569; font-weight: 600; text-align: left; font-size: 0.82rem;
  padding: 0.65rem 0.85rem; border-bottom: 1px solid var(--tm-divider); white-space: nowrap; }}
table.tm-table thead th:first-child {{ border-top-left-radius: 10px; }}
table.tm-table thead th:last-child {{ border-top-right-radius: 10px; }}
table.tm-table td {{ padding: 0.72rem 0.85rem; border-bottom: 1px solid var(--tm-divider); color: var(--tm-text);
  vertical-align: middle; }}
table.tm-table tr:last-child td {{ border-bottom: none; }}
table.tm-table tbody tr:hover td {{ background: #F8FAFF; }}
.tm-cell-title {{ font-weight: 500; color: var(--tm-navy); min-width: 200px; }}
.tm-table-wrap table.tm-table {{ min-width: 620px; }}
.tm-cell-muted {{ color: var(--tm-muted); font-size: 0.83rem; }}
.tm-cell-icon {{ display: inline-flex; align-items: center; gap: 0.4rem; color: #334155; white-space: nowrap; }}

/* Bảng dự án dựng bằng cột Streamlit (để có nút thật trên mỗi dòng). */
.st-key-tm_ptable [data-testid="stHorizontalBlock"] {{ align-items: center; }}
[class*="st-key-tm_prow"] {{ border-top: 1px solid var(--tm-divider); padding: 0.55rem 0 0.4rem; }}
.st-key-tm_phead {{ background: #F5F8FD; border-radius: 10px; padding: 0.55rem 0.2rem; }}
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

.tm-donut-wrap {{ display: flex; align-items: center; gap: 1.6rem; flex-wrap: wrap; padding: 0.4rem 0.2rem 0.2rem; }}
.tm-donut {{ flex: none; }}
.tm-legend {{ flex: 1; min-width: 180px; }}
.tm-legend__row {{ display: grid; grid-template-columns: 16px 1fr 40px 46px; align-items: center; gap: 0.4rem;
  padding: 0.5rem 0; border-bottom: 1px solid var(--tm-divider); font-size: 0.92rem; }}
.tm-legend__row:last-child {{ border-bottom: none; }}
.tm-legend__dot {{ width: 11px; height: 11px; border-radius: 50%; }}
.tm-legend__name {{ color: var(--tm-text); }}
.tm-legend__n {{ text-align: right; font-weight: 700; color: var(--tm-navy); }}
.tm-legend__pct {{ text-align: right; color: var(--tm-muted); }}

.tm-chart {{ width: 100%; }}
.tm-chart svg {{ display: block; }}
.tm-chart-legend {{ display: flex; gap: 1rem; flex-wrap: wrap; font-size: 0.8rem; color: var(--tm-muted); }}
.tm-chart-legend span {{ display: inline-flex; align-items: center; gap: 0.35rem; }}
.tm-chart-legend i {{ width: 10px; height: 10px; border-radius: 50%; display: inline-block; }}

.tm-timeline {{ position: relative; padding: 0.2rem 0; }}
.tm-tl-item {{ position: relative; display: grid; grid-template-columns: 40px 1fr; gap: 0.85rem; padding: 0.5rem 0 0.85rem; }}
.tm-tl-item:not(:last-child)::before {{ content: ''; position: absolute; left: 19px; top: 48px; bottom: -4px; width: 2px;
  background: #E5EAF3; }}
.tm-tl-icon {{ width: 40px; height: 40px; border-radius: 50%; display: grid; place-items: center; }}
.tm-tl-title {{ color: var(--tm-navy); font-weight: 500; font-size: 0.93rem; line-height: 1.4; }}
.tm-tl-meta {{ color: var(--tm-muted); font-size: 0.8rem; margin-top: 0.15rem; }}

.tm-feed {{ display: flex; flex-direction: column; }}
.tm-feed__row {{ display: grid; grid-template-columns: 110px 14px 1fr; gap: 0.7rem; align-items: start; padding: 0.55rem 0;
  border-bottom: 1px dashed var(--tm-divider); }}
.tm-feed__row:last-child {{ border-bottom: none; }}
.tm-feed__time {{ color: var(--tm-muted); font-size: 0.8rem; white-space: nowrap; }}
.tm-feed__dot {{ width: 10px; height: 10px; border-radius: 50%; margin-top: 0.35rem; }}
.tm-feed__text {{ color: var(--tm-navy); font-size: 0.9rem; line-height: 1.45; min-width: 0; }}

.tm-attn {{ display: flex; align-items: center; gap: 0.75rem; padding: 0.65rem 0; border-bottom: 1px solid var(--tm-divider); }}
.tm-attn:last-child {{ border-bottom: none; }}
.tm-attn__icon {{ width: 36px; height: 36px; border-radius: 10px; display: grid; place-items: center; flex: none;
  background: #EEF4FF; color: var(--tm-brand); }}
.tm-attn__body {{ flex: 1; min-width: 0; }}
.tm-attn__name {{ font-weight: 700; color: var(--tm-navy); font-size: 0.9rem; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; }}
.tm-attn__sub {{ color: var(--tm-muted); font-size: 0.78rem; }}

.tm-info-row {{ display: flex; gap: 0.8rem; align-items: flex-start; padding: 0.55rem 0; }}
.tm-info-row__icon {{ width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center; flex: none;
  background: #EEF4FF; color: var(--tm-brand); }}
.tm-info-row__label {{ color: var(--tm-muted); font-size: 0.78rem; }}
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
.tm-ms__date {{ color: var(--tm-muted); font-size: 0.78rem; }}

.tm-banner {{ display: flex; align-items: center; gap: 0.9rem; min-width: 0; }}
.tm-banner__icon {{ width: 46px; height: 46px; border-radius: 12px; display: grid; place-items: center; flex: none;
  background: linear-gradient(135deg, #3B82F6 0%, #2563EB 100%); color: #FFFFFF; }}
.tm-banner__title {{ font-weight: 700; color: var(--tm-navy); font-size: 1rem; overflow-wrap: anywhere; }}
.tm-banner__sub {{ color: var(--tm-muted); font-size: 0.84rem; }}
.st-key-tmcard_ws_banner {{ background: linear-gradient(120deg, #EAF1FF 0%, #FFFFFF 80%) !important; }}

.tm-reason {{ background: #EFF5FF; border: 1px solid #D6E4FF; border-radius: 12px; padding: 0.75rem 0.9rem;
  display: flex; gap: 0.6rem; color: #1E3A8A; font-size: 0.86rem; line-height: 1.5; }}
.tm-reason b {{ display: block; color: var(--tm-navy); margin-bottom: 0.15rem; }}
.tm-reason svg {{ flex: none; color: #F59E0B; }}

.tm-empty {{ text-align: center; padding: 1.5rem 1rem; color: var(--tm-muted); font-size: 0.9rem; }}
.tm-empty b {{ display: block; color: var(--tm-navy); font-size: 0.98rem; margin-bottom: 0.2rem; }}
.tm-note {{ display: flex; gap: 0.6rem; align-items: flex-start; padding: 0.7rem 0.9rem; border-radius: 12px;
  font-size: 0.87rem; line-height: 1.5; }}
.tm-note--info {{ background: #EFF5FF; color: #1E3A8A; }}
.tm-note--warn {{ background: #FFF6E9; color: #8A5300; }}
.tm-note--error {{ background: #FDEEEE; color: #A3292E; }}
.tm-note--ok {{ background: #EAF8F0; color: #146C3E; }}

.tm-steps {{ display: flex; flex-wrap: wrap; gap: 0.5rem; align-items: center; }}
.tm-step {{ display: inline-flex; align-items: center; gap: 0.4rem; padding: 0.35rem 0.7rem; border-radius: 10px;
  font-size: 0.8rem; font-weight: 600; border: 1px solid var(--tm-border); background: #FFFFFF; color: var(--tm-muted); }}
.tm-step--done {{ background: #EAF8F0; border-color: #CBEBD8; color: #15803D; }}
.tm-step--wait {{ background: #FFF6E9; border-color: #F6DDB8; color: #B26200; }}
.tm-step--fail {{ background: #FDEEEE; border-color: #F5CACC; color: #C93338; }}
.tm-step--skip {{ background: #F6F8FB; color: #94A3B8; }}
.tm-step-arrow {{ color: #B8C2D3; font-size: 0.9rem; }}

.tm-kv {{ display: grid; grid-template-columns: minmax(110px, max-content) minmax(0, 1fr); gap: 0.45rem 1rem; font-size: 0.9rem; }}
.tm-kv dt {{ color: var(--tm-muted); }}
.tm-kv dd {{ margin: 0; color: var(--tm-navy); font-weight: 500; word-break: break-word; }}

.tm-cand {{ border: 1px solid var(--tm-border); border-radius: 14px; padding: 0.85rem 1rem; background: #FFFFFF;
  min-width: 0; overflow-wrap: anywhere; }}
.tm-cand-list {{ display: flex; flex-direction: column; gap: 0.6rem; margin-top: 0.6rem; }}
.tm-cand__head {{ display: flex; justify-content: space-between; align-items: center; gap: 0.5rem; flex-wrap: wrap; }}
.tm-cand__name {{ font-weight: 700; color: var(--tm-navy); min-width: 0; }}
.tm-cand__why {{ color: var(--tm-text); font-size: 0.88rem; margin: 0.45rem 0; line-height: 1.5; }}
.tm-cand__ev {{ color: var(--tm-muted); font-size: 0.8rem; line-height: 1.5; }}

.tm-proposal {{ display: flex; gap: 0.8rem; align-items: flex-start; padding: 0.75rem 0; border-bottom: 1px solid var(--tm-divider); }}
.tm-proposal:last-child {{ border-bottom: none; }}
.tm-proposal__title {{ font-weight: 600; color: var(--tm-navy); line-height: 1.35; }}
.tm-proposal__meta {{ color: var(--tm-muted); font-size: 0.8rem; margin-top: 0.25rem; display: flex; gap: 0.4rem; flex-wrap: wrap; align-items: center; }}

.tm-status-row {{ display: flex; flex-wrap: wrap; gap: 0.5rem 1.4rem; font-size: 0.9rem; color: var(--tm-muted); }}
.tm-status-row b {{ color: var(--tm-navy); font-weight: 600; }}

/* ---------- responsive ---------- */
@media (max-width: 1200px) {{
  [data-testid="stMainBlockContainer"] {{ padding: 1.4rem 1.4rem 2.5rem; }}
  [class*="st-key-tm_stack"] > div > [data-testid="stHorizontalBlock"],
  [class*="st-key-tm_stack"] [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; }}
  [class*="st-key-tm_stack"] > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"],
  [class*="st-key-tm_stack"] [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
    flex: 1 1 100% !important; min-width: 100% !important; }}
  .st-key-tm_header [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; }}
  .st-key-tm_header [data-testid="stColumn"]:first-child {{ flex: 1 1 100% !important; min-width: 100% !important; }}
  .st-key-tm_kpi_row [data-testid="stHorizontalBlock"] {{ flex-wrap: wrap; }}
  .st-key-tm_kpi_row [data-testid="stColumn"] {{ flex: 1 1 calc(50% - 1rem) !important; min-width: calc(50% - 1rem) !important; }}
  .tm-kpi__value {{ font-size: 1.8rem; }}
}}
@media (max-width: 768px) {{
  [data-testid="stMainBlockContainer"] {{ padding: 1rem 0.8rem 2rem; }}
  h1 {{ font-size: 1.35rem !important; }}
  .st-key-tm_kpi_row [data-testid="stColumn"] {{ flex: 1 1 100% !important; min-width: 100% !important; }}
  .tm-donut-wrap {{ justify-content: center; gap: 1rem; }}
  .tm-kv {{ grid-template-columns: 1fr; }}
  .tm-user-chip {{ justify-content: flex-start; }}
  .tm-page-head__icon {{ display: none; }}
}}
"""


def inject_css() -> None:
    """Nạp CSS toàn cục một lần mỗi lần chạy script. st.html chỉ chứa <style> → không chiếm chỗ trên trang."""
    st.html(f'<style>{CSS}</style>')
