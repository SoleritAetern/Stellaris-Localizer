"""Cooperative Windows portable-installation protocol, independent of Qt.

Lock bytes (protocol v1): 0 transition gate, 1 user instances, 2 helpers,
3 update reservation. All registration and reservation transitions use byte 0.
Shared lifetime leases permit multiple users. Exclusive reservation excludes
both roles. Never delete the persistent lock file or use its existence/PID as
evidence of a live process. Scope is the current Windows account's LocalAppData.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from threading import RLock, get_ident
import time
from uuid import uuid4
import weakref

MAIN_EXE = "Stellaris Localizer.exe"
INSTALL_WORK_PREFIX = ".sl-update-"
INSTALL_JOURNAL_NAME = "install.json"
# CreateProcessW reserves a separator and NUL in MAX_PATH for the current directory.
MAX_CWD_BYTES = (260 - 2) * 2


def installation_needs_recovery(directory):
    """Light early barrier: no cryptography/Qt imports from a partial _internal."""
    for path in directory.iterdir():
        if not re.fullmatch(re.escape(INSTALL_WORK_PREFIX) + r"[0-9a-f]{32}", path.name):
            continue
        try:
            from .update_process import unique_object
            journal = path / INSTALL_JOURNAL_NAME
            if (not _plain(path, directory=True) or not _plain(journal)
                    or not 0 < journal.stat().st_size <= 8 * 1024**2):
                return True
            with journal.open("rb") as stream:
                payload = stream.read(8 * 1024**2 + 1)
            if len(payload) > 8 * 1024**2:
                return True
            data = json.loads(payload, object_pairs_hook=unique_object)
            info = path.stat()
            if (type(data) is not dict or type(data.get("format")) is not int or data["format"] != 1
                    or data.get("product") != "StellarisLocalizer"
                    or data.get("operation_id") != path.name[len(INSTALL_WORK_PREFIX):]
                    or data.get("installation_path") != str(directory)
                    or data.get("installation_id") != directory_identity(directory)[1]
                    or data.get("workspace_identity") != [info.st_dev, info.st_ino, True, 0, 0]
                    or data.get("state") not in ("rolled_back", "confirmed")):
                return True
        except (OSError, ValueError, RecursionError):
            return True
    return False


@dataclass(frozen=True)
class Installation:
    mode: str  # development, portable, invalid_bundle, unsupported
    directory: Path | None = None
    executable: Path | None = None
    identity: str = ""


@dataclass(frozen=True)
class InstallationReason:
    code: str
    winerror: int | None = None


class InstallationError(RuntimeError):
    def __init__(self, code, error=None):
        super().__init__(code)
        self.reason = InstallationReason(code, getattr(error, "winerror", None))


@lru_cache(maxsize=1)
def _windows():
    if sys.platform != "win32":
        raise InstallationError("unsupported_platform")
    from ._update_windows import Windows
    return Windows()


def directory_identity(path):
    """Return final absolute path and hash of volume serial + 128-bit file ID.

    Physical identity, rather than lowercasing strings, handles case-sensitive
    directories, junctions, DOS 8.3 names, mapped paths and path spelling aliases.
    No fallback to a lexical key if the filesystem cannot supply stable IDs.
    """
    path = Path(path).absolute()
    if not path.is_dir():
        raise InstallationError("invalid_installation")
    try:
        final, volume, identifier = _windows().identity(path)
        if not any(identifier):
            raise InstallationError("identity_unavailable")
        key = hashlib.sha256(b"StellarisLocalizer.installation.v1\0"
                             + volume.to_bytes(8, "little") + identifier).hexdigest()
        return Path(final), key
    except OSError as error:
        raise InstallationError("identity_unavailable", error) from error


def _ordinary_path(path):
    value = str(path)
    if value[:8].upper() == "\\\\?\\UNC\\":
        value = "\\\\" + value[8:]
    elif re.match(r"^\\\\\?\\[A-Za-z]:\\", value):
        value = value[4:]
    result = Path(value)
    if (not result.root or not re.fullmatch(r"[A-Za-z]:|\\\\[^\\]+\\[^\\]+", result.drive)
            or str(result).startswith(("\\\\?\\", "\\\\.\\"))
            or ".." in result.parts or os.path.isreserved(result)):
        raise InstallationError("unsupported_launch_directory")
    return result


def qt_working_directory(directory, identity):
    """Keep extended paths for identity and IO. Qt can turn /usr/... into UNC under an extended cwd."""
    candidate = _ordinary_path(directory)
    if len(str(candidate).encode("utf-16-le")) > MAX_CWD_BYTES:
        try:
            candidate = _ordinary_path(_windows().short_path(directory))
        except OSError as error:
            raise InstallationError("unsupported_launch_directory", error) from error
        if len(str(candidate).encode("utf-16-le")) > MAX_CWD_BYTES:
            raise InstallationError("unsupported_launch_directory")
    if directory_identity(candidate)[1] != identity:
        raise InstallationError("installation_changed")
    return candidate


def _plain(path, *, directory=False):
    info = path.lstat()
    return (not info.st_file_attributes & 0x400
            and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)))


def valid_layout(directory):
    try:
        return _plain(directory / MAIN_EXE) and _plain(directory / "_internal", directory=True)
    except OSError:
        return False


def identify_installation(*, executable=None, frozen=None, bundle_directory=None):
    """Only sys.executable locates the install; _MEIPASS is a layout check.

    Explicit arguments also allow an autonomous updater to inspect its target.
    Development never resolves an install root from cwd, __file__ or python.exe.
    """
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    if not frozen:
        return Installation("development")
    if sys.platform != "win32":
        return Installation("unsupported")
    executable = Path(sys.executable if executable is None else executable).absolute()
    directory, identity = directory_identity(executable.parent)
    executable = directory / executable.name
    bundle_directory = getattr(sys, "_MEIPASS", None) if bundle_directory is None else bundle_directory
    valid = valid_layout(directory)
    try:
        valid = (valid and executable.samefile(directory / MAIN_EXE)
                 and bundle_directory is not None
                 and Path(bundle_directory).samefile(directory / "_internal"))
    except OSError:
        valid = False
    return Installation("portable" if valid else "invalid_bundle", directory, executable, identity)


class InstallationLock:
    """One noninheritable Win32 file handle, usable by the app or standalone updater.

    register('user'|'helper'), participants(), try_reserve(), close(). Instances
    may be closed while a reservation is held (process exit); OS cleanup also
    releases every range after a crash. All handles must outlive their work.
    """
    def __init__(self, installation, *, lock_root=None):
        if (not re.fullmatch(r"[0-9a-f]{64}", installation.identity)
                or installation.directory is None):
            raise InstallationError("registration_unavailable")
        self.installation = installation
        self._api = _windows()
        base = Path(self._api.local_app_data()) / "StellarisLocalizer.UpdateLocks" / "v1"
        self.root = Path(lock_root).absolute() if lock_root is not None else base
        if self.root.resolve().is_relative_to(installation.directory.resolve()):
            raise InstallationError("unsafe_lock_storage")
        self.root.mkdir(parents=True, exist_ok=True)
        for parent in (self.root, *self.root.parents):
            if parent.is_symlink() or parent.is_junction():
                raise InstallationError("unsafe_lock_storage")
        self.root, _ = directory_identity(self.root)
        if self.root.is_relative_to(installation.directory):
            raise InstallationError("unsafe_lock_storage")
        self.path = self.root / (installation.identity + ".lock")
        self._handle = self._api.open(self.path, locks=True)
        self._finalizer = weakref.finalize(self, self._api.close, self._handle)
        if not _plain(self.path):
            self.close()
            raise InstallationError("unsafe_lock_storage")
        self._mutex = RLock()
        self._transition_thread = None
        self.role = None
        self.reserved = False

    @property
    def closed(self):
        return not self._finalizer.alive

    def _lock(self, byte, *, exclusive=True):
        if self.closed:
            raise InstallationError("registration_closed")
        return self._api.lock(self._handle, byte, exclusive=exclusive)

    def _unlock(self, byte):
        self._api.unlock(self._handle, byte)

    @contextmanager
    def transition(self):
        """Short atomic gate for registration, reservation and ownership transfer.

        Updater never registers as a user of the old build.
        """
        with self._mutex:
            deadline = time.monotonic() + 1
            while not self._lock(0):
                if time.monotonic() >= deadline:
                    raise InstallationError("synchronization_busy")
                time.sleep(.005)
            try:
                self._transition_thread = get_ident()
                yield self
            finally:
                self._transition_thread = None
                self._unlock(0)

    def register(self, role="user"):
        if role not in ("user", "helper") or self.role is not None or self.reserved:
            raise InstallationError("invalid_registration")
        with self.transition():
            if not self._lock(3):
                raise InstallationError("update_in_progress")
            try:
                if installation_needs_recovery(self.installation.directory):
                    raise InstallationError("installation_recovery_required")
                if not self._lock(1 if role == "user" else 2, exclusive=False):
                    raise InstallationError("update_in_progress")
                self.role = role
            finally:
                self._unlock(3)
        return self

    def register_startup(self):
        """Only an authenticated startup pipe may call this while Updater holds
        transition(). Byte 3 remains reserved; no ordinary instance can enter.
        """
        if self.role is not None or self.reserved or not self._lock(1, exclusive=False):
            raise InstallationError("invalid_registration")
        self.role = "user"
        return self

    def _probe(self, byte):
        if not self._lock(byte):
            return True
        self._unlock(byte)
        return False

    def participants(self):
        """Return (other users, helpers), excluding this object's own lease."""
        with self.transition():
            if self.reserved:
                return False, False
            if not self._lock(3):
                raise InstallationError("update_in_progress")
            byte = 1 if self.role == "user" else 2 if self.role == "helper" else None
            try:
                if byte is not None:
                    self._unlock(byte)
                try:
                    return self._probe(1), self._probe(2)
                finally:
                    if byte is not None and not self._lock(byte, exclusive=False):
                        raise InstallationError("registration_lost")
            finally:
                self._unlock(3)

    def try_reserve(self):
        """Atomically exclude new registrations and other readers.

        Return a reservation or raise a structured refusal. Preflight may use it
        as a context manager; installation retains it until work finishes.
        """
        with self.transition():
            return self.reserve_locked()

    def reserve_locked(self):
        """Reserve while the caller holds transition(); handoff is coordinated separately."""
        if self._transition_thread != get_ident():
            raise InstallationError("transition_required")
        if self.reserved or self.role == "helper":
            raise InstallationError("update_in_progress")
        if not self._lock(3):
            raise InstallationError("update_in_progress")
        own = self.role == "user"
        users = helpers = False
        try:
            if own:
                self._unlock(1)
            users = self._lock(1)
            if not users:
                raise InstallationError("other_instances")
            helpers = self._lock(2)
            if not helpers:
                raise InstallationError("helpers_running")
            self.reserved = True
            return InstallationReservation(self)
        finally:
            if not self.reserved:
                if helpers:
                    self._unlock(2)
                if users:
                    self._unlock(1)
                if own and not self._lock(1, exclusive=False):
                    raise InstallationError("registration_lost")
                self._unlock(3)

    def accept_parent_reservation_locked(self):
        """Handshake-only: parent retains its shared user lease until actual exit.

        Called under our gate after the previous exclusive owner acknowledged
        downgrade_for_handoff(). No other registration can enter between them.
        """
        if self._transition_thread != get_ident() or self.role is not None or self.reserved:
            raise InstallationError("transition_required")
        if not self._lock(3):
            raise InstallationError("update_in_progress")
        if not self._lock(2):
            self._unlock(3)
            raise InstallationError("helpers_running")
        self.reserved = True
        return InstallationReservation(self, users=False)

    def close(self):
        self._finalizer()  # OS cleanup releases its ranges; never delete the file.

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class InstallationReservation:
    """Explicitly close or use as a context manager; retain its owner until done."""
    def __init__(self, owner, *, users=True):
        self.owner = owner
        self.users = users
        self.closed = False

    def downgrade_for_handoff(self):
        """Parent side, ONLY while the acknowledged Updater holds transition().

        LockFileEx permits a shared lock over our own exclusive range. Its first
        unlock removes the exclusive lock, retaining the shared lifetime lease.
        No file-handle inheritance/duplication is used to transfer lock ownership.
        """
        self.restore_user_lease()

    def restore_user_lease(self):
        """Cancel an exclusive reservation while retaining the existing user.

        Byte 3 stays locked until our shared user lease is restored. This also
        works when a hung/cancelling peer holds the transition gate: it cannot
        claim anything without our RELEASED message, and normal reservations
        continue to be excluded by our shared user lease after byte 3 opens.
        """
        owner = self.owner
        if self.closed or not self.users or owner.role != "user" or not owner.reserved:
            raise InstallationError("invalid_handoff")
        if not owner._lock(1, exclusive=False):
            raise InstallationError("registration_lost")
        owner._unlock(1)
        owner._unlock(2)
        owner._unlock(3)
        owner.reserved = False
        self.closed = True

    def complete_parent_exit(self):
        """After waiting on process handles, require exclusive access to users too."""
        if self.closed or self.users:
            raise InstallationError("invalid_handoff")
        with self.owner.transition():
            if not self.owner._lock(1):
                raise InstallationError("other_instances")
            self.users = True

    def allow_startup_locked(self):
        """Let the one authenticated new process retain a shared user lease."""
        if (self.closed or not self.users or self.owner._transition_thread != get_ident()):
            raise InstallationError("transition_required")
        self.owner._unlock(1)
        self.users = False

    def close(self):
        if self.closed:
            return
        owner = self.owner
        if owner.closed:
            self.closed = True
            return
        with owner.transition():
            owner._unlock(2)
            if self.users:
                owner._unlock(1)
                if owner.role == "user" and not owner._lock(1, exclusive=False):
                    raise InstallationError("registration_lost")
            owner._unlock(3)
            owner.reserved = False
            self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


