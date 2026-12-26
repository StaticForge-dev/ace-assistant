"""Why did Windows refuse Ace's mouse/keyboard input? Evidence, not guesses (Codex review 2026-09-25).

Noah's live test 2026-09-25: every ``SendInput`` came back short with ``GetLastError() == 0``. Microsoft says
neither the return value nor the last error tells UIPI apart from anything else, so this module only
COLLECTS what can be measured read-only — integrity levels of Ace and of the target, UIAccess, job UI
restrictions, whether Ace's desktop is the input desktop, whether anti-cheat services run — and words the
message carefully: a running Vanguard is reported as "aktiv", never as "the cause".

Nothing here sends input or changes anything; every probe is a query and may fail (→ ``None``).
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Any

_PROCESS_QUERY_LIMITED = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY, _TOKEN_UIACCESS = 25, 26
_JOB_UI_RESTRICTIONS = 4
_SC_CONNECT, _SERVICE_QUERY_STATUS = 0x0001, 0x0004
_SERVICE_RUNNING = 4
_UOI_NAME = 2
ANTI_CHEAT = {"vgc": "Riot Vanguard", "vgk": "Riot Vanguard", "FACEIT": "FACEIT", "FACEITService": "FACEIT"}
_LEVELS = {0x0000: "untrusted", 0x1000: "niedrig", 0x2000: "mittel", 0x2100: "mittel+", 0x3000: "hoch",
           0x4000: "System"}  # fmt: skip


def _dlls() -> tuple[Any, Any, Any]:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetCurrentThreadId.restype = wintypes.DWORD
    k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    adv.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    adv.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    adv.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    adv.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    adv.OpenSCManagerW.restype = wintypes.HANDLE
    adv.OpenServiceW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD]
    adv.OpenServiceW.restype = wintypes.HANDLE
    adv.QueryServiceStatus.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    adv.CloseServiceHandle.argtypes = [wintypes.HANDLE]
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    return k32, adv, user32


def _token_info(process: Any, adv: Any, kind: int) -> ctypes.Array[ctypes.c_char] | None:
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        size = wintypes.DWORD()
        adv.GetTokenInformation(token, kind, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, kind, buffer, size, ctypes.byref(size)):
            return None
        return buffer
    finally:
        k32.CloseHandle(token)


def _process_facts(process: Any, adv: Any) -> tuple[str | None, bool | None]:
    """(integrity level, UIAccess) of an open process handle."""
    level: str | None = None
    buffer = _token_info(process, adv, _TOKEN_INTEGRITY)
    if buffer is not None:
        sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        count = adv.GetSidSubAuthorityCount(sid)[0]
        rid = int(adv.GetSidSubAuthority(sid, count - 1)[0])
        level = _LEVELS.get(rid, hex(rid))
    uiaccess = _token_info(process, adv, _TOKEN_UIACCESS)
    flag = bool(ctypes.cast(uiaccess, ctypes.POINTER(wintypes.DWORD))[0]) if uiaccess is not None else None
    return level, flag


def process_facts(pid: int | None = None) -> tuple[str | None, bool | None]:
    """Integrity + UIAccess of ``pid`` (``None`` = Ace itself). A process at higher integrity may refuse
    the query itself — that is then ``(None, None)``, which the message treats as "unbekannt"."""
    if sys.platform != "win32":
        return None, None
    try:
        k32, adv, _ = _dlls()
        if pid is None:
            return _process_facts(k32.GetCurrentProcess(), adv)
        handle = k32.OpenProcess(_PROCESS_QUERY_LIMITED, False, int(pid))
        if not handle:
            return None, None
        try:
            return _process_facts(handle, adv)
        finally:
            k32.CloseHandle(handle)
    except (OSError, ValueError, ctypes.ArgumentError):
        return None, None


def job_ui_limits() -> int | None:
    """``JOBOBJECT_BASIC_UI_RESTRICTIONS`` of Ace's job (0 = none or no job)."""
    if sys.platform != "win32":
        return None
    try:
        k32, _, _ = _dlls()
        flags = wintypes.DWORD()
        if not k32.QueryInformationJobObject(None, _JOB_UI_RESTRICTIONS, ctypes.byref(flags), 4, None):
            return None
        return int(flags.value)
    except (OSError, ctypes.ArgumentError):
        return None


def _desk_name(handle: Any, user32: Any) -> str | None:
    """The desktop's name, or ``None`` when the query failed (never an empty name that could "match")."""
    if not handle:
        return None
    buffer = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    if not user32.GetUserObjectInformationW(
        handle, _UOI_NAME, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)
    ):
        return None
    return buffer.value or None


