"""应用主题与本地外观偏好。"""

from pathlib import Path
from tempfile import NamedTemporaryFile

import streamlit as st

from luojia.config import DATA_DIR
from luojia.ui.course_icons import atlas_uri

THEMES = {"浅色": "light", "深色": "dark"}
APPEARANCE_FILE = DATA_DIR / "appearance_theme.txt"

_PALETTES = {
    # Shared jade accent, with independent foreground colors for both themes.
    "light": (
        "#F5F8F9", "#EDF3F3", "#FFFFFF", "#EAF1F2", "#D5EBE5",
        "#182F36", "#52696E", "#BCCED0", "#107563", "#096B5C", "#FFFFFF",
        "#096654", "#865017", "#9F352A", "#BCCED0",
    ),
    # Black & Graphite：整体亮度下沉约 40%，色相从蓝灰转中性。
    # ``line`` #303038 对 surface 只有 1.42:1，只能做分隔线；
    # 可交互控件边界另用 ``control-line`` #6B6B78（对 surface 3.30:1，WCAG 1.4.11 达标）。
    "dark": (
        "#0B0B0D", "#111114", "#19191E", "#202025", "#292930",
        "#F4F4F5", "#A1A1AA", "#303038", "#79D8BF", "#8ADBC7", "#0B2420",
        "#A6CCAE", "#E8C294", "#F3AAAA", "#6B6B78",
    ),
}
_TOKENS = (
    "bg", "sidebar", "surface", "subtle", "selected", "ink", "muted",
    "line", "focus", "action", "on-action", "success", "warning", "error",
    "control-line",
)


def load_theme(path: Path = APPEARANCE_FILE) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "light"
    return value if value in _PALETTES else "light"


def save_theme(value: str, path: Path = APPEARANCE_FILE) -> None:
    if value not in _PALETTES:
        raise ValueError("未知主题")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=".appearance-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(value + "\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _save_selected_theme() -> None:
    try:
        save_theme(THEMES[st.session_state.appearance_theme])
    except OSError:
        st.session_state.appearance_theme = _theme_label()
        st.session_state.appearance_save_error = True


def _theme_label() -> str:
    return "深色" if load_theme() == "dark" else "浅色"


def render_appearance() -> None:
    st.radio("主题", tuple(THEMES), index=tuple(THEMES).index(_theme_label()),
             horizontal=True, key="appearance_theme", on_change=_save_selected_theme)
    if st.session_state.pop("appearance_save_error", False):
        st.error("无法保存外观偏好，请检查本地数据目录是否可写。")


