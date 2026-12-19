"""Fixed three-component portable update and rollback. No Qt or general installer.

Never overwrite/delete an uncertain component. Same-volume renames preserve the
installation directory and every root item outside COMPONENTS. Backup and journal
remain until startup confirmation and cleanup.
"""

from dataclasses import dataclass, replace
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import unicodedata
from uuid import uuid4

from ._update_windows import _bind
from .update_archive import (ArchiveError, BUNDLE_ROOT, DISK_RESERVE_BYTES, OwnedPath,
                             check_owned_tree, extract_update, member_parts, remove_owned_tree)
from .update_handoff import HandoffRequest, OperationLog, REQUEST_NAME, error_code, signed_manifest
from .update_installation import (Installation, InstallationLock, InstallationReservation,
                                  MAIN_EXE, _windows, check_write_access, directory_identity, qt_working_directory)
from .update_installation import (INSTALL_JOURNAL_NAME as JOURNAL_NAME,
                                  INSTALL_WORK_PREFIX as WORK_PREFIX, installation_needs_recovery)
from .update_limits import MAX_TREE_PATH_BYTES, MAX_ZIP_ENTRIES
from .update_manifest import PRODUCT
from .update_process import ProtocolError, unique_object
from .update_releases import parse_version
from .update_storage import UpdateStorage, default_root, plain, plain_chain


COMPONENTS = (MAIN_EXE, "Updater.exe", "_internal")
INVENTORY_NAME = ".sl-program-files.json"
MAX_JSON_BYTES = 8 * 1024 ** 2
STATES = frozenset({"preparing", "prepared", "backing_up", "installing", "recovering",
                    "recovery_required", "rolled_back", "awaiting_confirmation", "starting", "confirmed"})
RECEIPT = "workspace.jsonl"
PREPARE_PREFIX = ".sl-prepare-"
CLEANUP_PREFIX = ".sl-cleanup-"
RETRY_DELAYS = (.1, .25)


@dataclass(frozen=True)
class InstallResult:
    ok: bool
    code: str
    operation_id: str = ""
    journal_path: str = ""
    cause: str = ""


def _json(path):
    if not 0 < plain(path).st_size <= MAX_JSON_BYTES:
        raise ProtocolError("invalid_installation_metadata")
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON_BYTES + 1)
    if len(data) > MAX_JSON_BYTES:
        raise ProtocolError("invalid_installation_metadata")
    try:
        value = json.loads(data, object_pairs_hook=unique_object)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProtocolError("invalid_installation_metadata") from error
    return value, hashlib.sha256(data).hexdigest()


def _key(path):
    return unicodedata.normalize("NFC", path).casefold()


def _paths(internal, *, identities=None):
    """Enumerate kinds only; no per-library hashes or baseline generation."""
    plain(internal, directory=True)
    result, seen, size = {}, set(), 0
    pending = [internal]
    while pending:
        current = pending.pop()
        for item in current.iterdir():
            relative = item.relative_to(internal).as_posix()
            member_parts(relative)
            key = _key(relative)
            if key in seen:
                raise ProtocolError("ambiguous_program_paths")
            seen.add(key)
            directory = item.is_dir()
            identity = _identity(item, directory)
            if identities is not None:
                identities["backup/_internal/" + relative] = identity
            result[relative] = directory
            size += len(relative.encode("utf-8"))
            if len(result) > 2 * MAX_ZIP_ENTRIES or size > MAX_TREE_PATH_BYTES:
                raise ProtocolError("inventory_limit")
            if directory:
                pending.append(item)
    return result


def check_inventory(internal, version, digest=None):
    return _checked_inventory(internal, version, digest)[0]


def _checked_inventory(internal, version, digest, *, identities=None):
    """The installed trusted build supplies its inventory; missing never means empty.
    The new inventory arrives inside the authenticated archive, unchanged.
    """
    try:
        document, actual_digest = _json(internal / INVENTORY_NAME)
    except FileNotFoundError as error:
        raise ProtocolError("program_inventory_missing") from error
    if (type(document) is not dict or set(document) != {"format", "product", "version", "paths"}
            or type(document["format"]) is not int or document["format"] != 1
            or document["product"] != PRODUCT or document["version"] != version
            or type(document["paths"]) is not list or not 0 < len(document["paths"]) <= 2 * MAX_ZIP_ENTRIES):
        raise ProtocolError("invalid_program_inventory")
    expected, seen = {}, set()
    for item in document["paths"]:
        if (type(item) is not dict or set(item) != {"path", "directory"}
                or type(item["path"]) is not str or type(item["directory"]) is not bool):
            raise ProtocolError("invalid_program_inventory")
        path = item["path"]
        if "/".join(member_parts(path)) != path or _key(path) in seen:
            raise ProtocolError("invalid_program_inventory")
        seen.add(_key(path))
        expected[path] = item["directory"]
    if expected.get(INVENTORY_NAME) is not False:
        raise ProtocolError("invalid_program_inventory")
    if digest is not None and actual_digest != digest:
        raise ProtocolError("program_inventory_changed")
    paths = _paths(internal, identities=identities)
    if paths != expected:
        raise ProtocolError("unknown_program_data")
    return actual_digest, paths


