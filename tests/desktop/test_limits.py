"""PLAN §7 subscription watch: only the CLI's own error text counts; reset only when the CLI names one."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ace_desktop.limits import LimitWatch

NOW = datetime(2026, 10, 12, 18, 0, tzinfo=UTC)  # 20:00 Berlin


def watch() -> LimitWatch:
    return LimitWatch(clock=lambda: NOW)


def test_a_limit_with_a_named_reset_time_shows_when_it_comes_back() -> None:
    w = watch()
    w.note_cli(
        "claude", 1, "", "Claude AI usage limit reached. Your limit will reset at 10pm (Europe/Berlin)."
    )
    assert w.summary()["claude"] == {"state": "limit", "seen": "20:00", "until": "22:00"}


def test_json_is_error_epoch_and_relative_forms() -> None:
    w = watch()
    epoch = int(datetime(2026, 10, 12, 22, tzinfo=UTC).timestamp())  # 00:00 Berlin
    w.note_cli(
        "claude", 0, json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{epoch}"})
    )
    assert w.summary()["claude"]["state"] == "limit" and w.summary()["claude"]["until"] == "00:00"
    w.note_cli("codex", 1, "", "You've hit your usage limit. Try again in 2 hours.")
    assert w.summary()["codex"] == {"state": "limit", "seen": "20:00", "until": "22:00"}


def test_the_model_s_normal_answer_never_counts() -> None:
    w = watch()
    w.note_cli(
        "claude", 0, json.dumps({"is_error": False, "result": "Die usage limit von Shopify ist 40/s."})
    )
    assert w.summary()["claude"]["state"] == "ok"
    w.note_cli("claude", 0, "Antwort über rate limits und 429-Fehler")
    assert w.summary()["claude"]["state"] == "ok"


def test_login_problems_and_unknown_failures() -> None:
    w = watch()
    w.note_cli("claude", 1, "", "OAuth session expired. Please run /login")
    assert w.summary()["claude"]["state"] == "login"
    w.note_cli("claude", 1, "", "irgendein anderer Fehler")  # tells nothing about the subscription
    assert w.summary()["claude"]["state"] == "login"
    w.note_cli("claude", 0, "{}")
    assert w.summary()["claude"]["state"] == "ok"
    assert w.summary()["codex"] == {"state": "unknown", "seen": None, "until": None}


def test_a_limit_without_a_reset_time_says_since_when_and_past_the_reset_is_unknown() -> None:
    clock = {"now": NOW}
    w = LimitWatch(clock=lambda: clock["now"])
    w.note_cli("claude", 1, "", "Rate limit exceeded")
    assert w.summary()["claude"] == {"state": "limit", "seen": "20:00", "until": None}
    w.note_cli("claude", 1, "", "usage limit reached, resets in 30 min")
    clock["now"] = NOW.replace(hour=19)
    assert w.summary()["claude"]["state"] == "unknown"  # the CLI's own reset time has passed


@pytest.mark.parametrize(
    ("text", "until"),
    [
        ("usage limit reached, resets at 10pm (Europe/Berlin)", "22:00"),
        ("usage limit reached, resets at 8pm UTC", "22:00"),
        ("usage limit reached, resets at 10pm", None),  # no zone named: no time promised
        ("usage limit reached. Try again in 2 hours 30 minutes", "22:30"),
        ("usage limit reached. Try again in 2h 30m", "22:30"),
        ("usage limit reached. Try again in 2 hours 30", None),  # an unreadable rest: no promise
        ("usage limit reached. presets at 10pm (Europe/Berlin)", None),
    ],
)
def test_reset_times_only_when_the_whole_expression_is_clear(text: str, until: str | None) -> None:
    w = watch()
    w.note_cli("claude", 1, "", text)
    assert w.summary()["claude"]["state"] == "limit" and w.summary()["claude"]["until"] == until


def test_an_explicit_json_error_never_clears_a_limit() -> None:
    w = watch()
    w.note_cli("claude", 1, "", "Rate limit exceeded")
    w.note_cli("claude", 0, json.dumps({"is_error": True, "result": "Service unavailable"}))
    assert w.summary()["claude"]["state"] == "limit"


# --- plan-audit 1.14: one shared limit + pause until the reset -------------------------------------------


def test_only_the_subscription_clis_are_limited() -> None:
    from ace_desktop.limits import provider_of

    assert provider_of(r"C:\Users\x\AppData\Roaming\npm\claude.cmd") == "claude"
    assert provider_of("/usr/bin/codex") == "codex"
    assert provider_of("git") is None and provider_of("python.exe") is None


def test_a_limit_pauses_background_runs_until_the_reset_or_a_cooldown() -> None:
    from datetime import timedelta

    from ace_desktop.limits import COOLDOWN

    clock = {"t": NOW}
    w = LimitWatch(clock=lambda: clock["t"])
    assert w.paused_until("claude") is None
    w.note_cli("claude", 1, "", "Claude usage limit reached|1792000000")  # names its reset (epoch)
    named = w.paused_until("claude")
    assert named is not None and named > NOW
    w.note_cli("codex", 1, "", "rate limit — please slow down")  # names none
    assert w.paused_until("codex") == NOW + COOLDOWN
    clock["t"] = NOW + COOLDOWN + timedelta(seconds=1)
    assert w.paused_until("codex") is None  # one run may find out now
    w.note_cli("claude", 0, '{"result": "ok"}')
    assert w.paused_until("claude") is None  # a successful run clears it


def test_the_slot_refuses_to_start_at_the_limit_and_says_until_when() -> None:
    from ace_desktop.limits import CliUnavailable, cli_slot

    w = watch()
    w.note_cli("claude", 1, "", "usage limit reached, resets at 10pm (Europe/Berlin)")
    with pytest.raises(CliUnavailable, match="Claude-Limit — weiter um 22:00"):
        with cli_slot("claude", watch=w):
            pass
    with cli_slot(None, watch=w):  # git, python …: not limited here
        pass


def test_at_most_two_runs_per_cli_at_once() -> None:
    import threading
    import time

    from ace_desktop.limits import CliUnavailable, cli_slot

    slots = {"claude": threading.BoundedSemaphore(2), "codex": threading.BoundedSemaphore(2)}
    inside: list[int] = []
    peak = {"n": 0}
    release = threading.Event()

    def job() -> None:
        with cli_slot("claude", watch=watch(), slots=slots):
            inside.append(1)
            peak["n"] = max(peak["n"], len(inside))
            release.wait(5)
            inside.pop()

    runners = [threading.Thread(target=job) for _ in range(2)]
    for t in runners:
        t.start()
    for _ in range(100):
        if len(inside) == 2:
            break
        time.sleep(0.01)
    with pytest.raises(CliUnavailable, match="ausgelastet"):  # a third one waits — here only briefly
        with cli_slot("claude", watch=watch(), slots=slots, wait_s=0.6):
            pass
    stop = {"go": True}
    with pytest.raises(CliUnavailable, match="Abgebrochen"):  # a stop while waiting ends the wait
        threading.Timer(0.2, lambda: stop.update(go=False)).start()
        with cli_slot("claude", lambda: stop["go"], watch=watch(), slots=slots, wait_s=10):
            pass
    with cli_slot("codex", watch=watch(), slots=slots, wait_s=0.6):  # the other CLI has its own slots
        pass
    release.set()
    for t in runners:
        t.join()
    assert peak["n"] == 2
    with cli_slot("claude", watch=watch(), slots=slots, wait_s=0.6):  # free again
        pass


def test_a_background_job_at_the_limit_never_starts_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from ace_desktop import brain_keeper, limits

    monkeypatch.setattr(limits.WATCH, "paused_until", lambda provider: NOW + timedelta(hours=2))

    def no_start(*args: object, **kwargs: object) -> object:
        raise AssertionError("the CLI must not start at its limit")

    monkeypatch.setattr(brain_keeper.subprocess, "Popen", no_start)
    researcher = brain_keeper.Researcher.__new__(brain_keeper.Researcher)
    researcher._runner = None  # noqa: SLF001 — the real path, not a test runner
    researcher._timeout = 5  # noqa: SLF001
    with pytest.raises(brain_keeper.BrainError, match="Claude-Limit"):
        researcher.run_cli(["claude", "-p"], "Hallo", lambda: True)


def test_the_connector_check_keeps_the_manifest_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from ace_desktop import limits
    from ace_desktop.connectors import desk as connector_desk

    monkeypatch.setattr(limits.WATCH, "paused_until", lambda provider: NOW + timedelta(hours=2))
    monkeypatch.setattr(connector_desk, "claude_path", lambda: "claude")
    me = connector_desk.ConnectorDesk.__new__(connector_desk.ConnectorDesk)
    with pytest.raises(connector_desk.ConnectorError, match="nach dem Reset"):
        me._probe_all()  # noqa: SLF001


# --- Codex round 1 on 1.14: limit while waiting, stop with a free slot, exactly one probe after a pause ---


def _slots() -> dict[str, object]:
    import threading

    return {"claude": threading.BoundedSemaphore(2), "codex": threading.BoundedSemaphore(2)}


def test_a_limit_noted_while_waiting_for_a_slot_ends_the_wait_at_once() -> None:
    import threading
    import time

    from ace_desktop.limits import CliUnavailable, cli_slot

    clock = {"t": NOW}
    w = LimitWatch(clock=lambda: clock["t"])
    slots = _slots()
    slots["claude"].acquire()
    slots["claude"].acquire()  # both slots busy
    threading.Timer(0.3, lambda: w.note_cli("claude", 1, "", "usage limit reached")).start()
    start = time.monotonic()
    with pytest.raises(CliUnavailable, match="Claude-Limit"):
        with cli_slot("claude", watch=w, slots=slots, wait_s=10):
            pass
    assert time.monotonic() - start < 2  # not the whole wait


def test_a_stop_counts_even_when_a_slot_is_free_at_once() -> None:
    from ace_desktop.limits import CliUnavailable, cli_slot

    slots = _slots()
    calls = {"n": 0}

    def go() -> bool:  # still „go“ while waiting, „stop“ right when the slot is there
        calls["n"] += 1
        return calls["n"] < 2

    with pytest.raises(CliUnavailable, match="Abgebrochen"):
        with cli_slot("claude", go, watch=watch(), slots=slots):
            raise AssertionError("the CLI must not start after a stop")
    assert slots["claude"].acquire(blocking=False) and slots["claude"].acquire(blocking=False)  # released


def test_after_the_cooldown_only_one_probe_runs_and_the_others_wait_for_its_answer() -> None:
    import threading
    import time
    from datetime import timedelta

    from ace_desktop.limits import COOLDOWN, CliUnavailable, cli_slot

    clock = {"t": NOW}
    w = LimitWatch(clock=lambda: clock["t"])
    w.note_cli("claude", 1, "", "rate limit — slow down")
    clock["t"] = NOW + COOLDOWN + timedelta(seconds=1)
    slots = _slots()
    order: list[str] = []
    probe_in = threading.Event()
    answer = threading.Event()

    def probe(outcome: str) -> None:
        with cli_slot("claude", watch=w, slots=slots, wait_s=5):
            order.append("probe")
            probe_in.set()
            answer.wait(5)
            if outcome == "ok":
                w.note_cli("claude", 0, '{"result": "ok"}')
            else:
                w.note_cli("claude", 1, "", "usage limit reached")

    first = threading.Thread(target=probe, args=("ok",))
    first.start()
    assert probe_in.wait(2)
    errors: list[str] = []

    def second() -> None:
        try:
            with cli_slot("claude", watch=w, slots=slots, wait_s=5):
                order.append("second")
        except CliUnavailable as exc:
            errors.append(str(exc))

    waiter = threading.Thread(target=second)
    waiter.start()
    time.sleep(0.8)
    assert order == ["probe"]  # a free slot, but the probe has not answered yet
    answer.set()
    first.join(5)
    waiter.join(5)
    assert order == ["probe", "second"] and not errors  # the probe said ok → the others run

    # the next pause: this time the probe meets the limit again → the waiting run gives up with the time
    w.note_cli("claude", 1, "", "rate limit — slow down")
    clock["t"] += COOLDOWN + timedelta(seconds=1)
    order.clear()
    probe_in.clear()
    answer.clear()
    first = threading.Thread(target=probe, args=("limit",))
    first.start()
    assert probe_in.wait(2)
    waiter = threading.Thread(target=second)
    waiter.start()
    time.sleep(0.8)
    answer.set()
    first.join(5)
    waiter.join(5)
    assert order == ["probe"] and errors and "Claude-Limit" in errors[0]


def test_a_probe_that_learned_nothing_hands_over_to_the_next_run() -> None:
    from datetime import timedelta

    from ace_desktop.limits import COOLDOWN

    clock = {"t": NOW}
    w = LimitWatch(clock=lambda: clock["t"])
    w.note_cli("codex", 1, "", "too many requests")
    clock["t"] = NOW + COOLDOWN + timedelta(seconds=1)
    verdict, token = w.claim("codex")
    assert verdict == "probe"
    assert w.claim("codex") == ("wait", None)
    w.note_cli("codex", 1, "", "segfault")  # some other failure: nothing learned
    w.end_probe("codex", token)
    assert w.claim("codex")[0] == "probe"  # the next run finds out


def test_the_connector_check_stops_completely_at_the_first_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time
    from pathlib import Path

    from ace_desktop.connectors import probe
    from ace_desktop.limits import CliUnavailable

    launched: list[str] = []  # probes that got as far as starting the CLI
    lock = threading.Lock()
    first = threading.Event()

    def fake(p: object, claude: str, workdir: Path, stop: threading.Event | None = None) -> object:
        assert stop is not None
        with lock:
            me_first = not first.is_set()
            first.set()
        if me_first:  # run_all sets the stop before this worker takes the next probe
            raise CliUnavailable("Claude-Limit — weiter um 22:00")
        if stop.is_set():  # cli_slot: no start after a stop
            raise CliUnavailable("Abgebrochen, bevor die CLI frei wurde.")
        launched.append(p.connector)  # type: ignore[attr-defined]
        for _ in range(100):  # a long-running probe (the caller must not wait for it)
            time.sleep(0.05)
        return object()

    monkeypatch.setattr(probe, "run_probe", fake)
    begin = time.monotonic()
    with pytest.raises(CliUnavailable, match="Claude-Limit"):
        probe.run_all("claude", Path("."))
    assert time.monotonic() - begin < 2  # did not wait for the 5-s probe
    time.sleep(0.3)
    assert len(launched) <= 1  # at most the one already running beside the first; nothing after the stop


def test_a_probe_that_hits_the_limit_itself_never_becomes_a_failed_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from pathlib import Path

    from ace_desktop import limits
    from ace_desktop.connectors import probe

    monkeypatch.setattr(limits, "WATCH", LimitWatch())
    monkeypatch.setattr(
        probe,
        "_call",
        lambda args, *a: subprocess.CompletedProcess(args, 1, "", "Claude AI usage limit reached"),
    )
    with pytest.raises(limits.CliUnavailable, match="Claude-Limit"):
        probe.run_probe(probe.PROBES[-1], "claude", Path("."))


# --- Codex round 2 on 1.14 ---------------------------------------------------------------------------------


def test_a_success_from_a_run_started_before_the_limit_never_clears_it() -> None:
    w = watch()
    before = w.generation("claude")  # run B starts
    w.note_cli("claude", 1, "", "usage limit reached")  # run A meets the limit meanwhile
    w.note_cli("claude", 0, '{"result": "ok"}', generation=before)  # B finishes fine — says nothing new
    assert w.summary()["claude"]["state"] == "limit" and w.paused_until("claude") is not None
    w.note_cli("claude", 0, '{"result": "ok"}', generation=w.generation("claude"))  # started after it
    assert w.summary()["claude"]["state"] == "ok"


def test_inside_the_slot_the_run_s_start_generation_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    from ace_desktop import limits

    w = watch()
    monkeypatch.setattr(limits, "WATCH", w)
    with limits.cli_slot("claude", watch=w, slots=_slots()):
        w.note_cli("claude", 1, "", "usage limit reached")  # another run hits the limit meanwhile
        limits.note_cli("claude", 0, '{"result": "ok"}')  # this run (begun earlier) succeeds
    assert w.summary()["claude"]["state"] == "limit"
    limits.note_cli("claude", 0, '{"result": "ok"}')  # outside a slot: a live path without a ticket
    assert w.summary()["claude"]["state"] == "ok"


def test_the_slot_wait_never_runs_past_its_deadline() -> None:
    import time

    from ace_desktop.limits import CliUnavailable, cli_slot

    slots = _slots()
    slots["claude"].acquire()
    slots["claude"].acquire()
    start = time.monotonic()
    with pytest.raises(CliUnavailable, match="ausgelastet"):
        with cli_slot("claude", watch=watch(), slots=slots, wait_s=0.2):
            pass
    assert time.monotonic() - start < 0.45  # one 0.5-s step would overshoot


def test_the_check_reports_the_limit_not_a_probe_that_gave_up_because_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time
    from pathlib import Path

    from ace_desktop.connectors import probe
    from ace_desktop.limits import CliUnavailable

    first_in = threading.Event()

    def fake(p: object, claude: str, workdir: Path, stop: threading.Event | None = None) -> object:
        assert stop is not None
        if p is probe.PROBES[0]:  # submitted first, waits — gives up only because of the stop
            first_in.set()
            while not stop.is_set():
                time.sleep(0.01)
            raise CliUnavailable("Abgebrochen, bevor die CLI frei wurde.")
        first_in.wait(2)
        time.sleep(0.05)
        raise CliUnavailable("Claude-Limit — weiter um 22:00")  # the real trigger, submitted later

    monkeypatch.setattr(probe, "run_probe", fake)
    with pytest.raises(CliUnavailable, match="Claude-Limit"):
        probe.run_all("claude", Path("."))


def test_a_stopped_check_ends_the_running_probe_cli_with_its_children(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    import time

    from ace_desktop.connectors import probe
    from ace_desktop.limits import CliUnavailable

    killed: list[int] = []
    from ace_desktop import brain_keeper

    real_kill = brain_keeper._kill_tree  # noqa: SLF001
    monkeypatch.setattr(brain_keeper, "_kill_tree", lambda proc: (killed.append(proc.pid), real_kill(proc)))
    stop = {"go": True}
    import threading

    threading.Timer(0.4, lambda: stop.update(go=False)).start()
    start = time.monotonic()
    with pytest.raises(CliUnavailable, match="abgebrochen"):
        probe._call(  # noqa: SLF001
            [sys.executable, "-c", "import time; time.sleep(30)"], "", tmp_path, lambda: stop["go"]
        )
    assert killed and time.monotonic() - start < 3


def test_a_failing_probe_reader_kills_the_cli_and_reports_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys

    from ace_desktop import brain_keeper
    from ace_desktop.connectors import probe

    killed: list[int] = []
    real_kill = brain_keeper._kill_tree  # noqa: SLF001
    monkeypatch.setattr(brain_keeper, "_kill_tree", lambda proc: (killed.append(proc.pid), real_kill(proc)))

    def broken(self: object, *a: object, **k: object) -> object:
        raise OSError("pipe broken")

    monkeypatch.setattr(probe.subprocess.Popen, "communicate", broken)
    with pytest.raises(OSError, match="pipe broken"):
        probe._call(  # noqa: SLF001
            [sys.executable, "-c", "import time; time.sleep(30)"], "", tmp_path, lambda: True
        )
    assert killed  # never a CLI left running behind a released slot


def test_an_interrupted_check_stops_the_running_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from pathlib import Path

    from ace_desktop.connectors import probe

    seen_stop = threading.Event()

    def fake(p: object, claude: str, workdir: Path, stop: threading.Event | None = None) -> object:
        assert stop is not None
        if stop.wait(5):
            seen_stop.set()
        raise RuntimeError("stopped")

    def interrupted(*a: object, **k: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr(probe, "run_probe", fake)
    monkeypatch.setattr(probe, "wait", interrupted)
    with pytest.raises(KeyboardInterrupt):
        probe.run_all("claude", Path("."))
    assert seen_stop.wait(2)  # the running probes were told to stop, not left to their timeout


def test_claude_path_skips_the_npm_cmd_shim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Through ``claude.cmd`` a newline in an argument cut the command line (28.10.) — use the real exe."""
    import shutil

    from ace_desktop.limits import claude_path

    shim = tmp_path / "claude.cmd"
    shim.write_text("@ECHO off", "utf-8")
    monkeypatch.setattr(shutil, "which", lambda name: str(shim))
    assert claude_path() == str(shim)  # no native exe next to it: the shim is all there is
    native = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    assert claude_path() == str(native)
    monkeypatch.setattr(shutil, "which", lambda name: r"C:\bin\claude.exe")
    assert claude_path() == r"C:\bin\claude.exe"


