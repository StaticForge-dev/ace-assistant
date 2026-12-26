"""Open apps and sites (M2, PLAN §10): ``apps.open`` / ``apps.list``.

The app index merges four sources, most explicit first:

1. ``config/apps.yaml`` → ``apps`` (``path`` / ``appsfolder`` display name / ``aliases``) — Noah's words win.
2. ``config/apps.yaml`` → ``sites`` — open in the default browser.
3. ``Get-StartApps`` — every installed app incl. Store apps, launched as ``shell:AppsFolder\\<AppID>``.
4. Start-menu shortcuts (``*.lnk``) — fallback for anything StartApps does not list.

``Get-StartApps`` costs ~1.5 s, so the index is never built per call: it is loaded from a disk cache at
start-up and refreshed in a background thread. Config apps and sites resolve without the index at
all, so "Öffne YouTube" is fast even on the very first call.

Launching is fire-and-forget (``ShellExecuteExW``): the tool returns as soon as the start is
dispatched (M2 acceptance: < 300 ms per start) and never waits for the window. Waiting for the window
is a separate measurement (``measure_launch``), not part of the tool.

Names are matched exactly after normalisation (case, spaces, dashes, ".exe" ignored). An unknown name
is an error that lists close matches — Ace never guesses which program Noah meant.
"""

from __future__ import annotations

import ctypes
import difflib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from ace_kernel.tools import ToolRegistry
from loguru import logger

from ..reflex.targets import restricted
from . import ToolEnv
from . import windows as win

_WIN = sys.platform == "win32"
INDEX_WAIT_S = 5.0  # how long a lookup may wait for the very first index build (no disk cache yet)
CACHE_VERSION = 2  # 2: Desktop shortcuts (.lnk, game .url) too

StartApp = tuple[str, str]  # (display name, AppID)


def shortcut_launch(path: str) -> str | None:
    """What Windows really starts for this ``.lnk``: target path plus arguments, asked from the Windows Shell
    itself (a harmless shortcut name may point at a password store). ``None`` = cannot be established — then
    the shortcut is not started (Codex re-review 2026-09-25)."""
    if not _WIN:
        return None
    try:
        import pythoncom  # noqa: PLC0415 — Windows only, loaded on demand
        import win32com.client  # noqa: PLC0415
    except ImportError:
        return None
    initialised = False
    try:
        try:
            pythoncom.CoInitialize()
            initialised = True
        except pythoncom.com_error:
            pass  # this thread already runs COM in another mode — use it as it is
        link = win32com.client.Dispatch("WScript.Shell").CreateShortcut(str(path))
        target, arguments = str(link.TargetPath or "").strip(), str(link.Arguments or "").strip()
        del link
    except Exception:  # noqa: BLE001 — broken or unreadable shortcut: unknown target
        return None
    finally:
        if initialised:
            pythoncom.CoUninitialize()
    if not target:
        return None  # no target of its own (shell namespace, advertised): cannot be judged
    if Path(target).suffix.lower() not in _RUNNABLE:
        # a document or script: Windows opens it with the program its type belongs to — judge that too
        program = _program_for(target)
        if program is None:
            return None
        return f"{program} {target} {arguments}".strip()
    return f"{target} {arguments}".strip()


#: Only real executables start themselves; everything else (scripts, .msc, .cpl …) runs through a launcher.
_RUNNABLE = frozenset({".exe", ".com"})


def _program_for(document: str) -> str | None:
    """The program Windows starts for a document (``FindExecutableW``); ``None`` when there is none."""
    buffer = ctypes.create_unicode_buffer(1024)
    code = ctypes.windll.shell32.FindExecutableW(document, None, buffer)
    return buffer.value if code > 32 and buffer.value else None


class AppNotFound(LookupError):
    """Unknown target. The message is German and lists close matches."""


@dataclass(frozen=True)
class Target:
    kind: str  # path | appsfolder | shortcut | site | folder | local_web
    value: str  # executable/path, AppID, .lnk path, URL or folder
    display: str
    source: str  # config | sites | folders | startapps | shortcut | url | local | start
    #: ``local_web`` only: what starts the local server when it is not running yet (e.g. ClipCutter's run.bat,
    #: which opens the browser itself once the server is up)
    start: str = ""


