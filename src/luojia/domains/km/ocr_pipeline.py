"""扫描页接入索引流水线：哪一页要识别、识别完怎么并回去（G2.2）。

## 这一层只回答三个问题

1. **哪几页需要识别**（:func:`decide_page`，纯函数，不碰文件）；
2. **识别出来的文字能不能替换原文**（:func:`merge_text`，纯函数）；
3. **把逐页结果组装成一份可切分的文档**（:func:`parse_pdf_with_ocr`）。

真正的识别动作仍然只有一处：``luojia.domains.km.ocr.recognize_file``。
这里不重新实现 tesseract 调用，也不换引擎——G2 已经把「能不能用」
「不能用怎么说话」做完了，G2.2 只负责把它接进解析。

## 为什么决策必须是纯函数

「这一页要不要 OCR」一旦掺进文件读写，就只能靠造 PDF 来测，
而造 PDF 的成本让人不自觉地只测「能跑通」，不测「判错了会怎样」。
拆出来之后，空页、短页、乱码页、提取失败页、OCR 不可用五种情形
都是几行数据的事，可以逐条钉死。

## 为什么识别结果不总是替换原文

短页（例如只有一行「第三章 小结」）本身是干净的文本层，OCR 反而会把
印刷噪声、页眉页码一起识别进来。所以短页只在识别结果**明显更完整**
（至少是原生的 ``SHORT_PAGE_GAIN`` 倍）时才替换；乱码页则相反，
原生文本已经不可用，识别结果只要有可用长度就替换。

## 缓存为什么要落在文件上

同一份扫描 PDF 常常被重新索引（换切分参数、换嵌入模型、任务中断重跑）。
不缓存的话每次都要把几百页重新渲染、重新识别，几分钟起步。
缓存键是**文件内容哈希 + 引擎 + 语言 + 页码**：文件换了内容哈希就变，
不会把旧识别结果套到新文件上；失败页不写缓存，下次还会重试。

缓存放在 ``DATA_DIR/cache/ocr``，与嵌入模型缓存同级，不进数据库——
这是可再生的中间产物，删掉只会慢一次，不会丢数据。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from luojia.domains.km import ocr
from luojia.parsing import (
    ParseError,
    ParsedDocument,
    PdfPages,
    document_from_pages,
    normalize_text,
    parse_document,
    read_pdf_pages,
)
from luojia.quality import has_garbled

#: 一页少于这个字数就当作「没有可用文本层」。
#: 与 ``parsing._parse_pdf`` 判断整份是否为扫描件的阈值同口径（20 字），
#: 否则会出现「整份判定有文本层、逐页却一页都不够」的矛盾。
MIN_NATIVE_CHARS = 20

#: 识别结果少于此长度视为没识别出东西（噪声、空白）。
#: 取 10 是因为 ``ParsedDocument.finalize`` 默认丢弃少于 10 字的节：
#: 低于这个值即使收下也会被丢掉，那就成了「报告成功但库里没有」。
MIN_OCR_CHARS = 10

#: 短页替换门槛：识别结果至少要这么长（相对原生）才值得替换。
SHORT_PAGE_GAIN = 3

#: 页面最终文字的来源。
SOURCE_NATIVE = "native"
SOURCE_OCR = "ocr"
SOURCE_OCR_FAILED = "ocr_failed"
SOURCE_EMPTY = "empty"

SOURCE_LABEL = {
    SOURCE_NATIVE: "原生文本",
    SOURCE_OCR: "OCR 识别",
    SOURCE_OCR_FAILED: "识别失败",
    SOURCE_EMPTY: "无文本",
}

#: 缓存格式版本。识别参数或合并规则变了就加一，避免旧缓存被当成新结果。
CACHE_VERSION = "v1"

#: 决策原因（同时是给用户看的说明，不要写成内部术语）
REASON_FAILED = "提取失败"
REASON_NO_TEXT = "没有文本层"
REASON_GARBLED = "文本层有乱码"
REASON_SHORT = "文本层过少"
REASON_OCR_OFF = "本机没有可用的 OCR 引擎"


# ---------------------------------------------------------------- 决策（纯函数）
def decide_page(
    *,
    page_no: int,
    text: str,
    failed: bool = False,
    ocr_available: bool = True,
) -> tuple[str, str]:
    """判断一页该怎么处理，返回 ``(动作, 原因)``。

    动作只有三种：

    * ``keep`` —— 原生文本够用，不动；
    * ``ocr`` —— 需要识别（原生文本缺失、过少、乱码，或提取失败）；
    * ``empty`` —— 需要识别但本机没有引擎，只能如实记成「没有文本」。

    OCR 不可用时**不返回 keep**：把扫描页当成「已处理」是最坏的假成功。
    """
    stripped = (text or "").strip()
    if failed:
        return ("ocr", REASON_FAILED) if ocr_available else ("empty", REASON_FAILED)
    if not stripped:
        return ("ocr", REASON_NO_TEXT) if ocr_available else ("empty", REASON_NO_TEXT)
    if has_garbled(stripped):
        return ("ocr", REASON_GARBLED) if ocr_available else ("keep", REASON_GARBLED)
    if len(stripped) < MIN_NATIVE_CHARS:
        return ("ocr", REASON_SHORT) if ocr_available else ("keep", REASON_SHORT)
    return ("keep", "")


def merge_text(native: str, recognized: str, reason: str) -> tuple[str, str]:
    """决定一页最终用哪段文字，返回 ``(文本, 来源)``。

    规则（按顺序，第一条命中即返回）：

    1. 识别结果为空或过短 → 保留原生文本；原生也没有 → 记为识别失败；
    2. 原生文本为空 → 用识别结果；
    3. 原生文本是乱码 → 用识别结果（原生已经不可用）；
    4. 短页 → 识别结果至少是原生的 ``SHORT_PAGE_GAIN`` 倍才替换；
    5. 其余（理论上不该走到，原生够长就不会进识别）→ 保留原生。

    第 1 条是这套逻辑的安全底线：**空结果永远不能覆盖已有文字**。
    少了它，一次失败的识别会把一页本来能用的文本清空。
    """
    native_text = (native or "").strip()
    recognized_text = (recognized or "").strip()
    if len(recognized_text) < MIN_OCR_CHARS:
        return (native_text, SOURCE_NATIVE if native_text else SOURCE_OCR_FAILED)
    if not native_text:
        return (recognized_text, SOURCE_OCR)
    if reason == REASON_GARBLED:
        return (recognized_text, SOURCE_OCR)
    if len(recognized_text) >= max(MIN_OCR_CHARS, SHORT_PAGE_GAIN * len(native_text)):
        return (recognized_text, SOURCE_OCR)
    return (native_text, SOURCE_NATIVE)


# ---------------------------------------------------------------- 报告
@dataclass(slots=True)
class OcrReport:
    """一份资料本次解析的 OCR 事实。

    只记录**发生过什么**，不记录「应该发生什么」：``ocr_pages`` 是最终
    真正用了识别文本的页，``attempted_pages`` 是调用过识别的页（含缓存命中），
    两者可能不同——短页识别了但原生更好，就不会进 ``ocr_pages``。

    这个对象最终被序列化进 ``documents.quality_json`` 的 ``ocr`` 段，
    零 DDL，重新索引时自然覆盖。
    """

    attempted: bool = False
    available: bool = False
    engine: str = ""
    reason: str = ""
    total_pages: int = 0
    native_pages: int = 0
    ocr_pages: list[int] = field(default_factory=list)
    failed_pages: list[int] = field(default_factory=list)
    empty_pages: list[int] = field(default_factory=list)
    attempted_pages: list[int] = field(default_factory=list)
    cached_pages: list[int] = field(default_factory=list)
    chars: int = 0
    unavailable: str = ""

    @property
    def recognized(self) -> int:
        return len(self.ocr_pages)

    @property
    def failed(self) -> int:
        return len(self.failed_pages)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "available": self.available,
            "engine": self.engine,
            "reason": self.reason,
            "total_pages": self.total_pages,
            "native_pages": self.native_pages,
            "ocr_pages": list(self.ocr_pages),
            "failed_pages": list(self.failed_pages),
            "empty_pages": list(self.empty_pages),
            "attempted_pages": list(self.attempted_pages),
            "cached_pages": list(self.cached_pages),
            "chars": self.chars,
            "unavailable": self.unavailable,
        }

    def summary(self) -> str:
        """一句给人看的话。界面与任务结果都用它，避免两处各写一套措辞。"""
        if not self.attempted:
            if not self.available:
                return "本机未启用 OCR，本次没有识别任何页面"
            return "全部页面都有原生文本，未使用 OCR"
        parts = [f"OCR 识别 {self.recognized} 页"]
        if self.failed_pages:
            parts.append(f"失败 {len(self.failed_pages)} 页")
        if self.empty_pages:
            parts.append(f"无法识别 {len(self.empty_pages)} 页")
        if self.cached_pages:
            parts.append(f"复用缓存 {len(self.cached_pages)} 页")
        return "，".join(parts)


# ---------------------------------------------------------------- 缓存
def default_cache_dir() -> Path:
    """``DATA_DIR/cache/ocr``。延迟 import，测试换数据目录后才生效。"""
    from luojia.config import CACHE_DIR

    return Path(CACHE_DIR) / "ocr"


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_token(value: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in value) or "none"


class _PageCache:
    """按「文件内容 + 引擎 + 语言 + 页码」缓存单页识别结果。"""

    def __init__(self, root: Path | None, *, digest: str, lang: str, engine: str) -> None:
        self._dir = (
            None
            if root is None
            else Path(root) / digest[:16] / f"{CACHE_VERSION}-{_safe_token(engine)}-{_safe_token(lang)}"
        )

    def read(self, page_no: int) -> str | None:
        if self._dir is None:
            return None
        path = self._dir / f"p{int(page_no):04d}.txt"
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        return text if text.strip() else None

    def write(self, page_no: int, text: str) -> None:
        if self._dir is None or not text.strip():
            return
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            target = self._dir / f"p{int(page_no):04d}.txt"
            temporary = target.with_suffix(".tmp")
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(target)
        except OSError:
            # 缓存写不进去只该「下次慢一点」，不该让索引失败。
            pass


# ---------------------------------------------------------------- 解析
PageCallback = Callable[[int, int, str], None]


def parse_pdf_with_ocr(
    path: str | Path,
    *,
    recognize: Callable[..., str] | None = None,
    status: ocr.OcrStatus | None = None,
    lang: str = "chi_sim+eng",
    cache_dir: str | Path | None = None,
    on_page: PageCallback | None = None,
) -> tuple[ParsedDocument, OcrReport]:
    """逐页解析 PDF，必要时识别，返回 ``(文档, OCR 报告)``。

    ``recognize`` 默认就是 ``ocr.recognize_file``；参数化是为了让测试
    能注入「确定性的识别器」，而不是依赖本机是否装了 tesseract。
    注入的是**识别这一步**，页判断、合并、缓存、写库都是生产代码。
    """
    path = Path(path)
    pages: PdfPages = read_pdf_pages(path)
    engine = status or ocr.availability()
    report = OcrReport(
        available=bool(engine.available),
        engine=str(engine.engine or ""),
        reason=str(engine.reason or ""),
        total_pages=pages.page_count,
    )

    decide = {
        page_no: decide_page(
            page_no=page_no,
            text=text,
            failed=page_no in set(pages.failed_pages),
            ocr_available=report.available,
        )
        for page_no, text in enumerate(pages.texts, start=1)
    }
    todo = [page_no for page_no, (action, _) in decide.items() if action == "ocr"]

    if not todo:
        doc = document_from_pages(pages)
        _fill_counts(report, doc, {})
        return _finish(doc, report, pages), report

    recognize = recognize or ocr.recognize_file
    report.attempted = True
    cache = _PageCache(
        default_cache_dir() if cache_dir is None else Path(cache_dir),
        digest=_file_digest(path),
        lang=lang,
        engine=report.engine or "ocr",
    )
    texts = list(pages.texts)
    sources: dict[int, str] = {}
    locators: dict[int, str] = {}
    unavailable = ""

    for done, page_no in enumerate(todo, start=1):
        if unavailable:
            break
        if on_page is not None:
            on_page(done, len(todo), f"OCR 识别 {done}/{len(todo)} 页")

        cached = cache.read(page_no)
        if cached is not None:
            report.cached_pages.append(page_no)
            report.attempted_pages.append(page_no)
            recognized = cached
        else:
            try:
                recognized = recognize(path, page_no=page_no, lang=lang)
            except ocr.OcrUnavailable as exc:
                # 引擎没了：剩下的页不再逐页尝试（每页都会同样失败），
                # 但要留下「为什么没有识别」，不能让它们静默变成空页。
                unavailable = str(exc)
                report.unavailable = unavailable
                break
            except Exception as exc:  # noqa: BLE001 - 单页识别异常不能废整份
                sources[page_no] = SOURCE_OCR_FAILED
                report.failed_pages.append(page_no)
                pages.warnings.append(f"第 {page_no} 页图片识别失败：{type(exc).__name__}")
                continue
            report.attempted_pages.append(page_no)

        merged, source = merge_text(texts[page_no - 1], recognized, decide[page_no][1])
        texts[page_no - 1] = merged
        sources[page_no] = source
        if source == SOURCE_OCR:
            locators[page_no] = f"第 {page_no} 页（OCR）"
            report.chars += len(merged)
            if cached is None:
                cache.write(page_no, str(recognized or "").strip())
        elif source == SOURCE_OCR_FAILED:
            # 识别回来是空的/太短：这一页最终没有内容，必须记成失败而不是「跳过」。
            report.failed_pages.append(page_no)
            pages.warnings.append(f"第 {page_no} 页图片识别失败：没有得到可用文字")

    if unavailable:
        skipped = [n for n in todo if n not in sources and n not in report.failed_pages]
        pages.warnings.append(
            f"本机没有可用的图片识别引擎（{unavailable}），"
            f"{len(skipped)} 页没有文字层的内容未建立索引。"
        )

    pages.texts = texts
    doc = document_from_pages(pages, locators=locators)
    _fill_counts(report, doc, sources)

    # 识别救回来的页不再算「提取失败」：它们有内容，用户不需要重新解析。
    if report.ocr_pages:
        recovered = set(report.ocr_pages)
        doc.failed_pages = [p for p in doc.failed_pages if p not in recovered]

    return _finish(doc, report, pages), report


def _finish(doc: ParsedDocument, report: OcrReport, pages: PdfPages) -> ParsedDocument:
    """收尾：把「哪几页没进来、为什么」写进警告，整份空则报错。

    两个入口（需要识别 / 不需要识别）都走这里，避免「纯扫描件 + 没装引擎」
    因为走了另一条分支而静默返回一份空文档。
    """
    if report.empty_pages and not report.available:
        doc.warnings.append(
            f"本机没有可用的图片识别引擎（{report.reason}），"
            f"{len(report.empty_pages)} 页没有文字层的内容未建立索引。"
        )
    if report.ocr_pages:
        doc.warnings.append(
            f"{len(report.ocr_pages)} 页没有文字层，已用图片识别补上；"
            "引用这些页时请对照原文件核对。"
        )
    if doc.is_empty:
        raise ParseError(_empty_message(report, pages.page_count))
    return doc


def _fill_counts(
    report: OcrReport, doc: ParsedDocument, sources: Mapping[int, str]
) -> None:
    """按最终文档的真实内容回填页数，而不是按「尝试过什么」猜。

    识别出了文字但最终没进库（例如整页只有一行被页眉剥离清空）要记成
    **失败**而不是成功：``documents.chunk_count`` 里没有这一页的内容，
    报成功就是在骗用户。
    """
    total = max(int(report.total_pages), 0)
    with_text = {int(s.page_no) for s in doc.sections if s.page_no}
    failed = {int(n) for n in report.failed_pages}
    ocr_pages: set[int] = set()
    empty: list[int] = []
    native = 0
    for page_no in range(1, total + 1):
        source = sources.get(page_no)
        if page_no in with_text:
            if source == SOURCE_OCR:
                ocr_pages.add(page_no)
            else:
                native += 1
        elif source == SOURCE_OCR or page_no in failed:
            failed.add(page_no)
        else:
            empty.append(page_no)
    report.ocr_pages = sorted(ocr_pages)
    report.failed_pages = sorted(failed)
    report.empty_pages = empty
    report.native_pages = native


def _empty_message(report: OcrReport, page_count: int) -> str:
    """整份没有文字时，必须区分三种原因——用户能做的事完全不同。"""
    if report.unavailable:
        return (
            "这份 PDF 没有可提取的文本层，可能是扫描件或纯图片；"
            f"本机也没有可用的 OCR 引擎（{report.unavailable}）。"
            "请安装 tesseract 后重新索引，或上传可搜索的 PDF。未建立索引，原文件已保留。"
        )
    if not report.available:
        return (
            "这份 PDF 没有可提取的文本层，可能是扫描件或纯图片；"
            f"本机也没有可用的 OCR 引擎（{report.reason or '未检测到引擎'}）。"
            "请安装 tesseract 后重新索引，或上传可搜索的 PDF。未建立索引，原文件已保留。"
        )
    if report.failed_pages:
        return (
            f"{len(report.failed_pages)}/{page_count} 页都没有识别出可用文字，"
            "未建立索引，原文件已保留。可以换更清晰的扫描件，或先在本机装好 OCR 再重试。"
        )
    return (
        "这份 PDF 没有可提取的文本层，可能是扫描件或纯图片。"
        "请先用 OCR 工具（如 Adobe Acrobat、ABBYY）转成可搜索 PDF 再上传。"
    )


def parse_image_with_ocr(
    path: str | Path,
    *,
    recognize: Callable[..., str] | None = None,
    status: ocr.OcrStatus | None = None,
    lang: str = "chi_sim+eng",
) -> tuple[ParsedDocument, OcrReport]:
    """一张图片当成「一页」解析（Phase 5.2 G2.4）。

    图片没有文字层可言，所以这里的 OCR 不是「补救」而是**唯一的取字方式**。
    与 PDF 那条路径共用同一套组装：``document_from_pages`` 做归一化与分节，
    ``OcrReport`` 落进 ``quality_json.ocr``，下游（质量诊断、来源标注、引用）
    完全不知道自己处理的是图片还是 PDF 的一页——这正是复用的意义。

    两种失败都**不返回空文档**：没有引擎、或识别不出可用文字，都直接抛
    ``ParseError`` 并说清原因。返回一份空文档会让索引层报
    「未能从文档中提取到有效文本」，用户看不出该装引擎还是该换图片。
    """
    path = Path(path)
    suffix = path.suffix.lower()
    engine = status or ocr.availability()
    report = OcrReport(
        available=bool(engine.available),
        engine=str(engine.engine or ""),
        reason=str(engine.reason or ""),
        total_pages=1,
    )

    if not report.available:
        report.unavailable = str(engine.reason or "未检测到引擎")
        raise ParseError(
            "这是一张图片，正文只能靠 OCR 取字；"
            f"本机没有可用的图片识别引擎（{report.unavailable}）。"
            "请安装 tesseract 后重新上传，或改传可搜索的 PDF。原文件已保留。"
        )

    recognize = recognize or ocr.recognize_file
    report.attempted = True
    report.attempted_pages = [1]
    try:
        text = recognize(path, lang=lang)
    except ocr.OcrUnavailable as exc:
        report.unavailable = str(exc)
        raise ParseError(
            f"图片识别不可用：{exc} 原文件已保留，装上引擎后可重新索引。"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 识别异常按失败页处理，不拖垮进程
        report.failed_pages = [1]
        raise ParseError(
            f"图片识别失败：{type(exc).__name__}。原文件已保留，可以换更清晰的图片再试。"
        ) from exc

    cleaned = normalize_text(text or "")
    if len(cleaned) < MIN_OCR_CHARS:
        # 识别跑通了但没给出可用文字：记成失败页，而不是「识别成功但内容为空」。
        report.failed_pages = [1]
        report.ocr_pages = []
        raise ParseError(
            "这张图片没有识别出可用文字（可能是纯图形、过于模糊或空白）。"
            "原文件已保留，可以换更清晰的照片或改传可搜索的 PDF。"
        )

    report.ocr_pages = [1]
    report.chars = len(cleaned)
    pages = PdfPages(filename=path.name, page_count=1, texts=[cleaned])
    doc = document_from_pages(pages, locators={1: "图片"})
    doc.file_type = suffix
    doc.warnings.append("这份资料是图片，正文全部来自图片识别；引用时请对照原图核对。")
    return doc, report


def parse_for_index(
    path: str | Path,
    file_type: str | None = None,
    *,
    on_progress: Callable[[str, int, int, str], None] | None = None,
    recognize: Callable[..., str] | None = None,
    status: ocr.OcrStatus | None = None,
    cache_dir: str | Path | None = None,
) -> tuple[ParsedDocument, OcrReport | None]:
    """索引流水线的唯一解析入口：PDF 走 OCR 感知解析，图片走单页识别，其余不变。

    非 PDF/图片返回 ``(文档, None)``——没有逐页概念，也就没有 OCR 可谈。
    """
    suffix = (file_type or Path(path).suffix).lower()
    if suffix in ocr.IMAGE_EXTENSIONS:
        if on_progress is not None:
            on_progress("ocr", 0, 1, "正在识别图片文字")
        doc, report = parse_image_with_ocr(path, recognize=recognize, status=status)
        if on_progress is not None:
            on_progress("ocr", 1, 1, report.summary())
        return doc, report
    if suffix != ".pdf":
        return parse_document(path, file_type), None

    def on_page(done: int, total: int, message: str) -> None:
        if on_progress is not None:
            on_progress("ocr", done, total, message)

    doc, report = parse_pdf_with_ocr(
        path,
        recognize=recognize,
        status=status,
        cache_dir=cache_dir,
        on_page=on_page,
    )
    return doc, report


__all__ = [
    "CACHE_VERSION",
    "MIN_NATIVE_CHARS",
    "MIN_OCR_CHARS",
    "OcrReport",
    "REASON_FAILED",
    "REASON_GARBLED",
    "REASON_NO_TEXT",
    "REASON_SHORT",
    "SHORT_PAGE_GAIN",
    "SOURCE_EMPTY",
    "SOURCE_LABEL",
    "SOURCE_NATIVE",
    "SOURCE_OCR",
    "SOURCE_OCR_FAILED",
    "decide_page",
    "default_cache_dir",
    "merge_text",
    "parse_for_index",
    "parse_image_with_ocr",
    "parse_pdf_with_ocr",
]
