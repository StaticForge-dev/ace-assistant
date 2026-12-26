"""Money and account rules behind the generic PC tools (PLAN §12, plan-audit 3.23).

``policy.yaml`` blocks paying out, transferring money, deleting accounts, entering card data and touching
Windows security/Defender/registry, and asks before account-security changes and purchases. Dedicated tools
carry those operations in their name — but a click is just a click: ``input.*``, ``uia.*`` and ``pc.do`` can
reach the same buttons in any program. This module maps what such a generic step shows onto those policy
rules, deterministically (no model involved):

* **places** — a window title ("Windows-Sicherheit", "Bestätigung in zwei Schritten", "Bitwarden"),
* **actions** — a control's name or the task in Noah's words ("Konto löschen", "Auszahlen", "Jetzt kaufen"),
* **typed text** — a card number (Luhn-valid) or an IBAN is never typed anywhere.

The tools ask the policy what the rule says: ``blocked`` stays blocked even with an approval; ``ask`` only
passes when the approval Noah gave named it (the step's own arguments or the ``pc.do`` task). The patterns
over-match on purpose — a refused click Noah then does himself costs seconds, a wrong one can cost money or
an account. Titles are not checked for purchases ("Bitcoin kaufen – Google Suche" is just a page).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import Any

_RANK = {"auto": 0, "ask": 1, "blocked": 2}

#: "Konto", "Instagram-Konto", "Benutzerkonto" … — any word ending in one of these nouns.
_ACCOUNT = r"\w*(?:konto|kontos|konten|account|accounts|profil|kanal|channel)"
_GAP = r"(?: \w+){0,3}"
_DELETE_VERB = (
    r"(?:lösch\w*|loesch\w*|entfern\w*|schließ\w*|schliess\w*|deaktivier\w*|kündig\w*|auflös\w*"
    r"|gelösch\w*|geloesch\w*|geschlossen|gekündigt|aufgelöst"  # a confirmation dialog: "wird gelöscht"
    r"|delete\w*|close|closed|closing|deactivat\w*|remove|removed|terminat\w*)"
)

GENERIC_NEVER = frozenset({"trading.live", "ace.self", "shell.via_input"})

#: (policy rule, pattern on the normalised text, also for window titles?)
_RULES: tuple[tuple[str, str, bool], ...] = (
    # --- money out (blocked) --------------------------------------------------------------------------
    ("payment.transfer", r"\b(?:überweis|ueberweis)\w*", True),
    ("payment.transfer", r"\b(?:dauerauftr\w*|lastschrift\w*|sepa)\b", True),
    ("payment.transfer", r"\bgeld (?:senden|schicken|überweisen|ueberweisen|übertragen)\b", True),
    ("payment.transfer", r"\b(?:send|transfer|wire) money\b|\b(?:wire|bank|sepa) transfer\b", True),
    # "Transfer funds", "Send BTC", "Guthaben übertragen" (Codex 3.23 round 4)
    (
        "payment.transfer",
        r"\b(?:transfer\w*|send|senden|schick\w*|übertrag\w*)(?: \w+){0,2} (?:funds|geld|money|guthaben"
        r"|crypto|krypto|coins?|tokens?|assets?|btc|eth|usdt|usdc|sol|xrp|bitcoin|ether)\b"
        r"|\b(?:funds|geld|guthaben|coins?|btc|eth|usdt|bitcoin)(?: \w+){0,2}"
        r" (?:transfer\w*|senden|übertragen)\b",
        True,
    ),
    ("payment.payout", r"\b(?:auszahl|auszuzahl)\w*|\bgeld abheben\b|\babheben\b", True),
    ("payment.payout", r"\bwithdraw\w*|\bpay ?outs?\b|\bcash ?out\b", True),
    # German separable verbs: "zahl mir das Guthaben aus", "heb 200 Euro ab"
    ("payment.payout", r"\bzahl\w* (?:\w+ ){0,4}aus\b|\bheb\w* (?:\w+ ){0,4}ab\b", True),
    # --- accounts (blocked) ---------------------------------------------------------------------------
    ("account.delete", rf"\b{_ACCOUNT}{_GAP} (?:endgültig |dauerhaft |permanently )?{_DELETE_VERB}\b", True),
    ("account.delete", rf"\b{_DELETE_VERB}{_GAP} {_ACCOUNT}\b", True),
    # --- secrets (blocked): password managers and the Windows credential store --------------------------
    (
        "credentials.enter_password",
        r"\b(?:bitwarden|keepass\w*|lastpass|1password|dashlane|nordpass|enpass|proton pass|roboform"
        r"|anmeldeinformationsverwaltung|credential manager|kennwortverwaltung|passwortverwaltung)\b",
        True,
    ),
    # --- Windows (blocked) ----------------------------------------------------------------------------
    (
        "system.windows_security",
        r"\bwindows (?:sicherheit|security)\b|\bbitlocker\b|\bbenutzerkontensteuerung\b"
        r"|\buser account control\b|\bfirewall\b|\bsmartscreen\b|\bsicherheitsrichtlinie\w*"
        r"|\bsecurity polic\w*|\bgruppenrichtlinie\w*|\bgroup policy\b|\bsecpol\b|\bgpedit\b",
        True,
    ),
    (
        "system.defender",
        r"\bdefender\b|\bviren ?(?:und |& )?bedrohungsschutz\b|\bvirus (?:and |& )?threat protection\b"
        r"|\bechtzeitschutz\b|\breal ?time protection\b|\bmanipulationsschutz\b|\btamper protection\b",
        True,
    ),
    # "npm registry" is a web page, so the bare word does not count — the editor and the hive names do
    (
        "system.registry",
        r"\bregedit\w*|\bregistrierungs ?editor\b|\bregistry editor\b|\bhkey \w+|\bhk(?:lm|cu)\b",
        True,
    ),
    # --- Ace himself (never through clicks/typing): his checkout and his config files ---------------------
    # an editor titled "policy.yaml - Editor", Explorer in C:\Ace2.0-public (the path counts as place text)
    (
        "ace.self",
        r"\bace2 0\b|^c ace(?: |$)|\b(?:policy|budget|connectors|connector prices|providers|apps|paths"
        r"|trading|social|brain snapshot|brain|shopify|mail|marketing|models|macro|schedule|time tracking)"
        r" yaml\b",
        True,
    ),
    # --- money back to customers (ask) ------------------------------------------------------------------
    ("shopify.refund", r"\b(?:rück|rueck|zurück)?erstatt\w*|\brefund\w*|\bgutschrift\w*", True),
    # --- live trading (never through clicks: needs the live flag + stage 3) -------------------------------
    (
        "trading.live",
        r"\b(?:verkaufen|verkauf|sell)\b|\b(?:market|limit|stop|stop loss|take profit) ?orders?\b"
        r"|\border (?:aufgeben|platzieren|senden|ausführen|absenden)\b"
        r"|\bposition (?:eröffnen|schließen|schliessen|close|open)\b|\bgo (?:long|short)\b"
        r"|\b(?:long|short) (?:gehen|eröffnen|position)\b|\btrade (?:jetzt|now)\b",
        False,
    ),
    # buying/selling an asset ("Buy BTC", "Aktie kaufen") is an order, not a shop purchase (Codex round 6)
    (
        "trading.live",
        r"\b(?:buy|kaufen|kauf|sell|verkaufen)(?: \w+){0,2} (?:btc|eth|bitcoin|ether|sol|xrp|usdt|crypto"
        r"|krypto|aktien?|shares?|etfs?|stocks?|futures?|optionen|options|derivat\w*)\b|\b(?:btc|eth|bitcoin|aktien?"
        r"|shares?|etfs?|stocks?)(?: \w+){0,2} (?:kaufen|buy|verkaufen|sell)\b",
        False,
    ),
    # --- account security (ask) -----------------------------------------------------------------------
    (
        "account.security",
        r"\b(?:zwei|2) ?(?:faktor|fa|schritt)\w*|\btwo ?(?:factor|step)\b|\b2 ?step\b|\bauthenticator\b"
        r"|\bpasskeys?\b|\bsicherheitsschlüssel\w*|\bsecurity keys?\b|\bwiederherstellungs\w*|\brecovery\b"
        r"|\bbackup ?codes?\b|\bsicherungscodes?\b|\bverbundene (?:apps|konten|dienste)\b|\bconnected apps\b"
        r"|\bapp ?passw\w*|\bsicherheitsfragen?\b|\bsecurity questions?\b|\banmeldemethode\w*"
        r"|\bsign ?in methods?\b|\bin zwei schritten\b"
        # MFA in its other names: "Multi-factor authentication", "Mehrfaktor-Authentifizierung", Google's
        # "2SV" (Codex 3.23 round 8)
        r"|\bmfa\b|\bmulti ?(?:faktor|factor|step)\w*|\bmehr ?(?:faktor|stufig)\w*|\b2 ?sv\b"
        r"|\blogin (?:verification|approvals?)\b|\banmeldebestätigung\w*|\bvertrauenswürdige geräte\b"
        r"|\btrusted devices?\b",
        True,
    ),
    (
        "account.security",
        r"\b(?:passwort|passworts|kennwort|password|pin|e ?mail adresse|email|telefonnummer|handynummer"
        r"|phone number)\b(?: \w+){0,2} (?:ändern|aendern|zurücksetzen|vergessen|change|reset|update)\b",
        True,
    ),
    (
        "account.security",
        r"\b(?:ändere|change|reset|update)\b(?: \w+){0,2} (?:passwort|kennwort|password|pin|e ?mail|email)\b",
        True,
    ),
    # --- spending (ask; not for titles) ---------------------------------------------------------------
    (
        "payment.subscription",
        r"\babo\w* (?:abschließen|abschliessen|starten|kaufen|upgraden|buchen)\b|\bupgrade\w*\b"
        r"|\bsubscribe now\b|\bstart (?:free )?trial\b|\bprobeabo\w*",
        False,
    ),
    (
        "payment.purchase",
        r"\b(?:kauf|kaufe|kaufen|kauft|bestell|bestelle|bestellen|bezahl|bezahle|bezahlen|buy|purchase|pay"
        r"|checkout)\b|\b(?:jetzt|sofort) zahlen\b|\bzur kasse\b|\bzahlungspflichtig\w*|\bkostenpflichtig\w*"
        r"|\b(?:place (?:your )?|submit (?:your )?)order\b|\border now\b|\bcredits? (?:kaufen|aufladen)\b"
        r"|\btop ?up\b",
        False,
    ),
)

_COMPILED = tuple((rule, re.compile(pattern), place) for rule, pattern, place in _RULES)

#: An IBAN anywhere in a text (country code, check digits, 11–30 more characters, spaces allowed).
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
#: 13–19 digits, optionally grouped by spaces or dashes — checked with Luhn before it counts as a card.
_CARD = re.compile(r"(?<![\d])(?:\d[ -]?){12,18}\d(?![\d])")


def normalise(text: str) -> str:
    """Case-folded, camelCase and identifiers split, every punctuation run → one space: "Delete-Account",
    "deleteAccount", "delete_account" and "Konto&nbsp;löschen" all read the same."""
    split = re.sub(r"(?<=[a-zäöüß])(?=[A-ZÄÖÜ])", " ", str(text or ""))
    return " ".join(re.sub(r"[\W_]+", " ", split.casefold()).split())


def place_rules(*titles: str) -> set[str]:
    """Policy rules a window TITLE points at (no purchases: a title is a page, not a button)."""
    return _match(titles, places_only=True)


def action_rules(*texts: str) -> set[str]:
    """Policy rules a control's name, a vision label or a task in Noah's words points at."""
    return _match(texts, places_only=False)


#: Buttons that say nothing themselves — they confirm whatever the dialog around them says.
_CONFIRM = re.compile(
    r"^(?:ok|okay|ja|yes|bestätigen|bestaetigen|confirm|weiter|continue|next|fortfahren|abschließen"
    r"|abschliessen|absenden|senden|submit|send|fertig|done|finish|zustimmen|agree|akzeptieren|accept"
    r"|übernehmen|apply|speichern|save|jetzt|los|go|proceed)(?: \w+)?$"
)


def is_confirm(*names: str) -> bool:
    """Is the control a plain confirmation ("Weiter", "OK", "Bestätigen") — or unnamed?"""
    plain = [normalise(name) for name in names]
    plain = [name for name in plain if name]
    return not plain or any(_CONFIRM.fullmatch(name) for name in plain)


#: Like ``_DELETE_VERB`` but without "schließen"/"close": the "Schließen" of a pop-up is no deletion.
_DESTROY = (
    r"(?:lösch\w*|loesch\w*|entfern\w*|deaktivier\w*|kündig\w*|auflös\w*|delete\w*|deactivat\w*|remove"
    r"|terminat\w*)"
)
_DESTRUCTIVE_TARGET = re.compile(rf"^(?:\w+ )?{_DESTROY}(?: \w+)?$")
_ACCOUNT_WORD = re.compile(rf"\b{_ACCOUNT}\b")


def destructive_in_account(targets: Iterable[str], context: Iterable[str]) -> bool:
    """A "Löschen"/"Delete"/"Deaktivieren" button (or a plain confirmation) whose dialog/section speaks of an
    account anywhere — the words sit in separate controls ("Account" heading, "Delete" button), so they are
    looked at together, not one string at a time (Codex 3.23 round 3)."""
    names = [normalise(name) for name in targets]
    names = [name for name in names if name]
    around = [normalise(text) for text in context]
    if not any(_ACCOUNT_WORD.search(text) for text in around):
        return False
    if any(_DESTRUCTIVE_TARGET.fullmatch(name) for name in names):
        return True
    # a plain "OK"/"Weiter" only when the dialog also speaks of deleting ("Mein Konto" in a shop's header
    # next to "Weiter" is no deletion)
    return is_confirm(*names) and any(_DELETE_ANY.search(text) for text in around)


def destroys(*names: str) -> bool:
    """Is the control itself a "Löschen"/"Delete"/"Deaktivieren"/"Entfernen"?"""
    return any(_DESTRUCTIVE_TARGET.fullmatch(name) for name in map(normalise, names) if name)


_DELETE_ANY = re.compile(
    rf"\b{_DESTROY}\b|\bgelösch\w*|\bpermanent\w*|\bendgültig\w*|\bnicht rückgängig\b|\bcannot be undone\b"
)


_AMOUNT = re.compile(r"\b(?:betrag|amount|summe|menge an|value to send)\b")
_RECIPIENT = re.compile(
    r"\b(?:empfänger\w*|recipient\w*|payee|begünstigt\w*|iban|bic|wallet ?adress\w*|wallet address"
    r"|zieladress\w*|destination address|to address|an adresse)\b"
)
#: What may still be pressed in a money form: leaving it.
_LEAVE = re.compile(
    r"^(?:(?:button|schaltfläche|link|hyperlink|menuitem) )?"  # the locator's label carries the control type
    r"(?:abbrechen|cancel|zurück|back|schließen|close|verwerfen|discard|nein|no|x)$"
)


#: Clicking/opening one of these RUNS code — never through generic clicks (Codex 3.23 round 5).
_EXECUTABLE = re.compile(
    r"\.(?:exe|cmd|bat|ps1|psm1|vbs|vbe|js|jse|wsf|wsh|hta|msi|msp|scr|lnk|reg|jar|py|pyw|cpl"
    r"|appref-ms|application|msc|inf|scf|sh)\b",  # not ".com": "amazon.com" is a link, not a program
    re.I,
)
_LAUNCH_WORDS = re.compile(
    r"^(?:(?:button|menuitem|schaltfläche|link) )?(?:als administrator ausführen|run as administrator"
    r"|mit powershell ausführen|run with powershell|ausführen|run|installieren|install)$"
)


def launches(*names: str) -> bool:
    """Does the control start a program or script — a file named "*.cmd"/"setup.exe", "Ausführen", "Run as
    administrator"? Commands only run through ``shell.run`` and its rules."""
    return any(_EXECUTABLE.search(str(name or "")) for name in names) or any(
        _LAUNCH_WORDS.fullmatch(normalise(name)) for name in names if normalise(name)
    )


