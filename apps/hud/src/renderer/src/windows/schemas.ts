/**
 * Per-type `data` schemas of the protocol `Window` (PLAN §6). All strict (unknown keys rejected) and bounded.
 *
 * stats     { figures: Figure[1..12] }
 *           Figure { label 1..60, value: number | text ≤40 | null, unit? ≤16, trend?: "up"|"down"|"flat",
 *                    state?: Tone, reason? ≤160 }  — value null REQUIRES reason (no fake numbers).
 * list      { items: Item[0..200], empty_text? ≤200 }
 *           Item { id? Id, title 1..200, detail? ≤500, chip?: { label 1..40, tone?: Tone } }
 * table     { columns: Column[1..16] (unique keys), rows: Cell[][0..500] (each row = one cell per column),
 *             empty_text? ≤200 }
 *           Column { key Id-like 1..64, label 1..80, numeric?: boolean, unit? ≤16 }
 *           Cell = number | text ≤200 | null;  numeric columns accept only number | null.
 * chart     { kind: "line"|"bar"|"area", categories: (text ≤40 | number)[1..2000], x_label? ≤60, y_label? ≤60,
 *             unit? ≤16, series: Series[1..8] }
 *           Series { name 1..60, values: (number | null)[] (same length as categories), highlight?: boolean }
 * log       { lines: Line[0..1000] }
 *           Line { ts: ISO-8601 UTC timestamp (protocol Timestamp), level: "info"|"warn"|"error", text 1..1000 }
 * markdown  { text: 0..20000 }  — rendered by the safe renderer in markdown.ts (no raw HTML, links not navigable).
 * calendar  { days: Day[0..31], now?: "HH:MM", empty_text? ≤200 }
 *           Day { date: "YYYY-MM-DD", label 1..40, today?: boolean, entries: Entry[0..100] }
 *           Entry { id? Id, kind: "event"|"reminder"|"timer", title 1..200, at? "HH:MM", until? "HH:MM",
 *                   detail? ≤500, state?: Tone, past?: boolean (schon vorbei) }
 *           Wall-clock strings only: the desktop converts UTC to Noah's time zone, the renderer never guesses.
 * browser  { note? ≤200 }  — the address is the protocol `source` {url, text_fragment?}, which validate.ts
 *           requires for this type; the page itself is held by the main process (main/browser.ts).
 * form      { fields: Field[1..20] (unique keys), submit: Id (the action that sends the values — must be one of
 *             the window's actions), note? ≤300 }
 *           Field { key /^[a-z][a-z0-9_]{0,31}$/, label 1..80, kind: "text"|"textarea"|"number"|"checkbox"|"select",
 *                   value? (string ≤ max_length | number | boolean, matching the kind), max_length? 1..4000
 *                   (text/textarea only), required?: boolean, options?: {value 1..80, label 1..80}[1..30] (select
 *                   only, required there), hint? ≤200 }
 *           There is NO password kind: Ace never asks for one. The desktop accepts only values that fit the
 *           fields it sent (desktop hud/forms.py), the renderer checks them first for a readable message.
 * canvas    { width 1..4000, height 1..4000, background?: Paint, shapes: Shape[0..2000], empty_text? ≤200 }
 *           Shape = { kind: "rect", x, y, w ≥0, h ≥0, r? ≥0 } | { kind: "circle", x, y, r ≥0 }
 *                 | { kind: "line", x1, y1, x2, y2 } | { kind: "polyline", points: number[4..4000] (pairs) }
 *                 | { kind: "path", d: /^[MmLlHhVvCcSsQqTtZz0-9eE.,+\-\s]{1,8000}$/ }
 *                 | { kind: "text", x, y, text 1..200, size? 6..96, anchor?: "start"|"middle"|"end" }
 *           each with stroke?/fill?: Paint, width? 0..40, opacity? 0..1, title? ≤200 (hover text).
 *           Paint = Tone name ("neutral"|"live"|"ok"|"warn"|"error") | "#RRGGBB" | "none". Coordinates are finite
 *           numbers in the canvas's own units (viewBox); nothing else (no links, no images, no scripts).
 * media     { items: Item[0..50], empty_text? ≤200 }
 *           Item { id Id, kind: "image"|"video"|"audio", title 1..200, caption? ≤500,
 *                  src: "ace-media://f/<32 hex>" }
 *           The desktop names FILES; the main process swaps each for such a link before this page sees the
 *           window (main/media.ts) and serves only those files. A page never holds a path or a web address.
 *
 * Tone = "neutral" | "live" | "ok" | "warn" | "error"
 */
