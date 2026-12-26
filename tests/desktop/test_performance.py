"""PLAN §13b „Analyst trägt die Performance nach → das Playbook lernt“: the posted videos' YouTube numbers go
back into the Brain once a day — the AI-video note and a weekly ranking page (``performance.py``)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.social import Channel, PostStore
from ace_desktop.brain_keeper import Vault
from ace_desktop.performance import PerformanceKeeper, youtube_numbers
from ace_kernel.db import Database

SHA = "ab" * 32
NOTE = (
    "---\ntype: source\n---\n\n# AI-Video 2026-10-20\n\n## Ergebnis\n- Video: https://cdn.higgsfield.ai/v.mp4\n"
    f"- Datei am PC: AI-Video-2026-10-20-x.mp4\n- Artefakt (Core): studio-{SHA[:24]}\n"
    "- Performance: trägt der Analyst nach, sobald es gepostet ist.\n"
)


class Clock:
    now = datetime(2026, 10, 26, 11, 30, tzinfo=UTC)  # a Monday

    def __call__(self) -> datetime:
        return self.now


class YouTube:
    """Fake Data API: ``stats`` per video id; records every request."""

    def __init__(self, stats: dict[str, dict[str, str]], status: int = 200, connected: bool = True) -> None:
        self.stats, self.status, self._connected, self.asked = stats, status, connected, []

    def connected(self) -> bool:
        return self._connected

    def _auth(self) -> dict[str, str]:
        return {"Authorization": "Bearer t"}

    def _request(self, method: str, url: str, body: Any, headers: dict, timeout: float) -> tuple:
        self.asked.append(url)
        ids = url.split("id=", 1)[1].split(",")
        items = [{"id": i, "statistics": self.stats[i]} for i in ids if i in self.stats]
        return self.status, {}, json.dumps({"items": items}).encode()


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    wiki = tmp_path / "AI Brain" / "wiki"
    (wiki / "sources").mkdir(parents=True)
    (wiki / "index.md").write_text("---\nupdated: 2026-10-01\n---\n\n## Sources\n- [[Alt]] — alt\n", "utf-8")
    (wiki / "log.md").write_text("# Log\n\n## [2026-10-01] maintain | alt\nText.\n", "utf-8")
    (wiki / "sources" / "AI-Video-2026-10-20.md").write_text(NOTE, "utf-8")
    return Vault(tmp_path / "AI Brain")


def posted(db: Database, clock: Clock, title: str, sha: str, video_id: str) -> str:
    store = PostStore(db, clock=clock)
    channel = Channel(id="yt", platform="youtube", label="YouTube", account_id="UC1")
    post = store.plan(channel=channel, artifact="clip", artifact_sha=sha, title=title, caption="c",
                      trigger="noah:1", due_at=clock())  # fmt: skip
    assert store.mark(post.id, "published", expect=("planned",), remote_id=video_id)
    return post.id


def keeper(db: Database, clock: Clock, youtube: YouTube, vault: Vault | None) -> PerformanceKeeper:
    return PerformanceKeeper(db=db, posts=PostStore(db, clock=clock), youtube=youtube, vault=lambda: vault,
                             clock=clock)  # fmt: skip


def test_numbers_go_into_the_note_and_a_weekly_page(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "Recent Flops — Trading", SHA, "aaaaaaaaaaa")
    posted(db, clock, "Website in 10 min", "cd" * 32, "bbbbbbbbbbb")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "1234", "likeCount": "56", "commentCount": "7"},
                  "bbbbbbbbbbb": {"viewCount": "98765", "commentCount": "3"}})  # likes hidden  # fmt: skip
    notes = keeper(db, clock, yt, vault).run_day(lambda: True)
    assert notes == ["1 AI-Video-Notiz(en) mit Zahlen", "Wochenseite Video-Performance angelegt"]
    note = vault.read("sources/AI-Video-2026-10-20.md") or ""
    assert (
        "- Performance (Stand 26.10.): YouTube „Recent Flops — Trading“ — 1.234 Aufrufe · 56 Likes · "
        "7 Kommentare" in note
    )
    assert "trägt der Analyst nach" not in note
    page = vault.read("sources/Video-Performance-2026-10-26.md") or ""
    assert page.index("Website in 10 min") < page.index("Recent Flops")  # ranked by views
    assert "| 98.765 | – | 3 |" in page  # a hidden counter is „–“, never 0
    assert "[[Video-Performance-2026-10-26]]" in (vault.read("index.md") or "")
    assert "[[Video-Performance-2026-10-26]]" in (vault.read("log.md") or "")
    rows = db.query("SELECT post_id, views, likes FROM video_stats ORDER BY views")
    assert [(r["views"], r["likes"]) for r in rows] == [(1234, 56), (98765, None)]


def test_once_a_day_and_the_weekly_page_once_a_week(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}})
    k = keeper(db, clock, yt, vault)
    assert k.run_day(lambda: True)
    assert k.run_day(lambda: True) == [] and len(yt.asked) == 1  # same day: nothing again
    clock.now += timedelta(days=1)
    yt.stats["aaaaaaaaaaa"] = {"viewCount": "20"}
    assert k.run_day(lambda: True) == ["1 AI-Video-Notiz(en) mit Zahlen"]  # the week's page stays
    assert "Stand 27.10.): YouTube „A“ — 20 Aufrufe" in (vault.read("sources/AI-Video-2026-10-20.md") or "")
    assert "| 10 |" in (vault.read("sources/Video-Performance-2026-10-26.md") or "")


def test_without_a_vault_the_numbers_are_kept_and_the_brain_waits(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}})
    assert keeper(db, clock, yt, None).run_day(lambda: True) == []
    assert db.query("SELECT views FROM video_stats")[0]["views"] == 10
    later = keeper(db, clock, yt, vault)  # OneDrive came back the same day
    assert later.run_day(lambda: True) and len(yt.asked) == 1  # today's numbers reused, no second call


def test_nothing_without_youtube_posts_or_on_stop(vault: Vault) -> None:
    db, clock = Database(), Clock()
    yt = YouTube({})
    assert keeper(db, clock, yt, vault).run_day(lambda: True) == [] and yt.asked == []
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    assert keeper(db, clock, YouTube({}, connected=False), vault).run_day(lambda: True) == []
    assert keeper(db, clock, yt, vault).run_day(lambda: False) == [] and yt.asked == []


def test_a_failing_api_writes_nothing_and_tries_again(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}}, status=403)
    k = keeper(db, clock, yt, vault)
    assert k.run_day(lambda: True) == [] and db.query("SELECT * FROM video_stats") == []
    assert "trägt der Analyst nach" in (vault.read("sources/AI-Video-2026-10-20.md") or "")
    yt.status = 200
    assert k.run_day(lambda: True)


def test_only_well_formed_ids_are_asked_and_odd_counters_stay_empty() -> None:
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "12", "likeCount": "²", "commentCount": "-1"}})
    got = youtube_numbers(yt, ["aaaaaaaaaaa", "bad id,x", "aaaaaaaaaaa"])
    assert yt.asked == ["https://www.googleapis.com/youtube/v3/videos?part=statistics&id=aaaaaaaaaaa"]
    assert got["aaaaaaaaaaa"].views == 12 and got["aaaaaaaaaaa"].likes is None
    assert got["aaaaaaaaaaa"].comments is None


def test_a_title_cannot_add_links_or_break_the_table(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "Hallo [[Fremd]] | x\n## Kopf", SHA, "aaaaaaaaaaa")
    keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "1"}}), vault).run_day(lambda: True)
    page = vault.read("sources/Video-Performance-2026-10-26.md") or ""
    assert "[[Fremd]]" not in page and "\n## Kopf" not in page and "| Hallo Fremd x ## Kopf |" in page


# --- Codex perf r1 ------------------------------------------------------------------------------------------


def _video_id(i: int) -> str:
    return f"v{i:010d}"


def test_a_stop_between_api_calls_leaves_the_day_open(vault: Vault) -> None:
    db, clock = Database(), Clock()
    for i in range(60):  # two batches of 50
        posted(db, clock, f"V{i}", f"{i:064x}", _video_id(i))
    yt = YouTube({_video_id(i): {"viewCount": str(i)} for i in range(60)})
    k = keeper(db, clock, yt, vault)
    assert k.run_day(lambda: not yt.asked) == [] and len(yt.asked) == 1  # stopped after the first call
    assert db.query("SELECT * FROM video_stats") == [] and db.query("SELECT * FROM performance_runs") == []
    assert k.run_day(lambda: True) and len(yt.asked) == 3  # the next round does it all


def test_every_published_post_counts_not_only_the_newest_page(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ace_desktop.performance as perf

    monkeypatch.setattr(perf, "PAGE", 2)
    db, clock = Database(), Clock()
    for i in range(5):
        posted(db, clock, f"V{i}", f"{i:064x}", _video_id(i))
    keeper(db, clock, YouTube({_video_id(i): {"viewCount": "1"} for i in range(5)}), vault).run_day(
        lambda: True
    )
    assert len(db.query("SELECT * FROM video_stats")) == 5


def test_a_stop_during_the_notes_is_not_a_finished_day(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}})
    k = keeper(db, clock, yt, vault)
    calls = [0]

    def stop_at_the_notes() -> bool:  # true for the posts + the API, false once the notes start
        calls[0] += 1
        return calls[0] <= 3

    assert k.run_day(stop_at_the_notes) == []
    assert db.query("SELECT * FROM performance_runs WHERE brain_done=1") == []
    assert "trägt der Analyst nach" in (vault.read("sources/AI-Video-2026-10-20.md") or "")
    assert k.run_day(lambda: True)  # next round: done
    assert "Stand 26.10." in (vault.read("sources/AI-Video-2026-10-20.md") or "")


def test_a_page_written_but_not_filed_is_filed_on_a_later_run(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash after the page, before index.md: the kept text makes the page „ours“ again, then it is filed."""
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}})
    k = keeper(db, clock, yt, vault)
    real_edit = vault.edit

    def broken(rel: str, change: Any) -> bool:
        if rel == "index.md":
            from ace_desktop.brain_keeper import BrainError

            raise BrainError("Vault nicht schreibbar (index.md)")
        return real_edit(rel, change)

    monkeypatch.setattr(vault, "edit", broken)
    assert k.run_day(lambda: True) == []
    assert vault.read("sources/Video-Performance-2026-10-26.md")  # the page is there …
    assert "[[Video-Performance-2026-10-26]]" not in (vault.read("index.md") or "")  # … not filed
    monkeypatch.setattr(vault, "edit", real_edit)
    clock.now += timedelta(days=1)  # next day, new numbers — the week's page text stays the kept one
    yt.stats["aaaaaaaaaaa"] = {"viewCount": "99"}
    assert k.run_day(lambda: True) == ["1 AI-Video-Notiz(en) mit Zahlen"]
    assert "[[Video-Performance-2026-10-26]]" in (vault.read("index.md") or "")
    assert "[[Video-Performance-2026-10-26]]" in (vault.read("log.md") or "")
    assert "| 10 |" in (vault.read("sources/Video-Performance-2026-10-26.md") or "")