@dataclass(frozen=True)
class InstallationCheck:
    allowed: bool
    reasons: tuple[InstallationReason, ...] = ()


def _write_probe(directory):
    # Use a unique owned subdirectory: never overwrite or truncate program files.
    probe = directory / (".sl-update-probe-" + uuid4().hex)
    probe.mkdir()
    first, renamed = probe / "write", probe / "renamed"
    try:
        with first.open("xb") as stream:
            stream.write(b"StellarisLocalizer write probe\n")
            stream.flush()
            os.fsync(stream.fileno())
        first.rename(renamed)
        renamed.unlink()
    finally:
        first.unlink(missing_ok=True)
        renamed.unlink(missing_ok=True)
        probe.rmdir()


def check_write_access(installation):
    """Actual create/write/flush/rename/delete plus effective-token ACL checks.

    DELETE on existing top-level components (or FILE_DELETE_CHILD on their
    parent) is checked without opening the running image for modification.
    Updater must repeat these checks and handle actual sharing/AV/IO failures.
    """
    root = installation.directory
    api = _windows()
    with api.token() as token:
        parent_delete = api.permits(root, 0x40, token)
        for component in (root / MAIN_EXE, root / "_internal"):
            if not parent_delete and not api.permits(component, 0x10000, token):
                raise InstallationError("installation_not_writable")
            if component.name == MAIN_EXE and component.lstat().st_file_attributes & 1:
                raise InstallationError("installation_read_only")
        for directory in (root, root / "_internal"):
            # Parent access does not imply that newly created children inherit
            # usable ACLs; the actual probe checks the inherited child rights too.
            if not api.permits(directory, 0x6, token):  # FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY
                raise InstallationError("installation_not_writable")
            _write_probe(directory)