_CSS = """
.stApp {
    background: var(--lj-bg);
    color: var(--lj-ink);
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
}
.stApp :is([data-testid="stMarkdownContainer"], [data-testid="stWidgetLabel"]) { color: var(--lj-ink); }
.stApp :is(h1,h2,h3,h4,p,label,li) { color: inherit; }
.stApp button [data-testid="stMarkdownContainer"] { color: inherit; }
.stApp :is(h1,h2,h3,h4) { font-family: inherit; letter-spacing: normal; }
.stApp :is(p, li) { overflow-wrap: anywhere; }
[data-testid="stHeader"] { background: transparent; }
#MainMenu, footer { visibility: hidden; }
.block-container { padding: 1.7rem clamp(1.2rem, 3vw, 3rem) 2rem; max-width: 1560px; }
[data-testid="stSidebar"] { background: var(--lj-sidebar); border-right: 1px solid var(--lj-line); }
.lj-brand { color: var(--lj-ink); padding: .1rem .55rem .75rem; }
[data-testid="stSidebar"] [data-testid="stSidebarContent"] > [data-testid="stVerticalBlock"],
[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] > [data-testid="stVerticalBlock"] { gap: .35rem; }
.stApp :is([data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"]) button { color: var(--lj-ink); }
.lj-brand-name { font-size: 1.18rem; font-weight: 700; }
.lj-brand-sub { font-size: .8rem; color: var(--lj-muted); margin-top: .16rem; }
.stApp [data-testid="stSidebar"] [class*="st-key-nav_"] button[kind] {
    justify-content: flex-start; text-align: left; background: transparent; border-color: transparent;
}
.stApp [data-testid="stSidebar"] [class*="st-key-nav_"] button > div { justify-content: flex-start; }
.stApp [data-testid="stSidebar"] [class*="st-key-nav_"] button[kind="primary"],
.stApp [data-testid="stSidebar"] [class*="st-key-nav_"] button[kind]:hover {
    background: var(--lj-selected); color: var(--lj-ink);
}
.lj-page-header { margin-bottom: 1.25rem; border-bottom: 1px solid var(--lj-line); padding-bottom: .75rem; }
.lj-page-header h1 { margin: 0; padding: 0; font-size: 1.6rem; font-weight: 700; }
.lj-page-header p { margin: .4rem 0 0; color: var(--lj-muted); font-size: .9rem; }
.lj-card, .lj-course, .lj-empty, .lj-note, .lj-ragbar {
    border: 1px solid var(--lj-line); border-radius: 9px;
    padding: .75rem .95rem; min-width: 0; overflow-wrap: anywhere;
}
.lj-card { background: var(--lj-surface); }
.lj-course { flex-wrap: wrap; display: flex; gap: .65rem; align-items: flex-start; margin-bottom: .45rem; }
.lj-course .ico { flex: 0 0 auto; display: grid; place-items: center; min-width: 2rem; min-height: 2rem; border-radius: 6px; }
.lj-paper-icon {
    display: inline-block; width: 52px; height: 52px; flex: 0 0 52px;
    background-image: var(--lj-paper-atlas); background-size: 400% 300%; background-repeat: no-repeat;
    vertical-align: middle; filter: drop-shadow(0 1px 1px rgba(24, 18, 10, .18));
}
.lj-paper-icon.md { width: 34px; height: 34px; flex-basis: 34px; }
.lj-paper-icon.lg { width: 64px; height: 64px; flex-basis: 64px; }
.lj-legacy-icon { font-size: 1.35rem; line-height: 1; }
.lj-legacy-icon.md { font-size: 1.15rem; }
.lj-legacy-icon.lg { font-size: 2rem; }
/* 图标库：把 st.radio 变成 4 列图案网格（深浅色共用，靠色板变量取色） */
.stApp [class*="st-key-icon_"] { width: 100%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: .45rem .25rem; margin: .45rem 0 .85rem; width: 100%;
}
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div { margin: 0; min-width: 0; }
[class*="st-key-icon_"] [data-testid="stRadioOption"] {
    display: block; width: 100%; padding: .4rem 0 .3rem; border-radius: 9px;
    border: 1px solid transparent; cursor: pointer; transition: background .12s, border-color .12s;
}
[class*="st-key-icon_"] [data-testid="stRadioOption"] > div {
    display: flex; flex-direction: column; align-items: center; gap: .12rem;
}
/* 藏掉原生圆点：只留图案与名字 */
[class*="st-key-icon_"] [data-testid="stRadioOption"] > div > div:first-child { display: none; }
[class*="st-key-icon_"] [data-testid="stRadioOption"]::before {
    content: ""; display: block; width: 42px; height: 42px; margin: 0 auto .12rem;
    background-image: var(--lj-paper-atlas); background-size: 400% 300%; background-repeat: no-repeat;
    background-position: var(--lj-icon-pos, 0% 0%);
    filter: drop-shadow(0 1px 1px rgba(24, 18, 10, .2));
}
[class*="st-key-icon_"] [data-testid="stRadioOption"] [data-testid="stMarkdownContainer"] p {
    font-size: .74rem; line-height: 1.2; text-align: center; color: var(--lj-muted); white-space: nowrap;
}
[class*="st-key-icon_"] [data-testid="stRadioOption"]:hover { background: var(--lj-subtle); }
[class*="st-key-icon_"] [data-testid="stRadioOption"][data-selected="true"] {
    border-color: var(--lj-focus); background: var(--lj-surface);
    box-shadow: 0 0 0 1px var(--lj-focus) inset;
}
[class*="st-key-icon_"] [data-testid="stRadioOption"][data-selected="true"] [data-testid="stMarkdownContainer"] p {
    color: var(--lj-ink); font-weight: 650;
}
/* 图集格序 = ICON_LABELS 顺序：4 列 × 3 行 */
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(1) { --lj-icon-pos: 0% 0%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(2) { --lj-icon-pos: 33.333333% 0%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(3) { --lj-icon-pos: 66.666667% 0%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(4) { --lj-icon-pos: 100% 0%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(5) { --lj-icon-pos: 0% 50%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(6) { --lj-icon-pos: 33.333333% 50%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(7) { --lj-icon-pos: 66.666667% 50%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(8) { --lj-icon-pos: 100% 50%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(9) { --lj-icon-pos: 0% 100%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(10) { --lj-icon-pos: 33.333333% 100%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(11) { --lj-icon-pos: 66.666667% 100%; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(12) { --lj-icon-pos: 100% 100%; }
/* 第 13 项起是旧 emoji 图标：没有插图可贴，退化成虚线框 + 文字，仍可选中 */
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(n+13) [data-testid="stRadioOption"]::before { display: none; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(n+13) [data-testid="stRadioOption"] { border-style: dashed; border-color: var(--lj-line); }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(n+13) [data-testid="stRadioOption"] > div { padding: .55rem 0; }
[class*="st-key-icon_"] [data-testid="stRadioGroup"] > div:nth-child(n+13) [data-testid="stMarkdownContainer"] p { font-size: .78rem; white-space: normal; }
.lj-course .nm { font-weight: 650; }
.lj-course .ds, .lj-file-time { font-size: .8rem; color: var(--lj-muted); }
.lj-file-name { font-size: .88rem; overflow-wrap: anywhere; }
.lj-delete-title { font-size: 1rem; font-weight: 650; overflow-wrap: anywhere; margin: .5rem 0 1rem; }
.lj-source-excerpt { line-height: 1.7; white-space: pre-wrap; overflow-wrap: anywhere; }
.lj-empty { padding: 1.65rem .9rem; color: var(--lj-muted); text-align: center; }
.lj-empty .t { display: none; }
.lj-note, .lj-ragbar { color: var(--lj-muted); background: var(--lj-subtle); font-size: .85rem; line-height: 1.55; }
.lj-note.warn { border-left: 3px solid var(--lj-warning); }
.lj-note.danger { border-left: 3px solid var(--lj-error); }
.lj-note.ok { border-left: 3px solid var(--lj-success); }
.lj-badge {
    background: var(--lj-subtle); color: var(--lj-ink); border-radius: 5px;
    font-size: .76rem; padding: .12rem .35rem;
}
.lj-badge { display: inline-block; margin-right: .34rem; }
.lj-badge.warn { color: var(--lj-warning); }
.lj-badge.danger { color: var(--lj-error); }
.lj-badge.gray { color: var(--lj-muted); }
.lj-ragbar { display: flex; flex-wrap: wrap; gap: .5rem; }
/* Agent 执行时间线（Phase 4.3.3-B / B1）：靠左侧色条区分成败，一行一次调用 */
.lj-atrace { display: flex; flex-direction: column; gap: .28rem; margin: .1rem 0 .15rem; }
.lj-astep { font-size: .78rem; color: var(--lj-muted); margin: .3rem 0 .05rem; letter-spacing: .02em; }
.lj-atool {
    display: flex; flex-wrap: wrap; align-items: baseline; gap: .45rem;
    border-left: 3px solid var(--lj-line); border-radius: 5px;
    background: var(--lj-subtle); padding: .3rem .55rem;
    font-size: .8rem; line-height: 1.55; overflow-wrap: anywhere;
}
.lj-atool.ok { border-left-color: var(--lj-success); }
.lj-atool.failed { border-left-color: var(--lj-error); }
.lj-atool.skipped { border-left-color: var(--lj-warning); }
.lj-atool .od { color: var(--lj-muted); font-variant-numeric: tabular-nums; min-width: 1.1rem; }
.lj-atool .nm { font-weight: 650; color: var(--lj-ink); }
.lj-atool .lb, .lj-atool .ar { color: var(--lj-muted); }
.lj-atool .st { color: var(--lj-ink); }
.lj-atool.ok .st { color: var(--lj-success); }
.lj-atool.failed .st { color: var(--lj-error); }
.lj-atool.skipped .st { color: var(--lj-warning); }
.lj-atool .ms { color: var(--lj-muted); font-variant-numeric: tabular-nums; }
.lj-atool .bf { color: var(--lj-ink); opacity: .78; }
.stApp :is(.stButton, .stFormSubmitButton, .stDownloadButton, .stPopover, [data-testid="stFileUploader"]) button {
    color: var(--lj-ink); background: var(--lj-surface);
    border: 1px solid var(--lj-control-line); border-radius: 8px;
}
.stApp :is(.stButton, .stFormSubmitButton, .stDownloadButton, .stPopover, [data-testid="stFileUploader"]) button:hover:not(:disabled) {
    border-color: var(--lj-focus);
}
.stApp button[kind="primary"],
.stApp button[kind="primaryFormSubmit"] {
    background: var(--lj-action); color: var(--lj-on-action); border-color: var(--lj-action);
}
.stApp button:disabled { opacity: .58; }
/* Display native upload controls in Chinese, keeping the actual picker and file chips. */
.stApp [data-testid="stFileUploaderDropzone"]:has([data-testid="stFileUploaderDropzoneInstructions"]) button [data-testid="stMarkdownContainer"] p {font-size:0}
.stApp [data-testid="stFileUploaderDropzone"]:has([data-testid="stFileUploaderDropzoneInstructions"]) button [data-testid="stMarkdownContainer"] p::after {content:"选择文件";font-size:.9rem}
.stApp [data-testid="stFileUploaderDropzone"]:has(input[webkitdirectory]) button [data-testid="stMarkdownContainer"] p::after {content:"选择文件夹"}
.stApp [data-testid="stFileUploaderDropzoneInstructions"] {display:none}
.stApp [data-testid="stAppDeployButton"],.stApp .stAppDeployButton {display:none}
.stApp :is(button, input, textarea, summary, [role="combobox"]):focus-visible {
    outline: 2px solid var(--lj-focus); outline-offset: 2px;
}
/* 可交互控件边界用 control-line（深色下对 surface 3.30:1），容器分隔仍用 line。 */
.stApp :is([data-baseweb="input"], [data-baseweb="textarea"], [data-baseweb="select"] > div,
           [data-testid="stChatInput"], [data-testid="stFileUploaderDropzone"]) {
    background-color: var(--lj-surface); color: var(--lj-ink); border-color: var(--lj-control-line);
}
.stApp :is(details, [data-testid="stForm"], [data-testid="stAlertContainer"]) {
    background-color: var(--lj-surface); color: var(--lj-ink); border-color: var(--lj-line);
}
.stApp :is([data-baseweb="checkbox"] > div:first-child, [data-baseweb="radio"] [data-baseweb="radio-marker"],
           [role="switch"]) { border-color: var(--lj-control-line); }
.stApp :is([data-testid="stChatInput"] > div:first-child, input, textarea) {
    color: var(--lj-ink); background-color: var(--lj-surface);
}
.stApp :is(input, textarea)::placeholder { color: var(--lj-muted); }
.stApp [data-testid="stButton"] button { min-height: 2.5rem; }
.stApp [data-baseweb="select"] :is(input, span) { color: var(--lj-ink); }
[role="listbox"], [role="option"], [data-testid="stPopoverBody"] {
    background: var(--lj-surface); color: var(--lj-ink); border-color: var(--lj-line);
}
[role="option"][aria-selected="true"] { background: var(--lj-selected); }
.stApp :is([data-baseweb="tag"], [data-testid="stMultiSelectTag"], [data-testid="stMultiSelectTagsContainer"] [data-tag]) {
    background: var(--lj-selected); color: var(--lj-ink); border-color: var(--lj-line);
}
.stApp :is([data-baseweb="tag"], [data-testid="stMultiSelectTag"], [data-testid="stMultiSelectTagsContainer"] [data-tag]) :is(span,svg) { color: inherit; }
.stApp [data-testid="stChatInputSubmitButton"] {
    color: var(--lj-on-action); background: var(--lj-action);
}
.stApp [data-testid="stChatInputSubmitButton"]:disabled {
    color: var(--lj-muted); background: var(--lj-subtle);
}
.stApp [role="tablist"] .react-aria-SelectionIndicator { background: var(--lj-action); }
.stApp :is([data-testid="stChatInput"], [data-testid="stTextInput"]) {
    border-radius: 8px;
}
.stApp :is([data-testid="stWidgetLabel"], [data-testid="stTab"]) { color: var(--lj-ink); }
.stApp [data-testid="stMarkdownContainer"] pre { max-width: 100%; overflow-x: auto; background: var(--lj-subtle); }
.stApp [data-testid="stMarkdownContainer"] :not(pre) > code { color: var(--lj-ink); background: var(--lj-subtle); }
.stApp [data-testid="stMarkdownContainer"] table { display: block; max-width: 100%; overflow-x: auto; }
.stApp .st-key-chat_workspace, .stApp .st-key-chat_actions, .stApp [data-testid="stBottom"] [data-testid="stChatInput"] { max-width: 860px; margin-inline: auto; width: 100%; }
.stApp [data-testid="stChatMessage"] { background: transparent; padding-inline: 0; }
.stApp [data-testid="stChatMessage"] div[data-testid="stMarkdownContainer"] { line-height: 1.72; }
.stApp [data-testid="stCaptionContainer"], .stApp [data-testid="stCaptionContainer"] p { color: var(--lj-muted); }
.stApp [data-baseweb="tab-highlight"] { background-color: var(--lj-action); }
.stApp :is(.st-key-graph_views, .st-key-link_views) [role="tablist"] {
    width:fit-content; max-width:100%; background:var(--lj-subtle); padding:4px;
    border:1px solid var(--lj-line); border-radius:12px; gap:4px;
}
.stApp :is(.st-key-graph_views, .st-key-link_views) [role="tab"] {
    height:34px; padding:0 16px; border-radius:8px; color:var(--lj-muted);
}
.stApp :is(.st-key-graph_views, .st-key-link_views) [role="tab"][aria-selected="true"] {
    background:var(--lj-surface); color:var(--lj-ink); box-shadow:0 1px 4px #0002;
}
.stApp :is(.st-key-graph_views, .st-key-link_views) [role="tab"][aria-selected="true"] p {font-weight:650}
.stApp :is(.st-key-graph_views, .st-key-link_views) :is([data-baseweb="tab-highlight"],[data-baseweb="tab-border"],.react-aria-SelectionIndicator){display:none}
.stApp [data-testid="stCaptionContainer"] {opacity:1}
.stApp :is(.st-key-research_listing, .st-key-link_listing) button p {text-align:left;width:100%}
.stApp :is(.st-key-research_listing, .st-key-link_listing) button {
    text-align:left; justify-content:flex-start; padding:.7rem .8rem;
    border:1px solid transparent; background:transparent; border-radius:10px;
}
.stApp :is(.st-key-research_listing, .st-key-link_listing) button [data-testid="stMarkdownContainer"] {width:100%;text-align:left}
.stApp :is(.st-key-research_reader, .st-key-link_reader) [data-testid="stMarkdownContainer"] h3 {font-size:1.12rem}
.stApp :is(.st-key-research_listing, .st-key-link_listing) button:hover {background:var(--lj-subtle)}
.stApp :is(.st-key-research_listing, .st-key-link_listing) button[kind="primary"] {
    color:var(--lj-ink); background:var(--lj-selected); box-shadow:inset 3px 0 var(--lj-focus);
}
.stApp :is(.st-key-research_reader, .st-key-link_reader) {background:var(--lj-surface);border-color:var(--lj-line);padding:1.25rem;border-radius:15px}
.stApp :is(.st-key-research_reader, .st-key-link_reader) [data-testid="stText"] {white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.75;font-family:inherit}
.stApp [data-baseweb="tab-border"] { background-color: var(--lj-line); }
[role="dialog"] button[aria-label] { color: var(--lj-ink); }
.stApp [data-testid="stCaptionContainer"] [data-testid="stMarkdownContainer"] { color: var(--lj-muted); }
.stApp hr { border-color: var(--lj-line); }
"""

