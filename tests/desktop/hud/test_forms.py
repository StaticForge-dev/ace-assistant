"""Form windows: the desktop takes only values that fit the form it sent (PLAN §6 type ``form``)."""

from __future__ import annotations

from typing import Any

import pytest
from ace_desktop.hud.forms import FormSpecs, field


def form(*fields: dict[str, Any], window_id: str = "app-x", submit: str = "save") -> dict[str, Any]:
    return {
        "id": window_id,
        "type": "form",
        "data": {"fields": list(fields), "submit": submit},
        "actions": [{"id": submit, "label_de": "Speichern"}, {"id": "other", "label_de": "Anderes"}],
    }


FIELDS = (
    field("text", "Text", "textarea", max_length=10, required=True),
    field("n", "Zahl", "number"),
    field("ok", "Ja?", "checkbox"),
    field("art", "Art", "select", options=[("a", "A"), ("b", "B")]),
)


@pytest.fixture
def specs() -> FormSpecs:
    s = FormSpecs()
    s.remember(form(*FIELDS))
    return s


def test_fitting_values_pass(specs: FormSpecs) -> None:
    values = {"text": "hallo", "n": 2.5, "ok": True, "art": "b"}
    assert specs.check("app-x", "save", values) == values


@pytest.mark.parametrize(
    "values",
    [
        {"text": "x" * 11},  # too long
        {"text": ""},  # required
        {"n": 1},  # required text missing
        {"text": "a", "n": "1"},  # number as text
        {"text": "a", "n": True},  # bool is no number
        {"text": "a", "n": float("inf")},
        {"text": "a", "n": 10**400},  # a huge int never raises (Codex)
        {"text": "a", "ok": "ja"},
        {"text": "a", "art": "c"},  # not one of the options
        {"text": "a", "geheim": "x"},  # a field the form does not have
        "text",
        None,
    ],
)
def test_anything_else_is_refused(specs: FormSpecs, values: Any) -> None:
    assert specs.check("app-x", "save", values) is None


def test_values_only_with_the_form_s_own_submit_button(specs: FormSpecs) -> None:
    assert specs.check("app-x", "other", {"text": "a"}) is None


def test_only_the_form_the_desktop_sent_counts(specs: FormSpecs) -> None:
    assert specs.check("app-y", "save", {"text": "a"}) is None  # another window
    specs.remember({"id": "app-x", "type": "list", "data": {"items": []}})  # same id, now no form
    assert specs.check("app-x", "save", {"text": "a"}) is None


def test_a_re_sent_form_replaces_the_old_definition(specs: FormSpecs) -> None:
    specs.remember(form(field("text", "Text", max_length=3), submit="save2"))
    assert specs.check("app-x", "save", {"text": "a"}) is None  # the old instance is void
    assert specs.check("app-x", "save2", {"text": "abc"}) == {"text": "abc"}


@pytest.mark.parametrize(
    "bad",
    [
        {"key": "x", "label": "X", "kind": "password"},
        {"key": "x", "label": "X", "kind": "weird"},
        {"key": "Böse", "label": "X", "kind": "text"},
        {"key": "x", "label": "X", "kind": "select"},  # no options
        {"key": "x", "label": "X", "kind": "text", "max_length": 99999},
    ],
)
def test_a_malformed_definition_accepts_nothing(bad: dict[str, Any]) -> None:
    specs = FormSpecs()
    specs.remember(form(bad))
    assert specs.check("app-x", "save", {"x": "a"}) is None


def test_duplicate_keys_or_a_missing_submit_button_accept_nothing() -> None:
    specs = FormSpecs()
    specs.remember(form(field("x", "X"), field("x", "X2")))
    assert specs.check("app-x", "save", {"x": "a"}) is None
    payload = form(field("x", "X"))
    payload["actions"] = []
    specs.remember(payload)
    assert specs.check("app-x", "save", {"x": "a"}) is None


def test_all_texts_together_stay_small() -> None:
    specs = FormSpecs()
    specs.remember(form(*(field(f"t{i}", "T", "textarea", max_length=4000) for i in range(3))))
    assert specs.check("app-x", "save", {f"t{i}": "x" * 4000 for i in range(3)}) is None


def test_there_is_no_password_field() -> None:
    with pytest.raises(ValueError):
        field("pw", "Passwort", "password")


@pytest.mark.parametrize(
    "payload",
    [
        {"id": "app-x", "type": "form", "actions": [{"id": []}], "data": {"fields": [], "submit": "save"}},
        form({"key": "x", "label": "X", "kind": "text", "options": 1}),
        form({"key": "x", "label": "X", "kind": "select", "options": [{"value": 123, "label": "Zahl"}]}),
        form({"key": "x", "label": "X", "kind": "text", "max_length": True}),
        form({"key": "x", "label": "X", "kind": "text", "required": "ja"}),
    ],
)
def test_malformed_definitions_never_raise_and_accept_nothing(payload: dict[str, Any]) -> None:
    """Codex round 2: checked like the HUD checks them; no stringified options, no exceptions."""
    specs = FormSpecs()
    specs.remember(payload)
    assert specs.check("app-x", "save", {"x": "123"}) is None


def test_media_windows_name_only_existing_local_media(tmp_path: Any) -> None:
    from pathlib import Path

    from ace_desktop.hud.media import media_item, media_window

    clip = Path(tmp_path) / "clip.mp4"
    clip.write_bytes(b"mp4")
    (Path(tmp_path) / "x.bat").write_text("del *")
    items = [
        media_item("a", clip, "Clip"),
        media_item("b", Path(tmp_path) / "x.bat", "Skript"),  # no media type
        media_item("c", Path(tmp_path) / "fehlt.mp4", "fehlt"),  # does not exist
        media_item("d", Path("relativ.mp4"), "relativ"),
    ]
    window = media_window("app-clips", "Clips", items, workspace="content", empty_text="leer")
    assert [i["id"] for i in window["data"]["items"]] == ["a"]
    assert window["data"]["items"][0]["kind"] == "video"


@pytest.mark.parametrize(
    "bad",
    [
        r"\\server\share\a.mp4",
        r"C:\a.dat:stream.mp4",
        r"C:\ordner.\a.mp4",
        r"C:\ordner \a.mp4",
        r"C:\con\a.mp4",
    ],
)
def test_media_paths_follow_the_hud_s_rule(bad: str) -> None:
    from pathlib import Path

    from ace_desktop.hud.media import ordinary_path

    assert not ordinary_path(Path(bad))
    assert ordinary_path(Path(r"C:\Ace2.0-public\data\clip.mp4"))
