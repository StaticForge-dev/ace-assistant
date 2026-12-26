/**
 * Which URLs are Ace’s own pages. Only these get the preload API, the microphone and the privileged IPC,
 * so the check is exact: a prefix test would let file:///C:/woanders/renderer/index.html pass.
 */
import { join } from "node:path";
import { pathToFileURL } from "node:url";

// "" means "not set" (the e2e launcher passes an empty value) — ?? would take it as a real dev URL.
const DEV_URL = process.env.ELECTRON_RENDERER_URL || undefined;

export function ownPageUrl(dirname: string = __dirname): string {
  return DEV_URL ?? pathToFileURL(join(dirname, "../renderer/index.html")).href;
}

export function samePage(url: string, own: string): boolean {
  // the whole comparison is guarded: a malformed escape (%E0%A4%A) is "not our page", never a throw
  // inside a navigation or IPC guard (Codex M8 part 2)
  try {
    const parsed = new URL(url);
    const expected = new URL(own);
    if (parsed.protocol !== expected.protocol) return false;
    if (parsed.protocol !== "file:")
      return (
        parsed.origin === expected.origin &&
        parsed.pathname === expected.pathname
      );
    if (parsed.host.toLowerCase() !== expected.host.toLowerCase()) return false; // file://server/share
    const path = (u: URL) => decodeURIComponent(u.pathname).toLowerCase();
    return path(parsed) === path(expected);
  } catch {
    return false;
  }
}

export function isOwnPage(url: string): boolean {
  return samePage(url, ownPageUrl());
}

/**
 * Ace's own page AND exactly that view (`?view=os` …): all three windows load the same document, so a
 * privilege meant for Ace-OS must also check which one is asking (Codex review 2026-09-26).
 */
export function isOwnView(
  url: string,
  view: string,
  own: string = ownPageUrl(),
): boolean {
  if (!samePage(url, own)) return false;
  try {
    const params = new URL(url).searchParams;
    return params.getAll("view").length === 1 && params.get("view") === view;
  } catch {
    return false;
  }
}
