/**
 * Validation of incoming windows: protocol envelope via zod `Window` (@ace/protocol), then the per-type `data`
 * schema (schemas.ts). Invalid input yields a German error text AND a ready-made error window naming the problem.
 */
import {
  Window as WindowSchema,
  Workspace as WorkspaceSchema,
  type Workspace,
} from "@ace/protocol";
import { parse, type Issue, type Path } from "./guard";
import { DATA_SCHEMAS, type WindowData } from "./schemas";
import type { AceWindow } from "./contract";

/** A validated window whose `data` matches its `type`. */
export type ValidWindow = Omit<AceWindow, "type" | "data"> & WindowData;

export type ValidationResult =
  | { ok: true; window: ValidWindow }
  | { ok: false; text: string; issues: Issue[]; errorWindow: ValidWindow };

const MAX_SHOWN_ISSUES = 8;

export function formatPath(path: Path): string {
  let out = "";
  for (const p of path) {
    if (typeof p === "number") out += `[${p}]`;
    else out += out === "" ? p : `.${p}`;
  }
  return out === "" ? "Fenster" : out;
}

interface ZodIssueLike {
  code: string;
  path: ReadonlyArray<PropertyKey>;
  message: string;
  expected?: unknown;
  maximum?: unknown;
  minimum?: unknown;
  keys?: readonly string[];
  values?: readonly unknown[];
  origin?: string;
}

/** Translates zod issues into short German messages (zod's own messages are English). */
export function germanZodMessage(issue: ZodIssueLike): string {
  switch (issue.code) {
    case "invalid_type":
      return issue.message.includes("received undefined")
        ? "fehlt"
        : `falscher Typ (erwartet ${String(issue.expected)})`;
    case "too_big":
      return issue.origin === "array"
        ? `zu viele Einträge (höchstens ${String(issue.maximum)})`
        : `zu groß (höchstens ${String(issue.maximum)})`;
    case "too_small":
      return `zu klein (mindestens ${String(issue.minimum)})`;
    case "unrecognized_keys":
      return `unbekannte Felder: ${(issue.keys ?? []).slice(0, 5).join(", ")}`;
    case "invalid_value":
      return `ungültiger Wert (erlaubt: ${(issue.values ?? []).map(String).join(", ")})`;
    case "invalid_format":
      return "ungültiges Format";
    case "custom":
      return issue.message === "length" ? "Länge ungültig" : "ungültig";
    default:
      return "ungültig";
  }
}

function toPath(path: ReadonlyArray<PropertyKey>): Path {
  return path.map((p) => (typeof p === "number" ? p : String(p)));
}

function shortText(value: unknown, max: number): string | null {
  if (typeof value !== "string" || value.length === 0) return null;
  const chars = Array.from(value);
  return chars.length > max ? `${chars.slice(0, max - 1).join("")}…` : value;
}

let errorCounter = 0;

/** Error windows reuse the offending id when it is usable, so a repeated bad payload replaces instead of piling up. */
function errorWindowId(input: unknown): string {
  const raw =
    typeof input === "object" && input !== null
      ? (input as Record<string, unknown>).id
      : undefined;
  if (
    typeof raw === "string" &&
    /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(raw)
  ) {
    return `fehler:${raw}`.slice(0, 128);
  }
  errorCounter += 1;
  return `fehler:${errorCounter}`;
}

export function buildError(
  input: unknown,
  issues: Issue[],
  fallbackWorkspace: Workspace,
): { text: string; errorWindow: ValidWindow } {
  const rec =
    typeof input === "object" && input !== null && !Array.isArray(input)
      ? (input as Record<string, unknown>)
      : {};
  const title = shortText(rec.title, 60);
  const ws = WorkspaceSchema.safeParse(rec.workspace);
  const workspace = ws.success ? ws.data : fallbackWorkspace;
  const shown = issues.slice(0, MAX_SHOWN_ISSUES);
  const parts = shown.map((i) => `${formatPath(i.path)}: ${i.message}`);
  const more =
    issues.length > shown.length
      ? ` (und ${issues.length - shown.length} weitere)`
      : "";
  const subject = title ? `Fenster „${title}“` : "Fenster";
  const text = `${subject} konnte nicht geöffnet werden. ${parts.join("; ")}${more}. Bitte die Daten korrigieren und erneut senden.`;

  const items: {
    title: string;
    detail?: string;
    chip?: { label: string; tone?: "error" };
  }[] = shown.map((i) => ({
    title: formatPath(i.path),
    detail: i.message,
    chip: { label: "Ungültig", tone: "error" },
  }));
  if (more)
    items.push({
      title: "Weitere Probleme",
      detail: `${issues.length - shown.length} weitere nicht angezeigt`,
    });

  const errorWindow: ValidWindow = {
    id: errorWindowId(input),
    type: "list",
    title: title
      ? `Fehler in „${title}“`
      : "Fenster konnte nicht geöffnet werden",
    workspace,
    monitor: "os",
    actions: [],
    data: { items, empty_text: "Keine Details verfügbar." },
  };
  return { text, errorWindow };
}

export function validateWindow(
  input: unknown,
  fallbackWorkspace: Workspace,
): ValidationResult {
  const envelope = WindowSchema.safeParse(input);
  if (!envelope.success) {
    const issues: Issue[] = envelope.error.issues.map((i) => ({
      path: toPath(i.path),
      message: germanZodMessage(i as unknown as ZodIssueLike),
    }));
    return {
      ok: false,
      issues,
      ...buildError(input, issues, fallbackWorkspace),
    };
  }
  const win = envelope.data;
  // A browser window without an address has nothing to show: say so instead of opening an empty frame.
  if (win.type === "browser" && !win.source?.url) {
    const issues: Issue[] = [
      {
        path: ["source", "url"],
        message: "fehlt (Browser-Fenster braucht die Quelle)",
      },
    ];
    return {
      ok: false,
      issues,
      ...buildError(input, issues, fallbackWorkspace),
    };
  }
  const data = parse(DATA_SCHEMAS[win.type], win.data, ["data"]);
  if (!data.ok) {
    return {
      ok: false,
      issues: data.issues,
      ...buildError(input, data.issues, fallbackWorkspace),
    };
  }
  // A form's submit must be one of its own buttons — otherwise its values could never be sent.
  if (
    win.type === "form" &&
    !win.actions.some((a) => a.id === (data.value as { submit: string }).submit)
  ) {
    const issues: Issue[] = [
      {
        path: ["data", "submit"],
        message: "ist keiner der Knöpfe des Fensters",
      },
    ];
    return {
      ok: false,
      issues,
      ...buildError(input, issues, fallbackWorkspace),
    };
  }
  return { ok: true, window: { ...win, data: data.value } as ValidWindow };
}
