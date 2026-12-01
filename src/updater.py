"""Standalone portable update, startup confirmation and pre-commit recovery. No Qt."""

from dataclasses import asdict
from pathlib import Path
import sys
import time

from .update_handoff import (DECISION_SECONDS, HANDSHAKE_SECONDS, PARENT_EXIT_SECONDS,
    HandoffRequest, HandoffResult, OperationLog, error_code, inspect_payload)
from .update_installation import InstallationLock
from .update_process import Channel, ProcessHandle, ProtocolError, current_identity
from .update_storage import UpdateStorage
from .update_apply import apply_update, preflight_installation
from .update_restart import finish_update


def _verify_parent_image(parent, request):
    if not parent.image_path().samefile(request.installation_path / "Stellaris Localizer.exe"):
        raise ProtocolError("untrusted_parent_process")


def run_updater(request_path, channel):
    request = storage = operation = reservation = lock = log = parent = None
    helpers = []
    try:
        request = HandoffRequest.read(request_path)
        storage = UpdateStorage(request.storage_root)
        record = storage._read_record(request.directory)
        if record["state"] != "handoff" or record["pid"] != request.parent.pid or record["version"] != request.target_version:
            raise ProtocolError("invalid_handoff_owner")
        if getattr(sys, "frozen", False) and not Path(sys.executable).samefile(request.directory / "Updater.exe"):
            raise ProtocolError("untrusted_updater_process")
        parent = ProcessHandle(request.parent)
        _verify_parent_image(parent, request)
        if parent.exited:
            raise ProtocolError("parent_exited_before_commit")
        for identity in request.helpers:
            helpers.append(ProcessHandle(identity))
        log = OperationLog(storage.root, request.operation_id)
        log.event("updater_started")
        channel.send("hello", process=asdict(current_identity()))
        deadline = time.monotonic() + HANDSHAKE_SECONDS
        def cancelled():
            if time.monotonic() >= deadline or parent.exited:
                return True
            try:
                message = channel.receive(0)
            except ProtocolError as error:
                if error.code == "handshake_timeout":
                    return False
                return True
            if message != {"kind": "cancel"}:
                raise ProtocolError("invalid_protocol")
            return True
        installation, _, plan = inspect_payload(request, cancelled=cancelled)
        # Fail a legacy/unwritable installation before asking its running parent
        # to quit. Actual process/file/space conditions are repeated by apply_update.
        preflight_installation(installation, request.current_version, plan.total_bytes)
        log.event("payload_verified")
        lock = InstallationLock(installation)
        # Parent still owns the exclusive reservation. Hold this gate through
        # its downgrade and our acquisition; registration never sees a gap.
        with lock.transition():
            channel.send("gate_held")
            channel.expect("released", DECISION_SECONDS, peer=parent)
            operation = storage.adopt_handoff(request.operation_id)
            reservation = lock.accept_parent_reservation_locked()
        channel.send("ready")
        log.event("ready_waiting_commit")
        message = channel.receive(DECISION_SECONDS, peer=parent)
        if message == {"kind": "cancel"}:
            raise ProtocolError("handoff_cancelled")
        if message != {"kind": "commit"}:
            raise ProtocolError("invalid_protocol")
        channel.send("committed")
        log.event("waiting_parent_exit")
        deadline = time.monotonic() + PARENT_EXIT_SECONDS
        pipe_open = True
        while not parent.exited or any(not helper.exited for helper in helpers):
            if time.monotonic() >= deadline:
                raise ProtocolError("parent_exit_timeout")
            if pipe_open:
                try:
                    message = channel.receive(.01)
                    if message == {"kind": "cancel"}:
                        raise ProtocolError("handoff_cancelled")
                    raise ProtocolError("invalid_protocol")
                except ProtocolError as error:
                    if error.code == "peer_disconnected":
                        pipe_open = False  # Expected while a committed parent exits.
                    elif error.code != "handshake_timeout":
                        raise
            else:
                time.sleep(.01)
        if pipe_open:
            try:
                message = channel.receive(0)
                raise ProtocolError("handoff_cancelled" if message == {"kind": "cancel"} else "invalid_protocol")
            except ProtocolError as error:
                if error.code not in ("handshake_timeout", "peer_disconnected"):
                    raise
        reservation.complete_parent_exit()
        storage.check(operation)
        result = apply_update(request, storage, operation, reservation)
        log.safe_event(result.code)
        return finish_update(request, result, storage, operation, reservation)
    except Exception as error:
        code = error_code(error)
        if log is not None:
            log.safe_event(code)
        try:
            channel.send("error", code=code)
        except (OSError, ProtocolError):
            pass
        return HandoffResult(False, code, request.operation_id if request else "")
    finally:
        # Windows cannot reliably delete the running EXE; native locks and the owner PID protect its
        # retained operation.
        actions = []
        if operation is not None:
            actions.append(lambda: storage.detach(operation.operation_id))
        if reservation is not None:
            actions.append(reservation.close)
        if lock is not None:
            actions.append(lock.close)
        actions.extend(process.close for process in (parent, *helpers) if process is not None)
        actions.append(channel.close)
        for close in actions:
            try:
                close()
            except Exception:
                if log is not None:
                    log.safe_event("cleanup_deferred")
