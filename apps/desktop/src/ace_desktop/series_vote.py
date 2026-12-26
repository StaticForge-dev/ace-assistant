"""Multi-part videos end on two options (A/B); the viewers vote in the comments.

Once a part has VOTE_VIEWS views, Ace counts the votes in its top-level comments and the winning
option decides how the next part goes on. A tie or too few votes is never settled by Ace: Noah decides.

Pure functions (``parse_vote``, ``tally``, ``decide``, ``next_brief``), a small JSON state file
(``SeriesVotes``) and one YouTube reader (``fetch_comments``) so the pieces test without a network.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

API = "https://www.googleapis.com/youtube/v3"
# shortcut: one global bar; make it per channel once there are several channels with different reach
VOTE_VIEWS = 100_000
MIN_VOTES = 10
LEAD = 0.55  # the winner needs this share of the A+B votes, else it is a tie
PAGE = 100
MAX_PAGES = 100
log = logging.getLogger(__name__)
_LOCK = threading.Lock()  # shortcut: one process only (Ace); use a file lock if a second process ever writes
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
# "A", "B!", "a - run", "B: go back" ... but never "A lot of people" (the article) — a letter counts only when
# nothing but punctuation follows, a short dash/colon/bracket follows, or a word like "option"/"vote" leads
_LONE = re.compile(r"^\W*([ab])\s*(?:[^\w\s]|$)", re.I)  # the letter first, then punctuation/emoji or the end
_WORD = r"(?:option|vote|voting|choice|choose|pick|team|go with|going with)\s*[:#-]?\s*(?:for\s+)?([ab])\b"
_LED = re.compile(rf"\b{_WORD}", re.I)  # anywhere: only used to spot two different choices
_LED_START = re.compile(
    rf"^\W*(?:(?:i(?:['’](?:d|ll))?|we|my|our)\s+)*{_WORD}", re.I
)  # "I vote A", not "Should I vote A?"
# both options named ("A or B?", "A/B", "A, B") or a denial ("do not vote A"): no clear choice, never a vote
_EITHER = re.compile(r"\b[ab]\W{1,3}(?:(?:or|oder|and|und|vs\.?)\W{1,3})?[ab]\b", re.I)
_NEGATED = re.compile(r"\b(?:not|never|no|dont)\b|n't\b", re.I)


class VoteError(RuntimeError):
    pass


class TooManyComments(VoteError):
    """More comments than MAX_PAGES pages: a partial count would not be a fair vote."""


def parse_vote(text: str) -> str | None:
    """ "A" / "B" for a comment that casts exactly one clear vote, else None."""
    text = unicodedata.normalize("NFKC", " ".join(text.split()))  # full-width "Ａ" -> "A"
    if len(text) > 300 or _EITHER.search(text) or _NEGATED.search(text):  # a vote is short
        return None
    named = {m.group(1).upper() for m in _LED.finditer(text)}
    picks = set()
    for pattern in (_LED_START, _LONE):
        if m := pattern.match(text):
            picks.add(m.group(1).upper())
    # "Option B is bad, I vote A" and "A! Actually, I vote B": two different letters named = no clear vote
    return picks.pop() if len(picks) == 1 and len(picks | named) == 1 else None


def tally(comments: Iterable[dict[str, str]], skip: Iterable[str] = ()) -> Counter[str]:
    """One vote per person (the first counts, so ``comments`` must be oldest first, as ``fetch_comments``
    returns them); ``skip`` = author ids that never vote (the channel)."""
    skipped, seen, count = set(skip), set(), Counter({"A": 0, "B": 0})
    for c in comments:
        who = c.get("author") or ""
        if not who or who in skipped or who in seen:
            continue
        if vote := parse_vote(c.get("text", "")):
            seen.add(who)
            count[vote] += 1
    return count


def decide(count: Counter[str]) -> str | None:
    """ "A" or "B" when there are enough votes and one side clearly leads, else None (a tie: Noah decides)."""
    total = count["A"] + count["B"]
    if total < MIN_VOTES:
        return None
    for side in ("A", "B"):
        if count[side] / total >= LEAD:
            return side
    return None


def next_brief(options: list[str], winner: str, count: Counter[str]) -> str:
    """The sentence that goes into the next part's prompt."""
    won, lost = (options[0], options[1]) if winner == "A" else (options[1], options[0])
    return (
        "The viewers voted on the end of the last part: "
        f"{count['A']} for A ({options[0]}) and {count['B']} for B ({options[1]}). "
        f"They chose {winner}: «{won}». Continue the story exactly that way; «{lost}» does not happen "
        "(at most as a close call). Open the part by showing the choice being made — "
        "the viewers should see that their vote counted."
    )


