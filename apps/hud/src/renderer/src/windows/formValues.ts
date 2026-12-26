/**
 * What Noah typed into a form window, per window id — kept outside React so the footer's submit button
 * (WindowFrame → App) can collect it. The renderer only checks for a readable message; the desktop checks
 * again against the fields it sent and decides what the values mean (desktop hud/forms.py).
 */
import { codePointLength } from "./guard";
import { DEFAULT_MAX_LENGTH, type FormData, type FormField } from "./schemas";

export type FormValue = string | number | boolean;
type Raw = Record<string, string | boolean>;
/** One draft per window, bound to the form INSTANCE it was typed into (the desktop's submit id names it). */
type Draft = { instance: string; raw: Raw };

const typed = new Map<string, Draft>();

/** The value a field starts with (as the input shows it). */
export function initialRaw(field: FormField): string | boolean {
  if (field.kind === "checkbox") return field.value === true;
  if (field.value === undefined)
    return field.kind === "select" ? (field.options?.[0]?.value ?? "") : "";
  const text = String(field.value);
  return field.kind === "text" ? text.replace(/[\r\n]/g, "") : text;
}

export function resetForm(windowId: string, data: FormData): void {
  typed.set(windowId, {
    instance: data.submit,
    raw: Object.fromEntries(data.fields.map((f) => [f.key, initialRaw(f)])),
  });
}

/** Before a form renders: a NEW instance starts from the desktop's values; the same one keeps Noah's draft. */
export function ensureForm(windowId: string, data: FormData): void {
  if (typed.get(windowId)?.instance !== data.submit) resetForm(windowId, data);
}

export function setFormValue(
  windowId: string,
  key: string,
  value: string | boolean,
): void {
  const current = typed.get(windowId);
  if (!current) return; // no form instance on screen: nothing to keep
  typed.set(windowId, { ...current, raw: { ...current.raw, [key]: value } });
}

export function rawValue(windowId: string, field: FormField): string | boolean {
  return typed.get(windowId)?.raw[field.key] ?? initialRaw(field);
}

export function dropForm(windowId: string, instance?: string): void {
  if (instance === undefined || typed.get(windowId)?.instance === instance)
    typed.delete(windowId);
}

/** The values to send, or a German problem (shown as a toast; nothing is sent). */
export function collectForm(
  windowId: string,
  data: FormData,
): { values: Record<string, FormValue> } | { problem: string } {
  if (typed.get(windowId)?.instance !== data.submit)
    return {
      problem: "Das Formular wurde gerade neu geladen — bitte nochmal prüfen.",
    };
  const values: Record<string, FormValue> = {};
  for (const field of data.fields) {
    const raw = rawValue(windowId, field);
    if (field.kind === "checkbox") {
      values[field.key] = raw === true;
      continue;
    }
    const text = typeof raw === "string" ? raw : "";
    if (field.kind === "select") {
      // the option check comes first: an option " " is a real choice, not a blank (Codex 43.11)
      if (field.options?.some((o) => o.value === text)) {
        values[field.key] = text;
        continue;
      }
      if (text.trim() !== "" || field.required)
        return { problem: `„${field.label}“: bitte eine Möglichkeit wählen.` };
      values[field.key] = "";
      continue;
    }
    if (text.trim() === "") {
      if (field.required) return { problem: `„${field.label}“ fehlt noch.` };
      if (field.kind === "number") continue; // an empty number is simply not sent
      values[field.key] = "";
      continue;
    }
    if (field.kind === "number") {
      const n = Number(text.replace(",", "."));
      if (!Number.isFinite(n))
        return { problem: `„${field.label}“ ist keine Zahl.` };
      if (Math.abs(n) > 1e15)
        return { problem: `„${field.label}“ ist zu groß.` };
      values[field.key] = n;
      continue;
    }
    const max =
      field.max_length ?? DEFAULT_MAX_LENGTH[field.kind as "text" | "textarea"];
    if (codePointLength(text) > max)
      return {
        problem: `„${field.label}“ ist zu lang (höchstens ${max} Zeichen).`,
      };
    values[field.key] = text;
  }
  return { values };
}
