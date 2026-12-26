"""Roblox-style short video as Ace's own job: wish -> story (``claude -p``, no tools) ->
free checks -> narration (paid ElevenLabs) -> render with the kit in ``tools/roblox_video``.

* The story is untrusted text: ``validate`` accepts only the vocabulary the finished stories already use
  (sets, faces, props, sounds ...), two options on the end card and a bounded size — BEFORE anything is paid.
* A test render is 180p and is never registered as a clip; only a full render (``hd``) is, because the clip's
  fingerprint is the post's ``artifact_sha`` (that is how ``series_vote`` finds the video id after posting).
* Never while Noah plays (Rocket League); one run at a time; every step stops with his "Stopp".
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from .paths import repo_root
from .video_gen import (
    CLAUDE_S,
    MAX_BRAIN,
    MAX_WISH,
    Run,
    VideoError,
    _guarded,
    render_chrome,
    require_offline,
)

KIT = repo_root() / "tools" / "roblox_video"
SKILL = repo_root() / "skills" / "roblox-video.md"
MAX_LINES, MIN_LINES = 30, 8
MAX_SHOTS = 6
MAX_PER_DAY = 3  # new stories (= paid narrations) per day; a re-render of a story is not counted
MAX_CHARS = 3200  # paid ElevenLabs characters per part (the finished parts used 1 900 - 2 400)
BUILD_S = 3600.0  # the longest part took 10+ min at 180p
_LOCK = threading.Lock()  # one run at a time: the render uses the whole PC
_SID = re.compile(r"^[0-9]{3,4}$")
_SERIES = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")
Playing = Callable[[], bool]


class RobloxError(VideoError):
    pass


GAME_POLL_S = 10.0  # the run checks ``go`` twice a second; ``tasklist`` that often would be its own load


def stay_while_quiet(go: Callable[[], bool], playing: Callable[[], bool]) -> Callable[[], bool]:
    """``go`` that also turns False once the game runs; the game is looked for every ``GAME_POLL_S`` only, and
    only TWO answers in a row count (a failed ``tasklist`` reads as "playing" — it must not end the run)."""
    seen = [-GAME_POLL_S, 0]  # (when asked last, consecutive "playing" answers)

    def alive() -> bool:
        if not go():
            return False
        if time.monotonic() - seen[0] >= GAME_POLL_S:
            seen[0] = time.monotonic()
            seen[1] = seen[1] + 1 if playing() else 0
        return seen[1] < 2

    return alive


def noah_plays(unknown: bool = True) -> bool:
    """Rocket League is running. ``unknown`` is the answer when
    ``tasklist`` itself fails: True before a start (do not render); False in a running render, where
    ``tasklist`` fails under the render's own CPU load and must not kill it (17.12.: aborts after ~2 min)."""
    try:
        done = subprocess.run(["tasklist"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return unknown
    return unknown if done.returncode != 0 else "rocketleague" in done.stdout.lower()


NARRATORS = {"normal": "narr_dry", "horror": "narr_dark"}
_VOCAB = ("castkeys", "voices", "music", "fx", "set", "sky", "props", "sfx", "size", "face", "pose")


def vocabulary(kit: Path = KIT) -> dict[str, set[Any]]:
    """What the finished stories already use: a new word is only valid once a story has proven the engine
    knows it (the kit has no other list). A story that does not read teaches nothing."""
    v: dict[str, set[Any]] = {k: set() for k in _VOCAB}
    for path in sorted((kit / "stories").glob("*.json")):
        try:
            story = json.loads(path.read_text("utf-8"))
            if story.get("by") == "ace":
                continue  # made by Ace: it may only use words the hand-built, rendered stories proved
            one = _learn(story)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        for k in _VOCAB:
            v[k] |= one[k]
    v["voices"] |= set(NARRATORS.values())
    return v


def series_narrator(series: str, kit: Path = KIT) -> str | None:
    """The narrator Part 1 of this series was made with (every part keeps it), or None."""
    found: list[tuple[int, str]] = []
    for path in (kit / "stories").glob("*.json"):
        try:
            s = json.loads(path.read_text("utf-8"))
            if s.get("series") == series and s.get("narrator") in NARRATORS:
                found.append((int(s.get("part", 1)), s["narrator"]))
        except (OSError, ValueError, TypeError):
            continue
    return min(found)[1] if found else None


def set_narrator(data: dict[str, Any], series: str, kit: Path = KIT) -> None:
    """Narrator of a NEW story: the series' own if it has one, else what Claude picked (default normal)."""
    pick = series_narrator(series, kit) or data.get("narrator")
    data["narrator"] = pick if pick in NARRATORS else "normal"
    data.setdefault("voices", {})["me"] = NARRATORS[data["narrator"]]


def _learn(story: dict[str, Any]) -> dict[str, set[Any]]:
    v: dict[str, set[Any]] = {k: set() for k in _VOCAB}
    for c in story.get("cast", {}).values():
        v["castkeys"] |= set(c)
    v["voices"] |= set(story.get("voices", {}).values())
    for line in story["lines"]:
        v["music"].add(line.get("music"))
        v["fx"].add(line.get("fx"))
        for s in line["shots"]:
            v["set"].add(s["set"])
            v["sky"].add(s.get("sky"))
            v["size"].add(s["cam"].get("size"))
            v["props"] |= {p["type"] for p in s.get("props", [])}
            v["sfx"] |= {e[0] for e in s.get("sfx", [])}
            for a in s["actors"]:
                v["face"].add(a.get("face"))
                v["pose"].add(a.get("pose"))
    return v


def _num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and -120 <= x <= 120


def _pair(x: Any) -> bool:
    return isinstance(x, list) and len(x) in (2, 3) and all(_num(i) for i in x)


def validate(story: Any, vocab: dict[str, set[Any]]) -> list[str]:
    """The two end-card options of a story that is safe to narrate; ``RobloxError`` names the first defect."""

    def bad(why: str) -> RobloxError:
        return RobloxError(f"Die Geschichte ist nicht brauchbar: {why}")

    if not isinstance(story, dict) or not isinstance(story.get("title"), str) or not story["title"].strip():
        raise bad("Titel fehlt")
    cast, voices = story.get("cast"), story.get("voices", {})
    if not isinstance(cast, dict) or not 1 <= len(cast) <= 8 or not isinstance(voices, dict):
        raise bad("Figuren (cast) fehlen oder sind zu viele")
    for name, c in cast.items():
        if not isinstance(c, dict) or not set(c) <= vocab["castkeys"]:
            raise bad(f"Figur {name}: unbekannte Eigenschaft")
    if not all(v in vocab["voices"] for v in voices.values()):
        raise bad("unbekannte Stimme")
    lines = story.get("lines")
    if not isinstance(lines, list) or not MIN_LINES <= len(lines) <= MAX_LINES:
        raise bad(f"{MIN_LINES}-{MAX_LINES} Zeilen nötig")
    if story.get("format", "spooky") not in ("town", "spooky"):
        raise bad('format muss "town" oder "spooky" sein')
    first = lines[0].get("text", "") if isinstance(lines[0], dict) else ""
    if story.get("format") == "town" and not str(first).lower().startswith("in this town"):
        raise bad('ein Town-Video beginnt in der ersten Zeile mit "In this town" (Pflicht)')
    chars = 0
    for n, line in enumerate(lines, 1):
        if not isinstance(line, dict) or not isinstance(line.get("text"), str) or not line["text"].strip():
            raise bad(f"Zeile {n}: Text fehlt")
        say = line.get("say", line["text"])
        if not isinstance(say, str) or len(say) > 400 or len(line["text"]) > 400:
            raise bad(f"Zeile {n}: Text zu lang")
        chars += len(say)
        if line.get("speaker") not in cast and line.get("speaker") not in voices:
            raise bad(f"Zeile {n}: Sprecher unbekannt")
        if line.get("music") not in vocab["music"] or line.get("fx") not in vocab["fx"]:
            raise bad(f"Zeile {n}: Musik/Klang unbekannt")
        shots = line.get("shots")
        if not isinstance(shots, list) or not 1 <= len(shots) <= MAX_SHOTS:
            raise bad(f"Zeile {n}: Schüsse fehlen")
        total = 0.0
        seen = {
            a.get("id")
            for s in shots
            if isinstance(s, dict)
            for a in s.get("actors", [])
            if isinstance(a, dict)
        }
        if line["speaker"] != "me" and line["speaker"] not in seen and not line.get("fx"):
            raise bad(f"Zeile {n}: {line['speaker']} spricht, ist aber in keinem Bild")  # build.py refuses it
        for s in shots:
            if not isinstance(s, dict) or not _num(s.get("frac")) or s["frac"] <= 0:
                raise bad(f"Zeile {n}: frac fehlt")
            total += s["frac"]
            if s.get("set") not in vocab["set"] or s.get("sky") not in vocab["sky"]:
                raise bad(f"Zeile {n}: Bühne/Himmel unbekannt")
            cam = s.get("cam")
            if not isinstance(cam, dict) or cam.get("size") not in vocab["size"]:
                raise bad(f"Zeile {n}: Kamera fehlt")
            if "on" in cam and cam["on"] not in cast:
                raise bad(f"Zeile {n}: Kamera auf unbekannte Figur")
            if any(k in cam and not _pair(cam[k]) for k in ("pos", "look")):
                raise bad(f"Zeile {n}: Kamera-Zahlen")
            for p in s.get("props", []):
                if not isinstance(p, dict) or p.get("type") not in vocab["props"]:
                    raise bad(f"Zeile {n}: Requisite unbekannt")
                if not (_pair(p["at"]) if "at" in p else p.get("hand") in cast):  # on the ground or in a hand
                    raise bad(f"Zeile {n}: Requisite unbekannt")
            for e in s.get("sfx", []):
                if not isinstance(e, list) or len(e) != 2 or e[0] not in vocab["sfx"] or not _num(e[1]):
                    raise bad(f"Zeile {n}: Geräusch unbekannt")
            if not isinstance(s.get("actors"), list):
                raise bad(f"Zeile {n}: actors fehlt")
            for a in s["actors"]:
                if not isinstance(a, dict) or a.get("id") not in cast or not _pair(a.get("at")):
                    raise bad(f"Zeile {n}: Figur im Bild unbekannt")
                if a.get("face") not in vocab["face"] or a.get("pose") not in vocab["pose"]:
                    raise bad(f"Zeile {n}: Gesicht/Haltung unbekannt")
                if "to" in a and not _pair(a["to"]):
                    raise bad(f"Zeile {n}: Ziel-Zahlen")
        if total > 1.05:  # a short sum is fine: the last shot runs to the end of the line
            raise bad(f"Zeile {n}: die Anteile (frac) ergeben mehr als 1")
    if chars > MAX_CHARS:
        raise bad(f"{chars} Zeichen Sprache (höchstens {MAX_CHARS}) — das wäre zu teuer")
    options = None
    for line in lines[-4:]:
        for s in line["shots"]:
            got = s.get("choice")
            if (
                not isinstance(got, list)
                or len(got) != 2
                or not all(isinstance(o, str) and o.strip() for o in got)
                or (options is not None and got != options)
            ):
                raise bad("die letzten 4 Zeilen brauchen dieselbe Endkarte mit genau 2 Optionen")
            options = got
    return list(options or [])


def _authored_today(kit: Path) -> int:
    """New stories written today: a cap on the paid narration (its credits are shared with Ace's voice)."""
    today = datetime.now().date()
    count = 0
    for p in (kit / "stories").glob("*.json"):  # only Ace's own: make_stories.py rewrites the hand-built ones
        try:
            if json.loads(p.read_text("utf-8")).get("by") == "ace" and (
                datetime.fromtimestamp(p.stat().st_mtime).date() == today
            ):
                count += 1
        except (OSError, ValueError, AttributeError):
            continue
    return count


def _height(path: Path) -> int | None:
    probe = shutil.which("ffprobe")
    if probe is None:
        return None
    try:
        out = subprocess.run(
            [probe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30, check=False,
        ).stdout  # fmt: skip
        return int(out.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def next_id(kit: Path = KIT) -> str:
    nums = [int(p.stem) for p in (kit / "stories").glob("*.json") if _SID.match(p.stem)]
    return f"{max(nums, default=0) + 1:03d}"


def end_card(data: dict[str, Any], options: list[str]) -> None:
    """The 4 closing lines: always these words, each with a lively tag (Noah 17.12.: the flat `[deadpan]` card
    sounded "todesgelangweilt"; a delivery tag still opens every line (16.12.: a bare line drifted)."""
    a, b = ((s := o.strip().rstrip(".?! "))[:1].lower() + s[1:] for o in options)
    texts = ["What should I do next?", f"Should I {a}...", f"or {b}?", "Vote in the comments."]
    tags = ("curious", "thoughtful", "intrigued", "urgent")
    for line, text, tag in zip(data["lines"][-4:], texts, tags, strict=True):
        line["text"], line["say"] = text, f"[{tag}] {text}"


def _prompt(wish: str, brief: str, brain: str, part: int, kit: Path, fix: str = "") -> str:
    rules = SKILL.read_text("utf-8").split("---", 2)[-1] if SKILL.is_file() else ""
    example = json.loads((kit / "stories" / "004.json").read_text("utf-8"))
    example["lines"] = example["lines"][:2] + example["lines"][-4:]  # opening + end card are enough to copy
    end_card(example, example["lines"][-1]["shots"][0]["choice"])
    example["narrator"], example["voices"]["me"] = "normal", NARRATORS["normal"]
    example["format"] = "spooky"
    follow = f"\nThis is PART {part}. {brief}\n" if part > 1 else ""
    return (
        "You write ONE story for a Roblox-style short video as a single JSON object and nothing else "
        "(no markdown, no comments).\n\nRULES (the script rules apply to every line):\n"
        f"{rules[:7700]}\n\nSTRUCTURE: exactly this JSON shape (an example with only the first two and "
        f"the last four lines; write {MIN_LINES + 4}-{MAX_LINES - 6} lines). Use ONLY these values: "
        "sets cell/forest/hotel/hotelfront/office/prisonyard/room/street/warehouse/yard (hotel = corridor, "
        "office = a security booth with a desk and a monitor wall; the set must fit the story: a guard "
        "is never in a living room), sky day/night, music bounce/eerie/hiphop/none, "
        "fx far/phone/radio, faces angry/happy/neutral/sad/scared/smile/surprised/worried, poses "
        "dig/hold/idle/lean/point/run/scared/shrug/sit/skate/sleep/spin/think/type/walk (walk and run need "
        'a target "to": a figure that does not move stands; sleepers SIT on a chair, never lie on the '
        "floor), camera size close/face/medium, "
        "props banana/bandage/board/boat/box/car/chair/clock/desk/dog/door/drawing/fish/gate/heart/"
        "heli/hole/mirror/moneybag/"
        "mop/mound/sandwich/shovel/umbrella, sfx bark/boom/cash/chime/creak/dig/hit/knock/pop/rain/riser/"
        "static/sting/thud/"
        'tick/whoosh, voices laura/quentin/russell/spuds for characters. The narrator is speaker "me"; add '
        '"narrator": normal (everyday, funny, absurd, mystery: the default) or horror (monsters, skinwalker, '
        'haunted, real dread), by the vibe of YOUR story. Add "format": "town" ONLY if the wish asks for an '
        '"In this town" video: then the first words of line 1 MUST be "In this town," (mandatory), '
        'stating the strange law of the town; otherwise "format": "spooky" and the hook is the strangest or '
        "most dangerous moment (no town frame). The "
        f"whole spoken text must stay under {MAX_CHARS - 400} characters. The last four lines are the end "
        "card exactly like the example, with two options of your own. FORMAT: every prop is an OBJECT "
        '{"type": "umbrella", "at": [x, y, z]} or held: {"type": "umbrella", "hand": "<actor id>", '
        '"side": 1, "dx": 0.2, "dy": 0.4, "dz": 0.4, "scale": 1.5}, never a bare word; every actor has '
        '"id", "at": [x, z], "face", "pose"; every speaker except "me" is in a shot of its own line; '
        'the "frac" values of one line\'s shots add up to 1.\n\nEXAMPLE:\n'
        f"{json.dumps(example, ensure_ascii=False)}\n{follow}\nWISH: {' '.join(wish.split())[:MAX_WISH]}"
        + (f"\n\n{brain[:MAX_BRAIN]}" if brain else "")
        + (f"\n\nYOUR LAST ANSWER WAS REFUSED: {fix}\nReturn the complete corrected JSON." if fix else "")
    )


def author(
    wish: str,
    part: int,
    brief: str,
    brain: str,
    work: Path,
    go: Callable[[], bool],
    run: Run,
    kit: Path = KIT,
    fix: str = "",
) -> dict[str, Any]:
    from .limits import claude_path

    claude = claude_path()
    if claude is None:
        raise RobloxError("Die Claude-CLI fehlt — Videos gehen nur damit.")
    argv = [claude, "-p", "--model", "sonnet", "--tools", "", "--setting-sources", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--no-session-persistence",
            "--max-turns", "1", "--output-format", "json"]  # fmt: skip
    work.mkdir(parents=True, exist_ok=True)
    code, out = run(argv, _prompt(wish, brief, brain, part, kit, fix), work, CLAUDE_S, go)
    try:
        text = str(json.loads(out[out.index("{") :]).get("result", ""))
        story, _ = json.JSONDecoder().raw_decode(text[text.index("{") :])
    except (ValueError, AttributeError):
        raise RobloxError("Claude hat keine lesbare Geschichte geliefert — nichts bezahlt.") from None
    if code != 0:
        raise RobloxError("Claude hat keine Geschichte geliefert — nichts bezahlt.")
    return story


def make_part(
    wish: str,
    *,
    series: str,
    part: int = 1,
    story: str = "",
    hd: bool = False,
    brief: str = "",
    brain: str = "",
    go: Callable[[], bool] = lambda: True,
    run: Run | None = None,
    playing: Playing = noah_plays,
    kit: Path = KIT,
    work: Path | None = None,
    offline_check: Callable[[Callable[[], bool]], Path | None] | None = None,
) -> tuple[str, Path, list[str]]:
    """(story id, mp4, options). ``story`` = an existing story id to (re)render, e.g. in full quality."""
    if not _SERIES.match(series):
        raise RobloxError("Die Serie braucht einen kurzen Namen aus Kleinbuchstaben, Ziffern und Strichen.")
    if part < 1:
        raise RobloxError("Teil 1 oder höher.")
    if playing():
        raise RobloxError("Noah spielt gerade (Rocket League) — ich rendere erst, wenn es zu ist.")
    if not _LOCK.acquire(blocking=False):
        raise RobloxError("Es läuft schon ein Roblox-Video — eins nach dem anderen.")
    try:
        chrome = (offline_check or _offline)(go)
        run = run or (lambda argv, stdin, cwd, t, g: _guarded(argv, stdin, cwd, t, g, chrome=chrome))
        vocab = vocabulary(kit)
        sid = story
        if story:
            if not _SID.match(story) or not (kit / "stories" / f"{story}.json").is_file():
                raise RobloxError(f"Geschichte {story} gibt es nicht.")
            data = json.loads((kit / "stories" / f"{sid}.json").read_text("utf-8"))
            if "series" in data and (data["series"], data.get("part")) != (series, part):
                raise RobloxError(f"Geschichte {sid} gehört nicht zu Teil {part} von „{series}“.")
            if data.get("by") == "ace" and "series" not in data:
                raise RobloxError(f"Geschichte {sid} hat keine Serie.")
            done = kit / "out" / f"{sid}-hd.mp4"
            if (
                hd and done.exists()
            ):  # recovery: registering a finished full render failed — never render again
                if (_height(done) or 0) < 1000:
                    raise RobloxError(
                        f"Die Datei {done.name} ist keine volle Fassung — bitte von Hand prüfen."
                    )
                return sid, done, validate(data, vocab)
        else:
            if _authored_today(kit) >= MAX_PER_DAY:
                raise RobloxError(f"Heute schon {MAX_PER_DAY} neue Geschichten vertont — morgen wieder.")
            where = work or kit / "out" / "author"
            data = author(wish, part, brief, brain, where, go, run, kit)
            try:
                validate(data, vocab)
            except RobloxError as exc:  # one more try with the reason: Claude's first JSON often has one slip
                data = author(wish, part, brief, brain, where, go, run, kit, fix=str(exc))
        options = validate(data, vocab)  # before a cent is spent
        if not story:
            end_card(data, options)  # the wording is ours, Claude only picks the two options
            validate(data, vocab)  # again: a very long option must not slip past the length/budget limits
            set_narrator(data, series, kit)
        if story and "series" not in data and go():  # a hand-built story is bound by its first render here
            data.update(series=series, part=part)
            (kit / "stories" / f"{sid}.json").write_text(
                json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8"
            )
        if not story:
            if not go():
                raise RobloxError("Abgebrochen.")
            sid = next_id(kit)
            data.update(by="ace", series=series, part=part)  # a story belongs to ONE part (reuse is checked)
            (kit / "stories" / f"{sid}.json").write_text(
                json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8"
            )
        for name, argv, limit in (
            ("Vertonung", [sys.executable, "-P", str(kit / "narrate.py"), sid], 3600.0),
            # --low 0 = full quality even if ROBLOX_LOW is set in the environment
            (
                "Bau",
                [sys.executable, "-P", str(kit / "build.py"), sid, "--low", "0" if hd else "180"],
                BUILD_S,
            ),
        ):
            if not go():
                raise RobloxError("Abgebrochen.")
            if playing():
                raise RobloxError("Noah spielt jetzt (Rocket League) — ich höre auf; die Geschichte bleibt.")
            watch = partial(noah_plays, unknown=False) if playing is noah_plays else playing
            code, out = run(argv, "", kit, limit, stay_while_quiet(go, watch))  # the game ends a run too
            if code != 0:
                if watch():
                    raise RobloxError(
                        "Noah spielt jetzt (Rocket League) — ich höre auf; die Geschichte bleibt."
                    )
                raise RobloxError(f"{name} schlug fehl: {out.strip()[-300:]}")
        built = kit / "out" / f"{sid}.mp4"
        if not built.is_file():
            raise RobloxError(f"Die Datei fehlt (`{built}`).")
        if hd and (_height(built) or 0) < 1000:
            raise RobloxError("Der volle Bau ist nicht in voller Qualität geworden — nicht abgelegt.")
        # a file of its own per quality, inside the lock: the next run cannot overwrite what is registered
        path = built.with_name(f"{sid}-{'hd' if hd else 'test'}.mp4")
        if not go():
            raise RobloxError("Abgebrochen.")
        if hd and path.exists():  # a registered (maybe posted) clip is never overwritten
            raise RobloxError(f"Die volle Fassung von {sid} gibt es schon — nichts wird überschrieben.")
        built.replace(path)
        return sid, path, options
    finally:
        _LOCK.release()


def _offline(go: Callable[[], bool]) -> Path:
    chrome = render_chrome()
    require_offline(chrome, go)  # the same Firewall rule as every HyperFrames render
    return chrome
