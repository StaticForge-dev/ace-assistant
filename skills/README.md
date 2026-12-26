# Aces Abläufe (`skills/`)

Ein Ablauf beschreibt, wie Ace **eine Art Auftrag** am besten angeht — z. B. „Buch für Amazon KDP“ oder
„Website-Kunden finden“. Sagst du „Auftrag: …“ und fällt eines der Stichwörter eines Ablaufs, gibt Ace den
Ablauf dem Planer und jedem Schritt mit. Das Plan-Fenster zeigt dann „Abläufe: …“.

## Was ein Ablauf kann — und was nicht

- Er **hilft beim Planen**: worauf achten, welche Quellen, welche Dateien am Ende vorliegen sollen.
- Er ändert **nie**, was Ace darf: Anmelden, Hochladen, Bezahlen, Veröffentlichen, Credits bleiben deine
  Schritte. Die Regeln im Code gehen immer vor.
- Gewählt wird er **von Aces Code aus deinen eigenen Worten** (ganze Wörter, ä = ae …), nie vom Modell.
  Höchstens 2 Abläufe pro Auftrag (die mit den meisten Treffern).
- Der Text wird **im Plan gespeichert**: dein „Los“ gilt für genau diesen Text, auch ein täglicher Auftrag
  nutzt ihn weiter, selbst wenn die Datei später geändert wird. Neuer Text gilt ab dem nächsten Plan.

## Wer Abläufe ändert

Du selbst oder der Dev-Agent („Dev-Auftrag: Schreib einen Ablauf für …“ → zwei Prüfer → dein „Übernehmen“).
Aces eigene Datei-Werkzeuge dürfen hier nicht schreiben (`policy.yaml`, geschützter Pfad).

## Format

Eine Datei `skills/<name>.md` (Name: a–z, 0–9, Bindestrich), höchstens 12 KB, Text höchstens 8000 Zeichen:

```markdown
---
name: kdp-buch                 # = Dateiname ohne .md
title: Buch für Amazon KDP     # max. 60 Zeichen, steht im Plan-Fenster
domain: business               # business | content | trading | dev | …
agents: [auftrag]              # wer ihn nutzt (heute: auftrag)
triggers: [kdp, malbuch, malbücher, kinderbuch]   # ganze Wörter/Wortgruppen aus deinen Sätzen
---
# Vorgehen
…
```

Fehlerhafte Dateien werden übersprungen und in `ace doctor` unter „Abläufe“ genannt.