def fetch_comments(
    youtube: Any, video_id: str, go: Callable[[], bool] = lambda: True
) -> list[dict[str, str]]:
    """Every top-level comment as ``{"author": channel id, "text": ...}``, OLDEST first (the first vote of a
    person counts). Never a partial list: a stop (``go``), an error or too many comments raise."""
    if not _VIDEO_ID.match(video_id):
        raise VoteError("keine gültige Video-ID")
    out: list[dict[str, str]] = []
    token = ""
    for _ in range(MAX_PAGES):
        if not go():
            raise VoteError("abgebrochen")
        query = f"part=snippet&videoId={video_id}&maxResults={PAGE}&order=time&textFormat=plainText"
        if token:
            query += f"&pageToken={token}"
        try:
            status, _h, raw = youtube._request(
                "GET", f"{API}/commentThreads?{query}", None, youtube._auth(), 20.0
            )
        except Exception as e:  # noqa: BLE001 - any client/network failure is "not counted yet"
            raise VoteError(
                f"YouTube nicht erreichbar ({type(e).__name__})"
            ) from None  # no text: may hold a token
        if status != 200:
            raise VoteError(f"YouTube antwortet {status}")
        try:
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data["items"], list):  # a missing "items" is a broken answer, not "no comments"
                raise TypeError
            for item in data["items"]:
                top = item["snippet"]["topLevelComment"]["snippet"]
                text = top.get("textDisplay", top.get("textOriginal"))
                if not isinstance(text, str):  # a comment without text is a broken record, not "no vote"
                    raise TypeError
                # no author id (deleted account) is fine: tally cannot count that person once, so it skips it
                out.append(
                    {"author": str((top.get("authorChannelId") or {}).get("value") or ""), "text": text}
                )
            token = str(data.get("nextPageToken") or "")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise VoteError("YouTube-Antwort unlesbar") from None
        if not token:
            out.reverse()  # order=time gives newest first
            return out
    raise TooManyComments(f"mehr als {MAX_PAGES * PAGE} Kommentare")


