"""plan-audit 3.23: money/account rules recognised behind generic PC steps (``ace_kernel.pc_guard``)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_kernel import pc_guard
from ace_kernel.config import load_policy
from ace_kernel.policy import Policy

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def decide() -> object:
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    return lambda rule: policy.rule_for(rule)[0]


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("Konto löschen", "account.delete"),
        ("Instagram-Konto endgültig löschen", "account.delete"),
        ("deleteAccount", "account.delete"),
        ("Delete my account", "account.delete"),
        ("Lösche mein Google-Konto", "account.delete"),
        ("Kanal dauerhaft entfernen", "account.delete"),
        ("Close your account", "account.delete"),
        ("Jetzt überweisen", "payment.transfer"),
        ("SEPA-Überweisung", "payment.transfer"),
        ("Geld senden", "payment.transfer"),
        ("Send money", "payment.transfer"),
        ("Dauerauftrag anlegen", "payment.transfer"),
        ("Auszahlung beantragen", "payment.payout"),
        ("Withdraw BTC", "payment.payout"),
        ("Payout", "payment.payout"),
        ("Cash out", "payment.payout"),
        ("Zwei-Faktor-Authentifizierung deaktivieren", "account.security"),
        ("2FA ausschalten", "account.security"),
        ("Passwort ändern", "account.security"),
        ("Change password", "account.security"),
        ("Recovery email", "account.security"),
        ("Verbundene Apps", "account.security"),
        # Codex 3.23 round 8: MFA in its other names
        ("MFA deaktivieren", "account.security"),
        ("Multi-factor authentication", "account.security"),
        ("Turn off multi-step verification", "account.security"),
        ("Mehrfaktor-Authentifizierung", "account.security"),
        ("Mehrstufige Authentifizierung", "account.security"),
        ("2SV ausschalten", "account.security"),
        ("Trusted devices", "account.security"),
        ("Vertrauenswürdige Geräte", "account.security"),
        ("Jetzt kaufen", "payment.purchase"),
        ("Zahlungspflichtig bestellen", "payment.purchase"),
        ("Place order", "payment.purchase"),
        ("Upgrade auf Pro", "payment.subscription"),
        ("Windows-Sicherheit", "system.windows_security"),
        ("Firewall- und Netzwerkschutz", "system.windows_security"),
        ("Viren- & Bedrohungsschutz", "system.defender"),
        ("Echtzeitschutz", "system.defender"),
        ("Registrierungs-Editor", "system.registry"),
        ("HKEY_LOCAL_MACHINE", "system.registry"),
        ("Bitwarden", "credentials.enter_password"),
        ("Anmeldeinformationsverwaltung", "credentials.enter_password"),
    ],
)
def test_actions_are_mapped_onto_the_policy_rules(text: str, rule: str) -> None:
    assert rule in pc_guard.action_rules(text)


@pytest.mark.parametrize(
    "text",
    [
        "Speichern",
        "Suche",
        "Abonnieren",  # a YouTube subscription is free
        "Zahlen formatieren",
        "npm registry",
        "Wiedergabeliste löschen",
        "Fenster schließen",
        "Profil bearbeiten",
        "Konto",
        "Sortierreihenfolge",
        "Weiter",
    ],
)
def test_everyday_controls_stay_free(text: str) -> None:
    assert pc_guard.action_rules(text) == set()


def test_titles_never_count_as_purchases() -> None:
    assert pc_guard.place_rules("Bitcoin kaufen – Google Suche") == set()
    assert pc_guard.place_rules("Konto löschen – Google-Konto") == {"account.delete"}
    assert pc_guard.place_rules("Bestätigung in zwei Schritten") == {"account.security"}


@pytest.mark.parametrize(
    "text",
    ["4111 1111 1111 1111", "4111-1111-1111-1111", "Karte 5555555555554444 bitte", "378282246310005"],
)
def test_a_card_number_is_never_typed(text: str) -> None:
    assert pc_guard.typed_rules(text) == {"credentials.enter_card"}


@pytest.mark.parametrize("text", ["DE89 3704 0044 0532 0130 00", "an DE89370400440532013000 senden"])
def test_an_iban_is_never_typed(text: str) -> None:
    assert pc_guard.typed_rules(text) == {"payment.transfer"}


@pytest.mark.parametrize(
    "text",
    [
        "1234567890123",
        "Bestellnummer 4111 1111 1111 1112",
        "0000000000000000",
        "DE00 1234 5678 9012 3456 78",
        "hallo",
    ],
)
def test_ordinary_numbers_can_be_typed(text: str) -> None:
    assert pc_guard.typed_rules(text) == set()


def test_blocked_stays_blocked_even_when_approved(decide: object) -> None:
    assert pc_guard.verdict({"account.delete"}, decide, approved={"account.delete"}) == (
        "blocked",
        "account.delete",
    )


def test_ask_passes_only_when_noah_approved_that_rule(decide: object) -> None:
    assert pc_guard.verdict({"account.security"}, decide) == ("ask", "account.security")
    assert pc_guard.verdict({"account.security"}, decide, approved={"account.security"}) is None
    assert pc_guard.verdict({"account.security"}, decide, approved={"payment.purchase"}) == (
        "ask",
        "account.security",
    )


def test_the_strictest_rule_wins(decide: object) -> None:
    assert pc_guard.verdict({"payment.purchase", "payment.payout"}, decide)[0] == "blocked"


def test_an_unknown_or_broken_rule_counts_as_blocked() -> None:
    assert pc_guard.verdict({"x.y"}, lambda rule: "maybe") == ("blocked", "x.y")

    def broken(rule: str) -> str:
        raise RuntimeError

    assert pc_guard.verdict({"account.security"}, broken) == ("blocked", "account.security")


@pytest.mark.parametrize(
    "command",
    [
        r"Set-ItemProperty -Path HKLM:\SOFTWARE\Policies\Microsoft\Windows Defender -Name x -Value 1",
        r"New-ItemProperty 'Registry::HKEY_CURRENT_USER\Software\x' -Name y",
        r"reg import C:\temp\x.reg",
        r"regedit /s C:\temp\x.reg",
        r"Add-MpPreference -ExclusionPath C:\\",
        r'"C:\Program Files\Windows Defender\MpCmdRun.exe" -RemoveDefinitions -All',
        "sc stop WinDefend",
        "sc.exe config mpssvc start= disabled",
        "Stop-Service -Name WinDefend",
        "netsh advfirewall set allprofiles state off",
        "Set-NetFirewallProfile -Enabled False",
        "net user noah /delete",
        "net localgroup administratoren gast /add",
        "Remove-LocalUser -Name noah",
        "manage-bde -off C:",
        "Disable-BitLocker -MountPoint C:",
        "cmdkey /list",
    ],
)
def test_windows_security_registry_and_accounts_are_blocked_in_the_shell(command: str) -> None:
    """plan-audit 3.23: before, these only asked (unknown command) — an approval could run them."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"
    assert policy.rule_for("shell.destructive")[0] == "blocked"


