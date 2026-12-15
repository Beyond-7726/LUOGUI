"""独立 Worker 进程。

## 为什么必须是独立进程

设计文档 §1.2 与任务书 §8.3：任务要在「用户离开页面」「切换空间」甚至
「应用重启」后继续。Streamlit 的脚本运行模型是「一次交互重跑一遍脚本」，
把任务挂在页面里必然随页面生命周期一起死。所以执行体必须是应用进程之外的东西。

实现上用 ``multiprocessing`` 的 **spawn** 上下文而不是 ``subprocess`` + ``-m``：

- 源码环境下两者都行，但打包成 EXE 后 ``sys.executable`` 是 EXE 自身，
  ``-m luojia...`` 不成立。spawn 走的是 ``multiprocessing.freeze_support()``
  的标准路径，两种环境都能跑。
- spawn 会重新导入模块，所以 :func:`worker_main` 必须是模块级函数，
  且它 import 的东西不能碰 Streamlit。

## 租约与防重复执行

心跳线程每 ``HEARTBEAT_SECONDS`` 续租一次，租约 ``LEASE_SECONDS`` 到期。
续租是 CAS 写（``WHERE lease_epoch=?``）：

- 返回 True → 还是我的。
- 返回 False → 已被接管或任务已终态。**立刻置 lost 标志**，
  主线程在下一个步骤边界退出，不再写任何东西。

主线程每个步骤边界都会检查 lost 标志。如果某一步特别长（例如一次大模型调用
跑了 40 秒），租约可能在中途过期——这时另一步 worker 会接管，等本 worker
写步骤结果时 CAS 失败抛 :class:`LeaseLost`，一样不会覆盖。

**这是关键**：不是「相信租约没过期」，而是「写的时候再验一次」。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Final

from luojia.taskruntime import engine
from luojia.taskruntime.store import (
    HEARTBEAT_SECONDS,
    LEASE_SECONDS,
    LeaseLost,
    TaskStore,
    now_text,
)

#: 没有可执行任务时的轮询间隔（秒）
IDLE_POLL: Final[float] = 1.0


class _Heartbeat:
    """后台续租线程。丢租约时置 ``lost``。"""

    def __init__(self, store: TaskStore, task_id: str, epoch: int) -> None:
        self._store = store
        self._task_id = task_id
        self._epoch = epoch
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost = False

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"heartbeat-{self._task_id[:8]}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=HEARTBEAT_SECONDS + 2)

    def _run(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                ok = self._store.renew(self._task_id, self._epoch)
            except Exception:  # noqa: BLE001 - 续租失败不能杀死心跳线程
                continue
            if not ok:
                self.lost = True
                return


def worker_main(
    db_path: str,
    worker_id: str | None = None,
    *,
    idle_exit_after: float = 0.0,
    max_tasks: int = 0,
    poll: float = IDLE_POLL,
    ready_path: str | None = None,
) -> dict[str, Any]:
    """Worker 主函数。可被 ``multiprocessing`` spawn 调用。

    ``idle_exit_after``：空闲多少秒后自动退出（0 = 永不退出）。
    测试与「单次执行」场景用它，避免留下孤儿进程。
    ``max_tasks``：跑够多少个任务就退出（0 = 不限）。
    ``ready_path``：写一个就绪标记文件，父进程据此确认 worker 真的起来了。
    """
    worker_id = worker_id or f"w-{uuid.uuid4().hex[:8]}"
    store = TaskStore(db_path)
    store.start()
    try:
        # 就绪标记的判据不是「进程还活着」，而是「能读到任务表」。
        # 表没建、库路径错、权限不足都会在这里炸——此时**不写标记**，
        # 父进程（manager.spawn_worker）据此判定 worker 不可用，
        # 而不是把任务塞进队列后无人执行。
        store.runnable_count()
    except Exception as exc:  # noqa: BLE001 - 启动自检失败要如实上报
        store.close()
        return {
            "worker_id": worker_id,
            "pid": os.getpid(),
            "error": f"任务表不可用：{type(exc).__name__}: {exc}",
        }
    if ready_path:
        try:
            Path(ready_path).write_text(worker_id, encoding="utf8")
        except OSError:
            pass

    handled = 0
    idle_since: float | None = None
    result = {"worker_id": worker_id, "handled": 0, "pid": os.getpid()}

    try:
        while True:
            task_id = store.next_candidate()
            if task_id is None:
                if max_tasks and handled >= max_tasks:
                    break
                now = time.monotonic()
                idle_since = idle_since or now
                if idle_exit_after and (now - idle_since) >= idle_exit_after:
                    break
                time.sleep(poll)
                continue

            idle_since = None
            task = store.claim(task_id, owner_token=worker_id, owner_pid=os.getpid())
            if task is None:
                # 被别人抢走了，或者状态已变。继续找下一个。
                continue

            epoch = int(task["lease_epoch"])
            beat = _Heartbeat(store, task_id, epoch)
            beat.start()
            try:
                outcome = engine.execute(store, task, epoch)
                if beat.lost:
                    # 执行期间租约已丢，结果不能落库（落也会被 CAS 拒）
                    continue
                engine.retry_or_fail(store, task, epoch, outcome)
            except LeaseLost:
                # 别人接管了。什么都不做，让它跑。
                pass
            except Exception as exc:  # noqa: BLE001 - worker 不能因单任务崩掉
                _record_crash(store, task_id, epoch, exc)
            finally:
                beat.stop()

            handled += 1
            result["handled"] = handled
            if max_tasks and handled >= max_tasks:
                break
    finally:
        store.close()
    return result


def _record_crash(store: TaskStore, task_id: str, epoch: int, exc: BaseException) -> None:
    """引擎之外的意外（写库异常等）。尽力把任务标成失败，失败就算了。"""
    try:
        store.finish(
            task_id,
            epoch,
            state="failed",
            error_code="worker_crash",
            error_text=f"{type(exc).__name__}: {exc}"[:400],
        )
    except Exception:  # noqa: BLE001
        pass


def run_once(db_path: str, *, worker_id: str | None = None) -> dict[str, Any]:
    """跑空队列后立即返回。给测试与「立即执行一次」用。"""
    return worker_main(db_path, worker_id, idle_exit_after=0.0, max_tasks=1, poll=0.02)


def main(argv: list[str] | None = None) -> int:
    """命令行入口：``python -m luojia.taskruntime.worker``。

    库路径优先取 ``--db``，没有就从环境变量 ``LUOJIA_TASK_DB`` 读——
    ``manager.worker_command`` 走的是环境变量（命令行只传标志位，避免转义问题）。
    """
    import argparse

    parser = argparse.ArgumentParser(description="洛龟后台任务 Worker")
    parser.add_argument("--db", default=os.environ.get("LUOJIA_TASK_DB") or "")
    parser.add_argument("--worker-id", default=None)
    parser.add_argument(
        "--idle-exit",
        type=float,
        default=float(os.environ.get("LUOJIA_TASK_WORKER_IDLE_EXIT") or 0),
    )
    parser.add_argument("--max-tasks", type=int, default=0)
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("缺少 --db，且环境变量 LUOJIA_TASK_DB 未设置")
    info = worker_main(
        args.db,
        args.worker_id,
        idle_exit_after=args.idle_exit,
        max_tasks=args.max_tasks,
        # 就绪标记路径由父进程用环境变量传（命令行只传标志位，避免转义问题）
        ready_path=os.environ.get("LUOJIA_TASK_READY_FILE") or None,
    )
    print(f"[worker] {info}")
    return 3 if info.get("error") else 0


if __name__ == "__main__":  # pragma: no cover - 手动调试入口
    raise SystemExit(main())


__all__ = ["IDLE_POLL", "run_once", "worker_main", "now_text", "LEASE_SECONDS"]
