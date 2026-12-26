"""M5a device enrollment (PLAN §12): one-time token bound to the Tailscale node, rotating tokens, revoke."""

from __future__ import annotations

import pytest
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry, EnrollmentError

from .conftest import FakeClock

PC = "node-pc-noah"
OTHER = "node-somebody-else"


def _registry(clock: FakeClock) -> tuple[DeviceRegistry, Database]:
    db = Database()
    return DeviceRegistry(db, clock=clock), db


def test_enrolled_device_authenticates_only_from_its_own_node(clock: FakeClock) -> None:
    reg, _ = _registry(clock)
    creds = reg.enroll(reg.issue_enrollment("desktop-noah", PC), peer_node=PC)
    assert creds.device_id == "desktop-noah"
    assert reg.authenticate("desktop-noah", creds.token, PC)
    assert not reg.authenticate("desktop-noah", creds.token, OTHER)  # a copied token is useless elsewhere
    assert not reg.authenticate("desktop-noah", "falsch", PC)
    assert not reg.authenticate("unbekannt", creds.token, PC)


def test_a_copied_enrollment_code_does_not_work_on_another_device(clock: FakeClock) -> None:
    reg, _ = _registry(clock)
    code = reg.issue_enrollment("desktop-noah", PC)
    with pytest.raises(EnrollmentError, match="anderen Gerät"):
        reg.enroll(code, peer_node=OTHER)
    assert reg.enroll(code, peer_node=PC).device_id == "desktop-noah"  # the real device still can


def test_an_enrollment_code_works_once_and_for_ten_minutes(clock: FakeClock) -> None:
    reg, _ = _registry(clock)
    code = reg.issue_enrollment("desktop-noah", PC)
    reg.enroll(code, peer_node=PC)
    with pytest.raises(EnrollmentError, match="schon benutzt"):
        reg.enroll(code, peer_node=PC)
    late = reg.issue_enrollment("desktop-noah", PC)
    clock.advance(minutes=10, seconds=1)
    with pytest.raises(EnrollmentError, match="abgelaufen"):
        reg.enroll(late, peer_node=PC)
    with pytest.raises(EnrollmentError, match="unbekannt"):
        reg.enroll("ausgedacht", peer_node=PC)


def test_rotation_keeps_the_old_token_for_the_overlap_only(clock: FakeClock) -> None:
    reg, _ = _registry(clock)
    old = reg.enroll(reg.issue_enrollment("desktop-noah", PC), PC).token
    new = reg.rotate("desktop-noah").token
    assert reg.authenticate("desktop-noah", new, PC)
    assert reg.authenticate("desktop-noah", old, PC)  # a reconnect mid-rotation still gets in
    clock.advance(minutes=10, seconds=1)
    assert not reg.authenticate("desktop-noah", old, PC)
    assert reg.authenticate("desktop-noah", new, PC)


def test_revoke_is_immediate_and_final_until_a_new_enrollment(clock: FakeClock) -> None:
    reg, _ = _registry(clock)
    token = reg.enroll(reg.issue_enrollment("desktop-noah", PC), PC).token
    rotated = reg.rotate("desktop-noah").token
    assert reg.revoke("desktop-noah")
    assert not reg.authenticate("desktop-noah", rotated, PC)
    assert not reg.authenticate("desktop-noah", token, PC)  # the overlap token dies too
    assert not reg.revoke("desktop-noah")  # already revoked
    with pytest.raises(EnrollmentError):
        reg.rotate("desktop-noah")
    fresh = reg.enroll(reg.issue_enrollment("desktop-noah", PC), PC).token
    assert reg.authenticate("desktop-noah", fresh, PC)
    assert not reg.authenticate("desktop-noah", rotated, PC)


def test_no_plaintext_token_is_stored(clock: FakeClock) -> None:
    reg, db = _registry(clock)
    code = reg.issue_enrollment("desktop-noah", PC)
    token = reg.enroll(code, PC).token
    dump = "\n".join(
        str(tuple(row)) for t in ("enrollments", "devices") for row in db.query(f"SELECT * FROM {t}")
    )
    assert code not in dump and token not in dump


def test_a_code_issued_before_a_revoke_cannot_bring_the_device_back(clock: FakeClock) -> None:
    """Codex review 2026-09-24: an unused older code re-enrolled a revoked device within ten minutes."""
    registry = DeviceRegistry(Database(), clock=clock)
    registry.enroll(registry.issue_enrollment("desktop-noah", "node-pc"), "node-pc")
    spare = registry.issue_enrollment("desktop-noah", "node-pc")  # issued, never used
    assert registry.revoke("desktop-noah")
    with pytest.raises(EnrollmentError):
        registry.enroll(spare, "node-pc")


def test_only_the_newest_enrollment_code_of_a_device_works(clock: FakeClock) -> None:
    registry = DeviceRegistry(Database(), clock=clock)
    old = registry.issue_enrollment("desktop-noah", "node-pc")
    new = registry.issue_enrollment("desktop-noah", "node-pc")
    with pytest.raises(EnrollmentError):
        registry.enroll(old, "node-pc")
    assert registry.enroll(new, "node-pc").device_id == "desktop-noah"
