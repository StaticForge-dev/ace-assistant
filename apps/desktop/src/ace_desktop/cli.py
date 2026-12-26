"""`ace` command line (desktop)."""

from __future__ import annotations

import argparse
import sys

from . import assistant, doctor
from .connectors import probe

#: ``ace mail <action>`` → (key in the vault, systemd credential on the server) — ``server_mail`` only reads
MAIL_SERVER_KEYS = {
    "server-host": ("MAIL_IMAP_HOST", "mail_imap_host"),
    "server-user": ("MAIL_USER", "mail_user"),
    "server-password": ("MAIL_PASSWORD", "mail_password"),
}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    from ace_kernel.logs import safe_logging

    safe_logging()  # tracebacks without local values: no token, key or decrypted data on the console

    parser = argparse.ArgumentParser(prog="ace", description="Ace 2.0 (Desktop)")
    commands = parser.add_subparsers(dest="command", required=True)

    doc = commands.add_parser("doctor", help="zeigt, was fehlt und was als Nächstes zu tun ist")
    doc.add_argument("--deep", action="store_true", help="zusätzlich CLI-Smoke-Test und `claude mcp list`")
    doc.add_argument("--json", action="store_true", help="maschinenlesbar (für das HUD)")

    connectors = commands.add_parser("connectors", help="claude.ai-Konnektoren")
    connector_actions = connectors.add_subparsers(dest="action", required=True)
    connector_actions.add_parser("probe", help="Capability-Manifest neu erstellen (echte Lese-Aufrufe)")

    say = commands.add_parser("say", help="Textbefehl ausführen (Policy → Werkzeug → Audit)")
    say.add_argument("text")

    do = commands.add_parser("do", help="Auftrag am Bildschirm erledigen (sehen → klicken → prüfen)")
    do.add_argument("goal", help="z. B. „rechne im Taschenrechner 12 mal 7“")
    do.add_argument("--fenster", default="", help="Titel, Programm oder hwnd:<n>; leer = Vordergrund")
    do.add_argument("--schritte", type=int, default=8, help="maximale Anzahl Schritte (Standard 8)")
    do.add_argument("--sekunden", type=float, default=180.0, help="Zeitbudget (Standard 180 s)")

    bench = commands.add_parser("bench", help="M2-Messung: Befehl → Starts abgesetzt → Fenster sichtbar")
    bench.add_argument("text", nargs="?", default="Öffne YouTube und Twitch")

    voice = commands.add_parser("voice", help="Stimme (M3)")
    voice_actions = voice.add_subparsers(dest="action", required=True)
    voice_actions.add_parser("models", help="lokale Sprachmodelle laden (Whisper, Piper, Wake-Word)")
    serve = voice_actions.add_parser("serve", help="Sprach-Server starten (http://127.0.0.1:8766)")
    serve.add_argument("--wach", action="store_true", help="wach starten (ohne Weckwort)")
    voice_actions.add_parser("latency", help="gemessene Latenz (P50/P95)")

    audit = commands.add_parser("audit", help="Audit-Log")
    audit_actions = audit.add_subparsers(dest="action", required=True)
    audit_actions.add_parser("verify", help="Hash-Kette prüfen")

    link = commands.add_parser("link", help="Verbindung zum Core (VPS, M5)")
    link_actions = link.add_subparsers(dest="action", required=True)
    join = link_actions.add_parser("join", help="diesen PC mit einem Einmal-Code beim Core anmelden")
    join.add_argument("core_url", help="z. B. http://ace-core:8770 (über Tailscale)")
    join.add_argument("code", help="Einmal-Code von `ace-core enroll` (10 Minuten gültig)")
    send = link_actions.add_parser("upload", help="fertige Datei in den Artefakt-Speicher des Cores")
    send.add_argument("file", help="z. B. ein fertiger Clip")
    send.add_argument("--id", help="Name im Speicher (Standard: aus dem Datei-Hash)")

    core_backup = commands.add_parser(
        "core-backup", help="Sicherungen des Servers (age-verschlüsselt) auf dem PC"
    )
    backup_actions = core_backup.add_subparsers(dest="action", required=True)
    backup_actions.add_parser(
        "key", help="öffentlichen Schlüssel für den Server zeigen (beim 1. Mal anlegen)"
    )
    backup_actions.add_parser("pull", help="jetzt eine Sicherung holen und prüfen")
    backup_actions.add_parser(
        "list", help="alle Sicherungen am PC: mit dem heutigen Schlüssel lesbar oder nicht"
    )
    check = backup_actions.add_parser(
        "check", help="Sicherung entschlüsseln und prüfen (Standard: die neueste)"
    )
    check.add_argument("file", nargs="?")
    restore = backup_actions.add_parser("open", help="Sicherung in eine NEUE Datenbank-Datei entschlüsseln")
    restore.add_argument("file")
    restore.add_argument("target")

    evidence = commands.add_parser("evidence", help="verschlüsselte Belege sensibler Aufrufe (90 Tage)")
    evidence_actions = evidence.add_subparsers(dest="action", required=True)
    evidence_actions.add_parser("list", help="alle Belege: Nummer, angelegt, gelöscht am (ohne Inhalt)")
    show = evidence_actions.add_parser("show", help="einen Beleg entschlüsselt zeigen (nur hier am PC)")
    show.add_argument("id", help="z. B. bel-… aus dem Audit")

    telegram = commands.add_parser("telegram", help="Telegram-Bot (Fernbedienung vom Handy)")
    telegram_actions = telegram.add_subparsers(dest="action", required=True)
    telegram_actions.add_parser("pair", help="Kopplungs-Code erzeugen (10 Minuten, nur Noahs Chat)")
    telegram_actions.add_parser(
        "server-token", help="Bot-Token NUR in eine Pipe zum Server (setup.sh creds), nie aufs Terminal"
    )
    telegram_actions.add_parser("owner-id", help="Noahs gekoppelte Chat-ID (für ace-core telegram owner)")

    groq = commands.add_parser("groq", help="Groq-Schlüssel für den Server (Telegram bei PC aus)")
    groq_actions = groq.add_subparsers(dest="action", required=True)
    groq_actions.add_parser(
        "server-key", help="Groq-Schlüssel NUR in eine Pipe zum Server (setup.sh creds), nie aufs Terminal"
    )

    claude_api = commands.add_parser("anthropic", help="Claude-API-Schlüssel für den Server (Telegram)")
    claude_actions = claude_api.add_subparsers(dest="action", required=True)
    claude_actions.add_parser(
        "server-key",
        help="Claude-API-Schlüssel NUR in eine Pipe zum Server (setup.sh creds), nie aufs Terminal",
    )

    shop = commands.add_parser("shop", help="Shopify-Schlüssel für den Server (Bestellungen bei PC aus)")
    shop_actions = shop.add_subparsers(dest="action", required=True)
    for action in ("server-id", "server-secret"):
        shop_actions.add_parser(
            action, help="Schlüssel NUR in eine Pipe zum Server (setup.sh creds), nie aufs Terminal"
        )

    keys_cmd = commands.add_parser("keys", help="Schlüssel: .env → Windows-Tresor (nie Werte anzeigen)")
    keys_actions = keys_cmd.add_subparsers(dest="action", required=True)
    keys_actions.add_parser("status", help="woher jeder Schlüssel kommt (nur Namen)")
    key_import = keys_actions.add_parser("import", help=".env in den Windows-Tresor überführen")
    key_import.add_argument("--overwrite", action="store_true", help="anderen Wert im Tresor ersetzen")
    key_import.add_argument("--example", action="store_true", help="auch .env.example (Git!) leeren")

    youtube = commands.add_parser("youtube", help="YouTube verbinden")
    youtube_actions = youtube.add_subparsers(dest="action", required=True)
    youtube_actions.add_parser(
        "login", help="einmal im Browser zustimmen → Token direkt in den Windows-Tresor"
    ).add_argument("--channel", default="", help="weiteres Konto: Kanal-Name aus social.yaml, z. B. yt-clips")
    for action in ("server-id", "server-secret", "server-token"):
        server_key = youtube_actions.add_parser(
            action, help="Schlüssel NUR in eine Pipe zum Server (setup.sh creds), nie aufs Terminal"
        )
        if action == "server-token":
            server_key.add_argument("--channel", default="", help="Token dieses Kanals (z. B. yt-clips)")

    mail_cmd = commands.add_parser("mail", help="Postfach-Login für den Server (Hinweis bei PC aus)")
    mail_actions = mail_cmd.add_subparsers(dest="action", required=True)
    for action in MAIL_SERVER_KEYS:
        mail_actions.add_parser(
            action, help="Wert NUR in eine Pipe zum Server (setup.sh creds), nie aufs Terminal"
        )

    tiktok = commands.add_parser("tiktok", help="TikTok verbinden (nur Entwürfe)")
    tiktok.add_subparsers(dest="action", required=True).add_parser(
        "login", help="einmal im Browser zustimmen → Dauer-Token direkt in den Windows-Tresor"
    ).add_argument("--channel", default="", help="weiteres Konto: Kanal-Name aus social.yaml, z. B. tt-clips")

    args = parser.parse_args(argv)
    if args.command == "say":
        return assistant.cli_say(args.text)
    if args.command == "do":
        return assistant.cli_do(args.goal, args.fenster, args.schritte, args.sekunden)
    if args.command == "bench":
        from . import bench as bench_mod

        return bench_mod.cli_bench(args.text)
    if args.command == "voice" and args.action == "models":
        from .voice import assets

        return assets.download_all()
    if args.command == "voice" and args.action == "serve":
        from .voice import server

        return server.cli_serve(start_awake=args.wach)
    if args.command == "voice" and args.action == "latency":
        from .paths import data_dir
        from .voice import latency

        print(latency.summary(data_dir() / "voice_latency.jsonl"))
        return 0
    if args.command == "audit" and args.action == "verify":
        return assistant.cli_audit_verify()
    if args.command == "link" and args.action == "join":
        from . import link_setup

        return link_setup.cli_join(args.core_url, args.code)
    if args.command == "link" and args.action == "upload":
        return _link_upload(args.file, args.id)
    if args.command == "core-backup":
        return _core_backup(args.action, getattr(args, "file", None), getattr(args, "target", None))
    if args.command == "evidence":
        return _evidence(args.action, getattr(args, "id", None))
    if args.command == "telegram" and args.action == "pair":
        return _telegram_pair()
    if args.command == "telegram" and args.action == "server-token":
        return _to_server_pipe("TELEGRAM_BOT_TOKEN", "telegram server-token", "telegram_bot_token")
    if args.command == "groq" and args.action == "server-key":
        return _to_server_pipe("GROQ_API_KEY", "groq server-key", "groq_api_key")
    if args.command == "anthropic" and args.action == "server-key":
        return _to_server_pipe("ACE_SERVER_ANTHROPIC_KEY", "anthropic server-key", "anthropic_api_key")
    if args.command == "shop" and args.action == "server-id":
        return _to_server_pipe("SHOPIFY_CLIENT_ID", "shop server-id", "shopify_client_id")
    if args.command == "shop" and args.action == "server-secret":
        return _to_server_pipe("SHOPIFY_CLIENT_SECRET", "shop server-secret", "shopify_client_secret")
    youtube_keys = {
        "server-id": ("YOUTUBE_CLIENT_ID", "youtube_client_id"),
        "server-secret": ("YOUTUBE_CLIENT_SECRET", "youtube_client_secret"),
        "server-token": ("YOUTUBE_REFRESH_TOKEN", "youtube_refresh_token"),
    }
    if args.command == "youtube" and args.action in youtube_keys:
        name, cred = youtube_keys[args.action]
        if args.action == "server-token" and args.channel:
            import re

            from ace_core.social_platforms import channel_key

            if not re.fullmatch(r"[a-z0-9_-]{2,32}", args.channel):
                print("Kanal-Name: nur a–z, 0–9, - und _ (2–32 Zeichen).")
                return 1
            name = channel_key(name, args.channel)
            cred = name.lower()  # YOUTUBE_REFRESH_TOKEN__YT_CLIPS → youtube_refresh_token__yt_clips
        return _to_server_pipe(name, f"youtube {args.action}", cred)
    if args.command == "mail":
        name, cred = MAIL_SERVER_KEYS[args.action]
        return _to_server_pipe(name, f"mail {args.action}", cred)
    if args.command == "telegram" and args.action == "owner-id":
        return _telegram_owner_id()
    if args.command == "keys":
        from . import key_import
        from .paths import repo_root

        if args.action == "status":
            print(key_import.status())
            return 0
        bad = False
        for name, blank in ((".env", False), (".env.example", True)):
            if blank and not args.example:
                left = key_import.plaintext_names(repo_root() / name)
                if left:
                    print(
                        f".env.example (Git!) hat Werte für: {', '.join(left)} → `ace keys import --example`"
                    )
                continue
            result = key_import.import_file(repo_root() / name, blank=blank, overwrite=args.overwrite)
            print(result.text(name))
            bad = bad or bool(result.failed or result.conflict or result.in_git)
        return 1 if bad else 0
    if args.command == "youtube" and args.action == "login":
        from . import youtube_login

        return youtube_login.login(channel=args.channel)
    if args.command == "tiktok" and args.action == "login":
        from . import tiktok_login

        return tiktok_login.login(channel=args.channel)
    if args.command == "doctor":
        return doctor.run(deep=args.deep, as_json=args.json)
    if args.command == "connectors" and args.action == "probe":
        return probe.main()
    parser.error("unbekannter Befehl")
    return 2