def _local_alive(url: str) -> bool:
    """Does Noah's local web app (``127.0.0.1``) answer? One short GET — never another host."""
    import urllib.error  # noqa: PLC0415 — only for local apps
    import urllib.request  # noqa: PLC0415

    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost"):
        return False

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002 — never follow (Codex)
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(url, timeout=1.0) as answer:
            return 200 <= int(answer.status) < 500
    except urllib.error.HTTPError as exc:  # a 3xx/4xx answer still means the server is up
        return int(exc.code) < 500
    except (OSError, ValueError):
        return False


_FOLDER_PATH = re.compile(r"^(?:[a-zA-Z]:[\\/]|~[\\/])")


def _remote_drive(path: str) -> bool:
    """Is "Z:\\…" a mapped network drive? Asked from Windows without touching the share."""
    if not _WIN:
        return False
    DRIVE_REMOTE = 4  # noqa: N806 — Win32 constant
    return int(ctypes.windll.kernel32.GetDriveTypeW(path[:3])) == DRIVE_REMOTE


def _leads_to_network(raw: str) -> bool:
    """Does the path sit on a network drive, or pass a link/junction pointing to a share? Every part of the
    path is checked with lstat/readlink (never followed) BEFORE realpath walks it (Codex 27.11. round 2: a
    link to "\\\\server\\share" would hand Noah's Windows login to that server). Unreadable = network."""
    if _remote_drive(raw):
        return True
    current = Path(raw[:3])
    for part in Path(raw).parts[1:]:
        current = current / part
        try:
            linked = os.path.islink(current) or os.path.isjunction(current)
        except OSError:
            return True
        if not linked:
            continue
        try:
            target = os.readlink(current)
        except OSError:
            return True
        target = target.removeprefix("\\\\?\\")
        if (
            target.upper().startswith("UNC\\")
            or target.startswith("\\\\")
            or not re.match(r"^[a-zA-Z]:\\", target)
        ):
            return True
        if _remote_drive(target):
            return True
    return False


#: Folders Ace never shows by himself even though looking is harmless: key and credential stores.
_SECRET_FOLDER = re.compile(
    r"[\\/]\.(?:ssh|gnupg|aws|azure|kube)(?:[\\/]|$)|[\\/]microsoft[\\/](?:credentials|protect|crypto)", re.I
)


@dataclass(frozen=True)
class Launch:
    target: Target
    dispatch_ms: float
    pid: int | None


def normalize(name: str) -> str:
    """ "Task-Manager", "task manager" and "taskmgr.exe"-style spellings compare equal."""
    text = str(name).casefold().strip()
    text = text.removesuffix(".exe").removesuffix(".lnk")
    return re.sub(r"[\W_]+", "", text)


# --- launching ----------------------------------------------------------------------------------

if _WIN:

    class _ShellExecuteInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfo)]
    _shell32.ShellExecuteExW.restype = wintypes.BOOL
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.GetProcessId.argtypes = [wintypes.HANDLE]
    _k32.GetProcessId.restype = wintypes.DWORD
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ole32 = ctypes.WinDLL("ole32")
    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_FLAG_NO_UI = 0x00000400
SW_SHOWNORMAL = 1
_com = threading.local()


def shell_execute(file: str, params: str | None = None) -> int | None:
    """Start ``file`` like a double click (apps, .lnk, URLs, ``shell:AppsFolder\\…``) and return at once.

    Returns the new process id when Windows reports one (it does not for URLs handed to a running
    browser or for Store apps). No console window, no error dialog — failures raise ``OSError``.
    """
    if not _WIN:
        raise OSError("Programme starten gibt es nur unter Windows.")
    if not getattr(_com, "ready", False):  # ShellExecuteEx wants COM (STA) on the calling thread
        _ole32.CoInitializeEx(None, 0x2 | 0x4)  # APARTMENTTHREADED | DISABLE_OLE1DDE; errors are fine
        _com.ready = True
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_FLAG_NO_UI
    info.lpVerb = "open"
    info.lpFile = file
    info.lpParameters = params
    info.nShow = SW_SHOWNORMAL
    if not _shell32.ShellExecuteExW(ctypes.byref(info)):
        code = ctypes.get_last_error()
        raise OSError(code, ctypes.FormatError(code).strip(), file)
    if not info.hProcess:
        return None
    try:
        pid = _k32.GetProcessId(info.hProcess)
        return int(pid) or None
    finally:
        _k32.CloseHandle(info.hProcess)


