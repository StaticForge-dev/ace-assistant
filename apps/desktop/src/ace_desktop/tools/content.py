"""Content as kernel tools (M6d, PLAN §12/§14).

* ``content.make_clips`` — ClipCutter cuts a video link into short clips (local files only; nothing posted).
* ``content.overview`` — the HUD window "Content" (clips, planned posts) + a short spoken status.
* ``social.plan`` — plan ONE post of a recorded clip to an allowlisted own channel. Autonomous only when the
  caption passes every deterministic check (PLAN §12) and the job is untainted (Noah's own command);
  otherwise Noah's approval card. The post binds clip fingerprint + text + channel + trigger.
* ``social.plan_clip`` — a finished clip with its own title, at Noah's time (sentence or „Posten“ button).
  Also offered to the voice brain (18.12.: „Plane die Roblox Videos … als TikTok-Entwurf“ built a NEW
  video instead): ``clip_id`` may be a finished Roblox video's series name, ``channel`` picks the account.
* ``social.cancel`` — cancel a planned post.

The other tools are not offered to the voice brain.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

from ace_kernel.tools import ToolRegistry
from loguru import logger

from ..agents import should_stop, traced
from ..content_desk import ContentError
from ..paths import repo_root
from . import Spoken, ToolEnv


def _short(done: list[str]) -> str:
    """Noah 18.12. (ADHS): „sag: beide Videos gehen sofort raus“ — not both titles, ids and times, read out.
    Only when every clip went the same, plain way; anything unusual (default time, odd text) stays in full."""
    whens = set()
    for line in done:
        when = re.search(r"Termin: (jetzt|\d\d?\.\d\d?\. \d\d:\d\d)", line)
        if "keine Uhrzeit" in line or not (when or "zum Senden bereit" in line):
            return " ".join(done)
        whens.add(when.group(1) if when else "jetzt")
    if len(whens) != 1:
        return " ".join(done)
    n, when = len(done), whens.pop()
    who = "Das Video" if n == 1 else "Beide Videos" if n == 2 else f"Alle {n} Videos"
    verb = "geht" if n == 1 else "gehen"
    return (
        f"{who} {verb} sofort raus."
        if when == "jetzt"
        else f"{who} {'ist' if n == 1 else 'sind'} für {when} geplant."
    )


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.content
    if desk is None:
        return

    @registry.tool(domain="content", operation="clip", mutating=True, data_class_out="personal")
    def make_clips(
        url: str, count: int = 3, min_len: int = 60, max_len: int = 120, moments: bool = False
    ) -> str:
        """ClipCutter schneidet Videos (url: Links mit Leerzeichen, je count Clips) in Hochformat-Clips;
        moments: beste Momente eines langen Streams/Videos (Chat-Ausraster, meistgesehen)."""
        return Spoken(desk.make_clips(url, count, min_len, max_len, bool(moments)))

    @registry.tool(domain="content", operation="clip", mutating=True, data_class_out="personal")
    def beat_cut(video: str, bpm: float, bars: int, preset: str = "hard") -> str:
        """Beat-Sync-Edit (Noahs Editor): Video (Link/Datei) auf BPM + Takte schneiden, 9:16, stumm."""
        env.killswitch.ensure_allowed()
        desk.check_beat(video, float(bpm), int(bars), preset, touch_fs=False)  # refused right away

        def run() -> None:
            try:
                desk.beat_cut(video, float(bpm), int(bars), preset)
            except Exception as exc:  # noqa: BLE001 — the HUD says what went wrong
                logger.warning(f"Beat-Sync: {exc}")
            hub = env.hud
            if hub is not None and hub.connected and not env.killswitch.is_set():
                hub.publish({"kind": "window", "payload": desk.window()})

        threading.Thread(target=traced("producer", "Beat-Sync", run), name="beat-sync", daemon=True).start()
        return Spoken("Beat-Sync schneidet — der Edit erscheint im Content-Fenster. Urheberrecht beachten.")

    @registry.tool(domain="social", operation="publish", mutating=True, data_class_out="personal")
    def clips_auto(url: str, count: int = 3, platform: str = "", day: str = "", time: str = "") -> str:
        """Clips aus Links (Leerzeichen), den besten auf Noahs Kanal planen (Zeit von Noah, sonst 19 Uhr)."""
        channel, due, default = desk.auto_target(platform, day, time)  # refused before anything starts
        trigger = desk.noah_trigger()
        job = desk.start_clips(url, count, 60, 120)

        def allowed() -> bool:
            return not env.killswitch.is_set() and not should_stop()

        def run() -> None:
            try:
                said = desk.plan_best(job, channel, due, trigger, allowed)
            except Exception as exc:  # noqa: BLE001 — the HUD says what went wrong
                said = str(exc)
                logger.warning(f"Clips automatisch: {exc}")
            hub = env.hud
            if hub is not None and hub.connected and not env.killswitch.is_set():
                hub.publish({"kind": "toast", "payload": {"tone": "info", "text": said[:300]}})
                hub.publish({"kind": "window", "payload": desk.window()})

        threading.Thread(
            target=traced("producer", "Clips automatisch", run), name="clips-auto", daemon=True
        ).start()
        when = f"{due:%d.%m. %H:%M}" + (" (Standardzeit — noch keine Reichweiten-Zahlen)" if default else "")
        return Spoken(
            f"ClipCutter schneidet {count} Clips; den besten plane ich für {channel.label}, {when}. "
            "Fremdes Material: Urheberrecht beachten."
        )

    @registry.tool(domain="social", operation="publish", mutating=True, data_class_out="personal")
    def moments_auto(url: str, count: int = 10, platform: str = "") -> str:
        """GTA-/Stream-Highlights (url: Links mit Leerzeichen): jeden Clip eines Listen-Creators planen."""
        trigger = desk.noah_trigger()
        job = desk.start_clips(url, max(1, min(int(count), 30)), 60, 120, True)

        def allowed() -> bool:
            return not env.killswitch.is_set() and not should_stop()

        def run() -> None:
            try:
                said = desk.plan_moments(job, trigger, allowed, platform)
            except Exception as exc:  # noqa: BLE001 — the HUD says what went wrong
                said = str(exc)
                logger.warning(f"GTA-Clips: {exc}")
            hub = env.hud
            if hub is not None and hub.connected and not env.killswitch.is_set():
                hub.publish({"kind": "toast", "payload": {"tone": "info", "text": said[:300]}})
                hub.publish({"kind": "window", "payload": desk.window()})

        threading.Thread(
            target=traced("producer", "GTA-Clips", run), name="moments-auto", daemon=True
        ).start()
        if not desk.settings.clip_creators:
            return Spoken(f"ClipCutter sucht die besten Momente ({job}). Deine Creator-Liste ist noch leer — "
                          "ich schneide nur, geplant wird nichts.")  # fmt: skip
        return Spoken(
            f"ClipCutter sucht die besten Momente ({job}); jeden Clip eines Creators auf deiner Liste "
            f"plane ich, heute {desk.clips_today()} pro Tag und Plattform, mit „Clip: <Creator>“."
        )

    @registry.tool(domain="content", operation="read", mutating=False, data_class_out="personal")
    def overview() -> str:
        """Zeigt das Content-Fenster (fertige Clips, geplante Posts) und sagt kurz den Stand."""
        clips = desk.register_clips()
        hub = env.hud
        if hub is not None and hub.connected:
            env.killswitch.ensure_allowed()
            hub.publish({"kind": "window", "payload": desk.window()})
            # the finished clips to watch (media window, PLAN §6) — also when empty: no stale list
            hub.publish({"kind": "window", "payload": desk.clips_window()})
        planned = sum(1 for p in desk.posts.recent(50) if p.state == "planned")
        return Spoken(f"{len(clips)} Clips bereit, {planned} Posts geplant. Details im Content-Fenster.")

    @registry.tool(domain="social", operation="publish", mutating=True, data_class_out="personal",
                   risk_for=desk.plan_risk)  # fmt: skip
    def plan(clip_id: str, channel: str, title: str = "", caption: str = "", when: str = "") -> str:
        """Plant einen Post eines fertigen Clips auf einen eigenen Kanal (when = ISO-Zeit mit Zeitzone)."""
        return Spoken(desk.plan_post(clip_id, channel, title, caption, when))

    def waiting_videos() -> list[tuple[str, Any]]:
        """Finished Roblox videos that wait for their post: (series, clip) — all of them, newest file last."""
        from ..series_vote import SeriesVotes, VoteError

        try:
            waiting = SeriesVotes(env.data_dir / "series_votes.json").waiting()
        except VoteError:
            waiting = []
        return [(e["series"], c) for e in waiting if (c := desk.clip_by_sha(e["sha"])) is not None]

    def story_of(clip: Any) -> dict[str, Any]:  # stories/009.json <- 009-hd.mp4
        try:
            name_ = f"{Path(clip.path).stem[:3]}.json"
            data = json.loads((repo_root() / "tools" / "roblox_video" / "stories" / name_).read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def roblox_clip(name: str) -> tuple[str, str]:
        """A finished Roblox video by its series name („Room 313“ = room313) -> (clip id, story title).
        An unknown name lists what is finished, so the brain/Noah can pick — never a guess."""
        flat = lambda s: re.sub(r"[^a-z0-9]", "", s.casefold())  # noqa: E731
        filler = r"\b(?:roblox|videos?|kurzvideos?|clips?|das|die|den|der)\b"
        name = re.sub(filler, " ", name, flags=re.I).strip() or name
        found = waiting_videos()

        def listed(items: list[tuple[str, Any]]) -> str:
            return "; ".join(f"{s} („{story_of(c).get('title') or c.id}“)" for s, c in items) or "keins"

        key = flat(name)
        exact: list[tuple[str, Any]] = []
        loose: list[tuple[str, Any]] = []
        for series, clip in found:
            story = story_of(clip)
            aka = story.get("aka")
            akas = [x for x in aka if isinstance(x, str)] if isinstance(aka, list) else []
            if key and key in (flat(series), *map(flat, akas)):
                exact.append((series, clip))
            elif len(key) >= 5 and key in flat(str(story.get("title", ""))):
                loose.append((series, clip))
        for hits in (exact, loose):  # exact series/alias beats a title word; two hits: ask
            if len(hits) == 1:
                return hits[0][1].id, str(story_of(hits[0][1]).get("title", ""))
            if hits:
                many = listed(hits)
                raise ContentError(f"„{name}“ passt auf mehrere fertige Videos: {many}. Welches?")
        raise ContentError(f"Kein fertiges Roblox-Video „{name}“. Fertig sind: {listed(found)}.")

    _ALL = re.compile(r"^(?:beide|beiden|alle|alles|diese|die\s+(?:videos?|clips?|zwei|2))\b", re.I)

    @registry.tool(domain="social", operation="publish", mutating=True, data_class_out="personal")
    def plan_clip(
        clip_id: str = "", platform: str = "", day: str = "", time: str = "", channel: str = ""
    ) -> str:
        """Plant FERTIGE Clips/Videos auf Noahs Konto (kein neues Video!) und „schick mir die Videos als
        TikTok-Entwurf“ = genau das. clip_id = Serienname(n) eines fertigen Roblox-Videos (camera, room313,
        mehrere mit Komma) oder „beide“/„alle“ oder Clip-Nr.; leer: der beste des neuesten Auftrags.
        platform nur youtube|tiktok|instagram; channel = Konto (6demoboy7 = „6:7“); time = HH:MM oder
        „jetzt“ (sofort rausschicken); ein schon geplanter Clip wird verschoben. NIE nach etwas fragen,
        das im Arbeitsstand schon steht."""
        names = [n.strip() for n in re.split(r"[,;&]|\bund\b", clip_id, flags=re.I) if n.strip()]
        if len(names) == 1 and _ALL.match(names[0]) and desk.clip(names[0]) is None:
            waiting = waiting_videos()
            both = re.match(r"(?:beide|beiden|die\s+(?:zwei|2))\b", names[0], re.I) is not None
            if not waiting or (both and len(waiting) != 2):  # „beide“ = two; else ask (Codex r3)
                have = "; ".join(f"{s}" for s, _ in waiting) or "keins"
                raise ContentError(f"Welche Videos genau? Fertig und wartend: {have}.")
            names = [s for s, _ in waiting]
        done: list[str] = []
        problems: list[str] = []
        for name in names or [""]:
            title, cid = "", name
            try:
                if name and desk.clip(name) is None:
                    cid, title = roblox_clip(name)
                done.append(desk.plan_clip(cid, platform, day, time, channel, title))
            except ContentError as exc:
                problems.append(str(exc))
        if problems and not done:
            raise ContentError(" ".join(dict.fromkeys(problems)))
        hub = env.hud
        if hub is not None and hub.connected:
            hub.publish({"kind": "window", "payload": desk.window()})
        return Spoken(" ".join([_short(done), *problems]) if done else " ".join(problems))

    @registry.tool(domain="social", operation="cancel", mutating=True, data_class_out="personal")
    def cancel(post_id: str) -> str:
        """Sagt einen geplanten Post ab."""
        said = desk.cancel_post(post_id)
        hub = env.hud
        if hub is not None and hub.connected:
            hub.publish({"kind": "window", "payload": desk.window()})
        return Spoken(said)
