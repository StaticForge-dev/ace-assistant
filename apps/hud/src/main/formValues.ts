/**
 * Form values from a page (main process, before anything reaches the desktop): a plain object of at most 20
 * fields, keys like the desktop's field keys, values text (≤ 4000 characters), finite numbers or true/false.
 * Anything else is refused whole — nothing half-checked is ever sent. The desktop then checks the values
 * against the fields it really put on that form (desktop hud/forms.py).
 */
export const MAX_FORM_FIELDS = 20;
export const MAX_FORM_TEXT = 4000;
/** all texts together — the desktop reads at most 24 000 characters per HUD message */
export const MAX_FORM_TOTAL = 10_000; // JSON may double escaped characters: stays under 24 000
/** the serialized values — leaves room for the rest of the message under the desktop's 24 000 */
export const MAX_FORM_JSON = 20_000;
const KEY = /^[a-z][a-z0-9_]{0,31}$/;
/** the desktop's number range (desktop hud/forms.py MAX_NUMBER) */
export const MAX_FORM_NUMBER = 1e15;

/** characters as Python counts them (code points), not UTF-16 units */
function chars(value: string): number {
  let n = 0;
  for (const _ of value) n++;
  return n;
}

export type FormValues = Record<string, string | number | boolean>;

/** `undefined` = no values (an ordinary button), `"invalid"` = refuse, else the clean copy. */
export function formValues(input: unknown): FormValues | undefined | "invalid" {
  if (input === undefined || input === null) return undefined;
  if (typeof input !== "object" || Array.isArray(input)) return "invalid";
  if (Object.getPrototypeOf(input) !== Object.prototype) return "invalid";
  const entries = Object.entries(input as Record<string, unknown>);
  if (entries.length > MAX_FORM_FIELDS) return "invalid";
  const out: FormValues = {};
  let total = 0;
  for (const [key, value] of entries) {
    if (!KEY.test(key)) return "invalid";
    if (typeof value === "string") {
      const n = chars(value);
      total += n;
      if (n > MAX_FORM_TEXT || total > MAX_FORM_TOTAL) return "invalid";
    } else if (typeof value === "number") {
      if (!Number.isFinite(value) || Math.abs(value) > MAX_FORM_NUMBER)
        return "invalid";
    } else if (typeof value !== "boolean") {
      return "invalid";
    }
    out[key] = value;
  }
  // what really travels: JSON may turn one character into six (a NUL becomes \u0000), the desktop reads 24 000
  if (JSON.stringify(out).length > MAX_FORM_JSON) return "invalid";
  return out;
}
