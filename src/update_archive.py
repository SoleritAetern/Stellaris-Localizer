"""Windows ZIP contract and owned extraction. No Qt.

The caller authenticates the manifest. Hash the archive on the same protected
stream used to extract it. Only this process holds the per-file SHA-256 receipts.
"""

from __future__ import annotations

from copy import copy
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import time
import unicodedata
import zipfile
import zlib

from .update_limits import (ALLOWED_COMPRESSION, MAX_ARCHIVE_BYTES, MAX_UNPACKED_BYTES,
                            MAX_ZIP_ENTRIES, MAX_CENTRAL_DIRECTORY_BYTES, MAX_TREE_PATH_BYTES, MAX_PATH_DEPTH)
from .update_releases import UpdateDiagnostic


BUNDLE_ROOT = "Stellaris Localizer"
EXTRACTION_DIRECTORY = "extracted"
CHUNK_BYTES = 64 * 1024
DISK_RESERVE_BYTES = 64 * 1024 ** 2
# Derived from gui_main.py imports and the onedir spec; not a complete DLL inventory.
REQUIRED_FILES = frozenset({
    "Stellaris Localizer.exe", "Updater.exe", "_internal/base_library.zip",
    "_internal/PySide6/Qt6Core.dll", "_internal/PySide6/Qt6Gui.dll", "_internal/PySide6/Qt6Widgets.dll",
    "_internal/PySide6/Qt6Network.dll", "_internal/PySide6/Qt6Svg.dll",
    "_internal/PySide6/QtCore.pyd", "_internal/PySide6/QtGui.pyd", "_internal/PySide6/QtWidgets.pyd",
    "_internal/PySide6/QtNetwork.pyd", "_internal/PySide6/QtSvg.pyd",
    "_internal/PySide6/plugins/platforms/qwindows.dll",
})


class ArchiveError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.diagnostic = UpdateDiagnostic(code, detail)
        self.cleanup_diagnostic = None


class ArchiveCancelled(ArchiveError):
    def __init__(self):
        super().__init__("cancelled", "Archive preparation cancelled")


@dataclass(frozen=True)
class ArchivePlan:
    entries: tuple[zipfile.ZipInfo, ...]
    total_bytes: int


@dataclass(frozen=True)
class OwnedPath:
    path: str
    directory: bool
    device: int
    inode: int
    size: int
    modified_ns: int
    sha256: str = ""  # In-memory receipt only. Never reconstructed from disk.


@dataclass(frozen=True)
class ExtractedArchive:
    directory: Path
    inventory: tuple[OwnedPath, ...]
    total_bytes: int


def _cancel(cancelled):
    if cancelled():
        raise ArchiveCancelled()


def member_parts(name):
    """Validate Windows names on every OS; return exact POSIX path components."""
    if not isinstance(name, str) or not name or "\\" in name or name.startswith("/"):
        raise ArchiveError("unsafe_archive_path", "Absolute or ambiguous ZIP path")
    bare = name[:-1] if name.endswith("/") else name
    parts = bare.split("/")
    if len(parts) > MAX_PATH_DEPTH:
        raise ArchiveError("archive_limit", "ZIP path depth exceeds the limit")
    for part in parts:
        stem = part.split(".", 1)[0].rstrip(" ").casefold()
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or any(ord(char) < 32 or ord(char) == 127 or char in '<>:"|?*' for char in part)
                or stem in {"con", "prn", "aux", "nul", "clock$", "conin$", "conout$"}
                or re.fullmatch(r"(?:com|lpt)[1-9¹²³]", stem)
                or re.fullmatch(r"[^.]{1,6}~[0-9]+(?:\..*)?", part, re.IGNORECASE)):
            raise ArchiveError("unsafe_archive_path", "Invalid or reserved Windows filename")
        try:
            if len(part.encode("utf-16-le")) > 510:
                raise ValueError()
        except (ValueError, UnicodeError) as error:
            raise ArchiveError("unsafe_archive_path", "Invalid Windows filename length/encoding") from error
    return tuple(parts)


