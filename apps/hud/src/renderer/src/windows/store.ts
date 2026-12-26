/**
 * Window manager store (Zustand) implementing `WindowApi` from contract.ts.
 *
 * - `openWindow` validates (validate.ts). Same id → data replaced in place, window restored and raised.
 *   Invalid → German error text returned AND an error window opened.
 * - z-order is a monotonically increasing stamp; the renderer maps it to a compact rank.
 * - Workspaces filter what is visible; each workspace remembers its own focused window.
 * - Only `monitor: "os"` windows are shown by <WindowLayer />; overlay windows are kept for the overlay layer.
 */
import { createStore, type StoreApi } from "zustand/vanilla";
import { useStore } from "zustand";
import type { Workspace } from "@ace/protocol";
import type { WindowApi } from "./contract";
import { validateWindow, type ValidWindow } from "./validate";
import { appendBounded } from "./logBuffer";
import { LIMITS, logLine } from "./schemas";
import { arr, parse } from "./guard";

export interface ManagedWindow {
  window: ValidWindow;
  z: number;
  minimized: boolean;
  /** True when this window reports a validation error. */
  isError: boolean;
}

export interface WindowState extends WindowApi {
  windows: ManagedWindow[];
  workspace: Workspace;
  /** Focused window id per workspace. */
  focused: Record<Workspace, string | null>;
  zTop: number;
  lastError: string | null;
  minimizeWindow(id: string): void;
  restoreWindow(id: string): void;
  /** Validates and appends log lines to an open log window, keeping the newest `LIMITS.logLines`. False if rejected. */
  appendLog(id: string, lines: unknown): boolean;
  /**
   * A live window refreshes itself (desktop `window.update`): only a window that is OPEN on this page changes —
   * in place, keeping its screen, workspace, stacking and minimised state. Closed/unknown or invalid → ignored
   * (a live update never reopens what Noah closed and never shows an error window). True if applied.
   */
  updateWindow(input: unknown): boolean;
}

export type WindowStore = StoreApi<WindowState>;

/** Upper bound on simultaneously open windows; the oldest unfocused one is dropped beyond it. */
export const MAX_WINDOWS = 64;

const EMPTY_FOCUS: Record<Workspace, string | null> = {
  trading: null,
  content: null,
  business: null,
  system: null,
};

export function visibleWindows(
  s: Pick<WindowState, "windows" | "workspace">,
): ManagedWindow[] {
  return s.windows.filter(
    (w) =>
      w.window.monitor === "os" &&
      w.window.workspace === s.workspace &&
      !w.minimized,
  );
}

export function minimizedWindows(
  s: Pick<WindowState, "windows" | "workspace">,
): ManagedWindow[] {
  return s.windows.filter(
    (w) =>
      w.window.monitor === "os" &&
      w.window.workspace === s.workspace &&
      w.minimized,
  );
}

export function focusedWindowId(
  s: Pick<WindowState, "focused" | "workspace">,
): string | null {
  return s.focused[s.workspace];
}

/** Top-most non-minimised window of a workspace. */
function topOf(
  windows: ManagedWindow[],
  workspace: Workspace,
  excludeId?: string,
): string | null {
  let best: ManagedWindow | null = null;
  for (const w of windows) {
    if (
      w.window.workspace !== workspace ||
      w.minimized ||
      w.window.id === excludeId
    )
      continue;
    if (!best || w.z > best.z) best = w;
  }
  return best?.window.id ?? null;
}

