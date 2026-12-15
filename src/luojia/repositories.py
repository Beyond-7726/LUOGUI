"""课程（知识库）与文档的数据访问对象。

Stage 1 只实现元数据的增删改查骨架，Stage 3 在此基础上接入解析与向量化。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from luojia.db import Database, get_db

COURSE_ICONS = ["📘", "📗", "📙", "📕", "📓", "📔", "🧠", "💡", "🔬", "🧮", "💻", "📐"]
COURSE_COLORS = ["#10B981", "#38BDF8", "#A78BFA", "#F59E0B", "#F472B6", "#34D399", "#60A5FA"]

# 文档处理状态 → 界面标签（颜色由 lj-badge 的 kind 决定）
DOCUMENT_STATUS_LABELS = {
    "pending": "待处理",
    "parsing": "解析中",
    "embedding": "向量化中",
    "indexed": "已索引",
    "failed": "处理失败",
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass(slots=True)
class Course:
    id: int
    name: str
    description: str
    color: str
    icon: str
    created_at: str
    updated_at: str
    document_count: int = 0
    chunk_count: int = 0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Course":
        keys = row.keys()
        return cls(
            id=row["id"],
            name=row["name"],
            description=row["description"],
            color=row["color"],
            icon=row["icon"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            document_count=row["document_count"] if "document_count" in keys else 0,
            chunk_count=row["chunk_count"] if "chunk_count" in keys else 0,
        )


@dataclass(slots=True)
class Document:
    id: int
    course_id: int
    filename: str
    stored_path: str
    file_type: str
    file_size: int
    file_hash: str
    page_count: int
    chunk_count: int
    char_count: int
    status: str
    error_message: str
    created_at: str
    course_name: str = ""
    indexed_at: str | None = None
    embedding_model: str = ""
    # Phase 4.2.3：质量诊断摘要（完整报告存 quality_json，按需解析）
    quality_score: int = 100
    quality_level: str = "good"
    quality_json: str = "{}"

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Document":
        keys = row.keys()
        return cls(
            id=row["id"],
            course_id=row["course_id"],
            filename=row["filename"],
            stored_path=row["stored_path"],
            file_type=row["file_type"],
            file_size=row["file_size"],
            file_hash=row["file_hash"],
            page_count=row["page_count"],
            chunk_count=row["chunk_count"],
            char_count=row["char_count"],
            status=row["status"],
            error_message=row["error_message"],
            created_at=row["created_at"],
            course_name=row["course_name"] if "course_name" in keys else "",
            indexed_at=row["indexed_at"] if "indexed_at" in keys else None,
            embedding_model=row["embedding_model"] if "embedding_model" in keys else "",
            quality_score=row["quality_score"] if "quality_score" in keys else 100,
            quality_level=row["quality_level"] if "quality_level" in keys else "good",
            quality_json=row["quality_json"] if "quality_json" in keys else "{}",
        )

    def quality(self):
        """解析出完整的质量报告；没有诊断记录时返回 None。

        延迟到这里解析，是因为列表页只需要 score/level，看详情时才要明细——
        每次都把几十 KB 的 JSON 反序列化没有意义。
        """
        import json

        if not self.quality_json or self.quality_json == "{}":
            return None
        from luojia.quality import DocumentQuality

        try:
            return DocumentQuality.from_dict(json.loads(self.quality_json))
        except (ValueError, TypeError):
            return None

    @property
    def status_label(self) -> str:
        return DOCUMENT_STATUS_LABELS.get(self.status, self.status)

    @property
    def quality_label(self) -> str:
        return {"good": "可用", "fair": "有瑕疵", "poor": "质量较差"}.get(
            self.quality_level, "可用"
        )

    @property
    def quality_checked(self) -> bool:
        """这份资料是否真的跑过质量体检。

        为什么要单独判一次
        ------------------
        质量诊断是 Phase 4.2.3 才加的。之前入库的资料，``quality_json``
        是默认的空 ``{}``，而三列的默认值又是 100 / good——如果直接把默认值
        显示出来，用户会看到"19 份资料全部 100 分可用"，**误以为系统已经
        检查过了**。实际情况是从来没检查过。

        界面必须能区分「检查了，没问题」和「还没检查」。
        """
        return bool(self.quality_json) and self.quality_json.strip() not in (
            "", "{}", "null"
        )

    @property
    def is_searchable(self) -> bool:
        return self.status == "indexed" and self.chunk_count > 0


@dataclass(slots=True)
class Chunk:
    id: int
    chunk_uid: str
    document_id: int
    course_id: int
    chunk_index: int
    page_no: int | None
    section: str
    locator: str
    content: str
    char_count: int
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Chunk":
        keys = row.keys()
        return cls(
            id=row["id"],
            chunk_uid=row["chunk_uid"],
            document_id=row["document_id"],
            course_id=row["course_id"],
            chunk_index=row["chunk_index"],
            page_no=row["page_no"],
            section=row["section"],
            locator=row["locator"] if "locator" in keys else "",
            content=row["content"],
            char_count=row["char_count"],
            created_at=row["created_at"],
        )


class CourseRepository:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    # ------------------------------------------------------------ 查询
    def list_all(self) -> list[Course]:
        rows = self.db.query(
            """
            SELECT c.*,
                   (SELECT COUNT(*) FROM documents d WHERE d.course_id = c.id) AS document_count,
                   (SELECT COUNT(*) FROM chunks ch WHERE ch.course_id = c.id)   AS chunk_count
            FROM courses c
            ORDER BY c.created_at ASC
            """
        )
        return [Course.from_row(r) for r in rows]

    def get(self, course_id: int) -> Course | None:
        row = self.db.query_one("SELECT * FROM courses WHERE id = ?", (course_id,))
        return Course.from_row(row) if row else None

    def get_by_name(self, name: str) -> Course | None:
        row = self.db.query_one("SELECT * FROM courses WHERE name = ?", (name.strip(),))
        return Course.from_row(row) if row else None

    def name_exists(self, name: str, exclude_id: int | None = None) -> bool:
        sql = "SELECT COUNT(*) FROM courses WHERE name = ?"
        params: list[Any] = [name.strip()]
        if exclude_id is not None:
            sql += " AND id != ?"
            params.append(exclude_id)
        return int(self.db.scalar(sql, params)) > 0

    # ------------------------------------------------------------ 写入
    def create(
        self,
        name: str,
        description: str = "",
        icon: str = "📘",
        color: str = "#10B981",
    ) -> int:
        name = name.strip()
        if not name:
            raise ValueError("课程名称不能为空")
        if self.name_exists(name):
            raise ValueError(f"课程「{name}」已存在")
        now = _now()
        cur = self.db.execute(
            """INSERT INTO courses(name, description, color, icon, created_at, updated_at)
               VALUES (?,?,?,?,?,?)""",
            (name, description.strip(), color, icon, now, now),
        )
        return int(cur.lastrowid or 0)

    def update(
        self,
        course_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
        color: str | None = None,
    ) -> None:
        course = self.get(course_id)
        if course is None:
            raise ValueError("课程不存在")
        new_name = (name or course.name).strip()
        if self.name_exists(new_name, exclude_id=course_id):
            raise ValueError(f"课程「{new_name}」已存在")
        self.db.execute(
            """UPDATE courses
               SET name = ?, description = ?, icon = ?, color = ?, updated_at = ?
               WHERE id = ?""",
            (
                new_name,
                (description if description is not None else course.description).strip(),
                icon or course.icon,
                color or course.color,
                _now(),
                course_id,
            ),
        )

    def delete(self, course_id: int) -> None:
        from luojia.document_lifecycle import assert_course_deletable

        assert_course_deletable(self.db, course_id)
        self.db.execute("DELETE FROM courses WHERE id = ?", (course_id,))

    # ------------------------------------------------------------ 统计
    def document_counts(self) -> dict[int, int]:
        rows = self.db.query(
            "SELECT course_id, COUNT(*) AS n FROM documents GROUP BY course_id"
        )
        return {int(r["course_id"]): int(r["n"]) for r in rows}

    def recent_documents(self, limit: int = 5) -> list[Document]:
        rows = self.db.query(
            """SELECT d.*, c.name AS course_name
               FROM documents d JOIN courses c ON c.id = d.course_id
               ORDER BY d.created_at DESC LIMIT ?""",
            (limit,),
        )
        return [Document.from_row(r) for r in rows]


class DocumentRepository:
    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    def list_by_course(self, course_id: int) -> list[Document]:
        rows = self.db.query(
            """SELECT d.*, c.name AS course_name
               FROM documents d JOIN courses c ON c.id = d.course_id
               WHERE d.course_id = ? ORDER BY d.created_at DESC""",
            (course_id,),
        )
        return [Document.from_row(r) for r in rows]

    def list_all(self, limit: int = 200) -> list[Document]:
        rows = self.db.query(
            """SELECT d.*, c.name AS course_name
               FROM documents d JOIN courses c ON c.id = d.course_id
               ORDER BY d.created_at DESC LIMIT ?""",
            (limit,),
        )
        return [Document.from_row(r) for r in rows]

    def list_by_courses(self, course_ids: Sequence[int], limit: int = 500) -> list[Document]:
        """一次查出多门课程的资料。

        为什么要这个方法而不是循环 ``list_by_course``：Agent 的授权范围可能是
        十几门课，逐课查询会把一次工具调用变成十几次往返，而且 ``LIMIT``
        会在错误的地方生效（每课各 200 条，合并后远超预期）。
        空 ``course_ids`` 直接返回空表——**不能**退化成「查全部」，
        那正是 4.2.1 修掉的静默扩大范围。
        """
        ids = [int(c) for c in course_ids]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        rows = self.db.query(
            f"""SELECT d.*, c.name AS course_name
                FROM documents d JOIN courses c ON c.id = d.course_id
                WHERE d.course_id IN ({placeholders})
                ORDER BY d.created_at DESC LIMIT ?""",
            (*ids, int(limit)),
        )
        return [Document.from_row(r) for r in rows]

    def get(self, document_id: int) -> Document | None:
        row = self.db.query_one(
            """SELECT d.*, c.name AS course_name
               FROM documents d JOIN courses c ON c.id = d.course_id
               WHERE d.id = ?""",
            (document_id,),
        )
        return Document.from_row(row) if row else None

    def find_by_hash(self, course_id: int, file_hash: str) -> Document | None:
        row = self.db.query_one(
            "SELECT * FROM documents WHERE course_id = ? AND file_hash = ?",
            (course_id, file_hash),
        )
        return Document.from_row(row) if row else None

    def create_pending(
        self,
        *,
        course_id: int,
        filename: str,
        stored_path: str,
        file_type: str,
        file_size: int,
        file_hash: str,
    ) -> int:
        cur = self.db.execute(
            """INSERT INTO documents
               (course_id, filename, stored_path, file_type, file_size, file_hash,
                status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                course_id,
                filename,
                str(stored_path),
                file_type,
                file_size,
                file_hash,
                "pending",
                _now(),
            ),
        )
        return int(cur.lastrowid or 0)

    def mark_indexed(
        self,
        document_id: int,
        *,
        page_count: int,
        chunk_count: int,
        char_count: int,
        embedding_model: str = "",
        quality_json: str = "",
        quality_score: int = 100,
        quality_level: str = "good",
    ) -> None:
        self.db.execute(
            """UPDATE documents
               SET status='indexed', page_count=?, chunk_count=?, char_count=?,
                   error_message='', indexed_at=?, embedding_model=?,
                   quality_score=?, quality_level=?, quality_json=?
               WHERE id = ?""",
            (
                page_count,
                chunk_count,
                char_count,
                _now(),
                embedding_model,
                int(quality_score),
                quality_level,
                quality_json or "{}",
                document_id,
            ),
        )

    def mark_status(self, document_id: int, status: str) -> None:
        """更新中间态（parsing / embedding），便于界面展示实时进度。"""
        self.db.execute(
            "UPDATE documents SET status = ? WHERE id = ?", (status, document_id)
        )

    def mark_failed(self, document_id: int, message: str) -> None:
        self.db.execute(
            """UPDATE documents
               SET status='failed', error_message=?, chunk_count=0, char_count=0
               WHERE id = ?""",
            (message[:800], document_id),
        )

    def quality_overview(self, course_id: int | None = None) -> dict[str, int]:
        """按质量档统计文档数，给知识库页面顶部提示用。

        ``unchecked`` 单独计数：``quality_json`` 为空说明这份资料从没跑过
        体检（4.2.3 之前入库），不能被算进 good——那会让"没检查"看起来
        像"检查了没问题"。
        """
        where = "status='indexed'"
        params: tuple = ()
        if course_id is not None:
            where += " AND course_id=?"
            params = (course_id,)
        rows = self.db.query(
            "SELECT quality_level AS lv, COUNT(*) AS n, "
            "SUM(CASE WHEN quality_json IS NULL OR quality_json IN ('', '{}', 'null') "
            "THEN 1 ELSE 0 END) AS unchecked "
            f"FROM documents WHERE {where} GROUP BY quality_level",
            params,
        )
        out = {"good": 0, "fair": 0, "poor": 0, "unchecked": 0}
        for r in rows:
            level = str(r["lv"])
            n = int(r["n"])
            unchecked = int(r["unchecked"] or 0)
            # 有体检记录的按原档计；全为空的那部分归到 unchecked
            if level in out:
                out[level] += n - unchecked if level == "good" else n
            out["unchecked"] += unchecked
        return out

    def delete(self, document_id: int) -> None:
        from luojia.document_lifecycle import assert_document_deletable

        assert_document_deletable(self.db, document_id)
        self.db.execute("DELETE FROM documents WHERE id = ?", (document_id,))

    def list_incomplete(self) -> list[Document]:
        """Only started processing can be interrupted; pending also means saved-only."""
        rows = self.db.query(
            """SELECT d.*, c.name AS course_name
               FROM documents d JOIN courses c ON c.id = d.course_id
               WHERE d.status IN ('parsing','embedding')
               ORDER BY d.created_at ASC"""
        )
        return [Document.from_row(r) for r in rows]

    def total_counts(self) -> tuple[int, int]:
        docs = int(self.db.scalar("SELECT COUNT(*) FROM documents"))
        size = int(self.db.scalar("SELECT COALESCE(SUM(file_size),0) FROM documents"))
        return docs, size

    def status_counts(self, course_id: int | None = None) -> dict[str, int]:
        if course_id is None:
            rows = self.db.query(
                "SELECT status, COUNT(*) AS n FROM documents GROUP BY status"
            )
        else:
            rows = self.db.query(
                "SELECT status, COUNT(*) AS n FROM documents WHERE course_id = ? GROUP BY status",
                (course_id,),
            )
        return {str(r["status"]): int(r["n"]) for r in rows}