def _plain(path, directory=False):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not directory and info.st_nlink != 1
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise ArchiveError("unsafe_extraction_path", "Links, reparse points and special files are forbidden")
    return info


def _chain(path):
    for parent in reversed((path, *path.parents)):
        try:
            parent.lstat()
        except FileNotFoundError:
            continue
        _plain(parent, True)


def _snapshot(root, path, directory, sha256=""):
    info = _plain(path, directory)
    if info.st_ino <= 0:
        raise ArchiveError("unsafe_extraction_path", "Filesystem does not expose stable file identities")
    return OwnedPath("" if path == root else path.relative_to(root).as_posix(), directory,
                     info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, sha256)


def inventory_data(inventory):
    return [[item.path, item.directory, item.device, item.inode, item.size, item.modified_ns] for item in inventory]


def read_inventory(value):
    if type(value) is not list or not 0 < len(value) <= 2 * MAX_ZIP_ENTRIES + 1:
        raise ArchiveError("cleanup_preserved", "Invalid extraction inventory")
    result, seen = [], set()
    for row in value:
        if (type(row) is not list or len(row) != 6 or type(row[0]) is not str or type(row[1]) is not bool
                or any(type(number) is not int or number < 0 for number in row[2:])):
            raise ArchiveError("cleanup_preserved", "Invalid extraction inventory row")
        if row[0]:
            member_parts(row[0])
        elif not row[1]:
            raise ArchiveError("cleanup_preserved", "Extraction root must be a directory")
        if row[0] in seen:
            raise ArchiveError("cleanup_preserved", "Duplicate extraction inventory path")
        seen.add(row[0])
        result.append(OwnedPath(*row))
    if "" not in seen:
        raise ArchiveError("cleanup_preserved", "Missing extraction root identity")
    return tuple(result)


def _verify_bytes(path, item, cancelled):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino, info.st_nlink, info.st_size) != (item.device, item.inode, 1, item.size):
            raise ArchiveError("prepared_content_changed", "Prepared file replaced")
        remaining = item.size
        while remaining:
            _cancel(cancelled)
            block = stream.read(min(remaining, 1024 * 1024))
            if not block:
                raise ArchiveError("prepared_content_changed", "Short prepared file")
            remaining -= len(block)
            digest.update(block)
        if stream.read(1) or digest.hexdigest() != item.sha256:
            raise ArchiveError("prepared_content_changed", "Prepared file digest mismatch")


def check_owned_tree(root, inventory, *, check_contents=True, verify_bytes=False,
                     cancelled=lambda: False, pins=None):
    """Match the exact receipt. Installation also requires SHA-256 from the signed ZIP."""
    root = Path(root).absolute()
    _chain(root.parent)
    expected = {item.path: item for item in inventory}
    if "" not in expected or not verify_bytes and not expected[""].directory:
        raise ArchiveError("cleanup_preserved", "Missing extraction ownership")
    found, stack = {}, [root]
    while stack:
        path = stack.pop()
        relative = "" if path == root else path.relative_to(root).as_posix()
        item = expected.get(relative)
        if item is None:
            raise ArchiveError("cleanup_preserved", "Unknown extracted contents")
        _cancel(cancelled)
        if pins is not None:
            from .update_installation import _windows
            pins.enter_context(_windows().pin(path, directory=item.directory))
        info = _plain(path, item.directory)
        if (info.st_dev, info.st_ino) != (item.device, item.inode):
            raise ArchiveError("cleanup_preserved", "Extracted file identity changed")
        if check_contents and not item.directory and (info.st_size, info.st_mtime_ns) != (item.size, item.modified_ns):
            raise ArchiveError("cleanup_preserved", "Extracted file changed")
        if verify_bytes and not item.directory:
            _verify_bytes(path, item, cancelled)
        found[relative] = item
        if item.directory:
            stack.extend(path.iterdir())
    if set(found) != set(expected):
        raise ArchiveError("cleanup_preserved", "Missing owned extracted paths")
    return found


