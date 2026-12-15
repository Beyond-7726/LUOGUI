"""父进程侧：启停 Worker、提交任务、启动恢复。

## 为什么用 subprocess 而不是 multiprocessing

``multiprocessing`` 的子进程会被父进程的 atexit 钩子 join/terminate，
「关掉应用任务就断」——正好违反任务书 §8.3。而且 spawn 会重新导入
``__main__``，在 Streamlit 下 ``__main__`` 是 runner 脚本，重导入会出怪事。

``subprocess`` 启动的是完全独立的进程：

- 应用关掉，worker 继续把队列跑完（满足「离开页面/关闭应用继续执行」）。
- 空闲 ``IDLE_EXIT`` 秒后自行退出，不留永久孤儿。
- 硬杀（断电、任务管理器结束进程）也不会写坏数据：SQLite 的事务保证原子性，
  租约过期后由 :meth:`TaskStore.requeue_expired` 接管。

## 打包后的启动方式

源码环境：``python -m luojia.taskruntime.worker``
打包环境：``LuojiaStudy.exe --task-worker``（入口在 ``desktop.py`` 里分流）

两条路径都通过环境变量 ``LUOJIA_TASK_DB`` 传库路径，命令行只传一个标志位，
避免参数转义问题。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Final

from luojia.taskruntime import engine
from luojia.taskruntime.store import TaskStore, default_db_path, now_text

#: worker 空闲多久自行退出（秒）。够跑完队列，又不会永久留孤儿。
IDLE_EXIT: Final[int] = 300

#: 启动后等 worker 就绪的上限（秒）。
#: 冷启动要 import chromadb / 嵌入模型，实测源码模式 1~4s、打包模式 1~2s；
#: 8s 留足余量，超时按「起不来」处理而不是「再等等看」。
READY_TIMEOUT: Final[float] = 8.0

#: 就绪探测的轮询间隔（秒）
READY_POLL: Final[float] = 0.02

_LOCK = threading.Lock()
_PROC: subprocess.Popen | None = None


class WorkerUnavailable(RuntimeError):
    """worker 进程没能启动，或启动了但没能确认就绪。

    必须让调用方看见：静默吞掉的结果是「任务建好了、界面说已交给后台，
    但没有任何进程会去跑它」——用户等到关应用也不会成功。G1.3 就是这个形态。
    """


def _ready_file() -> Path:
    """本次启动专用的就绪标记文件路径（每次不同，避免读到上一次的旧标记）。"""
    return Path(tempfile.gettempdir()) / f"luojia-worker-{uuid.uuid4().hex}.ready"


def worker_command(
    db_path: Path, *, ready_path: Path | None = None
) -> tuple[list[str], dict[str, str]]:
    """拼出启动 worker 的命令行与环境变量。"""
    env = dict(os.environ)
    env["LUOJIA_TASK_DB"] = str(db_path)
    env["LUOJIA_TASK_WORKER_IDLE_EXIT"] = str(IDLE_EXIT)
    if ready_path is not None:
        env["LUOJIA_TASK_READY_FILE"] = str(ready_path)
    if getattr(sys, "frozen", False):
        return [sys.executable, "--task-worker"], env
    # 源码环境：-m 需要能找到 luojia 包
    root = Path(__file__).resolve().parents[2]  # src/
    env["PYTHONPATH"] = str(root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return [sys.executable, "-m", "luojia.taskruntime.worker"], env


def spawn_worker(db_path: Path | str | None = None, *, wait_ready: bool = True) -> int | None:
    """启动一个 worker 进程。**确认它真的起来了**才返回 pid，否则返回 ``None``。

    已有存活 worker 时不重复启动（直接返回它的 pid）。

    「起来了」的判据是 worker 自己写的就绪标记文件，不是「sleep 一下看还活着」：
    worker 在标记文件落地之前必须先连上库、并成功查一次任务表——
    否则一个连表都没有的进程会被当成健康进程，任务永远没人跑。
    """
    global _PROC
    path = Path(db_path or default_db_path())
    with _LOCK:
        if _PROC is not None and _PROC.poll() is None:
            return _PROC.pid
        ready = _ready_file()
        try:
            ready.unlink()
        except OSError:
            pass
        cmd, env = worker_command(path, ready_path=ready)
        creation = 0
        if os.name == "nt":
            # 不弹控制台窗口，但不脱离父进程的进程组之外（便于统一收尸）
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creation,
        )
        _PROC = proc

    ok = _wait_ready(proc, ready) if wait_ready else True
    try:
        ready.unlink()
    except OSError:
        pass
    if not ok:
        # 半死的进程不能留着：它可能稍后真的起来，与「回退同步」后的第二次
        # 索引同时写同一个文档。宁可杀掉重新来。
        with _LOCK:
            if _PROC is proc:
                _PROC = None
        _kill(proc)
        return None
    return proc.pid


def _wait_ready(
    proc: subprocess.Popen, ready: Path, timeout: float | None = None
) -> bool:
    """等 worker 写出就绪标记；进程中途死掉立刻返回 False。

    ``timeout=None`` 取模块级 :data:`READY_TIMEOUT`（**运行期读取**，
    这样测试可以把等待时间压到几百毫秒，而不用真等 8 秒）。
    """
    import time

    limit = READY_TIMEOUT if timeout is None else float(timeout)
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if ready.exists():
            return True
        if proc.poll() is not None:
            return False
        time.sleep(READY_POLL)
    return ready.exists() and proc.poll() is None


def _kill(proc: subprocess.Popen) -> None:
    """尽力结束一个进程，任何失败都不往外冒。"""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
    except OSError:
        pass


def worker_alive() -> bool:
    proc = _PROC
    return proc is not None and proc.poll() is None


def stop_worker(timeout: float = 5.0) -> None:
    """尽力优雅停止。停不掉就 terminate，再不行 kill。

    优雅停机不保证：worker 可能在一次长步骤里。所以**正确性不依赖它**，
    依赖的是租约过期 + 检查点。
    """
    global _PROC
    with _LOCK:
        proc, _PROC = _PROC, None
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
    except OSError:
        pass


# --------------------------------------------------------------------------- 提交


def submit(
    *,
    kind: str,
    title: str,
    payload: dict[str, Any],
    course_id: int | None = None,
    request_key: str | None = None,
    priority: int = 100,
    db_path: Path | str | None = None,
    start_worker: bool = True,
) -> dict[str, Any]:
    """提交一个任务。重复的 ``request_key`` 返回原任务，不新建。

    步骤名在建任务时就写进库（``engine.steps`` 的 ``step_names``），
    这样任务中心在 worker 还没开始跑之前就能显示「共几步」。

    **先确认 worker 能跑，再建任务**。顺序不能反：

    - 先建任务再发现 worker 起不来，会留下一条永远 ``waiting`` 的任务，
      而调用方（上传流程）已经告诉用户「已交给后台」；
    - 先确认再建，起不来就直接抛 :class:`WorkerUnavailable`，
      调用方可以退回同步执行，且库里不会留下任何幽灵任务。
    """
    path = Path(db_path or default_db_path())

    if start_worker and not worker_alive():
        if spawn_worker(path) is None:
            raise WorkerUnavailable(
                "后台执行进程没能启动或没能就绪，为避免留下永远不会执行的任务，"
                "本次未提交后台任务"
            )

    store = TaskStore(path)
    try:
        store.start()
        names = engine.step_names(kind, payload)
        task_id = uuid.uuid4().hex
        task, _created = store.create(
            task_id=task_id,
            kind=kind,
            title=title,
            payload=payload,
            steps=names,
            course_id=course_id,
            priority=priority,
            request_key=request_key,
        )
    finally:
        store.close()
    return task


def recover(db_path: Path | str | None = None) -> dict[str, int]:
    """启动恢复：租约过期的任务重新排队，并报告「还有多少活等着跑」。

    ``pending`` 是 :meth:`TaskStore.runnable_count` 的结果——**这是本次修复的
    关键**：只把租约过期的 ``running`` 重新排队，管不到「提交之后 worker 就
    没了的 ``waiting``」。那种任务 ``requeue_expired`` 计数为 0，启动引导
    于是不拉 worker，它就永远躺在那儿。用 ``pending`` 判断「该不该拉 worker」，
    与状态来源无关。

    应用启动时调用一次。**必须幂等**——多实例同时启动会各调一次，
    靠 ``requeue_expired`` 里的条件写保证不会重复处理。
    """
    path = Path(db_path or default_db_path())
    store = TaskStore(path)
    try:
        store.start()
        counts = store.requeue_expired()
        counts["pending"] = store.runnable_count()
        return counts
    finally:
        store.close()


def ensure_worker(db_path: Path | str | None = None) -> bool:
    """确认「现在有一个能跑任务的 worker」。返回 False = 起不来。

    语义是**结果**而不是**动作**：调用方只关心「有没有人在跑」。
    """
    if worker_alive():
        return True
    return spawn_worker(db_path) is not None


__all__ = [
    "IDLE_EXIT",
    "READY_TIMEOUT",
    "WorkerUnavailable",
    "ensure_worker",
    "recover",
    "spawn_worker",
    "stop_worker",
    "submit",
    "worker_alive",
    "worker_command",
    "now_text",
]
