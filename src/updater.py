"""Standalone portable update, startup confirmation and pre-commit recovery. No Qt."""

from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
import sys
import time

from .update_handoff import (DECISION_SECONDS, PARENT_EXIT_SECONDS,
    HandoffRequest, HandoffResult, OperationLog, error_code, target_installation)
from .update_installation import InstallationLock
from .update_process import Channel, ProcessHandle, ProtocolError, current_identity
from .update_storage import UpdateStorage
from .update_apply import apply_update, discard_preparation, prepare_update
from .update_restart import finish_update
from .update_recovery import start_guard


def _verify_parent_image(parent, request):
    if not parent.image_path().samefile(request.installation_path / "Stellaris Localizer.exe"):
        raise ProtocolError("untrusted_parent_process")


def run_updater(request_path, channel):
    request = storage = operation = reservation = lock = log = parent = None
    helpers = []
    guard = prepared = None
    parent_stopped = False
    pins = ExitStack()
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
        log = OperationLog(storage.root, request.operation_id, side="updater")
        log.event("updater_started")
        channel.send("hello", process=asdict(current_identity()))
        installation = target_installation(request)
        lock = InstallationLock(installation)
        # Parent still owns the exclusive reservation. Hold this gate through
        # its downgrade and our acquisition; registration never sees a gap.
        with lock.transition():
            channel.send("gate_held")
            channel.expect("released", DECISION_SECONDS, peer=parent)
            operation = storage.adopt_handoff(request.operation_id)
            reservation = lock.accept_parent_reservation_locked()
        channel.send("preparing")
        progress = time.monotonic()

        def cancelled():
            nonlocal progress
            if parent.exited:
                return True
            try:
                message = channel.receive(0)
            except ProtocolError as error:
                if error.code != "handshake_timeout":
                    return True
                now = time.monotonic()
                if now - progress >= 1:
                    channel.send("progress")
                    progress = now
                return False
            if message != {"kind": "cancel"}:
                raise ProtocolError("invalid_protocol")
            return True

        prepared = prepare_update(request, storage, operation, reservation, pins, log=log, cancelled=cancelled)
        guard = start_guard(request)
        _verify_parent_image(parent, request)
        channel.send("ready")
        log.safe_event("ready_waiting_commit")
        message = channel.receive(DECISION_SECONDS, peer=parent)
        if message == {"kind": "cancel"}:
            raise ProtocolError("handoff_cancelled")
        if message != {"kind": "commit"}:
            raise ProtocolError("invalid_protocol")
        guard.send("arm")
        exit_started = time.monotonic()
        channel.send("committed")
        log.safe_event("waiting_parent_exit")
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
        parent_stopped = True
        reservation.complete_parent_exit()
        log.safe_event("parent_exited", elapsed_ms=int((time.monotonic() - exit_started) * 1000))
        result = apply_update(request, storage, operation, reservation, prepared, pins, log=log)
        log.safe_event(result.code)
        final = finish_update(request, result, storage, operation, reservation, pins)
        if final.ok or final.code == "update_rolled_back":
            try:
                guard.send("done")
            except ProtocolError as error:
                log.safe_event("observer_disconnected", error=error)
        log.safe_event("updater_result", ok=final.ok, result_code=final.code)
        return final
    except Exception as error:
        code = error_code(error)
        if log is not None:
            log.safe_event(code, error=error)
        try:
            channel.send("error", code=code)
        except (OSError, ProtocolError):
            pass
        return HandoffResult(False, code, request.operation_id if request else "",
                             notice=code if code == "parent_exit_timeout" else "")
    finally:
        # Windows cannot reliably delete the running EXE; native locks and the owner PID protect its
        # retained operation.
        actions = [("pins_released", pins.close)]
        if guard is not None:
            if not parent_stopped:
                actions.append(("observer_disarmed", lambda: guard.send("done")))
            actions.append(("observer_closed", guard.close))
        if prepared is not None:
            actions.append(("preparation_closed", lambda: discard_preparation(prepared)))
        if operation is not None:
            actions.append(("operation_detached", lambda: storage.detach(operation.operation_id)))
        if reservation is not None:
            actions.append(("reservation_closed", reservation.close))
        if lock is not None:
            actions.append(("installation_lock_closed", lock.close))
        actions.extend(("process_handle_closed", process.close) for process in (parent, *helpers) if process is not None)
        actions.append(("channel_closed", channel.close))
        for stage, close in actions:
            try:
                close()
                if log is not None:
                    log.safe_event(stage)
            except Exception as error:
                if log is not None:
                    log.safe_event("cleanup_deferred", stage=stage, error=error)
        if log is not None:
            log.safe_event("updater_finished")
