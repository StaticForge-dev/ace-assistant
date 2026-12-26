/**
 * Contract of the window manager (owned by workstream B, docs/m4-brief.md).
 *
 * A window is the protocol `Window` (packages/protocol) — the SAME object the desktop tool `ui.open_window`
 * sends. The manager validates it (zod) before showing it; invalid data is shown as a readable error
 * window, never silently dropped. The shell calls `openWindow` from the command palette/dock; the bridge
 * calls it for windows opened by Ace.
 */
import type { Window as AceWindow, Workspace } from "@ace/protocol";

export type { AceWindow, Workspace };

export interface WindowApi {
  /** Validates and opens (or focuses/replaces the one with the same id). Returns an error text if invalid. */
  openWindow(input: unknown): string | null;
  closeWindow(id: string): void;
  focusWindow(id: string): void;
  /** Active workspace filter (Trading / Content / Business / System). */
  setWorkspace(workspace: Workspace): void;
}
