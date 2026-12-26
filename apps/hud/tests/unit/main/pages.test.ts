import { describe, expect, it } from "vitest";
import { isOwnView, samePage } from "../../../src/main/pages";

const own = "file:///C:/Ace2.0-public/apps/hud/out/renderer/index.html";

describe("only Ace's own page gets the privileged API", () => {
  it("accepts the packaged page, with query and different casing", () => {
    expect(samePage(own, own)).toBe(true);
    expect(samePage(`${own}?view=side`, own)).toBe(true);
    expect(
      samePage("file:///c:/ace2.0-public/apps/hud/out/renderer/index.html", own),
    ).toBe(true);
    expect(samePage(`${own}#x`, own)).toBe(true);
  });

  it("refuses look-alike paths, other protocols and nonsense", () => {
    expect(samePage("file:///C:/woanders/renderer/index.html", own)).toBe(
      false,
    );
    expect(samePage(`${own}.evil`, own)).toBe(false);
    expect(samePage("file:///C:/Ace2.0-public/apps/hud/out/renderer/", own)).toBe(
      false,
    );
    expect(samePage("https://evil.example/renderer/index.html", own)).toBe(
      false,
    );
    expect(samePage("file://", own)).toBe(false);
    expect(samePage("nicht-mal-eine-url", own)).toBe(false);
  });

  it("dev server: same origin and path only", () => {
    const dev = "http://localhost:5173/";
    expect(samePage("http://localhost:5173/?view=os", dev)).toBe(true);
    expect(samePage("http://localhost:5173/evil.html", dev)).toBe(false);
    expect(samePage("http://localhost:5174/", dev)).toBe(false);
  });
});

describe("ownPageUrl", () => {
  it("an empty ELECTRON_RENDERER_URL is not a dev server", async () => {
    // the e2e launcher passes ELECTRON_RENDERER_URL="" — the packaged file page must still match
    const { ownPageUrl } = await import("../../../src/main/pages");
    expect(ownPageUrl("C:/Ace2.0-public/apps/hud/out/main")).toMatch(
      /renderer\/index\.html$/,
    );
  });
});

describe("a privilege meant for Ace-OS checks the view too", () => {
  it("accepts only the one exact view of our own page", () => {
    expect(isOwnView(`${own}?view=os`, "os", own)).toBe(true);
    expect(isOwnView(`${own}?view=overlay`, "os", own)).toBe(false);
    expect(isOwnView(`${own}?view=side`, "os", own)).toBe(false);
    expect(isOwnView(own, "os", own)).toBe(false); // no view named
    expect(isOwnView(`${own}?view=os&view=overlay`, "os", own)).toBe(false);
    expect(
      isOwnView("file:///C:/woanders/renderer/index.html?view=os", "os", own),
    ).toBe(false);
    expect(isOwnView("not a url", "os", own)).toBe(false);
  });
});
