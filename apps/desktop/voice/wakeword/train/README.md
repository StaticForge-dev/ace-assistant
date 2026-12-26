# Eigenes Weckwort „Ace“ trainieren (M7, PLAN §9)

Bis das Modell steht, weckt **„Ace, wach auf“** (lokal), **„Hey Jarvis“** und **Strg+Alt+A**.
Training läuft **auf deinem PC** (CPU, ~10–20 min), ohne Colab, ohne neue Programme.

## 1. Aufnahmen (du)

| Was | Wie viel | Wofür | Beispiel-Ordner |
|---|---|---|---|
| Du sagst „Ace“ / „Hey Ace“ | **20 Aufnahmen** (normal, leise, laut, nah, weiter weg) | **nur Test** — das Modell hört sie nie beim Lernen | `D:\ace\test_ace` |
| Deutsches TV/Podcast/Stream **ohne** „Ace“ | **mind. 1 Stunde** | **nur Test** (Fehlauslöser pro Stunde) | `D:\ace\test_tv` |
| Noch mehr Audio **ohne** „Ace“ (andere Sendungen, Discord, Spiel-Sound) | **1–3 Stunden** | Training: was Ace NICHT wecken soll | `D:\ace\train_tv` |
| optional: weitere „Ace“-Aufnahmen von dir | 10–50 | Training: deine Stimme | `D:\ace\train_ace` |

Aufnehmen mit der Windows-App „Audiorekorder“; jedes Format geht (mp3, m4a, wav …). **Test- und
Trainings-Aufnahmen nie mischen** — das Skript bricht ab, wenn dieselbe Datei in beiden steckt.

## 2. Training (Claude oder du, wenn du nicht spielst — es nutzt die CPU)

```
uv run python -m ace_desktop.voice.wakeword_train --negatives D:\ace\train_tv --noah-train D:\ace\train_ace --test-positives D:\ace\test_ace --test-negatives D:\ace\test_tv
```

- „Ace“ / „Hey Ace“ sprechen dafür ~16 Edge-Stimmen in je 5 Varianten (nur diese kurzen Wörter gehen ins
  Netz, **deine Aufnahmen nie**). Dazu verwechselbare Wörter („Eis“, „Ass“, „Hase“ …) und Alltagssätze.
- `--offline` = ohne Edge (dann braucht es `--noah-train` mit mehr eigenen Aufnahmen).
- Ergebnis in `models\wakeword\training\<Datum>\`: `ace.npz` (Modell), `report.txt` (Abnahme),
  `train.json` (Zahlen). Stimmen-Cache in `models\wakeword\training\train-cache\` (zweiter Lauf schneller).

## 3. Abnahme

Das Skript misst am Ende selbst auf den **Test**-Aufnahmen: bestanden = **≥ 19/20 Treffer** und
**< 1 Fehlauslöser pro Stunde** („ABNAHME ERFÜLLT“). Nachmessen geht jederzeit:

```
uv run python -m ace_desktop.voice.wakeword_eval --model-path models\wakeword\training\<Datum>\ace.npz --positives D:\ace\test_ace --negatives D:\ace\test_tv
```

Nicht bestanden → mehr Trainings-Audio ohne „Ace“ (gegen Fehlauslöser) bzw. mehr eigene „Ace“-Aufnahmen
(gegen verpasste Treffer), dann neu trainieren. **Bestanden → Claude stellt Ace auf das neue Modell um**
(eigener Schritt, mit Live-Test).
