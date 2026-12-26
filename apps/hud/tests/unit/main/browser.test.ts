import { describe, expect, it, vi } from "vitest";
import type { BrowserWindow, WebContentsView } from "electron";
import {
  BrowserViews,
  highlightScript,
  isHttpUrl,
  isPublicWebUrl,
  onSite,
  parseRequest,
  siteOf,
  withTextFragment,
} from "../../../src/main/browser";
import {
  intersects,
  ownsArea,
} from "../../../src/renderer/src/windows/renderers/BrowserView";

const rect = { x: 10, y: 20, w: 300, h: 200 };

describe("browser window: what the renderer may ask for", () => {
  it("takes a normal request", () => {
    expect(
      parseRequest({ id: "w1", url: "https://tagesschau.de/a", rect }),
    ).toEqual({
      id: "w1",
      url: "https://tagesschau.de/a",
      fragment: undefined,
      rect,
    });
  });

  it("refuses everything that is not an http(s) address", () => {
    for (const url of [
      "file:///C:/Windows/System32/drivers/etc/hosts",
      "javascript:alert(1)",
      "data:text/html,<script>x</script>",
      "mailto:noah@example.org",
      "chrome://settings",
      "",
      42,
      `https://x.org/${"a".repeat(5000)}`,
    ]) {
      expect(isHttpUrl(url), String(url)).toBe(false);
      expect(parseRequest({ id: "w1", url, rect })).toBeNull();
    }
  });

  it("follows links on the public web only — never into Noah's machine or network (Codex M8)", () => {
    for (const url of [
      "https://www.tagesschau.de/inland/x.html",
      "http://93.184.216.34/",
      "https://[2606:4700::1111]/",
    ])
      expect(isPublicWebUrl(url), url).toBe(true);
    for (const url of [
      "http://127.0.0.1:8000/api/clip",
      "http://127.1/",
      "http://0x7f000001/",
      "http://2130706433/",
      "http://localhost:8766/",
      "http://ace.localhost/",
      "http://192.168.178.1/",
      "http://10.0.0.5/",
      "http://172.20.1.1/",
      "http://100.101.102.103/", // Tailscale
      "http://169.254.169.254/",
      "http://fritz.box.local/",
      "http://router/",
      "http://[::1]:8766/",
      "http://[fd7a:115c:a1e0::1]/",
      "http://[::ffff:127.0.0.1]/",
      "file:///C:/x",
    ])
      expect(isPublicWebUrl(url), url).toBe(false);
  });

  it("documents only from the released site — a public name may point to 127.0.0.1 (Codex M8)", () => {
    const site = siteOf("https://www.tagesschau.de/inland/x.html");
    expect(site).toBe("tagesschau.de");
    expect(onSite("https://www.tagesschau.de/ausland/y.html", site)).toBe(true);
    expect(onSite("https://tagesschau.de/", site)).toBe(true);
    expect(onSite("https://images.tagesschau.de/a", site)).toBe(true);
    expect(onSite("http://device.attacker.example:8000/api", site)).toBe(false);
    expect(onSite("https://eviltagesschau.de/", site)).toBe(false);
    expect(onSite("http://127.0.0.1:8000/", site)).toBe(false);
    expect(onSite("https://tagesschau.de/", null)).toBe(false);
    expect(siteOf("http://192.168.0.1/")).toBeNull();
  });

  it("treats a missing or collapsed rectangle as 'hide'", () => {
    expect(
      parseRequest({ id: "w1", url: "https://x.org/", rect: null })?.rect,
    ).toBeNull();
    expect(
      parseRequest({
        id: "w1",
        url: "https://x.org/",
        rect: { x: 0, y: 0, w: 0, h: 0 },
      })?.rect,
    ).toBeNull();
  });

  it("refuses rectangles that are not numbers", () => {
    for (const bad of [
      { x: "0", y: 0, w: 10, h: 10 },
      { x: Number.NaN, y: 0, w: 10, h: 10 },
      { x: 0, y: 0, w: Number.POSITIVE_INFINITY, h: 10 },
      { y: 0, w: 10, h: 10 },
    ]) {
      expect(
        parseRequest({ id: "w1", url: "https://x.org/", rect: bad }),
      ).toBeNull();
    }
  });

  it("bounds id and fragment", () => {
    const request = parseRequest({
      id: "x".repeat(300),
      url: "https://x.org/",
      fragment: "y".repeat(900),
      rect,
    });
    expect(request?.id).toHaveLength(128);
    expect(request?.fragment).toHaveLength(500);
  });
});

