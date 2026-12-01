"""Explicit update preparation. Qt networking and all file IO run off the GUI thread.

Prepared paths remain owned/locked until release(operation_id) or shutdown().
prepare() explicitly verifies/extracts an owned PreparedUpdate in the same
worker. No UI, automatic start or external-process ownership handoff.
"""

from dataclasses import dataclass
from enum import Enum
from functools import partial
import hashlib
import os
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from urllib.parse import quote, urlsplit
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QMetaObject, QObject, QThread, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from shiboken6 import isValid

from .app_info import APP_VERSION, GITHUB_URL
from .update_manifest import ManifestError, UpdateManifest, verify_manifest
from .update_releases import (
    BinaryArchive, ReleaseFile, ReleaseInfo, Version, UpdateDiagnostic, MANIFEST_NAME,
    MAX_MANIFEST_BYTES, SIGNATURE_BYTES, SIGNATURE_NAME, archive_name, parse_version,
)
from .update_service import UpdateService
from .update_storage import StorageError, UpdateStorage, plain
from .update_limits import MAX_ARCHIVE_BYTES
from .update_archive import (ArchiveError, ArchiveCancelled, EXTRACTION_DIRECTORY,
                             extract_update, remove_owned_tree)


MANIFEST_TIMEOUT_MS = 30_000  # Per metadata file, including redirects.
ARCHIVE_TIMEOUT_MS = 30 * 60_000
IDLE_TIMEOUT_MS = 30_000
MAX_REDIRECTS = 5
CHUNK_BYTES = 64 * 1024
ASSET_HOSTS = frozenset({"release-assets.githubusercontent.com", "objects.githubusercontent.com",
                         "github-releases.githubusercontent.com"})
_PROCESS_DOWNLOAD_LOCK = Lock()


class DownloadState(str, Enum):
    IDLE = "idle"
    FETCHING_MANIFEST = "fetching_manifest"
    VERIFYING_MANIFEST = "verifying_manifest"
    DOWNLOADING = "downloading"
    VERIFYING_ARCHIVE = "verifying_archive"
    CHECKING_STRUCTURE = "checking_structure"
    EXTRACTING = "extracting"
    READY = "ready"
    EXTRACTED = "extracted"
    ERROR = "error"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class PreparedUpdate:
    version: Version
    operation_id: str
    manifest: UpdateManifest
    directory: Path
    archive_path: Path
    manifest_path: Path
    signature_path: Path


@dataclass(frozen=True)
class DownloadResult:
    state: DownloadState
    operation_id: str
    prepared: PreparedUpdate | None = None
    diagnostic: UpdateDiagnostic | None = None


@dataclass(frozen=True)
class ExtractedUpdate:
    prepared: PreparedUpdate
    directory: Path  # extracted/Stellaris Localizer; not an independent trust credential.


@dataclass(frozen=True)
class ExtractionResult:
    state: DownloadState
    operation_id: str
    extracted: ExtractedUpdate | None = None
    diagnostic: UpdateDiagnostic | None = None


def _https_parts(url):
    if not isinstance(url, str) or any(char.isspace() or ord(char) < 32 or char == "\\" for char in url):
        raise StorageError("unsafe_url", "Invalid release URL")
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.port not in (None, 443) or parts.username is not None
                or parts.password is not None or parts.fragment or not parts.hostname):
            raise ValueError()
    except ValueError as error:
        raise StorageError("unsafe_url", "Release URLs must use HTTPS without credentials") from error
    return parts


def _canonical_asset(release, filename):
    return GITHUB_URL + "/releases/download/" + quote(release.tag, safe="") + "/" + quote(filename, safe="")


def validate_asset_url(url, release, filename, *, redirected=False):
    parts = _https_parts(url)
    expected = urlsplit(_canonical_asset(release, filename))
    if parts.hostname == "github.com":
        if parts.path != expected.path or parts.query:
            raise StorageError("unsafe_url", "Asset is not from the selected repository/release")
    elif not redirected or parts.hostname not in ASSET_HOSTS or not parts.path.startswith("/"):
        raise StorageError("unsafe_redirect", "Unsupported release asset host")


