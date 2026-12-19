"""One-shot recovery after loss of the installing process, or on a later ordinary launch."""

from contextlib import ExitStack
from dataclasses import asdict
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import time

from .update_apply import (InstallJournal, InstallResult, JOURNAL_NAME, PREPARE_PREFIX, RECEIPT, WORK_PREFIX,
                           _components, _read_receipts,
                           _identity, check_inventory, restore_journal)
from .update_handoff import (HANDSHAKE_SECONDS, PARENT_EXIT_SECONDS, REQUEST_NAME,
                             HandoffRequest, HandoffResult, OperationLog, _verify_updater_image, error_code)
from .update_installation import Installation, InstallationLock, MAIN_EXE, _windows
from .update_process import Native, ProcessHandle, ProcessIdentity, ProtocolError, current_identity, pipe_channels, spawn_external
from .update_restart import EXIT_SECONDS, finish_update
from .update_storage import UpdateStorage, default_root, plain, plain_chain


def _pending(root):
    for work in root.iterdir():
        if re.fullmatch(re.escape(WORK_PREFIX) + r"[0-9a-f]{32}", work.name):
            journal = InstallJournal.load(work / JOURNAL_NAME)
            if journal.document["state"] not in ("confirmed", "rolled_back"):
                yield journal


def _match(request, journal):
    data = journal.document
    if (request.operation_id != data["operation_id"] or request.installation_id != data["installation_id"]
            or str(request.installation_path) != data["installation_path"]
            or request.current_version != data["current_version"] or request.target_version != data["target_version"]):
        raise ProtocolError("invalid_handoff_owner")