function fakeHost(): BrowserWindow {
  return {
    isDestroyed: () => false,
    getContentBounds: () => ({ x: 1200, y: 400, width: 800, height: 600 }),
    contentView: { addChildView: vi.fn(), removeChildView: vi.fn() },
  } as unknown as BrowserWindow;
}

function browserFixture() {
  const host = fakeHost();
  const foreign = fakeHost();
  const listeners = new Map<string, (...args: unknown[]) => void>();
  const view = {
    setBackgroundColor: vi.fn(),
    setBounds: vi.fn(),
    webContents: {
      on: (name: string, listener: (...args: unknown[]) => void) =>
        listeners.set(name, listener),
      setWindowOpenHandler: vi.fn(),
      isDestroyed: () => false,
      close: vi.fn(),
      loadURL: vi.fn(() => Promise.resolve()),
      executeJavaScript: vi.fn(() => Promise.resolve(false)),
    },
  };
  const factory = vi.fn(() => view as unknown as WebContentsView);
  const notify = vi.fn();
  const views = new BrowserViews(notify, factory);
  const request = {
    id: "w1",
    url: "https://x.org/",
    fragment: "Ein Satz",
    rect,
  };
  views.authorize(host, { ...request, monitor: "os" });
  return { views, host, foreign, request, view, factory, notify, listeners };
}

describe("browser views: authority stays in main", () => {
  it.each([
    { id: "unknown" },
    { url: "https://other.org/" },
    { fragment: "Andere Stelle" },
    { fragment: undefined },
  ])("refuses an unauthorized source: %j", (change) => {
    const fixture = browserFixture();
    expect(
      fixture.views.apply(fixture.host, { ...fixture.request, ...change }),
    ).toEqual(expect.any(String));
    expect(fixture.factory).not.toHaveBeenCalled();
    expect(fixture.views.openIds).toEqual([]);
  });

  it("binds an unused authorization to its host", () => {
    const { views, host, foreign, request, factory } = browserFixture();
    expect(views.apply(foreign, request)).toEqual(expect.any(String));
    expect(views.close(foreign, request.id)).toEqual(expect.any(String));
    expect(factory).not.toHaveBeenCalled();
    expect(views.apply(host, request)).toBeNull();
    expect(factory).toHaveBeenCalledTimes(1);
  });

  it("clamps bounds to host content coordinates, ignoring screen position", () => {
    const { views, host, request, view } = browserFixture();
    expect(
      views.apply(host, {
        ...request,
        rect: { x: -10, y: -20, w: 1000, h: 900 },
      }),
    ).toBeNull();
    expect(view.setBounds).toHaveBeenLastCalledWith({
      x: 0,
      y: 0,
      width: 800,
      height: 600,
    });
    expect(
      views.apply(host, {
        ...request,
        rect: { x: 790, y: 590, w: 300, h: 200 },
      }),
    ).toBeNull();
    expect(view.setBounds).toHaveBeenLastCalledWith({
      x: 790,
      y: 590,
      width: 10,
      height: 10,
    });
  });

  it("hides rectangles outside the host without creating or closing pages", () => {
    const { views, host, request, view, factory } = browserFixture();
    const outside = { ...request, rect: { x: 900, y: 700, w: 10, h: 10 } };
    expect(views.apply(host, outside)).toBeNull();
    expect(factory).not.toHaveBeenCalled();
    expect(views.apply(host, request)).toBeNull();
    expect(views.apply(host, outside)).toBeNull();
    expect(host.contentView.removeChildView).toHaveBeenCalledWith(view);
    expect(view.webContents.close).not.toHaveBeenCalled();
  });

  it("refuses foreign close and takeover without disturbing the owner", () => {
    const fixture = browserFixture();
    const { views, host, foreign, request, view, factory } = fixture;
    expect(views.apply(host, request)).toBeNull();
    expect(views.apply(foreign, request)).toEqual(expect.any(String));
    expect(views.close(foreign, request.id)).toEqual(expect.any(String));
    expect(factory).toHaveBeenCalledTimes(1);
    expect(view.webContents.close).not.toHaveBeenCalled();
    expect(host.contentView.removeChildView).not.toHaveBeenCalled();
    expect(views.openIds).toEqual(["w1"]);
    expect(views.apply(host, request)).toBeNull();
  });

  it("closing drops the page but a restore (minimise, workspace) shows the same source again", () => {
    const { views, host, request, view, factory } = browserFixture();
    expect(views.apply(host, request)).toBeNull();
    expect(views.close(host, request.id)).toBeNull();
    expect(view.webContents.close).toHaveBeenCalledTimes(1);
    expect(views.openIds).toEqual([]);
    expect(views.apply(host, request)).toBeNull(); // the frame mounted again
    expect(factory).toHaveBeenCalledTimes(2);
    expect(
      views.apply(host, { ...request, url: "https://evil.example/" }),
    ).toEqual(expect.any(String)); // still only what the desktop sent
  });

  it("keeps only the newest authorizations", () => {
    const { views, host, request } = browserFixture();
    for (let i = 0; i < 60; i++)
      views.authorize(host, { id: `w-${i}`, url: request.url, monitor: "os" });
    expect(views.apply(host, { ...request, id: "w-0" })).toEqual(
      expect.any(String),
    );
    expect(
      views.apply(host, { ...request, id: "w-59", fragment: undefined }),
    ).toBeNull();
  });

  it("reports main-frame navigation without changing the authorized source", () => {
    const { views, host, request, listeners, notify, view } = browserFixture();
    expect(views.apply(host, request)).toBeNull();
    const url = "https://other.org/article";
    listeners.get("did-navigate")?.({}, url);
    expect(notify).toHaveBeenLastCalledWith({
      kind: "browser",
      payload: { id: request.id, status: "navigated", url },
    });
    listeners.get("did-navigate-in-page")?.({}, `${url}#passage`, true);
    expect(notify).toHaveBeenLastCalledWith({
      kind: "browser",
      payload: { id: request.id, status: "navigated", url: `${url}#passage` },
    });
    notify.mockClear();
    listeners.get("did-navigate-in-page")?.({}, "https://frame.org/", false);
    expect(notify).not.toHaveBeenCalled();
    expect(views.apply(host, request)).toBeNull();
    expect(view.webContents.loadURL).toHaveBeenCalledTimes(1);
  });
});

