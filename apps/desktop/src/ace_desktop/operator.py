"""The operator loop (M2b, PLAN §10): Plan → Schritt → Verifikation → Recovery.

Noah says what he wants ("mach den Taschenrechner auf und rechne 12 mal 7"); Ace looks at the screen,
decides ONE next step, runs it through the kernel (policy, kill switch, audit — no shortcut), looks
again and decides the next one. The model never executes anything itself: it answers with a small
JSON step, this module maps that to a registered tool call, and everything the executor refuses stays
refused.

Rules that make this safe to leave running:
* **Budget:** at most ``max_steps`` steps and ``budget_s`` seconds; both are checked before each step.
* **Kill switch before every step** (and again inside the executor right before the mutation).
* **Approval stops the loop.** A step that needs Noah's yes is reported and the run ends — Ace never
  re-asks the model to find a way around it.
* **Verification is part of the step:** every tool result (including "nichts hat sich geändert") goes
  back into the history the model sees, so a click that did nothing is visible to it, not hidden.
* **No invented actions:** an answer that is not one of the five known actions ends the run with an
  honest error instead of a guess.
* **One approval covers one task, not more**: the task is approved once (goal +
  window, ``pc.do``); after that Ace clicks and scrolls in THAT app without asking, but it types only text
  that stands literally in the task and presses only harmless keys (enter, tab, esc, arrows …). Anything else
  — a text the model made up, alt+f4, strg+a, another app coming to the front — ends the run and is reported;
  it is never done on the strength of the task approval.
* **A routine plays a finished run again without a model** (``replay``, PLAN §10): the same steps, the same
  hands, a new approval for goal + steps + window; the first step that fails or changes nothing ends it.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from ace_kernel.executor import Outcome
from ace_kernel.taint import ExecContext
from loguru import logger

from .tools import Spoken
from .tools import uia as _uia
from .tools.hands import NOTHING_CHANGED, InputError, parse_keys, task_stop
from .tools.locate import Locator
from .tools.screen import Camera, for_vision

MAX_STEPS = 8
BUDGET_S = 180.0
HISTORY_CHARS = 700

#: action → (tool, argument mapping). Nothing else may ever be executed by the loop.
ACTIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "klick": ("input.click_on", ("was",)),
    "tippe": ("input.type", ("text",)),
    "taste": ("input.key", ("tasten",)),
    "scrolle": ("input.scroll", ("richtung", "menge")),
}
#: mark of a stored step that changed nothing visible when it was recorded
QUIET = "ruhig"
_ARG_NAMES = {"was": "what", "text": "text", "tasten": "keys", "richtung": "direction", "menge": "amount"}
#: Keys a task may press on its own: moving, confirming, cancelling (enter, tab, esc, space, arrows, page
#: up/down, home/end) — plus shift+tab. Everything else (alt+f4, strg+a, entf …) is outside the approval.
_SAFE_KEYS = frozenset({0x0D, 0x09, 0x1B, 0x20, 0x25, 0x26, 0x27, 0x28, 0x21, 0x22, 0x24, 0x23})
_SHIFT = 0x10
_CREATE_KEYS = frozenset({frozenset({0x11, 0x4E})})
#: Codex r1–r3: a mention, a negation, a coordinated „ich … und erstelle“ or a quote must never count — so the
#: WHOLE task must be just this request: „Öffne einen neuen Tab (im Notepad).“, nothing else in it
_NEW_THING = re.compile(
    r"\s*(?:bitte\s+)?(?:ace,?\s+)?(?:öffne|oeffne|mach|mache|erstelle|starte|gib|hol)\s+(?:mir\s+)?"
    r"(?:bitte\s+)?(?:noch\s+)?(?:einen|ein|eine)\s+(?:neue[nrsm]?|frische[nrsm]?|weitere[nrsm]?)\s+"
    r"(?:tab|fenster|datei|dokument|registerkarte)(?:\s+auf)?"
    r"(?:[.!]?\s*(?:im|in|in\s+der|in\s+dem|bei)\s+(?:(?:dem|der|den)\s+)?"
    r"(?:notepad|editor|word|excel|powerpoint|outlook|chrome|google\s+chrome|edge|microsoft\s+edge|firefox"
    r"|opera(?:\s+gx)?|brave|explorer|datei-explorer|terminal|windows\s+terminal|vs\s+code|visual\s+studio\s+code"
    r"|obsidian|notion|browser))?"  # Codex r5: only a known program — „in zwei Stunden“ is no program
    r"(?:\s+bitte)?[.!]?\s*",
    re.I,
)


_NEGATION = re.compile(r"\b(?:kein\w*|nicht|nie|niemals|ohne)\b", re.I)


def _asks_for_new(goal: str) -> bool:
    """Noah's task is exactly a request for a new tab/window/file (in one program) — nothing more, nothing
    negated (Codex r4: „… im Notepad nicht“, „… in keinem Fall“)."""
    return _NEGATION.search(goal) is None and _NEW_THING.fullmatch(goal) is not None


MIN_AREA = 200 * 150
BIND_WAIT_S = 6.0


def _usable(ref: Any) -> bool:
    """A window a task may be bound to: never Ace's own HUD (it is in front whenever Noah talks to Ace), never
    a tiny helper window, never an untitled one (the desktop itself)."""
    title = str(getattr(ref, "title", "") or "")
    area = int(getattr(ref, "area", 0) or 0)
    return (
        bool(getattr(ref, "hwnd", None))
        and bool(title.strip())
        and not title.startswith("Ace-OS")
        and (area == 0 or area >= MIN_AREA)
    )


def _named_in(goal: str, windows: list[Any]) -> Any | None:
    """The open program the task names ("… in Spotify …" → its biggest window), if exactly one does."""
    text = goal.casefold()
    named = [w for w in windows if _usable(w) and len(stem := str(w.process or "").removesuffix(".exe")) >= 3
             and stem.casefold() in text]  # fmt: skip
    programs = {str(w.process).casefold() for w in named}
    return max(named, key=lambda w: int(w.area or 0)) if len(programs) == 1 else None


def bind_window(
    window: str,
    resolve: Callable[[str], Any] | None = None,
    goal: str = "",
    windows: Callable[[], list[Any]] | None = None,
) -> tuple[str, str]:
    """The ONE window a ``pc.do`` task is approved for, fixed BEFORE Noah is asked (Codex review 2026-09-25):
    the window named, else the open program the task names, else the one in front — never Ace itself or a
    helper window. → ``hwnd:<n>`` plus its title to read out."""
    ref = None
    if not str(window or "").strip() and goal:
        ref = _named_in(goal, (windows or _uia.list_windows)())
    if ref is None:
        ref = (resolve or _default_resolve)(window)
    if not _usable(ref):
        raise OperatorError("Ich weiß nicht, in welchem Programm — sag es mir bitte dazu.")
    return f"hwnd:{ref.hwnd}", str(getattr(ref, "title", "") or "")


def bind_program(
    program: str,
    windows: Callable[[], list[Any]] | None = None,
    *,
    wait_s: float = BIND_WAIT_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """The window of a routine's stored task, found again by its program (a handle dies with the window) —
    fixed BEFORE Noah is asked, like ``bind_window``. An ``apps.open`` just before may still be coming up."""
    deadline = clock() + wait_s
    while True:
        found = [
            w for w in (windows or _uia.list_windows)()
            if _usable(w) and str(w.process or "").casefold() == program.casefold()
        ]  # fmt: skip
        if found:
            ref = max(found, key=lambda w: int(w.area or 0))
            return f"hwnd:{ref.hwnd}", str(ref.title)
        if clock() >= deadline:
            raise OperatorError(f"Das Fenster von „{program}“ ist nicht offen — die Routine hört hier auf.")
        sleep(0.25)


def outside_task(action: str, data: dict[str, Any], goal: str) -> str | None:
    """Why this step is NOT covered by the task approval, or ``None`` when it is (A1).

    Text is compared EXACTLY as it would be typed — no case or whitespace folding, no control characters: a
    task "hallo welt" never covers "hallo\\nwelt" (Codex review 2026-09-25)."""
    if action == "tippe":
        text = str(data.get("text") or "")
        if any(ord(char) < 32 or ord(char) == 127 for char in text):
            return "Ich müsste Steuerzeichen wie einen Zeilenumbruch tippen"
        if not text.strip() or text not in goal:
            return "Ich müsste Text tippen, der nicht wörtlich in deinem Auftrag steht"
    if action == "taste":
        try:
            codes = parse_keys(str(data.get("tasten") or ""))
        except InputError:
            return "Diese Taste kenne ich nicht"
        harmless = set(codes) <= _SAFE_KEYS or codes == [_SHIFT, 0x09]
        if not harmless and frozenset(codes) in _CREATE_KEYS and _asks_for_new(goal):
            harmless = True
        if not harmless:
            return f"Die Tastenkombination „{data.get('tasten')}“ gehört nicht zum Auftrag"
    return None


def repeatable(goal: str, steps: Any) -> bool:
    """A stored run may only hold what the task approval covers (it is checked again on the way out, so a
    hand-edited database widens nothing): known actions with plain values, literal text, harmless keys — and
    a click first, so nothing is ever typed into whatever happens to have the focus when it plays.
    shortcut: a replay checks no recorded screen state, only that each control is found and each step changes
    something; upgrade: compare stored control names if a routine hits the right name in a wrong dialog."""
    if not isinstance(steps, list) or not 0 < len(steps) <= MAX_STEPS:
        return False
    if not isinstance(steps[0], dict) or steps[0].get("aktion") != "klick":
        return False
    for step in steps:
        action = step.get("aktion") if isinstance(step, dict) else None
        if action not in ACTIONS or set(step) - {"aktion", QUIET, *ACTIONS[action][1]}:
            return False
        if not isinstance(step.get(ACTIONS[action][1][0]), str) or outside_task(action, step, goal):
            return False
    return True


PROMPT = """Du steuerst Noahs Windows-PC über Ace. Du siehst ein Bild des Fensters „{title}“
(rosa Raster alle 100 Pixel) und die erkannten Bedienelemente.

