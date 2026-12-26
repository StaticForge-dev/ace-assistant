"""M2b locator: UIA first, the model only as a second opinion — and never a guessed point."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.tools.locate import Candidate, LocateError, Locator, match_by_name, no_model
from ace_desktop.tools.screen import Shot


@dataclass
class FakeRef:
    hwnd: int = 3
    title: str = "Editor"
    process: str = "notepad.exe"


class FakeCamera:
    """Hands out one picture of a window at (100, 100), 200×100 pixels."""

    def __init__(self, tmp_path: Path) -> None:
        from PIL import Image

        self.path = tmp_path / "shot.png"
        Image.new("RGB", (200, 100), "white").save(self.path)

    def window(self, ref: Any) -> Shot:
        return Shot(path=self.path, width=200, height=100, origin=(100, 100), window=ref, taken_at=0.0)


class FakeVision:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.prompts: list[str] = []

    def ask(self, _image: bytes, prompt: str) -> Any:
        self.prompts.append(prompt)
        return type("Answer", (), {"data": self.answer})()


def candidate(index: int, name: str, *, enabled: bool = True, rect: tuple = (10, 10, 50, 30)) -> Candidate:
    return Candidate(index, "Button", name, "", rect, enabled)


def locator(tmp_path: Path, answer: dict[str, Any], found: list[Candidate]) -> Locator:
    return Locator(FakeCamera(tmp_path), FakeVision(answer), tree=lambda _ref: found, sleep=lambda _s: None)


# --- UIA first ----------------------------------------------------------------------------------


def test_an_exact_name_wins_without_asking_the_model(tmp_path: Path) -> None:
    found = [candidate(0, "Speichern"), candidate(1, "Abbrechen")]
    vision = FakeVision({"index": 1})
    target = Locator(FakeCamera(tmp_path), vision, tree=lambda _r: found).find(FakeRef(), "Speichern")
    assert target.source == "uia" and target.point == (30, 20)
    assert vision.prompts == []  # no picture, no model: exact is exact


def test_a_replay_never_asks_the_model(tmp_path: Path) -> None:
    found = [candidate(0, "Speichern"), candidate(1, "Abbrechen")]
    vision = FakeVision({"index": 1})
    eyes = Locator(FakeCamera(tmp_path), vision, tree=lambda _r: found)
    with no_model():
        assert eyes.find(FakeRef(), "Speichern").source == "uia"
        with pytest.raises(LocateError, match="ohne Modell"):
            eyes.find(FakeRef(), "den Knopf oben rechts")
        with pytest.raises(LocateError, match="ohne Modell"):  # a near name is another action
            eyes.find(FakeRef(), "Speich")
    assert vision.prompts == []
    assert eyes.find(FakeRef(), "den Knopf oben rechts").source == "uia+bild"  # only inside the replay


def test_a_replay_ignores_an_automation_id_that_carries_the_stored_name() -> None:
    twin = Candidate(0, "Button", "Speichern unter", "Speichern", (10, 10, 50, 30), True)
    assert match_by_name("Speichern", [twin], exact=True) is None
    assert match_by_name("Speichern", [twin]) is twin


def test_a_unique_prefix_or_substring_also_wins() -> None:
    found = [candidate(0, "Speichern unter"), candidate(1, "Abbrechen")]
    assert match_by_name("Speichern", found) is found[0]
    assert match_by_name("bbrech", found) is found[1]


def test_an_ambiguous_name_is_never_guessed() -> None:
    found = [candidate(0, "Speichern"), candidate(1, "Speichern unter")]
    assert match_by_name("Speichern unter", found) is found[1]  # exact still wins
    assert match_by_name("Speich", found) is None  # two hits: the model decides


def test_a_disabled_control_never_wins() -> None:
    found = [candidate(0, "Speichern", enabled=False)]
    assert match_by_name("Speichern", found) is None


def test_no_target_named_is_a_question_not_a_click(tmp_path: Path) -> None:
    with pytest.raises(LocateError, match="Kein Ziel"):
        locator(tmp_path, {}, []).find(FakeRef(), "  ")


# --- the model as second opinion ------------------------------------------------------------------


def test_the_model_picks_among_the_known_controls(tmp_path: Path) -> None:
    found = [candidate(0, "Erster"), candidate(1, "Zweiter", rect=(60, 10, 100, 30))]
    target = locator(tmp_path, {"index": 1}, found).find(FakeRef(), "der rechte Knopf")
    assert target.source == "uia+bild" and target.point == (80, 20)


def test_a_made_up_element_number_is_refused(tmp_path: Path) -> None:
    found = [candidate(0, "Erster")]
    for answer in ({"index": 7}, {"index": "eins"}, {"antwort": "keine Ahnung"}):
        with pytest.raises(LocateError, match="Elementnummer"):
            locator(tmp_path, answer, found).find(FakeRef(), "irgendwas")


def test_the_model_may_say_it_is_not_there(tmp_path: Path) -> None:
    with pytest.raises(LocateError, match="Nicht gefunden"):
        locator(tmp_path, {"found": False, "reason": "kein solcher Knopf"}, [candidate(0, "X")]).find(
            FakeRef(), "Drucken"
        )


def test_a_disabled_control_chosen_by_the_model_is_refused(tmp_path: Path) -> None:
    found = [candidate(0, "Speichern", enabled=False)]
    with pytest.raises(LocateError, match="deaktiviert"):
        locator(tmp_path, {"index": 0}, found).find(FakeRef(), "speichern")


# --- pure vision (no UIA elements at all) -----------------------------------------------------------


def test_a_point_in_the_picture_becomes_a_screen_point(tmp_path: Path) -> None:
    target = locator(tmp_path, {"x": 50, "y": 20, "was": "Das Suchfeld"}, []).find(FakeRef(), "Suchfeld")
    assert target.source == "bild" and target.point == (150, 120)  # window origin (100,100) + point
    assert "Suchfeld" in target.label


def test_a_point_outside_the_window_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LocateError, match="außerhalb"):
        locator(tmp_path, {"x": 5000, "y": 20}, []).find(FakeRef(), "irgendwo")


def test_an_answer_without_a_point_is_refused(tmp_path: Path) -> None:
    for answer in ({"was": "da oben"}, {"x": "links", "y": 3}):
        with pytest.raises(LocateError, match="keinen Punkt"):
            locator(tmp_path, answer, []).find(FakeRef(), "irgendwo")


def test_candidate_lines_carry_number_name_and_place() -> None:
    line = candidate(2, "Speichern", enabled=False).as_line()
    assert line.startswith("2: Button „Speichern“ bei (30,20)") and "deaktiviert" in line


class Node:
    """A stand-in UIA element: one child per level, a button at the bottom."""

    def __init__(self, depth: int, bottom: int) -> None:
        control = "Button" if depth == bottom else "Pane"
        self.element_info = type(
            "Info", (), {"control_type": control, "name": f"n{depth}", "automation_id": ""}
        )()
        self._depth, self._bottom = depth, bottom

    def rectangle(self) -> Any:
        return type("R", (), {"left": 0, "top": 0, "right": 40, "bottom": 20})()

    def is_enabled(self) -> bool:
        return True

    def children(self) -> list[Node]:
        return [] if self._depth == self._bottom else [Node(self._depth + 1, self._bottom)]


def test_controls_deep_inside_a_chromium_app_are_found() -> None:
    """Spotify's search field is at depth 13 — the old limit of 7 found nothing at all."""
    from ace_desktop.tools.locate import collect

    found = collect(Node(0, 13))
    assert [c.name for c in found] == ["n13"]
    assert found[0].element is not None  # kept for the UIA path


