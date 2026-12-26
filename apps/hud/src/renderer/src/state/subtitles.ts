import { create } from "zustand";

/**
 * Subtitles in the overlay: OFF unless Noah turns them on (2026-09-21: "grundsätzlich aus"). The choice is kept
 * in localStorage; Ace-OS and the overlay are separate windows of the same origin, so the `storage` event carries
 * a switch made in one window to the other.
 */
export const SUBTITLES_KEY = "ace.subtitles";

type Store = Pick<Storage, "getItem" | "setItem">;

function safeStorage(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

export function storedSubtitles(
  storage: Pick<Storage, "getItem"> | null = safeStorage(),
): boolean {
  try {
    return storage?.getItem(SUBTITLES_KEY) === "on";
  } catch {
    return false;
  }
}

export interface SubtitlesStore {
  on: boolean;
  setOn(on: boolean, storage?: Store | null): void;
}

export const useSubtitles = create<SubtitlesStore>((set) => ({
  on: storedSubtitles(),
  setOn: (on, storage = safeStorage()) => {
    try {
      storage?.setItem(SUBTITLES_KEY, on ? "on" : "off");
    } catch {
      /* storage off: the switch lasts until the HUD restarts */
    }
    set({ on });
  },
}));

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    if (event.key === SUBTITLES_KEY)
      useSubtitles.setState({ on: event.newValue === "on" });
  });
}
