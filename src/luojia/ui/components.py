"""可复用的 HTML 组件（卡片 / 徽标 / 空状态 / 指标）。"""

from __future__ import annotations

import html

import streamlit as st

from luojia.ui.course_icons import icon_markup


def page_header(title: str, subtitle: str = "") -> None:
    sub = f"<p>{html.escape(subtitle)}</p>" if subtitle else ""
    st.markdown(
        f"""<div class="lj-page-header">
              <h1>{html.escape(title)}</h1>
              {sub}
            </div>""",
        unsafe_allow_html=True,
    )


def breadcrumb(*parts: str) -> None:
    """面包屑：只读展示「我在哪」，不承担跳转（跳转交给返回按钮）。

    用 caption 而不是可点链接，是因为应用的路由状态在 ``session_state.page``，
    做成链接就得再维护一套 URL 参数；这里先保证「位置看得见」。
    """
    items = [str(p).strip() for p in parts if str(p or "").strip()]
    if not items:
        return
    st.caption(" › ".join(items))


def back_button(label: str, page: str, *, key: str, before=None) -> bool:
    """统一的「返回上一级」按钮。

    ``before`` 是返回前要做的清理（例如丢弃本页草稿指针），返回 ``True``
    表示已经完成跳转，调用方应立刻 ``return``，不要继续渲染本页。
    """
    if not st.button(label, key=key):
        return False
    if callable(before):
        before(st.session_state)
    st.session_state.page = page
    st.rerun()
    return True


def course_item(icon: str, name: str, description: str, meta: str = "") -> str:
    desc = html.escape(description) if description else "暂无简介"
    meta_html = f'<div class="ds">{html.escape(meta)}</div>' if meta else ""
    return (
        f'<div class="lj-course"><div class="ico">{icon_markup(icon)}</div>'
        f'<div style="min-width:0;flex:1;"><div class="nm">{html.escape(name)}</div>'
        f'<div class="ds">{desc}</div>{meta_html}</div></div>'
    )


def empty_state(icon: str, message: str) -> None:
    st.markdown(
        f'<div class="lj-empty"><div class="t">{icon_markup(icon)}</div>'
        f'<div class="m">{html.escape(message)}</div></div>',
        unsafe_allow_html=True,
    )


def note(text: str, kind: str = "") -> None:
    cls = f"lj-note {kind}".strip()
    st.markdown(f'<div class="{cls}">{text}</div>', unsafe_allow_html=True)


def badge(text: str, kind: str = "") -> str:
    cls = f"lj-badge {kind}".strip()
    return f'<span class="{cls}">{html.escape(text)}</span>'


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