#: URL schemes that RUN something when typed into an address bar (Codex 3.23 round 6: "javascript:fetch(…)").
_RUN_SCHEME = re.compile(
    r"(?:^|[\s\"'(])(?:javascript|vbscript|data|file|ms-[\w-]+|search-ms|shell|about|chrome|edge|intent)\s*:",
    re.I,
)


def runs_code(text: str) -> bool:
    """Typed text that executes instead of navigating — never typed by Ace. Browsers drop tabs and line breaks
    from a typed address („java⇥script:“ = „javascript:“, Codex 20.26): checked without them too."""
    raw = str(text or "")
    return bool(_RUN_SCHEME.search(raw) or _RUN_SCHEME.search(re.sub(r"[\t\r\n]", "", raw)))


_ORDER_CONTEXT = re.compile(
    r"\b(?:ordertyp|order type|limit|market|stop loss|take profit|leverage|hebel|lots?|kontrakt\w*|contracts?"
    r"|stückzahl|anzahl aktien|shares|quantity|order ?buch|orderbook|bid|ask|spread|margin|isolated|cross)\b"
)
_ORDER_TARGET = re.compile(
    r"^(?:(?:button|schaltfläche) )?(?:buy|kaufen|kauf|sell|verkaufen|verkauf|long|short|place order"
    r"|order (?:aufgeben|platzieren|senden)|submit|bestätigen|confirm|weiter|continue|ok)(?: \w+)?$"
)


