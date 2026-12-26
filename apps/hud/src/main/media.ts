/**
 * Media windows (PLAN §6 type "media"): Ace shows its own pictures, clips and audio — the page never sees a
 * file path. The desktop names files; this process builds the window the pages get from explicitly allowed
 * fields only and swaps every path for a random, reusable and revocable link `ace-media://f/<32 hex>` (for
 * playing and seeking). A link is served only from ONE opened handle: before and after opening, the name must
 * resolve to itself (no symlink/junction), and after opening the name — not followed — must be a plain file
 * with a single link that IS the held handle (64-bit device + inode). The bytes come from that handle.
 * These are path checks around one open, not an atomic guarantee: a process running as Noah that flips links
 * between those calls could still win a race — accepted (Codex review 2026-10-13): such a process can read
 * Noah's files anyway, and the bytes only reach Ace's own page. Paths must be ordinary drive paths: no
 * UNC/device namespaces, no alternate data streams, no trailing dots/spaces, no reserved names.
 */
import { randomBytes } from "node:crypto";
import { execFile } from "node:child_process";
import {
  lstat,
  open,
  readlink,
  realpath,
  type FileHandle,
} from "node:fs/promises";
import { extname } from "node:path";

export const MEDIA_SCHEME = "ace-media";
export const MAX_MEDIA_ITEMS = 50;
/** beyond this many windows the oldest window's links are dropped as a whole (it shows empty until re-sent) */
export const MAX_MEDIA_WINDOWS = 200;
export const MAX_MEDIA_BYTES = 2 * 1024 ** 3;
/** a canvas window larger than this is dropped in main, before IPC (Codex) */
export const MAX_CANVAS_JSON = 1_500_000;
const CHUNK = 256 * 1024;

export const MEDIA_TYPES = {
  image: {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
  },
  video: {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
  },
  audio: {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
  },
} as const;
export type MediaKind = keyof typeof MEDIA_TYPES;

type Link = { path: string; mime: string };
const LINK = /^ace-media:\/\/f\/([0-9a-f]{32})$/;
const ID = /^[A-Za-z0-9._:-]{1,128}$/;
const WORKSPACES = ["trading", "content", "business", "system"];
const MONITORS = ["os", "side"];
const RESERVED =
  /^(?:con|prn|aux|nul|com[\d¹²³]|lpt[\d¹²³]|conin\$|conout\$)(?:\..*)?$/i;

