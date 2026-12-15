"""Explicit managed-v2 build adapter; no defaults, schema changes or production routing."""
from contextlib import contextmanager
from pathlib import Path
import math
import re
import threading

from luojia.build_vectors import VectorRecord, VersionError, require, vector_values, vector_id
from luojia.duplicate_files import stream_hash
from luojia.index_versions import IndexVersionService
from luojia.managed_vector_contracts import BUILD_PROFILE, business_metadata
from luojia.store_contracts import StoreDescriptor


class ManagedBuildVectorStore:
    def __init__(self, manager, descriptor, *, timeout=30):
        require(isinstance(descriptor, StoreDescriptor) and descriptor.identity_version == "managed-v2", "managed_descriptor_required")
        p = descriptor.profile
        require(p.profile_version == BUILD_PROFILE.profile_version and p.metric == "cosine" and
                p.batch_size == 2 and p.sync_threshold == 1, "managed_build_profile_required")
        require((p.provider == "chroma" and p == BUILD_PROFILE) or
                (p.provider == "mock" and p.backend_version == "mock-v1"), "unsupported_managed_provider")
        self._descriptor, self._timeout = descriptor, timeout
        self._owner = manager.open(descriptor, timeout=timeout)
        self._context = threading.local()
        self._closed = False

    @property
    def identity(self):
        return self._descriptor.identity

    @property
    def path(self):
        return self._descriptor.physical_root

    @contextmanager
    def operation(self, mode="read"):
        self._owner.generation  # PID protection precedes inherited thread-local state.
        require(mode in ("read", "write"), "invalid_managed_operation_mode")
        current = getattr(self._context, "lease", None)
        if current is not None:
            require(mode != "write" or self._context.mode == "write", "read_lease_cannot_upgrade")
            yield current
            return
        require(not self._closed, "managed_store_closed")
        with self._owner.lease(mode=mode, timeout=self._timeout) as lease:
            self._context.lease, self._context.mode = lease, mode
            try:
                yield lease
            finally:
                self._context.lease = self._context.mode = None

    def create(self, collection, metadata, records):
        metadata = business_metadata(metadata)
        require(set(metadata) == {"hnsw:space", "build_id", "space_hash"} and metadata["hnsw:space"] == "cosine",
                "invalid_build_collection_metadata")
        require(isinstance(metadata["build_id"], str) and bool(metadata["build_id"].strip()) and
                isinstance(metadata["space_hash"], str) and re.fullmatch('[0-9a-f]{64}',metadata["space_hash"]) is not None,
                "invalid_build_collection_identity")
        records = tuple(records)
        require(bool(records) and len({r.vector_id for r in records}) == len(records), "empty_or_duplicate_build_vectors")
        copies = []
        for record in records:
            meta = business_metadata(record.metadata)
            require(isinstance(record.content, str) and isinstance(meta.get("segment_id"), str) and bool(meta["segment_id"]) and
                    meta.get("build_id") == metadata["build_id"] and
                    meta.get("space_hash") == metadata["space_hash"] and
                    record.vector_id == vector_id(metadata["build_id"], meta.get("segment_id")), "foreign_vector_metadata")
            dimension = meta.get("embedding_dimension")
            require(type(dimension) is int and dimension > 0, "embedding_dimension_required")
            copies.append((record.vector_id, record.content, vector_values(record.embedding, dimension), meta))
        require(len({len(r[2]) for r in copies}) == 1, "mixed_vector_dimensions")
        with self.operation("write") as lease:
            lease.call("create_collection", collection, metadata=metadata)
            lease.call("add", collection, [r[0] for r in copies], [r[2] for r in copies], [r[1] for r in copies],
                       metadatas=[r[3] for r in copies])

    def read(self, collection):
        with self.operation() as lease:
            snapshot = lease.call("snapshot", collection)
        require(snapshot["configuration"]["hnsw"]["space"] == "cosine", "actual_metric_mismatch")
        data = snapshot["data"]
        ids, docs, metas, vectors = [data[k] for k in ("ids", "documents", "metadatas", "embeddings")]
        require(type(snapshot["count"]) is int and len(ids) == len(docs) == len(metas) == len(vectors) == snapshot["count"],
                "invalid_managed_response_lengths")
        require(len(set(ids)) == len(ids), "duplicate_managed_vector_ids")
        records = tuple(VectorRecord(uid, docs[i], tuple(vector_values(vectors[i], len(vectors[i]))),
                                     business_metadata(metas[i])) for i, uid in enumerate(ids))
        return business_metadata(snapshot["metadata"]), snapshot["count"], records

    def query(self, collection, embedding, top_k):
        require(type(top_k) is int and top_k > 0, "invalid_query_limit")
        with self.operation() as lease:
            data = lease.call("query", collection, [vector_values(embedding, len(embedding))], top_k=top_k)
        require(all(len(data[k]) == 1 for k in ("ids", "documents", "metadatas", "distances")), "invalid_managed_query_batches")
        ids, docs, metas, distances = [data[k][0] for k in ("ids", "documents", "metadatas", "distances")]
        require(len(ids) == len(docs) == len(metas) == len(distances) <= top_k and len(set(ids)) == len(ids),
                "invalid_managed_query_lengths")
        require(all(type(d) in (int, float) and math.isfinite(d) for d in distances), "invalid_managed_query_distance")
        return [(uid, docs[i], business_metadata(metas[i]), distances[i]) for i, uid in enumerate(ids)]

    def close(self):
        self._closed = True
        result = self._owner.close()  # Other independent Owners may legitimately remain OPEN.
        require(result.state.value != "BROKEN", "managed_store_close_failed")
        return result

    def wait_closed(self,*,timeout=30):
        return self._owner.wait_closed(timeout=timeout)

    def __enter__(self):
        require(not self._closed, "managed_store_closed")
        return self

    def __exit__(self, *args):
        self.close()


