"""知识库插画图标（纸质风）与图标库选择器。

为什么用一张图集而不是 12 个文件
--------------------------------
12 个小 PNG 会让每次渲染多发 12 个请求，也让 PyInstaller 的资源清单变长。
这里用一张 4 列 × 3 行的图集（``assets/course-icons-paper.png``，1448×1086，
每格 362×362），靠 ``background-position`` 切格：

* ``background-size: 400% 300%`` —— 图片放大到容器的 4 倍宽、3 倍高；
* 第 i 列（0 起）用 ``i/(4-1)*100%``，第 r 行用 ``r/(3-1)*100%``。

百分比定位的语义是"图片的 P% 点对齐容器的 P% 点"，所以上面的公式正好把
第 (r, c) 格铺满容器。**``ICON_LABELS`` 的顺序就是图集格序，不要随意重排**，
重排会让所有已有知识库的图标一起错位。

与旧数据的关系
--------------
4.2.x 之前 ``courses.icon`` 存的是 emoji（📘 之类）。本阶段不改这些记录：
``icon_markup`` 遇到非 ``paper:`` 的值就原样当文字渲染（``.lj-legacy-icon``），
选择器也会把它作为额外一项列出来，保证"已有知识库的图标选择会保留"。
只有新建时默认用 ``paper:folder``。
"""

from __future__ import annotations

import base64
import sys
from functools import lru_cache
from html import escape
from pathlib import Path

import streamlit as st

from luojia.repositories import COURSE_ICONS

# 顺序 = 图集格序（4 列 × 3 行，从左到右、从上到下）
ICON_LABELS: dict[str, str] = {
    "folder": "文件夹", "archive": "资料盒", "notes": "笔记", "code": "代码",
    "chart": "图表", "language": "语言", "science": "实验", "world": "世界",
    "camera": "摄影", "writing": "写作", "music": "音乐", "bookmark": "收藏",
}
ICON_PREFIX = "paper:"
DEFAULT_ICON = ICON_PREFIX + "folder"
GRID_COLS = 4
GRID_ROWS = 3


@lru_cache(maxsize=1)
def atlas_uri() -> str:
    """图集的 data URI（打包后从 ``sys._MEIPASS`` 找）。"""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
    content = (root / "assets" / "course-icons-paper.png").read_bytes()
    return "data:image/png;base64," + base64.b64encode(content).decode("ascii")


def icon_name(value: str) -> str | None:
    """取出插画名；不是插画图标（旧 emoji）返回 None。"""
    if not value or not value.startswith(ICON_PREFIX):
        return None
    name = value[len(ICON_PREFIX):]
    return name if name in ICON_LABELS else None


def icon_position(name: str) -> tuple[float, float]:
    """返回该图标在图集里的 (x%, y%) 背景定位。"""
    index = list(ICON_LABELS).index(name)
    col, row = index % GRID_COLS, index // GRID_COLS
    x = col / (GRID_COLS - 1) * 100
    y = row / (GRID_ROWS - 1) * 100
    return round(x, 6), round(y, 6)


def icon_markup(value: str, size: str = "") -> str:
    """把一个 ``courses.icon`` 值渲染成 HTML 片段。

    ``size`` 取 ``sm`` / ``md`` / ``lg``，对应 CSS 里的尺寸变体；
    留空用默认尺寸。
    """
    name = icon_name(value)
    if name is None:
        # 旧 emoji：原样显示，不假装它是插画
        legacy_cls = "lj-legacy-icon" + (f" {size}" if size else "")
        return f'<span class="{legacy_cls}">{escape(value or "📘")}</span>'
    x, y = icon_position(name)
    cls = "lj-paper-icon" + (f" {size}" if size else "")
    return (
        f'<span class="{cls}" role="img" aria-label="{escape(ICON_LABELS[name])}" '
        f'style="background-position:{x}% {y}%;"></span>'
    )


def picker_key(context: str) -> str:
    """统一的控件 key 前缀。

    CSS 靠 ``[class*="st-key-icon_"]`` 定位这个单选组——Streamlit 会为带 key
    的控件加 ``st-key-<key>`` 类。**所有图标选择器都必须用 ``icon_`` 开头**，
    否则样式不会生效（全靠这个约定把"图标库"和设置页那个普通主题单选区分开）。
    """
    return f"icon_{context}"


def icon_picker(context: str, current: str = DEFAULT_ICON) -> str:
    """可点选的图标库：返回选中的 ``courses.icon`` 值。

    为什么用 ``st.radio`` 而不是一堆按钮
    ------------------------------------
    选择器长在 ``st.form`` 里（新建/编辑都走表单，避免每敲一个字就 rerun）。
    表单内只有 ``form_submit_button`` 会触发提交，普通按钮点不动；单选组是
    表单内唯一能"点一下就选中"、又在提交时统一取值的控件。

    怎么做到"看到的是图案，不是文字"
    --------------------------------
    radio 的选项文字由 ``format_func`` 给出（中文名），图案由主题 CSS 用
    ``::before`` + ``background-position`` 按第 n 项贴上去。代价是样式依赖
    DOM 结构，所以 ``theme.py`` 里的选择器写得比较宽；即使哪天 Streamlit
    改了结构、图标没贴上，控件本身仍然能用（退化成带文字的单选列表）。
    """
    options = [ICON_PREFIX + name for name in ICON_LABELS]
    # 旧 emoji 图标作为额外选项保留，保证编辑时不丢原选择
    if current and current not in options:
        options.append(current)
    index = options.index(current) if current in options else 0

    return st.radio(
        "图标",
        options,
        index=index,
        key=picker_key(context),
        format_func=_option_label,
        label_visibility="collapsed",
        horizontal=False,
    )


def _option_label(value: str) -> str:
    name = icon_name(value)
    if name is not None:
        return ICON_LABELS[name]
    return f"原有图标 {value}" if value else "未设置"


def legacy_options(current: str) -> list[str]:
    """给测试和调用方用的辅助：本选择器会出现的旧图标项。"""
    return [current] if current and icon_name(current) is None else []


def all_icon_values() -> list[str]:
    """全部内置插画值（按图集顺序）。"""
    return [ICON_PREFIX + name for name in ICON_LABELS]


def is_known_icon(value: str) -> bool:
    return icon_name(value) is not None or value in COURSE_ICONS
