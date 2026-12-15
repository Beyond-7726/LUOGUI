"""R2-3 native adapter restricted to explicitly allocated synthetic laboratories.

No default path, production registration, legacy adoption, model, retry or cleanup.
"""
from __future__ import annotations
from dataclasses import asdict, dataclass
import importlib.metadata
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from types import MappingProxyType
from uuid import UUID, uuid4

from luojia.store_contracts import BackendProfile, StoreDescriptor, preflight
from luojia.managed_vector_contracts import BUILD_PROFILE, IDENTITY_KEYS, business_metadata


class NativeFactoryError(RuntimeError):
    pass


NATIVE_PROFILE = BackendProfile(provider="chroma", backend_version="1.5.9", profile_version="r2-native-isolated-v1")


@dataclass(frozen=True, slots=True)
class IsolatedNativeScope:
    root: Path
    nonce: str
    library_id: UUID
    profile: BackendProfile

    @classmethod
    def allocate(cls, temporary_parent, *, profile=NATIVE_PROFILE):
        parent = Path(temporary_parent).resolve()
        if parent != Path(tempfile.gettempdir()).resolve():
            raise NativeFactoryError("explicit_system_temporary_parent_required")
        # Validate before mkdir, including a Chinese TEMP account name.
        root = parent / ("R2N_" + uuid4().hex[:12])
        library = uuid4()
        preflight(StoreDescriptor.new_managed(root / "v", library_id=library, profile=profile))
        root.mkdir(exist_ok=False)
        scope = cls(root, uuid4().hex, library, profile)
        with (root / "scope.json").open("x", encoding="utf8") as file:
            json.dump(scope.spec(), file)
        return scope

    def spec(self):
        return {"root": str(self.root), "nonce": self.nonce, "library_id": str(self.library_id),
                "profile": asdict(self.profile)}

    @classmethod
    def load(cls, spec):
        scope = cls(Path(spec["root"]), spec["nonce"], UUID(spec["library_id"]), BackendProfile(**spec["profile"]))
        scope.verify()
        return scope

    def verify(self):
        if self.root.parent.resolve() != Path(tempfile.gettempdir()).resolve() or not re.fullmatch(r"R2N_[0-9a-f]{12}", self.root.name):
            raise NativeFactoryError("not_an_isolated_scope")
        if not re.fullmatch(r"[0-9a-f]{32}", self.nonce):
            raise NativeFactoryError("invalid_scope_nonce")
        preflight(self.descriptor())
        if json.loads((self.root / "scope.json").read_text(encoding="utf8")) != self.spec():
            raise NativeFactoryError("scope_marker_mismatch")

    def descriptor(self, store_uuid=None):
        identifier = uuid4() if store_uuid is None else UUID(str(store_uuid))
        approved = self.root / "v"
        return StoreDescriptor("managed-v2", approved / "s" / identifier.hex, approved,
                               self.library_id, identifier, self.profile)


class _StoreLock:
    def __init__(self, path):
        if os.name != "nt":
            raise NativeFactoryError("windows_lock_required")
        import msvcrt
        self._file = path.open("a+b")
        try:
            if self._file.tell() == 0:
                self._file.write(b"0"); self._file.flush()
            self._file.seek(0)
            msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
        except BaseException:
            self._file.close()
            raise

    def release(self):
        import msvcrt
        self._file.seek(0)
        msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
        self._file.close()


def _plain(value):
    if hasattr(value, "tolist"):
        value = value.tolist()
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


