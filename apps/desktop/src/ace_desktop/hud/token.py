"""The HUD session token on disk (M4 review): written for Noah's account only, atomically, never logged.

The Electron main process reads it to open the HUD socket; whoever can read it can answer Noah's approval
cards, so the file is created fresh with no inherited permissions and removed when the server stops.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import subprocess
import sys
from pathlib import Path


class TokenFileError(RuntimeError):
    """The token could not be protected — it is not published at all (fail-closed, Codex M8)."""


def _system32(exe: str) -> str:
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / exe)


def _my_sid() -> str:
    """The SID of the account this process runs as (not the spoofable USERNAME variable)."""
    done = subprocess.run(
        [_system32("whoami.exe"), "/user", "/fo", "csv", "/nh"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )  # fmt: skip
    sid = done.stdout.strip().rsplit(",", 1)[-1].strip().strip('"')
    if done.returncode != 0 or not sid.startswith("S-1-"):
        raise TokenFileError("eigenes Windows-Konto (SID) nicht ermittelbar")
    return sid


def _create_private(path: Path) -> int:
    """A NEW file that only this account can open, from the very first moment (Codex M8: rights set after
    creation leave a window in which another account could open the empty file and keep the handle).
    Windows: CreateFileW with a protected DACL (``D:P``, one entry: this SID, full access), no sharing.
    Elsewhere: O_EXCL with mode 0600. Returns a writable file descriptor."""
    if sys.platform != "win32":
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), wintypes.LPVOID]
    convert.restype = wintypes.BOOL
    create = kernel32.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(SecurityAttributes),
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]  # fmt: skip
    create.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [wintypes.LPVOID]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    descriptor = wintypes.LPVOID()
    if not convert(f"D:P(A;;FA;;;{_my_sid()})", 1, ctypes.byref(descriptor), None):
        raise TokenFileError(f"Rechte-Beschreibung nicht erstellbar (Fehler {ctypes.get_last_error()})")
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        generic_write, no_sharing, create_new, normal = 0x40000000, 0, 1, 0x80
        handle = create(
            str(path), generic_write, no_sharing, ctypes.byref(attributes), create_new, normal, None
        )
    finally:
        kernel32.LocalFree(descriptor)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise TokenFileError(f"Token-Datei nicht anlegbar (Fehler {ctypes.get_last_error()})")
    try:
        return msvcrt.open_osfhandle(handle, os.O_WRONLY)
    except OSError:
        kernel32.CloseHandle(handle)
        raise


def write_token(path: Path, token: str) -> None:
    """A new file, private from its creation, gets the secret through the SAME handle, then is moved into
    place atomically. Any failure removes it and raises — the token is never published unprotected (the
    server then does not start; the HUD cannot connect, nothing leaks)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    created = False
    try:
        fd = _create_private(temp)
        created = True
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
        os.replace(temp, path)  # atomic: the HUD never reads a half-written token
    except BaseException:
        if created:
            temp.unlink(missing_ok=True)
        raise


def clear_token(path: Path, token: str) -> None:
    """Remove the file, but only while it still holds OUR token (another server may have taken over). Codex
    18.21: moved aside atomically FIRST, then checked — a newer token written between a read and a delete
    can no longer be deleted; one that is not ours goes back (Windows' rename never overwrites a newer
    one)."""
    aside = path.with_name(f"{path.name}.{secrets.token_hex(8)}.old")
    try:
        os.replace(path, aside)
    except OSError:
        return  # nothing there (or locked): nothing of ours to remove
    try:
        ours = aside.read_text("utf-8").strip() == token
    except (OSError, UnicodeError):
        ours = False  # unreadable or not text: never assumed ours, it goes back (Codex r2/r3)
    if ours:
        with contextlib.suppress(OSError):
            aside.unlink()
        return
    try:
        os.rename(aside, path)  # not ours: back
    except FileExistsError:  # an even newer one arrived meanwhile: that one stays
        with contextlib.suppress(OSError):
            aside.unlink()
    except OSError:
        pass  # could not go back: kept aside rather than lost
