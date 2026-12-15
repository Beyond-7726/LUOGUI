"""把「这段正文是原生提取还是图片识别」带到检索结果里（Phase 5.2 G2.3）。

## 为什么需要这一层

G2.2 已经把逐页来源写进 ``documents.quality_json`` 的 ``ocr`` 段（零 DDL），
但那只在**资料质量体检**里用得上。检索侧完全不知道某条命中来自识别文本，
于是界面只能说「第 3 页」，用户无从判断这段字该不该信。

## 为什么不写进 Chroma metadata

写进去要重新索引全部资料，而且老索引没有这个字段，仍然得回库兜底。
现在这份实现是**纯派生**的：

    documents.quality_json.ocr.ocr_pages  ∩  chunk.page_no  →  ocr
    其余                                                     →  native

代价是每次检索多一条 ``SELECT id, quality_json FROM documents WHERE id IN (...)``
（命中的资料通常不超过 10 份）。收益是：已有索引不用重建，改完立刻生效。

## 一个必须说清的边界

``quality_json`` 里**没有** ``ocr`` 段的资料，是 G2.2 之前索引的。那时候
扫描件根本进不了索引（解析阶段就报错），所以有索引的文档一定是原生文本——
按 ``native`` 处理是事实，不是猜测。

## 为什么「质量偏低」单独标

同一个 OCR 页也可能识别得很干净。把「识别来的」和「识别得可能有问题」
分开标，用户才知道哪些引用值得对照原图核对。判据用 G2.2 已经算好的
逐片段 flags（``garbled`` / ``fragment``），不重新跑一遍体检。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

SOURCE_NATIVE = "native"
SOURCE_OCR = "ocr"

#: 界面上直接显示的来源名。不要在这里写「100% 准确」之类的措辞——
#: 识别文本永远可能有错字。
LABELS = {
    SOURCE_NATIVE: "原生文本",
    SOURCE_OCR: "OCR 识别",
}

#: 这些 flags 说明这段文字本身就不好用，来自 OCR 时要额外提示。
LOW_QUALITY_FLAGS = frozenset({"garbled", "fragment"})

LABEL_OCR_LOW = "OCR 识别（质量偏低）"
LABEL_UNKNOWN = ""


@dataclass(slots=True)
class DocumentSource:
    """一份资料的来源事实（从 ``quality_json`` 派生）。"""

    document_id: int
    #: 正文来自识别的页码
    ocr_pages: set[int] = field(default_factory=set)
    #: 质量偏低的片段序号（``chunk_index``）
    low_chunks: set[int] = field(default_factory=set)
    #: 这份资料索引时有没有跑过识别（决定「要不要提示 OCR 可能有错字」）
    attempted: bool = False

    def source_of(self, page_no: int | None, chunk_index: int | None) -> str:
        if page_no is not None and int(page_no) in self.ocr_pages:
            return SOURCE_OCR
        return SOURCE_NATIVE

    def label_of(self, page_no: int | None, chunk_index: int | None) -> str:
        if self.source_of(page_no, chunk_index) != SOURCE_OCR:
            return LABELS[SOURCE_NATIVE]
        if chunk_index is not None and int(chunk_index) in self.low_chunks:
            return LABEL_OCR_LOW
        return LABELS[SOURCE_OCR]


def _parse(payload: str) -> dict[str, Any]:
    try:
        data = json.loads(payload or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def build(rows: Iterable[Any]) -> dict[int, DocumentSource]:
    """``rows`` 需要 ``id`` 与 ``quality_json`` 两个字段（sqlite3.Row 即可）。"""
    out: dict[int, DocumentSource] = {}
    for row in rows:
        try:
            document_id = int(row["id"])
            payload = _parse(row["quality_json"])
        except (KeyError, TypeError, ValueError):
            continue
        section = payload.get("ocr") or {}
        if not isinstance(section, dict):
            section = {}
        pages = {
            int(p) for p in (section.get("ocr_pages") or []) if str(p).lstrip("-").isdigit()
        }
        low: set[int] = set()
        for chunk in payload.get("chunks") or []:
            if not isinstance(chunk, dict):
                continue
            flags = set(chunk.get("flags") or [])
            if flags & LOW_QUALITY_FLAGS:
                try:
                    low.add(int(chunk.get("chunk_index")))
                except (TypeError, ValueError):
                    continue
        out[document_id] = DocumentSource(
            document_id=document_id,
            ocr_pages=pages,
            low_chunks=low,
            attempted=bool(section.get("attempted")),
        )
    return out


def load(db: Any, document_ids: Iterable[int]) -> dict[int, DocumentSource]:
    """按需批量取来源事实。空集合不发 SQL。"""
    ids = sorted({int(i) for i in document_ids if str(i).isdigit() or isinstance(i, int)})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    try:
        rows = db.query(
            f"SELECT id, quality_json FROM documents WHERE id IN ({marks})", tuple(ids)
        )
    except Exception:  # noqa: BLE001 - 来源标注是增强项，读不到就按原生处理
        return {}
    return build(rows)


def annotate(db: Any, chunks: Iterable[Any]) -> int:
    """给一批候选片段打上 ``source`` / ``source_label``，返回其中 OCR 条数。

    直接改对象字段（``RetrievedChunk`` 是 dataclass，不是冻结的），
    调用方拿到的是同一批对象，不需要再复制一遍。
    """
    items = list(chunks)
    if not items:
        return 0
    mapping = load(db, {getattr(c, "document_id", 0) for c in items})
    ocr_count = 0
    for chunk in items:
        info = mapping.get(int(getattr(chunk, "document_id", 0) or 0))
        if info is None:
            # 文档查不到（被删了 / 没有 quality_json）：不臆测来源
            chunk.source = LABEL_UNKNOWN
            chunk.source_label = LABEL_UNKNOWN
            continue
        source = info.source_of(getattr(chunk, "page_no", None), getattr(chunk, "chunk_index", None))
        chunk.source = source
        chunk.source_label = info.label_of(
            getattr(chunk, "page_no", None), getattr(chunk, "chunk_index", None)
        )
        if source == SOURCE_OCR:
            ocr_count += 1
    return ocr_count
