"""Optional independent splash. Importing the client does not import Qt.

The same executable hosts the helper. Its only inherited handle is the read
end of a Windows pipe; EOF cancels it even after a hard parent-process exit.
"""

import atexit
from contextlib import contextmanager
import ctypes
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import weakref


HELPER_FLAG = "--sl-loading-helper"
SHOW_DELAY = .45
_active = weakref.WeakSet()
_unreaped_leases = []  # Fail closed if an exact owned child cannot be reaped.
_children = {}  # Exact Popen handles, including helpers already fading/reaping.
_logger = logging.getLogger(__name__)


def _kernel():
    from ctypes import wintypes

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
                              ctypes.c_void_p, wintypes.DWORD]
    dll.CreatePipe.restype = wintypes.BOOL
    dll.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    dll.SetHandleInformation.restype = wintypes.BOOL
    dll.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    dll.ReadFile.restype = wintypes.BOOL
    dll.WriteFile.argtypes = dll.ReadFile.argtypes
    dll.WriteFile.restype = wintypes.BOOL
    dll.CloseHandle.argtypes = [wintypes.HANDLE]
    dll.CloseHandle.restype = wintypes.BOOL
    return dll


def cancel_all():
    for splash in list(_active):
        splash.cancel()


atexit.register(cancel_all)


def helper_process_identities():
    from .update_process import Native
    api = Native()
    result = []
    for pid, process in list(_children.items()):
        if process.poll() is None:
            result.append(api.identity(int(process._handle), pid))
        else:
            _children.pop(pid, None)
    return tuple(result)


