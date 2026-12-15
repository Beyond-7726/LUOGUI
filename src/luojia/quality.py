"""文档质量诊断：找出「解析出来了，但内容不能用来回答」的资料。

为什么需要它
------------
Phase 4.2.2 的实验暴露了一个比阈值更根本的问题：**资料外问题被误接受
（4/6 道），最高的那条相似度 0.5585**。逐个看命中的片段，原因分成三类：

1. **公式/表格结构被破坏**：线代试卷里的矩阵被 PDF 提取成
   ``1 2 3 4 α α α α = A`` 这样的碎片。这种文本汉字极少、单字符 token 占绝对
   多数，但 .** 和任何问题的余弦都偏高——它"谁也不像，所以像所有人"**。
2. **乱码/私用区字符**：字体嵌入有问题时 PyMuPDF 会吐出 ``\ufffd`` 或
   私用区字符（U+E000-U+F8FF），既检索不到也没法读。
3. **操作性文本**（安装步骤、报错对照表）：语义上和"怎么做某事"高度相似，
   但它教的是装软件，不是课程知识。

本模块**只做诊断，不改写内容**。发现问题就如实报给用户，让用户决定
要不要重新上传清晰版——这比悄悄过滤掉片段更诚实：过滤掉之后用户会以为
"资料里没有"，其实是他传的资料本来就坏了。

设计原则
--------
* **不依赖任何词表**：全部用统计特征（字符类别占比、token 长度分布、
  汉字连续段长度）。课程资料涵盖文史理工，任何词表都会在某个学科上失灵。
* **可解释**：每个问题都给出"哪一段、什么现象、怎么修"，而不是一个分数。
* **零误伤优先**：诊断结论只影响"提示用户"，不影响"是否检索"。真正影响
  检索的那一小步（灰区锚定）走的是另一条路径，见 ``retrieval.anchor_gate``。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

# 汉字（含扩展 A 区）
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_ALNUM = re.compile(r"[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff]")
_WS = re.compile(r"\s+")

# 乱码的几种典型形态
_REPLACEMENT = "\ufffd"                       # U+FFFD 替换字符
_PUA = re.compile(r"[\ue000-\uf8ff]")         # 私用区：字体缺字时的填充
_MOJIBAKE = re.compile(r"(?:[ÃÂ][\x80-\xbf]){2,}")  # UTF-8 被当 latin-1 读


@dataclass(slots=True)
class ChunkQuality:
    """单个片段的体检结果。"""

    chunk_index: int
    locator: str
    char_count: int
    one_token_ratio: float = 0.0     # 单字符 token 占比
    avg_token_len: float = 0.0       # 平均 token 长度
    cjk_ratio: float = 0.0           # 汉字占非空白字符的比例
    cjk_run_avg: float = 0.0         # 汉字连续段平均长度
    garbage_ratio: float = 0.0       # 乱码字符占比
    flags: list[str] = field(default_factory=list)
    excerpt: str = ""

    @property
    def is_fragment(self) -> bool:
        """结构被破坏的公式/表格碎片。"""
        return "formula_fragment" in self.flags

    @property
    def is_garbage(self) -> bool:
        return "garbled" in self.flags

    def to_dict(self) -> dict:
        return {
            "chunk_index": self.chunk_index,
            "locator": self.locator,
            "char_count": self.char_count,
            "one_token_ratio": round(self.one_token_ratio, 3),
            "avg_token_len": round(self.avg_token_len, 2),
            "cjk_ratio": round(self.cjk_ratio, 3),
            "garbage_ratio": round(self.garbage_ratio, 3),
            "flags": list(self.flags),
            "excerpt": self.excerpt,
        }


# 问题代码 → (严重度, 给人看的一句话, 怎么处理)
ISSUE_LABELS: dict[str, tuple[str, str, str]] = {
    "formula_fragment": (
        "warn",
        "公式或表格的结构被打散",
        "PDF 里的矩阵、分式被提取成一堆单字符和符号。"
        "这类片段几乎不含可用文字，检索质量差。建议改用有文字层的版本，"
        "或把关键公式另行整理成文字说明再上传。",
    ),
    "garbled": (
        "error",
        "存在乱码字符",
        "文中混有替换字符或私用区字符（常见于字体嵌入异常的 PDF）。"
        "这些位置的内容既搜不到也读不了，建议换一份导出正常的文件。",
    ),
    "low_text": (
        "warn",
        "几乎不含汉字",
        "整篇汉字占比很低，可能是纯英文资料，也可能是扫描件只识别出零散字符。"
        "如果是后者，建议先做 OCR 再上传。",
    ),
    "sparse_pages": (
        "warn",
        "多数页面没提取到文字",
        "超过一半的页面是空的，很可能是图片页。这些页的内容当前无法被检索。",
    ),
    "too_short": (
        "info",
        "片段过短",
        "有片段只有几十个字，信息量偏低，容易在检索里占位但没有实质内容。",
    ),
    "no_heading": (
        "info",
        "没有章节结构",
        "文档未使用标题样式，已按整篇切分，引用时的位置信息会比较粗。",
    ),
    "scanned": (
        "error",
        "疑似扫描件",
        "整篇几乎没有可提取的文本层，需要先 OCR 才能使用。",
    ),
    "ocr_pages": (
        "info",
        "部分页面由 OCR 识别",
        "这些页原本没有文字层，正文来自图片识别。文字可能有错字或漏行，"
        "引用时请对照原文件核对；这不影响其余页面的原生文本。",
    ),
    "ocr_failed": (
        "error",
        "有页面 OCR 识别失败",
        "这些页既没有文字层，识别也没有得到可用文字，当前**搜不到**它们的内容。"
        "可以换更清晰的扫描件重新索引，或先把这几页单独转成可搜索 PDF。",
    ),
    "ocr_unavailable": (
        "warn",
        "有页面需要 OCR 但本机不可用",
        "这些页没有文字层，而本机没有可用的 OCR 引擎，所以没有进入索引。"
        "安装 OCR 引擎后重新索引即可补上。",
    ),
}


@dataclass(slots=True)
class DocumentQuality:
    """一份文档的完整体检报告。"""

    score: int = 100                       # 0-100，越高越好用
    issues: list[str] = field(default_factory=list)
    chunk_reports: list[ChunkQuality] = field(default_factory=list)
    total_chunks: int = 0
    bad_chunks: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def level(self) -> str:
        """usage level：good / fair / poor。

        分三档而不是给连续的分数，是因为用户能据此判断"要不要处理"。
        """
        if self.score >= 85:
            return "good"
        if self.score >= 60:
            return "fair"
        return "poor"

    @property
    def level_label(self) -> str:
        return {"good": "可用", "fair": "有瑕疵", "poor": "质量较差"}[self.level]

    @property
    def bad_ratio(self) -> float:
        return self.bad_chunks / self.total_chunks if self.total_chunks else 0.0

    def advice(self) -> list[str]:
        """按出现的问题给出可操作建议（去重保序）。"""
        out: list[str] = []
        for code in self.issues:
            label = ISSUE_LABELS.get(code)
            if label and label[2] not in out:
                out.append(label[2])
        return out

    def label_of(self, code: str) -> str:
        item = ISSUE_LABELS.get(code)
        return item[1] if item else code

    def severity_of(self, code: str) -> str:
        item = ISSUE_LABELS.get(code)
        return item[0] if item else "info"

    def to_dict(self) -> dict:
        return {
            "score": self.score,
            "level": self.level,
            "issues": list(self.issues),
            "total_chunks": self.total_chunks,
            "bad_chunks": self.bad_chunks,
            "bad_ratio": round(self.bad_ratio, 3),
            "notes": list(self.notes),
            "chunks": [c.to_dict() for c in self.chunk_reports],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DocumentQuality":
        q = cls(
            score=int(data.get("score") or 100),
            issues=list(data.get("issues") or []),
            total_chunks=int(data.get("total_chunks") or 0),
            bad_chunks=int(data.get("bad_chunks") or 0),
            notes=list(data.get("notes") or []),
        )
        for item in data.get("chunks") or []:
            q.chunk_reports.append(
                ChunkQuality(
                    chunk_index=int(item.get("chunk_index") or 0),
                    locator=item.get("locator") or "",
                    char_count=int(item.get("char_count") or 0),
                    one_token_ratio=float(item.get("one_token_ratio") or 0.0),
                    avg_token_len=float(item.get("avg_token_len") or 0.0),
                    cjk_ratio=float(item.get("cjk_ratio") or 0.0),
                    garbage_ratio=float(item.get("garbage_ratio") or 0.0),
                    flags=list(item.get("flags") or []),
                    excerpt=item.get("excerpt") or "",
                )
            )
        return q


# ---------------------------------------------------------------- 特征
def measure(text: str) -> dict:
    """算一个片段的统计特征。纯函数，好测。"""
    text = text or ""
    tokens = text.split()
    n_tok = len(tokens) or 1
    one = sum(1 for t in tokens if len(t) == 1) / n_tok
    avg_len = sum(len(t) for t in tokens) / n_tok

    body = _WS.sub("", text)
    n_body = len(body) or 1
    cjk_ratio = len(_CJK.findall(body)) / n_body

    runs = _CJK_RUN.findall(text)
    run_avg = sum(len(r) for r in runs) / len(runs) if runs else 0.0

    garbage = body.count(_REPLACEMENT) + len(_PUA.findall(body))
    garbage += sum(len(m) for m in _MOJIBAKE.findall(body))
    return {
        "one_token_ratio": one,
        "avg_token_len": avg_len,
        "cjk_ratio": cjk_ratio,
        "cjk_run_avg": run_avg,
        "garbage_ratio": garbage / n_body,
        "token_count": len(tokens),
        "char_count": len(text),
    }


# 碎片判定阈值（来自 Phase 4.2.3 实测，见 docs/Phase4.2.3_实验报告.md）
FRAGMENT_ONE_TOKEN = 0.60     # 单字符 token 占比
FRAGMENT_AVG_LEN = 3.00       # 平均 token 长度
GARBLED_RATIO = 0.02          # 乱码字符超过 2% 就算有问题
LOW_CJK_RATIO = 0.10          # 汉字占比低于 10% 视为几乎不含中文
TOO_SHORT_CHARS = 80          # 短于这个长度算信息量偏低


def is_formula_fragment(text: str) -> bool:
    """结构被破坏的公式/表格碎片。

    两个条件**同时**成立才判：单字符 token 占多数，且平均 token 极短。
    只满足一个的不算——英文长文、代码块会满足前者但不满足后者。
    """
    m = measure(text)
    return (
        m["one_token_ratio"] >= FRAGMENT_ONE_TOKEN
        and m["avg_token_len"] <= FRAGMENT_AVG_LEN
        and m["char_count"] >= 20      # 太短的另行按 too_short 处理
    )


def has_garbled(text: str) -> bool:
    return measure(text)["garbage_ratio"] >= GARBLED_RATIO


def _excerpt(text: str, width: int = 120) -> str:
    one_line = _WS.sub(" ", text or "").strip()
    return one_line if len(one_line) <= width else one_line[:width] + "…"


# ---------------------------------------------------------------- 体检
def inspect_chunks(
    contents: list[str],
    *,
    locators: list[str] | None = None,
) -> list[ChunkQuality]:
    """逐片段体检。"""
    reports: list[ChunkQuality] = []
    for i, text in enumerate(contents):
        m = measure(text)
        flags: list[str] = []
        if (
            m["one_token_ratio"] >= FRAGMENT_ONE_TOKEN
            and m["avg_token_len"] <= FRAGMENT_AVG_LEN
            and m["char_count"] >= 20
        ):
            flags.append("formula_fragment")
        if m["garbage_ratio"] >= GARBLED_RATIO:
            flags.append("garbled")
        if m["char_count"] < TOO_SHORT_CHARS:
            flags.append("too_short")

        reports.append(
            ChunkQuality(
                chunk_index=i,
                locator=(locators[i] if locators and i < len(locators) else ""),
                char_count=m["char_count"],
                one_token_ratio=m["one_token_ratio"],
                avg_token_len=m["avg_token_len"],
                cjk_ratio=m["cjk_ratio"],
                cjk_run_avg=m["cjk_run_avg"],
                garbage_ratio=m["garbage_ratio"],
                flags=flags,
                excerpt=_excerpt(text),
            )
        )
    return reports


def diagnose(
    contents: list[str],
    *,
    locators: list[str] | None = None,
    page_count: int = 0,
    section_count: int = 0,
    parse_warnings: list[str] | None = None,
) -> DocumentQuality:
    """对一份已切分的文档做整体体检。

    ``contents`` 是切分后的片段正文，``page_count`` / ``section_count``
    来自解析结果，用来判断「空页比例」和「有无章节结构」。
    """
    q = DocumentQuality()
    q.total_chunks = len(contents)
    q.chunk_reports = inspect_chunks(contents, locators=locators)

    total_chars = sum(len(c) for c in contents) or 1
    cjk_chars = sum(len(_CJK.findall(c)) for c in contents)
    overall_cjk = cjk_chars / total_chars

    bad = [r for r in q.chunk_reports if r.is_fragment or r.is_garbage]
    q.bad_chunks = len(bad)

    # ---- 逐项判定，扣分与标签一起产生
    penalty = 0

    frag = [r for r in q.chunk_reports if r.is_fragment]
    if frag:
        ratio = len(frag) / q.total_chunks
        q.issues.append("formula_fragment")
        # 比例越高扣得越多，但封顶 40 分：即使全是碎片也留 60 分档的余地，
        # 因为用户可能确实需要这份资料，只是需要知道它的问题。
        penalty += min(40, int(round(ratio * 80)))

    garbled = [r for r in q.chunk_reports if r.is_garbage]
    if garbled:
        ratio = len(garbled) / q.total_chunks
        q.issues.append("garbled")
        penalty += min(35, int(round(ratio * 100)))

    if q.total_chunks and overall_cjk < LOW_CJK_RATIO:
        q.issues.append("low_text")
        penalty += 10

    short = [r for r in q.chunk_reports if "too_short" in r.flags]
    if short and len(short) / max(1, q.total_chunks) >= 0.3:
        q.issues.append("too_short")
        penalty += 5

    if page_count >= 4 and section_count and section_count < page_count * 0.3:
        q.issues.append("sparse_pages")
        penalty += 10

    if section_count == 0 and q.total_chunks > 1:
        q.issues.append("no_heading")
        penalty += 3

    for warning in parse_warnings or []:
        if "OCR" in warning or "扫描" in warning:
            if "scanned" not in q.issues:
                q.issues.append("scanned")
                penalty += 20

    q.score = max(0, min(100, 100 - penalty))

    # ---- 人话总结
    if q.total_chunks:
        q.notes.append(
            f"共 {q.total_chunks} 个片段，其中 {q.bad_chunks} 个存在结构或编码问题"
            f"（{q.bad_chunks / q.total_chunks:.0%}）。"
            if q.bad_chunks
            else f"共 {q.total_chunks} 个片段，未发现结构或编码问题。"
        )
    if frag:
        q.notes.append(
            f"{len(frag)} 个片段是公式/表格碎片，典型形态如："
            f"「{frag[0].excerpt[:60]}」"
        )
    if garbled:
        q.notes.append(
            f"{len(garbled)} 个片段含乱码，典型位置：{garbled[0].locator or '未知'}"
        )

    return q


def apply_ocr(
    q: DocumentQuality,
    *,
    recognized: int = 0,
    failed: Iterable[int] = (),
    empty: int = 0,
    unavailable: str = "",
) -> DocumentQuality:
    """把「OCR 实际做了什么」并进体检结论（Phase 5.2 G2.2）。

    为什么不放在 :func:`diagnose` 里：诊断只看切分后的文本，它无法知道
    某一段文字是原生提取的还是识别来的——识别出来的字看起来和原生字一样。
    这两件事必须由索引流水线告诉它。

    **失败必须扣分并留问题码**：一页既没有文字层、识别也没拿到字，
    那页内容就是搜不到。若只写一条 note，列表页仍显示「可用」，
    用户会以为整份都进来了——这正是任务书禁止的「静默成功」。
    """
    failed_pages = sorted({int(p) for p in failed if str(p).isdigit() or isinstance(p, int)})

    if recognized:
        if "ocr_pages" not in q.issues:
            q.issues.append("ocr_pages")
        # 只写「事实」（几页、什么来源），「可能有错字、引用要核对」这类
        # 提示归 ISSUE_LABELS 的建议文案，两边都写就是同一句话说两遍。
        q.notes.append(f"{recognized} 页没有文字层，正文来自 OCR 识别。")

    if failed_pages:
        if "ocr_failed" not in q.issues:
            q.issues.append("ocr_failed")
        # 每页 4 分、封顶 20 分：一页失败就已经是「有瑕疵」，
        # 但也不能因为三页扫描件没识别出来就把整份 300 页的资料判成不可用。
        q.score = max(0, q.score - min(20, 4 * len(failed_pages)))
        # 分档是给用户判断「要不要处理」用的。整份 300 页里有 3 页没进来，
        # 只扣 12 分仍然是「可用」，列表页一片绿——那就是静默成功。
        # 所以只要有页缺失，档位至少降到「有瑕疵」（< 85）。
        q.score = min(q.score, 84)
        shown = "、".join(f"第 {p} 页" for p in failed_pages[:8])
        more = f" 等 {len(failed_pages)} 页" if len(failed_pages) > 8 else ""
        q.notes.append(f"{shown}{more} 识别失败，这些页的内容当前搜不到。")

    if unavailable and empty:
        if "ocr_unavailable" not in q.issues:
            q.issues.append("ocr_unavailable")
        q.score = min(max(0, q.score - 10), 84)
        q.notes.append(
            f"本机没有可用的 OCR 引擎（{unavailable}），{empty} 页没有文字层的内容未进入索引。"
        )

    return q


# ---------------------------------------------------------------- 便捷
def is_usable(quality: DocumentQuality | None) -> bool:
    """这份资料是否还值得用来回答问题。

    只有出现严重问题（乱码占比高、扫描件、几乎无文字）才判不可用。
    公式碎片虽然降低检索质量，但里面往往还是有知识点的，不能一刀切禁掉。
    """
    if quality is None:
        return True
    return quality.level != "poor"


def flag_summary(quality: DocumentQuality) -> str:
    """一行摘要，给列表页用。"""
    if not quality.issues:
        return "正常"
    names = [quality.label_of(c) for c in quality.issues]
    return "、".join(names[:3]) + ("…" if len(names) > 3 else "")


def normalize_display(text: str) -> str:
    """把不可打印字符换成可见占位，供界面展示乱码片段。

    直接 render 私用区字符会让界面出现空白方框，看不出问题在哪。
    """
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\t"):
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat in ("Co", "Cn", "Cs") or ch == _REPLACEMENT:
            out.append("□")
        else:
            out.append(ch)
    return "".join(out)
