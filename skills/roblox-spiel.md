---
name: roblox-spiel
title: Roblox-Spiel planen
domain: business
agents: [auftrag]
triggers: [roblox spiel, roblox spiele, roblox game, roblox games, roblox spielidee, roblox spielideen, luau, roblox studio]
---
# Ziel
Ein eigenes Roblox-Spielkonzept, das auf beobachtbaren Erfolgsmustern aufbaut — mit Design-Dokument,
erster Bau-Reihenfolge und Luau-Skripten als Text zum Kopieren. Roblox Studio bedient Noah.

# Vorgehen
0. **Werkzeug-Check** (Stand 14.12.2026, kurz nachprüfen): Womit baut man das zurzeit am besten?
   - Roblox Studio hat einen eingebauten MCP-Server (create.roblox.com/docs/studio/mcp): Claude kann damit
     im offenen Spiel Skripte schreiben, Dinge bauen und testen. Ace selbst ist noch nicht daran angeschlossen.
   - Script Sync: Studio liest Luau-Dateien aus einem Ordner auf dem PC.
   - ForgeGUI: macht Bilder (Icon, Thumbnail, Oberflächen-Entwurf), kein Spiel; Konto/Credits = Noah.
1. **Was läuft gerade:** öffentlich sichtbare Spiele-Charts/Entdecken-Listen und Statistik-Seiten (über
   die Websuche) — Genre, gleichzeitige Spieler, Alter des Spiels, Update-Rhythmus. Quelle + Datum je Zahl.
2. **Muster herausarbeiten:** Kern-Schleife (was tut der Spieler 30 Sekunden lang immer wieder?),
   Fortschritt (Level, Sammeln, Upgrades), sozialer Teil, Monetarisierung (Game Passes, Developer
   Products), Thumbnail/Titel-Stil.
3. **Eigenes Konzept:** ein Genre-Mix mit klarem Unterschied, klein genug für eine erste Version
   (1 Karte, 1 Kern-Schleife). **Nie** Namen, Figuren, Assets oder Code fremder Spiele übernehmen.
4. **Design-Dokument:** Kern-Schleife, Steuerung, Progression, Belohnungen, Monetarisierung (fair, nichts
   Pay-to-Win-Erzwungenes), Zielgruppe, Altersfreigabe-Hinweis (Roblox-Fragebogen zu Inhalten ausfüllen).
5. **Bau-Reihenfolge:** Meilensteine (Prototyp → spielbar → erste Monetarisierung → Feinschliff).
6. **Luau-Skripte:** je Datei Zweck, wohin in Studio (ServerScriptService, StarterPlayerScripts …), der
   Code als `.txt`. Server prüft alles, was Spieler senden (RemoteEvents nie blind vertrauen), DataStore
   mit Fehlerbehandlung.

# Ergebnis-Dateien
- `markt.md` · `design-dokument.md` · `bau-reihenfolge.md` · `skripte-<name>.txt`
- `noah-checkliste.md`: Studio öffnen, Skripte einfügen, testen, Inhalts-Fragebogen, veröffentlichen.

# Nie
Besucherzahlen oder Einnahmen versprechen · fremde Spiele kopieren · Spieler zu Käufen drängen.
