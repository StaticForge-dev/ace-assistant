"""Performance back into the Brain (PLAN §13b „Analyst trägt die Performance nach → das Playbook lernt“).

Once a day (``services.BrainClock``) for every post that is online on YouTube:

1. **Numbers** — the public counters of Noah's own videos (YouTube Data API ``videos?part=statistics``: views,
   likes, comments; one quota unit per 50 videos) into ``video_stats`` (one row per post and day). Nothing is
   estimated: a counter YouTube hides stays empty.
2. **AI-Video notes** — a note of the studio (``sources/AI-Video-<Datum>.md``) whose artifact is the posted
   file (``Artefakt (Core): studio-<sha256[:24]>``) gets its line ``- Performance …`` replaced with today's
   numbers; which posts belong to a note is decided on the text being edited (Noah may change it meanwhile).
3. **Weekly page** — on the first run of a week ``sources/Video-Performance-<Montag>.md``: all posted videos
   ranked by views, then Top/Flop of the week before (hook, creator, length — only with enough numbers),
   linked to [[Content]] and [[Viral-Video-Playbook]], filed in ``index.md`` + ``log.md``
   (vault schema: one dated source page, never replacing a file). That is what the playbook learns from. The
   page's text is kept in ``performance_pages`` BEFORE it is written, so a run cut off after the page and
   before the filing writes the same text again ("ours") and files it then.

A day counts as done only when every step went through; a stop (``go``) between API calls or vault writes
leaves it open for the next round. No vault (folder missing, e.g. OneDrive not synced) → the numbers are
still kept; the vault steps wait. Titles are Noah's own texts; they are put on one line and lose
``[[``/``]]``/``|`` so they cannot add links or break the table.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

from .brain_keeper import BERLIN, BrainError, _line, file_index, file_log

API = "https://www.googleapis.com/youtube/v3"
BATCH = 50
PAGE = 500  # posts read from the journal per step — all of them, page by page
# shortcut: under this many views, or under twice the weakest, no winner is named; tune once there is data
WINNER = 100
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
LATE = timedelta(hours=6)  # a draft without its own hook: posted this soon after, or not matched
_PERFORMANCE = re.compile(r"^- Performance[^\n]*$", re.M)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_stats (
    post_id TEXT NOT NULL, day TEXT NOT NULL, views INTEGER, likes INTEGER, comments INTEGER,
    found INTEGER NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (post_id, day));
CREATE TABLE IF NOT EXISTS performance_runs (day TEXT PRIMARY KEY, brain_done INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS performance_pages (
    name TEXT PRIMARY KEY, text TEXT NOT NULL, summary TEXT NOT NULL, day TEXT NOT NULL,
    published INTEGER NOT NULL DEFAULT 0, filed INTEGER NOT NULL DEFAULT 0);
"""


class PerformanceError(RuntimeError):
    """German, goes to Noah as is."""


class Stopped(Exception):
    """``go`` turned false: the run ends here, the day stays open."""


@dataclass(frozen=True)
class Numbers:
    views: int | None
    likes: int | None
    comments: int | None
    #: False: YouTube gave nothing for this video (deleted, private, not asked: odd id) — „keine Daten“
    found: bool = True


MISSING = Numbers(None, None, None, found=False)


def _count(value: Any) -> int | None:
    text = str(value) if isinstance(value, int | str) else ""
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 15 else None


def youtube_numbers(
    youtube: Any, ids: list[str], go: Callable[[], bool] = lambda: True
) -> dict[str, Numbers]:
    """Public counters of these videos (only ids of the right shape are asked for); ``go`` between calls."""
    wanted = [i for i in dict.fromkeys(ids) if _VIDEO_ID.match(i)]
    found: dict[str, Numbers] = {}
    for start in range(0, len(wanted), BATCH):
        if not go():
            raise Stopped
        part = wanted[start : start + BATCH]
        status, _h, raw = youtube._request(
            "GET", f"{API}/videos?part=statistics&id={','.join(part)}", None, youtube._auth(), 20.0
        )
        if status != 200:
            raise PerformanceError(f"YouTube antwortet {status}")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, AttributeError):
            raise PerformanceError("YouTube-Antwort unlesbar") from None
        # the shape is checked before anything counts: a broken answer must never read as „nicht abrufbar“
        items = data.get("items", []) if isinstance(data, dict) else None
        if not isinstance(items, list) or not all(
            isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("statistics", {}), dict)
            for i in items
        ):
            raise PerformanceError("YouTube-Antwort hat eine unerwartete Form")
        for item in items:
            if item["id"] not in part:
                continue  # only what was asked for
            stats = item.get("statistics", {})
            found[str(item["id"])] = Numbers(
                _count(stats.get("viewCount")),
                _count(stats.get("likeCount")),
                _count(stats.get("commentCount")),
            )
    return found


