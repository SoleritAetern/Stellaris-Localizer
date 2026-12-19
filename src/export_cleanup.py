"""Deferred disposal of export staging; never an export recovery mechanism."""

import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
import time
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QIODevice, QLockFile, QSaveFile


_logger = logging.getLogger(__name__)
_SUFFIX = ".cleanup.json"
_OWNER = "StellarisLocalizer.export"


def _write_record(path, record):
    data = json.dumps(record, ensure_ascii=False).encode("utf-8")
    output = QSaveFile(str(path))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(output.errorString())
    if output.write(data) != len(data):
        output.cancelWriting()
        raise OSError(output.errorString())
    if not output.commit():
        raise OSError(output.errorString())


def _plain(path, *, directory=False):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise ValueError("Export cleanup refuses links, junctions and special files")
    return info


def _inventory(root):
    """Include empty directories; refuse traversal through reparse points."""
    _plain(root, directory=True)
    result = {}

    def visit(folder):
        with os.scandir(folder) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode):
                    _plain(path, directory=True)
                    result[relative] = None
                    visit(path)
                else:
                    _plain(path)
                    with path.open("rb") as stream:
                        result[relative] = hashlib.file_digest(stream, "sha256").hexdigest()

    visit(root)
    if any(Path(name).parts[0] not in ("result", "previous") for name in result):
        raise ValueError("Unrecognised export staging contents")
    return result


def _read_record(marker):
    _plain(marker)
    if marker.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Oversized export cleanup record")
    record = json.loads(marker.read_text(encoding="utf-8"))
    root = marker.with_name(marker.name[:-len(_SUFFIX)])
    if (record.get("owner") != _OWNER or type(record.get("schema")) is not int or record["schema"] != 1
            or record.get("directory") != str(root)
            or not root.name.startswith(".sl-export-")
            or not isinstance(record.get("operation"), str)
            or len(record["operation"]) != 32
            or any(char not in "0123456789abcdef" for char in record["operation"])):
        raise ValueError("Unrecognised export cleanup record")
    if record.get("state") != "ready":
        return root, record
    inventory = record.get("inventory")
    if not isinstance(inventory, dict):
        raise ValueError("Missing export cleanup inventory")
    for name, digest in inventory.items():
        path = Path(name)
        if (not name or path.is_absolute() or path.drive or ".." in path.parts
                or path.as_posix() != name or path.parts[0] not in ("result", "previous")
                or (digest is not None and (not isinstance(digest, str) or len(digest) != 64))):
            raise ValueError("Invalid export cleanup inventory")
    identity = record.get("identity")
    if (not isinstance(identity, list) or len(identity) != 2
            or any(type(part) is not int for part in identity)
            or type(record.get("failures")) is not int or record["failures"] < 0
            or type(record.get("notified")) is not bool
            or type(record.get("first_failure")) not in (int, float)):
        raise ValueError("Invalid export cleanup retry state")
    return root, record


def _delete_completed(root, record):
    if not root.exists():
        return
    info = _plain(root, directory=True)
    if [info.st_dev, info.st_ino] != record["identity"]:
        raise ValueError("Export staging directory was replaced")
    current = _inventory(root)
    expected = record["inventory"]
    if any(name not in expected or digest != expected[name] for name, digest in current.items()):
        raise ValueError("Export staging contains unknown or modified data")
    # Delete recorded files only. A newly added directory/file prevents rmdir;
    # it is never swept up by a recursive removal. Missing files are safe after
    # a partially completed earlier cleanup; the sidecar survives until the end.
    for name, digest in current.items():
        if digest is not None:
            (root / name).unlink()
    for name in sorted((name for name, digest in current.items() if digest is None),
                       key=lambda name: len(Path(name).parts), reverse=True):
        (root / name).rmdir()
    root.rmdir()


