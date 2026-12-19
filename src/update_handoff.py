"""Versioned, Qt-free update handoff. No installation or program-file replacement."""

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
import traceback
from uuid import uuid4

from .app_info import APP_VERSION
from .update_installation import InstallationError, identify_installation
from .update_limits import MAX_ARCHIVE_BYTES
from .update_manifest import verify_signed_manifest
from .update_process import (Channel, Native, ProcessHandle, ProcessIdentity, ProtocolError,
                             current_identity, pipe_channels, spawn_external, unique_object)
from .update_releases import MANIFEST_NAME, MAX_MANIFEST_BYTES, SIGNATURE_BYTES, SIGNATURE_NAME, archive_name, parse_version
from .update_storage import OperationLock, StorageError, UpdateStorage, default_root, plain, plain_chain


PROTOCOL = 1
REQUEST_NAME = "handoff.json"
MAX_REQUEST_BYTES = 16 * 1024
HANDSHAKE_SECONDS = 120
DECISION_SECONDS = 30
PARENT_EXIT_SECONDS = 60


@dataclass(frozen=True)
class HandoffResult:
    ok: bool
    code: str
    operation_id: str = ""
    notice: str = ""  # Local only, displayed after the installer releases its locks.


def error_code(error):
    diagnostic = getattr(error, "diagnostic", None)
    reason = getattr(error, "reason", None)
    code = getattr(error, "code", None) or getattr(diagnostic, "code", None) or getattr(reason, "code", None)
    return code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code) else "handoff_io_error"