def _identity(path, directory):
    info = plain(path, directory=directory)
    if not directory and info.st_nlink != 1:
        raise ProtocolError("unsafe_program_link")
    return [info.st_dev, info.st_ino, directory,
            0 if directory else info.st_size, 0 if directory else info.st_mtime_ns]


def _exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def _retry(function):
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return function()
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, 32, 33} or attempt == len(RETRY_DELAYS):
                raise
            time.sleep(RETRY_DELAYS[attempt])


def _unused(path, directory=False, *, log=None, component="", location="", relative_path=".", stage=""):
    """Probe existing users without writing bytes or forcibly closing processes.
    Known processes have already exited; the reservation excludes new participants.
    Real moves still handle races with noncooperative software through rollback.
    """
    if os.name != "nt":
        return
    api = _windows()
    attempt = 0
    def probe():
        nonlocal attempt
        attempt += 1
        handle = api.create(str(path), 0x10000 if directory else 0x40010000,
                            0, None, 3, 0x02200000 if directory else 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            error = ctypes.WinError(ctypes.get_last_error())
            if log is not None:
                result = ("not_retryable" if error.winerror not in {5, 32, 33} else
                          "retries_exhausted" if attempt > len(RETRY_DELAYS) else "retrying")
                log.safe_event("component_access_failed", component=component, location=location,
                               relative_path=relative_path, stage=stage, attempt=attempt,
                               max_attempts=len(RETRY_DELAYS) + 1, result_code=result, error=error)
            raise error
        api.close(handle)
        if attempt > 1 and log is not None:
            log.safe_event("component_access_recovered", component=component, location=location,
                           relative_path=relative_path, stage=stage, attempt=attempt,
                           max_attempts=len(RETRY_DELAYS) + 1, result_code="available")
    _retry(probe)


def _check_component(path, name, version, digest, *, log=None, location="", stage="",
                     cancelled=lambda: False):
    context = dict(log=log, component=name, location=location, stage=stage)
    if name == "_internal":
        _, paths = _checked_inventory(path, version, digest)
        for relative, directory in paths.items():
            if cancelled():
                raise ProtocolError("handoff_cancelled")
            _unused(path / relative, directory, relative_path=relative, **context)
    _unused(path, name == "_internal", relative_path="." if name == "_internal" else name, **context)


def _move_once(source, destination):
    if os.name == "nt":
        move = _bind(_windows().kernel, "MoveFileExW",
                     [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD], wintypes.BOOL)
        # No replace-existing, cross-volume copy fallback, or delayed reboot move.
        if not move(str(source), str(destination), 8):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        source.rename(destination)


def _require_reservation(reservation, installation_id):
    if (not isinstance(reservation, InstallationReservation) or reservation.closed
            or not reservation.users or reservation.owner.closed or not reservation.owner.reserved
            or reservation.owner.installation.identity != installation_id):
        raise ProtocolError("exclusive_installation_required")


class InstallJournal:
    """One document for six fixed moves. Locations are hints; IDs resolve crashes."""
    def __init__(self, path, document, *, log=None):
        self.path, self.document = path, document
        self.log = log
        self.extraction = None  # SHA-256 receipts stay in this Updater only.
        self.workspace = {}
        self.receipt_identity = None

    @property
    def root(self):
        return self.path.parent.parent

    @property
    def backup(self):
        return self.path.parent / "backup"

    @property
    def new(self):
        return self.path.parent / "new" / "extracted" / BUNDLE_ROOT

    def write(self):
        plain_chain(self.path.parent)
        if _identity(self.path.parent, True) != self.document["workspace_identity"]:
            raise ProtocolError("installation_workspace_changed")
        if self.path.parent.name == WORK_PREFIX + self.document["operation_id"]:
            durable, _ = _json(self.path)
            if durable.get("state") in ("confirmed", "rolled_back"):
                raise ProtocolError("installation_already_finalized")
        temporary = self.path.parent / (".journal-" + uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                data = (json.dumps(self.document, separators=(",", ":")) + "\n").encode("utf-8")
                if len(data) > MAX_JSON_BYTES:
                    raise ProtocolError("invalid_installation_metadata")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if self.path.parent.name == PREPARE_PREFIX + self.document["operation_id"]:
                _retry(lambda: _move_once(temporary, self.path))
            else:
                _retry(lambda: os.replace(temporary, self.path))
        except Exception as error:
            if self.log is not None:
                self.log.safe_event("journal_write_failed", stage=self.document["state"], error=error)
            raise
        finally:
            temporary.unlink(missing_ok=True)

    @classmethod
    def load(cls, path, *, log=None, draft=False):
        path = Path(path).absolute()
        root, _ = directory_identity(path.parent.parent)
        path = root / path.parent.name / path.name
        plain_chain(path.parent)
        data, _ = _json(path)
        fields = {"format", "product", "operation_id", "installation_id", "installation_path",
                  "current_version", "target_version", "backup_path", "new_path", "data_path",
                  "workspace_identity", "old", "new", "old_inventory", "new_inventory", "state", "pending", "moves"}
        if (type(data) is not dict or set(data) != fields or type(data["format"]) is not int
                or data["format"] != 1 or data["product"] != PRODUCT
                or not isinstance(data["operation_id"], str) or re.fullmatch(r"[0-9a-f]{32}", data["operation_id"]) is None
                or type(data["state"]) is not str or data["state"] not in STATES):
            raise ProtocolError("invalid_installation_journal")
        journal = cls(path, data, log=log)
        original = journal.root / (WORK_PREFIX + data["operation_id"])
        valid_parent = (path.parent.name == original.name or
                        path.parent.name == CLEANUP_PREFIX + data["operation_id"] and data["state"] in ("confirmed", "rolled_back"))
        if draft:
            valid_parent = (path.parent.name == PREPARE_PREFIX + data["operation_id"]
                            and data["state"] == "prepared" and data["pending"] is None)
        if (path.name != JOURNAL_NAME or not valid_parent
                or data["installation_path"] != str(journal.root)
                or data["backup_path"] != str(original / "backup")
                or data["new_path"] != str(original / "new" / "extracted" / BUNDLE_ROOT)
                or data["data_path"] != str(default_root() / data["operation_id"])
                or _identity(path.parent, True) != data["workspace_identity"]
                or directory_identity(journal.root)[1] != data["installation_id"]):
            raise ProtocolError("invalid_installation_journal")
        for version in (data["current_version"], data["target_version"]):
            if str(parse_version(version)) != version:
                raise ProtocolError("invalid_installation_journal")
        if parse_version(data["target_version"]) <= parse_version(data["current_version"]):
            raise ProtocolError("invalid_installation_journal")
        for name in ("old_inventory", "new_inventory"):
            if data[name] is not None and (not isinstance(data[name], str) or re.fullmatch(r"[0-9a-f]{64}", data[name]) is None):
                raise ProtocolError("invalid_installation_journal")
        for side in ("old", "new"):
            values = data[side]
            if values is None and side == "new":
                continue
            if type(values) is not dict or set(values) != set(COMPONENTS):
                raise ProtocolError("invalid_installation_journal")
            for name, value in values.items():
                if (type(value) is not list or len(value) != 5 or type(value[2]) is not bool
                        or value[2] != (name == "_internal")
                        or any(type(value[i]) is not int or value[i] < 0 for i in (0, 1, 3, 4))
                        or not value[1]):
                    raise ProtocolError("invalid_installation_journal")
        if data["old_inventory"] is None or (data["new"] is None) != (data["new_inventory"] is None):
            raise ProtocolError("invalid_installation_journal")
        if type(data["moves"]) is not dict or set(data["moves"]) != set(COMPONENTS):
            raise ProtocolError("invalid_installation_journal")
        for move in data["moves"].values():
            if (type(move) is not dict or set(move) != {"old", "new"}
                    or move["old"] not in ("root", "backup") or move["new"] not in ("root", "stage")):
                raise ProtocolError("invalid_installation_journal")
        pending = data["pending"]
        if pending is not None and (type(pending) is not dict or set(pending) != {"component", "action"}
                or pending["component"] not in COMPONENTS
                or pending["action"] not in ("backup", "install", "uninstall", "restore")):
            raise ProtocolError("invalid_installation_journal")
        return journal

    def verify_component(self, path, name, *, pins=None):
        prefix = BUNDLE_ROOT + "/" + name
        inventory = tuple(replace(item, path=item.path[len(prefix):].lstrip("/"))
            for item in self.extraction.inventory if item.path == prefix or item.path.startswith(prefix + "/"))
        check_owned_tree(path, inventory, verify_bytes=True, pins=pins)

    def move(self, name, action):
        if self.log is not None:
            self.log.safe_event("component_move_begin", component=name, action=action)
        choices = {"backup": (self.root, self.backup, "old"), "install": (self.new, self.root, "new"),
                   "uninstall": (self.root, self.new, "new"), "restore": (self.backup, self.root, "old")}
        source_root, destination_root, side = choices[action]
        source, destination = source_root / name, destination_root / name
        plain_chain(source.parent)
        plain_chain(destination.parent)
        if _identity(source, name == "_internal") != self.document[side][name] or _exists(destination):
            raise ProtocolError("ambiguous_component_state")
        _check_component(source, name, self.document["current_version" if side == "old" else "target_version"],
                         self.document[side + "_inventory"], log=self.log, stage=action,
                         location={"backup": "root", "install": "stage", "uninstall": "root", "restore": "backup"}[action])
        if action == "install" and self.extraction is None:
            raise ProtocolError("fresh_extraction_required")
        self.document["pending"] = {"component": name, "action": action}
        self.write()  # Durable intention precedes the critical filesystem operation.

        def move_checked():
            if action == "install":
                self.verify_component(source, name)
            elif _identity(source, name == "_internal") != self.document[side][name]:
                raise ProtocolError("ambiguous_component_state")
            _move_once(source, destination)

        try:
            _retry(move_checked)
        except Exception as error:
            if self.log is not None:
                self.log.safe_event("component_move_failed", component=name, action=action, error=error)
            raise
        self.document["moves"][name][side] = {"backup": "backup", "install": "root",
                                              "uninstall": "stage", "restore": "root"}[action]
        self.document["pending"] = None
        self.write()
        if self.log is not None:
            self.log.safe_event("component_move_complete", component=name, action=action)


def _positions(journal, *, check_in_use=True):
    data, locations = journal.document, {}
    plain(journal.backup, directory=True)
    if any(item.name not in COMPONENTS for item in journal.backup.iterdir()):
        raise ProtocolError("unknown_backup_data")
    for name in COMPONENTS:
        found = {}
        for location, root in (("root", journal.root), ("backup", journal.backup), ("stage", journal.new)):
            path = root / name
            if not _exists(path):
                continue
            plain_chain(path.parent)
            identity = _identity(path, name == "_internal")
            side = ("old" if identity == data["old"][name] else
                    "new" if data["new"] is not None and identity == data["new"][name] else None)
            if side is None or side in found or location == ("stage" if side == "old" else "backup"):
                raise ProtocolError("ambiguous_component_state")
            found[side] = location
            version = data["current_version" if side == "old" else "target_version"]
            if check_in_use and (side, location) in {("old", "backup"), ("new", "root")}:
                if journal.log is not None:
                    journal.log.safe_event("rollback_component_check", component=name, location=location)
                try:
                    _check_component(path, name, version, data[side + "_inventory"],
                                     log=journal.log, location=location, stage="rollback_preflight")
                except Exception as error:
                    if journal.log is not None:
                        journal.log.safe_event("rollback_component_failed", component=name, location=location, error=error)
                    raise
            elif name == "_internal":
                check_inventory(path, version, data[side + "_inventory"])
        if "old" not in found or data["new"] is not None and "new" not in found:
            raise ProtocolError("missing_program_component")
        locations[name] = found
    return locations


def restore_journal(journal, reservation):
    """Idempotent recovery based on actual identities, including a pending move."""
    data, log = journal.document, journal.log
    stage = "rollback_preflight"
    if log is not None:
        log.safe_event("rollback_preflight_begin")
    try:
        _require_reservation(reservation, data["installation_id"])
        if directory_identity(journal.root)[1] != data["installation_id"]:
            raise ProtocolError("installation_changed")
        durable = InstallJournal.load(journal.path)
        if durable.document["state"] == "rolled_back":
            return InstallResult(True, "installation_restored", data["operation_id"], str(journal.path))
        if durable.document["state"] == "confirmed":
            if log is not None:
                log.safe_event("rollback_skipped", reason="already_confirmed")
            return InstallResult(True, "installation_already_confirmed", data["operation_id"], str(journal.path))
        if data["new"] is None:
            # Preparation never moves old components; partial staged files are kept.
            for name in COMPONENTS:
                if (_identity(journal.root / name, name == "_internal") != data["old"][name]
                        or _exists(journal.backup / name)):
                    raise ProtocolError("ambiguous_component_state")
            check_inventory(journal.root / "_internal", data["current_version"], data["old_inventory"])
            if log is not None:
                log.safe_event("rollback_preflight_complete")
        else:
            locations = _positions(journal)  # Validate every slot before changing any.
            receipt = Path(data["data_path"]) / RECEIPT
            if _exists(receipt):
                verify_previous(journal.root, receipt, locations=locations, backup=journal.backup)
            if log is not None:
                log.safe_event("rollback_preflight_complete")
            stage = "rollback_moves"
            data["moves"], data["pending"] = locations, None
            data["state"] = "recovering"
            journal.write()
            for name in COMPONENTS:
                if locations[name].get("new") == "root":
                    journal.move(name, "uninstall")
            for name in reversed(COMPONENTS):
                if locations[name]["old"] == "backup":
                    journal.move(name, "restore")
            stage = "rollback_verify"
            if any(value != {"old": "root", "new": "stage"}
                   for value in _positions(journal, check_in_use=False).values()):
                raise ProtocolError("ambiguous_component_state")
        stage = "rollback_journal"
        data["state"], data["pending"] = "rolled_back", None
        journal.write()
        if log is not None:
            log.safe_event("rollback_complete")
        return InstallResult(True, "installation_restored", data["operation_id"], str(journal.path))
    except Exception as error:
        if log is not None:
            log.safe_event("rollback_failed", stage=stage, error=error)
        raise


def _components(directory):
    return {name: _identity(directory / name, name == "_internal") for name in COMPONENTS}


def _check_workspace(journal):
    work = journal.path.parent
    plain_chain(work)
    if any(_identity(work / name, name != JOURNAL_NAME) != identity
           for name, identity in journal.workspace.items()):
        raise ProtocolError("installation_workspace_changed")
    if ({item.name for item in work.iterdir()} != set(journal.workspace) - {""}
            or any(journal.backup.iterdir())
            or {item.name for item in (work / "new").iterdir()} != ({"extracted"} if journal.extraction else set())):
        raise ProtocolError("unknown_preparation_data")
    if JOURNAL_NAME in journal.workspace and _json(journal.path)[0] != journal.document:
        raise ProtocolError("invalid_installation_journal")


def discard_preparation(journal):
    """Only private, unpublished work. Preserve unknown data and ambiguous identities."""
    work = journal.path.parent
    if work.name != PREPARE_PREFIX + journal.document["operation_id"]:
        return
    try:
        _check_workspace(journal)
        if journal.extraction is not None:
            remove_owned_tree(work / "new" / "extracted", journal.extraction.inventory, verify_bytes=True)
        if JOURNAL_NAME in journal.workspace:
            journal.path.unlink()
        (work / "new").rmdir()
        journal.backup.rmdir()
        work.rmdir()
        if journal.receipt_identity is not None:
            receipt = Path(journal.document["data_path"]) / RECEIPT
            if _identity(receipt, False)[:2] == journal.receipt_identity:
                receipt.unlink()
    except Exception as error:
        if journal.log is not None:
            journal.log.safe_event("cleanup_deferred", stage="preparation", error=error)


def _check_target(request, installation):
    if (directory_identity(installation.directory)[1] != request.installation_id
            or HandoffRequest.read(request.directory / REQUEST_NAME) != request):
        raise ProtocolError("installation_changed")
    if installation_needs_recovery(installation.directory):
        raise ProtocolError("previous_installation_not_finalized")
    qt_working_directory(installation.directory, request.installation_id)


def prepare_update(request, storage, operation, reservation, pins, *, log, cancelled):
    """The parent is alive and registered. Updater owns the transferred reservation."""
    installation = reservation.owner.installation
    if (reservation.closed or reservation.owner.closed or not reservation.owner.reserved
            or installation.identity != request.installation_id or operation.operation_id != request.operation_id
            or operation.directory != request.directory):
        raise ProtocolError("invalid_handoff_owner")
    storage.check(operation)
    retry_cleanup(installation, cancelled=cancelled)
    _check_target(request, installation)
    started = preparation_started = time.monotonic()
    manifest = signed_manifest(request)
    log.safe_event("signature_verified", elapsed_ms=int((time.monotonic() - started) * 1000))
    check_write_access(installation)
    root = installation.directory
    old = _components(root)
    identities = {"backup/" + name: identity for name, identity in old.items()}
    old_inventory, _ = _checked_inventory(root / "_internal", request.current_version, None, identities=identities)
    active = root / (WORK_PREFIX + request.operation_id)
    work = root / (PREPARE_PREFIX + request.operation_id)
    work.mkdir()
    data = dict(format=1, product=PRODUCT, operation_id=request.operation_id,
        installation_id=request.installation_id, installation_path=str(root),
        current_version=request.current_version, target_version=request.target_version,
        backup_path=str(active / "backup"), new_path=str(active / "new" / "extracted" / BUNDLE_ROOT),
        data_path=str(request.directory), workspace_identity=_identity(work, True), old=old,
        old_inventory=old_inventory, state="prepared", pending=None,
        moves={name: {"old": "root", "new": "stage"} for name in COMPONENTS})
    journal = InstallJournal(work / JOURNAL_NAME, data, log=log)
    journal.workspace[""] = data["workspace_identity"]
    try:
        for name in ("backup", "new"):
            (work / name).mkdir()
            journal.workspace[name] = _identity(work / name, True)
        _check_workspace(journal)
        for path in (root, work, work / "new", journal.backup):
            pins.enter_context(_windows().pin(path, directory=True))
        # Recovery owns only recorded objects, even if extraction or cleanup stops midway.
        with (operation.directory / RECEIPT).open("x", encoding="utf-8", buffering=1) as receipt:
            journal.receipt_identity = _identity(operation.directory / RECEIPT, False)[:2]

            def record(item):
                name = "new/extracted" + ("/" + item.path if item.path else "")
                identity = [item.device, item.inode, item.directory,
                            0 if item.directory else item.size, 0 if item.directory else item.modified_ns]
                print(json.dumps([name, identity, item.sha256]), file=receipt)

            for name, identity in {**journal.workspace, **identities}.items():
                digest = ""
                if name.startswith("backup/") and not identity[2]:
                    with (root / name.removeprefix("backup/")).open("rb") as source:
                        digest = hashlib.file_digest(source, "sha256").hexdigest()
                print(json.dumps([name, identity, digest]), file=receipt)
            journal.extraction = extract_update(request.archive_path, manifest, work / "new",
                archive_directory=operation.directory, cancelled=cancelled, log=log, record=record)
            receipt.flush()
            os.fsync(receipt.fileno())
        if journal.new.stat().st_dev != root.stat().st_dev:
            raise ProtocolError("cross_volume_staging")
        started = time.monotonic()
        data["new"] = _components(journal.new)
        inventory_path = f"{BUNDLE_ROOT}/_internal/{INVENTORY_NAME}"
        data["new_inventory"] = next((entry.sha256 for entry in journal.extraction.inventory
                                      if entry.path == inventory_path), None)
        if not data["new_inventory"]:
            raise ProtocolError("program_inventory_missing")
        log.safe_event("prepared_access_preflight_begin")
        for name in COMPONENTS:
            if cancelled():
                raise ProtocolError("handoff_cancelled")
            try:
                _check_component(journal.new / name, name, request.target_version, data["new_inventory"],
                    log=log, location="stage", stage="prepared_preflight", cancelled=cancelled)
            except OSError as error:
                if getattr(error, "winerror", None) in (5, 32, 33):
                    raise ProtocolError("prepared_files_busy") from error
                raise
        log.safe_event("prepared_access_preflight_complete", elapsed_ms=int((time.monotonic() - started) * 1000))
        started = time.monotonic()
        try:
            check_owned_tree(work / "new" / "extracted", journal.extraction.inventory,
                             verify_bytes=True, cancelled=cancelled, pins=pins)
        except ArchiveError as error:
            if error.diagnostic.code == "cancelled":
                raise
            raise ProtocolError("prepared_content_changed") from error
        log.safe_event("prepared_content_verified", elapsed_ms=int((time.monotonic() - started) * 1000))
        started = time.monotonic()
        journal.write()
        pins.enter_context(_windows().pin(journal.path))
        journal.workspace[JOURNAL_NAME] = _identity(journal.path, False)
        _check_workspace(journal)
        storage.check(operation)
        _check_target(request, installation)
        check_write_access(installation)
        if _components(root) != old or _components(journal.new) != data["new"]:
            raise ProtocolError("installation_changed")
        check_inventory(root / "_internal", request.current_version, old_inventory)
        if shutil.disk_usage(root).free < max(DISK_RESERVE_BYTES, journal.extraction.total_bytes // 10):
            raise ProtocolError("insufficient_space")
        check_owned_tree(journal.new.parent, journal.extraction.inventory, cancelled=cancelled)
        if cancelled():
            raise ProtocolError("handoff_cancelled")
        log.safe_event("preparation_final_checks", elapsed_ms=int((time.monotonic() - started) * 1000))
        log.safe_event("preparation_complete", elapsed_ms=int((time.monotonic() - preparation_started) * 1000))
        return journal
    except BaseException:
        pins.close()
        discard_preparation(journal)
        raise


def apply_update(request, storage, operation, reservation, prepared, pins, *, log):
    """Only after COMMIT and actual process exit. Never reopen the ZIP here."""
    journal = None
    try:
        started = time.monotonic()
        _require_reservation(reservation, request.installation_id)
        installation = reservation.owner.installation
        _check_target(request, installation)
        if (operation.operation_id != request.operation_id or prepared.extraction is None
                or prepared.path != installation.directory / (PREPARE_PREFIX + request.operation_id) / JOURNAL_NAME):
            raise ProtocolError("invalid_handoff_owner")
        data = prepared.document
        if _components(installation.directory) != data["old"]:
            raise ProtocolError("installation_changed")
        for name in COMPONENTS:
            _check_component(installation.directory / name, name, request.current_version, data["old_inventory"],
                             log=log, location="root", stage="installation_preflight")
        check_owned_tree(prepared.new.parent, prepared.extraction.inventory)
        storage.retain_installation(operation)
        active = installation.directory / (WORK_PREFIX + request.operation_id)
        # Windows cannot rename a directory while its descendants are pinned.
        pins.close()

        def publish():
            _check_workspace(prepared)
            _move_once(prepared.path.parent, active)

        _retry(publish)
        journal = prepared
        journal.path = active / JOURNAL_NAME
        # Keep the transaction containers stable while moving their children.
        for directory in (journal.root, active, journal.backup, active / "new", journal.new.parent, journal.new):
            pins.enter_context(_windows().pin(directory, directory=True))
        _check_workspace(journal)
        log.safe_event("final_checks_complete", elapsed_ms=int((time.monotonic() - started) * 1000))
        started = time.monotonic()
        data["state"] = "backing_up"
        for name in COMPONENTS:
            journal.move(name, "backup")
        data["state"] = "installing"
        for name in reversed(COMPONENTS):
            journal.move(name, "install")
        log.safe_event("components_moved", elapsed_ms=int((time.monotonic() - started) * 1000))
        started = time.monotonic()
        for name in COMPONENTS:
            journal.verify_component(journal.root / name, name, pins=pins)
        log.safe_event("installed_content_verified", elapsed_ms=int((time.monotonic() - started) * 1000))
        data["state"] = "awaiting_confirmation"
        journal.write()
        return InstallResult(True, "installation_awaiting_confirmation", request.operation_id, str(journal.path))
    except Exception as error:
        pins.close()
        cause = error_code(error)
        if log is not None:
            log.safe_event("installation_failed", error=error)
        if journal is None:
            return InstallResult(False, cause, request.operation_id)
        if journal.document["state"] == "awaiting_confirmation":
            # The final journal write itself failed: do not treat the in-memory
            # state as a durable commit and claim that rollback already happened.
            journal.document["state"] = "installing"
        try:
            restore_journal(journal, reservation)
            return InstallResult(False, "installation_failed_rolled_back", request.operation_id, str(journal.path), cause)
        except Exception as rollback_error:
            if log is not None:
                log.safe_event("recovery_required", reason="installation_rollback_failed", error=rollback_error)
            journal.document["state"] = "recovery_required"
            try:
                journal.write()
            except Exception:
                pass  # Last durable intention and every uncertain file remain intact.
            return InstallResult(False, "installation_recovery_required", request.operation_id, str(journal.path), cause)


def recover_installation(path):
    """Explicit standalone recovery; never applies a new build or starts an app."""
    journal = operation = storage = lock = reservation = None
    try:
        journal = InstallJournal.load(path)
        data = journal.document
        journal.log = OperationLog.optional(default_root(), data["operation_id"], side="recovery")
        if journal.log is not None:
            journal.log.safe_event("recovery_begin")
        if data["state"] == "confirmed":
            return InstallResult(True, "installation_already_confirmed", data["operation_id"], str(journal.path))
        if getattr(sys, "frozen", False) and not Path(sys.executable).samefile(Path(data["data_path"]) / "Updater.exe"):
            raise ProtocolError("recovery_updater_not_external")
        installation = Installation("invalid_bundle", journal.root, journal.root / MAIN_EXE, data["installation_id"])
        lock = InstallationLock(installation)
        reservation = lock.try_reserve()
        journal = InstallJournal.load(path, log=journal.log)
        data = journal.document
        if data["state"] in ("confirmed", "rolled_back"):
            return InstallResult(True, "installation_already_finalized", data["operation_id"], str(journal.path))
        storage = UpdateStorage(default_root())
        operation = storage.adopt_handoff(data["operation_id"], retained=True)
        storage.retain_installation(operation)
        return restore_journal(journal, reservation)
    except Exception as error:
        if journal is not None and journal.log is not None:
            journal.log.safe_event("recovery_failed", error=error)
        if journal is not None and reservation is not None:
            journal.document["state"] = "recovery_required"
            try:
                journal.write()
            except Exception:
                pass
        return InstallResult(False, "installation_recovery_required", journal.document["operation_id"] if journal else "",
                             str(journal.path) if journal else "", error_code(error))
    finally:
        if operation is not None:
            storage.detach(operation.operation_id)
            if journal is not None and journal.log is not None:
                journal.log.safe_event("operation_detached")
        if lock is not None:
            lock.close()
            if journal is not None and journal.log is not None:
                journal.log.safe_event("installation_lock_closed")
        if journal is not None and journal.log is not None:
            journal.log.safe_event("recovery_finished")


def _read_receipts(receipt):
    plain_chain(receipt.parent)
    if _identity(receipt, False)[3] > 16 * MAX_JSON_BYTES:
        raise ProtocolError("inventory_limit")
    expected = {}
    with receipt.open("rb") as stream:
        for line in stream:
            name, identity, digest = json.loads(line)
            if type(name) is not str or name in expected or len(expected) > 4 * MAX_ZIP_ENTRIES + 16:
                raise ProtocolError("invalid_installation_metadata")
            expected[name] = identity, digest
    return expected


def verify_previous(root, receipt, *, locations=None, backup=None):
    expected = _read_receipts(receipt)
    pending = []
    for name in COMPONENTS:
        source = backup if locations and locations[name]["old"] == "backup" else root
        pending.append((source, source / name))
    while pending:
        source, path = pending.pop()
        name = "backup/" + path.relative_to(source).as_posix()
        identity, digest = expected.get(name, (None, None))
        directory = path.is_dir()
        if _identity(path, directory) != identity:
            raise ProtocolError("ambiguous_component_state")
        if directory:
            pending.extend((source, child) for child in path.iterdir())
        else:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ProtocolError("previous_content_changed")


def _owned_workspace(work, operation, *, journal=None):
    """Match only actual descendants to the Updater's independent creation receipts."""
    plain_chain(work)
    expected = _read_receipts(operation.directory / RECEIPT)
    state = journal.document["state"] if journal else "preparing"
    inventory, pending = [], [work]
    while pending:
        path = pending.pop()
        name = path.relative_to(work).as_posix() if path != work else ""
        directory = path.is_dir()
        actual = _identity(path, directory)
        if name == JOURNAL_NAME:
            if journal is None or _json(path)[0] != journal.document:
                raise ProtocolError("invalid_installation_journal")
        else:
            identity, digest = expected.get(name, (None, None))
            bundle = "new/extracted/" + BUNDLE_ROOT
            if name not in ("", "backup", "new", "new/extracted", bundle):
                if not any(name.startswith(prefix) and (name[len(prefix):] in COMPONENTS
                           or name[len(prefix):].startswith("_internal/")) for prefix in ("backup/", bundle + "/")):
                    raise ProtocolError("unknown_cleanup_data")
            if (identity != actual or name.startswith("backup/") and state != "confirmed"
                    or name.startswith("new/extracted/" + BUNDLE_ROOT + "/") and state == "confirmed"):
                raise ProtocolError("unknown_cleanup_data")
            if name.startswith(("backup/", "new/extracted/")):
                _unused(path, directory)
            if not directory:
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise ProtocolError("prepared_content_changed")
        inventory.append(OwnedPath(name, directory, actual[0], actual[1], actual[3], actual[4]))
        if directory:
            pending.extend(path.iterdir())
    return tuple(inventory)


def cleanup_finished(journal, storage, operation):
    journal = InstallJournal.load(journal.path, log=journal.log)
    data, work = journal.document, journal.path.parent
    if (data["state"] not in ("confirmed", "rolled_back") or data["pending"] is not None
            or data["operation_id"] != operation.operation_id or str(operation.directory) != data["data_path"]):
        raise ProtocolError("installation_not_confirmed")
    storage.check(operation)
    destination = journal.root / (CLEANUP_PREFIX + data["operation_id"])
    if operation.record["state"] != "completed":
        # Never discard the only copy when the effective installation is ambiguous.
        locations = _positions(journal, check_in_use=False)
        expected = {"old": "backup", "new": "root"} if data["state"] == "confirmed" else {"old": "root", "new": "stage"}
        if any(value != expected for value in locations.values()):
            raise ProtocolError("ambiguous_component_state")
        # Preserve evidence of terminal placement even if the next release supersedes it.
        storage.complete_installation(operation)
    inventory = _owned_workspace(work, operation, journal=journal)
    if work != destination:
        _retry(lambda: _move_once(work, destination))
    remove_owned_tree(destination, inventory)
    (operation.directory / RECEIPT).unlink()


def retry_cleanup(installation, *, cancelled=lambda: False):
    """Run on startup and before a new installation. A live operation retains its lease."""
    root = installation.directory
    if directory_identity(root)[1] != installation.identity or installation_needs_recovery(root):
        return
    storage = UpdateStorage(default_root())
    for work in root.iterdir():
        if cancelled():
            raise ProtocolError("handoff_cancelled")
        match = re.fullmatch(r"(\.sl-(?:prepare|update|cleanup)-)([0-9a-f]{32})", work.name)
        if match is None:
            continue
        prefix, op = match.groups()
        operation = None
        try:
            request = HandoffRequest.read(storage.root / op / REQUEST_NAME)
            if request.installation_id != installation.identity or str(request.installation_path) != str(root):
                continue
            if any(_exists(root / (other + op)) for other in (PREPARE_PREFIX, WORK_PREFIX, CLEANUP_PREFIX)
                   if other != prefix):
                continue
            plain_chain(work)
            path = work / JOURNAL_NAME
            empty_cleanup = prefix == CLEANUP_PREFIX and not any(work.iterdir())
            if prefix != PREPARE_PREFIX and not empty_cleanup:
                journal = InstallJournal.load(path)
                if journal.document["state"] not in ("confirmed", "rolled_back"):
                    continue
            operation = storage.adopt_handoff(op, retained=True)
            if operation.record["version"] != request.target_version:
                raise ProtocolError("invalid_handoff_owner")
            if empty_cleanup:
                if operation.record["state"] != "completed":
                    raise ProtocolError("installation_not_confirmed")
                _owned_workspace(work, operation)
                work.rmdir()
                (operation.directory / RECEIPT).unlink()
            elif prefix == PREPARE_PREFIX:
                draft = InstallJournal.load(path, draft=True) if _exists(path) else None
                inventory = _owned_workspace(work, operation, journal=draft)
                storage.complete_installation(operation)
                remove_owned_tree(work, inventory)
                (operation.directory / RECEIPT).unlink()
            else:
                cleanup_finished(journal, storage, operation)
            storage.release(op)
        except (ValueError, OSError, TypeError, RecursionError, KeyError) as error:
            log = OperationLog.optional(storage.root, op, side="cleanup")
            if log is not None:
                log.safe_event("cleanup_deferred", stage="retry", error=error)
        finally:
            if op in storage.owned:
                storage.detach(op)
