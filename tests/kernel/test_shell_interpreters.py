"""Interpreters never run through ``shell.run``.

Code runs only through the Dev agent (own clone, two reviewers, Noah's "Testen + Übernehmen"). Through the
shell every interpreter, script host, package runner and script file is ``shell.destructive`` = blocked — an
approval cannot run it, whatever the spelling.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_kernel.config import load_policy
from ace_kernel.policy import Policy

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def policy() -> Policy:
    return Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)


@pytest.mark.parametrize(
    "command",
    [
        # the finding itself
        "python -c \"import winreg; winreg.CreateKey(winreg.HKEY_CURRENT_USER, 'Software\\\\AceAudit')\"",
        # round 9: the right-hand side of an assignment, return/throw are command positions too
        "$out = python -c 'print(1)'",
        "$x += node -e 1",
        "$o=.\\x.ps1",
        "return python -c 1",
        "throw (lua x.lua)",
        # every interpreter from the decision
        "py -3 -c 1",
        "pythonw x.pyw",
        "python3.13 -c 1",
        "node -e 1",
        "deno eval 1",
        "bun x.ts",
        "ruby -e 1",
        "perl -e 1",
        "php -r 1",
        "java -jar x.jar",
        "pwsh -c Get-Date",
        "powershell -Command Get-Date",
        "powershell -File x.ps1",
        "powershell",
        "cmd /c dir",
        "cmd /k echo x",
        "wscript x.vbs",
        "cscript //nologo x.js",
        "mshta vbscript:Execute(1)",
        "rundll32 shell32.dll,Control_RunDLL",
        "regsvr32 /s /u x.dll",
        "uv run x.py",
        "uvx ruff",
        "npx some-package",
        "npm run anything",
        "pnpm dlx x",
        "pip install x",
        "dotnet run",
        "msbuild x.proj",
        "msiexec /i x.msi",
        "wsl ls",
        "bash -c ls",
        'forfiles /c "cmd /c echo"',
        "schtasks /create /tn x /tr calc",
        "certutil -decode a b",
        # spellings: .exe, a folder in front, quotes, backtick, smart quotes, short names
        "python.exe -c 1",
        "PYTHON.EXE -c 1",
        r"C:\Python313\python.exe -c 1",
        r"C:\Python313\python -c 1",
        r'"C:\Program Files\Python313\python.exe" -c 1',
        r"'C:\Program Files\nodejs\node.exe' -e 1",
        r".\python.exe -c 1",
        "`python -c 1",
        "\u201cpython\u201d -c 1",
        r"C:\PROGRA~1\WINDOW~1\POWERS~1.EXE -c 1",
        "POWERS~1 -c 1",
        "npm.cmd run x",
        # call operators, chains, pipes, blocks
        "& python -c 1",
        "& 'python' -c 1",
        ". python -c 1",
        "Get-Date; python -c 1",
        "Get-Date | python",
        "'print(1)' | py -",
        "Get-Process && node -e 1",
        "Write-Output (python -c 1)",
        "1..3 | ForEach-Object { python -c 1 }",
        "Get-Date\npython -c 1",
        # launchers
        "Start-Process python -ArgumentList '-c 1'",
        "Start-Process -FilePath python.exe",
        r"saps C:\Python313\python.exe",
        "start node x.js",
        "Start-Job { 1 }; Start-Job -FilePath x.ps1",
        "Invoke-Item .\\x.vbs",
        "ii x.py",
        "explorer .\\setup.bat",
        # script files
        r".\x.ps1",
        r"& 'C:\a b\x.py'",
        r". .\x.ps1",
        r"C:\temp\run.bat",
        "x.cmd",
        r"Get-Date; .\x.vbs",
        r"C:\temp\x.reg",
        # aliases, modules, scheduled tasks
        "Set-Alias x python",
        "sal x python; x -c 1",
        "New-Alias x node",
        "Import-Module .\\x.psm1",
        "ipmo x",
        "using module x",
        "Register-ScheduledTask -TaskName x -Action $a",
        # copying or linking an interpreter to another name
        r"Copy-Item C:\Python313\python.exe C:\temp\x.exe",
        r"New-Item -ItemType HardLink -Path x.exe -Target C:\Python313\python.exe",
        "Rename-Item node.exe calc2.exe",
    ],
)
def test_interpreters_are_blocked_in_every_spelling(policy: Policy, command: str) -> None:
    assert policy.classify_shell(command) == "destructive", command


#: Every program of the one list in policy.yaml (Codex round 9: the launcher pattern had a shorter list).
PROGRAMS = (
    "python python3 py pyw pythonw node deno bun bunx ruby irb perl php java javaw jshell lua rscript"
    " pwsh powershell powershell_ise cmd wscript cscript mshta rundll32 regsvr32 uv uvx pip pip3 pipx"
    " poetry conda npm npx pnpm pnpx yarn cargo go dotnet msbuild installutil regasm regsvcs cmstp msiexec"
    " csc vbc jsc wsl bash sh wt forfiles schtasks runas pcalua scriptrunner conhost assoc ftype msdt"
    " odbcconf mavinject bitsadmin certutil hh control infdefaultinstall presentationhost"
    " syncappvpublishingserver msxsl winrm winrs"
).split()


@pytest.mark.parametrize("program", PROGRAMS)
def test_every_program_is_blocked_directly_through_launchers_and_as_a_file(
    policy: Policy, program: str
) -> None:
    for command in (
        f"{program} x",
        f"$o = {program} x",
        f"Start-Process {program}",
        f"Start-Process -FilePath {program} -ArgumentList x",
        f"saps '{program}'",
        f"start {program}.exe",
        f"Copy-Item C:\\x\\{program}.exe C:\\temp\\y.exe",
    ):
        assert policy.classify_shell(command) == "destructive", command


@pytest.mark.parametrize(
    "command", ["Start-Process chrome https://go.dev", "Start-Process notepad", "ping go.com"]
)
def test_a_program_name_inside_a_word_or_address_is_no_launch(policy: Policy, command: str) -> None:
    assert policy.classify_shell(command) != "destructive", command


def test_blocked_means_blocked_even_with_an_approval(policy: Policy) -> None:
    assert policy.rule_for("shell.destructive")[0] == "blocked"


@pytest.mark.parametrize(
    "command",
    [
        "Get-Process -Name python",  # is it running? — a read, the name is an argument
        "Get-Process node",
        "Get-Command python",
        "where.exe python",
        "tasklist",
        "ping go.dev",
        "ipconfig /all",
        "hostname",
        "Get-ChildItem C:\\Users\\noah\\Desktop",
        "Get-Content C:\\Users\\noah\\notes.txt",
        "Get-Service WinDefend",
    ],
)
def test_reads_about_interpreters_stay_possible(policy: Policy, command: str) -> None:
    assert policy.classify_shell(command) != "destructive", command


@pytest.mark.parametrize(
    "command",
    ["ping 1.1.1.1", "ipconfig /all", "whoami /all", "hostname", "tasklist", "Get-Process -Name python"],
)
def test_known_read_only_commands_stay_autonomous(policy: Policy, command: str) -> None:
    assert policy.classify_shell(command) == "known"


def test_no_ace_code_runs_the_shell_itself() -> None:
    """Nothing in Ace calls shell.run or its PowerShell runner itself — the tool is only offered to the model
    and Noah, so no Ace feature can depend on an interpreter through it. A new caller needs its own check."""
    callers = [
        p.relative_to(REPO).as_posix()
        for root in ("apps", "packages")
        for p in (REPO / root).rglob("*.py")
        if p.name != "shell.py"
        and any(
            needle in p.read_text("utf-8", errors="replace")
            for needle in ("run_powershell", '"shell.run",', "'shell.run',")
        )
    ]
    assert callers == []