class _NativeAdapter:
    operation_modes = MappingProxyType({"create_collection": "write", "add": "write", "delete_collection": "write",
                                       "get": "read", "query": "read", "configuration": "read", "count": "read", "snapshot": "read"})

    def __init__(self, raw, lock, descriptor, record):
        self._raw, self._lock, self._descriptor, self._record = raw, lock, descriptor, record
        self._closed = False

    def _metadata(self):
        return {"hnsw:space": "cosine", "r2_identity": self._descriptor.identity,
                "r2_profile": self._descriptor.profile.fingerprint}

    def _business_enabled(self):
        return self._descriptor.profile.profile_version == BUILD_PROFILE.profile_version

    def _collection(self, name):
        if self._closed:
            raise NativeFactoryError("adapter_closed")
        collection = self._raw.get_collection(name=name, embedding_function=None)
        if self._business_enabled():
            if not isinstance(collection.metadata, dict) or any(collection.metadata.get(k) != v for k,v in self._metadata().items()):
                raise NativeFactoryError("collection_identity_mismatch")
            try:
                business_metadata({k:v for k,v in collection.metadata.items() if k not in IDENTITY_KEYS})
            except ValueError as exc:
                raise NativeFactoryError("invalid_collection_business_metadata") from exc
        elif collection.metadata != self._metadata():
            raise NativeFactoryError("collection_identity_mismatch")
        if collection.configuration.get("hnsw", {}).get("space") != "cosine":
            raise NativeFactoryError("actual_metric_mismatch")
        config = collection.configuration["hnsw"]
        if config.get("sync_threshold") != self._descriptor.profile.sync_threshold:
            raise NativeFactoryError("actual_sync_threshold_mismatch")
        # Chroma 1.5.9 may omit batch_size in the public configuration response.
        # An absent field is unknown, never replaced with our requested value.
        if "batch_size" in config and config["batch_size"] != self._descriptor.profile.batch_size:
            raise NativeFactoryError("actual_batch_size_mismatch")
        return collection

    def create_collection(self, name, metadata=None):
        p = self._descriptor.profile
        if metadata is not None and not self._business_enabled():
            raise NativeFactoryError("business_metadata_profile_required")
        extra = business_metadata(metadata)
        self._raw.create_collection(name=name, metadata={**extra, **self._metadata()}, embedding_function=None,
                                    configuration={"hnsw": {"space": "cosine", "batch_size": p.batch_size,
                                                             "sync_threshold": p.sync_threshold}})
        return self.configuration(name)

    def configuration(self, name):
        return _plain(self._collection(name).configuration)

    def add(self, name, ids, embeddings, documents, metadatas=None):
        options = {}
        if metadatas is not None:
            if not self._business_enabled():
                raise NativeFactoryError("business_metadata_profile_required")
            if not isinstance(metadatas, (list,tuple)) or len(metadatas) != len(ids) or any(type(m) is not dict or not m for m in metadatas):
                raise NativeFactoryError("invalid_record_metadata")
            options["metadatas"] = [business_metadata(m) for m in metadatas]
        self._collection(name).add(ids=ids, embeddings=embeddings, documents=documents, **options)
        return self.count(name)

    def get(self, name):
        return _plain(self._collection(name).get(include=["embeddings", "documents", "metadatas"]))

    def query(self, name, embeddings, top_k=1):
        return _plain(self._collection(name).query(query_embeddings=embeddings, n_results=top_k,
                                                  include=["documents", "metadatas", "distances"] if self._business_enabled() else ["documents", "distances"]))

    def snapshot(self, name):
        collection = self._collection(name)
        config = collection.configuration
        batch = config["hnsw"].get("batch_size")
        return _plain({"metadata": {k:v for k,v in collection.metadata.items() if k not in IDENTITY_KEYS},
            "count": collection.count(), "data": collection.get(include=["documents", "metadatas", "embeddings"]),
            "configuration": config, "profile_observation": {"batch_size_requested": self._descriptor.profile.batch_size,
                "batch_size_observed": batch, "batch_size_verified": batch is not None,
                "sync_threshold_observed": config["hnsw"]["sync_threshold"]}})

    def count(self, name):
        return self._collection(name).count()

    def delete_collection(self, name):
        self._collection(name)
        self._raw.delete_collection(name)
        return {"deleted": name}

    def close(self):
        if self._closed:
            return
        self._record("close_called", self._descriptor)
        # No private System.stop, reset, GC or pretend-close fallback.
        self._raw.close()
        self._lock.release()
        self._closed = True
        self._raw = None
        self._record("close_returned", self._descriptor)


