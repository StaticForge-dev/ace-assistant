/** Current UTC time in the wire format (ISO-8601, milliseconds, `Z`), same as Python `utc_now()`. */
export function utcNow(): string {
  return new Date().toISOString();
}