def test_noahs_own_page_of_that_name_is_left_alone(vault: Vault, tmp_path: Path) -> None:
    (tmp_path / "AI Brain" / "wiki" / "sources" / "Video-Performance-2026-10-26.md").write_text(
        "Noahs", "utf-8"
    )
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    assert keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "1"}}), vault).run_day(lambda: True)
    assert vault.read("sources/Video-Performance-2026-10-26.md") == "Noahs"
    assert "[[Video-Performance-2026-10-26]]" not in (vault.read("index.md") or "")


def test_a_note_noah_changed_meanwhile_gets_no_foreign_numbers(vault: Vault, tmp_path: Path) -> None:
    """The posts of a note are decided on the text being edited — Noah removed the artifact line first."""
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    note = tmp_path / "AI Brain" / "wiki" / "sources" / "AI-Video-2026-10-20.md"
    real_edit = vault.edit

    def noah_edits_first(rel: str, change: Any) -> bool:
        if rel.startswith("sources/AI-Video"):
            note.write_text(NOTE.replace(f"studio-{SHA[:24]}", "studio-anderes"), "utf-8")
        return real_edit(rel, change)

    vault.edit = noah_edits_first  # type: ignore[method-assign]
    keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "5"}}), vault).run_day(lambda: True)
    assert "trägt der Analyst nach" in note.read_text("utf-8")