import { Id, Timestamp, type WindowType } from "@ace/protocol";
import {
  arr,
  bool,
  codePointLength,
  either,
  type Guard,
  type Infer,
  nul,
  num,
  obj,
  oneOf,
  opaque,
  optional,
  refine,
  reject,
  str,
} from "./guard";

export const LIMITS = {
  statsFigures: 12,
  listItems: 200,
  tableColumns: 16,
  tableRows: 500,
  tableCellChars: 200,
  chartSeries: 8,
  chartPoints: 2000,
  logLines: 1000,
  logLineChars: 1000,
  markdownChars: 20_000,
  calendarDays: 31,
  calendarEntries: 100,
  opaqueChars: 64_000,
} as const;

export const TONES = ["neutral", "live", "ok", "warn", "error"] as const;
export type Tone = (typeof TONES)[number];

/** Adapter: use a protocol zod string schema inside a guard. */
function zodString(
  schema: { safeParse(v: unknown): { success: boolean } },
  max: number,
  label: string,
): Guard<string> {
  const base = str({ min: 1, max });
  return {
    optional: false,
    check: (v, path, issues) => {
      const r = base.check(v, path, issues);
      if (typeof r !== "string") return r;
      if (!schema.safeParse(r).success) {
        return reject(issues, path, `ungültiges Format (erwartet ${label})`);
      }
      return r;
    },
  };
}

const tone = oneOf(TONES);

const figure = refine(
  obj({
    label: str({ min: 1, max: 60 }),
    value: either(
      either(num(), str({ max: 40 }), "Zahl oder Text"),
      nul(),
      "Zahl, Text oder null",
    ),
    unit: optional(str({ max: 16 })),
    trend: optional(oneOf(["up", "down", "flat"] as const)),
    state: optional(tone),
    reason: optional(str({ min: 1, max: 160 })),
  }),
  (f) =>
    f.value === null && !f.reason
      ? { path: ["reason"], message: "fehlt (Pflicht, wenn kein Wert da ist)" }
      : null,
);

export const statsData = obj({
  figures: arr(figure, { min: 1, max: LIMITS.statsFigures }),
});

export const listData = obj({
  items: arr(
    obj({
      id: optional(zodString(Id, 128, "Id")),
      title: str({ min: 1, max: 200 }),
      detail: optional(str({ max: 500 })),
      action: optional(zodString(Id, 128, "Id")),
      chip: optional(
        obj({ label: str({ min: 1, max: 40 }), tone: optional(tone) }),
      ),
    }),
    { max: LIMITS.listItems },
  ),
  empty_text: optional(str({ max: 200 })),
});

const cell = either(
  either(num(), str({ max: LIMITS.tableCellChars }), "Zahl oder Text"),
  nul(),
  "Zahl, Text oder null",
);

export const tableData = refine(
  obj({
    columns: arr(
      obj({
        key: str({ min: 1, max: 64, pattern: /^[A-Za-z0-9_.:-]+$/ }),
        label: str({ min: 1, max: 80 }),
        numeric: optional(bool()),
        unit: optional(str({ max: 16 })),
      }),
      { min: 1, max: LIMITS.tableColumns },
    ),
    rows: arr(arr(cell, { max: LIMITS.tableColumns }), {
      max: LIMITS.tableRows,
    }),
    empty_text: optional(str({ max: 200 })),
  }),
  (t) => {
    const seen = new Set<string>();
    for (let i = 0; i < t.columns.length; i++) {
      const key = t.columns[i]!.key;
      if (seen.has(key))
        return {
          path: ["columns", i, "key"],
          message: `doppelter Spaltenschlüssel „${key}“`,
        };
      seen.add(key);
    }
    for (let r = 0; r < t.rows.length; r++) {
      const row = t.rows[r]!;
      if (row.length !== t.columns.length) {
        return {
          path: ["rows", r],
          message: `${row.length} Zellen, erwartet ${t.columns.length} (eine je Spalte)`,
        };
      }
      for (let c = 0; c < row.length; c++) {
        const v = row[c];
        if (t.columns[c]!.numeric && typeof v === "string") {
          return {
            path: ["rows", r, c],
            message: "Zahlenspalte erwartet Zahl oder null",
          };
        }
      }
    }
    return null;
  },
);

