"""`ace-core` command line (runs on the VPS, M5).

* ``ace-core enroll <device-id> <tailscale-node>`` — one-time code for that device, valid 10 minutes,
  usable only from that Tailscale node. Noah types it on the PC: ``ace link join <core-url> <code>``.
* ``ace-core revoke-device <device-id>`` — immediate: the token dies, open sessions are cut on their next
  message.
* ``ace-core serve --host <tailscale-ip>`` — the core service (link, artifacts, health, Telegram) on its
  Tailscale address only (``serve.py``); systemd runs it on the VPS.
* ``ace-core telegram pair`` — a 6-digit code; Noah sends ``/pair <code>`` to the bot (10 minutes).
  ``ace-core telegram owner <chat-id>`` — take over the chat the PC was already paired with (M5d move).
* ``ace-core --encrypted db encrypt`` — turn an unencrypted core.db into an SQLCipher one (M5d, core stopped).

``--encrypted`` (the VPS always sets it, PLAN §12): core.db opens only with the key systemd hands the process
(``LoadCredentialEncrypted=core_db_key``); without that key the command refuses — never a plain database.
On the VPS the commands run through ``bash setup.sh core <command>``, which provides the key.

The ``node`` of ``enroll`` is resolved through ``tailscale status`` to the device's StableID — the identity
``whois`` reports for its connections (``--raw-node`` stores the argument as it is, for tests).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from ace_kernel.db import Database, DatabaseKeyError, encrypt_file
from ace_kernel.devices import DeviceRegistry

DEFAULT_DB = Path("data") / "core.db"
DB_KEY = "core_db_key"  # the systemd credential with core.db's SQLCipher key (generated on the server)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    from ace_kernel.logs import safe_logging

    safe_logging()  # tracebacks without local values: no token, key or decrypted data on the console
    parser = argparse.ArgumentParser(prog="ace-core", description="Ace 2.0 (Core/VPS)")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Core-Datenbank")
    parser.add_argument(
        "--encrypted", action="store_true", help="core.db nur verschlüsselt öffnen (Schlüssel von systemd)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    enroll = commands.add_parser("enroll", help="Einmal-Code für ein Gerät (10 Minuten)")
    enroll.add_argument("device_id")
    enroll.add_argument("node", help="Tailscale-Gerät (Name aus `tailscale status` oder StableID)")
    enroll.add_argument("--raw-node", action="store_true", help=argparse.SUPPRESS)
    revoke = commands.add_parser("revoke-device", help="Gerät sofort sperren")
    revoke.add_argument("device_id")
    serve = commands.add_parser("serve", help="Core-Dienst starten (nur auf der Tailscale-IP)")
    serve.add_argument("--host", required=True, help="Tailscale-IP dieses Servers (tailscale ip -4)")
    serve.add_argument("--port", type=int, default=8770)
    serve.add_argument("--data", type=Path, default=Path("data"), help="Datenordner (core.db, Artefakte)")
    telegram = commands.add_parser("telegram", help="Telegram auf dem Server koppeln")
    tg = telegram.add_subparsers(dest="telegram_command", required=True)
    tg.add_parser("pair", help="Kopplungs-Code (10 Minuten)")
    owner = tg.add_parser("owner", help="Noahs bisherige Chat-ID übernehmen (Umzug vom PC)")
    owner.add_argument("chat_id", type=int)
    tg.add_parser("solo", help="Kein PC-Bot vorhanden: der Server holt Telegram sofort selbst ab")
    db = commands.add_parser("db", help="Core-Datenbank")
    db.add_subparsers(dest="db_command", required=True).add_parser(
        "encrypt", help="unverschlüsselte core.db verschlüsseln (Dienst gestoppt)"
    )
    args = parser.parse_args(argv)

    key = None
    if args.encrypted:
        from .serve import credential

        key = credential(DB_KEY)
        if key is None:
            print("Kein Datenbank-Schlüssel (systemd-Credential core_db_key) — Abbruch.", file=sys.stderr)
            return 2
    try:
        return _run(parser, args, key)
    except DatabaseKeyError as exc:
        print(f"Core-Datenbank: {exc}", file=sys.stderr)
        return 2


def _run(parser: argparse.ArgumentParser, args: argparse.Namespace, key: str | None) -> int:
    if args.command == "serve":
        return _serve(args.host, args.port, args.data, key)
    if args.command == "telegram":
        return _telegram(args, key)
    if args.command == "db":
        if key is None:
            print("db encrypt braucht --encrypted (Schlüssel von systemd).", file=sys.stderr)
            return 2
        print(f"core.db: {encrypt_file(args.db, key)}")
        return 0
    registry = DeviceRegistry(Database(args.db, key=key))
    if args.command == "enroll":
        node = args.node
        if not args.raw_node:
            from .tailscale import TailscaleError, resolve_node

            try:
                node = asyncio.run(resolve_node(args.node))
            except TailscaleError as exc:
                print(f"Gerät nicht gefunden: {exc}", file=sys.stderr)
                return 1
        from . import tls

        # the core's certificate fingerprint travels inside the code: the PC pins it before sending anything
        _, cert = tls.ensure(args.db.parent)
        code = f"{registry.issue_enrollment(args.device_id, node)}.{tls.fingerprint(cert)}"
        print(f"Einmal-Code für {args.device_id} (10 Minuten, nur von {args.node} = {node}):")
        print(code)
        print(f"Auf dem PC: ace link join https://<tailscale-ip>:8770 {code}")
        return 0
    if args.command == "revoke-device":
        if registry.revoke(args.device_id):
            print(f"{args.device_id} ist gesperrt.")
            return 0
        print(f"{args.device_id} war nicht angemeldet oder ist schon gesperrt.")
        return 1
    parser.error("unbekannter Befehl")
    return 2


def _telegram(args: argparse.Namespace, key: str | None) -> int:
    from .telegram import TelegramBot

    async def unused(text: str) -> None:
        return None

    # the token is not needed to pair: these two only write the bot's own state in the core database
    bot = TelegramBot("-", Database(args.db, key=key), on_text=unused, on_stop=lambda reason: None)
    if args.telegram_command == "pair":
        print(f"An den Bot schicken: /pair {bot.start_pairing()}  (10 Minuten gültig)")
        return 0
    if args.telegram_command == "solo":  # Codex 44.11: a fresh server with no PC bot that could hand over
        from .telegram_relay import mark_solo

        mark_solo(Database(args.db, key=key))
        print("Server-Bot holt Telegram ab dem nächsten Start selbst ab (kein PC-Bot darf laufen).")
        return 0
    if args.chat_id <= 0:
        print("Das ist keine private Chat-ID.", file=sys.stderr)
        return 1
    bot.set_owner(args.chat_id)
    print("Chat übernommen — ab jetzt antwortet der Server-Bot nur diesem Chat.")
    return 0


def _serve(host: str, port: int, data: Path, key: str | None) -> int:
    from .serve import BindRefused, build, check_bind, serve
    from .tailscale import Whois

    try:
        check_bind(host)
    except BindRefused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    from .serve import credential

    core = build(
        data,
        Whois(),
        telegram_token=credential("telegram_bot_token"),
        groq_key=credential("groq_api_key"),  # simple questions with the PC off (part 2) — never shown
        db_key=key,
        # SHOPIFY_CLIENT_ID → shopify_client_id, YOUTUBE_REFRESH_TOKEN → youtube_refresh_token
        shop_keys=lambda name: credential(name.lower()),
    )
    try:
        asyncio.run(serve(core, host, port))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
