"""Reflex router (port of Ace 1 ``brain/fastpath.py``): sentence → tool calls, STOP or None."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from ace_desktop.reflex import HUSH, RELEASE, STOP, Targets, ToolCall, match
from ace_desktop.tools import load_apps_config


@pytest.fixture(scope="module")
def targets() -> Targets:
    repo = Path(__file__).resolve().parents[3]
    return Targets.from_config(load_apps_config(repo / "config" / "apps.yaml"))


def opens(*keys: str) -> tuple[ToolCall, ...]:
    return tuple(ToolCall("apps.open", {"target": key}) for key in keys)


# --- STOP (Not-Aus), HUSH (plain stop), RELEASE --------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["Ace stopp", "Ace, stopp!", "stopp", "Stop", "STOPP STOPP", "halt", "abbrechen", "Abbruch", "sei still",
     "Achie stopp", "Ace stopp jetzt", "Hey Ace, stopp", "stopp sofort", "Stopp, stopp, stopp."],
)  # fmt: skip
def test_a_plain_stop_only_hushes(targets: Targets, text: str) -> None:
    """Live test 2026-10-14: „Stopp“ pulled the persisted kill switch — Noah wants it only on „Not-Aus“."""
    assert match(text, targets) is HUSH


@pytest.mark.parametrize(
    "text", ["Not-Aus", "Ace, Not-Aus!", "Notaus", "Not-Aus jetzt", "Not-Aus, Not-Aus", "Hey Ace, Not-Aus",
             "Not-Aus aktivieren"],
)  # fmt: skip
def test_not_aus_is_the_kill_switch(targets: Targets, text: str) -> None:
    assert match(text, targets) is STOP


@pytest.mark.parametrize(
    "text", ["Not-Aus aufheben", "Not-Aus aus", "Ace, Not-Aus aufheben bitte", "Hebe den Not-Aus auf",
             "Heb den Not-Aus wieder auf", "Not-Aus deaktivieren", "Beende den Not-Aus", "Not-Aus beenden"],
)  # fmt: skip
def test_noah_lifts_the_not_aus(targets: Targets, text: str) -> None:
    assert match(text, targets) is RELEASE


@pytest.mark.parametrize(
    "text",
    ["stopp mal, kannst du YouTube öffnen", "stoppe die Musik", "halt die Klappe bitte", "Eis halt",
     "Der Not-Aus ist aktiv", "Ist der Not-Aus an?", "Sagen Sie Not-Aus aufheben"],
)  # fmt: skip
def test_a_stop_word_inside_a_longer_sentence_does_not_fire(targets: Targets, text: str) -> None:
    assert match(text, targets) not in (STOP, HUSH, RELEASE)


def test_stop_wins_before_any_other_pattern(targets: Targets) -> None:
    # "halt" alone would never become anything else, but it is also checked before notes/open.
    assert match("halt", targets) is HUSH
    assert match("Ace halt", targets) is HUSH


# --- open: single and multi-target --------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        ("Öffne YouTube", ("youtube",)),
        ("öffne YouTube und Twitch", ("youtube", "twitch")),
        ("Öffne YouTube, Twitch und Reddit", ("youtube", "twitch", "reddit")),
        ("starte Spotify und öffne YouTube", ("spotify", "youtube")),
        ("Starte Discord, dann öffne GitHub", ("discord", "github")),
        ("Moin, moin, Achie, kannst du bitte YouTube und Twitch öffnen?", ("youtube", "twitch")),
        ("Ace, öffne mir bitte die TradingView", ("tradingview",)),  # exact app beats fuzzy site
        ("öffne tradingview im browser", ("tradingview-web",)),  # hint → sites only
        ("öffne YouTube in Chrome", ("youtube",)),
        ("fnee you tube", ("youtube",)),
        ("oeffnetradingview", ("tradingview",)),
        ("öffne den Taschenrechner", ("rechner",)),  # alias from apps.yaml
        ("starte den Task Manager", ("task-manager",)),
        ("öffne Datei Explorer", ("explorer",)),
        ("öffne spotifi", ("spotify",)),  # fuzzy ≥ 0.8
        ("mach YouTube und Twitch auf", ("youtube", "twitch")),
        ("öffne Claude", ("claude",)),  # sites preferred
    ],
)
def test_open_targets(targets: Targets, text: str, keys: tuple[str, ...]) -> None:
    assert match(text, targets) == opens(*keys)


@pytest.mark.parametrize(
    "text",
    [
        "öffne YouTube und Blablub",  # one unknown target → no guess for the whole sentence
        "öffne Blablub und YouTube",
        "öffne Fortnite",
        "öffne nicht YouTube",
        "öffne Obsidian in Chrome",  # hint restricts to sites; obsidian is an app
        "Bestell mir ein Auto",
        "öffne YouTube und bestell mir ein Auto",
        "",
    ],
)
def test_unknown_is_not_guessed(targets: Targets, text: str) -> None:
    assert match(text, targets) is None


def test_mixed_open_and_action(targets: Targets) -> None:
    assert match("öffne Spotify und mach lauter", targets) == (
        ToolCall("apps.open", {"target": "spotify"}),
        ToolCall("media.volume_step", {"direction": "up", "step": 15}),
    )


def test_targets_come_from_config_only() -> None:
    custom = Targets.from_config({"apps": {"blender": {"path": "x.exe", "aliases": ["mixer"]}}, "sites": {}})
    assert match("öffne Blender und Mixer", custom) == opens("blender", "blender")
    assert match("öffne YouTube", custom) is None


# --- single-action reflexes ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "call"),
    [
        ("Lautstärke auf 30", ToolCall("media.volume_set", {"percent": 30})),
        ("stell den Ton auf 70 Prozent", ToolCall("media.volume_set", {"percent": 70})),
        ("mach leiser", ToolCall("media.volume_step", {"direction": "down", "step": 15})),
        ("lauter bitte", ToolCall("media.volume_step", {"direction": "up", "step": 15})),
        ("stumm", ToolCall("media.mute", {"muted": True})),
        ("mach den Ton wieder an", ToolCall("media.mute", {"muted": False})),
        ("Pause", ToolCall("media.control", {"action": "play_pause"})),
        ("weiter spielen", ToolCall("media.control", {"action": "play_pause"})),
        ("nächster Song", ToolCall("media.control", {"action": "next"})),
        ("vorheriges Lied", ToolCall("media.control", {"action": "previous"})),
        ("Wie spät ist es?", ToolCall("time.now", {})),
        ("alle Fenster minimieren", ToolCall("window.minimize_all", {})),
        ("zeig mir den Desktop", ToolCall("window.minimize_all", {})),
        ("Mikro aus", ToolCall("voice.mic_mute", {"muted": True})),
        ("Mikrofon wieder an", ToolCall("voice.mic_mute", {"muted": False})),
    ],
)
def test_single_actions(targets: Targets, text: str, call: ToolCall) -> None:
    assert match(text, targets) == (call,)


@pytest.mark.parametrize(
    "text", ["Nächstes Lied", "Nächster!", "Skip", "Überspring den Song", "nächster Titel bitte"]
)
def test_the_next_song_by_its_short_command(targets: Targets, text: str) -> None:
    assert match(text, targets) == (ToolCall("media.control", {"action": "next"}),)


@pytest.mark.parametrize(
    "text",
    [
        "Erklär mir den nächsten Schritt von meinem Auftrag",
        "Was ist der nächste Schritt?",
        "Mach weiter mit dem Auftrag",
        "Was steht nächste Woche an?",
    ],  # fmt: skip
)
def test_next_inside_a_sentence_never_skips_the_song(targets: Targets, text: str) -> None:
    """22.11. live check: the step question skipped Noah's Spotify song (the word alone was enough)."""
    result = match(text, targets)
    assert not isinstance(result, tuple) or ToolCall("media.control", {"action": "next"}) not in result


