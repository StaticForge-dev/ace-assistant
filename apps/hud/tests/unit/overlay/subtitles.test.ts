import { describe, expect, it } from "vitest";
import {
  SUBTITLES_KEY,
  storedSubtitles,
  useSubtitles,
} from "../../../src/renderer/src/state/subtitles";

function memory(initial: Record<string, string> = {}) {
  const data = { ...initial };
  return {
    data,
    getItem: (k: string) => data[k] ?? null,
    setItem: (k: string, v: string) => {
      data[k] = v;
    },
  };
}

describe("subtitles (Noah 2026-09-21: off unless turned on)", () => {
  it("are off when nothing is stored", () => {
    expect(storedSubtitles(memory())).toBe(false);
    expect(storedSubtitles(null)).toBe(false);
  });

  it("stay on once Noah turned them on", () => {
    expect(storedSubtitles(memory({ [SUBTITLES_KEY]: "on" }))).toBe(true);
    expect(storedSubtitles(memory({ [SUBTITLES_KEY]: "off" }))).toBe(false);
  });

  it("switching remembers the choice", () => {
    const storage = memory();
    useSubtitles.getState().setOn(true, storage);
    expect(useSubtitles.getState().on).toBe(true);
    expect(storage.data[SUBTITLES_KEY]).toBe("on");
    useSubtitles.getState().setOn(false, storage);
    expect(storage.data[SUBTITLES_KEY]).toBe("off");
  });
});
