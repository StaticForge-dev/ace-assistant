/**
 * Browser windows of Ace-OS (PLAN §11: "Browser-Fenster lädt die Quelle und markiert die Stelle").
 *
 * The page is NOT rendered inside Ace's own page — a `WebContentsView` in the main process holds it, so a
 * news site never shares a process, a session or a window object with the HUD:
 * - own in-memory partition (no `persist:`): no cookies on disk, nothing shared with Noah's or Ace's Chrome;
 * - no preload, no Node, sandboxed and context-isolated: the page cannot reach any Ace IPC;
 * - every permission (camera, microphone, location …) denied, downloads cancelled, popups denied, only
 *   http(s) navigations — mailto:/intent:/custom schemes are dropped instead of handed to Windows;
 * - the renderer only ever asks for a rectangle inside its own window; it never gets the WebContents.
 *
 * A WebContentsView is drawn ABOVE the HTML of the window, so the renderer hides it (`rect: null`) as soon
 * as another Ace window covers it — the frame then says so instead of showing a stale picture.
 */
import type {
  BrowserWindow,
  Session,
  WebContents,
  WebContentsView,
} from "electron";

/** Deliberately without `persist:` — the store lives in memory and dies with Ace. */
const PARTITION = "ace-browser-window";
const MAX_VIEWS = 4;
/** Sources the desktop sent that may still be shown again (restore after minimise); oldest go first. */
const MAX_AUTHORIZED = 50;
const MAX_URL = 4096;
const MAX_FRAGMENT = 500;

export interface ViewRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface ViewRequest {
  id: string;
  url: string;
  fragment?: string;
  /** null = hide (covered, minimised, other workspace). The page stays alive so it does not reload. */
  rect: ViewRect | null;
}

export interface BrowserAuthorization {
  id: string;
  url: string;
  fragment?: string;
  monitor: "os" | "side";
}

export type BrowserStatus =
  "loading" | "ready" | "marked" | "unmarked" | "error" | "navigated";

export interface BrowserEvent {
  kind: "browser";
  payload: {
    id: string;
    status: BrowserStatus;
    message?: string;
    url?: string;
  };
}

/** IPv4 literal → its four numbers, else null (Chromium has already normalised `0x7f.1` and friends). */
function ipv4(host: string): number[] | null {
  const parts = host.split(".");
  if (parts.length !== 4 || !parts.every((p) => /^\d{1,3}$/.test(p)))
    return null;
  const nums = parts.map(Number);
  return nums.every((n) => n <= 255) ? nums : null;
}

function privateIpv4([a = 0, b = 0]: number[]): boolean {
  return (
    a === 0 || a === 10 || a === 127 ||
    (a === 100 && b >= 64 && b <= 127) || // CGNAT — also Tailscale's 100.x addresses
    (a === 169 && b === 254) ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    a >= 224
  ); // prettier-ignore
}

/**
 * A page on the public web — never Noah's own machine or network (Codex M8 part 2): a news page that
 * redirects or links to `127.0.0.1:8000` (ClipCutter), the router or a Tailscale peer is stopped, the
 * page and every request it makes. Names that only resolve inside a LAN (no dot, `.local`, `.lan`,
 * `.internal`, `localhost`) count as private too.
 */
export function isPublicWebUrl(value: unknown): value is string {
  if (!isHttpUrl(value)) return false;
  const host = new URL(value).hostname.toLowerCase().replace(/\.$/, "");
  if (host.startsWith("[")) {
    const v6 = host.slice(1, -1);
    if (
      v6 === "::" ||
      v6 === "::1" ||
      /^f[cd]/.test(v6) ||
      /^fe[89ab]/.test(v6)
    )
      return false;
    const mapped = /^::ffff:(\d+\.\d+\.\d+\.\d+)$/.exec(v6);
    if (mapped) return !privateIpv4(ipv4(mapped[1] ?? "") ?? [0]);
    return !/^::ffff:/.test(v6); // hex-mapped forms: refuse rather than decode
  }
  const v4 = ipv4(host);
  if (v4) return !privateIpv4(v4);
  if (!host.includes(".")) return false;
  return !/(^|\.)(localhost|local|lan|internal|home|intranet|corp)$/.test(host);
}

