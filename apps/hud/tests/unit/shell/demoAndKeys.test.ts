import { describe, expect, it } from "vitest";
import { demoFrom } from "../../../src/renderer/src/core/demo";
import { workspaceForKey } from "../../../src/renderer/src/shell/Workspaces";

describe("?demo= design preview (plan-audit 1.46)", () => {
  it("works in a plain browser with a known state", () => {
    expect(demoFrom("?demo=thinking", false)).toBe("thinking");
    expect(demoFrom("?x=1&demo=sleeping", false)).toBe("sleeping");
  });

  it("never in Ace-OS — there only real signals move the brain", () => {
    expect(demoFrom("?demo=thinking", true)).toBeNull();
  });

  it("an unknown or missing state is no demo", () => {
    expect(demoFrom("?demo=hacked", false)).toBeNull();
    expect(demoFrom("", false)).toBeNull();
  });
});

describe("workspace keys (PLAN §11)", () => {
  it("Ctrl+1…4 choose a workspace", () => {
    expect(["1", "2", "3", "4"].map(workspaceForKey)).toEqual([
      "trading",
      "content",
      "business",
      "system",
    ]);
  });

  it("Ctrl+0 does nothing any more (the star map is gone)", () => {
    expect(workspaceForKey("0")).toBeNull();
    expect(workspaceForKey("5")).toBeNull();
    expect(workspaceForKey("m")).toBeNull();
  });
});