# --- Codex perf r2 ------------------------------------------------------------------------------------------


def test_sundays_unfiled_page_is_filed_on_monday(vault: Vault, monkeypatch: pytest.MonkeyPatch) -> None:
    db, clock = Database(), Clock()
    clock.now = datetime(2026, 11, 1, 11, 30, tzinfo=UTC)
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}})
    k = keeper(db, clock, yt, vault)
    real_edit = vault.edit

    def broken(rel: str, change: Any) -> bool:
        if rel == "log.md":
            from ace_desktop.brain_keeper import BrainError

            raise BrainError("Vault nicht schreibbar (log.md)")
        return real_edit(rel, change)

    monkeypatch.setattr(vault, "edit", broken)
    assert k.run_day(lambda: True) == []  # page written, log failed → day open
    monkeypatch.setattr(vault, "edit", real_edit)
    clock.now = datetime(2026, 11, 2, 11, 30, tzinfo=UTC)  # Monday — a new week
    assert k.run_day(lambda: True)
    log = vault.read("log.md") or ""
    assert "[[Video-Performance-2026-10-26]]" in log and "[[Video-Performance-2026-11-02]]" in log
    assert db.query("SELECT COUNT(*) AS n FROM performance_pages WHERE filed=0")[0]["n"] == 0