def _hook(caption: str) -> str:
    """The words of a caption without hashtags, handles and the „Clip: <creator>“ credit, plain and lower."""
    text = re.sub(r"(?i)\bclip:\s*\S+|[#@]\w+", " ", caption)
    return " ".join(re.sub(r"[^\w ]", " ", text.casefold()).split())


def tiktok_numbers(posts: list[Any], videos: list[Any], more: bool = False) -> dict[str, Numbers]:
    """Noah posts a TikTok draft himself: its video came after the draft
    and holds the draft's hook — or, a draft without a hook of its own (Noah wrote his own text), is the ONLY
    video naming the clip's creator within ``LATE`` of it. Only one-to-one matches count: two candidates or a
    video claimed twice, and nothing is guessed. ``more``: TikTok has older videos than ``videos`` — a draft
    older than the oldest one seen may have an unseen candidate and is left out (Codex 14.12.)."""
    seen_from = min((v.when for v in videos if v.when is not None), default=None)
    pairs: dict[str, Any] = {}
    for post in posts:
        since = post.started_at or post.due_at  # the upload began (a draft can be posted only after it)
        if not since:
            continue
        start = from_wire(since)
        drafted = start - timedelta(minutes=5)  # TikTok's clock vs ours
        if more and (seen_from is None or drafted < seen_from):
            continue
        after = [v for v in videos if v.when is not None and v.when >= drafted]
        hook = _hook(post.caption)
        if len(hook) >= 15:
            found = [v for v in after if f" {hook} " in f" {_hook(v.text)} "]
        else:  # „#ad Clip: Casey #casey“ fits every clip: the creator and the time must say it
            names = re.findall(r"(?i)\bclip:\s*(\w+)", post.caption)
            found = [
                v for v in after
                if names and v.when <= start + LATE and (not hook or f" {hook} " in f" {_hook(v.text)} ")
                and all(re.search(rf"(?i)\b{re.escape(n)}\b", v.text) for n in names)
            ]  # fmt: skip
        if len(found) == 1:
            pairs[post.id] = found[0]
    claimed = Counter(v.id for v in pairs.values())
    return {pid: Numbers(v.views, v.likes, v.comments) for pid, v in pairs.items() if claimed[v.id] == 1}


def _num(value: int | None) -> str:
    return "–" if value is None else f"{value:,}".replace(",", ".")


def _title(text: str) -> str:
    """One line, no wiki link or table syntax (Noah's own title, but it lands in a table)."""
    clean = re.sub(r"[\[\]|`]", "", " ".join(text.split()))
    return _line(clean, 80) or "ohne Titel"


def _without_line(text: str, line: str) -> str | None:
    """``text`` without the first line that is EXACTLY ``line`` (a line Noah changed in any way stays)."""
    lines = text.splitlines(keepends=True)
    for i, current in enumerate(lines):
        if current.rstrip("\r\n") == line:
            return "".join(lines[:i] + lines[i + 1 :])
    return None


def _where(post: Any) -> str:
    return "TikTok" if post.platform == "tiktok" else "YouTube"


def _marker(post: Any) -> str:
    return f"studio-{post.artifact_sha[:24]}" if post.artifact_sha else ""


def _vote_note(d: dict[str, Any]) -> str:
    where = f"{d['series']} Teil {d['part']}"
    if d["winner"] == "tie":
        why = d["note"] or "Gleichstand oder zu wenig Stimmen"
        return f"Abstimmung {where}: kein klares Ergebnis ({why}) — du entscheidest"
    v = d["votes"]
    return (
        f"Abstimmung {where}: {d['winner']} gewinnt (A {v['A']} / B {v['B']}) — nächster Teil geht so weiter"
    )


