---
name: roblox-video
title: Roblox-Stil-Kurzvideo (Mehrteiler mit A/B-Abstimmung)
domain: content
agents: [auftrag]
triggers: [roblox video, roblox videos, roblox kurzvideo, roblox kurzvideos, roblox short, roblox shorts, roblox clip, roblox clips, roblox stil, in this town, blockvideo, mehrteiler, teil 1, teil 2]
---
# Ziel
Ein 45–70 s langes Hochkant-Video im Roblox-Stil (Bausteinfiguren, 3D, wenig Detail) mit **einer** Erzählerstimme,
das mit einem Haken beginnt und als **Teil 1** einer Serie endet. Gebaut wird es mit dem Baukasten
`tools/roblox_video/` (Three.js + HyperFrames, kein Foto-Generator). Noahs Regeln unten gelten für jede Folge.

# Ablauf
1. **Geschichte** (Englisch, Hook im ersten Satz, ein unhinterfragtes Gesetz der Welt, danach nur vorwärts):
   `tools/roblox_video/make_stories.py` zeigt, wie eine Geschichte als Zeilen + Schüsse (Figuren, Kamera, Requisiten,
   Soundeffekte) aufgebaut ist. Immer nur **Teil 1** liefern, solange Noah nichts anderes sagt.
2. **Sprecher:** Erzähler (ElevenLabs v3) nach Vorlage gestaltet, **einer pro Serie**: `normal` (Stimme „trocken“, Standard: Alltag, lustig, absurd, Rätsel) oder `horror` (Stimme „dunkel“, tiefer/rauer: Monster, Skinwalker, Spuk). Teil 2+ behält den Erzähler von Teil 1 (`"narrator"` in der Geschichte). Gregory = 1/10, nicht mehr nutzen. Jede andere Figur eine **eigene Stimme** (`voices` in der
   Geschichte); Anruf = `fx: phone`, Radio = `radio`, Fernseher = `tv`, Stimme aus dem Nebenraum = `far`.
   Sprecher ohne Bild (Radio, Telefon) sind erlaubt.
3. **Vertonen:** `uv run python -P tools/roblox_video/narrate.py <nr>` — eine Anfrage je Zeile, Ende wird gemessen und
   bei Abschneiden neu angefragt (Kosten!), bezahlte Takes liegen in `take_cache/`.
4. **Bauen:** `ROBLOX_LOW=180 uv run python tools/roblox_video/build.py <nr>` (Test, 180p). 720p erst nach Noahs OK.
5. **Nach dem Posten:** automatisch — der volle Bau (`hd`) merkt sich Serie/Teil/Optionen, der 11-Uhr-Lauf trägt die
   Video-ID ein, bei ≥ 100 000 Aufrufen zählt `series_vote.check` die Stimmen. Den Kommentar „A oder B?“ postet/pinnt Noah.

**Als Ace-Werkzeug:** `studio_roblox_video(wish, series, part, story, hd)` macht die Schritte 1, 3, 4 in einem Rutsch
(Test in 180p). Voll: dasselbe mit `story = <Nr>` und `hd = true`, erst nach Noahs OK. Teil ≥ 2 nur mit Ergebnis der
Abstimmung — sonst nennt das Werkzeug den Grund (läuft noch / Gleichstand), dann fragt Ace Noah.

# Noahs Skript-Regeln (15.12.2026)
- **Zwei Emotionen pro Satz** als v3-Tags (`[shocked] [nervous] [sarcastic] [deadpan] [gasps] [whispers] [slowly]`), nicht
  „glücklich/traurig“. **Lachen nur, wo es logisch lustig ist** (an unlogischen Stellen wirkt es „weird“).
- Betonung über GROSSBUCHSTABEN, `...` und kurze Sätze; Spannung zum Satzende.
- Zeilen dürfen auf die davor antworten. Ein Wort **nur ab und zu** aufgreifen, wo es Sinn macht — **nie bei jedem Satz**
  das letzte Wort wiederholen, kein Wort dreimal.
- **Sauber gesprochen:** Pausen knapp (0,10 s zwischen Zeilen, in einer Zeile höchstens 0,14 s), nichts überlappt,
  Effekte leise und nie viele schwere Effekte auf einem Satz.
- Wer wirklich flüstert: Zeile beginnt mit `[whispers]` (Flüster-Klang, kein zugesetztes Rauschen).

# Bild + Schnitt + Stimme
- **Der Ort passt zur Geschichte:** Wächter/Kamera → `office` (Schreibtisch, Monitorwand), Hotel/Flur → `hotel`
  (nummerierte Türen, Aufzug am Ende), Zelle/Hof → `cell`/`prisonyard`. Nie ein Wohnzimmer für einen Wachmann. Was der
  Text sagt, muss im Bild stimmen (kein Fenster sagen und eins zeigen; „das Tor war offen“ → `gate` mit `open: -5`).