@pytest.mark.parametrize(
    ("text", "call"),
    [
        ("Ace, Fokus 30 Minuten", ToolCall("focus.start", {"minutes": 30})),
        ("Fokus für 25 Minuten", ToolCall("focus.start", {"minutes": 25})),
        ("Fokusmodus eine halbe Stunde", ToolCall("focus.start", {"minutes": 30})),
        ("Fokus dreißig Minuten", ToolCall("focus.start", {"minutes": 30})),
        ("Fokus zwei Stunden", ToolCall("focus.start", {"minutes": 120})),
        ("Fokus eine Stunde", ToolCall("focus.start", {"minutes": 60})),
        ("Fokus aus", ToolCall("focus.stop", {})),
        ("beende den Fokus", ToolCall("focus.stop", {})),
        ("wie lange noch Fokus?", ToolCall("focus.status", {})),
    ],
)
def test_focus_mode(targets: Targets, text: str, call: ToolCall) -> None:
    assert match(text, targets) == (call,)


@pytest.mark.parametrize("text", ["Fokus 5 Stunden", "Fokus an", "Fokus 0 Minuten"])
def test_focus_without_a_valid_duration_is_left_to_the_brain(targets: Targets, text: str) -> None:
    assert match(text, targets) is None


def test_volume_out_of_range_is_not_set(targets: Targets) -> None:
    assert match("Lautstärke auf 150", targets) is None


