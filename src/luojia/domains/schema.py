"""G3~G7 领域层的表结构（学习 / 研究 / 空间生命周期）。

设计依据：``docs/Phase5.2_G0_TaskRuntime与数据模型设计.md`` §2.2。
**2026-12-10 获用户一次性批准**，批准范围就是本模块 ``_DDL`` 里的 11 张表
与 ``_COLUMNS`` 里的 2 个可空新列，不多不少。落地记录见
``reports/P520_G3/apply_ddl_g3_g7.json``（先备份后建表）。

三条约束：

1. **只增不改**。这里没有任何 ``UPDATE`` / ``DELETE`` / ``DROP``，
   也没有改既有列的类型或约束。存量数据一行都不动。
2. **幂等**。``CREATE TABLE IF NOT EXISTS`` + 建列前先 ``PRAGMA table_info``
   判断，重复执行是空操作。所以它能挂在 ``Database._migrate()`` 里，
   与 ``ensure_source_schema`` / ``ensure_organization_schema`` 同一位置。
3. **不改主库版本号**。这 11 张表不参与 ``schema_version`` 的判断——
   它们的缺失只会让对应功能不可用，不会让整个应用起不来。

为什么不建 ``graph_layout_snapshots``（G0 文档列为 G3 需要）：
布局快照会在字号 / 节点尺寸调整后失效，属于「会过期的真相」。
节点变了缓存没变，图就会错位——比每次重算更糟。改为进程内重算 + 缓存。

为什么不给 ``courses`` 加 ``deleted_at``：``courses`` 被所有页面高频读取，
加软删字段会让每个查询都要带过滤，漏一处就是数据泄漏。
独立 ``course_lifecycle`` 左连接，遗漏只会「显示为未归档」——
失败方向更安全。
"""

from __future__ import annotations

import sqlite3
from typing import Final

#: 领域表版本。与主库 ``schema_version``、``task_runtime_schema`` 各自独立。
SCHEMA_VERSION: Final[str] = "1"
SETTING_KEY: Final[str] = "domain_schema"

#: 本模块负责的表（顺序无关，用于自检）
TABLES: Final[tuple[str, ...]] = (
    "learning_plans",
    "learning_steps",
    "practice_sets",
    "practice_items",
    "practice_attempts",
    "mistake_records",
    "mastery_snapshots",
    "research_projects",
    "research_project_sources",
    "research_findings",
    "course_lifecycle",
)

#: 需要补的可空列：(表, 列, 定义)。只允许「可空新增」。
_COLUMNS: Final[tuple[tuple[str, str, str], ...]] = (
    # G0 设计 §4.3：读取时优先相对数据根，缺失时回退绝对路径
    ("documents", "stored_relpath", "TEXT"),
    # 任务书 §11：调用记录要能归到所属空间
    ("ai_usage_calls", "course_id", "INTEGER"),
)

