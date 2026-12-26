import { describe, expect, it } from "vitest";
import { isOffer } from "../../../src/main/voice";
import {
  parseChannelData,
  patchFromMessage,
} from "../../../src/renderer/src/voice/connection";

describe("voice server messages → voice state", () => {
  it("maps wake/sleep, transcript, answers and private mode", () => {
    expect(
      patchFromMessage({ type: "state", state: "awake", reason: "wakeword" }),
    ).toEqual({ state: "listening" });
    expect(patchFromMessage({ type: "state", state: "sleeping" })).toEqual({
      state: "sleeping",
    });
    expect(
      patchFromMessage({ type: "transcript", text: "Wie spät ist es?" }),
    ).toEqual({
      state: "thinking",
      heard: "Wie spät ist es?",
    });
    expect(patchFromMessage({ type: "say", text: "Es ist 9 Uhr." })).toEqual({
      said: "Es ist 9 Uhr.",
    });
    expect(patchFromMessage({ type: "private", on: true })).toEqual({
      privateMode: true,
    });
  });

  it("ignores unknown, empty and malformed messages; caps text length", () => {
    expect(patchFromMessage({ type: "latency", total_ms: 900 })).toBeNull();
    expect(patchFromMessage({ type: "say", text: "" })).toBeNull();
    expect(patchFromMessage("kaputt")).toBeNull();
    expect(
      (patchFromMessage({ type: "answer", text: "x".repeat(1000) })?.said ?? "")
        .length,
    ).toBe(300);
  });

  it("parses channel data, unwrapping a {data} envelope", () => {
    expect(parseChannelData('{"type":"say","text":"Hallo"}')).toEqual({
      type: "say",
      text: "Hallo",
    });
    expect(parseChannelData('{"data":{"type":"say","text":"Hallo"}}')).toEqual({
      type: "say",
      text: "Hallo",
    });
    expect(parseChannelData("{kaputt")).toBeNull();
    expect(parseChannelData(42)).toBeNull();
  });
});

describe("offer relay input check", () => {
  it("accepts only real offers", () => {
    expect(isOffer({ type: "offer", sdp: "v=0\r\n" })).toBe(true);
    expect(isOffer({ type: "answer", sdp: "v=0" })).toBe(false);
    expect(isOffer({ type: "offer", sdp: "" })).toBe(false);
    expect(isOffer({ type: "offer", sdp: "x".repeat(20_001) })).toBe(false);
    expect(isOffer(null)).toBe(false);
  });
});

describe("Ace's own loudness (Noah 23.11.: „ein bisschen zu laut“)", () => {
  it("remembers 0..1, falls back to the default on anything else", async () => {
    const { initialVolume, clampVolume, DEFAULT_VOLUME } = await import(
      "../../../src/renderer/src/state/voice"
    );
    expect(initialVolume({ getItem: () => "0.35" })).toBe(0.35);
    expect(initialVolume({ getItem: () => "7" })).toBe(1);
    expect(initialVolume({ getItem: () => "-1" })).toBe(0);
    expect(initialVolume({ getItem: () => "laut" })).toBe(DEFAULT_VOLUME);
    expect(initialVolume({ getItem: () => null })).toBe(DEFAULT_VOLUME);
    expect(
      initialVolume({
        getItem: () => {
          throw new Error("blocked");
        },
      }),
    ).toBe(DEFAULT_VOLUME);
    expect(initialVolume(null)).toBe(DEFAULT_VOLUME);
    expect(clampVolume(Number.NaN)).toBe(DEFAULT_VOLUME);
    expect(DEFAULT_VOLUME).toBeLessThan(1); // it was too loud at full volume
  });
});

describe("the voice bar shows the loudness slider", () => {
  it("renders the volume in percent (server render: the starting value)", async () => {
    const { createElement } = await import("react");
    const { renderToStaticMarkup } = await import("react-dom/server");

    const { VoiceBar } = await import(
      "../../../src/renderer/src/shell/VoiceBar"
    );
    const html = renderToStaticMarkup(
      createElement(VoiceBar, { revealed: true }),
    );
    expect(html).toContain('aria-label="Lautstärke von Ace"');
    expect(html).toMatch(/type="range"[^>]*value="80"/);
    expect(html).toContain("Lautstärke 80 %");
  });
});