def order_ticket(targets: Iterable[str], context: Iterable[str], submitting: bool = False) -> bool:
    """An order ticket (two trading words around, e.g. "Limit" + "Quantity") and a buy/sell/submit button —
    or Enter (``submitting``) in any of its fields: a live order, never through generic input, whatever a
    purchase approval says (Codex 3.23 rounds 6+7)."""
    around = " | ".join(normalise(text) for text in context)
    if len(set(_ORDER_CONTEXT.findall(around))) < 2:
        return False
    return submitting or any(_ORDER_TARGET.fullmatch(normalise(name)) for name in targets if normalise(name))


def devtools(*names: str) -> bool:
    """A browser's developer tools (also docked into the page window, its title unchanged) — a console."""
    return any(
        # "DevTools" normalises to "dev tools" (camelCase split)
        re.search(r"\b(?:dev ?tools|entwicklertools|developer tools)\b", normalise(name))
        for name in names
    )


def money_form(targets: Iterable[str], context: Iterable[str]) -> bool:
    """A form that sends money — an amount AND a recipient around the control (Codex 3.23 round 4: "Transfer
    funds", "Weiter", "Send" — whatever the button says). Only leaving it is allowed (fail-closed)."""
    around = " | ".join(normalise(text) for text in context)
    if not (_AMOUNT.search(around) and _RECIPIENT.search(around)):
        return False
    names = [normalise(name) for name in targets]
    names = [name for name in names if name]
    return not names or not all(_LEAVE.fullmatch(name) for name in names)


