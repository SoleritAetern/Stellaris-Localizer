"""Locked update workspaces; extracted trees are removed only by owned inventory."""

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import sys
import time
from uuid import uuid4
import weakref

from .update_releases import MANIFEST_NAME, SIGNATURE_NAME, UpdateDiagnostic, archive_name, parse_version
from .update_archive import (ArchiveError, EXTRACTION_DIRECTORY, read_inventory, remove_owned_tree)


OWNER = "StellarisLocalizer.updates"
MARKER = ".operation.json"
STALE_AGE_SECONDS = 24 * 60 * 60
DISK_RESERVE_BYTES = 64 * 1024 * 1024
MAX_OPERATION_RECORD_BYTES = 32 * 1024 ** 2
HANDOFF_FILES = frozenset({"Updater.exe", "handoff.json"})


def default_root():
    # Matches QStandardPaths.AppLocalDataLocation for the established Windows
    # organization/application names, without importing the editor's Qt runtime.
    if os.name == "nt":
        from .update_installation import _windows
        return Path(_windows().local_app_data()) / "StellarisLocalizer" / "StellarisLocalizer" / "updates"
    base = (Path.home() / "Library" / "Application Support" if sys.platform == "darwin"
            else Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))))
    if not base.is_absolute():
        raise StorageError("storage_unavailable", "No absolute application data location")
    return base / "StellarisLocalizer" / "StellarisLocalizer" / "updates"


class OperationLock:
    """Kernel lease understood by both Qt client and standalone Updater."""
    def __init__(self, path):
        if os.name == "nt":
            from .update_installation import _windows
            api = _windows()
            handle = api.open(path, locks=True)
            self._finalizer = weakref.finalize(self, api.close, handle)
            if not api.lock(handle, 0):
                self.unlock()
                raise StorageError("storage_in_use", "Update operation is locked")
        else:
            import fcntl
            stream = Path(path).open("a+b")
            self._finalizer = weakref.finalize(self, stream.close)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                self.unlock()
                raise StorageError("storage_in_use", "Update operation is locked") from error

    def unlock(self):
        self._finalizer()


class StorageError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.diagnostic = UpdateDiagnostic(code, detail)


def plain(path, *, directory=False):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise StorageError("unsafe_storage", "Update storage refuses links and special files")
    return info


def plain_chain(path):
    for parent in reversed((path, *path.parents)):
        if parent.exists() or parent.is_symlink() or parent.is_junction():
            plain(parent, directory=True)


def _process_dead(pid):
    """Only a definite dead-process result permits stale cleanup; never os.kill on Windows."""
    if pid == os.getpid():
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 87  # Invalid PID, not access denied.
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value != 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


