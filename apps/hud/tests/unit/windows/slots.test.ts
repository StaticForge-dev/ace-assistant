import { describe, expect, it } from "vitest";
import {
  loadSlot,
  saveSlot,
  SLOT_STORAGE_KEY,
  type StorageLike,
} from "../../../src/renderer/src/windows/layout";

function memory(): StorageLike & { data: Map<string, string> } {
  const data = new Map<string, string>();
  return {
    data,
    getItem: (k) => data.get(k) ?? null,
    setItem: (k, v) => void data.set(k, v),
  };
}

const rect = { x: 10, y: 20, w: 400, h: 300 };

describe("saved layouts (PLAN §11 „Layouts speichern“)", () => {
  it("keeps only app windows, per workspace and slot", () => {
    const storage = memory();
    const saved = saveSlot(storage, "trading", 1, [
      { id: "app-trading", rect },
      { id: "app-makro", rect: { ...rect, x: 500 } },
      { id: "news-story-1", rect }, // a sentence's window: never reopened
    ]);
    expect(saved).toBe(2);
    expect(loadSlot(storage, "trading", 1)?.windows.map((w) => w.id)).toEqual([
      "app-trading",
      "app-makro",
    ]);
    expect(loadSlot(storage, "trading", 2)).toBeNull();
    expect(loadSlot(storage, "content", 1)).toBeNull();
  });

  it("re-validates what it reads — a hand-edited storage never smuggles in other ids or bad rects", () => {
    const storage = memory();
    storage.setItem(
      SLOT_STORAGE_KEY,
      JSON.stringify({
        trading: {
          "1": {
            savedAt: "x",
            windows: [
              { id: "app-trading", rect },
              { id: "javascript:alert(1)", rect },
              { id: "app-x", rect: { x: "1" } },
            ],
          },
        },
      }),
    );
    expect(loadSlot(storage, "trading", 1)?.windows.map((w) => w.id)).toEqual([
      "app-trading",
    ]);
    storage.setItem(SLOT_STORAGE_KEY, "kaputt");
    expect(loadSlot(storage, "trading", 1)).toBeNull();
  });

  it("works without storage and when storage refuses", () => {
    expect(saveSlot(null, "trading", 1, [{ id: "app-trading", rect }])).toBe(0);
    const full: StorageLike = {
      getItem: () => null,
      setItem: () => {
        throw new Error("voll");
      },
    };
    expect(saveSlot(full, "trading", 1, [{ id: "app-trading", rect }])).toBe(0);
  });

  it("never fakes a save or crashes on odd storage, and an empty save keeps the old slot (Codex)", () => {
    const storage = memory();
    storage.setItem(SLOT_STORAGE_KEY, "[]");
    expect(saveSlot(storage, "trading", 1, [{ id: "app-trading", rect }])).toBe(
      1,
    );
    expect(loadSlot(storage, "trading", 1)?.windows).toHaveLength(1); // really saved
    expect(saveSlot(storage, "trading", 1, [{ id: "news-1", rect }])).toBe(0);
    expect(loadSlot(storage, "trading", 1)?.windows).toHaveLength(1); // old slot kept
    storage.setItem(
      SLOT_STORAGE_KEY,
      JSON.stringify({
        trading: { "1": { savedAt: { toString: null }, windows: [] } },
      }),
    );
    expect(loadSlot(storage, "trading", 1)).toEqual({
      savedAt: "",
      windows: [],
    });
  });
});
