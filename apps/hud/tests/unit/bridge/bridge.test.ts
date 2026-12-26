import { describe, expect, it } from "vitest";
import { parseBridgeMessage } from "../../../src/main/bridge";

describe("parseBridgeMessage", () => {
  it("accepts a well-formed event", () => {
    expect(
      parseBridgeMessage('{"kind":"window","payload":{"id":"win-1"}}'),
    ).toEqual({
      kind: "window",
      payload: { id: "win-1" },
    });
  });

  it("rejects non-JSON, non-objects, missing or odd kinds and oversized messages", () => {
    expect(parseBridgeMessage("kaputt")).toBeNull();
    expect(parseBridgeMessage("42")).toBeNull();
    expect(parseBridgeMessage('{"payload":1}')).toBeNull();
    expect(parseBridgeMessage('{"kind":"<script>"}')).toBeNull();
    expect(
      parseBridgeMessage(
        `{"kind":"window","payload":"${"x".repeat(1_000_001)}"}`,
      ),
    ).toBeNull();
    expect(parseBridgeMessage(new ArrayBuffer(4))).toBeNull();
  });

  it("never lets the desktop speak for the main process (Codex M8 part 2)", () => {
    for (const kind of [
      "mic.toggle",
      "voice.status",
      "os.state",
      "system",
      "bridge",
      "browser",
      "approval.decide",
    ]) {
      expect(
        parseBridgeMessage(JSON.stringify({ kind, payload: {} })),
      ).toBeNull();
    }
    expect(
      parseBridgeMessage('{"kind":"side.mode","payload":{}}'),
    ).not.toBeNull();
  });
});
