"""Higgsfield studio + ChatGPT images as kernel tools.

* ``studio.image`` — „Mach mir ein Bild von …“: one image via the ChatGPT subscription (``image_gen``).
* ``studio.short_video`` — „Mach mir ein kurzes Video über …“: Claude subscription + local HyperFrames render
  (``video_gen``), then a clip on the content desk.
* ``studio.video`` — „Mach aus dem Trend von heute ein AI-Video“: idea + prompt from the newest trend page
  and the most the video may cost (free). Then the price question (M9c): ``studio.video_render`` with exactly
  this prompt and price goes through the kernel and ALWAYS asks (its own ``ask:`` rule, policy.yaml cannot
  loosen it) — Noah's card/Telegram yes is bound to these arguments; only then the Core reservation and the
  one paid call. Runs in the background; the HUD window shows the result.

``studio.short_video`` + ``studio.image`` are offered to the voice brain for „mach … Video/Bild“ sentences
(live 2026-11-06); the paid ``studio.video`` only by reflex. Every finished or failed run is noted in the
action log (M9a) — only then may Ace say it is done.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from ace_kernel.executor import RUNNING_CONTEXT
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from loguru import logger

from .. import action_log
from ..agents import should_stop, traced
from . import Spoken, ToolEnv


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    @registry.tool(domain="studio", operation="image", mutating=True, data_class_out="public")
    def image(wish: str) -> str:
        """Macht über Noahs ChatGPT-Abo ein Bild nach seiner Beschreibung und öffnet es."""
        env.killswitch.ensure_allowed()

        def run() -> None:
            from ..image_gen import generate

            go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731
            try:
                path = generate(wish, env.data_dir / "images", go)
            except Exception as exc:  # noqa: BLE001 — the reason goes to the HUD, never a silent end (Codex)
                text, made = f"**Kein Bild:** {str(exc)[:300]}", False
            else:
                text, made = f"Fertig: `{path}`", path.is_file()  # proof = the file, never the wording
                if go():
                    try:
                        os.startfile(path)
                    except OSError:
                        text += " (Bildbetrachter ließ sich nicht öffnen)"  # the HUD still names the file
            action_log.note("studio.image", ok=made, text=text)
            hub = env.hud
            if hub is not None and hub.connected and go():
                hub.publish({"kind": "window", "payload": {
                    "id": "app-image", "type": "markdown", "title": "Bild", "workspace": "content",
                    "monitor": "os", "data": {"text": text}, "actions": []}})  # fmt: skip

        threading.Thread(target=traced("producer", "Bild", run), name="image", daemon=True).start()
        return Spoken("Ich mache das Bild — dauert etwa eine Minute.")

    @registry.tool(domain="studio", operation="short_video", mutating=True, data_class_out="public")
    def short_video(wish: str, parts: int = 1) -> str:
        """Macht über Noahs Claude-Abo ein kurzes Hochkant-Video (lokal gerendert, auf Wunsch in 3D) und legt
        es als Clip ab; parts = 2–10 macht eine Serie als fortlaufende Geschichte (Teil 1/n …)."""
        from ..video_gen import MAX_PARTS

        env.killswitch.ensure_allowed()
        count = max(1, min(int(parts or 1), MAX_PARTS))
        go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731

        def show(text: str) -> None:
            hub = env.hud
            if hub is not None and hub.connected and go():
                hub.publish({"kind": "window", "payload": {
                    "id": "app-short-video", "type": "markdown", "title": "Video", "workspace": "content",
                    "monitor": "os", "data": {"text": text}, "actions": []}})  # fmt: skip

        def keep(path: Any, label: str) -> str:
            """One finished file: noted as proof (M9a), planned like a ClipCutter clip."""
            from ..video_gen import has_audio

            if not path.is_file():  # never „fertig“ without the file (Codex M9a r2)
                text = f"**Kein Video:** die Datei fehlt (`{path}`)."
                action_log.note("studio.short_video", ok=False, text=text)
                return text
            text = f"{label}: `{path}`" + ("" if has_audio(path) else " (ohne Ton)")
            # proof = the file, logged BEFORE anything else could add an error text to it (Codex r3)
            action_log.note("studio.short_video", ok=path.is_file(), text=text)
            if env.content is not None and go():
                try:
                    env.content.add_clip(path, "short-video", go)
                except Exception as exc:  # noqa: BLE001 — the video stays, only planning is missing
                    text += f" (nicht als Clip abgelegt: {str(exc)[:200]})"
            return text

        def open_file(path: Any) -> str:
            if not go():
                return ""
            try:
                os.startfile(path)
            except OSError:
                return " (Player ließ sich nicht öffnen)"
            return ""

        def run() -> None:
            from ..vault_search import work_lines
            from ..video_gen import make, make_series

            brain = work_lines(wish)
            if count == 1:
                try:
                    path = make(wish, env.data_dir / "videos", go, brain=brain)
                except Exception as exc:  # noqa: BLE001 — the reason goes to the HUD, never a silent end
                    text = f"**Kein Video:** {str(exc)[:300]}"
                    action_log.note("studio.short_video", ok=False, text=text)
                else:
                    text = (
                        keep(path, "Fertig") + " — planbar mit „Plane den neuesten Clip …“." + open_file(path)
                    )
                show(text)
                return
            lines: list[str] = []

            def on_part(i: int, path: Any) -> None:
                lines.append(keep(path, f"Teil {i}/{count} fertig"))
                show("\n\n".join(lines))

            try:
                paths = make_series(wish, count, env.data_dir / "videos", go, on_part=on_part, brain=brain)
            except Exception as exc:  # noqa: BLE001 — what is done stays; the reason goes to the HUD
                text = f"**Serie abgebrochen:** {str(exc)[:300]}"
                action_log.note("studio.short_video", ok=False, text=text)
                lines.append(text)
            else:
                done = f"**Serie fertig:** {len(paths)} von {count} Teilen."
                # only now may Ace say „die Serie ist fertig“ (a first part proves no series, Codex r3)
                action_log.note("studio.series", ok=len(paths) == count and all(p.is_file() for p in paths),
                                text=done)  # fmt: skip
                lines.append(done + open_file(paths[0]))
            show("\n\n".join(lines))

        threading.Thread(target=traced("producer", "Video", run), name="short-video", daemon=True).start()
        if count == 1:
            return Spoken("Ich mache das Video — dauert ein paar Minuten.")
        return Spoken(f"Ich plane die Serie und mache {count} Teile nacheinander — das dauert eine Weile.")

    @registry.tool(domain="studio", operation="roblox_video", mutating=True, data_class_out="public")
    def roblox_video(wish: str, series: str, part: int = 1, story: str = "", hd: bool = False) -> str:
        """Macht ein Roblox-Stil-Video (Teil einer Serie, endet mit A/B-Abstimmung): schreibt die Geschichte,
        vertont sie (ElevenLabs) und baut einen 180p-Test; hd=True mit story=<Nr> baut ihn in voller Qualität
        und legt ihn als Clip ab. Teil 2+ folgt dem Abstimmungsergebnis. Gepostet wird nichts.
        Baut IMMER ein NEUES Video — ein fertiges nur planen/posten: social_plan_clip."""
        env.killswitch.ensure_allowed()
        go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731

        def show(text: str) -> None:
            hub = env.hud
            if hub is not None and hub.connected and go():
                hub.publish({"kind": "window", "payload": {
                    "id": "app-roblox-video", "type": "markdown", "title": "Roblox-Video",
                    "workspace": "content",
                    "monitor": "os", "data": {"text": text}, "actions": []}})  # fmt: skip

        def run() -> None:
            from ..content_desk import sha256_file
            from ..roblox_video import make_part, noah_plays
            from ..series_vote import SeriesVotes, VoteError
            from ..vault_search import work_lines
            from ..video_gen import VideoError

            votes = SeriesVotes(env.data_dir / "series_votes.json")
            try:
                brief = (
                    votes.brief_for(series, part) if part > 1 else ""
                )  # the viewers' choice, or the reason
                sid, path, options = make_part(
                    wish, series=series, part=part, story=story, hd=hd, brief=brief,
                    brain=work_lines(wish) if wish else "", go=go, work=env.data_dir / "videos" / "roblox",
                )  # fmt: skip
                text = f"Geschichte {sid}, Teil {part} von „{series}“ gebaut: `{path}`"
                ok = path.is_file()  # proof = the file
                if hd and ok and env.content is not None:
                    # promise first: one without a clip is harmless, a clip without one is never tracked
                    if not go():
                        raise VideoError("Abgebrochen.")
                    votes.promise(series, part, sha256_file(path), options)
                    env.content.add_clip(path, "roblox-video", go)
                    text += " — als Clip abgelegt (A/B: " + " / ".join(options) + ")."
                elif not hd:
                    text += f" — Test in 180p, nicht zum Posten. In voller Qualität: Geschichte {sid} mit hd."
                try:
                    if go() and not noah_plays():  # never a player window over his game
                        os.startfile(path)
                except OSError:
                    text += " (Player ließ sich nicht öffnen)"
            except (VideoError, VoteError) as exc:
                text, ok = f"**Kein Roblox-Video:** {str(exc)[:300]}", False
            except Exception as exc:  # noqa: BLE001 — the reason goes to the HUD, never a silent end
                text, ok = f"**Kein Roblox-Video:** {type(exc).__name__}: {str(exc)[:200]}", False
            action_log.note("studio.roblox_video", ok=ok, text=text)
            show(text)

        threading.Thread(
            target=traced("producer", "Roblox-Video", run), name="roblox-video", daemon=True
        ).start()
        return Spoken(
            "Ich schreibe die Geschichte und baue das Video — etwa eine Viertelstunde, nichts wird gepostet."
        )

    @registry.tool(domain="studio", operation="open_videos", mutating=True, data_class_out="public")
    def open_videos(count: int = 1) -> str:
        """Öffnet Noahs neueste fertige Videos NUR LOKAL im Player am PC (zum Ansehen);
        count = 1–10. NICHT für „schick mir die Videos“, „als TikTok-Entwurf“, „poste sie“:
        das ist social_plan_clip."""
        from ..video_gen import VideoError

        env.killswitch.ensure_allowed()
        root = (env.data_dir / "videos").resolve()

        def own(p: Any) -> bool:
            """A real file directly in one of Ace's run folders — no link, no junction (Codex r3)."""
            try:
                return (
                    not p.is_symlink()
                    and not p.parent.is_symlink()
                    and p.is_file()
                    and p.resolve().parent.parent == root
                )
            except OSError:
                return False

        candidates = (p for pattern in ("*/clip_*.mp4", "*/teil_*.mp4") for p in root.glob(pattern))
        found = sorted((p for p in candidates if own(p)), key=lambda p: p.stat().st_mtime, reverse=True)[
            : max(1, min(int(count or 1), 10))
        ]
        if not found:  # an error, never a success: „geöffnet“ must stay unproven (Codex r3)
            raise VideoError("Ich habe noch kein fertiges Video, das ich öffnen könnte.")
        opened = []
        for path in reversed(found):  # oldest first: the newest ends up in front
            env.killswitch.ensure_allowed()
            try:
                os.startfile(path)
            except OSError:
                continue
            opened.append(path)
        if not opened:
            raise VideoError("Der Player ließ sich nicht öffnen.")
        names = ", ".join(f"`{p}`" for p in opened)
        return f"Ich öffne {len(opened)} Video{'s' if len(opened) != 1 else ''}: {names}"

    desk: Any = env.studio
    if desk is None:
        return

    def publish(windows: list[dict[str, Any]]) -> None:
        hub = env.hud
        for window in windows:  # the idea first, then the video to watch (if it could be fetched)
            if hub is not None and hub.connected and not env.killswitch.is_set():
                hub.publish({"kind": "window", "payload": window})

    def failed(exc: Exception) -> list[dict[str, Any]]:
        logger.warning(f"Studio: {exc}")
        return [{"id": "app-studio", "type": "markdown", "title": "AI-Video", "workspace": "content",
                 "monitor": "os", "data": {"text": f"**Nicht geklappt:** {str(exc)[:300]}"},
                 "actions": []}]  # fmt: skip

    @registry.tool(domain="studio", operation="video", mutating=True, data_class_out="public")
    def video(wish: str = "") -> str:
        """Macht ein realistisches KI-Video: aus Noahs Wunsch (wish) oder, ohne Wunsch, aus dem neuesten
        Video-Trend erst Idee + Prompt; das Video selbst kostet Credits und läuft erst nach Noahs Ja auf der
        Preis-Karte (studio.video_render)."""
        env.killswitch.ensure_allowed()
        outer = RUNNING_CONTEXT.get()
        actor = outer.actor if outer is not None else "noah"
        origin = [dict(p) for p in outer.provenance] if outer is not None else []

        def run() -> None:
            go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731
            try:
                idea, cost, why = desk.quote(go, wish)
            except Exception as exc:  # noqa: BLE001 — show the reason, never a crash
                publish(failed(exc))
                return
            if cost is None:  # no price, no Core, Higgsfield off: the idea only, with the honest reason
                publish([desk.idea_window(idea, f"Kein Video: {why}")])
                return
            if not go():
                return
            args = {"title": idea.title, "idea": idea.idea, "prompt": idea.prompt,
                    "trend_page": idea.trend_page, "max_credits": cost}  # fmt: skip
            ctx = ExecContext(actor=actor, host="desktop", live=True)
            # the whole origin of the sentence goes along (a wish is the caller's own words, tainted or not);
            # a trend page adds web content (PLAN §12 transformation rule)
            for entry in origin:
                ctx.provenance.append(dict(entry))
            if idea.trend_page or not origin:
                ctx.add_provenance("web" if idea.trend_page else "noah")
            try:
                asked = env.ask_noah is not None and env.ask_noah("studio.video_render", args, ctx)
            except Exception as exc:  # noqa: BLE001 — the idea still shows, with the honest reason (Codex)
                logger.warning(f"Studio-Preisfrage: {exc}")
                asked = False
            status = (
                f"Kostet höchstens {cost} Higgsfield-Credits — die Freigabe-Karte wartet auf dein Ja."
                if asked
                else "Kein Video: die Preis-Frage ließ sich nicht stellen (Ace-OS/Telegram nicht erreichbar)."
            )
            publish([desk.idea_window(idea, status)])

        threading.Thread(target=traced("producer", "AI-Idee", run), name="studio", daemon=True).start()
        return Spoken("Ich mache die Idee — den Preis fürs Video frage ich dich, bevor es etwas kostet.")

    def price_question(args: dict[str, Any]) -> str:
        """M9c: Higgsfield never without Noah's yes — always a card, whatever policy.yaml says."""
        return f"ask:Higgsfield-Video kostet höchstens {args.get('max_credits')} Credits — nur mit deinem Ja"

    @registry.tool(domain="studio", operation="video_render", mutating=True, data_class_out="public",
                   risk_for=price_question)  # fmt: skip
    def video_render(title: str, idea: str, prompt: str, trend_page: str, max_credits: int) -> str:
        """Erstellt das private Higgsfield-Video zu genau diesem Prompt — höchstens max_credits Credits."""
        from ..studio_desk import Idea

        env.killswitch.ensure_allowed()
        chosen = Idea(trend_page, title, idea, prompt)

        def run() -> None:
            go = lambda: not env.killswitch.is_set() and not should_stop()  # noqa: E731
            try:
                windows, _spoken = desk.render(chosen, int(max_credits), go)
            except Exception as exc:  # noqa: BLE001 — show the reason, never a crash
                windows = failed(exc)
            publish(windows)

        threading.Thread(target=traced("producer", "AI-Video", run), name="studio", daemon=True).start()
        return Spoken("Ich mache das AI-Video — das Ergebnis erscheint im HUD.")
