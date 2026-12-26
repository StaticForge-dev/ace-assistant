"""A tiny Win32 window with one labelled multi-line EDIT field (control id 15) — the live test types into it.

Started only by the live UIA test: its own process, so the test never touches a program Noah uses
(Win11 Notepad opens tabs in Noah's window). Usage: ``python own_editor.py <title>``.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = (
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
)  # fmt: skip


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]  # fmt: skip


WS_OVERLAPPEDWINDOW, WS_VISIBLE, WS_CHILD, WS_BORDER = 0x00CF0000, 0x10000000, 0x40000000, 0x00800000
ES_MULTILINE, ES_AUTOVSCROLL, ES_WANTRETURN = 0x0004, 0x0040, 0x1000
WM_DESTROY, EDIT_ID = 0x0002, 15


def _proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def main(title: str) -> None:
    instance = kernel32.GetModuleHandleW(None)
    proc = WNDPROC(_proc)
    cls = WNDCLASSW(lpfnWndProc=proc, hInstance=instance, hbrBackground=6, lpszClassName="AceTestEditor")
    if not user32.RegisterClassW(ctypes.byref(cls)):
        raise ctypes.WinError(ctypes.get_last_error())
    main_hwnd = user32.CreateWindowExW(
        0,
        "AceTestEditor",
        title,
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        200,
        200,
        520,
        320,
        None,
        None,
        instance,
        None,
    )
    # the label in front of the field: Windows names the field after it ("a field Windows can name")
    user32.CreateWindowExW(
        0, "STATIC", "Notiz", WS_CHILD | WS_VISIBLE, 10, 10, 200, 20, main_hwnd, None, instance, None
    )
    style = WS_CHILD | WS_VISIBLE | WS_BORDER | ES_MULTILINE | ES_AUTOVSCROLL | ES_WANTRETURN
    edit = user32.CreateWindowExW(0, "EDIT", "", style, 10, 36, 480, 220, main_hwnd, EDIT_ID, instance, None)
    user32.SetForegroundWindow(main_hwnd)
    user32.SetFocus(edit)
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    main(sys.argv[1])
