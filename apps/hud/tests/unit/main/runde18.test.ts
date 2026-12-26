/**
 * Codex gap round 18 (HUD), the parts built 2026-11-28: screens that change (18.07), one lifecycle with a
 * bounded crash reload (18.08), the window inventory (18.12/18.14), browser releases that end with the
 * window (18.12) and media paths that never touch a share (18.20).
 */
import { mkdirSync, mkdtempSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import type { BrowserWindow, WebContentsView } from "electron";
import {
  CrashBudget,
  debounce,
  deskOf,
  planSide,
  sameRect,
} from "../../../src/main/screens";
import { surfaceOf, WindowPayloads } from "../../../src/main/windowMove";
import { leadsToNetwork, MediaLinks } from "../../../src/main/media";
import { BrowserViews } from "../../../src/main/browser";

const rect = (x: number, y = 0, width = 1920, height = 1080) => ({
  x,
  y,
  width,
  height,
});
const display = (id: number, x: number) => ({
  id,
  bounds: rect(x),
  workArea: rect(x, 0, 1920, 1040),
});

describe("18.07 screens that change while Ace runs", () => {
  it("main = Windows' primary, side = the first other monitor", () => {
    const desk = deskOf([display(1, 0), display(2, -1080)], 1);
    expect(desk.main?.id).toBe(1);
    expect(desk.side?.id).toBe(2);
    expect(deskOf([display(1, 0)], 1).side).toBeNull();
    expect(deskOf([display(1, 0), display(2, -1080)], 2).side?.id).toBe(1);
  });

  it("plans the side screen: create, fit, remove, nothing", () => {
    const side = display(2, -1080);
    expect(planSide(false, null, side, true)).toEqual({
      do: "create",
      display: side,
    });
    expect(planSide(true, side.bounds, side, true)).toEqual({ do: "none" });
    expect(planSide(true, rect(-1920), side, true)).toEqual({
      do: "move",
      bounds: side.bounds,
    });
    expect(planSide(true, side.bounds, null, true)).toEqual({ do: "remove" });
    expect(planSide(false, null, null, true)).toEqual({ do: "none" });
    // switched off (tests, ACE_NO_SIDE): never created, an existing one goes
    expect(planSide(false, null, side, false)).toEqual({ do: "none" });
    expect(sameRect(rect(0), rect(0))).toBe(true);
    expect(sameRect(rect(0), rect(1))).toBe(false);
  });

  it("a burst of display events acts once, after it is quiet", () => {
    vi.useFakeTimers();
    const run = vi.fn();
    const later = debounce(run, 2_000);
    later();
    vi.advanceTimersByTime(1_500);
    later(); // the monitor came back within the flicker: still one look at the end
    vi.advanceTimersByTime(1_999);
    expect(run).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(run).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });
});

describe("18.08 a crashed page is reloaded, never in a loop", () => {
  it("at most 3 reloads a minute per page", () => {
    let now = 0;
    const budget = new CrashBudget(3, 60_000, () => now);
    expect([1, 2, 3].map(() => budget.allow("os"))).toEqual([true, true, true]);
    expect(budget.allow("os")).toBe(false);
    expect(budget.allow("overlay")).toBe(true); // each page has its own budget
    now = 60_001;
    expect(budget.allow("os")).toBe(true);
  });
});

describe("18.12/18.14 the open windows", () => {
  it("only an open window on the page's own surface can be closed or moved", () => {
    const open = new WindowPayloads();
    open.remember({ id: "news", type: "news", monitor: "os" });
    open.remember({ id: "chart", type: "chart", monitor: "side" });
    expect(surfaceOf(open.get("news")!)).toBe("os");
    expect(surfaceOf({ monitor: "weird" })).toBe("os");
    expect(open.close("chart", "os")).toBe("elsewhere"); // Ace-OS cannot close the side screen's window
    expect(open.get("chart")).not.toBeNull();
    expect(open.close("news", "os")).toBe("closed");
    expect(open.get("news")).toBeNull(); // a closed window can no longer be moved
    expect(open.close("news", "os")).toBe("unknown");
    expect(open.openOn("side").map((p) => p.id)).toEqual(["chart"]);
  });

  it("a live update refreshes an open window on its screen, and never reopens a closed one", () => {
    const open = new WindowPayloads();
    open.remember({ id: "jobs", type: "list", monitor: "side", title: "a" });
    expect(
      open.refresh({ id: "jobs", type: "list", monitor: "os", title: "b" }),
    ).toBe(true);
    expect(open.get("jobs")).toMatchObject({ title: "b", monitor: "side" });
    open.close("jobs", "side");
    expect(open.refresh({ id: "jobs", type: "list", title: "c" })).toBe(false);
    expect(open.get("jobs")).toBeNull();
    expect(open.refresh(null)).toBe(false);
  });
});

function browserFixture() {
  const host = {
    isDestroyed: () => false,
    getContentBounds: () => ({ x: 0, y: 0, width: 800, height: 600 }),
    contentView: { addChildView: vi.fn(), removeChildView: vi.fn() },
  } as unknown as BrowserWindow;
  const close = vi.fn();
  const factory = vi.fn(
    () =>
      ({
        setBackgroundColor: vi.fn(),
        setBounds: vi.fn(),
        webContents: {
          id: 99,
          on: vi.fn(),
          setWindowOpenHandler: vi.fn(),
          isDestroyed: () => false,
          close,
          loadURL: vi.fn(() => Promise.resolve()),
          executeJavaScript: vi.fn(() => Promise.resolve(false)),
        },
      }) as unknown as WebContentsView,
  );
  const views = new BrowserViews(vi.fn(), factory);
  const request = {
    id: "src",
    url: "https://x.org/",
    rect: { x: 0, y: 0, w: 100, h: 100 },
  };
  views.authorize(host, { id: "src", url: "https://x.org/", monitor: "os" });
  return { views, host, close, request };
}

describe("18.12 a browser release ends with its window", () => {
  it("close only hides (minimise), revoke ends the release", () => {
    const { views, host, close, request } = browserFixture();
    expect(views.apply(host, request)).toBeNull();
    expect(views.close(host, "src")).toBeNull();
    expect(views.apply(host, request)).toBeNull(); // restore after minimise: same source again
    views.revoke("src");
    expect(close).toHaveBeenCalledTimes(2);
    expect(views.apply(host, request)).toMatch(/nicht freigegeben/);
  });

  it("a host window that goes takes its pages and releases with it", () => {
    const { views, host, request } = browserFixture();
    expect(views.apply(host, request)).toBeNull();
    views.forgetWindow(host);
    expect(views.openIds).toEqual([]);
    expect(views.apply(host, request)).toMatch(/nicht freigegeben/);
  });
});

describe("18.20 media paths never touch a share", () => {
  const dir = mkdtempSync(join(tmpdir(), "ace-r18-"));
  const real = join(dir, "real");
  mkdirSync(real);
  writeFileSync(join(real, "a.mp4"), "mp4");
  const local = async () => true;

  it("a plain local path and a junction to a local folder are fine", async () => {
    expect(await leadsToNetwork(join(real, "a.mp4"), local)).toBe(false);
    const via = join(dir, "via");
    symlinkSync(real, via, "junction");
    expect(await leadsToNetwork(join(via, "a.mp4"), local)).toBe(false);
  });

  it("a network drive, a UNC path, a missing part and a link loop are refused", async () => {
    expect(await leadsToNetwork(join(real, "a.mp4"), async () => false)).toBe(
      true,
    );
    expect(await leadsToNetwork("\\\\server\\share\\a.mp4", local)).toBe(true);
    expect(await leadsToNetwork(join(dir, "missing", "a.mp4"), local)).toBe(
      true,
    );
    const a = join(dir, "loop-a");
    const b = join(dir, "loop-b");
    symlinkSync(b, a, "junction");
    symlinkSync(a, b, "junction");
    expect(await leadsToNetwork(join(a, "x.mp4"), local)).toBe(true);
  });

  it("the media link is not served when the drive is not a local one", async () => {
    const links = new MediaLinks(200, async () => false);
    const out = links.rewrite({
      id: "m",
      type: "media",
      data: {
        items: [
          { id: "c", kind: "video", title: "Clip", file: join(real, "a.mp4") },
        ],
      },
    }) as { data: { items: { src: string }[] } };
    const src = out.data.items[0]!.src;
    const answer = await links.respond(new Request(src));
    expect(answer.status).toBe(404);
    const ok = new MediaLinks(200, local);
    const shown = ok.rewrite({
      id: "m",
      type: "media",
      data: {
        items: [
          { id: "c", kind: "video", title: "Clip", file: join(real, "a.mp4") },
        ],
      },
    }) as { data: { items: { src: string }[] } };
    expect(
      (await ok.respond(new Request(shown.data.items[0]!.src))).status,
    ).toBe(200);
  });
});