def _cleanup(marker, root, record, notify):
    for attempt in range(3):
        try:
            _delete_completed(root, record)
            marker.unlink()
            return
        except OSError as error:
            _logger.exception("Cannot dispose completed export staging: %s", root)
            if attempt < 2:
                time.sleep(0.05 * (attempt + 1))
                continue
            record["failures"] += 1
            record["first_failure"] = record["first_failure"] or time.time()
            actionable = (isinstance(error, PermissionError)
                          or error.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)
                          or getattr(error, "winerror", None) in (5, 32, 33))
            warn = (notify is not None and not record["notified"] and actionable
                    and record["failures"] >= 3 and time.time() - record["first_failure"] >= 60)
            _write_record(marker, record)
            if warn:
                notify(QCoreApplication.translate(
                    "export_cleanup", "Не удаётся автоматически удалить служебные файлы после экспорта в папку {0}. "
                    "Закройте программы, использующие эту папку, и проверьте разрешение на удаление файлов. "
                    "При следующем экспорте программа повторит очистку. Готовые файлы локализации сохранены."
                ).format(root.parent))
                record["notified"] = True
                _write_record(marker, record)
        except ValueError:
            _logger.exception("Preserving unrecognised export staging data: %s", root)
            return


def cleanup_completed_exports(parent, notify=None):
    """Clean only terminal, marked operations in this export location."""
    try:
        markers = list(parent.glob(".sl-export-*" + _SUFFIX))
    except OSError:
        _logger.exception("Cannot list export cleanup records: %s", parent)
        return
    for marker in markers:
        lock = None
        try:
            root, record = _read_record(marker)
            if record.get("state") != "ready":
                continue
            if Path(str(root) + ".lock").exists():
                _plain(Path(str(root) + ".lock"))
            lock = QLockFile(str(root) + ".lock")
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                continue
            # Re-read under the lock; another instance may have just cleaned it.
            root, current = _read_record(marker)
            if current.get("state") == "ready" and current["operation"] == record["operation"]:
                _cleanup(marker, root, current, notify)
        except FileNotFoundError:
            pass
        except Exception:
            _logger.exception("Cannot process export cleanup record: %s", marker)
        finally:
            if lock is not None and lock.isLocked():
                lock.unlock()


class ExportStaging:
    def __init__(self, parent, notify=None):
        cleanup_completed_exports(parent, notify)
        self.path = Path(tempfile.mkdtemp(prefix=".sl-export-", dir=parent)).resolve()
        self.marker = Path(str(self.path) + _SUFFIX)
        self.notify = notify
        self.lock = QLockFile(str(self.path) + ".lock")
        self.lock.setStaleLockTime(0)
        if not self.lock.tryLock(0):
            raise OSError("Cannot lock export staging")
        self.record = {"owner": _OWNER, "schema": 1, "directory": str(self.path),
                       "operation": uuid4().hex, "state": "active"}
        try:
            if self.marker.exists():
                raise OSError("Export staging record already exists")
            _write_record(self.marker, self.record)
        except BaseException:
            self.lock.unlock()
            raise

    def finish(self, safe_to_dispose):
        try:
            if not safe_to_dispose:
                self.record["state"] = "recovery_required"
                _write_record(self.marker, self.record)
                return
            for attempt in range(3):
                try:
                    info = _plain(self.path, directory=True)
                    self.record.update(state="ready", identity=[info.st_dev, info.st_ino],
                                       inventory=_inventory(self.path), failures=0, first_failure=0, notified=False)
                    _write_record(self.marker, self.record)
                    break
                except OSError:
                    _logger.exception("Cannot mark completed export staging: %s", self.path)
                    if attempt == 2:
                        return  # Without a durable terminal record, preserve data.
                    time.sleep(0.05 * (attempt + 1))
            _cleanup(self.marker, self.path, self.record, self.notify)
        except Exception:
            # Maintenance must never turn a committed publication into failure
            # or hide a publication/rollback exception already being propagated.
            _logger.exception("Cannot finish export staging maintenance: %s", self.path)
        finally:
            self.lock.unlock()
