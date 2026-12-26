import { useEffect } from "react";
import { parseStatus, useHud } from "./hud";
import { useMini } from "./mini";
import { toggleMute } from "./voice";
import { useOverlay } from "./overlay";
import { useGalaxy } from "./galaxy";
import { asSideMode, useSide } from "./side";
import { windowStore } from "../windows/store";

type Listener = (payload: unknown) => void;

export const GALAXY_DEBOUNCE_MS = 1_500;
let galaxyTimer: ReturnType<typeof setTimeout> | null = null;

/** Many writes in a row → ONE redraw shortly after the first (Codex: a flood never floods the bridge). */
export function refreshGalaxySoon(): void {
  if (galaxyTimer !== null) return;
  galaxyTimer = setTimeout(() => {
    galaxyTimer = null;
    void window.ace?.brainGraph();
  }, GALAXY_DEBOUNCE_MS);
}

/** Routes events from the main process (desktop bridge, system sampler) into the stores. */
export function applyAceEvent(
  kind: string,
  payload: unknown,
  onWindow?: Listener,
): void {
  const p = (payload ?? {}) as Record<string, unknown>;
  switch (kind) {
    case "system":
      useHud.getState().set({
        cpu: typeof p.cpu === "number" ? p.cpu : null,
        ram: typeof p.ram === "number" ? p.ram : null,
        ramTotalGb: typeof p.ramTotalGb === "number" ? p.ramTotalGb : null,
      });
      break;
    case "bridge":
      useHud.getState().set({
        desktop: {
          connected: p.connected === true,
          reason:
            typeof p.reason === "string"
              ? p.reason
              : p.connected === true
                ? ""
                : "getrennt",
        },
      });
      break;
    case "window":
      onWindow?.(payload);
      break;
    case "brain.graph": // Noah's Brain as the background galaxy (shape only, validated in galaxyData.ts)
      useGalaxy.getState().accept(payload);
      break;
    case "brain.focus": // the notes Ace reads right now: they light up and send signals
      useGalaxy.getState().focusOn(payload);
      break;
    case "brain.changed": // Ace just wrote into the Brain: fetch the galaxy now, the new star lights up
      refreshGalaxySoon();
      break;
    case "status": {
      const status = parseStatus(payload);
      if (status) useHud.getState().set({ status });
      break;
    }
    case "window.update": // live refresh of an open window — never opens or focuses one
      windowStore.getState().updateWindow(payload);
      break;
    case "voice":
      if (typeof p.text === "string")
        useOverlay
          .getState()
          .showSubtitle(p.type === "transcript" ? "noah" : "ace", p.text);
      break;
    case "side.mode": {
      const mode = asSideMode(p.mode);
      if (mode) useSide.getState().setMode(mode);
      break;
    }
    case "toast":
      useOverlay.getState().pushToast(p.tone, p.text);
      break;
    case "approval":
      useOverlay.getState().addApproval(payload);
      break;
    case "approval.closed":
      useOverlay.getState().closeApproval(p.id);
      break;
    case "os.state":
      if (typeof p.minimized === "boolean")
        useHud.getState().set({ minimized: p.minimized });
      useMini.getState().apply(kind, payload);
      break;
    case "voice.status":
      useMini.getState().apply(kind, payload);
      break;
    case "mic.toggle": // Strg+Alt+M, registered globally by main — works while Ace-OS is minimised
      toggleMute();
      break;
  }
}

export function useAceEvents(onWindow?: Listener): void {
  useEffect(() => {
    if (!window.ace) return;
    return window.ace.onEvent((event) =>
      applyAceEvent(event.kind, event.payload, onWindow),
    );
  }, [onWindow]);
}