export const chartData = refine(
  obj({
    kind: oneOf(["line", "bar", "area"] as const),
    categories: arr(either(str({ max: 40 }), num(), "Text oder Zahl"), {
      min: 1,
      max: LIMITS.chartPoints,
    }),
    x_label: optional(str({ max: 60 })),
    y_label: optional(str({ max: 60 })),
    unit: optional(str({ max: 16 })),
    series: arr(
      obj({
        name: str({ min: 1, max: 60 }),
        values: arr(either(num(), nul(), "Zahl oder null"), {
          max: LIMITS.chartPoints,
        }),
        highlight: optional(bool()),
      }),
      { min: 1, max: LIMITS.chartSeries },
    ),
  }),
  (c) => {
    for (let i = 0; i < c.series.length; i++) {
      const n = c.series[i]!.values.length;
      if (n !== c.categories.length) {
        return {
          path: ["series", i, "values"],
          message: `${n} Werte, erwartet ${c.categories.length} (einer je Kategorie)`,
        };
      }
    }
    return null;
  },
);

export const LOG_LEVELS = ["info", "warn", "error"] as const;
export const logLine = obj({
  ts: zodString(Timestamp, 32, "ISO-8601-Zeitstempel in UTC"),
  level: oneOf(LOG_LEVELS),
  text: str({ min: 1, max: LIMITS.logLineChars }),
});
export const logData = obj({ lines: arr(logLine, { max: LIMITS.logLines }) });

export const markdownData = obj({ text: str({ max: LIMITS.markdownChars }) });

export const CALENDAR_KINDS = ["event", "reminder", "timer"] as const;
export type CalendarKind = (typeof CALENDAR_KINDS)[number];

const DATE = /^\d{4}-\d{2}-\d{2}$/;
const CLOCK = /^([01]\d|2[0-3]):[0-5]\d$/;

/** True for a date that really exists — "2026-02-31" matches the pattern but is not a day. */
function isRealDate(value: string): boolean {
  const [y, m, d] = value.split("-").map(Number) as [number, number, number];
  const date = new Date(Date.UTC(y, m - 1, d));
  return (
    date.getUTCFullYear() === y &&
    date.getUTCMonth() === m - 1 &&
    date.getUTCDate() === d
  );
}

const calendarEntry = refine(
  obj({
    id: optional(zodString(Id, 128, "Id")),
    kind: oneOf(CALENDAR_KINDS),
    title: str({ min: 1, max: 200 }),
    at: optional(str({ min: 5, max: 5, pattern: CLOCK })),
    until: optional(str({ min: 5, max: 5, pattern: CLOCK })),
    detail: optional(str({ max: 500 })),
    state: optional(tone),
    past: optional(bool()),
  }),
  (e) =>
    e.until !== undefined && e.at === undefined
      ? { path: ["at"], message: "fehlt (Pflicht, wenn „until“ gesetzt ist)" }
      : null,
);

const calendarDay = refine(
  obj({
    date: str({ min: 10, max: 10, pattern: DATE }),
    label: str({ min: 1, max: 40 }),
    today: optional(bool()),
    entries: arr(calendarEntry, { max: LIMITS.calendarEntries }),
  }),
  (d) =>
    isRealDate(d.date)
      ? null
      : { path: ["date"], message: "kein gültiges Datum" },
);

export const calendarData = refine(
  obj({
    days: arr(calendarDay, { max: LIMITS.calendarDays }),
    now: optional(str({ min: 5, max: 5, pattern: CLOCK })),
    empty_text: optional(str({ max: 200 })),
  }),
  (c) => {
    const seen = new Set<string>();
    for (let i = 0; i < c.days.length; i++) {
      const date = c.days[i]!.date;
      if (seen.has(date))
        return {
          path: ["days", i, "date"],
          message: `doppelter Tag „${date}“`,
        };
      seen.add(date);
    }
    return null;
  },
);

