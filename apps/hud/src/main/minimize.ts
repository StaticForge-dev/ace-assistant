/**
 * Minimise Ace (Noah 2026-09-19: "ich will ihn ja nicht immer schließen"). The Ace-OS window goes to the
 * taskbar (staying full screen) and the floating side screen hides with it, so both monitors are Noah's
 * again. The overlay stays: subtitles, toasts and approval cards must still reach him. Voice keeps running —
 * Ace still hears "Ace, wach auf" — and waking him brings the Ace-OS back; so does the taskbar icon.
 */

/** The part of Electron's BrowserWindow this needs (a fake in the unit tests). */
export interface AceWindow {
  isDestroyed(): boolean;
  isMinimized(): boolean;
  minimize(): void;
  restore(): void;
  show(): void;
  focus(): void;
  hide(): void;
  showInactive(): void;
  on(event: AceWindowEvent, listener: () => void): void;
}

/**
 * Measured 2026-09-19 (Electron 44, Windows 10): a minimised FULL-SCREEN window comes back with
 * "enter-full-screen" + "focus", never "restore" — so every one of them counts as "back". Leaving full
 * screen before minimising made Windows undo the minimise, so full screen is never touched here.
 */
export type AceWindowEvent =
  "minimize" | "restore" | "enter-full-screen" | "focus";

export type WindowState = "minimize" | "restore";

export function isWindowState(value: unknown): value is WindowState {
  return value === "minimize" || value === "restore";
}

export function controlAce(
  os: AceWindow,
  side: () => AceWindow | undefined,
  occupied: () => boolean = () => true,
): (state: WindowState) => void {
  const alive = (w: AceWindow | undefined): w is AceWindow =>
    w !== undefined && !w.isDestroyed();
  let sideHidden = false;
  // However Ace goes (button, Strg+M, Win+D) the side screen goes with him …
  os.on("minimize", () => {
    const s = side();
    if (!alive(s)) return;
    s.hide();
    sideHidden = true;
  });
  // … and however he comes back (taskbar, Alt+Tab, voice) it floats again.
  const back = () => {
    if (!sideHidden || os.isMinimized()) return;
    sideHidden = false;
    const s = side();
    if (alive(s) && occupied()) s.showInactive(); // an empty side screen stays away (it froze Noah's apps)
  };
  for (const event of ["restore", "enter-full-screen", "focus"] as const)
    os.on(event, back);
  return (state) => {
    if (!alive(os)) return;
    if (state === "minimize") {
      if (!os.isMinimized()) os.minimize();
      return;
    }
    if (os.isMinimized()) os.restore();
    os.show();
    os.focus();
  };
}
