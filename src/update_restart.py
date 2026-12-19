"""Small startup confirmation over the existing inherited anonymous pipes.

No Qt. A startup client holds a shared instance lease and cannot work on projects
until the Updater has durably committed the journal and released its reservation.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
import subprocess
import sys
import time

from .update_apply import (InstallJournal, JOURNAL_NAME, RECEIPT, WORK_PREFIX, check_inventory,
                           cleanup_finished, restore_journal, verify_previous)
from .update_handoff import HandoffRequest, HandoffResult, OperationLog, REQUEST_NAME, _verify_updater_image, error_code
from .update_installation import InstallationLock, directory_identity, qt_working_directory
from .update_process import Channel, Native, ProcessHandle, ProcessIdentity, ProtocolError, current_identity, pipe_channels, spawn_external
from .update_storage import UpdateStorage, default_root


STARTUP_FLAG = "--sl-update-startup"
STARTUP_SECONDS = 60
EXIT_SECONDS = 10


def _journal(request, log=None):
    path = request.installation_path / (WORK_PREFIX + request.operation_id) / JOURNAL_NAME
    return InstallJournal.load(path, log=log) if path.exists() else None


def _launch_application(request, handles, cwd):
    return spawn_external([request.installation_path / "Stellaris Localizer.exe", STARTUP_FLAG,
        request.directory / REQUEST_NAME, str(handles[0]), str(handles[1])],
        cwd=cwd, inherited=handles,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _verify_application_image(process, request):
    if not process.image_path().samefile(request.installation_path / "Stellaris Localizer.exe"):
        raise ProtocolError("untrusted_startup_process")


class StartupClient:
    def __init__(self, request_path, channel, installation, registration, version, *, log=None):
        self.request = HandoffRequest.read(request_path)
        self.log = log or OperationLog.optional(self.request.storage_root, self.request.operation_id, side="application")
        self.stage, self.last_message = "startup", "none"
        self.channel, self.registration, self.version = channel, registration, version
        self.mode = ""
        self.updater = None
        self.committed = False
        if (installation.identity != self.request.installation_id
                or directory_identity(installation.directory)[1] != self.request.installation_id):
            raise ProtocolError("installation_changed")

    def diagnostic(self, code, **fields):
        if self.log is not None:
            fields.setdefault("stage", self.stage)
            fields.setdefault("last_message", self.last_message)
            self.log.safe_event(code, **fields)

    def connect(self):
        self.stage = "startup_message"
        self.diagnostic("client_wait", timeout_seconds=STARTUP_SECONDS)
        message = self.channel.receive(STARTUP_SECONDS)
        if (set(message) != {"kind", "operation_id", "version", "mode", "updater"}
                or message["kind"] != "startup" or message["operation_id"] != self.request.operation_id
                or message["mode"] not in ("updated", "restored")):
            raise ProtocolError("invalid_startup_protocol")
        self.mode = message["mode"]
        self.last_message = "startup"
        self.diagnostic("client_startup_received", mode=self.mode)
        self.stage = "authenticate_updater"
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
        self.diagnostic("client_updater_connected", process_pid=self.updater.identity.pid)
        self.stage = "send_hello"
        self.channel.send("hello", process=asdict(current_identity()))
        self.diagnostic("client_hello_sent")
        self.stage = "register_permission"
        self.diagnostic("client_wait", timeout_seconds=STARTUP_SECONDS)
        self.channel.expect("register", STARTUP_SECONDS, peer=self.updater)
        self.last_message = "register"
        self.diagnostic("client_register_received")
        self.stage = "register_installation"
        self.diagnostic("client_registration_begin")
        self.registration.register_startup()
        self.diagnostic("client_registration_complete")
        self.stage = "send_registered"
        self.channel.send("registered")
        self.diagnostic("client_registered_sent")

    def confirm_ready(self):
        """Called off the GUI thread, only after StartWindow initialized/shown."""
        self.stage = "send_ready"
        self.channel.send("ready", operation_id=self.request.operation_id, version=self.version)
        self.diagnostic("client_ready_sent")
        self.stage = "proceed"
        self.diagnostic("client_wait", timeout_seconds=STARTUP_SECONDS)
        try:
            self.channel.expect("proceed", STARTUP_SECONDS, peer=self.updater)
            self.last_message = "proceed"
            self.diagnostic("client_proceed_received")
        except ProtocolError as error:
            self.diagnostic("client_proceed_failed", error=error)
            # A lost final ACK cannot undo a durable commit and race user data.
            journal = _journal(self.request)
            if journal is None or journal.document["state"] != ("confirmed" if self.mode == "updated" else "rolled_back"):
                raise
            self.diagnostic("client_durable_commit_found")
        self.committed = True
        self.stage = "accepted"
        try:
            self.channel.send("accepted")
            self.diagnostic("client_accepted_sent")
        except ProtocolError as error:
            self.diagnostic("client_accepted_failed", error=error)
        return self.mode

    def close(self):
        self.channel.close()
        if self.updater is not None:
            self.updater.close()


def _process_state(process, launcher):
    state = {}
    try:
        if launcher is not None:
            code = launcher.poll()
            state.update(launcher_pid=launcher.pid, launcher_running=code is None, launcher_exit_code=code)
        if process is not None:
            exited = process.exited
            state.update(process_pid=process.identity.pid, process_running=not exited)
            if exited:
                state["process_exit_code"] = process.exit_code()
    except Exception as error:
        state["state_error"] = error_code(error)
    return state


def _await_exit(process, launcher, log=None):
    if log is not None:
        log.safe_event("startup_exit_wait", timeout_seconds=EXIT_SECONDS, **_process_state(process, launcher))
    deadline = time.monotonic() + EXIT_SECONDS
    while time.monotonic() < deadline:
        if (process is None or process.exited) and (launcher is None or launcher.poll() is not None):
            if log is not None:
                log.safe_event("startup_exit_result", stopped=True, **_process_state(process, launcher))
            return True
        time.sleep(.05)
    if log is not None:
        log.safe_event("startup_exit_result", stopped=False, **_process_state(process, launcher))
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
    journal = _journal(request, log)
    committed = False
    stage, last_message = "prepare_launch", "none"
    try:
        cwd = qt_working_directory(request.installation_path, request.installation_id)
        log.safe_event("startup_begin", mode=mode,
                       executable=str(request.installation_path / "Stellaris Localizer.exe"), cwd=str(cwd))
        if mode == "updated":
            if journal is None or journal.document["state"] != "awaiting_confirmation":
                raise ProtocolError("invalid_startup_state")
            journal.document["state"] = "starting"
            journal.write()
        stage = "create_channel"
        channel, handles = pipe_channels()
        stage = "create_process"
        if mode == "updated":
            # Pinned entries cannot be rewritten, but directory handles do not exclude new children.
            check_inventory(request.installation_path / "_internal", request.target_version,
                            journal.document["new_inventory"])
        launch_time = time.monotonic()
        launcher = _launch_application(request, handles, cwd)
        log.safe_event("startup_process_created", mode=mode, launcher_pid=launcher.pid)
        api = Native()
        for handle in handles:
            api.close(handle)
        handles = ()
        version = request.target_version if mode == "updated" else request.current_version
        stage = "send_startup"
        channel.send("startup", operation_id=request.operation_id, version=version,
                     mode=mode, updater=asdict(current_identity()))
        stage = "hello"
        log.safe_event("startup_wait", stage=stage, last_message=last_message, mode=mode, timeout_seconds=STARTUP_SECONDS)
        hello = channel.receive(STARTUP_SECONDS)
        if set(hello) != {"kind", "process"} or hello["kind"] != "hello":
            raise ProtocolError("invalid_startup_protocol")
        last_message = "hello"
        log.safe_event("startup_hello_received", mode=mode)
        stage = "authenticate_client"
        process = ProcessHandle(ProcessIdentity.parse(hello["process"]))
        _verify_application_image(process, request)
        log.safe_event("startup_client_verified", process_pid=process.identity.pid)
        stage = "registration_gate"
        with reservation.owner.transition():
            reservation.allow_startup_locked()
            channel.send("register")
            stage = "registered"
            log.safe_event("startup_wait", stage=stage, last_message=last_message, mode=mode, timeout_seconds=STARTUP_SECONDS)
            channel.expect("registered", STARTUP_SECONDS, peer=process)
            last_message = "registered"
        log.safe_event("startup_registered_received", mode=mode)
        stage = "ready"
        log.safe_event("startup_wait", stage=stage, last_message=last_message, mode=mode, timeout_seconds=STARTUP_SECONDS)
        ready = channel.receive(STARTUP_SECONDS, peer=process)
        if ready == {"kind": "ready", "operation_id": request.operation_id, "version": version}:
            last_message = "ready"
            log.safe_event("startup_ready_received", mode=mode, elapsed_ms=int((time.monotonic() - launch_time) * 1000))
        if ready != {"kind": "ready", "operation_id": request.operation_id, "version": version} or process.exited:
            raise ProtocolError("invalid_startup_confirmation")
        stage = "commit_journal"
        if mode == "updated":
            journal.document["state"] = "confirmed"
            journal.write()  # Irreversible commit BEFORE user work is permitted.
        committed = True
        log.safe_event("startup_confirmed" if mode == "updated" else "previous_startup_ready", mode=mode)
        stage = "release_reservation"
        reservation.close()  # New shared instance lease protects normal user work.
        log.safe_event("startup_reservation_released", mode=mode)
        stage = "send_proceed"
        channel.send("proceed")
        stage = "accepted"
        log.safe_event("startup_wait", stage=stage, last_message=last_message, mode=mode, timeout_seconds=5)
        channel.expect("accepted", 5, peer=process)
        last_message = "accepted"
        log.safe_event("startup_accepted_received", mode=mode, elapsed_ms=int((time.monotonic() - launch_time) * 1000))
        return _StartupAttempt(True, False, True, "update_succeeded" if mode == "updated" else "update_rolled_back")
    except Exception as error:
        code = error_code(error)
        log.safe_event(code, error=error, stage=stage, last_message=last_message, mode=mode,
                       **_process_state(process, launcher))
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
        stopped = _await_exit(process, launcher, log)
        if stopped and not reservation.users:
            log.safe_event("rollback_reservation_begin")
            try:
                reservation.complete_parent_exit()
            except Exception as error:
                log.safe_event("rollback_reservation_failed", error=error)
                raise
            log.safe_event("rollback_reservation_complete")
        return _StartupAttempt(False, stopped, False, code)
    finally:
        if channel is not None:
            channel.close()
        if process is not None:
            process.close()
        for handle in handles:
            Native().close(handle)


def finish_update(request, install_result, storage, operation, reservation, pins):
    """Restart exactly once; rollback only an unconfirmed build whose users exited."""
    log = OperationLog(storage.root, request.operation_id, side="updater")
    journal = _journal(request, log)
    if install_result.ok:
        try:
            attempt = _start(request, reservation, "updated", log)
        finally:
            pins.close()  # Release verified files before any rollback.
        if attempt.confirmed:
            if attempt.acknowledged:
                _cleanup(request, _journal(request), storage, operation, log)
            return HandoffResult(True, attempt.code, request.operation_id,
                                 notice="" if attempt.acknowledged else "update_confirmed_cleanup_pending")
        if not attempt.safe_to_restore:
            log.safe_event("recovery_required", reason="startup_still_running", result_code=attempt.code)
            if journal is not None:
                journal.document["state"] = "recovery_required"
                journal.write()
            return HandoffResult(False, "startup_still_running", request.operation_id)
        try:
            log.safe_event("rollback_begin", reason="startup_failed", result_code=attempt.code)
            journal = _journal(request, log)
            restore_journal(journal, reservation)
        except Exception as error:
            log.safe_event("recovery_required", reason="rollback_failed", error=error)
            if journal is not None:
                journal.document["state"] = "recovery_required"
                journal.write()
            return HandoffResult(False, "installation_recovery_required", request.operation_id)
    elif install_result.code == "installation_recovery_required":
        log.safe_event("recovery_required", reason="installation_failed", result_code=install_result.code)
        return HandoffResult(False, install_result.code, request.operation_id)
    verify_previous(request.installation_path, operation.directory / RECEIPT)
    previous = _start(request, reservation, "restored", log)
    log.safe_event("previous_startup_result", ok=previous.confirmed, result_code=previous.code)
    if previous.confirmed and previous.acknowledged:
        _cleanup(request, _journal(request), storage, operation, log)
    return HandoffResult(False, "update_rolled_back" if previous.confirmed else previous.code, request.operation_id,
                         notice="previous_startup_failed" if previous.confirmed and not previous.acknowledged else "")


def _cleanup(request, journal, storage, operation, log):
    try:
        if journal is not None:
            cleanup_finished(journal, storage, operation)
        else:
            storage.complete_installation(operation)
        log.safe_event("cleanup_ready")
    except Exception as error:
        # A post-commit cleanup error never rolls back a version already in use.
        log.safe_event("cleanup_deferred", stage="cleanup", error=error)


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
                    if record["state"] != "completed" or (storage.root / operation_id / RECEIPT).exists():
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