def test_a_video_youtube_gives_nothing_for_says_so(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "Weg", SHA, "aaaaaaaaaaa")  # deleted on YouTube
    posted(db, clock, "Da", "cd" * 32, "bbbbbbbbbbb")
    keeper(db, clock, YouTube({"bbbbbbbbbbb": {"viewCount": "5"}}), vault).run_day(lambda: True)
    note = vault.read("sources/AI-Video-2026-10-20.md") or ""
    assert "YouTube „Weg“ — keine Daten (Video bei YouTube nicht abrufbar)" in note
    page = vault.read("sources/Video-Performance-2026-10-26.md") or ""
    assert "| 2 | Weg (nicht abrufbar) |" in page and "| – | – | – |" in page  # stays in the ranking, last
    assert db.query("SELECT found FROM video_stats WHERE views IS NULL")[0]["found"] == 0


def test_a_post_published_after_the_first_fetch_still_gets_numbers(vault: Vault) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", "cd" * 32, "bbbbbbbbbbb")
    yt = YouTube({"bbbbbbbbbbb": {"viewCount": "5"}, "aaaaaaaaaaa": {"viewCount": "7"}})
    assert keeper(db, clock, yt, None).run_day(lambda: True) == []  # no vault yet: numbers kept
    posted(db, clock, "Neu", SHA, "aaaaaaaaaaa")  # posted later the same day
    assert keeper(db, clock, yt, vault).run_day(lambda: True)
    assert yt.asked[-1].endswith("id=aaaaaaaaaaa")  # only the new one asked again
    assert "YouTube „Neu“ — 7 Aufrufe" in (vault.read("sources/AI-Video-2026-10-20.md") or "")


# --- Codex perf r3 ------------------------------------------------------------------------------------------


