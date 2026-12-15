"""Chroma 本地向量库封装。

隔离策略
--------
**每门课程一个 collection**（``luojia_course_<id>``）。相比"单 collection + 元数据过滤"：
* 删除课程时直接 ``delete_collection``，不会有残留向量；
* 课程数量不多，collection 开销可忽略；
* 检索时天然隔离，不会误召回别的课程。

一致性
------
SQLite 是**元数据真相源**，Chroma 是可重建的索引副本：

* 写：先删该文档的旧向量 → 再写新向量 → 最后提交 SQLite 状态。
* 删：先删向量 → 再删 SQLite 行。任一步失败，下次"重建索引"都能自愈。
* 显式自检：``reconcile()`` 找出 SQLite 有但 Chroma 无（或反之）的片段。

Chroma 的 collection 名不允许出现 ``/`` 等特殊字符，这里统一用课程 ID 而不是课程名。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from luojia.config import CHROMA_COLLECTION_PREFIX, CHROMA_DIR, DEFAULT_TOP_K


class VectorStoreError(RuntimeError):
    """向量库操作失败（通常是 Chroma 未安装或索引损坏）。"""


class CollectionNotFound(VectorStoreError):
    """课程对应的 collection 还不存在（等价于"该课程没有索引"）。

    与 ``VectorStoreError`` 区分开：这是**正常的空状态**，不是故障。
    调用方据此返回空结果；其他异常必须继续向上抛，不能被静默吞掉。
    """


# Chroma 在同一进程内对同一 path 只允许一个 client 实例，且要求 settings 完全一致。
# 因此 settings 做成模块级常量，client 按 path 缓存复用，避免出现
# "An instance of Chroma already exists ... with different settings"。
_SETTINGS: Any = None
_CLIENTS: dict[str, Any] = {}
_CLIENT_LOCK = threading.Lock()


def _shared_settings() -> Any:
    global _SETTINGS
    if _SETTINGS is None:
        from chromadb.config import Settings

        _SETTINGS = Settings(anonymized_telemetry=False, allow_reset=True)
    return _SETTINGS


def _existing_settings(path_str: str) -> Any:
    """若本进程已用别的 settings 打开过同一目录，取回那套 settings 复用。

    Chroma 用 ``SharedSystemClient._identifier_to_system`` 按持久化路径做进程级缓存，
    同一路径只允许一套 settings，否则抛 ``ValueError: An instance of Chroma already
    exists ... with different settings``。

    我们的 ``allow_reset=True`` 只是便利项，没有必要为它牺牲可用性，
    因此优先顺着已有实例走。取不到就返回 ``None``，由调用方用默认 settings。
    """
    try:
        from chromadb.api.shared_system_client import SharedSystemClient
    except Exception:  # noqa: BLE001 - 私有 API 变动时退化
        return None

    systems = getattr(SharedSystemClient, "_identifier_to_system", None)
    if not isinstance(systems, dict):
        return None

    for key, system in list(systems.items()):
        try:
            same = str(Path(str(key)).resolve()).lower() == path_str.lower()
        except Exception:  # noqa: BLE001
            same = str(key) == path_str
        if same:
            return getattr(system, "settings", None)
    return None


def _is_missing_collection(exc: BaseException) -> bool:
    """判断异常是否只是"集合不存在"，而不是真正的故障。"""
    name = type(exc).__name__
    text = str(exc).lower()
    if "notfound" in name.lower() or "invalidcollection" in name.lower():
        return True
    return (
        "does not exist" in text
        or "not found" in text
        or "no collection" in text
        or "collection_not_found" in text
    )


@dataclass(slots=True)
class SearchHit:
    """一次检索命中的片段。"""

    chunk_uid: str
    document_id: int
    course_id: int
    content: str
    score: float            # 余弦相似度，越大越相关
    filename: str = ""
    page_no: int | None = None
    section: str = ""
    locator: str = ""
    #: 片段在文档内的序号。G2.3 用它把逐片段的体检结论（flags）对回命中，
    #: 从而区分「OCR 识别」与「OCR 识别且质量偏低」。
    chunk_index: int | None = None


def collection_name(course_id: int) -> str:
    return f"{CHROMA_COLLECTION_PREFIX}{int(course_id)}"


class DimensionMismatch(VectorStoreError):
    """待写入向量维度与已有集合不一致（通常是换了 Embedding 模型）。

    这种情况下**绝不能先删旧向量再写入**：写入必然失败，旧索引也会一起丢掉。
    必须在清理之前就拦下来，提示用户先重建。
    """

    def __init__(self, course_id: int, expected: int, got: int) -> None:
        self.course_id = course_id
        self.expected = expected
        self.got = got
        super().__init__(
            f"当前 Embedding 模型输出 {got} 维，但课程 {course_id} 的已有索引是 "
            f"{expected} 维。切换模型后需要先删除该课程下的资料重新上传，"
            f"或删除整门课程重建，才能建立一致的索引。"
        )


class VectorStore:
    """Chroma PersistentClient 的轻量包装。

    延迟初始化：只有真正做索引/检索时才加载 Chroma，
    避免应用启动时拖慢首屏。
    """

    def __init__(self, path: Path | str = CHROMA_DIR) -> None:
        self.path = Path(path)
        self._client: Any = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 底层
    @property
    def client(self) -> Any:
        if self._client is not None:
            return self._client
        with self._lock:
            if self._client is not None:
                return self._client
            try:
                import chromadb
            except ImportError as exc:  # pragma: no cover
                raise VectorStoreError("未安装 chromadb，无法建立向量索引") from exc

            self.path.mkdir(parents=True, exist_ok=True)
            # 同一 path 复用同一个 client：Chroma 要求同进程内 settings 一致，
            # 重复构造会抛 ValueError。若别的代码已先打开过该目录，
            # 直接沿用它的 settings，避免冲突。
            key = str(self.path.resolve())
            with _CLIENT_LOCK:
                client = _CLIENTS.get(key)
                if client is None:
                    settings = _existing_settings(key) or _shared_settings()
                    try:
                        client = chromadb.PersistentClient(
                            path=str(self.path), settings=settings
                        )
                    except Exception as exc:  # noqa: BLE001
                        raise VectorStoreError(f"向量库初始化失败：{exc}") from exc
                    _CLIENTS[key] = client
            self._client = client
        return self._client

    def _collection(self, course_id: int, *, create: bool = True) -> Any:
        name = collection_name(course_id)
        try:
            if create:
                return self.client.get_or_create_collection(
                    name=name,
                    # cosine 更适合归一化后的 BGE 向量
                    metadata={"hnsw:space": "cosine"},
                )
            return self.client.get_collection(name=name)
        except Exception as exc:  # noqa: BLE001
            if not create and _is_missing_collection(exc):
                raise CollectionNotFound(name) from exc
            raise VectorStoreError(f"打开课程向量集合失败（课程 {course_id}）：{exc}") from exc

    # ------------------------------------------------------------ 写入
    def ensure_ready(self) -> None:
        """Explicit index preflight; creates the client, never a collection."""
        _ = self.client

    def existing_dim(self, course_id: int) -> int:
        """返回该课程已有索引的维度；集合不存在或为空返回 0。"""
        try:
            collection = self._collection(course_id, create=False)
        except CollectionNotFound:
            return 0
        if collection.count() == 0:
            return 0
        return self._probe_dim(collection)

    @staticmethod
    def _probe_dim(collection: Any) -> int:
        """从集合里取一条向量读维度（Chroma 未在 metadata 暴露维度）。"""
        got = collection.get(limit=1, include=["embeddings"])
        embs = got.get("embeddings")
        if embs is None or len(embs) == 0:
            return 0
        return len(embs[0])

    def check_dimension(self, course_id: int, dim: int) -> None:
        """写入前校验维度，避免"先删后写、写失败、索引全丢"。"""
        existing = self.existing_dim(course_id)
        if existing and dim and existing != dim:
            raise DimensionMismatch(course_id, existing, dim)

    def add_chunks(
        self,
        course_id: int,
        *,
        ids: list[str],
        embeddings: list[list[float]],
        documents: list[str],
        metadatas: list[dict[str, Any]],
    ) -> None:
        if not ids:
            return
        if not (len(ids) == len(embeddings) == len(documents) == len(metadatas)):
            raise VectorStoreError("向量写入参数长度不一致")
        collection = self._collection(course_id)
        try:
            # upsert 而非 add：重新索引同一文档时不会因主键冲突失败
            collection.upsert(
                ids=ids,
                embeddings=embeddings,
                documents=documents,
                metadatas=metadatas,
            )
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(f"写入向量失败：{exc}") from exc

    # ------------------------------------------------------------ 删除
    def delete_document(self, course_id: int, document_id: int) -> int:
        """删除某文档的全部向量，返回删除数量（集合不存在时返回 0）。"""
        try:
            collection = self._collection(course_id, create=False)
        except Exception:
            return 0
        try:
            existing = collection.get(where={"document_id": int(document_id)}, include=[])
            ids = list(existing.get("ids") or [])
            if ids:
                collection.delete(ids=ids)
            return len(ids)
        except Exception:  # noqa: BLE001 - 集合为空/不存在都视为已清理
            return 0

    def delete_chunks(self, course_id: int, chunk_uids: Iterable[str]) -> int:
        ids = list(chunk_uids)
        if not ids:
            return 0
        try:
            collection = self._collection(course_id, create=False)
            collection.delete(ids=ids)
            return len(ids)
        except Exception:  # noqa: BLE001
            return 0

    def delete_course(self, course_id: int) -> bool:
        """整门课程删除（课程删除时调用）。"""
        try:
            self.client.delete_collection(collection_name(course_id))
            return True
        except Exception:  # noqa: BLE001 - 集合本来就不存在
            return False

    # ------------------------------------------------------------ 查询
    def query(
        self,
        course_id: int,
        query_embedding: list[float],
        *,
        top_k: int = DEFAULT_TOP_K,
        document_ids: list[int] | None = None,
    ) -> list[SearchHit]:
        if document_ids is not None:
            if not document_ids:return []
            if any(type(i) is not int or i<=0 for i in document_ids):raise VectorStoreError('invalid document scope')
        try:
            collection = self._collection(course_id, create=False)
        except CollectionNotFound:
            # 该课程还没有任何索引：正常的空状态
            return []

        where = None
        if document_ids:
            where = {"document_id": {"$in": [int(d) for d in document_ids]}}

        try:
            result = collection.query(
                query_embeddings=[query_embedding],
                n_results=max(1, int(top_k)),
                where=where,
                include=["documents", "metadatas", "distances"],
            )
        except Exception as exc:  # noqa: BLE001
            # 空集合查询在部分版本会抛异常，这种情况返回空；
            # 其他异常必须抛出，否则会把"向量库故障"伪装成"没有相关内容"。
            if "empty" in str(exc).lower() or collection.count() == 0:
                return []
            raise VectorStoreError(f"向量检索失败（课程 {course_id}）：{exc}") from exc

        ids = (result.get("ids") or [[]])[0]
        docs = (result.get("documents") or [[]])[0]
        metas = (result.get("metadatas") or [[]])[0]
        dists = (result.get("distances") or [[]])[0]

        hits: list[SearchHit] = []
        for i, uid in enumerate(ids):
            meta = metas[i] if i < len(metas) and metas[i] else {}
            distance = float(dists[i]) if i < len(dists) else 1.0
            hits.append(
                SearchHit(
                    chunk_uid=str(uid),
                    document_id=int(meta.get("document_id", 0)),
                    course_id=int(meta.get("course_id", course_id)),
                    content=str(docs[i]) if i < len(docs) else "",
                    # cosine distance → similarity
                    score=round(1.0 - distance, 4),
                    filename=str(meta.get("filename", "")),
                    page_no=meta.get("page_no"),
                    section=str(meta.get("section", "")),
                    locator=str(meta.get("locator", "")),
                    chunk_index=(
                        int(meta["chunk_index"]) if meta.get("chunk_index") is not None else None
                    ),
                )
            )
        return hits

    # ------------------------------------------------------------ 诊断
    def count(self, course_id: int) -> int:
        """返回该课程集合的向量数。

        集合不存在返回 0；**其他异常向上抛**——索引流水线用它做写入后核对，
        把故障读成 0 会误判"写入不完整"并把刚写好的向量删掉。
        """
        try:
            return int(self._collection(course_id, create=False).count())
        except CollectionNotFound:
            return 0

    def count_safe(self, course_id: int) -> int:
        """只用于展示场景的容错版本：任何异常都返回 0。"""
        try:
            return self.count(course_id)
        except Exception:  # noqa: BLE001
            return 0

    def list_course_ids(self) -> list[int]:
        """列出已有 collection 的课程 ID（用于一致性自检）。"""
        ids: list[int] = []
        for item in self.client.list_collections():
            name = getattr(item, "name", None) or str(item)
            if name.startswith(CHROMA_COLLECTION_PREFIX):
                suffix = name[len(CHROMA_COLLECTION_PREFIX) :]
                if suffix.isdigit():
                    ids.append(int(suffix))
        return sorted(ids)

    def document_chunk_ids(self, course_id: int, document_id: int) -> list[str]:
        """按文件 ID 定位向量。集合不存在返回空列表，其他异常向上抛。

        ``reconcile()`` 依赖这个方法的准确性：若把故障当成空列表，
        会把所有正常文档误标为"向量缺失，请重新索引"。
        """
        try:
            collection = self._collection(course_id, create=False)
        except CollectionNotFound:
            return []
        got = collection.get(where={"document_id": int(document_id)}, include=[])
        return list(got.get("ids") or [])


_store_singleton: VectorStore | None = None


def get_vector_store() -> VectorStore:
    global _store_singleton
    if _store_singleton is None:
        _store_singleton = VectorStore()
    return _store_singleton


def release_clients() -> int:
    """丢弃已缓存的 Chroma 客户端，供数据目录迁移前调用。

    Chroma 没有公开的 ``close()``，这里尽力停掉底层 system 再清缓存。
    如果句柄仍然被占用，Windows 上目录 ``rename`` 会报 WinError 32——
    那种情况只能提示用户关掉程序重试，不能假装成功。
    """
    global _store_singleton
    with _CLIENT_LOCK:
        clients = list(_CLIENTS.values())
        _CLIENTS.clear()
    _store_singleton = None
    stopped = 0
    for client in clients:
        system = getattr(client, "_system", None) or getattr(client, "system", None)
        stop = getattr(system, "stop", None)
        if callable(stop):
            try:
                stop()
                stopped += 1
            except Exception:  # noqa: BLE001 - 停不掉不是致命错误
                pass
    return stopped