Launcher = Callable[[str, str | None], int | None]


# --- index sources ------------------------------------------------------------------------------


def query_start_apps(timeout_s: float = 20.0) -> list[StartApp]:
    """``Get-StartApps`` as (name, AppID) pairs. Slow (~1.5 s) — only ever called in the background."""
    if not _WIN:
        return []
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout_s,
        creationflags=subprocess.CREATE_NO_WINDOW,
        check=False,
    )
    raw = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0 or not raw:
        return []
    data = json.loads(raw)
    rows = data if isinstance(data, list) else [data]
    return [(str(r["Name"]), str(r["AppID"])) for r in rows if r.get("Name") and r.get("AppID")]


def default_shortcut_roots() -> list[Path]:
    roots = []
    for var in ("APPDATA", "PROGRAMDATA"):
        base = os.environ.get(var)
        if base:
            roots.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return roots


def default_desktop_roots() -> list[Path]:
    """Noah's desktops (OneDrive, local, public): games often live there only (Rocket League, Fortnite)."""
    home = Path.home()
    roots = [home / "OneDrive" / "Desktop", home / "Desktop"]
    public = os.environ.get("PUBLIC")
    if public:
        roots.append(Path(public) / "Desktop")
    return roots


#: Game links Ace starts from a desktop ``.url``: only the launchers' own "start this game" forms.
_GAME_URL = re.compile(
    # Steam store app IDs are small (< 10^8); a non-Steam shortcut ID (64-bit) can start any program (Codex)
    r"^(?:steam://rungameid/[1-9]\d{0,7}|com\.epicgames\.launcher://apps/[\w%.:-]+\?action=launch(?:&silent=true)?)$",
    re.I,
)


def _desktop_url(path: Path) -> str | None:
    """The URL of a desktop ``.url`` file if Ace may start it: a launcher's game start or a plain web page."""
    try:
        text = path.read_text("utf-8", errors="replace")[:4000]
    except OSError:
        return None
    match = re.search(r"^URL=(.+)$", text, re.M)
    url = match.group(1).strip() if match else ""
    if _GAME_URL.match(url):
        return url
    if re.match(r"^https://", url, re.I) and raw_url_risk({"target": url}) is None:
        return url
    return None  # any other scheme (file:, ms-…:, search-ms: …) is never started from a shortcut


def scan_desktop(roots: Iterable[Path]) -> list[tuple[str, str]]:
    """Shortcuts lying directly on a desktop (no subfolders): ``.lnk`` as usual, ``.url`` as ``url:<link>``.
    "Browser Opera GX" is also known as "Opera GX"."""
    found: list[tuple[str, str]] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            suffix = entry.suffix.lower()
            if suffix == ".lnk":
                value = str(entry)
            elif suffix == ".url" and (url := _desktop_url(entry)):
                value = "url:" + url
            else:
                continue
            found.append((entry.stem, value))
            short = re.sub(r"^(?:browser|app)\s+", "", entry.stem, flags=re.I)
            if short != entry.stem:
                found.append((short, value))
    return found


