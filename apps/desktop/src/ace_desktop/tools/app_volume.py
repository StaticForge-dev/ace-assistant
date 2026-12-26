"""Volume of ONE app.

Windows keeps an audio session per playing process — the same thing the volume mixer shows. Setting that
session's ``ISimpleAudioVolume`` changes only this app, no clicking in the app needed. Minimal vtable
declarations in the style of ``media._core_audio_types`` (layouts as in the Windows SDK / pycaw).
"""

from __future__ import annotations

import re
import sys
import threading
from typing import Any

from .windows import _process_name

_thread = threading.local()


def _types() -> dict[str, Any]:
    from ctypes import HRESULT, POINTER, c_float, c_int, c_void_p
    from ctypes.wintypes import BOOL, DWORD, LPWSTR

    from comtypes import COMMETHOD, GUID, IUnknown

    class ISimpleAudioVolume(IUnknown):
        _iid_ = GUID("{87CE5498-68D6-44E5-9215-6DA47EF883D8}")
        _methods_ = [
            COMMETHOD(
                [], HRESULT, "SetMasterVolume", (["in"], c_float, "fLevel"), (["in"], POINTER(GUID), "ctx")
            ),
            COMMETHOD([], HRESULT, "GetMasterVolume", (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD([], HRESULT, "SetMute", (["in"], BOOL, "bMute"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "pbMute")),
        ]

    class IAudioSessionControl(IUnknown):
        _iid_ = GUID("{F4B1A599-7266-4319-A8CA-E70ACB11E8CD}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(c_int), "pRetVal")),
            COMMETHOD([], HRESULT, "GetDisplayName", (["out"], POINTER(LPWSTR), "pRetVal")),
            COMMETHOD(
                [], HRESULT, "SetDisplayName", (["in"], LPWSTR, "Value"), (["in"], POINTER(GUID), "ctx")
            ),
            COMMETHOD([], HRESULT, "GetIconPath", (["out"], POINTER(LPWSTR), "pRetVal")),
            COMMETHOD([], HRESULT, "SetIconPath", (["in"], LPWSTR, "Value"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "GetGroupingParam", (["out"], POINTER(GUID), "pRetVal")),
            COMMETHOD(
                [],
                HRESULT,
                "SetGroupingParam",
                (["in"], POINTER(GUID), "Override"),
                (["in"], POINTER(GUID), "ctx"),
            ),
            COMMETHOD(
                [], HRESULT, "RegisterAudioSessionNotification", (["in"], c_void_p, "NewNotifications")
            ),
            COMMETHOD(
                [], HRESULT, "UnregisterAudioSessionNotification", (["in"], c_void_p, "NewNotifications")
            ),
        ]

    class IAudioSessionControl2(IAudioSessionControl):
        _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetSessionIdentifier", (["out"], POINTER(LPWSTR), "pRetVal")),
            COMMETHOD([], HRESULT, "GetSessionInstanceIdentifier", (["out"], POINTER(LPWSTR), "pRetVal")),
            COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(DWORD), "pRetVal")),
            COMMETHOD([], HRESULT, "IsSystemSoundsSession"),
            COMMETHOD([], HRESULT, "SetDuckingPreference", (["in"], BOOL, "optOut")),
        ]

    class IAudioSessionEnumerator(IUnknown):
        _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_int), "SessionCount")),
            COMMETHOD(
                [],
                HRESULT,
                "GetSession",
                (["in"], c_int, "SessionCount"),
                (["out"], POINTER(POINTER(IAudioSessionControl)), "Session"),
            ),
        ]

    class IAudioSessionManager2(IUnknown):
        _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
        _methods_ = [
            # IAudioSessionManager
            COMMETHOD(
                [],
                HRESULT,
                "GetAudioSessionControl",
                (["in"], POINTER(GUID), "g"),
                (["in"], DWORD, "f"),
                (["out"], POINTER(POINTER(IAudioSessionControl)), "s"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetSimpleAudioVolume",
                (["in"], POINTER(GUID), "g"),
                (["in"], DWORD, "f"),
                (["out"], POINTER(POINTER(ISimpleAudioVolume)), "v"),
            ),
            # IAudioSessionManager2
            COMMETHOD(
                [],
                HRESULT,
                "GetSessionEnumerator",
                (["out"], POINTER(POINTER(IAudioSessionEnumerator)), "SessionEnum"),
            ),
        ]

    return {
        "manager": IAudioSessionManager2,
        "control2": IAudioSessionControl2,
        "volume": ISimpleAudioVolume,
    }


def _sessions() -> list[tuple[str, Any]]:
    """(process name, ISimpleAudioVolume) for every audio session on the default output device."""
    import comtypes

    from .media import _core_audio_types

    if not getattr(_thread, "com", False):  # tools run in worker threads; COM is per thread
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        _thread.com = True
    types = _types()
    enumerator_cls, _endpoint, clsid = _core_audio_types()
    enumerator = comtypes.CoCreateInstance(clsid, enumerator_cls, comtypes.CLSCTX_INPROC_SERVER)
    device = enumerator.GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia
    manager = device.Activate(types["manager"]._iid_, comtypes.CLSCTX_ALL, None).QueryInterface(
        types["manager"]
    )
    sessions = manager.GetSessionEnumerator()
    found: list[tuple[str, Any]] = []
    names: dict[int, str] = {}
    for index in range(sessions.GetCount()):
        control = sessions.GetSession(index).QueryInterface(types["control2"])
        pid = int(control.GetProcessId() or 0)
        if not pid:
            continue  # system sounds
        found.append((_process_name(pid, names), control.QueryInterface(types["volume"])))
    return found


def _stem(process: str) -> str:
    """ "obs64.exe" and "OBS" are one program (only a bitness suffix off); "Obsidian.exe" is not."""
    stem = process.casefold().removesuffix(".exe").replace(" ", "")
    return re.sub(r"(?:x64|x86|64|32)$", "", stem) or stem


def set_app_volume(app: str, percent: int, sessions: Any = None) -> int:
    """Volume of every session of that app (Spotify plays through one of its processes). Returns how many
    sessions were set; 0 = the app plays nothing right now (Windows only knows sessions of playing apps)."""
    if sys.platform != "win32" and sessions is None:
        raise OSError("App-Lautstärke gibt es nur unter Windows.")
    wanted = _stem(app)
    found = [(_stem(name), volume) for name, volume in (sessions or _sessions)()] if wanted else []
    hits = [volume for stem, volume in found if stem == wanted]
    if not hits and found:
        playing = ", ".join(sorted({stem for stem, _ in found}))
        raise ValueError(f"„{app}“ spielt gerade nichts. Ton kommt gerade von: {playing}.")
    for volume in hits:
        volume.SetMasterVolume(percent / 100.0, None)
        if percent > 0 and volume.GetMute():
            volume.SetMute(0, None)
    return len(hits)
