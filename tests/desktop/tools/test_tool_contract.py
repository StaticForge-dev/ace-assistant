"""All workstream-B tools together: names, policy keys, path_args — the contract the lead wires up."""

from __future__ import annotations

from ace_desktop.tools import ToolEnv, apps, files, media, shell, windows
from ace_desktop.tools.apps import AppIndex
from ace_kernel import Kernel
from ace_kernel.tools import ToolRegistry

EXPECTED = {
    "apps.open": "apps.open",
    "apps.list": "apps.list",
    "window.list": "window.list",
    "window.place": "window.place",
    "window.focus": "window.focus",
    "window.minimize": "window.minimize",
    "window.minimize_all": "window.minimize_all",
    "window.maximize": "window.maximize",
    "window.restore": "window.restore",
    "media.app_volume": "media.app_volume",
    "window.close": "window.close",
    "window.close_tabs": "window.close",
    "files.read": "files.read",
    "files.list": "files.read",
    "files.write": "files.write",
    "files.append": "files.write",
    "files.undo": "files.write",
    "files.trash": "files.delete",
    "shell.run": "shell.run",
    "media.volume_set": "media.volume_set",
    "media.volume_step": "media.volume_step",
    "media.mute": "media.mute",
    "media.control": "media.control",
}
READONLY = {"apps.list", "window.list", "files.read", "files.list"}


def _register_all(registry: ToolRegistry, env: ToolEnv) -> None:
    index = AppIndex(
        env.apps_config, start_apps=lambda: [], shortcut_roots=lambda: [], launcher=lambda f, p: None
    )
    apps.register(registry, env, index=index)
    windows.register(registry, env)
    files.register(registry, env)
    shell.register(registry, env)
    media.register(registry, env, audio=None, press=lambda vk, n: None)


def test_every_tool_hits_a_specific_policy_rule(registry: ToolRegistry, env: ToolEnv, kernel: Kernel) -> None:
    _register_all(registry, env)
    assert {spec.name: spec.key for spec in registry.all()} == EXPECTED
    for spec in registry.all():
        if spec.domain == "shell":
            continue  # policy.decide re-keys shell calls to shell.<known|unknown|destructive|…>
        decision, rule = kernel.policy.rule_for(spec.key)
        wanted = "ask" if spec.name == "files.trash" else "auto"
        assert rule != "default" and decision == wanted, (spec.name, rule, decision)
    assert {s.name for s in registry.all() if s.readonly} == READONLY


def test_file_tools_declare_their_path_argument(registry: ToolRegistry, env: ToolEnv) -> None:
    _register_all(registry, env)
    for spec in registry.all():
        assert spec.path_args == (("path",) if spec.domain == "files" else ()), spec.name
        assert spec.description, spec.name
