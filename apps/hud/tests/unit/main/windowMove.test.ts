import { describe, expect, it } from "vitest";
import { moveTarget, WindowPayloads } from "../../../src/main/windowMove";
import { edgeOf } from "../../../src/renderer/src/windows/WindowFrame";

describe("moving an Ace window to the other screen (Noah 2026-09-25)", () => {
  it("the button always goes to the other surface", () => {
    expect(moveTarget("os", true, null)).toBe("side");
    expect(moveTarget("side", true, null)).toBe("os");
  });

  it("dragging against an edge only moves towards where the other screen really is", () => {
    expect(moveTarget("os", true, "left")).toBe("side");
    expect(moveTarget("os", true, "right")).toBeNull();
    expect(moveTarget("side", true, "right")).toBe("os");
    expect(moveTarget("side", true, "left")).toBeNull();
    // a side screen on the right mirrors it
    expect(moveTarget("os", false, "right")).toBe("side");
    expect(moveTarget("os", false, "left")).toBeNull();
  });

  it("re-sends only what the desktop sent, bounded", () => {
    const payloads = new WindowPayloads(2);
    payloads.remember({ id: "news", type: "news", monitor: "os" });
    payloads.remember({ id: "cal", type: "calendar", monitor: "os" });
    payloads.remember({
      id: "news",
      type: "news",
      monitor: "os",
      title: "neu",
    }); // refresh keeps it
    payloads.remember({ id: "jobs", type: "jobs", monitor: "os" }); // the oldest (cal) goes
    payloads.remember(null);
    payloads.remember({ type: "no id" });
    expect(payloads.get("cal")).toBeNull();
    expect(payloads.get("news")?.title).toBe("neu");
    expect(payloads.get("unknown")).toBeNull(); // a page cannot name a window the desktop never sent
  });

  it("a drag that ends at the page edge is recognised", () => {
    const at = (clientX: number) => ({ clientX }) as MouseEvent;
    expect(edgeOf(at(0), 1920)).toBe("left");
    expect(edgeOf(at(1919), 1920)).toBe("right");
    expect(edgeOf(at(800), 1920)).toBeNull();
  });
});