def test_note_keeps_the_raw_text(targets: Targets) -> None:
    assert match("Notiz: Gym um 15 Uhr, dann lauter Musik", targets) == (
        ToolCall("notes.add", {"text": "Gym um 15 Uhr, dann lauter Musik"}),
    )


# --- latency ----------------------------------------------------------------------------------------


def test_reflex_match_is_fast(targets: Targets) -> None:
    sentences = [
        "Öffne YouTube, Twitch und Reddit",
        "Moin, Achie, kannst du bitte YouTube und Twitch öffnen?",
        "mach leiser",
        "Ace stopp",
        "Bestell mir ein Auto",
    ]
    for text in sentences:
        match(text, targets)  # warm-up (regex/difflib caches)
        runs = 100
        start = time.perf_counter()
        for _ in range(runs):
            match(text, targets)
        average_ms = (time.perf_counter() - start) * 1000 / runs
        assert average_ms < 5, f"{text!r}: {average_ms:.3f} ms"


@pytest.mark.parametrize(
    ("text", "args"),
    [
        ("Öffne TradingView", {"target": "tradingview"}),  # nothing said → main screen
        ("Ace, öffne links TradingView", {"target": "tradingview", "screen": "links"}),
        ("öffne rechts YouTube", {"target": "youtube", "screen": "rechts"}),
        (
            "mach TradingView auf dem zweiten Bildschirm auf",
            {"target": "tradingview", "screen": "neben"},
        ),
        ("öffne den Rechner", {"target": "rechner"}),  # "Rechner" is not "rechts"
    ],
)
def test_open_on_a_named_screen(targets: Targets, text: str, args: dict[str, str]) -> None:
    assert match(text, targets) == (ToolCall("apps.open", args),)


def test_each_target_keeps_its_own_screen(targets: Targets) -> None:
    assert match("öffne links YouTube und rechts Twitch", targets) == (
        ToolCall("apps.open", {"target": "youtube", "screen": "links"}),
        ToolCall("apps.open", {"target": "twitch", "screen": "rechts"}),
    )


@pytest.mark.parametrize(
    "text",
    [
        "Öffne Twitch, bitte.",
        "Öffne mal Twitch, danke.",
        "Öffne bitte Twitch für mich.",
        "Kannst du Twitch für mich öffnen?",
        "Mach bitte Twitch an.",
    ],
)
def test_politeness_after_a_command_is_no_unknown_clause(targets: Targets, text: str) -> None:
    """A trailing "bitte"/"danke"/"für mich" made the WHOLE sentence "not understood" — the brain answered
    and invented an approval instead of opening Twitch."""
    assert match(text, targets) == opens("twitch")


