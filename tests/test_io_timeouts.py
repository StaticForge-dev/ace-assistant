"""PLAN §12 „I/O-Timeouts“ (plan-audit 1.51d): every blocking network/CLI call in Ace's own code has a time
limit — checked over the whole source tree, so a new call without one fails here, not live.

Counted as limited: a real ``timeout`` argument — keyword or at its documented position, never ``None``,
never hidden in ``**kwargs``. Nothing else counts (a wrapper such as ``asyncio.wait_for`` cannot be told
apart from a sync call statically): every other place needs an entry in ``EXEMPT`` with the reason it cannot
hang forever. ``requests`` is not used at all (forbidden, so a Session cannot slip by); the checked modules
and calls are never imported under another name. Out of scope (own, documented limits): httpx (default 5 s),
aiohttp (``ClientTimeout``, default 5 min), Popen itself (its callers own a deadline loop that kills it).
Checked by hand 2026-11-15 instead (a static check would flag every Event.wait): each ``proc.wait()`` comes
after a kill or inside a reader thread with a deadline; the one network socket (``ace_core.official``) uses
``settimeout``; the voice server's sockets only bind/listen locally.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ("apps/desktop/src", "apps/core/src", "packages/kernel/python/src", "packages/protocol/python/src")
#: call name → (0-based index of a positional timeout or None = keyword only, the module it must come from)
BLOCKING: dict[str, tuple[int | None, str | None]] = {
    "urlopen": (2, None),  # urlopen(url, data, timeout)
    "communicate": (1, None),  # communicate(input, timeout)
    "create_connection": (1, None),  # create_connection(address, timeout)
    "SMTP": (3, None),  # SMTP(host, port, local_hostname, timeout)
    "SMTP_SSL": (None, None),
    "IMAP4": (None, None),
    "IMAP4_SSL": (None, None),
    "urlretrieve": (None, None),  # no timeout parameter at all: never allowed without EXEMPT
    **{
        n: (None, "subprocess")
        for n in ("run", "check_output", "check_call", "call", "getoutput", "getstatusoutput")
    },
}
#: modules whose calls are checked: never imported under another name, nor their calls renamed
NO_ALIAS = frozenset({"subprocess", "socket", "smtplib", "imaplib", "urllib.request"})
#: "<path>::<enclosing function>::<call>" → why it is limited anyway
EXEMPT = {
    "apps/desktop/src/ace_desktop/content_desk.py::_run::communicate": (
        "Beat-Sync: communicate() runs in a reader thread; the caller's deadline loop kills the process tree "
        "after BEAT_TIMEOUT_S (test_beat_sync.py)"
    ),
    "apps/desktop/src/ace_desktop/connectors/desk.py::pump::communicate": (
        "Konnektor-Auftrag: reader thread; ConnectorDesk._ask's deadline loop kills the tree after "
        "ASK_TIMEOUT_S or on a stop (matrix 1.119 test_a_stop_mid_call_*)"
    ),
    "apps/desktop/src/ace_desktop/connectors/probe.py::pump::communicate": (
        "Konnektor-Probe: reader thread; _call's deadline loop raises TimeoutExpired after TIMEOUT_S and the "
        "tree is killed (test_each_probe_stopped_*)"
    ),
    "apps/core/src/ace_core/tailscale.py::run_cli::communicate": (
        "asyncio subprocess (create_subprocess_exec): await asyncio.wait_for(proc.communicate(), TIMEOUT_S), "
        "then kill + wait"
    ),
}


def _name(func: ast.expr) -> str | None:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None


def _is_none(value: ast.expr) -> bool:
    return isinstance(value, ast.Constant) and value.value is None


def _limited(node: ast.Call, position: int | None) -> bool:
    for keyword in node.keywords:
        if keyword.arg == "timeout":
            return not _is_none(keyword.value)
    if position is None or len(node.args) <= position:  # **kwargs alone never counts
        return False
    before = node.args[: position + 1]  # an unpacked *args up to there hides what lands at the position
    return not _is_none(node.args[position]) and not any(isinstance(a, ast.Starred) for a in before)


def unlimited(source: str, path: str) -> list[str]:
    """Every blocking call in ``source`` without a time limit, as ``path::function::call:line``."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or (name := _name(node.func)) not in BLOCKING:
            continue
        position, module = BLOCKING[name]
        if module is not None:
            func = node.func
            on = (
                func.value.id
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                else None
            )
            if on != module:
                continue
        if _limited(node, position):
            continue
        up, function = parents.get(node), "<module>"
        while up is not None and function == "<module>":
            if isinstance(up, ast.FunctionDef | ast.AsyncFunctionDef):
                function = up.name
            up = parents.get(up)
        found.append(f"{path}::{function}::{name}:{node.lineno}")
    return found


