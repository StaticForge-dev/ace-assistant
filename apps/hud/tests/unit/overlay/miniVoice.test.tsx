import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  asVoiceStatus,
  OFFLINE,
  StatusRelay,
  type VoiceStatus,
} from "../../../src/main/voiceStatus";
import {
  barHeights,
  miniLook,
  useMini,
  waveHeights,
  WAVE_BARS,
} from "../../../src/renderer/src/state/mini";
import {
  useVoice,
  type VoiceState,
} from "../../../src/renderer/src/state/voice";
import { applyAceEvent } from "../../../src/renderer/src/state/useAceEvents";
import { MiniVoiceView } from "../../../src/renderer/src/overlay/Overlay";
import { startVoiceReport } from "../../../src/renderer/src/voice/report";

describe("voice status from the Ace-OS page (main process)", () => {
  it("passes only a known state with a finite level inside 0..1", () => {
    expect(asVoiceStatus("listening", 0.4567, false)).toEqual({
      state: "listening",
      level: 0.46,
      muted: false,
    });
    expect(asVoiceStatus("speaking", 1, false)).toEqual({
      state: "speaking",
      level: 1,
      muted: false,
    });
    expect(asVoiceStatus("speaking", 7, false)).toBeNull(); // out of range: rejected, not clamped (Codex)
    expect(asVoiceStatus("speaking", -1, false)).toBeNull();
    expect(asVoiceStatus("shouting", 0.5, false)).toBeNull();
    expect(asVoiceStatus("listening", Number.NaN, false)).toBeNull();
    expect(asVoiceStatus("listening", "0.5", false)).toBeNull();
    expect(
      asVoiceStatus({ toString: () => "listening" }, 0.5, false),
    ).toBeNull();
  });

  function relay() {
    let t = 0;
    const sent: VoiceStatus[] = [];
    const timers: Array<{ at: number; run: () => void; off: boolean }> = [];
    const r = new StatusRelay(
      (s) => sent.push(s),
      50,
      900,
      () => t,
      (run, ms) => {
        const timer = { at: t + ms, run, off: false };
        timers.push(timer);
        return { cancel: () => (timer.off = true) };
      },
    );
    const advance = (to: number) => {
      t = to;
      for (const timer of timers.splice(0))
        if (!timer.off && timer.at <= t) timer.run();
        else if (!timer.off) timers.push(timer);
    };
    return { r, sent, advance };
  }

  it("never lets a flood through — not even alternating states — but delivers the latest", () => {
    const { r, sent, advance } = relay();
    r.offer({ state: "listening", level: 0.1, muted: false });
    for (let i = 0; i < 40; i++)
      r.offer({
        state: i % 2 ? "speaking" : "listening",
        level: 0.2,
        muted: false,
      });
    r.offer({ state: "speaking", level: 0.7, muted: false });
    expect(sent).toHaveLength(1); // everything else waits for the gap
    advance(50);
    expect(sent).toEqual([
      { state: "listening", level: 0.1, muted: false },
      { state: "speaking", level: 0.7, muted: false }, // the LATEST, not every one in between
    ]);
  });

  it("drops an unchanged status unless it is the heartbeat", () => {
    const { r, sent, advance } = relay();
    r.offer({ state: "listening", level: 0.1, muted: false });
    advance(100);
    r.offer({ state: "listening", level: 0.1, muted: false });
    expect(sent).toHaveLength(1);
    advance(1_000);
    r.offer({ state: "listening", level: 0.1, muted: false }); // heartbeat: Ace-OS is still there
    expect(sent).toHaveLength(2);
  });

  it("says offline at once when Ace-OS reloads or crashes, and forgets what was waiting", () => {
    const { r, sent, advance } = relay();
    r.offer({ state: "speaking", level: 0.9, muted: false });
    r.offer({ state: "speaking", level: 0.5, muted: false }); // pending
    r.reset();
    advance(100);
    expect(sent).toEqual([
      { state: "speaking", level: 0.9, muted: false },
      OFFLINE,
    ]);
  });
});