def remove_owned_tree(root, inventory, *, check_contents=True, verify_bytes=False):
    """Remove only an exact owned tree. Unknown/changed data prevents all removal."""
    root = Path(root).absolute()
    found = check_owned_tree(root, inventory, check_contents=check_contents, verify_bytes=verify_bytes)
    # All targets are checked absolute descendants; no rmtree/following links.
    # Keep the terminal journal readable until every other child has gone.
    for relative in sorted(found, key=lambda name: (name.count("/") + bool(name), name != "install.json"), reverse=True):
        path = root / relative if relative else root
        if not path.is_relative_to(root):
            raise ArchiveError("cleanup_preserved", "Cleanup path escaped extraction")
        item = found[relative]
        _chain(path.parent)
        info = _plain(path, item.directory)
        if (info.st_dev, info.st_ino) != (item.device, item.inode):
            raise ArchiveError("cleanup_preserved", "Cleanup identity changed")
        path.rmdir() if item.directory else path.unlink()


def _directory_preflight(source, cancelled):
    """Bound/count central records before ZipFile allocates its entry objects."""
    source.seek(0, 2)
    size = source.tell()
    source.seek(max(0, size - 65557))
    tail = source.read(65557)
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < 22:
        raise ArchiveError("invalid_zip", "Missing ZIP end record")
    end = struct.unpack_from("<4s4H2IH", tail, offset)
    eocd = size - len(tail) + offset
    if offset + 22 + end[7] != len(tail) or end[1] or end[2] or end[3] != end[4]:
        raise ArchiveError("invalid_zip", "Unsupported multipart/trailing ZIP data")
    count, central_size, central_start, boundary = end[4], end[5], end[6], eocd
    if eocd >= 20:
        source.seek(eocd - 20)
        locator = source.read(20)
        if locator.startswith(b"PK\x06\x07"):
            _, disk, position, disks = struct.unpack("<4sIQI", locator)
            if disk or disks != 1 or position > eocd - 76:
                raise ArchiveError("invalid_zip", "Invalid ZIP64 locator")
            source.seek(position)
            data = source.read(56)
            if len(data) != 56:
                raise ArchiveError("invalid_zip", "Truncated ZIP64 end record")
            fields = struct.unpack("<4sQ2H2I4Q", data)
            if (fields[0] != b"PK\x06\x06" or fields[1] < 44 or position + fields[1] + 12 != eocd - 20
                    or fields[4] or fields[5] or fields[6] != fields[7]):
                raise ArchiveError("invalid_zip", "Invalid ZIP64 end record")
            count, central_size, central_start, boundary = fields[7], fields[8], fields[9], position
    if not 0 < count <= MAX_ZIP_ENTRIES or central_size > MAX_CENTRAL_DIRECTORY_BYTES:
        raise ArchiveError("archive_limit", "ZIP directory/count limit exceeded")
    if central_start < 0 or central_start + central_size != boundary:
        raise ArchiveError("invalid_zip", "Invalid ZIP central directory bounds")
    source.seek(central_start)
    actual = 0
    while source.tell() < boundary:
        _cancel(cancelled)
        header = source.read(46)
        if len(header) != 46 or not header.startswith(b"PK\x01\x02"):
            raise ArchiveError("invalid_zip", "Invalid central directory record")
        actual += 1
        lengths = struct.unpack_from("<3H", header, 28)
        if actual > MAX_ZIP_ENTRIES or source.tell() + sum(lengths) > boundary:
            raise ArchiveError("archive_limit", "ZIP central record/count limit exceeded")
        source.seek(sum(lengths), 1)
    if actual != count:
        raise ArchiveError("invalid_zip", "ZIP entry count mismatch")


