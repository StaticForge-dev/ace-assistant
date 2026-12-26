"""M8 overall review (Codex, 2026-10-06): cross-cutting fixes in the security kernel."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from ace_kernel import Kernel
from ace_kernel.audit import AuditLog
from ace_kernel.db import Database
from ace_kernel.jobs import JobRun, run_job
from ace_kernel.killswitch import KillSwitch, KillSwitchActive
from ace_kernel.policy import native_separators
from ace_kernel.taint import CLASS_REF, ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol import ChainError


def _leased(kernel: Kernel, key: str) -> dict[str, Any]:
    kernel.queue.enqueue(agent="operator", goal="g", target="desktop", created_by="noah", idempotency_key=key)
    job = kernel.queue.lease(owner="w", target="desktop", ttl_seconds=60)
    assert job
    return job


# --- #1 shell: "known" only for one simple, read-only command ---------------------------------------------
@pytest.mark.parametrize(
    "command",
    [
        "git status; Set-Content C:/Ace2.0-public/config/policy.yaml x",
        "git status | Out-File C:/Ace2.0-public/config/policy.yaml",
        "git diff --output=C:/Ace2.0-public/config/policy.yaml",
        "ls > C:/Ace2.0-public/config/policy.yaml",
        "dir $(Remove-Item x)",
        'python -c "import os"',
        "node -e 1",
        "npm run anything",
        "ffmpeg -i a.mp4 -y C:/Ace2.0-public/config/budget.yaml",
        "git pull",
        "ping 1.1.1.1 & del x",
        "git log `n Remove-Item x",
    ],
)
def test_chained_or_code_running_commands_are_never_autonomous(kernel: Kernel, command: str) -> None:
    assert kernel.policy.classify_shell(command) != "known"


@pytest.mark.parametrize(
    "command",
    ["ping 1.1.1.1", "ping -n 1 1.1.1.1", "ipconfig", "ipconfig /all",
     "whoami /all", "hostname", "tasklist"],
)  # fmt: skip
def test_plain_read_only_commands_stay_known(kernel: Kernel, command: str) -> None:
    assert kernel.policy.classify_shell(command) == "known"


def test_destructive_stays_blocked_even_when_chained(kernel: Kernel) -> None:
    assert kernel.policy.classify_shell("git status; shutdown /s") == "destructive"


# --- #2 protected paths with native separators ------------------------------------------------------------
def test_protected_paths_use_the_separators_of_the_os() -> None:
    assert native_separators(r"{repo}\config\policy.yaml", "/") == "{repo}/config/policy.yaml"
    assert native_separators("{repo}/config/policy.yaml", "\\") == r"{repo}\config\policy.yaml"


def test_protected_config_is_protected_on_this_os(kernel: Kernel) -> None:
    repo = Path(__file__).resolve().parents[2]
    for name in ("policy.yaml", "budget.yaml", "trading.yaml", "connectors.yaml", "providers.yaml"):
        assert kernel.policy.is_protected(str(repo / "config" / name)), name


# --- #3/#4 taint and data class survive a rebuilt job context ---------------------------------------------
def test_executor_taint_is_persisted_for_queued_jobs(
    kernel: Kernel, registry: ToolRegistry, clock: Any
) -> None:
    @registry.tool(domain="research", operation="fetch", mutating=False, taint_source="web")
    def fetch(url: str) -> str:
        return "fremder Inhalt"

    job = _leased(kernel, "m8-taint")

    def work(run: JobRun) -> None:
        assert run.execute("research.fetch", {"url": "https://example.com/x"}).ok
        raise RuntimeError("Absturz nach dem Lesen")

    run_job(kernel.queue, job, "w", work, clock, executor=kernel.executor)
    rebuilt = kernel.queue.context_for(kernel.queue.get(job["id"]), "w")  # a later run on any worker
    assert any(p["source"] == "web" for p in rebuilt.provenance)


def test_a_sensitive_tool_output_raises_the_context_class(kernel: Kernel, registry: ToolRegistry) -> None:
    @registry.tool(domain="trading", operation="read", mutating=False, data_class_out="sensitive")
    def account() -> str:
        return "Konto"

    ctx = ExecContext(actor="noah")
    ctx.add_provenance("noah")
    assert ctx.derived_data_class() == "personal"
    assert kernel.executor.execute("trading.account", {}, ctx).ok
    assert ctx.derived_data_class() == "sensitive"
    assert not ctx.is_tainted(["web", "mail", "file", "telegram_attachment", "tool"])  # class ≠ taint
    route = kernel.router.route("voice_brain", "personal", ctx=ctx)
    assert route.data_class == "sensitive"


def test_an_unknown_class_ref_counts_as_sensitive() -> None:
    ctx = ExecContext()
    ctx.add_provenance("system", ref=CLASS_REF + "geheim")
    assert ctx.derived_data_class() == "sensitive"


# --- #5 kill switch: handlers always run, one hanging handler delays nobody -------------------------------
def test_stop_runs_every_handler_even_if_the_flag_cannot_be_written(tmp_path: Path) -> None:
    blocker = tmp_path / "STOP"
    blocker.mkdir()  # writing a FILE there fails
    switch = KillSwitch(blocker)
    ran: list[str] = []
    switch.register("a", lambda: ran.append("a"))
    switch.trigger("test")
    assert switch.is_set() and ran == ["a"]


def test_a_hanging_handler_does_not_block_the_others() -> None:
    switch = KillSwitch()
    release = threading.Event()
    ran: list[str] = []
    switch.register("hangs", lambda: release.wait(10))
    switch.register("next", lambda: ran.append("next"))
    started = time.monotonic()
    switch.trigger("test")
    release.set()
    assert ran == ["next"] and time.monotonic() - started < 5


# --- #6 provenance refs are redacted, results redacted before truncation ----------------------------------
def test_secrets_never_reach_the_audit_via_provenance_or_a_cut_result(clock: Any) -> None:
    secret = "SuperGeheimerSchluessel123"
    registry = ToolRegistry()

    @registry.tool(domain="research", operation="fetch", mutating=False, taint_source="web")
    def fetch(url: str) -> str:
        return "x" * 495 + secret  # the secret crosses character 500

    from ace_kernel import build_kernel

    from .conftest import CONFIG

    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="m8", registry=registry,
                          clock=clock, secret_values=lambda: [secret])  # fmt: skip
    ctx = ExecContext(actor="noah")
    assert kernel.executor.execute("research.fetch", {"url": f"https://x.example/?key={secret}"}, ctx).ok
    blob = json.dumps(kernel.audit.recent(20))
    assert secret not in blob and secret[:10] not in blob
    assert "SuperGehei" not in json.dumps(ctx.provenance)


def test_reference_redaction_keeps_content_hashes() -> None:
    from ace_kernel.redaction import redact_reference

    ref = "mail:4f3f1c312c24d63ec07fa4c2546ecf82"
    assert redact_reference(ref) == ref
    assert redact_reference("https://x?k=gsk_abcdefghijklmnop") != "https://x?k=gsk_abcdefghijklmnop"


# --- #7 a cut-off chain is never "healed" by the next append ----------------------------------------------
def test_append_refuses_a_chain_cut_below_its_anchor(tmp_path: Path, clock: Any) -> None:
    db = Database(tmp_path / "a.db")
    log = AuditLog(db, chain="c", clock=clock, head_path=tmp_path / "head.json")
    for k in range(3):
        log.append(kind="k", domain="d", actor="noah", payload={"n": k})
    with db.transaction() as conn:
        conn.execute("DELETE FROM events WHERE chain='c' AND idx=2")  # tamper: newest event gone
    with pytest.raises(ChainError):
        log.append(kind="k", domain="d", actor="noah", payload={"n": 9})
    with pytest.raises(ChainError):
        log.verify()


# --- #8 a mutation stopped half-way becomes needs_reconciliation, never a retry ---------------------------
def test_a_stopped_mutation_needs_reconciliation(kernel: Kernel, registry: ToolRegistry, clock: Any) -> None:
    @registry.tool(domain="notes", operation="add", mutating=True)
    def add(text: str) -> str:
        kernel.killswitch.trigger("mitten drin")
        raise KillSwitchActive("gestoppt nach halber Änderung")

    ctx = ExecContext(actor="noah")
    outcome = kernel.executor.execute("notes.add", {"text": "x"}, ctx)
    assert (
        outcome.error and outcome.error["code"] == "NEEDS_RECONCILIATION" and not outcome.error["retryable"]
    )
    kernel.killswitch.clear("noah")

    job = _leased(kernel, "m8-stop")

    def work(run: JobRun) -> None:
        run.execute("notes.add", {"text": "y"})

    final = run_job(kernel.queue, job, "w", work, clock, executor=kernel.executor)
    kernel.killswitch.clear("noah")
    assert final["status"] == "needs_reconciliation"


# --- round 2 ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "command",
    ["git fetch --upload-pack=C:/Temp/payload.exe .", "git fetch", "git diff --ext-diff",
     "git log --textconv", "git status -C C:/x", "git show --config x"],
)  # fmt: skip
def test_git_options_that_run_programs_ask(kernel: Kernel, command: str) -> None:
    assert kernel.policy.classify_shell(command) != "known"


def test_git_config_and_hooks_are_protected(kernel: Kernel) -> None:
    repo = Path(__file__).resolve().parents[2]
    assert kernel.policy.is_protected(str(repo / ".git" / "config"))
    assert kernel.policy.is_protected(str(repo / ".git" / "hooks" / "pre-commit"))
    assert kernel.policy.is_protected(str(repo / ".gitattributes"))
    assert kernel.policy.is_protected(str(Path(kernel.policy._home) / ".gitconfig"))


def test_a_personal_output_raises_a_public_context(kernel: Kernel, registry: ToolRegistry) -> None:
    @registry.tool(domain="calendar", operation="read", mutating=False, data_class_out="personal")
    def week() -> str:
        return "Termine"

    ctx = ExecContext(actor="system")
    assert ctx.derived_data_class() == "public"
    assert kernel.executor.execute("calendar.week", {}, ctx).ok
    assert ctx.derived_data_class() == "personal"


def test_append_refuses_when_the_anchor_file_is_gone(tmp_path: Path, clock: Any) -> None:
    head = tmp_path / "head.json"
    log = AuditLog(Database(tmp_path / "a.db"), chain="c", clock=clock, head_path=head)
    log.append(kind="k", domain="d", actor="noah")
    head.unlink()
    with pytest.raises(ChainError):
        log.append(kind="k", domain="d", actor="noah")
    assert not head.exists()


def test_long_refs_are_redacted_before_the_cut() -> None:
    ctx = ExecContext()
    ctx.add_provenance("web", ref="." * 2028 + "gsk_abcdefghijklmnopqrstuvwxyz")
    assert "gsk_abcdefgh" not in ctx.provenance[0]["ref"]


# --- round 3: per-program argument allowlist, worktree git dirs, direct provenance --------------------------
@pytest.mark.parametrize(
    "command",
    ['ffprobe clip.mp4 "-o" C:/Ace2.0-public/config/policy.yaml', "ffprobe clip.mp4", "git branch -D feature",
     "git branch --edit-description", "git branch neu", "ipconfig /release", "ipconfig /flushdns",
     "git log '--output=x'", "git diff --output-indicator-new=x", "dir -o", "notepad x"],
)  # fmt: skip
def test_only_allowlisted_arguments_are_known(kernel: Kernel, command: str) -> None:
    assert kernel.policy.classify_shell(command) != "known"


def test_a_worktree_protects_its_real_git_dirs(tmp_path: Path) -> None:
    from ace_kernel.config import load_policy
    from ace_kernel.policy import Policy

    from .conftest import CONFIG

    common = tmp_path / "main" / ".git"
    real = common / "worktrees" / "wt"
    real.mkdir(parents=True)
    (real / "commondir").write_text("../..", "utf-8")
    repo = tmp_path / "wt"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {real}", "utf-8")
    policy = Policy(load_policy(CONFIG / "policy.yaml"), home=tmp_path, repo_root=repo)
    assert policy.is_protected(str(real / "config"))
    assert policy.is_protected(str(common / "config"))
    assert policy.is_protected(str(common / "hooks" / "pre-commit"))


def test_direct_provenance_knows_the_secrets_too(clock: Any) -> None:
    from ace_kernel import build_kernel

    from .conftest import CONFIG

    secret = "SuperGeheimerSchluessel123"
    build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="m8b", clock=clock,
                 secret_values=lambda: [secret])  # fmt: skip
    ctx = ExecContext()
    ctx.add_provenance("web", ref="." * 2038 + secret)
    assert "SuperGehei" not in ctx.provenance[0]["ref"]


# --- round 4: git always asks; secret sources are added, never replaced -------------------------------------
@pytest.mark.parametrize("command", ["git status", "git diff", "git diff C:/private/.env C:/scratch/e.txt"])
def test_git_always_asks(kernel: Kernel, command: str) -> None:
    assert kernel.policy.classify_shell(command) == "unknown"


def test_a_second_kernel_keeps_the_first_kernels_secrets(clock: Any) -> None:
    from ace_kernel import build_kernel

    from .conftest import CONFIG

    a, b = "ErsterGeheimerWert11", "ZweiterGeheimerWert22"
    for chain, value in (("a", a), ("b", b)):
        build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain=chain, clock=clock,
                     secret_values=lambda value=value: [value])  # fmt: skip
    ctx = ExecContext()
    ctx.add_provenance("web", ref="." * 2038 + a)
    assert "ErsterGehe" not in ctx.provenance[0]["ref"]


# --- round 5: only local fixed-disk paths, plain names ------------------------------------------------------
@pytest.mark.parametrize(
    "command",
    [r"Get-ChildItem \\attacker.example\share", "Get-ChildItem Env:DB_PASSWORD", "dir HKLM:\\SOFTWARE",
     "ls Cert:", "get-process Env:x", "ping a:b", "dir ..\\..\\x:y"],
)  # fmt: skip
def test_remote_and_provider_paths_ask(kernel: Kernel, command: str) -> None:
    assert kernel.policy.classify_shell(command) != "known"


@pytest.mark.skipif(sys.platform != "win32", reason="drive types are a Windows notion")
def test_directory_listings_ask_since_round_9(kernel: Kernel) -> None:
    for command in (r"dir C:\Users", r"Get-ChildItem -Name docs\adr", "dir", "ls -Recurse", "dir /s"):
        assert kernel.policy.classify_shell(command) != "known"


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows notion")
def test_a_junction_in_the_path_asks_and_is_never_followed(kernel: Kernel, tmp_path: Path) -> None:
    import subprocess

    target = tmp_path / "ziel"
    target.mkdir()
    link = tmp_path / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=True)
    assert kernel.policy.classify_shell(f"Get-ChildItem {link}") != "known"
    assert kernel.policy.classify_shell(f"Get-ChildItem {link}\\child") != "known"
    assert kernel.policy.classify_shell(f"Get-ChildItem {tmp_path}\\..\\x") != "known"


@pytest.mark.skipif(sys.platform != "win32", reason="drive-relative paths are a Windows notion")
@pytest.mark.parametrize(
    "arg", ["C:remote", r"C:\Ace2.0-public\absent\..\remote", r"C:\does-not-exist-ace-test"]
)
def test_drive_relative_climbing_or_missing_paths_ask(kernel: Kernel, arg: str) -> None:
    assert kernel.policy.classify_shell(f"Get-ChildItem {arg}") != "known"


def test_a_hard_link_alias_is_never_opened(kernel: Kernel, tmp_path: Path) -> None:
    import os

    original = tmp_path / "policy-copy.yaml"
    original.write_text("x", "utf-8")
    alias = tmp_path / "scratch.txt"
    os.link(original, alias)
    for mode in ("r", "w"):
        with pytest.raises(PermissionError, match="Hardlink"):
            kernel.policy.open_guarded(str(alias), mode)
    assert original.read_text("utf-8") == "x"


# --- round 10: remote paths are never resolved or opened --------------------------------------------------
def test_unc_paths_never_reach_realpath_or_open(
    kernel: Kernel, registry: ToolRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ace_kernel.policy as policy_mod

    touched: list[str] = []
    real_realpath = policy_mod.os.path.realpath

    def spy(path: Any, *a: Any, **k: Any) -> Any:
        if "attacker" in str(path):
            touched.append(str(path))
        return real_realpath(path, *a, **k)

    monkeypatch.setattr(policy_mod.os.path, "realpath", spy)
    unc = r"\\attacker.example\share\report.txt"
    out = kernel.executor.execute("files.read", {"path": unc}, ExecContext(actor="noah"))
    assert out.error and "Netzwerkpfad" in out.error["message_de"]
    with pytest.raises(PermissionError, match="Netzwerkpfad"):
        kernel.policy.open_guarded(unc)
    assert touched == []


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows notion")
def test_a_local_link_to_a_share_counts_as_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_kernel.policy as policy_mod

    link = tmp_path / "link"
    link.mkdir()
    monkeypatch.setattr(policy_mod.os, "readlink", lambda p: r"\\?\UNC\attacker.example\share")
    real_lstat = policy_mod.os.lstat

    class Fake:
        def __init__(self, info: Any) -> None:
            self.st_mode = info.st_mode
            self.st_file_attributes = 0x400
            self.st_reparse_tag = 0xA0000003  # a junction

    monkeypatch.setattr(
        policy_mod.os, "lstat", lambda p: Fake(real_lstat(p)) if str(p) == str(link) else real_lstat(p)
    )
    assert policy_mod.is_remote_path(str(link / "child.txt"))
    assert not policy_mod.is_remote_path(str(tmp_path / "plain.txt"))


def test_a_cloud_placeholder_is_not_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_kernel.policy as policy_mod

    f = tmp_path / "online-only.md"
    f.write_text("x", "utf-8")
    real_lstat = policy_mod.os.lstat

    class Cloud:
        def __init__(self, info: Any) -> None:
            self.st_mode = info.st_mode
            self.st_file_attributes = 0x400
            self.st_reparse_tag = 0x9000001A  # IO_REPARSE_TAG_CLOUD_* (OneDrive "nur online")

    monkeypatch.setattr(
        policy_mod.os, "lstat", lambda p: Cloud(real_lstat(p)) if str(p) == str(f) else real_lstat(p)
    )
    assert not policy_mod.is_remote_path(str(f))


def test_a_remote_gitdir_pointer_is_never_contacted(tmp_path: Path) -> None:
    from ace_kernel.policy import _git_dirs

    repo = tmp_path / "wt"
    repo.mkdir()
    (repo / ".git").write_text(r"gitdir: \\attacker.example\share\git", "utf-8")
    assert _git_dirs(str(repo)) == []


def test_a_handle_that_ended_up_remote_is_refused(
    kernel: Kernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ace_kernel.policy as policy_mod

    f = tmp_path / "ordinary.txt"
    f.write_text("x", "utf-8")
    monkeypatch.setattr(policy_mod, "_final_path", lambda fd: r"\\server\share\ordinary.txt")
    for mode in ("r", "w"):
        with pytest.raises(PermissionError, match="Netzwerkpfad"):
            kernel.policy.open_guarded(str(f), mode)
    assert f.read_text("utf-8") == "x"


@pytest.mark.parametrize("which", [".git", "commondir"])
def test_a_pointer_file_linked_to_a_share_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    import ace_kernel.policy as policy_mod

    repo, gitdir = tmp_path / "wt", tmp_path / "main" / ".git" / "worktrees" / "wt"
    repo.mkdir()
    gitdir.mkdir(parents=True)
    (repo / ".git").write_text(f"gitdir: {gitdir}", "utf-8")
    (gitdir / "commondir").write_text("../..", "utf-8")
    linked = repo / ".git" if which == ".git" else gitdir / "commondir"
    real_remote = policy_mod.is_remote_path
    monkeypatch.setattr(
        policy_mod, "is_remote_path", lambda p, _d=0: str(p) == str(linked) or real_remote(p, _d)
    )
    opened: list[str] = []
    real_open = open

    def spy(path: Any, *a: Any, **k: Any) -> Any:
        opened.append(str(path))
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", spy)
    found = policy_mod._git_dirs(str(repo))
    assert str(linked) not in opened
    assert found == ([] if which == ".git" else [str(gitdir)])


@pytest.mark.skipif(sys.platform != "win32", reason="drive types are a Windows notion")
@pytest.mark.parametrize("kind", [0, 1, 4])
def test_an_unknown_or_remote_drive_is_remote_before_any_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: int
) -> None:
    import ctypes

    import ace_kernel.policy as policy_mod

    monkeypatch.setattr(ctypes.windll.kernel32, "GetDriveTypeW", lambda root: kind)
    touched: list[str] = []
    monkeypatch.setattr(
        policy_mod.os, "lstat", lambda p: touched.append(str(p)) or (_ for _ in ()).throw(OSError())
    )
    assert policy_mod.is_remote_path(str(tmp_path / "x.txt"))
    assert touched == []


def test_an_uninspectable_component_counts_as_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_kernel.policy as policy_mod

    opaque = tmp_path / "opaque"
    opaque.mkdir()
    real_lstat = policy_mod.os.lstat

    def denied(p: Any) -> Any:
        if str(p) == str(opaque):
            raise PermissionError("Zugriff verweigert")
        return real_lstat(p)

    monkeypatch.setattr(policy_mod.os, "lstat", denied)
    assert policy_mod.is_remote_path(str(opaque / "link" / "report.txt"))
    assert not policy_mod.is_remote_path(str(tmp_path / "missing" / "x.txt"))


@pytest.mark.parametrize(
    "target",
    [r"\\?\GLOBALROOT\Device\Mup\attacker.example\share\report.txt", r"\\?\UNC\attacker.example\share",
     r"\??\UNC\attacker.example\share", r"\\.\pipe\x", r"\\?\Volume{1234}\x"],
)  # fmt: skip
def test_device_namespace_link_targets_are_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    import ace_kernel.policy as policy_mod

    link = tmp_path / "link.txt"
    link.write_text("x", "utf-8")
    real_lstat = policy_mod.os.lstat

    class Sym:
        def __init__(self, info: Any) -> None:
            self.st_mode = info.st_mode
            self.st_file_attributes = 0x400
            self.st_reparse_tag = 0xA000000C

    monkeypatch.setattr(
        policy_mod.os, "lstat", lambda p: Sym(real_lstat(p)) if str(p) == str(link) else real_lstat(p)
    )
    monkeypatch.setattr(policy_mod.os, "readlink", lambda p: target)
    assert policy_mod.is_remote_path(str(link))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows extended paths")
def test_a_local_extended_target_stays_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_kernel.policy as policy_mod

    link, real = tmp_path / "link", tmp_path / "real"
    link.mkdir()
    real.mkdir()
    real_lstat = policy_mod.os.lstat

    class Junction:
        def __init__(self, info: Any) -> None:
            self.st_mode = info.st_mode
            self.st_file_attributes = 0x400
            self.st_reparse_tag = 0xA0000003

    monkeypatch.setattr(
        policy_mod.os, "lstat", lambda p: Junction(real_lstat(p)) if str(p) == str(link) else real_lstat(p)
    )
    monkeypatch.setattr(policy_mod.os, "readlink", lambda p: "\\\\?\\" + str(real))
    assert not policy_mod.is_remote_path(str(link / "a.txt"))


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS streams")
def test_a_stream_on_a_protected_file_is_refused(kernel: Kernel, tmp_path: Path) -> None:
    from ace_kernel.policy import _has_stream

    repo = Path(__file__).resolve().parents[2]
    stream = str(repo / "config" / "policy.yaml") + ":review"
    with pytest.raises(PermissionError, match="Stream"):
        kernel.policy.open_guarded(stream, "w")
    assert _has_stream(stream) and _has_stream("x.txt:zone") and not _has_stream(str(tmp_path / "x.txt"))
    out = kernel.executor.execute("files.write", {"path": stream, "text": "x"}, ExecContext(actor="noah"))
    assert out.error and "Stream" in out.error["message_de"]
