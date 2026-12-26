"""Multi-part videos: the A/B vote in the comments decides the next part."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.series_vote import (
    MAX_PAGES,
    MIN_VOTES,
    VOTE_VIEWS,
    SeriesVotes,
    TooManyComments,
    VoteError,
    check,
    decide,
    fetch_comments,
    next_brief,
    parse_vote,
    tally,
)

VIDEO = "abcdefghijk"


@pytest.mark.parametrize(
    ("text", "vote"),
    [
        ("A", "A"),
        ("b", "B"),
        ("A!", "A"),
        ("B - go back", "B"),
        ("A: run", "A"),
        ("Option B", "B"),
        ("I vote A", "A"),
        ("team b", "B"),
        ("A lot of people think this is fake", None),  # the article, not a vote
        ("Bad ending", None),
        ("great video", None),
        ("", None),
        ("Do not vote A", None),  # a denial
        ("Option B is terrible; I vote A", None),  # two different choices
        ("A or B? Vote A or B", None),  # the question itself
        ("A! Or B!", None),
        ("A/B", None),
        ("A 👍", "A"),
        ("👍 B", "B"),
        ("B ❤️", "B"),
        ("A — run", "A"),
        ("Ａ", "A"),  # full-width
        ("  option   a ", "A"),
        ("I'd vote for B", "B"),
        ("Should I vote A?", None),  # a question, not a vote
        ("People who choose B are wrong", None),
        ("A! Actually, I vote B.", None),  # Codex r4: two letters named, never the first one
        ("B - option A was worse", None),
        ("Vote A " + "x" * 300 + " vote B", None),  # too long to be a vote
    ],
)
def test_parse_vote(text: str, vote: str | None) -> None:
    assert parse_vote(text) == vote


def test_one_vote_per_person_and_the_channel_never_votes() -> None:
    comments = [
        {"author": "u1", "text": "A"},
        {"author": "u1", "text": "B"},  # the same person again: ignored
        {"author": "u2", "text": "B"},
        {"author": "me", "text": "A or B? Vote A or B"},  # Ace's own pinned comment
        {"author": "", "text": "A"},  # no author id: cannot be counted once
    ]
    assert tally(comments, skip=["me"]) == Counter({"A": 1, "B": 1})


def test_decide_needs_votes_and_a_clear_lead() -> None:
    assert decide(Counter({"A": MIN_VOTES - 1, "B": 0})) is None  # too few
    assert decide(Counter({"A": 60, "B": 40})) == "A"
    assert decide(Counter({"A": 40, "B": 60})) == "B"
    assert decide(Counter({"A": 52, "B": 48})) is None
    assert decide(Counter({"A": 6, "B": 4})) == "A"  # exactly MIN_VOTES
    assert decide(Counter({"A": 11, "B": 9})) == "A"  # exactly 55 %
    assert decide(Counter({"A": 9, "B": 11})) == "B"  # exactly 55 % for B
    assert decide(Counter({"A": 109, "B": 91})) is None  # 54.5 %: just under the bar


def test_next_brief_names_the_winning_option() -> None:
    brief = next_brief(["Run deeper", "Go back"], "B", Counter({"A": 3, "B": 9}))
    assert "«Go back»" in brief
    assert "9 for B" in brief


class YouTube:
    def __init__(self, pages: list[dict[str, Any]], status: int = 200) -> None:
        self.pages, self.status, self.asked = pages, status, []

    def _auth(self) -> dict[str, str]:
        return {"Authorization": "Bearer t"}

    def _request(self, method: str, url: str, body: Any, headers: dict, timeout: float) -> tuple:
        self.asked.append(url)
        return self.status, {}, json.dumps(self.pages.pop(0)).encode()


def thread(author: str, text: str) -> dict[str, Any]:
    return {
        "snippet": {
            "topLevelComment": {"snippet": {"authorChannelId": {"value": author}, "textDisplay": text}}
        }
    }


def test_fetch_comments_reads_every_page() -> None:
    yt = YouTube([{"items": [thread("u1", "A")], "nextPageToken": "next"}, {"items": [thread("u2", "B")]}])
    # YouTube gives newest first; the result is oldest first
    assert fetch_comments(yt, VIDEO) == [{"author": "u2", "text": "B"}, {"author": "u1", "text": "A"}]
    assert "pageToken=next" in yt.asked[1]


def test_the_first_vote_of_a_person_counts_even_if_youtube_lists_newest_first() -> None:
    yt = YouTube([{"items": [thread("u1", "B"), thread("u1", "A")]}])  # u1 said A first, then changed to B
    assert tally(fetch_comments(yt, VIDEO), skip=["me"]) == Counter({"A": 1, "B": 0})


def test_an_incomplete_read_is_an_error_never_a_short_list() -> None:
    with pytest.raises(VoteError):
        fetch_comments(YouTube([]), VIDEO, go=lambda: False)  # stopped before the first request
    pages = [{"items": [thread("u", "A")], "nextPageToken": "n"} for _ in range(MAX_PAGES)]
    with pytest.raises(TooManyComments):
        fetch_comments(YouTube(pages), VIDEO)
    no_text = {"snippet": {"topLevelComment": {"snippet": {}}}}  # a comment record without any text
    for bad in ({"nextPageToken": ""}, {"items": {}}, {"items": ""}, {"items": [no_text]}):
        with pytest.raises(VoteError):
            fetch_comments(YouTube([bad]), VIDEO)

    class Down(YouTube):
        def _request(self, *a: Any) -> tuple:
            raise OSError("no network")

    with pytest.raises(VoteError):
        fetch_comments(Down([]), VIDEO)


def test_fetch_comments_refuses_a_bad_id_and_a_bad_answer() -> None:
    with pytest.raises(VoteError):
        fetch_comments(YouTube([]), "not an id")
    with pytest.raises(VoteError):
        fetch_comments(YouTube([{}], status=403), VIDEO)
    with pytest.raises(VoteError):
        fetch_comments(
            YouTube([{"items": [{"snippet": {}}]}]), VIDEO
        )  # a broken shape never counts as "no votes"


def test_check_waits_for_the_views_then_settles_once(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["Run deeper", "Go back"])
    votes = [thread(f"a{i}", "A") for i in range(7)] + [thread(f"b{i}", "B") for i in range(3)]
    yt = YouTube([{"items": votes}])

    assert check(store, yt, lambda ids: {VIDEO: VOTE_VIEWS - 1}, "me") == []  # not yet: no request made
    assert yt.asked == []

    [result] = check(store, yt, lambda ids: {VIDEO: VOTE_VIEWS}, "me")
    assert (result["series"], result["part"], result["winner"]) == ("prison", 1, "A")
    assert result["votes"] == {"A": 7, "B": 3}
    assert "«Run deeper»" in result["brief"]
    assert check(store, yt, lambda ids: {VIDEO: VOTE_VIEWS * 2}, "me") == []  # settled: never counted twice


def test_check_needs_the_own_channel_and_never_counts_its_comment(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["Run deeper", "Go back"])
    with pytest.raises(VoteError):
        check(store, YouTube([]), lambda ids: {VIDEO: VOTE_VIEWS}, "")
    items = [thread("me", "A")] + [thread(f"b{i}", "B") for i in range(10)]  # Ace's own "A" must not count
    [result] = check(store, YouTube([{"items": items}]), lambda ids: {VIDEO: VOTE_VIEWS}, "me")
    assert result["votes"] == {"A": 0, "B": 10}


def test_a_part_that_could_not_be_read_stays_open_and_a_huge_one_goes_to_noah(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["Run deeper", "Go back"])
    views = lambda ids: {VIDEO: VOTE_VIEWS}  # noqa: E731
    assert check(store, YouTube([{}], status=503), views, "me") == []  # YouTube error: try again later
    assert check(store, YouTube([]), views, "me", go=lambda: False) == []
    assert len(store.open_parts()) == 1
    pages = [{"items": [thread("u", "A")], "nextPageToken": "n"} for _ in range(MAX_PAGES)]
    [result] = check(store, YouTube(pages), views, "me")
    assert (result["winner"], result["brief"]) == ("tie", "")
    assert "Noah" in result["note"]
    assert result["votes"] is None  # unknown, not "0 votes"
    assert store.open_parts() == []
    saved = store._read()["prison"]["parts"][0]
    assert saved["votes"] is None and "Noah" in saved["note"]  # the file says it too


def test_a_part_is_counted_once_even_if_two_calls_race(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["Run deeper", "Go back"])
    assert store.settle("prison", 1, VIDEO, "A", Counter({"A": 7, "B": 3})) is True
    assert store.settle("prison", 1, VIDEO, "B", Counter({"A": 1, "B": 9})) is False  # the second call loses
    assert store.settle("prison", 9, VIDEO, "B", Counter()) is False  # unknown part
    assert store._read()["prison"]["parts"][0]["winner"] == "A"


def test_a_part_replaced_while_counting_is_not_settled_with_the_old_count(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["a", "b"])
    store.add_part("prison", 1, "zyxwvutsrqp", ["a", "b"])  # corrected while a count of VIDEO ran
    assert store.settle("prison", 1, VIDEO, "A", Counter({"A": 9, "B": 1})) is False
    assert len(store.open_parts()) == 1
    # the options changed while counting: the brief would name the old story, so nothing is settled
    assert (
        store.settle("prison", 1, "zyxwvutsrqp", "A", Counter({"A": 9, "B": 1}), "", ["old", "old2"]) is False
    )
    assert len(store.open_parts()) == 1


def test_a_failing_save_does_not_block_the_next_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    other = "zyxwvutsrqp"
    store.add_part("prison", 1, VIDEO, ["a", "b"])
    store.add_part("forest", 1, other, ["a", "b"])
    real = store.settle

    def settle(series: str, part: int, *rest: Any) -> bool:
        if series == "prison":
            raise OSError("disk full")
        return real(series, part, *rest)

    monkeypatch.setattr(store, "settle", settle)
    page = {"items": [thread(f"a{i}", "A") for i in range(12)]}
    done = check(store, YouTube([page, page]), lambda ids: {VIDEO: VOTE_VIEWS, other: VOTE_VIEWS}, "me")
    assert [r["series"] for r in done] == ["forest"]


def test_a_stop_during_the_read_settles_nothing(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["a", "b"])
    calls = iter([True, True, False])  # views gate, first page, then stopped after the last page
    yt = YouTube([{"items": [thread(f"a{i}", "A") for i in range(12)]}])
    assert check(store, yt, lambda ids: {VIDEO: VOTE_VIEWS}, "me", go=lambda: next(calls)) == []
    assert len(store.open_parts()) == 1


def test_an_unreadable_store_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "votes.json"
    store = SeriesVotes(path)
    store.add_part("prison", 1, VIDEO, ["a", "b"])
    store.settle("prison", 1, VIDEO, "A", Counter({"A": 9, "B": 1}))
    good = path.read_text("utf-8")
    open_part = '{"s": {"parts": [{"part": 1, "video_id": "abcdefghijk", "options": %s%s}]}}'
    for broken in (
        "",
        "\x00\x00",
        "{not json",
        "[]",
        '{"s": {"parts": [{"part": "1"}]}}',
        open_part % ("[]", ', "winner": null'),  # no options
        open_part % ('["a", "b"]', ""),  # winner missing: would reopen a counted part
        open_part % ('["a", "b"]', ', "winner": "C"'),
    ):
        path.write_text(broken, "utf-8")
        with pytest.raises(VoteError):
            store.add_part("prison", 2, VIDEO, ["a", "b"])
        assert path.read_text("utf-8") == broken
    path.write_text(good, "utf-8")
    store.add_part("prison", 2, VIDEO, ["a", "b"])  # fine again once the file is back


def test_a_tie_is_settled_as_tie_without_a_brief(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    store.add_part("prison", 1, VIDEO, ["Run deeper", "Go back"])
    yt = YouTube(
        [{"items": [thread(f"a{i}", "A") for i in range(6)] + [thread(f"b{i}", "B") for i in range(6)]}]
    )
    [result] = check(store, yt, lambda ids: {VIDEO: VOTE_VIEWS}, "me")
    assert (result["winner"], result["brief"]) == ("tie", "")
    assert store.open_parts() == []


def test_add_part_checks_its_input_and_replaces_only_an_open_part(tmp_path: Path) -> None:
    store = SeriesVotes(tmp_path / "votes.json")
    with pytest.raises(VoteError):
        store.add_part("s", 1, "bad", ["a", "b"])
    with pytest.raises(VoteError):
        store.add_part("s", 1, VIDEO, ["only one"])
    store.add_part("s", 1, VIDEO, ["a", "b"])
    store.add_part("s", 1, "zyxwvutsrqp", ["c", "d"])  # still open: may be corrected
    assert [p["video_id"] for _s, p in store.open_parts()] == ["zyxwvutsrqp"]
    store.settle("s", 1, "zyxwvutsrqp", "A", Counter({"A": 9, "B": 1}))
    store.add_part("s", 1, "zyxwvutsrqp", ["c", "d"])  # the same call again: nothing changes
    assert store.open_parts() == []
    with pytest.raises(VoteError):
        store.add_part("s", 1, VIDEO, ["x", "y"])  # a counted part is never reopened
