"""PLAN §13 Policy-Epoch: autonomous changes run only with a fresh, signed authorization from the core;
Noah's live actions never wait for it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from ace_kernel.connectors import public_key_of
from ace_kernel.epoch import MAX_AGE, EpochGate, policy_hash, sign_epoch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

NOW = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)
POLICY = "a" * 64


def _key() -> bytes:
    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )


KEY = _key()


def _gate(clock: dict) -> EpochGate:
    return EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: clock["t"])


AUTO = {"live": False, "actor": "system", "mutating": True}


def test_without_an_epoch_autonomous_changes_pause_but_noah_and_reads_run() -> None:
    gate = _gate({"t": NOW})
    assert "Core nicht erreichbar" in gate.blocks(**AUTO)
    assert gate.blocks(live=True, actor="noah", mutating=True) is None
    assert gate.blocks(live=False, actor="system", mutating=False) is None  # reading never waits
    assert gate.blocks(live=True, actor="system", mutating=True) is not None


def test_a_fresh_signed_epoch_lets_them_run_until_it_is_too_old() -> None:
    clock = {"t": NOW}
    gate = _gate(clock)
    assert gate.accept(sign_epoch(KEY, 1, POLICY, False, NOW))
    assert gate.blocks(**AUTO) is None
    clock["t"] = NOW + MAX_AGE + timedelta(seconds=1)
    assert "zu alt" in gate.blocks(**AUTO)


@pytest.mark.parametrize(
    ("signed", "why"),
    [(lambda: sign_epoch(_key(), 1, POLICY, False, NOW), "foreign key"),
     (lambda: {**sign_epoch(KEY, 1, POLICY, False, NOW), "epoch": 2}, "changed after signing"),
     (lambda: sign_epoch(KEY, 1, POLICY, False, NOW + timedelta(minutes=5)), "from the future"),
     (lambda: sign_epoch(KEY, -1, POLICY, False, NOW), "negative"),
     (lambda: {"kind": "budget_status", "state": "ok", "issued_at": NOW.isoformat(), "sig": "0"}, "kind"),
     (lambda: "kaputt", "not a dict")],
)  # fmt: skip
def test_only_the_cores_own_valid_statement_counts(signed, why: str) -> None:  # noqa: ANN001
    gate = _gate({"t": NOW})
    assert not gate.accept(signed()), why
    assert gate.blocks(**AUTO) is not None


def test_epochs_only_go_up() -> None:
    clock = {"t": NOW}
    gate = _gate(clock)
    assert gate.accept(sign_epoch(KEY, 5, POLICY, False, NOW))
    assert not gate.accept(sign_epoch(KEY, 4, POLICY, False, NOW + timedelta(seconds=30)))  # older number
    assert not gate.accept(sign_epoch(KEY, 5, POLICY, False, NOW))  # replay
    clock["t"] = NOW + MAX_AGE + timedelta(seconds=1)
    assert gate.blocks(**AUTO) is not None  # an old replay cannot refresh it


def test_a_stopped_core_or_another_policy_pauses_them() -> None:
    gate = _gate({"t": NOW})
    assert gate.accept(sign_epoch(KEY, 1, POLICY, True, NOW))
    assert "Not-Aus" in gate.blocks(**AUTO)
    assert gate.accept(sign_epoch(KEY, 2, "b" * 64, False, NOW + timedelta(seconds=1)))
    assert "weicht ab" in gate.blocks(**AUTO)
    assert gate.blocks(live=True, actor="noah", mutating=True) is None


def test_policy_hash_is_the_file_bytes_whatever_the_line_endings(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    for raw in (b"x: 1\n", b"x: 1\r\n"):  # the PC's checkout has CRLF, the server's copy LF
        path.write_bytes(raw)
        assert policy_hash(path) == "d09edadd173a8bbc233d47dcafc30cc876af2fb569812f2bbe0e92a1905bbce8"
    path.write_bytes(b"x: 2\n")
    assert policy_hash(path) != "d09edadd173a8bbc233d47dcafc30cc876af2fb569812f2bbe0e92a1905bbce8"


# --- wired into the executor and the desktop -------------------------------------------------------


def test_the_executor_pauses_autonomous_mutations_only(tmp_path: Path) -> None:
    from ace_desktop import assistant
    from ace_kernel.taint import ExecContext

    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    kernel.executor.epoch = _gate({"t": NOW})
    auto = ExecContext(actor="system", host="desktop", live=False)
    out = kernel.executor.execute("notes.add", {"text": "autonom"}, auto)
    assert out.status == "error" and out.error["code"] == "CORE_OFFLINE"
    noah = ExecContext(actor="noah", host="desktop")
    assert kernel.executor.execute("notes.add", {"text": "von Noah"}, noah).ok
    assert kernel.executor.execute("time.now", {}, auto).ok  # reading never waits


def test_the_desktop_switches_the_gate_on_only_when_enrolled(tmp_path: Path) -> None:
    from ace_desktop import assistant

    config = Path(__file__).resolve().parents[2] / "config"
    assert assistant.epoch_gate(tmp_path, config) is None  # not enrolled: Ace as today
    (tmp_path / "link.json").write_text(json.dumps({"core_url": "https://100.1.1.1:8770"}), "utf-8")
    keyless = assistant.epoch_gate(tmp_path, config)  # enrolled, but no key yet: paused, never free (Codex)
    assert keyless is not None and keyless.blocks(**AUTO) is not None
    (tmp_path / "link.json").write_text("{kaputt", "utf-8")
    unreadable = assistant.epoch_gate(tmp_path, config)
    assert unreadable is not None and unreadable.blocks(**AUTO) is not None
    link = {"core_url": "https://100.1.1.1:8770", "core_signing_key": public_key_of(KEY).hex()}
    (tmp_path / "link.json").write_text(json.dumps(link), "utf-8")
    gate = assistant.epoch_gate(tmp_path, config)
    assert gate is not None and gate.blocks(**AUTO) is not None
    assert gate.accept(sign_epoch(KEY, 1, policy_hash(config / "policy.yaml"), False, datetime.now(UTC)))
    assert gate.blocks(**AUTO) is None
    (tmp_path / "link.json").write_text(json.dumps({**link, "core_signing_key": "kaputt"}), "utf-8")
    broken = assistant.epoch_gate(tmp_path, config)
    assert broken is not None  # a broken key never means "run free"
    assert not broken.accept(
        sign_epoch(KEY, 1, policy_hash(config / "policy.yaml"), False, datetime.now(UTC))
    )
    assert broken.blocks(**AUTO) is not None


def test_planned_posts_wait_for_the_core() -> None:
    from ace_desktop import services
    from ace_kernel.killswitch import KillSwitch

    gate = _gate({"t": NOW})
    clock = services.PostClock(SimpleNamespace(), [], killswitch=KillSwitch(), epoch=gate)
    assert clock._may_post() is False  # noqa: SLF001
    gate.accept(sign_epoch(KEY, 1, POLICY, False, NOW))
    assert clock._may_post() is True  # noqa: SLF001
    assert services.PostClock(SimpleNamespace(), [], killswitch=KillSwitch())._may_post() is True  # noqa: SLF001


def test_an_automatic_mail_reply_goes_back_to_noah_without_the_core() -> None:
    from ace_desktop.mail_desk import MailDesk

    gate = _gate({"t": NOW})
    policy = SimpleNamespace(  # Codex 17.07: the reply's own rule + taint opt-in are rechecked too
        rule_for=lambda key: ("auto", key), config=SimpleNamespace(taint_bound_tools={"mail.reply"})
    )
    desk = SimpleNamespace(
        kernel=SimpleNamespace(executor=SimpleNamespace(epoch=gate), policy=policy), reply_risk=lambda a: None
    )
    out = SimpleNamespace(inbound_id="m1", to_addr="kunde@firma.test", body="Danke!")
    assert MailDesk.still_automatic(desk, out) is False
    gate.accept(sign_epoch(KEY, 1, POLICY, False, NOW))
    assert MailDesk.still_automatic(desk, out) is True


def test_after_a_restart_no_old_statement_counts(tmp_path: Path) -> None:
    """Codex review: the highest epoch is remembered — a captured, still fresh "ok" is refused after a
    restart, and after a restart nothing runs until the core sends a NEWER epoch."""
    state = tmp_path / "epoch_state.json"
    old_ok = sign_epoch(KEY, 7, POLICY, False, NOW)
    first = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW, state=state)
    assert first.accept(old_ok)
    assert first.accept(sign_epoch(KEY, 8, POLICY, True, NOW + timedelta(seconds=10)))  # the core stopped
    restarted = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW, state=state)
    assert restarted.blocks(**AUTO) is not None
    assert not restarted.accept(old_ok)  # the replayed "ok" from before the stop
    assert restarted.blocks(**AUTO) is not None
    assert restarted.accept(sign_epoch(KEY, 9, POLICY, False, NOW + timedelta(seconds=20)))
    assert restarted.blocks(**AUTO) is None


def test_a_broken_memory_refuses_everything(tmp_path: Path) -> None:
    state = tmp_path / "epoch_state.json"
    state.write_text("kaputt", "utf-8")
    gate = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW, state=state)
    assert not gate.accept(sign_epoch(KEY, 10**6, POLICY, False, NOW))
    assert gate.blocks(**AUTO) is not None


def test_a_clock_set_back_cannot_stretch_the_authorization() -> None:
    """Codex review: validity also runs on a monotonic clock — wall time frozen or set back does not help."""
    mono = {"t": 1000.0}
    gate = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW,
                     monotonic=lambda: mono["t"])  # fmt: skip
    assert gate.accept(sign_epoch(KEY, 1, POLICY, False, NOW))
    assert gate.blocks(**AUTO) is None
    mono["t"] += MAX_AGE.total_seconds() + 1  # wall clock still says NOW
    assert "zu alt" in gate.blocks(**AUTO)


def test_a_statement_that_is_already_too_old_is_refused() -> None:
    gate = _gate({"t": NOW})
    assert not gate.accept(sign_epoch(KEY, 1, POLICY, False, NOW - MAX_AGE - timedelta(seconds=1)))


def test_a_failed_save_closes_the_gate_even_over_an_earlier_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex round 2: a stop that cannot be remembered must not leave the previous "ok" standing."""
    gate = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW,
                     state=tmp_path / "epoch_state.json")  # fmt: skip
    assert gate.accept(sign_epoch(KEY, 1, POLICY, False, NOW))
    assert gate.blocks(**AUTO) is None

    def full(*_a: object, **_k: object) -> None:
        raise OSError("Platte voll")

    monkeypatch.setattr(gate, "_save", full)
    assert not gate.accept(sign_epoch(KEY, 2, POLICY, True, NOW + timedelta(seconds=5)))
    assert "defekt" in gate.blocks(**AUTO)
    monkeypatch.undo()
    assert not gate.accept(sign_epoch(KEY, 3, POLICY, False, NOW + timedelta(seconds=9)))  # latched
    assert gate.blocks(live=True, actor="noah", mutating=True) is None


def test_a_broken_memory_refuses_even_huge_epochs(tmp_path: Path) -> None:
    state = tmp_path / "epoch_state.json"
    state.write_text("kaputt", "utf-8")
    gate = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW, state=state)
    assert not gate.accept(sign_epoch(KEY, 2**63, POLICY, False, NOW))
    assert "defekt" in gate.blocks(**AUTO)


def test_the_state_file_names_the_servers_policy_for_the_doctor(tmp_path: Path) -> None:
    """23.11.: a policy mismatch paused everything for a day while ``ace doctor`` said „ok“ — the state file
    now carries the policy the core signed (the gate never trusts it back, a restart still waits)."""
    state = tmp_path / "epoch_state.json"
    gate = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW, state=state)
    assert gate.accept(sign_epoch(KEY, 3, "andere-policy", False, NOW))
    assert json.loads(state.read_text("utf-8"))["policy"] == "andere-policy"
    restarted = EpochGate(public_key=public_key_of(KEY), own_policy=POLICY, clock=lambda: NOW, state=state)
    assert restarted.blocks(**AUTO) is not None