def test_a_page_noah_edited_before_the_filing_is_still_filed(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    k = keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "10"}}), vault)
    real_edit = vault.edit

    def broken(rel: str, change: Any) -> bool:
        if rel == "index.md":
            from ace_desktop.brain_keeper import BrainError

            raise BrainError("Vault nicht schreibbar (index.md)")
        return real_edit(rel, change)

    monkeypatch.setattr(vault, "edit", broken)
    assert k.run_day(lambda: True) == []
    page = tmp_path / "AI Brain" / "wiki" / "sources" / "Video-Performance-2026-10-26.md"
    page.write_text(page.read_text("utf-8") + "\nNoahs Notiz: Hook war stark.\n", "utf-8")
    monkeypatch.setattr(vault, "edit", real_edit)
    assert k.run_day(lambda: True) is not None
    assert "[[Video-Performance-2026-10-26]]" in (vault.read("index.md") or "")
    assert "Noahs Notiz: Hook war stark." in page.read_text("utf-8")  # his edit stays


def test_a_post_going_online_between_two_pages_is_counted_once(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ace_desktop.performance as perf

    monkeypatch.setattr(perf, "PAGE", 2)
    db, clock = Database(), Clock()
    for i in range(3):
        clock.now += timedelta(minutes=1)
        posted(db, clock, f"V{i}", f"{i:064x}", _video_id(i))
    store = PostStore(db, clock=clock)
    real = store.published
    pages = [0]

    def published(platform: str, limit: int = 500, offset: int = 0) -> list:
        pages[0] += 1
        if pages[0] == 2:  # a new post goes online between the first and the second page
            clock.now += timedelta(minutes=1)
            posted(db, clock, "Neu", "ef" * 32, _video_id(9))
        return real(platform, limit, offset)

    store.published = published  # type: ignore[method-assign]
    k = PerformanceKeeper(db=db, posts=store, youtube=YouTube({}), vault=lambda: vault, clock=clock)
    ids = [p.id for p in k._all_posts(lambda: True)]  # noqa: SLF001
    assert len(ids) == len(set(ids))


# --- Codex perf r4 ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [b'{"items": "kaputt"}', b"[]", b'{"items": [{"id": 5}]}', b'{"items": [{"id": "x", "statistics": 1}]}'],
)
def test_a_broken_answer_is_an_error_never_not_available(vault: Vault, answer: bytes) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    yt = YouTube({"aaaaaaaaaaa": {"viewCount": "10"}})
    yt._request = lambda *a: (200, {}, answer)  # type: ignore[method-assign]
    assert keeper(db, clock, yt, vault).run_day(lambda: True) == []
    assert db.query("SELECT * FROM video_stats") == [] and db.query("SELECT * FROM performance_runs") == []
    assert "trägt der Analyst nach" in (vault.read("sources/AI-Video-2026-10-20.md") or "")


def test_a_page_noah_deleted_before_the_filing_gets_no_dangling_link(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    k = keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "10"}}), vault)
    real_edit = vault.edit

    def broken(rel: str, change: Any) -> bool:
        if rel == "index.md":
            from ace_desktop.brain_keeper import BrainError

            raise BrainError("Vault nicht schreibbar (index.md)")
        return real_edit(rel, change)

    monkeypatch.setattr(vault, "edit", broken)
    assert k.run_day(lambda: True) == []
    page = tmp_path / "AI Brain" / "wiki" / "sources" / "Video-Performance-2026-10-26.md"
    page.unlink()
    monkeypatch.setattr(vault, "edit", real_edit)
    assert k.run_day(lambda: True) is not None
    assert not page.exists()  # not written again
    assert "[[Video-Performance-2026-10-26]]" not in (vault.read("index.md") or "")
    assert db.query("SELECT filed FROM performance_pages")[0]["filed"] == 1


