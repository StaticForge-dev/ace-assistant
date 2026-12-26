/**
 * Wake and sleep go through the main process (the renderer never holds the session token).
 * Noah 2026-09-20: "der Weckknopf wird nicht zum Einschlafknopf" — both directions exist now.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { NOT_RUNNING, relaySleep, relayWake } from "../../../src/main/voice";

const calls: { url: string; token: string | null }[] = [];

function mockFetch(status = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      calls.push({
        url,
        token: new Headers(init.headers).get("X-Ace-Token"),
      });
      return {
        ok: status < 400,
        status,
        json: async () => ({ state: "sleeping" }),
      } as Response;
    }),
  );
}

afterEach(() => {
  calls.length = 0;
  vi.unstubAllGlobals();
});

describe("voice relay", () => {
  it("sends wake and sleep to their own endpoints, with the token", async () => {
    mockFetch();
    await relayWake("tok");
    await relaySleep("tok");
    expect(calls.map((c) => c.url)).toEqual([
      "http://127.0.0.1:8766/api/wake",
      "http://127.0.0.1:8766/api/sleep",
    ]);
    expect(calls.every((c) => c.token === "tok")).toBe(true);
  });

  it("says honestly that the voice server is not running when there is no token", async () => {
    mockFetch();
    await expect(relaySleep(null)).rejects.toThrow(NOT_RUNNING);
    expect(calls).toHaveLength(0);
  });

  it("passes a refusal on instead of pretending Ace fell asleep", async () => {
    mockFetch(403);
    await expect(relaySleep("tok")).rejects.toThrow(/lehnt ab/);
  });
});
