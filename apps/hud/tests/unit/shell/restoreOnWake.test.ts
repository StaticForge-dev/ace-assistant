import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  restoreOnWake,
  wokeUp,
} from "../../../src/renderer/src/shell/restoreOnWake";
import { useVoice } from "../../../src/renderer/src/state/voice";

describe("waking Ace brings a minimised Ace-OS back (Codex review 2026-10-01)", () => {
  const restore = vi.fn();

  beforeEach(() => {
    restore.mockReset();
    (globalThis as { window?: unknown }).window = { ace: { restore } };
    useVoice.setState({ state: "sleeping" });
  });

  afterEach(() => {
    delete (globalThis as { window?: unknown }).window;
  });

  it("only a change from not awake to awake counts", () => {
    expect(wokeUp("sleeping", "listening")).toBe(true);
    expect(wokeUp("offline", "thinking")).toBe(true);
    expect(wokeUp("listening", "thinking")).toBe(false); // still awake
    expect(wokeUp("speaking", "sleeping")).toBe(false);
  });

  it("restores once on waking, never on level updates or inside awake", () => {
    const stop = restoreOnWake();
    useVoice.getState().set({ state: "listening" });
    useVoice.getState().set({ level: 0.4 });
    useVoice.getState().set({ state: "speaking" });
    expect(restore).toHaveBeenCalledTimes(1);
    useVoice.getState().set({ state: "sleeping" });
    useVoice.getState().set({ state: "listening" });
    expect(restore).toHaveBeenCalledTimes(2);
    stop();
    useVoice.getState().set({ state: "sleeping" });
    useVoice.getState().set({ state: "listening" });
    expect(restore).toHaveBeenCalledTimes(2); // unsubscribed
  });
});
