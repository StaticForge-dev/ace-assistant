/**
 * Moving an Ace window to the other screen (Noah 2026-09-25: "die Fenster von Ace auch aus Ace selbst raus
 * verschieben … auf einem linken Bildschirm"). Pure logic, so it is tested without Electron.
 *
 * The page only NAMES a window it shows; what is re-sent is the desktop's own last data for that id — a page
 * can never inject a window (or a browser source) this way.
 */

export type Surface = "os" | "side";
export type Edge = "left" | "right";

export const MAX_WINDOW_PAYLOADS = 200;

/** Where a window payload is shown: the page that owns it. Anything but "side"/"overlay" lands on Ace-OS. */
export function surfaceOf(
  payload: Record<string, unknown>,
): Surface | "overlay" {
  return payload.monitor === "side"
    ? "side"
    : payload.monitor === "overlay"
      ? "overlay"
      : "os";
}

/**
 * The OPEN Ace windows (Codex 18.12/18.14): the desktop's last data per window id, most recent last, bounded.
 * A window is in here from the desktop's "window" until Noah closes it on the page that shows it; a live
 * "window.update" only refreshes an open window (it never reopens a closed one, and keeps the screen Noah
 * moved it to). So a page can only move a window it really shows, and only from its own surface.
 */
export class WindowPayloads {
  private readonly items = new Map<string, Record<string, unknown>>();

  constructor(private readonly max = MAX_WINDOW_PAYLOADS) {}

  remember(payload: unknown): void {
    if (!payload || typeof payload !== "object") return;
    const raw = payload as Record<string, unknown>;
    if (typeof raw.id !== "string" || !raw.id) return;
    this.items.delete(raw.id); // re-insert: the most recent is last
    this.items.set(raw.id, raw);
    if (this.items.size > this.max)
      this.items.delete(this.items.keys().next().value as string);
  }

  /** A live update of an OPEN window: new data, same screen. False = not open (nothing remembered). */
  refresh(payload: unknown): boolean {
    if (!payload || typeof payload !== "object") return false;
    const raw = payload as Record<string, unknown>;
    const current =
      typeof raw.id === "string" ? this.items.get(raw.id) : undefined;
    if (!current) return false;
    this.items.set(raw.id as string, { ...raw, monitor: current.monitor });
    return true;
  }

  /**
   * The page on `surface` closed window `id`. "elsewhere" = it is open on another surface (that page
   * cannot close it); "unknown" = never sent or already gone.
   */
  close(id: unknown, surface: Surface): "closed" | "elsewhere" | "unknown" {
    const key = String(id).slice(0, 128);
    const current = this.items.get(key);
    if (!current) return "unknown";
    if (surfaceOf(current) !== surface) return "elsewhere";
    this.items.delete(key);
    return "closed";
  }

  get(id: unknown): Record<string, unknown> | null {
    return this.items.get(String(id).slice(0, 128)) ?? null;
  }

  /** Every open window on one surface (e.g. to bring them home when the second screen goes away). */
  openOn(surface: Surface): Record<string, unknown>[] {
    return [...this.items.values()].filter((p) => surfaceOf(p) === surface);
  }
}

/**
 * Where a window goes: the button moves it to the other surface; a drag against an edge only when the other
 * screen really lies on that side. ``null`` = stay (dragged against the wrong edge).
 */
export function moveTarget(
  from: Surface,
  sideIsLeft: boolean,
  edge: Edge | null,
): Surface | null {
  const to: Surface = from === "os" ? "side" : "os";
  if (edge === null) return to;
  const towards: Edge =
    to === "side"
      ? sideIsLeft
        ? "left"
        : "right"
      : sideIsLeft
        ? "right"
        : "left";
  return edge === towards ? to : null;
}
