"""Small Win32 adapter for portable-installation identity, locks and ACL checks.

No Qt imports and no inheritable handles. The public protocol lives in
update_installation; these handles are never handed to child processes.
"""

import ctypes
from ctypes import wintypes as w
from contextlib import contextmanager


class Overlapped(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", w.DWORD), ("OffsetHigh", w.DWORD), ("hEvent", w.HANDLE)]


class FileId(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_ulonglong), ("identifier", ctypes.c_ubyte * 16)]


class Mapping(ctypes.Structure):
    _fields_ = [("read", w.DWORD), ("write", w.DWORD), ("execute", w.DWORD), ("all", w.DWORD)]


def _bind(dll, name, args, result):
    function = getattr(dll, name)
    function.argtypes, function.restype = args, result
    return function


class Windows:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.security = ctypes.WinDLL("advapi32", use_last_error=True)
        self.create = _bind(self.kernel, "CreateFileW", [w.LPCWSTR, w.DWORD, w.DWORD,
                            ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE], w.HANDLE)
        self.close = _bind(self.kernel, "CloseHandle", [w.HANDLE], w.BOOL)
        self.inherit = _bind(self.kernel, "SetHandleInformation", [w.HANDLE, w.DWORD, w.DWORD], w.BOOL)
        self.info = _bind(self.kernel, "GetFileInformationByHandleEx",
                          [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD], w.BOOL)
        self.final_path = _bind(self.kernel, "GetFinalPathNameByHandleW",
                                [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD)
        self.lock_file = _bind(self.kernel, "LockFileEx", [w.HANDLE, w.DWORD, w.DWORD,
                               w.DWORD, w.DWORD, ctypes.POINTER(Overlapped)], w.BOOL)
        self.unlock_file = _bind(self.kernel, "UnlockFileEx", [w.HANDLE, w.DWORD, w.DWORD,
                                 w.DWORD, ctypes.POINTER(Overlapped)], w.BOOL)
        self.get_process = _bind(self.kernel, "GetCurrentProcess", [], w.HANDLE)
        self.get_thread = _bind(self.kernel, "GetCurrentThread", [], w.HANDLE)
        self.open_process_token = _bind(self.security, "OpenProcessToken",
                                        [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)], w.BOOL)
        self.open_thread_token = _bind(self.security, "OpenThreadToken",
            [w.HANDLE, w.DWORD, w.BOOL, ctypes.POINTER(w.HANDLE)], w.BOOL)
        self.duplicate_token = _bind(self.security, "DuplicateToken",
            [w.HANDLE, ctypes.c_int, ctypes.POINTER(w.HANDLE)], w.BOOL)
        self.file_security = _bind(self.security, "GetFileSecurityW",
            [w.LPCWSTR, w.DWORD, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)], w.BOOL)
        self.access_check = _bind(self.security, "AccessCheck", [ctypes.c_void_p, w.HANDLE,
            w.DWORD, ctypes.POINTER(Mapping), ctypes.c_void_p, ctypes.POINTER(w.DWORD),
            ctypes.POINTER(w.DWORD), ctypes.POINTER(w.BOOL)], w.BOOL)
        self.local_folder = _bind(ctypes.WinDLL("shell32", use_last_error=True), "SHGetFolderPathW",
            [w.HWND, ctypes.c_int, w.HANDLE, w.DWORD, w.LPWSTR], ctypes.c_long)

    def open(self, path, *, locks=False):
        # Exclude FILE_SHARE_DELETE for the permanent lock file: replacing its
        # name while a participant is live must not create a second lock domain.
        handle = self.create(str(path), 0xc0000000 if locks else 0,
                             3 if locks else 7, None, 4 if locks else 3,
                             0x00200000 if locks else 0x02000000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        if not self.inherit(handle, 1, 0):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close(handle)
            raise error
        return handle

    def identity(self, path):
        handle = self.open(path)
        try:
            identity = FileId()
            if not self.info(handle, 18, ctypes.byref(identity), ctypes.sizeof(identity)):
                raise ctypes.WinError(ctypes.get_last_error())
            size = self.final_path(handle, None, 0, 0)
            if not size:
                raise ctypes.WinError(ctypes.get_last_error())
            buffer = ctypes.create_unicode_buffer(size + 1)
            count = self.final_path(handle, buffer, len(buffer), 0)
            if not count or count >= len(buffer):
                raise ctypes.WinError(ctypes.get_last_error())
            return buffer.value, identity.volume, bytes(identity.identifier)
        finally:
            self.close(handle)

    @contextmanager
    def pin(self, path, *, directory=False):
        # Deny delete/rename, and deny writers for files. Never follow a final reparse point.
        handle = self.create(str(path), 0x80000000, 3 if directory else 1, None, 3,
                             0x02200000 if directory else 0x00200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            self.close(handle)

    def short_path(self, path):
        get_short = _bind(self.kernel, "GetShortPathNameW", [w.LPCWSTR, w.LPWSTR, w.DWORD], w.DWORD)
        buffer = ctypes.create_unicode_buffer(32768)
        count = get_short(str(path), buffer, len(buffer))
        if not count or count >= len(buffer):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.value

    def lock(self, handle, offset, *, exclusive=True):
        overlap = Overlapped(Offset=offset)
        if self.lock_file(handle, 1 | (2 if exclusive else 0), 0, 1, 0, ctypes.byref(overlap)):
            return True
        error = ctypes.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION; all calls are synchronous/nonwaiting.
            return False
        raise ctypes.WinError(error)

    def unlock(self, handle, offset):
        overlap = Overlapped(Offset=offset)
        if not self.unlock_file(handle, 0, 1, 0, ctypes.byref(overlap)):
            raise ctypes.WinError(ctypes.get_last_error())

    def local_app_data(self):
        buffer = ctypes.create_unicode_buffer(260)
        result = self.local_folder(None, 0x1c, None, 0, buffer)  # CSIDL_LOCAL_APPDATA
        if result < 0 or not buffer.value:
            raise OSError("Local application data is unavailable")
        return buffer.value

    @contextmanager
    def token(self):
        original, impersonation = w.HANDLE(), w.HANDLE()
        try:
            if not self.open_thread_token(self.get_thread(), 0x000a, True, ctypes.byref(original)):
                if ctypes.get_last_error() != 1008:  # ERROR_NO_TOKEN
                    raise ctypes.WinError(ctypes.get_last_error())
                if not self.open_process_token(self.get_process(), 0x000a, ctypes.byref(original)):
                    raise ctypes.WinError(ctypes.get_last_error())
            if not self.duplicate_token(original, 2, ctypes.byref(impersonation)):
                raise ctypes.WinError(ctypes.get_last_error())
            yield impersonation
        finally:
            if impersonation:
                self.close(impersonation)
            if original:
                self.close(original)

    def permits(self, path, access, token):
        size = w.DWORD()
        # OWNER | GROUP | DACL; do not request SACL or enable privileges.
        self.file_security(str(path), 7, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        descriptor = ctypes.create_string_buffer(size.value)
        if not self.file_security(str(path), 7, descriptor, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        mapping = Mapping(0x120089, 0x120116, 0x1200a0, 0x1f01ff)
        privileges_size = w.DWORD(1024)
        privileges = ctypes.create_string_buffer(privileges_size.value)
        granted, allowed = w.DWORD(), w.BOOL()
        if not self.access_check(descriptor, token, access, ctypes.byref(mapping), privileges,
                                 ctypes.byref(privileges_size), ctypes.byref(granted), ctypes.byref(allowed)):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(allowed.value)
