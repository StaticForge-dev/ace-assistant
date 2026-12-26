"""Deterministic policy kernel (PLAN §12): auto | ask | blocked for one concrete call.

The model never decides. Strictness order is auto < ask < blocked, and every check after the
base rule can only make a verdict stricter — a tool's own ``risk_for`` cannot loosen policy.yaml.
Paths are checked both as written and as resolved on disk (symlinks, junctions), and file tools
call ``guard_path`` again immediately before opening, so a link swapped in between is caught.
"""

from __future__ import annotations

import io
import logging
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .config import PolicyConfig
from .taint import ExecContext
from .tools import ToolSpec

_RANK = {"auto": 0, "ask": 1, "blocked": 2}

_REASON_DE = {
    "default": "Nicht eingestufte Aktion — erst fragen",
    "shell.unknown": "Shell-Befehl nicht auf der festen Lese-Liste (Ace führt nur tasklist, ipconfig, "
    "whoami, hostname, ping, Get-Process aus)",
    "shell.destructive": "Zerstörerischer Shell-Befehl",
    "shell.download_execute": "Herunterladen und ausführen",
    "social.share_public": "Öffentlich teilen",
    "social.caption_unusual": "Post-Text besteht eine Prüfung nicht (Link, @, Nummer, Hashtag, Wort)",
    "social.public_post": "Video wird öffentlich bzw. nicht gelistet sichtbar (YouTube nach dem Audit)",
    "mail.send_binding_offer": "Mail mit verbindlichem Preis oder Angebot",
    "mail.reply_unusual": "Mail-Antwort mit Link, Adresse, Nummer oder ungewöhnlich lang",
    "mail.reply_limit": "Zu viele automatische Antworten an diesen Absender heute",
    "mail.auto_reply_off": "Automatische Mail-Antworten sind ausgeschaltet",
    "mail.sender_ask": "Absender steht nicht auf „immer automatisch antworten“",
    "mail.noah_decides": "Du entscheidest selbst (Termin, Preis, Beschwerde …) — das ist Aces Vorschlag",
    "shopify.refund": "Erstattung an Kunden (Geld)",
    "shopify.price_outside_limit": "Preisänderung außerhalb der Leitplanke",
    "shopify.discount_large": "Rabatt über der Leitplanke (Höhe oder Laufzeit)",
    "shopify.daily_limit": "Tageslimit für Shop-Änderungen erreicht",
    "account.security": "Kontosicherheit (Passwort, 2FA, Wiederherstellung, verbundene Apps)",
    "payment.purchase": "Kauf — kostet Geld",
    "payment.pay": "Zahlung — kostet Geld",
    "payment.subscription": "Abo abschließen — kostet Geld",
    "payment.ads": "Werbung schalten — kostet Geld",
    "payment.payout": "Auszahlung",
    "payment.transfer": "Überweisung",
    "trading.live": "Echte Order mit echtem Geld",
    "trading.withdraw": "Auszahlung von der Börse",
    "credentials.enter_password": "Passwort eingeben",
    "credentials.enter_2fa": "2FA-Code eingeben",
    "credentials.enter_card": "Kartendaten eingeben",
    "account.delete": "Konto löschen",
    "system.windows_security": "Windows-Sicherheit ändern",
    "system.registry": "Registry ändern",
    "system.defender": "Defender ändern",
    "connector.share_public": "Konnektor: öffentlich teilen",
    "connector.send": "Konnektor: an Dritte senden",
    "connector.delete": "Konnektor: löschen",
    "connector.mutate_external": "Konnektor: fremde Daten ändern",
    "connector.purchase": "Konnektor: Credits oder Upgrade kaufen",
}
# Reading these is as dangerous as writing them: they hold secrets (CLAUDE.md hard rules).
log = logging.getLogger("ace.kernel.policy")
SECRET_FILE_NAMES = (".env", ".credentials.json", "auth.json")


@dataclass(frozen=True)
class Verdict:
    decision: str
    reason: str
    rule: str


def _stricter(current: Verdict, candidate: Verdict) -> Verdict:
    return candidate if _RANK[candidate.decision] > _RANK[current.decision] else current