export const FORM_KINDS = [
  "text",
  "textarea",
  "number",
  "checkbox",
  "select",
] as const;
export type FormKind = (typeof FORM_KINDS)[number];
export const FORM_LIMITS = { fields: 20, text: 4000, options: 30 } as const;
export const DEFAULT_MAX_LENGTH = { text: 200, textarea: 2000 } as const;

const formField = refine(
  obj({
    key: str({ min: 1, max: 32, pattern: /^[a-z][a-z0-9_]{0,31}$/ }),
    label: str({ min: 1, max: 80 }),
    kind: oneOf(FORM_KINDS),
    value: optional(
      either(
        either(str({ max: FORM_LIMITS.text }), num(), "Text oder Zahl"),
        bool(),
        "Text, Zahl oder Ja/Nein",
      ),
    ),
    max_length: optional(num({ min: 1, max: FORM_LIMITS.text, int: true })),
    required: optional(bool()),
    options: optional(
      arr(
        obj({
          value: str({ min: 1, max: 80 }),
          label: str({ min: 1, max: 80 }),
        }),
        { min: 1, max: FORM_LIMITS.options },
      ),
    ),
    hint: optional(str({ max: 200 })),
  }),
  (f) => {
    const v = f.value;
    const isText = f.kind === "text" || f.kind === "textarea";
    if (f.max_length !== undefined && !isText)
      return { path: ["max_length"], message: "nur für Text-Felder" };
    if (f.kind === "select" && !f.options)
      return { path: ["options"], message: "fehlt (Pflicht bei Auswahl)" };
    if (f.kind !== "select" && f.options)
      return { path: ["options"], message: "nur bei Auswahl" };
    if (v === undefined) return null;
    if (isText || f.kind === "select") {
      if (typeof v !== "string")
        return { path: ["value"], message: "erwartet Text" };
      if (
        isText &&
        codePointLength(v) >
          (f.max_length ?? DEFAULT_MAX_LENGTH[f.kind as "text" | "textarea"])
      )
        return { path: ["value"], message: "länger als erlaubt" };
      if (f.kind === "select" && !f.options!.some((o) => o.value === v))
        return { path: ["value"], message: "keine der Auswahlmöglichkeiten" };
    }
    if (f.kind === "number" && typeof v !== "number")
      return { path: ["value"], message: "erwartet Zahl" };
    if (f.kind === "checkbox" && typeof v !== "boolean")
      return { path: ["value"], message: "erwartet Ja/Nein" };
    return null;
  },
);

export const formData = refine(
  obj({
    fields: arr(formField, { min: 1, max: FORM_LIMITS.fields }),
    submit: zodString(Id, 128, "Id"),
    note: optional(str({ max: 300 })),
  }),
  (f) => {
    const seen = new Set<string>();
    for (let i = 0; i < f.fields.length; i++) {
      const key = f.fields[i]!.key;
      if (seen.has(key))
        return {
          path: ["fields", i, "key"],
          message: `doppeltes Feld „${key}“`,
        };
      seen.add(key);
    }
    return null;
  },
);

export const CANVAS_LIMITS = {
  size: 4000,
  shapes: 2000,
  points: 4000,
  path: 8000,
  totalPoints: 20_000,
  totalPath: 100_000,
} as const;

/** Arguments per SVG path command (Z none). */
const PATH_ARGS: Record<string, number> = {
  m: 2,
  l: 2,
  h: 1,
  v: 1,
  c: 6,
  s: 4,
  q: 4,
  t: 2,
  z: 0,
};
const PATH_TOKEN =
  /([MmLlHhVvCcSsQqTtZz])|([+-]?(?:\d*\.\d+|\d+|\.\d+)(?:[eE][+-]?\d+)?)|([\s,]+)|(.)/g;