def _unique_record(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise StorageError("cleanup_preserved", "Duplicate operation marker key")
        record[key] = value
    return record


@dataclass
class OperationDirectory:
    operation_id: str
    directory: Path
    archive_name: str
    lock: OperationLock
    record: dict

    @property
    def archive_path(self):
        return self.directory / self.archive_name

    @property
    def part_path(self):
        return self.directory / (self.archive_name + ".part")


class UpdateStorage:
    """Use from one worker thread. Keep locks until explicit release/shutdown."""

    def __init__(self, root=None):
        self.root = Path(default_root() if root is None else root)
        if not self.root.is_absolute():
            raise StorageError("storage_unavailable", "No absolute application data location")
        plain_chain(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        plain_chain(self.root)
        self.owned = {}

    def _lock(self, operation_id):
        path = self.root / (operation_id + ".lock")
        if path.exists() or path.is_symlink():
            plain(path)
        return OperationLock(path)

    def _write_record(self, operation):
        plain_chain(self.root)
        plain(operation.directory, directory=True)
        data = (json.dumps(operation.record, allow_nan=False) + "\n").encode("utf-8")
        if len(data) > MAX_OPERATION_RECORD_BYTES:
            raise StorageError("storage_write", "Operation inventory exceeds its metadata limit")
        temporary = operation.directory / (".marker-" + uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as output:
                if output.write(data) != len(data):
                    raise OSError("Short marker write")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, operation.directory / MARKER)
        except OSError as error:
            raise StorageError("storage_write", "Cannot commit operation ownership marker") from error
        finally:
            temporary.unlink(missing_ok=True)

    def create(self, operation_id, version):
        if re.fullmatch(r"[0-9a-f]{32}", operation_id) is None:
            raise StorageError("unsafe_storage", "Invalid operation ID")
        plain_chain(self.root)
        lock = self._lock(operation_id)
        directory = self.root / operation_id
        created = False
        try:
            directory.mkdir()  # Never adopt an existing directory.
            created = True
            info = plain(directory, directory=True)
            record = {"owner": OWNER, "schema": 1, "operation_id": operation_id,
                      "directory": str(directory), "identity": [info.st_dev, info.st_ino],
                      "pid": os.getpid(), "host": socket.gethostname(), "created": time.time(),
                      "version": str(version), "state": "active"}
            operation = OperationDirectory(operation_id, directory, archive_name(version), lock, record)
            self._write_record(operation)
            self.owned[operation_id] = operation
            return operation
        except BaseException:
            lock.unlock()
            # An unmarked directory remains conservative/unowned, never recursively deleted.
            if created and directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
            raise

    def _read_record(self, directory):
        plain_chain(self.root)
        info = plain(directory, directory=True)
        path = directory / MARKER
        if plain(path).st_size > MAX_OPERATION_RECORD_BYTES:
            raise StorageError("cleanup_preserved", "Oversized operation marker")
        try:
            with path.open("rb") as source:
                data = source.read(MAX_OPERATION_RECORD_BYTES + 1)
            if len(data) > MAX_OPERATION_RECORD_BYTES:
                raise StorageError("cleanup_preserved", "Oversized operation marker")
            record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_record)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise StorageError("cleanup_preserved", "Invalid operation marker") from error
        fields = {"owner", "schema", "operation_id", "directory", "identity", "pid", "host", "created", "version", "state"}
        if isinstance(record, dict) and record.get("state") == "extracted":
            fields.add("extraction")
        if (type(record) is not dict or set(record) != fields or record["owner"] != OWNER
                or type(record["schema"]) is not int or record["schema"] != 1
                or record["operation_id"] != directory.name or record["directory"] != str(directory)
                or record["identity"] != [info.st_dev, info.st_ino]
                or type(record["pid"]) is not int or not 0 < record["pid"] <= 0xffffffff
                or record["host"] != socket.gethostname() or record["state"] not in ("active", "prepared", "extracted", "handoff", "installation", "completed")
                or type(record["created"]) not in (float, int) or not 0 < record["created"] <= time.time()
                or not math.isfinite(record["created"])):
            raise StorageError("cleanup_preserved", "Unrecognized operation ownership")
        try:
            version = parse_version(record["version"])
        except ValueError as error:
            raise StorageError("cleanup_preserved", "Invalid stored version") from error
        if str(version) != record["version"]:
            raise StorageError("cleanup_preserved", "Noncanonical stored version")
        if record["state"] == "extracted":
            try:
                read_inventory(record["extraction"])
            except ArchiveError as error:
                raise StorageError("cleanup_preserved", "Invalid extraction ownership inventory") from error
        return record

    def check(self, operation):
        if self.owned.get(operation.operation_id) is not operation or self._read_record(operation.directory) != operation.record:
            raise StorageError("unsafe_storage", "Operation ownership changed")

    def _remove(self, operation):
        record = self._read_record(operation.directory)
        if record != operation.record or operation.directory.parent != self.root:
            raise StorageError("cleanup_preserved", "Operation identity changed")
        if record["state"] == "installation":
            raise StorageError("installation_retained", "Installation recovery/confirmation is pending")
        allowed = {MARKER, MANIFEST_NAME, SIGNATURE_NAME, operation.archive_name, operation.archive_name + ".part"}
        if record["state"] in ("handoff", "completed"):
            allowed.update(HANDOFF_FILES)
        receipt = operation.directory / "workspace.jsonl"
        if record["state"] == "completed" and receipt.exists():
            # Crash after deleting the last workspace entry but before dropping the receipt.
            from .update_handoff import HandoffRequest, REQUEST_NAME
            from .update_installation import directory_identity
            request = HandoffRequest.read(operation.directory / REQUEST_NAME)
            if (directory_identity(request.installation_path)[1] != request.installation_id
                    or any(item.name in {prefix + operation.operation_id for prefix in
                           (".sl-prepare-", ".sl-update-", ".sl-cleanup-")} for item in request.installation_path.iterdir())):
                raise StorageError("cleanup_preserved", "Installation cleanup still pending")
            allowed.add(receipt.name)
        extracted = record["state"] == "extracted"
        if extracted:
            allowed.add(EXTRACTION_DIRECTORY)
        files = list(operation.directory.iterdir())
        for path in files:
            if path.name not in allowed:
                raise StorageError("cleanup_preserved", "Unknown operation contents")
            info = plain(path, directory=path.name == EXTRACTION_DIRECTORY)
            if path.name != EXTRACTION_DIRECTORY and info.st_nlink != 1:
                raise StorageError("cleanup_preserved", "Linked package file")
        if receipt.name in allowed:
            receipt.unlink()
            files.remove(receipt)
        if extracted:
            remove_owned_tree(operation.directory / EXTRACTION_DIRECTORY, read_inventory(record["extraction"]))
        # Retain the operation marker until the owned tree and files are removed.
        for path in files:
            if path.name not in (MARKER, EXTRACTION_DIRECTORY):
                plain(path)
                path.unlink()
        (operation.directory / MARKER).unlink()
        operation.directory.rmdir()

    def release(self, operation_id):
        operation = self.owned.pop(operation_id, None)
        if operation is None:
            return None
        try:
            self._remove(operation)
        except (OSError, StorageError, ArchiveError) as error:
            return UpdateDiagnostic("cleanup_preserved", f"Operation {operation_id} preserved: {type(error).__name__}")
        finally:
            operation.lock.unlock()
        return None

    def prepared(self, operation):
        self.check(operation)
        operation.record["state"] = "prepared"
        self._write_record(operation)

    def handoff(self, operation):
        self.check(operation)
        operation.record["state"] = "handoff"
        self._write_record(operation)

    def retain_installation(self, operation):
        """Retain the external Updater and inputs until startup confirmation."""
        self.check(operation)
        if operation.record["state"] not in ("handoff", "installation"):
            raise StorageError("unsafe_storage", "Only a handoff can become an installation")
        previous = operation.record
        operation.record = dict(previous, state="installation")
        try:
            self._write_record(operation)
        except BaseException:
            operation.record = previous
            raise

    def complete_installation(self, operation):
        """Only after startup committed (or old startup restored); allow cleanup."""
        self.check(operation)
        if operation.record["state"] not in ("handoff", "installation", "completed"):
            raise StorageError("unsafe_storage", "Invalid completed operation")
        previous = operation.record
        operation.record = dict(previous, state="completed")
        try:
            self._write_record(operation)
        except BaseException:
            operation.record = previous
            raise

    def detach(self, operation_id, *, next_owner_pid=None):
        """Explicit ownership release without deleting the independent handoff copy."""
        operation = self.owned[operation_id]
        if next_owner_pid is not None:
            if (operation.record["state"] != "handoff" or type(next_owner_pid) is not int
                    or not 0 < next_owner_pid <= 0xffffffff):
                raise StorageError("unsafe_storage", "Invalid next handoff owner")
            self.check(operation)
            operation.record = dict(operation.record, pid=next_owner_pid)
            self._write_record(operation)
        self.owned.pop(operation_id)
        operation.lock.unlock()

    def adopt_handoff(self, operation_id, *, retained=False):
        if re.fullmatch(r"[0-9a-f]{32}", operation_id) is None or operation_id in self.owned:
            raise StorageError("unsafe_storage", "Invalid handoff operation")
        lock = self._lock(operation_id)
        try:
            directory = self.root / operation_id
            record = self._read_record(directory)
            if record["state"] not in (("handoff", "installation", "completed") if retained else ("handoff",)):
                raise StorageError("unsafe_storage", "Only handoff copies may change owner")
            record["pid"] = os.getpid()
            operation = OperationDirectory(operation_id, directory,
                archive_name(parse_version(record["version"])), lock, record)
            self._write_record(operation)
            self.owned[operation_id] = operation
            return operation
        except BaseException:
            lock.unlock()
            raise

    def ensure_space(self, archive_size):
        reserve = max(DISK_RESERVE_BYTES, archive_size // 10)
        if shutil.disk_usage(self.root).free < archive_size + reserve:
            raise StorageError("insufficient_space", "Not enough space for archive and reserve")

    def cleanup_stale(self):
        diagnostics = []
        for directory in self.root.iterdir():
            if directory.name == "logs":
                plain(directory, directory=True)
                continue
            if re.fullmatch(r"[0-9a-f]{32}\.lock", directory.name):
                continue
            if re.fullmatch(r"[0-9a-f]{32}", directory.name) is None:
                diagnostics.append(UpdateDiagnostic("cleanup_preserved", "Unrecognized update storage entry preserved"))
                continue
            if directory.name in self.owned:
                continue
            lock = None
            try:
                record = self._read_record(directory)
                if (record["state"] == "installation" or not _process_dead(record["pid"])
                        or record["state"] != "completed" and time.time() - record["created"] < STALE_AGE_SECONDS):
                    raise StorageError("cleanup_preserved", "Owner active/unknown, or workspace not old enough")
                lock = self._lock(directory.name)
                operation = OperationDirectory(directory.name, directory, archive_name(parse_version(record["version"])), lock, record)
                self._remove(operation)  # Re-read under the lock before removal.
            except (OSError, StorageError, ArchiveError) as error:
                diagnostics.append(UpdateDiagnostic("cleanup_preserved", f"Operation {directory.name} preserved: {type(error).__name__}"))
            finally:
                if lock is not None:
                    lock.unlock()
        return tuple(diagnostics)

    def shutdown(self):
        return tuple(diagnostic for operation_id in tuple(self.owned)
                     if (diagnostic := self.release(operation_id)) is not None)
