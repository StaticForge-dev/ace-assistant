from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_kernel import Kernel, build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "config"


class FakeClock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def calls() -> list[tuple[Any, ...]]:
    return []


@pytest.fixture
def registry(calls: list[tuple[Any, ...]]) -> ToolRegistry:
    reg = ToolRegistry()

    @reg.tool(domain="files", operation="write", mutating=True, path_args=("path",))
    def write(path: str, text: str) -> str:
        calls.append(("files.write", path))
        # Safety net: if a policy bug ever lets a write through, the test fails on `calls` — but the
        # real checkout (config, .env) is never touched.
        if Path(path).resolve().is_relative_to(REPO.resolve()):
            raise PermissionError("Test-Werkzeug schreibt nie ins Repo")
        Path(path).write_text(text, "utf-8")
        return "geschrieben"

    @reg.tool(domain="files", operation="read", mutating=False, path_args=("path",))
    def read(path: str) -> str:
        calls.append(("files.read", path))
        return Path(path).read_text("utf-8")

    @reg.tool(domain="credentials", operation="enter_password", mutating=True)
    def enter_password(field: str, value: str) -> str:
        calls.append(("credentials.enter_password", field))
        return "eingegeben"

    @reg.tool(domain="payment", operation="purchase", mutating=True, target="core")
    def purchase(item: str, price_eur: int) -> str:
        calls.append(("payment.purchase", item, price_eur))
        return "gekauft"

    @reg.tool(domain="shell", operation="run", mutating=True)
    def run(command: str) -> str:
        calls.append(("shell.run", command))
        return "ausgeführt"

    return reg


@pytest.fixture
def kernel(registry: ToolRegistry, clock: FakeClock, tmp_path: Path) -> Kernel:
    return build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="desktop-test",
        registry=registry,
        clock=clock,
        home=tmp_path,
    )


@pytest.fixture
def ctx() -> ExecContext:
    context = ExecContext(actor="noah")
    context.add_provenance("noah", ts="2026-09-14T12:00:00.000Z")
    return context


@pytest.fixture
def approve(kernel: Kernel) -> Callable[[dict[str, Any]], None]:
    def _approve(request: dict[str, Any]) -> None:
        kernel.approvals.decide(
            approval_id=request["id"],
            decision="approved",
            decided_by="noah",
            nonce=request["nonce"],
            channel="hud",
        )

    return _approve