/** An ordinary local drive path ("C:\…"), or null. Checked BEFORE any filesystem access. */
export function drivePath(file: unknown): string | null {
  if (typeof file !== "string" || file.length > 1024) return null;
  if (/[\u0000-\u001f"<>|?*]/.test(file)) return null;
  const path = file.replaceAll("/", "\\");
  if (!/^[A-Za-z]:\\/.test(path)) return null; // no UNC (\\, //), no \\?\ or \\.\ device paths, no relative
  if (path.indexOf(":", 2) !== -1) return null; // alternate data streams ("a.dat:b.mp4")
  const parts = path.slice(3).split("\\");
  for (const part of parts) {
    if (part === "" || part === "." || part === "..") return null;
    if (/[. ]$/.test(part) || RESERVED.test(part)) return null;
  }
  return path;
}

/** Is the drive of `root` ("C:\\") a local fixed or removable one? Asked WITHOUT touching the drive. */
export type LocalDrive = (root: string) => Promise<boolean>;

// Codex r1 (P1): a letter can change from a stick to a mapped share — a "local" answer is trusted only briefly.
// One video plays with many range requests: 10 s keeps that to ~1 PowerShell look per 10 s of playback.
const DRIVE_TTL_MS = 10_000;
let drives: { at: number; local: Set<string> } | null = null;
let reading: Promise<Set<string>> | null = null;

/** Windows' own list of drive letters and types (2 = removable, 3 = fixed) — never connects to a share. */
function readLocalDrives(): Promise<Set<string>> {
  return new Promise((done) => {
    execFile(
      "powershell.exe",
      [
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "[IO.DriveInfo]::GetDrives() | ForEach-Object { $_.Name.Substring(0,1) + '=' + [int]$_.DriveType }",
      ],
      { timeout: 10_000, windowsHide: true },
      (error, stdout) => {
        const local = new Set<string>();
        if (!error)
          for (const line of String(stdout).split(/\r?\n/)) {
            const m = /^([A-Za-z])=(\d+)$/.exec(line.trim());
            if (m && (m[2] === "2" || m[2] === "3"))
              local.add(m[1]!.toUpperCase());
          }
        done(local); // unreadable = no local drive known = nothing is served (fail closed)
      },
    );
  });
}

/** The default: Windows' drive list, cached for 10 s (a stick plugged in later is asked again). */
export const windowsLocalDrive: LocalDrive = async (root) => {
  if (process.platform !== "win32") return true;
  const letter = root.slice(0, 1).toUpperCase();
  const age = drives ? Date.now() - drives.at : Infinity;
  // re-read when old, or for a letter not seen yet (a new stick) — at most every 5 s
  if (age > DRIVE_TTL_MS || (!drives?.local.has(letter) && age > 5_000)) {
    reading ??= readLocalDrives().finally(() => {
      reading = null;
    });
    drives = { at: Date.now(), local: await reading };
  }
  return drives?.local.has(letter) ?? false;
};

const MAX_LINK_HOPS = 8;

/**
 * Codex 18.20 (the rule of the desktop's `apps._leads_to_network`, plus link chains): does the path sit on a
 * mapped network drive, or pass a symlink/junction that leads to a share — directly or through further links?
 * Every part is checked with lstat/readlink (never followed) BEFORE anything opens or resolves the path:
 * just touching "\server\share" would hand Noah's Windows login to that server. Unreadable = network.
 * Residual risk (accepted like the open checks above, Codex r1 P1): these are path checks, not one handle-based
 * walk — a process running as Noah that swaps a checked folder for a link to a share between two calls could
 * still win (it could reach that share itself anyway). Upgrade: serve through the desktop with a native open
 * that refuses reparse points on every part (ENTSCHEIDUNGEN „Medien im HUD“). The desktop checks the same
 * rule before it names a file (`hud/media.py`).
 */
export async function leadsToNetwork(
  path: string,
  localDrive: LocalDrive,
  hops = 0,
): Promise<boolean> {
  if (hops > MAX_LINK_HOPS) return true;
  const checked = drivePath(path);
  if (!checked) return true;
  if (!(await localDrive(checked.slice(0, 3)))) return true;
  let current = checked.slice(0, 3);
  for (const part of checked.slice(3).split("\\")) {
    current = current.endsWith("\\") ? current + part : `${current}\\${part}`;
    try {
      if (!(await lstat(current)).isSymbolicLink()) continue; // junctions count as links here too
      const target = (await readlink(current)).replace(/^\\\\\?\\/, "");
      if (/^UNC\\/i.test(target) || !/^[A-Za-z]:\\/.test(target)) return true; // shares, relative links
      if (
        await leadsToNetwork(target.replace(/\\+$/, ""), localDrive, hops + 1)
      )
        return true;
    } catch {
      return true;
    }
  }
  return false;
}

function mimeFor(kind: unknown, path: string): string | null {
  if (typeof kind !== "string" || !Object.hasOwn(MEDIA_TYPES, kind))
    return null;
  const types = MEDIA_TYPES[kind as MediaKind] as Record<string, string>;
  return types[extname(path).toLowerCase()] ?? null;
}

function text(value: unknown, max: number): string | null {
  return typeof value === "string" && value.length > 0
    ? value.slice(0, max)
    : null;
}

/** One requested byte range of a file of `size` bytes; null = the whole file; "bad" = not satisfiable. */
export function byteRange(
  header: string | null,
  size: number,
): { start: number; end: number } | null | "bad" {
  if (!header) return null;
  const m = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  if (!m || (m[1] === "" && m[2] === "")) return "bad";
  if (m[1] === "") {
    const suffix = Number(m[2]);
    if (!Number.isSafeInteger(suffix) || suffix === 0) return "bad";
    return { start: Math.max(0, size - suffix), end: size - 1 };
  }
  const start = Number(m[1]);
  const end = m[2] === "" ? size - 1 : Math.min(Number(m[2]), size - 1);
  if (
    !Number.isSafeInteger(start) ||
    !Number.isSafeInteger(end) ||
    start > end ||
    start >= size
  )
    return "bad";
  return { start, end };
}

export class MediaLinks {
  private readonly links = new Map<string, Link>();
  private readonly byWindow = new Map<string, Set<string>>();

  constructor(
    private readonly maxWindows = MAX_MEDIA_WINDOWS,
    private readonly localDrive: LocalDrive = windowsLocalDrive,
  ) {}

  private dropWindow(windowId: string): void {
    for (const token of this.byWindow.get(windowId) ?? [])
      this.links.delete(token);
    this.byWindow.delete(windowId);
  }

  /** Noah closed the window: its links stop working now, not only when the desktop replaces it. */
  close(windowId: unknown): void {
    if (typeof windowId === "string" && ID.test(windowId))
      this.dropWindow(windowId);
  }

  /**
   * A window from the desktop → what the pages get. Media windows are rebuilt from allowed fields only
   * (paths and anything unknown stay here); a malformed media window → null (dropped). Any other window is
   * returned as is — and a window id that turns into another type loses its media links.
   */
  rewrite(payload: unknown): unknown {
    if (!payload || typeof payload !== "object") return payload;
    const win = payload as Record<string, unknown>;
    if (win.type !== "media") {
      if (typeof win.id === "string") this.dropWindow(win.id);
      return payload;
    }
    if (typeof win.id !== "string" || !ID.test(win.id)) return null;
    const previous = this.byWindow.get(win.id) ?? new Set<string>();
    const kept = new Map<string, Link>();
    for (const token of previous) {
      const link = this.links.get(token);
      if (link) kept.set(token, link);
    }
    this.dropWindow(win.id);
    const data = (
      win.data && typeof win.data === "object" ? win.data : {}
    ) as Record<string, unknown>;
    const items = Array.isArray(data.items)
      ? data.items.slice(0, MAX_MEDIA_ITEMS)
      : [];
    const tokens = new Set<string>();
    const shown: Record<string, unknown>[] = [];
    for (const raw of items) {
      if (!raw || typeof raw !== "object") continue;
      const item = raw as Record<string, unknown>;
      const id =
        typeof item.id === "string" && ID.test(item.id) ? item.id : null;
      const title = text(item.title, 200);
      if (!id || !title) continue;
      let token: string | null = null;
      if (item.file === undefined) {
        // a re-send of what the pages already got (a move to the other screen): keep its own links
        const m = typeof item.src === "string" ? LINK.exec(item.src) : null;
        if (m && kept.has(m[1]!) && mimeFor(item.kind, kept.get(m[1]!)!.path)) {
          token = m[1]!;
          this.links.set(token, kept.get(token)!);
        }
      } else {
        const path = drivePath(item.file);
        const mime = path ? mimeFor(item.kind, path) : null;
        if (path && mime) {
          token = randomBytes(16).toString("hex");
          this.links.set(token, { path, mime });
        }
      }
      if (!token) continue;
      tokens.add(token);
      const out: Record<string, unknown> = {
        id,
        kind: item.kind,
        title,
        src: `${MEDIA_SCHEME}://f/${token}`,
      };
      const caption = text(item.caption, 500);
      if (caption) out.caption = caption;
      shown.push(out);
    }
    this.byWindow.set(win.id, tokens);
    while (this.byWindow.size > this.maxWindows)
      this.dropWindow(this.byWindow.keys().next().value as string);
    const out: Record<string, unknown> = {
      id: win.id,
      type: "media",
      title: text(win.title, 200) ?? "Medien",
      workspace: WORKSPACES.includes(win.workspace as string)
        ? win.workspace
        : "content",
      monitor: MONITORS.includes(win.monitor as string) ? win.monitor : "os",
      data: {
        items: shown,
        ...(text(data.empty_text, 200)
          ? { empty_text: text(data.empty_text, 200) }
          : {}),
      },
      actions: (Array.isArray(win.actions) ? win.actions : [])
        .slice(0, 20)
        .flatMap((a) => {
          const action = (a ?? {}) as Record<string, unknown>;
          const id =
            typeof action.id === "string" && ID.test(action.id)
              ? action.id
              : null;
          const label = text(action.label_de, 80);
          return id && label ? [{ id, label_de: label }] : []; // nothing but id + label crosses
        }),
    };
    return out;
  }

  /**
   * The checked, opened file behind a link — or null; the caller closes the handle. After opening, the NAME
   * itself (lstat: not followed) must be a plain file that IS the held handle (64-bit device + inode, one
   * link), and the resolved path must be the named one before AND after that — a link swapped in or out at
   * any of those moments fails one of them (Codex review 2026-10-13).
   */
  async openChecked(
    url: string,
  ): Promise<{ handle: FileHandle; size: number; mime: string } | null> {
    const match = LINK.exec(url);
    const link = match ? this.links.get(match[1]!) : undefined;
    if (!link) return null;
    let handle: FileHandle | null = null;
    const same = (a: string) => a.toLowerCase() === link.path.toLowerCase();
    try {
      if (await leadsToNetwork(link.path, this.localDrive))
        throw new Error("network");
      if (!same(await realpath(link.path))) throw new Error("link");
      handle = await open(link.path, "r");
      const held = await handle.stat({ bigint: true });
      if (
        !held.isFile() ||
        held.nlink !== 1n ||
        held.size > BigInt(MAX_MEDIA_BYTES)
      )
        throw new Error("no");
      const named = await lstat(link.path, { bigint: true });
      if (!named.isFile() || named.isSymbolicLink() || named.nlink !== 1n)
        throw new Error("link");
      if (named.ino !== held.ino || named.dev !== held.dev)
        throw new Error("swapped");
      if (!same(await realpath(link.path))) throw new Error("link"); // a junction above, swapped in
      return { handle, size: Number(held.size), mime: link.mime };
    } catch {
      await handle?.close().catch(() => undefined);
      return null;
    }
  }

  /** The protocol answer: GET/HEAD only, one byte range at most, the bytes from the checked handle. */
  async respond(request: Request): Promise<Response> {
    const base = {
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    };
    if (request.method !== "GET" && request.method !== "HEAD")
      return new Response(null, {
        status: 405,
        headers: { ...base, Allow: "GET, HEAD" },
      });
    const file = await this.openChecked(request.url);
    if (!file) return new Response(null, { status: 404, headers: base });
    const close = () => file.handle.close().catch(() => undefined);
    // HEAD and an empty file: no range — the plain answer (RFC 9110)
    // no validators are sent, so a conditional range (If-Range) always gets the whole file (RFC 9110)
    const range =
      request.method === "HEAD" ||
      file.size === 0 ||
      request.headers.has("if-range")
        ? null
        : byteRange(request.headers.get("range"), file.size);
    if (range === "bad") {
      await close();
      return new Response(null, {
        status: 416,
        headers: { ...base, "Content-Range": `bytes */${file.size}` },
      });
    }
    const start = range?.start ?? 0;
    const end = range?.end ?? file.size - 1;
    const headers = new Headers({
      ...base,
      "Content-Type": file.mime,
      "Accept-Ranges": "bytes",
      "Content-Length": String(Math.max(0, end - start + 1)),
    });
    if (range)
      headers.set("Content-Range", `bytes ${start}-${end}/${file.size}`);
    const status = range ? 206 : 200;
    if (request.method === "HEAD" || file.size === 0) {
      await close();
      return new Response(null, { status, headers });
    }
    let position = start;
    const body = new ReadableStream<Uint8Array>({
      async pull(controller) {
        try {
          const want = Math.min(CHUNK, end - position + 1);
          const buffer = new Uint8Array(want);
          const { bytesRead } = await file.handle.read(
            buffer,
            0,
            want,
            position,
          );
          if (bytesRead === 0) throw new Error("short"); // the file shrank: never a silent short answer
          controller.enqueue(buffer.subarray(0, bytesRead));
          position += bytesRead;
          if (position > end) {
            controller.close();
            await close();
          }
        } catch {
          controller.error(new Error("read"));
          await close();
        }
      },
      async cancel() {
        await close();
      },
    });
    return new Response(body, { status, headers });
  }
}