- **Pro Zeile 3–4 Schnitte** (halbtotal, nah, Einstellung auf ein Detail, von hinten, Untersicht), nie dieselbe Kamera zweimal.
- **Wer läuft, hat `to`** (Ziel); ohne `to` steht die Figur (Beine bewegen sich nur beim echten Gehen). Wer schläft, SITZT
  (`sleep` auf `chair`/`desk`), liegt nicht am Boden. Tippen: `type`. Dreht sich jemand um: `ry` 0 = schaut zur Kamera, 3,14159 = von ihr weg.
- **Überwachungsbild:** Prop `cctv` mit `feed: {pos, look, fov}` zeigt wirklich, was eine zweite Kamera sieht. Wer nur dort
  zu sehen ist (der „Kerl hinter ihm“), bekommt `feed: "only"`; er steht dann im Monitor, nicht im Raum.
- **Gezeigt = gesagt:** Zahlen, Nomen, Adjektive bekommen ihr eigenes, passendes Bild: „16 Kameras“ = 16 Kacheln, „ein bisschen offen“ = `door` mit `ang: 0.28` (Standard 1,75), Uhr/Stockwerk/Hotelname nur dort, wo es logisch hängt (Uhr über Monitor/Aufzug, „FLOOR 3“-Anzeige, Name auf dem Schild über dem Eingang = Set `hotelfront`).
- **Schneide nur, wenn es passt:** ~1 Schnitt je 1,5–2 s, 2–3 pro Zeile; Insert nur, wenn es etwas Lesbares zeigt; keine Extrem-Nahaufnahmen (immer mittlere Einstellung). Schnitt auf dem Wort: `"on": "<Wort>"` (0,05 s davor), beim zweiten gleichen Wort der Zeile den Wortindex (`"on": 5`).
- **Bildqualität:** Schlüssellicht an der Kamera, Rim-Light, Vignette, `sway`, Hüte (`hat`), Brustaufdruck (`chest`), `cctv.res`, Set `warehouse`; Geräusche `knock`/`creak`/`static`.
- **Stimme:** Der Erzähler wird in EINEM Zug erzeugt (eine Stimme, ein Bogen), Stabilität 0,5. Tags tragen die Stimmung:
  ruhig/flüsternd (`[whispers] [slowly] [dread]`) wird langsamer, hektisch (`[panicked] [urgent] [excited]`) schneller —
  „mal schnell, mal langsam“ wie ein echter Sprecher. Springt eine Zeile in der Tonhöhe, erzeugt `narrate.py` neu.

# Haken + Stimmungsbogen
- **Town-Video (`"format": "town"`, nur wenn „In this town“ gewünscht ist):** Die ersten Worte sind **Pflicht**
  „In this town, …“, dann das seltsame Gesetz der Stadt. Das Werkzeug lehnt sonst ab.
- **Anderes Spooky-Video (`"format": "spooky"`, Standard):** kein Stadt-Rahmen, kein „In this town“.
- **HOOK:** Die ERSTE Zeile ist ein Haken, höchstens 12 Wörter, ohne Einleitung: sie nennt das Seltsamste oder Gefährlichste
  der Geschichte oder stellt eine Frage, auf die man die Antwort braucht (Beispiel: „Nobody in this town has blinked since
  Monday.“). Keine Begrüßung, kein „Let me tell you“, nichts Erklärendes vorweg. Das Bild der ersten Sekunde zeigt dasselbe.
- **Stimmungsbogen:** Die Gefühle folgen der Handlung und kippen langsam, nie in einem Satz. Beispiel: Anfang warm
  (`[cheerful] [curious]`), Mitte unruhig (`[uneasy] [nervous]`), Schluss düster (`[slowly] [dread]`, zuletzt `[whispers]`).
  Der Haken selbst ist knapp und ernst (`[deadpan]`), auch wenn die Geschichte danach heiter beginnt. Je Zeile genau zwei
  Tags, die zur Szene passen; ruhige Stimme, Betonung nur an 1–2 Wörtern, nie erzwungenes Lachen.
- Bild und Ton gehen den gleichen Weg: Gesichter `happy/smile` → `worried/scared`, Musik `bounce` → `eerie`, Himmel `day` → `night`.

# Ende eines Mehrteilers
Vier Zeilen: „What should I do next?“ → „Should I … (A)…“ → „or … (B)?“ → „Vote in the comments.“ Im Bild Titel
„WHAT HAPPENS NEXT?“ + zwei Kästen; jeder leuchtet, solange seine Zeile gesprochen wird. Die vier Zeilen mit
vertonen mit einem Tag vorn (ohne Tag wechselt die Stimme), Stabilität 0,5 wie der Rest. Die Optionen so wählen, dass wirklich beide Seiten
Anhänger finden (echtes 50/50, nichts vorher verraten). Teil 2 folgt der Mehrheit (`series_vote.next_brief`); bei
Gleichstand oder unter 10 gültigen Stimmen fragt Ace Noah.

# Nie
Fremde Musik, Stimmen oder Figuren kopieren. Posten, Anmelden, Bezahlen bleiben Noahs Schritte.
