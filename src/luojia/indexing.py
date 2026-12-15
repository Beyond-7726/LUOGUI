"""索引流水线：上传 → 解析 → 切分 → 向量化 → 写 Chroma → 写 SQLite。

状态机
------
::

    pending ──► parsing ──► embedding ──► indexed
                   │            │
                   └────────────┴──────► failed（附中文原因）

约定
----
* 只有真正写完向量、且 SQLite 片段数大于 0，才把状态置为 ``indexed``；
  任何一步失败都置 ``failed`` 并清空 chunk_count，**绝不假成功**。
* 重新索引走同一个入口：先删旧向量与旧片段，再全量重建，保证不重复。
* 上传阶段先算 SHA-256，同课程内重复文件直接复用已有文档，不重复索引。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from luojia.chunking import TextChunk, chunk_document
from luojia.config import CHUNK_OVERLAP, CHUNK_SIZE, UPLOAD_DIR
from luojia.db import Database, get_db
from luojia.domains.km.ocr_pipeline import OcrReport, parse_for_index
from luojia.embeddings import EmbeddingError, embed_texts
from luojia.parsing import ParseError
from luojia.quality import DocumentQuality, apply_ocr, diagnose
from luojia.repositories import (
    ChunkRepository,
    CourseRepository,
    DocumentRepository,
)
from luojia.vector_store import (
    DimensionMismatch,
    VectorStore,
    VectorStoreError,
    get_vector_store,
)

# 阶段回调： (阶段名, 当前进度, 总数, 说明)
ProgressCallback = Callable[[str, int, int, str], None]

# 一次性送去 Embedding 的片段数。太大容易吃满内存，太小则慢。
EMBED_BATCH_SIZE = 32


class IndexingError(RuntimeError):
    """索引流程失败（有明确中文原因，可直接展示给用户）。"""


@dataclass(slots=True)
class IndexResult:
    document_id: int
    filename: str
    page_count: int = 0
    chunk_count: int = 0
    char_count: int = 0
    embedding_model: str = ""
    reused: bool = False
    warnings: list[str] = field(default_factory=list)
    quality: DocumentQuality | None = None
    #: 本次解析的 OCR 事实（非 PDF 或纯文本 PDF 也可能有，只是 attempted=False）
    ocr: OcrReport | None = None

    @property
    def quality_score(self) -> int:
        return self.quality.score if self.quality else 100

    @property
    def quality_level(self) -> str:
        return self.quality.level if self.quality else "good"


# ---------------------------------------------------------------- 工具
def file_sha256(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def safe_stored_name(course_id: int, filename: str, digest: str) -> str:
    """生成磁盘上的存储名：课程目录/哈希_原名，避免同名覆盖。"""
    stem = Path(filename).stem[:60]
    suffix = Path(filename).suffix.lower()
    # 去掉 Windows 文件名非法字符
    for ch in '<>:"/\\|?*':
        stem = stem.replace(ch, "_")
    return f"{course_id}/{digest[:12]}_{stem}{suffix}"


def resolve_embedding_config(db: Database) -> tuple[str, str, str, str, int]:
    """读取当前激活的 Embedding 配置。

    返回 ``(engine, model_id, base_url, api_key, dim)``。
    """
    from luojia.model_configs import EmbeddingConfigRepository

    config = EmbeddingConfigRepository(db).get_active()
    if config is None:
        raise IndexingError("尚未配置 Embedding 模型，请先到「模型管理 → Embedding」选择一个模型")
    return (
        config.engine,
        config.model_id,
        config.base_url,
        config.api_key(),
        int(config.dim or 0),
    )


def _chunk_uid(course_id: int, document_id: int, index: int) -> str:
    return f"c{course_id}-d{document_id}-ch{index:05d}"


# ---------------------------------------------------------------- 流水线
class IndexingPipeline:
    def __init__(
        self,
        db: Database | None = None,
        store: VectorStore | None = None,
        *,
        chunk_size: int = CHUNK_SIZE,
        chunk_overlap: int = CHUNK_OVERLAP,
        embed_batch_size: int = EMBED_BATCH_SIZE,
    ) -> None:
        self.db = db or get_db()
        self._store = store
        self.course_repo = CourseRepository(self.db)
        self.doc_repo = DocumentRepository(self.db)
        self.chunk_repo = ChunkRepository(self.db)
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.embed_batch_size = max(1, embed_batch_size)

    @property
    def store(self):
        if self._store is None:self._store=get_vector_store()
        return self._store

    @store.setter
    def store(self,value):self._store=value

    # ------------------------------------------------------------ 上传
    def save_upload(
        self,
        *,
        course_id: int,
        filename: str,
        data: bytes,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[int, bool]:
        """把上传内容落盘并登记为 pending 文档。

        返回 ``(document_id, 是否命中重复)``。命中重复时不写新文件，
        直接返回已有文档 ID，由界面提示「该文件已存在」。
        """
        from luojia.local_import import LocalImport
        from luojia.config import MAX_UPLOAD_MB
        try:
            document_id,reused=LocalImport(self.db).save(filename,data,course_id=course_id,max_bytes=MAX_UPLOAD_MB*1024*1024)
        except (ValueError,OSError) as exc:raise IndexingError(str(exc)) from exc
        if on_progress:
            on_progress("saved", 1, 1, f"已保存 {filename}")
        return document_id, reused

    # ------------------------------------------------------------ 索引
    def index_document(
        self,
        document_id: int,
        *,
        on_progress: ProgressCallback | None = None,
        embedding_authorization=None,
    ) -> IndexResult:
        """解析 + 切分 + 向量化 + 写库。可重复调用（重新索引）。"""
        document = self.doc_repo.get(document_id)
        if document is None:
            raise IndexingError("文档不存在")

        # Refuse before changing document status or purging any old vectors.
        # No implicit remote consent from upload/rebuild/background actions.
        from luojia.model_configs import EmbeddingConfigRepository
        config=EmbeddingConfigRepository(self.db).get_active()
        if config is not None and config.engine in ('openai','remote'):
            from luojia.cloud_authorization import EmbeddingAuthorization,validate_embedding_plan
            if type(embedding_authorization) is not EmbeddingAuthorization:
                raise IndexingError('远程索引需要单独核对资料、模型和费用后授权；尚未授权，原资料和旧索引保持。')
            try:
                if embedding_authorization.store.db is not self.db:raise ValueError('database_scope_mismatch')
                receipt=embedding_authorization.store.embedding_receipt(embedding_authorization.grant_id)
                plan=receipt['plan'];validate_embedding_plan(embedding_authorization.store,plan)
                if receipt['revoked_at'] or (plan['endpoint'],plan['model'],plan['purpose'],[d['id'] for d in plan['documents']])!=(config.base_url.rstrip('/'),config.model_id,'document_index',[document_id]):
                    raise ValueError('embedding_scope_mismatch')
            except Exception:
                raise IndexingError('远程索引授权已失效或与当前资料、模型不符；未开始重建。') from None

        path = Path(document.stored_path)
        if not path.exists():
            self.doc_repo.mark_failed(document_id, f"原始文件已丢失：{path.name}")
            raise IndexingError(f"原始文件已丢失：{path.name}")

        try:
            engine, model_id, base_url, api_key, _dim = resolve_embedding_config(self.db)
        except IndexingError as exc:
            self.doc_repo.mark_failed(document_id, str(exc))
            raise

        if engine in ('openai','remote') and embedding_authorization is None:
            raise IndexingError('当前模型已变为远程接口，本次尚未授权；未开始重建。')

        course_id = document.course_id

        # Explicit indexing only: fail on unavailable vectors before invoking
        # an embedding model (and, remotely, only AFTER the R01 preflight).
        try:
            initialize=getattr(self.store,'ensure_ready',None)
            if initialize is not None:initialize()
        except Exception as exc:
            self.doc_repo.mark_failed(document_id,'索引暂不可用，原文件已保留。')
            raise IndexingError('索引暂不可用，原文件已保留；请检查索引服务。') from exc

        # ---------------- 解析
        # Phase 5.2 G2.2：PDF 走 OCR 感知解析——逐页判断有没有文字层，
        # 没有（或过少、乱码、提取失败）的页在**同一条流水线里**识别后合并。
        # 其余格式与非扫描 PDF 的行为与 5.1 完全一致（同一套建节代码）。
        self.doc_repo.mark_status(document_id, "parsing")
        self._notify(on_progress, "parse", 0, 1, f"正在解析 {document.filename}")
        ocr_report: OcrReport | None = None
        try:
            parsed, ocr_report = parse_for_index(
                path, document.file_type, on_progress=on_progress
            )
        except ParseError as exc:
            self.doc_repo.mark_failed(document_id, str(exc))
            self._purge_vectors(course_id, document_id)
            raise IndexingError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 兜底，避免留下 parsing 状态
            message = f"解析失败：{exc}"
            self.doc_repo.mark_failed(document_id, message)
            self._purge_vectors(course_id, document_id)
            raise IndexingError(message) from exc

        if parsed.is_empty:
            message = "未能从文档中提取到有效文本，可能是扫描件或图片型文档"
            self.doc_repo.mark_failed(document_id, message)
            self._purge_vectors(course_id, document_id)
            raise IndexingError(message)

        self._notify(
            on_progress, "parse", 1, 1,
            f"解析完成：{parsed.page_count} 页 / {parsed.char_count} 字",
        )

        # ---------------- 切分
        try:
            chunks: list[TextChunk] = chunk_document(
                parsed, chunk_size=self.chunk_size, overlap=self.chunk_overlap
            )
        except Exception as exc:  # noqa: BLE001
            message = f"文本切分失败：{exc}"
            self.doc_repo.mark_failed(document_id, message)
            self._purge_vectors(course_id, document_id)
            raise IndexingError(message) from exc

        if not chunks:
            message = "切分后没有产生任何片段（内容可能过短）"
            self.doc_repo.mark_failed(document_id, message)
            self._purge_vectors(course_id, document_id)
            raise IndexingError(message)

        # ---------------- 质量体检（不影响索引是否成功，只记录问题）
        # 放在切分之后、向量化之前：此时既有片段可以逐条检查，又还没花
        # 时间算向量。诊断发现问题也只是提示，不会把文档判失败——
        # 用户传的资料可能确实需要用到，我们不能替他决定丢弃。
        quality: DocumentQuality | None = None
        quality_json = "{}"
        try:
            quality = diagnose(
                [c.content for c in chunks],
                locators=[c.locator for c in chunks],
                page_count=parsed.page_count,
                section_count=len(parsed.sections),
                parse_warnings=list(parsed.warnings),
            )
            # OCR 事实由流水线告诉诊断：诊断只看文本，认不出哪段是识别来的。
            if ocr_report is not None:
                quality = apply_ocr(
                    quality,
                    recognized=len(ocr_report.ocr_pages),
                    failed=ocr_report.failed_pages,
                    empty=len(ocr_report.empty_pages),
                    unavailable=ocr_report.unavailable,
                )
            payload = quality.to_dict()
            # 只有「解析时哪几页抛了异常」需要落库：事后这些页和「本来就是空白页」
            # 长得一模一样，无法区分。其余逐页结论都从 chunks 实时派生
            # （见 luojia.domains.km.page_quality），不存快照以免与实际内容漂移。
            if parsed.failed_pages:
                payload["failed_pages"] = sorted(set(parsed.failed_pages))
            # 逐页来源（原生 / OCR / 失败）同样事后无法还原，必须落库。
            if ocr_report is not None:
                payload["ocr"] = ocr_report.to_dict()
            quality_json = json.dumps(payload, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001 - 体检失败不能拖垮索引
            parsed.warnings.append(f"质量诊断未能完成：{exc}")

        if quality is not None and quality.bad_chunks:
            self._notify(
                on_progress, "parse", 1, 1,
                f"质量体检：{quality.bad_chunks}/{quality.total_chunks} 个片段有问题",
            )

        # ---------------- 向量化
        self.doc_repo.mark_status(document_id, "embedding")
        texts = [c.content for c in chunks]
        vectors: list[list[float]] = []
        total = len(texts)

        for start in range(0, total, self.embed_batch_size):
            batch = texts[start : start + self.embed_batch_size]
            done = min(start + len(batch), total)
            self._notify(
                on_progress, "embed", done, total,
                f"向量化 {done}/{total} 片段",
            )
            try:
                vectors.extend(
                    embed_texts(
                        batch,
                        engine=engine,
                        model_id=model_id,
                        base_url=base_url,
                        api_key=api_key,
                        usage_db=self.db,
                        **(dict(authorization=embedding_authorization,purpose='document_index',document_ids=[document_id])
                           if engine in ('openai','remote') else {}),
                    )
                )
            except EmbeddingError as exc:
                message = f"向量化失败：{exc}"
                if engine in ('openai','remote'):
                    # No new vectors have been written yet. Privacy/transport
                    # refusal must not destroy the user's previous index.
                    self.doc_repo.mark_status(document_id,document.status)
                    raise IndexingError(message) from exc
                self.doc_repo.mark_failed(document_id, message)
                self._purge_vectors(course_id, document_id)
                raise IndexingError(message) from exc
            except (MemoryError, RuntimeError) as exc:
                message = (
                    f"向量化时内存不足：{exc}。"
                    "可到「模型管理 → Embedding」换用量级更小的模型，或关闭其他程序后重试。"
                )
                self.doc_repo.mark_failed(document_id, message)
                self._purge_vectors(course_id, document_id)
                raise IndexingError(message) from exc

        if len(vectors) != total:
            message = f"向量数量不匹配（期望 {total}，实际 {len(vectors)}）"
            self.doc_repo.mark_failed(document_id, message)
            self._purge_vectors(course_id, document_id)
            raise IndexingError(message)

        # ---------------- 写 Chroma
        self._notify(on_progress, "index", total, total, "正在写入向量索引")
        ids = [_chunk_uid(course_id, document_id, c.chunk_index) for c in chunks]

        # 关键顺序：先校验维度，再清理旧向量。
        # 否则换成维度不同的 Embedding 模型后重新索引，会先把旧索引删掉、
        # 再因维度不符写入失败，导致该文档索引彻底丢失。
        try:
            self.store.check_dimension(course_id, len(vectors[0]) if vectors else 0)
        except DimensionMismatch as exc:
            self.doc_repo.mark_failed(document_id, str(exc))
            raise IndexingError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            self.doc_repo.mark_failed(document_id, f"无法校验索引维度：{exc}")
            raise IndexingError(f"无法校验索引维度：{exc}") from exc

        self._purge_vectors(course_id, document_id)   # 重新索引前先清旧向量

        metadatas = [
            {
                "course_id": int(course_id),
                "document_id": int(document_id),
                "chunk_index": int(c.chunk_index),
                "filename": document.filename,
                "page_no": c.page_no if c.page_no is not None else -1,
                "section": c.section[:200],
                "locator": c.locator[:200],
            }
            for c in chunks
        ]

        try:
            self.store.add_chunks(
                course_id,
                ids=ids,
                embeddings=vectors,
                documents=texts,
                metadatas=metadatas,
            )
        except VectorStoreError as exc:
            message = f"写入向量索引失败：{exc}"
            self.doc_repo.mark_failed(document_id, message)
            raise IndexingError(message) from exc

        # 写入后核对，避免 Chroma 静默丢数据造成"假成功"
        try:
            written = self.store.count(course_id)
        except Exception as exc:  # noqa: BLE001
            message = f"无法核对向量索引写入结果：{exc}"
            self.doc_repo.mark_failed(document_id, message)
            raise IndexingError(message) from exc
        if written < len(ids):
            message = (
                f"向量索引写入不完整（期望 {len(ids)} 条，实际 {written} 条），请重试"
            )
            self.doc_repo.mark_failed(document_id, message)
            self._purge_vectors(course_id, document_id)
            raise IndexingError(message)

        # ---------------- 写 SQLite
        rows = [
            (
                ids[i],
                course_id,
                c.chunk_index,
                c.page_no,
                c.section,
                c.locator,
                c.content,
            )
            for i, c in enumerate(chunks)
        ]
        saved = self.chunk_repo.replace_for_document(document_id, rows)
        self.doc_repo.mark_indexed(
            document_id,
            page_count=parsed.page_count,
            chunk_count=saved,
            char_count=parsed.char_count,
            embedding_model=model_id,
            quality_json=quality_json,
            quality_score=quality.score if quality else 100,
            quality_level=quality.level if quality else "good",
        )

        # 记录本次索引使用的切分参数，便于复现
        self.db.set_setting(
            "last_chunk_params",
            f"size={self.chunk_size};overlap={self.chunk_overlap}",
        )

        self._notify(on_progress, "done", total, total, f"索引完成：{saved} 个片段")

        return IndexResult(
            document_id=document_id,
            filename=document.filename,
            page_count=parsed.page_count,
            chunk_count=saved,
            char_count=parsed.char_count,
            embedding_model=model_id,
            warnings=list(parsed.warnings),
            quality=quality,
            ocr=ocr_report,
        )

    # ------------------------------------------------------------ 删除
    def delete_document(self, document_id: int) -> None:
        """Preflight and SQLite constraints precede vector/file side effects."""
        from luojia.document_lifecycle import assert_document_deletable
        from luojia.saved_searches import SavedSearches
        with SavedSearches(self.db)._tx() as conn:
            document=self.doc_repo.get(document_id)
            if document is None:return
            assert_document_deletable(self.db,document_id)
            indexed=bool(document.chunk_count or self.chunk_repo.list_by_document(document_id))
            conn.execute('DELETE FROM documents WHERE id=?',(document_id,))
            if indexed:self._purge_vectors(document.course_id,document_id)
            try:
                path=Path(document.stored_path)
                if path.exists():path.unlink()
            except OSError:pass

    def delete_course(self, course_id: int) -> None:
        """Protect independent notes before any source or vector removal."""
        from luojia.document_lifecycle import assert_course_deletable
        from luojia.saved_searches import SavedSearches
        from luojia.document_open import managed_root
        with SavedSearches(self.db)._tx() as conn:
            assert_course_deletable(self.db,course_id)
            documents=self.doc_repo.list_by_course(course_id)
            indexed=any(d.chunk_count for d in documents) or self.db.scalar('SELECT COUNT(*) FROM chunks WHERE course_id=?',(course_id,))
            # A missed RESTRICT dependency must fail here, with every original file intact.
            conn.execute('DELETE FROM courses WHERE id=?',(course_id,))
            if indexed:
                try:self.store.delete_course(course_id)
                except Exception:pass
            for document in documents:
                try:
                    path=Path(document.stored_path)
                    if path.exists():path.unlink()
                except OSError:pass
            root=managed_root(self.db).resolve();course_dir=root/str(course_id)
            if course_dir.resolve().is_relative_to(root) and course_dir.exists():
                shutil.rmtree(course_dir,ignore_errors=True)

    # ------------------------------------------------------------ 一致性
    def reconcile(self, course_id: int | None = None) -> list[str]:
        """检查并修复 SQLite 与 Chroma 的不一致。

        返回修复说明列表（空列表表示完全一致）。
        """
        notes: list[str] = []
        courses = (
            [self.course_repo.get(course_id)]
            if course_id is not None
            else self.course_repo.list_all()
        )

        for course in courses:
            if course is None:
                continue
            try:
                self.store.count(course.id)   # 只为确认向量库可读，读不通就别乱改状态
            except Exception as exc:  # noqa: BLE001
                notes.append(f"课程「{course.name}」向量库不可读，跳过自检：{exc}")
                continue

            for document in self.doc_repo.list_by_course(course.id):
                db_uids = {
                    c.chunk_uid for c in self.chunk_repo.list_by_document(document.id)
                }
                try:
                    vector_uids = set(
                        self.store.document_chunk_ids(course.id, document.id)
                    )
                except Exception as exc:  # noqa: BLE001
                    notes.append(
                        f"「{document.filename}」向量读取失败，跳过自检：{exc}"
                    )
                    continue

                missing = db_uids - vector_uids
                orphan = vector_uids - db_uids

                if orphan:
                    self.store.delete_chunks(course.id, orphan)
                    notes.append(
                        f"「{document.filename}」清理了 {len(orphan)} 条孤立向量"
                    )
                if missing:
                    self.doc_repo.mark_failed(
                        document.id,
                        f"向量索引缺失 {len(missing)} 条，请点击「重新索引」",
                    )
                    notes.append(
                        f"「{document.filename}」有 {len(missing)} 条片段缺少向量，已标记为待重建"
                    )

        return notes

    def startup_cleanup(self,*,vectors=False) -> list[str]:
        """Default startup maintenance is SQLite-only; vector sweep is explicit."""
        notes: list[str] = []

        for document in self.doc_repo.list_incomplete():
            self.doc_repo.mark_failed(
                document.id, "上次索引处理被中断，可在文件的“更多”中选择“重建索引”。原文件仍保留。"
            )
            notes.append(f"「{document.filename}」上次处理中断，已标记为失败")

        if not vectors:return notes
        valid_ids = {c.id for c in self.course_repo.list_all()}
        try:
            existing_ids = self.store.list_course_ids()
        except Exception:  # noqa: BLE001 - 向量库不可读时跳过清理，不影响启动
            return notes

        for cid in existing_ids:
            if cid not in valid_ids:
                try:
                    self.store.delete_course(cid)
                    notes.append(f"清理了无主向量集合（课程 {cid}）")
                except Exception:  # noqa: BLE001
                    pass

        return notes

    # ------------------------------------------------------------ 内部
    def _purge_vectors(self, course_id: int, document_id: int) -> None:
        try:
            self.store.delete_document(course_id, document_id)
        except Exception:  # noqa: BLE001 - 清理失败不应打断主流程
            pass

    @staticmethod
    def _notify(
        callback: ProgressCallback | None,
        stage: str,
        current: int,
        total: int,
        message: str,
    ) -> None:
        if callback is None:
            return
        try:
            callback(stage, current, total, message)
        except Exception:  # noqa: BLE001 - 进度回调不应影响索引
            pass


def index_document(
    document_id: int, on_progress: ProgressCallback | None = None
) -> IndexResult:
    """便捷函数（供界面直接调用）。"""
    return IndexingPipeline().index_document(document_id, on_progress=on_progress)