def check_installability(installation, *, prepared,
                        registration=None, active_project=False,
                        critical_operation=False, update_busy=False):
    """Advisory snapshot, not authorization to replace files.

    No reservation survives this call. Updater must retain its own reservation
    and revalidate identity, signed payload, rights and process exit.
    """
    reasons = []
    if prepared is None:
        reasons.append(InstallationReason("update_not_prepared"))
    if installation.mode != "portable":
        reasons.append(InstallationReason("development_mode" if installation.mode == "development"
                                          else "invalid_installation"))
    if active_project:
        reasons.append(InstallationReason("active_project"))
    if critical_operation:
        reasons.append(InstallationReason("critical_operation"))
    if update_busy:
        reasons.append(InstallationReason("update_in_progress"))
    if reasons:
        return InstallationCheck(False, tuple(reasons))
    if (registration is None or registration.closed or registration.role != "user"
            or registration.installation.identity != installation.identity):
        return InstallationCheck(False, (InstallationReason("registration_unavailable"),))
    try:
        with registration.try_reserve():
            root, identity = directory_identity(installation.directory)
            if identity != installation.identity or not valid_layout(root):
                raise InstallationError("installation_changed")
            if not Path(prepared.directory).is_dir() or not Path(prepared.archive_path).is_file():
                raise InstallationError("update_not_prepared")
            qt_working_directory(root, identity)
            check_write_access(installation)
    except InstallationError as error:
        return InstallationCheck(False, (error.reason,))
    except OSError as error:
        return InstallationCheck(False, (InstallationReason("installation_not_writable", getattr(error, "winerror", None)),))
    return InstallationCheck(True)