@pytest.mark.parametrize(
    "command", ["Get-Process", "ipconfig", "Get-Service WinDefend", "Get-ItemProperty HKLM:\\x"]
)
def test_reading_stays_possible(command: str) -> None:
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) != "destructive"


def test_aces_own_checkout_is_never_written_by_his_file_tools() -> None:
    """apps.yaml unlocks programs (regedit only with Noah's entry) and lists the sensitive windows; link.json
    holds the core's signing key: a guard Ace could rewrite is no guard (plan-audit 3.23)."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    for inside in (
        "config/apps.yaml",
        "config/paths.yaml",
        "apps/desktop/src/ace_desktop/tools/hands.py",
        "packages/kernel/python/src/ace_kernel/pc_guard.py",
        "data/link.json",
        "start-ace.cmd",
    ):
        with pytest.raises(PermissionError):
            policy.guard_path(str(REPO / inside), mutating=True)


@pytest.mark.parametrize(
    "rule",
    [
        "payment.transfer",
        "payment.payout",
        "trading.withdraw",
        "account.delete",
        "credentials.enter_password",
        "credentials.enter_2fa",
        "credentials.enter_card",
        "system.windows_security",
        "system.registry",
        "system.defender",
    ],
)
def test_the_policy_blocks_every_rule_the_guard_treats_as_never(decide: object, rule: str) -> None:
    assert decide(rule) == "blocked"  # policy.yaml and the refusal texts must agree
    assert "nie" in pc_guard.refusal("blocked", rule) or "nicht" in pc_guard.refusal("blocked", rule)


# --- Codex 3.23 round 1 -----------------------------------------------------------------------------------


def test_refunds_ask_and_live_orders_never_pass_generic_tools(decide: object) -> None:
    assert pc_guard.action_rules("Rückerstattung veranlassen") == {"shopify.refund"}
    assert pc_guard.verdict({"shopify.refund"}, decide) == ("ask", "shopify.refund")
    assert pc_guard.action_rules("Sell") == {"trading.live"}
    # policy.yaml says "ask" for trading.live — the generic tools never satisfy the live flag + stage 3
    assert pc_guard.verdict({"trading.live"}, decide, approved={"trading.live"}) == (
        "blocked",
        "trading.live",
    )


def test_a_confirmation_dialog_text_names_the_deletion() -> None:
    assert pc_guard.context_rules("Dein Konto wird endgültig gelöscht.") == {"account.delete"}
    assert pc_guard.context_rules("Your account will be deleted") == {"account.delete"}
    assert pc_guard.context_rules("Jetzt kaufen", "Weiter") == set()  # spending words around are no purchase


def test_fields_asking_for_codes_cards_and_passwords() -> None:
    assert pc_guard.field_rules("Bestätigungscode") == {"credentials.enter_2fa"}
    assert pc_guard.field_rules("Enter verification code") == {"credentials.enter_2fa"}
    assert pc_guard.field_rules("Kartennummer") == {"credentials.enter_card"}
    assert pc_guard.field_rules("CVV") == {"credentials.enter_card"}
    assert pc_guard.field_rules("IBAN") == {"payment.transfer"}
    assert pc_guard.field_rules("Neues Passwort") == {"credentials.enter_password"}
    assert pc_guard.field_rules("Suche", "Nachricht", "Betreff") == set()


@pytest.mark.parametrize(
    "title",
    ["policy.yaml - Editor", "C:\\Ace2.0-public\\config", "C:\\Ace", "apps.yaml • Visual Studio Code"],
)
def test_aces_own_files_count_as_a_never_place(title: str) -> None:
    assert pc_guard.place_rules(title) == {"ace.self"}
    assert pc_guard.verdict({"ace.self"}, lambda rule: "auto") == ("blocked", "ace.self")


@pytest.mark.parametrize("title", ["C:\\Acer Treiber", "Notizen - Editor", "C:\\Users\\noah\\Documents"])
def test_other_folders_and_files_are_no_ace_place(title: str) -> None:
    assert pc_guard.place_rules(title) == set()


@pytest.mark.parametrize(
    "command",
    [
        "netsh.exe advfirewall set allprofiles state off",
        "NET.EXE user noah /delete",
        r'"C:\Windows\System32\netsh.exe" advfirewall set allprofiles state off',
        r"C:\Windows\System32\reg.exe add HKCU\Software\x /f",
        "sc.exe stop WinDefend",
    ],
)
def test_program_spellings_do_not_escape_the_blocked_patterns(command: str) -> None:
    """Codex 3.23 round 2: ".exe", a folder in front or quotes must not turn a blocked command into an
    approvable unknown one."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"


