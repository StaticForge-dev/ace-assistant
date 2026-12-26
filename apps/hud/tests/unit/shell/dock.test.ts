import { describe, expect, it } from "vitest";
import { APPS, RIGHT_DOCK, dockSide } from "../../../src/shared/apps";

describe("two docks (Noah 2026-10-12: one column ran over the status and voice bars)", () => {
  it("puts every app on exactly one side", () => {
    for (const { id } of APPS)
      expect(["left", "right"]).toContain(dockSide(id));
    for (const id of RIGHT_DOCK)
      expect(APPS.some((a) => a.id === id)).toBe(true);
  });

  it("keeps both docks short enough to fit between the bars on a 1080p screen", () => {
    const left = APPS.filter((a) => dockSide(a.id) === "left");
    const right = APPS.filter((a) => dockSide(a.id) === "right");
    // ~64 px per button; 1080 − 108 (status bar + workspaces) − 96 (voice bar) leaves room for 13
    expect(left.length).toBeLessThanOrEqual(10);
    expect(right.length).toBeLessThanOrEqual(10);
  });

  it("keeps Noah's day on the left and Ace's own apps on the right", () => {
    for (const id of ["calendar", "news", "mail", "shop", "trading"] as const)
      expect(dockSide(id)).toBe("left");
    for (const id of ["agents", "jobs", "audit", "system", "setup"] as const)
      expect(dockSide(id)).toBe("right");
  });
});