class _Worker(QObject):
    stateChanged = Signal(str, object)
    progressChanged = Signal(str, int, int)
    finished = Signal(object)
    diagnostic = Signal(object)
    released = Signal(str)
    extractionFinished = Signal(object)
    extractionProgressChanged = Signal(str, object, object)

    def __init__(self, cancellation):
        super().__init__()
        self.cancelled = cancellation
        self.storage = None
        self.manager = None
        self.reply = None
        self.timer = None
        self.connections = []
        self.active = False
        self.operation_id = ""
        self.last_ready = None
        self.operation = None
        self.output = None
        self.payload = b""
        self.signature = b""
        self.warnings = []
        self.extracting = False
        self.last_ready_extracted = False

    def _warn(self, diagnostic):
        self.warnings.append(diagnostic)
        self.diagnostic.emit(diagnostic)

    def _state(self, state):
        self.stateChanged.emit(self.operation_id, state)

    @Slot(object, str)
    def start(self, release, operation_id):
        self.extracting = False
        self.last_ready_extracted = False
        self.operation_id = operation_id
        self.last_ready = None
        self.operation = None
        self.manifest = None
        self.active = True
        self.release_info = release
        try:
            if self.cancelled.is_set():
                self._finish(DownloadState.CANCELLED)
                return
            if (not isinstance(release, ReleaseInfo) or not release.has_update_bundle
                    or not isinstance(release.version, Version) or not isinstance(release.archive, BinaryArchive)
                    or not isinstance(release.manifest, ReleaseFile) or not isinstance(release.signature, ReleaseFile)
                    or parse_version(release.tag) != release.version
                    or release.version <= parse_version(APP_VERSION)):
                raise StorageError("invalid_release", "A newer, complete release is required")
            for file, expected_name, limit in ((release.archive, archive_name(release.version), MAX_ARCHIVE_BYTES),
                                               (release.manifest, MANIFEST_NAME, MAX_MANIFEST_BYTES),
                                               (release.signature, SIGNATURE_NAME, SIGNATURE_BYTES)):
                if file.name != expected_name or type(file.size_bytes) is not int or not 0 < file.size_bytes <= limit:
                    raise StorageError("size_limit", "Invalid release filename or size")
                validate_asset_url(file.download_url, release, file.name)
            if release.signature.size_bytes != SIGNATURE_BYTES:
                raise StorageError("invalid_signature", "Invalid signature asset size")
            if self.storage is None:
                self.storage = UpdateStorage()
            for diagnostic in self.storage.cleanup_stale():
                self._warn(diagnostic)
            self.operation = self.storage.create(operation_id, release.version)
            if self.manager is None:
                self.manager = QNetworkAccessManager(self)
                self.timer = QTimer(self)
                self.timer.setSingleShot(True)
                self.timer.setTimerType(Qt.TimerType.PreciseTimer)
                self.timer.timeout.connect(self._timeout)
            self._state(DownloadState.FETCHING_MANIFEST)
            self._fetch(release.manifest)
        except (StorageError, OSError, ValueError) as error:
            self._error(error)

    def _fetch(self, file):
        self.file = file
        self.received = 0
        self.buffer = bytearray()
        self.redirects = 0
        self.progress_at = 0.0
        self.deadline = monotonic() + (ARCHIVE_TIMEOUT_MS if self.file.name == self.release_info.archive.name
                                      else MANIFEST_TIMEOUT_MS) / 1000
        self.timer.start(ARCHIVE_TIMEOUT_MS if self.file.name == self.release_info.archive.name else MANIFEST_TIMEOUT_MS)
        self._request(file.download_url)

    def _request(self, url):
        if self._stop_requested():
            return
        request = QNetworkRequest(QUrl(url))
        request.setRawHeader(b"User-Agent", f"Stellaris-Localizer/{APP_VERSION}".encode("ascii"))
        request.setRawHeader(b"Accept", b"application/octet-stream")
        request.setRawHeader(b"Accept-Encoding", b"identity")
        request.setRawHeader(b"X-GitHub-Api-Version", b"2026-03-10")
        # Explicit per-hop requests: Qt never contacts a redirect target before validation.
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setTransferTimeout(IDLE_TIMEOUT_MS)
        self.buffer = bytearray()
        self.reply_bytes = 0
        try:
            reply = self.reply = self.manager.get(request)
        except RuntimeError:
            self._finish(DownloadState.ERROR, diagnostic=UpdateDiagnostic("network_error", "Cannot start asset request"))
            return
        reply.setReadBufferSize(CHUNK_BYTES)
        self.connections = [reply.readyRead.connect(self._read), reply.finished.connect(self._network_finished)]

    def _stop_requested(self):
        if not self.active:
            return True
        if self.cancelled.is_set():
            self._finish(DownloadState.CANCELLED)
            return True
        return False

    @Slot()
    def _read(self):
        if self.sender() == self.reply and self.reply is not None:
            self._drain()

    def _drain(self):
        if self._stop_requested():
            return False
        try:
            status = self.reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            is_archive = self.file.name == self.release_info.archive.name
            expected = self.manifest.archive.size_bytes if is_archive else self.file.size_bytes
            limit = expected if status == 200 else CHUNK_BYTES
            while self.reply.bytesAvailable():
                data = bytes(self.reply.read(min(CHUNK_BYTES, limit + 1 - self.reply_bytes)))
                if not data:
                    break
                self.reply_bytes += len(data)
                if self.reply_bytes > limit:
                    raise StorageError("size_limit", "Response exceeded the permitted byte count")
                if status == 200 and is_archive:
                    if self.output.write(data) != len(data):
                        raise OSError("Short archive write")
                    self.received += len(data)
                    if monotonic() - self.progress_at >= .1 or self.received == expected:
                        self.progressChanged.emit(self.operation_id, self.received, expected)
                        self.progress_at = monotonic()
                else:
                    self.buffer.extend(data)
                if self.cancelled.is_set():
                    self._finish(DownloadState.CANCELLED)
                    return False
            return True
        except (StorageError, OSError) as error:
            self._error(error)
            return False

    @Slot()
    def _network_finished(self):
        if self.sender() != self.reply or self.reply is None or not self._drain():
            return
        reply = self.reply
        try:
            if monotonic() >= self.deadline:
                raise StorageError("request_timeout", "Asset request deadline exceeded")
            status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
            if status in (301, 302, 303, 307, 308):
                self.redirects += 1
                target = reply.attribute(QNetworkRequest.Attribute.RedirectionTargetAttribute)
                if not isinstance(target, QUrl) or target.isEmpty() or self.redirects > MAX_REDIRECTS:
                    raise StorageError("unsafe_redirect", "Missing redirect target or redirect limit exceeded")
                url = reply.url().resolved(target).toString(QUrl.ComponentFormattingOption.FullyEncoded)
                validate_asset_url(url, self.release_info, self.file.name, redirected=True)
                self._drop_reply()
                self._request(url)
                return
            # Reuse the release checker's structured HTTP/DNS/TLS/rate-limit diagnostics.
            diagnostic = UpdateService._response_error(reply, bytes(self.buffer))
            if diagnostic is not None:
                self._finish(DownloadState.ERROR, diagnostic=diagnostic)
                return
            encoding = bytes(reply.rawHeader("Content-Encoding")).lower()
            if encoding not in (b"", b"identity"):
                raise StorageError("invalid_response", "Encoded release assets are unsupported")
            self._drop_reply()
            self.timer.stop()
            if self.file.name == MANIFEST_NAME:
                self.payload = bytes(self.buffer)
                if len(self.payload) != self.file.size_bytes:
                    raise StorageError("size_mismatch", "Manifest size differs from release metadata")
                self._fetch(self.release_info.signature)
            elif self.file.name == SIGNATURE_NAME:
                self.signature = bytes(self.buffer)
                self._state(DownloadState.VERIFYING_MANIFEST)
                self.manifest = verify_manifest(self.payload, self.signature, self.release_info)
                if self.manifest.archive.size_bytes > MAX_ARCHIVE_BYTES:
                    raise StorageError("size_limit", "Signed archive exceeds 1 GiB")
                self.storage.ensure_space(self.manifest.archive.size_bytes)
                self.storage.check(self.operation)
                for name, data in ((MANIFEST_NAME, self.payload), (SIGNATURE_NAME, self.signature)):
                    with (self.operation.directory / name).open("xb") as output:
                        output.write(data)
                        output.flush()
                        os.fsync(output.fileno())
                if self._stop_requested():
                    return
                self.output = self.operation.part_path.open("xb")
                self._state(DownloadState.DOWNLOADING)
                self.progressChanged.emit(self.operation_id, 0, self.manifest.archive.size_bytes)
                self._fetch(self.release_info.archive)
            else:
                self.output.flush()
                os.fsync(self.output.fileno())
                self.output.close()
                self.output = None
                self._verify_archive()
        except (StorageError, ManifestError, OSError, ValueError) as error:
            self._error(error)

    def _verify_archive(self):
        self._state(DownloadState.VERIFYING_ARCHIVE)
        self.storage.check(self.operation)
        path = self.operation.part_path
        before = plain(path)
        if before.st_size != self.manifest.archive.size_bytes:
            raise StorageError("size_mismatch", "ZIP size differs from the signed manifest")
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while data := source.read(1024 * 1024):
                if self.cancelled.is_set():
                    break
                digest.update(data)
        if self._stop_requested():
            return  # Close the hash reader before any cleanup.
        after = plain(path)
        if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise StorageError("archive_changed", "ZIP changed during verification")
        if digest.hexdigest() != self.manifest.archive.sha256:
            raise StorageError("hash_mismatch", "ZIP SHA-256 differs from the signed manifest")
        if self._stop_requested():
            return
        path.rename(self.operation.archive_path)
        self.storage.prepared(self.operation)
        prepared = PreparedUpdate(self.release_info.version, self.operation_id, self.manifest,
                                  self.operation.directory, self.operation.archive_path,
                                  self.operation.directory / MANIFEST_NAME, self.operation.directory / SIGNATURE_NAME)
        self.last_ready = self.operation_id
        self._finish(DownloadState.READY, prepared=prepared)

    def _drop_reply(self):
        reply, self.reply = self.reply, None
        for connection in self.connections:
            QObject.disconnect(connection)
        self.connections = []
        if reply is not None:
            if not reply.isFinished():
                reply.abort()
            reply.deleteLater()

    def _finish(self, state, *, prepared=None, diagnostic=None):
        if self.extracting:
            self._finish_extraction(state, diagnostic=diagnostic)
            return
        self.active = False
        self._drop_reply()
        if self.timer is not None:
            self.timer.stop()
        if self.output is not None:
            try:
                self.output.close()
            except OSError:
                pass
            self.output = None
        if state != DownloadState.READY and self.storage is not None:
            warning = self.storage.release(self.operation_id)
            if warning is not None:
                self._warn(warning)
        self.operation = None
        self.payload = self.signature = b""
        self.buffer = bytearray()
        self.finished.emit(DownloadResult(state, self.operation_id, prepared, diagnostic))

    def _error(self, error):
        diagnostic = getattr(error, "diagnostic", UpdateDiagnostic("storage_io", type(error).__name__))
        self._finish(DownloadState.ERROR, diagnostic=diagnostic)

    @Slot()
    def _timeout(self):
        if self.active:
            self._finish(DownloadState.ERROR, diagnostic=UpdateDiagnostic("request_timeout", "Asset request timed out"))

    @Slot(object)
    def extract(self, prepared):
        self.extracting = True
        self.active = True
        self.operation_id = prepared.operation_id
        self.last_ready = None
        self._extraction_progress_at = 0.0
        self.operation = self.storage.owned.get(prepared.operation_id) if self.storage is not None else None
        result = None
        try:
            if self.operation is None or prepared.directory != self.operation.directory or prepared.archive_path != self.operation.archive_path:
                raise StorageError("invalid_prepared_update", "Prepared archive is not owned by this service")
            self.storage.check(self.operation)
            result = extract_update(prepared.archive_path, prepared.manifest, prepared.directory,
                                    cancelled=self.cancelled.is_set, phase=self._extraction_phase,
                                    progress=self._extraction_progress)
            try:
                self.storage.extracted(self.operation, result.inventory)
            except (StorageError, OSError):
                remove_owned_tree(prepared.directory / EXTRACTION_DIRECTORY, result.inventory)
                raise
            self.last_ready = self.operation_id
            self.last_ready_extracted = True
            self._finish_extraction(DownloadState.EXTRACTED, extracted=ExtractedUpdate(prepared, result.directory))
        except (ArchiveError, StorageError, OSError) as error:
            if getattr(error, "cleanup_diagnostic", None) is not None:
                self._warn(error.cleanup_diagnostic)
            diagnostic = getattr(error, "diagnostic", UpdateDiagnostic("archive_io", type(error).__name__))
            self._finish_extraction(DownloadState.CANCELLED if isinstance(error, ArchiveCancelled) else DownloadState.ERROR,
                                    diagnostic=diagnostic)

    def _extraction_phase(self, phase):
        self._state(DownloadState.CHECKING_STRUCTURE if phase == "checking_structure" else DownloadState.EXTRACTING)

    def _extraction_progress(self, done, total):
        now = monotonic()
        if done == 0 or done == total or now - self._extraction_progress_at >= .1:
            self._extraction_progress_at = now
            self.extractionProgressChanged.emit(self.operation_id, done, total)

    def _finish_extraction(self, state, *, extracted=None, diagnostic=None):
        self.active = False
        self.operation = None
        self.extractionFinished.emit(ExtractionResult(state, self.operation_id, extracted, diagnostic))

    @Slot()
    def cancel(self):
        if self.active:
            self._finish(DownloadState.CANCELLED)
        elif self.last_ready is not None and self.cancelled.is_set():
            # Cancellation can race with an already queued READY result.
            operation_id, self.last_ready = self.last_ready, None
            if self.last_ready_extracted:
                try:
                    self.storage.discard_extraction(operation_id)
                except (ArchiveError, StorageError, OSError):
                    self._warn(UpdateDiagnostic("cleanup_preserved", "Cancelled extraction could not be removed"))
                self.extractionFinished.emit(ExtractionResult(DownloadState.CANCELLED, operation_id))
            else:
                self.release(operation_id)
                self.finished.emit(DownloadResult(DownloadState.CANCELLED, operation_id))

    @Slot(str)
    def release(self, operation_id):
        if self.storage is not None:
            diagnostic = self.storage.release(operation_id)
            if diagnostic is not None:
                self._warn(diagnostic)
        self.released.emit(operation_id)

    @Slot()
    def shutdown(self):
        if self.active:
            self._finish(DownloadState.CANCELLED)
        if self.storage is not None:
            for diagnostic in self.storage.shutdown():
                self._warn(diagnostic)
        QThread.currentThread().quit()


