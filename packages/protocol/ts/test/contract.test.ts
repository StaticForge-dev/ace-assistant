import { readFileSync, readdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  CanonicalError,
  ENVELOPE_KINDS,
  Envelope,
  PROTOCOL_VERSION,
  canonicalJson,
  eventHash,
  utcNow,
} from "../src/index.ts";

const protocolDir = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const fixtures = join(protocolDir, "fixtures");

function load(sub: "valid" | "invalid"): [string, unknown][] {
  return readdirSync(join(fixtures, sub))
    .filter((file) => file.endsWith(".json"))
    .sort()
    .map((file) => [
      file,
      JSON.parse(readFileSync(join(fixtures, sub, file), "utf8")),
    ]);
}

describe("golden fixtures", () => {
  it.each(load("valid"))("%s round-trips unchanged", (_file, raw) => {
    expect(Envelope.parse(raw)).toEqual(raw);
  });

  it.each(load("invalid"))("%s is rejected", (_file, raw) => {
    expect(Envelope.safeParse(raw).success).toBe(false);
  });

  it("covers every envelope kind", () => {
    const kinds = new Set(
      load("valid").map(([, raw]) => (raw as { kind: string }).kind),
    );
    expect([...kinds].sort()).toEqual([...ENVELOPE_KINDS].sort());
  });

  it("event fixture carries its real hash", async () => {
    const [, raw] = load("valid").find(([file]) => file === "event.json")!;
    const payload = (raw as { payload: Record<string, unknown> }).payload;
    expect(await eventHash(payload)).toBe(payload.hash);
  });
});

describe("canonical JSON", () => {
  it("sorts keys by UTF-16 code units and formats numbers like ES", () => {
    const value = {
      b: [1.5, -0, 1e-7, 0.1, 100.0, 1e20 / 1e5],
      a: "x",
      "😀": 1,
      ｚ: 2,
      A: null,
    };
    expect(canonicalJson(value)).toBe(
      '{"A":null,"a":"x","b":[1.5,0,1e-7,0.1,100,1000000000000000],"😀":1,"ｚ":2}',
    );
  });

  it("rejects values Python cannot mirror", () => {
    expect(() => canonicalJson(Number.NaN)).toThrow(CanonicalError);
    expect(() => canonicalJson(2 ** 53)).toThrow(CanonicalError);
    expect(() => canonicalJson("\uD800")).toThrow(CanonicalError);
  });
});

describe("protocol metadata", () => {
  it("matches the schema version", () => {
    const schema = JSON.parse(
      readFileSync(join(protocolDir, "schema", "protocol.schema.json"), "utf8"),
    );
    expect(PROTOCOL_VERSION).toBe(schema["x-protocol-version"]);
  });

  it("produces wire timestamps", () => {
    expect(utcNow()).toMatch(
      /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$/,
    );
  });
});
