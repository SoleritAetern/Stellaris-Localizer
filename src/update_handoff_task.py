"""GUI-side asynchronous orchestration; deliberately absent from Updater imports."""

from threading import Event, Lock
import time

from PySide6.QtCore import QThread, Signal

from .update_handoff import (DECISION_SECONDS, HandoffResult, ParentHandoff,
                             error_code, stage_handoff)
from .update_installation import check_installability


# No setting, command-line argument or UI action can override this capability.
TRANSACTIONAL_INSTALLATION_AVAILABLE = True


class UpdateHandoffTask(QThread):
    ready = Signal(object)
    completed = Signal(object)
    committing = Signal()

    def __init__(self, snapshot, helpers, parent=None):
        super().__init__(parent)
        self.snapshot, self.helpers = snapshot, helpers
        self.cancelled, self.decision = Event(), Event()
        self.approved = False
        self.refusal = "handoff_cancelled"
        self.session = None
        self.commit_started = Event()
        self._decision_lock = Lock()

    def approve(self, approved, reason="handoff_cancelled"):
        self.refusal = reason
        self.approved = bool(approved)
        self.decision.set()

    def cancel(self):
        with self._decision_lock:
            if self.commit_started.is_set():
                return False
            self.cancelled.set()
            self.decision.set()
            return True

    def run(self):
        result = HandoffResult(False, "handoff_cancelled")
        storage = request = None
        try:
            check = check_installability(**self.snapshot)
            if not check.allowed:
                result = HandoffResult(False, check.reasons[0].code)
            else:
                storage, request = stage_handoff(self.snapshot["prepared"], self.snapshot["installation"],
                    helpers=self.helpers, cancelled=self.cancelled.is_set)
                self.session = ParentHandoff(self.snapshot["registration"], storage, request)
                result = self.session.prepare(cancelled=self.cancelled.is_set)
                if result.ok:
                    self.ready.emit(result)
                    deadline = time.monotonic() + DECISION_SECONDS
                    while not self.decision.wait(.05) and time.monotonic() < deadline:
                        pass
                    with self._decision_lock:
                        commit = self.approved and not self.cancelled.is_set() and TRANSACTIONAL_INSTALLATION_AVAILABLE
                        if commit:
                            self.commit_started.set()
                    if commit:
                        self.committing.emit()
                        self.session.commit()
                        result = HandoffResult(True, "shutdown_agreed", request.operation_id)
                    else:
                        code = ("handoff_cancelled" if self.cancelled.is_set()
                                else "handshake_timeout" if not self.decision.is_set()
                                else "installation_not_implemented" if not TRANSACTIONAL_INSTALLATION_AVAILABLE
                                else self.refusal)
                        result = HandoffResult(False, code, request.operation_id)
        except Exception as error:
            result = HandoffResult(False, error_code(error), request.operation_id if request else "")
        finally:
            if self.session is not None and not self.session.committed:
                self.session.abort()
            elif self.session is None and storage is not None:
                storage.shutdown()
        self.completed.emit(result)