def _telegram_pair() -> int:
    from ace_core.telegram import TelegramBot
    from ace_kernel.db import Database

    from . import keys
    from .paths import data_dir

    token = keys.get("TELEGRAM_BOT_TOKEN")
    if not token:
        print("Kein TELEGRAM_BOT_TOKEN in der .env — erst den Bot bei @BotFather anlegen.")
        return 1

    async def unused(text: str) -> None:
        return None

    bot = TelegramBot(token, Database(data_dir() / "desktop.db"), on_text=unused, on_stop=lambda reason: None)
    code = bot.start_pairing()
    print(f"Kopplungs-Code: {code}  (10 Minuten gültig)")
    print(f"Schick deinem Bot in Telegram:  /pair {code}")
    print("Ace muss dafür laufen (start-ace.cmd).")
    return 0


def _to_server_pipe(name: str, command: str, cred: str) -> int:
    """A secret for the server (M5d: bot token, Groq key) — only into a pipe (``| ssh … setup.sh creds …``),
    so it is never shown on a screen, in a chat or in a scrollback."""
    import os
    import stat
    import sys

    from . import keys

    try:
        is_pipe = stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode)
    except (OSError, ValueError):
        is_pipe = False
    if not is_pipe:  # a terminal or a file (`> key.txt`) — never; the receiving side must keep it secret
        print(
            f"Nur in eine Pipe: ace {command} | ssh root@<server> 'bash /root/setup.sh creds {cred}'",
            file=sys.stderr,
        )
        return 2
    value = keys.get(name)
    if not value:
        print(f"Kein {name} im Tresor.", file=sys.stderr)
        return 1
    sys.stdout.write(value)
    sys.stdout.flush()
    return 0