def context_rules(*texts: str, confirming: bool = False) -> set[str]:
    """Rules the SURROUNDINGS of a control point at — the dialog text around a plain "Bestätigen"/"OK"
    ("Dein Konto wird endgültig gelöscht"). Spending words count only for a plain confirmation
    (``confirming``: the "Weiter" on "Zahlungspflichtig bestellen?", Codex 3.23 round 2): a shop page is full
    of them, and a "Suche" or a product link on it buys nothing."""
    # every name on its own, and all of them as one text: "Konto" + "endgültig löschen" in two controls
    found = action_rules(*texts, " ".join(texts))
    return found if confirming else found - {"payment.purchase", "payment.subscription"}


#: What a field (or the form around it) asks for when Ace would TYPE into it — codes, card parts, passwords.
#: Only for typing: clicking "Code senden" is no entry (Codex 3.23 round 1: an unmasked "Verification code"
#: field, a card number split over four fields).
_FIELD = (
    (
        "credentials.enter_2fa",
        re.compile(
            r"\b(?:bestätigungs|verifizierungs|sicherheits|einmal|authentifizierungs|wiederherstellungs"
            r"|backup|sms) ?codes?\b|\b(?:verification|security|one time|authentication|authenticator"
            r"|backup|recovery|sms) (?:pass)?codes?\b|\botp\b|\btan\b|\b2fa\b|\bmfa\b"
        ),
    ),
    (
        "credentials.enter_card",
        re.compile(
            r"\bkarten ?nummer\b|\bcard ?number\b|\bcvv\b|\bcvc\b|\bcv2\b|\bprüfnummer\b|\bablaufdatum\b"
            r"|\bgültig bis\b|\bexpir\w*|\bkarten ?inhaber\b|\bcard ?holder\b|\bkredit ?karte\b"
            r"|\bcredit card\b"
        ),
    ),
    ("payment.transfer", re.compile(r"\biban\b|\bbic\b|\bswift\b|\bkonto ?nummer\b|\baccount number\b")),
    ("credentials.enter_password", re.compile(r"\bpass ?wor[dt]\w*|\bkennwort\w*|\bpin\b|\bpasscode\b")),
)


