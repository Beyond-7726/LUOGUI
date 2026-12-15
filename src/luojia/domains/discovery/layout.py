"""图谱布局：纯几何，无 IO、无数据库、无第三方依赖。

为什么布局要在 Python 里算，而不是像原来那样在 JS 里算（见 ``pages/knowledge_map.py``）：

1. **可测**。任务书 G3 的验收标准是「≥100 节点时无文字遮挡」。
   布局在 JS 里时这句话只能靠截图说，截图既不能进回归，也不能证明 100 个节点。
   放到 Python 里，「无遮挡」就变成一条可断言的几何命题：
   任意两个节点的矩形不相交（``Layout.overlaps()``）。
2. **不截断**。原实现把超过 28 字的标题截成「…」，等于把内容丢了。
   这里按字符实际宽度折行，折完把行拼回去必须**逐字等于原文**——
   这一点同样可以断言（``PlacedNode.lines``）。
3. **JS 只负责渲染**。缩放 / 拖动 / 居中 / 全图适配都属于视口变换，
   由前端按 ``Layout.width/height`` 做，不需要重算节点位置。

坐标系：左上角原点，x 向右、y 向下，单位是 SVG 用户单位（= px）。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

#: 字号（与前端渲染保持一致，改这里必须同步 JS 的 font-size）
FONT_SIZE = 13.0
#: 行高倍数
LINE_HEIGHT = 1.45
#: 盒内上下留白、左右留白
PAD_X = 12.0
PAD_Y = 9.0
#: 同一列相邻节点的最小间距
GAP_Y = 14.0
#: 相邻两列的间距
GAP_X = 64.0

#: 每一层的宽度范围 (min_width, max_width)。列内所有节点取同一宽度，
#: 这样同一层的盒子左右对齐，视觉上不会参差。
LEVEL_WIDTH: dict[int, tuple[float, float]] = {
    0: (180.0, 260.0),   # 主题 / 中心
    1: (240.0, 320.0),   # 关系
    2: (150.0, 220.0),   # 概念
    3: (200.0, 280.0),   # 资料
}

#: 全角字符宽度系数（em）。CJK、全角标点按 1 个字号宽算。
_WIDE = 1.0
#: 半角字符宽度系数。system-ui 下这个近似值足够排布用。
_NARROW = 0.55


@dataclass(frozen=True, slots=True)
class Node:
    """待布局的一个节点。``ref`` 是可回溯信息（资料/页/段落），可为空。"""

    node_id: str
    label: str
    kind: str
    level: int
    ref: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Edge:
    parent: str
    child: str


@dataclass(frozen=True, slots=True)
class PlacedNode:
    node_id: str
    label: str
    kind: str
    level: int
    x: float
    y: float
    w: float
    h: float
    lines: tuple[str, ...] = ()
    ref: Mapping[str, Any] | None = None

    @property
    def right(self) -> float:
        return self.x + self.w

    @property
    def bottom(self) -> float:
        return self.y + self.h

    @property
    def center_y(self) -> float:
        return self.y + self.h / 2

    def intersects(self, other: "PlacedNode", *, tol: float = 0.0) -> bool:
        """两个盒子是否相交。``tol`` 允许留一点余量（默认严格不相交）。"""
        return not (
            self.right + tol <= other.x
            or other.right + tol <= self.x
            or self.bottom + tol <= other.y
            or other.bottom + tol <= self.y
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "label": self.label,
            "kind": self.kind,
            "level": self.level,
            "x": round(self.x, 2),
            "y": round(self.y, 2),
            "w": round(self.w, 2),
            "h": round(self.h, 2),
            "lines": list(self.lines),
            "ref": dict(self.ref) if self.ref else None,
        }


@dataclass(frozen=True, slots=True)
class PlacedEdge:
    parent: str
    child: str
    x1: float
    y1: float
    x2: float
    y2: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent": self.parent,
            "child": self.child,
            "x1": round(self.x1, 2),
            "y1": round(self.y1, 2),
            "x2": round(self.x2, 2),
            "y2": round(self.y2, 2),
        }


@dataclass(frozen=True, slots=True)
class Layout:
    width: float
    height: float
    nodes: tuple[PlacedNode, ...] = ()
    edges: tuple[PlacedEdge, ...] = ()

    def by_id(self, node_id: str) -> PlacedNode | None:
        return next((n for n in self.nodes if n.node_id == node_id), None)

    def overlaps(self) -> list[tuple[str, str]]:
        """所有相交的节点对。空表 = 没有任何文字遮挡。"""
        hits: list[tuple[str, str]] = []
        items = list(self.nodes)
        for i, left in enumerate(items):
            for right in items[i + 1:]:
                if left.intersects(right):
                    hits.append((left.node_id, right.node_id))
        return hits

    def truncated(self) -> list[str]:
        """有内容丢失的节点 id。空表 = 一个字都没丢。

        只比较非空白字符：折行时会**吃掉断点处的一个空格**（行尾空格不可见，
        留着反而会在行末顶出一截空白），这不算丢内容。
        """
        bad: list[str] = []
        for node in self.nodes:
            if _squash(node.lines) != _squash(node.label):
                bad.append(node.node_id)
        return bad

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": round(self.width, 2),
            "height": round(self.height, 2),
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
        }


# --------------------------------------------------------------------- 度量


def char_width(ch: str, *, font_size: float = FONT_SIZE) -> float:
    """单个字符的近似宽度。全角按 1em，半角按 0.55em。"""
    if ch == "\t":
        return 4 * _NARROW * font_size
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return _WIDE * font_size
    return _NARROW * font_size


def text_width(text: str, *, font_size: float = FONT_SIZE) -> float:
    return sum(char_width(ch, font_size=font_size) for ch in text)


def wrap(text: str, width: float, *, font_size: float = FONT_SIZE) -> tuple[str, ...]:
    """按像素宽度折行。

    规则刻意简单也刻意保守：**优先在空格处断**，CJK 逐字可断，
    连续半角词（英文/数字/路径）不断开除非单个词就超宽。
    折出来的行拼回去必须等于原文（只把换行处当作连接点，不增删字符）。
    """
    usable = max(width - 2 * PAD_X, font_size)
    lines: list[str] = []
    for paragraph in _normalize(text).split("\n"):
        if not paragraph:
            lines.append("")
            continue
        buffer = ""
        buffer_w = 0.0
        for ch in paragraph:
            cw = char_width(ch, font_size=font_size)
            if buffer and buffer_w + cw > usable:
                cut = _break_point(buffer)
                head, tail = buffer[:cut].rstrip(), buffer[cut:].lstrip()
                lines.append(head)
                buffer, buffer_w = tail, text_width(tail, font_size=font_size)
            buffer += ch
            buffer_w += cw
        lines.append(buffer)
    return tuple(lines) or ("",)


def _break_point(buffer: str) -> int:
    """在当前行里找最靠后的可断点；找不到就硬断在末尾。"""
    for index in range(len(buffer) - 1, 0, -1):
        if buffer[index] in " \t":
            return index
        # CJK 逐字可断：前一个字符是全角就直接断
        if unicodedata.east_asian_width(buffer[index - 1]) in ("W", "F"):
            return index
    return len(buffer)


def _normalize(text: str) -> str:
    return " ".join(str(text).split())


def _squash(text: str | Sequence[str]) -> str:
    """去掉全部空白，用于「一个非空白字符都没丢」的自检。"""
    raw = text if isinstance(text, str) else "".join(text)
    return "".join(raw.split())


# --------------------------------------------------------------------- 布局


def layout_graph(
    nodes: Iterable[Node],
    edges: Iterable[Edge] = (),
) -> Layout:
    """分层 + 逐列堆叠。

    不重叠是**构造保证**，不是事后修补：

    - 每一层占一条竖带，列与列之间 x 区间不相交（列内统一宽度）；
    - 列内按目标 y 排序后，逐个向下推，保证 ``next.y >= prev.bottom + GAP_Y``。

    因此「100 个节点无遮挡」不依赖运气，也不依赖渲染时的字体度量。

    画布尺寸**如实返回**全图包围盒，不做裁剪：裁剪会让「全图适配」算错比例。
    前端按 ``width/height`` 缩放到视口即可。
    """
    items = [n for n in nodes if _normalize(n.label)]
    if not items:
        return Layout(width=0.0, height=0.0)

    order = _stable_order(items, list(edges))
    levels: dict[int, list[Node]] = {}
    for node in order:
        levels.setdefault(int(node.level), []).append(node)

    # ---- 1. 每层定宽：取该层最长一行所需宽度，夹在区间内 ----------------
    widths: dict[int, float] = {}
    for level, group in levels.items():
        low, high = LEVEL_WIDTH.get(level, LEVEL_WIDTH[3])
        need = max(text_width(n.label, font_size=FONT_SIZE) for n in group) + 2 * PAD_X
        widths[level] = max(low, min(high, need))

    # ---- 2. 每层起始 x ---------------------------------------------------
    xs: dict[int, float] = {}
    cursor = 0.0
    for level in sorted(levels):
        xs[level] = cursor
        cursor += widths[level] + GAP_X

    # ---- 3. 逐列排 y：先按父节点重心定目标位置，再向下推保证不压 ----------
    placed: dict[str, PlacedNode] = {}
    parents = _parent_map(list(edges))
    for level in sorted(levels):
        group = levels[level]
        width = widths[level]
        y = 0.0
        for node in group:
            lines = wrap(node.label, width)
            height = len(lines) * FONT_SIZE * LINE_HEIGHT + 2 * PAD_Y
            anchor = _anchor_y(node, parents, placed, height)
            top = max(anchor, y)
            box = PlacedNode(
                node_id=node.node_id,
                label=node.label,
                kind=node.kind,
                level=level,
                x=xs[level],
                y=top,
                w=width,
                h=height,
                lines=lines,
                ref=node.ref,
            )
            placed[node.node_id] = box
            y = box.bottom + GAP_Y

    # ---- 4. 整图垂直居中：画布高度按最高的一列算，短列整体下移居中 --------
    height = max(box.bottom for box in placed.values())
    for level in sorted(levels):
        group = [placed[n.node_id] for n in levels[level]]
        if not group:
            continue
        span = max(b.bottom for b in group) - min(b.y for b in group)
        shift = max(0.0, (height - span) / 2 - min(b.y for b in group))
        if shift:
            for box in group:
                placed[box.node_id] = _moved(box, dy=shift)

    # ---- 5. 连线：父右缘中点 → 子左缘中点 --------------------------------
    placed_edges: list[PlacedEdge] = []
    for edge in edges:
        parent = placed.get(edge.parent)
        child = placed.get(edge.child)
        if parent is None or child is None:
            continue
        placed_edges.append(
            PlacedEdge(
                parent=parent.node_id,
                child=child.node_id,
                x1=parent.right,
                y1=parent.center_y,
                x2=child.x,
                y2=child.center_y,
            )
        )

    total_width = max((box.right for box in placed.values()), default=0.0)
    return Layout(
        width=total_width,
        height=height,
        nodes=tuple(placed[n.node_id] for n in order if n.node_id in placed),
        edges=tuple(placed_edges),
    )


def _moved(box: PlacedNode, *, dy: float) -> PlacedNode:
    return PlacedNode(
        node_id=box.node_id,
        label=box.label,
        kind=box.kind,
        level=box.level,
        x=box.x,
        y=box.y + dy,
        w=box.w,
        h=box.h,
        lines=box.lines,
        ref=box.ref,
    )


def _anchor_y(
    node: Node,
    parents: Mapping[str, list[str]],
    placed: Mapping[str, PlacedNode],
    height: float,
) -> float:
    """希望放在哪里：父节点中心的重心；没有父节点就放最上面。"""
    ups = [placed[p] for p in parents.get(node.node_id, []) if p in placed]
    if not ups:
        return 0.0
    return sum(box.center_y for box in ups) / len(ups) - height / 2


def _parent_map(edges: list[Edge]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for edge in edges:
        out.setdefault(edge.child, []).append(edge.parent)
    return out


def _stable_order(nodes: list[Node], edges: list[Edge]) -> list[Node]:
    """同层内按「父节点出现顺序」排，保证同一分支的子节点挨在一起。"""
    seen: dict[str, int] = {}
    for index, node in enumerate(nodes):
        seen.setdefault(node.node_id, index)
    parents = _parent_map(edges)
    return sorted(
        nodes,
        key=lambda n: (
            int(n.level),
            min((seen.get(p, 10**6) for p in parents.get(n.node_id, [])), default=10**6),
            seen.get(n.node_id, 0),
        ),
    )


__all__ = [
    "Edge",
    "FONT_SIZE",
    "GAP_X",
    "GAP_Y",
    "LEVEL_WIDTH",
    "Layout",
    "Node",
    "PAD_X",
    "PAD_Y",
    "PlacedEdge",
    "PlacedNode",
    "char_width",
    "layout_graph",
    "text_width",
    "wrap",
]