def _stream(used: float, reset: datetime, extra: str = "") -> str:
    """A real ``claude -p --output-format stream-json --verbose`` run (2.1.312), shortened."""
    event = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "rateLimitType": "five_hour",
            "unifiedWindows": {
                "five_hour": {"utilization": 0.62, "resetsAt": 1795027200, "status": "allowed"},
                "seven_day": {"utilization": used, "resetsAt": int(reset.timestamp()), "status": "allowed"},
            },
        },
    }
    result = {"type": "result", "subtype": "success", "is_error": False, "result": "ok"}
    return "\n".join(['{"type":"system","subtype":"init"}', extra, json.dumps(event), json.dumps(result)])


def test_the_weekly_report_brakes_at_85_percent_until_the_week_resets() -> None:
    from ace_desktop.limits import weekly_usage

    reset = datetime(2026, 10, 15, 20, 0, tzinfo=UTC)
    assert weekly_usage(_stream(0.47, reset), NOW) == (0.47, reset)
    now = {"t": NOW}
    w = LimitWatch(clock=lambda: now["t"])
    w.note_cli("claude", 0, _stream(0.47, reset), stream=True)
    assert w.braked("claude") is None
    w.note_cli("claude", 0, _stream(0.86, reset), stream=True)
    assert w.braked("claude") == (0.86, reset)
    assert w.summary()["claude"]["state"] == "ok"
    now["t"] = reset
    assert w.braked("claude") is None  # the week is over