def test_politeness_does_not_swallow_a_list_or_turn_music_into_an_app(targets: Targets) -> None:
    assert match("Öffne YouTube, Twitch und Reddit, bitte.", targets) == opens("youtube", "twitch", "reddit")
    assert match("Mach die Musik an.", targets) == (ToolCall("media.control", {"action": "play_pause"}),)
    assert match("Mach das Licht an.", targets) is None  # unknown target: never guessed
    assert match("Bitte.", targets) is None


INSTALLED = [
    "Steam", "Discord", "VALORANT", "Counter-Strike 2", "Epic Games Launcher", "Microsoft Edge",
    "Microsoft Store", "Adobe InDesign 2025", "Adobe InDesign 2026", "Uninstall Node.js", "Quick Assist",
    "iCloud-Passwörter", "Remotedesktopverbindung", "Task Manager", "Task-Manager",
]  # fmt: skip


@pytest.fixture(scope="module")
def pc(targets: Targets) -> Targets:
    return Targets(targets.sites, targets.apps, Targets.from_config({}, INSTALLED).installed)


def test_every_installed_program_opens_without_an_apps_yaml_entry(pc: Targets) -> None:
    assert match("Öffne Steam und Valorant, bitte", pc) == (
        ToolCall("apps.open", {"target": "Steam"}),
        ToolCall("apps.open", {"target": "VALORANT"}),
    )
    assert match("starte Counter Strike 2", pc) == (ToolCall("apps.open", {"target": "Counter-Strike 2"}),)
    assert match("öffne Epic Games", pc) == (ToolCall("apps.open", {"target": "Epic Games Launcher"}),)
    assert match("öffne YouTube und Steam", pc) == (
        ToolCall("apps.open", {"target": "youtube"}),
        ToolCall("apps.open", {"target": "Steam"}),
    )


def test_config_beats_installed_and_ambiguity_is_never_guessed(pc: Targets) -> None:
    assert match("öffne Discord", pc) == opens("discord")
    assert match("öffne Microsoft", pc) is None  # Edge or Store? → the brain asks
    assert match("öffne Adobe InDesign", pc) is None  # 2025 or 2026?


@pytest.mark.parametrize(
    "text",
    ["öffne Quick Assist", "öffne iCloud Passwörter", "öffne Uninstall Node.js", "öffne Remotedesktop"],
)
def test_uninstallers_passwords_and_remote_access_never_open_by_voice(pc: Targets, text: str) -> None:
    assert match(text, pc) is None


def test_load_targets_reads_the_app_index_cache(tmp_path: Path) -> None:
    from ace_desktop import assistant

    repo = Path(__file__).resolve().parents[3]
    assert assistant.load_targets(repo / "config", tmp_path).installed == {}  # no cache yet: config only
    cache = tmp_path / "cache" / "app_index.json"
    cache.parent.mkdir()
    index = '{"version": 1, "start_apps": [["Steam", "x"]], "shortcuts": [["FACEIT", "f.lnk"]]}'
    cache.write_text(index, "utf-8")
    loaded = assistant.load_targets(repo / "config", tmp_path)
    assert match("öffne Steam und Faceit", loaded) == (
        ToolCall("apps.open", {"target": "Steam"}),
        ToolCall("apps.open", {"target": "FACEIT"}),
    )
    cache.write_text("kaputt", "utf-8")
    assert assistant.installed_programs(cache) == []


def test_two_equally_close_programs_are_never_guessed() -> None:
    both = Targets.from_config({}, ["Microsoft Visual Studio 2022", "Microsoft Visual Studio 2026"])
    assert match("öffne Microsoft Visual Studio", both) is None