class LoadingSplash:
    def __init__(self, text="Подготовка приложения…", *, installation=None):
        self.closed = False
        self.handed_off = False
        self._process = self._pipe = self._watch = None
        self._installation_lease = None
        self._text = text
        _active.add(self)
        if sys.platform != "win32":
            self.closed = True
            return
        read = None
        try:
            from ctypes import wintypes
            cwd = Path(sys.executable).parent
            if installation is not None and installation.mode != "development":
                from .update_installation import InstallationLock, qt_working_directory
                cwd = qt_working_directory(installation.directory, installation.identity)
                # Cover Popen/bootloader startup before the child's own early
                # helper registration, and retain until its exact process exits.
                self._installation_lease = InstallationLock(installation)
                self._installation_lease.register("helper")

            class Security(ctypes.Structure):
                _fields_ = [("length", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

            self._dll = _kernel()
            read, write = wintypes.HANDLE(), wintypes.HANDLE()
            security = Security(ctypes.sizeof(Security), None, True)
            if not self._dll.CreatePipe(ctypes.byref(read), ctypes.byref(write), ctypes.byref(security), 65536):
                raise ctypes.WinError(ctypes.get_last_error())
            self._pipe = write.value
            if not self._dll.SetHandleInformation(write, 1, 0):  # Never inherit the writer.
                raise ctypes.WinError(ctypes.get_last_error())
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            launch_window = user32.GetForegroundWindow() or 0
            environment = os.environ.copy()
            command = [sys.executable]
            if not getattr(sys, "frozen", False):
                # Windows venv executables are redirectors. Bypass that extra
                # process while preserving its venv/site-packages selection.
                if sys.prefix != sys.base_prefix:
                    command[0] = sys._base_executable
                    environment["__PYVENV_LAUNCHER__"] = sys.executable
                command += ["-B", str(Path(__file__).resolve().parents[1] / "gui_main.py")]
            command += [HELPER_FLAG, str(read.value), str(time.monotonic() + SHOW_DELAY),
                        str(os.getpid()), str(launch_window)]
            if getattr(sys, "frozen", False):
                environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            from .update_process import spawn_external
            self._process = spawn_external(command, cwd=cwd,
                inherited=(read.value,), env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _children[self._process.pid] = self._process
            self.set_status(text)
        except Exception:
            _logger.warning("Loading splash unavailable", exc_info=True)
            self.cancel()
        finally:
            if read is not None and read.value:
                self._dll.CloseHandle(read)

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if kind is not None or not self.handed_off:
            self.cancel()

    def _send(self, command, **values):
        if self.closed or self._pipe is None:
            return
        try:
            from ctypes import wintypes

            # Only a handful of bounded phase messages, never per-entry progress.
            data = (json.dumps({"command": command, **values}, ensure_ascii=False) + "\n").encode("utf8")
            if len(data) > 2048:
                raise ValueError("Splash message too long")
            written = wintypes.DWORD()
            if not self._dll.WriteFile(self._pipe, data, len(data), ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if written.value != len(data):
                raise OSError("Incomplete splash message")
        except Exception:
            _logger.warning("Loading splash communication failed", exc_info=True)
            self.cancel()

    def set_status(self, text):
        self._text = text
        self._send("status", text=text)

    def pause(self):
        self._send("pause")

    def resume(self, text):
        self._text = text
        self._send("resume", text=text)

    def continue_with(self, text):
        """Transfer an unfinished session, invalidating its old ready callback."""
        if self._watch is not None:
            self._watch.stop()
            self._watch = None
        self.handed_off = False
        self.set_status(text)

    @contextmanager
    def dialogs(self):
        """Keep loading continuous unless the guarded call actually shows a modal."""
        guard = None
        if not self.closed:
            try:
                guard = _dialog_guard(self)
            except Exception:
                _logger.warning("Loading splash dialog tracking unavailable", exc_info=True)
                self.cancel()
        try:
            yield
        finally:
            if guard is not None:
                guard.stop()

    def finish_when_ready(self, window, ready=None):
        if self.closed or self._watch is not None:
            return
        try:
            self.handed_off = True
            self._watch = _watch_window(self, window, ready)
            self._watch.check()
        except Exception:
            _logger.warning("Loading splash readiness tracking failed", exc_info=True)
            self.cancel()

    def _retire(self, abort):
        if self.closed:
            return
        self.closed = True
        _active.discard(self)
        if self._watch is not None:
            try:
                self._watch.stop()
            except RuntimeError:
                pass  # The target may already be in QObject destruction.
            self._watch = None
        if self._pipe is not None:
            self._dll.CloseHandle(self._pipe)
            self._pipe = None
        process, self._process = self._process, None
        lease, self._installation_lease = self._installation_lease, None
        if process is not None:
            if abort:
                try:
                    if process.poll() is None:
                        process.kill()  # Exact owned helper, never a process-name kill.
                    process.wait(timeout=.2)
                except (OSError, subprocess.TimeoutExpired):
                    _logger.warning("Could not stop loading splash", exc_info=True)
                if process.poll() is not None:
                    _children.pop(process.pid, None)
                if lease is not None:
                    if process.poll() is not None:
                        lease.close()
                    else:
                        _unreaped_leases.append((process, lease))
                return  # Also safe from atexit, where starting threads is forbidden.

            def reap():
                try:
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                except OSError:
                    _logger.warning("Could not reap loading splash", exc_info=True)
                finally:
                    if process.poll() is not None:
                        _children.pop(process.pid, None)
                    if lease is not None:
                        if process.poll() is not None:
                            lease.close()
                        else:
                            _unreaped_leases.append((process, lease))

            threading.Thread(target=reap, name="splash-cleanup", daemon=True).start()
        elif lease is not None:
            lease.close()

    def finish(self):
        self._send("finish")
        self._retire(False)

    def cancel(self):
        self._retire(True)


def _window_minimized(window):
    # A modal preview can be hidden through its minimized main-window parent.
    while window is not None:
        if window.isMinimized():
            return True
        window = window.parentWidget()
    return False


def _watch_window(splash, window, ready):
    from PySide6.QtCore import QEvent, QObject, QTimer, Qt
    from PySide6.QtGui import QGuiApplication

    class Watch(QObject):
        def __init__(self):
            super().__init__(window)
            self.paint_requested = False
            self.stopped = False
            self.timer = QTimer(self)
            self.timer.setInterval(25)
            self.timer.timeout.connect(self.check)
            window.installEventFilter(self)
            window.destroyed.connect(splash.cancel)
            self.timer.start()

        def stop(self):
            self.stopped = True
            self.timer.stop()
            window.removeEventFilter(self)
            window.destroyed.disconnect(splash.cancel)
            self.deleteLater()

        def check(self):
            if self.stopped:
                return
            try:
                if ready is not None and not ready():
                    return
                if (_window_minimized(window)
                        or QGuiApplication.applicationState() != Qt.ApplicationState.ApplicationActive):
                    # Do not revive a completed operation when the user returns.
                    # The original readiness callback still runs before this.
                    splash.finish()
                    return
                handle = window.windowHandle()
                if not self.paint_requested and window.isVisible() and handle is not None and handle.isExposed():
                    self.paint_requested = True
                    window.update()
            except Exception:
                _logger.warning("Loading splash target unavailable", exc_info=True)
                splash.cancel()

        def eventFilter(self, watched, event):
            if self.stopped:
                return False
            # Iconification can send a spontaneous Hide before Qt's state flag.
            if (event.type() == QEvent.Type.Close
                    or (event.type() == QEvent.Type.Hide and not event.spontaneous()
                        and not _window_minimized(window))):
                splash.cancel()
            elif event.type() == QEvent.Type.Paint and self.paint_requested:
                self.paint_requested = False
                self.timer.stop()
                # Return from the final paint before allowing the helper to fade.
                QTimer.singleShot(0, self.complete)
            return False

        def complete(self):
            if self.stopped:
                return
            try:
                if ready is not None and not ready():
                    self.timer.start()
                elif window.isVisible() or _window_minimized(window):
                    splash.finish()
                else:
                    splash.cancel()
            except Exception:
                _logger.warning("Loading splash target disappeared", exc_info=True)
                splash.cancel()

    return Watch()


def _dialog_guard(splash):
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtWidgets import QApplication, QDialog

    app = QApplication.instance()

    class Guard(QObject):
        def __init__(self):
            super().__init__(app)
            self.modals = set()
            app.installEventFilter(self)

        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Show and isinstance(watched, QDialog) and watched.isModal():
                if not self.modals:
                    splash.pause()
                self.modals.add(watched)
            elif event.type() == QEvent.Type.Hide and watched in self.modals:
                self.modals.discard(watched)
                if not self.modals:
                    splash.resume(splash._text)
            return False

        def stop(self):
            app.removeEventFilter(self)
            if self.modals:
                splash.resume(splash._text)
            self.modals.clear()
            self.deleteLater()

    return Guard()


class _VisibilityEvents:
    """Foreground/minimize WinEvents in the helper's existing message loop."""

    def __init__(self, process_id, launch_window, changed):
        from ctypes import wintypes

        self.process_id, self.launch_window, self.changed = process_id, launch_window, changed
        self.minimized, self.handles = set(), []
        self.bootstrap, self.allowed = True, None
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        event_proc = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                      wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user32.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                                              event_proc, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        self.user32.SetWinEventHook.restype = wintypes.HANDLE
        self.user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        self.user32.UnhookWinEvent.restype = wintypes.BOOL
        self.user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        self.user32.EnumWindows.restype = wintypes.BOOL
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetAncestor.restype = wintypes.HWND
        self.user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.GetWindowLongW.restype = wintypes.LONG
        self.user32.GetForegroundWindow.argtypes = []
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        for name in ("IsWindowVisible", "IsIconic"):
            function = getattr(self.user32, name)
            function.argtypes, function.restype = [wintypes.HWND], wintypes.BOOL

        def main_window(hwnd):
            return (bool(hwnd) and self.user32.GetAncestor(hwnd, 3) == hwnd  # GA_ROOTOWNER
                    and not self.user32.GetWindowLongW(hwnd, -20) & 0x80)  # WS_EX_TOOLWINDOW

        @event_proc
        def event(hook, kind, hwnd, object_id, child_id, thread_id, timestamp):
            if kind == 0x0003:  # FOREGROUND: includes windows of other processes.
                self.foreground(hwnd)
            elif main_window(hwnd):
                if kind == 0x0016:
                    self.minimized.add(hwnd)
                else:
                    self.minimized.discard(hwnd)
                self.foreground(hwnd if kind == 0x0016 else None)

        self.callback = event  # Keep the ctypes callback alive until UnhookWinEvent.
        try:
            # Foreground changes must be global: a parent-PID filter would miss
            # the very event that switches to another application.
            for first, last, pid in ((0x0016, 0x0017, process_id), (0x0003, 0x0003, 0)):
                handle = self.user32.SetWinEventHook(first, last, None, event, pid, 0, 0)
                if not handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.handles.append(handle)
            main_windows = []

            @enum_proc
            def initial(hwnd, parameter):
                pid = wintypes.DWORD()
                self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == process_id and main_window(hwnd) and self.user32.IsWindowVisible(hwnd):
                    main_windows.append(hwnd)
                    if self.user32.IsIconic(hwnd):
                        self.minimized.add(hwnd)
                return True

            # One initial snapshot covers minimizing before the helper starts.
            # Later visibility changes come only from events, never OS polling.
            if not self.user32.EnumWindows(initial, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            self.bootstrap = self.bootstrap and not main_windows
            self.foreground()
        except BaseException:
            self.close()
            raise

    def foreground(self, fallback=None):
        from ctypes import wintypes

        # Query only on an event/initialization, not from the animation timer.
        # Current HWND avoids acting on an old queued foreground notification.
        hwnd = self.user32.GetForegroundWindow() or fallback
        if not hwnd:
            if self.allowed is None:
                self.allowed = self.bootstrap
                self.changed(self.allowed)
            return  # NULL during activation transitions is not a focus change.
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid():
            return  # The non-activating helper cannot establish app activity.
        if pid.value == self.process_id:
            self.bootstrap = False
            root = self.user32.GetAncestor(hwnd, 3) or hwnd
            allowed = root not in self.minimized and not self.user32.IsIconic(root)
        elif self.bootstrap and hwnd == self.launch_window:
            # Before the first app window, retain launch intent only while the
            # original launcher remains foreground. An actual switch revokes it.
            allowed = True
        else:
            self.bootstrap = False
            allowed = False
        if allowed != self.allowed:
            self.allowed = allowed
            self.changed(allowed)

    def close(self):
        remaining = []
        for handle in self.handles:
            if not self.user32.UnhookWinEvent(handle):
                _logger.warning("Could not release loading splash WinEvent hook: %s", ctypes.get_last_error())
                remaining.append(handle)
        self.handles = remaining
        if not remaining:
            self.callback = None


def run_helper(arguments):
    """Internal same-executable entry, before importing the application UI."""
    if sys.platform != "win32" or len(arguments) != 4:
        return 2
    try:
        handle, deadline, process_id = int(arguments[0]), float(arguments[1]), int(arguments[2])
        launch_window = int(arguments[3])
        if process_id <= 0:
            return 2
    except ValueError:
        return 2
    dll = _kernel()
    condition = threading.Condition()
    state = {"text": "Подготовка приложения…", "paused": False, "allowed": True,
             "end": None, "deadline": deadline}

    def read():
        from ctypes import wintypes

        buffer = ctypes.create_string_buffer(4096)
        pending = b""
        try:
            while True:
                count = wintypes.DWORD()
                if not dll.ReadFile(handle, buffer, len(buffer), ctypes.byref(count), None) or not count.value:
                    break
                pending += buffer.raw[:count.value]
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    message = json.loads(line)
                    with condition:
                        command = message.get("command")
                        if command == "finish":
                            state["end"] = "finish"
                        elif command == "pause":
                            state["paused"] = True
                        elif command == "resume":
                            state["paused"] = False
                        if "text" in message:
                            state["text"] = str(message["text"])
                        condition.notify_all()
                if len(pending) > 2048:
                    break
        except (OSError, ValueError, TypeError):
            pass
        finally:
            dll.CloseHandle(handle)
            with condition:
                # A normal finish closes the pipe too; retain its short fade.
                if state["end"] is None:
                    # This process owns no user data. Exit from the reader even
                    # if Qt is still importing or its GUI thread is unresponsive.
                    os._exit(0)
                condition.notify_all()
            # The ordinary fade lasts 210 ms. Bound even a stuck Qt shutdown
            # independently of the parent (which may itself have just crashed).
            time.sleep(1)
            os._exit(0)

    threading.Thread(target=read, name="splash-pipe", daemon=True).start()
    with condition:
        while state["end"] is None and (state["paused"] or time.monotonic() < state["deadline"]):
            condition.wait(None if state["paused"] else max(.001, state["deadline"] - time.monotonic()))
        if state["end"] is not None:
            return 0  # Fast operation: do not even import Qt/create a window.

    from PySide6.QtCore import QEasingCurve, QRectF, QTimer, Qt, QVariantAnimation
    from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPixmap
    from PySide6.QtWidgets import QApplication, QWidget
    from .resources import asset_path

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    with condition:
        if state["end"] is not None:
            return 0

    class Splash(QWidget):
        WIDTH, HEIGHT = 324, 228

        def __init__(self):
            super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                             | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus
                             | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.NoDropShadowWindowHint)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.resize(self.WIDTH, self.HEIGHT)
            self.move(app.primaryScreen().availableGeometry().center() - self.rect().center())
            self.center = QRectF(self.geometry()).center()
            self.logo = QPixmap(str(asset_path("icons", "app.png")))
            self.text = state["text"]
            self.progress = self.exit_value = 0.0
            self.finishing = False
            self.flow = QVariantAnimation(self)
            self.flow.setDuration(1350)
            self.flow.setStartValue(0.0)
            self.flow.setEndValue(1.0)
            self.flow.setLoopCount(-1)
            self.flow.valueChanged.connect(self.animate_bar)
            self.flow.start()
            self.exit_animation = QVariantAnimation(self)
            self.exit_animation.setDuration(210)
            self.exit_animation.setStartValue(0.0)
            self.exit_animation.setEndValue(1.0)
            self.exit_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
            self.exit_animation.valueChanged.connect(self.animate_exit)
            self.exit_animation.finished.connect(app.quit)
            self.poll = QTimer(self)
            self.poll.setInterval(20)
            self.poll.timeout.connect(self.synchronize)
            self.poll.start()
            QTimer.singleShot(0, self.synchronize)

        def animate_bar(self, value):
            self.progress = value
            self.update()

        def animate_exit(self, value):
            self.exit_value = value
            width, height = round(self.WIDTH * (1 + .045 * value)), round(self.HEIGHT * (1 + .045 * value))
            self.setGeometry(round(self.center.x() - width / 2), round(self.center.y() - height / 2), width, height)
            self.update()

        def synchronize(self):
            with condition:
                current = dict(state)
            if not current["allowed"]:
                self.hide()
            if current["end"] == "abort":
                app.quit()
            elif current["end"] == "finish":
                if not self.finishing:
                    self.finishing = True
                    if self.isVisible():
                        self.exit_animation.start()
                    else:
                        app.quit()
            elif current["paused"] or not current["allowed"] or time.monotonic() < current["deadline"]:
                self.hide()
            else:
                self.text = current["text"]
                if not self.isVisible():
                    self.show()
                self.update()

        def paintEvent(self, event):
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.scale(self.width() / self.WIDTH, self.height() / self.HEIGHT)
            painter.setOpacity(1 - self.exit_value)
            painter.setPen(QColor("#3A444F"))
            painter.setBrush(QColor("#22282E"))
            painter.drawRoundedRect(QRectF(.5, .5, self.WIDTH - 1, self.HEIGHT - 1), 12, 12)
            painter.drawPixmap(94, 0, 136, 136, self.logo)
            font = QFont("Segoe UI", 14)
            font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(font)
            painter.setPen(QColor("#D6DCE3"))
            painter.drawText(QRectF(18, 132, self.WIDTH - 36, 28), Qt.AlignmentFlag.AlignCenter, "Stellaris Localizer")
            track = QPainterPath()
            track.addRoundedRect(QRectF(85, 176, 154, 3), 1.5, 1.5)
            painter.fillPath(track, QColor("#343E49"))
            painter.save()
            painter.setClipPath(track)
            painter.fillRect(QRectF(85 - 53 + 207 * self.progress, 176, 53, 3), QColor("#6B95C0"))
            painter.restore()
            painter.setFont(QFont("Segoe UI", 9))
            painter.setPen(QColor("#A4AFBB"))
            status = painter.fontMetrics().elidedText(self.text, Qt.TextElideMode.ElideRight, self.WIDTH - 36)
            painter.drawText(QRectF(18, 190, self.WIDTH - 36, 22), Qt.AlignmentFlag.AlignCenter, status)

    splash = Splash()

    def visibility_changed(allowed):
        with condition:
            state["allowed"] = allowed
        if not allowed:
            splash.hide()  # Runs on the helper's GUI thread, even if the parent is busy.

    try:
        visibility = _VisibilityEvents(process_id, launch_window, visibility_changed)
    except Exception:
        # Optional UI must not remain permanently on top if tracking is unavailable.
        _logger.warning("Loading splash visibility tracking unavailable", exc_info=True)
        return 0
    try:
        return app.exec()
    finally:
        visibility.close()