def _extra_fields(data):
    seen = {}
    while data:
        if len(data) < 4:
            raise ArchiveError("invalid_zip", "Truncated ZIP attributes")
        tag, size = struct.unpack_from("<HH", data)
        payload, data = data[4:4 + size], data[4 + size:]
        if len(payload) != size or tag in seen or tag not in (1, 0x5455, 0x7875, 0x000a):
            raise ArchiveError("unsupported_zip_attributes", "Unsupported/ambiguous ZIP attributes")
        seen[tag] = payload
        if tag == 0x000a:  # NTFS timestamps only; no other attribute interpretation.
            if len(payload) != 32 or payload[:4] != b"\x00" * 4 or payload[4:8] != b"\x01\x00\x18\x00":
                raise ArchiveError("unsupported_zip_attributes", "Unsupported NTFS ZIP attributes")
    return seen


def validate_archive(archive, *, cancelled=lambda: False):
    entries = archive.infolist()
    if not 0 < len(entries) <= MAX_ZIP_ENTRIES:
        raise ArchiveError("archive_limit", "ZIP entry count exceeded")
    nodes, explicit, total, path_bytes, spans = {}, set(), 0, 0, []
    files = {}
    for info in entries:
        _cancel(cancelled)
        if info.orig_filename != info.filename:
            raise ArchiveError("unsafe_archive_path", "ZIP filename was truncated or rewritten")
        parts = member_parts(info.filename)
        if (parts[0] != BUNDLE_ROOT or (len(parts) == 1 and not info.is_dir())
                or (len(parts) > 1 and parts[1] not in ("Stellaris Localizer.exe", "Updater.exe", "_internal"))
                or (len(parts) > 1 and parts[1] != "_internal" and (len(parts) != 2 or info.is_dir()))
                or (len(parts) == 2 and parts[1] == "_internal" and not info.is_dir())):
            raise ArchiveError("invalid_layout", "Unexpected top-level update contents")
        if (info.flag_bits & ~0x080e or info.compress_type not in ALLOWED_COMPRESSION
                or info.create_system not in (0, 3) or info.volume or info.reserved or info.extract_version > 45):
            raise ArchiveError("unsupported_zip", "Encrypted/unsupported ZIP entry")
        mode, dos = info.external_attr >> 16, info.external_attr & 0xffff
        kind = stat.S_IFMT(mode)
        if (kind not in (0, stat.S_IFREG, stat.S_IFDIR) or dos & ~0xb7
                or (kind == stat.S_IFDIR and not info.is_dir()) or (kind == stat.S_IFREG and info.is_dir())
                or (dos & 0x10 and not info.is_dir())):
            raise ArchiveError("unsupported_zip_attributes", "Links/special or inconsistent file attributes")
        if (info.file_size < 0 or info.compress_size < 0 or info.is_dir() and info.file_size != 0
                or info.compress_type == zipfile.ZIP_STORED and info.file_size != info.compress_size):
            raise ArchiveError("invalid_zip", "Invalid ZIP entry size")
        _extra_fields(info.extra)
        total += info.file_size
        if total > MAX_UNPACKED_BYTES:
            raise ArchiveError("archive_limit", "Declared unpacked size exceeded")
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            key = unicodedata.normalize("NFC", path).upper().casefold()
            directory = depth < len(parts) or info.is_dir()
            if key in nodes and nodes[key] != (path, directory):
                raise ArchiveError("archive_conflict", "Case/name or file/directory conflict")
            if depth == len(parts):
                if key in explicit:
                    raise ArchiveError("archive_conflict", "Duplicate ZIP entry")
                explicit.add(key)
            if key not in nodes:
                path_bytes += len(path.encode("utf-8"))
                nodes[key] = path, directory
                if len(nodes) > 2 * MAX_ZIP_ENTRIES or path_bytes > MAX_TREE_PATH_BYTES:
                    raise ArchiveError("archive_limit", "Extracted tree metadata exceeds limits")
        if not info.is_dir():
            files["/".join(parts[1:])] = info.file_size
        # Validate every local header/name/extra and non-overlap before creating files.
        source = archive.fp
        source.seek(info.header_offset)
        header = source.read(30)
        if len(header) != 30 or header[:4] != b"PK\x03\x04":
            raise ArchiveError("invalid_zip", "Invalid ZIP local header")
        flags, method = struct.unpack_from("<HH", header, 6)
        name_size, extra_size = struct.unpack_from("<HH", header, 26)
        raw_name, extra = source.read(name_size), source.read(extra_size)
        name = raw_name.decode("utf-8" if flags & 0x800 else "cp437")
        if flags != info.flag_bits or method != info.compress_type or name != info.orig_filename or len(extra) != extra_size:
            raise ArchiveError("invalid_zip", "Local and central ZIP headers disagree")
        local_extra = _extra_fields(extra)
        crc, compressed, uncompressed = struct.unpack_from("<III", header, 14)
        zip64_descriptor = compressed == 0xffffffff or uncompressed == 0xffffffff
        expanded, cursor = local_extra.get(1, b""), 0
        if uncompressed == 0xffffffff:
            uncompressed = struct.unpack_from("<Q", expanded, cursor)[0]
            cursor += 8
        if compressed == 0xffffffff:
            compressed = struct.unpack_from("<Q", expanded, cursor)[0]
        if flags & 8:
            consistent = crc in (0, info.CRC) and compressed in (0, info.compress_size) and uncompressed in (0, info.file_size)
        else:
            consistent = (crc, compressed, uncompressed) == (info.CRC, info.compress_size, info.file_size)
        if not consistent:
            raise ArchiveError("invalid_zip", "Local and central ZIP sizes/CRC disagree")
        end = source.tell() + info.compress_size
        if info.header_offset < 0 or end > archive.start_dir:
            raise ArchiveError("invalid_zip", "ZIP entry overlaps the directory")
        if flags & 8:
            source.seek(end)
            first = source.read(4)
            descriptor_crc = source.read(4) if first == b"PK\x07\x08" else first
            descriptor_sizes = source.read(16 if zip64_descriptor else 8)
            actual_crc = struct.unpack("<I", descriptor_crc)[0]
            actual_sizes = struct.unpack("<QQ" if zip64_descriptor else "<II", descriptor_sizes)
            if (actual_crc, *actual_sizes) != (info.CRC, info.compress_size, info.file_size):
                raise ArchiveError("invalid_zip", "Invalid streaming ZIP descriptor")
            end = source.tell()
        spans.append((info.header_offset, end))
    spans.sort()
    if spans[0][0] != 0 or spans[-1][1] != archive.start_dir or any(left[1] != right[0] for left, right in zip(spans, spans[1:])):
        raise ArchiveError("invalid_zip", "Prepended, unlisted or overlapping ZIP contents")
    if any(files.get(name, 0) <= 0 for name in REQUIRED_FILES):
        raise ArchiveError("missing_runtime", "Required executable/runtime component is missing or empty")
    for pattern in (r"_internal/python[0-9]+(?:_d)?\.dll", r"_internal/shiboken6/Shiboken(?:\.[^/]+)?\.pyd",
                    r"_internal/shiboken6/(?:lib)?shiboken6[^/]*\.dll", r"_internal/assets/.+"):
        if not any(size > 0 and re.fullmatch(pattern, name, re.IGNORECASE) for name, size in files.items()):
            raise ArchiveError("missing_runtime", "Missing Python, Shiboken or application resources")
    return ArchivePlan(tuple(entries), total)