describe("mini voice indicator (overlay)", () => {
  beforeEach(() =>
    useMini.setState({ minimized: false, state: "offline", level: 0, at: 0 }),
  );

  it("takes os.state and voice.status events, ignores junk", () => {
    applyAceEvent("os.state", { minimized: true });
    applyAceEvent("voice.status", {
      state: "listening",
      level: 0.5,
      muted: false,
    });
    expect(useMini.getState()).toMatchObject({
      minimized: true,
      state: "listening",
      level: 0.5,
    });
    applyAceEvent("voice.status", { state: "evil", level: 0.9, muted: false });
    applyAceEvent("os.state", { minimized: "yes" });
    expect(useMini.getState()).toMatchObject({
      minimized: true,
      state: "listening",
    });
  });

  it("goes away when Ace-OS falls silent (no heartbeat for 3 s)", () => {
    const look = { minimized: true, state: "listening" as const, at: 1_000 };
    expect(miniLook(look, 3_000)).toBe("listening");
    expect(miniLook(look, 4_001)).toBeNull();
  });

  it("rejects levels outside 0..1 in the overlay too", () => {
    applyAceEvent("voice.status", {
      state: "speaking",
      level: 0.4,
      muted: false,
    });
    applyAceEvent("voice.status", {
      state: "speaking",
      level: 5,
      muted: false,
    });
    expect(useMini.getState().level).toBe(0.4);
  });

  it("shows only while Ace-OS is minimised and the voice is connected", () => {
    expect(miniLook({ minimized: false, state: "listening" })).toBeNull();
    expect(miniLook({ minimized: true, state: "offline" })).toBeNull();
    expect(miniLook({ minimized: true, state: "sleeping" })).toBe("asleep");
    expect(miniLook({ minimized: true, state: "speaking" })).toBe("speaking");
  });

  it("bars follow the real level — silence stays low, the middle bar is highest", () => {
    expect(barHeights(0)).toEqual([0.15, 0.15, 0.15, 0.15, 0.15]);
    const loud = barHeights(1);
    expect(loud[2]).toBe(1);
    expect(loud[0]).toBeLessThan(loud[1]!);
  });

  it("the wave ripples the REAL last levels outwards from the middle — silence is flat (2026-10-13)", () => {
    expect(new Set(waveHeights([]))).toEqual(new Set([0.12]));
    expect(waveHeights([0, 0, 0])).toEqual(waveHeights([]));
    const w = waveHeights([0.2, 0.9], 5); // newest 0.9 in the middle, the older 0.2 one step out
    expect(w[2]).toBeGreaterThan(w[1]!);
    expect(w[1]).toBe(w[3]); // mirrored
    expect(w[0]).toBe(0.12); // nothing older than that: flat, never invented
    expect(
      waveHeights([Number.NaN, 7], 3).every((h) => h >= 0.12 && h <= 1),
    ).toBe(true);
  });

  it("renders nothing while Ace-OS is open, the bars while it is minimised", () => {
    const html = (minimized: boolean, state: VoiceState, level = 0.8) =>
      renderToStaticMarkup(
        createElement(MiniVoiceView, { minimized, state, level }),
      );
    expect(html(false, "listening")).not.toContain("ov-mini");
    expect(html(true, "offline")).not.toContain("ov-mini");
    expect(html(true, "listening")).toContain('aria-label="Ace hört zu"');
    expect(html(true, "listening").match(/ov-mini__bar/g)).toHaveLength(
      WAVE_BARS,
    );
    expect(html(true, "listening")).toContain("hört zu"); // the state as a word
    expect(html(true, "thinking")).toContain("ov-mini__rim");
    expect(html(true, "speaking")).toContain('data-look="speaking"');
    expect(html(true, "sleeping")).toContain('aria-label="Ace schläft"');
    expect(html(true, "sleeping")).toContain("ov-mini__dot");
  });
});

describe("voice report from the Ace-OS page", () => {
  afterEach(() =>
    useVoice.setState({ state: "offline", level: 0, muted: false }),
  );

  it("reports state changes at once and levels at most every 66 ms", () => {
    let t = 0;
    const sent: Array<[string, number, boolean]> = [];
    const stop = startVoiceReport(
      (s, l, m) => sent.push([s, l, m]),
      () => t,
      () => () => {},
    );
    useVoice.getState().set({ state: "listening", level: 0.2, muted: false });
    t = 10;
    useVoice.getState().set({ level: 0.4 }); // too soon: dropped
    useVoice.getState().set({ state: "speaking", level: 0.5, muted: false }); // change: sent
    t = 100;
    useVoice.getState().set({ level: 0.6 });
    stop();
    useVoice.getState().set({ level: 0.9 }); // after stop: nothing
    expect(sent).toEqual([
      ["offline", 0, false],
      ["listening", 0.2, false],
      ["speaking", 0.5, false],
      ["speaking", 0.6, false],
    ]);
  });

  it("sends a heartbeat every second until stopped", () => {
    const sent: Array<[string, number, boolean]> = [];
    let beat: (() => void) | null = null;
    let stopped = false;
    const stop = startVoiceReport(
      (s, l, m) => sent.push([s, l, m]),
      () => 0,
      (run, ms) => {
        expect(ms).toBe(1_000);
        beat = run;
        return () => (stopped = true);
      },
    );
    beat!();
    beat!();
    expect(sent).toEqual([
      ["offline", 0, false],
      ["offline", 0, false],
      ["offline", 0, false],
    ]);
    stop();
    expect(stopped).toBe(true);
  });
});