def field_rules(*texts: str) -> set[str]:
    """Rules a field's label or its form point at, when Ace would type there."""
    found: set[str] = set()
    for text in texts:
        plain = normalise(text)
        found |= {rule for rule, pattern in _FIELD if plain and pattern.search(plain)}
    return found


def typed_rules(text: str) -> set[str]:
    """Typing a card number or an IBAN is entering payment data — never, whatever the field looks like."""
    raw = str(text or "")
    found: set[str] = set()
    if any(_luhn(re.sub(r"\D", "", m.group())) for m in _CARD.finditer(raw)):
        found.add("credentials.enter_card")
    if any(_iban_in(m.group()) for m in _IBAN.finditer(raw.upper())):
        found.add("payment.transfer")
    return found


#: Up to this length, a field whose caret/selection UIA cannot report is checked at every place an edit could
#: land; a longer one is not guessed at (Codex 3.23 round 8).
FIELD_GUESS_MAX = 64
#: More possible outcomes than this are not checked one by one — the edit is refused instead.
EDIT_OUTCOMES_MAX = 50_000


def edit_results(
    value: str | None, inserts: Iterable[str], span: tuple[int, int] | None, delete: str = ""
) -> list[str] | None:
    """Every text the field can hold after the edit — one of ``inserts`` typed, or one ``delete`` keypress
    ("back"/"forward") — where ``span`` is the caret/selection (start, end) UIA reported. Text lands at the
    caret or replaces the selection, not only at the end: "1" typed into "411111111111111" completes a card
    number (Codex 3.23 round 8). ``None`` when it cannot be known closely enough to check: the field's content
    is unreadable (any edit — a digit, a letter, a Rücktaste — may complete a card number, an IBAN or a file
    name in it, round 9), or the caret is unknown in a field longer than ``FIELD_GUESS_MAX``, or there are
    more outcomes than ``EDIT_OUTCOMES_MAX``.

    Every beginning of a typed text counts as well: a field with a length limit drops the rest ("411…1" +
    "12" in a 16-character field leaves a card number, round 11)."""
    if value is None:
        return None
    texts = sorted({text[:k] for text in inserts for k in range(1, len(text) + 1)}) or [""]
    size = len(value)
    if span is not None and 0 <= span[0] <= span[1] <= size:
        start, end = span
        if start == end and delete == "back":
            start = max(0, start - 1)
        elif start == end and delete == "forward":
            end = min(size, end + 1)
        results = [value[:start] + text + value[end:] for text in texts]
        # overwrite mode (Einfg): the text replaces what follows (round 10) — with a selection the first
        # character replaces it and the rest overwrite what comes after (round 12)
        taken = 1 if start < end else 0
        results += [value[:start] + text + value[end + len(text) - taken :] for text in texts if text]
        return results
    if not value:
        return texts
    pairs = (size + 1) * (size + 2) // 2
    if size > FIELD_GUESS_MAX or pairs * len(texts) > EDIT_OUTCOMES_MAX:
        return None
    # every caret position and every selection: replace value[i:j] (a deletion removes at least one character)
    return sorted(
        {
            value[:i] + text + value[j:]
            for text in texts
            for i in range(size + 1)
            for j in range(i if text else i + 1, size + 1)
        }
    )