def _telegram_owner_id() -> int:
    from ace_core.telegram import TelegramBot
    from ace_kernel.db import Database

    from .paths import data_dir

    async def unused(text: str) -> None:
        return None

    owner = TelegramBot(
        "-", Database(data_dir() / "desktop.db"), on_text=unused, on_stop=lambda r: None
    ).owner
    if owner is None:
        print("Telegram ist auf dem PC nicht gekoppelt.")
        return 1
    print(owner)
    return 0


def _link_upload(file: str, artifact_id: str | None) -> int:
    """`ace link upload <Datei>` — resumable, verified; prints the core's answer (never the token)."""
    import asyncio
    from pathlib import Path

    import aiohttp

    from .artifact_upload import UploadError, sha256_of
    from .core_link import LinkConfigError, upload_artifact

    path = Path(file)
    if not path.is_file():
        print(f"Datei nicht gefunden: {path}")
        return 1
    try:
        name = artifact_id or f"pc-{sha256_of(path)[:24]}"
        state = asyncio.run(upload_artifact(path, name, source="pc-cli"))
        size = path.stat().st_size
    except aiohttp.ClientError as exc:  # its text may quote raw answer bytes: only the kind is shown (Codex)
        print(f"Upload fehlgeschlagen: Verbindung zum Core gestört ({type(exc).__name__})")
        return 1
    except (LinkConfigError, UploadError, OSError) as exc:
        print(f"Upload fehlgeschlagen: {exc}")
        return 1
    if state.get("upload_state") != "verified":
        print("Upload fehlgeschlagen: der Core hat die Datei nicht bestätigt")
        return 1
    print(f"{path.name} → {name}: verified ({size} Bytes, SHA-256 vom Core geprüft)")  # our numbers only
    return 0