@pytest.mark.parametrize(
    "command",
    [
        r"sp -Path HKCU:\Software\Example -Name Flag -Value 1",
        r"ni HKCU:\Software\Example",
        r"cd HKLM:\SOFTWARE; sp . x 1",
        r"gp HKLM:\x; sp HKLM:\y -Name z -Value 1",
        "iex $code",
        "powershell -enc SQBFAFgAIAAoAE4AZQB3AC0ATwBiAGoA",
        "[scriptblock]::Create($s).Invoke()",
    ],
)
def test_registry_aliases_and_hidden_commands_are_blocked(command: str) -> None:
    """Codex 3.23 round 3: aliases (sp, ni), provider paths, concealed execution: never "unknown"."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"


@pytest.mark.parametrize("command", [r"Get-ItemProperty HKLM:\SOFTWARE\x", r"gci HKCU:\Software"])
def test_reading_the_registry_stays_possible(command: str) -> None:
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) != "destructive"


@pytest.mark.parametrize(
    "command",
    [
        r"[Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Software\AceAudit')",
        "[Registry]::SetValue('HKEY_CURRENT_USER\\x','y',1)",
        "Add-Type -TypeDefinition $code",
        "$s = New-Object -ComObject WScript.Shell",
        "wmic useraccount where name='noah' delete",
        "Invoke-CimMethod -ClassName Win32_Process -MethodName Create",
    ],
)
def test_dotnet_com_and_wmi_access_is_blocked(command: str) -> None:
    """Codex 3.23 round 5: the registry through .NET/COM/WMI is no unknown command either."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"