class ChunkRepository:
    """片段元数据。向量本体在 Chroma，通过 chunk_uid 关联。"""

    def __init__(self, db: Database | None = None) -> None:
        self.db = db or get_db()

    def list_by_document(self, document_id: int) -> list[Chunk]:
        rows = self.db.query(
            "SELECT * FROM chunks WHERE document_id = ? ORDER BY chunk_index ASC",
            (document_id,),
        )
        return [Chunk.from_row(r) for r in rows]

    def list_by_course(self, course_id: int, limit: int = 200) -> list[Chunk]:
        rows = self.db.query(
            "SELECT * FROM chunks WHERE course_id = ? ORDER BY document_id, chunk_index LIMIT ?",
            (course_id, limit),
        )
        return [Chunk.from_row(r) for r in rows]

    def count_by_document(self, document_id: int) -> int:
        return int(
            self.db.scalar(
                "SELECT COUNT(*) FROM chunks WHERE document_id = ?", (document_id,)
            )
        )

    def count_by_course(self, course_id: int) -> int:
        return int(
            self.db.scalar("SELECT COUNT(*) FROM chunks WHERE course_id = ?", (course_id,))
        )

    def replace_for_document(self, document_id: int, chunks: list[tuple]) -> int:
        """整篇替换：先删旧片段再写新片段（重新索引时保证不重复）。

        ``chunks`` 每项为
        ``(chunk_uid, course_id, chunk_index, page_no, section, locator, content)``。
        """
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
            now = _now()
            conn.executemany(
                """INSERT INTO chunks
                   (chunk_uid, document_id, course_id, chunk_index, page_no,
                    section, locator, content, char_count, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        uid,
                        document_id,
                        course_id,
                        index,
                        page_no,
                        section,
                        locator,
                        content,
                        len(content),
                        now,
                    )
                    for uid, course_id, index, page_no, section, locator, content in chunks
                ],
            )
        return len(chunks)

    def delete_by_document(self, document_id: int) -> int:
        before = self.count_by_document(document_id)
        self.db.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
        return before
