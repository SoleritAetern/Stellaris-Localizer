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
from .update_archive import BUNDLE_ROOT, OwnedPath, check_owned_tree, extract_update, member_parts, remove_owned_tree
from .update_handoff import error_code, inspect_payload
from .update_installation import (Installation, InstallationLock, InstallationReservation,
                                  MAIN_EXE, _windows, check_write_access, directory_identity)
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


def _paths(internal):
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
            info = item.lstat()
            directory = item.is_dir()
            plain(item, directory=directory)
            result[relative] = directory
            size += len(relative.encode("utf-8"))
            if len(result) > 2 * MAX_ZIP_ENTRIES or size > MAX_TREE_PATH_BYTES:
                raise ProtocolError("inventory_limit")
            if directory:
                pending.append(item)
    return result


def check_inventory(internal, version, digest=None):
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
    if _paths(internal) != expected:
        raise ProtocolError("unknown_program_data")
    return actual_digest


def _identity(path, directory):
    info = plain(path, directory=directory)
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


def _unused(path, directory=False):
    """Probe existing users without writing bytes or forcibly closing processes.
    Known processes have already exited; the reservation excludes new participants.
    Real moves still handle races with noncooperative software through rollback.
    """
    if os.name != "nt":
        return
    api = _windows()
    def probe():
        handle = api.create(str(path), 0x10000 if directory else 0x40010000,
                            0, None, 3, 0x02200000 if directory else 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        api.close(handle)
    _retry(probe)


def _check_component(path, name, version, digest):
    if name == "_internal":
        check_inventory(path, version, digest)
        for relative, directory in _paths(path).items():
            _unused(path / relative, directory)
    _unused(path, name == "_internal")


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
    def __init__(self, path, document):
        self.path, self.document = path, document
        self.new_tree_inventory = None  # Fresh extraction receipts, never trusted across processes.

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
        temporary = self.path.parent / (".journal-" + uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                data = (json.dumps(self.document, separators=(",", ":")) + "\n").encode("utf-8")
                if len(data) > MAX_JSON_BYTES:
                    raise ProtocolError("invalid_installation_metadata")
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            _retry(lambda: os.replace(temporary, self.path))
        finally:
            temporary.unlink(missing_ok=True)

    @classmethod
    def load(cls, path):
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
        journal = cls(path, data)
        original = journal.root / (WORK_PREFIX + data["operation_id"])
        valid_parent = (path.parent.name == original.name or
                        path.parent.name == CLEANUP_PREFIX + data["operation_id"] and data["state"] in ("confirmed", "rolled_back"))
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

    def move(self, name, action):
        choices = {"backup": (self.root, self.backup, "old"), "install": (self.new, self.root, "new"),
                   "uninstall": (self.root, self.new, "new"), "restore": (self.backup, self.root, "old")}
        source_root, destination_root, side = choices[action]
        source, destination = source_root / name, destination_root / name
        plain_chain(source.parent)
        plain_chain(destination.parent)
        if _identity(source, name == "_internal") != self.document[side][name] or _exists(destination):
            raise ProtocolError("ambiguous_component_state")
        _check_component(source, name, self.document["current_version" if side == "old" else "target_version"],
                         self.document[side + "_inventory"])
        if action == "install" and name == "_internal":
            if self.new_tree_inventory is None:
                raise ProtocolError("fresh_extraction_required")
            check_owned_tree(source, self.new_tree_inventory)
        self.document["pending"] = {"component": name, "action": action}
        self.write()  # Durable intention precedes the critical filesystem operation.
        _retry(lambda: _move_once(source, destination))
        self.document["moves"][name][side] = {"backup": "backup", "install": "root",
                                              "uninstall": "stage", "restore": "root"}[action]
        self.document["pending"] = None
        self.write()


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
            if check_in_use:
                _check_component(path, name, version, data[side + "_inventory"])
            elif name == "_internal":
                check_inventory(path, version, data[side + "_inventory"])
        if "old" not in found or data["new"] is not None and "new" not in found:
            raise ProtocolError("missing_program_component")
        locations[name] = found
    return locations


def restore_journal(journal, reservation):
    """Idempotent recovery based on actual identities, including a pending move."""
    data = journal.document
    _require_reservation(reservation, data["installation_id"])
    if directory_identity(journal.root)[1] != data["installation_id"]:
        raise ProtocolError("installation_changed")
    if data["state"] == "confirmed":
        return InstallResult(True, "installation_already_confirmed", data["operation_id"], str(journal.path))
    if data["new"] is None:
        # Preparation never moves old components; partial staged files are kept.
        for name in COMPONENTS:
            if (_identity(journal.root / name, name == "_internal") != data["old"][name]
                    or _exists(journal.backup / name)):
                raise ProtocolError("ambiguous_component_state")
        check_inventory(journal.root / "_internal", data["current_version"], data["old_inventory"])
    else:
        locations = _positions(journal)  # Validate every slot before changing any.
        data["state"] = "recovering"
        journal.write()
        for name in COMPONENTS:
            if locations[name].get("new") == "root":
                journal.move(name, "uninstall")
        for name in reversed(COMPONENTS):
            if locations[name]["old"] == "backup":
                journal.move(name, "restore")
    data["state"], data["pending"] = "rolled_back", None
    journal.write()
    return InstallResult(True, "installation_restored", data["operation_id"], str(journal.path))


def apply_update(request, storage, operation, reservation):
    """Only after COMMIT and actual process exit; caller keeps both leases alive."""
    journal = None
    try:
        _require_reservation(reservation, request.installation_id)
        storage.check(operation)
        if operation.operation_id != request.operation_id:
            raise ProtocolError("invalid_handoff_owner")
        installation, manifest, plan = inspect_payload(request)
        old_inventory = preflight_installation(installation, request.current_version, plan.total_bytes)
        for name in COMPONENTS:
            _check_component(installation.directory / name, name, request.current_version, old_inventory)
        old = {name: _identity(installation.directory / name, name == "_internal") for name in COMPONENTS}
        storage.retain_installation(operation)  # Preserve the working Updater even after a crash.
        work = installation.directory / (WORK_PREFIX + request.operation_id)
        work.mkdir()
        backup, stage = work / "backup", work / "new"
        backup.mkdir()
        stage.mkdir()
        data = dict(format=1, product=PRODUCT, operation_id=request.operation_id,
            installation_id=request.installation_id, installation_path=str(installation.directory),
            current_version=request.current_version, target_version=request.target_version,
            backup_path=str(backup), new_path=str(stage / "extracted" / BUNDLE_ROOT),
            data_path=str(request.directory), workspace_identity=_identity(work, True), old=old, new=None,
            old_inventory=old_inventory, new_inventory=None, state="preparing", pending=None,
            moves={name: {"old": "root", "new": "stage"} for name in COMPONENTS})
        journal = InstallJournal(work / JOURNAL_NAME, data)
        journal.write()
        extracted = extract_update(request.archive_path, manifest, stage, archive_directory=operation.directory)
        if extracted.directory.stat().st_dev != installation.directory.stat().st_dev:
            raise ProtocolError("cross_volume_staging")
        new_inventory = check_inventory(extracted.directory / "_internal", request.target_version)
        check_owned_tree(stage / "extracted", extracted.inventory)
        prefix = BUNDLE_ROOT + "/_internal"
        journal.new_tree_inventory = tuple(replace(item, path=item.path[len(prefix):].lstrip("/"))
            for item in extracted.inventory if item.path == prefix or item.path.startswith(prefix + "/"))
        new = {name: _identity(extracted.directory / name, name == "_internal") for name in COMPONENTS}
        data.update(new_inventory=new_inventory, new=new, state="prepared")
        journal.write()
        data["state"] = "backing_up"
        for name in COMPONENTS:
            journal.move(name, "backup")
        data["state"] = "installing"
        for name in reversed(COMPONENTS):
            journal.move(name, "install")
        data["state"] = "awaiting_confirmation"
        journal.write()
        return InstallResult(True, "installation_awaiting_confirmation", request.operation_id, str(journal.path))
    except Exception as error:
        cause = error_code(error)
        if journal is None:
            return InstallResult(False, cause, request.operation_id)
        if journal.document["state"] == "awaiting_confirmation":
            # The final journal write itself failed: do not treat the in-memory
            # state as a durable commit and claim that rollback already happened.
            journal.document["state"] = "installing"
        try:
            restore_journal(journal, reservation)
            return InstallResult(False, "installation_failed_rolled_back", request.operation_id, str(journal.path), cause)
        except Exception:
            journal.document["state"] = "recovery_required"
            try:
                journal.write()
            except Exception:
                pass  # Last durable intention and every uncertain file remain intact.
            return InstallResult(False, "installation_recovery_required", request.operation_id, str(journal.path), cause)


def preflight_installation(installation, current_version, unpacked_bytes):
    """Safe before parent exit; actual sharing probes remain in apply_update."""
    check_write_access(installation)
    inventory = check_inventory(installation.directory / "_internal", current_version)
    if any(re.fullmatch(re.escape(WORK_PREFIX) + r"[0-9a-f]{32}", item.name)
           for item in installation.directory.iterdir()):
        raise ProtocolError("previous_installation_not_finalized")
    if shutil.disk_usage(installation.directory).free < unpacked_bytes + max(64 * 1024**2, unpacked_bytes // 10):
        raise ProtocolError("insufficient_space")
    return inventory


def recover_installation(path):
    """Explicit standalone recovery; never applies a new build or starts an app."""
    journal = operation = storage = lock = reservation = None
    try:
        journal = InstallJournal.load(path)
        data = journal.document
        if data["state"] == "confirmed":
            return InstallResult(True, "installation_already_confirmed", data["operation_id"], str(journal.path))
        if getattr(sys, "frozen", False) and not Path(sys.executable).samefile(Path(data["data_path"]) / "Updater.exe"):
            raise ProtocolError("recovery_updater_not_external")
        installation = Installation("invalid_bundle", journal.root, journal.root / MAIN_EXE, data["installation_id"])
        lock = InstallationLock(installation)
        reservation = lock.try_reserve()
        storage = UpdateStorage(default_root())
        operation = storage.adopt_handoff(data["operation_id"], retained=True)
        storage.retain_installation(operation)
        return restore_journal(journal, reservation)
    except Exception as error:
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
        if lock is not None:
            lock.close()


def cleanup_finished(journal):
    """Only committed/restored artifacts; never delete a partial/unknown tree.
    Rename the owned work directory out of the startup-barrier namespace first,
    so a crash during deletion cannot turn a committed app into a partial install.
    """
    data = journal.document
    if data["state"] not in ("confirmed", "rolled_back"):
        raise ProtocolError("installation_not_confirmed")
    locations = _positions(journal, check_in_use=False)
    expected_location = {"old": "backup", "new": "root"} if data["state"] == "confirmed" else (
        {"old": "root", "new": "stage"} if data["new"] is not None else {"old": "root"})
    if any(value != expected_location for value in locations.values()):
        raise ProtocolError("ambiguous_component_state")
    work = journal.path.parent
    expected = {"": True, JOURNAL_NAME: False, "backup": True, "new": True}
    for path in (work / "new" / "extracted", journal.new):
        if _exists(path):
            expected[path.relative_to(work).as_posix()] = True
    program = journal.backup if data["state"] == "confirmed" else journal.new if data["new"] is not None else None
    if program is not None:
        for name in COMPONENTS:
            prefix = (program / name).relative_to(work).as_posix()
            expected[prefix] = name == "_internal"
            if name == "_internal":
                expected.update({prefix + "/" + path: directory for path, directory in _paths(program / name).items()})
    inventory, stack = [], [work]
    while stack:
        path = stack.pop()
        relative = "" if path == work else path.relative_to(work).as_posix()
        if relative not in expected:
            raise ProtocolError("unknown_cleanup_data")
        directory = expected[relative]
        info = plain(path, directory=directory)
        inventory.append(OwnedPath(relative, directory, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        if directory:
            stack.extend(path.iterdir())
    if {x.path for x in inventory} != set(expected):
        raise ProtocolError("unknown_cleanup_data")
    destination = journal.root / (CLEANUP_PREFIX + data["operation_id"])
    if _exists(destination):
        raise ProtocolError("unknown_cleanup_data")
    _retry(lambda: _move_once(work, destination))
    remove_owned_tree(destination, tuple(inventory))