describe("marking the passage", () => {
  it("puts the text fragment on the url and replaces an existing hash", () => {
    expect(withTextFragment("https://x.org/a", "Ein Satz")).toBe(
      "https://x.org/a#:~:text=Ein%20Satz",
    );
    expect(withTextFragment("https://x.org/a#weg", "Satz")).toBe(
      "https://x.org/a#:~:text=Satz",
    );
    expect(withTextFragment("https://x.org/a")).toBe("https://x.org/a");
  });

  it("never lets the needle become code", () => {
    const script = highlightScript('"); alert(1); ("');
    expect(script).toContain(JSON.stringify('"); alert(1); ("'));
    expect(script).not.toContain('alert(1); ("');
    expect(() => new Function(`return ${script}`)).not.toThrow(); // parses, never runs
  });
});

describe("occlusion: the page hides when something covers it", () => {
  const frame = {
    contains: (el: unknown) => el === "self",
  } as unknown as Element;
  const el = {
    closest: () => frame,
  } as unknown as Element;
  const box = { left: 0, top: 0, right: 100, bottom: 100 };

  it("finds a small cover between all five probes", () => {
    expect(intersects(box, { left: 20, top: 10, right: 30, bottom: 20 })).toBe(
      true,
    );
    expect(intersects({ left: 20, top: 10, right: 30, bottom: 20 }, box)).toBe(
      true,
    );
  });

  it("ignores touching edges, disjoint and empty rectangles", () => {
    for (const other of [
      { left: 100, top: 10, right: 120, bottom: 20 },
      { left: 10, top: 100, right: 20, bottom: 120 },
      { left: -20, top: 10, right: -10, bottom: 20 },
      { left: 20, top: 20, right: 20, bottom: 40 },
      { left: 20, top: 20, right: 40, bottom: 20 },
    ]) {
      expect(intersects(box, other)).toBe(false);
      expect(intersects(other, box)).toBe(false);
    }
  });

  it("shows the page while every probe point belongs to this window", () => {
    expect(ownsArea(el, () => "self" as unknown as Element, box)).toBe(true);
  });

  it("hides as soon as one point belongs to another window", () => {
    let calls = 0;
    const at = () =>
      ++calls === 3
        ? ("other" as unknown as Element)
        : ("self" as unknown as Element);
    expect(ownsArea(el, at, box)).toBe(false);
  });

  it("hides when nothing is hit at all (window off screen)", () => {
    expect(ownsArea(el, () => null, box)).toBe(false);
  });
});
