"""Fail-closed dependency preflight; archive is a prototype, not legacy RAG soft-delete."""

from dataclasses import dataclass
from datetime import datetime, timezone


class LifecycleError(ValueError):
    pass


def _has_table(db, name):
    return db.query_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)) is not None


@dataclass(frozen=True, slots=True)
class DeletePreflight:
    document_id: int
    dependencies: tuple[tuple[str, int], ...]

    @property
    def can_permanently_delete(self):
        return not any(count for _, count in self.dependencies)


def document_delete_preflight(db, document_id):
    dependencies = []
    for table in ("index_builds", "source_blocks", "active_index_versions", "index_publications", "document_lifecycle"):
        if _has_table(db, table):
            count = db.scalar(f"SELECT COUNT(*) FROM {table} WHERE document_id=?", (document_id,))
            dependencies.append((table, int(count)))
    if _has_table(db,'research_note_catalog'):
        count=db.scalar("""SELECT COUNT(*) FROM research_note_versions n JOIN research_note_catalog c ON c.note_id=n.note_id
            WHERE n.revision=(SELECT MAX(x.revision) FROM research_note_versions x WHERE x.note_id=n.note_id)
            AND COALESCE(json_extract(n.payload_json,'$.deleted'),0)=0
            AND EXISTS(SELECT 1 FROM json_each(n.payload_json,'$.snapshot.citations') j WHERE json_extract(j.value,'$.document_id')=?)""",(document_id,))
        dependencies.append(('knowledge_notes',int(count)))
    return DeletePreflight(document_id, tuple(dependencies))


def assert_document_deletable(db, document_id):
    check = document_delete_preflight(db, document_id)
    if any(name=='knowledge_notes' and count for name,count in check.dependencies):
        raise LifecycleError('这份资料仍被知识笔记引用。请先在笔记中查看来源并处理关联；尚未删除任何文件或向量。')
    if not check.can_permanently_delete:
        raise LifecycleError(f"文档 {document_id} 存在来源/构建/活动版本或归档记录，禁止直接永久删除；请先审查生命周期依赖。")
    return check


def assert_course_deletable(db, course_id):
    if _has_table(db,'research_note_catalog') and db.scalar('SELECT COUNT(*) FROM research_note_catalog WHERE course_id=?',(course_id,)):
        raise LifecycleError('知识库中还有独立笔记，请先把笔记移到其他知识库或选择不归入知识库；尚未删除任何文件或向量。')
    for row in db.query("SELECT id FROM documents WHERE course_id=?", (course_id,)):
        assert_document_deletable(db, row["id"])


def archive_document(db, document_id, *, reason):
    if not isinstance(reason, str) or not reason.strip():
        raise LifecycleError("archive reason is required")
    if db.conn.in_transaction:
        raise LifecycleError("archive requires its own transaction")
    with db.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO document_lifecycle(document_id,archived_at,reason) VALUES(?,?,?)",
                     (document_id, datetime.now(timezone.utc).isoformat(), reason))
