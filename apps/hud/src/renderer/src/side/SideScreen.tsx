/**
 * The second monitor (PLAN §11, Noah 2026-09-17). Two modes:
 *  - float (default): transparent. Ace's windows hover, slightly see-through, above Noah's own apps
 *    (Spotify …) — clicks go through except while the pointer is over one of Ace's windows.
 *  - full: Ace took the screen over (only after Noah agreed) — opaque ground, normal clicking.
 * No core, no dock, no status bar: this screen is for content. By default Ace opens windows on the main
 * screen; one lands here only when Noah asked for it ("links").
 */
import "../theme/tokens.css";
import "../shell/shell.css";
import { useEffect, useRef } from "react";
import { Toasts } from "../overlay/Overlay";
import { useSide } from "../state/side";
import { useAceEvents } from "../state/useAceEvents";
import { openAceWindow } from "../windows/open";
import { runWindowAction } from "../windows/runAction";
import { WindowLayer } from "../windows/WindowLayer";
import { useWindowStore } from "../windows/store";

export function SideScreen() {
  useAceEvents(openAceWindow);
  const mode = useSide((s) => s.mode);
  const interactive = useRef(false);
  const hasWindows = useWindowStore((s) =>
    s.windows.some((w) => w.window.monitor === "side"), // minimized too: its restore tray lives here (Codex 43.09)
  );
  const occupied = mode === "full" || hasWindows;

  useEffect(() => {
    window.ace?.setSideOccupied(occupied);
  }, [occupied]);

  const setInteractive = (on: boolean) => {
    if (interactive.current === on) return;
    interactive.current = on;
    window.ace?.setOverlayInteractive(on);
  };

  // Ace takes the screen over: it is his now, so it keeps the clicks without hovering.
  useEffect(() => {
    if (mode === "full") setInteractive(true);
    else setInteractive(false);
  }, [mode]);

  return (
    <main className={`side side--${mode}`} data-view="side" data-mode={mode}>
      <div
        className="side__windows"
        onPointerEnter={() => mode === "float" && setInteractive(true)}
        onPointerLeave={() => mode === "float" && setInteractive(false)}
      >
        <WindowLayer monitor="side" onAction={runWindowAction} />
      </div>
      <Toasts />
    </main>
  );
}