# 深色主题专用：纸插画是靠"深色墨线 + 奶油色纸面"画的，多数格子本身就很亮
# （不透明像素亮度中位 190+），放在纯黑上没问题。但图集里有两格是**深色主体**
# ——实测 ``code`` 中位亮度 74.6、``camera`` 78.3——纯黑底上会糊成一团。
# 这里给所有插画描一圈暖色光晕，让深色主体的轮廓也能"浮"起来；
# 不按格子号硬编码亮度补偿，图集将来换顺序也不会失效。
_DARK_CSS = """
.lj-paper-icon, .lj-legacy-icon { filter: drop-shadow(0 0 4px rgba(255, 246, 228, .3)); }
[class*="st-key-icon_"] [data-testid="stRadioOption"]::before { filter: drop-shadow(0 0 4px rgba(255, 246, 228, .32)); }
"""


def native_theme_options(mode=None):
    mode=mode or load_theme()
    palette=dict(zip(_TOKENS,_PALETTES[mode]))
    return {'theme.base':mode,'theme.primaryColor':palette['focus'],'theme.backgroundColor':palette['bg'],
            'theme.secondaryBackgroundColor':palette['surface'],'theme.textColor':palette['ink']}


def _sync_native_theme(mode):
    # This single-user desktop app persists one theme. Update the server theme
    # too, so native dropdowns, data grids and dialogs match the CSS palette.
    # Streamlit sends custom_theme in the next full-run session message.
    from streamlit import config
    from streamlit.runtime.scriptrunner import get_script_run_ctx
    changed=False
    for key,value in native_theme_options(mode).items():
        if config.get_option(key)!=value:
            config.set_option(key,value,where_defined='LuoGui appearance');changed=True
    if changed and get_script_run_ctx(suppress_warning=True) is not None:st.rerun()