class NativeChromaFactory:
    kind = "native-isolated"

    def __init__(self, scope: IsolatedNativeScope):
        scope.verify()
        self.scope = scope
        self.events = []
        self._event_lock = threading.Lock()
        self._retained_locks = []  # A failed native construction is quarantined, not retried.

    def _record(self, operation, descriptor):
        with self._event_lock:
            self.events.append({"operation": operation, "identity": descriptor.identity,
                                "path": str(descriptor.physical_root), "pid": os.getpid(), "time": time.time()})

    def validate_descriptor(self, descriptor):
        self.scope.verify()
        if descriptor.identity_version != "managed-v2" or descriptor.library_id != self.scope.library_id:
            raise NativeFactoryError("scope_identity_mismatch")
        if descriptor.approved_root != self.scope.root / "v" or descriptor.profile != self.scope.profile:
            raise NativeFactoryError("scope_profile_or_path_mismatch")
        if descriptor.profile.provider != "chroma" or descriptor.profile.backend_version != "1.5.9":
            raise NativeFactoryError("unsupported_native_profile")
        preflight(descriptor)

    def settings_for(self, descriptor, path):
        self.validate_descriptor(descriptor)
        result = descriptor.profile.mock_settings(path)
        result.update(is_persistent=True, library_id=str(descriptor.library_id), store_uuid=str(descriptor.store_uuid),
                      scope_nonce=self.scope.nonce)
        return result

    def create(self, path, settings):
        descriptor = self.scope.descriptor(settings["store_uuid"])
        self.validate_descriptor(descriptor)
        if Path(path).resolve() != descriptor.physical_root.resolve() or settings != self.settings_for(descriptor, path):
            raise NativeFactoryError("factory_binding_mismatch")
        if importlib.metadata.version("chromadb") != descriptor.profile.backend_version:
            raise NativeFactoryError("installed_version_mismatch")
        import chromadb
        from chromadb.api.client import Client
        from chromadb.api.shared_system_client import SharedSystemClient
        from chromadb.config import Settings
        if not callable(getattr(Client, "close", None)):
            raise NativeFactoryError("public_close_unavailable")
        systems = getattr(SharedSystemClient, "_identifier_to_system", None)
        if not isinstance(systems, dict):
            raise NativeFactoryError("system_ownership_check_unavailable")
        if any(Path(str(key)).resolve() == descriptor.physical_root.resolve() for key in systems):
            raise NativeFactoryError("unmanaged_system_already_open")
        lock = _StoreLock(self.scope.root / ("lock-" + descriptor.store_uuid.hex))
        try:
            marker = descriptor.physical_root / "r2-store.json"
            expected = {"identity": descriptor.identity, "profile": descriptor.profile.fingerprint,
                        "scope_nonce": self.scope.nonce}
            if descriptor.physical_root.exists():
                if not marker.is_file() or json.loads(marker.read_text(encoding="utf8")) != expected:
                    raise NativeFactoryError("store_marker_mismatch")
            else:
                descriptor.physical_root.mkdir(parents=True, exist_ok=False)
                with marker.open("x", encoding="utf8") as file:
                    json.dump(expected, file)
            preflight(descriptor)
            # Fresh Settings for every root; no app singleton or shared mutable object.
            raw = chromadb.PersistentClient(path=str(descriptor.physical_root.resolve()),
                                            settings=Settings(anonymized_telemetry=False, allow_reset=False),
                                            tenant=descriptor.profile.tenant, database=descriptor.profile.database)
            if not callable(getattr(raw, "close", None)):
                raise NativeFactoryError("instance_close_unavailable")
            adapter = _NativeAdapter(raw, lock, descriptor, self._record)
            self._record("created", descriptor)
            return adapter
        except BaseException:
            self._retained_locks.append(lock)
            raise
