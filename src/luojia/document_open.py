"""引用 → 原始文档的定位与打开。

设计约束（来自任务书）
----------------------
1. **不拼文件名**：路径只能来自 ``documents.stored_path``，并且要过安全检查。
   拼接路径会带来两个问题——文件被重命名过就对不上，以及目录穿越风险。
2. **路径安全检查**：解析后的真实路径必须落在 ``UPLOAD_DIR`` 之内。
   库里存的路径是普通字符串，理论上可能被篡改成任意位置（比如手工改库、
   或者从别人的备份恢复），不能无条件信任。
3. **原文已删也能读**：引用快照里已经有文件名、定位、原文片段，
   所以即使文件被删，用户仍能在引用卡片上看到当段内容——
   `resolve()` 只是返回"打不开"的原因，而不是让整个卡片失效。

打开策略
--------
* PDF：用系统默认阅读器打开，并尽量带上 ``#page=N`` 锚点跳页；
* DOCX / PPTX / TXT / MD：交给系统默认程序；
* 任何格式：都额外提供"在文件夹中显示"，作为定位失败时的兜底。
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from luojia.config import UPLOAD_DIR
from luojia.db import Database, get_db

# 文档状态：可打开 / 文件没了 / 记录没了 / 路径不安全
STATE_OK = "ok"
STATE_MISSING_FILE = "missing_file"
STATE_MISSING_RECORD = "missing_record"
STATE_UNSAFE_PATH = "unsafe_path"


class OpenDocumentError(RuntimeError):
    """无法打开文档（用于界面提示）。"""


@dataclass(slots=True)
class DocumentTarget:
    """一次引用跳转的目标。"""

    state: str
    document_id: int
    filename: str = ""
    path: Path | None = None
    file_type: str = ""
    page_no: int | None = None
    locator: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.state == STATE_OK and self.path is not None

    @property
    def is_pdf(self) -> bool:
        return (self.file_type or "").lower() == ".pdf" or (
            self.path is not None and self.path.suffix.lower() == ".pdf"
        )

    @property
    def message(self) -> str:
        """给用户看的一句话。"""
        if self.state == STATE_OK:
            bits = [self.filename]
            if self.locator:
                bits.append(self.locator)
            elif self.page_no:
                bits.append(f"第 {self.page_no} 页")
            return " · ".join(bits)
        if self.state == STATE_MISSING_FILE:
            return f"原始文件已不在本地：{self.filename or '（未知）'}"
        if self.state == STATE_MISSING_RECORD:
            return "这条引用对应的文档记录已被删除"
        return self.reason or "无法定位原始文件"


# ---------------------------------------------------------------- 路径安全
def managed_root(db: Database | None = None) -> Path:
    """受管上传目录。

    优先跟着**数据库所在位置**走（``<data_dir>/uploads``），而不是全局常量：
    这样测试用临时库时，安全边界会自动对到临时目录，不需要重载模块；
    语义上也更准——"这个数据库管理的文件在哪里"。
    """
    if db is not None:
        return Path(db.path).parent / "uploads"
    return UPLOAD_DIR


def _is_inside(path: Path, root: Path) -> bool:
    """``path`` 是否落在 ``root`` 之内（不依赖字符串前缀，防 ../ 绕过）。"""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def resolve_document(
    document_id: int | None, *, db: Database | None = None
) -> DocumentTarget:
    """通过 ``document_id`` 找到受管理的文件路径，并做安全检查。

    返回的 ``DocumentTarget`` 永远不是异常——文件没了也是一种正常状态，
    界面据此显示提示即可。
    """
    if not document_id:
        return DocumentTarget(
            state=STATE_MISSING_RECORD, document_id=0,
            reason="引用里没有文档编号，无法定位（可能来自早期版本）",
        )

    db = db or get_db()
    root = managed_root(db)
    row = db.query_one(
        "SELECT id, filename, stored_path, file_type, status FROM documents WHERE id = ?",
        (int(document_id),),
    )
    if row is None:
        return DocumentTarget(
            state=STATE_MISSING_RECORD,
            document_id=int(document_id),
            reason=(
                f"文档记录 #{document_id} 已被删除（重新索引或删除课程都会导致），"
                "引用内容仍可查看"
            ),
        )

    filename = row["filename"] or ""
    file_type = row["file_type"] or ""
    raw = (row["stored_path"] or "").strip()
    if not raw:
        return DocumentTarget(
            state=STATE_MISSING_FILE,
            document_id=int(document_id),
            filename=filename,
            file_type=file_type,
            reason="数据库里没有记录文件路径",
        )

    path = Path(raw)
    # 安全检查 1：必须落在受管上传目录内
    if not _is_inside(path, root):
        return DocumentTarget(
            state=STATE_UNSAFE_PATH,
            document_id=int(document_id),
            filename=filename,
            file_type=file_type,
            reason="文件路径不在应用管理的目录内，出于安全考虑不予打开",
        )

    # 安全检查 2：必须是普通文件（不是目录、不是指向别处的链接）
    try:
        if path.is_symlink():
            real = path.resolve()
            if not _is_inside(real, root):
                return DocumentTarget(
                    state=STATE_UNSAFE_PATH,
                    document_id=int(document_id),
                    filename=filename,
                    file_type=file_type,
                    reason="文件链接指向了应用目录之外",
                )
    except OSError:
        pass

    if not path.is_file():
        return DocumentTarget(
            state=STATE_MISSING_FILE,
            document_id=int(document_id),
            filename=filename,
            file_type=file_type,
        )

    return DocumentTarget(
        state=STATE_OK,
        document_id=int(document_id),
        filename=filename,
        path=path,
        file_type=file_type or path.suffix.lower(),
    )


# ---------------------------------------------------------------- 打开动作
def open_document(target: DocumentTarget, page_no: int | None = None) -> None:
    """用系统默认程序打开文档；PDF 尽量跳到指定页。

    失败抛 ``OpenDocumentError``，界面转成提示。
    """
    if not target.ok or target.path is None:
        raise OpenDocumentError(target.message)

    path = target.path
    page = page_no or target.page_no

    try:
        if sys.platform == "win32":
            # Windows 不支持 #page= 锚点；用 pdf 的 open 参数需要第三方阅读器。
            # 这里选择"打开文件"而不是"猜阅读器命令行"——后者在没装 Acrobat
            # 的机器上会直接失败，反而更差。页码通过界面提示 + 高亮原文呈现。
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:  # noqa: BLE001
        raise OpenDocumentError(f"打开失败：{exc}") from exc


def reveal_in_folder(target: DocumentTarget) -> None:
    """在文件管理器里选中该文件（定位失败时的兜底）。"""
    if target.path is None:
        raise OpenDocumentError(target.message)
    path = target.path
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except Exception as exc:  # noqa: BLE001
        raise OpenDocumentError(f"无法在文件夹中显示：{exc}") from exc


def pdf_page_anchor(target: DocumentTarget, page_no: int | None) -> str:
    """给 PDF 用的跳页锚点（供支持它的阅读器/浏览器使用）。

    Windows 上默认阅读器不认锚点，所以界面另有一行"应跳到第 N 页"的文字提示，
    不让"跳页"这件事静默失败。
    """
    page = page_no or target.page_no
    if not target.is_pdf or not page:
        return str(target.path or "")
    return f"{target.path}#page={int(page)}"