Auftrag: {goal}

Bisher:
{history}

Erkannte Bedienelemente:
{candidates}

Entscheide GENAU EINEN nächsten Schritt. Antworte NUR mit JSON, ohne Text davor oder danach:
{{"aktion": "klick", "was": "<Beschreibung des Elements, z. B. Speichern>"}}
{{"aktion": "tippe", "text": "<Text>"}}
{{"aktion": "taste", "tasten": "<z. B. strg+s, enter, alt+tab>"}}
{{"aktion": "scrolle", "richtung": "hoch|runter", "menge": <1-10>}}
{{"aktion": "fertig", "antwort": "<kurze deutsche Antwort an Noah, was jetzt zu sehen ist>"}}
{{"aktion": "unmöglich", "grund": "<kurz, deutsch>"}}

Regeln: keine Passwörter, keine Zahlungen, keine Kontoeinstellungen — dafür „unmöglich“ antworten.
Wenn der letzte Schritt nichts bewirkt hat, versuche einen anderen Weg statt denselben Klick nochmal."""


class OperatorError(RuntimeError):
    """Message is German and goes to Noah as is."""


@dataclass(frozen=True)
class Step:
    number: int
    action: str
    args: dict[str, Any]
    status: str  # ok | error | needs_approval | decision
    text: str

    def line(self) -> str:
        detail = ", ".join(f"{k}={v}" for k, v in self.args.items())
        return f"{self.number}. {self.action}({detail}) → {self.text[:HISTORY_CHARS]}"


@dataclass
class Run:
    goal: str
    window: str
    steps: list[Step] = field(default_factory=list)
    done: bool = False
    answer: str = ""
    program: str = ""
    #: the steps that worked, as the model gave them — what a routine keeps of this run
    worked: list[dict[str, Any]] = field(default_factory=list)

    @property
    def transcript(self) -> str:
        return "\n".join(step.line() for step in self.steps) or "(noch nichts)"

    def summary(self) -> str:
        if self.done:
            return self.answer or "Erledigt."
        return self.answer or "Abgebrochen."


class Finished(Spoken):
    """``pc.do``'s answer, which also carries the run for a recording routine."""

    run: Run