def test_collecting_stops_at_the_time_budget() -> None:
    from ace_desktop.tools.locate import collect

    ticks = iter(range(100))
    assert collect(Node(0, 13), budget_s=3, clock=lambda: next(ticks)) == []  # 1 s per node: out of time


def test_an_empty_first_read_gets_one_more_look(tmp_path: Path) -> None:
    """Chromium builds its accessibility tree only when asked — the second read finds it."""
    reads = iter([[], [candidate(0, "Suchen")]])
    slept: list[float] = []
    eyes = Locator(FakeCamera(tmp_path), FakeVision({}), tree=lambda _r: next(reads), sleep=slept.append)
    assert eyes.find(FakeRef(), "Suchen").source == "uia"
    assert len(slept) == 1


def test_controls_matching_the_target_come_first_for_the_model() -> None:
    from ace_desktop.tools.locate import shortlist

    menu = [candidate(i, f"Menüpunkt {i}") for i in range(80)]
    song = candidate(80, "Vibin Wxoda")
    chosen = shortlist([*menu, song], "Erstes Songergebnis „Vibin“ von Wxoda")
    assert len(chosen) == 60
    assert chosen[0].name == "Vibin Wxoda" and chosen[0].index == 0  # renumbered for the model
    assert [c.index for c in chosen] == list(range(60))
    assert shortlist([*menu, song])[0].name == "Menüpunkt 0"  # nothing asked for: window order


def test_the_model_does_not_give_up_when_the_target_is_only_in_the_picture(tmp_path: Path) -> None:
    """Not among the listed controls, but visible: the model points at it instead of failing."""

    class TwoAnswers(FakeVision):
        def __init__(self) -> None:
            super().__init__({})
            self.answers = iter([{"found": False, "reason": "nicht in der Liste"}, {"x": 50, "y": 20}])

        def ask(self, image: bytes, prompt: str) -> Any:
            self.prompts.append(prompt)
            return type("Answer", (), {"data": next(self.answers)})()

    vision = TwoAnswers()
    eyes = Locator(
        FakeCamera(tmp_path), vision, tree=lambda _r: [candidate(0, "Start")], sleep=lambda _s: None
    )
    target = eyes.find(FakeRef(), "Songergebnis Vibin")
    assert target.source == "bild" and target.point == (150, 120)
    assert len(vision.prompts) == 2


def test_ambiguity_is_judged_on_everything_read_not_only_the_shortlist(tmp_path: Path) -> None:
    """A second "Weiter" beyond the 60 for the model still makes "Weiter" ambiguous (Codex review)."""
    from ace_desktop.tools.locate import shortlist

    many = [candidate(0, "Weiter")]
    many += [candidate(i + 1, f"Weiter option {i}") for i in range(59)]
    many += [candidate(60, "Weiter")]
    assert [c.name for c in shortlist(many, "Weiter")].count("Weiter") == 1  # the 2nd is cut off
    vision = FakeVision({"found": False})
    eyes = Locator(FakeCamera(tmp_path), vision, tree=lambda _r: many, sleep=lambda _s: None)
    with pytest.raises(LocateError):
        eyes.find(FakeRef(), "Weiter")
    assert vision.prompts  # no blind exact match — the model was asked
