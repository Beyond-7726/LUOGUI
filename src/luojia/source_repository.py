"""Validated source persistence using the existing Database connection/transactions.

Database injection is mandatory: constructing this repository cannot open a user
database. No Chroma, embeddings, model, active-index or production ingestion API.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Sequence
from uuid import uuid4

from luojia.db import Database
from luojia.sources import (SourceBlock, SourceSpan, SegmentResult,
                            reconstruct_segment, text_hash, validate_block)

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_TRANSITIONS = {"created": {"building", "failed"},
                "building": {"validating", "failed"},
                "validating": {"ready", "failed"}, "ready": set(), "failed": set()}


class SourceStoreError(ValueError):
    """Invalid input, missing build, corruption or disallowed state; no raw data returned."""


@dataclass(frozen=True, slots=True)
class IndexBuild:
    build_id: str
    document_id: int
    document_hash: str
    build_status: str
    index_mode: str
    parser_version: str
    chunker_version: str
    embedding_model: str
    embedding_dimension: int | None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error_code: str = ""
    error_message: str = ""
    assets_hash: str | None = None
    validated_assets_hash: str | None = None
    validated_at: str | None = None


@dataclass(frozen=True, slots=True)
class SourceSegment:
    segment_id: str
    spans: tuple[SourceSpan, ...]


@dataclass(frozen=True, slots=True)
class SourceAssets:
    blocks: tuple[SourceBlock, ...]
    segments: tuple[SourceSegment, ...]
    results: tuple[SegmentResult, ...]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SourceStoreError(message)


def _hash_ok(value) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _decode_build(row) -> IndexBuild:
    _require(row is not None, "build_not_found")
    try:
        build = IndexBuild(**dict(row))
        _require(isinstance(build.build_id, str) and bool(build.build_id), "invalid_build_id")
        _require(type(build.document_id) is int and build.document_id > 0, "invalid_document")
        _require(_hash_ok(build.document_hash), "invalid_document_hash")
        _require(build.index_mode in ("standard", "ai_assisted"), "invalid_mode")
        _require(build.build_status in _TRANSITIONS, "invalid_build_status")
        _require(all(isinstance(v, str) and v.strip() for v in
                     (build.parser_version, build.chunker_version)), "invalid_version")
        _require(isinstance(build.embedding_model, str), "invalid_embedding_model")
        _require(build.embedding_dimension is None or
                 (type(build.embedding_dimension) is int and build.embedding_dimension > 0),
                 "invalid_embedding_dimension")
        for stamp in (build.created_at, build.started_at, build.finished_at, build.validated_at):
            if stamp is not None:
                _require(datetime.fromisoformat(stamp).utcoffset() is not None, "invalid_timestamp")
        _require(build.created_at is not None, "missing_created_at")
        _require(build.build_status == "created" or build.started_at is not None
                 or build.build_status == "failed", "missing_started_at")
        _require((build.finished_at is not None) == (build.build_status in ("ready", "failed")),
                 "invalid_finished_at")
        for digest in (build.assets_hash, build.validated_assets_hash):
            _require(digest is None or _hash_ok(digest), "invalid_assets_hash")
        if build.build_status == "failed":
            _require(bool(build.error_code.strip()) and bool(build.error_message.strip()), "missing_failure_reason")
        else:
            _require(build.error_code == "" and build.error_message == "", "unexpected_error")
        if build.build_status == "ready":
            _require(build.assets_hash is not None and build.assets_hash == build.validated_assets_hash
                     and build.validated_at is not None, "missing_validation_proof")
        else:
            _require(build.validated_at is None and build.validated_assets_hash is None,
                     "unexpected_validation_proof")
        return build
    except (TypeError, AttributeError, ValueError) as exc:
        raise SourceStoreError(f"invalid_build: {exc}") from exc


def _decode_block(row) -> SourceBlock:
    try:
        fields = dict(row)
        transforms = json.loads(fields.pop("transformations_json"))
        _require(type(transforms) is list and all(isinstance(t, str) for t in transforms),
                 "invalid_transformations_json")
        block = SourceBlock(**fields, transformations=tuple(transforms))
        result = validate_block(block)
        _require(result.valid, f"invalid_block: {result.issues}")
        return block
    except (TypeError, ValueError, KeyError, UnicodeError) as exc:
        raise SourceStoreError(f"corrupt_source_block: {exc}") from exc


def _assets(blocks: Sequence[SourceBlock], segments: Sequence[SourceSegment],
            build: IndexBuild) -> SourceAssets:
    blocks = tuple(sorted(blocks, key=lambda b: b.ordinal))
    segments = tuple(segments)
    _require(bool(blocks) and bool(segments), "empty_assets")
    _require(len({s.segment_id for s in segments}) == len(segments), "duplicate_segment")
    for block in blocks:
        _require(block.parser_version == build.parser_version, "parser_version_mismatch")
    results = []
    for segment in segments:
        _require(isinstance(segment.segment_id, str) and bool(segment.segment_id.strip()), "invalid_segment_id")
        _require(type(segment.spans) is tuple, "spans_must_be_immutable")
        result = reconstruct_segment(blocks, segment.spans, document_id=build.document_id,
                                     document_hash=build.document_hash)
        _require(result.validation.valid, f"invalid_segment: {result.validation.issues}")
        results.append(result)
    return SourceAssets(blocks, segments, tuple(results))


def _assets_hash(assets: SourceAssets) -> str:
    payload = ["source-assets-v1", [asdict(b) for b in assets.blocks],
               [asdict(s) for s in assets.segments]]
    return text_hash(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


class SourceRepository:
    def __init__(self, db: Database):
        self.db = db

    @contextmanager
    def _transaction(self, *, write: bool = False):
        # Database.transaction is not a nested/savepoint transaction manager.
        # Reject nesting rather than accidentally committing a caller's work.
        _require(not self.db.conn.in_transaction, "nested_source_transaction_not_supported")
        with self.db.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def _get(self, conn, build_id: str) -> IndexBuild:
        return _decode_build(conn.execute("SELECT * FROM index_builds WHERE build_id=?", (build_id,)).fetchone())

    def create_build(self, *, document_id: int, document_hash: str,
                     parser_version: str, chunker_version: str, index_mode: str = "standard",
                     embedding_model: str = "", embedding_dimension: int | None = None) -> IndexBuild:
        build = IndexBuild("build-" + uuid4().hex, document_id, document_hash, "created",
                           index_mode, parser_version, chunker_version, embedding_model,
                           embedding_dimension, _now())
        _decode_build(asdict(build))
        with self._transaction(write=True) as conn:
            _require(conn.execute("SELECT 1 FROM documents WHERE id=?", (document_id,)).fetchone() is not None,
                     "document_not_found")
            fields = asdict(build)
            conn.execute(f"INSERT INTO index_builds ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
                         tuple(fields.values()))
        return build

    def get_build(self, build_id: str) -> IndexBuild:
        with self._transaction() as conn:
            return self._get(conn, build_id)

    def list_builds(self, document_id: int) -> tuple[IndexBuild, ...]:
        with self._transaction() as conn:
            return tuple(_decode_build(row) for row in conn.execute(
                "SELECT * FROM index_builds WHERE document_id=? ORDER BY created_at,build_id", (document_id,)))

    def save_assets(self, build_id: str, blocks: Sequence[SourceBlock],
                    segments: Sequence[SourceSegment]) -> None:
        """One sealed manifest per build; identical retries are idempotent."""
        with self._transaction(write=True) as conn:
            build = self._get(conn, build_id)
            _require(build.build_status == "building", "assets_require_building")
            assets = _assets(blocks, segments, build)
            digest = _assets_hash(assets)
            if build.assets_hash is not None:
                self._load(conn, build)  # Never accept an idempotent retry over corrupt persisted data.
                _require(build.assets_hash == digest, "build_assets_already_sealed")
                return
            for block in assets.blocks:
                fields = asdict(block)
                fields["transformations_json"] = json.dumps(fields.pop("transformations"), ensure_ascii=False)
                conn.execute(f"INSERT INTO source_blocks ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) "
                             "ON CONFLICT(source_block_id) DO NOTHING", tuple(fields.values()))
                existing = _decode_block(conn.execute("SELECT * FROM source_blocks WHERE source_block_id=?",
                                                      (block.source_block_id,)).fetchone())
                _require(existing == block, "source_identity_conflict")
                conn.execute("INSERT INTO build_source_blocks VALUES (?,?,?)",
                             (build_id, block.source_block_id, block.ordinal))
            for ordinal, segment in enumerate(assets.segments):
                conn.execute("INSERT INTO source_segments VALUES (?,?,?)", (build_id, segment.segment_id, ordinal))
                for index, span in enumerate(segment.spans):
                    conn.execute("INSERT INTO source_spans VALUES (?,?,?,?,?,?,?,?,?)",
                                 (build_id, segment.segment_id, index, span.source_block_id, span.snapshot_hash,
                                  span.start_offset, span.end_offset, span.quote_hash, span.offset_unit))
            conn.execute("UPDATE index_builds SET assets_hash=? WHERE build_id=?", (digest, build_id))
            self._load(conn, self._get(conn, build_id))

    def _load(self, conn, build: IndexBuild) -> SourceAssets:
        _require(build.assets_hash is not None, "assets_not_saved")
        rows = conn.execute("""SELECT s.* FROM source_blocks s JOIN build_source_blocks bs
            ON bs.source_block_id=s.source_block_id WHERE bs.build_id=? ORDER BY bs.ordinal""",
                            (build.build_id,)).fetchall()
        blocks = tuple(_decode_block(r) for r in rows)
        links = conn.execute("SELECT source_block_id,ordinal FROM build_source_blocks WHERE build_id=? ORDER BY ordinal",
                             (build.build_id,)).fetchall()
        _require([(r["source_block_id"], r["ordinal"]) for r in links] ==
                 [(b.source_block_id, b.ordinal) for b in blocks], "corrupt_block_links")
        segments = []
        for ordinal, row in enumerate(conn.execute(
                "SELECT * FROM source_segments WHERE build_id=? ORDER BY ordinal", (build.build_id,))):
            _require(row["ordinal"] == ordinal, "corrupt_segment_order")
            spans = []
            for index, r in enumerate(conn.execute("""SELECT * FROM source_spans
                    WHERE build_id=? AND segment_id=? ORDER BY span_index""", (build.build_id, row["segment_id"]))):
                fields = dict(r)
                _require(fields.pop("span_index") == index, "corrupt_span_order")
                fields.pop("build_id")
                fields.pop("segment_id")
                spans.append(SourceSpan(**fields))
            segments.append(SourceSegment(row["segment_id"], tuple(spans)))
        assets = _assets(blocks, segments, build)
        _require(_assets_hash(assets) == build.assets_hash, "assets_hash_mismatch")
        return assets

    def load_assets(self, build_id: str) -> SourceAssets:
        """Consistent read transaction; validate every object, order and full manifest."""
        try:
            with self._transaction() as conn:
                return self._load(conn, self._get(conn, build_id))
        except (sqlite3.DatabaseError, TypeError, KeyError, UnicodeError) as exc:
            raise SourceStoreError(f"source_read_failed: {exc}") from exc

    def transition(self, build_id: str, target: str, *, error_code: str = "",
                   error_message: str = "") -> IndexBuild:
        """ready verifies source assets here, under the same writer lock as status change.

        In 4.5-2A ready is NOT evidence of a built or active vector index.
        """
        with self._transaction(write=True) as conn:
            build = self._get(conn, build_id)
            _require(target in _TRANSITIONS[build.build_status], "illegal_build_status_transition")
            if target == "failed":
                _require(isinstance(error_code, str) and bool(error_code.strip()) and
                         isinstance(error_message, str) and bool(error_message.strip()), "failure_reason_required")
            else:
                _require(error_code == "" and error_message == "", "unexpected_failure_reason")
            started = _now() if target == "building" else build.started_at
            finished = _now() if target in ("ready", "failed") else None
            proof, validated_at = None, None
            if target == "ready":
                proof = _assets_hash(self._load(conn, build))
                validated_at = _now()
            conn.execute("""UPDATE index_builds SET build_status=?,started_at=?,finished_at=?,
                error_code=?,error_message=?,validated_assets_hash=?,validated_at=? WHERE build_id=?""",
                         (target, started, finished, error_code, error_message, proof, validated_at, build_id))
            return self._get(conn, build_id)
