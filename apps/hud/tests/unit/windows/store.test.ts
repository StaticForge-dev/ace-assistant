import { describe, expect, it } from "vitest";
import {
  createWindowStore,
  focusedWindowId,
  MAX_WINDOWS,
  minimizedWindows,
  visibleWindows,
} from "../../../src/renderer/src/windows/store";
import { LIMITS } from "../../../src/renderer/src/windows/schemas";
import { baseWindow, VALID_DATA } from "./fixtures";

function win(id: string, extra: Record<string, unknown> = {}) {
  return {
    ...baseWindow("list", VALID_DATA.list!),
    id,
    title: `Fenster ${id}`,
    ...extra,
  };
}

describe("window store", () => {
  it("opens a valid window, focuses it and returns null", () => {
    const store = createWindowStore("trading");
    expect(store.getState().openWindow(win("a"))).toBeNull();
    const s = store.getState();
    expect(s.windows).toHaveLength(1);
    expect(focusedWindowId(s)).toBe("a");
    expect(visibleWindows(s).map((w) => w.window.id)).toEqual(["a"]);
  });

  it("replaces a window with the same id instead of duplicating, and raises it", () => {
    const store = createWindowStore("trading");
    const { openWindow } = store.getState();
    openWindow(win("a"));
    openWindow(win("b"));
    openWindow(win("a", { title: "Neu" }));
    const s = store.getState();
    expect(s.windows).toHaveLength(2);
    const a = s.windows.find((w) => w.window.id === "a")!;
    expect(a.window.title).toBe("Neu");
    expect(a.z).toBe(s.zTop);
    expect(focusedWindowId(s)).toBe("a");
  });

  it("invalid input returns the error text and opens an error window", () => {
    const store = createWindowStore("business");
    const text = store
      .getState()
      .openWindow({ id: "x", type: "table", title: "Kaputt" });
    expect(text).toMatch(/konnte nicht geöffnet werden/);
    const s = store.getState();
    expect(s.windows).toHaveLength(1);
    expect(s.windows[0]!.isError).toBe(true);
    expect(s.windows[0]!.window.workspace).toBe("business");
    expect(s.lastError).toBe(text);
    expect(focusedWindowId(s)).toBe("fehler:x");
  });

  it("focus raises z-order; close moves focus to the next top window", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    st().openWindow(win("a"));
    st().openWindow(win("b"));
    st().openWindow(win("c"));
    st().focusWindow("a");
    const order = [...visibleWindows(st())]
      .sort((x, y) => x.z - y.z)
      .map((w) => w.window.id);
    expect(order).toEqual(["b", "c", "a"]);
    expect(focusedWindowId(st())).toBe("a");
    st().closeWindow("a");
    expect(st().windows.map((w) => w.window.id)).toEqual(["b", "c"]);
    expect(focusedWindowId(st())).toBe("c");
    st().closeWindow("nope");
    expect(st().windows).toHaveLength(2);
  });

  it("filters by workspace and keeps focus per workspace", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    st().openWindow(win("t1"));
    st().openWindow(win("c1", { workspace: "content" }));
    expect(visibleWindows(st()).map((w) => w.window.id)).toEqual(["t1"]);
    st().setWorkspace("content");
    expect(visibleWindows(st()).map((w) => w.window.id)).toEqual(["c1"]);
    expect(focusedWindowId(st())).toBe("c1");
    st().setWorkspace("system");
    expect(visibleWindows(st())).toHaveLength(0);
    expect(focusedWindowId(st())).toBeNull();
    st().setWorkspace("trading");
    expect(focusedWindowId(st())).toBe("t1");
  });

  it("shows only monitor os windows in the layer", () => {
    const store = createWindowStore("trading");
    store.getState().openWindow(win("o", { monitor: "overlay" }));
    expect(store.getState().windows).toHaveLength(1);
    expect(visibleWindows(store.getState())).toHaveLength(0);
  });

  it("minimises and restores", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    st().openWindow(win("a"));
    st().openWindow(win("b"));
    st().minimizeWindow("b");
    expect(visibleWindows(st()).map((w) => w.window.id)).toEqual(["a"]);
    expect(minimizedWindows(st()).map((w) => w.window.id)).toEqual(["b"]);
    expect(focusedWindowId(st())).toBe("a");
    st().restoreWindow("b");
    expect(minimizedWindows(st())).toHaveLength(0);
    expect(focusedWindowId(st())).toBe("b");
  });

  it("re-opening a minimised window restores it", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    st().openWindow(win("a"));
    st().minimizeWindow("a");
    st().openWindow(win("a"));
    expect(visibleWindows(st())).toHaveLength(1);
  });

  it("bounds the number of open windows", () => {
    const store = createWindowStore("trading");
    for (let i = 0; i < MAX_WINDOWS + 5; i++)
      store.getState().openWindow(win(`w${i}`));
    expect(store.getState().windows).toHaveLength(MAX_WINDOWS);
    expect(focusedWindowId(store.getState())).toBe(`w${MAX_WINDOWS + 4}`);
  });

  it("appendLog validates and keeps the buffer bounded", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    st().openWindow(baseWindow("log", { lines: [] }, { id: "log" }));
    const line = (n: number) => ({
      ts: "2026-09-17T10:00:00Z",
      level: "info",
      text: `Zeile ${n}`,
    });
    for (let batch = 0; batch < 3; batch++) {
      const lines = Array.from({ length: 600 }, (_, i) =>
        line(batch * 600 + i),
      );
      expect(st().appendLog("log", lines)).toBe(true);
    }
    const w = st().windows[0]!.window;
    if (w.type !== "log") throw new Error("expected log window");
    expect(w.data.lines).toHaveLength(LIMITS.logLines);
    expect(w.data.lines.at(-1)!.text).toBe("Zeile 1799");
    expect(st().appendLog("log", [{ ts: "x", level: "info", text: "y" }])).toBe(
      false,
    );
    expect(st().appendLog("missing", [line(1)])).toBe(false);
  });
});

describe("live window updates (window.update)", () => {
  it("changes an open window in place — no focus, no un-minimise, same screen", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    st().openWindow(win("app-agents"));
    st().openWindow(win("other"));
    st().minimizeWindow("app-agents");
    const zBefore = st().windows.find((w) => w.window.id === "app-agents")!.z;
    expect(
      st().updateWindow(win("app-agents", { title: "Neu", monitor: "side" })),
    ).toBe(true);
    const updated = st().windows.find((w) => w.window.id === "app-agents")!;
    expect(updated.window.title).toBe("Neu");
    expect(updated.window.monitor).toBe("os"); // keeps where Noah put it
    expect(updated.minimized).toBe(true);
    expect(updated.z).toBe(zBefore);
    expect(st().focused.trading).toBe("other");
  });

  it("never reopens a closed window and never shows an error window", () => {
    const store = createWindowStore("trading");
    const st = () => store.getState();
    expect(st().updateWindow(win("app-agents"))).toBe(false);
    expect(st().windows).toEqual([]);
    st().openWindow(win("app-agents"));
    expect(st().updateWindow({ id: "app-agents", type: "list" })).toBe(false);
    expect(st().windows).toHaveLength(1);
    expect(st().windows[0]!.isError).toBe(false);
  });
});
