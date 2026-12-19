"""Qt-free Win32 process identities, bounded pipe messages and external spawning."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import RLock
import time

from ._update_windows import _bind


_spawn_lock = RLock()
MAX_MESSAGE = 4096


class ProtocolError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("invalid_protocol")
        result[key] = value
    return result


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    created: int

    @classmethod
    def parse(cls, value):
        if (type(value) is not dict or set(value) != {"pid", "created"}
                or type(value["pid"]) is not int or not 0 < value["pid"] <= 0xffffffff
                or type(value["created"]) is not int or not 0 < value["created"] < 2**64):
            raise ProtocolError("invalid_process_identity")
        return cls(**value)


class Native:
    def __init__(self):
        self.dll = ctypes.WinDLL("kernel32", use_last_error=True)
        self.open = _bind(self.dll, "OpenProcess", [w.DWORD, w.BOOL, w.DWORD], w.HANDLE)
        self.close = _bind(self.dll, "CloseHandle", [w.HANDLE], w.BOOL)
        self.wait = _bind(self.dll, "WaitForSingleObject", [w.HANDLE, w.DWORD], w.DWORD)
        self.times = _bind(self.dll, "GetProcessTimes", [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4, w.BOOL)
        self.image = _bind(self.dll, "QueryFullProcessImageNameW",
                           [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)], w.BOOL)
        self.pipe = _bind(self.dll, "CreatePipe", [ctypes.POINTER(w.HANDLE), ctypes.POINTER(w.HANDLE),
                                                 ctypes.c_void_p, w.DWORD], w.BOOL)
        self.inherit = _bind(self.dll, "SetHandleInformation", [w.HANDLE, w.DWORD, w.DWORD], w.BOOL)
        self.file_type = _bind(self.dll, "GetFileType", [w.HANDLE], w.DWORD)
        self.peek = _bind(self.dll, "PeekNamedPipe", [w.HANDLE, ctypes.c_void_p, w.DWORD,
            ctypes.c_void_p, ctypes.POINTER(w.DWORD), ctypes.c_void_p], w.BOOL)
        self.read = _bind(self.dll, "ReadFile", [w.HANDLE, ctypes.c_void_p, w.DWORD,
                         ctypes.POINTER(w.DWORD), ctypes.c_void_p], w.BOOL)
        self.write = _bind(self.dll, "WriteFile", self.read.argtypes, w.BOOL)

    def identity(self, handle, pid):
        birth, end, kernel, user = (w.FILETIME() for _ in range(4))
        if not self.times(handle, ctypes.byref(birth), ctypes.byref(end), ctypes.byref(kernel), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        return ProcessIdentity(pid, birth.dwLowDateTime | birth.dwHighDateTime << 32)


class ProcessHandle:
    def __init__(self, identity=None, *, pid=None):
        self.api = Native()
        process_id = identity.pid if identity is not None else pid
        self.handle = self.api.open(0x100000 | 0x1000, False, process_id)
        if not self.handle:
            raise ProtocolError("process_unavailable")
        try:
            self.identity = self.api.identity(self.handle, process_id)
            if identity is not None and self.identity != identity:
                raise ProtocolError("process_identity_mismatch")
        except BaseException:
            self.close()
            raise

    @property
    def exited(self):
        result = self.api.wait(self.handle, 0)
        if result == 0xffffffff:
            raise ProtocolError("process_wait_failed")
        return result == 0

    def image_path(self):
        size = w.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not self.api.image(self.handle, 0, buffer, ctypes.byref(size)):
            raise ProtocolError("process_identity_mismatch")
        return Path(buffer.value)

    def exit_code(self):
        code = w.DWORD()
        get_code = _bind(self.api.dll, "GetExitCodeProcess", [w.HANDLE, ctypes.POINTER(w.DWORD)], w.BOOL)
        if not get_code(self.handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value

    def close(self):
        if self.handle:
            self.api.close(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def current_identity():
    with ProcessHandle(pid=os.getpid()) as process:
        return process.identity


class Channel:
    def __init__(self, read, write):
        self.api = Native()
        if read == write or any(self.api.file_type(x) != 3 for x in (read, write)):
            raise ProtocolError("invalid_pipe")
        self.read_handle, self.write_handle = read, write
        for handle in (read, write):
            if not self.api.inherit(handle, 1, 0):
                raise ProtocolError("invalid_pipe")
        self.pending = bytearray()

    def send(self, kind, **fields):
        payload = (json.dumps(dict(kind=kind, **fields), separators=(",", ":")) + "\n").encode("ascii")
        if len(payload) > MAX_MESSAGE:
            raise ProtocolError("message_too_large")
        count = w.DWORD()
        if not self.api.write(self.write_handle, payload, len(payload), ctypes.byref(count), None) or count.value != len(payload):
            raise ProtocolError("peer_disconnected")

    def receive(self, timeout, *, cancelled=lambda: False, peer=None):
        deadline = time.monotonic() + timeout
        while True:
            if b"\n" in self.pending:
                line, _, rest = self.pending.partition(b"\n")
                self.pending = bytearray(rest)
                try:
                    result = json.loads(line, object_pairs_hook=unique_object)
                except (ValueError, UnicodeError, RecursionError) as error:
                    raise ProtocolError("invalid_protocol") from error
                if type(result) is not dict or type(result.get("kind")) is not str:
                    raise ProtocolError("invalid_protocol")
                return result
            if cancelled():
                raise ProtocolError("handoff_cancelled")
            available = w.DWORD()
            if not self.api.peek(self.read_handle, None, 0, None, ctypes.byref(available), None):
                raise ProtocolError("peer_disconnected")
            if available.value:
                buffer = ctypes.create_string_buffer(min(available.value, MAX_MESSAGE + 1))
                count = w.DWORD()
                if not self.api.read(self.read_handle, buffer, len(buffer), ctypes.byref(count), None) or not count.value:
                    raise ProtocolError("peer_disconnected")
                self.pending.extend(buffer.raw[:count.value])
                if len(self.pending) > MAX_MESSAGE:
                    raise ProtocolError("message_too_large")
            elif peer is not None and peer.exited:
                raise ProtocolError("peer_exited")
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProtocolError("handshake_timeout")
                time.sleep(min(.01, remaining))

    def expect(self, kind, timeout, **kwargs):
        value = self.receive(timeout, **kwargs)
        if value.get("kind") == "error":
            raise ProtocolError(value.get("code") if isinstance(value.get("code"), str) else "invalid_protocol")
        if value != {"kind": kind}:
            raise ProtocolError("invalid_protocol")

    def close(self):
        for name in ("read_handle", "write_handle"):
            handle = getattr(self, name)
            if handle:
                self.api.close(handle)
                setattr(self, name, None)


def pipe_channels():
    api = Native()
    handles = []
    try:
        for _ in range(2):
            read, write = w.HANDLE(), w.HANDLE()
            if not api.pipe(ctypes.byref(read), ctypes.byref(write), None, 65536):
                raise ctypes.WinError(ctypes.get_last_error())
            handles.extend((read.value, write.value))
        # Parent reads first pipe, child reads second pipe.
        parent = Channel(handles[0], handles[3])
        return parent, (handles[2], handles[1])
    except BaseException:
        for handle in handles:
            api.close(handle)
        raise


@contextmanager
def _external_dll_search():
    # SetDllDirectory is process-global. All application Popen sites use this
    # same lock, and the previous value is restored even if CreateProcess fails.
    with _spawn_lock:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        get = _bind(dll, "GetDllDirectoryW", [w.DWORD, w.LPWSTR], w.DWORD)
        set_directory = _bind(dll, "SetDllDirectoryW", [w.LPCWSTR], w.BOOL)
        buffer = ctypes.create_unicode_buffer(32768)
        count = get(len(buffer), buffer)
        if count >= len(buffer) or not set_directory(None):
            raise ProtocolError("dll_environment_failed")
        try:
            yield
        finally:
            if not set_directory(buffer.value if count else None):
                raise ProtocolError("dll_environment_failed")


def spawn_external(command, *, cwd, inherited=(), env=None, **kwargs):
    environment = dict(os.environ if env is None else env)
    environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for name in ("PYTHONHOME", "PYTHONPATH", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QML2_IMPORT_PATH"):
        environment.pop(name, None)
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        root = Path(bundle).resolve()
        environment["PATH"] = os.pathsep.join(value for value in environment.get("PATH", "").split(os.pathsep)
            if value and not Path(value).resolve().is_relative_to(root))
    startup = subprocess.STARTUPINFO()
    api = Native()
    try:
        # Only explicitly listed pipe endpoints are inheritable during spawn.
        with _external_dll_search():
            for handle in inherited:
                if not api.inherit(handle, 1, 1):
                    raise ProtocolError("invalid_pipe")
            startup.lpAttributeList = {"handle_list": list(inherited)}
            return subprocess.Popen([str(x) for x in command], cwd=str(cwd), env=environment,
                startupinfo=startup, close_fds=True, shell=False,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP, **kwargs)
    finally:
        for handle in inherited:
            api.inherit(handle, 1, 0)