def on_input_desktop() -> bool | None:
    """Is Ace's thread on the desktop that receives input? (``False`` e.g. while the lock screen or a UAC
    prompt is up.) ``None`` whenever a query failed: an access-denied open proves nothing (Codex review)."""
    if sys.platform != "win32":
        return None
    try:
        k32, _, user32 = _dlls()
        mine = _desk_name(user32.GetThreadDesktop(k32.GetCurrentThreadId()), user32)
        handle = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not handle:
            return None
        try:
            theirs = _desk_name(handle, user32)
        finally:
            user32.CloseDesktop(handle)
        if mine is None or theirs is None:
            return None
        return theirs.casefold() == mine.casefold()
    except (OSError, ctypes.ArgumentError):
        return None


class _ServiceStatus(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        "type", "state", "accepted", "exit", "service_exit", "checkpoint", "wait_hint")]  # fmt: skip


def running_services(names: dict[str, str] | None = None) -> list[str]:
    """Display names of the anti-cheat services that are RUNNING right now (read-only query)."""
    if sys.platform != "win32":
        return []
    found: list[str] = []
    try:
        _, adv, _ = _dlls()
        manager = adv.OpenSCManagerW(None, None, _SC_CONNECT)
        if not manager:
            return []
        try:
            for service, label in (names or ANTI_CHEAT).items():
                handle = adv.OpenServiceW(manager, service, _SERVICE_QUERY_STATUS)
                if not handle:
                    continue
                try:
                    status = _ServiceStatus()
                    if (
                        adv.QueryServiceStatus(handle, ctypes.byref(status))
                        and status.state == _SERVICE_RUNNING
                    ):
                        found.append(label)
                finally:
                    adv.CloseServiceHandle(handle)
        finally:
            adv.CloseServiceHandle(manager)
    except (OSError, ctypes.ArgumentError):
        return found
    return sorted(set(found))


def window_pid(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    try:
        _, _, user32 = _dlls()
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except (OSError, ctypes.ArgumentError):
        return 0


def collect(*, target_title: str, target_pid: int, foreground: int, requested: int, sent: int,
            kinds: str, error: int) -> dict[str, Any]:  # fmt: skip
    """Everything measurable about one refused ``SendInput`` — no typed content, only counts and kinds."""
    ace_level, ace_uiaccess = process_facts(None)
    target_level, target_uiaccess = process_facts(target_pid) if target_pid else (None, None)
    fg_pid = window_pid(foreground)
    fg_level = process_facts(fg_pid)[0] if fg_pid and fg_pid != target_pid else target_level
    return {
        "requested": requested,
        "sent": sent,
        "kinds": kinds,
        "last_error": error,
        "target": target_title,
        "target_pid": target_pid,
        "target_integrity": target_level,
        "target_uiaccess": target_uiaccess,
        "foreground_pid": fg_pid,
        "foreground_integrity": fg_level,
        "ace_integrity": ace_level,
        "ace_uiaccess": ace_uiaccess,
        "job_ui_limits": job_ui_limits(),
        "input_desktop": on_input_desktop(),
        "anti_cheat": running_services(),
    }


_RANK = {"niedrig": 1, "mittel": 2, "mittel+": 3, "hoch": 4, "System": 5}


def explain(evidence: dict[str, Any]) -> str:
    """German, for Noah: what was measured — a cause only where the measurement shows it."""
    lead = (
        "Windows hat die Eingabe gar nicht übernommen."
        if not evidence.get("sent")
        else f"Windows hat nur {evidence['sent']} von {evidence['requested']} Eingaben übernommen."
    )
    facts: list[str] = []
    if evidence.get("input_desktop") is False:
        facts.append("gerade ist ein anderer Bildschirm aktiv (Sperrbildschirm oder Administrator-Abfrage)")
    ace, target = evidence.get("ace_integrity"), evidence.get("target_integrity")
    if ace in _RANK and target in _RANK and _RANK[target] > _RANK[ace]:
        facts.append(f"„{evidence.get('target')}“ läuft mit mehr Rechten ({target}) als Ace ({ace})")
    elif evidence.get("target_pid") and target is None:
        facts.append(
            f"die Rechte von „{evidence.get('target')}“ konnte Ace nicht lesen (evtl. Administrator)"
        )
    if evidence.get("job_ui_limits"):
        facts.append("Ace wurde mit eingeschränkten Rechten gestartet (Job-Beschränkung)")
    for name in evidence.get("anti_cheat") or ():
        facts.append(f"{name} ist aktiv")
    if not facts:
        return f"{lead} Eine Ursache war nicht messbar — ich versuche es über die Bedienhilfe (UIA)."
    return f"{lead} Gemessen: {'; '.join(facts)}. Die Ursache ist damit noch nicht bestätigt."