class _Lifetime:
    def __init__(self):
        self.cancelled = Event()
        self.held = False

    def release_lock(self):
        if self.held:
            self.held = False
            _PROCESS_DOWNLOAD_LOCK.release()


def _stop_worker(lifetime, worker, thread):
    lifetime.cancelled.set()
    if isValid(thread) and thread.isRunning():
        QMetaObject.invokeMethod(worker, "shutdown", Qt.ConnectionType.QueuedConnection)
        thread.wait()  # Only final shutdown/destruction waits, never ordinary cancellation.
    lifetime.release_lock()


class UpdateDownloadService(QObject):
    stateChanged = Signal(object)  # DownloadState
    progressChanged = Signal(int, int)  # ZIP bytes written, signed total
    finished = Signal(object)  # DownloadResult; only after relevant IO is closed
    diagnostic = Signal(object)  # Cleanup warnings, also available in diagnostics
    released = Signal(str)
    _start = Signal(object, str)
    _cancel = Signal()
    _release = Signal(str)
    _extract = Signal(object)
    extractionFinished = Signal(object)  # ExtractionResult; verified ZIP remains a separate receipt.
    extractionProgressChanged = Signal(object, object)  # Python integers support the 4-GiB limit.

    def __init__(self, parent=None):
        super().__init__(parent)
        app = QCoreApplication.instance()
        if app is None:
            raise RuntimeError("UpdateDownloadService requires a QCoreApplication")
        self.state: DownloadState = DownloadState.IDLE
        self.is_busy = False
        self.last_result: DownloadResult | None = None
        self.last_extraction_result: ExtractionResult | None = None
        self.diagnostics: list[UpdateDiagnostic] = []
        self.operation_id = ""
        self._closed = False
        self._delivering = False
        self._prepared: dict[str, PreparedUpdate] = {}
        self._extracted: dict[str, ExtractedUpdate] = {}
        self._preparing = False
        self._lifetime = _Lifetime()
        self._thread = QThread(self)
        self._worker = _Worker(self._lifetime.cancelled)
        self._worker.moveToThread(self._thread)
        self._thread.finished.connect(self._worker.deleteLater)
        self._start.connect(self._worker.start)
        self._cancel.connect(self._worker.cancel)
        self._release.connect(self._worker.release)
        self._extract.connect(self._worker.extract)
        self._worker.stateChanged.connect(self._state_changed)
        self._worker.progressChanged.connect(self._progress_changed)
        self._worker.finished.connect(self._finished)
        self._worker.diagnostic.connect(self._diagnostic)
        self._worker.released.connect(self._released)
        self._worker.extractionFinished.connect(self._extraction_finished)
        self._worker.extractionProgressChanged.connect(self._extraction_progress_changed)
        self.destroyed.connect(partial(_stop_worker, self._lifetime, self._worker, self._thread))
        app.aboutToQuit.connect(self.shutdown)
        self._thread.start()

    def start(self, release: ReleaseInfo) -> bool:
        """Explicit start. False means this process is busy or the service is closed."""
        if self._closed or self.is_busy or self._delivering or not _PROCESS_DOWNLOAD_LOCK.acquire(False):
            return False
        self._lifetime.held = True
        self._lifetime.cancelled.clear()
        self.operation_id = uuid4().hex
        self.is_busy = True
        self._preparing = False
        self.last_result = None
        self._start.emit(release, self.operation_id)
        self.state = DownloadState.FETCHING_MANIFEST
        self.stateChanged.emit(self.state)
        return True

    def prepare(self, prepared: PreparedUpdate) -> bool:
        """Explicitly extract a receipt owned by this service, retaining ZIP and tree."""
        if (self._closed or self.is_busy or self._delivering or not isinstance(prepared, PreparedUpdate)
                or self._prepared.get(prepared.operation_id) is not prepared
                or prepared.operation_id in self._extracted or not _PROCESS_DOWNLOAD_LOCK.acquire(False)):
            return False
        self._lifetime.held = True
        self._lifetime.cancelled.clear()
        self.operation_id = prepared.operation_id
        self.is_busy = self._preparing = True
        self.last_extraction_result = None
        self._extract.emit(prepared)
        self.state = DownloadState.CHECKING_STRUCTURE
        self.stateChanged.emit(self.state)
        return True

    def cancel(self) -> bool:
        if not self.is_busy or self._closed:
            return False
        self._lifetime.cancelled.set()
        self._cancel.emit()
        return True

    def release(self, operation_id: str) -> bool:
        """Explicitly dispose a prepared archive after downstream readers are finished."""
        if self._closed or operation_id not in self._prepared or self.is_busy and self.operation_id == operation_id:
            return False
        del self._prepared[operation_id]
        self._extracted.pop(operation_id, None)
        if self.last_extraction_result is not None and self.last_extraction_result.operation_id == operation_id:
            self.last_extraction_result = None
        if self.last_result is not None and self.last_result.operation_id == operation_id:
            self.last_result = None
        if not self.is_busy and self.operation_id == operation_id:
            self.state = DownloadState.IDLE
            self.stateChanged.emit(self.state)
        self._release.emit(operation_id)
        return True

    @Slot(str, object)
    def _state_changed(self, operation_id, state):
        if not self._closed and self.is_busy and operation_id == self.operation_id:
            self.state = state
            self.stateChanged.emit(state)

    @Slot(str, int, int)
    def _progress_changed(self, operation_id, received, total):
        if not self._closed and self.is_busy and operation_id == self.operation_id:
            self.progressChanged.emit(received, total)

    @Slot(object)
    def _finished(self, result):
        if self._closed or not self.is_busy or self._preparing or result.operation_id != self.operation_id:
            return
        if result.state == DownloadState.READY and self._lifetime.cancelled.is_set():
            return  # The queued cancel cleans this archive and reports CANCELLED.
        self.is_busy = False
        self._lifetime.release_lock()
        self.state = result.state
        self.last_result = result
        if result.prepared is not None:
            self._prepared[result.operation_id] = result.prepared
        self._delivering = True
        try:
            self.stateChanged.emit(result.state)
            self.finished.emit(result)
        finally:
            self._delivering = False

    @Slot(str, object, object)
    def _extraction_progress_changed(self, operation_id, done, total):
        if not self._closed and self.is_busy and self._preparing and operation_id == self.operation_id:
            self.extractionProgressChanged.emit(done, total)

    @Slot(object)
    def _extraction_finished(self, result):
        if self._closed or not self.is_busy or not self._preparing or result.operation_id != self.operation_id:
            return
        if result.state == DownloadState.EXTRACTED and self._lifetime.cancelled.is_set():
            return
        self.is_busy = self._preparing = False
        self._lifetime.release_lock()
        self.state = result.state
        self.last_extraction_result = result
        if result.extracted is not None:
            self._extracted[result.operation_id] = result.extracted
        self._delivering = True
        try:
            self.stateChanged.emit(self.state)
            self.extractionFinished.emit(result)
        finally:
            self._delivering = False

    @Slot(object)
    def _diagnostic(self, diagnostic):
        if diagnostic not in self.diagnostics:
            self.diagnostics.append(diagnostic)
            self.diagnostic.emit(diagnostic)

    @Slot(str)
    def _released(self, operation_id):
        if not self._closed:
            self.released.emit(operation_id)

    @Slot()
    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        was_busy = self.is_busy
        was_preparing = self._preparing
        _stop_worker(self._lifetime, self._worker, self._thread)
        for diagnostic in self._worker.warnings:
            self._diagnostic(diagnostic)
        self.is_busy = False
        self._prepared.clear()
        self._extracted.clear()
        self.state = DownloadState.CANCELLED if was_busy else DownloadState.IDLE
        self.last_result = DownloadResult(self.state, self.operation_id) if was_busy and not was_preparing else None
        self.last_extraction_result = ExtractionResult(self.state, self.operation_id) if was_busy and was_preparing else None
        self.stateChanged.emit(self.state)
        if was_busy:
            if was_preparing:
                self.extractionFinished.emit(self.last_extraction_result)
            else:
                self.finished.emit(self.last_result)