describe("Ace-OS rests while minimised", () => {
  it("the HUD store learns it from os.state (3D core and waveform pause)", async () => {
    const { useHud } = await import("../../../src/renderer/src/state/hud");
    applyAceEvent("os.state", { minimized: true });
    expect(useHud.getState().minimized).toBe(true);
    applyAceEvent("os.state", { minimized: false });
    expect(useHud.getState().minimized).toBe(false);
  });
});

describe("mic muted for Ace (Noah 2026-09-27)", () => {
  afterEach(() =>
    useVoice.setState({ state: "offline", level: 0, muted: false }),
  );

  it("main only passes a real boolean for muted", () => {
    expect(asVoiceStatus("listening", 0.2, true)).toEqual({
      state: "listening",
      level: 0.2,
      muted: true,
    });
    expect(asVoiceStatus("listening", 0.2, "yes")).toBeNull();
    expect(asVoiceStatus("listening", 0.2, undefined)).toBeNull();
  });

  it("the pill shows the crossed-out mic — muted matters more than what Ace does", () => {
    expect(miniLook({ minimized: true, state: "speaking", muted: true })).toBe(
      "muted",
    );
    expect(miniLook({ minimized: true, state: "sleeping", muted: true })).toBe(
      "muted",
    );
    expect(
      miniLook({ minimized: true, state: "offline", muted: true }),
    ).toBeNull();
    const html = renderToStaticMarkup(
      createElement(MiniVoiceView, {
        minimized: true,
        state: "listening",
        level: 0.5,
        muted: true,
      }),
    );
    expect(html).toContain('data-look="muted"');
    expect(html).toContain("Strg+Alt+M");
    expect(html).not.toContain("ov-mini__bar");
  });

  it("button, palette and Strg+Alt+M toggle; the server can only switch it OFF", async () => {
    const { toggleMute } =
      await import("../../../src/renderer/src/state/voice");
    const { patchFromMessage } =
      await import("../../../src/renderer/src/voice/connection");
    toggleMute();
    expect(useVoice.getState().muted).toBe(true);
    applyAceEvent("mic.toggle", {});
    expect(useVoice.getState().muted).toBe(false);
    expect(patchFromMessage({ type: "mic", on: false })).toEqual({
      muted: true,
    });
    expect(patchFromMessage({ type: "mic", on: true })).toBeNull(); // unheard while muted anyway
  });

  it("the report tells the overlay at once when the mic goes off", () => {
    const sent: Array<[string, number, boolean]> = [];
    let t = 0;
    const stop = startVoiceReport(
      (s, l, m) => sent.push([s, l, m]),
      () => t,
      () => () => {},
    );
    t = 5; // well inside the 66 ms gap — a mute is a change and goes out anyway
    useVoice.getState().set({ muted: true });
    stop();
    expect(sent.at(-1)).toEqual(["offline", 0, true]);
  });
});

describe("mute survives a reload of the Ace-OS page", () => {
  it("reads Noah's last choice; without working storage it starts unmuted (documented limit)", async () => {
    const { initialMuted } =
      await import("../../../src/renderer/src/state/voice");
    expect(initialMuted({ getItem: () => "1" })).toBe(true);
    expect(initialMuted({ getItem: () => "0" })).toBe(false);
    expect(initialMuted({ getItem: () => null })).toBe(false);
    expect(
      initialMuted({
        getItem: () => {
          throw new Error("blocked");
        },
      }),
    ).toBe(false);
    expect(initialMuted(null)).toBe(false);
  });
});

describe("the muted pill follows the same heartbeat rules", () => {
  it("goes away when Ace-OS falls silent, even while muted", () => {
    const look = {
      minimized: true,
      state: "listening" as const,
      muted: true,
      at: 1_000,
    };
    expect(miniLook(look, 3_000)).toBe("muted");
    expect(miniLook(look, 4_001)).toBeNull();
  });
});
