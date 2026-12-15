"""Task Runtime 的唯一写入入口。

## 为什么需要这一层

任务书 §8.1 的硬规则是「不得为了多线程而让多个 Worker 无序写 SQLite」。
设计文档 §1.2 说「所有写操作走 ``store.py`` 一个入口」——但**「都调同一个模块」
本身不构成串行化**：模块是代码，不是锁，两个进程同时进来照样并发写。

真正的串行化由三层叠加：

| 层 | 机制 | 防的是什么 |
|---|---|---|
| 1 | 进程内单写线程（本模块的 :class:`Writer`） | 同进程内多线程乱序写 |
| 2 | ``BEGIN IMMEDIATE`` + ``busy_timeout`` | 跨进程同时写；立刻拿写锁，不做读锁升级 |
| 3 | ``WHERE lease_epoch = ?`` 的 CAS | 旧 worker 在租约过期后覆盖新 worker 的结果 |

第 3 层是关键。租约过期只意味着「可以接管」，不代表「旧 worker 已经死了」——
它可能只是卡在 GC、被系统挂起、或者网络等待。等它醒过来继续写，就会把新 worker
算了一半的结果覆盖掉。epoch 让这种写入影响 0 行，于是 :class:`LeaseLost`
把它踢出局。

## 事务粒度

每个写方法 = 一个 ``BEGIN IMMEDIATE`` 短事务。不做长事务，
因为 SQLite 的写锁是全库级的，长事务会让所有 worker 排队。
"""

from __future__ import annotations

import json
import os
import queue
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Final, TypeVar

from luojia.taskruntime.schema import TERMINAL_STATES, TRANSITIONS

T = TypeVar("T")

#: 写锁等待上限（毫秒）。SQLite 的 busy_timeout 只对锁等待生效。
BUSY_TIMEOUT_MS: Final[int] = 10_000

#: 写事务遇到 SQLITE_BUSY 的总重试次数与退避基数
BUSY_RETRIES: Final[int] = 6
BUSY_BACKOFF: Final[float] = 0.05

#: 默认租约时长与续租间隔
LEASE_SECONDS: Final[int] = 30
HEARTBEAT_SECONDS: Final[int] = 10

#: 单任务最大重试次数（含首次执行）
MAX_ATTEMPT: Final[int] = 3

#: **worker 可以自己认领的状态**。
#:
#: 刻意不含 ``partial``：它是「部分完成」，属于**等人决定**的状态——
#: 任务中心在这种状态下给「重试」按钮，由用户决定要不要继续。
#: 如果把它放进候选集，任何轮询中的 worker 都会立刻重跑它，
#: 用户根本没机会看到「部分完成」，只看得到它自己变回 running、
#: 再失败、最后 failed。G1.3 修复：partial 从候选集移除，恢复只能由
#: :meth:`TaskStore.retry`（用户在界面上点）触发。
#:
#: ``running`` 留在里面是另一件事：那是「租约已过期」的接管，
#: 靠 ``lease_until < now`` 区分，不是抢占活着的 worker。
CLAIMABLE: Final[tuple[str, ...]] = ("waiting", "retrying", "running")

#: 需要人再点一次的终态集（重试入口用的合法源状态）
RETRYABLE: Final[tuple[str, ...]] = ("failed", "partial", "cancelled")


class LeaseLost(RuntimeError):
    """本 worker 已不再持有该任务的租约，写入被拒绝。

    出现即表示另一个 worker 已经接管。调用方**必须立刻停止**该任务的所有后续写入，
    不得重试、不得「再写一次试试」。
    """

    def __init__(self, task_id: str, epoch: int) -> None:
        super().__init__(f"任务 {task_id} 的租约已失效（epoch={epoch}），本次写入被拒绝")
        self.task_id = task_id
        self.epoch = epoch


class StateRejected(RuntimeError):
    """非法状态转移。设计 §1.3 的状态机之外一律拒绝。"""

    def __init__(self, task_id: str, current: str, target: str) -> None:
        super().__init__(f"任务 {task_id} 不允许从 {current} 转到 {target}")
        self.task_id = task_id
        self.current = current
        self.target = target


