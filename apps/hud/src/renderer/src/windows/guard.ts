/**
 * Tiny strict validator combinators for the per-type window `data` schemas.
 *
 * Why not zod directly: zod is a dependency of @ace/protocol only and is not resolvable from @ace/hud
 * (pnpm strict layout, and this workstream must not add dependencies). The protocol envelope itself is
 * validated with the zod `Window` schema from @ace/protocol; these guards only cover `data`.
 *
 * Every guard is strict (unknown object keys are rejected) and bounded (strings, arrays and numbers carry
 * explicit limits). Issues carry a path and a German message so an error window can name the problem.
 */

export type Path = ReadonlyArray<string | number>;

export interface Issue {
  path: Path;
  message: string;
}

const FAIL: unique symbol = Symbol("fail");
export type Fail = typeof FAIL;

export interface Guard<T> {
  readonly optional: boolean;
  check(value: unknown, path: Path, issues: Issue[]): T | Fail;
}

export type Infer<G> = G extends Guard<infer T> ? T : never;

/** Hard cap on collected issues, so a huge invalid payload cannot produce a huge error list. */
const MAX_ISSUES = 50;

/** Records an issue and returns the failure marker (for custom guards). */
export function reject(issues: Issue[], path: Path, message: string): Fail {
  if (issues.length < MAX_ISSUES) issues.push({ path, message });
  return FAIL;
}

function typeName(value: unknown): string {
  if (value === null) return "null";
  if (Array.isArray(value)) return "Liste";
  switch (typeof value) {
    case "string":
      return "Text";
    case "number":
      return "Zahl";
    case "boolean":
      return "Wahrheitswert";
    case "object":
      return "Objekt";
    default:
      return typeof value;
  }
}

function guard<T>(check: Guard<T>["check"]): Guard<T> {
  return { optional: false, check };
}

/** Length in Unicode code points (same rule as the protocol). */
export function codePointLength(s: string): number {
  let n = 0;
  for (const _ of s) n++;
  return n;
}

export function str(opts: {
  min?: number;
  max: number;
  pattern?: RegExp;
}): Guard<string> {
  const min = opts.min ?? 0;
  return guard((v, path, issues) => {
    if (typeof v !== "string")
      return reject(issues, path, `erwartet Text, erhalten ${typeName(v)}`);
    const n = codePointLength(v);
    if (n < min)
      return reject(
        issues,
        path,
        min === 1 ? "darf nicht leer sein" : `mindestens ${min} Zeichen`,
      );
    if (n > opts.max)
      return reject(issues, path, `zu lang (höchstens ${opts.max} Zeichen)`);
    if (opts.pattern && !opts.pattern.test(v))
      return reject(issues, path, "ungültiges Format");
    return v;
  });
}

export function num(
  opts: { min?: number; max?: number; int?: boolean } = {},
): Guard<number> {
  return guard((v, path, issues) => {
    if (typeof v !== "number")
      return reject(issues, path, `erwartet Zahl, erhalten ${typeName(v)}`);
    if (!Number.isFinite(v))
      return reject(issues, path, "Zahl muss endlich sein");
    if (opts.int && !Number.isInteger(v))
      return reject(issues, path, "erwartet ganze Zahl");
    if (opts.min !== undefined && v < opts.min)
      return reject(issues, path, `zu klein (mindestens ${opts.min})`);
    if (opts.max !== undefined && v > opts.max)
      return reject(issues, path, `zu groß (höchstens ${opts.max})`);
    return v;
  });
}

export function bool(): Guard<boolean> {
  return guard((v, path, issues) =>
    typeof v === "boolean"
      ? v
      : reject(issues, path, `erwartet Wahrheitswert, erhalten ${typeName(v)}`),
  );
}

export function nul(): Guard<null> {
  return guard((v, path, issues) =>
    v === null ? null : reject(issues, path, "erwartet null"),
  );
}

export function oneOf<const T extends readonly string[]>(
  values: T,
): Guard<T[number]> {
  return guard((v, path, issues) => {
    if (typeof v === "string" && (values as readonly string[]).includes(v))
      return v as T[number];
    return reject(
      issues,
      path,
      `ungültiger Wert (erlaubt: ${values.join(", ")})`,
    );
  });
}

/** First alternative that matches wins; on failure, one combined issue is reported. */
export function either<A, B>(
  a: Guard<A>,
  b: Guard<B>,
  label: string,
): Guard<A | B> {
  return guard((v, path, issues) => {
    const scratch: Issue[] = [];
    const ra = a.check(v, path, scratch);
    if (ra !== FAIL) return ra;
    const scratchB: Issue[] = [];
    const rb = b.check(v, path, scratchB);
    if (rb !== FAIL) return rb;
    // Same failure type on both sides (e.g. a too-long text): keep the precise message.
    const precise =
      scratch.find((i) => !i.message.startsWith("erwartet")) ??
      scratchB.find((i) => !i.message.startsWith("erwartet"));
    return reject(
      issues,
      precise?.path ?? path,
      precise?.message ?? `erwartet ${label}, erhalten ${typeName(v)}`,
    );
  });
}

