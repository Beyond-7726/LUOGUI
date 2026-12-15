"""词法检索（SQLite FTS5 + BM25），用于可选的混合检索。

为什么需要它
------------
向量检索擅长"意思相近"，但对**稀有专有名词**很吃亏：
「克鲁斯卡尔算法」「property 装饰器」这类词，向量分数可能只勉强过阈值，
排名还被一堆语义泛泛相近的长文档片段挤下去。
BM25 正好相反：字面命中就高分。两者互补。

中文分词这个坑
--------------
FTS5 自带的 ``unicode61`` 把中文当连续字符，按空格切——整句中文会变成一个 token，
查询「霍夫曼」完全匹配不上（实测：0 命中）。
所以这里用 ``trigram`` 分词器（SQLite ≥ 3.34），它对中文是按字符三元组建索引，
支持子串匹配。代价是 **少于 3 个字的词无法命中**（比如「栈」「图」），
这一点在界面上如实说明，不假装支持。

索引怎么维护
------------
用 external content 表（``content='chunks'``）复用 ``chunks`` 表的正文，
不复制文本，只多一份倒排索引。三个触发器跟着 ``chunks`` 的增删改自动同步，
这样**所有写入路径都不用改**——索引流水线、删除课程、级联删除都自动生效。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from luojia.db import Database

FTS_TABLE = "chunks_fts"
MIN_TERM_CHARS = 3        # trigram 分词器能匹配的最短长度
MAX_TERMS = 24            # 单次查询最多拆多少个词条，防止超长问题把 SQL 撑爆

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9_]{3,}")


@dataclass(slots=True)
class LexicalHit:
    chunk_uid: str
    course_id: int
    rank_score: float      # 已转成"越大越相关"


class LexicalUnavailable(RuntimeError):
    """当前 SQLite 不支持 FTS5 trigram（老系统），混合检索应退回纯向量。"""


# ---------------------------------------------------------------- 索引维护
_SCHEMA = f"""
CREATE VIRTUAL TABLE IF NOT EXISTS {FTS_TABLE} USING fts5(
    content,
    content='chunks',
    content_rowid='id',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS chunks_fts_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO {FTS_TABLE}(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS chunks_fts_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO {FTS_TABLE}({FTS_TABLE}, rowid, content)
    VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS chunks_fts_au AFTER UPDATE ON chunks BEGIN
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
    """建好 FTS 表与触发器；首次创建时把已有片段补进去。

    返回 ``True`` 表示词法检索可用。
    """
    try:
        fresh = not _table_exists(db)
        db.conn.executescript(_SCHEMA)
        if fresh:
            # 老数据：把 chunks 里已有的正文灌进索引
            db.conn.execute(f"INSERT INTO {FTS_TABLE}({FTS_TABLE}) VALUES('rebuild')")
        return True
    except Exception:  # noqa: BLE001 - 缺 FTS5 / 老版本 trigram 都退化为不可用
        return False


def is_ready(db: Database) -> bool:
    """表在、且片段数与 chunks 表一致，才算可用。"""
    if not _table_exists(db):
        return False
    try:
        a = db.query_one(f"SELECT COUNT(*) AS n FROM {FTS_TABLE}")["n"]
        b = db.query_one("SELECT COUNT(*) AS n FROM chunks")["n"]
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
def query_terms(text: str) -> list[str]:
    """把问题拆成能喂给 trigram 的词条。

    中文按 **4 字滑窗**切（比 3 字更有区分度），英文/数字按整词。
    少于 3 字的部分直接丢掉——trigram 匹配不到，留着只会让人误以为"查过了"。
    """
    terms: list[str] = []
    seen: set[str] = set()

    for run in _CJK.findall(text or ""):
        if len(run) < MIN_TERM_CHARS:
            continue
        if len(run) < 4:
            grams = [run]
        else:
            grams = [run[i : i + 4] for i in range(len(run) - 3)]
        for g in grams:
            if g not in seen:
                seen.add(g)
                terms.append(g)

    for word in _WORD.findall(text or ""):
        low = word.lower()
        if low not in seen:
            seen.add(low)
            terms.append(low)

    return terms[:MAX_TERMS]


def match_expr(terms: list[str]) -> str:
    """拼 FTS5 的 MATCH 表达式：各词条 OR 起来，交给 bm25 排序。

    用 OR 而不是 AND：句子级 AND 要求全部分词都出现，中文长问题几乎必然落空，
    词法检索就等于没开。
    """
    quoted = []
    for t in terms:
        safe = t.replace('"', '""')
        quoted.append(f'"{safe}"')
    return " OR ".join(quoted)


# 兼容旧调用名（模块内部曾用私有名）
_match_expr = match_expr


def search(
    db: Database,
    query: str,
    *,
    course_ids: list[int] | None = None,
    top_k: int = 10,
    document_ids: list[int] | None = None,
    strict: bool = False,
) -> list[LexicalHit]:
    """BM25排序；默认容错返回空。document_ids先于LIMIT过滤，strict传播SQL错误。"""
    terms = query_terms(query)
    if not terms or not is_ready(db):
        return []

    params: list[object] = [_match_expr(terms)]
    where = f"{FTS_TABLE} MATCH ?"
    if document_ids is not None:
        if not document_ids:
            return []
        if any(type(i) is not int or i <= 0 for i in document_ids):
            raise ValueError('positive_document_ids_required')
        where += ' AND c.document_id IN (' + ','.join('?' for _ in document_ids) + ')'
        params.extend(document_ids)
    if course_ids:
        marks = ",".join("?" for _ in course_ids)
        where += f" AND c.course_id IN ({marks})"
        params.extend(int(c) for c in course_ids)
    params.append(max(1, int(top_k)))

    sql = (
        f"SELECT c.chunk_uid AS chunk_uid, c.course_id AS course_id, "
        f"bm25({FTS_TABLE}) AS b "
        f"FROM {FTS_TABLE} f JOIN chunks c ON c.id = f.rowid "
        f"WHERE {where} ORDER BY b ASC LIMIT ?"
    )
    try:
        rows = db.query(sql, tuple(params))
    except Exception:  # noqa: BLE001 - 词法是增强项，坏了不能拖垮检索
        if strict:
            raise
        return []

    hits: list[LexicalHit] = []
    for row in rows:
        # bm25 越负越相关，取反后与"越大越相关"的直觉一致
        hits.append(
            LexicalHit(
                chunk_uid=str(row["chunk_uid"]),
                course_id=int(row["course_id"]),
                rank_score=round(-float(row["b"]), 4),
            )
        )
    return hits


# ---------------------------------------------------------------- 开关
SETTING_KEY = "rag_hybrid_enabled"


def enabled(db: Database) -> bool:
    """混合检索是否打开。默认关闭（纯向量），显式设过才生效。"""
    try:
        from luojia.config import RAG_HYBRID_ENABLED

        default = "1" if RAG_HYBRID_ENABLED else "0"
        return db.get_setting(SETTING_KEY, default) == "1"
    except Exception:  # noqa: BLE001
        return False


def set_enabled(db: Database, value: bool) -> None:
    db.set_setting(SETTING_KEY, "1" if value else "0")