/** The site a released source belongs to: its host without a leading `www.` (tagesschau.de). */
export function siteOf(url: string): string | null {
  if (!isPublicWebUrl(url)) return null;
  return new URL(url).hostname
    .toLowerCase()
    .replace(/\.$/, "")
    .replace(/^www\./, "");
}

/**
 * A page (main frame or frame) may only be loaded from the site the desktop released (Codex M8 part 2):
 * a public NAME can still resolve to 127.0.0.1 or the LAN (DNS rebinding), and a top-level navigation or
 * form post is not covered by Chromium's local-network protection — but the released site's own DNS is
 * not the attacker's. Links within that site work; a link elsewhere stays closed.
 */
export function onSite(url: string, site: string | null): boolean {
  if (!site || !isPublicWebUrl(url)) return false;
  const host = new URL(url).hostname.toLowerCase().replace(/\.$/, "");
  return host === site || host.endsWith(`.${site}`);
}

/** webContents id → released site, for the session-wide request filter. */
const siteByContents = new Map<number, string | null>();

export function isHttpUrl(value: unknown): value is string {
  if (typeof value !== "string" || value.length === 0 || value.length > MAX_URL)
    return false;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
}

function finite(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Validates what the renderer sent. Anything off means "no request", never a guess. */
export function parseRequest(input: unknown): ViewRequest | null {
  if (typeof input !== "object" || input === null) return null;
  const raw = input as Record<string, unknown>;
  const id = typeof raw.id === "string" ? raw.id.slice(0, 128) : "";
  if (!id || !isHttpUrl(raw.url)) return null;
  const fragment =
    typeof raw.fragment === "string" && raw.fragment.trim() !== ""
      ? raw.fragment.slice(0, MAX_FRAGMENT)
      : undefined;
  const base = { id, url: raw.url, fragment };
  if (raw.rect === null || raw.rect === undefined)
    return { ...base, rect: null };
  if (typeof raw.rect !== "object") return null;
  const r = raw.rect as Record<string, unknown>;
  const x = finite(r.x);
  const y = finite(r.y);
  const w = finite(r.w);
  const h = finite(r.h);
  if (x === null || y === null || w === null || h === null) return null;
  if (w < 1 || h < 1) return { ...base, rect: null }; // collapsed: nothing to show
  return {
    ...base,
    rect: {
      x: Math.round(x),
      y: Math.round(y),
      w: Math.round(w),
      h: Math.round(h),
    },
  };
}

/** Native views must stay inside the host, regardless of renderer coordinates. */
export function clampRect(
  rect: ViewRect,
  bounds: { width: number; height: number },
): ViewRect | null {
  const x = Math.max(0, Math.min(bounds.width, rect.x));
  const y = Math.max(0, Math.min(bounds.height, rect.y));
  const right = Math.max(0, Math.min(bounds.width, rect.x + rect.w));
  const bottom = Math.max(0, Math.min(bounds.height, rect.y + rect.h));
  if (right <= x || bottom <= y) return null;
  return { x, y, w: right - x, h: bottom - y };
}

/** The URL Chromium itself scrolls to and highlights (scroll-to-text-fragment). */
export function withTextFragment(url: string, fragment?: string): string {
  if (!fragment) return url;
  const base = url.split("#")[0] ?? url;
  const needle = fragment.trim();
  return needle ? `${base}#:~:text=${encodeURIComponent(needle)}` : url;
}

/**
 * Marks the passage with the CSS Custom Highlight API: no DOM surgery, nothing that survives a reload, and
 * the script only ever returns a boolean. The needle goes through JSON.stringify — it can never become code.
 */
export function highlightScript(fragment: string): string {
  return `(() => {
  const needle = ${JSON.stringify(fragment.trim().toLowerCase())};
  if (!needle || !window.CSS || !CSS.highlights || !document.body) return false;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node, seen = 0;
  while ((node = walker.nextNode()) && seen < 20000) {
    seen += 1;
    const index = (node.nodeValue || "").toLowerCase().indexOf(needle);
    if (index < 0) continue;
    const range = document.createRange();
    range.setStart(node, index);
    range.setEnd(node, index + needle.length);
    CSS.highlights.set("ace", new Highlight(range));
    const style = document.createElement("style");
    style.textContent = "::highlight(ace){background:#A855F7;color:#0A0612}";
    document.head.appendChild(style);
    const target = node.parentElement;
    if (target && target.scrollIntoView) target.scrollIntoView({ block: "center" });
    return true;
  }
  return false;
})()`;
}

let hardened: Session | null = null;

/** One-time hardening of the browser-window session (see the module comment). */
export function browserSession(
  getPartition: (partition: string) => Session,
): Session {
  if (hardened) return hardened;
  const partition = getPartition(PARTITION);
  partition.setPermissionRequestHandler((_contents, _permission, callback) =>
    callback(false),
  );
  partition.setPermissionCheckHandler(() => false);
  partition.on("will-download", (event) => event.preventDefault());
  // every request of every page in this session — subresources and redirects too — public web only
  partition.webRequest.onBeforeRequest((details, callback) => {
    const url: string = details.url;
    if (
      details.resourceType === "mainFrame" ||
      details.resourceType === "subFrame"
    ) {
      const site = siteByContents.get(details.webContentsId ?? -1) ?? null;
      return callback({ cancel: !onSite(url, site) }); // documents: the released site only
    }
    callback({ cancel: !(url.startsWith("data:") || isPublicWebUrl(url)) });
  });
  hardened = partition;
  return partition;
}

interface Held {
  view: WebContentsView;
  window: BrowserWindow;
  url: string;
  fragment?: string;
  attached: boolean;
}

export class BrowserViews {
  private views = new Map<string, Held>();
  private authorized = new Map<
    string,
    BrowserAuthorization & { window: BrowserWindow }
  >();

  constructor(
    private readonly notify: (event: BrowserEvent) => void,
    private readonly createView: () => WebContentsView,
  ) {}

  /** Only desktop events can bind a source to a particular HUD host. */
  authorize(window: BrowserWindow, authorization: BrowserAuthorization): void {
    const held = this.views.get(authorization.id);
    if (
      held &&
      (held.window !== window ||
        held.url !== authorization.url ||
        held.fragment !== authorization.fragment)
    )
      this.destroy(authorization.id);
    this.authorized.delete(authorization.id); // re-insert = newest, for the cap below
    this.authorized.set(authorization.id, { ...authorization, window });
    while (this.authorized.size > MAX_AUTHORIZED) {
      const oldest = this.authorized.keys().next().value as string;
      this.authorized.delete(oldest);
      this.destroy(oldest);
    }
  }

  get openIds(): string[] {
    return [...this.views.keys()];
  }

  /** Show, move or hide the page of one window. Returns a German problem or null. */
  apply(window: BrowserWindow, request: ViewRequest): string | null {
    const authorization = this.authorized.get(request.id);
    if (
      !authorization ||
      authorization.url !== request.url ||
      authorization.fragment !== request.fragment
    )
      return "Browser-Fenster: Quelle nicht freigegeben.";
    let held = this.views.get(request.id);
    if (
      window.isDestroyed() ||
      authorization.window !== window ||
      (held && held.window !== window)
    )
      return "Browser-Fenster gehört nicht zu diesem Ace-Fenster.";
    const rect = request.rect
      ? clampRect(request.rect, window.getContentBounds())
      : null;
    if (!held) {
      if (rect === null) return null; // hide something that does not exist: nothing to do
      if (this.views.size >= MAX_VIEWS)
        return "Zu viele Browser-Fenster offen — bitte eines schließen.";
      held = this.create(window, request);
      this.views.set(request.id, held);
    }
    if (rect === null) {
      if (held.attached && !window.isDestroyed()) {
        window.contentView.removeChildView(held.view);
        held.attached = false;
      }
      return null;
    }
    if (!held.attached) {
      window.contentView.addChildView(held.view);
      held.attached = true;
    }
    held.view.setBounds({
      x: rect.x,
      y: rect.y,
      width: rect.w,
      height: rect.h,
    });
    return null;
  }

  close(window: BrowserWindow, id: string): string | null {
    const authorization = this.authorized.get(id);
    const held = this.views.get(id);
    if (
      !authorization ||
      authorization.window !== window ||
      window.isDestroyed() ||
      (held && held.window !== window)
    )
      return "Browser-Fenster gehört nicht zu diesem Ace-Fenster.";
    this.destroy(id);
    return null;
  }

  /**
   * Noah closed the window (or its id became another type): the page goes AND the release (Codex 18.12) —
   * unlike `close`, which only hides the page while the frame unmounts (minimise, other workspace).
   */
  revoke(id: string): void {
    this.destroy(id);
    this.authorized.delete(id);
  }

  /** The host window goes (second screen unplugged): every page and release bound to it goes with it. */
  forgetWindow(window: BrowserWindow): void {
    for (const [id, auth] of [...this.authorized])
      if (auth.window === window) this.revoke(id);
    for (const [id, held] of [...this.views])
      if (held.window === window) this.destroy(id);
  }

  closeAll(): void {
    for (const id of this.openIds) this.destroy(id);
    this.authorized.clear();
  }

  private destroy(id: string): void {
    const held = this.views.get(id);
    if (!held) return;
    this.views.delete(id);
    if (held.attached && !held.window.isDestroyed())
      held.window.contentView.removeChildView(held.view);
    const contents = held.view.webContents;
    siteByContents.delete(contents.id);
    if (!contents.isDestroyed()) contents.close();
  }

  private create(window: BrowserWindow, request: ViewRequest): Held {
    const view = this.createView();
    view.setBackgroundColor("#0A0612");
    const contents = view.webContents;
    contents.setWindowOpenHandler(() => ({ action: "deny" }));
    // links may be followed (M6a review: a reader that cannot follow links is useless) — within the
    // released site only; the session filter above enforces the same for every document request
    const site = siteOf(request.url);
    siteByContents.set(contents.id, site);
    contents.on("will-navigate", (event, url) => {
      if (!onSite(url, site)) event.preventDefault();
    });
    contents.on("will-redirect", (event, url) => {
      if (!onSite(url, site)) event.preventDefault();
    });
    const navigated = (url: string): void => {
      if (this.views.get(request.id)?.view !== view) return;
      this.notify({
        kind: "browser",
        payload: { id: request.id, status: "navigated", url },
      });
    };
    contents.on("did-navigate", (_event, url) => navigated(url));
    contents.on("did-navigate-in-page", (_event, url, isMainFrame) => {
      if (isMainFrame) navigated(url);
    });
    contents.on("did-finish-load", () => {
      this.notify({
        kind: "browser",
        payload: { id: request.id, status: "ready" },
      });
      void this.mark(
        request.id,
        contents,
        this.views.get(request.id)?.fragment,
      );
    });
    contents.on(
      "did-fail-load",
      (_event, code, description, url, isMainFrame) => {
        if (!isMainFrame || code === -3) return; // -3 = aborted, e.g. because we navigated on purpose
        this.notify({
          kind: "browser",
          payload: {
            id: request.id,
            status: "error",
            message: `Seite nicht geladen (${description || code}): ${String(url).slice(0, 200)}`,
          },
        });
      },
    );
    contents.on("render-process-gone", () => {
      this.notify({
        kind: "browser",
        payload: {
          id: request.id,
          status: "error",
          message: "Die Seite ist abgestürzt.",
        },
      });
    });
    this.notify({
      kind: "browser",
      payload: { id: request.id, status: "loading" },
    });
    // Codex 18.13: a failed load rejects the promise — did-fail-load reports it, the promise must not
    // become an unhandled rejection in Main
    contents
      .loadURL(withTextFragment(request.url, request.fragment))
      .catch(() => undefined);
    return {
      view,
      window,
      url: request.url,
      fragment: request.fragment,
      attached: false,
    };
  }

  private async mark(
    id: string,
    contents: WebContents,
    fragment: string | undefined,
  ): Promise<void> {
    if (!fragment) return;
    try {
      const found = await contents.executeJavaScript(
        highlightScript(fragment),
        false,
      );
      this.notify({
        kind: "browser",
        payload: {
          id,
          status: found === true ? "marked" : "unmarked",
          message:
            found === true
              ? undefined
              : "Die genannte Stelle steht nicht auf der Seite.",
        },
      });
    } catch {
      this.notify({
        kind: "browser",
        payload: {
          id,
          status: "unmarked",
          message: "Die Stelle konnte nicht markiert werden.",
        },
      });
    }
  }
}
