"""Task Runtime 的表结构与初始化。

设计依据：``docs/Phase5.2_G0_TaskRuntime与数据模型设计.md`` §1.4 / §2.4。

两条硬规则：

1. **不静默建表**。主库的策略是「懒建表 + 不进 ``_migrate()``」，理由是
   「不允许启动软件时静默修改数据库结构」。Task Runtime 沿用这条：
   ``ensure_schema(db, confirmed=True)`` 必须由用户点按钮显式触发，
   未确认时抛 :class:`SchemaNotInitialized`，**不自动建**。

   这三张表已于 **2026-12-10 获用户单独批准**并落地，
   落地记录见 ``reports/P520_G1/apply_ddl_g13.json``（先备份后建表，
   备份 ``full-20261210-204828-7f25b2`` 内含 47 张表、不含任何
   ``task_runtime_*``，是可用的回退点）。批准的是**这一次建表**，
   不是「以后随便加表」——后续 DDL 仍须逐次报批。
2. **schema 版本独立**。用 ``app_settings['task_runtime_schema']``，
   不碰主库的 ``schema_version``，避免互相干扰版本判断。

相比 G0 设计的唯一结构增强是 ``lease_epoch``（fencing token）：

- 任务被认领一次，``lease_epoch`` 加一。
- 之后该 worker 的**每一次写入**都必须带 ``WHERE lease_epoch = ?``。
- 租约过期被别人接管后 epoch 变了，旧 worker 的写入影响 0 行 →
  抛 :class:`LeaseLost`，它必须立刻停下，**不可能覆盖新 worker 的结果**。

只靠「所有 worker 都调用同一个模块」不构成串行化：模块是代码，不是锁。
真正的串行化来自三层叠加——进程内单写线程、跨进程 ``BEGIN IMMEDIATE``、
以及每次写入的 epoch CAS。
"""

from __future__ import annotations

import sqlite3
from typing import Final

SCHEMA_VERSION: Final[str] = "1"
SETTING_KEY: Final[str] = "task_runtime_schema"

#: 任务状态（任务书 §8.2）
STATES: Final[tuple[str, ...]] = (
    "waiting",
    "running",
    "paused",
    "retrying",
    "partial",
    "completed",
    "failed",
    "cancelled",
)

#: 终态：不可再转
TERMINAL_STATES: Final[frozenset[str]] = frozenset({"completed", "failed", "cancelled"})

#: 步骤状态
STEP_STATES: Final[tuple[str, ...]] = (
    "pending",
    "running",
    "completed",
    "failed",
    "skipped",
    "cancelled",
)

