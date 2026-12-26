import { describe, expect, it } from "vitest";
import {
  controlAce,
  isWindowState,
  type AceWindow,
  type AceWindowEvent,
} from "../../../src/main/minimize";

/** Behaves like a full-screen BrowserWindow on Windows: coming back fires "enter-full-screen" + "focus". */
class FakeWindow implements AceWindow {
  minimized = false;
  visible = true;
  destroyed = false;
  calls: string[] = [];
  private listeners = new Map<AceWindowEvent, (() => void)[]>();
  private emit(event: AceWindowEvent) {
    for (const listener of this.listeners.get(event) ?? []) listener();
  }
  isDestroyed = () => this.destroyed;
  isMinimized = () => this.minimized;
  minimize = () => {
    this.calls.push("minimize");
    this.minimized = true;
    this.emit("minimize");
  };
  restore = () => {
    this.calls.push("restore");
    this.minimized = false;
    this.emit("enter-full-screen");
    this.emit("focus");
  };
  show = () => this.calls.push("show");
  focus = () => {
    this.calls.push("focus");
    this.emit("focus");
  };
  hide = () => {
    this.calls.push("hide");
    this.visible = false;
  };
  showInactive = () => {
    this.calls.push("showInactive");
    this.visible = true;
  };
  on = (event: AceWindowEvent, listener: () => void) => {
    this.listeners.set(event, [...(this.listeners.get(event) ?? []), listener]);
  };
}

describe("Ace minimieren", () => {
  it("minimises Ace-OS and hides the floating side screen", () => {
    const os = new FakeWindow();
    const side = new FakeWindow();
    controlAce(os, () => side)("minimize");
    expect(os.calls).toEqual(["minimize"]);
    expect(side.visible).toBe(false);
  });

  it("Win+D or any other minimise hides the side screen too", () => {
    const os = new FakeWindow();
    const side = new FakeWindow();
    controlAce(os, () => side);
    os.minimize(); // not through Ace's button
    expect(side.visible).toBe(false);
  });

  it("the taskbar (Windows restores the full-screen window) brings the side screen back", () => {
    const os = new FakeWindow();
    const side = new FakeWindow();
    controlAce(os, () => side)("minimize");
    os.restore();
    expect(side.visible).toBe(true);
  });

  it("restore from the page shows and focuses Ace again, side screen once", () => {
    const os = new FakeWindow();
    const side = new FakeWindow();
    const control = controlAce(os, () => side);
    control("minimize");
    control("restore");
    expect(os.minimized).toBe(false);
    expect(side.visible).toBe(true);
    expect(side.calls.filter((c) => c === "showInactive")).toHaveLength(1);
  });

  it("focus alone never shows a side screen Ace did not hide", () => {
    const os = new FakeWindow();
    const side = new FakeWindow();
    controlAce(os, () => side);
    os.focus();
    expect(side.calls).toEqual([]);
  });

  it("works without a second monitor and ignores a double minimise", () => {
    const os = new FakeWindow();
    const control = controlAce(os, () => undefined);
    control("minimize");
    control("minimize");
    expect(os.calls.filter((c) => c === "minimize")).toHaveLength(1);
    control("restore");
    expect(os.minimized).toBe(false);
  });

  it("does nothing once the window is gone", () => {
    const os = new FakeWindow();
    os.destroyed = true;
    controlAce(os, () => undefined)("minimize");
    expect(os.calls).toEqual([]);
  });

  it("only accepts the two known states from the renderer", () => {
    expect(isWindowState("minimize")).toBe(true);
    expect(isWindowState("restore")).toBe(true);
    for (const bad of ["close", "", null, 1, { state: "minimize" }])
      expect(isWindowState(bad)).toBe(false);
  });
});

describe("side screen only while something of Ace is on it (Noah 2026-09-25: left screen froze)", () => {
  it("coming back does not bring an EMPTY side screen back", () => {
    const os = new FakeWindow();
    const side = new FakeWindow();
    let occupied = false;
    const control = controlAce(
      os,
      () => side,
      () => occupied,
    );
    control("minimize");
    control("restore");
    expect(side.visible).toBe(false); // nothing of Ace there: stays away
    occupied = true;
    control("minimize");
    control("restore");
    expect(side.visible).toBe(true);
  });
});