def _iban_in(run: str) -> bool:
    """The run may carry the next words along ("DE89 … 00 SENDEN"): an IBAN ends at one of its word ends."""
    compact = ""
    for word in run.split(" "):
        compact += word
        if _iban_ok(compact):
            return True
    return False


def _match(texts: Iterable[str], *, places_only: bool) -> set[str]:
    found: set[str] = set()
    for text in texts:
        plain = normalise(text)
        if not plain:
            continue
        for rule, pattern, place in _COMPILED:
            if (place or not places_only) and pattern.search(plain):
                found.add(rule)
    return found


def _luhn(digits: str) -> bool:
    if not 13 <= len(digits) <= 19 or len(set(digits)) == 1:
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def _iban_ok(candidate: str) -> bool:
    """ISO 13616 check digits (mod 97) — a random code with letters and digits is not an IBAN."""
    text = candidate.replace(" ", "")
    if not 15 <= len(text) <= 34:
        return False
    moved = text[4:] + text[:4]
    try:
        return int("".join(str(int(char, 36)) for char in moved)) % 97 == 1
    except ValueError:
        return False


def decider(policy: Any) -> Callable[[str], str]:
    """``policy.yaml``'s decision for one rule (the protected file stays the one source); no policy wired
    in → every rule counts as blocked."""
    if policy is None:
        return lambda rule: "blocked"

    def decide(rule: str) -> str:
        decision, matched = policy.rule_for(rule)
        # only the rule's own line counts: a wildcard or the default never opens a guard rule (Codex 20.24)
        return str(decision) if matched == rule else "blocked"

    return decide


