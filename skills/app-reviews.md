---
name: app-reviews
title: App-Bewertungen auswerten und Fixes planen
domain: dev
agents: [auftrag]
triggers: [app reviews, app review, app bewertungen, bewertungen der app, schlechte reviews, schlechte bewertungen, rezensionen der app, play store, app store bewertungen]
---
# Ziel
Aus öffentlichen App-Bewertungen eine sortierte Liste echter Probleme und einen umsetzbaren Fix-Plan.

# Vorgehen
1. **Bewertungen sammeln:** öffentliche Store-Seiten und Bewertungs-Übersichten (über die Websuche).
   Fokus auf 1–3 Sterne, neueste zuerst; Datum und App-Version notieren, wo sichtbar.
2. **Gruppieren:** gleiche Ursache = ein Problem (Absturz beim Start, Login, Abo/Bezahlung, Werbung,
   Performance, fehlende Funktion, Bedienung). Je Problem: Anzahl der Nennungen in der Stichprobe,
   2–3 kurze Beispiel-Zitate (paraphrasiert, keine Nutzernamen), betroffene Version/Gerät, wenn genannt.
3. **Priorisieren:** Häufigkeit × Schwere (Datenverlust/Bezahlung/Absturz vor Wünschen). Ehrlich sagen,
   wie groß die Stichprobe war — keine Hochrechnung auf „alle Nutzer“.
4. **Fix-Plan:** je Top-Problem vermutete Ursache (als Vermutung gekennzeichnet), wie man es nachstellt,
   Lösungsidee, wie man prüft, dass es behoben ist, und ein Antwort-Entwurf für die Bewertung.
5. **Wenn es Noahs eigene App/Ace ist:** die Fixes als Dev-Aufträge formulieren („Dev-Auftrag: …“), die
   Noah einzeln startet.

# Ergebnis-Dateien
- `probleme.csv` (als Text): Problem; Nennungen; Schwere; Beispiel; Version/Gerät
- `fix-plan.md` · `antwort-entwuerfe.md`

# Nie
Bewertungen fälschen oder kaufen · Namen von Bewertenden sammeln · Ursachen als sicher ausgeben, die nur
vermutet sind.