def scan_shortcuts(roots: Iterable[Path]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for root in roots:
        if root.is_dir():
            found.extend((lnk.stem, str(lnk)) for lnk in root.rglob("*.lnk"))
    return found


# --- the index ----------------------------------------------------------------------------------


class AppIndex:
    """Name → ``Target``. Config entries are static; StartApps/shortcuts are cached and refreshed."""

    def __init__(
        self,
        apps_config: dict[str, Any],
        *,
        cache_path: Path | None = None,
        home: Path | None = None,
        start_apps: Callable[[], list[StartApp]] = query_start_apps,
        shortcut_roots: Callable[[], Iterable[Path]] = default_shortcut_roots,
        desktop_roots: Callable[[], Iterable[Path]] = default_desktop_roots,
        launcher: Launcher = shell_execute,
        probe: Callable[[str], bool] = _local_alive,
        finder: Callable[[str], tuple[list[str], bool]] | None = None,
    ) -> None:
        self._home = home or Path.home()
        self._probe = probe
        self._finder = finder
        self._cache_path = cache_path
        self._start_apps = start_apps
        self._shortcut_roots = shortcut_roots
        self._desktop_roots = desktop_roots
        self._launcher = launcher
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._refreshing: threading.Thread | None = None
        self._static: dict[str, Target] = {}
        self._appsfolder_names: dict[str, str] = {}  # normalized key → StartApps display name
        self._dynamic: dict[str, Target] = {}
        self._load_config(apps_config)
        if self.load_cache():
            self._ready.set()

    # config ---------------------------------------------------------------------------------

    def _expand(self, raw: str) -> str:
        return str(self._home) + raw[1:] if raw.startswith("~") else raw

    def _load_config(self, config: dict[str, Any]) -> None:
        for key, spec in (config.get("apps") or {}).items():
            spec = spec if isinstance(spec, dict) else {"path": spec}
            names = [str(key), *(str(a) for a in spec.get("aliases") or ())]
            if spec.get("appsfolder"):
                for name in names:
                    self._appsfolder_names[normalize(name)] = str(spec["appsfolder"])
                continue
            display = str(spec.get("name") or key)
            if spec.get("url") and spec.get("start"):
                target = Target(
                    "local_web", str(spec["url"]), display, "config", self._expand(str(spec["start"]))
                )
            elif spec.get("path"):
                target = Target("path", self._expand(str(spec["path"])), display, "config")
            else:
                continue
            for name in names:
                self._static.setdefault(normalize(name), target)
        for key, url in (config.get("sites") or {}).items():
            self._static.setdefault(normalize(str(key)), Target("site", str(url), str(key), "sites"))
        for key, spec in (config.get("folders") or {}).items():
            spec = spec if isinstance(spec, dict) else {"path": spec}
            if not spec.get("path"):
                continue
            target = Target("folder", self._expand(str(spec["path"])), str(key), "folders")
            for name in (str(key), *(str(a) for a in spec.get("aliases") or ())):
                self._static.setdefault(normalize(name), target)

    def _folder(self, text: str) -> Target:
        """A full folder path → Explorer target. Only existing folders; files are never opened this way (a
        file could be a program or script)."""
        raw = self._expand(text.strip().strip('"').replace("/", "\\"))
        refused = AppNotFound(f"Den Ordner „{text}“ öffne ich aus Sicherheitsgründen nicht selbst.")
        if (
            not re.match(r"^[a-zA-Z]:\\", raw)
            or "\\\\" in raw[2:]
            or _SECRET_FOLDER.search(raw)
            or restricted(raw)
            or _leads_to_network(raw)
        ):
            raise refused
        try:
            path = Path(os.path.realpath(raw, strict=True))
            is_dir = path.is_dir()
            exists = True
        except (OSError, ValueError):
            path, is_dir, exists = Path(raw), False, False
        real = str(path)
        if exists and (
            not re.match(r"^[a-zA-Z]:\\", real) or _SECRET_FOLDER.search(real + "\\") or restricted(real)
        ):
            raise refused
        if not exists:
            raise AppNotFound(f"Den Ordner „{text}“ gibt es nicht.")
        if not is_dir:
            raise AppNotFound(f"„{text}“ ist eine Datei, kein Ordner — Dateien öffne ich so nicht.")
        return Target("folder", str(path), path.name or str(path), "path")

    # dynamic part ------------------------------------------------------------------------------

    @staticmethod
    def _build_dynamic(start_apps: list[StartApp], shortcuts: list[tuple[str, str]]) -> dict[str, Target]:
        dynamic: dict[str, Target] = {}
        for name, app_id in start_apps:
            dynamic.setdefault(normalize(name), Target("appsfolder", app_id, name, "startapps"))
        for name, path in shortcuts:
            if path.startswith("url:"):  # a desktop game/web link (checked when it was read)
                dynamic.setdefault(normalize(name), Target("site", path[4:], name, "desktop_url"))
                continue
            dynamic.setdefault(normalize(name), Target("shortcut", path, name, "shortcut"))
        dynamic.pop("", None)
        return dynamic

    def load_cache(self) -> bool:
        if self._cache_path is None or not self._cache_path.exists():
            return False
        try:
            data = json.loads(self._cache_path.read_text("utf-8"))
            if data.get("version") != CACHE_VERSION:
                return False
            dynamic = self._build_dynamic(
                [tuple(x) for x in data["start_apps"]], [tuple(x) for x in data["shortcuts"]]
            )
        except (OSError, ValueError, KeyError, TypeError):
            return False  # a broken cache is just a cold start
        with self._lock:
            self._dynamic = dynamic
        return True

    def refresh(self) -> None:
        """Rebuild StartApps + shortcuts (slow) and swap them in atomically; persist for the next start."""
        try:
            start_apps = self._start_apps()
        except (OSError, ValueError, subprocess.SubprocessError):
            start_apps = []
        shortcuts = scan_shortcuts(self._shortcut_roots()) + scan_desktop(self._desktop_roots())
        dynamic = self._build_dynamic(start_apps, shortcuts)
        with self._lock:
            self._dynamic = dynamic
        if self._cache_path is not None:
            try:
                self._cache_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._cache_path.with_suffix(".tmp")
                payload = {"version": CACHE_VERSION, "start_apps": start_apps, "shortcuts": shortcuts}
                tmp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
                os.replace(tmp, self._cache_path)
            except OSError:
                pass  # cache is an optimisation; the in-memory index is live either way
        self._ready.set()  # only now: whoever waited for "ready" also finds the cache on disk

    def refresh_async(self) -> threading.Thread:
        with self._lock:
            if self._refreshing is not None and self._refreshing.is_alive():
                return self._refreshing
            thread = threading.Thread(target=self.refresh, name="ace-app-index", daemon=True)
            self._refreshing = thread
        thread.start()
        return thread

    def _dynamic_lookup(self, key: str, wait_s: float) -> Target | None:
        if not self._ready.is_set():
            self.refresh_async()
            self._ready.wait(wait_s)
        with self._lock:
            return self._dynamic.get(key)

    # lookup -----------------------------------------------------------------------------------

    def names(self, *, wait_s: float = INDEX_WAIT_S) -> list[str]:
        if not self._ready.is_set():  # first call without disk cache: wait for StartApps like resolve()
            self.refresh_async()
            self._ready.wait(wait_s)
        with self._lock:
            dynamic = [t.display for t in self._dynamic.values()]
        static = sorted({t.display for t in self._static.values()} | set(self._appsfolder_names))
        return static + sorted(set(dynamic) - set(static), key=str.casefold)

    def _suggestions(self, name: str) -> list[str]:
        key = normalize(name)
        with self._lock:
            pool = {k: t.display for k, t in {**self._dynamic, **self._static}.items()}
        pool.update({k: v for k, v in self._appsfolder_names.items()})
        close = difflib.get_close_matches(key, list(pool), n=5, cutoff=0.6)
        contains = [k for k in pool if key and len(key) >= 3 and key in k and k not in close]
        return list(dict.fromkeys(pool[k] for k in [*close, *sorted(contains, key=len)[:5]]))[:6]

    def resolve(self, name: str, *, wait_s: float = INDEX_WAIT_S) -> Target:
        text = str(name).strip()
        if re.match(r"^https?://\S+$", text, re.I):
            return Target("site", text, text, "url")
        if _FOLDER_PATH.match(text.strip('"')):
            return self._folder(text)
        key = normalize(text)
        if not key:
            raise AppNotFound("Kein Programm und keine Seite angegeben.")
        if key in self._static:
            return self._static[key]
        if key in self._appsfolder_names:
            display = self._appsfolder_names[key]
            found = self._dynamic_lookup(normalize(display), wait_s)
            if found is None or found.kind not in ("appsfolder", "shortcut"):
                raise AppNotFound(f"„{display}“ ist nicht installiert (kein Eintrag im Startmenü gefunden).")
            return Target(found.kind, found.value, display, "config")
        found = self._dynamic_lookup(key, wait_s)
        if found is not None:
            return found
        places, complete = self._finder(text) if self._finder is not None else ([], True)
        if len(places) == 1 and complete:  # only when the search saw everything: unique for sure (Codex)
            return self._place(places[0])
        if len(places) > 1:
            shown = "; ".join(places[:3])
            raise AppNotFound(
                f"„{text}“ gibt es mehrmals: {shown}. Welchen meinst du? Sag mir den ganzen Pfad."
            )
        if not complete:
            found = f" Gefunden bisher: {places[0]}." if places else ""
            raise AppNotFound(
                f"„{text}“ steht in keiner meiner Listen, und die Suche in deinen Ordnern wurde nicht fertig "
                f"(zu viele Dateien).{found} Sag mir den ganzen Pfad oder genauer, wo es liegt."
            )
        hints = self._suggestions(text)
        hint = f" Meintest du: {', '.join(hints)}?" if hints else ""
        raise AppNotFound(
            f"„{text}“ finde ich weder im Startmenü noch auf dem Desktop, nicht in meinen Seiten und auch "
            f"nicht in deinen Ordnern — ist es installiert?{hint}"
        )

    def _place(self, path: str) -> Target:
        """A folder or document the search found: folders through the folder checks, documents only with
        an allowlisted extension (never programs or scripts)."""
        if Path(path).is_dir():
            return self._folder(path)
        from .find import OPENABLE  # noqa: PLC0415

        if Path(path).suffix.lower() not in OPENABLE:
            raise AppNotFound(
                f"„{Path(path).name}“ ist keine Datei, die ich selbst öffne (nur Dokumente und Medien)."
            )
        folder = self._folder(str(Path(path).parent))  # same network/secret checks for its folder
        return Target("file", str(Path(folder.value) / Path(path).name), Path(path).name, "found")

    # launch -----------------------------------------------------------------------------------

    def _dispatch(self, target: Target) -> int | None:
        if target.kind == "appsfolder":
            uri = f"shell:AppsFolder\\{target.value}"
            try:
                return self._launcher(uri, None)
            except OSError:
                return self._launcher("explorer.exe", uri)
        if target.kind == "folder":
            return self._launcher("explorer.exe", f'"{target.value}"')
        return self._launcher(target.value, None)

    @staticmethod
    def _vet(target: Target) -> None:
        """What a shortcut really starts, and nothing restricted (shell, script, macro document) from the
        Start menu — also for a shortcut found under a name from apps.yaml (Codex 31.54)."""
        launched = shortcut_launch(target.value) if target.kind == "shortcut" else ""
        if target.kind == "shortcut" and launched is None:
            raise AppNotFound(
                f"Ich kann nicht prüfen, was die Verknüpfung „{target.display}“ startet — aus "
                "Sicherheitsgründen öffne ich sie nicht. Bitte in apps.yaml eintragen."
            )
        found = target.source in ("startapps", "shortcut") or target.kind == "shortcut"
        if found and restricted(target.display, target.value, launched or ""):
            raise AppNotFound(
                f"„{target.display}“ öffne ich aus Sicherheitsgründen nicht selbst — bitte selbst "
                "starten oder in apps.yaml eintragen."
            )

    def open(self, name: str, before_dispatch: Callable[[], None] | None = None) -> Launch:
        """``before_dispatch`` (the kill switch) runs after the lookup — which can wait for the index —
        and directly before each start is handed to Windows."""
        check = before_dispatch or (lambda: None)
        target = self.resolve(name)
        if target.kind == "folder" and target.source == "folders":
            checked = self._folder(target.value)
            target = Target(
                "folder", checked.value, checked.display, "folders"
            )  # spoken: „Ace2.0“, not the key
        if target.kind == "local_web":
            if self._probe(target.value):
                target = Target("site", target.value, target.display, "local")
            else:
                if not Path(target.start).exists():
                    raise AppNotFound(f"„{target.display}“ ließ sich nicht starten: {target.start} fehlt.")
                target = Target("path", target.start, target.display, "start")
        self._vet(target)
        started = time.perf_counter()
        try:
            check()
            pid = self._dispatch(target)
        except OSError as exc:
            # "discord.exe" in apps.yaml is not on PATH — the Start menu knows where it lives.
            fallback = (
                self._dynamic_lookup(normalize(target.display), INDEX_WAIT_S)
                if target.kind == "path"
                else None
            )
            if fallback is None:
                raise AppNotFound(
                    f"„{target.display}“ ließ sich nicht starten: {exc.strerror or exc}"
                ) from None
            target = Target(fallback.kind, fallback.value, target.display, fallback.source)
            self._vet(target)  # the Start-menu hit gets the same checks as a first choice (Codex 31.54)
            check()
            pid = self._dispatch(target)
        return Launch(target, (time.perf_counter() - started) * 1000, pid)


# --- measurement --------------------------------------------------------------------------------


def measure_launch(
    index: AppIndex,
    name: str,
    *,
    title_hint: str | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Dispatch one start and measure until a matching top-level window is visible (M2 acceptance).

    A window matches if it is new or changed its title since the dispatch and either belongs to the
    started process or its title contains ``title_hint`` (for sites that open as a tab in an already
    running browser — then the existing window's title changes instead of a new window appearing).
    """
    before = {w.hwnd: w.title for w in win.enum_windows()}
    started = time.perf_counter()
    launch = index.open(name)
    hint = (title_hint or launch.target.display).casefold()

    def matches(window: win.Window) -> bool:
        if before.get(window.hwnd) == window.title:
            return False
        return (launch.pid is not None and window.pid == launch.pid) or hint in window.title.casefold()

    found = win.wait_for_window(matches, timeout_s)
    return {
        "target": launch.target.display,
        "kind": launch.target.kind,
        "dispatch_ms": round(launch.dispatch_ms, 1),
        "visible_ms": round((time.perf_counter() - started) * 1000, 1) if found else None,
        "hwnd": found.hwnd if found else None,
        "new_window": bool(found and found.hwnd not in before),
        "pid": launch.pid,
    }


# --- tools --------------------------------------------------------------------------------------

_RAW_URL = re.compile(r"^\s*https?://", re.I)
#: words in a link's path/query that make it an ACTION (money, deleting, account, mail) — then opening asks
_ACTION_WORDS = (
    "delete", "remove", "destroy", "trash", "loesch", "lösch", "logout", "logoff", "signout", "abmeld",
    "pay", "checkout", "purchase", "buy", "kauf", "bestell", "order", "refund", "erstatt", "transfer",
    "withdraw", "auszahl", "ueberweis", "überweis", "subscri", "cancel", "kuendig", "kündig",
    "confirm", "bestaetig", "bestätig", "approve", "authoriz", "oauth", "consent", "token",
    "password", "passwort", "security", "sicherheit", "2fa", "mfa", "send", "compose", "unsubscribe",
)  # fmt: skip


#: Query parameters that carry login data.
_LOGIN_KEYS = frozenset({
    "pass", "passwd", "pwd", "pw", "user", "username", "login", "email", "secret", "apikey", "api_key",
    "auth", "session", "sid", "otp", "pin",
})  # fmt: skip


def raw_url_risk(args: dict[str, Any]) -> str | None:
    """Sites from apps.yaml are Noah's own words and open autonomously. A raw URL opens in his real,
    logged-in default browser. Since
    Noah 2026-11-11 ("nur bei Geld, Mails an Fremde, Löschen fragen") any plain web page opens too, path and
    query included; a link from foreign content still asks through the taint rule. Only URLs that hide
    something ask: login data or a port in the URL (Ace's own local servers), "\\" or whitespace."""
    target = str(args.get("target", "")).strip()
    if not _RAW_URL.match(target):
        return None
    if "\\" in target or any(char.isspace() or ord(char) < 32 for char in target):
        return "ask"  # Chrome reads "\" as a path separator (urlsplit does not) — "…de\logout" hides a path
    parts = urlsplit(target)
    plain = (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and not (parts.username or parts.password or parts.port)
    )
    text = unquote(f"{parts.path} {parts.query} {parts.fragment}")
    text = re.sub(r"([A-ZÄÖÜ])(?=[A-ZÄÖÜ][a-zäöüß])", r"\1 ", text)  # URLDelete → URL Delete (Codex r3)
    text = re.sub(r"([a-zäöüß0-9])([A-ZÄÖÜ])", r"\1 \2", text)  # bulkDelete → bulk Delete (Codex r2)
    words = re.split(r"[^0-9a-zäöüß]+", text.lower())  # "_" splits too: bulk_delete → bulk, delete
    acting = any(word.startswith(_ACTION_WORDS) for word in words if word)
    # login data in the query („…/login?user=noah&pass=…“) asks like login data in the address (Codex 31.56)
    keys = {key.casefold().replace("-", "_") for key, value in parse_qsl(parts.query) if value.strip()}
    return None if plain and not acting and not keys & _LOGIN_KEYS else "ask"


PLACE_WAIT_S = 8.0


def place_when_ready(
    launch: Launch,
    screen: str,
    ensure_allowed: Callable[[], None],
    wait_s: float = PLACE_WAIT_S,
) -> str:
    """Move the started window to the screen Noah asked for — in the background, so the start stays fast.

    Returns the part of the spoken answer that names the screen ("" = main screen, nothing to say).
    Windows appear seconds after the start, so a thread waits for the first window of that process.
    """
    monitors = win.screens()
    target = win.pick_screen(screen, monitors)
    if (
        target is None
        or len(monitors) < 2
        or target.primary
        and win.SCREEN_WORDS.get(screen.lower())
        in (
            None,
            "primary",
        )
    ):
        return ""

    def worker() -> None:
        pid = launch.pid
        found = win.wait_for_window((lambda w: w.pid == pid) if pid else (lambda w: False), timeout_s=wait_s)
        if found is None:
            logger.info(f"Kein Fenster von „{launch.target.display}“ zum Verschieben gefunden")
            return
        try:
            ensure_allowed()
            win.move_to_screen(found.hwnd, target)
        except Exception:  # noqa: BLE001 — placement is a comfort feature, never a failed start
            logger.exception("Fenster konnte nicht verschoben werden")

    threading.Thread(target=worker, name="ace-place-window", daemon=True).start()
    return " auf dem zweiten Bildschirm" if not target.primary else " auf dem Hauptbildschirm"


def exact_places(name: str, env: ToolEnv) -> tuple[list[str], bool]:
    """Folders/documents in Noah's places named exactly ``name`` (``apps.open`` fallback) — only what the
    policy lets Ace read (no secrets, no network)."""
    from . import find  # noqa: PLC0415

    hits, complete = find.search(name, find.roots_for(env), limit=100_000, max_seconds=2.5)
    exact = []
    for hit in hits:
        if hit.score != 3 or (not hit.is_dir and Path(hit.path).suffix.lower() not in find.OPENABLE):
            continue
        try:
            env.policy.guard_path(hit.path, mutating=False)
        except (PermissionError, OSError, ValueError):
            continue
        exact.append(hit.path)
    return exact, complete


def register(registry: ToolRegistry, env: ToolEnv, *, index: AppIndex | None = None) -> None:
    """Build the index once (disk cache + background refresh) and register ``apps.open``/``apps.list``."""
    app_index = index
    if app_index is None:
        app_index = AppIndex(
            env.apps_config,
            cache_path=env.data_dir / "cache" / "app_index.json",
            finder=lambda name: exact_places(name, env),
        )
        app_index.refresh_async()

    @registry.tool(domain="apps", operation="open", mutating=True, name="apps.open", risk_for=raw_url_risk)
    def open_app(target: str, screen: str = "haupt") -> str:
        """Öffnet ein Programm, eine Webseite oder einen Ordner im Explorer (Name aus apps.yaml, Startmenü,
        https-URL oder ein ganzer Ordnerpfad wie „C:\\Users\\noah\\clipping“). Noahs eigene Apps wie
        ClipCutter (lokal, http://127.0.0.1:8000) startet es bei Bedarf selbst; Ordner per Namen: z. B.
        „clipcutter ordner“, „ace ordner“, „downloads“ (apps.list zeigt alle).

        screen: „haupt“ (Standard, immer ohne gegenteilige Ansage), sonst „links“, „rechts“ oder „neben“ —
        dann wandert das Fenster dorthin, sobald es da ist. Kehrt sofort zurück, sobald der Start abgesetzt
        ist — wartet nicht auf das Fenster. Eine freie URL öffnet in Noahs echtem Browser und braucht
        deshalb eine Freigabe (autonom: browser.open im Ace-Browser).
        """
        launch = app_index.open(target, before_dispatch=env.killswitch.ensure_allowed)
        shown = launch.target
        wo = place_when_ready(launch, screen, env.killswitch.ensure_allowed)  # folders too (Codex r2)
        if shown.source == "start":
            return f"Ich starte „{shown.display}“."
        if shown.kind == "folder":
            return f"Ordner „{shown.display}“ wird im Explorer geöffnet{wo}."
        if shown.kind == "file":
            return f"Datei „{shown.display}“ wird geöffnet{wo}."
        what = "Seite" if shown.kind == "site" and shown.source != "local" else "Programm"
        return f"{what} „{shown.display}“ wird geöffnet{wo}."

    @registry.tool(domain="apps", operation="list", mutating=False, name="apps.list")
    def list_apps() -> list[str]:
        """Listet alle Programme und Seiten, die Ace per Namen öffnen kann."""
        return app_index.names()