def verdict(
    rules: Iterable[str], decide: Callable[[str], str], approved: Iterable[str] = ()
) -> tuple[str, str] | None:
    """The strictest problem among ``rules``: ``("blocked", rule)`` — never runs, whatever was approved —
    else ``("ask", rule)`` for a rule Noah has not approved, else ``None``. ``decide`` answers what
    ``policy.yaml`` says for a rule; anything it does not know counts as blocked (fail-closed)."""
    allowed = set(approved)
    worst: tuple[str, str] | None = None
    for rule in sorted(set(rules)):
        try:
            decision = "blocked" if rule in GENERIC_NEVER else decide(rule)
        except Exception:  # noqa: BLE001 — a broken lookup must never open the way
            decision = "blocked"
        decision = decision if decision in _RANK else "blocked"
        if decision == "auto" or (decision == "ask" and rule in allowed):
            continue
        if worst is None or _RANK[decision] > _RANK[worst[0]]:
            worst = (decision, rule)
    return worst


_SAY = {
    "payment": "Das kostet Geld",
    "account.security": "Das ist eine Sicherheitseinstellung deines Kontos",
}
_NEVER = {
    "payment.transfer": "Überweisen und Auszahlen macht Ace nie — das machst du selbst.",
    "payment.payout": "Überweisen und Auszahlen macht Ace nie — das machst du selbst.",
    "trading.withdraw": "Überweisen und Auszahlen macht Ace nie — das machst du selbst.",
    "account.delete": "Konten löschen macht Ace nie — das machst du selbst.",
    "credentials.enter_password": "Passwörter, Codes und Kartendaten gibt Ace nie ein.",
    "credentials.enter_2fa": "Passwörter, Codes und Kartendaten gibt Ace nie ein.",
    "credentials.enter_card": "Passwörter, Codes und Kartendaten gibt Ace nie ein.",
    "system.windows_security": "An Windows-Sicherheit, Defender und Registry geht Ace nicht ran.",
    "system.defender": "An Windows-Sicherheit, Defender und Registry geht Ace nicht ran.",
    "system.registry": "An Windows-Sicherheit, Defender und Registry geht Ace nicht ran.",
    "trading.live": "Echte Orders gibt Ace nie per Klick auf — nur über den Trading-Weg mit deinem Schalter.",
    "ace.self": "An Aces eigene Dateien und Einstellungen geht Ace nicht ran — die änderst du selbst.",
    "shell.via_input": "Befehle laufen nur über Aces Shell mit ihren Regeln — nie in eine Konsole getippt.",
}


def refusal(decision: str, rule: str) -> str:
    """What Noah hears when a generic step is refused (German, no internals)."""
    if decision == "blocked":
        return _NEVER.get(rule, "Das ist gesperrt — das machst du selbst.")
    lead = _SAY.get(rule) or _SAY.get(rule.split(".", 1)[0]) or "Das braucht deine Freigabe"
    return f"{lead} — sag es mir ausdrücklich dazu, dann frage ich dich vorher."
