"""OCR 能力探测与显式降级。

## 为什么先做探测，而不是先装依赖

任务书把 OCR 列为 G2 能力，同时写明两条约束：OCR 是**可选组件**，
缺失时必须**明确降级**而不是静默失败。

打包体积与离线可用性是硬指标（安装包已 700 MB 量级），把一个需要下载
语言包、启动外部进程的引擎直接塞进主依赖，会让「装完就能用」变成
「装完还要联网下模型」。所以这里只做两件事：

1. **如实回答能不能用**（:func:`availability`）；
2. **能用就用，不能用就抛一个说人话的错**（:func:`recognize_file`）。

界面与逐页报告据此区分「这页是扫描页，可以 OCR」和「这页是扫描页，
但本机没装 OCR」——这两句话对用户的意义完全不同。

## 探测为什么不启动进程

``pytesseract.get_tesseract_version()`` 会 spawn 一个 ``tesseract`` 进程。
回归守卫禁止子进程，探测一跑测试就红，而且每次渲染页面都 spawn 一次
也没有必要。这里只查模块能否 import、``PATH`` 里有没有可执行文件，
两个动作都不产生进程。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

#: 图片型资料的扩展名。列表本身在 ``luojia.config``——上传入口也要用它，
#: 两处各写一份迟早会漂移（一处加了 .heic、另一处没加，用户就会看到
#: 「上传成功但解析说格式不支持」）。这里只做转发，保持旧名字可用。
from luojia.config import IMAGE_EXTENSIONS


class OcrUnavailable(RuntimeError):
    """本机没有可用的 OCR 引擎。消息面向用户，可直接展示。"""


@dataclass(frozen=True, slots=True)
class OcrStatus:
    available: bool
    engine: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"available": self.available, "engine": self.engine, "reason": self.reason}


def availability() -> OcrStatus:
    """本机能否做 OCR。纯探测，不启动任何进程。"""
    try:
        import pytesseract  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - 任何导入错误都只是「不可用」
        return OcrStatus(False, "", f"未安装 pytesseract（{type(exc).__name__}）")

    exe = shutil.which("tesseract")
    if not exe:
        return OcrStatus(
            False,
            "pytesseract",
            "已安装 pytesseract，但系统 PATH 里没有 tesseract 可执行文件",
        )
    return OcrStatus(True, "tesseract", f"可用：{exe}")


def recognize_file(path: str | Path, *, page_no: int | None = None, lang: str = "chi_sim+eng") -> str:
    """识别一页文本。``page_no`` 给了就按 PDF 页渲染，否则当图片读。

    不可用时抛 :class:`OcrUnavailable`——调用方必须把它当成「这一页没有文本」，
    **不能**吞掉后当作空字符串继续，否则用户会看到「索引成功但搜不到」。
    """
    status = availability()
    if not status.available:
        raise OcrUnavailable(f"本机未启用 OCR：{status.reason}。这一页仍是图片，未建立索引。")

    target = Path(path)
    if not target.exists():
        raise OcrUnavailable(f"原文件不存在：{target.name}")

    # 参数错误优先于依赖缺失：先告诉调用方「你没给页码」，而不是
    # 「OCR 依赖不完整」——后者会让人去查环境，而真正的问题在调用处。
    if page_no is None and target.suffix.lower() not in IMAGE_EXTENSIONS:
        raise OcrUnavailable("未指定页码，且这不是图片文件，无法判断要识别哪一页。")

    try:
        import pytesseract
        from PIL import Image
    except Exception as exc:  # noqa: BLE001
        raise OcrUnavailable(f"OCR 依赖不完整：{type(exc).__name__}") from exc

    if page_no is None:
        with Image.open(target) as image:
            return pytesseract.image_to_string(image, lang=lang)

    try:
        import pymupdf
    except ImportError:  # pragma: no cover - 依赖缺失时才走到
        try:
            import fitz as pymupdf  # type: ignore[no-redef]
        except ImportError as exc:
            raise OcrUnavailable("未安装 PyMuPDF，无法把 PDF 页渲染成图片") from exc

    with pymupdf.open(target) as pdf:
        if not 1 <= int(page_no) <= len(pdf):
            raise OcrUnavailable(f"页码超出范围：{page_no}/{len(pdf)}")
        page = pdf[int(page_no) - 1]
        pixmap = page.get_pixmap(dpi=200)
        image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
        try:
            return pytesseract.image_to_string(image, lang=lang)
        finally:
            image.close()


__all__ = ["IMAGE_EXTENSIONS", "OcrStatus", "OcrUnavailable", "availability", "recognize_file"]
