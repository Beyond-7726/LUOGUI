"""任务执行引擎：步骤、幂等、检查点、部分完成。

职责边界很清楚：

- **store** 负责「怎么安全地写」，不知道任务在做什么。
- **engine** 负责「一个任务有哪些步骤、每步怎么跑、失败怎么办」，不碰事务细节。
- **worker** 负责「谁在跑、租约还在不在」，不关心步骤内容。

## 检查点的粒度是步骤，不是任务

任务书 §8.3 要求「已完成步骤不重复执行」。所以恢复时从第一个非 ``completed``
的步骤开始，前面那些直接读回 ``output_json``。这要求每个步骤的产出可序列化，
并且**步骤之间不通过内存变量传值**——上一段的结果要从检查点里取。
如果一个任务必须靠内存串起来，那它就不能在崩溃后恢复，这是设计上的取舍而不是缺陷。

## 幂等

每步执行前算 ``input_hash = sha256(payload + 步骤名 + 序号)``。
若表里同 ordinal 的步骤已 ``completed`` 且 hash 相同，直接复用产出。

对**不幂等**的步骤（提交一次模型调用、写一次外部文件），仅靠 hash 不够——
重跑会重复扣费或重复写入。这类步骤必须带 ``request_key``，
复用 ``ai_task_store`` 已有的 request_key 语义（同 key 只执行一次）。
"""

from __future__ import annotations

import hashlib
import json
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable, Final

from luojia.taskruntime.store import (
    MAX_ATTEMPT,
    LeaseLost,
    StateRejected,
    TaskStore,
    now_text,
)

#: 步骤执行结果：正常完成
DONE: Final[str] = "completed"
#: 步骤执行结果：跳过（例如输入为空，无事可做）——计入进度，不算失败
SKIP: Final[str] = "skipped"


class StepFailed(RuntimeError):
    """步骤失败且不应重试（例如输入格式永久非法）。"""


class TaskCancelled(RuntimeError):
    """用户取消，在步骤边界抛出。"""


@dataclass
class Context:
    """交给步骤函数的运行期上下文。

    步骤函数只应通过它读写，不直接碰 store——否则「写操作走单入口」就漏了。
    """

    store: TaskStore
    task_id: str
    epoch: int
    payload: dict[str, Any]
    course_id: int | None = None
    notes: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        """更新「现在在做什么」。任务书 §9.4 要求阶段可见。"""
        self.notes.append(text)
        self.store.set_progress(self.task_id, self.epoch, note=text)

    def cancelled(self) -> bool:
        return self.store.cancel_requested(self.task_id)

    def raise_if_cancelled(self) -> None:
        if self.cancelled():
            raise TaskCancelled(self.task_id)


@dataclass
class Step:
    """一个可恢复的执行步骤。

    ``fn(ctx) -> Any`` 的返回值会写进 ``output_json``，成为检查点。
    返回值必须可 JSON 序列化；不要返回文件句柄、连接、生成器。
    """

    name: str
    fn: Callable[[Context], Any]
    #: False 表示「重跑有副作用」，必须由 fn 自己用 request_key 保证只执行一次
    idempotent: bool = True


@dataclass
class TaskPlan:
    """一个 kind 的执行计划。"""

    kind: str
    steps: list[Step]
    #: 允许「部分完成」：有步骤失败但其余成功时进 partial 而不是 failed
    allow_partial: bool = True


# --------------------------------------------------------------------------- 注册表

_PLANS: dict[str, Callable[[dict[str, Any]], TaskPlan]] = {}


def register(kind: str, builder: Callable[[dict[str, Any]], TaskPlan]) -> None:
    """注册一种任务类型。

    ``builder(payload)`` 返回计划。用函数而不是静态列表，是因为步骤数量
    往往取决于 payload（例如「每份文档一个步骤」）。
    """
    _PLANS[kind] = builder


def plan_for(kind: str, payload: dict[str, Any]) -> TaskPlan:
    builder = _PLANS.get(kind)
    if builder is None:
        raise KeyError(f"未注册的任务类型：{kind}")
    plan = builder(payload)
    if plan.kind != kind:
        raise ValueError(f"计划类型不一致：注册 {kind}，返回 {plan.kind}")
    if not plan.steps:
        raise ValueError(f"任务 {kind} 没有任何步骤")
    return plan


def registered_kinds() -> list[str]:
    return sorted(_PLANS)


def step_names(kind: str, payload: dict[str, Any]) -> list[str]:
    """建任务时先算好步骤名，写进 ``task_runtime_steps``。"""
    return [s.name for s in plan_for(kind, payload).steps]


# --------------------------------------------------------------------------- 执行