def test_only_the_clis_own_lines_count_never_text_inside_the_stream() -> None:
    reset = datetime(2026, 10, 15, 20, 0, tzinfo=UTC)
    # a web page quoting a fake report + limit words sits escaped inside a tool result: no brake, no limit
    fake = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "seven_day": {"utilization": 0.99, "resetsAt": int(reset.timestamp())}}}})  # fmt: skip
    page = json.dumps({"type": "user", "content": f"usage limit reached\n{fake}"})
    w = watch()
    w.note_cli("claude", 1, _stream(0.2, reset, extra=page), stream=True)
    assert w.braked("claude") is None
    assert w.summary()["claude"]["state"] != "limit"
    # the json format (no stream) never feeds the brake
    w.note_cli("claude", 0, fake)
    assert w.braked("claude") is None
    # nonsense values are ignored: past/far reset, out-of-range or boolean utilization
    from ace_desktop.limits import weekly_usage

    assert weekly_usage(_stream(0.9, NOW), NOW) is None
    assert weekly_usage(_stream(0.9, datetime(2026, 11, 30, tzinfo=UTC)), NOW) is None
    assert weekly_usage(_stream(5.0, reset), NOW) is None
    assert weekly_usage(_stream(True, reset), NOW) is None  # type: ignore[arg-type]


