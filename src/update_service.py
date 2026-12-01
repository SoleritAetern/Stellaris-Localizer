"""Explicit, bounded GitHub checks. No UI, downloads, settings or startup checks.

Create and call UpdateService on one Qt thread with a running event loop.
The service owns its network manager and replies; its QObject parent must
have application lifetime. All results use finished().
"""

from functools import partial
import json
from time import monotonic

from PySide6.QtCore import QCoreApplication, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from .app_info import APP_VERSION, GITHUB_RELEASES_API_URL
from .update_releases import (
    ReleaseDataError, UpdateCheckResult, UpdateDiagnostic, UpdateStatus,
    next_release_page, parse_release_page, parse_version, select_update,
)


def _abort_on_destroy(state):
    # Never capture/call the service while QObject destruction is in progress.
    # QObject children (manager and reply) are still alive during destroyed().
    reply, state[0] = state[0], None
    if reply is not None:
        reply.blockSignals(True)
        reply.abort()


class UpdateService(QObject):
    checkingChanged = Signal(bool)
    finished = Signal(object)  # UpdateCheckResult, including errors/cancellation.

    def __init__(self, parent=None, *, current_version=APP_VERSION,
                 request_timeout_ms=10_000, deadline_ms=30_000, max_pages=5):
        super().__init__(parent)
        app = QCoreApplication.instance()
        if app is None:
            raise RuntimeError("UpdateService requires a QCoreApplication")
        for value in (request_timeout_ms, deadline_ms, max_pages):
            if type(value) is not int or value <= 0:
                raise ValueError("Update check limits must be positive integers")
        self.current_version = parse_version(current_version)
        self.last_result: UpdateCheckResult | None = None
        self._request_timeout_ms = request_timeout_ms
        self._deadline_ms = deadline_ms
        self._max_pages = max_pages
        self._max_page_bytes = 4 * 1024 * 1024
        self._manager = QNetworkAccessManager(self)
        self._reply = None
        self._connections = []
        self._reply_state = [None]
        self.destroyed.connect(partial(_abort_on_destroy, self._reply_state))
        self._checking = False
        self._closed = False
        self._delivering = False
        self._generation = 0
        self._releases = []
        self._buffer = bytearray()
        self._page = 0
        self._deadline_at = 0.0
        self._deadline_timer = QTimer(self)
        self._request_timer = QTimer(self)
        for timer in (self._deadline_timer, self._request_timer):
            timer.setSingleShot(True)
            timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._deadline_timer.timeout.connect(self._deadline_expired)
        self._request_timer.timeout.connect(self._request_expired)
        app.aboutToQuit.connect(self.shutdown)

    @property
    def is_checking(self) -> bool:
        return self._checking

    @Slot(result=bool)
    def check(self) -> bool:
        """Start explicitly; return False if busy, delivering a result, or shut down."""
        if self._checking or self._closed or self._delivering:
            return False
        self._generation += 1
        generation = self._generation
        self._checking = True
        self._releases = []
        self._page = 0
        self._deadline_at = monotonic() + self._deadline_ms / 1000
        self._deadline_timer.start(self._deadline_ms)
        self.checkingChanged.emit(True)
        # A listener may cancel/shut down synchronously when state changes.
        if self._checking and self._generation == generation:
            self._request_page(1)
        return True

    @Slot(result=bool)
    def cancel(self) -> bool:
        if not self._checking:
            return False
        self._complete(UpdateCheckResult(UpdateStatus.CANCELLED, self.current_version, "cancelled"))
        return True

    @Slot()
    def shutdown(self):
        """Permanently stop on application exit; a running check reports cancellation."""
        self._closed = True
        self.cancel()

    def _request_page(self, page):
        if self._expired():
            return
        self._page = page
        self._buffer = bytearray()
        url = QUrl(f"{GITHUB_RELEASES_API_URL}?per_page=100&page={page}")
        request = QNetworkRequest(url)
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setRawHeader(b"User-Agent", f"Stellaris-Localizer/{APP_VERSION}".encode("ascii"))
        request.setRawHeader(b"X-GitHub-Api-Version", b"2026-03-10")
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy)
        request.setMaximumRedirectsAllowed(3)
        request.setTransferTimeout(self._request_timeout_ms)
        try:
            reply = self._manager.get(request)
        except RuntimeError as error:
            self._fail(UpdateDiagnostic("network_error", str(error)))
            return
        self._reply = self._reply_state[0] = reply
        reply.setReadBufferSize(64 * 1024)
        self._connections = [reply.readyRead.connect(self._ready_read),
                             reply.finished.connect(self._reply_finished)]
        self._request_timer.start(self._request_timeout_ms)

    def _collect_bytes(self, reply):
        # Bound both retained JSON and Qt's unread receive buffer.
        remaining = self._max_page_bytes + 1 - len(self._buffer)
        if reply.isOpen():
            self._buffer.extend(bytes(reply.read(remaining)))
        if len(self._buffer) > self._max_page_bytes:
            self._fail(UpdateDiagnostic("response_too_large", "Release page exceeds byte limit"))
            return False
        return True

    @Slot()
    def _ready_read(self):
        if self.sender() == self._reply and self._reply is not None:
            self._collect_bytes(self._reply)

    @Slot()
    def _reply_finished(self):
        reply = self._reply
        if reply is None or self.sender() != reply or not self._collect_bytes(reply):
            return
        payload = bytes(self._buffer)
        diagnostic = self._response_error(reply, payload)
        link = bytes(reply.rawHeader("Link"))
        self._drop_reply()
        if self._expired():
            return
        if diagnostic is not None:
            self._fail(diagnostic)
            return
        try:
            releases = parse_release_page(payload)
            try:
                header = link.decode("ascii")
            except UnicodeError as error:
                raise ReleaseDataError("invalid_pagination", "Non-ASCII Link header") from error
            next_page = next_release_page(header, self._page)
            self._releases.extend(releases)
            if self._expired():
                return
            if next_page is not None:
                if self._page >= self._max_pages:
                    # Never report "up to date" from an incomplete, unordered list.
                    self._fail(UpdateDiagnostic("pagination_limit", "More release pages remain"))
                else:
                    self._request_page(next_page)
            else:
                result = select_update(self._releases, self.current_version)
                if not self._expired():
                    self._complete(result)
        except ReleaseDataError as error:
            self._fail(error.diagnostic)

    @staticmethod
    def _response_error(reply, payload):
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        status = status if type(status) is int else None
        error = reply.error()
        network_error = error.value if error != QNetworkReply.NetworkError.NoError else None
        retry_after = bytes(reply.rawHeader("Retry-After")).decode("ascii", "replace") or None
        reset = bytes(reply.rawHeader("X-RateLimit-Reset")).decode("ascii", "replace") or None
        remaining = bytes(reply.rawHeader("X-RateLimit-Remaining"))
        message = ""
        if status is not None and status >= 400:
            try:
                document = json.loads(payload)
                if isinstance(document, dict) and isinstance(document.get("message"), str):
                    message = document["message"][:500]
            except (ValueError, UnicodeError, RecursionError):
                pass
        if status == 429 or (status == 403 and (
                remaining == b"0" or retry_after is not None or "rate limit" in message.casefold())):
            code = "rate_limited"
        elif status is not None and status != 200:
            code = "http_error"
        elif network_error is not None:
            code = {
                QNetworkReply.NetworkError.TimeoutError: "request_timeout",
                QNetworkReply.NetworkError.ProxyTimeoutError: "request_timeout",
                QNetworkReply.NetworkError.HostNotFoundError: "dns_error",
                QNetworkReply.NetworkError.SslHandshakeFailedError: "tls_error",
                QNetworkReply.NetworkError.InsecureRedirectError: "unsafe_redirect",
            }.get(error, "network_error")
        elif status is None:
            code = "invalid_response"
        else:
            return None
        return UpdateDiagnostic(code, message or reply.errorString(), status, network_error, retry_after, reset)

    def _drop_reply(self):
        reply, self._reply = self._reply, None
        self._reply_state[0] = None
        self._request_timer.stop()
        for connection in self._connections:
            QObject.disconnect(connection)
        self._connections = []
        if reply is not None:
            if not reply.isFinished():
                reply.abort()
            reply.deleteLater()

    def _expired(self):
        if self._checking and monotonic() >= self._deadline_at:
            self._deadline_expired()
        return not self._checking

    @Slot()
    def _deadline_expired(self):
        if self._checking:
            self._fail(UpdateDiagnostic("deadline_exceeded", "Update check deadline exceeded"))

    @Slot()
    def _request_expired(self):
        if self._checking:
            self._fail(UpdateDiagnostic("request_timeout", "Release request timed out"))

    def _fail(self, diagnostic):
        self._complete(UpdateCheckResult(UpdateStatus.ERROR, self.current_version,
                                         releases=tuple(self._releases), diagnostic=diagnostic))

    def _complete(self, result):
        self._checking = False
        self._deadline_timer.stop()
        self._drop_reply()
        self._buffer.clear()
        self._releases = []
        self.last_result = result
        self._delivering = True
        try:
            self.checkingChanged.emit(False)
            self.finished.emit(result)
        finally:
            self._delivering = False
