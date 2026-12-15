"""文档解析：把 PDF / PPTX / DOCX / TXT / Markdown 统一成分节文本。

设计目标
--------
1. **统一输出**：所有格式解析成 ``list[ParsedSection]``，下游切分与向量化
   不必关心原始格式。
2. **保留结构**：每一节都带页码 / 幻灯片号 / 标题路径，切分时写进 Chunk
   元数据，回答时才能给出「第 3 页」「第 5 张幻灯片」这样的可核对来源。
3. **拒绝假装成功**：扫描版 PDF（无文本层）不会返回空内容蒙混过关，
   而是抛 ``ParseError``，由上层标记为失败并给出可操作建议。
4. **空白过滤**：连续空行、零宽字符、页眉页脚重复行都会被清理。

解析器选择
----------
============  ==========================================
PDF           PyMuPDF（``pymupdf``，即 fitz）
PPTX          python-pptx（含备注页）
DOCX          python-docx（按标题层级推断章节）
TXT / MD      标准库按行读取，Markdown 识别 ``#`` 标题
============  ==========================================
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- 异常
class ParseError(RuntimeError):
    """文档无法解析成有效文本（加密、损坏、纯扫描件等）。"""


# ---------------------------------------------------------------- 数据结构
@dataclass(slots=True)
class ParsedSection:
    """解析后的一段文本（通常对应一页 / 一张幻灯片 / 一个小节）。"""

    text: str
    page_no: int | None = None      # PDF 页码 / PPT 幻灯片序号，从 1 开始
    section: str = ""                # 章节标题（DOCX / MD 用）
    locator: str = ""                # 人类可读位置，如「第 3 页」

    def __post_init__(self) -> None:
        self.text = normalize_text(self.text)
        if not self.locator and self.page_no:
            self.locator = f"第 {self.page_no} 页"


@dataclass(slots=True)
class ParsedDocument:
    """一份文档的完整解析结果。"""

    filename: str
    file_type: str
    sections: list[ParsedSection] = field(default_factory=list)
    page_count: int = 0
    char_count: int = 0
    warnings: list[str] = field(default_factory=list)
    #: 逐页提取时抛异常的页码（从 1 开始）。
    #:
    #: Phase 5.2 G2：以前是列表推导式一次性 ``page.get_text()``，**任意一页**
    #: 出错就让整份解析失败——一份 300 页的 PDF 因为第 287 页损坏而被判
    #: ``failed``，用户拿不到其余 299 页。现在逐页兜住，坏页记在这里，
    #: 好页照常入库（见 ``indexing.py`` 的「部分索引」分支）。
    failed_pages: list[int] = field(default_factory=list)

    @property
    def text(self) -> str:
        """拼回全文（仅用于统计与调试，切分走 sections）。"""
        return "\n\n".join(s.text for s in self.sections if s.text)

    @property
    def is_empty(self) -> bool:
        return self.char_count <= 0

    def finalize(self, *, min_chars: int = 10) -> "ParsedDocument":
        """清理空节并统计。"""
        self.sections = [s for s in self.sections if s.text and len(s.text) >= min_chars]
        self.char_count = sum(len(s.text) for s in self.sections)
        return self


# ---------------------------------------------------------------- 文本清理
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"), None)
_MULTI_BLANK = re.compile(r"\n{3,}")
_TRAILING_SPACE = re.compile(r"[ \t]+\n")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")


def normalize_text(text: str) -> str:
    """去掉零宽字符、行尾空格、压缩多余空行。"""
    if not text:
        return ""
    text = text.translate(_ZERO_WIDTH)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _TRAILING_SPACE.sub("\n", text)
    text = _MULTI_BLANK.sub("\n\n", text)
    # 中文排版里全角空格常见，统一成普通空格
    text = text.replace("\u3000", " ")
    return text.strip()


def _clean_line(line: str) -> str:
    return _MULTI_SPACE.sub(" ", line).strip()


def _strip_repeated_headers(pages: list[str], *, threshold: float = 0.6) -> list[str]:
    """去掉在多数页面重复出现的行（页眉 / 页脚 / 水印）。

    只在页面数足够多时才做，避免误删正文里的短列表。
    """
    if len(pages) < 4:
        return pages

    from collections import Counter

    counter: Counter[str] = Counter()
    for page in pages:
        # 用集合避免同一页重复行被重复计数
        for line in {_clean_line(ln) for ln in page.splitlines() if ln.strip()}:
            if 2 <= len(line) <= 80:      # 只可能是页眉页脚的长度
                counter[line] += 1

    limit = max(3, int(len(pages) * threshold))
    repeated = {line for line, n in counter.items() if n >= limit}
    if not repeated:
        return pages

    cleaned: list[str] = []
    for page in pages:
        kept = [ln for ln in page.splitlines() if _clean_line(ln) not in repeated]
        cleaned.append("\n".join(kept))
    return cleaned


# ---------------------------------------------------------------- PDF
@dataclass(slots=True)
class PdfPages:
    """PDF 逐页文本的**原始**读取结果（未做页眉剥离与分节）。

    Phase 5.2 G2.2：OCR 需要在「原始逐页文本」上判断哪几页没有文字层，
    再决定是否识别。把读取与建节拆开，OCR 才能复用同一套读取逻辑，
    而不是自己再写一遍 ``get_text`` 循环——两份实现迟早会漂移
    （页容错、加密判断、警告文案都会各写各的）。
    """

    filename: str
    page_count: int
    texts: list[str] = field(default_factory=list)
    failed_pages: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_chars(self) -> int:
        return sum(len(p.strip()) for p in self.texts)


def read_pdf_pages(path: str | Path) -> PdfPages:
    """打开 PDF 并逐页取文本。单页异常只记这一页，不废整份。"""
    try:
        import pymupdf
    except ImportError:  # pragma: no cover - 依赖缺失时才走到
        try:
            import fitz as pymupdf  # type: ignore[no-redef]
        except ImportError as exc:
            raise ParseError("未安装 PyMuPDF，无法解析 PDF") from exc

    path = Path(path)
    pages = PdfPages(filename=path.name, page_count=0)
    try:
        pdf = pymupdf.open(path)
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"PDF 打开失败：{exc}") from exc

    try:
        if pdf.needs_pass:
            raise ParseError("PDF 已加密，请先解除密码保护后再上传")

        pages.page_count = len(pdf)
        # 逐页提取：单页异常只废这一页，不废整份（G2「部分索引」）。
        for index, page in enumerate(pdf, start=1):
            try:
                pages.texts.append(page.get_text("text") or "")
            except Exception as exc:  # noqa: BLE001 - 单页损坏不能让整份失败
                pages.texts.append("")
                pages.failed_pages.append(index)
                pages.warnings.append(f"第 {index} 页提取失败：{str(exc)[:80]}")
    finally:
        pdf.close()

    return pages


def document_from_pages(
    pages: PdfPages, *, locators: dict[int, str] | None = None
) -> ParsedDocument:
    """把逐页文本组装成 ``ParsedDocument``（页眉剥离 + 分节 + 警告）。

    ``locators`` 允许按页覆盖位置文案：OCR 补出来的页要标成
    「第 3 页（OCR）」，用户在引用里一眼能看出这段文字来自图片识别，
    需要核对原图而不是原文的文本层。
    """
    doc = ParsedDocument(filename=pages.filename, file_type=".pdf")
    doc.page_count = pages.page_count
    doc.failed_pages = list(pages.failed_pages)
    doc.warnings = list(pages.warnings)

    cleaned_pages = _strip_repeated_headers(list(pages.texts))
    for index, text in enumerate(cleaned_pages, start=1):
        cleaned = normalize_text(text)
        if cleaned:
            locator = (locators or {}).get(index) or f"第 {index} 页"
            doc.sections.append(
                ParsedSection(text=cleaned, page_no=index, locator=locator)
            )

    if doc.page_count and len(doc.sections) < doc.page_count * 0.3:
        doc.warnings.append(
            f"仅 {len(doc.sections)}/{doc.page_count} 页提取到文本，"
            "其余页面可能是图片，建议核对原文。"
        )

    return doc.finalize()


def _parse_pdf(path: Path) -> ParsedDocument:
    pages = read_pdf_pages(path)

    # 扫描件判断：整篇几乎没有可提取文本
    if pages.total_chars < 20:
        if pages.failed_pages:
            raise ParseError(
                f"{len(pages.failed_pages)}/{pages.page_count} 页提取失败，"
                "其余页面也没有可提取的文本层；未建立索引，原文件已保留。"
            )
        raise ParseError(
            "这份 PDF 没有可提取的文本层，可能是扫描件或纯图片。"
            "请先用 OCR 工具（如 Adobe Acrobat、ABBYY）转成可搜索 PDF 再上传。"
        )

    return document_from_pages(pages)


# ---------------------------------------------------------------- PPTX
def _parse_pptx(path: Path) -> ParsedDocument:
    try:
        from pptx import Presentation
        from pptx.exc import PackageNotFoundError
    except ImportError as exc:  # pragma: no cover
        raise ParseError("未安装 python-pptx，无法解析 PPTX") from exc

    doc = ParsedDocument(filename=path.name, file_type=".pptx")
    try:
        prs = Presentation(str(path))
    except (PackageNotFoundError, KeyError, OSError) as exc:
        raise ParseError(f"PPTX 打开失败：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"PPTX 解析异常：{exc}") from exc

    doc.page_count = len(prs.slides)

    for index, slide in enumerate(prs.slides, start=1):
        parts: list[str] = []

        # 优先取标题占位符，作为该页的小节名
        title = ""
        try:
            if slide.shapes.title is not None and slide.shapes.title.has_text_frame:
                title = _clean_line(slide.shapes.title.text_frame.text)
        except (AttributeError, ValueError):
            title = ""

        for shape in slide.shapes:
            if not getattr(shape, "has_text_frame", False):
                continue
            text = shape.text_frame.text
            if text and text.strip():
                parts.append(text.strip())

        # 备注页常常是老师补充的要点，价值很高
        note = ""
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                note = slide.notes_slide.notes_text_frame.text.strip()
        except (AttributeError, KeyError):
            note = ""

        body = normalize_text("\n".join(parts))
        if note:
            body = f"{body}\n\n【备注】{normalize_text(note)}" if body else normalize_text(note)

        if body:
            doc.sections.append(
                ParsedSection(
                    text=body,
                    page_no=index,
                    section=title,
                    locator=f"第 {index} 张幻灯片" + (f" · {title}" if title else ""),
                )
            )

    return doc.finalize()


# ---------------------------------------------------------------- DOCX
_HEADING_STYLE = re.compile(r"^(?:heading|标题)\s*(\d)$", re.IGNORECASE)


def _docx_heading_level(paragraph) -> int:
    """返回标题层级（1-6），非标题返回 0。

    兼容中文 Word 的「标题 1」样式名与自定义 ``outline_level``。
    """
    style = getattr(paragraph, "style", None)
    name = (getattr(style, "name", "") or "").strip()
    match = _HEADING_STYLE.match(name)
    if match:
        return int(match.group(1))

    # 有些模板用 Title / Subtitle
    lower = name.lower()
    if lower in ("title", "标题"):
        return 1
    if lower == "subtitle":
        return 2
    return 0


def _parse_docx(path: Path) -> ParsedDocument:
    try:
        import docx
        from docx.opc.exceptions import PackageNotFoundError
    except ImportError as exc:  # pragma: no cover
        raise ParseError("未安装 python-docx，无法解析 DOCX") from exc

    doc = ParsedDocument(filename=path.name, file_type=".docx")
    try:
        document = docx.Document(str(path))
    except (PackageNotFoundError, KeyError) as exc:
        raise ParseError(f"DOCX 打开失败：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"DOCX 解析异常：{exc}") from exc

    # 按标题切分成小节；没有标题的文档整体作为一节
    blocks: list[tuple[str, list[str]]] = []      # (标题, 段落列表)
    current_title = ""
    current_lines: list[str] = []
    heading_count = 0

    for paragraph in document.paragraphs:
        text = _clean_line(paragraph.text)
        if not text:
            continue
        level = _docx_heading_level(paragraph)
        if level:
            heading_count += 1
            if current_lines:
                blocks.append((current_title, current_lines))
            current_title = text
            current_lines = []
        else:
            current_lines.append(text)

    if current_lines:
        blocks.append((current_title, current_lines))

    # 表格常有课程提纲 / 对照关系，单独成节，避免信息丢失
    table_blocks: list[tuple[str, list[str]]] = []
    for table_index, table in enumerate(document.tables, start=1):
        rows: list[str] = []
        for row in table.rows:
            cells = [_clean_line(cell.text) for cell in row.cells]
            # 合并单元格会重复文本，去重保序
            deduped: list[str] = []
            for cell in cells:
                if cell and (not deduped or deduped[-1] != cell):
                    deduped.append(cell)
            if deduped:
                rows.append(" | ".join(deduped))
        if rows:
            table_blocks.append((f"表格 {table_index}", rows))

    for title, lines in blocks + table_blocks:
        body = normalize_text("\n".join(lines))
        if body:
            doc.sections.append(ParsedSection(text=body, section=title, locator=title or "正文"))

    if not doc.sections:
        raise ParseError("DOCX 中没有找到可提取的正文内容（可能全部是图片或嵌入对象）")

    # 只有整篇一个节时，locator 用文件名更有意义
    if len(doc.sections) == 1 and not doc.sections[0].section:
        doc.sections[0].locator = path.stem
    if heading_count == 0:
        doc.warnings.append("文档未使用标题样式，已按整篇切分，章节信息可能不精确。")

    return doc.finalize()


# ---------------------------------------------------------------- 纯文本
_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


def _parse_text(path: Path, file_type: str) -> ParsedDocument:
    doc = ParsedDocument(filename=path.name, file_type=file_type)

    # 编码探测：中文资料常见 GBK，UTF-8-SIG 也不少
    raw: str | None = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            raw = path.read_text(encoding=encoding)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if raw is None:
        raise ParseError("无法识别文件编码，请另存为 UTF-8 后重试")

    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    doc.page_count = 1

    if file_type == ".md":
        # Markdown 按标题切节，行号写进 locator
        current_title = ""
        current_lines: list[str] = []
        start_line = 1
        for lineno, line in enumerate(lines, start=1):
            match = _MD_HEADING.match(line.strip())
            if match:
                if current_lines:
                    body = normalize_text("\n".join(current_lines))
                    if body:
                        doc.sections.append(
                            ParsedSection(
                                text=body,
                                section=current_title,
                                locator=(
                                    f"{current_title}（第 {start_line} 行起）"
                                    if current_title
                                    else f"第 {start_line} 行起"
                                ),
                            )
                        )
                current_title = match.group(2).strip()
                current_lines = []
                start_line = lineno
            else:
                current_lines.append(line)
        if current_lines:
            body = normalize_text("\n".join(current_lines))
            if body:
                doc.sections.append(
                    ParsedSection(
                        text=body,
                        section=current_title,
                        locator=(
                            f"{current_title}（第 {start_line} 行起）"
                            if current_title
                            else f"第 {start_line} 行起"
                        ),
                    )
                )
    else:
        body = normalize_text(raw)
        if body:
            doc.sections.append(ParsedSection(text=body, locator=path.stem))

    if not doc.sections:
        raise ParseError("文件内容为空或只有空白字符")

    return doc.finalize()


# ---------------------------------------------------------------- 统一入口
_PARSERS = {
    ".pdf": _parse_pdf,
    ".pptx": _parse_pptx,
    ".docx": _parse_docx,
}

SUPPORTED_PARSE_EXTENSIONS = (".pdf", ".pptx", ".docx", ".txt", ".md")


def parse_document(path: str | Path, file_type: str | None = None) -> ParsedDocument:
    """解析文档为分节文本。

    ``file_type`` 缺省时按扩展名推断；显式传入可避免临时文件名丢了后缀。
    """
    path = Path(path)
    if not path.exists():
        raise ParseError(f"文件不存在：{path.name}")
    if path.stat().st_size == 0:
        raise ParseError("文件大小为 0，可能上传中断")

    suffix = (file_type or path.suffix).lower()
    if suffix not in SUPPORTED_PARSE_EXTENSIONS:
        raise ParseError(f"暂不支持 {suffix or '未知'} 格式")

    parser = _PARSERS.get(suffix)
    if parser is not None:
        return parser(path)
    return _parse_text(path, suffix)
