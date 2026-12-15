"""Explicit-path, build-isolated Chroma adapter; receives vectors, never embeds."""

from __future__ import annotations

import json
import math
import struct
import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path

from luojia.sources import text_hash
from luojia.vector_store import VectorStore


class VersionError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise VersionError(message)


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, slots=True)
class EmbeddingSpace:
    provider: str
    endpoint_id: str  # Credential-free deployment identifier, not an API key.
    model: str
    dimension: int
    preprocessing_version: str
    model_revision: str

    def fingerprint(self) -> str:
        require(type(self.dimension) is int and self.dimension > 0, "invalid embedding dimension")
        require(all(isinstance(v, str) and v.strip() for k, v in asdict(self).items() if k != "dimension"),
                "embedding space identity must be explicit")
        return text_hash(canonical(["embedding-space-v1", "cosine-f32-direction-v1", asdict(self)]))


def vector_values(values, dimension):
    require(len(values) == dimension, "vector dimension mismatch")
    require(all(type(v) in (int, float) and math.isfinite(v) for v in values), "nonfinite or invalid vector")
    try:
        result = [struct.unpack("!f", struct.pack("!f", v))[0] for v in values]
    except (OverflowError, struct.error) as exc:
        raise VersionError("vector exceeds float32 range") from exc
    require(all(math.isfinite(v) for v in result) and any(v != 0 for v in result), "invalid zero vector")
    return result


def embedding_hash(values) -> str:
    return hashlib.sha256(b"".join(struct.pack("!f", v) for v in values)).hexdigest()


def same_cosine_vector(actual, expected):
    # Chroma's cosine HNSW may return normalized float32 vectors on get().
    # Compare direction explicitly; retain exact transmitted values/hash in SQL.
    def unit(values):
        norm = math.sqrt(sum(v*v for v in values))
        return [v / norm for v in values]
    return all(math.isclose(a, b, rel_tol=1e-5, abs_tol=1e-6)
               for a, b in zip(unit(actual), unit(expected)))


def build_collection(build_id):
    return "luojia_build_" + text_hash(build_id)[:40]


def vector_id(build_id, segment_id):
    return "bv1-" + text_hash(canonical([build_id, segment_id]))


@dataclass(frozen=True, slots=True)
class VectorRecord:
    vector_id: str
    content: str
    embedding: tuple[float, ...]
    metadata: dict


class BuildVectorStore:
    def __init__(self, path: Path | str):
        # No default path: callers must explicitly select the prototype store.
        self.path = Path(path).resolve()
        self._store = VectorStore(self.path)

    @property
    def identity(self):
        return str(self.path).casefold()

    def create(self, collection, metadata, records):
        # create_collection deliberately refuses an existing name; no upsert/clear.
        target = self._store.client.create_collection(name=collection, metadata=metadata, embedding_function=None)
        target.add(ids=[r.vector_id for r in records], documents=[r.content for r in records],
                   embeddings=[list(r.embedding) for r in records], metadatas=[r.metadata for r in records])

    def read(self, collection):
        target = self._store.client.get_collection(name=collection, embedding_function=None)
        data = target.get(include=["documents", "metadatas", "embeddings"])
        ids, docs, metas, vectors = data["ids"], data["documents"], data["metadatas"], data["embeddings"]
        require(len(ids) == len(docs) == len(metas) == len(vectors), "invalid Chroma response lengths")
        records = tuple(VectorRecord(uid, docs[i], tuple(float(v) for v in vectors[i]), metas[i])
                        for i, uid in enumerate(ids))
        return dict(target.metadata or {}), target.count(), records

    def query(self, collection, embedding, top_k):
        target = self._store.client.get_collection(name=collection, embedding_function=None)
        data = target.query(query_embeddings=[embedding], n_results=top_k,
                            include=["documents", "metadatas", "distances"])
        return [(uid, data["documents"][0][i], data["metadatas"][0][i], data["distances"][0][i])
                for i, uid in enumerate(data["ids"][0])]