def hidden_imports(source: str, path: str) -> list[str]:
    """Imports that would let a checked call slip past ``unlimited``: requests, aliases, bare names."""
    guarded = {name for name, (_, module) in BLOCKING.items() if module is not None}
    hidden = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "requests" or (alias.name in NO_ALIAS and alias.asname):
                    hidden.append(f"{path}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = {a.name for a in node.names}
            renamed = any(a.asname and a.asname != a.name for a in node.names)
            if (
                node.module.split(".")[0] == "requests"
                or (node.module in NO_ALIAS and "*" in names)
                or (node.module == "subprocess" and names & guarded)
                or (node.module in NO_ALIAS and renamed)
            ):
                hidden.append(f"{path}: from {node.module} import {sorted(names)}")
    return hidden


def _files() -> list[tuple[str, str]]:
    return [
        (file.relative_to(ROOT).as_posix(), file.read_text("utf-8"))
        for source_dir in SOURCES
        for file in sorted((ROOT / source_dir).rglob("*.py"))
    ]


def test_every_blocking_network_or_cli_call_has_a_time_limit() -> None:
    missing = [
        hit for rel, text in _files() for hit in unlimited(text, rel) if hit.rsplit(":", 1)[0] not in EXEMPT
    ]
    assert missing == [], "ohne Zeitgrenze (timeout=…, sonst EXEMPT mit Grund):\n" + "\n".join(missing)


def test_no_checked_call_can_hide_behind_an_alias_or_requests() -> None:
    assert [hit for rel, text in _files() for hit in hidden_imports(text, rel)] == []


def test_the_check_itself_finds_every_bypass_and_accepts_the_limited_ones() -> None:
    sample = (
        "import asyncio, smtplib, socket, subprocess, urllib.request\n"
        "def bad(p):\n"
        "    subprocess.run(['x'])\n"
        "    urllib.request.urlopen('u', None)\n"
        "    p.communicate(b'in')\n"
        "    socket.create_connection(('h', 80))\n"
        "    subprocess.run(['x'], timeout=None)\n"
        "    subprocess.run(['x'], **opts)\n"
        "    p.communicate(None, None)\n"
        "    smtplib.SMTP('h', 25, 'localhost')\n"
        "    urllib.request.urlopen('u', None, *())\n"
        "    subprocess.getoutput('x')\n"
        "    urllib.request.urlretrieve('u')\n"
        "async def wrapped(p):\n"
        "    await asyncio.wait_for(p.communicate(), 3)\n"
        "    await asyncio.wait_for(subprocess.run(['x']), 3)\n"
        "def good(p):\n"
        "    subprocess.run(['x'], timeout=3)\n"
        "    urllib.request.urlopen('u', None, 5)\n"
        "    p.communicate(b'in', 5)\n"
        "    smtplib.SMTP('h', 25, 'localhost', 10)\n"
        "def other(d):\n"
        "    d.get('key')\n"
    )
    assert [hit.rsplit("::", 1)[1] for hit in unlimited(sample, "x.py")] == [
        "run:3", "urlopen:4", "communicate:5", "create_connection:6", "run:7", "run:8", "communicate:9",
        "SMTP:10", "urlopen:11", "getoutput:12", "urlretrieve:13", "communicate:15", "run:16",
    ]  # fmt: skip
    sneaky = (
        "import requests.sessions\nfrom requests.sessions import Session\nimport subprocess as sp\n"
        "from socket import create_connection as connect\nfrom subprocess import run\n"
        "from subprocess import *\nfrom socket import create_connection\nimport urllib.request\n"
    )
    assert len(hidden_imports(sneaky, "x.py")) == 6  # the last two lines are fine
    assert set(EXEMPT) and all(reason.strip() for reason in EXEMPT.values())