class TaskNotFound(KeyError):
    def __init__(self, task_id: str) -> None:
        super().__init__(task_id)
        self.task_id = task_id


# --------------------------------------------------------------------------- 时间


def now_text(moment: datetime | None = None) -> str:
    """统一的 ISO8601 UTC 时间戳。

    一律带时区。裸本地时间做租约比较会在夏令时/时区变更时错判，
    而租约错判的后果是「活着的 worker 被判死、任务被重复执行」。
    """
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def lease_deadline(seconds: int = LEASE_SECONDS) -> str:
    return now_text(datetime.now(timezone.utc) + timedelta(seconds=seconds))


# --------------------------------------------------------------------------- 单写线程


class Writer:
    """进程内单写线程。

    所有写操作排队到一个线程执行，因此同进程内天然串行；
    跨进程由 SQLite 的写锁 + ``BEGIN IMMEDIATE`` 串行。
    两者叠加才是「单写入口」的完整含义。
    """

    def __init__(self, db_path: Path | str) -> None:
        self._path = Path(db_path)
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._closed = False

    # -- 生命周期
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._closed = False
            self._thread = threading.Thread(
                target=self._run, name="taskruntime-writer", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
            self._closed = True
            thread = self._thread
            self._thread = None
        if thread is None:
            return
        self._queue.put((None, None, None))
        thread.join(timeout=timeout)

    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    # -- 提交
    def run(self, fn: Callable[[sqlite3.Connection], T], *, timeout: float = 30.0) -> T:
        """在写线程里执行 ``fn(conn)``，同步等结果。

        ``fn`` 内部不要自己开事务，外层已经包了 ``BEGIN IMMEDIATE``。
        """
        if threading.current_thread().name == "taskruntime-writer":
            # 写线程内部再提交会死锁（自己等自己）
            raise RuntimeError("不能在写线程内部再次提交写操作")
        if not self.running:
            self.start()
        box: dict[str, Any] = {}
        done = threading.Event()
        self._queue.put((fn, box, done))
        if not done.wait(timeout):
            raise TimeoutError(f"写操作超时（{timeout}s）")
        if "error" in box:
            raise box["error"]
        return box["value"]

    # -- 线程体
    def _run(self) -> None:
        conn = self._open()
        try:
            while True:
                fn, box, done = self._queue.get()
                if fn is None:
                    break
                try:
                    box["value"] = self._execute(conn, fn)
                except BaseException as exc:  # noqa: BLE001 - 原样抛给提交方
                    box["error"] = exc
                finally:
                    done.set()
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _open(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self._path,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,  # 手动控制事务
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _execute(self, conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], T]) -> T:
        last: sqlite3.OperationalError | None = None
        for attempt in range(BUSY_RETRIES):
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    value = fn(conn)
                except BaseException:
                    _safe_rollback(conn)
                    raise
                conn.execute("COMMIT")
                return value
            except sqlite3.OperationalError as exc:
                _safe_rollback(conn)
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                last = exc
                time.sleep(BUSY_BACKOFF * (2**attempt))
        assert last is not None
        raise last


