"""Ownership and leases: Mock by default; native requires explicit isolated opt-in."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import math
import os
import re
import threading
import time
from uuid import uuid4

from luojia.store_contracts import StoreDescriptor, preflight


class ClientManagerError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class ClientState(str, Enum):
    OPENING = "OPENING"
    OPEN = "OPEN"
    DRAINING = "DRAINING"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    BROKEN = "BROKEN"


@dataclass(frozen=True, slots=True)
class ClientSnapshot:
    identity: str
    generation: str
    state: ClientState
    owner_count: int
    active_lease_count: int
    error_code: str | None
    error_type: str | None


@dataclass
class _Entry:
    descriptor: StoreDescriptor
    path_key: str
    generation: str = field(default_factory=lambda: uuid4().hex)
    state: ClientState = ClientState.OPENING
    client: object = None
    owners: set = field(default_factory=set)
    leases: dict = field(default_factory=dict)
    waiting_writers: int = 0
    error_code: str | None = None
    error_type: str | None = None


def _deadline(timeout):
    if timeout is None:
        return None
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ClientManagerError("invalid_timeout")
    return time.monotonic() + timeout


class VectorClientManager:
    def __init__(self, factory, *, max_clients=4, max_read_leases=8, pid_provider=os.getpid, allow_native=False):
        kind = getattr(factory, "kind", None)
        native = allow_native and kind == "native-isolated"
        if (kind != "mock" and not native) or not callable(getattr(factory, "create", None)):
            raise ClientManagerError("explicit_mock_factory_required")
        if native and (not callable(getattr(factory, "validate_descriptor", None))
                       or not callable(getattr(factory, "settings_for", None))):
            raise ClientManagerError("isolated_native_contract_required")
        if any(type(x) is not int or x < 1 for x in (max_clients, max_read_leases)):
            raise ClientManagerError("invalid_limits")
        self._factory = factory
        self._native = native
        self._pid_provider, self._pid = pid_provider, pid_provider()
        self._max_clients, self._max_read_leases = max_clients, max_read_leases
        self._condition = threading.Condition(threading.RLock())
        self._entries, self._paths = {}, {}

    def _check_pid(self):
        # Before taking any inherited lock; a forked child must not deadlock on it.
        if self._pid_provider() != self._pid:
            raise ClientManagerError("pid_mismatch")

    def _snapshot(self, entry):
        return ClientSnapshot(entry.descriptor.identity, entry.generation, entry.state,
                              len(entry.owners), len(entry.leases), entry.error_code, entry.error_type)

    def snapshot(self, identity):
        self._check_pid()
        with self._condition:
            return self._snapshot(self._entries[identity])

    def _wait(self, deadline, cancel_event=None):
        if cancel_event is not None and cancel_event.is_set():
            raise ClientManagerError("cancelled")
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise ClientManagerError("timed_out")
        self._condition.wait(.02 if remaining is None else min(.02, remaining))

    def _request_close(self, entry):
        if entry.state == ClientState.OPEN and not entry.owners:
            entry.state = ClientState.DRAINING
        if entry.state == ClientState.DRAINING and not entry.leases:
            entry.state = ClientState.CLOSING
            self._condition.notify_all()
            return entry.client
        self._condition.notify_all()
        return None

    def _close_client(self, entry, client):
        # Always outside the global lock. CLOSING remains registered throughout.
        try:
            client.close()
        except BaseException as exc:
            with self._condition:
                entry.state, entry.error_code, entry.error_type = ClientState.BROKEN, "close_failed", type(exc).__name__
                self._condition.notify_all()
            if not isinstance(exc, Exception):
                raise
            raise ClientManagerError("close_failed") from exc
        with self._condition:
            entry.client = None
            entry.state = ClientState.CLOSED
            self._condition.notify_all()

    def open(self, descriptor, *, timeout=None, cancel_event=None, forbidden_roots=()):
        self._check_pid()
        deadline = _deadline(timeout)
        if not isinstance(descriptor, StoreDescriptor):
            raise ClientManagerError("invalid_descriptor")
        if cancel_event is not None and cancel_event.is_set():
            raise ClientManagerError("cancelled")
        if descriptor.profile.provider != ("chroma" if self._native else "mock"):
            raise ClientManagerError("native_profile_required" if self._native else "mock_profile_required")
        inspection = preflight(descriptor, forbidden_roots=forbidden_roots)
        if self._native:
            self._factory.validate_descriptor(descriptor)
        path_key = str(inspection.physical_root)
        if os.name == "nt":
            path_key = path_key.casefold()
        token = uuid4().hex
        with self._condition:
            if cancel_event is not None and cancel_event.is_set():
                raise ClientManagerError("cancelled")
            if deadline is not None and time.monotonic() >= deadline:
                raise ClientManagerError("timed_out")
            identity = descriptor.identity
            if path_key in self._paths and self._paths[path_key] != identity:
                raise ClientManagerError("physical_path_identity_conflict")
            entry = self._entries.get(identity)
            if entry and (entry.descriptor != descriptor or entry.path_key != path_key):
                raise ClientManagerError("store_binding_conflict")
            if entry and entry.state not in (ClientState.OPENING, ClientState.OPEN, ClientState.CLOSED):
                raise ClientManagerError("store_not_openable")
            creator = entry is None or entry.state == ClientState.CLOSED
            if creator:
                count = sum(e.state != ClientState.CLOSED for e in self._entries.values())
                if count >= self._max_clients:
                    raise ClientManagerError("client_limit")
                entry = _Entry(descriptor, path_key)
                self._entries[identity] = entry
                self._paths[path_key] = identity
            entry.owners.add(token)  # Pending OPENING requests reserve their ownership.
        issued = False
        try:
            if creator:
                try:
                    settings = (self._factory.settings_for(descriptor, inspection.physical_root) if self._native
                                else descriptor.profile.mock_settings(inspection.physical_root))
                    client = self._factory.create(inspection.physical_root, settings)
                    if client is None or not callable(getattr(client, "close", None)):
                        raise TypeError("factory must return a closeable mock client")
                except BaseException as exc:
                    with self._condition:
                        entry.state, entry.error_code, entry.error_type = ClientState.BROKEN, "factory_failed", type(exc).__name__
                        entry.owners.clear()
                        self._condition.notify_all()
                    if not isinstance(exc, Exception):
                        raise
                    raise ClientManagerError("factory_failed") from exc
                with self._condition:
                    entry.client, entry.state = client, ClientState.OPEN
                    self._condition.notify_all()
            with self._condition:
                while entry.state == ClientState.OPENING:
                    self._wait(deadline, cancel_event)
                if cancel_event is not None and cancel_event.is_set():
                    raise ClientManagerError("cancelled")
                if deadline is not None and time.monotonic() >= deadline:
                    raise ClientManagerError("timed_out")
                if entry.state != ClientState.OPEN:
                    raise ClientManagerError(entry.error_code or "store_not_openable")
                issued = True
                return StoreHandle(self, entry, token)
        finally:
            if not issued:
                self._release_owner(entry, token)

    def _release_owner(self, entry, token):
        self._check_pid()
        with self._condition:
            entry.owners.discard(token)
            client = self._request_close(entry)
        if client is not None:
            self._close_client(entry, client)
        with self._condition:
            return self._snapshot(entry)

    def _wait_closed(self, entry, timeout):
        self._check_pid()
        deadline = _deadline(timeout)
        with self._condition:
            while entry.state not in (ClientState.CLOSED, ClientState.BROKEN):
                self._wait(deadline)
            if entry.state == ClientState.BROKEN:
                raise ClientManagerError(entry.error_code)
            return self._snapshot(entry)

    def _lease(self, entry, owner, mode, timeout, cancel_event):
        self._check_pid()
        deadline = _deadline(timeout)
        if mode not in ("read", "write"):
            raise ClientManagerError("invalid_access_mode")
        thread_id = threading.get_ident()
        with self._condition:
            if self._entries[entry.descriptor.identity] is not entry:
                raise ClientManagerError("stale_generation")
            if any(t == thread_id for _, t in entry.leases.values()):
                raise ClientManagerError("nested_lease_not_supported")
            entry.waiting_writers += int(mode == "write")
            try:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ClientManagerError("cancelled")
                    if owner not in entry.owners or entry.state != ClientState.OPEN:
                        raise ClientManagerError("owner_or_store_closed")
                    allowed = not entry.leases if mode == "write" else (
                        not entry.waiting_writers and len(entry.leases) < self._max_read_leases
                        and all(m == "read" for m, _ in entry.leases.values()))
                    if allowed:
                        token = uuid4().hex
                        entry.leases[token] = (mode, thread_id)
                        return OperationLease(self, entry, token, thread_id, cancel_event)
                    self._wait(deadline, cancel_event)
            finally:
                entry.waiting_writers -= int(mode == "write")
                self._condition.notify_all()

    def _release_lease(self, entry, token, thread_id):
        self._check_pid()
        if threading.get_ident() != thread_id:
            raise ClientManagerError("lease_thread_mismatch")
        with self._condition:
            entry.leases.pop(token, None)
            client = self._request_close(entry)
        if client is not None:
            self._close_client(entry, client)


class StoreHandle:
    def __init__(self, manager, entry, token):
        self._manager, self._entry, self._token = manager, entry, token

    @property
    def generation(self):
        self._manager._check_pid()
        return self._entry.generation

    def lease(self, *, mode="read", timeout=None, cancel_event=None):
        return self._manager._lease(self._entry, self._token, mode, timeout, cancel_event)

    def close(self, *, wait=False, timeout=None):
        self._manager._check_pid()
        _deadline(timeout)  # Validate before releasing ownership.
        result = self._manager._release_owner(self._entry, self._token)
        return self.wait_closed(timeout=timeout) if wait else result

    def wait_closed(self, *, timeout=None):
        return self._manager._wait_closed(self._entry, timeout)

    def __enter__(self):
        self._manager._check_pid()
        return self

    def __exit__(self, *args):
        self.close()


class OperationLease:
    def __init__(self, manager, entry, token, thread_id, cancel_event):
        self._manager, self._entry = manager, entry
        self._token, self._thread = token, thread_id
        self._cancel_event = cancel_event

    def call(self, method, *args, **kwargs):
        self._manager._check_pid()
        if threading.get_ident() != self._thread:
            raise ClientManagerError("lease_thread_mismatch")
        if not isinstance(method, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", method) or method == "close":
            raise ClientManagerError("unsafe_client_method")
        with self._manager._condition:
            if self._token not in self._entry.leases:
                raise ClientManagerError("lease_released")
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise ClientManagerError("cancelled")
            client = self._entry.client
            if self._manager._native:
                required = client.operation_modes.get(method)
                if required is None:
                    raise ClientManagerError("unsafe_client_method")
                if required == "write" and self._entry.leases[self._token][0] != "write":
                    raise ClientManagerError("write_lease_required")
        result = getattr(client, method)(*args, **kwargs)
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise ClientManagerError("cancelled_after_dispatch")
        # Mock foundation exposes copied JSON data, never raw Client/Collection/
        # lazy iterators. A native adapter is deliberately outside this stage.
        try:
            return json.loads(json.dumps(result, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise ClientManagerError("unsafe_client_result") from exc

    def release(self):
        self._manager._release_lease(self._entry, self._token, self._thread)

    def __enter__(self):
        self._manager._check_pid()
        return self

    def __exit__(self, *args):
        self.release()