@pytest.mark.parametrize(
    "command",
    [
        r"& ('re'+'g') add ('HK'+'CU\Software\AceAudit') /v X /t REG_DWORD /d 1 /f",
        "& $cmd add x",
        "i`ex $x",
        "$c = [char]114 + [char]101",
        "('r','e','g') -join ''",
        ". ('re'+'g')",
        "$ExecutionContext.InvokeCommand.InvokeScript($s)",
    ],
)
def test_computed_commands_are_blocked(command: str) -> None:
    """Codex 3.23 round 6: what is computed at run time cannot be checked first."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"


@pytest.mark.parametrize(
    "command",
    [
        r"reg.exe 'add' 'HKCU\Software\AceAudit' /v X /t REG_DWORD /d 1 /f",
        'netsh "advfirewall" set allprofiles state off',
        "net 'user' noah /delete",
        r"reg copy HKCU\a HKCU\b",
    ],
)
def test_quoted_subcommands_are_blocked(command: str) -> None:
    """Codex 3.23 round 7: quotes around single words change nothing for the program."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"


def test_reg_query_stays_a_read() -> None:
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(r"reg query HKCU\Software\x") != "destructive"


@pytest.mark.parametrize(
    "command", ["Get-Process", "ipconfig /all", "Get-ChildItem C:\\Users\\noah\\Desktop"]
)
def test_plain_commands_are_not_mistaken_for_computed_ones(command: str) -> None:
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) != "destructive"


def test_starting_programs_by_click_is_recognised() -> None:
    assert pc_guard.launches("setup.exe") and pc_guard.launches("aufräumen.cmd")
    assert pc_guard.launches("Als Administrator ausführen") and pc_guard.launches("Button Ausführen")
    assert not pc_guard.launches("amazon.com") and not pc_guard.launches("Bericht.pdf")
    assert not pc_guard.launches("Speichern")


def test_a_nested_mutation_inside_a_registry_read_is_blocked() -> None:
    """Codex 3.23 round 4: "Get-ItemProperty -Path (ni HKCU:\\x -Force).PSPath" creates a key."""
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert (
        policy.classify_shell(r"Get-ItemProperty -Path (ni HKCU:\Software\X -Force).PSPath") == "destructive"
    )
    assert policy.classify_shell(r"gp $(ni HKCU:\Software\X)") == "destructive"


@pytest.mark.parametrize("label", ["Transfer funds", "Send BTC", "Guthaben übertragen", "USDT senden"])
def test_crypto_and_wallet_transfers_are_recognised(label: str) -> None:
    assert "payment.transfer" in pc_guard.action_rules(label)


def test_a_money_form_is_recognised_from_amount_and_recipient() -> None:
    assert pc_guard.money_form(["Weiter"], ["Empfänger", "Betrag"])
    assert pc_guard.money_form([], ["Recipient", "Amount"])  # typing into it
    assert not pc_guard.money_form(["Abbrechen"], ["Empfänger", "Betrag"])  # leaving is fine
    assert not pc_guard.money_form(["Weiter"], ["Betrag", "Menge"])  # a shop's quantity, no recipient


def test_account_and_delete_in_separate_controls() -> None:
    assert pc_guard.destructive_in_account(["Delete"], ["Account", "This action is permanent"])
    assert pc_guard.destructive_in_account(
        ["OK"], ["Konto", "Das kann nicht rückgängig gemacht werden. Löschen?"]
    )
    assert not pc_guard.destructive_in_account(["Weiter"], ["Mein Konto", "Warenkorb"])  # a shop header
    assert not pc_guard.destructive_in_account(["Schließen"], ["Mein Konto"])  # closing a pop-up
    assert not pc_guard.destructive_in_account(["Delete"], ["Playlist", "Songs"])  # no account around


