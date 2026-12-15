"""资料状态：把「用户看到的」和「实际能不能检索」对齐（Phase 5.2 G2.4）。

## 为什么要有这一层

一份资料在界面上可能同时处于好几种状态：文件已保存、正文已解析、某些页是
扫描页需要识别、识别正在跑、识别失败了两页、向量还没写完、后台任务挂了、
质量体检没做。这些事实分散在 ``documents`` 行、``quality_json``、``chunks``
和任务表里，界面上各写一处，就必然出现「任务中心显示完成，资料却搜不到」。

所以这里做**一次只读汇总**：把散落的事实收成一个 ``DocumentStatus``，
并给出唯一判决 ``retrievable``。界面只显示这个判决，不自己拼。

## 为什么 ``retrievable`` 必须由证据决定

「已索引」是 ``documents.status`` 说的，「能问答」要同时满足：
有片段、片段在库里、向量在索引里。少任何一条，用户提问就是空结果。
``index_state`` 参数由调用方传入向量侧的真实核对结果（``_document_index_state``），
本模块不 import chromadb——它要能在没有向量的环境里被测试。

## 为什么不做自动修复

这里只回答「现在是什么状态、卡在哪一步」，不重试、不重建、不改库。
自动修复会把「用户看到的状态」变成「系统偷偷做了什么」，比不做更糟。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

#: 状态的语气，界面按它选颜色。``muted`` 表示「正常但不必强调」。
TONE_OK = "ok"
TONE_WARN = "warn"
TONE_DANGER = "danger"
TONE_MUTED = "muted"

#: 任务状态里表示「还在跑」的几种。
RUNNING_STATES = frozenset({"waiting", "running", "retrying", "paused"})
#: 任务状态里表示「已经结束且没成功」的几种。
BAD_STATES = frozenset({"failed", "partial", "cancelled"})

_TASK_LABELS = {
    "waiting": "排队中",
    "running": "进行中",
    "retrying": "重试中",
    "paused": "已暂停",
    "partial": "部分完成",
    "failed": "失败",
    "cancelled": "已取消",
    "completed": "已完成",
}


@dataclass(slots=True)
class DocumentStatus:
    """一份资料的状态汇总。字段都是**事实**，不含推测。"""

    document_id: int
    filename: str = ""
    #: 解析出的片段数（0 表示没有可检索正文）
    chunk_count: int = 0
    page_count: int = 0
    #: ``documents.status`` 原值：pending / parsing / embedding / indexed / failed
    status: str = "pending"
    parsed: bool = False
    #: 有页面没有文字层，且这次没有跑过识别（或引擎不可用）
    ocr_needed: bool = False
    ocr_attempted: bool = False
    ocr_pages: list[int] = field(default_factory=list)
    ocr_failed_pages: list[int] = field(default_factory=list)
    ocr_empty_pages: list[int] = field(default_factory=list)
    ocr_unavailable: str = ""
    ocr_running: bool = False
    indexed: bool = False
    #: 有没有向量侧核对结果。False 时 ``retrievable`` 恒为 False（不做乐观猜测）
    vector_checked: bool = False
    #: 唯一判决：这份资料现在能不能用于问答
    retrievable: bool = False
    #: 不能问答时，卡在哪一步
    blocking_reason: str = ""
    task_state: str = ""
    task_note: str = ""
    task_error: str = ""
    quality_checked: bool = False
    quality_level: str = "good"
    quality_score: int = 100
    #: 给界面用的一句话摘要
    summary: str = ""
    #: 逐项明细：``(标签, 文本, 语气)``
    lines: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def task_failed(self) -> bool:
        return self.task_state in BAD_STATES

    def as_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.document_id,
            "filename": self.filename,
            "chunk_count": self.chunk_count,
            "page_count": self.page_count,
            "status": self.status,
            "parsed": self.parsed,
            "ocr_needed": self.ocr_needed,
            "ocr_attempted": self.ocr_attempted,
            "ocr_pages": list(self.ocr_pages),
            "ocr_failed_pages": list(self.ocr_failed_pages),
            "ocr_empty_pages": list(self.ocr_empty_pages),
            "ocr_running": self.ocr_running,
            "indexed": self.indexed,
            "vector_checked": self.vector_checked,
            "retrievable": self.retrievable,
            "blocking_reason": self.blocking_reason,
            "task_state": self.task_state,
            "task_error": self.task_error,
            "quality_checked": self.quality_checked,
            "quality_level": self.quality_level,
            "summary": self.summary,
            "lines": [list(x) for x in self.lines],
        }


def _payload(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _int_list(values: Iterable[Any]) -> list[int]:
    out: list[int] = []
    for value in values or []:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return sorted(out)


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    """``sqlite3.Row`` 与 ``Document`` 数据类都能取值。

    资料列表拿到的是数据类，详情页拿到的是 Row；两处都要能用，
    否则同一份资料在两个页面会显示成不同状态（一边「已索引」一边「尚未解析」）。
    """
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        value = getattr(row, key, default)
    return default if value is None else value


def _tasks_for(db: Any, document_ids: list[int]) -> dict[int, dict[str, Any]]:
    """一次取回这批资料的后台任务，键是 document_id。

    任务表可能没初始化（老数据目录、只读环境），那就当「没有任务」——
    状态里少一行「后台任务」，总比整页报错强。

    用 ``db.query`` 而不是 ``TaskStore``：后者会为了一次只读查询起一个
    后台线程并持有自己的连接，列表页每刷新一次就多一个线程，不划算。
    """
    if not document_ids:
        return {}
    keys = [f"ingest-{int(i)}" for i in document_ids]
    try:
        rows = db.query(
            "SELECT request_key, state, progress_note, error_text FROM task_runtime_tasks"
            " WHERE request_key IN (" + ",".join("?" for _ in keys) + ")",
            tuple(keys),
        )
    except Exception:  # noqa: BLE001 - 任务表不可用不该拖垮资料列表
        return {}
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        key = str(item.get("request_key") or "")
        if not key.startswith("ingest-"):
            continue
        try:
            out[int(key.split("-", 1)[1])] = item
        except (IndexError, ValueError):
            continue
    return out


def describe(
    db: Any,
    document: Any,
    *,
    index_state: str | None = None,
    task: Mapping[str, Any] | None = None,
) -> DocumentStatus:
    """汇总一份资料的状态。

    ``index_state`` 是向量侧核对结果（``_document_index_state`` 的返回值）。
    **不传表示「没有向量侧证据」**，此时不会宣称「可以用于问答」——只说
    「已建立索引」。宁可少说一句，也不能在没有证据时给出乐观结论。
    """
    document_id = int(_row_get(document, "id", 0) or 0)
    payload = _payload(str(_row_get(document, "quality_json", "{}") or "{}"))
    ocr = payload.get("ocr") if isinstance(payload.get("ocr"), dict) else {}
    status = str(_row_get(document, "status", "pending") or "pending")
    chunk_count = int(_row_get(document, "chunk_count", 0) or 0)
    page_count = int(_row_get(document, "page_count", 0) or 0)

    st = DocumentStatus(
        document_id=document_id,
        filename=str(_row_get(document, "filename", "") or ""),
        chunk_count=chunk_count,
        page_count=page_count,
        status=status,
        parsed=chunk_count > 0 or status == "indexed",
        ocr_attempted=bool(ocr.get("attempted")),
        ocr_pages=_int_list(ocr.get("ocr_pages") or []),
        ocr_failed_pages=_int_list(ocr.get("failed_pages") or []),
        ocr_empty_pages=_int_list(ocr.get("empty_pages") or []),
        ocr_unavailable=str(ocr.get("unavailable") or ""),
        # 与 Document.quality_checked 同口径：quality_json 非空才算体检过。
        # 不能用列/属性读——Row 没有这个属性，会静默把「已体检」判成「未检查」。
        quality_checked=bool(payload),
        quality_level=str(_row_get(document, "quality_level", "good") or "good"),
        quality_score=int(_row_get(document, "quality_score", 100) or 100),
    )

    # ---- 后台任务
    if task is None:
        task = _tasks_for(db, [document_id]).get(document_id)
    if task:
        st.task_state = str(task.get("state") or "")
        st.task_note = str(task.get("progress_note") or "")
        st.task_error = str(task.get("error_text") or "")
        # 识别正在跑：进度文案由 handlers 的 ``_STAGE_LABEL`` 拼出来，
        # 形如「OCR 识别 3/10」。只认这个前缀，不靠时间窗猜。
        st.ocr_running = st.task_state in RUNNING_STATES and st.task_note.startswith("OCR 识别")

    # ---- 是否需要识别但还没做
    # 有页面既没有原生文字、也没有识别结果，且这次没跑过识别 → 需要识别。
    st.ocr_needed = bool(
        not st.ocr_attempted
        and (st.ocr_failed_pages or st.ocr_empty_pages or _int_list(payload.get("failed_pages") or []))
    )

    # ---- 索引与可问答
    st.indexed = status == "indexed"
    st.vector_checked = index_state is not None
    if not st.vector_checked:
        # 没有向量侧证据：只报「已索引 / 未索引」，不替用户判断能不能问答。
        st.retrievable = False
        st.blocking_reason = "" if st.indexed else "尚未建立索引"
    elif st.indexed and chunk_count > 0 and index_state in ("", "可以用于问答"):
        st.retrievable = True
    elif status == "failed":
        st.blocking_reason = "索引失败"
    elif status in ("parsing", "embedding"):
        st.blocking_reason = "索引进行中"
    elif not st.indexed:
        st.blocking_reason = "尚未建立索引"
    elif chunk_count <= 0:
        st.blocking_reason = "没有任何片段"
    else:
        st.blocking_reason = index_state or "索引未完成"

    st.lines = _lines(st)
    st.summary = _summary(st)
    return st


def _lines(st: DocumentStatus) -> list[tuple[str, str, str]]:
    lines: list[tuple[str, str, str]] = []

    # 解析
    if st.status == "failed":
        lines.append(("解析", "失败", TONE_DANGER))
    elif st.parsed:
        lines.append(("解析", f"已解析 · {st.chunk_count} 个片段", TONE_OK))
    elif st.status in ("parsing", "embedding"):
        lines.append(("解析", "正在处理", TONE_MUTED))
    else:
        lines.append(("解析", "尚未解析", TONE_WARN))

    # OCR
    if st.ocr_running:
        lines.append(("正文来源", "OCR 识别中", TONE_MUTED))
    elif st.ocr_attempted and st.ocr_pages and not st.ocr_failed_pages:
        lines.append(("正文来源", f"OCR 识别 {len(st.ocr_pages)} 页", TONE_OK))
    elif st.ocr_attempted and st.ocr_pages and st.ocr_failed_pages:
        lines.append(
            (
                "正文来源",
                f"OCR 识别 {len(st.ocr_pages)} 页 · 失败 {len(st.ocr_failed_pages)} 页",
                TONE_DANGER,
            )
        )
    elif st.ocr_attempted and st.ocr_failed_pages:
        lines.append(("正文来源", f"OCR 识别失败 {len(st.ocr_failed_pages)} 页", TONE_DANGER))
    elif st.ocr_needed:
        reason = "本机没有识别引擎" if st.ocr_unavailable else "尚未识别"
        lines.append(("正文来源", f"有页面没有文字层，{reason}", TONE_WARN))
    else:
        lines.append(("正文来源", "原生文本", TONE_MUTED))

    # 索引
    if st.retrievable:
        lines.append(("检索", "可以用于问答", TONE_OK))
    elif st.indexed and st.chunk_count <= 0:
        # 「索引完成」但一个片段都没有：任务成功 ≠ 搜得到。
        lines.append(("检索", "已建立索引，但没有片段", TONE_DANGER))
    elif not st.vector_checked and st.indexed:
        # 没有向量证据时只说事实，不宣称可问答
        lines.append(("检索", "已建立索引（向量未核对）", TONE_MUTED))
    else:
        lines.append(("检索", st.blocking_reason or "不可问答", TONE_DANGER))

    # 后台任务
    if st.task_state and st.task_state != "completed":
        label = _TASK_LABELS.get(st.task_state, st.task_state)
        if st.task_failed:
            detail = st.task_error or st.task_note or ""
            lines.append(("后台任务", f"{label}" + (f"：{detail}" if detail else ""), TONE_DANGER))
        else:
            lines.append(("后台任务", f"{label}" + (f"：{st.task_note}" if st.task_note else ""), TONE_MUTED))

    # 质量
    if not st.quality_checked:
        lines.append(("质量体检", "未检查", TONE_MUTED))
    else:
        label = {"good": "良好", "fair": "有瑕疵", "poor": "较差"}.get(st.quality_level, st.quality_level)
        tone = {"good": TONE_OK, "fair": TONE_WARN, "poor": TONE_DANGER}.get(st.quality_level, TONE_MUTED)
        lines.append(("质量体检", f"{label} · {st.quality_score} 分", tone))
    return lines


def _summary(st: DocumentStatus) -> str:
    """一行摘要：先说能不能用，再说为什么，最后补一句来源。"""
    if st.retrievable:
        head = "可以用于问答"
    elif st.indexed and st.chunk_count <= 0:
        head = "已建立索引，但没有片段"
    elif not st.vector_checked and st.indexed:
        head = "已建立索引"
    else:
        head = st.blocking_reason or "不可问答"
    extras: list[str] = []
    if st.ocr_running:
        extras.append("正在识别")
    elif st.ocr_attempted and st.ocr_pages:
        extras.append(f"OCR {len(st.ocr_pages)} 页")
        if st.ocr_failed_pages:
            extras.append(f"识别失败 {len(st.ocr_failed_pages)} 页")
    elif st.ocr_needed:
        extras.append("有页面未识别")
    if st.task_failed:
        extras.append("后台任务失败")
    return head + (" · " + " · ".join(extras) if extras else "")


def describe_many(
    db: Any,
    documents: Iterable[Any],
    *,
    index_state_of: Any = None,
) -> list[DocumentStatus]:
    """批量汇总：任务只查一次，避免列表页每行都开一次库连接。"""
    rows = list(documents)
    ids = [int(_row_get(d, "id", 0) or 0) for d in rows]
    tasks = _tasks_for(db, [i for i in ids if i])
    out: list[DocumentStatus] = []
    for document, identifier in zip(rows, ids):
        state: str | None = None
        if index_state_of is not None:
            try:
                state = str(index_state_of(document) or "")
            except Exception:  # noqa: BLE001 - 向量核对失败按「未完成」处理
                state = "索引暂不可用"
        out.append(
            describe(db, document, index_state=state, task=tasks.get(identifier))
        )
    return out


__all__ = [
    "BAD_STATES",
    "DocumentStatus",
    "RUNNING_STATES",
    "TONE_DANGER",
    "TONE_MUTED",
    "TONE_OK",
    "TONE_WARN",
    "describe",
    "describe_many",
]
