"""SQLite 元数据层：课程、文档、片段、模型配置、会话与消息。

设计要点
--------
* 只存结构化元数据；文档正文与向量分别落在 uploads/ 与 chroma/ 目录。
* 使用 sqlite3 标准库，开启 WAL 以便 Streamlit 多线程读取。
* 连接按线程复用（streamlit 的脚本重跑机制下最稳妥）。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from luojia.config import DB_PATH, ensure_dirs

_SCHEMA_VERSION = 9

_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- 课程（= 一个独立知识库）
CREATE TABLE IF NOT EXISTS courses (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT    NOT NULL UNIQUE,
    description     TEXT    NOT NULL DEFAULT '',
    color           TEXT    NOT NULL DEFAULT '#10B981',
    icon            TEXT    NOT NULL DEFAULT '📘',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- 上传的学习资料
CREATE TABLE IF NOT EXISTS documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id       INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    filename        TEXT    NOT NULL,          -- 用户看到的原始文件名
    stored_path     TEXT    NOT NULL,          -- 本地落盘路径
    file_type       TEXT    NOT NULL,          -- .pdf / .pptx ...
    file_size       INTEGER NOT NULL DEFAULT 0,
    file_hash       TEXT    NOT NULL DEFAULT '',
    page_count      INTEGER NOT NULL DEFAULT 0,
    chunk_count     INTEGER NOT NULL DEFAULT 0,
    char_count      INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'pending',  -- pending/parsing/indexed/failed
    error_message   TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    indexed_at      TEXT,                     -- 最近一次索引完成时间
    embedding_model TEXT    NOT NULL DEFAULT '',  -- 建索引用的向量模型（换模型需重建）
    -- Phase 4.2.3：文档质量诊断（JSON，见 quality.DocumentQuality）
    quality_score   INTEGER NOT NULL DEFAULT 100,
    quality_level   TEXT    NOT NULL DEFAULT 'good',   -- good/fair/poor
    quality_json    TEXT    NOT NULL DEFAULT '{}'      -- 完整报告（含逐片段明细）
);
CREATE INDEX IF NOT EXISTS idx_documents_course ON documents(course_id);
CREATE INDEX IF NOT EXISTS idx_documents_hash   ON documents(file_hash);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);

-- 文本片段（切分结果，向量在 Chroma 中，以 chunk_uid 关联）
CREATE TABLE IF NOT EXISTS chunks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_uid       TEXT    NOT NULL UNIQUE,
    document_id     INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    course_id       INTEGER NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
    chunk_index     INTEGER NOT NULL,
    page_no         INTEGER,                   -- PDF/PPT 页码，从 1 开始
    section         TEXT    NOT NULL DEFAULT '',
    locator         TEXT    NOT NULL DEFAULT '',  -- 人类可读位置，如「第 3 页」「第 5 张幻灯片」
    content         TEXT    NOT NULL,
    char_count      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc    ON chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_chunks_course ON chunks(course_id);

-- 对话模型配置（API Key 不进库，只存 keyring 引用键）
CREATE TABLE IF NOT EXISTS llm_configs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    display_name    TEXT    NOT NULL,
    provider        TEXT    NOT NULL DEFAULT 'custom',
    provider_key    TEXT    NOT NULL DEFAULT 'custom',  -- providers.py 中的 key
    base_url        TEXT    NOT NULL,
    model_id        TEXT    NOT NULL,
    protocol        TEXT    NOT NULL DEFAULT 'openai',
    secret_ref      TEXT    NOT NULL,          -- keyring 中的条目名，非明文
    temperature     REAL    NOT NULL DEFAULT 0.3,
    max_tokens      INTEGER NOT NULL DEFAULT 2048,
    is_active       INTEGER NOT NULL DEFAULT 0,
    last_test_at    TEXT,
    last_test_ok    INTEGER,
    last_test_msg   TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- Embedding 配置（与对话模型完全独立）
CREATE TABLE IF NOT EXISTS embedding_configs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    display_name    TEXT    NOT NULL,
    engine          TEXT    NOT NULL DEFAULT 'local',   -- local / openai
    protocol        TEXT    NOT NULL DEFAULT 'openai',
    model_id        TEXT    NOT NULL,
    base_url        TEXT    NOT NULL DEFAULT '',
    secret_ref      TEXT    NOT NULL DEFAULT '',
    dim             INTEGER NOT NULL DEFAULT 0,
    is_active       INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- 问答会话
CREATE TABLE IF NOT EXISTS sessions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT    NOT NULL DEFAULT '新对话',
    course_scope    TEXT    NOT NULL DEFAULT 'auto',    -- auto=全库 / custom=指定课程
    course_ids_json TEXT    NOT NULL DEFAULT '[]',      -- custom 时的课程 ID 列表
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at DESC);

-- 会话消息
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role            TEXT    NOT NULL,                  -- user / assistant
    content         TEXT    NOT NULL,
    citations_json  TEXT    NOT NULL DEFAULT '[]',     -- 结构化引用快照（含原文）
    trace_json      TEXT    NOT NULL DEFAULT '{}',     -- 检索/模型/拒答等元数据
    status          TEXT    NOT NULL DEFAULT 'ok',     -- ok/refused/no_result/failed
    error           TEXT    NOT NULL DEFAULT '',       -- 失败原因（status=failed 时）
    model           TEXT    NOT NULL DEFAULT '',       -- 生成该回答的模型
    created_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id);

-- 应用级键值设置
CREATE TABLE IF NOT EXISTS app_settings (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@contextmanager
def backup_connection(path: Path | str) -> Iterator[sqlite3.Connection]:
    """在线备份用的目标连接，退出时**一定**关闭。

    ``with sqlite3.connect(p) as c`` 只是事务上下文管理器：``__exit__`` 提交或回滚，
    连接本身仍然打开。Windows 下被占住的备份文件删不掉、改不了名，
    迁移时 ``rename`` 目标目录也会失败（Phase 5.0 在 space_folders 上真实撞过 WinError 32）。

    这里显式 ``close()``，异常路径也走得到。
    """
    conn = sqlite3.connect(path)
    try:
        yield conn
    finally:
        conn.close()


class Database:
    """轻量 SQLite 封装：线程本地连接 + 便捷查询方法。"""

    def __init__(self, path: Path | str = DB_PATH) -> None:
        self.path = Path(path)
        self._local = threading.local()

    # ------------------------------------------------------------ 连接管理
    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                self.path,
                check_same_thread=False,
                timeout=30.0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """关闭当前线程的连接。

        迁移/还原数据目录前必须调用：Windows 下被占住的 ``luojia.db`` 会让目录
        ``rename`` 直接报 ``WinError 32``。调用后下次访问 ``conn`` 会自动重连。
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._local.conn = None

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # ------------------------------------------------------------ 基础查询
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.transaction() as conn:
            return conn.execute(sql, tuple(params))

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    def scalar(self, sql: str, params: Iterable[Any] = (), default: Any = 0) -> Any:
        row = self.conn.execute(sql, tuple(params)).fetchone()
        if row is None or row[0] is None:
            return default
        return row[0]

    # ------------------------------------------------------------ 初始化
    def init_schema(self) -> None:
        ensure_dirs()
        with self.transaction() as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(
                "INSERT OR IGNORE INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)",
                ("schema_version", "0", _now()),  # finalized only after required migrations succeed
            )
        self._migrate()
        self._seed_default_embedding()
        from luojia.ai_usage import ensure_usage_schema
        ensure_usage_schema(self)
        # Phase 5.2 G3~G7：学习 / 研究 / 空间生命周期共 11 张表 + 2 个可空列。
        # 放在 ensure_usage_schema 之后，因为其中一条 ALTER 目标是 ai_usage_calls。
        from luojia.domains.schema import ensure_domain_schema
        ensure_domain_schema(self)

    def _migrate(self) -> None:
        """把旧版本数据库补齐到当前结构（幂等）。"""
        migrations: list[tuple[str, str, str]] = [
            # (表, 列, 列定义)
            ("llm_configs", "protocol", "TEXT NOT NULL DEFAULT 'openai'"),
            ("llm_configs", "provider_key", "TEXT NOT NULL DEFAULT 'custom'"),
            ("embedding_configs", "protocol", "TEXT NOT NULL DEFAULT 'openai'"),
            ("embedding_configs", "dim", "INTEGER NOT NULL DEFAULT 0"),
            # Stage 3：文档索引时间与所用向量模型
            ("documents", "indexed_at", "TEXT"),
            ("documents", "embedding_model", "TEXT NOT NULL DEFAULT ''"),
            # Stage 3：片段的人类可读位置描述
            ("chunks", "locator", "TEXT NOT NULL DEFAULT ''"),
            # Phase 4.2：会话范围与消息状态
            ("sessions", "course_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("messages", "status", "TEXT NOT NULL DEFAULT 'ok'"),
            ("messages", "error", "TEXT NOT NULL DEFAULT ''"),
            ("messages", "model", "TEXT NOT NULL DEFAULT ''"),
            # Phase 4.2.3：文档质量诊断结果
            ("documents", "quality_score", "INTEGER NOT NULL DEFAULT 100"),
            ("documents", "quality_level", "TEXT NOT NULL DEFAULT 'good'"),
            ("documents", "quality_json", "TEXT NOT NULL DEFAULT '{}'"),
        ]
        for table, column, ddl in migrations:
            if not self._column_exists(table, column):
                try:
                    self.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                except sqlite3.OperationalError:
                    pass
        self._ensure_index(
            "idx_sessions_updated", "sessions", "updated_at DESC"
        )
        # Phase 4.2.1：词法索引（FTS5）。建不起来就算了——混合检索会退回纯向量，
        # 但不能因为老系统缺 FTS5 就让整个应用启动失败。
        try:
            from luojia import lexical

            lexical.ensure_index(self)
        except Exception:  # noqa: BLE001
            pass
        # Phase 4.2.2：历史对话搜索（同样依赖 FTS5，缺了就只是搜不到，不影响启动）
        try:
            from luojia import history_search

            history_search.ensure_index(self)
        except Exception:  # noqa: BLE001
            pass
        # Phase 4.5-2A: additive source assets/build metadata, no index activation.
        # Unlike optional FTS, a failed source schema install must be reported.
        from luojia.source_schema import ensure_source_schema

        ensure_source_schema(self)
        # Phase 4.6-A: independent user organization metadata; no vector changes.
        from luojia.organization import ensure_organization_schema

        ensure_organization_schema(self)
        self.set_setting("schema_version", str(_SCHEMA_VERSION))

    def _ensure_index(self, name: str, table: str, columns: str) -> None:
        """旧库不会自动建新索引，这里补一次（已存在则忽略）。"""
        try:
            self.execute(
                f"CREATE INDEX IF NOT EXISTS {name} ON {table}({columns})"
            )
        except sqlite3.OperationalError:
            pass

    def _column_exists(self, table: str, column: str) -> bool:
        try:
            rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.OperationalError:
            return False
        return any(r["name"] == column for r in rows)

    def _seed_default_embedding(self) -> None:
        """首次启动时写入默认本地 Embedding 配置，保证开箱即用。"""
        from luojia.config import DEFAULT_EMBEDDING_MODEL, LOCAL_EMBEDDING_MODELS

        if self.scalar("SELECT COUNT(*) FROM embedding_configs") > 0:
            return
        meta = LOCAL_EMBEDDING_MODELS[DEFAULT_EMBEDDING_MODEL]
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO embedding_configs
                   (display_name, engine, model_id, base_url, secret_ref, dim,
                    is_active, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    "本地 BGE 中文",
                    "local",
                    DEFAULT_EMBEDDING_MODEL,
                    "",
                    "",
                    int(meta["dim"]),
                    1,
                    _now(),
                    _now(),
                ),
            )

    # ------------------------------------------------------------ 设置项
    def get_setting(self, key: str, default: str = "") -> str:
        row = self.query_one("SELECT value FROM app_settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            """INSERT INTO app_settings(key, value, updated_at) VALUES (?,?,?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                              updated_at = excluded.updated_at""",
            (key, value, _now()),
        )

    def ping(self) -> bool:
        try:
            self.conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def stats(self) -> dict[str, int]:
        return {
            "courses": int(self.scalar("SELECT COUNT(*) FROM courses")),
            "documents": int(self.scalar("SELECT COUNT(*) FROM documents")),
            "chunks": int(self.scalar("SELECT COUNT(*) FROM chunks")),
            "configs": int(self.scalar("SELECT COUNT(*) FROM llm_configs")),
            "sessions": int(self.scalar("SELECT COUNT(*) FROM sessions")),
        }

    def storage_size(self) -> int:
        """统计 data/ 目录占用字节数。"""
        from luojia.config import DATA_DIR

        total = 0
        for p in DATA_DIR.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total


_db_singleton: Database | None = None


def get_db() -> Database:
    """全局单例（Streamlit 每次重跑脚本时复用同一连接）。"""
    global _db_singleton
    if _db_singleton is None:
        _db_singleton = Database()
        _db_singleton.init_schema()
    return _db_singleton
