"""PLAN §13 / M5d: Noah sees whether autonomous changes run, and why not."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_desktop.core_status import SERVER_UPDATE, status

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)


class Gate:
    def __init__(self, reason: str | None) -> None:
        self.reason = reason

    def blocks(self, *, live: bool, actor: str, mutating: bool) -> str | None:
        assert (live, actor, mutating) == (False, "system", True)
        return self.reason


def _enrolled(data: Path, *, epoch: int | None = 7, minutes_ago: int = 1) -> None:
    (data / "link.json").write_text(json.dumps({"core_url": "https://100.1.1.1:8770"}), "utf-8")
    if epoch is not None:
        issued = (NOW - timedelta(minutes=minutes_ago)).isoformat()
        (data / "epoch_state.json").write_text(json.dumps({"epoch": epoch, "issued_at": issued}), "utf-8")


def test_not_enrolled_is_plain_pc_mode(tmp_path: Path) -> None:
    line = status(tmp_path, None, now=NOW)
    assert line.tone == "neutral" and "nicht angemeldet" in line.detail


def test_enrolled_but_not_restarted_says_so(tmp_path: Path) -> None:
    _enrolled(tmp_path)
    assert status(tmp_path, None, now=NOW).label == "neu starten"


def test_a_fresh_authorization_is_ok_with_number_and_age(tmp_path: Path) -> None:
    _enrolled(tmp_path, epoch=42, minutes_ago=3)
    line = status(tmp_path, Gate(None), now=NOW)
    assert (line.tone, line.label) == ("ok", "ok") and "Nr. 42 vor 3 min" in line.detail


def test_a_policy_mismatch_tells_how_to_update_the_server(tmp_path: Path) -> None:
    _enrolled(tmp_path)
    reason = "Policy-Stand von PC und Core weicht ab — selbstständige Änderungen pausieren"
    line = status(tmp_path, Gate(reason), now=NOW)
    assert line.label == "Pause" and SERVER_UPDATE in line.detail and "Nr. 7" in line.detail


def test_an_unreachable_core_points_at_the_connection(tmp_path: Path) -> None:
    _enrolled(tmp_path, epoch=None)
    line = status(tmp_path, Gate("Core nicht erreichbar — …"), now=NOW)
    assert line.label == "Pause" and "Tailscale" in line.detail and "noch keine Freigabe" in line.detail


def test_doctor_judges_by_the_files_only_and_never_claims_live_state(tmp_path: Path) -> None:
    _enrolled(tmp_path, minutes_ago=2)
    fresh = status(tmp_path, now=NOW, running=False)
    assert (fresh.tone, fresh.label) == ("ok", "frisch") and "verbunden" not in fresh.detail
    _enrolled(tmp_path, minutes_ago=11)  # older than the gate's 10 minutes
    assert status(tmp_path, now=NOW, running=False).label == "alt"
    _enrolled(tmp_path, minutes_ago=-30)  # from the future: a clock set back, or an odd file
    future = status(tmp_path, now=NOW, running=False)
    assert future.label == "alt" and "Zukunft" in future.detail
    (tmp_path / "epoch_state.json").write_text("{kaputt", "utf-8")
    assert status(tmp_path, now=NOW, running=False).label == "alt"


def test_the_running_gate_wins_even_without_link_json(tmp_path: Path) -> None:
    line = status(tmp_path, Gate("Core nicht erreichbar — …"), now=NOW)  # link.json gone after the start
    assert line.label == "Pause" and "link.json fehlt" in line.detail


def test_a_time_without_zone_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        status(tmp_path, now=datetime(2026, 10, 18, 12, 0))


def test_the_real_gates_policy_reason_gets_the_update_hint(tmp_path: Path) -> None:
    from ace_kernel.connectors import public_key_of
    from ace_kernel.epoch import EpochGate, sign_epoch
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    gate = EpochGate(public_key=public_key_of(key), own_policy="a" * 64, clock=lambda: NOW)
    assert gate.accept(sign_epoch(key, 1, "b" * 64, False, NOW))  # the server runs another policy.yaml
    _enrolled(tmp_path)
    assert SERVER_UPDATE in status(tmp_path, gate, now=NOW).detail


def test_doctor_shows_the_file_state_and_points_to_the_live_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop import doctor, paths

    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    (finding,) = doctor.check_core()
    assert finding.status == doctor.OK and "nicht angemeldet" in finding.text and "System" in finding.hint
    assert "Ace arbeitet nur auf dem PC" not in finding.text  # no claim about the running Ace
    _enrolled(tmp_path)
    state = {"epoch": 7, "issued_at": "2999-01-01T00:00:00+00:00"}  # doctor uses the real clock: far future
    (tmp_path / "epoch_state.json").write_text(json.dumps(state), "utf-8")
    (future,) = doctor.check_core()
    assert future.status == doctor.WARN and "Zukunft" in future.text and len(future.text) <= 160


def test_doctor_sees_a_policy_the_server_signed_differently(tmp_path: Path) -> None:
    """23.11.: fresh statements, but for another policy.yaml → everything autonomous paused while the doctor
    said „ok“. The state file now names the server's policy; the doctor compares it with the PC's."""
    _enrolled(tmp_path, epoch=9)
    state = json.loads((tmp_path / "epoch_state.json").read_text("utf-8"))
    (tmp_path / "epoch_state.json").write_text(json.dumps(state | {"policy": "server"}), "utf-8")
    line = status(tmp_path, running=False, now=NOW, own_policy="pc")
    assert line.label == "Pause" and SERVER_UPDATE in line.detail and "Nr. 9" in line.detail
    assert status(tmp_path, running=False, now=NOW, own_policy="server").label == "frisch"
    assert status(tmp_path, running=False, now=NOW).label == "frisch"  # no own hash: no claim