def _safe_rollback(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


# --------------------------------------------------------------------------- 任务操作


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class TaskStore:
    """任务表的所有读写都经过这里。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.writer = Writer(self.db_path)

    # -- 生命周期
    def start(self) -> None:
        self.writer.start()

    def close(self) -> None:
        self.writer.stop()

    def __enter__(self) -> "TaskStore":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- 读（不需要写线程，直接短查询）
    def _read(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.db_path, timeout=BUSY_TIMEOUT_MS / 1000)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def get(self, task_id: str) -> dict[str, Any]:
        rows = self._read("SELECT * FROM task_runtime_tasks WHERE task_id=?", (task_id,))
        if not rows:
            raise TaskNotFound(task_id)
        return dict(rows[0])

    def find_by_request_key(self, request_key: str) -> dict[str, Any] | None:
        rows = self._read(
            "SELECT * FROM task_runtime_tasks WHERE request_key=?", (request_key,)
        )
        return dict(rows[0]) if rows else None

    def list_tasks(
        self,
        *,
        states: list[str] | None = None,
        course_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM task_runtime_tasks"
        where: list[str] = []
        params: list[Any] = []
        if states:
            where.append("state IN (" + ",".join("?" * len(states)) + ")")
            params.extend(states)
        if course_id is not None:
            where.append("course_id = ?")
            params.append(course_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?"
        params.extend((int(limit), max(0, int(offset))))
        return [dict(r) for r in self._read(sql, tuple(params))]

    def steps(self, task_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._read(
                "SELECT * FROM task_runtime_steps WHERE task_id=? ORDER BY ordinal",
                (task_id,),
            )
        ]

    def events(self, task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._read(
                "SELECT * FROM task_runtime_events WHERE task_id=? ORDER BY seq DESC LIMIT ?",
                (task_id, int(limit)),
            )
        ]

    def counts_by_state(self) -> dict[str, int]:
        rows = self._read("SELECT state, COUNT(*) AS n FROM task_runtime_tasks GROUP BY state")
        return {str(r["state"]): int(r["n"]) for r in rows}

    # -- 写
    def create(
        self,
        *,
        task_id: str,
        kind: str,
        title: str,
        payload: dict[str, Any],
        steps: list[str],
        course_id: int | None = None,
        priority: int = 100,
        request_key: str | None = None,
        step_total: int | None | str = "auto",
    ) -> tuple[dict[str, Any], bool]:
        """建任务。返回 ``(任务, 是否新建)``。

        幂等：``request_key`` 已存在时直接返回原任务、``created=False``，
        不产生第二个任务（用户连点两次「导入」只有一个任务）。

        ``step_total`` 三态，**必须区分**：

        - ``"auto"``（默认）：用 ``len(steps)``
        - ``None``：显式「步数未知」，库里存 NULL，界面只显示阶段文字
        - 整数：就是这么多步

        为什么不能用 ``None`` 同时表示「没传」和「未知」：那样调用方想表达
        「我不知道要几步」时会被悄悄替换成 ``len(steps)``，
        于是任务书 §9.4 的「不得伪造百分比」在界面上就被破坏了
        （G1.2 真实踩到：界面显示了「1/1 步」）。
        """

        if step_total == "auto":
            resolved_total: int | None = len(steps) or None
        elif step_total is None:
            resolved_total = None
        else:
            resolved_total = int(step_total)

        def action(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            if request_key:
                existing = conn.execute(
                    "SELECT * FROM task_runtime_tasks WHERE request_key=?", (request_key,)
                ).fetchone()
                if existing is not None:
                    return dict(existing), False
            stamp = now_text()
            conn.execute(
                """INSERT INTO task_runtime_tasks(
                       task_id, kind, course_id, title, state, priority,
                       step_total, step_done, request_key, payload_json,
                       created_at, updated_at)
                   VALUES(?,?,?,?,'waiting',?,?,0,?,?,?,?)""",
                (
                    task_id,
                    kind,
                    course_id,
                    title,
                    int(priority),
                    resolved_total,
                    request_key,
                    _json(payload),
                    stamp,
                    stamp,
                ),
            )
            for ordinal, name in enumerate(steps, start=1):
                conn.execute(
                    """INSERT INTO task_runtime_steps(task_id, ordinal, name, state)
                       VALUES(?,?,?,'pending')""",
                    (task_id, ordinal, name),
                )
            self._event(conn, task_id, "created", None, {"kind": kind, "steps": len(steps)})
            row = conn.execute(
                "SELECT * FROM task_runtime_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            return dict(row), True

        return self.writer.run(action)

    def claim(self, task_id: str, *, owner_token: str, owner_pid: int) -> dict[str, Any] | None:
        """认领任务：拿租约并让 epoch 加一。

        条件写：只有 :data:`CLAIMABLE` 里的状态、且租约空闲（或已过期）才认领成功。
        两个 worker 同时认领，只有一个 ``rowcount==1``，另一个拿到 ``None``——
        这由 SQLite 的写锁保证，不靠 Python 层的 if 判断。
        """

        def action(conn: sqlite3.Connection) -> dict[str, Any] | None:
            stamp = now_text()
            cur = conn.execute(
                f"""UPDATE task_runtime_tasks
                      SET state='running',
                          owner_token=?,
                          owner_pid=?,
                          lease_until=?,
                          lease_epoch=lease_epoch+1,
                          attempt=attempt+1,
                          started_at=COALESCE(started_at, ?),
                          updated_at=?,
                          error_code=NULL,
                          error_text=NULL
                    WHERE task_id=?
                      AND state IN ({",".join("?" * len(CLAIMABLE))})
                      AND (lease_until IS NULL OR lease_until < ?)""",
                (
                    owner_token,
                    int(owner_pid),
                    lease_deadline(),
                    stamp,
                    stamp,
                    task_id,
                    *CLAIMABLE,
                    stamp,
                ),
            )
            if cur.rowcount != 1:
                return None
            row = conn.execute(
                "SELECT * FROM task_runtime_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            epoch = int(row["lease_epoch"])
            self._event(conn, task_id, "leased", epoch, {"owner_pid": int(owner_pid)})
            return dict(row)

        return self.writer.run(action)

    def next_candidate(self) -> str | None:
        """取一个可执行任务 id（不认领，只是挑）。候选集见 :data:`CLAIMABLE`。"""
        rows = self._read(
            f"""SELECT task_id FROM task_runtime_tasks
                WHERE state IN ({",".join("?" * len(CLAIMABLE))})
                  AND (lease_until IS NULL OR lease_until < ?)
                ORDER BY priority ASC, created_at ASC
                LIMIT 1""",
            (*CLAIMABLE, now_text()),
        )
        return str(rows[0]["task_id"]) if rows else None

    def runnable_count(self) -> int:
        """有多少任务正等着被跑（与 :meth:`next_candidate` 同一判据）。

        启动引导用它决定「要不要拉 worker」：只看 ``requeue_expired`` 的计数会漏掉
        ``waiting``——那种任务的租约从来没设过，谈不上「过期」。
        这条查询同时也是一次**表结构探针**：表不存在会抛异常，worker 据此
        拒绝写就绪标记。
        """
        rows = self._read(
            f"""SELECT COUNT(*) AS n FROM task_runtime_tasks
                WHERE state IN ({",".join("?" * len(CLAIMABLE))})
                  AND (lease_until IS NULL OR lease_until < ?)""",
            (*CLAIMABLE, now_text()),
        )
        return int(rows[0]["n"]) if rows else 0

    def renew(self, task_id: str, epoch: int, *, seconds: int = LEASE_SECONDS) -> bool:
        """续租。返回 False 表示租约已丢（被别人接管或任务已终态）。"""

        def action(conn: sqlite3.Connection) -> bool:
            cur = conn.execute(
                """UPDATE task_runtime_tasks
                      SET lease_until=?, updated_at=?
                    WHERE task_id=? AND lease_epoch=? AND state='running'""",
                (lease_deadline(seconds), now_text(), task_id, int(epoch)),
            )
            return cur.rowcount == 1

        return self.writer.run(action)

    def set_progress(
        self, task_id: str, epoch: int, *, note: str | None = None, step_done: int | None = None
    ) -> None:
        def action(conn: sqlite3.Connection) -> None:
            fields = ["updated_at=?"]
            params: list[Any] = [now_text()]
            if note is not None:
                fields.append("progress_note=?")
                params.append(note)
            if step_done is not None:
                fields.append("step_done=?")
                params.append(int(step_done))
            params.extend([task_id, int(epoch)])
            cur = conn.execute(
                f"UPDATE task_runtime_tasks SET {', '.join(fields)} "
                "WHERE task_id=? AND lease_epoch=?",
                tuple(params),
            )
            self._require(cur, task_id, epoch)

        self.writer.run(action)

    def start_step(self, task_id: str, epoch: int, ordinal: int, *, input_hash: str | None) -> None:
        def action(conn: sqlite3.Connection) -> None:
            stamp = now_text()
            cur = conn.execute(
                """UPDATE task_runtime_steps
                      SET state='running', input_hash=?, started_at=?, attempt=attempt+1
                    WHERE task_id=? AND ordinal=?""",
                (input_hash, stamp, task_id, int(ordinal)),
            )
            if cur.rowcount != 1:
                raise TaskNotFound(f"{task_id}#{ordinal}")
            cur2 = conn.execute(
                "UPDATE task_runtime_tasks SET updated_at=? WHERE task_id=? AND lease_epoch=?",
                (stamp, task_id, int(epoch)),
            )
            self._require(cur2, task_id, epoch)

        self.writer.run(action)

    def finish_step(
        self,
        task_id: str,
        epoch: int,
        ordinal: int,
        *,
        state: str,
        output: Any = None,
        error: str | None = None,
    ) -> None:
        def action(conn: sqlite3.Connection) -> None:
            stamp = now_text()
            cur = conn.execute(
                """UPDATE task_runtime_steps
                      SET state=?, output_json=?, finished_at=?, error_text=?
                    WHERE task_id=? AND ordinal=?""",
                (
                    state,
                    None if output is None else _json(output),
                    stamp,
                    error,
                    task_id,
                    int(ordinal),
                ),
            )
            if cur.rowcount != 1:
                raise TaskNotFound(f"{task_id}#{ordinal}")
            done = conn.execute(
                "SELECT COUNT(*) FROM task_runtime_steps WHERE task_id=? AND state IN "
                "('completed','skipped')",
                (task_id,),
            ).fetchone()[0]
            cur2 = conn.execute(
                """UPDATE task_runtime_tasks
                      SET step_done=?, updated_at=?
                    WHERE task_id=? AND lease_epoch=?""",
                (int(done), stamp, task_id, int(epoch)),
            )
            self._require(cur2, task_id, epoch)
            self._event(conn, task_id, "step_" + state, epoch, {"ordinal": int(ordinal)})

        self.writer.run(action)

    def finish(
        self,
        task_id: str,
        epoch: int,
        *,
        state: str,
        result: Any = None,
        error_code: str | None = None,
        error_text: str | None = None,
    ) -> None:
        """把任务推到终态或 partial。非法转移抛 :class:`StateRejected`。"""

        def action(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT state, lease_epoch FROM task_runtime_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            if int(row["lease_epoch"]) != int(epoch):
                raise LeaseLost(task_id, int(epoch))
            current = str(row["state"])
            if state != current and state not in TRANSITIONS.get(current, frozenset()):
                raise StateRejected(task_id, current, state)
            stamp = now_text()
            cur = conn.execute(
                """UPDATE task_runtime_tasks
                      SET state=?, result_json=?, error_code=?, error_text=?,
                          updated_at=?, finished_at=?, lease_until=NULL,
                          owner_token=NULL, owner_pid=NULL,
                          lease_epoch=lease_epoch+1,
                          progress_note=COALESCE(?, progress_note)
                    WHERE task_id=? AND lease_epoch=?""",
                (
                    state,
                    None if result is None else _json(result),
                    error_code,
                    error_text,
                    stamp,
                    stamp if state in TERMINAL_STATES else None,
                    _terminal_note(state),
                    task_id,
                    int(epoch),
                ),
            )
            self._require(cur, task_id, epoch)
            self._event(
                conn,
                task_id,
                "finish" if state in TERMINAL_STATES else "state",
                int(epoch),
                {"state": state, "error_code": error_code},
            )

        self.writer.run(action)

    def cancel(self, task_id: str, *, reason: str = "user") -> bool:
        """用户取消。已终态返回 False；运行中只打标记，由 worker 在步骤边界退出。"""

        def action(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT state FROM task_runtime_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            current = str(row["state"])
            if current in TERMINAL_STATES:
                return False
            if current == "running":
                # 不在这里改成 cancelled：worker 还在写，硬改会让它下一步写入失败
                # 但用户需要看到「已请求取消」。用 progress_note 表达，worker 读到就停。
                conn.execute(
                    "UPDATE task_runtime_tasks SET progress_note=?, updated_at=? WHERE task_id=?",
                    ("正在取消（当前步骤跑完即停）", now_text(), task_id),
                )
                self._event(conn, task_id, "cancel_requested", None, {"reason": reason})
                return True
            conn.execute(
                """UPDATE task_runtime_tasks
                      SET state='cancelled', finished_at=?, updated_at=?,
                          error_code='cancelled', error_text=?, lease_until=NULL,
                          lease_epoch=lease_epoch+1
                    WHERE task_id=?""",
                (now_text(), now_text(), reason, task_id),
            )
            self._event(conn, task_id, "cancel", None, {"reason": reason})
            return True

        return self.writer.run(action)

    def cancel_requested(self, task_id: str) -> bool:
        """worker 用：用户是否请求了取消。"""
        rows = self._read(
            "SELECT progress_note FROM task_runtime_tasks WHERE task_id=?", (task_id,)
        )
        return bool(rows) and str(rows[0]["progress_note"] or "").startswith("正在取消")

    def retry(self, task_id: str) -> bool:
        """用户点「重试」：把已结束的任务重新排进队列。返回是否真的排上了。

        **这是唯一能把 ``partial`` 拉回队列的入口**。``partial`` 不在
        :data:`CLAIMABLE` 里，worker 不会自己去重跑它——否则「部分完成」
        会在一秒内被自动改写，用户永远看不到。

        与 :meth:`cancel` 一样，这是**用户命令**，不走 ``TRANSITIONS``
        （状态机描述的是执行流内部的合法迁移，而这里是「重开一轮」）。
        ``attempt`` 清零：用户主动重试不应该被之前的失败次数卡住。

        顺带清掉上一次运行留下的观感垃圾：``finished_at`` / ``progress_note`` /
        ``result_json``。不清的话卡片会显示「已完成 · 3/3 步」却又在跑，
        排查时极易误判。
        """

        def action(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT state FROM task_runtime_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if row is None:
                raise TaskNotFound(task_id)
            current = str(row["state"])
            if current not in RETRYABLE:
                return False
            done = conn.execute(
                "SELECT COUNT(*) FROM task_runtime_steps "
                "WHERE task_id=? AND state IN ('completed','skipped')",
                (task_id,),
            ).fetchone()[0]
            stamp = now_text()
            cur = conn.execute(
                f"""UPDATE task_runtime_tasks
                      SET state='retrying', lease_until=NULL, owner_token=NULL,
                          owner_pid=NULL, lease_epoch=lease_epoch+1, attempt=0,
                          error_code=NULL, error_text=NULL, finished_at=NULL,
                          progress_note=NULL, result_json=NULL, step_done=?,
                          updated_at=?
                    WHERE task_id=? AND state IN ({",".join("?" * len(RETRYABLE))})""",
                (int(done), stamp, task_id, *RETRYABLE),
            )
            if cur.rowcount != 1:
                return False
            self._event(conn, task_id, "retry", None, {"from": current})
            return True

        return self.writer.run(action)

    def requeue_expired(self, *, max_attempt: int = MAX_ATTEMPT) -> dict[str, int]:
        """启动恢复：把租约过期的 running/retrying 任务重新排队。

        超过 ``max_attempt`` 的转 ``failed``（``error_code='lease_expired'``），
        否则转 ``retrying`` 等下一次认领。

        **必须让 epoch 失效**：这里把 ``lease_epoch`` 再加一，
        这样即使原 worker 还活着、还想续租或写结果，也会被 CAS 拒绝。
        """

        def action(conn: sqlite3.Connection) -> dict[str, int]:
            stamp = now_text()
            rows = conn.execute(
                """SELECT task_id, attempt FROM task_runtime_tasks
                    WHERE state IN ('running','retrying')
                      AND (lease_until IS NULL OR lease_until < ?)""",
                (stamp,),
            ).fetchall()
            requeued = failed = 0
            for row in rows:
                task_id = str(row["task_id"])
                attempt = int(row["attempt"])
                if attempt >= max_attempt:
                    conn.execute(
                        """UPDATE task_runtime_tasks
                              SET state='failed', error_code='lease_expired',
                                  error_text=?, finished_at=?, updated_at=?,
                                  lease_until=NULL, owner_token=NULL, owner_pid=NULL,
                                  lease_epoch=lease_epoch+1
                            WHERE task_id=?""",
                        (
                            f"租约过期且已尝试 {attempt} 次，不再自动恢复",
                            stamp,
                            stamp,
                            task_id,
                        ),
                    )
                    self._event(conn, task_id, "failed", None, {"error_code": "lease_expired"})
                    failed += 1
                else:
                    conn.execute(
                        """UPDATE task_runtime_tasks
                              SET state='retrying', lease_until=NULL,
                                  owner_token=NULL, owner_pid=NULL,
                                  lease_epoch=lease_epoch+1,
                                  progress_note=?, updated_at=?
                            WHERE task_id=?""",
                        ("上次执行中断，已重新排队", stamp, task_id),
                    )
                    self._event(conn, task_id, "recovered", None, {"attempt": attempt})
                    requeued += 1
            # 运行中的步骤回到 pending，让它重跑（步骤级检查点由 output_json 决定是否复用）
            conn.execute(
                """UPDATE task_runtime_steps SET state='pending'
                    WHERE state='running'
                      AND task_id IN (SELECT task_id FROM task_runtime_tasks
                                       WHERE state IN ('waiting','retrying','partial'))"""
            )
            return {"requeued": requeued, "failed": failed}

        return self.writer.run(action)

    def orphan_running(self) -> list[dict[str, Any]]:
        """只读：当前仍被租约占着的任务（用于诊断）。"""
        return [
            dict(r)
            for r in self._read(
                "SELECT * FROM task_runtime_tasks WHERE state IN ('running','retrying') "
                "ORDER BY updated_at DESC"
            )
        ]

    # -- 内部
    @staticmethod
    def _require(cur: sqlite3.Cursor, task_id: str, epoch: int) -> None:
        if cur.rowcount != 1:
            raise LeaseLost(task_id, int(epoch))

    @staticmethod
    def _event(
        conn: sqlite3.Connection,
        task_id: str,
        event: str,
        epoch: int | None,
        detail: dict[str, Any] | None,
    ) -> None:
        conn.execute(
            "INSERT INTO task_runtime_events(task_id, at, event, epoch, detail_json) "
            "VALUES(?,?,?,?,?)",
            (task_id, now_text(), event, epoch, None if detail is None else _json(detail)),
        )


def _terminal_note(state: str) -> str | None:
    return {
        "completed": "已完成",
        "failed": "已失败",
        "cancelled": "已取消",
        "partial": "部分完成",
    }.get(state)


def default_db_path() -> Path:
    """任务库与主库同目录（同一个 ``luojia.db``）。

    单独放一个文件会让「任务引用文档 id」变成跨库引用，恢复备份时容易漏。
    """
    from luojia.config import DB_PATH

    return Path(os.environ.get("LUOJIA_TASK_DB") or DB_PATH)


__all__ = [
    "BUSY_TIMEOUT_MS",
    "CLAIMABLE",
    "HEARTBEAT_SECONDS",
    "LEASE_SECONDS",
    "MAX_ATTEMPT",
    "RETRYABLE",
    "LeaseLost",
    "StateRejected",
    "TaskNotFound",
    "TaskStore",
    "Writer",
    "default_db_path",
    "lease_deadline",
    "now_text",
    "parse_time",
]
