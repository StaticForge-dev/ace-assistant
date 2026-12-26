import { describe, expect, it } from "vitest";
import { GESTURE_WINDOW_MS, toSeen, UserGestures } from "../../../src/main/userGesture";

describe("Codex 18.01/18.02: decisions need Noah's real input", () => {
  it("counts a real press, for that page only, for a short time", () => {
    let now = 1_000;
    const gestures = new UserGestures(() => now);
    expect(gestures.recent(1)).toBe(false); // no input at all: a script alone decides nothing
    gestures.seen(1, { type: "mouseMove" });
    expect(gestures.recent(1)).toBe(false); // moving the mouse is no decision
    gestures.seen(1, { type: "mouseDown" });
    expect(gestures.recent(1)).toBe(true);
    expect(gestures.recent(2)).toBe(false); // another page never borrows the click
    now += GESTURE_WINDOW_MS + 1;
    expect(gestures.recent(1)).toBe(false); // a click long ago approves nothing new
    gestures.forget(1);
    expect(gestures.recent(1)).toBe(false);
  });

  it("one physical click or key press allows exactly one decision (Codex r2/r3)", () => {
    const gestures = new UserGestures(() => 5_000);
    gestures.seen(7, { type: "mouseDown" });
    expect(gestures.take(7)).toBe(true);
    gestures.seen(7, { type: "mouseUp" }); // the same click's release grants nothing new
    expect(gestures.take(7)).toBe(false);
    gestures.seen(7, { type: "rawKeyDown", keyCode: "Enter" });
    gestures.seen(7, { type: "keyDown", keyCode: "Enter" }); // the same press reported twice
    gestures.seen(7, { type: "char", keyCode: "Enter" });
    expect(gestures.take(7)).toBe(true);
    expect(gestures.take(7)).toBe(false);
    gestures.seen(7, { type: "keyDown", keyCode: "Enter", modifiers: ["isAutoRepeat"] }); // held down
    expect(gestures.take(7)).toBe(false);
    gestures.seen(7, { type: "keyUp", keyCode: "Enter" });
    gestures.seen(7, { type: "keyDown", keyCode: "Enter" }); // a new press
    expect(gestures.take(7)).toBe(true);
  });

  it("Shift held for long does not block Enter, and a slow click still counts (Codex r4)", () => {
    let now = 0;
    const gestures = new UserGestures(() => now);
    gestures.seen(3, { type: "rawKeyDown", keyCode: "Shift" });
    now += 5_000;
    gestures.seen(3, { type: "rawKeyDown", keyCode: "Enter" }); // another key: its own press
    expect(gestures.take(3)).toBe(true);
    gestures.seen(3, { type: "mouseDown" });
    now += 3_000; // Noah holds the button longer than the window
    gestures.seen(3, { type: "mouseUp" });
    expect(gestures.take(3)).toBe(true);
    gestures.seen(3, { type: "mouseUp" }); // a release after the grant was used: nothing new
    expect(gestures.take(3)).toBe(false);
  });

  it("works with Electron-shaped events (code/key, repeat in modifiers) — Codex r5", () => {
    let now = 0;
    const gestures = new UserGestures(() => now);
    const ev = (type: string, code: string, modifiers: string[] = []) =>
      toSeen({ type, code, key: code, modifiers });
    gestures.seen(4, ev("rawKeyDown", "ShiftLeft", ["shift"]));
    now += 5_000;
    gestures.seen(4, ev("rawKeyDown", "Enter", ["shift"]));
    expect(gestures.take(4)).toBe(true);
    gestures.seen(4, ev("rawKeyDown", "Enter", ["shift", "isAutoRepeat"]));
    expect(gestures.take(4)).toBe(false);
  });

  it("a key released in another window does not stay held (Codex r6)", () => {
    let now = 0;
    const gestures = new UserGestures(() => now);
    gestures.seen(5, toSeen({ type: "rawKeyDown", code: "Enter" }));
    expect(gestures.take(5)).toBe(true);
    gestures.blurred(5); // Noah switched windows while holding Enter
    now += 5_000;
    gestures.seen(5, toSeen({ type: "rawKeyDown", code: "Enter" }));
    expect(gestures.take(5)).toBe(true);
  });

  it("an approval takes only a mouse/touch press, never a key (Codex 43.02)", () => {
    const gestures = new UserGestures(() => 0);
    gestures.seen(6, toSeen({ type: "rawKeyDown", code: "Space" }));
    expect(gestures.take(6, true)).toBe(false);
    expect(gestures.take(6)).toBe(true); // the key grant still serves a window button
    gestures.seen(6, { type: "mouseDown" });
    expect(gestures.take(6, true)).toBe(true);
    expect(gestures.take(6, true)).toBe(false);
  });
});
