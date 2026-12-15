"""A preview button on SEE's own Windows print dialog, scoped to its UI thread.

No global hook, foreign process/window, foreground change, or printer action.
The hook and subclass callbacks remain alive until the modal dialog returns.
"""
from __future__ import annotations
import os


class NativePreviewButton:
    BUTTON_ID = 0x6E51
    SUBCLASS_ID = 0x6E52

    def __init__(self, preview):
        self.preview = preview
        self.hook = None
        self.hwnd = None
        self.error = ""

    def start(self):
        from PySide6.QtGui import QGuiApplication
        if os.name != "nt" or QGuiApplication.platformName() != "windows":
            return
        import ctypes as c
        from ctypes import wintypes as w
        self.c = c
        self.u = c.WinDLL("user32", use_last_error=True)
        self.cc = c.WinDLL("comctl32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        result = c.c_ssize_t
        self.HOOKPROC = c.WINFUNCTYPE(result, c.c_int, w.WPARAM, w.LPARAM)
        self.SUBPROC = c.WINFUNCTYPE(result, w.HWND, w.UINT, w.WPARAM, w.LPARAM, c.c_size_t, c.c_size_t)
        self.u.SetWindowsHookExW.argtypes = [c.c_int, self.HOOKPROC, w.HINSTANCE, w.DWORD]
        self.u.SetWindowsHookExW.restype = w.HANDLE
        self.u.CallNextHookEx.argtypes = [w.HANDLE, c.c_int, w.WPARAM, w.LPARAM]
        self.u.CallNextHookEx.restype = result
        self.u.UnhookWindowsHookEx.argtypes = [w.HANDLE]
        self.u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
        self.u.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
        self.u.GetClientRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
        self.u.GetWindowRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
        self.u.SetWindowPos.argtypes = [w.HWND, w.HWND, c.c_int, c.c_int, c.c_int, c.c_int, w.UINT]
        self.u.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                                          c.c_int, c.c_int, c.c_int, c.c_int,
                                          w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p]
        self.u.CreateWindowExW.restype = w.HWND
        self.u.SendMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self.u.SendMessageW.restype = result
        self.u.EnableWindow.argtypes = [w.HWND, w.BOOL]
        self.u.IsWindow.argtypes = [w.HWND]
        self.cc.SetWindowSubclass.argtypes = [w.HWND, self.SUBPROC, c.c_size_t, c.c_size_t]
        self.cc.SetWindowSubclass.restype = w.BOOL
        self.cc.RemoveWindowSubclass.argtypes = [w.HWND, self.SUBPROC, c.c_size_t]
        self.cc.DefSubclassProc.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        self.cc.DefSubclassProc.restype = result
        kernel.GetCurrentThreadId.restype = w.DWORD
        self._hook_callback = self.HOOKPROC(self._on_activate)
        self._subclass_callback = self.SUBPROC(self._on_message)
        # Nonzero current-thread id is essential: never hook another thread.
        self.hook = self.u.SetWindowsHookExW(5, self._hook_callback, None, kernel.GetCurrentThreadId())
        if not self.hook:
            self.error = "無法加入原生預覽按鈕。"

    def _on_activate(self, code, hwnd, data):
        try:
            if code == 5 and self.hwnd is None:
                from ctypes import wintypes as w
                pid = w.DWORD()
                self.u.GetWindowThreadProcessId(hwnd, self.c.byref(pid))
                name = self.c.create_unicode_buffer(128)
                self.u.GetClassNameW(hwnd, name, len(name))
                if pid.value == os.getpid() and name.value == "#32770":
                    self._attach(hwnd)
        except Exception as exc:
            self.error = str(exc)
        return self.u.CallNextHookEx(self.hook, code, hwnd, data)

    def _attach(self, hwnd):
        from ctypes import wintypes as w
        if not self.cc.SetWindowSubclass(hwnd, self._subclass_callback, self.SUBCLASS_ID, 0):
            raise OSError("無法加入原生預覽按鈕。")
        self.hwnd = hwnd
        client, outer = w.RECT(), w.RECT()
        self.u.GetClientRect(hwnd, self.c.byref(client))
        self.u.GetWindowRect(hwnd, self.c.byref(outer))
        # Append one footer; leave all standard controls and their positions intact.
        self.u.SetWindowPos(hwnd, None, 0, 0, outer.right-outer.left, outer.bottom-outer.top+46, 0x16)
        button = self.u.CreateWindowExW(0, "BUTTON", "SEE 預覽…", 0x50010000,
                                       12, client.bottom+8, 120, 28, hwnd,
                                       self.BUTTON_ID, None, None)
        if not button:
            raise OSError("建立預覽按鈕失敗。")
        font = self.u.SendMessageW(hwnd, 0x31, 0, 0)
        if font:
            self.u.SendMessageW(button, 0x30, font, 1)

    def _on_message(self, hwnd, message, wp, lp, subclass_id, data):
        if message == 0x111 and wp & 0xFFFF == self.BUTTON_ID:
            self.u.EnableWindow(hwnd, False)
            try:
                self.preview()
            except Exception as exc:
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.warning(None, "預覽失敗", str(exc))
            finally:
                if self.u.IsWindow(hwnd):
                    self.u.EnableWindow(hwnd, True)
            return 0
        if message == 0x82:
            self.cc.RemoveWindowSubclass(hwnd, self._subclass_callback, self.SUBCLASS_ID)
        return self.cc.DefSubclassProc(hwnd, message, wp, lp)

    def close(self):
        if self.hook:
            self.u.UnhookWindowsHookEx(self.hook)
            self.hook = None
        if self.hwnd and self.u.IsWindow(self.hwnd):
            self.cc.RemoveWindowSubclass(self.hwnd, self._subclass_callback, self.SUBCLASS_ID)
