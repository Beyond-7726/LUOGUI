"""L4 KM（资料管理）领域 facade。

## 边界：这里不做授权

``course_ids`` 是**已经算好的授权范围**（会话范围 ∩ 模型请求，见
``agent/scope.py``）。本层只做一件事：拒绝任何不在这个集合里的资料。

为什么不把授权也搬进来：授权需要知道「用户本轮勾了哪些课」「会话有没有
失效」，那是 L2 交互层的知识。搬进来会让领域层依赖会话，反过来又让
会话无法在无界面环境（任务 worker、测试）里使用。

## 为什么所有方法都再查一遍归属

看起来像重复校验（工具层已经做过交集），但两层的判据不同：

* 工具层判的是「课程在不在授权范围」；
* 本层判的是「这份资料属于哪门课」。

模型可以给一个合法课程 ID 加一个属于别的课程的文档 ID。只查课程 ID
是查不出来的——这类越权在删除上就是事故。所以每个写方法都先
:meth:`_documents` 把 ID 逐个取回，归属不对就整批拒绝、一句 SQL 都不执行。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from luojia.domains.km import ocr
from luojia.domains.km.page_quality import (
    page_reports,
    read_failed_pages,
    read_ocr_summary,
    summarize,
)
from luojia.organization import OrganizationError, OrganizationRepository
from luojia.repositories import ChunkRepository, Document, DocumentRepository
from luojia.space_folders import SpaceFolders


class KMError(RuntimeError):
    """面向用户的业务错误。消息可直接展示，不含路径、SQL、堆栈。"""


#: 单次批量操作上限。与 ``organization._ids`` 的 500 保持不同口径：
#: Agent 触发的批量操作不该一口气动几百份资料，用户没法核对。
MAX_BATCH = 50

#: 删除更保守：不可逆，用户需要逐份看清楚。
MAX_DELETE_BATCH = 20


def _clean_ids(values: Iterable[Any]) -> list[int]:
    ids: list[int] = []
    for value in values:
        if type(value) is not int or value <= 0:
            raise KMError("资料 ID 必须是正整数。")
        ids.append(value)
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise KMError("请至少选择一份资料。")
    if len(ids) > MAX_BATCH:
        raise KMError(f"单次最多处理 {MAX_BATCH} 份资料，当前给了 {len(ids)} 份。")
    return ids


def _name_key(value: Any) -> str:
    """与 ``organization._name`` 同一归一化口径（NFC + casefold）。

    不直接 import 那个私有函数：它的职责是「校验并返回 (原名, key)」，
    这里只需要 key；复用会把「名字合法性校验」的异常类型也一并拖进来。
    """
    if not isinstance(value, str):
        raise KMError("名称必须是文本。")
    text = unicodedata.normalize("NFC", value.strip())
    if not text:
        raise KMError("名称不能为空。")
    return text.casefold()


@dataclass(frozen=True, slots=True)
class DocumentBrief:
    """给工具/界面看的资料摘要。刻意不含 ``stored_path``。"""

    id: int
    filename: str
    course_id: int
    course_name: str
    status: str
    status_label: str
    file_type: str
    file_size: int
    page_count: int
    chunk_count: int
    char_count: int
    quality_score: int
    quality_level: str
    quality_checked: bool
    error_message: str
    indexed_at: str | None

    @classmethod
    def of(cls, document: Document) -> "DocumentBrief":
        return cls(
            id=document.id,
            filename=document.filename,
            course_id=document.course_id,
            course_name=document.course_name,
            status=document.status,
            status_label=document.status_label,
            file_type=document.file_type,
            file_size=document.file_size,
            page_count=document.page_count,
            chunk_count=document.chunk_count,
            char_count=document.char_count,
            quality_score=document.quality_score,
            quality_level=document.quality_level,
            quality_checked=document.quality_checked,
            error_message=document.error_message,
            indexed_at=document.indexed_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "document_id": self.id,
            "filename": self.filename,
            "course_id": self.course_id,
            "course_name": self.course_name,
            "status": self.status,
            "status_label": self.status_label,
            "file_type": self.file_type,
            "file_size": self.file_size,
            "page_count": self.page_count,
            "chunk_count": self.chunk_count,
            "char_count": self.char_count,
            "quality_score": self.quality_score,
            "quality_label": self.quality_level,
            "quality_checked": self.quality_checked,
            "error_message": self.error_message,
            "indexed_at": self.indexed_at,
        }


class KMService:
    """资料管理的唯一业务入口。每个方法都自带归属校验。"""

    def __init__(self, db) -> None:
        self.db = db

    # ------------------------------------------------------------ 内部
    def _documents(self, document_ids: Iterable[Any], course_ids: Sequence[int]) -> list[Document]:
        """取回资料并逐个核对归属；任何一个不合法就整批拒绝。"""
        ids = _clean_ids(document_ids)
        allowed = {int(c) for c in course_ids}
        repo = DocumentRepository(self.db)
        found: list[Document] = []
        missing: list[int] = []
        outside: list[int] = []
        for document_id in ids:
            document = repo.get(document_id)
            if document is None:
                missing.append(document_id)
            elif document.course_id not in allowed:
                outside.append(document_id)
            else:
                found.append(document)
        if missing or outside:
            parts = []
            if missing:
                parts.append("不存在的资料：" + "、".join(map(str, missing)))
            if outside:
                parts.append("不在本次授权范围内的资料：" + "、".join(map(str, outside)))
            raise KMError("；".join(parts) + "。本次未做任何改动。")
        return found

    def _tag_id(self, name: Any) -> int:
        key = _name_key(name)
        row = self.db.query_one("SELECT id FROM pkm_tags WHERE name_key=?", (key,))
        if row is None:
            raise KMError(f"没有名为「{name}」的标签；移除前请先用界面确认标签名。")
        return int(row["id"])

    def _tag_id_or_create(self, name: Any) -> tuple[int, bool]:
        key = _name_key(name)
        row = self.db.query_one("SELECT id FROM pkm_tags WHERE name_key=?", (key,))
        if row is not None:
            return int(row["id"]), False
        return int(OrganizationRepository(self.db).create_tag(name)), True

    def _folder_id(self, course_id: int, folder: Any) -> int:
        if not SpaceFolders(self.db).available():
            raise KMError("空间的文件夹结构尚未启用，无法移动资料；请让用户在界面启用后再试。")
        key = _name_key(folder)
        matches = [
            f
            for f in OrganizationRepository(self.db).folders()
            if f.get("name_key") == key and f.get("course_id") == course_id
        ]
        if not matches:
            raise KMError(
                f"这门空间里没有名为「{folder}」的文件夹。请不要自行创建文件夹，"
                "先让用户在资料库里确认文件夹名称。"
            )
        if len(matches) > 1:
            paths = "、".join(str(f["name"]) for f in matches)
            raise KMError(f"有 {len(matches)} 个同名文件夹（{paths}），无法确定目标；请让用户在界面选择。")
        return int(matches[0]["id"])

    # ------------------------------------------------------------ 读
    def list_documents(
        self,
        *,
        course_ids: Sequence[int],
        course_id: int | None = None,
        keyword: str = "",
        status: str = "all",
        limit: int = 20,
    ) -> dict[str, Any]:
        allowed = [int(c) for c in course_ids]
        if course_id is not None:
            if int(course_id) not in allowed:
                raise KMError(f"课程 {course_id} 不在本次检索授权范围内。")
            allowed = [int(course_id)]

        # 先多取一点再做内存筛选，避免「先 LIMIT 20 再筛状态」导致
        # 「筛完只剩 2 条」这种假空结果。
        docs = DocumentRepository(self.db).list_by_courses(allowed, limit=max(int(limit) * 5, 100))
        if keyword:
            needle = str(keyword).casefold()
            docs = [d for d in docs if needle in d.filename.casefold()]
        if status and status != "all":
            docs = [d for d in docs if d.status == status]
        docs = docs[: int(limit)]
        return {
            "total": len(docs),
            "documents": [DocumentBrief.of(d).to_dict() for d in docs],
            "note": "只返回登记信息；要看正文请用 search_knowledge。",
        }

    def describe_documents(self, *, course_ids: Sequence[int], document_ids: Iterable[Any]) -> dict[str, Any]:
        """按 ID 取资料摘要（校验归属）。

        界面在「确认删除」卡片上要用它把 ID 换成文件名：只给用户看一串
        数字，他没法判断自己确认的是哪几份。
        """
        documents = self._documents(document_ids, course_ids)
        return {"documents": [DocumentBrief.of(d).to_dict() for d in documents]}

    def document_quality(self, *, course_ids: Sequence[int], document_id: int) -> dict[str, Any]:
        """整份质量 + 逐页结论。

        逐页部分**实时**从 ``chunks`` 派生，不用索引时写的快照：快照会随
        重新切分/重新索引而过期，而用户问「这页为什么搜不到」时要的是现状。
        """
        document = self._documents([document_id], course_ids)[0]
        chunks = ChunkRepository(self.db).list_by_document(document.id)
        engine = ocr.availability()
        stored_ocr = read_ocr_summary(document)
        pages = page_reports(
            chunks,
            page_count=document.page_count,
            failed_pages=read_failed_pages(document),
            ocr_available=engine.available,
            ocr=stored_ocr,
        )
        quality = document.quality()

        payload: dict[str, Any] = {
            "document": DocumentBrief.of(document).to_dict(),
            "quality_checked": document.quality_checked,
            "quality": (
                {
                    "score": quality.score,
                    "level": quality.level,
                    "level_label": quality.level_label,
                    "total_chunks": quality.total_chunks,
                    "bad_chunks": quality.bad_chunks,
                    "issues": list(quality.issues),
                    "notes": list(quality.notes),
                    "advice": list(quality.advice()),
                }
                if quality is not None
                else None
            ),
            "pages": [p.to_dict() for p in pages],
            "page_summary": summarize(pages),
            "ocr": engine.to_dict(),
            # 本机能力与「这份资料实际识别过什么」是两件事，必须分开报。
            "ocr_run": stored_ocr,
        }
        if stored_ocr and stored_ocr.get("failed_pages"):
            payload["note"] = (
                f"{len(stored_ocr['failed_pages'])} 页做了图片识别但没有得到可用文字，"
                "这些页的内容当前搜不到。"
            )
        elif not document.quality_checked:
            payload["note"] = "这份资料还没有跑过质量体检，不显示默认分数以免误以为已检查。"
        elif not pages and document.status == "indexed":
            payload["note"] = "这份资料没有页码信息（如 DOCX/Markdown），只能给出整份结论。"
        return payload

    # ------------------------------------------------------------ 写
    def start_ingest(self, *, course_ids: Sequence[int], document_ids: Iterable[Any]) -> dict[str, Any]:
        """把资料提交给后台索引。

        按所属课程分组提交：任务标题要写清是哪门课，用户才认得出。
        ``ingest_dispatch`` 自带幂等键（``ingest-<doc_id>``），重复提交返回原任务。
        """
        documents = self._documents(document_ids, course_ids)
        from luojia import ingest_dispatch

        groups: dict[int, list[int]] = {}
        names: dict[int, str] = {}
        for document in documents:
            groups.setdefault(document.course_id, []).append(document.id)
            names[document.course_id] = document.course_name

        submitted: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for course_id, ids in groups.items():
            outcome = ingest_dispatch.submit_ingest(
                ids, course_id=course_id, course_name=names.get(course_id, "")
            )
            submitted.extend({"document_id": d, "task_id": t} for d, t in outcome.submitted)
            failed.extend({"document_id": d, "reason": r} for d, r in outcome.failed)

        return {
            "submitted": submitted,
            "failed": failed,
            "note": (
                "已交给后台索引，用户可以在「任务中心」看进度，不必留在当前页面。"
                if submitted and not failed
                else "部分资料未能提交后台，请改用同步索引或检查任务系统状态。"
                if failed
                else "没有提交任何任务。"
            ),
        }

    def move_documents(
        self, *, course_ids: Sequence[int], document_ids: Iterable[Any], folder: str
    ) -> dict[str, Any]:
        documents = self._documents(document_ids, course_ids)
        by_course: dict[int, list[int]] = {}
        for document in documents:
            by_course.setdefault(document.course_id, []).append(document.id)

        moved: list[int] = []
        operations: list[str] = []
        unchanged: list[int] = []
        for course_id, ids in by_course.items():
            folder_id = self._folder_id(course_id, folder)
            try:
                operation = SpaceFolders(self.db).move_documents(course_id, ids, folder_id)
            except OrganizationError as exc:
                # 仓库层的错误消息本来就是给人看的（"所选资料不全属于当前空间"），
                # 换类型是为了让 handler 只认一种异常，不必知道组织模块的存在。
                raise KMError(str(exc)) from exc
            # ``None`` 表示快照前后相同——资料本来就在这个文件夹里。
            # 这种「没有发生变更」必须说出来，否则用户会以为移动失败。
            if operation:
                operations.append(str(operation))
            else:
                unchanged.extend(ids)
            moved.extend(ids)

        if operations:
            note = (
                f"已把 {len(moved)} 份资料移到「{folder}」；"
                "可在「资料库管理 → 操作记录与撤销（本空间）」里撤回。"
            )
        elif moved:
            note = f"这些资料本来就在「{folder}」里，本次没有产生变更。"
        else:
            note = "没有可移动的资料。"
        return {
            "moved": moved,
            "folder": folder,
            "operations": operations,
            "unchanged": unchanged,
            "note": note,
        }

    def tag_documents(
        self,
        *,
        course_ids: Sequence[int],
        document_ids: Iterable[Any],
        add_tags: Iterable[Any] = (),
        remove_tags: Iterable[Any] = (),
    ) -> dict[str, Any]:
        documents = self._documents(document_ids, course_ids)
        names_add = [str(t).strip() for t in add_tags if str(t).strip()]
        names_remove = [str(t).strip() for t in remove_tags if str(t).strip()]
        if not names_add and not names_remove:
            raise KMError("请给出要添加或移除的标签。")
        overlap = {_name_key(n) for n in names_add} & {_name_key(n) for n in names_remove}
        if overlap:
            raise KMError("同一个标签不能同时添加和移除：" + "、".join(sorted(overlap)))

        add_ids: list[int] = []
        created: list[str] = []
        for name in names_add:
            try:
                tag_id, is_new = self._tag_id_or_create(name)
            except OrganizationError as exc:
                raise KMError(str(exc)) from exc
            add_ids.append(tag_id)
            if is_new:
                created.append(name)
        remove_ids = [self._tag_id(name) for name in names_remove]

        try:
            OrganizationRepository(self.db).edit_documents(
                [d.id for d in documents], add_tags=add_ids, remove_tags=remove_ids
            )
        except OrganizationError as exc:
            raise KMError(str(exc)) from exc
        return {
            "updated": [d.id for d in documents],
            "added": names_add,
            "removed": names_remove,
            "created_tags": created,
            "note": "标签修改可在「资料库管理 → 操作记录与撤销（本空间）」里撤回。",
        }

    def delete_documents(self, *, course_ids: Sequence[int], document_ids: Iterable[Any]) -> dict[str, Any]:
        """永久删除资料（含向量与原始文件）。

        先对**整批**做依赖预检：任何一份不能删就整批不动。理由很实在——
        逐份删除会让用户在「删了 7 份、卡在第 8 份」之后再也没法重试同一批，
        因为他不知道哪几份已经没了。
        """
        documents = self._documents(document_ids, course_ids)
        if len(documents) > MAX_DELETE_BATCH:
            raise KMError(f"单次最多删除 {MAX_DELETE_BATCH} 份资料，当前给了 {len(documents)} 份。")

        from luojia.document_lifecycle import LifecycleError, assert_document_deletable

        blocked: list[dict[str, Any]] = []
        for document in documents:
            try:
                assert_document_deletable(self.db, document.id)
            except LifecycleError as exc:
                blocked.append(
                    {"document_id": document.id, "filename": document.filename, "reason": str(exc)}
                )
        if blocked:
            return {
                "deleted": [],
                "blocked": blocked,
                "note": "有资料不能删除，整批未执行——不会出现只删掉一半的情况。",
            }

        from luojia.indexing import IndexingPipeline

        pipeline = IndexingPipeline(self.db)
        deleted: list[dict[str, Any]] = []
        for document in documents:
            pipeline.delete_document(document.id)
            deleted.append({"document_id": document.id, "filename": document.filename})
        return {"deleted": deleted, "blocked": [], "note": "已永久删除，无法撤销。"}


__all__ = ["DocumentBrief", "KMError", "KMService", "MAX_BATCH", "MAX_DELETE_BATCH"]
