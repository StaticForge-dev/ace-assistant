from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools import ToolEnv, load_apps_config
from ace_kernel import Kernel, build_kernel
from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[3] / "config"


@pytest.fixture
def apps_config() -> dict[str, Any]:
    return load_apps_config(CONFIG / "apps.yaml")


@pytest.fixture
def registry() -> ToolRegistry:
    return ToolRegistry()


@pytest.fixture
def kernel(registry: ToolRegistry, tmp_path: Path) -> Kernel:
    """Real policy.yaml, in-memory state, home = tmp_path."""
    return build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="desktop-uia-test",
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
    def _call(name: str, **args: Any) -> Outcome:
        return kernel.executor.execute(name, args, ctx)

    return _call