class ScreenOperator:
    """Drives the loop. Everything it needs is injected, so tests run without a desktop or a model."""

    def __init__(
        self,
        *,
        executor: Any,
        camera: Camera,
        vision: Any,
        locator: Locator,
        hud: Any = None,
        clock: Callable[[], float] = time.monotonic,
        resolve: Callable[[str], Any] | None = None,
        killswitch: Any = None,
    ) -> None:
        self._kill = killswitch
        self._executor = executor
        self._camera = camera
        self._vision = vision
        self._locator = locator
        self._hud = hud
        self._clock = clock
        self._resolve = resolve or _default_resolve

    def _say(self, tone: str, text: str) -> None:
        hub = self._hud
        if hub is None or not getattr(hub, "connected", False):
            return
        try:
            hub.publish({"kind": "toast", "payload": {"tone": tone, "text": text[:300]}})
        except Exception as exc:  # noqa: BLE001 — the HUD must never break the run
            logger.debug(f"HUD-Meldung nicht zugestellt: {exc}")

    def _next_step(self, ref: Any, goal: str, run: Run) -> dict[str, Any]:
        shot = self._camera.window(ref)
        image, _ = for_vision(shot.path, grid=True)
        found = self._locator.candidates(ref)
        listing = "\n".join(c.as_line() for c in found) or "(keine erkannt — nur das Bild)"
        answer = self._vision.ask(
            image,
            PROMPT.format(title=ref.title, goal=goal, history=run.transcript, candidates=listing),
        )
        return answer.data

    def _stopped(self) -> bool:
        from .agents import should_stop

        return (self._kill is not None and self._kill.is_set()) or should_stop()

    def _execute(self, ctx: ExecContext, action: str, data: dict[str, Any], window: str) -> Outcome:
        tool, keys = ACTIONS[action]
        args: dict[str, Any] = {"window": window}
        for key in keys:
            if key in data and data[key] not in (None, ""):
                args[_ARG_NAMES[key]] = data[key]
        if tool == "input.scroll":
            args.setdefault("direction", "runter")
            args["amount"] = int(args.get("amount", 3))
        missing = [k for k in keys[:1] if _ARG_NAMES[k] not in args]
        if missing:
            raise OperatorError(f"Der Schritt „{action}“ kam ohne {missing[0]} — abgebrochen.")
        return self._executor.execute(tool, args, ctx)

    def run(
        self,
        goal: str,
        window: str = "",
        *,
        ctx: ExecContext | None = None,
        max_steps: int = MAX_STEPS,
        budget_s: float = BUDGET_S,
    ) -> Run:
        """Work on ``goal`` until it is done, the budget is used up or something needs Noah."""
        goal = " ".join(str(goal or "").split())
        if not goal:
            raise OperatorError("Kein Auftrag angegeben.")
        context = ctx or ExecContext(actor="noah", host="desktop")
        context.add_provenance("noah")
        run = Run(goal=goal, window=window)
        deadline = self._clock() + budget_s
        #: the window the task was approved for: every later step must look at exactly THIS window
        first = self._resolve(window)
        bound, run.program = getattr(first, "hwnd", None), str(getattr(first, "process", "") or "")
        pid = getattr(first, "pid", None)  # a closed window's handle reused by another program (Codex 31.12)
        self._say("live", f"Ace übernimmt den Bildschirm: {goal}")
        with task_stop(self._stop_reason(deadline, budget_s)):
            self._steps(run, goal, window, context, max_steps, deadline, budget_s, bound, pid)
        self._say("info" if run.done else "warn", run.summary())
        return run

    def _stop_reason(self, deadline: float, budget_s: float) -> Any:
        def reason() -> str | None:
            if self._stopped():
                return "Abgebrochen"
            return f"Zeitbudget ({budget_s:.0f} s) aufgebraucht" if self._clock() > deadline else None

        return reason

    def _steps(
        self,
        run: Run,
        goal: str,
        window: str,
        context: ExecContext,
        max_steps: int,
        deadline: float,
        budget_s: float,
        bound: Any,
        pid: Any,
    ) -> None:
        for number in range(1, max_steps + 1):
            # checked before the picture AND again after the model answered: a stop or a used-up budget
            # must not send one more screenshot out or act on an answer that came too late (Codex review)
            if self._stopped():
                run.answer = "Not-Aus — ich höre auf."
                break
            if self._clock() > deadline:
                run.answer = f"Zeitbudget ({budget_s:.0f} s) aufgebraucht."
                break
            ref = self._resolve(window)
            if bound is None or getattr(ref, "hwnd", None) != bound or getattr(ref, "pid", None) != pid:
                run.answer = f"Jetzt ist ein anderes Programm oder Fenster vorn ({ref.title}) — ich höre auf."
                break
            try:
                data = self._next_step(ref, goal, run)
            except Exception as exc:  # noqa: BLE001 — vision down: stop honestly, do not click blindly
                run.answer = f"Ich sehe gerade nichts: {exc}"
                break
            if self._stopped():
                run.answer = "Not-Aus — ich höre auf."
                break
            if self._clock() > deadline:
                run.answer = f"Zeitbudget ({budget_s:.0f} s) aufgebraucht."
                break
            now = self._resolve(window)
            if getattr(now, "hwnd", None) != bound or getattr(now, "pid", None) != pid:
                run.answer = "Das Fenster hat sich geändert, während ich nachgedacht habe — ich höre auf."
                break
            action = str(data.get("aktion") or "").strip().lower()
            if action == "fertig":
                run.done = True
                run.answer = " ".join(str(data.get("antwort") or "Erledigt.").split())
                run.steps.append(Step(number, "fertig", {}, "decision", run.answer))
                break
            if action in ("unmöglich", "unmoeglich"):
                run.answer = f"Das geht so nicht: {str(data.get('grund') or 'kein Weg gefunden')}"
                run.steps.append(Step(number, "unmöglich", {}, "decision", run.answer))
                break
            if action not in ACTIONS:
                run.answer = f"Unbekannter Schritt „{action or '?'}“ — abgebrochen."
                break
            args = {k: _shown(k, data[k]) for k in ACTIONS[action][1] if k in data}
            if reason := outside_task(action, data, goal):
                run.answer = f"{reason} — das mache ich nur mit deiner ausdrücklichen Freigabe."
                if action == "taste" and reason.startswith("Die Tastenkombination"):  # known keys only
                    run.answer += f" Sag „drück {str(data['tasten']).strip()[:30]}“, dann drücke ich sie."
                run.steps.append(Step(number, action, args, "needs_approval", reason))
                break
            outcome = self._execute(context, action, data, f"hwnd:{ref.hwnd}")
            text = _outcome_text(outcome)
            run.steps.append(Step(number, action, args, outcome.status, text))
            self._say("live" if outcome.ok else "warn", f"{number}. {action}: {text}")
            if outcome.status == "needs_approval":
                run.answer = f"Dafür brauche ich deine Freigabe: {text}"
                break
            if not outcome.ok:
                run.answer = f"Schritt {number} ist fehlgeschlagen: {text}"
                break
            step = {k: data[k] for k in ACTIONS[action][1] if k in data} | {"aktion": action}
            # kept: a click may only set the focus. Marked, or its replay would count as a deviation
            run.worked.append(step | ({QUIET: True} if NOTHING_CHANGED in text else {}))
        else:
            run.answer = f"Nach {max_steps} Schritten bin ich nicht fertig geworden."

    def replay(
        self,
        goal: str,
        window: str,
        steps: list[dict[str, Any]],
        program: str,
        *,
        ctx: ExecContext | None = None,
        budget_s: float = BUDGET_S,
    ) -> Run:
        """The steps of a finished run again, no model involved: same hands, same window rules. Any deviation
        ends it — the screen is no longer what the steps were made for, and nobody is looking any more.
        ``ctx``: the caller's, so a tainted job stays tainted; its approval covered ``pc.replay`` only."""
        context = replace(ctx, approval_id=None) if ctx else ExecContext(actor="noah", host="desktop")
        run = Run(goal=goal, window=window)
        deadline = self._clock() + budget_s
        first = self._resolve(window)
        bound, pid = getattr(first, "hwnd", None), getattr(first, "pid", None)
        self._say("live", f"Ace spielt ab: {goal}")
        with task_stop(self._stop_reason(deadline, budget_s)):
            self._replay_steps(run, goal, window, steps, program, context, deadline, budget_s, bound, pid)
        self._say("info" if run.done else "warn", run.summary())
        return run

    def _replay_steps(
        self,
        run: Run,
        goal: str,
        window: str,
        steps: list[dict[str, Any]],
        program: str,
        context: ExecContext,
        deadline: float,
        budget_s: float,
        bound: Any,
        pid: Any,
    ) -> None:
        for number, data in enumerate(steps, 1):
            if self._stopped():
                run.answer = "Not-Aus — ich höre auf."
                break
            if self._clock() > deadline:
                run.answer = f"Zeitbudget ({budget_s:.0f} s) aufgebraucht."
                break
            ref = self._resolve(window)
            same = str(getattr(ref, "process", "") or "").casefold() == program.casefold()
            moved = getattr(ref, "hwnd", None) != bound or getattr(ref, "pid", None) != pid
            if bound is None or moved or not same:  # a reused handle: no grant
                run.answer = f"Jetzt ist ein anderes Fenster dran ({ref.title}) — ich höre auf."
                break
            action = str(data.get("aktion") or "")
            outcome = self._execute(context, action, data, f"hwnd:{ref.hwnd}")
            text = _outcome_text(outcome)
            run.steps.append(Step(number, action, {}, outcome.status, text))
            self._say("live" if outcome.ok else "warn", f"{number}. {action}: {text}")
            if not outcome.ok:
                run.answer = f"Schritt {number} ging nicht: {text}"
                break
            if NOTHING_CHANGED in text and not data.get(QUIET):
                run.answer = (
                    f"Schritt {number} hat nichts bewirkt — der Bildschirm ist nicht mehr wie damals."
                )
                break
            if "Achtung:" in text.replace(NOTHING_CHANGED, ""):
                # "das Element hat nicht reagiert", "der zurückgelesene Text weicht ab": nobody looks during a
                # replay, so the next step would act on a screen that is not what it was made for (31.15)
                run.answer = f"Schritt {number} ging nicht sauber: {text}"
                break
        else:
            run.done, run.answer = True, f"Abgespielt: {goal}"


def _shown(key: str, value: Any) -> Any:
    """What of a step goes into the transcript, the HUD and the audit: never the typed text itself — it may
    be something Noah would not want printed, and a refused secret must not leak through the log."""
    return f"<{len(str(value))} Zeichen>" if key == "text" else value


def _outcome_text(outcome: Outcome) -> str:
    if outcome.ok:
        return str(outcome.result)
    if outcome.status == "needs_approval" and outcome.approval:
        return f"{outcome.approval['risk_text']} (Freigabe {outcome.approval['id']})"
    return (outcome.error or {}).get("message_de", "Fehler")


def _default_resolve(window: str) -> Any:
    from .tools.hands import foreground_window  # noqa: PLC0415 — Windows only, imported on demand

    query = str(window or "").strip()
    return _uia.resolve_window(query) if query else foreground_window()


def describe(run: Run) -> str:
    """The run as JSON for the audit/HUD (``log`` window)."""
    return json.dumps(
        {
            "goal": run.goal,
            "done": run.done,
            "answer": run.answer,
            "steps": [
                {"n": s.number, "action": s.action, "args": s.args, "status": s.status, "text": s.text}
                for s in run.steps
            ],
        },
        ensure_ascii=False,
    )