_DDL: Final[str] = """
CREATE TABLE IF NOT EXISTS learning_plans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id   INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    goal        TEXT    NOT NULL DEFAULT '',
    source_kind TEXT    NOT NULL DEFAULT 'material'
                CHECK (source_kind IN ('material','model','external')),
    status      TEXT    NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft','active','done','archived')),
    plan_json   TEXT    NOT NULL DEFAULT '{}',
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lp_course ON learning_plans(course_id, status);

CREATE TABLE IF NOT EXISTS learning_steps (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id        INTEGER NOT NULL REFERENCES learning_plans(id) ON DELETE CASCADE,
    ordinal        INTEGER NOT NULL,
    kind           TEXT    NOT NULL CHECK (kind IN ('explain','practice','review')),
    title          TEXT    NOT NULL DEFAULT '',
    target_concept TEXT    NOT NULL DEFAULT '',
    state          TEXT    NOT NULL DEFAULT 'pending'
                   CHECK (state IN ('pending','running','done','skipped')),
    detail_json    TEXT    NOT NULL DEFAULT '{}',
    created_at     TEXT    NOT NULL,
    UNIQUE (plan_id, ordinal)
);

CREATE TABLE IF NOT EXISTS practice_sets (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id  INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    plan_id    INTEGER REFERENCES learning_plans(id) ON DELETE SET NULL,
    title      TEXT    NOT NULL DEFAULT '',
    source_ref TEXT    NOT NULL DEFAULT '',
    created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ps_course ON practice_sets(course_id, created_at);

CREATE TABLE IF NOT EXISTS practice_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id       INTEGER NOT NULL REFERENCES practice_sets(id) ON DELETE CASCADE,
    ordinal      INTEGER NOT NULL,
    kind         TEXT    NOT NULL DEFAULT 'single'
                 CHECK (kind IN ('single','multi','blank','short')),
    stem         TEXT    NOT NULL,
    options_json TEXT    NOT NULL DEFAULT '[]',
    answer       TEXT    NOT NULL DEFAULT '',
    explanation  TEXT    NOT NULL DEFAULT '',
    concept      TEXT    NOT NULL DEFAULT '',
    UNIQUE (set_id, ordinal)
);

CREATE TABLE IF NOT EXISTS practice_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id     INTEGER NOT NULL REFERENCES practice_items(id) ON DELETE CASCADE,
    user_answer TEXT    NOT NULL DEFAULT '',
    is_correct  INTEGER NOT NULL DEFAULT 0 CHECK (is_correct IN (0,1)),
    elapsed_ms  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pa_item ON practice_attempts(item_id, created_at);

CREATE TABLE IF NOT EXISTS mistake_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id     INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    concept       TEXT    NOT NULL DEFAULT '',
    item_id       INTEGER REFERENCES practice_items(id) ON DELETE CASCADE,
    wrong_count   INTEGER NOT NULL DEFAULT 1,
    last_wrong_at TEXT    NOT NULL,
    meta_json     TEXT    NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_mr_course ON mistake_records(course_id, concept);

CREATE TABLE IF NOT EXISTS mastery_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id      INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    concept        TEXT    NOT NULL,
    score          REAL    NOT NULL DEFAULT 0,
    evidence_count INTEGER NOT NULL DEFAULT 0,
    computed_at    TEXT    NOT NULL,
    meta_json      TEXT    NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_ms_course
    ON mastery_snapshots(course_id, concept, computed_at);

CREATE TABLE IF NOT EXISTS research_projects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id  INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    title      TEXT    NOT NULL DEFAULT '',
    question   TEXT    NOT NULL DEFAULT '',
    status     TEXT    NOT NULL DEFAULT 'open'
               CHECK (status IN ('open','active','done','archived')),
    meta_json  TEXT    NOT NULL DEFAULT '{}',
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rp_course ON research_projects(course_id, status);

CREATE TABLE IF NOT EXISTS research_project_sources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER NOT NULL REFERENCES research_projects(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    role        TEXT    NOT NULL DEFAULT 'source',
    meta_json   TEXT    NOT NULL DEFAULT '{}',
    UNIQUE (project_id, document_id)
);

CREATE TABLE IF NOT EXISTS research_findings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id      INTEGER NOT NULL REFERENCES research_projects(id) ON DELETE CASCADE,
    content         TEXT    NOT NULL,
    evidence_status TEXT    NOT NULL
                    CHECK (evidence_status IN ('evidenced','hypothesis')),
    refs_json       TEXT    NOT NULL DEFAULT '[]',
    created_at      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rf_project
    ON research_findings(project_id, evidence_status);

CREATE TABLE IF NOT EXISTS course_lifecycle (
    course_id   INTEGER PRIMARY KEY REFERENCES courses(id) ON DELETE CASCADE,
    archived_at TEXT,
    deleted_at  TEXT,
    purge_after TEXT,
    meta_json   TEXT NOT NULL DEFAULT '{}'
);
"""


def is_initialized(db: sqlite3.Connection | object) -> bool:
    """只读检测：11 张表都在且版本标记等于当前版本。"""
    conn = _conn_of(db)
    present = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not set(TABLES) <= present:
        return False
    version = conn.execute(
        "SELECT value FROM app_settings WHERE key=?", (SETTING_KEY,)
    ).fetchone()
    return version is not None and str(version[0]) == SCHEMA_VERSION


def ensure_domain_schema(db: sqlite3.Connection | object) -> list[str]:
    """建表 + 补列。幂等，返回本次真正执行过的 DDL（便于测试与日志）。"""
    conn = _conn_of(db)
    done: list[str] = []
    for statement in _statements(_DDL):
        conn.execute(statement)
        done.append(_first_line(statement))
    for table, column, decl in _COLUMNS:
        # 目标表还没建时跳过，不抛错：``ai_usage_calls`` 由 ``ensure_usage_schema``
        # 在 ``_migrate()`` 之后才建，首次安装时这里还看不到它。
        # 下一次启动（或同一进程内再调一次）就会补上，属于自愈而非丢失。
        if not _table_exists(conn, table) or _column_exists(conn, table, column):
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        done.append(f"ALTER {table} ADD COLUMN {column} {decl}")
    conn.execute(
        "INSERT OR REPLACE INTO app_settings(key, value, updated_at) VALUES (?,?,?)",
        (SETTING_KEY, SCHEMA_VERSION, _now()),
    )
    conn.commit()
    return done


def missing_columns(db: sqlite3.Connection | object) -> list[str]:
    """哪些可空列还没补上（自检用）。"""
    conn = _conn_of(db)
    return [
        f"{table}.{column}"
        for table, column, _ in _COLUMNS
        if not _column_exists(conn, table, column)
    ]


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(str(row[1]) == column for row in rows)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _statements(script: str) -> list[str]:
    """切单条语句。不用 ``executescript``：它会隐式 COMMIT 外层事务。"""
    return [chunk.strip() for chunk in script.split(";") if chunk.strip()]


def _first_line(statement: str) -> str:
    return statement.splitlines()[0].strip()


def _conn_of(db: sqlite3.Connection | object) -> sqlite3.Connection:
    if isinstance(db, sqlite3.Connection):
        return db
    conn = getattr(db, "conn", None)
    if isinstance(conn, sqlite3.Connection):
        return conn
    raise TypeError(f"需要 sqlite3.Connection 或 Database，收到 {type(db)!r}")


def _now() -> str:
    from luojia.taskruntime.store import now_text

    return now_text()


__all__ = [
    "SCHEMA_VERSION",
    "SETTING_KEY",
    "TABLES",
    "ensure_domain_schema",
    "is_initialized",
    "missing_columns",
]
