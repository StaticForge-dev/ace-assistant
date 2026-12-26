/** Valid sample windows, one per type. */
export function baseWindow(
  type: string,
  data: Record<string, unknown>,
  extra: Record<string, unknown> = {},
) {
  return {
    id: `w.${type}`,
    type,
    title: `Test ${type}`,
    workspace: "trading",
    monitor: "os",
    data,
    actions: [],
    ...extra,
  };
}

export const VALID_DATA: Record<string, Record<string, unknown>> = {
  stats: {
    figures: [
      {
        label: "Umsatz heute",
        value: 1234.5,
        unit: "€",
        trend: "up",
        state: "live",
      },
      { label: "Offene Jobs", value: null, reason: "Core nicht verbunden" },
      { label: "Status", value: "Bereit" },
    ],
  },
  list: {
    items: [
      {
        id: "a1",
        title: "Freigabe offen",
        detail: "Mail an Kunde",
        chip: { label: "Wartet", tone: "warn" },
      },
      { title: "Ohne Chip" },
    ],
  },
  table: {
    columns: [
      { key: "name", label: "Name" },
      { key: "price", label: "Preis", numeric: true, unit: "€" },
    ],
    rows: [
      ["BTC", 64000],
      ["ETH", null],
    ],
  },
  chart: {
    kind: "line",
    categories: ["Mo", "Di", "Mi"],
    series: [
      { name: "Kurs", values: [1, 2, null] },
      { name: "Signal", values: [2, 1, 3], highlight: true },
    ],
  },
  log: {
    lines: [
      { ts: "2026-09-17T10:00:00Z", level: "info", text: "Gestartet" },
      {
        ts: "2026-09-17T10:00:01.123Z",
        level: "error",
        text: "Fehlgeschlagen",
      },
    ],
  },
  markdown: { text: "# Titel\n\nText mit **fett**." },
  calendar: {
    days: [
      {
        date: "2026-09-22",
        label: "Heute — Dienstag, 22.9.",
        today: true,
        entries: [
          {
            id: "cal-1",
            kind: "reminder",
            title: "Trading Review",
            at: "10:00",
          },
          {
            kind: "event",
            title: "Call mit Kunde",
            at: "14:00",
            until: "15:00",
            detail: "Website-Angebot",
            state: "live",
          },
        ],
      },
      {
        date: "2026-09-23",
        label: "Morgen — Mittwoch, 23.9.",
        entries: [],
      },
    ],
    now: "09:41",
  },
  browser: { note: "tagesschau · 22.09. 09:12 UTC" },
  media: {
    items: [
      {
        id: "cover-1",
        kind: "image",
        title: "Cover 1",
        caption: "Hook: Trading-Fehler",
        src: "ace-media://f/0123456789abcdef0123456789abcdef",
      },
      {
        id: "clip-1",
        kind: "video",
        title: "Clip 1",
        src: "ace-media://f/fedcba9876543210fedcba9876543210",
      },
    ],
  },
  canvas: {
    width: 400,
    height: 200,
    background: "none",
    shapes: [
      {
        kind: "rect",
        x: 10,
        y: 10,
        w: 100,
        h: 50,
        r: 6,
        stroke: "ok",
        title: "Kasten",
      },
      { kind: "circle", x: 200, y: 100, r: 30, fill: "#22d3ee", opacity: 0.6 },
      {
        kind: "line",
        x1: 0,
        y1: 0,
        x2: 400,
        y2: 200,
        stroke: "warn",
        width: 1,
      },
      { kind: "polyline", points: [0, 150, 100, 120, 200, 160, 300, 90] },
      { kind: "path", d: "M 10 190 L 60 140 Q 90 120 120 170 Z", fill: "live" },
      {
        kind: "text",
        x: 200,
        y: 30,
        text: "Einstieg",
        anchor: "middle",
        size: 16,
      },
    ],
  },
  form: {
    fields: [
      {
        key: "text",
        label: "Was Ace sich merkt",
        kind: "textarea",
        value: "ich gehe montags ins Gym",
        max_length: 500,
        required: true,
      },
      { key: "menge", label: "Menge", kind: "number", value: 3 },
      { key: "aktiv", label: "Aktiv", kind: "checkbox", value: true },
      {
        key: "art",
        label: "Art",
        kind: "select",
        value: "fakt",
        options: [
          { value: "fakt", label: "Fakt" },
          { value: "vorliebe", label: "Vorliebe" },
        ],
      },
    ],
    submit: "memory_save:noah-abc",
    note: "Herkunft: von dir",
  },
};

/** Envelope fields a type needs beyond data — a browser window without its source is invalid. */
export const VALID_EXTRA: Record<string, Record<string, unknown>> = {
  form: { actions: [{ id: "memory_save:noah-abc", label_de: "Speichern" }] },
  browser: {
    source: {
      url: "https://www.tagesschau.de/inland/beispiel-100.html",
      text_fragment: "Bundestag beschließt",
    },
  },
};