_WORKSPACE_CSS = """
.stApp [data-testid="stSidebar"] [class*="st-key-nav_"] button[kind="primary"] {box-shadow:inset 3px 0 var(--lj-focus);color:var(--lj-focus);font-weight:650}
.stApp .lj-brand {display:flex;align-items:center;gap:.8rem}
.stApp .lj-page-header {border:0;padding:0;margin:0 0 .5rem}
.stApp .lj-page-header h1 {font-size:1.8rem;letter-spacing:.015em}
.stApp .lj-page-header p {color:var(--lj-muted);line-height:1.65}
.stApp .lj-course,.stApp [class*="st-key-space_card_"],.stApp .st-key-discover_topic {background:var(--lj-surface);border-radius:16px;border:1px solid color-mix(in srgb,var(--lj-line) 65%,transparent);box-shadow:0 3px 12px #14393806}
.stApp .st-key-discover_topic {background:linear-gradient(115deg,var(--lj-surface) 34%,color-mix(in srgb,var(--lj-action) 8%,var(--lj-surface)));padding:clamp(1rem,2vw,1.75rem)}
.stApp .lj-course {display:block}
.stApp [class*="st-key-space_card_"] {padding:1.3rem}
.stApp [class*="st-key-space_card_"]:hover {border-color:var(--lj-focus);box-shadow:0 6px 20px #14393810}
.stApp [data-testid="stMain"] button[kind="primary"]:hover:not(:disabled),.stApp button[kind="primaryFormSubmit"]:hover:not(:disabled){filter:brightness(1.09)}
.stApp [data-testid="stMain"] [data-testid="stText"] {font-family:inherit;line-height:1.6}
.stApp .st-key-discover_topic h4 {padding-top:0}

.stApp [data-testid="stMainBlockContainer"] {padding-top:2.8rem; padding-bottom:4rem}
.stApp [data-testid="stSidebar"] .stButton button {border-radius:12px; min-height:2.65rem; transition:background-color .16s ease,box-shadow .16s ease}
.stApp [data-testid="stSidebar"] .stButton button:hover {background:var(--lj-selected)}
.stApp [data-testid="stTabs"] [role="tablist"] {gap:.32rem; padding:.28rem; border-radius:14px; background:var(--lj-subtle); overflow-x:auto}
.stApp [data-testid="stTabs"] [role="tab"] {border-radius:10px; padding:0 1rem; height:2.4rem; color:var(--lj-muted); white-space:nowrap}
.stApp [data-testid="stTabs"] [role="tab"][aria-selected="true"] {color:var(--lj-ink); background:var(--lj-surface); box-shadow:0 1px 5px #00000016; font-weight:600}
.stApp [data-testid="stTabs"] [data-baseweb="tab-highlight"],.stApp [data-testid="stTabs"] [data-baseweb="tab-border"] {display:none}
.stApp [data-testid="stMetric"] {background:var(--lj-surface); border:1px solid var(--lj-line); border-radius:16px; padding:.85rem 1rem}
.stApp [data-testid="stFileUploaderDropzone"] {border:1px dashed var(--lj-control-line); border-radius:16px; background:var(--lj-subtle)}
.stApp [data-testid="stExpander"] details:not([open]) summary {background:transparent; border-radius:10px}
.stApp [data-testid="stExpander"] summary:hover {background:var(--lj-selected)}
.stApp [data-testid="stMain"] button:focus-visible {outline:2px solid var(--lj-focus);outline-offset:2px}
@media(max-width:740px){.stApp [data-testid="stTabs"] [role="tab"] {padding:0 .55rem}}
"""


def inject_theme() -> None:
    mode = load_theme()
    _sync_native_theme(mode)
    declarations = ";".join(f"--lj-{name}:{value}"
                            for name, value in zip(_TOKENS, _PALETTES[mode]))
    declarations += f";--lj-paper-atlas:url({atlas_uri()})"
    scoped_css = (_CSS + _WORKSPACE_CSS + (_DARK_CSS if mode == "dark" else "")).replace(
        ".stApp",
        ':is(.stApp, [data-testid="stPopoverBody"], [data-baseweb="popover"], [role="dialog"])',
    )
    st.markdown(
        f'<style id="luojia-theme">:root{{color-scheme:{mode};{declarations}}}{scoped_css}</style>',
        unsafe_allow_html=True,
    )