def _final_path(fd: int) -> str | None:
    """Path the OS reports for an open file handle (links resolved); None = unknown → refuse."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetFinalPathNameByHandleW(ctypes.c_void_p(handle), buffer, 32768, 0)
        if length == 0 or length >= 32768:
            return None
        path = buffer.value
        if path.startswith("\\\\?\\UNC\\"):
            return "\\\\" + path[8:]
        return path[4:] if path.startswith("\\\\?\\") else path
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


#: public name for other guarded readers (Brain-Snapshot): the real path behind an open handle
final_path = _final_path


#: Anything that makes PowerShell run more than the one command it starts with, or write somewhere.
_SHELL_META = re.compile(
    r"[;&|<>`$(){}\[\]\r\n]|@\(|--output\b|\s-o\s|\s-OutFile\b"
    r"|--(?:upload-pack|receive-pack|exec|ext-diff|textconv|config|git-dir|work-tree)\b|\s-c\s|\s-C\s",
    re.I,
)


#: "known" = autonomous only for these programs with exactly these arguments (M8 Codex rounds 3–4):
#: an explicit per-program allowlist, because any option-blacklist can be dodged (quotes, abbreviations,
#: new options). No git: configured helpers (diff.external, textconv, fsmonitor) and path operands make even
#: "git diff" run programs or print files outside the repo — git always asks.
_NAME = re.compile(r"^[\w.-]{1,100}$")  # a process name or a host name
_KNOWN_ARGS: dict[str, Any] = {
    "get-process": re.compile(r"^-Name$", re.I),
    "tasklist": re.compile(r"^/(?:v|svc)$", re.I),
    "whoami": re.compile(r"^/(?:all|user|groups)$", re.I),
    "hostname": re.compile(r"^$"),
    "ipconfig": re.compile(r"^/all$", re.I),  # never /release, /renew, /flushdns
    "ping": re.compile(r"^-(?:n|w|4|6)$|^\d{1,5}$", re.I),
}
_NAMES = {"get-process", "ping"}  # take a plain name; no command here takes a path (M8 round 9: listing a
# directory follows links/junctions to network shares and races — Ace lists files with files.list instead)


def _simple_command(command: str) -> bool:
    """One read-only command from the allowlist with allowlisted arguments — no quotes, no shell syntax."""
    if _SHELL_META.search(command) or any(q in command for q in "\"'"):
        return False
    tokens = command.split()
    if not tokens:
        return False
    program, args = tokens[0].lower(), tokens[1:]
    rule = _KNOWN_ARGS.get(program)
    if rule is None:
        return False
    return all(
        rule.match(a) or (program in _NAMES and _NAME.match(a) is not None and not a.startswith("-"))
        for a in args
    )


#: A program as written: optionally quoted, optionally with a folder in front, optionally ending in .exe/.com.
_PROGRAM = re.compile(
    r"""(?P<q>["']?)(?:[A-Za-z]:)?(?:[^\s"'|;&<>]*[\\/])?(?P<name>[\w.-]+?)\.(?:exe|com)(?P=q)""", re.I
)


def fold_programs(command: str) -> str:
    """``"C:\\Windows\\System32\\netsh.exe" advfirewall`` → ``netsh advfirewall`` (one spelling each)."""
    folded = _PROGRAM.sub(lambda m: m.group("name"), command)
    # quoted single words are the same words to the program: reg 'add' 'HKCU\x' (Codex 3.23 round 7)
    return _QUOTED_WORD.sub(lambda m: m.group(2), folded)


_QUOTED_WORD = re.compile(r"""(["'])([^"'\s;|&()$`]*)\1""")


def _read_pointer(path: str) -> str | None:
    """A tiny local pointer file — only if neither it nor anything on its way leads to another machine."""
    if is_remote_path(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read(4096).strip()
    except OSError:
        return None


def _git_dirs(repo: str | None) -> list[str]:
    """The real git directory and its common directory when ``{repo}/.git`` is a worktree pointer file.
    Every file is checked with ``is_remote_path`` BEFORE it is touched (Codex M8): a link to a share is
    never read."""
    if repo is None:
        return []
    dot = os.path.join(repo, ".git")
    if is_remote_path(dot) or not os.path.isfile(dot):
        return []
    line = _read_pointer(dot)
    if not line or not line.startswith("gitdir:"):
        return []
    gitdir = line[len("gitdir:") :].strip()
    gitdir = gitdir if os.path.isabs(gitdir) else os.path.join(repo, gitdir)
    if is_remote_path(gitdir):
        return []
    found = [gitdir]
    common = _read_pointer(os.path.join(gitdir, "commondir"))
    if common:
        common = common if os.path.isabs(common) else os.path.join(gitdir, common)
        if not is_remote_path(common):
            found.append(common)
    return found


#: GetDriveTypeW results that are local: removable, fixed, CD-ROM, RAM disk. Anything else (0 unknown,
#: 1 no root, 4 remote) counts as remote — fail-closed (Codex M8).
_LOCAL_DRIVES = frozenset({2, 3, 5, 6})
_DRIVE_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_TAG_SYMLINK, _TAG_MOUNT_POINT = 0xA000000C, 0xA0000003  # IO_REPARSE_TAG_* that can lead elsewhere


def _remote_drive(letter: str) -> bool:
    if sys.platform != "win32":
        return False
    import ctypes

    try:
        kind = int(ctypes.windll.kernel32.GetDriveTypeW(f"{letter}:\\"))
    except (AttributeError, OSError):
        return True  # cannot tell → treat as remote (fail-closed)
    return kind not in _LOCAL_DRIVES  # 0 unknown, 1 no root, 4 remote → all count as remote


def is_remote_path(path: str, _depth: int = 0) -> bool:
    """True for anything that may lead to another machine — decided WITHOUT opening or resolving anything
    (Codex M8: merely resolving \\\\server\\share makes Windows send the NTLM login): UNC/device paths,
    mapped network drives, and local links/junctions whose stored target (``os.readlink`` reads it without
    following) is remote. Checked before every ``realpath``/``open`` in this module."""
    if _depth > 8:
        return True  # a chain of links: do not follow further
    native = native_separators(path)
    if native.startswith(("\\\\", "//")):
        return True
    absolute = os.path.abspath(native)  # lexical only
    if absolute.startswith("\\\\"):
        return True
    drive, rest = os.path.splitdrive(absolute)
    if len(drive) == 2 and drive[1] == ":" and _remote_drive(drive[0]):
        return True
    current = drive + os.sep if drive else os.sep
    for part in [x for x in rest.split(os.sep) if x]:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)  # never follows
        except (FileNotFoundError, NotADirectoryError):
            return False  # confirmed missing: nothing below it can be a link
        except OSError:
            return True  # cannot inspect (access denied …): unknown → remote (fail-closed, Codex M8)
        tag = getattr(info, "st_reparse_tag", 0)
        # only links can point elsewhere: symlink + junction/mount point. Cloud placeholders (OneDrive
        # "nur online"), dedup etc. are other reparse tags and stay local files.
        if stat.S_ISLNK(info.st_mode) or tag in (_TAG_SYMLINK, _TAG_MOUNT_POINT):
            try:
                target = os.readlink(current)
            except (OSError, ValueError):
                return True  # a reparse point we cannot read: treat as remote
            for prefix in ("\\\\?\\", "\\\\.\\", "\\??\\"):  # extended / device / NT namespace
                if target.startswith(prefix):
                    rest = target[len(prefix) :]
                    if not _DRIVE_ABSOLUTE.match(rest):
                        return True  # UNC\, GLOBALROOT\Device\Mup\…, Volume{…}: never inspected (Codex M8)
                    target = rest
                    break
            joined = target if os.path.isabs(target) else os.path.join(os.path.dirname(current), target)
            if is_remote_path(joined, _depth + 1):
                return True
    return False


def _has_stream(path: str) -> bool:
    """NTFS alternate data stream syntax (``policy.yaml:review``): any ":" after the drive prefix. A stream
    belongs to the protected file but would not match its name (Codex M8)."""
    native = native_separators(path)
    for prefix in (r"\\?" + "\\", r"\\." + "\\", r"\??" + "\\"):
        native = native.removeprefix(prefix)
    _, rest = os.path.splitdrive(native)
    return ":" in rest


def native_separators(raw: str, sep: str = os.sep) -> str:
    """``{repo}\\config\\policy.yaml`` → the separators of this OS (both kinds accepted in the file)."""
    return raw.replace("\\", sep).replace("/", sep)


class Policy:
    def __init__(self, config: PolicyConfig, home: Path | None = None, repo_root: Path | None = None) -> None:
        self.config = config
        self._home = str(home or Path.home())
        self._repo = str(repo_root) if repo_root is not None else None
        protected: set[str] = set()
        for raw in config.protected_paths:
            protected |= self._forms(raw)
        for real in _git_dirs(self._repo):  # a worktree's ".git" is a pointer file (Codex M8)
            protected |= self._forms(real)  # _forms never resolves a remote path
        self._protected = tuple(sorted(protected))
        self._secret = tuple(sorted({form for raw in config.secret_paths for form in self._forms(raw)}))
        self._shell = (
            ("destructive", [re.compile(p, re.I) for p in config.shell_destructive]),
            ("download_execute", [re.compile(p, re.I) for p in config.shell_download_execute]),
            ("known", [re.compile(p, re.I) for p in config.shell_known]),
        )

    def _expand(self, raw: str) -> str:
        raw = native_separators(raw)  # policy.yaml is written with "\\" — on the Linux core too (Codex M8)
        if raw.startswith("{repo}"):
            if self._repo is None:  # fail-closed: never silently drop a protected entry
                raise ValueError(f"'{raw}' braucht repo_root — Policy ohne Repo-Wurzel gebaut")
            return self._repo + raw[len("{repo}") :]
        return self._home + raw[1:] if raw.startswith("~") else raw

    def _forms(self, raw: str) -> set[str]:
        """The path as written and as it resolves on disk (links and junctions followed) — but a remote path
        is never resolved (that alone would contact the server); it only keeps its written form."""
        expanded = self._expand(str(raw))
        if is_remote_path(expanded):
            return {os.path.normcase(os.path.abspath(expanded))}
        return {
            os.path.normcase(os.path.abspath(expanded)),
            os.path.normcase(os.path.realpath(expanded)),
        }

    @staticmethod
    def _under(path: str, root: str) -> bool:
        return path == root or path.startswith(root.rstrip("\\/") + os.sep)

    def rule_for(self, key: str) -> tuple[str, str]:
        rules = self.config.rules
        if key in rules:
            return rules[key], key
        wildcard = f"{key.split('.', 1)[0]}.*"
        if wildcard in rules:
            return rules[wildcard], wildcard
        return self.config.default, "default"

    def classify_shell(self, command: str) -> str:
        """destructive → download_execute → known → unknown. "known" (autonomous) only for ONE simple
        command (M8, Codex): no chaining, pipes, redirects, subexpressions, variables or output files —
        ``git status; Set-Content …`` or ``git diff --output=…`` would otherwise ride on an allowed prefix."""
        # the blocking classes also see the command with program spellings folded ("C:\\…\\netsh.exe",
        # "NET.EXE", '"reg.exe"' → netsh / net / reg) — they can only get stricter (Codex 3.23 round 2)
        folded = fold_programs(command)
        for name, patterns in self._shell:
            if name == "known" and not _simple_command(command):
                continue
            forms = (command,) if name == "known" else (command, folded)
            if any(p.search(form) for p in patterns for form in forms):
                return name
        return "unknown"

    def is_protected(self, raw_path: str) -> bool:
        return any(self._under(form, root) for form in self._forms(raw_path) for root in self._protected)

    def is_secret_file(self, raw_path: str) -> bool:
        forms = self._forms(raw_path)
        return any(Path(form).name.lower() in SECRET_FILE_NAMES for form in forms) or any(
            self._under(form, root) for form in forms for root in self._secret
        )

    def guard_path(self, raw_path: str, *, mutating: bool) -> Path:
        """Call directly before opening a file: re-resolves the path and refuses secrets/protected
        targets. Returns the resolved path that must be used for the actual open."""
        if is_remote_path(self._expand(str(raw_path))):
            raise PermissionError(f"Netzwerkpfad — Ace öffnet keine Dateien auf anderen Rechnern: {raw_path}")
        if _has_stream(self._expand(str(raw_path))):
            raise PermissionError(f"Datei-Stream („datei:name“) — nicht erlaubt: {raw_path}")
        if self.is_secret_file(raw_path):
            raise PermissionError(f"Datei mit Zugangsdaten: {raw_path}")
        if mutating and self.is_protected(raw_path):
            raise PermissionError(f"Geschützter Pfad: {raw_path}")
        return Path(os.path.realpath(self._expand(str(raw_path))))

    def open_guarded(self, raw_path: str, mode: str = "r", encoding: str = "utf-8") -> IO[Any]:
        """The only way file tools open files. Checks the resolved target, opens it WITHOUT truncating,
        then asks the OS for the final path of the opened handle and re-checks that. A link or junction
        swapped in between check and open is therefore caught before a single byte is written."""
        mutating = any(flag in mode for flag in "wax+")
        resolved = self.guard_path(raw_path, mutating=mutating)
        flags = getattr(os, "O_BINARY", 0) | (os.O_RDWR | os.O_CREAT if mutating else os.O_RDONLY)
        if "a" in mode:
            flags |= os.O_APPEND
        if "x" in mode:
            flags |= os.O_EXCL  # create only: an existing file is never overwritten (Codex 20.04)
        fd = os.open(resolved, flags)
        try:
            final = _final_path(fd)
            if final is None or self.is_secret_file(final) or (mutating and self.is_protected(final)):
                raise PermissionError(f"Pfad hat sich beim Öffnen geändert oder ist geschützt: {raw_path}")
            if _has_stream(final):
                raise PermissionError(f"Datei-Stream beim Öffnen — nicht verwendet: {raw_path}")
            if is_remote_path(final):  # a swap raced us onto another machine: no byte is read or written
                raise PermissionError(f"Netzwerkpfad beim Öffnen — nicht verwendet: {raw_path}")
            if os.fstat(fd).st_nlink > 1:  # a hard link is a second name for a protected or secret file
                raise PermissionError(f"Datei hat mehrere Namen (Hardlink) — nicht geöffnet: {raw_path}")
            if "w" in mode:
                os.ftruncate(fd, 0)  # only now, on the verified handle
            binary = os.fdopen(fd, "ab" if "a" in mode else ("r+b" if mutating else "rb"))
        except BaseException:
            os.close(fd)
            raise
        return binary if "b" in mode else io.TextIOWrapper(binary, encoding=encoding)

    def decide(self, spec: ToolSpec | None, args: dict[str, Any], ctx: ExecContext) -> Verdict:
        if spec is None:
            return Verdict(self.config.unknown_tool, "unbekanntes Werkzeug", "unknown_tool")

        key = spec.key
        if spec.domain == "shell":
            key = f"shell.{self.classify_shell(str(args.get('command', '')))}"
        decision, rule = self.rule_for(key)
        verdict = Verdict(decision, _REASON_DE.get(rule, f"Regel {rule}"), rule)

        for arg in spec.path_args:
            value = args.get(arg)
            if value is None:
                continue
            if is_remote_path(self._expand(str(value))):
                verdict = _stricter(verdict, Verdict("blocked", "Netzwerkpfad", "remote_path"))
            elif _has_stream(self._expand(str(value))):
                verdict = _stricter(verdict, Verdict("blocked", "Datei-Stream", "file_stream"))
            elif self.is_secret_file(value):
                verdict = _stricter(verdict, Verdict("blocked", "Datei mit Zugangsdaten", "secret_file"))
            elif spec.mutating and self.is_protected(value):
                verdict = _stricter(
                    verdict, Verdict("blocked", f"geschützter Pfad {value}", "protected_path")
                )

        if spec.risk_for is not None:
            try:
                dynamic = spec.risk_for(args)
            except Exception as exc:  # noqa: BLE001 — a broken check blocks: an approval must never cover a check
                # that did not run, it could have said „blocked“ (Codex 20.01; like pc_guard.verdict)
                dynamic = "blocked"
                log.warning("Prüfung von %s fehlgeschlagen (%s) — gesperrt", spec.key, type(exc).__name__)
            if dynamic is not None:
                own = self._dynamic(dynamic)
                # an „ask:<reason>“ names WHY on the card (the price) — it replaces an equal „ask“ reason only
                keep_reason = dynamic.startswith("ask:") and verdict.decision == "ask"
                verdict = own if keep_reason else _stricter(verdict, own)

        if (
            spec.mutating
            and self.config.mutating_requires_approval
            and ctx.is_tainted(self.config.taint_sources)
            and not self._bound(spec, args, ctx)
        ):
            verdict = _stricter(verdict, Verdict("ask", "Auftrag enthält fremde Inhalte (Taint)", "taint"))
        return verdict

    def _dynamic(self, value: str) -> Verdict:
        """A tool's own check: a bare decision, ``ask:<reason>`` = always ask with that reason on the card
        (M9c price question), or ``rule:<key>`` = that rule's decision and reason. An unknown value asks; a
        named rule that is not in policy.yaml falls back to ``default`` (never to auto)."""
        if value.startswith("ask:"):
            reason = value[len("ask:") :].strip()[:200] or "werkzeugeigene Prüfung"
            return Verdict("ask", reason, "risk_for")
        if value.startswith("rule:"):
            key = value[len("rule:") :]
            # only an exact rule counts — a wildcard such as "mail.*: auto" must never decide it
            decision = self.config.rules.get(key, self.config.default)
            return Verdict(decision, _REASON_DE.get(key, f"Regel {key}"), key)
        return Verdict(value if value in _RANK else "ask", "werkzeugeigene Prüfung", "risk_for")

    def _bound(self, spec: ToolSpec, args: dict[str, Any], ctx: ExecContext) -> bool:
        """The narrow taint exception (PLAN §17 "Ace antwortet selbst"): the protected policy opts the tool in
        AND the tool's deterministic check says this call only answers what tainted the job."""
        if spec.key not in self.config.taint_bound_tools or spec.taint_binding is None:
            return False
        try:
            return spec.taint_binding(args, ctx) is True
        except Exception:  # noqa: BLE001 — a broken check keeps the taint rule
            return False
