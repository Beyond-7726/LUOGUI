"""把布局导成 SVG 字符串。

前端组件自己画（缩放拖动需要 DOM 事件），这一份是给**导出与预览**用的，
同时充当「渲染契约」的尺子：导出的 SVG 里每个节点的每一行都得出现，
不允许出现省略号——出现就说明布局那一步把内容截掉了。

纯字符串拼接，标签内容一律转义：节点标题来自资料原文，属于不可信输入。
"""

from __future__ import annotations

from html import escape
from typing import Any

from luojia.domains.discovery.layout import Layout

_FILL = {
    "topic": "#dcece4",
    "relation": "#e4ecf0",
    "concept": "#e6eddf",
    "source": "#f0e7d9",
}

_STROKE = "#728b97"
_EDGE = "#8198a2"
_INK = "#25333a"
_FONT = 13
_LINE_HEIGHT = 19
_PAD_X = 12
_PAD_TOP = 21


def to_svg(layout: Layout, *, title: str = "知识图谱", padding: float = 24.0) -> str:
    """导出整张图的 SVG。尺寸取布局包围盒 + 留白。"""
    width = max(layout.width + padding * 2, 120.0)
    height = max(layout.height + padding * 2, 120.0)
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.0f}" height="{height:.0f}" '
        f'viewBox="0 0 {width:.0f} {height:.0f}" role="img" aria-label="{escape(title)}">',
        f'<g transform="translate({padding:.1f},{padding:.1f})">',
    ]
    for edge in layout.edges:
        mid = (edge.x1 + edge.x2) / 2
        parts.append(
            f'<path d="M {edge.x1:.1f} {edge.y1:.1f} C {mid:.1f} {edge.y1:.1f}, '
            f'{mid:.1f} {edge.y2:.1f}, {edge.x2:.1f} {edge.y2:.1f}" '
            f'fill="none" stroke="{_EDGE}" stroke-width="1.4"/>'
        )
    for node in layout.nodes:
        parts.append(
            f'<g><rect x="{node.x:.1f}" y="{node.y:.1f}" width="{node.w:.1f}" '
            f'height="{node.h:.1f}" rx="8" fill="{_FILL.get(node.kind, "#e4ecf0")}" '
            f'stroke="{_STROKE}"/>'
        )
        for index, line in enumerate(node.lines or (node.label,)):
            parts.append(
                f'<text x="{node.x + _PAD_X:.1f}" y="{node.y + _PAD_TOP + index * _LINE_HEIGHT:.1f}" '
                f'font-size="{_FONT}" fill="{_INK}" font-family="system-ui">{escape(line)}</text>'
            )
        parts.append("</g>")
    parts.append("</g></svg>")
    return "".join(parts)


def svg_texts(markup: str) -> list[str]:
    """取出 SVG 里的全部文本节点（测试与自检用）。"""
    out: list[str] = []
    cursor = 0
    while True:
        start = markup.find("<text", cursor)
        if start < 0:
            break
        open_end = markup.find(">", start)
        close = markup.find("</text>", open_end)
        if open_end < 0 or close < 0:
            break
        out.append(_unescape(markup[open_end + 1 : close]))
        cursor = close + len("</text>")
    return out


def _unescape(text: str) -> str:
    return (
        text.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&#x27;", "'")
        .replace("&amp;", "&")
    )


def summary(layout: Layout) -> dict[str, Any]:
    """给界面与日志用的一句话摘要。"""
    return {
        "nodes": len(layout.nodes),
        "edges": len(layout.edges),
        "width": round(layout.width, 1),
        "height": round(layout.height, 1),
        "overlaps": layout.overlaps(),
        "truncated": layout.truncated(),
    }


__all__ = ["summary", "svg_texts", "to_svg"]