class SeriesVotes:
    """``{series: {"parts": [{"part", "video_id", "options", "winner", "votes"}]}}`` in one JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, Any]:
        """Missing file = empty store; anything unreadable raises (never overwrite settled history)."""
        try:
            text = self.path.read_text("utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as e:
            raise VoteError(f"{self.path} nicht lesbar: {e}") from None
        try:
            data = json.loads(text)
        except ValueError:
            raise VoteError(f"{self.path} ist kaputt (Datei prüfen, nicht überschreiben)") from None
        ok = isinstance(data, dict) and all(
            isinstance(v, dict)
            and isinstance(v.get("parts"), list)
            and all(
                isinstance(p, dict)
                and isinstance(p.get("part"), int)
                and isinstance(p.get("video_id"), str)
                and isinstance(p.get("options"), list)
                and len(p["options"]) == 2
                and "winner" in p
                and p["winner"] in (None, "A", "B", "tie")
                for p in v["parts"]
            )
            for v in data.values()
        )
        if not ok:
            raise VoteError(f"{self.path} hat ein unerwartetes Format")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)

    def add_part(self, series: str, part: int, video_id: str, options: list[str]) -> None:
        """Register a part. The same call again changes nothing; a counted part is never reopened."""
        if len(options) != 2 or not _VIDEO_ID.match(video_id):
            raise VoteError("ein Teil braucht eine Video-ID und genau zwei Optionen")
        with _LOCK:
            data = self._read()
            parts = data.setdefault(series, {"parts": []})["parts"]
            old = next((p for p in parts if p["part"] == part), None)
            if old and old["video_id"] == video_id and old["options"] == options:
                return
            if old and old.get("winner") is not None:
                raise VoteError(f"Teil {part} von {series} ist schon gezählt")
            parts[:] = [p for p in parts if p["part"] != part]
            parts.append(
                {"part": part, "video_id": video_id, "options": options, "winner": None, "votes": None}
            )
            parts.sort(key=lambda p: p["part"])
            self._write(data)

    def _would_replace(
        self, series: str, part: int, video_id: str, claimed: dict[tuple[str, int], str]
    ) -> bool:
        """Registering ``video_id`` would push out a different, still uncounted video of this part."""
        if claimed.get((series, part), video_id) != video_id:
            return True
        with _LOCK:
            old = next((p for p in self._read().get(series, {}).get("parts", []) if p["part"] == part), None)
        return old is not None and old["video_id"] != video_id and old.get("winner") is None

    def open_parts(self) -> list[tuple[str, dict[str, Any]]]:
        with _LOCK:
            data = self._read()
        return [(s, p) for s, v in data.items() for p in v.get("parts", []) if p.get("winner") is None]

    def settle(
        self,
        series: str,
        part: int,
        video_id: str,
        winner: str | None,
        votes: Counter[str] | None,
        note: str = "",
        options: list[str] | None = None,
    ) -> bool:
        """Count a part once. False = already counted, unknown, or its video was replaced meanwhile.

        ``votes`` None = the votes were not counted (too many comments); ``note`` says why, in the file.
        """
        with _LOCK:
            data = self._read()
            for p in data.get(series, {}).get("parts", []):
                if p["part"] == part:
                    if (
                        p.get("winner") is not None
                        or p["video_id"] != video_id
                        or (options is not None and p["options"] != options)
                    ):
                        return False
                    p["votes"] = None if votes is None else {"A": votes["A"], "B": votes["B"]}
                    p["note"] = note
                    p["winner"] = winner or "tie"
                    self._write(data)
                    return True
        return False

    # -- parts that are rendered but not posted yet: the video id exists only after the post went out --
    @property
    def pending_path(self) -> Path:
        return self.path.with_name("series_pending.json")

    def _pending(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.pending_path.read_text("utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            raise VoteError(f"{self.pending_path} ist nicht lesbar") from None
        if not isinstance(data, list) or not all(
            isinstance(e, dict)
            and isinstance(e.get("series"), str)
            and isinstance(e.get("part"), int)
            and _SHA.match(str(e.get("sha")))
            and isinstance(e.get("options"), list)
            and len(e["options"]) == 2
            for e in data
        ):
            raise VoteError(f"{self.pending_path} hat ein unerwartetes Format")
        return data

    def waiting(self) -> list[dict[str, Any]]:
        """Finished parts that still wait for their post (series, part, sha, options)."""
        return self._pending()

    def promise(self, series: str, part: int, sha: str, options: list[str]) -> None:
        """A finished part (its file fingerprint = the post's ``artifact_sha``) waits for its post."""
        if len(options) != 2 or not _SHA.match(sha) or not series or part < 1:
            raise VoteError("ein Teil braucht Serie, Nummer, Datei-Fingerabdruck und genau zwei Optionen")
        with _LOCK:
            # keyed by the file: a second render must not leave an already posted first one untracked
            old = [e for e in self._pending() if e["sha"] == sha]
            if any((e["series"], e["part"]) != (series, part) for e in old):
                raise VoteError("diese Datei ist schon für einen anderen Teil vorgemerkt")
            todo = [e for e in self._pending() if e["sha"] != sha]
            todo.append({"series": series, "part": part, "sha": sha, "options": options})
            self.pending_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.pending_path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(todo, indent=1, ensure_ascii=False), "utf-8")
            os.replace(tmp, self.pending_path)

    def has_pending(self) -> bool:
        with _LOCK:
            return bool(self._pending())

    def link(self, published: Iterable[Any], go: Callable[[], bool] = lambda: True) -> int:
        """Register every waiting part whose post is online (``remote_id`` = video id); returns how many.
        Only YouTube posts count; two videos with one fingerprint are not guessed at (the part waits)."""
        by_sha: dict[str, set[str]] = {}
        for p in published:
            if getattr(p, "platform", "youtube") == "youtube" and p.artifact_sha and p.remote_id:
                by_sha.setdefault(p.artifact_sha, set()).add(p.remote_id)
        if not go():
            return 0
        linked = 0
        with _LOCK:
            todo = self._pending()
        keep = []
        claimed: dict[tuple[str, int], str] = {}  # part -> the video registered in THIS pass
        for e in todo:
            ids = by_sha.get(e["sha"], set())
            video_id = next(iter(ids)) if len(ids) == 1 else None
            if len(ids) > 1:
                log.warning("part %s of %s: several videos share its file", e["part"], e["series"])
            if video_id and self._would_replace(e["series"], e["part"], video_id, claimed):
                log.warning("part %s of %s: another video is already registered — left waiting",
                            e["part"], e["series"])  # fmt: skip
                video_id = None
            try:
                if video_id and go():
                    claimed[e["series"], e["part"]] = video_id
                    self.add_part(e["series"], e["part"], video_id, e["options"])
                    linked += 1
                    continue
            except VoteError as exc:
                log.warning("part %s of %s not registered: %s", e["part"], e["series"], exc)
            keep.append(e)
        if linked:
            with _LOCK:  # re-read: a promise made meanwhile must stay
                done = {(e["series"], e["part"], e["sha"]) for e in todo if e not in keep}
                rest = [e for e in self._pending() if (e["series"], e["part"], e["sha"]) not in done]
                tmp = self.pending_path.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(rest, indent=1, ensure_ascii=False), "utf-8")
                os.replace(tmp, self.pending_path)
        return linked

    def brief_for(self, series: str, part: int) -> str:
        """The sentence for part ``part``'s story: what the viewers chose after part-1. Raises VoteError with
        the reason (not posted, still voting, tie) — never a guess."""
        with _LOCK:
            parts = self._read().get(series, {}).get("parts", [])
        prev = next((p for p in parts if p["part"] == part - 1), None)
        if prev is None:
            raise VoteError(f"Teil {part - 1} von {series} ist noch nicht gepostet und eingetragen")
        if prev["winner"] is None:
            raise VoteError(f"Die Abstimmung zu Teil {part - 1} läuft noch (ab {VOTE_VIEWS:,} Aufrufen)")
        if prev["winner"] == "tie" or not prev["votes"]:
            raise VoteError(f"Teil {part - 1}: kein klares Ergebnis — Noah entscheidet")
        return next_brief(prev["options"], prev["winner"], Counter(prev["votes"]))


