"""Telegram on the core, part 2: reminders always on the core and on time with the PC
off; simple questions over Groq only with the PC off, only what needs nothing of the PC (decided in code),
never in Privat-Modus; a plain „Not-Aus“ is the core's /stop."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.groq import GroqBrain, core_router
from ace_core.serve import build
from ace_core.telegram_answers import FROM_PC_TOO, STOPPED, TAG, TelegramAnswers, needs_pc
from ace_core.telegram_relay import NO_PC, PC_OFF
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.reminders import BERLIN, ReminderClock
from aiohttp import web

from .test_telegram_relay import PC, World, command


class FakeBrain:
    def __init__(self, answer: str | None = "Treffen sich zwei Kerzen …") -> None:
        self.asked: list[str] = []
        self._answer = answer

    async def answer(self, text: str, allowed: Any = None) -> str | None:
        self.asked.append(text)
        return self._answer


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 19, 10, 0, tzinfo=UTC)  # Monday, 12:00 in Berlin

    def __call__(self) -> datetime:
        return self.now


class Part2(World):
    def __init__(self, tmp: Path, *, enrolled: bool = True, brain: Any = None) -> None:
        super().__init__(tmp, enrolled=enrolled)
        self.clock = Clock()
        self.calendar = Calendar(self.db, clock=self.clock)
        self.brain = brain if brain is not None else FakeBrain()
        self.answers = TelegramAnswers(
            self.calendar, killswitch=self.kill, brain=self.brain, clock=self.clock
        )
        self.relay._answers = self.answers  # noqa: SLF001
        self.relay._clock = self.clock  # noqa: SLF001 — the Telegram latch is stamped on the same clock

    def say(self, text: str) -> str | None:
        return asyncio.run(self.relay.on_text(text))

    def tools(self) -> list[str]:
        return [c["tool"] for c in self.to_pc()]

    def private(self, on: bool, n: int, *, rev: str | None = None) -> None:
        report = {"on": on, "rev": rev or f"run1:{n}"}  # n = the PC's revision
        self.from_pc("command", command("telegram.private", report, cid=f"pc-{n}"), n)
        asyncio.run(self.relay.deliver(None))


@pytest.mark.parametrize(
    "text",
    [
        "Wie viele Mails habe ich?", "Öffne YouTube", "Oeffne Spotify", "Was macht Bitcoin?",
        "Schreib dem Kunden Müller", "Wie läuft der Shop?", "Lösch die Datei", "Auftrag: Malbuch",
        "Überweis 50 € an Tom", "Schau auf https://example.com", "tom@example.com", "IBAN DE1234 5678 90",
        "Was sind die News?", "Wie wird das Wetter?", "Merk dir: Schlüssel liegt im Flur", "/hilfe",
        "Mach den PC aus", "x" * 300, "Zeile eins\nZeile zwei", "", "Wie ist mein Passwort?",
        "Poste das Video auf TikTok", "Privat-Modus an", "Programmier dir was",
        "Vertraulich: Wir fusionieren mit Acme.", "Der Termin mit Herrn Meier ist verschoben",
        "Was soll ich Tom sagen?", "Was bedeutet es, wenn wir fusionieren?", "Wie ist meine Lage?",
        "Was ist geheim an Projekt X?", "Was ist X? Und Y?", "Erklär mir „das hier“", "Acme zahlt morgen",
    ],
)  # fmt: skip
def test_what_needs_the_pc_is_decided_in_code(text: str) -> None:
    assert needs_pc(text)


@pytest.mark.parametrize(
    "text",
    ["Erzähl mir einen Witz", "Hallo!", "Wie spät ist es?", "Welcher Tag ist heute?", "Was kannst du?",
     "Gib mir Tipps zum Einschlafen", "Was ist 17 mal 23?", "Danke dir"],
)  # fmt: skip
def test_simple_questions_need_nothing_of_the_pc(text: str) -> None:
    assert not needs_pc(text)


def test_a_reminder_from_telegram_always_lives_on_the_core_also_with_the_pc_on(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.online = True
    answer = w.say("Erinnere mich morgen um 15 Uhr ans Gym")
    assert answer == "Ich erinnere dich morgen um 15:00 — per Telegram, auch wenn der PC aus ist."
    assert w.to_pc() == []  # not the PC's: its calendar would only say it while it is on
    start = datetime(2026, 10, 20, 0, 0, tzinfo=BERLIN)
    [entry] = w.calendar.between(start, start + timedelta(days=1))
    assert entry.title == "gym" and entry.starts_at == datetime(2026, 10, 20, 15, 0, tzinfo=BERLIN)
    assert w.brain.asked == []


def test_reminders_and_timers_with_the_pc_off_and_honest_errors(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    assert w.say("Timer 5 Minuten") == "Timer läuft: 5 Minuten."
    assert w.say("Erinnere mich in 20 Minuten an den Ofen").startswith("Ich erinnere dich heute um 12:20")
    assert w.say("Erinnere mich um 25 Uhr an X") == "Diese Uhrzeit gibt es nicht."
    assert w.to_pc() == [] and w.brain.asked == []
    w.kill.trigger("test")
    assert w.say("Timer 3 Minuten") == STOPPED  # a new entry is a change: never in the Not-Aus
    assert len(w.db.query("SELECT id FROM calendar")) == 2


def test_the_agenda_with_the_pc_off_comes_from_the_core_and_says_what_it_cannot_see(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.say("Erinnere mich heute um 15 Uhr ans Gym")
    assert w.say("Was steht heute an?") == "Heute: 15:00 gym." + FROM_PC_TOO
    assert Part2(tmp_path, enrolled=False).say("Was steht morgen an?") == "Morgen steht nichts an."


def test_the_agenda_with_the_pc_on_is_answered_by_the_pc_with_the_core_s_entries(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.say("Erinnere mich heute um 15 Uhr ans Gym")
    w.online = True
    assert w.say("Was steht heute an?") is None
    [sent] = w.to_pc()
    assert sent["tool"] == "telegram.agenda" and sent["args"]["day"] == "heute"
    assert sent["args"]["entries"] == [{"at": "2026-10-19T13:00:00+00:00", "title": "gym"}]


def test_with_the_pc_off_a_simple_question_gets_a_groq_answer_once_privat_modus_is_known_off(
    tmp_path: Path,
) -> None:
    w = Part2(tmp_path)
    assert w.say("Erzähl mir einen Witz!") == PC_OFF  # never heard from the PC: Privat-Modus on
    assert w.brain.asked == []
    w.private(False, 1)
    w.outbox._db.script("DELETE FROM outbox")  # noqa: SLF001 — only what comes next counts
    assert w.say("Erzähl mir einen Witz!") == "Treffen sich zwei Kerzen …" + TAG
    assert w.to_pc() == []  # answered: nothing kept for the PC
    w.private(True, 2)
    assert w.say("Erzähl mir noch einen Witz") == PC_OFF
    assert w.brain.asked == ["Erzähl Noah einen kurzen, harmlosen Witz auf Deutsch (höchstens zwei Sätze)."]
    assert w.tools() == ["telegram.text"]


def test_what_needs_the_pc_never_reaches_groq_and_is_kept(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.private(False, 1)
    assert w.say("Wie viele Mails habe ich?") == PC_OFF
    assert w.say("Öffne YouTube") == PC_OFF
    assert w.brain.asked == []
    assert w.tools() == ["telegram.text", "telegram.text"]


def test_with_the_pc_on_groq_is_never_asked(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.private(False, 1)
    w.online = True
    assert w.say("Erzähl mir einen Witz") is None
    assert w.brain.asked == [] and w.tools() == ["telegram.text"]


def test_groq_down_means_gemerkt_and_without_a_pc_nothing_goes_to_groq(tmp_path: Path) -> None:
    w = Part2(tmp_path, brain=FakeBrain(None))
    w.private(False, 1)
    assert w.say("Erzähl mir einen Witz") == PC_OFF and w.tools() == ["telegram.text"]
    lone = Part2(tmp_path, enrolled=False)
    assert lone.say("Erzähl mir einen Witz") == NO_PC  # no PC = Privat-Modus unknown = no Groq
    assert lone.brain.asked == []
    assert lone.say("Öffne YouTube") == NO_PC


def test_privat_modus_typed_on_telegram_switches_groq_off_at_once(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.private(False, 1)
    assert w.say("Privat-Modus an") == PC_OFF  # the PC switches itself when it is on
    assert w.say("Erzähl mir einen Witz") == PC_OFF and w.brain.asked == []


def test_a_plain_not_aus_is_the_core_s_stop_and_never_kept(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    assert w.say("Not-Aus!") == "Not-Aus ausgelöst. Alles steht. Aufheben: /weiter"
    assert w.kill.is_set() and w.tools() == ["telegram.stop"]
    assert w.say("Ist der Not-Aus an?") == PC_OFF  # a question about it is no stop


# --- the core's reminder clock ------------------------------------------------------------------------------


def _clock(w: Part2, sent: list[str]) -> ReminderClock:
    async def by_telegram(text: str) -> None:
        sent.append(text)

    return ReminderClock(
        w.calendar, [by_telegram], clock=w.clock, killswitch=w.kill, also=[w.relay.announce_reminder]
    )


def test_a_due_reminder_comes_by_telegram_and_with_the_pc_on_also_by_its_voice(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.say("Erinnere mich in 5 Minuten ans Gym")
    sent: list[str] = []
    clock = _clock(w, sent)
    assert asyncio.run(clock.tick()) == 0
    w.clock.now += timedelta(minutes=5)
    assert asyncio.run(clock.tick()) == 1
    assert sent == ["Erinnerung: gym."] and w.to_pc() == []  # PC off: Telegram only
    w.say("Timer 1 Minute")
    w.online = True
    w.clock.now += timedelta(minutes=1)
    assert asyncio.run(clock.tick()) == 1
    [announce] = w.to_pc()
    assert (
        announce["tool"] == "telegram.announce" and announce["args"]["text"] == "Dein Timer ist abgelaufen."
    )
    assert asyncio.run(clock.tick()) == 0  # once


def test_the_core_s_not_aus_holds_reminders_until_it_is_lifted(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.say("Erinnere mich in 5 Minuten ans Gym")
    sent: list[str] = []
    clock = _clock(w, sent)
    w.kill.trigger("test")
    w.clock.now += timedelta(minutes=5)
    assert asyncio.run(clock.tick()) == 0 and sent == []
    w.kill.clear("noah")
    assert asyncio.run(clock.tick()) == 1 and sent == ["Erinnerung: gym."]


def test_no_channel_reached_means_it_comes_again_after_the_lease(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.say("Erinnere mich in 5 Minuten ans Gym")

    async def down(text: str) -> None:
        raise ConnectionError("Telegram nicht erreichbar")

    w.online = True  # the PC is there, but Telegram is down: queuing for the PC is no delivery
    clock = ReminderClock(
        w.calendar, [down], clock=w.clock, killswitch=w.kill, also=[w.relay.announce_reminder]
    )
    w.clock.now += timedelta(minutes=5)
    assert asyncio.run(clock.tick()) == 0
    sent: list[str] = []
    w.clock.now += timedelta(minutes=3)
    assert asyncio.run(_clock(w, sent).tick()) == 1 and sent == ["Verspätete Erinnerung: gym."]


def test_the_core_builds_answers_and_its_reminder_clock(tmp_path: Path) -> None:
    async def whois(ip: str) -> None:
        return None

    brain = FakeBrain()
    core = build(tmp_path / "data", whois, telegram_token="123:abc", groq=brain, policy=tmp_path / "p.yaml")
    assert core.reminders is not None and core.relay is not None
    assert core.relay._answers.can_answer  # noqa: SLF001
    plain = build(tmp_path / "data2", whois, policy=tmp_path / "p.yaml")
    assert not plain.relay._answers.can_answer  # noqa: SLF001 — no key: every question waits for the PC


# --- the Groq client ------------------------------------------------------------------------------


def _groq_server(reply: Any, status: int = 200) -> tuple[web.Application, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append({"auth": request.headers.get("Authorization"), "body": await request.json()})
        return web.json_response(reply, status=status)

    app = web.Application()
    app.router.add_post("/chat", handler)
    return app, seen


def _ask(app: web.Application, brain_for: Any) -> str | None:
    async def go() -> str | None:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        try:
            return await brain_for(f"http://127.0.0.1:{port}/chat").answer("Wie spät ist es?")
        finally:
            await runner.cleanup()

    return asyncio.run(go())


def test_groq_is_asked_with_the_voice_brain_model_the_key_in_the_header_and_no_tools() -> None:
    app, seen = _groq_server(
        {"choices": [{"message": {"content": "The user wants the time.\nEs ist 12:00 Uhr."}}]}
    )
    clock = lambda: datetime(2026, 10, 19, 10, 0, tzinfo=UTC)  # noqa: E731
    assert _ask(app, lambda url: GroqBrain("gsk-test", url=url, clock=clock)) == "Es ist 12:00 Uhr."
    [call] = seen
    assert call["auth"] == "Bearer gsk-test"
    body = call["body"]
    assert body["model"] == "openai/gpt-oss-120b" and "tools" not in body and body["stream"] is False
    assert body["messages"][-1] == {"role": "user", "content": "Wie spät ist es?"}
    assert "Montag, 19.10.2026 12:00" in body["messages"][0]["content"]


def test_groq_errors_and_empty_answers_mean_none() -> None:
    app, _ = _groq_server({"error": "rate limit"}, status=429)
    assert _ask(app, lambda url: GroqBrain("k", url=url)) is None
    app, _ = _groq_server({"choices": []})
    assert _ask(app, lambda url: GroqBrain("k", url=url)) is None
    app, _ = _groq_server({"choices": [{"message": {"content": "  "}}]})
    assert _ask(app, lambda url: GroqBrain("k", url=url)) is None


def test_groq_on_the_core_follows_providers_yaml_fail_closed(tmp_path: Path) -> None:
    assert GroqBrain("k").model() == "openai/gpt-oss-120b"  # real config: groq may run on the core
    late = core_router()
    late._clock = lambda: datetime.combine(date(2099, 1, 1), datetime.min.time(), UTC)  # noqa: SLF001
    assert GroqBrain("k", router=late).model() is None  # review date passed: blocked
    app, seen = _groq_server({"choices": [{"message": {"content": "x"}}]})
    assert _ask(app, lambda url: GroqBrain("k", url=url, router=late)) is None and seen == []


def test_the_groq_key_comes_only_from_systemd_s_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_core.serve import credential

    folder = tmp_path / "creds"
    folder.mkdir()
    (folder / "groq_api_key").write_text("gsk-secret\n", "utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(folder))
    assert credential("groq_api_key") == "gsk-secret"
    source = (Path(__file__).parents[2] / "apps/core/src/ace_core/cli.py").read_text("utf-8")
    assert 'groq_key=credential("groq_api_key")' in source


def test_status_says_whether_questions_get_answers_with_the_pc_off(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    assert w.relay.status().endswith("Fragen bei PC aus: nur gemerkt (Privat-Modus).")
    w.private(False, 1)
    assert w.relay.status().endswith("Fragen bei PC aus: einfache + Recherche über Groq.")
    w.relay._answers = TelegramAnswers(w.calendar, killswitch=w.kill)  # noqa: SLF001
    assert w.relay.status().endswith("Fragen bei PC aus: nur gemerkt (kein Groq-Schlüssel).")


def test_an_older_report_never_opens_groq_and_only_noah_s_telegram_words_move_the_latch(
    tmp_path: Path,
) -> None:
    w = Part2(tmp_path)
    w.private(True, 5)
    w.private(False, 3)  # older than the „on“
    assert w.relay.private()
    w.private(False, 6)
    assert not w.relay.private()
    assert w.say("Privat-Modus an") == PC_OFF  # Telegram: held off at once
    w.private(False, 7)  # whatever the PC says: the latch holds
    assert w.relay.private()
    assert w.say("Privat-Modus aus") == PC_OFF
    assert not w.relay.private()
    w.private(False, 11, rev="kaputt")
    assert w.relay.private()  # a report the core cannot place counts as on
    w.private(False, 12, rev="run2:0")  # the PC restarted: its first snapshot replaces the old run
    assert not w.relay.private()


def test_a_not_aus_that_races_the_write_never_leaves_a_reminder(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    real = w.calendar.add_reminder

    def add_then_stop(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        entry = real(*args, **kwargs)
        w.kill.trigger("Telegram /stop")  # /stop lands between the check and the answer
        return entry

    w.calendar.add_reminder = add_then_stop  # type: ignore[method-assign]
    assert w.say("Erinnere mich in 5 Minuten ans Gym") == STOPPED
    w.kill.clear("noah")
    w.clock.now += timedelta(minutes=5)
    assert w.calendar.claim_due() == []  # cancelled: it never fires


def test_status_never_promises_groq_when_the_router_blocks_it(tmp_path: Path) -> None:
    class Blocked(FakeBrain):
        def model(self) -> None:
            return None

    w = Part2(tmp_path, brain=Blocked())
    w.private(False, 1)
    assert w.relay.status().endswith("Fragen bei PC aus: nur gemerkt (kein Groq-Schlüssel).")


def test_the_agenda_sent_to_the_pc_names_its_date(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.online = True
    w.say("Was steht morgen an?")
    [sent] = w.to_pc()
    assert sent["args"]["date"] == "2026-10-20" and sent["args"]["day"] == "morgen"


@pytest.mark.parametrize(
    "text",
    ["Wann übernimmt Acme Beta?", "Wie läuft es mit Acme?", "Was ist Acme Beta und warum kauft sie Gamma?",
     "Übersetze Acme übernimmt Beta ins Englische", "Hallo 客户张三欠款五万元", "Hallo\tTom",
     "Was ist Acme übernimmt Beta?",
     "Erklär mir Acme kauft Beta", "Was heißt Acme kauft auf Englisch?",
     "Übersetze Acme-übernimmt-Beta ins Englische", "Was ist Acme fusioniert?", "Erklär mir Acme fusioniert",
     "Wo ist Tom gerade?", "Warum ist Tom sauer?", "Was ist 17 Aktien?", "Kannst du Tom anrufen?"],
)  # fmt: skip
def test_only_fixed_intents_with_a_short_plain_argument_reach_groq(text: str) -> None:
    assert needs_pc(text)  # Codex round 2: a question form alone proves nothing about the data class


def test_time_date_arithmetic_and_capabilities_come_from_the_code_not_groq(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.private(False, 1)
    assert w.say("Wie spät ist es?") == "Es ist 12:00 Uhr."
    assert w.say("Welcher Tag ist heute?") == "Heute ist Montag, der 19. Oktober."
    assert w.say("Was ist 2 plus 3 mal 4?") == "2 plus 3 mal 4 ist 14."
    assert w.say("Wie viel ist 10 durch 4?") == "10 durch 4 ist 2,5."
    assert w.say("Was ist 5 durch 0?") == "Durch null teilen geht nicht."
    assert w.say("Was kannst du?").startswith("Dein PC ist aus")
    assert w.brain.asked == []
    w.say("Gib mir Tipps zum Einschlafen")
    assert w.brain.asked == ["Gib Noah drei kurze, praktische Tipps zum Einschlafen, als kurze Liste."]
    assert needs_pc("Gib mir Tipps zum Acmekauf")  # only the fixed topics


@pytest.mark.parametrize(
    "text",
    ["Was ist die Hauptstadt von Frankreich?", "Wer war Goethe?", "Erklär mir AcmeKauftBeta",
     "Was heißt Schmetterling auf Englisch?", "Erklär mir Photosynthese"],
)  # fmt: skip
def test_free_words_never_reach_groq_not_even_one(text: str) -> None:
    assert needs_pc(text)  # Codex round 6: no free argument at all


def test_the_privacy_high_water_mark_never_goes_back(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.private(True, 30)
    w.private(True, 10)  # delayed, older
    w.private(False, 20)  # delayed, older than the newest „on“
    assert w.relay.private()


def test_the_plan_sentence_without_um_is_a_server_reminder_with_the_pc_off(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    assert w.say("Erinnere mich morgen 15 Uhr ans Gym") == (
        "Ich erinnere dich morgen um 15:00 — per Telegram, auch wenn der PC aus ist."
    )
    assert w.to_pc() == [] and len(w.calendar.between(*_tomorrow())) == 1


def _tomorrow() -> tuple[datetime, datetime]:
    start = datetime(2026, 10, 20, 0, 0, tzinfo=BERLIN)
    return start, start + timedelta(days=1)


def test_in_twenty_minutes_is_twenty_real_minutes_across_the_dst_switch() -> None:
    from ace_kernel.reminders import resolve

    before = datetime(2026, 10, 25, 2, 50, tzinfo=BERLIN).replace(fold=0)  # CEST, the hour repeats after
    moment = resolve({"in_minutes": 20}, before)
    assert moment.astimezone(UTC) - before.astimezone(UTC) == timedelta(minutes=20)
    spring = datetime(2026, 3, 29, 1, 50, tzinfo=BERLIN)  # 02:00 does not exist that night
    later = resolve({"in_minutes": 20}, spring)
    assert later.astimezone(UTC) - spring.astimezone(UTC) == timedelta(minutes=20)


@pytest.mark.parametrize(
    "text",
    ["Warum ist der Privat-Modus aus?", "Privat-Modus aus Sicherheitsgründen bitte anlassen.",
     "Privat-Modus nicht aus", "Ist der Privat-Modus aus?", "Sag mir, ob Privat-Modus aus ist"],
)  # fmt: skip
def test_only_a_plain_command_lifts_the_telegram_privacy_latch(tmp_path: Path, text: str) -> None:
    w = Part2(tmp_path)
    w.private(False, 1)
    w.say("Privat-Modus an")
    w.say(text)
    assert w.relay.private()
    w.say("Privat-Modus ausschalten, bitte!")
    assert not w.relay.private()


def test_announcements_from_an_earlier_connection_are_dropped_when_the_pc_reconnects(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.online = True
    asyncio.run(w.relay.announce_reminder("Erinnerung: gym."))
    w.relay.on_stop("Telegram /stop")  # the link was down: both wait in the outbox
    w.relay.on_connected(PC)
    tools = w.tools()
    assert "telegram.announce" not in tools and "telegram.stop" in tools


def test_a_time_in_the_spring_gap_is_refused_not_moved() -> None:
    from ace_kernel.reminders import resolve

    before = datetime(2027, 3, 27, 20, 0, tzinfo=BERLIN)
    with pytest.raises(ValueError, match="Zeitumstellung"):
        resolve({"text": "x", "day": "morgen", "time": "02:30"}, before)
    autumn = resolve(
        {"text": "x", "day": "morgen", "time": "02:30"}, datetime(2026, 10, 24, 20, 0, tzinfo=BERLIN)
    )
    assert autumn.utcoffset() == timedelta(hours=2)  # the first 02:30, still summer time


def test_a_stop_drops_announcements_still_waiting_on_a_live_connection(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.online = True
    asyncio.run(w.relay.announce_reminder("Erinnerung: gym."))  # not delivered yet
    w.relay.on_stop("Telegram /stop")
    assert w.tools() == ["telegram.stop"]  # same connection, no reconnect: the stop is all that goes


def test_a_time_asked_in_the_repeated_autumn_hour_is_never_already_past() -> None:
    from ace_kernel.reminders import resolve

    second = datetime(2026, 10, 25, 2, 10, tzinfo=BERLIN, fold=1)  # 02:10 winter time (the second one)
    moment = resolve({"text": "x", "time": "02:30"}, second)
    assert moment.astimezone(UTC) > second.astimezone(UTC)
    assert moment.astimezone(BERLIN).day == 26 and moment.astimezone(BERLIN).hour == 2


def test_privacy_is_per_pc_and_another_or_a_new_pc_never_lifts_it(tmp_path: Path) -> None:
    from ace_kernel.link import make_envelope

    w = Part2(tmp_path)
    w.private(True, 1)  # desktop-noah (the answering PC): on
    other = "desktop-alt"  # sorts first: without desktop-noah it would answer
    w.registry.enroll(w.registry.issue_enrollment(other, "node-2"), "node-2")
    report = command("telegram.private", {"on": False, "rev": "other:9"}, cid="pc-other")
    envelope = make_envelope(
        kind="command", payload=report, sender=other, recipient="core", session_id="s2", seq=1,
        envelope_id="e-other",
    )  # fmt: skip
    asyncio.run(w.inbox.dispatch(other, envelope))
    asyncio.run(w.relay.deliver(None))
    w.online = False
    assert w.relay._pc() == other  # noqa: SLF001 — nobody connected: the first enrolled answers
    assert not w.relay.private()  # ITS report counts for it …
    w.registry.revoke(other)
    assert w.relay.private()  # … and never for desktop-noah, which said „on“
    w.registry.enroll(w.registry.issue_enrollment("desktop-neu", "node-3"), "node-3")
    w.registry.revoke(PC)
    assert w.relay.private()  # a new PC that never reported counts as on


def test_a_not_aus_cancels_a_reminder_still_waiting_for_telegram(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.say("Erinnere mich in 5 Minuten ans Gym")
    sent: list[str] = []

    async def slow_telegram(text: str) -> None:
        await asyncio.sleep(0.5)  # the connection is still being set up
        sent.append(text)

    clock = ReminderClock(w.calendar, [slow_telegram], clock=w.clock, killswitch=w.kill)
    w.clock.now += timedelta(minutes=5)

    async def go() -> int:
        ticking = asyncio.create_task(clock.tick())
        await asyncio.sleep(0.15)
        w.relay.on_stop("Telegram /stop")
        return await ticking

    assert asyncio.run(go()) == 0 and sent == []  # cancelled, not confirmed
    w.kill.clear("noah")
    w.clock.now += timedelta(minutes=3)  # after the lease it comes again
    fast: list[str] = []
    assert asyncio.run(_clock(w, fast).tick()) == 1 and fast == ["Verspätete Erinnerung: gym."]


def test_privat_modus_learned_while_groq_is_asked_cancels_the_request_and_keeps_the_message(
    tmp_path: Path,
) -> None:
    class Slow(FakeBrain):
        def __init__(self) -> None:
            super().__init__()
            self.sent: list[str] = []

        async def answer(self, text: str, allowed: Any = None) -> str | None:
            self.asked.append(text)
            await asyncio.sleep(0.5)  # the connection is still being set up
            self.sent.append(text)
            return "zu spät"

    w = Part2(tmp_path, brain=Slow())
    w.private(False, 1)

    async def go() -> str | None:
        asking = asyncio.create_task(w.relay.on_text("Erzähl mir einen Witz"))
        await asyncio.sleep(0.15)
        report = command("telegram.private", {"on": True, "rev": "run1:2"}, cid="pc-2")
        from ace_kernel.link import make_envelope

        envelope = make_envelope(
            kind="command", payload=report, sender=PC, recipient="core", session_id="s1", seq=2,
            envelope_id="e2",
        )  # fmt: skip
        await w.inbox.dispatch(PC, envelope)
        await w.relay.deliver(None)
        return await asking

    assert asyncio.run(go()) == PC_OFF
    assert w.brain.sent == [] and w.tools() == ["telegram.text"]  # cancelled; kept for the PC


def test_privacy_flipping_within_one_poll_never_lets_the_request_leave(tmp_path: Path) -> None:
    class AtTheBoundary(FakeBrain):  # like GroqBrain: checks ``allowed`` right before the POST
        def __init__(self) -> None:
            super().__init__()
            self.sent: list[str] = []

        async def answer(self, text: str, allowed: Any = None) -> str | None:
            await asyncio.sleep(0.06)  # the connection is ready after 60 ms — before the 100 ms poll
            if allowed is not None and not allowed():
                return None
            self.sent.append(text)
            return "Witz"

    w = Part2(tmp_path, brain=AtTheBoundary())
    w.private(False, 1)

    async def go() -> str | None:
        asking = asyncio.create_task(w.relay.on_text("Erzähl mir einen Witz"))
        await asyncio.sleep(0.03)
        w.relay._state("private_latch", "1")  # noqa: SLF001 — e.g. „Privat-Modus an“ meanwhile
        return await asking

    assert asyncio.run(go()) == PC_OFF and w.brain.sent == []


def test_a_stop_cancels_a_groq_request_directly_and_status_says_not_aus(tmp_path: Path) -> None:
    class Hanging(FakeBrain):
        async def answer(self, text: str, allowed: Any = None) -> str | None:
            await asyncio.sleep(5)
            return "nie"

    w = Part2(tmp_path, brain=Hanging())
    w.private(False, 1)

    async def go() -> str | None:
        asking = asyncio.create_task(w.relay.on_text("Erzähl mir einen Witz"))
        await asyncio.sleep(0.02)
        w.relay.on_stop("Telegram /stop")
        return await asyncio.wait_for(asking, 1)

    assert asyncio.run(go()) == PC_OFF
    assert w.relay.status().endswith("Fragen bei PC aus: nur gemerkt (Not-Aus).")


def test_a_malformed_privacy_report_also_cancels_a_pending_request(tmp_path: Path) -> None:
    class Hanging(FakeBrain):
        async def answer(self, text: str, allowed: Any = None) -> str | None:
            await asyncio.sleep(5)
            return "nie"

    w = Part2(tmp_path, brain=Hanging())
    w.private(False, 1)

    async def go() -> str | None:
        asking = asyncio.create_task(w.relay.on_text("Erzähl mir einen Witz"))
        await asyncio.sleep(0.02)
        w.relay._note_private(PC, {"on": False, "rev": "kaputt"})  # noqa: SLF001
        return await asyncio.wait_for(asking, 1)

    assert asyncio.run(go()) == PC_OFF


def test_run_unless_finishes_an_already_running_child_before_it_returns() -> None:
    from ace_kernel.reminders import run_unless

    cleaned: list[str] = []

    async def child() -> None:
        try:
            await asyncio.sleep(5)
        finally:
            await asyncio.sleep(0.05)  # asynchronous cleanup
            cleaned.append("fertig")

    async def go() -> tuple[bool, Any]:
        task = asyncio.create_task(child())
        await asyncio.sleep(0.01)
        result = await run_unless(task, lambda: True)
        assert cleaned == ["fertig"] and task.done()
        return result

    assert asyncio.run(go()) == (False, None)


@pytest.mark.parametrize("rev", ["run1:²", "run1:" + "9" * 40, "run 1:3", "run1:-1", "run1:٣"])
def test_every_unreadable_revision_counts_as_on_and_cancels(tmp_path: Path, rev: str) -> None:
    w = Part2(tmp_path)
    w.private(False, 1)
    assert not w.relay.private()
    w.relay._note_private(PC, {"on": False, "rev": rev})  # noqa: SLF001
    assert w.relay.private()


def test_the_pc_coming_back_while_groq_is_asked_gets_the_message_instead(tmp_path: Path) -> None:
    class Hanging(FakeBrain):
        async def answer(self, text: str, allowed: Any = None) -> str | None:
            await asyncio.sleep(5)
            return "nie"

    w = Part2(tmp_path, brain=Hanging())
    w.private(False, 1)

    async def go() -> str | None:
        asking = asyncio.create_task(w.relay.on_text("Erzähl mir einen Witz"))
        await asyncio.sleep(0.02)
        w.online = True
        w.relay.on_connected(PC)
        return await asyncio.wait_for(asking, 1)

    assert asyncio.run(go()) is None  # the PC answers
    assert "telegram.text" in w.tools()


def test_a_malformed_stop_report_never_replaces_a_valid_one(tmp_path: Path) -> None:
    w = Part2(tmp_path)
    w.relay._note_stop_seen("runA:3")  # noqa: SLF001
    w.relay._note_stop_seen("run 1:9")  # noqa: SLF001
    assert w.relay._read("stop_seen") == "runA:3"  # noqa: SLF001


class FakeResearcher(FakeBrain):
    def __init__(self) -> None:
        super().__init__()
        self.searched: list[str] = []

    async def research(self, query: str, allowed: Any = None) -> str | None:
        self.searched.append(query)
        return "Spanien gewann.\n\nQuellen:\n- https://www.fifa.com/x"


@pytest.mark.parametrize(
    ("text", "query"),
    [("Recherchiere wer die WM 2026 gewonnen hat", "wer die wm 2026 gewonnen hat"),
     ("Ace, such im Internet nach den besten Laufschuhen", "den besten laufschuhen"),
     ("recherchier mal Ursachen von Polarlichtern", "ursachen von polarlichtern")],
)  # fmt: skip
def test_a_public_search_query_is_the_only_free_text_that_goes_out(text: str, query: str) -> None:
    from ace_core.telegram_answers import answer_for

    intent = answer_for(text, datetime(2026, 10, 28, tzinfo=UTC))
    assert intent is not None and intent.research == query and intent.prompt is None


@pytest.mark.parametrize(
    "text",
    ["Recherchiere meine Mails", "Recherchiere Bitcoin ETF-Zuflüsse", "Recherchiere unseren Umsatz",
     "Recherchiere https://example.com", "Recherchiere tom@example.com", "Recherchiere den Shopify-Preis",
     "Recherchiere wie ich mein Passwort ändere", "Recherchiere Vertrauliches über Acme", "Recherchiere ab",
     "Recherchiere Therapieoptionen, mir wurde HIV diagnostiziert", "Recherchiere Noahs Nettogehalt von 3200",
     "Recherchiere Tagesgeld-Zinsen", "Recherchiere die Kundennummer 4711"],
)  # fmt: skip
def test_a_query_about_noah_s_own_or_sensitive_things_waits_for_the_pc(text: str) -> None:
    assert needs_pc(text)


def test_with_the_pc_off_a_research_question_gets_a_web_answer_with_sources(tmp_path: Path) -> None:
    w = Part2(tmp_path, brain=FakeResearcher())
    w.private(False, 1)
    reply = w.say("Recherchiere wer die WM 2026 gewonnen hat")
    assert reply is not None and reply.startswith("Spanien gewann.") and "https://www.fifa.com/x" in reply
    assert reply.endswith("(Web-Recherche vom Server über Groq, ungeprüft — der PC ist aus)")
    assert w.brain.searched == ["wer die wm 2026 gewonnen hat"] and w.brain.asked == []
    w.say("Recherchiere Bitcoin ETF-Zuflüsse")
    assert w.brain.searched == ["wer die wm 2026 gewonnen hat"]  # sensitive: kept for the PC


def test_research_now_and_the_clip_for_the_pc_from_one_sentence(tmp_path: Path) -> None:
    """PLAN §17 „PC aus → Telegram ‚recherchiere X und schneid mir morgen den Clip‘ → Recherche sofort, Clip
    beim nächsten PC-Start“ (Codex 11.03): only the research part leaves; the whole sentence waits for the
    PC (it does the clip with the research in view); Noah hears both in one answer."""
    from ace_core.telegram_relay import REST_KEPT

    w = Part2(tmp_path, brain=FakeResearcher())
    w.private(False, 1)
    reply = w.say("Recherchiere virale Shorts über Haie und schneid mir morgen den Clip")
    assert w.brain.searched == ["virale shorts ueber haie"]  # „mir … Clip“ never goes out
    assert reply is not None and reply.startswith("Spanien gewann.")
    assert reply.endswith(REST_KEPT.format(rest="schneid mir morgen den clip"))
    ((kept,),) = [[c for c in w.to_pc() if c["tool"] == "telegram.text"]]
    assert kept["args"]["text"] == "Recherchiere virale Shorts über Haie und schneid mir morgen den Clip"
    assert kept["args"]["research"].startswith("Spanien gewann.")  # 19.16: the PC gets the research too
    # only a PC verb after „und“ splits; a sensitive first part sends nothing at all
    w.say("Recherchiere Hunde und Katzen")
    assert w.brain.searched[-1] == "hunde und katzen"
    w.say("Recherchiere Sterne und Planeten im Sonnensystem")  # „Planeten“ is no PC verb (Codex)
    assert w.brain.searched[-1] == "sterne und planeten im sonnensystem"
    w.say("Recherchiere meine Mails und schneid mir den Clip")
    assert w.brain.searched[-1] == "sterne und planeten im sonnensystem" and len(w.tools()) == 2  # kept only


def _research(reply: Any) -> str | None:
    app, seen = _groq_server(reply)

    async def go() -> str | None:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        try:
            return await GroqBrain("k", url=f"http://127.0.0.1:{port}/chat").research("wm 2026 sieger")
        finally:
            await runner.cleanup()

    answer = asyncio.run(go())
    if seen:
        body = seen[0]["body"]
        assert body["tools"] == [{"type": "browser_search"}] and body["tool_choice"] == "required"
        assert body["model"] == "openai/gpt-oss-120b" and body["messages"][-1]["content"] == "wm 2026 sieger"
    return answer


def test_groq_research_needs_a_real_search_and_keeps_only_plain_https_links() -> None:
    urls = ["https://www.fifa.com/a", "javascript:alert(1)", "http://x.org", "https://evil.com/a b",
            "https://www.fifa.com/a", "https://kicker.de/b"]  # fmt: skip
    hits = [{"url": u} for u in urls]
    tools = [{"name": "search", "search_results": {"results": hits}}]
    msg = {"content": "Spanien gewann【2†L4-L7】.", "executed_tools": tools}
    answer = _research({"choices": [{"message": msg}]})
    assert answer == "Spanien gewann.\n\nQuellen:\n- https://www.fifa.com/a\n- https://kicker.de/b"
    assert _research({"choices": [{"message": {"content": "Aus dem Gedächtnis: Spanien."}}]}) is None
    no_links = {
        "content": "Spanien.",
        "executed_tools": [{"search_results": {"results": [{"url": "ftp://x"}]}}],
    }
    assert _research({"choices": [{"message": no_links}]}) is None
    for broken in (None, 42, "x"):  # malformed search results: no answer, never an exception (Codex)
        bad = {"content": "Spanien.", "executed_tools": [{"search_results": {"results": broken}}]}
        assert _research({"choices": [{"message": bad}]}) is None


# --- the first consumer of the brain snapshot on the core (plan-audit 1.71a, PLAN §13) -----------------
class _NoStop:
    def is_set(self) -> bool:
        return False


def _brain_answer(tmp_path: Path, sentence: str, *, with_snapshot: bool = True) -> tuple[Any, list[Any]]:
    from ace_core.telegram_answers import IDEAS

    from .test_brain_snapshot import _router, _stored

    tmp_path.mkdir(parents=True, exist_ok=True)
    app, seen = _groq_server({"choices": [{"message": {"content": "1. Hook: Warte bis zum Ende …"}}]})
    store = _stored(tmp_path) if with_snapshot else None

    async def go() -> str | None:
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        brain = GroqBrain("k", url=f"http://127.0.0.1:{port}/chat", router=_router())
        answers = TelegramAnswers(
            Calendar(Database(tmp_path / "c.db")), killswitch=_NoStop(), brain=brain, snapshot=store
        )
        try:
            return await answers.simple(sentence)
        finally:
            await runner.cleanup()

    assert IDEAS  # the prompt is ours
    return asyncio.run(go()), seen


def test_video_ideas_with_the_pc_off_get_only_public_brain_pages_into_the_prompt(tmp_path: Path) -> None:
    from ace_core.telegram_answers import IDEAS

    answer, seen = _brain_answer(tmp_path, "Gib mir drei Video-Ideen")
    assert answer is not None and answer.startswith("1. Hook:")
    [call] = seen
    system, user = call["body"]["messages"][0]["content"], call["body"]["messages"][1]["content"]
    assert user == IDEAS
    assert "Hook: Warte bis zum Ende." in system and "Trends 2026-10-16" in system  # public, newest trends
    assert "Trends 2026-10-15" not in system  # only the newest trend page
    assert "Mo-Mi Trading." not in system  # personal: Groq may, but this consumer takes public only
    assert "Max 1 % Risiko" not in system  # sensitive: never on a free model


@pytest.mark.parametrize(
    ("text", "count"),
    [("Gib mir die 10 besten Videoideen", 10), ("Gib mir 10 Video-Ideen", 10), ("Top 5 Video Ideen", 5),
     ("Nenn mir die zehn besten Clip-Ideen", 10), ("Was sind die besten Video-Ideen?", 3),
     ("Ace, gib mir ein paar neue Video-Ideen", 3), ("Gib mir eine Hook-Idee", 1),
     ("Bitte 7 Ideen für Videos", 7), ("Gib mir 50 Video-Ideen", 10),
     ("Ich brauche 4 gute Kurzvideo-Ideen", 4),
     ("Recherchiere die 10 tollsten Videoideen", 10), ("Recherchiere für mich 5 virale Video-Ideen", 5),
     ("Such mir ein paar coole Clip-Ideen", 3)],
)  # fmt: skip
def test_video_ideas_in_noah_s_words_get_the_number_he_asked_for(text: str, count: int) -> None:
    from ace_core.telegram_answers import IDEAS_FOR, answer_for

    intent = answer_for(text, datetime(2026, 10, 30, tzinfo=UTC))
    assert intent is not None and intent.brain == "ideas" and intent.prompt == IDEAS_FOR.format(n=count)


@pytest.mark.parametrize(
    ("text", "count"),
    [("Such Business-Ideen", 3), ("Gib mir 5 Business-Ideen", 5),
     ("Recherchiere die besten Geschäftsideen", 3), ("Nenn mir zehn Ideen für einen Nebenverdienst", 10),
     ("Ace, gib mir eine Startup-Idee", 1)],
)  # fmt: skip
def test_general_business_ideas_send_only_our_prompt_and_no_brain_page(text: str, count: int) -> None:
    from ace_core.telegram_answers import BUSINESS_FOR, answer_for

    intent = answer_for(text, datetime(2026, 11, 4, tzinfo=UTC))
    assert intent is not None and intent.prompt == BUSINESS_FOR.format(n=count)
    assert intent.brain is None and intent.research is None and intent.long


@pytest.mark.parametrize(
    "text",
    ["Schick die 10 besten Video-Ideen an Max", "Gib mir 10 Video-Ideen für meinen Shop",
     "Poste 3 Video-Ideen auf YouTube", "Welche Video-Ideen hat Tom geschickt?",
     "Gib mir Business-Ideen für meinen Shop", "Such Business-Ideen für unsere Kunden",
     "Recherchiere die 10 tollsten Videoideen oder such Business-Ideen", "Lösch die Business-Ideen",
     "Wie läuft mein Business?", "SuchInMeinenMails 5 Videoideen", "Suchverlauf Videoideen",
     "Such nach Kundenlisten Business-Ideen", "Recherchiere die Kosten Business-Ideen"],
)  # fmt: skip
def test_a_sentence_that_asks_more_than_ideas_still_waits_for_the_pc(text: str) -> None:
    assert needs_pc(text)


def test_ten_ideas_fit_the_answer_limit(tmp_path: Path) -> None:
    from ace_core.groq import MAX_ANSWER, MAX_BRAIN_ANSWER

    answer, seen = _brain_answer(tmp_path, "Gib mir die 10 besten Videoideen")
    assert answer is not None and "genau 10 Einträgen" in seen[0]["body"]["messages"][1]["content"]
    assert seen[0]["body"]["max_completion_tokens"] == 1500 and MAX_BRAIN_ANSWER > MAX_ANSWER


def test_trends_take_the_newest_trend_page_and_without_a_snapshot_the_pc_answers(tmp_path: Path) -> None:
    answer, seen = _brain_answer(tmp_path / "a", "Was trendet gerade?")
    system = seen[0]["body"]["messages"][0]["content"]
    assert answer is not None and "Trends 2026-10-16" in system and "Hook: Warte" not in system
    answer, seen = _brain_answer(tmp_path / "b", "Gib mir drei Video-Ideen", with_snapshot=False)
    assert answer is None and seen == []  # nothing mirrored yet: no Groq call, the message waits


def test_round_19_date_with_wir_and_english_secrecy_words() -> None:
    """Codex 19.17: „Welches Datum haben wir heute?“ is answered (its „wir“ is nothing of Noah's); 19.08:
    English secrecy words keep a research query on the PC (fail-closed)."""
    from ace_core.telegram_answers import answer_for

    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    intent = answer_for("Welches Datum haben wir heute?", now)
    assert intent is not None and intent.text == "Heute ist Samstag, der 28. November."
    for text in ("Recherchiere confidential Acme sales forecast", "Recherchiere internal roadmap Acme",
                 "Recherchiere private Daten von Max"):  # fmt: skip
        assert answer_for(text, now) is None, text
    assert answer_for("Recherchiere die besten Laufschuhe 2026", now) is not None
