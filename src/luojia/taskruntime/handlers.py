"""内置任务类型。

G1.2 只注册两个：``ingest``（真实业务）与 ``selftest``（自检）。
G2 的解析/OCR、G3 的发现、G4 的学习、G5 的研究在各自批次里注册自己的类型，
**不在这里堆**——否则这个文件会长成一个新的 ``pages/``。

## 为什么 ingest 只有三步

``IndexingPipeline.index_document`` 是一体的（解析 → 切分 → 嵌入 → 写入），
把内部拆成独立步骤要改 indexing 的实现，回归面太大（设计文档 §1.7：
「内部逻辑不动——减少回归面」）。

所以步骤按**可观测的阶段**划，而不是按内部函数划：

1. 检查文档 —— 便宜、快，失败能立刻说清原因（文件丢了 / 已被删 / 已在索引）
2. 解析与索引 —— 重活，不可拆
3. 校验索引 —— 独立复核，能发现「索引函数说成功但库里没数据」

第 3 步不是冗余：``index_document`` 返回 ``chunk_count`` 是它自己算的，
和库里真实的行数是两件事。校验步骤自己去查库，是独立尺子。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from luojia.taskruntime import engine
from luojia.taskruntime.engine import Context, Step, TaskPlan

#: 进度阶段的中文名。``stage`` 来自 ``indexing._notify`` 的约定，
#: 界面与任务中心都按这张表显示，避免两处各写一套措辞。
_STAGE_LABEL = {
    "parse": "解析",
    "ocr": "OCR 识别",
    "embed": "向量化",
    "index": "写入索引",
    "done": "完成",
}

#: 同一阶段两次进度之间至少隔这么久。OCR 一页可能要几秒，
#: 每页都写一次库会让任务表被进度刷满，而用户看不出差别。
_PROGRESS_MIN_SECONDS = 1.0


def _ingest_plan(payload: dict[str, Any]) -> TaskPlan:
    document_id = int(payload.get("document_id") or 0)

    def check(ctx: Context) -> dict[str, Any]:
        from luojia.db import get_db

        db = get_db()
        row = db.query_one(
            "SELECT id, filename, stored_path, course_id FROM documents WHERE id=?",
            (document_id,),
        )
        if row is None:
            raise engine.StepFailed(f"文档 {document_id} 不存在（可能已被删除）")
        path = Path(str(row["stored_path"]))
        if not path.is_file():
            raise engine.StepFailed(f"原文件已丢失：{row['filename']}")
        ctx.note(f"准备索引《{row['filename']}》")
        return {
            "document_id": document_id,
            "filename": str(row["filename"]),
            "course_id": int(row["course_id"]),
        }

    def build(ctx: Context) -> dict[str, Any]:
        from luojia.indexing import index_document

        ctx.note("正在解析并建立索引")
        last = {"at": 0.0, "stage": ""}

        def progress(stage: str, done: int, total: int, message: str = "") -> None:
            """把流水线的四元进度翻成一句人话。

            Phase 5.2 G2.2 修正：这里原来的签名是 ``(done, total, message)``，
            与 ``indexing._notify`` 的 ``(stage, current, total, message)``
            对不上——任务中心的进度会显示成「索引中 parse/0」。
            对不上不会抛异常（message 有默认值），所以一直没人发现。
            """
            now = time.monotonic()
            label = _STAGE_LABEL.get(stage, stage)
            quiet = stage not in ("parse", "index", "done")
            if (
                quiet
                and last["stage"] == stage
                and total
                and done < total
                and now - last["at"] < _PROGRESS_MIN_SECONDS
            ):
                return
            last["at"] = now
            last["stage"] = stage
            if message and stage in ("parse", "index", "done"):
                # 这三阶段的 message 本身就是完整句子（"解析完成：3 页 / 900 字"）
                text = message
            elif total:
                text = f"{label} {done}/{total}"
            else:
                text = message or label
            ctx.note(text)

        try:
            result = index_document(document_id, on_progress=progress)
        except Exception as exc:  # noqa: BLE001 - 交给引擎分类
            raise engine.StepFailed(f"索引失败：{type(exc).__name__}: {exc}") from exc

        ocr = result.ocr.to_dict() if result.ocr is not None else None
        if result.ocr is not None and result.ocr.attempted:
            ctx.note(f"索引完成 · {result.ocr.summary()}")
        else:
            ctx.note("索引完成，正在校验")
        return {
            "document_id": document_id,
            "filename": result.filename,
            "page_count": result.page_count,
            "chunk_count": result.chunk_count,
            "char_count": result.char_count,
            "embedding_model": result.embedding_model,
            "reused": result.reused,
            "warnings": list(result.warnings),
            "ocr": ocr,
        }

    def verify(ctx: Context) -> dict[str, Any]:
        from luojia.db import get_db

        db = get_db()
        chunks = db.scalar(
            "SELECT COUNT(*) FROM chunks WHERE document_id=?", (document_id,), default=0
        )
        status = db.query_one("SELECT status, quality_json FROM documents WHERE id=?", (document_id,))
        if int(chunks) <= 0:
            raise engine.StepFailed(
                "索引校验未通过：库里没有该文档的分段（索引函数可能报告了成功但没写入）"
            )

        # 独立尺子：上一步说「有 N 页识别失败」，库里就必须真的记着这件事。
        # 少了这条，只要哪次序列化漏了字段，用户看到的就是「索引成功」。
        failed = _ocr_failed_from_steps(ctx.store.steps(ctx.task_id))
        recorded = _recorded_ocr_failures(status)
        if failed and recorded != sorted(failed):
            raise engine.StepFailed(
                "OCR 失败的页面没有被记录到资料质量信息里，"
                "界面会显示成「索引完整」，因此判为未完成"
            )
        return {
            "chunks_in_db": int(chunks),
            "document_status": str(status["status"]) if status else "",
            "ocr_failed_pages": failed,
            "ocr_failed_recorded": bool(recorded) or not failed,
        }

    return TaskPlan(
        kind="ingest",
        steps=[
            Step("检查文档", check),
            Step("解析与索引", build, idempotent=False),
            Step("校验索引", verify),
        ],
        allow_partial=False,
    )


def _ocr_failed_from_steps(rows: list[dict[str, Any]]) -> list[int]:
    """从「解析与索引」步骤的检查点里读回 OCR 失败页。"""
    for row in rows:
        if str(row.get("name")) != "解析与索引":
            continue
        try:
            output = json.loads(row.get("output_json") or "{}")
        except (TypeError, ValueError):
            return []
        ocr = output.get("ocr") if isinstance(output, dict) else None
        if not isinstance(ocr, dict):
            return []
        return sorted(int(p) for p in ocr.get("failed_pages") or [] if str(p).isdigit())
    return []


def _recorded_ocr_failures(row: Any) -> list[int]:
    """从 ``documents.quality_json.ocr`` 读回失败页。"""
    if row is None:
        return []
    try:
        payload = json.loads(row["quality_json"] or "{}")
    except (TypeError, ValueError, KeyError, IndexError):
        return []
    ocr = payload.get("ocr") if isinstance(payload, dict) else None
    if not isinstance(ocr, dict):
        return []
    return sorted(int(p) for p in ocr.get("failed_pages") or [] if str(p).isdigit())


def _selftest_plan(payload: dict[str, Any]) -> TaskPlan:
    """自检任务：证明「worker 真的在跑、检查点真的生效」。

    刻意设计成「第 2 步会失败一次然后成功」是不必要的复杂；
    这里只做三件可验证的事：写时间、等一会、确认前两步的产出都在检查点里。
    """

    def first(ctx: Context) -> dict[str, Any]:
        ctx.note("自检 1/3：写入起始标记")
        return {"started": True, "echo": payload.get("echo", "")}

    def second(ctx: Context) -> dict[str, Any]:
        import time

        ctx.note("自检 2/3：模拟耗时工作")
        time.sleep(float(payload.get("sleep", 0.05)))
        return {"slept": float(payload.get("sleep", 0.05))}

    def third(ctx: Context) -> dict[str, Any]:
        ctx.note("自检 3/3：确认前序步骤产出")
        rows = ctx.store.steps(ctx.task_id)
        done = [r["name"] for r in rows if r["state"] == "completed"]
        if len(done) < 2:
            raise engine.StepFailed(f"检查点缺失：只看到 {done}")
        return {"completed_steps": done}

    return TaskPlan(
        kind="selftest",
        steps=[Step("写起始标记", first), Step("耗时工作", second), Step("确认检查点", third)],
        allow_partial=False,
    )


engine.register("ingest", _ingest_plan)
engine.register("selftest", _selftest_plan)


__all__ = ["_ingest_plan", "_selftest_plan"]