@contextmanager
def verified_archive_source(archive_path, manifest, *, cancelled=lambda: False):
    """Read-only authenticated-size/hash check shared by extraction and Updater."""
    archive_path = Path(archive_path)
    before = _plain(archive_path)
    if not 0 < before.st_size <= MAX_ARCHIVE_BYTES:
        raise ArchiveError("archive_limit", "Archive size exceeds its limit")
    if before.st_size != manifest.archive.size_bytes:
        raise ArchiveError("size_mismatch", "Archive size changed")
    with ExitStack() as stack:
        if os.name == "nt":
            from .update_installation import _windows
            stack.enter_context(_windows().pin(archive_path))
        source = stack.enter_context(archive_path.open("rb"))
        opened = os.fstat(source.fileno())
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ArchiveError("archive_changed", "Archive identity changed")
        digest, hashed = hashlib.sha256(), 0
        while data := source.read(1024 * 1024):
            _cancel(cancelled)
            hashed += len(data)
            if hashed > manifest.archive.size_bytes or hashed > MAX_ARCHIVE_BYTES:
                raise ArchiveError("archive_limit", "Archive grew beyond its signed size")
            digest.update(data)
        if hashed != manifest.archive.size_bytes:
            raise ArchiveError("size_mismatch", "Archive size changed during verification")
        if digest.hexdigest() != manifest.archive.sha256:
            raise ArchiveError("hash_mismatch", "Archive changed after download")
        yield source
        after = os.fstat(source.fileno())
        if (after.st_size, after.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns):
            raise ArchiveError("archive_changed", "Archive changed while in use")