def test_codex_r1_a_wild_epoch_or_an_older_report_never_costs_or_lowers_the_week() -> None:
    from ace_desktop.limits import streams, weekly_usage

    reset = datetime(2026, 10, 15, 20, 0, tzinfo=UTC)
    huge = _stream(0.9, reset).replace(str(int(reset.timestamp())), "99999999999999999999")
    assert weekly_usage(huge, NOW) is None
    w = watch()
    w.note_cli("claude", 1, huge + "\n" + json.dumps({"type": "result", "is_error": True,
               "result": "Claude AI usage limit reached|1792000000"}), stream=True)  # fmt: skip
    assert w.summary()["claude"]["state"] == "limit"  # the report's bad epoch did not swallow the limit
    w = watch()
    w.note_cli("claude", 0, _stream(0.88, reset), stream=True)
    w.note_cli("claude", 0, _stream(0.70, reset), stream=True)  # a run that started earlier ends later
    assert w.braked("claude") == (0.88, reset)
    later = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)
    w.note_cli("claude", 0, _stream(0.10, later), stream=True)  # a new week
    assert w.braked("claude") is None
    # the real start path decides „stream“ from the run's own arguments
    assert streams(["claude", "-p", "--output-format", "stream-json", "--verbose"])
    assert not streams(["claude", "-p", "--output-format", "json"])
    assert not streams(["claude", "-p", "--input-format", "stream-json", "--output-format"])