def check(
    store: SeriesVotes,
    youtube: Any,
    views_of: Callable[[list[str]], dict[str, int | None]],
    own_channel: str | Iterable[str],
    go: Callable[[], bool] = lambda: True,
) -> list[dict[str, Any]]:
    """Count every open part that reached VOTE_VIEWS; returns what was decided (for the next part).

    ``own_channel`` = the channel id(s) that post videos (their own "A or B?" comment never votes); at least
    one is required. A result is ``{"series", "part", "winner": "A"|"B"|"tie", "votes", "brief"}``
    (brief: clear winner only). A part whose comments could not be read completely stays open for the next
    call.
    """
    own: list[str] = [own_channel] if isinstance(own_channel, str) else list(own_channel)
    if not own or not all(own):
        raise VoteError("die eigene Kanal-ID fehlt (Aces Abstimmungs-Kommentar würde mitzählen)")
    open_parts = store.open_parts()
    views = views_of([p["video_id"] for _s, p in open_parts]) if open_parts else {}
    decided = []
    for series, part in open_parts:
        if (views.get(part["video_id"]) or 0) < VOTE_VIEWS or not go():
            continue
        note = ""
        count: Counter[str] | None
        try:
            count = tally(fetch_comments(youtube, part["video_id"], go), skip=own)
            winner = decide(count)
        except TooManyComments as e:
            count, winner, note = None, None, f"{e}: nicht gezählt, Noah entscheidet"
        except VoteError as e:
            log.warning("votes of %s part %s not counted yet: %s", series, part["part"], e)
            continue
        if not go():
            continue  # stopped during the read: nothing is settled
        try:
            settled = store.settle(
                series, part["part"], part["video_id"], winner, count, note, part["options"]
            )
        except (VoteError, OSError) as e:
            log.warning("votes of %s part %s not saved: %s", series, part["part"], e)
            continue
        if not settled:
            continue  # another call counted it first, or the part changed meanwhile
        decided.append(
            {
                "series": series,
                "part": part["part"],
                "winner": winner or "tie",
                "votes": None if count is None else {"A": count["A"], "B": count["B"]},
                "brief": next_brief(part["options"], winner, count) if winner and count else "",
                "note": note,
            }
        )
    return decided
