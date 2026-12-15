"""逐页质量：把「哪几页没进来」说清楚。

## 为什么不建新表

``chunks`` 表已经有 ``page_no``（``db.py:71``），``documents`` 有 ``page_count``，
``parsing.ParsedDocument`` 有逐页提取失败的页码。逐页结论完全可以从这三处
**派生**出来，不需要新表、不需要迁移。

落表会带来一个更麻烦的问题：表里的页码与切分结果需要双写，一旦某次索引
重跑而表没更新，用户看到的逐页报告就和实际能检索的内容不一致。派生没有
这个可能——它永远描述「现在库里到底有什么」。

派生结果随整份质量报告一起写进 ``documents.quality_json`` 的 ``pages`` 段
（``TEXT`` 列，零 DDL），重新索引时自然被覆盖。

## 四种页面状态

| 状态 | 含义 | 用户该做什么 |
|---|---|---|
| ``good`` | 有文本，无碎片/乱码迹象 | 什么都不用做 |
| ``fair`` / ``poor`` | 有文本但质量差 | 对照原文核对 |
| ``empty`` | 该页没有任何片段 | 扫描页 → 需要 OCR；或该页本来就是空白页 |

``empty`` 里再区分三件事：**提取失败**（程序出错）、**识别失败**
（OCR 试过但没拿到字）、**无文本层**（扫描/图片页，且没有识别）。
混在一起说会把「程序有 bug」「识别引擎不行」「你的 PDF 是扫描件」
讲成同一句话，用户没法处置。

Phase 5.2 G2.2 起，有内容的页还要标**来源**：``native``（原生文本层）
或 ``ocr``（图片识别）。来源取自索引时写进 ``quality_json`` 的 ``ocr`` 段，
不从文本本身猜——识别出来的字和原生字长得一模一样。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable

from luojia.quality import has_garbled, is_formula_fragment, measure

LEVEL_GOOD = "good"
LEVEL_FAIR = "fair"
LEVEL_POOR = "poor"
LEVEL_EMPTY = "empty"

#: 页面正文来源。与 ``ocr_pipeline`` 的常量同义，但这里不 import 那个模块：
#: 逐页报告只需要几个字符串，不该为了标签把识别流水线拖进界面进程。
SOURCE_NATIVE = "native"
SOURCE_OCR = "ocr"
SOURCE_OCR_FAILED = "ocr_failed"

SOURCE_LABEL = {
    SOURCE_NATIVE: "原生文本",
    SOURCE_OCR: "OCR 识别",
    SOURCE_OCR_FAILED: "识别失败",
}

LEVEL_LABEL = {
    LEVEL_GOOD: "可用",
    LEVEL_FAIR: "有瑕疵",
    LEVEL_POOR: "质量较差",
    LEVEL_EMPTY: "无文本",
}

#: 与 ``quality.TOO_SHORT_CHARS`` 同口径：一页短于这个字数算信息量偏低
SHORT_PAGE_CHARS = 80


@dataclass(frozen=True, slots=True)
class PageReport:
    """一页的体检结论。``page_no=0`` 表示这份文档没有页码信息。"""

    page_no: int
    chars: int
    chunks: int
    score: int
    level: str
    flags: tuple[str, ...] = ()
    note: str = ""
    #: 这页正文的来源：``native`` / ``ocr`` / ``ocr_failed`` / ``""``（没有内容）
    source: str = ""

    @property
    def label(self) -> str:
        return LEVEL_LABEL.get(self.level, self.level)

    @property
    def source_label(self) -> str:
        return SOURCE_LABEL.get(self.source, "")

    @property
    def locator(self) -> str:
        return "未分页" if self.page_no == 0 else f"第 {self.page_no} 页"

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_no": self.page_no,
            "locator": self.locator,
            "chars": self.chars,
            "chunks": self.chunks,
            "score": self.score,
            "level": self.level,
            "label": self.label,
            "flags": list(self.flags),
            "note": self.note,
            "source": self.source,
            "source_label": self.source_label,
        }


def _score_page(text: str) -> tuple[int, tuple[str, ...]]:
    """给一页打分。阈值与 ``quality.py`` 一致，只是粒度从片段换成整页。"""
    score = 100
    flags: list[str] = []
    if is_formula_fragment(text):
        flags.append("fragment")
        score -= 30
    if has_garbled(text):
        flags.append("garbled")
        score -= 40
    if len(text.strip()) < SHORT_PAGE_CHARS:
        flags.append("short")
        score -= 10
    return max(0, score), tuple(flags)


def _level_of(score: int) -> str:
    if score >= 85:
        return LEVEL_GOOD
    if score >= 60:
        return LEVEL_FAIR
    return LEVEL_POOR


def page_reports(
    chunks: Iterable[Any],
    *,
    page_count: int = 0,
    failed_pages: Iterable[int] = (),
    ocr_available: bool = False,
    ocr: dict[str, Any] | None = None,
) -> list[PageReport]:
    """按页聚合片段，给出逐页结论。

    * ``chunks``：任何带 ``page_no`` / ``content`` 属性的对象（``repositories.Chunk``
      或 ``chunking.TextChunk``，两者字段名一致，刻意不 import 具体类型）；
    * ``page_count``：解析出的总页数，用来找出「有页号但没有片段」的空页；
    * ``failed_pages``：解析阶段逐页提取抛异常的页；
    * ``ocr_available``：OCR 是否可用，只影响空页的建议文案——
      **不影响判定**，不能因为装了 OCR 就把空页说成「已处理」；
    * ``ocr``：索引时写下的 OCR 事实（``quality_json.ocr``）。给了就按它标
      每页来源；没给（G2.2 之前入库的资料）就全部按原生文本处理。
    """
    failed = {int(p) for p in failed_pages if isinstance(p, int) or str(p).isdigit()}
    ocr_pages = {int(p) for p in (ocr or {}).get("ocr_pages") or [] if str(p).isdigit()}
    ocr_failed = {int(p) for p in (ocr or {}).get("failed_pages") or [] if str(p).isdigit()}

    buckets: dict[int, list[str]] = {}
    unpaged: list[str] = []
    for chunk in chunks:
        text = str(getattr(chunk, "content", "") or "")
        page_no = getattr(chunk, "page_no", None)
        if page_no is None:
            unpaged.append(text)
            continue
        buckets.setdefault(int(page_no), []).append(text)

    if not buckets:
        # 有正文但没有页码（DOCX / MD / TXT）：没有逐页概念，
        # 硬编一个「第 0 页」只会让界面显示一个不存在的页码。
        if unpaged:
            return []
        # 一个片段都没有、但解析说有很多页：这是「整份都没读到字」。
        # 必须照常生成空页报告——用户最需要知道的就是这个，返回空表等于
        # 告诉他「没问题」。page_count 也为 0 时才真的没有逐页信息。
        if not page_count:
            return []

    reports: list[PageReport] = []
    for page_no in sorted(buckets):
        texts = buckets[page_no]
        text = "\n".join(texts)
        score, flags = _score_page(text)
        reports.append(
            PageReport(
                page_no=page_no,
                chars=len(text),
                chunks=len(texts),
                score=score,
                level=_level_of(score),
                flags=flags,
                source=SOURCE_OCR if page_no in ocr_pages else SOURCE_NATIVE,
            )
        )

    # 空页：解析说有这么多页，但一页片段都没落库。
    known = set(buckets)
    for page_no in range(1, max(int(page_count or 0), 0) + 1):
        if page_no in known:
            continue
        if page_no in ocr_failed:
            note = "这一页做了图片识别，但没有得到可用文字"
            flags: tuple[str, ...] = ("ocr_failed",)
            source = SOURCE_OCR_FAILED
        elif page_no in ocr_pages:
            # 识别出了文字却被切分/页眉剥离清空：不能让用户以为它进去了。
            note = "图片识别的文字过短，未建立索引"
            flags = ("ocr_dropped",)
            source = SOURCE_OCR_FAILED
        elif page_no in failed:
            note = "这一页提取失败，未建立索引"
            flags = ("extract_failed",)
            source = ""
        elif ocr_available:
            note = "没有文本层（疑扫描页），可以用 OCR 补"
            flags = ("no_text_layer",)
            source = ""
        else:
            note = "没有文本层（疑扫描页），当前未启用 OCR"
            flags = ("no_text_layer",)
            source = ""
        reports.append(
            PageReport(
                page_no=page_no,
                chars=0,
                chunks=0,
                score=0,
                level=LEVEL_EMPTY,
                flags=flags,
                note=note,
                source=source,
            )
        )

    # 有页码之外的片段（例如目录、封面单独切出）挂在末尾，别静默丢掉。
    if unpaged:
        text = "\n".join(unpaged)
        score, flags = _score_page(text)
        reports.append(
            PageReport(
                page_no=0,
                chars=len(text),
                chunks=len(unpaged),
                score=score,
                level=_level_of(score),
                flags=flags,
                note="这部分内容没有页码信息",
            )
        )

    return sorted(reports, key=lambda r: (r.page_no == 0, r.page_no))


def summarize(reports: Iterable[PageReport]) -> dict[str, int]:
    """给界面的汇总行。键名与 ``documents`` 的统计列一致，方便直接展示。"""
    items = list(reports)
    empty = [r for r in items if r.level == LEVEL_EMPTY]
    return {
        "total": len(items),
        "text_pages": len(items) - len(empty),
        "empty_pages": len(empty),
        "poor_pages": sum(1 for r in items if r.level in (LEVEL_FAIR, LEVEL_POOR)),
        "needs_ocr": sum(1 for r in empty if "no_text_layer" in r.flags),
        "ocr_pages": sum(1 for r in items if r.source == SOURCE_OCR),
        "ocr_failed_pages": sum(1 for r in items if r.source == SOURCE_OCR_FAILED),
    }


def _payload(document: Any) -> dict[str, Any]:
    raw = getattr(document, "quality_json", "") or ""
    if not raw or raw.strip() in ("{}", "null"):
        return {}
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def read_ocr_summary(document: Any) -> dict[str, Any] | None:
    """取回索引时写下的 OCR 事实（``quality_json.ocr``）。

    没写过（G2.2 之前入库的资料）返回 ``None``——界面据此说「这份资料的
    记录里没有识别过程」，而不是编一个「0 页识别」的结论。
    """
    ocr = _payload(document).get("ocr")
    return ocr if isinstance(ocr, dict) else None


def read_failed_pages(document: Any) -> list[int]:
    """从 ``documents.quality_json`` 里取回解析时提取失败的页码。

    为什么只存这一项：其余逐页结论都能从 ``chunks`` 实时算出来（页号、
    字数、片段数都是现成的），存一份快照反而会和实际内容漂移。只有
    「解析当时哪几页抛了异常」这个事实事后无法还原——页面已经没有片段，
    和「本来就是空白页」长得一模一样，所以必须在索引时留下。
    """
    pages = _payload(document).get("failed_pages")
    if not isinstance(pages, list):
        return []
    result = []
    for item in pages:
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            continue
    return result


__all__ = [
    "LEVEL_EMPTY",
    "LEVEL_FAIR",
    "LEVEL_GOOD",
    "LEVEL_LABEL",
    "LEVEL_POOR",
    "PageReport",
    "SOURCE_LABEL",
    "SOURCE_NATIVE",
    "SOURCE_OCR",
    "SOURCE_OCR_FAILED",
    "page_reports",
    "read_failed_pages",
    "read_ocr_summary",
    "summarize",
]
