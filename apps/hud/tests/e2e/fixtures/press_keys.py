"""E2E fixture: press a key chord system-wide via SendInput, like Noah's keyboard (global hotkeys).

Usage: ``python press_keys.py ctrl alt a`` — only the keys listed in ``VK``.
"""

import ctypes
import sys
import time
from ctypes import wintypes

VK = {"ctrl": 0x11, "alt": 0x12, "a": 0x41, "backspace": 0x08}


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [  # noqa: RUF012 — ctypes layout
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]  # noqa: RUF012

    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]  # noqa: RUF012


def send(vk: int, up: bool) -> None:
    item = INPUT(type=1)  # INPUT_KEYBOARD
    item.ki = KEYBDINPUT(vk, 0, 0x0002 if up else 0, 0, 0)  # KEYEVENTF_KEYUP
    ctypes.windll.user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(INPUT))


keys = [VK[k] for k in sys.argv[1:]]
for vk in keys:
    send(vk, False)
    time.sleep(0.03)
for vk in reversed(keys):
    send(vk, True)
    time.sleep(0.03)