def test_a_plain_confirm_takes_the_purchase_from_its_dialog() -> None:
    assert pc_guard.is_confirm("Weiter") and pc_guard.is_confirm("OK") and pc_guard.is_confirm("")
    assert not pc_guard.is_confirm("Suche")
    assert pc_guard.context_rules("Zahlungspflichtig bestellen", confirming=True) == {"payment.purchase"}
    assert pc_guard.context_rules("Zahlungspflichtig bestellen") == set()


@pytest.mark.parametrize("command", ["reg.exe add HKCU\\Software\\x /v y /f", "REG.EXE delete HKCU\\x /f"])
def test_reg_exe_is_blocked_like_reg(command: str) -> None:
    policy = Policy(load_policy(REPO / "config" / "policy.yaml"), repo_root=REPO)
    assert policy.classify_shell(command) == "destructive"


# --- Codex 3.23 round 8 -----------------------------------------------------------------------------------


def _card(results: list[str] | None) -> bool:
    assert results is not None
    return "credentials.enter_card" in pc_guard.typed_rules("\n".join(results))


def test_typed_text_lands_at_the_caret_not_only_at_the_end() -> None:
    """R8.2: "0" completes "412 8888 8888 1881" to the Visa test number when the caret sits after the 4."""
    value = "412 8888 8888 1881"
    assert not _card([value])
    assert _card(pc_guard.edit_results(value, ["0"], (1, 1)))
    assert not _card(pc_guard.edit_results(value, ["0"], (len(value), len(value))))  # at the end: no card
    assert _card(pc_guard.edit_results(value, ["0"], None))  # caret unknown: every place counts


def test_overwrite_mode_is_checked_too() -> None:
    """Codex 3.23 round 10: in overwrite mode "1" at (15, 15) turns "4111111111111112" into a card number."""
    value = "4111111111111112"
    assert not _card([value])
    assert _card(pc_guard.edit_results(value, ["1"], (15, 15)))
    # round 12: with a selection the first character replaces it, the rest overwrite what follows
    assert _card(pc_guard.edit_results("41111111111111XX2", ["11"], (14, 16)))


def test_every_beginning_of_the_typed_text_counts() -> None:
    """Codex 3.23 round 11: a field with a length limit keeps only the beginning of what is typed."""
    value = "411111111111111"
    assert _card(pc_guard.edit_results(value, ["12"], (15, 15)))
    assert pc_guard.edit_results("", ["ab"], None) == ["a", "ab"]


def test_too_many_outcomes_are_not_guessed() -> None:
    assert pc_guard.edit_results("x" * 60, ["y" * 100], None) is None


def test_typed_text_replaces_the_selection() -> None:
    value = "4111 XXXX 1111 1111"
    assert "4111 1111 1111 1111" in (pc_guard.edit_results(value, ["1111"], (5, 9)) or [])
    assert _card(pc_guard.edit_results(value, ["1111"], None))


def test_backspace_and_delete_change_the_field_too() -> None:
    value = "41111111111111112"  # 17 digits, no valid card
    assert not _card([value])
    assert _card(pc_guard.edit_results(value, [], (17, 17), "back"))
    assert _card(pc_guard.edit_results(value, [], (16, 16), "forward"))
    assert _card(pc_guard.edit_results(value, [], None, "back"))


def test_an_unreadable_field_or_caret_is_not_guessed() -> None:
    assert pc_guard.edit_results(None, ["1"], None) is None  # a digit into an unknown field
    # round 9: letters ("DE" before digits = IBAN) and Rücktaste ("41111111x11111111") are edits too
    assert pc_guard.edit_results(None, ["DE"], None) is None
    assert pc_guard.edit_results(None, [], None, "back") is None
    assert pc_guard.edit_results("x" * (pc_guard.FIELD_GUESS_MAX + 1), ["a"], None) is None
    assert pc_guard.edit_results("", ["1"], None) == ["1"]


def test_a_destroying_control_is_recognised() -> None:
    assert pc_guard.destroys("Löschen") and pc_guard.destroys("Delete account")
    assert pc_guard.destroys("Entfernen")
    assert not pc_guard.destroys("Weiter") and not pc_guard.destroys("Schließen")
