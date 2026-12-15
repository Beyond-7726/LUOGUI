"""递归文本切分（Recursive Character Splitting）。

为什么不用语义切分
------------------
语义切分需要额外的模型与算力，且对中文课程资料（大量公式、编号、列表）
效果不稳定。递归字符切分的好处是**可预测、可配置、无额外依赖**：
先按段落，再按换行，再按句子标点，最后按字符硬切。

中文切分的两个坑
----------------
1. ``str.split(" ")`` 对中文无效 —— 通篇没有空格，必须按标点切。
2. 英文标点后必须跟空格才算句界，否则 ``e.g.``、``3.14`` 会被切碎。

因此分隔符表和"句末标点+可选的空白"判断都做了中文适配。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from luojia.config import CHUNK_OVERLAP, CHUNK_SIZE, MIN_CHUNK_CHARS
from luojia.parsing import ParsedDocument, ParsedSection

# 递归分隔符：从"最自然的边界"到"最粗暴的切法"。
# \n\n 段落 → \n 行 → 中文句号/问号/叹号 → 分号 → 英文句点 → 逗号 → 空格 → 字符
_SEPARATORS = [
    "\n\n",
    "\n",
    "。",
    "！",
    "？",
    "；",
    "…",
    ". ",
    "! ",
    "? ",
    "; ",
    "，",
    ", ",
    " ",
    "",
]

# 句末标点（含后引号/括号收尾）
_SENTENCE_END = re.compile(r"(?<=[。！？!?；;…])|(?<=\.\s)|(?<=\n)")


@dataclass(slots=True)
class TextChunk:
    """切分后的一个片段。"""

    content: str
    chunk_index: int
    page_no: int | None = None
    section: str = ""
    locator: str = ""

    @property
    def char_count(self) -> int:
        return len(self.content)


def _split_keep_separator(text: str, separator: str) -> list[str]:
    """按分隔符切分，但把分隔符保留在前一段末尾（保持句子完整）。"""
    if not separator:
        return list(text)
    parts = text.split(separator)
    result: list[str] = []
    for i, part in enumerate(parts):
        if i < len(parts) - 1:
            result.append(part + separator)
        elif part:
            result.append(part)
    return [p for p in result if p]


def _recursive_split(text: str, separators: list[str], chunk_size: int) -> list[str]:
    """核心递归：找到第一个能切出多段的分隔符，再对超长段递归。"""
    if len(text) <= chunk_size:
        return [text] if text else []

    if not separators:
        # 兜底：按字符硬切，保证不超长
        return [text[i : i + chunk_size] for i in range(0, len(text), chunk_size)]

    separator, rest = separators[0], separators[1:]
    pieces = _split_keep_separator(text, separator)

    if len(pieces) <= 1:
        # 该分隔符切不动，换下一个
        return _recursive_split(text, rest, chunk_size)

    chunks: list[str] = []
    buffer = ""
    for piece in pieces:
        if len(piece) > chunk_size:
            # 这一段自己就超长，先冲掉缓冲，再单独递归
            if buffer:
                chunks.append(buffer)
                buffer = ""
            chunks.extend(_recursive_split(piece, rest, chunk_size))
        elif len(buffer) + len(piece) <= chunk_size:
            buffer += piece
        else:
            if buffer:
                chunks.append(buffer)
            buffer = piece
    if buffer:
        chunks.append(buffer)

    return [c for c in chunks if c.strip()]


def _apply_overlap(chunks: list[str], overlap: int) -> list[str]:
    """给每个块加上上一块尾部的内容，保证跨块语义连续。

    只在**同一节内部**做重叠（由调用方按节调用），避免把不同页的内容混在一起。
    """
    if overlap <= 0 or len(chunks) <= 1:
        return chunks

    result = [chunks[0]]
    for i in range(1, len(chunks)):
        prev = chunks[i - 1]
        prev_tail = prev[-overlap:]
        # 尽量从句子边界开始，避免半个词。
        # 注意要在 prev_tail[:-1] 上找：如果尾部正好是句号，
        # 直接 rfind 会定位到最后一个字符，导致「回退后什么都不剩」。
        search_area = prev_tail[:-1] if len(prev_tail) > 1 else prev_tail
        cut = max(
            search_area.rfind("。"),
            search_area.rfind("\n"),
            search_area.rfind("；"),
            search_area.rfind("！"),
            search_area.rfind("？"),
            search_area.rfind(". "),
        )
        if cut > 0:
            prev_tail = prev_tail[cut + 1 :]
        prev_tail = prev_tail.strip()
        merged = f"{prev_tail}\n{chunks[i]}" if prev_tail else chunks[i]
        result.append(merged)
    return result


def _merge_short_chunks(chunks: list[str], min_chars: int) -> list[str]:
    """过短的块（如单独一行标题）并入相邻块，避免出现无信息量的向量。"""
    if not chunks:
        return []
    merged: list[str] = []
    for chunk in chunks:
        if merged and len(chunk.strip()) < min_chars:
            merged[-1] = f"{merged[-1]}\n{chunk}".strip()
        else:
            merged.append(chunk)

    # 首块过短时并入下一块（例如开头只有一行标题）
    if len(merged) > 1 and len(merged[0].strip()) < min_chars:
        head = merged.pop(0)
        merged[0] = f"{head}\n{merged[0]}".strip()

    # 末块过短时回并到前一块
    if len(merged) > 1 and len(merged[-1].strip()) < min_chars:
        tail = merged.pop()
        merged[-1] = f"{merged[-1]}\n{tail}".strip()
    return merged


def chunk_section(
    section: ParsedSection,
    *,
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    min_chars: int = MIN_CHUNK_CHARS,
) -> list[str]:
    """切分单个解析节。"""
    text = section.text.strip()
    if not text:
        return []
    pieces = _recursive_split(text, _SEPARATORS, chunk_size)
    pieces = [p.strip() for p in pieces if p.strip()]
    pieces = _merge_short_chunks(pieces, min_chars)
    return _apply_overlap(pieces, overlap)


def chunk_document(
    parsed: ParsedDocument,
    *,
    chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    min_chars: int = MIN_CHUNK_CHARS,
) -> list[TextChunk]:
    """把整篇文档切成带元数据的片段列表。

    元数据规则：
    * ``page_no``：继承所在节的页码（PDF 页 / PPT 幻灯片序号）
    * ``section``：继承所在节的标题
    * ``locator``：节内多块时追加「片段 i/n」，方便回答时精确指位
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    if overlap >= chunk_size:
        raise ValueError("chunk_overlap 必须小于 chunk_size")

    chunks: list[TextChunk] = []
    index = 0
    for section in parsed.sections:
        pieces = chunk_section(
            section, chunk_size=chunk_size, overlap=overlap, min_chars=min_chars
        )
        total = len(pieces)
        for i, piece in enumerate(pieces, start=1):
            locator = section.locator
            if total > 1:
                locator = f"{locator} · 第 {i}/{total} 段" if locator else f"第 {i}/{total} 段"
            chunks.append(
                TextChunk(
                    content=piece,
                    chunk_index=index,
                    page_no=section.page_no,
                    section=section.section,
                    locator=locator,
                )
            )
            index += 1

    return chunks