def test_an_index_line_already_written_goes_when_noah_deleted_the_page(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex perf r5: index.md done, log.md failed, then Noah deletes the page → Ace's own index line goes."""
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    k = keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "10"}}), vault)
    real_edit = vault.edit

    def broken(rel: str, change: Any) -> bool:
        if rel == "log.md":
            from ace_desktop.brain_keeper import BrainError

            raise BrainError("Vault nicht schreibbar (log.md)")
        return real_edit(rel, change)

    monkeypatch.setattr(vault, "edit", broken)
    assert k.run_day(lambda: True) == []
    assert "[[Video-Performance-2026-10-26]]" in (vault.read("index.md") or "")
    (tmp_path / "AI Brain" / "wiki" / "sources" / "Video-Performance-2026-10-26.md").unlink()
    monkeypatch.setattr(vault, "edit", real_edit)
    k.run_day(lambda: True)
    index = vault.read("index.md") or ""
    assert "[[Video-Performance-2026-10-26]]" not in index and "- [[Alt]] — alt" in index  # the rest stays


def test_only_the_exact_line_is_removed() -> None:
    """Codex perf r6: a line Noah indented or wrote around stays."""
    from ace_desktop.performance import _without_line

    own = "- [[P]] — s"
    assert _without_line(f"a\n{own}\nb\n", own) == "a\nb\n"
    assert _without_line(f"a\n  {own}\n", own) is None
    assert _without_line(f"a\nWichtig: {own}\n", own) is None
    assert _without_line(f"a\n{own} (gut)\n", own) is None


