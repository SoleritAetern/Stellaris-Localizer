"""Qt-only adapters for the pure startup protocol; no GUI waits."""
from threading import Event
from PySide6.QtCore import QThread, Signal
from .update_restart import cleanup_completed
from .update_process import ProtocolError


class StartupConfirmationTask(QThread):
    confirmed = Signal(bool)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self.window_ready = Event()

    def mark_ready(self):
        self.window_ready.set()

    def run(self):
        try:
            while not self.window_ready.wait(.05):
                try:
                    self.client.channel.receive(0, peer=self.client.updater)
                    raise ProtocolError("startup_aborted")
                except ProtocolError as error:
                    if error.code != "handshake_timeout":
                        raise
            self.client.confirm_ready()
            self.confirmed.emit(True)
        except Exception:
            self.confirmed.emit(False)

    def stop(self):
        self.client.close()
        self.window_ready.set()
        self.wait()


class StartupCleanupTask(QThread):
    def __init__(self, operation_id, updater, parent=None):
        super().__init__(parent)
        self.operation_id, self.updater = operation_id, updater
        self.cancelled = Event()

    def run(self):
        try:
            cleanup_completed(self.operation_id, self.updater, cancelled=self.cancelled.is_set)
        except Exception:
            pass  # Optional cleanup must not interrupt an already confirmed app.

    def stop(self):
        self.cancelled.set()
        self.wait()
