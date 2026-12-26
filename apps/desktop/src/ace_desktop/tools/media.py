"""Volume and media keys (M2, PLAN §10): ``media.volume_set/volume_step/mute/control``.

Two backends, no new dependency:

* **Core Audio** (``IAudioEndpointVolume`` of the default output device) via ``comtypes``, which is
  already installed as a pywinauto dependency. Exact: set 37 %, read the mute state. The interface is
  fetched fresh per call — Noah switches between headset and monitor speakers, and a cached
  interface would keep pointing at the old device (Ace-1 lesson).
* **Virtual keys** (``keybd_event``) as fallback if Core Audio is unavailable. Volume keys move the
  system volume in 2 % steps, so an absolute value is approximated (50× down, then N× up) and the
  mute state cannot be read — ``media.mute`` then only toggles. Media keys (play/pause, next,
  previous) always go through virtual keys; that is how every player listens for them.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, Protocol

from ace_kernel.tools import ToolRegistry

from . import ToolEnv
from .app_volume import set_app_volume

VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEY_STEP_PERCENT = 2  # one volume key press = 2 % on Windows 10
_MEDIA_KEYS = {
    "play_pause": VK_MEDIA_PLAY_PAUSE,
    "next": VK_MEDIA_NEXT_TRACK,
    "previous": VK_MEDIA_PREV_TRACK,
}
_MEDIA_TEXT = {
    "play_pause": "Wiedergabe umgeschaltet.",
    "next": "Nächster Titel.",
    "previous": "Vorheriger Titel.",
}


class MediaError(RuntimeError):
    """Message is German and goes to Noah as is."""


def press_key(vk: int, times: int = 1) -> None:
    if sys.platform != "win32":
        raise MediaError("Medientasten gibt es nur unter Windows.")
    user32 = ctypes.windll.user32
    for _ in range(times):
        user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
        user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)
        if times > 1:
            time.sleep(0.005)  # Windows drops volume key events that arrive in the same instant


class Audio(Protocol):
    def get(self) -> tuple[int, bool]: ...  # (percent, muted)
    def set_percent(self, percent: int) -> None: ...
    def set_mute(self, muted: bool) -> None: ...


class CoreAudio:
    """Default render endpoint via Core Audio. Construction fails if comtypes/Core Audio is missing."""

    _thread = threading.local()

    def __init__(self) -> None:
        import comtypes  # noqa: F401 — fail here (→ key fallback), not in the middle of a call

        self._types = _core_audio_types()

    def _endpoint(self) -> Any:
        import comtypes

        if not getattr(self._thread, "com", False):  # tools run in worker threads; COM is per thread
            try:
                comtypes.CoInitialize()
            except OSError:
                pass  # already initialised in this thread
            self._thread.com = True
        enumerator_cls, endpoint_cls, clsid = self._types
        enumerator = comtypes.CoCreateInstance(clsid, enumerator_cls, comtypes.CLSCTX_INPROC_SERVER)
        device = enumerator.GetDefaultAudioEndpoint(0, 1)  # eRender, eMultimedia
        interface = device.Activate(endpoint_cls._iid_, comtypes.CLSCTX_ALL, None)
        return interface.QueryInterface(endpoint_cls)

    def get(self) -> tuple[int, bool]:
        endpoint = self._endpoint()
        return round(endpoint.GetMasterVolumeLevelScalar() * 100), bool(endpoint.GetMute())

    def set_percent(self, percent: int) -> None:
        endpoint = self._endpoint()
        endpoint.SetMasterVolumeLevelScalar(percent / 100.0, None)
        if percent > 0 and endpoint.GetMute():
            endpoint.SetMute(0, None)

    def set_mute(self, muted: bool) -> None:
        self._endpoint().SetMute(int(muted), None)


def _core_audio_types() -> tuple[Any, Any, Any]:
    """Minimal vtable declarations (same layout as pycaw) — only the methods up to the ones we call."""
    from ctypes import HRESULT, POINTER, c_float, c_uint, c_void_p
    from ctypes.wintypes import BOOL, DWORD

    from comtypes import COMMETHOD, GUID, IUnknown

    class IAudioEndpointVolume(IUnknown):
        _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
        _methods_ = [
            COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "pNotify")),
            COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(c_uint), "pnChannelCount")),
            COMMETHOD(
                [],
                HRESULT,
                "SetMasterVolumeLevel",
                (["in"], c_float, "fLevelDB"),
                (["in"], POINTER(GUID), "ctx"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "SetMasterVolumeLevelScalar",
                (["in"], c_float, "fLevel"),
                (["in"], POINTER(GUID), "ctx"),
            ),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "pfLevelDB")),
            COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "pfLevel")),
            COMMETHOD(
                [],
                HRESULT,
                "SetChannelVolumeLevel",
                (["in"], c_uint, "nChannel"),
                (["in"], c_float, "fLevelDB"),
                (["in"], POINTER(GUID), "ctx"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "SetChannelVolumeLevelScalar",
                (["in"], c_uint, "nChannel"),
                (["in"], c_float, "fLevel"),
                (["in"], POINTER(GUID), "ctx"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetChannelVolumeLevel",
                (["in"], c_uint, "nChannel"),
                (["out"], POINTER(c_float), "pf"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetChannelVolumeLevelScalar",
                (["in"], c_uint, "nChannel"),
                (["out"], POINTER(c_float), "pf"),
            ),
            COMMETHOD([], HRESULT, "SetMute", (["in"], BOOL, "bMute"), (["in"], POINTER(GUID), "ctx")),
            COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "pbMute")),
        ]

    class IMMDevice(IUnknown):
        _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
        _methods_ = [
            COMMETHOD(
                [],
                HRESULT,
                "Activate",
                (["in"], POINTER(GUID), "iid"),
                (["in"], DWORD, "dwClsCtx"),
                (["in"], POINTER(DWORD), "pActivationParams"),
                (["out"], POINTER(POINTER(IUnknown)), "ppInterface"),
            ),
        ]

    class IMMDeviceEnumerator(IUnknown):
        _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
        _methods_ = [
            COMMETHOD(
                [],
                HRESULT,
                "EnumAudioEndpoints",
                (["in"], DWORD, "dataFlow"),
                (["in"], DWORD, "dwStateMask"),
                (["out"], POINTER(c_void_p), "ppDevices"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetDefaultAudioEndpoint",
                (["in"], DWORD, "dataFlow"),
                (["in"], DWORD, "role"),
                (["out"], POINTER(POINTER(IMMDevice)), "ppEndpoint"),
            ),
        ]

    return IMMDeviceEnumerator, IAudioEndpointVolume, GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")


def default_audio() -> Audio | None:
    if sys.platform != "win32":
        return None
    try:
        audio = CoreAudio()
        audio.get()
        return audio
    except Exception:  # noqa: BLE001 — no Core Audio (no device, no comtypes): use the key fallback
        return None


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise MediaError(f"{name} muss zwischen {low} und {high} liegen, nicht {value}.")


def register(
    registry: ToolRegistry,
    env: ToolEnv,
    *,
    audio: Audio | None | Literal["auto"] = "auto",
    press: Callable[[int, int], None] = press_key,
    app_sessions: Callable[[str, int], int] | None = None,
) -> None:
    """``audio=None`` forces the key fallback; tests inject a fake backend, a fake ``press`` and a fake
    per-app volume (``app_sessions``)."""
    backend_box: dict[str, Audio | None] = {}

    def backend() -> Audio | None:
        if "b" not in backend_box:  # probe lazily: Core Audio init costs time and needs a device
            backend_box["b"] = default_audio() if audio == "auto" else audio
        return backend_box["b"]

    @registry.tool(domain="media", operation="volume_set", mutating=True, name="media.volume_set")
    def volume_set(percent: int) -> str:
        """Setzt die Systemlautstärke auf einen Wert von 0 bis 100 Prozent."""
        _check_range("Lautstärke", percent, 0, 100)
        core = backend()
        if core is not None:
            core.set_percent(percent)
            return f"Lautstärke auf {percent} Prozent."
        press(VK_VOLUME_DOWN, 100 // KEY_STEP_PERCENT)
        steps = round(percent / KEY_STEP_PERCENT)
        if steps:
            press(VK_VOLUME_UP, steps)
        return f"Lautstärke auf etwa {steps * KEY_STEP_PERCENT} Prozent."

    @registry.tool(domain="media", operation="volume_step", mutating=True, name="media.volume_step")
    def volume_step(direction: Literal["up", "down"], step: int = 10) -> str:
        """Macht lauter oder leiser um ``step`` Prozentpunkte."""
        _check_range("Schrittweite", step, 1, 100)
        core = backend()
        word = "lauter" if direction == "up" else "leiser"
        if core is not None:
            current, _muted = core.get()
            target = max(0, min(100, current + (step if direction == "up" else -step)))
            core.set_percent(target)
            return f"{word.capitalize()}: {target} Prozent."
        press(VK_VOLUME_UP if direction == "up" else VK_VOLUME_DOWN, max(1, round(step / KEY_STEP_PERCENT)))
        return f"{word.capitalize()} (um etwa {step} Prozent)."

    @registry.tool(domain="media", operation="mute", mutating=True, name="media.mute")
    def mute(muted: bool) -> str:
        """Schaltet den Ton stumm (``muted=true``) oder wieder an."""
        core = backend()
        if core is not None:
            core.set_mute(muted)
            return "Ton ist stumm." if muted else "Ton ist wieder an."
        press(VK_VOLUME_MUTE, 1)
        return "Stummschaltung umgeschaltet (Zustand kann ich ohne Core Audio nicht lesen)."

    @registry.tool(domain="media", operation="control", mutating=True, name="media.control")
    def control(action: Literal["play_pause", "next", "previous"]) -> str:
        """Steuert die laufende Wiedergabe (Spotify, YouTube, jeder Player): Pause/Weiter, vor, zurück."""
        press(_MEDIA_KEYS[action], 1)
        return _MEDIA_TEXT[action]

    @registry.tool(domain="media", operation="app_volume", mutating=True, name="media.app_volume")
    def app_volume(app: str, percent: int) -> str:
        """Setzt die Lautstärke EINER App (z. B. Spotify, Discord, Chrome) von 0 bis 100 Prozent — wie im
        Lautstärkemixer; die Systemlautstärke bleibt."""
        _check_range("Lautstärke", percent, 0, 100)
        env.killswitch.ensure_allowed()
        if not (app_sessions or set_app_volume)(app, percent):
            raise MediaError(f"{app} spielt gerade nichts ab — Windows kennt dafür noch keine Lautstärke.")
        return f"{app} auf {percent} Prozent."
