"""历史对话搜索（SQLite FTS5 trigram）。

为什么单独建一张索引
--------------------
``chunks`` 的 FTS 索引是给资料检索用的；对话记录在 ``messages`` 表，
两者查询语义不同（前者按课程过滤，后者要按会话跳转），共用一张表会互相污染。

做法与 ``lexical.py`` 一致：external content + 触发器同步，
**所有写入路径都不用改**——无论是界面新建会话还是流式写入，索引自动跟着走。

中文仍然用 ``trigram`` 分词器：``unicode61`` 对中文是失效的（实测 0 命中），
代价是少于 3 个字的查询词查不到，这一点在界面上如实说明。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from luojia.db import Database
from luojia.lexical import MAX_TERMS, match_expr, query_terms

FTS_TABLE = "messages_fts"
MIN_QUERY_CHARS = 2       # 提示用：更短的查询基本查不到


@dataclass(slots=True)
class HistoryHit:
    message_id: int
    session_id: int
    session_title: str
    role: str
    content: str
    created_at: str
    rank_score: float


_SCHEMA = f"""
CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5(
    content,
    content='messages',
    content_rowid='id',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO {FTS_TABLE}(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, content)
    VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE ON messages BEGIN
    INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, content)
    VALUES ('delete', old.id, old.content);
    INSERT INTO {FTS_TABLE}(rowid, content) VALUES (new.id, new.content);
END;
"""


def _table_exists(db: Database) -> bool:
    row = db.query_one(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (FTS_TABLE,)
    )
    return row is not None


def ensure_index(db: Database) -> bool:
    """建表 + 触发器；首次创建时把已有消息补进索引。"""
    try:
        fresh = not _table_exists(db)
        db.conn.executescript(_SCHEMA)
        if fresh:
            db.conn.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('rebuild')")
        return True
    except Exception:  # noqa: BLE001 - 缺 FTS5 时降级为"搜索不可用"
        return False


def is_ready(db: Database) -> bool:
    if not _table_exists(db):
        return False
    try:
        a = db.query_one(f"SELECT COUNT(*) AS n FROM {FTS_TABLE}")["n"]
        b = db.query_one("SELECT COUNT(*) AS n FROM messages")["n"]
        return int(a) == int(b)
    except Exception:  # noqa: BLE001
        return False


def rebuild(db: Database) -> bool:
    if not ensure_index(db):
        return False
    try:
        db.conn.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('rebuild')")
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 查询
_WS = re.compile(r"\s+")


def excerpt(content: str, query: str, width: int = 48) -> str:
    """截一段包含关键词的上下文；找不到关键词就从开头截。"""
    text = _WS.sub(" ", content or "").strip()
    terms = [t for t in query_terms(query) if len(t) >= MIN_QUERY_CHARS]
    pos = -1
    for term in terms:
        pos = text.find(term)
        if pos >= 0:
            break
    if pos < 0:
        return text[: width * 2] + ("…" if len(text) > width * 2 else "")
    start = max(0, pos - width // 2)
    end = min(len(text), start + width * 2)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def search(db: Database, query: str, *, limit: int = 20) -> list[HistoryHit]:
    """按关键词搜索历史问答，按相关度排序。

    **只搜用户提问和助手回答的正文**，不搜标题——标题往往是自动截取，
    搜到标题却看不到正文会让人困惑。
    """
    query = (query or "").strip()
    if len(query) < MIN_QUERY_CHARS or not is_ready(db):
        return []
    terms = query_terms(query)[:MAX_TERMS]
    if not terms:
        return []

    sql = (
        f"SELECT m.id AS id, m.session_id AS session_id, m.role AS role, "
        f"m.content AS content, m.created_at AS created_at, "
        f"s.title AS title, bm25({FTS_TABLE}) AS b "
        f"FROM {FTS_TABLE} f "
        f"JOIN messages m ON m.id = f.rowid "
        f"JOIN sessions s ON s.id = m.session_id "
        f"WHERE {FTS_TABLE} MATCH ? "
        f"ORDER BY b ASC LIMIT ?"
    )
    try:
        rows = db.query(sql, (match_expr(terms), max(1, int(limit))))
    except Exception:  # noqa: BLE001 - 搜索是增强项，坏了不能拖垮页面
        return []

    return [
        HistoryHit(
            message_id=int(r["id"]),
            session_id=int(r["session_id"]),
            session_title=str(r["title"] or ""),
            role=str(r["role"]),
            content=str(r["content"] or ""),
            created_at=str(r["created_at"] or ""),
            rank_score=round(-float(r["b"]), 4),
        )
        for r in rows
    ]