export function createWindowStore(
  initialWorkspace: Workspace = "system",
): WindowStore {
  return createStore<WindowState>()((set, get) => {
    const upsert = (win: ValidWindow, isError: boolean): void => {
      set((s) => {
        const z = s.zTop + 1;
        const idx = s.windows.findIndex((w) => w.window.id === win.id);
        let windows: ManagedWindow[];
        if (idx >= 0) {
          windows = s.windows.slice();
          windows[idx] = { window: win, z, minimized: false, isError };
        } else {
          windows = [
            ...s.windows,
            { window: win, z, minimized: false, isError },
          ];
          if (windows.length > MAX_WINDOWS) {
            // Drop the lowest window that is not focused anywhere.
            const focusedIds = new Set(Object.values(s.focused));
            let drop = -1;
            for (let i = 0; i < windows.length - 1; i++) {
              if (focusedIds.has(windows[i]!.window.id)) continue;
              if (drop < 0 || windows[i]!.z < windows[drop]!.z) drop = i;
            }
            windows.splice(drop < 0 ? 0 : drop, 1);
          }
        }
        return {
          windows,
          zTop: z,
          focused: { ...s.focused, [win.workspace]: win.id },
        };
      });
    };

    return {
      windows: [],
      workspace: initialWorkspace,
      focused: { ...EMPTY_FOCUS },
      zTop: 0,
      lastError: null,

      openWindow(input: unknown): string | null {
        const result = validateWindow(input, get().workspace);
        if (result.ok) {
          upsert(result.window, false);
          return null;
        }
        upsert(result.errorWindow, true);
        set({ lastError: result.text });
        return result.text;
      },

      closeWindow(id: string): void {
        set((s) => {
          const target = s.windows.find((w) => w.window.id === id);
          if (!target) return s;
          const windows = s.windows.filter((w) => w.window.id !== id);
          const ws = target.window.workspace;
          const focused =
            s.focused[ws] === id
              ? { ...s.focused, [ws]: topOf(windows, ws) }
              : s.focused;
          return { windows, focused };
        });
      },

      focusWindow(id: string): void {
        set((s) => {
          const idx = s.windows.findIndex((w) => w.window.id === id);
          if (idx < 0) return s;
          const current = s.windows[idx]!;
          const ws = current.window.workspace;
          // Already on top and focused: no state change (avoids re-renders on every click).
          if (
            s.focused[ws] === id &&
            current.z === s.zTop &&
            !current.minimized
          )
            return s;
          const z = s.zTop + 1;
          const windows = s.windows.slice();
          windows[idx] = { ...current, z, minimized: false };
          return { windows, zTop: z, focused: { ...s.focused, [ws]: id } };
        });
      },

      setWorkspace(workspace: Workspace): void {
        set((s) => {
          if (s.workspace === workspace) return s;
          const keep = s.focused[workspace];
          const stillThere =
            keep && s.windows.some((w) => w.window.id === keep && !w.minimized);
          return {
            workspace,
            focused: stillThere
              ? s.focused
              : { ...s.focused, [workspace]: topOf(s.windows, workspace) },
          };
        });
      },

      minimizeWindow(id: string): void {
        set((s) => {
          const idx = s.windows.findIndex((w) => w.window.id === id);
          if (idx < 0) return s;
          const windows = s.windows.slice();
          windows[idx] = { ...windows[idx]!, minimized: true };
          const ws = windows[idx]!.window.workspace;
          const focused =
            s.focused[ws] === id
              ? { ...s.focused, [ws]: topOf(windows, ws, id) }
              : s.focused;
          return { windows, focused };
        });
      },

      restoreWindow(id: string): void {
        get().focusWindow(id);
      },

      updateWindow(input: unknown): boolean {
        const s = get();
        const result = validateWindow(input, s.workspace);
        if (!result.ok) return false;
        const idx = s.windows.findIndex(
          (w) => w.window.id === result.window.id,
        );
        const current = s.windows[idx];
        if (!current || current.isError) return false;
        const window = {
          ...result.window,
          monitor: current.window.monitor,
          workspace: current.window.workspace,
        } as ValidWindow;
        const windows = s.windows.slice();
        windows[idx] = { ...current, window };
        set({ windows });
        return true;
      },

      appendLog(id: string, lines: unknown): boolean {
        const parsed = parse(arr(logLine, { max: LIMITS.logLines }), lines, [
          "lines",
        ]);
        if (!parsed.ok) return false;
        const s = get();
        const idx = s.windows.findIndex((w) => w.window.id === id);
        const target = s.windows[idx];
        if (!target || target.window.type !== "log") return false;
        const nextWindow: ValidWindow = {
          ...target.window,
          data: {
            lines: appendBounded(
              target.window.data.lines,
              parsed.value,
              LIMITS.logLines,
            ),
          },
        };
        const windows = s.windows.slice();
        windows[idx] = { ...target, window: nextWindow };
        set({ windows });
        return true;
      },
    };
  });
}

/** App-wide window store (the shell and the desktop bridge use this instance). */
export const windowStore = createWindowStore();

export const windowApi: WindowApi = {
  openWindow: (input) => windowStore.getState().openWindow(input),
  closeWindow: (id) => windowStore.getState().closeWindow(id),
  focusWindow: (id) => windowStore.getState().focusWindow(id),
  setWorkspace: (ws) => windowStore.getState().setWorkspace(ws),
};

export function useWindowStore<T>(
  selector: (s: WindowState) => T,
  store: WindowStore = windowStore,
): T {
  return useStore(store, selector);
}