/** A real path: starts with M, each command has whole sets of numbers, every number finite and bounded. */
export function pathProblem(d: string): string | null {
  let command = "";
  let count = 0;
  let first = true;
  let afterNumber = false; // a comma only ever stands between two numbers (SVG grammar)
  let comma = false;
  for (const m of d.matchAll(PATH_TOKEN)) {
    if (m[4] !== undefined) return "ungültiges Zeichen";
    if (m[3] !== undefined) {
      const commas = (m[3].match(/,/g) ?? []).length;
      if (commas > 1 || (commas === 1 && !afterNumber))
        return "Komma an falscher Stelle";
      if (/[^ \t\n\r\f,]/.test(m[3])) return "ungültiges Leerzeichen";
      comma = commas === 1;
      continue;
    }
    if (m[1] !== undefined) {
      if (comma) return "Komma an falscher Stelle";
      afterNumber = false;
      if (
        command &&
        PATH_ARGS[command]! > 0 &&
        (count === 0 || count % PATH_ARGS[command]! !== 0)
      )
        return `Befehl ${command.toUpperCase()} unvollständig`;
      command = m[1].toLowerCase();
      if (first && command !== "m") return "muss mit M beginnen";
      first = false;
      count = 0;
      continue;
    }
    if (!command || command === "z") return "Zahl ohne Befehl";
    const n = Number(m[2]);
    if (!Number.isFinite(n) || Math.abs(n) > 1e6)
      return "Zahl außerhalb des Bereichs";
    count++;
    afterNumber = true;
    comma = false;
  }
  if (comma) return "Komma an falscher Stelle";
  if (first) return "leer";
  if (
    PATH_ARGS[command]! > 0 &&
    (count === 0 || count % PATH_ARGS[command]! !== 0)
  )
    return `Befehl ${command.toUpperCase()} unvollständig`;
  return null;
}
const PAINT = /^(?:#[0-9a-fA-F]{6}|none|neutral|live|ok|warn|error)$/;
const PATH_D = /^[MmLlHhVvCcSsQqTtZz0-9eE.,+\-\s]{1,8000}$/;
const coord = num({ min: -1e6, max: 1e6 });
const length = num({ min: 0, max: 1e6 });
const paint = str({ min: 2, max: 7, pattern: PAINT });
const style = {
  stroke: optional(paint),
  fill: optional(paint),
  width: optional(num({ min: 0, max: 40 })),
  opacity: optional(num({ min: 0, max: 1 })),
  title: optional(str({ max: 200 })),
};
const OPTIONAL_OF: Record<string, readonly string[]> = {
  rect: ["r"],
  circle: [],
  line: [],
  polyline: [],
  path: [],
  text: ["size", "anchor"],
};
const canvasShape = refine(
  obj({
    kind: oneOf([
      "rect",
      "circle",
      "line",
      "polyline",
      "path",
      "text",
    ] as const),
    x: optional(coord),
    y: optional(coord),
    w: optional(length),
    h: optional(length),
    r: optional(length),
    x1: optional(coord),
    y1: optional(coord),
    x2: optional(coord),
    y2: optional(coord),
    points: optional(arr(coord, { min: 4, max: CANVAS_LIMITS.points })),
    d: optional(str({ min: 1, max: CANVAS_LIMITS.path, pattern: PATH_D })),
    text: optional(str({ min: 1, max: 200 })),
    size: optional(num({ min: 6, max: 96 })),
    anchor: optional(oneOf(["start", "middle", "end"] as const)),
    ...style,
  }),
  (s) => {
    const need: Record<typeof s.kind, readonly string[]> = {
      rect: ["x", "y", "w", "h"],
      circle: ["x", "y", "r"],
      line: ["x1", "y1", "x2", "y2"],
      polyline: ["points"],
      path: ["d"],
      text: ["x", "y", "text"],
    };
    for (const key of need[s.kind]) {
      if ((s as Record<string, unknown>)[key] === undefined)
        return { path: [key], message: `fehlt (Pflicht bei „${s.kind}“)` };
    }
    // only the fields of this kind (+ style): no stray points/paths riding along (Codex)
    const own = new Set([
      ...need[s.kind],
      ...(OPTIONAL_OF[s.kind] ?? []),
      ...Object.keys(style),
    ]);
    for (const [key, value] of Object.entries(s))
      if (value !== undefined && key !== "kind" && !own.has(key))
        return { path: [key], message: `gehört nicht zu „${s.kind}“` };
    if (s.kind === "path") {
      const problem = pathProblem(s.d!);
      if (problem) return { path: ["d"], message: problem };
    }
    if (s.kind === "polyline" && s.points!.length % 2 !== 0)
      return { path: ["points"], message: "braucht Zahlenpaare (x, y)" };
    return null;
  },
);

export const canvasData = refine(
  obj({
    width: num({ min: 1, max: CANVAS_LIMITS.size }),
    height: num({ min: 1, max: CANVAS_LIMITS.size }),
    background: optional(paint),
    shapes: arr(canvasShape, { max: CANVAS_LIMITS.shapes }),
    empty_text: optional(str({ max: 200 })),
  }),
  (c) => {
    let points = 0;
    let path = 0;
    for (const s of c.shapes) {
      points += s.points?.length ?? 0;
      path += s.d?.length ?? 0;
    }
    if (points > CANVAS_LIMITS.totalPoints)
      return {
        path: ["shapes"],
        message: `zu viele Punkte (höchstens ${CANVAS_LIMITS.totalPoints})`,
      };
    if (path > CANVAS_LIMITS.totalPath)
      return {
        path: ["shapes"],
        message: `Pfade zu lang (höchstens ${CANVAS_LIMITS.totalPath} Zeichen)`,
      };
    return null;
  },
);

export const MEDIA_KINDS = ["image", "video", "audio"] as const;
export const mediaData = obj({
  items: arr(
    obj({
      id: zodString(Id, 128, "Id"),
      kind: oneOf(MEDIA_KINDS),
      title: str({ min: 1, max: 200 }),
      caption: optional(str({ max: 500 })),
      src: str({
        min: 46,
        max: 46,
        pattern: /^ace-media:\/\/f\/[0-9a-f]{32}$/,
      }),
    }),
    { max: 50 },
  ),
  empty_text: optional(str({ max: 200 })),
});

/** browser: the address lives in the protocol `source` (validate.ts insists on it); data only adds a note. */
export const browserData = obj({ note: optional(str({ max: 200 })) });

export const placeholderData = opaque(LIMITS.opaqueChars);

export type StatsData = Infer<typeof statsData>;
export type Figure = StatsData["figures"][number];
export type ListData = Infer<typeof listData>;
export type TableData = Infer<typeof tableData>;
export type ChartData = Infer<typeof chartData>;
export type LogData = Infer<typeof logData>;
export type LogLine = Infer<typeof logLine>;
export type MarkdownData = Infer<typeof markdownData>;
export type CalendarData = Infer<typeof calendarData>;
export type CalendarDay = CalendarData["days"][number];
export type CalendarEntry = CalendarDay["entries"][number];
export type BrowserData = Infer<typeof browserData>;
export type FormData = Infer<typeof formData>;
export type CanvasData = Infer<typeof canvasData>;
export type MediaData = Infer<typeof mediaData>;
export type CanvasShape = CanvasData["shapes"][number];
export type FormField = FormData["fields"][number];

export type WindowData =
  | { type: "stats"; data: StatsData }
  | { type: "list"; data: ListData }
  | { type: "table"; data: TableData }
  | { type: "chart"; data: ChartData }
  | { type: "log"; data: LogData }
  | { type: "markdown"; data: MarkdownData }
  | { type: "calendar"; data: CalendarData }
  | { type: "browser"; data: BrowserData }
  | { type: "form"; data: FormData }
  | { type: "canvas"; data: CanvasData }
  | { type: "media"; data: MediaData };

export const DATA_SCHEMAS: { [K in WindowType]: Guard<unknown> } = {
  stats: statsData,
  list: listData,
  table: tableData,
  chart: chartData,
  log: logData,
  markdown: markdownData,
  calendar: calendarData,
  browser: browserData,
  media: mediaData,
  canvas: canvasData,
  form: formData,
};

/** Types that are validated but rendered as an honest "kommt später" state. */
export const PENDING_TYPES: ReadonlySet<WindowType> = new Set([
  "media",
  "canvas",
  "form",
]);