def input_hash(payload: dict[str, Any], step: Step, ordinal: int) -> str:
    """幂等判据：同一份输入 + 同一个步骤 + 同一个序号 ⇒ 同一个 hash。"""
    blob = json.dumps(
        {"payload": payload, "step": step.name, "ordinal": ordinal},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(blob.encode("utf8")).hexdigest()


@dataclass
class Outcome:
    state: str  # completed / partial / failed
    done: int = 0
    total: int = 0
    failed_steps: list[str] = field(default_factory=list)
    error: str = ""


def execute(store: TaskStore, task: dict[str, Any], epoch: int) -> Outcome:
    """跑一个已认领的任务，直到完成/部分完成/失败/取消。

    调用前任务必须已被 :meth:`TaskStore.claim` 认领（``epoch`` 对应那次认领）。
    任何写入被 CAS 拒绝都会抛 :class:`LeaseLost`，本函数**不吞它**——
    租约丢了就该立刻停手，让新 worker 接手。
    """
    task_id = str(task["task_id"])
    payload = json.loads(task["payload_json"] or "{}")
    plan = plan_for(str(task["kind"]), payload)
    ctx = Context(
        store=store,
        task_id=task_id,
        epoch=epoch,
        payload=payload,
        course_id=task.get("course_id"),
    )

    existing = {int(r["ordinal"]): r for r in store.steps(task_id)}
    total = len(plan.steps)
    done = 0
    failed: list[str] = []
    last_error = ""

    for ordinal, step in enumerate(plan.steps, start=1):
        row = existing.get(ordinal)
        digest = input_hash(payload, step, ordinal)

        # 检查点复用：已完成且输入未变，直接读回产出，不重跑
        if row is not None and row["state"] == "completed" and row["input_hash"] == digest:
            done += 1
            continue

        if ctx.cancelled():
            _mark_cancelled(store, task_id, ordinal, total, done)
            return Outcome(state="cancelled", done=done, total=total, error="用户取消")

        try:
            store.start_step(task_id, epoch, ordinal, input_hash=digest)
            output = step.fn(ctx)
            store.finish_step(task_id, epoch, ordinal, state=DONE, output=_safe(output))
            done += 1
        except TaskCancelled:
            store.finish_step(task_id, epoch, ordinal, state="cancelled")
            _mark_cancelled(store, task_id, ordinal, total, done)
            return Outcome(state="cancelled", done=done, total=total, error="用户取消")
        except LeaseLost:
            # 别人接管了。什么都不写，直接退出。
            raise
        except StepFailed as exc:
            store.finish_step(task_id, epoch, ordinal, state="failed", error=str(exc))
            failed.append(step.name)
            last_error = str(exc)
            if not plan.allow_partial:
                break
        except Exception as exc:  # noqa: BLE001 - 步骤实现可能抛任何异常
            store.finish_step(
                task_id, epoch, ordinal, state="failed", error=_brief(exc)
            )
            failed.append(step.name)
            last_error = _brief(exc)
            if not plan.allow_partial:
                break

    total_now = total
    if failed:
        if done > 0 and plan.allow_partial:
            return Outcome(
                state="partial",
                done=done,
                total=total_now,
                failed_steps=failed,
                error=last_error,
            )
        return Outcome(
            state="failed", done=done, total=total_now, failed_steps=failed, error=last_error
        )
    return Outcome(state="completed", done=done, total=total_now)


def retry_or_fail(store: TaskStore, task: dict[str, Any], epoch: int, outcome: Outcome) -> str:
    """把执行结果落到任务状态上，并按 attempt 决定是否重试。

    返回最终写下的状态。
    """
    task_id = str(task["task_id"])
    attempt = int(task.get("attempt") or 0)

    if outcome.state == "completed":
        store.finish(
            task_id,
            epoch,
            state="completed",
            result={"steps": outcome.total, "notes": _tail_note(store, task_id)},
        )
        return "completed"

    if outcome.state == "partial":
        store.finish(
            task_id,
            epoch,
            state="partial",
            result={"steps": outcome.total, "failed": outcome.failed_steps},
            error_code="partial_steps_failed",
            error_text=outcome.error,
        )
        return "partial"

    if outcome.state == "cancelled":
        store.finish(task_id, epoch, state="cancelled", error_code="cancelled",
                     error_text=outcome.error or "用户取消")
        return "cancelled"

    # failed
    if attempt < MAX_ATTEMPT:
        try:
            store.finish(
                task_id,
                epoch,
                state="retrying",
                error_code="step_failed",
                error_text=outcome.error,
            )
            return "retrying"
        except StateRejected:
            pass
    store.finish(
        task_id,
        epoch,
        state="failed",
        error_code="step_failed",
        error_text=outcome.error or "步骤失败",
    )
    return "failed"


def _mark_cancelled(store: TaskStore, task_id: str, ordinal: int, total: int, done: int) -> None:
    """把剩余步骤标 cancelled，避免下次恢复又跑一遍。"""
    for rest in range(ordinal + 1, total + 1):
        try:
            store.finish_step(task_id, _epoch_of(store, task_id), rest, state="cancelled")
        except Exception:  # noqa: BLE001 - 尽力而为，取消不是关键路径
            break


def _epoch_of(store: TaskStore, task_id: str) -> int:
    try:
        return int(store.get(task_id)["lease_epoch"])
    except Exception:  # noqa: BLE001
        return -1


def _tail_note(store: TaskStore, task_id: str) -> str:
    try:
        return str(store.get(task_id).get("progress_note") or "")
    except Exception:  # noqa: BLE001
        return ""


def _safe(value: Any) -> Any:
    """确保检查点可 JSON 序列化。不可序列化时降级为字符串，不炸整个任务。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return str(value)


def _brief(exc: BaseException) -> str:
    """只留最后一行 + 类型名。完整 traceback 进日志，不进数据库。

    数据库里存几十 KB 的 traceback 会让任务中心列表查询变慢，
    而且里面有绝对路径（脱敏要求见 ``luojia/redact.py``）。
    """
    line = traceback.format_exception_only(type(exc), exc)[-1].strip()
    return line[:400]


__all__ = [
    "DONE",
    "SKIP",
    "Context",
    "Outcome",
    "Step",
    "StepFailed",
    "TaskCancelled",
    "TaskPlan",
    "execute",
    "input_hash",
    "plan_for",
    "register",
    "registered_kinds",
    "retry_or_fail",
    "step_names",
    "now_text",
]
