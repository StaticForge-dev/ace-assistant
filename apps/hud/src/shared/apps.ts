/** Standard apps the desktop can build from real data (apps/desktop/src/ace_desktop/hud/apps.py). */
export const APPS = [
  {
    id: "setup",
    label: "Einrichtung",
    hint: "Was verbunden ist und was fehlt",
  },
  {
    id: "projects",
    label: "Aufträge",
    hint: "Große Aufträge: Plan, Stand jedes Schritts, Ordner mit den Ergebnissen",
  },
  {
    id: "calendar",
    label: "Kalender",
    hint: "Termine, Erinnerungen und Timer dieser Woche",
  },
  {
    id: "news",
    label: "Nachrichten",
    hint: "Die wichtigsten Meldungen mit Quelle",
  },
  {
    id: "mail",
    label: "Mail",
    hint: "Business-Postfach: was Ace beantwortet hat und was auf dich wartet",
  },
  {
    id: "revenue",
    label: "Umsatz",
    hint: "Einnahmen der letzten 7 Tage (Shop + eingetragen)",
  },
  {
    id: "crm",
    label: "Leads",
    hint: "Website-Kunden: Phase, Wert, nächster Schritt",
  },
  {
    id: "videos",
    label: "Videos",
    hint: "Aufrufe, Wiedergabezeit, Abonnenten",
  },
  {
    id: "content",
    label: "Content",
    hint: "Fertige Clips und geplante Posts",
  },
  {
    id: "shop",
    label: "Shop",
    hint: "Bestellungen in der Pipeline und die letzten Shop-Änderungen",
  },
  {
    id: "trading",
    label: "Trading",
    hint: "Paper-Konto, Trades und Fortschritt zu Stufe 3",
  },
  {
    id: "connectors",
    label: "Konnektoren",
    hint: "Was verbunden und geprüft ist — und was Credits kostet",
  },
  {
    id: "memory",
    label: "Gedächtnis",
    hint: "Was Ace sich über dich gemerkt hat — mit Herkunft, löschbar",
  },
  {
    id: "agents",
    label: "Agenten",
    hint: "Wer was tut, was gerade läuft — pausieren und fortsetzen",
  },
  {
    id: "activity",
    label: "Aktivität",
    hint: "Was Ace gerade getan hat — live, in Worten",
  },
  {
    id: "dev",
    label: "Dev",
    hint: "Ace baut sich selbst um: Tests, Codex-Prüfung, Übernehmen nur mit deiner Freigabe",
  },
  { id: "jobs", label: "Jobs", hint: "Warteschlange und laufende Aufträge" },
  { id: "audit", label: "Audit", hint: "Was Ace getan hat — und warum" },
  {
    id: "review",
    label: "Rückblick",
    hint: "Diese Woche in Zahlen, verglichen mit der Vorwoche",
  },
  {
    id: "system",
    label: "System",
    hint: "Not-Aus, Audit-Kette, Budget, Sicherung, Version",
  },
] as const;

export type AppId = (typeof APPS)[number]["id"];

/**
 * Noah 2026-10-12: one column of all apps ran over the status bar and the voice bar → two docks.
 * Left = Noah's day and business, right = Ace himself (how he works, what he did, his setup).
 */
export const RIGHT_DOCK: ReadonlySet<AppId> = new Set<AppId>([
  "setup",
  "connectors",
  "memory",
  "agents",
  "activity",
  "dev",
  "jobs",
  "audit",
  "review",
  "system",
]);

export type DockSide = "left" | "right";

export function dockSide(app: AppId): DockSide {
  return RIGHT_DOCK.has(app) ? "right" : "left";
}

export function isAppId(value: unknown): value is AppId {
  return APPS.some((a) => a.id === value);
}