class ManagedIndexVersionService(IndexVersionService):
    def __init__(self, db, store, *, source_root):
        require(isinstance(store, ManagedBuildVectorStore), "managed_build_store_required")
        isolated_root = store.path.parents[2].resolve()
        source_root = Path(source_root).resolve()
        require(Path(db.path).resolve().is_relative_to(isolated_root) and source_root.is_relative_to(isolated_root),
                "managed_database_and_source_isolation_required")
        self.source_root, self._validation = source_root, threading.local()
        super().__init__(db, store)

    def _file(self, conn, document_id, expected_hash):
        row = conn.execute("SELECT stored_path,file_hash FROM documents WHERE id=?", (document_id,)).fetchone()
        require(row is not None and row["file_hash"] == expected_hash, "document_build_hash_mismatch")
        try:
            actual, _ = stream_hash(row["stored_path"], root=self.source_root)
        except (OSError, ValueError) as exc:
            raise VersionError("source_file_unavailable_or_unsafe") from exc
        require(actual == expected_hash, "actual_source_file_hash_mismatch")

    @contextmanager
    def _tx(self, write=False):
        require(getattr(self._validation, "sources", None) is None, "nested_managed_transaction_not_supported")
        with self.store.operation("write" if write else "read"):
            with super()._tx(write) as conn:
                self._validation.sources = {}
                try:
                    yield conn
                    for document_id, digest in self._validation.sources.items():
                        self._file(conn, document_id, digest)
                finally:
                    self._validation.sources = None

    def _source(self, conn, build_id):
        build, assets = super()._source(conn, build_id)
        checked = getattr(self._validation, "sources", None)
        if checked is None or build.document_id not in checked:
            self._file(conn, build.document_id, build.document_hash)
        elif checked[build.document_id] != build.document_hash:
            raise VersionError("mixed_document_versions_in_transaction")
        if checked is not None:
            checked[build.document_id] = build.document_hash
        return build, assets