@pytest.mark.parametrize("name", ["Bitwarden", "KeePassXC", "TeamViewer", "AnyDesk", "regedit"])
def test_more_password_and_remote_tools_stay_out_of_the_reflex(name: str) -> None:
    assert match(f"öffne {name}", Targets.from_config({}, [name])) is None


def test_two_spellings_of_one_program_do_not_hide_a_competitor() -> None:
    names = ["Task Manager", "Task-Manager", "Task Managerin"]
    assert match("öffne Task Manageri", Targets.from_config({}, names)) is None


@pytest.mark.parametrize("text", ["Mach Spotify leiser", "Spotify auf 20 Prozent", "mach Discord stumm"])
def test_a_volume_sentence_naming_an_app_is_left_to_the_brain(targets: Targets, text: str) -> None:
    """Noah's live test 2026-09-25: "Spotify leiser" set the PC volume — it means Spotify's own volume."""
    assert match(text, targets) is None


def test_plain_volume_sentences_stay_instant(targets: Targets) -> None:
    assert match("mach leiser", targets) == (
        ToolCall("media.volume_step", {"direction": "down", "step": 15}),
    )
    assert match("Lautstärke auf 30", targets) == (ToolCall("media.volume_set", {"percent": 30}),)


def test_short_and_multi_word_app_names_count_too() -> None:
    names = Targets.from_config({}, ["VLC media player", "OBS Studio"])
    for text in ("mach VLC leiser", "OBS Studio auf 20 Prozent", "mach vlc media player stumm"):
        assert match(text, names) is None, text
    assert match("mach leiser", names) is not None  # no app named: the PC volume, instantly


@pytest.mark.parametrize(
    "text",
    [
        "Was hab ich mir im Brain zu meinem Shop notiert?",
        "Was steht im Brain über meine Mails?",
        "Was steht in meinem Brain über Trading-Setups?",
    ],  # fmt: skip
)
def test_a_question_about_the_brain_is_for_the_brain_not_a_status_reflex(targets: Targets, text: str) -> None:
    """22.11. live check: the Brain question about the shop got the order status."""
    assert match(text, targets) is None


def test_writing_into_the_brain_still_works(targets: Targets) -> None:
    assert match("Schreib ins Brain, dass Lasagne lecker ist", targets) == (
        ToolCall("brain.write", {"text": "Lasagne lecker ist"}),
    )


def test_a_command_about_the_vault_keeps_its_own_parser(targets: Targets) -> None:
    """Codex r1: the Brain-question guard must not swallow „Dev-Auftrag: … im Vault“."""
    result = match("Dev-Auftrag: Prüfe die Markdown-Dateien im Vault", targets)
    assert isinstance(result, tuple) and result[0].tool == "dev.start"


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Hi, kannst du mir einmal den ClipCutter öffnen, bitte?", "clipcutter"),
        ("Öffne ClipCutter", "clipcutter"),
        ("Öffne den ClipCutter-Ordner", "clipcutter ordner"),
        ("Öffne den Ordner ClipCutter im Explorer", "clipcutter ordner"),
        ("Öffne mir ClipCutter im Explorer", "clipcutter ordner"),
        ("Öffne den Ace 2.0 Ordner", "ace ordner"),
        ("Öffne Downloads", "downloads"),
        ("Öffne den Shop-Ordner", "shop ordner"),
        ("Öffne den Musik-Ordner", "musik ordner"),
        ("Öffne Instagram", "instagram"),
        ("Öffne das Brain", "obsidian"),
    ],
)
def test_noah_27_11_clipcutter_and_folders(targets: Targets, text: str, key: str) -> None:
    """27.11. live: „öffne ClipCutter“ → „Ich kenne ClipCutter nicht“; folders could not be opened."""
    assert match(text, targets) == opens(key)


def test_an_unknown_folder_goes_to_the_brain(targets: Targets) -> None:
    assert match("Öffne den Ordner Steuerunterlagen im Explorer", targets) is None