def test_a_stop_before_the_cleanup_leaves_the_index_alone(
    vault: Vault, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, clock = Database(), Clock()
    posted(db, clock, "A", SHA, "aaaaaaaaaaa")
    k = keeper(db, clock, YouTube({"aaaaaaaaaaa": {"viewCount": "10"}}), vault)
    real_edit = vault.edit

    def broken(rel: str, change: Any) -> bool:
        if rel == "log.md":
            from ace_desktop.brain_keeper import BrainError

            raise BrainError("Vault nicht schreibbar (log.md)")
        return real_edit(rel, change)

    monkeypatch.setattr(vault, "edit", broken)
    k.run_day(lambda: True)
    (tmp_path / "AI Brain" / "wiki" / "sources" / "Video-Performance-2026-10-26.md").unlink()
    monkeypatch.setattr(vault, "edit", real_edit)
    real_read = vault.read
    stop = {"now": False}

    def read(rel: str) -> str | None:
        if rel == "sources/Video-Performance-2026-10-26.md":
            stop["now"] = True  # Not-Aus while the page is being looked for
        return real_read(rel)

    monkeypatch.setattr(vault, "read", read)
    assert k.run_day(lambda: not stop["now"]) == []
    assert "[[Video-Performance-2026-10-26]]" in (real_read("index.md") or "")  # untouched
    assert db.query("SELECT filed FROM performance_pages")[0]["filed"] == 0  # still pending


def test_tiktok_drafts_noah_posted_are_found_by_their_hook() -> None:
    """Noah 14.12.: „was kommt besser an“ — a draft's video is the one whose text holds its hook, after it."""
    from types import SimpleNamespace as NS

    from ace_desktop.performance import tiktok_numbers

    at = "2026-12-14T12:31:16.208Z"
    hook = NS(id="p1", caption="#ad Ace high holds after two big lines, then this happens\nClip: Casey\n#casey",
              started_at=at, due_at=at)  # fmt: skip
    plain = NS(
        id="p2", caption="#ad Clip: Casey #casey", started_at=at, due_at=at
    )  # no hook of its own: creator + time decide
    after = datetime(2026, 12, 14, 13, 0, tzinfo=UTC)
    videos = [
        NS(id="v1", text="#ad Ace high holds after two big lines, then this happens!! Clip: Casey #casey #fyp",
           when=after, views=1200, likes=80, comments=4),
        NS(id="v2", text="#ad Clip: Casey #casey", when=after, views=9, likes=0, comments=0),
    ]  # fmt: skip
    got = tiktok_numbers([hook, plain], videos)
    assert set(got) == {"p1"} and (got["p1"].views, got["p1"].likes, got["p1"].comments) == (1200, 80, 4)
    # p2 has two Casey videos after it (v1, v2): no guess; alone with its own-text video it is found
    own = NS(
        id="v4", text="How many 8 year olds can Casey take on?", when=after, views=625, likes=1, comments=0
    )
    assert tiktok_numbers([plain], [own])["p2"].views == 625
    late = NS(**{**vars(own), "when": after + timedelta(days=1)})
    assert tiktok_numbers([plain], [late]) == {}  # a day later: not that draft
    anna = NS(id="p4", caption="#ad Clip: Ann #ann", started_at=at, due_at=at)
    assert tiktok_numbers([anna], [NS(**{**vars(own), "text": "Joanne live"})]) == {}  # a word, not a part
    old = NS(**{**vars(hook), "started_at": "2026-12-01T00:00:00.000Z", "due_at": "2026-12-01T00:00:00.000Z"})
    assert tiktok_numbers([old], videos, more=True) == {}  # older videos unseen: no guess
    early = NS(**{**vars(videos[0]), "when": datetime(2026, 12, 13, tzinfo=UTC)})  # before the draft: not it
    assert tiktok_numbers([hook], [early]) == {}
    assert tiktok_numbers([hook], [videos[0], NS(**{**vars(videos[0]), "id": "v3"})]) == {}  # two: no guess
    twin = NS(**{**vars(hook), "id": "p3"})
    assert tiktok_numbers([hook, twin], videos) == {}  # one video, two drafts: no guess


def clip_post(db: Database, n: int, due: datetime, hook: str) -> str:
    store = PostStore(db, clock=Clock())
    channel = Channel(id="yt", platform="youtube", label="YouTube", account_id="UC1")
    post = store.plan(channel=channel, artifact=f"clip{n}", artifact_sha=f"{n:064d}", title=hook,
                      caption=f"#ad {hook}\nClip: Casey\n#casey", trigger="noah:1", due_at=due)  # fmt: skip
    assert store.mark(post.id, "published", expect=("planned",), remote_id=f"video{n:06d}")
    db.script("CREATE TABLE IF NOT EXISTS content_clips (id TEXT PRIMARY KEY, path TEXT)")
    with db.transaction() as conn:
        conn.execute("INSERT INTO content_clips VALUES (?, ?)", (f"clip{n}", f"v{n}.mp4"))
    return post.id


def weekly(vault: Vault, views: list[int], monkeypatch: pytest.MonkeyPatch) -> str:
    """One post per number in the week before the clock's Monday, plus one of this week."""
    monkeypatch.setattr("ace_desktop.content_desk.probe_duration", lambda path: 27.4)
    db, clock = Database(), Clock()
    for n, _ in enumerate(views):
        clip_post(db, n, clock.now - timedelta(days=3, hours=n), f"Hook number {n}")
    clip_post(db, 99, clock.now - timedelta(hours=1), "Posted today")
    stats = {f"video{n:06d}": {"viewCount": str(v)} for n, v in enumerate(views)}
    stats["video000099"] = {"viewCount": "5000"}
    assert keeper(db, clock, YouTube(stats), vault).run_day(lambda: True)
    return vault.read("sources/Video-Performance-2026-10-26.md") or ""


def test_the_week_before_gets_top_and_flop_with_hook_creator_and_length(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = weekly(vault, [900, 10, 400, 5], monkeypatch)
    top_flop = page.split("## Top und Flop der Vorwoche (19.10.–25.10.)")[1]
    assert "| Top | Hook number 0 | Casey | 27 s | 23.10. | 900 |" in top_flop
    assert "| Flop | Hook number 3 | Casey | 27 s | 23.10. | 5 |" in top_flop
    assert top_flop.count("| Top |") == 2 and top_flop.count("| Flop |") == 2
    assert "Posted today" not in top_flop


@pytest.mark.parametrize("views", [[1, 0, 0, 0], [900, 5], [150, 140, 130, 120]])
def test_too_little_data_names_no_winner(
    vault: Vault, monkeypatch: pytest.MonkeyPatch, views: list[int]
) -> None:
    page = weekly(vault, views, monkeypatch)
    assert "Noch zu wenig Daten" in page and "| Top |" not in page


def test_videos_without_numbers_are_counted_out_loud(vault: Vault) -> None:
    db, clock = Database(), Clock()
    clip_post(db, 1, clock.now - timedelta(days=3), "Gone")
    db.script("DROP TABLE content_clips")
    assert keeper(db, clock, YouTube({}), vault).run_day(lambda: True)
    page = vault.read("sources/Video-Performance-2026-10-26.md") or ""
    assert "Ohne abrufbare Zahlen (nicht gewertet): 1 Videos." in page
    assert "Noch zu wenig Daten: 0 Videos, höchstens – Aufrufe." in page


class VoteYouTube(YouTube):
    """Statistics as above; ``commentThreads`` answers the given comments (newest first, as YouTube does)."""

    def __init__(self, stats: dict[str, dict[str, str]], comments: list[tuple[str, str]]) -> None:
        super().__init__(stats)
        self.comments = comments

    def _request(self, method: str, url: str, body: Any, headers: dict, timeout: float) -> tuple:
        if "commentThreads" not in url:
            return super()._request(method, url, body, headers, timeout)
        self.asked.append(url)
        items = [
            {"snippet": {"topLevelComment": {"snippet": {"authorChannelId": {"value": a}, "textDisplay": t}}}}
            for a, t in reversed(self.comments)
        ]
        return 200, {}, json.dumps({"items": items}).encode()


def test_series_votes_are_counted_once_the_part_has_its_views(vault: Vault, tmp_path: Path) -> None:
    from ace_desktop.series_vote import SeriesVotes

    db, clock = Database(), Clock()
    votes = SeriesVotes(tmp_path / "votes.json")
    votes.add_part("prison", 1, "aaaaaaaaaaa", ["run into the woods", "go back to prison"])
    comments = [("own", "A or B?")] + [(f"u{i}", "A") for i in range(8)] + [(f"v{i}", "B") for i in range(3)]
    yt = VoteYouTube({"aaaaaaaaaaa": {"viewCount": "99999"}}, comments)
    k = PerformanceKeeper(db=db, posts=PostStore(db, clock=clock), youtube=yt, vault=lambda: vault,
                          clock=clock, votes=votes, own_channels=lambda: ["own"])  # fmt: skip
    assert k.run_day(lambda: True) == []  # under 100 000 views: nothing counted, no comment read
    assert not any("commentThreads" in u for u in yt.asked)
    clock.now += timedelta(days=1)
    yt.stats["aaaaaaaaaaa"] = {"viewCount": "100000"}
    assert k.run_day(lambda: True) == [
        "Abstimmung prison Teil 1: A gewinnt (A 8 / B 3) — nächster Teil geht so weiter"
    ]
    assert votes.open_parts() == []
    clock.now += timedelta(days=1)
    assert k.run_day(lambda: True) == []  # counted once, never again


def test_series_votes_without_an_own_channel_never_count(vault: Vault, tmp_path: Path) -> None:
    from ace_desktop.series_vote import SeriesVotes

    db, clock = Database(), Clock()
    votes = SeriesVotes(tmp_path / "votes.json")
    votes.add_part("prison", 1, "aaaaaaaaaaa", ["x", "y"])
    yt = VoteYouTube({"aaaaaaaaaaa": {"viewCount": "500000"}}, [("u1", "A")])
    k = PerformanceKeeper(db=db, posts=PostStore(db, clock=clock), youtube=yt, vault=lambda: vault,
                          clock=clock, votes=votes)  # fmt: skip
    assert k.run_day(lambda: True) == []
    assert len(votes.open_parts()) == 1