def startup_refusal(reason):
    """Native early refusal; importing Qt during a reserved update is unsafe.
    Bilingual text deliberately needs neither Qt nor files from _internal.
    """
    import ctypes
    text = ("Выполняется обновление этой установки. Повторите запуск позже.\n\n"
            "This installation is being updated. Try starting it again later.") if reason.code == "update_in_progress" else (
            "Не удалось зарегистрировать экземпляр приложения. Повторите запуск позже.\n\n"
            "Cannot register this application instance. Try starting it again later.")
    if reason.code == "installation_recovery_required":
        text = ("Обновление прервано. Восстановление пока не завершено. Данные для восстановления сохранены.\n\n"
                "The update was interrupted. Recovery is incomplete. Recovery data has been preserved.")
    elif reason.code == "previous_startup_failed":
        text = ("Обновление не удалось. Файлы предыдущей версии на месте, но подтвердить запуск приложения не удалось.\n\n"
                "The update failed. The previous version’s files are in place, but the application did not confirm startup.")
    elif reason.code == "parent_exit_timeout":
        text = ("Обновление отменено. Не все процессы приложения завершились вовремя. Файлы программы не изменены.\n\n"
                "The update was cancelled. Some application processes did not exit in time. Program files are unchanged.")
    elif reason.code == "update_confirmed_cleanup_pending":
        text = ("Новая версия установлена. Приложение не подтвердило завершение запуска.\n\n"
                "The new version was installed. The application did not confirm that startup completed.")
    dll = ctypes.WinDLL("user32", use_last_error=True)
    from ctypes import wintypes
    dll.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    dll.MessageBoxW.restype = ctypes.c_int
    dll.MessageBoxW(None, text, "Stellaris Localizer", 0x30)