def verify_archive(archive_path, manifest, *, cancelled=lambda: False):
    """Verify bytes and ZIP contract without creating an extracted tree."""
    with verified_archive_source(archive_path, manifest, cancelled=cancelled) as source:
        _directory_preflight(source, cancelled)
        source.seek(0)
        with zipfile.ZipFile(source) as archive:
            return validate_archive(archive, cancelled=cancelled)


def extract_update(archive_path, manifest, workspace, *, cancelled=lambda: False,
                   progress=lambda done, total: None, phase=lambda name: None,
                   archive_directory=None, log=None, record=None):
    """Verify into NEW workspace/extracted; optionally read another owned archive
    directory when installation staging must be on a different volume. The caller
    retains that directory's lease; all byte/path checks are still performed.
    """
    archive_path, workspace = Path(archive_path).absolute(), Path(workspace).absolute()
    destination = workspace / EXTRACTION_DIRECTORY
    owned, hashes, created = {}, {}, False
    sync_ns = 0
    try:
        _chain(workspace)
        source_root = workspace if archive_directory is None else Path(archive_directory).absolute()
        _chain(source_root)
        if archive_path != source_root / manifest.archive.name or archive_path.name != manifest.archive.name:
            raise ArchiveError("unsafe_extraction_path", "ZIP must belong to its operation workspace")
        if destination.exists() or destination.is_symlink() or destination.is_junction():
            raise ArchiveError("extraction_exists", "Extraction directory already exists")
        phase("checking_structure")
        started = time.monotonic_ns()
        with verified_archive_source(archive_path, manifest, cancelled=cancelled) as source:
            opened = os.fstat(source.fileno())
            _directory_preflight(source, cancelled)
            source.seek(0)
            with zipfile.ZipFile(source) as archive:
                plan = validate_archive(archive, cancelled=cancelled)
                if log is not None:
                    log.safe_event("archive_verified", elapsed_ms=(time.monotonic_ns() - started) // 1_000_000)
                reserve = max(DISK_RESERVE_BYTES, plan.total_bytes // 10)
                if shutil.disk_usage(workspace).free < plan.total_bytes + reserve:
                    raise ArchiveError("insufficient_space", "Not enough free space for extraction plus reserve")
                _cancel(cancelled)
                _chain(workspace)
                destination.mkdir()
                created = True
                owned[""] = _snapshot(destination, destination, True)
                if record is not None:
                    record(owned[""])
                phase("extracting")
                started = time.monotonic_ns()
                total = 0
                progress(0, plan.total_bytes)
                for info in plan.entries:
                    _cancel(cancelled)
                    parts = member_parts(info.filename)
                    path = destination.joinpath(*parts)
                    if not path.is_relative_to(destination) or len(str(path).encode("utf-16-le")) > 65500:
                        raise ArchiveError("unsafe_extraction_path", "Target path escaped or exceeds Windows limits")
                    directory_parts = parts if info.is_dir() else parts[:-1]
                    current = destination
                    for part in directory_parts:
                        _chain(current)
                        current /= part
                        key = current.relative_to(destination).as_posix()
                        if key not in owned:
                            current.mkdir()
                            owned[key] = _snapshot(destination, current, True)
                            if record is not None:
                                record(owned[key])
                        info_dir = _plain(current, True)
                        if (info_dir.st_dev, info_dir.st_ino) != (owned[key].device, owned[key].inode):
                            raise ArchiveError("unsafe_extraction_path", "Created directory was replaced")
                    _chain(path.parent)
                    # Inflate beyond declared size only far enough to detect a lie:
                    # ZipExtFile normally truncates to ZipInfo.file_size.
                    readable = copy(info)
                    readable.file_size = MAX_UNPACKED_BYTES + 1
                    count = 0
                    with archive.open(readable) as incoming:
                        output = None
                        try:
                            if not info.is_dir():
                                digest = hashlib.sha256()
                                output = path.open("xb")
                                owned[path.relative_to(destination).as_posix()] = _snapshot(destination, path, False)
                            while data := incoming.read(min(CHUNK_BYTES, info.file_size - count + 1, MAX_UNPACKED_BYTES - total + 1)):
                                _cancel(cancelled)
                                count += len(data)
                                total += len(data)
                                if count > info.file_size or total > MAX_UNPACKED_BYTES or total > plan.total_bytes:
                                    raise ArchiveError("archive_limit", "Actual unpacked bytes exceed declared size/limits")
                                if output is not None:
                                    digest.update(data)
                                    if output.write(data) != len(data):
                                        raise OSError("Short extracted-file write")
                                progress(total, plan.total_bytes)
                            if count != info.file_size:
                                raise ArchiveError("invalid_zip", "Actual unpacked size differs from metadata")
                            if info.compress_type == zipfile.ZIP_DEFLATED:
                                decoder = getattr(incoming, "_decompressor", None)
                                if decoder is None or not decoder.eof or decoder.unused_data or getattr(incoming, "_compress_left", None) != 0:
                                    raise ArchiveError("invalid_zip", "Truncated or trailing deflate data")
                            if output is not None:
                                sync_start = time.monotonic_ns()
                                output.flush()
                                os.fsync(output.fileno())
                                sync_ns += time.monotonic_ns() - sync_start
                                hashes[path.relative_to(destination).as_posix()] = digest.hexdigest()
                        finally:
                            if output is not None:
                                output.close()
                        if output is not None and record is not None:
                            key = path.relative_to(destination).as_posix()
                            saved = _snapshot(destination, path, False, hashes[key])
                            if (saved.device, saved.inode) != (owned[key].device, owned[key].inode):
                                raise ArchiveError("unsafe_extraction_path", "Extracted identity changed")
                            record(saved)
                _cancel(cancelled)
                after = _plain(archive_path)
                if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                        opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns):
                    raise ArchiveError("archive_changed", "Archive changed during extraction")
        inventory = []
        for key, item in owned.items():
            _cancel(cancelled)
            snapshot = _snapshot(destination, destination / key if key else destination, item.directory,
                                 "" if item.directory else hashes[key])
            if (snapshot.device, snapshot.inode) != (item.device, item.inode):
                raise ArchiveError("unsafe_extraction_path", "Extracted identity changed")
            inventory.append(snapshot)
        if log is not None:
            log.safe_event("archive_extracted", elapsed_ms=(time.monotonic_ns() - started) // 1_000_000,
                           sync_ms=sync_ns // 1_000_000)
        return ExtractedArchive(destination / BUNDLE_ROOT, tuple(inventory), total)
    except (ArchiveError, OSError, ValueError, UnicodeError, zipfile.BadZipFile, RuntimeError, EOFError, zlib.error, struct.error) as error:
        failure = error if isinstance(error, ArchiveError) else ArchiveError("archive_io" if isinstance(error, OSError) else "invalid_zip", type(error).__name__)
        if created:
            try:
                remove_owned_tree(destination, tuple(owned.values()), check_contents=False)
            except (ArchiveError, OSError) as cleanup:
                failure.cleanup_diagnostic = UpdateDiagnostic("cleanup_preserved", type(cleanup).__name__)
        raise failure from (None if error is failure else error)