class PerformanceKeeper:
    """The Analyst's daily run; ``run_day(go)`` like the Brain-Keeper (``services.BrainClock``)."""

    hour = 11  # after the Brain-Keeper (10:00); YouTube's counters are live

    def __init__(
        self,
        *,
        db: Database,
        posts: Any,
        youtube: Any,
        vault: Callable[[], Any],
        clock: Clock = system_clock,
        tiktok: Any = None,
        votes: Any = None,
        own_channels: Callable[[], list[str]] = list,
    ) -> None:
        self._votes = votes  # series_vote.SeriesVotes: A/B parts waiting for their 100 000 views
        self._own_channels = own_channels  # the YouTube channel ids Ace posts on (their comments never vote)
        self._votes_day = ""
        self._db = db
        self._posts = posts
        self._youtube = youtube
        self._tiktok = tiktok
        self._vault = vault
        self._clock = clock
        db.script(_SCHEMA)

    def _today(self) -> date:
        return self._clock().astimezone(BERLIN).date()

    def run_day(self, go: Callable[[], bool]) -> list[str]:
        try:
            counted = self._count_votes(go)
        except Stopped:
            return []
        return counted + self._run_numbers(go)

    def _count_votes(self, go: Callable[[], bool]) -> list[str]:
        """Count the A/B votes of every series part that reached its views (``series_vote.check``), once a
        day. The result is only told to Noah (the winner is rebuilt from the file by the next part's writer);
        a failed read leaves the part open for tomorrow."""
        from . import series_vote

        day = self._today().isoformat()
        own = [i for i in self._own_channels() if i]
        if self._votes is None or not own or self._votes_day == day or not self._youtube.connected():
            return []

        def views_of(ids: list[str]) -> dict[str, int | None]:
            found = youtube_numbers(self._youtube, ids, go)
            return {i: (found[i].views if i in found else None) for i in ids}

        try:
            if self._votes.has_pending():  # rendered parts whose post is online now get their video id
                self._votes.link(self._all_posts(go), go)
            decided = series_vote.check(self._votes, self._youtube, views_of, own, go)
        except (series_vote.VoteError, PerformanceError, OSError) as exc:
            logger.warning(f"Serien-Abstimmung nicht gezählt: {type(exc).__name__}: {str(exc)[:120]}")
            return []
        self._votes_day = day
        return [_vote_note(d) for d in decided]

    def _run_numbers(self, go: Callable[[], bool]) -> list[str]:
        day = self._today().isoformat()
        if self._db.query("SELECT 1 FROM performance_runs WHERE day=? AND brain_done=1", (day,)):
            return []
        if self._posts is None or self._youtube is None or not self._youtube.connected():
            return []  # shortcut: TikTok numbers ride on the YouTube run; upgrade if YouTube is unplugged
        try:
            posts = self._all_posts(go) + self._tiktok_posts(day, go)
            if not posts:
                return []
            numbers = self._numbers(posts, day, go)
            if numbers is None:
                return []
            try:
                vault = self._vault()
            except BrainError as exc:
                logger.info(f"Video-Zahlen: Vault nicht da ({exc}) — Zahlen gespeichert, Brain später")
                vault = None
            if vault is None:
                return []
            notes = self._write_brain(vault, posts, numbers, day, go)
        except Stopped:
            return []  # the day stays open: the next round goes on
        except BrainError as exc:
            logger.warning(f"Video-Zahlen ins Brain: {exc}")
            return []
        with self._db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO performance_runs (day, brain_done) VALUES (?, 1)", (day,))
        return notes

    def _all_posts(self, go: Callable[[], bool]) -> list[Any]:
        """Every published YouTube post — page by page (Codex perf r1: never only the newest 500), each post
        once: a post going online between two pages shifts the offset, the repeat is dropped (r3); the new
        one itself is counted on the next day."""
        posts: dict[str, Any] = {}
        offset = 0
        while True:
            if not go():
                raise Stopped
            page = self._posts.published("youtube", limit=PAGE, offset=offset)
            offset += len(page)
            for post in page:
                posts.setdefault(post.id, post)
            if len(page) < PAGE:
                return list(posts.values())

    def _tiktok_posts(self, day: str, go: Callable[[], bool]) -> list[Any]:
        """TikTok drafts with today's numbers (stored in ``video_stats`` once matched) — only those found: a
        draft Noah never posted is no flop. A TikTok answer that fails leaves them out, the day still runs."""
        from ace_core.social import _post

        if self._tiktok is None or not self._tiktok.connected():
            return []
        rows = self._db.query(
            "SELECT * FROM social_posts WHERE platform='tiktok' AND state IN ('drafted', 'published')"
        )
        posts = {r["id"]: _post(r) for r in rows}
        if not posts:
            return []
        if not go():
            raise Stopped
        try:
            videos, more = self._tiktok.videos()
        except Exception as exc:  # noqa: BLE001 — never an invented number; YouTube goes on
            logger.warning(f"TikTok-Zahlen nicht geholt: {type(exc).__name__}: {str(exc)[:120]}")
            return []
        matched = tiktok_numbers(list(posts.values()), videos, more)
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            conn.executemany(
                "DELETE FROM video_stats WHERE post_id=? AND day=?", [(pid, day) for pid in posts]
            )
            conn.executemany(
                "INSERT INTO video_stats (post_id, day, views, likes, comments, found, fetched_at)"
                " VALUES (?,?,?,?,?,1,?)",
                [(i, day, n.views, n.likes, n.comments, now) for i, n in matched.items()],
            )
        return [p for pid, p in posts.items() if pid in matched]

    def _numbers(self, posts: list[Any], day: str, go: Callable[[], bool]) -> dict[str, Numbers] | None:
        """Today's counters for EVERY post: what was fetched today already is reused per post, the rest asked
        (Codex perf r2: a post published since the first fetch still gets its numbers); a post YouTube gives
        nothing for counts as ``MISSING`` — it stays in the ranking and its note says „keine Daten“."""
        stored = {
            r["post_id"]: Numbers(r["views"], r["likes"], r["comments"], bool(r["found"]))
            for r in self._db.query("SELECT * FROM video_stats WHERE day=?", (day,))
        }
        missing = [p for p in posts if p.id not in stored]  # TikTok's are stored already
        if not missing:
            return stored
        try:
            by_video = youtube_numbers(self._youtube, [p.remote_id for p in missing if p.remote_id], go)
        except Stopped:
            raise
        except Exception as exc:  # noqa: BLE001 — next round tries again; never an invented number
            logger.warning(f"Video-Zahlen nicht geholt: {type(exc).__name__}: {str(exc)[:120]}")
            return None
        if not go():
            raise Stopped
        now = to_wire(self._clock())
        fresh = {p.id: by_video.get(p.remote_id or "", MISSING) for p in missing}
        with self._db.transaction() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO video_stats (post_id, day, views, likes, comments, found, fetched_at)"
                " VALUES (?,?,?,?,?,?,?)",
                [(i, day, n.views, n.likes, n.comments, int(n.found), now) for i, n in fresh.items()],
            )
        return {**stored, **fresh}

    def _write_brain(
        self, vault: Any, posts: list[Any], numbers: dict[str, Numbers], day: str, go: Callable[[], bool]
    ) -> list[str]:
        """Every step or ``Stopped``/``BrainError`` — then the day stays open."""
        stamp = f"{day[8:10]}.{day[5:7]}."
        counted = [(p, numbers[p.id]) for p in posts if p.id in numbers]
        notes: list[str] = []
        updated = 0
        for name in vault.pages("AI-Video"):
            if not go():
                raise Stopped

            def change(old: str) -> str | None:
                mine = [(p, n) for p, n in counted if _marker(p) and _marker(p) in old]
                if not mine or not _PERFORMANCE.search(old):
                    return None
                line = f"- Performance (Stand {stamp}): " + "; ".join(
                    f"{_where(p)} „{_title(p.title or p.caption)}“ — {_num(n.views)} Aufrufe · "
                    f"{_num(n.likes)} Likes · "
                    f"{_num(n.comments)} Kommentare"
                    if n.found
                    else f"{_where(p)} „{_title(p.title)}“ — keine Daten (Video bei YouTube nicht abrufbar)"
                    for p, n in mine
                )
                return _PERFORMANCE.sub(lambda _m: line, old, count=1)

            if vault.edit(f"sources/{name}.md", change):
                updated += 1
        if updated:
            notes.append(f"{updated} AI-Video-Notiz(en) mit Zahlen")
        if counted:
            notes += self._week(vault, counted, day, go)
        return notes

    def _week(
        self, vault: Any, counted: list[tuple[Any, Numbers]], day: str, go: Callable[[], bool]
    ) -> list[str]:
        """The week's page: its text is kept first, then written, then filed — each step repeatable; a page
        of an earlier week that is not filed yet is finished first (Codex perf r2: Sunday's page, Monday)."""
        monday = self._today() - timedelta(days=self._today().weekday())
        name = f"Video-Performance-{monday.isoformat()}"
        if not self._db.query("SELECT 1 FROM performance_pages WHERE name=?", (name,)):
            text = self._week_page(monday, counted, day)
            summary = _line(f"Video-Zahlen der Woche ab {monday:%d.%m.}: {len(counted)} Videos", 300)
            with self._db.transaction() as conn:
                conn.execute(
                    "INSERT INTO performance_pages (name, text, summary, day) VALUES (?,?,?,?)",
                    (name, text, summary, day),
                )
        notes: list[str] = []
        for row in self._db.query("SELECT * FROM performance_pages WHERE filed=0 ORDER BY name"):
            if self._file(vault, row, go) == "new":
                notes.append("Wochenseite Video-Performance angelegt")
        return notes

    def _file(self, vault: Any, row: Any, go: Callable[[], bool]) -> str:
        """Write the kept page and enter it in index.md + log.md; ``filed`` once both are verified."""
        name, text, summary, day = row["name"], row["text"], row["summary"], row["day"]
        if not go():
            raise Stopped
        if row["published"]:
            outcome = "ours" if vault.read(f"sources/{name}.md") is not None else "foreign"
            if outcome == "foreign":
                logger.info(f"Video-Zahlen: {name} gibt es nicht mehr — nicht eingetragen")
                # an index line Ace already wrote for it goes again — only the exact line (Codex perf r5)
                if not go():
                    raise Stopped
                vault.edit("index.md", lambda t: _without_line(t, f"- [[{name}]] — {summary}"))
        else:
            outcome = vault.publish(name, text)
            if outcome != "foreign":
                with self._db.transaction() as conn:
                    conn.execute("UPDATE performance_pages SET published=1 WHERE name=?", (name,))
        if outcome != "foreign":
            for rel, change in (
                ("index.md", lambda t: file_index(t, name, summary)),
                ("log.md", lambda t: file_log(t, day, [name], f"- **Video-Performance:** {summary}\n"
                                              "- Quelle: YouTube Data API, Ace Analyst, automatisch.")),
            ):  # fmt: skip
                if not go():
                    raise Stopped
                vault.edit(rel, change)
                if f"[[{name}]]" not in (vault.read(rel) or ""):
                    raise BrainError(f"Wochenseite nicht in {rel} eingetragen")
        with self._db.transaction() as conn:
            conn.execute("UPDATE performance_pages SET filed=1 WHERE name=?", (name,))
        return outcome

    def _week_page(self, monday: date, counted: list[tuple[Any, Numbers]], day: str) -> str:
        ranked = sorted(counted, key=lambda pn: (pn[1].views is None, -(pn[1].views or 0)))
        rows = "\n".join(
            f"| {i} | {_title(p.title or _line(p.caption, 80))}{'' if n.found else ' (nicht abrufbar)'} | "
            f"{p.platform} | {p.due_at[:10]} | "
            f"{_num(n.views)} | {_num(n.likes)} | {_num(n.comments)} |"
            for i, (p, n) in enumerate(ranked, 1)
        )
        return (
            f"---\ntype: source\ntitle: Video-Performance {monday.isoformat()}\n"
            f"created: {day}\nupdated: {day}\n"
            'tags: [content, analytics, youtube, tiktok]\nsources: [ "[[Viral-Video-Playbook]]" ]\n'
            "author: Ace Analyst (YouTube Data API, eigene Posts)\n---\n\n"
            f"# Video-Performance — Woche ab {monday:%d.%m.%Y}\n\n"
            "Teil von [[Content]]. Echte Zahlen von YouTube und TikTok "
            f"(Stand {day[8:10]}.{day[5:7]}.), nach Aufrufen "
            "sortiert; „–“ = YouTube zeigt den Wert nicht. Was gut lief, gehört ins "
            "[[Viral-Video-Playbook]].\n\n"
            "| # | Video | Plattform | geplant für | Aufrufe | Likes | Kommentare |\n"
            "|---|---|---|---|---|---|---|\n"
            f"{rows}\n"
            f"{self._top_flop(monday, counted)}"
        )

    def _top_flop(self, monday: date, counted: list[tuple[Any, Numbers]]) -> str:
        """The week BEFORE ``monday`` (this page is written once, early in its week): best and weakest per
        platform. Too few videos or numbers too close → said, nothing is read into them."""
        start = monday - timedelta(days=7)
        week = [
            (p, n.views) for p, n in counted
            if start <= from_wire(p.due_at).astimezone(BERLIN).date() < monday
        ]  # fmt: skip
        parts = []
        for platform in sorted({p.platform for p, _ in week}):
            mine = [pv for pv in week if pv[0].platform == platform]
            ranked = sorted((pv for pv in mine if pv[1] is not None), key=lambda pv: -pv[1])
            head = f"### {_where(mine[0][0])}\n\n"
            if len(mine) > len(ranked):
                head += f"Ohne abrufbare Zahlen (nicht gewertet): {len(mine) - len(ranked)} Videos.\n\n"
            best = ranked[0][1] if ranked else None
            if len(ranked) < 4 or best < max(WINNER, 2 * ranked[-1][1]):
                few = f"Noch zu wenig Daten: {len(ranked)} Videos, höchstens {_num(best)} Aufrufe."
                parts.append(f"{head}{few}\n")
                continue
            half = min(3, len(ranked) // 2)
            marked = [("Top", pv) for pv in ranked[:half]] + [("Flop", pv) for pv in ranked[-half:]]
            table = "| | Hook | Creator | Länge | geplant für | Aufrufe |\n|---|---|---|---|---|---|\n"
            table += "".join(f"| {mark} | {self._traits(p)} | {_num(v)} |\n" for mark, (p, v) in marked)
            parts.append(head + table)
        if not parts:
            return ""
        end = monday - timedelta(days=1)
        title = f"\n## Top und Flop der Vorwoche ({start:%d.%m.}–{end:%d.%m.})\n\n"
        return (
            title
            + "TikTok zählt nur Entwürfe, die einem geposteten Video zugeordnet sind.\n\n"
            + "\n".join(parts)
        )

    def _traits(self, post: Any) -> str:
        """``hook | creator | length | day`` of one post; „–“ for what is not there (never guessed)."""
        from .content_desk import probe_duration  # lazy: content_desk is the heavy half

        credit = re.search(r"(?i)\bclip:[ \t]*([^\n#]+)", post.caption)
        first = post.caption.strip().split("\n", 1)[0]
        hook = " ".join(re.sub(r"(?i)\bclip:\s*\S+|[#@]\w+", " ", first).split())
        if not credit:
            hook = post.title or hook
        try:
            rows = self._db.query("SELECT path FROM content_clips WHERE id=?", (post.artifact,))
        except sqlite3.OperationalError:  # no ContentDesk in this database
            rows = []
        length = probe_duration(Path(rows[0]["path"])) if rows else None
        day = from_wire(post.due_at).astimezone(BERLIN)
        return " | ".join((
            _title(hook) if hook else "–",
            _title(credit[1]) if credit else "–" if post.origin else "eigen",
            "–" if length is None else f"{length:.0f} s",
            f"{day:%d.%m.}",
        ))  # fmt: skip