class OperationLog:
    """Operation diagnostics; bounded fields and program/launch paths."""
    def __init__(self, root, operation_id, *, side="handoff"):
        if re.fullmatch(r"[0-9a-f]{32}", operation_id) is None:
            raise ProtocolError("invalid_protocol")
        self.directory = Path(root) / "logs"
        plain_chain(self.directory)
        self.directory.mkdir(exist_ok=True)
        self.path = self.directory / (operation_id + ".jsonl")
        self.side = side

    @classmethod
    def optional(cls, root, operation_id, *, side):
        try:
            return cls(root, operation_id, side=side)
        except Exception:
            return None

    @classmethod
    def for_startup(cls, request_path):
        try:
            path = Path(request_path).absolute()
            root = default_root()
            if path.name != REQUEST_NAME or path.parent.parent.resolve() != root.resolve():
                return None
            return cls.optional(root, path.parent.name, side="application")
        except Exception:
            return None

    def event(self, code, **fields):
        if not re.fullmatch(r"[a-z_]{1,64}", code):
            code = "handoff_io_error"
        stamp = time.time_ns()
        record = {"time": stamp // 1_000_000_000, "time_ms": stamp // 1_000_000,
                  "code": code, "side": self.side, "pid": os.getpid()}
        names = {"stage", "last_message", "mode", "reason", "component", "action", "location",
                 "result_code", "error_code", "state_error", "exception_type", "traceback", "relative_path"}
        numbers = {"process_pid", "launcher_pid", "process_exit_code", "launcher_exit_code",
                   "elapsed_ms", "sync_ms", "timeout_seconds", "winerror", "errno", "attempt", "max_attempts"}
        flags = {"process_running", "launcher_running", "stopped", "ok"}
        for key, value in fields.items():
            if value is None:
                continue
            if (key in numbers and type(value) is int) or (key in flags and type(value) is bool):
                record[key] = value
            elif key in names | {"executable", "cwd"} and type(value) is str and len(value) <= 32767 and not any(ord(c) < 32 for c in value):
                record[key] = value
            else:
                raise ValueError("Invalid diagnostic field")
        deadline = time.monotonic() + 2
        while True:
            try:
                lease = OperationLock(self.directory / (self.path.stem + ".lock"))
                break
            except StorageError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
        try:
            if self.path.exists():
                plain(self.path)
            with self.path.open("ab") as stream:
                stream.write((json.dumps(record) + "\n").encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            lease.unlock()

    def safe_event(self, code, *, error=None, **fields):
        try:
            if error is not None:
                chain, seen = [], set()
                cause = error
                while cause is not None and id(cause) not in seen and len(chain) < 8:
                    seen.add(id(cause))
                    chain.append(cause)
                    cause = cause.__cause__ or cause.__context__
                winerror = next((e.winerror for e in chain if getattr(e, "winerror", None) is not None), None)
                if winerror is None:
                    winerror = next((e.reason.winerror for e in chain
                        if getattr(getattr(e, "reason", None), "winerror", None) is not None), None)
                fields.update(exception_type=type(error).__name__, error_code=error_code(error),
                              winerror=winerror,
                              errno=next((e.errno for e in chain if getattr(e, "errno", None) is not None), None),
                              traceback="; ".join(f"{Path(frame.filename).name}:{frame.name}:{frame.lineno}"
                                  for frame in traceback.extract_tb(error.__traceback__)[-32:]))
            self.event(code, **fields)
        except Exception:
            pass  # Logging failure must never prevent lock/resource release.


def _absolute(value):
    if (type(value) is not str or not value or len(value) > 32767
            or any(ord(c) < 32 for c in value)):
        raise ProtocolError("invalid_protocol")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or path.drive == "":
        raise ProtocolError("invalid_protocol")
    return path


@dataclass(frozen=True)
class HandoffRequest:
    operation_id: str
    installation_id: str
    installation_path: Path
    current_version: str
    target_version: str
    storage_root: Path
    manifest_path: Path
    signature_path: Path
    archive_path: Path
    parent: ProcessIdentity
    helpers: tuple[ProcessIdentity, ...] = ()

    @property
    def directory(self):
        return self.storage_root / self.operation_id

    def encode(self):
        document = asdict(self)
        document["protocol"] = PROTOCOL
        for name in ("installation_path", "storage_root", "manifest_path", "signature_path", "archive_path"):
            document[name] = str(document[name])
        return (json.dumps(document, separators=(",", ":")) + "\n").encode("utf-8")

    @classmethod
    def read(cls, path):
        path = _absolute(str(path))
        plain_chain(path.parent)
        if plain(path).st_size > MAX_REQUEST_BYTES:
            raise ProtocolError("invalid_protocol")
        try:
            data = path.read_bytes()
            if len(data) > MAX_REQUEST_BYTES:
                raise ProtocolError("invalid_protocol")
            document = json.loads(data, object_pairs_hook=unique_object)
            fields = set(cls.__dataclass_fields__) | {"protocol"}
            if (type(document) is not dict or set(document) != fields
                    or type(document["protocol"]) is not int):
                raise ProtocolError("invalid_protocol")
            if document.pop("protocol") != PROTOCOL:
                raise ProtocolError("unsupported_protocol")
            if not isinstance(document["operation_id"], str) or re.fullmatch(r"[0-9a-f]{32}", document["operation_id"]) is None:
                raise ProtocolError("invalid_protocol")
            if not isinstance(document["installation_id"], str) or re.fullmatch(r"[0-9a-f]{64}", document["installation_id"]) is None:
                raise ProtocolError("invalid_protocol")
            for name in ("current_version", "target_version"):
                if str(parse_version(document[name])) != document[name]:
                    raise ProtocolError("invalid_version")
            if parse_version(document["target_version"]) <= parse_version(document["current_version"]):
                raise ProtocolError("invalid_version")
            for name in ("installation_path", "storage_root", "manifest_path", "signature_path", "archive_path"):
                document[name] = _absolute(document[name])
            document["parent"] = ProcessIdentity.parse(document["parent"])
            helpers = document["helpers"]
            if type(helpers) is not list or len(helpers) > 32:
                raise ProtocolError("invalid_process_identity")
            document["helpers"] = tuple(ProcessIdentity.parse(value) for value in helpers)
            if len({x.pid for x in (document["parent"], *document["helpers"])}) != 1 + len(helpers):
                raise ProtocolError("invalid_process_identity")
            request = cls(**document)
            if request.storage_root.resolve() != default_root().resolve():
                raise ProtocolError("unsafe_handoff_path")
            if path != request.directory / REQUEST_NAME:
                raise ProtocolError("unsafe_handoff_path")
            for name, expected in (("manifest_path", MANIFEST_NAME), ("signature_path", SIGNATURE_NAME),
                                   ("archive_path", archive_name(parse_version(request.target_version)))):
                if getattr(request, name) != request.directory / expected:
                    raise ProtocolError("unsafe_handoff_path")
            if request.storage_root.resolve().is_relative_to(request.installation_path.resolve()):
                raise ProtocolError("unsafe_handoff_path")
            return request
        except (KeyError, TypeError, ValueError, RecursionError, UnicodeError) as error:
            if isinstance(error, ProtocolError):
                raise
            raise ProtocolError("invalid_protocol") from error


def target_installation(request):
    # Startup clients may run a newer version; installation requires the source-version Updater.
    if request.current_version != APP_VERSION:
        raise ProtocolError("invalid_version")
    installation = identify_installation(executable=request.installation_path / "Stellaris Localizer.exe",
        frozen=True, bundle_directory=request.installation_path / "_internal")
    if (installation.mode != "portable" or installation.identity != request.installation_id
            or str(installation.directory) != str(request.installation_path)):
        raise ProtocolError("installation_changed")
    return installation


def signed_manifest(request):
    plain_chain(request.directory)
    if not 0 < plain(request.manifest_path).st_size <= MAX_MANIFEST_BYTES:
        raise ProtocolError("manifest_size")
    if plain(request.signature_path).st_size != SIGNATURE_BYTES:
        raise ProtocolError("invalid_signature")
    with request.manifest_path.open("rb") as stream:
        payload = stream.read(MAX_MANIFEST_BYTES + 1)
    with request.signature_path.open("rb") as stream:
        signature = stream.read(SIGNATURE_BYTES + 1)
    manifest = verify_signed_manifest(payload, signature)
    if str(manifest.version) != request.target_version:
        raise ProtocolError("release_mismatch")
    return manifest


def _copy_file(source, destination, maximum, cancelled):
    before = plain(source)
    if not 0 < before.st_size <= maximum:
        raise ProtocolError("size_limit")
    with source.open("rb") as incoming, destination.open("xb") as outgoing:
        opened = os.fstat(incoming.fileno())
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ProtocolError("handoff_source_changed")
        total = 0
        while data := incoming.read(1024 * 1024):
            if cancelled():
                raise ProtocolError("handoff_cancelled")
            total += len(data)
            if total > maximum:
                raise ProtocolError("size_limit")
            outgoing.write(data)
        outgoing.flush()
        os.fsync(outgoing.fileno())
        after = os.fstat(incoming.fileno())
        if total != before.st_size or (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            raise ProtocolError("handoff_source_changed")


def stage_handoff(prepared, installation, *, helpers=(), cancelled=lambda: False):
    """Independent copy in the SAME UpdateStorage root; source receipt is read-only.
    Caller keeps its download session alive until this bounded copy completes.
    """
    updater = installation.directory / "Updater.exe"
    try:
        plain(updater)
    except OSError as error:
        raise ProtocolError("updater_missing") from error
    storage = UpdateStorage(prepared.directory.parent.resolve())
    if storage.root.resolve().is_relative_to(installation.directory.resolve()):
        raise ProtocolError("unsafe_handoff_path")
    operation = storage.create(uuid4().hex, prepared.version)
    try:
        storage.handoff(operation)
        storage.ensure_space(prepared.manifest.archive.size_bytes)
        log = OperationLog(storage.root, operation.operation_id)
        deadline = time.monotonic() + HANDSHAKE_SECONDS
        stop = lambda: cancelled() or time.monotonic() >= deadline
        _copy_file(updater, operation.directory / "Updater.exe", MAX_ARCHIVE_BYTES, stop)
        for source, target, limit in ((prepared.archive_path, operation.archive_path, MAX_ARCHIVE_BYTES),
                (prepared.manifest_path, operation.directory / MANIFEST_NAME, MAX_MANIFEST_BYTES),
                (prepared.signature_path, operation.directory / SIGNATURE_NAME, SIGNATURE_BYTES)):
            _copy_file(source, target, limit, stop)
        request = HandoffRequest(operation.operation_id, installation.identity, installation.directory,
            APP_VERSION, str(prepared.version), storage.root,
            operation.directory / MANIFEST_NAME, operation.directory / SIGNATURE_NAME, operation.archive_path,
            current_identity(), tuple(helpers))
        with (operation.directory / REQUEST_NAME).open("xb") as stream:
            stream.write(request.encode())
            stream.flush()
            os.fsync(stream.fileno())
        HandoffRequest.read(operation.directory / REQUEST_NAME)
        log.event("handoff_staged")
        return storage, request
    except BaseException:
        storage.release(operation.operation_id)
        raise


def _launch(request, child_handles):
    command = [request.directory / "Updater.exe", "--request", request.directory / REQUEST_NAME,
               "--read-handle", str(child_handles[0]), "--write-handle", str(child_handles[1])]
    return spawn_external(command, cwd=request.directory, inherited=child_handles,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _verify_updater_image(process, request):
    if not process.image_path().samefile(request.directory / "Updater.exe"):
        raise ProtocolError("untrusted_updater_process")


class ParentHandoff:
    """Blocking orchestration for a worker thread, never for the GUI thread.
    The source registration stays a shared user lease even after transfer.
    """
    def __init__(self, registration, storage, request):
        self.registration, self.storage, self.request = registration, storage, request
        self.log = OperationLog(storage.root, request.operation_id)
        self.channel = self.child = self.process = self.reservation = None
        self.ready = self.committed = False
        self._aborted = False

    def prepare(self, *, cancelled=lambda: False):
        child_handles = ()
        try:
            self.reservation = self.registration.try_reserve()
            self.channel, child_handles = pipe_channels()
            self.process = _launch(self.request, child_handles)
            api = Native()
            for handle in child_handles:
                api.close(handle)
            child_handles = ()
            hello = self.channel.receive(HANDSHAKE_SECONDS, cancelled=cancelled)
            if set(hello) != {"kind", "process"} or hello["kind"] != "hello":
                raise ProtocolError("invalid_protocol")
            self.child = ProcessHandle(ProcessIdentity.parse(hello["process"]))
            _verify_updater_image(self.child, self.request)
            self.channel.expect("gate_held", HANDSHAKE_SECONDS, cancelled=cancelled, peer=self.child)
            self.storage.detach(self.request.operation_id, next_owner_pid=self.child.identity.pid)
            self.reservation.downgrade_for_handoff()
            self.channel.send("released")
            self.channel.expect("preparing", HANDSHAKE_SECONDS, cancelled=cancelled, peer=self.child)
            # Bound silence between progress reports, independently of the commit decision.
            while True:
                message = self.channel.receive(HANDSHAKE_SECONDS, cancelled=cancelled, peer=self.child)
                if message == {"kind": "ready"}:
                    break
                if message.get("kind") == "error" and isinstance(message.get("code"), str):
                    raise ProtocolError(message["code"])
                if message != {"kind": "progress"}:
                    raise ProtocolError("invalid_protocol")
            self.ready = True
            self.log.event("updater_ready")
            return HandoffResult(True, "updater_ready", self.request.operation_id)
        except Exception as error:
            code = error_code(error)
            self.log.safe_event(code)
            self.abort()
            return HandoffResult(False, code, self.request.operation_id)
        finally:
            api = Native()
            for handle in child_handles:
                api.close(handle)

    def commit(self):
        if not self.ready or self.committed:
            raise ProtocolError("invalid_handoff_state")
        self.channel.send("commit")
        self.channel.expect("committed", DECISION_SECONDS, peer=self.child)
        self.committed = True
        self.log.safe_event("shutdown_agreed")

    def abort(self):
        if self.committed or self._aborted:
            return
        self._aborted = True
        if self.channel is not None:
            try:
                self.channel.send("cancel")
            except (ProtocolError, OSError):
                pass
            self.channel.close()
            self.channel = None
        # Cooperative exit only. A stuck/crashed peer never authorizes installation.
        if self.process is not None:
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.log.safe_event("cleanup_deferred")
        peer_alive = self.process is not None and self.process.poll() is None
        try:
            peer_alive = peer_alive or self.child is not None and not self.child.exited
        except ProtocolError:
            peer_alive = True
        next_owner_pid = self.child.identity.pid if self.child is not None else self.process.pid if self.process else None
        if self.child is not None:
            self.child.close()
            self.child = None
        if self.reservation is not None and not self.reservation.closed:
            try:
                self.reservation.restore_user_lease()
            except (InstallationError, OSError):
                self.log.safe_event("cleanup_deferred")
        if peer_alive:
            # Even a hung peer may still be reading. Assign its live PID before
            # dropping our operation lease; stale cleanup also requires death.
            if self.request.operation_id in self.storage.owned:
                try:
                    self.storage.detach(self.request.operation_id, next_owner_pid=next_owner_pid)
                except (OSError, ValueError):
                    self.log.safe_event("cleanup_deferred")
            self.log.safe_event("cleanup_deferred")
        else:
            self.cleanup_copy()

    def cleanup_copy(self):
        try:
            if not self.request.directory.exists():
                return
            if self.request.operation_id not in self.storage.owned:
                self.storage.adopt_handoff(self.request.operation_id)
            if self.storage.release(self.request.operation_id) is not None:
                self.log.safe_event("cleanup_deferred")
        except (OSError, ValueError):
            self.log.safe_event("cleanup_deferred")

    def close_committed_channel(self):
        if self.channel is not None:
            self.channel.close()
            self.channel = None
        if self.child is not None:
            self.child.close()
            self.child = None