#: 合法状态转移（其余一律拒绝，见设计 §1.3）
TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "waiting": frozenset({"running", "cancelled"}),
    "running": frozenset({"partial", "retrying", "paused", "completed", "failed", "cancelled"}),
    "partial": frozenset({"running", "completed", "failed", "cancelled"}),
    "retrying": frozenset({"running", "failed", "cancelled"}),
    "paused": frozenset({"running", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


class SchemaNotInitialized(RuntimeError):
    """Task Runtime 的表还没建，且调用方没有显式确认建表。"""


_DDL: Final[str] = """
CREATE TABLE IF NOT EXISTS task_runtime_tasks (
    task_id       TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    course_id     INTEGER,
    title         TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN
                  ('waiting','running','paused','retrying','partial','completed','failed','cancelled')),
    priority      INTEGER NOT NULL DEFAULT 100,
    owner_pid     INTEGER,
    owner_token   TEXT,
    lease_until   TEXT,
    lease_epoch   INTEGER NOT NULL DEFAULT 0,
    step_total    INTEGER,
    step_done     INTEGER NOT NULL DEFAULT 0,
    progress_note TEXT,
    request_key   TEXT UNIQUE,
    payload_json  TEXT NOT NULL,
    result_json   TEXT,
    error_code    TEXT,
    error_text    TEXT,
    attempt       INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_trt_state ON task_runtime_tasks(state, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_trt_course ON task_runtime_tasks(course_id);
CREATE INDEX IF NOT EXISTS idx_trt_lease ON task_runtime_tasks(state, lease_until);

CREATE TABLE IF NOT EXISTS task_runtime_steps (
    task_id     TEXT NOT NULL REFERENCES task_runtime_tasks(task_id) ON DELETE CASCADE,
    ordinal     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    state       TEXT NOT NULL CHECK (state IN
                ('pending','running','completed','failed','skipped','cancelled')),
    input_hash  TEXT,
    output_json TEXT,
    attempt     INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT,
    finished_at TEXT,
    error_text  TEXT,
    PRIMARY KEY (task_id, ordinal)
);

CREATE TABLE IF NOT EXISTS task_runtime_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    at          TEXT NOT NULL,
    event       TEXT NOT NULL,
    epoch       INTEGER,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_tre_task ON task_runtime_events(task_id, seq);
"""


def is_initialized(db: sqlite3.Connection | object) -> bool:
    """表是否已建（只读检测，不建任何东西）。"""
    conn = _conn_of(db)
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='task_runtime_tasks'"
    ).fetchone()
    if row is None:
        return False
    version = conn.execute(
        "SELECT value FROM app_settings WHERE key=?", (SETTING_KEY,)
    ).fetchone()
    return version is not None and str(version[0]) == SCHEMA_VERSION


def ensure_schema(db: sqlite3.Connection | object, *, confirmed: bool) -> bool:
    """建表。``confirmed=False`` 时只检测，不建。

    返回 True 表示「调用后已就绪」。未确认且未建表时抛
    :class:`SchemaNotInitialized` —— 由 UI 捕获后给用户一个按钮。
    """
    conn = _conn_of(db)
    if is_initialized(db):
        return True
    if not confirmed:
        raise SchemaNotInitialized(
            "后台任务系统的数据表尚未建立。需要用户确认后初始化（会先做全量备份）。"
        )
    now = _now()
    with _immediate(conn):
        for statement in _statements(_DDL):
            conn.execute(statement)
        conn.execute(
            "INSERT OR REPLACE INTO app_settings(key, value, updated_at) VALUES (?,?,?)",
            (SETTING_KEY, SCHEMA_VERSION, now),
        )
    return True


def _statements(script: str) -> list[str]:
    """把 DDL 脚本切成单条语句。

    不用 ``executescript``：它会先隐式 COMMIT 当前事务，
    外层 ``BEGIN IMMEDIATE`` 就白拿了，建表会脱离那个写锁。
    """
    out: list[str] = []
    for chunk in script.split(";"):
        text = chunk.strip()
        if text:
            out.append(text)
    return out


def _conn_of(db: sqlite3.Connection | object) -> sqlite3.Connection:
    """接受裸连接，也接受 ``luojia.db.Database``（取其线程本地连接）。"""
    if isinstance(db, sqlite3.Connection):
        return db
    conn = getattr(db, "conn", None)
    if isinstance(conn, sqlite3.Connection):
        return conn
    raise TypeError(f"需要 sqlite3.Connection 或 Database，收到 {type(db)!r}")


class _immediate:
    """``BEGIN IMMEDIATE`` 事务上下文：立刻拿写锁，避免读锁升级时的死锁。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._owns = False

    def __enter__(self) -> sqlite3.Connection:
        if self._conn.in_transaction:
            # 已经在外层事务里：不重复开，也不提交外层
            return self._conn
        self._conn.execute("BEGIN IMMEDIATE")
        self._owns = True
        return self._conn

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._owns:
            return
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._owns = False


def _now() -> str:
    from luojia.taskruntime.store import now_text

    return now_text()


__all__ = [
    "SCHEMA_VERSION",
    "SETTING_KEY",
    "STATES",
    "STEP_STATES",
    "TERMINAL_STATES",
    "TRANSITIONS",
    "SchemaNotInitialized",
    "ensure_schema",
    "is_initialized",
]
