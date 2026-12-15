"""R2-1: immutable identities and read-only path preflight. Never creates storage."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID, uuid4


class StoreContractError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _require(condition, code):
    if not condition:
        raise StoreContractError(code)


@dataclass(frozen=True, slots=True)
class BackendProfile:
    provider: str = "mock"
    backend_version: str = "mock-v1"
    profile_version: str = "r2-mock-v1"
    metric: str = "cosine"
    batch_size: int = 2
    sync_threshold: int = 1
    tenant: str = "default_tenant"
    database: str = "default_database"

    def __post_init__(self):
        for name in ("provider", "backend_version", "profile_version", "tenant", "database"):
            value = getattr(self, name)
            _require(isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", value)), "invalid_profile")
        _require(self.metric == "cosine", "unsupported_metric")
        _require(type(self.batch_size) is int and self.batch_size > 0, "invalid_batch_size")
        _require(type(self.sync_threshold) is int and self.sync_threshold > 0, "invalid_sync_threshold")

    @property
    def fingerprint(self):
        data = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()

    def mock_settings(self, path: Path):
        # A fresh nested object for every Client; immutable profile never changes.
        return {**asdict(self), "persist_directory": str(path), "is_persistent": False,
                "anonymized_telemetry": False, "allow_reset": False,
                "hnsw": {"space": self.metric, "batch_size": self.batch_size,
                         "sync_threshold": self.sync_threshold}}


@dataclass(frozen=True, slots=True)
class PathPolicy:
    max_root_units: int = 120
    max_native_units: int = 220
    native_filename_reserve: int = 32

    def __post_init__(self):
        _require(all(type(x) is int and x > 0 for x in
                     (self.max_root_units, self.max_native_units, self.native_filename_reserve)), "invalid_path_policy")
        _require(self.max_root_units <= 120 and self.max_native_units <= 220
                 and self.native_filename_reserve >= 32, "unsafe_path_policy")


def utf16_units(text):
    return len(str(text).encode("utf-16-le")) // 2


def _lexical_path(path):
    try:
        text = os.fspath(path)
    except TypeError as exc:
        raise StoreContractError("invalid_path") from exc
    _require(isinstance(text, str) and bool(text) and text == text.strip(), "invalid_path")
    _require(all(32 <= ord(c) < 127 for c in text), "non_ascii_or_control_path")
    _require(not text.startswith(("\\\\", "//", "\\?", "\\.")), "network_or_device_path")
    target = Path(text)
    _require(target.is_absolute(), "absolute_path_required")
    _require(".." not in target.parts, "parent_traversal")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    for part in target.parts[1:]:
        _require(not any(c in part for c in '<>:"|?*') and not part.endswith((" ", ".")), "unsafe_path_component")
        _require(part.split(".")[0].upper() not in reserved, "reserved_path_component")
    return target


def _is_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _ancestors(path):
    nearest = None
    for node in [*reversed(path.parents), path]:
        try:
            info = node.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise StoreContractError("path_inspection_failed") from exc
        _require(not _is_reparse(info), "reparse_path_rejected")
        _require(stat.S_ISDIR(info.st_mode), "directory_required")
        nearest = (node, info)
    _require(nearest is not None, "existing_parent_required")
    return nearest


def _fixed_volume(path):
    if os.name != "nt":
        raise StoreContractError("unsupported_filesystem_profile")
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    api.GetDriveTypeW.restype = wintypes.UINT
    return api.GetDriveTypeW(str(path.anchor)) == 3


def _directory_access(path):
    if os.name != "nt":
        return os.access(path, os.R_OK | os.W_OK | os.X_OK, effective_ids=True)
    # OPEN_EXISTING directory handle checks effective access without writing a
    # probe file or creating any directory. This is a point-in-time permission check.
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    handle = api.CreateFileW(str(path), 0xA7, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        return False
    api.CloseHandle(handle)
    return True


@dataclass(frozen=True, slots=True)
class StoreDescriptor:
    identity_version: str
    physical_root: Path
    approved_root: Path | None = None
    library_id: UUID | None = None
    store_uuid: UUID | None = None
    profile: BackendProfile = BackendProfile()

    def __post_init__(self):
        _require(isinstance(self.profile, BackendProfile), "invalid_profile")
        if self.identity_version == "legacy-v1":
            _require(self.approved_root is None and self.library_id is None and self.store_uuid is None,
                     "legacy_identity_fields_conflict")
            # Exactly the existing BuildVectorStore rule, including relative paths.
            object.__setattr__(self, "physical_root", Path(self.physical_root).resolve())
        elif self.identity_version == "managed-v2":
            _require(isinstance(self.library_id, UUID) and isinstance(self.store_uuid, UUID), "uuid_required")
            _require(self.approved_root is not None, "approved_root_required")
            root = _lexical_path(self.approved_root)
            target = _lexical_path(self.physical_root)
            _require(target == root / "s" / self.store_uuid.hex, "managed_layout_mismatch")
            # Do not resolve symlinks before the read-only ancestor inspection.
            object.__setattr__(self, "approved_root", root)
            object.__setattr__(self, "physical_root", target)
        else:
            raise StoreContractError("unknown_identity_version")

    @classmethod
    def legacy(cls, path, *, expected_identity=None):
        descriptor = cls("legacy-v1", Path(path))
        if expected_identity is not None:
            _require(expected_identity == descriptor.identity, "legacy_identity_mismatch")
        return descriptor

    @classmethod
    def new_managed(cls, approved_root, *, library_id, profile=BackendProfile()):
        root = _lexical_path(approved_root)
        identifier = uuid4()
        return cls("managed-v2", root / "s" / identifier.hex, root, library_id, identifier, profile)

    @property
    def identity(self):
        if self.identity_version == "legacy-v1":
            return str(self.physical_root).casefold()
        return f"store-v2:{self.library_id}:{self.store_uuid}"


@dataclass(frozen=True, slots=True)
class PathInspection:
    physical_root: Path
    existing_parent: Path
    parent_identity: tuple[int, int]
    projected_native_units: int


def preflight(descriptor: StoreDescriptor, *, policy=PathPolicy(), forbidden_roots=()):
    """Read-only preflight, not creation authorization or an atomic filesystem lock.

    No mkdir, registry, marker, Chroma, database, settings write or TEMP fallback.
    Legacy descriptors represent compatibility only; they do not authorize opening.
    """
    _require(isinstance(descriptor, StoreDescriptor) and descriptor.identity_version == "managed-v2",
             "managed_descriptor_required")
    root = _lexical_path(descriptor.approved_root)
    target = _lexical_path(descriptor.physical_root)
    _require(utf16_units(root) <= policy.max_root_units, "root_path_too_long")
    projected = target / ("f" * 8 + "-" + "f" * 4 + "-" + "f" * 4 + "-" + "f" * 4 + "-" + "f" * 12) / ("x" * policy.native_filename_reserve)
    units = utf16_units(projected)
    _require(units <= policy.max_native_units, "native_path_too_long")
    parent, info = _ancestors(target)
    canonical = target.resolve()
    _require(_fixed_volume(canonical), "fixed_local_volume_required")
    for forbidden in forbidden_roots:
        protected = Path(forbidden).resolve()
        _require(not canonical.is_relative_to(protected) and not protected.is_relative_to(canonical),
                 "protected_path_overlap")
    _require(_directory_access(parent), "directory_access_denied")
    return PathInspection(canonical, parent, (info.st_dev, info.st_ino), units)