def _evidence(action: str, evidence_id: str | None) -> int:
    """`ace evidence …` (PLAN §12): the encrypted arguments of sensitive calls — shown only on Noah's own
    terminal; ``list`` never shows content."""
    import json

    from ace_kernel.db import Database
    from ace_kernel.evidence import FILE_NAME, EvidenceError, EvidenceStore

    from . import keys
    from .paths import data_dir

    try:
        store = EvidenceStore(
            Database(data_dir() / FILE_NAME), keys.evidence_key(data_dir() / "evidence.lock")
        )
        if action == "list":
            rows = store.listing()
            for row in rows:
                print(f"{row['id']}  angelegt {row['created_at'][:16]}  gelöscht ab {row['expires_at'][:10]}")
            print(f"{len(rows)} Belege (je 90 Tage)")
            return 0
        print(json.dumps(store.get(str(evidence_id)), ensure_ascii=False, indent=2))
        return 0
    except (EvidenceError, ValueError, OSError) as exc:
        print(f"Beleg: {exc}")
        return 1


def _core_backup(action: str, file: str | None, target: str | None) -> int:
    """`ace core-backup …` — only public facts (public key, file names, sizes), never the secret key."""
    import asyncio
    from pathlib import Path

    from . import core_backup
    from .core_link import LinkConfigError
    from .paths import data_dir

    try:
        if action == "key":
            print("Öffentlicher Backup-Schlüssel (darf auf den Server, ist kein Geheimnis):")
            print(core_backup.recipient())
            print("Auf dem Server:  bash /root/setup.sh backup-key <diesen Schlüssel>")
            return 0
        if action == "pull":
            path = asyncio.run(core_backup.pull(data_dir()))
            print(f"Sicherung geholt, entschlüsselt und geprüft: {path.name} ({path.stat().st_size} Bytes)")
            return 0
        if action == "list":
            who = core_backup.identity()
            if who is None:
                print("Kein Backup-Schlüssel im Windows-Tresor")
                return 1
            found = core_backup.inventory(data_dir(), who)
            for path, problem in found:
                verdict = "lesbar" if problem is None else f"NICHT lesbar — {problem}"
                print(f"{path.name}  {path.stat().st_size:>10} Bytes  {verdict}")
            readable = sum(problem is None for _, problem in found)
            print(f"{readable} von {len(found)} Sicherungen lassen sich mit dem heutigen Schlüssel öffnen")
            return 0
        if action == "check":
            path = Path(file) if file else core_backup.newest(data_dir())
            if path is None:
                print("Noch keine Sicherung vom Server — `ace core-backup pull`")
                return 1
            who = core_backup.identity()
            if who is None:
                print("Kein Backup-Schlüssel im Windows-Tresor")
                return 1
            plain = core_backup.open_copy(core_backup.read_backup(path), who)
            print(f"{path.name}: lässt sich entschlüsseln, Datenbank in Ordnung ({len(plain)} Bytes)")
            return 0
        size = core_backup.restore(Path(str(file)), Path(str(target)))
        print(f"Entschlüsselt nach {target} ({size} Bytes) — der laufende Server wurde nicht verändert")
        return 0
    except (core_backup.BackupError, LinkConfigError, OSError) as exc:
        print(f"Server-Sicherung: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
