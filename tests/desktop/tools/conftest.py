from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import ToolEnv, load_apps_config
from ace_kernel import Kernel, build_kernel
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[3] / "config"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="real Windows desktop needed")
live_desktop = pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("ACE_LIVE_DESKTOP") != "1",
    reason="set ACE_LIVE_DESKTOP=1 to run tests that open a browser window",
)


@pytest.fixture
def apps_config() -> dict[str, Any]:
    return load_apps_config(CONFIG / "apps.yaml")


@pytest.fixture
def registry() -> ToolRegistry:
    return ToolRegistry()


@pytest.fixture
def kernel(registry: ToolRegistry, tmp_path: Path) -> Kernel:
    """Real policy.yaml, home = tmp_path (so ``~\\.ssh`` etc. resolve inside the sandbox)."""
    return build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="desktop-tools-test",
        registry=registry,
        home=tmp_path,
    )


@pytest.fixture
def env(kernel: Kernel, tmp_path: Path, apps_config: dict[str, Any]) -> ToolEnv:
    return ToolEnv(
        policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, apps_config=apps_config
    )


@pytest.fixture
def ctx() -> ExecContext:
    context = ExecContext(actor="noah", host="desktop")
    context.add_provenance("noah")
    return context


@pytest.fixture
def call(kernel: Kernel, ctx: ExecContext) -> Callable[..., Outcome]:
    """Run a tool through the one execution path (policy → kill switch → audit → tool)."""

    def _call(name: str, **args: Any) -> Outcome:
        return kernel.executor.execute(name, args, ctx)

    return _call


@pytest.fixture
def spawned() -> Iterator[list[subprocess.Popen[bytes] | int]]:
    """Processes/PIDs a test started. Whatever is still alive afterwards is killed — by PID, never by name."""
    started: list[subprocess.Popen[bytes] | int] = []
    yield started
    for item in started:
        try:
            if isinstance(item, subprocess.Popen):
                if item.poll() is None:
                    item.kill()
            else:
                os.kill(item, 9)
        except OSError:
            pass
