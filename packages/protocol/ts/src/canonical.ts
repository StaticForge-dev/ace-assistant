// Canonical JSON and hashes, bit-identical with ace_protocol/canonical.py (RFC 8785 / JCS subset).
// Keys sorted by UTF-16 code units (default JS sort), numbers/strings exactly as JSON.stringify.
// Values that Python and JS cannot represent identically are rejected on both sides.

export class CanonicalError extends Error {}

const LONE_SURROGATE =
  /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

function encodeString(text: string): string {
  if (LONE_SURROGATE.test(text))
    throw new CanonicalError("lone surrogate in string");
  return JSON.stringify(text);
}

export function canonicalJson(value: unknown): string {
  if (value === null) return "null";
  switch (typeof value) {
    case "boolean":
      return value ? "true" : "false";
    case "number":
      if (!Number.isFinite(value))
        throw new CanonicalError("non-finite number");
      if (Number.isInteger(value) && !Number.isSafeInteger(value)) {
        throw new CanonicalError(`integer outside the JS safe range: ${value}`);
      }
      return JSON.stringify(value);
    case "string":
      return encodeString(value);
    case "object": {
      // holes and non-plain objects (Date, Map …) serialise differently on the wire (Codex 33.09)
      if (Array.isArray(value)) {
        if (Object.keys(value).length !== value.length)
          throw new CanonicalError("sparse array");
        return `[${value.map(canonicalJson).join(",")}]`;
      }
      const proto = Object.getPrototypeOf(value);
      if (proto !== Object.prototype && proto !== null)
        throw new CanonicalError("not a plain JSON object");
      const record = value as Record<string, unknown>;
      const keys = Object.keys(record).sort();
      return `{${keys.map((key) => `${encodeString(key)}:${canonicalJson(record[key])}`).join(",")}}`;
    }
    default:
      throw new CanonicalError(`not JSON-serialisable: ${typeof value}`);
  }
}

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(text),
  );
  return Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

/** Event.hash: sha256 of the canonical event without its own `hash` field. */
export async function eventHash(
  event: Record<string, unknown>,
): Promise<string> {
  const { hash: _omitted, ...rest } = event;
  return sha256Hex(canonicalJson(rest));
}

/** ApprovalRequest.canonical_args_hash: binds an approval to one exact call. */
export async function argsHash(
  tool: string,
  target: string,
  args: Record<string, unknown>,
): Promise<string> {
  return sha256Hex(canonicalJson({ args, target, tool }));
}