export function arr<T>(
  item: Guard<T>,
  opts: { min?: number; max: number },
): Guard<T[]> {
  const min = opts.min ?? 0;
  return guard((v, path, issues) => {
    if (!Array.isArray(v))
      return reject(issues, path, `erwartet Liste, erhalten ${typeName(v)}`);
    // Size check first: an oversize list is rejected without walking its items.
    if (v.length > opts.max)
      return reject(issues, path, `zu viele Einträge (höchstens ${opts.max})`);
    if (v.length < min)
      return reject(
        issues,
        path,
        min === 1 ? "darf nicht leer sein" : `mindestens ${min} Einträge`,
      );
    const out: T[] = [];
    let failed = false;
    for (let i = 0; i < v.length; i++) {
      const r = item.check(v[i], [...path, i], issues);
      if (r === FAIL) {
        failed = true;
        if (issues.length >= MAX_ISSUES) break;
      } else out.push(r);
    }
    return failed ? FAIL : out;
  });
}

export interface OptionalGuard<T> extends Guard<T | undefined> {
  readonly optional: true;
}

export function optional<T>(inner: Guard<T>): OptionalGuard<T> {
  return {
    optional: true,
    check: (v, path, issues) =>
      v === undefined ? undefined : inner.check(v, path, issues),
  };
}

type Shape = Record<string, Guard<unknown>>;
type OptionalKeys<S extends Shape> = {
  [K in keyof S]: S[K] extends { readonly optional: true } ? K : never;
}[keyof S];
type ObjOut<S extends Shape> = {
  [K in Exclude<keyof S, OptionalKeys<S>>]: Infer<S[K]>;
} & {
  [K in OptionalKeys<S>]?: Exclude<Infer<S[K]>, undefined>;
} extends infer O
  ? { [K in keyof O]: O[K] }
  : never;

function isPlainObject(v: unknown): v is Record<string, unknown> {
  if (typeof v !== "object" || v === null || Array.isArray(v)) return false;
  const proto = Object.getPrototypeOf(v) as unknown;
  return proto === Object.prototype || proto === null;
}

/** Strict object: unknown keys are an error, missing required keys are an error. */
export function obj<S extends Shape>(shape: S): Guard<ObjOut<S>> {
  const keys = Object.keys(shape);
  return guard((v, path, issues) => {
    if (!isPlainObject(v))
      return reject(issues, path, `erwartet Objekt, erhalten ${typeName(v)}`);
    let failed = false;
    const unknownKeys = Object.keys(v).filter((k) => !Object.hasOwn(shape, k));
    if (unknownKeys.length > 0) {
      const shown = unknownKeys.slice(0, 5).join(", ");
      reject(
        issues,
        path,
        `unbekannte Felder: ${shown}${unknownKeys.length > 5 ? " …" : ""}`,
      );
      failed = true;
    }
    const out: Record<string, unknown> = {};
    for (const k of keys) {
      const g = shape[k] as Guard<unknown>;
      const present = Object.hasOwn(v, k);
      if (!present) {
        if (!g.optional) {
          reject(issues, [...path, k], "fehlt");
          failed = true;
        }
        continue;
      }
      const r = g.check(v[k], [...path, k], issues);
      if (r === FAIL) failed = true;
      else if (r !== undefined) out[k] = r;
    }
    return failed ? FAIL : (out as ObjOut<S>);
  });
}

/** Cross-field rule on an already valid value. The predicate returns an issue (relative path + message) or null. */
export function refine<T>(
  inner: Guard<T>,
  rule: (value: T) => { path?: Path; message: string } | null,
): Guard<T> {
  return {
    optional: inner.optional,
    check: (v, path, issues) => {
      const r = inner.check(v, path, issues);
      if (r === FAIL || r === undefined) return r;
      const problem = rule(r);
      if (problem)
        return reject(
          issues,
          [...path, ...(problem.path ?? [])],
          problem.message,
        );
      return r;
    },
  };
}

/** Accepts any JSON-like value but bounds its serialized size (for types whose data is not rendered yet). */
export function opaque(maxChars: number): Guard<Record<string, unknown>> {
  return guard((v, path, issues) => {
    if (!isPlainObject(v))
      return reject(issues, path, `erwartet Objekt, erhalten ${typeName(v)}`);
    let size: number;
    try {
      size = JSON.stringify(v).length;
    } catch {
      return reject(issues, path, "nicht serialisierbar");
    }
    if (size > maxChars)
      return reject(issues, path, `zu groß (höchstens ${maxChars} Zeichen)`);
    return v;
  });
}

export type ParseResult<T> =
  { ok: true; value: T } | { ok: false; issues: Issue[] };

export function parse<T>(
  g: Guard<T>,
  value: unknown,
  path: Path = [],
): ParseResult<T> {
  const issues: Issue[] = [];
  const r = g.check(value, path, issues);
  if (r === FAIL)
    return {
      ok: false,
      issues: issues.length > 0 ? issues : [{ path, message: "ungültig" }],
    };
  return { ok: true, value: r as T };
}
