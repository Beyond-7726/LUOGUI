"""Build-isolated vector lifecycle and SQLite-pointer publication prototype.

No production Retriever/IndexingPipeline integration, embedding API or deletion.
Source ready, vector verified, and active publication are independent facts.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from luojia.build_vectors import (EmbeddingSpace, VectorRecord, VersionError, build_collection,
                                  canonical, embedding_hash, require, same_cosine_vector, vector_id, vector_values)
from luojia.source_repository import SourceRepository
from luojia.sources import text_hash


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class VectorInput:
    segment_id: str
    embedding: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class BuildHit:
    vector_id: str
    build_id: str
    segment_id: str
    content: str
    score: float


class IndexVersionService:
    def __init__(self, db, store):
        self.db = db
        self.store = store
        self.sources = SourceRepository(db)

    def _tx(self, write=False):
        return self.sources._transaction(write=write)

    def _source(self, conn, build_id):
        # Reuse the 2A validators on this transaction, avoiding nested transactions.
        build = self.sources._get(conn, build_id)
        require(build.build_status == "ready", "source build must be ready")
        return build, self.sources._load(conn, build)

    def _vector(self, conn, build_id):
        row = conn.execute("SELECT * FROM vector_builds WHERE build_id=?", (build_id,)).fetchone()
        require(row is not None, "vector build not found")
        row = dict(row)
        try:
            space = EmbeddingSpace(**json.loads(row["space_json"]))
        except (ValueError, TypeError) as exc:
            raise VersionError("invalid persisted embedding space") from exc
        require(row["space_hash"] == space.fingerprint(), "embedding space identity mismatch")
        require(row["vector_collection"] == build_collection(build_id), "collection binding mismatch")
        require(row["store_identity"] == self.store.identity, "vector store identity mismatch")
        require(row["vector_status"] in ("not_started", "building", "validating", "verified", "failed"),
                "invalid vector status")
        return row, space

    def prepare(self, build_id: str, space: EmbeddingSpace):
        fingerprint = space.fingerprint()
        with self._tx(True) as conn:
            source, _ = self._source(conn, build_id)
            require(not source.embedding_model or source.embedding_model == space.model, "source model mismatch")
            require(source.embedding_dimension is None or source.embedding_dimension == space.dimension,
                    "source dimension mismatch")
            conn.execute("""INSERT INTO vector_builds(build_id,vector_status,space_json,space_hash,
              store_identity,vector_collection,created_at) VALUES(?,'not_started',?,?,?,?,?)""",
                         (build_id, canonical(asdict(space)), fingerprint, self.store.identity,
                          build_collection(build_id), _now()))

    def get_vector_build(self, build_id):
        with self._tx() as conn:
            return self._vector(conn, build_id)[0]

    def _fail(self, build_id, exc):
        with self._tx(True) as conn:
            row = conn.execute("SELECT vector_status FROM vector_builds WHERE build_id=?", (build_id,)).fetchone()
            if row and row[0] not in ("verified", "failed"):
                conn.execute("""UPDATE vector_builds SET vector_status='failed',finished_at=?,
                  error_code=?,error_message=? WHERE build_id=?""",
                             (_now(), type(exc).__name__, str(exc), build_id))

    def _metadata(self, build, row, space, segment, content):
        return {"build_id": build.build_id, "document_id": build.document_id,
                "document_hash": build.document_hash, "embedding_provider": space.provider,
                "embedding_model": space.model, "embedding_dimension": space.dimension,
                "space_hash": row["space_hash"], "parser_version": build.parser_version,
                "chunker_version": build.chunker_version, "segment_id": segment.segment_id,
                "content_hash": text_hash(content),
                "spans_hash": text_hash(canonical([asdict(s) for s in segment.spans]))}

    def _manifest(self, expected):
        return text_hash(canonical(["vector-manifest-v1", sorted(expected, key=lambda r: r["vector_id"])]))

    def write_vectors(self, build_id: str, inputs):
        """Caller supplies synthetic/local vectors; no generation. One attempt per build.

        SQLite manifest commits before isolated Chroma write. A crash leaves an
        unpublished building version; no old collection/pointer is ever cleared.
        """
        claimed = False
        try:
            with self._tx(True) as conn:
                row, space = self._vector(conn, build_id)
                require(row["vector_status"] == "not_started", "vector build already started")
                # Claim under the writer lock; a second writer must not fail the first.
                conn.execute("UPDATE vector_builds SET vector_status='building' WHERE build_id=?", (build_id,))
                claimed = True
                build, assets = self._source(conn, build_id)
                inputs = tuple(inputs)
                require(len({i.segment_id for i in inputs}) == len(inputs), "duplicate vector segment ID")
                by_segment = {i.segment_id: i.embedding for i in inputs}
                require(set(by_segment) == {s.segment_id for s in assets.segments}, "vector source relation/count mismatch")
                records, expected = [], []
                for segment, result in zip(assets.segments, assets.results):
                    values = vector_values(by_segment[segment.segment_id], space.dimension)
                    meta = self._metadata(build, row, space, segment, result.content)
                    uid = vector_id(build_id, segment.segment_id)
                    records.append(VectorRecord(uid, result.content, tuple(values), meta))
                    item = dict(build_id=build_id, vector_id=uid, segment_id=segment.segment_id,
                                content_hash=meta["content_hash"], spans_hash=meta["spans_hash"],
                                embedding_hash=embedding_hash(values), embedding_json=canonical(values))
                    expected.append(item)
                    conn.execute("INSERT INTO vector_records VALUES(?,?,?,?,?,?,?)", tuple(item.values()))
                conn.execute("UPDATE vector_builds SET expected_count=?,manifest_hash=? WHERE build_id=?",
                             (len(records), self._manifest(expected), build_id))
            self.store.create(row["vector_collection"],
                              {"hnsw:space": "cosine", "build_id": build_id, "space_hash": row["space_hash"]}, records)
            with self._tx(True) as conn:
                conn.execute("UPDATE vector_builds SET vector_status='validating' WHERE build_id=?", (build_id,))
        except Exception as exc:
            if claimed:
                self._fail(build_id, exc)
            raise

    def _check(self, conn, build_id):
        row, space = self._vector(conn, build_id)
        require(row["vector_status"] in ("validating", "verified"), "vector build is not verifiable")
        build, assets = self._source(conn, build_id)
        stored = [dict(r) for r in conn.execute("SELECT * FROM vector_records WHERE build_id=?", (build_id,))]
        require(len(stored) == row["expected_count"] == len(assets.segments) > 0, "expected vector count mismatch")
        digest = self._manifest(stored)
        require(digest == row["manifest_hash"], "vector manifest mismatch")
        if row["vector_status"] == "verified":
            require(row["verified_hash"] == digest and row["finished_at"] is not None, "verification proof missing")
        expected = {r["vector_id"]: r for r in stored}
        source = {vector_id(build_id, s.segment_id): (s, r.content) for s, r in zip(assets.segments, assets.results)}
        require(set(source) == set(expected), "vector source relation missing")
        try:
            metadata, count, actual = self.store.read(row["vector_collection"])
        except Exception as exc:
            raise VersionError(f"vector collection read failed: {exc}") from exc
        require(metadata == {"hnsw:space": "cosine", "build_id": build_id, "space_hash": row["space_hash"]},
                "collection metadata mismatch")
        ids = [r.vector_id for r in actual]
        require(len(ids) == len(set(ids)), "duplicate vector IDs")
        require(count == len(ids) == len(expected), "actual vector count mismatch")
        require(set(ids) == set(expected), "vector ID set mismatch")
        for record in actual:
            segment, content = source[record.vector_id]
            wanted = self._metadata(build, row, space, segment, content)
            item = expected[record.vector_id]
            require(record.content == content and record.metadata == wanted, "vector content or metadata mismatch")
            require(item["segment_id"] == segment.segment_id and item["content_hash"] == wanted["content_hash"]
                    and item["spans_hash"] == wanted["spans_hash"], "vector source manifest mismatch")
            values = vector_values(record.embedding, space.dimension)
            expected_values = vector_values(json.loads(item["embedding_json"]), space.dimension)
            require(embedding_hash(expected_values) == item["embedding_hash"], "expected vector snapshot mismatch")
            require(same_cosine_vector(values, expected_values), "vector values mismatch")
        return row, space, build, digest, source

    def verify(self, build_id):
        owned = False
        try:
            with self._tx(True) as conn:
                row, _ = self._vector(conn, build_id)
                require(row["vector_status"] == "validating", "vector build is not validating")
                owned = True
                _, _, _, digest, _ = self._check(conn, build_id)
                conn.execute("UPDATE vector_builds SET vector_status='verified',verified_hash=?,finished_at=? WHERE build_id=?",
                             (digest, _now(), build_id))
        except Exception as exc:
            if owned:
                self._fail(build_id, exc)
            raise

    def _active(self, conn, document_id):
        row = conn.execute("SELECT * FROM active_index_versions WHERE document_id=?", (document_id,)).fetchone()
        return dict(row) if row else None

    def active_version(self, document_id):
        with self._tx() as conn:
            return self._active(conn, document_id)

    def _not_archived(self, conn, document_id):
        require(conn.execute("SELECT 1 FROM document_lifecycle WHERE document_id=?", (document_id,)).fetchone() is None,
                "document is archived in prototype lifecycle")

    def _activate(self, document_id, build_id, *, expected_active, expected_document_hash,
                  expected_space_hash, actor, reason, operation):
        require(isinstance(actor, str) and bool(actor.strip()) and isinstance(reason, str) and bool(reason.strip()),
                "publication actor/reason required")
        with self._tx(True) as conn:
            self._not_archived(conn, document_id)
            old = self._active(conn, document_id)
            require((old["build_id"] if old else None) == expected_active, "active version changed; CAS conflict")
            require(expected_active != build_id, "target is already active")
            row, space = self._vector(conn, build_id)
            require(row["vector_status"] == "verified", "unverified vector version cannot be published")
            require(space.fingerprint() == expected_space_hash, "publication embedding space mismatch")
            _, _, build, digest, _ = self._check(conn, build_id)
            require(build.document_id == document_id and build.document_hash == expected_document_hash,
                    "publication document/version mismatch")
            if operation == "rollback":
                require(conn.execute("SELECT 1 FROM index_publications WHERE document_id=? AND build_id=?",
                                     (document_id, build_id)).fetchone() is not None,
                        "rollback target was never published")
            revision = old["revision"] + 1 if old else 1
            now = _now()
            conn.execute("""INSERT INTO active_index_versions VALUES(?,?,?,?) ON CONFLICT(document_id)
              DO UPDATE SET build_id=excluded.build_id,revision=excluded.revision,updated_at=excluded.updated_at""",
                         (document_id, build_id, revision, now))
            conn.execute("""INSERT INTO index_publications(document_id,previous_build_id,build_id,operation,
              actor,reason,verified_hash,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                         (document_id, expected_active, build_id, operation, actor, reason, digest, now))
            return self._active(conn, document_id)

    def publish(self, document_id, build_id, **kwargs):
        return self._activate(document_id, build_id, operation="publish", **kwargs)

    def rollback(self, document_id, build_id, **kwargs):
        return self._activate(document_id, build_id, operation="rollback", **kwargs)

    def _query(self, conn, build_id, embedding, space_hash, top_k):
        row, space = self._vector(conn, build_id)
        require(row["vector_status"] == "verified", "only verified vector builds can be queried")
        require(space.fingerprint() == space_hash, "query embedding space mismatch")
        row, space, build, _, sources = self._check(conn, build_id)
        require(type(top_k) is int and top_k > 0, "invalid query limit")
        vector = vector_values(embedding, space.dimension)
        hits = self.store.query(row["vector_collection"], vector, min(top_k, row["expected_count"]))
        result, seen = [], set()
        for uid, content, metadata, distance in hits:
            require(uid in sources and uid not in seen, "foreign or duplicate query vector ID")
            segment, text = sources[uid]
            require(text == content and metadata == self._metadata(build, row, space, segment, text),
                    "query source metadata mismatch")
            require(math.isfinite(distance), "invalid vector distance")
            seen.add(uid)
            result.append(BuildHit(uid, build_id, segment.segment_id, text, 1.0 - distance))
        return tuple(result)

    def query_build(self, build_id, embedding, *, space_hash, top_k=5):
        with self._tx() as conn:
            return self._query(conn, build_id, embedding, space_hash, top_k)

    def query_active(self, document_id, embedding, *, space_hash, top_k=5):
        with self._tx() as conn:
            self._not_archived(conn, document_id)
            active = self._active(conn, document_id)
            require(active is not None, "no published active version")
            require(self.sources._get(conn, active["build_id"]).document_id == document_id,
                    "active version points to another document")
            return self._query(conn, active["build_id"], embedding, space_hash, top_k)
