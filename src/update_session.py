"""Application-lifetime update state; no widgets or persistent result cache."""

from dataclasses import dataclass, replace

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from .update_download import DownloadState, ExtractedUpdate
from .update_releases import UpdateCheckResult, UpdateDiagnostic


@dataclass(frozen=True)
class PreparationView:
    result: UpdateCheckResult | None = None  # Frozen snapshot for this operation.
    state: DownloadState = DownloadState.IDLE
    busy: bool = False  # Includes the queued prepare and asynchronous cleanup gaps.
    received: int = 0
    total: int = 0
    cancelling: bool = False
    cleaning: bool = False
    diagnostic: UpdateDiagnostic | None = None
    warning: UpdateDiagnostic | None = None
    blocked: str = ""
    extracted: ExtractedUpdate | None = None
    phase: str = ""

class UpdateSession(QObject):
    noticeChanged = Signal(object)  # Latest available result, or None.
    preparationChanged = Signal(object)
    installationRequested = Signal()
    installationCancelRequested = Signal()

    def __init__(self, service, parent=None, *, downloads=None, start_guard=lambda: ""):
        super().__init__(parent)
        self.service = service
        self._startup_considered = False
        self._dismissed_versions = set()
        self.downloads = downloads
        self._start_guard = start_guard
        self.preparation = PreparationView()
        self._operation_id = ""
        self._prepared = None
        self._ready = {}  # Receipts stay owned by downloads until session shutdown.
        self._closed = False
        self._handoff_requested = False
        self._notice_generation = 0
        service.checkingChanged.connect(self._checking_changed)
        service.finished.connect(self._finished)
        if downloads is not None:
            downloads.stateChanged.connect(self._download_state)
            downloads.progressChanged.connect(self._progress)
            downloads.extractionProgressChanged.connect(self._progress)
            downloads.finished.connect(self._download_finished)
            downloads.extractionFinished.connect(self._extraction_finished)
            downloads.released.connect(self._released)
            downloads.diagnostic.connect(self._warning)

    def _publish(self, **changes):
        self.preparation = replace(self.preparation, **changes)
        self.preparationChanged.emit(self.preparation)
        self._refresh_notice()

    def request_download(self):
        if self._closed or self.downloads is None or self.preparation.busy or self._handoff_requested:
            return False
        result = self.preparation.result
        if result is None or result.update is None:
            return False
        self._dismissed_versions.discard(result.update.version)
        ready = self._ready.get(result.update.version)
        if ready is not None:
            self._publish(state=DownloadState.EXTRACTED, extracted=ready, blocked="")
            return True
        blocked = self._start_guard()
        if blocked:
            self._publish(blocked=blocked)
            return False
        self._prepared = None
        self._operation_id = ""
        self.preparation = PreparationView(result=result, busy=True,
                                           state=DownloadState.FETCHING_MANIFEST)
        if not self.downloads.start(result.update):
            self._publish(busy=False, state=DownloadState.ERROR,
                          diagnostic=UpdateDiagnostic("service_busy"))
            return False
        self._operation_id = self.downloads.operation_id
        self._publish()
        return True

    def request_update(self):
        return self.request_download()

    def request_installation(self):
        if (self._closed or self.preparation.busy or self._handoff_requested
                or self.preparation.extracted is None):
            return False
        if self.preparation.result is not None:
            self._dismissed_versions.discard(self.preparation.result.update.version)
        self._handoff_requested = True
        self._queue_installation()
        return True

    def _queue_installation(self):
        def begin():
            if self._closed or not self._handoff_requested:
                return
            if self.preparation.busy or self.preparation.extracted is None:
                self._handoff_requested = False
                return
            self.installationRequested.emit()
        QTimer.singleShot(0, self, begin)

    def set_handoff(self, *, installing=False):
        self._publish(busy=True, phase="installing" if installing else "handoff", blocked="", diagnostic=None)

    def finish_handoff(self, result):
        self._handoff_requested = False
        if result.code == "active_project":
            self._publish(busy=False, phase="", cancelling=False, blocked="active_project", diagnostic=None,
                          state=DownloadState.EXTRACTED if self.preparation.extracted is not None else self.preparation.state)
            return
        state = DownloadState.CANCELLED if result.code in ("handoff_cancelled", "cancelled") else DownloadState.ERROR
        self._publish(busy=False, phase="", cancelling=False, state=state,
                      diagnostic=UpdateDiagnostic(result.code))

    def clear_project_warning(self):
        if self.preparation.blocked == "active_project":
            if self.preparation.result is not None:
                self._dismissed_versions.discard(self.preparation.result.update.version)
            self._publish(blocked="")

    def show_status(self, phase):
        self._notice_generation += 1
        generation = self._notice_generation
        self.preparation = PreparationView(phase=phase)
        self._publish()
        def clear():
            if generation == self._notice_generation and self.preparation.phase == phase:
                self._publish(phase="")
        QTimer.singleShot(8000 if phase in ("updated", "restored") else 2500, self, clear)

    def suppress_failed_update(self, version):
        self._startup_considered = True
        self._dismissed_versions.add(version)

    @Slot(bool)
    def _checking_changed(self, checking):
        if self._closed:
            return
        if checking and not self.preparation.busy and not self._handoff_requested:
            self._publish(phase="checking")
        self._refresh_notice()

    def cancel_download(self):
        if self.preparation.phase == "installing":
            return False
        if self.preparation.phase == "handoff":
            self.installationCancelRequested.emit()
            return True
        if (self._closed or not self.preparation.busy or self.preparation.cleaning
                or self.preparation.cancelling):
            return False
        self._publish(cancelling=True)
        if self.downloads.is_busy:
            self.downloads.cancel()
        # Between download and prepare, the queued continuation disposes the ZIP.
        return True

    def _current(self, operation_id):
        return (not self._closed and self.preparation.busy
                and self.preparation.phase not in ("handoff", "installing")
                and operation_id == self._operation_id)

    @Slot(object)
    def _download_state(self, state):
        # Terminal states require their receipt, not just the state signal.
        if (not self._closed and self.preparation.busy and not self.preparation.cleaning
                and state in (DownloadState.FETCHING_MANIFEST, DownloadState.VERIFYING_MANIFEST,
                              DownloadState.DOWNLOADING, DownloadState.VERIFYING_ARCHIVE,
                              DownloadState.CHECKING_STRUCTURE, DownloadState.EXTRACTING)):
            self._publish(state=state, received=0, total=0)

    @Slot(int, int)
    @Slot(object, object)
    def _progress(self, received, total):
        if (not self._closed and self.preparation.busy and not self.preparation.cleaning
                and self.downloads.operation_id == self._operation_id):
            self._publish(received=received, total=total)

    @Slot(object)
    def _download_finished(self, result):
        if not self._current(result.operation_id):
            return
        if result.state == DownloadState.READY and result.prepared is not None:
            self._prepared = result.prepared
            # prepare() rejects calls while the facade is delivering finished.
            # Keep the whole pipeline busy until this continuation has run.
            QTimer.singleShot(0, self, lambda: self._prepare(result.operation_id))
        else:
            self._publish(state=result.state, busy=False, cancelling=False,
                          diagnostic=result.diagnostic)

    def _prepare(self, operation_id):
        if not self._current(operation_id):
            return
        if self.preparation.cancelling:
            self._dispose(DownloadState.CANCELLED, None)
        elif not self.downloads.prepare(self._prepared):
            self._dispose(DownloadState.ERROR, UpdateDiagnostic("preparation_unavailable"))

    @Slot(object)
    def _extraction_finished(self, result):
        if not self._current(result.operation_id):
            return
        if result.state == DownloadState.EXTRACTED and result.extracted is not None:
            if self.preparation.cancelling:
                self._dispose(DownloadState.CANCELLED, None)
                return
            self._ready[result.extracted.prepared.version] = result.extracted
            self._publish(state=DownloadState.EXTRACTED, busy=False,
                          cancelling=False, extracted=result.extracted)
        else:
            # Extraction errors/cancellation retain the verified ZIP in the service.
            self._dispose(result.state, result.diagnostic)

    def _dispose(self, state, diagnostic):
        self._publish(state=state, diagnostic=diagnostic, cleaning=True)
        if not self.downloads.release(self._operation_id):
            # Missing cleanup acknowledgement blocks retries; shutdown retains ownership.
            self._publish(warning=UpdateDiagnostic("cleanup_preserved"))

    @Slot(str)
    def _released(self, operation_id):
        if self._current(operation_id) and self.preparation.cleaning:
            self._prepared = None
            self._publish(busy=False, cleaning=False, cancelling=False)

    @Slot(object)
    def _warning(self, diagnostic):
        if not self._closed:
            self._publish(warning=diagnostic)

    @Slot()
    def shutdown(self):
        if self._closed:
            return
        self._closed = True  # Invalidate queued prepare before stopping its worker.
        if self.downloads is not None:
            self.downloads.shutdown()
        self._ready.clear()
        self._prepared = None
        self.preparation = PreparationView()

    def start_automatic(self, enabled):
        """Consider once, after startup UI/Recovery. Join any earlier manual check."""
        if self._startup_considered:
            return False
        self._startup_considered = True
        if not enabled or self.service.is_checking or self.service.last_result is not None:
            return False
        return self.service.check()

    def request_check(self):
        """A manual request may join an automatic check, regardless of preference."""
        return not self._closed and (self.service.is_checking or self.service.check())

    @property
    def notice(self):
        operation = self.preparation
        pinned = operation.result is not None and operation.state != DownloadState.IDLE
        result = operation.result if pinned else self.service.last_result
        if ((pinned or not self.service.is_checking) and result is not None and result.update is not None
                and result.update.version not in self._dismissed_versions):
            return result
        return None

    @Slot()
    def dismiss_notice(self):
        result = self.notice
        if result is not None:
            self._dismissed_versions.add(result.update.version)
        self._refresh_notice()

    @Slot(bool)
    @Slot()
    def _refresh_notice(self, *args):
        self.noticeChanged.emit(self.notice)

    @Slot(object)
    def _finished(self, result):
        if self._closed:
            return
        if self._handoff_requested:
            self._refresh_notice()
            return
        # Errors/cancellation replace earlier successful results in the service.
        # Do not revive stale notices after a failed repeat check.
        if (not self._closed and self.downloads is not None and not self.preparation.busy
                and result.update is not None):
            selected = self.preparation.result
            if selected is None or selected.update.version != result.update.version:
                ready = self._ready.get(result.update.version)
                self.preparation = PreparationView(result=result, extracted=ready,
                    state=DownloadState.EXTRACTED if ready else DownloadState.IDLE)
                self.preparationChanged.emit(self.preparation)
            elif self.preparation.extracted is None:
                self._publish(result=result)
        elif (not self.preparation.busy and self.preparation.extracted is None
              and self.downloads is not None):
            self.preparation = PreparationView()
            self.preparationChanged.emit(self.preparation)
        if not self.preparation.busy:
            if result.update is not None:
                self._publish(phase="")
            elif self.preparation.extracted is None:
                self.show_status("offline" if result.diagnostic is not None else "no_update")
            else:
                self._publish(phase="")
        self._refresh_notice()
