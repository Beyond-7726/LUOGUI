"""上传资料时「同步索引」还是「交给后台任务」——只做这个决定，不做界面。

## 为什么要单独一层

``pages/knowledge_base.py`` 的 ``_process_uploads`` 已经承载保存、正文准备、
质量汇总、重复跳过等职责（约 100 行）。把「要不要提交后台任务」的判断
直接塞进去，会让那段代码更难读，也没法脱离 Streamlit 单测。

这里只回答两个问题：

1. **现在能不能走后台**（``should_defer``）——三种模式 + 两个前置条件；
2. **把这几个文档提交成任务**（``submit_ingest``）——失败必须能被调用方看见。

## 为什么默认是 auto 而不是 background

G1.2 的验收结论是「表已建好」，但**打包后的 worker 能否独立跑**要等 G1.3
打包验证。``auto`` 的口径是：条件齐了就后台，缺一条就退回 5.1 的同步行为。
这样即使某个用户的任务系统没初始化，上传也不会变成「文件保存了、索引永远
不执行」——那是最坏的失败形态（用户以为成功）。

``background`` 模式则相反：条件不满足就报错。它给验收和排查用，
故意不留静默降级。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from luojia.config import task_ingest_mode


@dataclass(frozen=True)
class DispatchDecision:
    """一次「走不走后台」的判决，带可展示的理由。"""

    defer: bool
    mode: str
    reason: str

    def __bool__(self) -> bool:
        return self.defer


@dataclass
class SubmitOutcome:
    """提交结果。``failed`` 为空的含义是「每个文档都拿到了任务」。

    ``worker_unavailable`` 表示**后台执行进程根本起不来**，不是某个文档的问题：
    这种情况下剩下的文档不再逐个尝试（每次尝试都要等一轮就绪探测，很慢），
    直接整批退回同步索引。
    """

    submitted: list[tuple[int, str]] = field(default_factory=list)
    failed: list[tuple[int, str]] = field(default_factory=list)
    worker_unavailable: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.submitted) and not self.failed

    def document_ids(self) -> list[int]:
        return [doc_id for doc_id, _ in self.submitted]


def should_defer(db: Any) -> DispatchDecision:
    """判断本次上传的索引是否交给后台任务。

    前置条件是**结构性的**，不是性能性的：没有表或没有 worker 入口，
    提交就是制造一条永远 ``waiting`` 的任务。那种任务比同步慢得多，
    因为它连"正在做"都看不到。
    """
    mode = task_ingest_mode()

    if mode == "sync":
        return DispatchDecision(False, mode, "已设为同步索引")

    try:
        from luojia.taskruntime.schema import is_initialized

        ready = is_initialized(db)
    except Exception as exc:  # noqa: BLE001 - 检测失败按不可用处理
        return DispatchDecision(False, mode, f"任务系统检测失败：{type(exc).__name__}")

    if not ready:
        if mode == "background":
            return DispatchDecision(
                False, mode, "任务系统的数据表尚未初始化，无法提交后台任务"
            )
        return DispatchDecision(False, mode, "任务系统未初始化，本次同步索引")

    return DispatchDecision(True, mode, "后台执行，可离开本页")


def submit_ingest(
    document_ids: list[int],
    *,
    course_id: int | None = None,
    course_name: str = "",
    start_worker: bool = True,
) -> SubmitOutcome:
    """把一批文档提交成 ``ingest`` 任务。

    每个文档一条任务、一个 ``request_key``（``ingest-<id>``）：同一文档重复
    提交返回原任务，不会排队跑第二遍。单个文档提交失败不影响其余文档——
    失败的进 ``failed``，由调用方决定回退同步还是报错。

    ``start_worker=False`` 只给测试用（避免测试拉起真子进程）；
    生产路径永远让它自己把 worker 拉起来，否则任务会一直 ``waiting``。
    """
    from luojia.taskruntime import manager

    outcome = SubmitOutcome()
    for document_id in document_ids:
        if outcome.worker_unavailable:
            # 已经确定后台进程起不来，剩下的不再一个个试——每次都要等一轮
            # 就绪探测（最多 8s），一批 10 个文件会白等一分多钟。
            outcome.failed.append((int(document_id), "后台执行进程不可用，改为同步索引"))
            continue
        label = f"索引《{course_name}》" if course_name else "建立资料索引"
        try:
            task = manager.submit(
                kind="ingest",
                title=f"{label} · 文档 {document_id}",
                payload={"document_id": int(document_id)},
                course_id=course_id,
                request_key=f"ingest-{int(document_id)}",
                start_worker=start_worker,
            )
            outcome.submitted.append((int(document_id), str(task["task_id"])))
        except manager.WorkerUnavailable as exc:
            # 后台进程起不来 ⇒ 这个文档没有留下任何任务（submit 在建任务之前
            # 就失败了），调用方可以安全地退回同步索引，不会重复索引。
            outcome.worker_unavailable = True
            outcome.failed.append((int(document_id), f"后台执行进程不可用（{exc}）"))
        except Exception as exc:  # noqa: BLE001 - 单个失败不拖累整批
            text = f"{type(exc).__name__}: {exc}"
            outcome.failed.append((int(document_id), text[:200]))
    return outcome


__all__ = ["DispatchDecision", "SubmitOutcome", "should_defer", "submit_ingest"]
