"""Qt-only adapters for the pure startup protocol; no GUI waits."""
from threading import Event
from PySide6.QtCore import QThread, Signal
from .update_apply import retry_cleanup
from .update_storage import UpdateStorage
from .update_restart import cleanup_completed
from .update_process import ProtocolError


class StartupConfirmationTask(QThread):
    confirmed = Signal(bool)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self.window_ready = Event()

    def mark_ready(self):
        if not self.window_ready.is_set():
            self.client.diagnostic("client_window_exposed", stage="window_exposed")
        self.window_ready.set()

    def run(self):
        try:
            self.client.stage = "window_exposed"
            self.client.diagnostic("client_wait")
            while not self.window_ready.wait(.05):
                try:
                    self.client.channel.receive(0, peer=self.client.updater)
                    raise ProtocolError("startup_aborted")
                except ProtocolError as error:
                    if error.code != "handshake_timeout":
                        raise
            self.client.confirm_ready()
            self.confirmed.emit(True)
        except Exception as error:
            self.client.diagnostic("client_startup_failed", error=error)
            self.confirmed.emit(False)

    def stop(self):
        self.client.close()
        self.window_ready.set()
        self.wait()


class StartupCleanupTask(QThread):
    def __init__(self, installation, operation_id=None, updater=None, parent=None):
        super().__init__(parent)
        self.installation = installation
        self.operation_id, self.updater = operation_id, updater
        self.cancelled = Event()

    def run(self):
        try:
            if self.updater is not None:
                cleanup_completed(self.operation_id, self.updater, cancelled=self.cancelled.is_set)
            if not self.cancelled.is_set():
                retry_cleanup(self.installation, cancelled=self.cancelled.is_set)
            if not self.cancelled.is_set():
                UpdateStorage().cleanup_stale()
        except Exception:
            pass  # Optional cleanup must not interrupt an already confirmed app.

    def stop(self):
        self.cancelled.set()
        self.wait()