def start_guard(request, *, resume=False):
    """Authenticate the observer before authorizing shutdown. It never applies a package."""
    channel, handles = pipe_channels()
    try:
        try:
            spawn_external([request.directory / "Updater.exe", "--request", request.directory / REQUEST_NAME,
                            "--standby", "--read-handle", str(handles[0]), "--write-handle", str(handles[1])],
                           cwd=request.directory, inherited=handles,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            for handle in handles:
                Native().close(handle)
        channel.send("resume" if resume else "watch", process=asdict(current_identity()))
        message = channel.receive(HANDSHAKE_SECONDS)
        if set(message) != {"kind", "process"} or message["kind"] != "watching":
            raise ProtocolError("invalid_protocol")
        with ProcessHandle(ProcessIdentity.parse(message["process"])) as child:
            _verify_updater_image(child, request)
        return channel
    except BaseException:
        channel.close()
        raise


def resume_on_start(installation):
    """Do not execute an arbitrary path from an old journal or an unverified external EXE."""
    pending = list(_pending(installation.directory))
    if len(pending) != 1:
        return False
    journal = pending[0]
    op = journal.document["operation_id"]
    request = HandoffRequest.read(default_root() / op / REQUEST_NAME)
    _match(request, journal)
    storage = UpdateStorage(request.storage_root)
    record = storage._read_record(request.directory)
    if record["state"] != "installation" or record["version"] != request.target_version:
        return False
    with ExitStack() as pins:
        copies = [path for path in (journal.root / "Updater.exe", journal.backup / "Updater.exe")
                  if path.exists() and _identity(path, False) == journal.document["old"]["Updater.exe"]]
        if len(copies) != 1:
            return False
        digests = []
        for path in (copies[0], request.directory / "Updater.exe"):
            plain_chain(path.parent)
            plain(path)
            pins.enter_context(_windows().pin(path))
            with path.open("rb") as stream:
                digests.append(hashlib.file_digest(stream, "sha256").digest())
        receipts = _read_receipts(request.directory / RECEIPT)
        if (digests[0] != digests[1] or receipts.get("backup/Updater.exe")
                != (journal.document["old"]["Updater.exe"], digests[0].hex())):
            return False
        channel = start_guard(request, resume=True)
        channel.close()
        return True


def resume_interrupted(request, *, watch):
    root, op = request.installation_path, request.operation_id
    log = OperationLog(request.storage_root, op, side="recovery")
    installation = Installation("portable", root, root / MAIN_EXE, request.installation_id)
    storage = UpdateStorage(request.storage_root)
    with ExitStack() as stack:
        lock = stack.enter_context(InstallationLock(installation))
        path = root / (WORK_PREFIX + op) / JOURNAL_NAME
        pending = list(_pending(root))
        if pending and (len(pending) != 1 or pending[0].path != path):
            raise ProtocolError("ambiguous_component_state")
        journal = InstallJournal.load(path, log=log) if path.exists() else None
        if journal is not None:
            _match(request, journal)
            if journal.document["state"] == "confirmed":
                return HandoffResult(True, "installation_already_confirmed", op)
        if not pending and not watch:
            return HandoffResult(True, "installation_already_finalized", op)
        deadline = time.monotonic() + EXIT_SECONDS
        while True:
            try:
                reservation = stack.enter_context(lock.try_reserve())
                break
            except Exception as error:
                if error_code(error) != "other_instances" or time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        if journal is not None:
            journal = InstallJournal.load(path, log=log)
            _match(request, journal)
            if journal.document["state"] == "confirmed":
                return HandoffResult(True, "installation_already_confirmed", op)
        operation = storage.adopt_handoff(op, retained=True)
        stack.callback(storage.detach, op)
        if (operation.record["version"] != request.target_version
                or HandoffRequest.read(request.directory / REQUEST_NAME) != request):
            raise ProtocolError("invalid_handoff_owner")
        if operation.record["state"] == "completed":
            return HandoffResult(True, "installation_already_finalized", op)
        if journal is not None:
            if operation.record["state"] != "installation":
                raise ProtocolError("invalid_handoff_owner")
            plain(operation.directory / RECEIPT)
            restore_journal(journal, reservation)
            if _components(root) != journal.document["old"]:
                raise ProtocolError("ambiguous_component_state")
        else:
            # Lost worker between parent exit and publication. Only the intact old tree may run.
            draft = root / (PREPARE_PREFIX + op) / JOURNAL_NAME
            journal = InstallJournal.load(draft, draft=True)
            _match(request, journal)
            if _components(root) != journal.document["old"]:
                raise ProtocolError("ambiguous_component_state")
        check_inventory(root / "_internal", request.current_version,
                        journal.document["old_inventory"])
        log.safe_event("automatic_restore_complete")
        return finish_update(request, InstallResult(False, "installation_restored", op),
                             storage, operation, reservation, stack)


def run_guard(path, channel):
    request = HandoffRequest.read(path)
    armed = False
    try:
        message = channel.receive(HANDSHAKE_SECONDS)
        if message.get("kind") not in ("watch", "resume") or set(message) != {"kind", "process"}:
            raise ProtocolError("invalid_protocol")
        watch = message["kind"] == "watch"
        if not Path(sys.executable).samefile(request.directory / "Updater.exe"):
            raise ProtocolError("untrusted_updater_process")
        with ProcessHandle(ProcessIdentity.parse(message["process"])) as sender:
            expected = request.directory / "Updater.exe" if watch else request.installation_path / MAIN_EXE
            if sender.exited or not sender.image_path().samefile(expected):
                raise ProtocolError("untrusted_parent_process")
            channel.send("watching", process=asdict(current_identity()))
            if watch:
                signal = channel.receive(HANDSHAKE_SECONDS)
                if signal == {"kind": "done"}:
                    return HandoffResult(True, "observer_cancelled", request.operation_id)
                if signal != {"kind": "arm"}:
                    raise ProtocolError("invalid_protocol")
            armed = True
            # This is the observer's lifetime, not a deadline extension for a protocol message.
            if sender.api.wait(sender.handle, 0xffffffff if watch else PARENT_EXIT_SECONDS * 1000) != 0:
                raise ProtocolError("parent_exit_timeout")
            if watch:
                try:
                    channel.expect("done", 0)
                    return HandoffResult(True, "observer_finished", request.operation_id)
                except ProtocolError as error:
                    if error.code not in ("peer_disconnected", "handshake_timeout"):
                        raise
        result = resume_interrupted(request, watch=watch)
        if not result.ok and result.code != "update_rolled_back":
            # Recovery verified the previous files. Only their startup failed.
            log = OperationLog.optional(request.storage_root, request.operation_id, side="recovery")
            if log is not None:
                log.safe_event("previous_startup_failed", result_code=result.code)
            return HandoffResult(False, result.code, request.operation_id, notice="previous_startup_failed")
        return result
    except Exception as error:
        log = OperationLog.optional(request.storage_root, request.operation_id, side="recovery")
        if log is not None:
            log.safe_event("automatic_recovery_deferred", error=error)
        return HandoffResult(False, error_code(error), request.operation_id,
                             notice="installation_recovery_required" if armed else "")
    finally:
        channel.close()
