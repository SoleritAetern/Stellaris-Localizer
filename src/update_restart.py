"""Small startup confirmation over the existing inherited anonymous pipes.

No Qt. A startup client holds a shared instance lease and cannot work on projects
until the Updater has durably committed the journal and released its reservation.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
import subprocess
import sys
import time

from .update_apply import (InstallJournal, JOURNAL_NAME, WORK_PREFIX, cleanup_finished, restore_journal)
from .update_handoff import HandoffRequest, HandoffResult, OperationLog, REQUEST_NAME, _verify_updater_image, error_code
from .update_installation import InstallationLock, directory_identity
from .update_process import Channel, Native, ProcessHandle, ProcessIdentity, ProtocolError, current_identity, pipe_channels, spawn_external
from .update_storage import UpdateStorage, default_root


STARTUP_FLAG = "--sl-update-startup"
STARTUP_SECONDS = 60
EXIT_SECONDS = 10


def _journal(request):
    path = request.installation_path / (WORK_PREFIX + request.operation_id) / JOURNAL_NAME
    return InstallJournal.load(path) if path.exists() else None


def _launch_application(request, handles):
    return spawn_external([request.installation_path / "Stellaris Localizer.exe", STARTUP_FLAG,
        request.directory / REQUEST_NAME, str(handles[0]), str(handles[1])],
        cwd=request.installation_path, inherited=handles,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _verify_application_image(process, request):
    if not process.image_path().samefile(request.installation_path / "Stellaris Localizer.exe"):
        raise ProtocolError("untrusted_startup_process")


class StartupClient:
    def __init__(self, request_path, channel, installation, registration, version):
        self.request = HandoffRequest.read(request_path)
        self.channel, self.registration, self.version = channel, registration, version
        self.mode = ""
        self.updater = None
        self.committed = False
        if (installation.identity != self.request.installation_id
                or directory_identity(installation.directory)[1] != self.request.installation_id):
            raise ProtocolError("installation_changed")

    def connect(self):
        message = self.channel.receive(STARTUP_SECONDS)
        if (set(message) != {"kind", "operation_id", "version", "mode", "updater"}
                or message["kind"] != "startup" or message["operation_id"] != self.request.operation_id
                or message["mode"] not in ("updated", "restored")):
            raise ProtocolError("invalid_startup_protocol")
        self.mode = message["mode"]
        expected = self.request.target_version if self.mode == "updated" else self.request.current_version
        if message["version"] != expected or self.version != expected:
            raise ProtocolError("startup_version_mismatch")
        self.updater = ProcessHandle(ProcessIdentity.parse(message["updater"]))
        if self.updater.exited:
            raise ProtocolError("untrusted_updater_process")
        _verify_updater_image(self.updater, self.request)
        journal = _journal(self.request)
        if (self.mode == "updated" and (journal is None or journal.document["state"] not in ("awaiting_confirmation", "starting"))
                or self.mode == "restored" and journal is not None and journal.document["state"] != "rolled_back"):
            raise ProtocolError("invalid_startup_state")
        self.channel.send("hello", process=asdict(current_identity()))
        self.channel.expect("register", STARTUP_SECONDS, peer=self.updater)
        self.registration.register_startup()
        self.channel.send("registered")

    def confirm_ready(self):
        """Called off the GUI thread, only after StartWindow initialized/shown."""
        self.channel.send("ready", operation_id=self.request.operation_id, version=self.version)
        try:
            self.channel.expect("proceed", STARTUP_SECONDS, peer=self.updater)
        except ProtocolError:
            # A lost final ACK cannot undo a durable commit and race user data.
            journal = _journal(self.request)
            if journal is None or journal.document["state"] != ("confirmed" if self.mode == "updated" else "rolled_back"):
                raise
        self.committed = True
        try:
            self.channel.send("accepted")
        except ProtocolError:
            pass
        return self.mode

    def close(self):
        self.channel.close()
        if self.updater is not None:
            self.updater.close()


def _await_exit(process, launcher):
    deadline = time.monotonic() + EXIT_SECONDS
    while time.monotonic() < deadline:
        if (process is None or process.exited) and (launcher is None or launcher.poll() is not None):
            return True
        time.sleep(.05)
    return False


@dataclass(frozen=True)
class _StartupAttempt:
    confirmed: bool
    safe_to_restore: bool
    acknowledged: bool
    code: str


def _start(request, reservation, mode, log):
    channel = process = launcher = None
    handles = ()
    journal = _journal(request)
    committed = False
    try:
        if mode == "updated":
            if journal is None or journal.document["state"] != "awaiting_confirmation":
                raise ProtocolError("invalid_startup_state")
            journal.document["state"] = "starting"
            journal.write()
        channel, handles = pipe_channels()
        launcher = _launch_application(request, handles)
        api = Native()
        for handle in handles:
            api.close(handle)
        handles = ()
        version = request.target_version if mode == "updated" else request.current_version
        channel.send("startup", operation_id=request.operation_id, version=version,
                     mode=mode, updater=asdict(current_identity()))
        hello = channel.receive(STARTUP_SECONDS)
        if set(hello) != {"kind", "process"} or hello["kind"] != "hello":
            raise ProtocolError("invalid_startup_protocol")
        process = ProcessHandle(ProcessIdentity.parse(hello["process"]))
        _verify_application_image(process, request)
        with reservation.owner.transition():
            reservation.allow_startup_locked()
            channel.send("register")
            channel.expect("registered", STARTUP_SECONDS, peer=process)
        ready = channel.receive(STARTUP_SECONDS, peer=process)
        if ready != {"kind": "ready", "operation_id": request.operation_id, "version": version} or process.exited:
            raise ProtocolError("invalid_startup_confirmation")
        if mode == "updated":
            journal.document["state"] = "confirmed"
            journal.write()  # Irreversible commit BEFORE user work is permitted.
        committed = True
        log.safe_event("startup_confirmed" if mode == "updated" else "previous_startup_ready")
        reservation.close()  # New shared instance lease protects normal user work.
        channel.send("proceed")
        channel.expect("accepted", 5, peer=process)
        return _StartupAttempt(True, False, True, "update_succeeded" if mode == "updated" else "update_rolled_back")
    except Exception as error:
        code = error_code(error)
        log.safe_event(code)
        durable = _journal(request)
        if committed or durable is not None and durable.document["state"] == "confirmed":
            return _StartupAttempt(True, False, False, "update_confirmed_cleanup_pending")
        if channel is not None:
            try:
                channel.send("error", code="startup_aborted")
            except (OSError, ProtocolError):
                pass
            channel.close()
            channel = None
        stopped = _await_exit(process, launcher)
        if stopped and not reservation.users:
            reservation.complete_parent_exit()
        return _StartupAttempt(False, stopped, False, code)
    finally:
        if channel is not None:
            channel.close()
        if process is not None:
            process.close()
        for handle in handles:
            Native().close(handle)


def finish_update(request, install_result, storage, operation, reservation):
    """Restart exactly once; rollback only an unconfirmed build whose users exited."""
    log = OperationLog(storage.root, request.operation_id)
    journal = _journal(request)
    if install_result.ok:
        attempt = _start(request, reservation, "updated", log)
        if attempt.confirmed:
            if attempt.acknowledged:
                _cleanup(request, _journal(request), storage, operation, log)
            return HandoffResult(True, attempt.code, request.operation_id)
        if not attempt.safe_to_restore:
            if journal is not None:
                journal.document["state"] = "recovery_required"
                journal.write()
            return HandoffResult(False, "startup_still_running", request.operation_id)
        try:
            journal = _journal(request)
            restore_journal(journal, reservation)
        except Exception:
            if journal is not None:
                journal.document["state"] = "recovery_required"
                journal.write()
            return HandoffResult(False, "installation_recovery_required", request.operation_id)
    elif install_result.code == "installation_recovery_required":
        return HandoffResult(False, install_result.code, request.operation_id)
    previous = _start(request, reservation, "restored", log)
    if previous.confirmed and previous.acknowledged:
        _cleanup(request, _journal(request), storage, operation, log)
    return HandoffResult(False, "update_rolled_back" if previous.confirmed else previous.code, request.operation_id)


def _cleanup(request, journal, storage, operation, log):
    try:
        if journal is not None:
            cleanup_finished(journal)
        storage.complete_installation(operation)
        log.safe_event("cleanup_ready")
    except Exception:
        # A post-commit cleanup error never rolls back a version already in use.
        log.safe_event("cleanup_deferred")


def cleanup_completed(operation_id, updater_identity, *, cancelled=lambda: False):
    """New app removes the working EXE only after its actual Updater has exited."""
    try:
        updater = ProcessHandle(updater_identity)
    except ProtocolError as error:
        if error.code != "process_unavailable":
            return
        updater = None
    deadline = time.monotonic() + 15
    try:
        while not cancelled() and time.monotonic() < deadline:
            if updater is None or updater.exited:
                storage = UpdateStorage(default_root())
                if not (storage.root / operation_id).exists():
                    return
                try:
                    record = storage._read_record(storage.root / operation_id)
                    if record["state"] != "completed":
                        return
                    operation = storage.adopt_handoff(operation_id, retained=True)
                    if storage.release(operation_id) is None:
                        return
                except (OSError, ValueError):
                    pass
            time.sleep(.1)
    finally:
        if updater is not None:
            updater.close()
