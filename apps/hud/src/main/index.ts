/**
 * Ace-OS main process (PLAN §11). Up to three windows on Noah's desk:
 * - Ace-OS: full screen on his MAIN monitor (the horizontal one) — core, dock, status bar, windows.
 * - Side screen: the second monitor (his portrait one). By default it FLOATS: transparent and click-through,
 *   so what runs there (Spotify …) keeps working and Ace's windows hover above it. Only when Noah agrees
 *   does Ace take the screen over (opaque, clickable). Without a second monitor it does not exist.
 * - Overlay: transparent, always on top, click-through above the main monitor; becomes interactive only
 *   while the pointer is over a card (renderer asks via IPC).
 *
 * Security (PLAN §11): contextIsolation + sandbox, no nodeIntegration, one narrow preload API, no
 * navigation away, no popups, no <webview>, only the microphone permission for our own pages. The renderer
 * never sees Core/Desktop secrets — not even the local voice token or approval nonces (both stay in main).
 */
import { formValues } from "./formValues";
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import {
  app,
  BrowserWindow,
  WebContentsView,
  globalShortcut,
  ipcMain,
  protocol,
  screen,
  session,
  type WebContents,
} from "electron";
import { IPC, type View } from "../shared/ipc";
import { controlAce, isWindowState, type WindowState } from "./minimize";
import { isOwnPage, isOwnView } from "./pages";
import { isAppId } from "../shared/apps";
import { ApprovalGate } from "./approvals";
import { toSeen, UserGestures } from "./userGesture";
import { BrowserViews, browserSession, parseRequest } from "./browser";
import { MAX_CANVAS_JSON, MEDIA_SCHEME, MediaLinks } from "./media";
import { moveTarget, surfaceOf, WindowPayloads } from "./windowMove";
import { CrashBudget, debounce, deskOf, planSide, sameRect } from "./screens";
import { startDesktopBridge } from "./bridge";
import { PageOutbox, type PageEvent } from "./outbox";
import { startSystemSampler } from "./system";
import {
  relayOffer,
  relayPrivate,
  relaySleep,
  relayStop,
  relayWake,
} from "./voice";
import {
  asVoiceStatus,
  OFFLINE,
  StatusRelay,
  VOICE_STALE_MS,
} from "./voiceStatus";

const DEV_URL = process.env.ELECTRON_RENDERER_URL; // set by electron-vite in dev
const REPO_ROOT =
  process.env.ACE_REPO_ROOT ?? resolve(__dirname, "../../../..");
if (process.env.ACE_USER_DATA)
  app.setPath("userData", process.env.ACE_USER_DATA);

const windows: Partial<Record<View, BrowserWindow>> = {};
const approvals = new ApprovalGate();
// Set once the pages exist; the browser views report loading/error through the same path as every event.
let broadcastEvent: ((event: PageEvent) => void) | null = null;
/** The desktop's last data per Ace window — the only source a moved window is re-sent from. */
const windowPayloads = new WindowPayloads();
/** Media windows: file paths stay here, pages get reusable, revocable links (main/media.ts). */
const mediaLinks = new MediaLinks();
// before "ready": the page may load images/clips from ace-media:// (streamed, like https) — nothing else
protocol.registerSchemesAsPrivileged([
  {
    scheme: MEDIA_SCHEME,
    privileges: { standard: true, secure: true, stream: true },
  },
]);
/** Is anything of Ace on the side screen? Reported by that page; hidden while false. */
let sideOccupied = false;
const browserViews = new BrowserViews(
  (event) => broadcastEvent?.(event),
  () =>
    new WebContentsView({
      webPreferences: {
        session: browserSession((partition) =>
          session.fromPartition(partition),
        ),
        contextIsolation: true,
        sandbox: true,
        nodeIntegration: false,
        nodeIntegrationInWorker: false,
        webSecurity: true,
        allowRunningInsecureContent: false,
        spellcheck: false,
      },
    }),
);
let setAceWindow: ((state: WindowState) => void) | null = null;
const MIC_TOGGLE_GAP_MS = 1_200;
let bridge: ReturnType<typeof startDesktopBridge> | null = null;

function webPreferences(): Electron.WebPreferences {
  return {
    preload: join(__dirname, "../preload/index.js"),
    contextIsolation: true,
    sandbox: true,
    nodeIntegration: false,
    nodeIntegrationInWorker: false,
    webSecurity: true,
    allowRunningInsecureContent: false,
    spellcheck: false,
  };
}

function load(win: BrowserWindow, view: View): void {
  if (DEV_URL) void win.loadURL(`${DEV_URL}?view=${view}`);
  else
    void win.loadFile(join(__dirname, "../renderer/index.html"), {
      query: { view },
    });
}

/** The second monitor, or null when Noah only has one. */
function sideDisplay(): Electron.Display | null {
  const primary = screen.getPrimaryDisplay();
  return screen.getAllDisplays().find((d) => d.id !== primary.id) ?? null;
}

function createOs(): BrowserWindow {
  const win = new BrowserWindow({
    ...screen.getPrimaryDisplay().bounds,
    title: "Ace-OS",
    frame: false,
    show: false,
    backgroundColor: "#0A0612",
    fullscreen: true,
    // the voice meter must keep running while Ace-OS is minimised: it feeds the overlay's mini indicator
    webPreferences: { ...webPreferences(), backgroundThrottling: false },
  });
  win.once("ready-to-show", () => win.show());
  load(win, "os");
  return win;
}

/** Window surface on the second monitor: Ace opens windows there, nothing else. */
function createSide(display: { bounds: Electron.Rectangle }): BrowserWindow {
  const win = new BrowserWindow({
    ...display.bounds,
    title: "Ace — Nebenschirm",
    transparent: true, // floats above Noah's own apps; the renderer paints the ground when Ace takes over
    frame: false,
    resizable: false,
    movable: false,
    hasShadow: false,
    skipTaskbar: true,
    focusable: false,
    alwaysOnTop: true,
    show: false,
    webPreferences: webPreferences(),
  });
  win.setAlwaysOnTop(true, "screen-saver");
  win.setIgnoreMouseEvents(true, { forward: true }); // clicks go to Spotify & co. until a window is hovered
  load(win, "side");
  return win;
}

function createOverlay(): BrowserWindow {
  const { workArea } = screen.getPrimaryDisplay();
  const win = new BrowserWindow({
    ...workArea,
    title: "Ace Overlay",
    transparent: true,
    frame: false,
    resizable: false,
    movable: false,
    hasShadow: false,
    skipTaskbar: true,
    focusable: false,
    alwaysOnTop: true,
    show: false,
    webPreferences: webPreferences(),
  });
  win.setAlwaysOnTop(true, "screen-saver");
  win.setIgnoreMouseEvents(true, { forward: true }); // passive: clicks go to the apps below
  win.once("ready-to-show", () => win.showInactive());
  load(win, "overlay");
  return win;
}

function voiceToken(): string | null {
  try {
    const token = readFileSync(
      join(REPO_ROOT, "data", "hud_token"),
      "utf-8",
    ).trim();
    return /^[A-Za-z0-9_-]{20,128}$/.test(token) ? token : null;
  } catch {
    return null; // voice server not running yet
  }
}

function fromOwnPage(sender: WebContents): boolean {
  return isOwnPage(sender.getURL());
}

const gestures = new UserGestures();
const NO_GESTURE = "Nur mit deinem Klick — bitte noch einmal klicken.";

function registerIpc(): void {
  const guarded =
    <T>(run: (arg: unknown) => Promise<T>) =>
    (event: Electron.IpcMainInvokeEvent, arg: unknown): Promise<T> => {
      if (!fromOwnPage(event.sender))
        return Promise.reject(new Error("nicht erlaubt"));
      return run(arg);
    };
  ipcMain.handle(
    IPC.voiceOffer,
    guarded((offer) => relayOffer(voiceToken(), offer)),
  );
  ipcMain.handle(
    IPC.voiceWake,
    guarded(() => relayWake(voiceToken())),
  );
  ipcMain.handle(
    IPC.voiceSleep,
    guarded(() => relaySleep(voiceToken())),
  );
  ipcMain.handle(
    IPC.voicePrivate,
    guarded((on) => relayPrivate(voiceToken(), on)),
  );
  ipcMain.handle(
    IPC.approvalDecide,
    (event, id: unknown, decision: unknown) => {
      if (!fromOwnPage(event.sender)) return "nicht erlaubt";
      if (!gestures.take(event.sender.id, true)) return NO_GESTURE;
      return approvals.decide(
        id,
        decision,
        (message) => bridge?.send(message) === true,
      );
    },
  );
  ipcMain.handle(IPC.openApp, (event, app: unknown) => {
    if (!fromOwnPage(event.sender)) return "nicht erlaubt";
    if (!isAppId(app)) return "Unbekannte App";
    return bridge?.send({ kind: "app.open", payload: { app } })
      ? null
      : "Desktop nicht verbunden — `ace voice serve` starten";
  });
  ipcMain.handle(IPC.brainGraph, (event) => {
    if (!fromOwnPage(event.sender)) return false;
    return bridge?.send({ kind: "brain.graph", payload: {} }) === true;
  });
  ipcMain.handle(
    IPC.windowAction,
    (event, windowId: unknown, actionId: unknown, values: unknown) => {
      if (!fromOwnPage(event.sender)) return "nicht erlaubt";
      if (!gestures.take(event.sender.id)) return NO_GESTURE; // „Not-Aus aufheben“, „Posten“ …
      const id = String(windowId).slice(0, 128);
      const action = String(actionId).slice(0, 128);
      const form = formValues(values);
      if (form === "invalid")
        return "Formular-Werte ungültig — nichts gesendet";
      return bridge?.send({
        kind: "window.action",
        payload: {
          window_id: id,
          action_id: action,
          ...(form ? { values: form } : {}),
        },
      })
        ? null
        : "Desktop nicht verbunden — Aktion nicht gesendet";
    },
  );
  ipcMain.handle(IPC.windowMove, (event, windowId: unknown, edge: unknown) => {
    if (!fromOwnPage(event.sender)) return "nicht erlaubt";
    const from =
      windows.os && event.sender === windows.os.webContents
        ? "os"
        : windows.side && event.sender === windows.side.webContents
          ? "side"
          : null;
    if (!from) return "nicht erlaubt";
    const side = windows.side;
    if (!side || side.isDestroyed())
      return "Es gibt keinen zweiten Bildschirm.";
    const payload = windowPayloads.get(windowId);
    if (!payload) return "Dieses Fenster ist nicht mehr offen.";
    if (surfaceOf(payload) !== from)
      return "Dieses Fenster liegt nicht auf diesem Bildschirm.";
    const to = moveTarget(
      from,
      side.getBounds().x < screen.getPrimaryDisplay().bounds.x,
      edge === "left" || edge === "right" ? edge : null,
    );
    if (!to) return ""; // dragged against the edge away from the other screen: stays
    broadcastEvent?.({ kind: "window", payload: { ...payload, monitor: to } });
    return null;
  });
  // Browser windows: the renderer may only ask for a rectangle inside ITS OWN window (os or side) —
  // never the overlay, which is click-through, and never another page's view.
  ipcMain.handle(IPC.browserView, (event, input: unknown) => {
    if (!fromOwnPage(event.sender)) return "nicht erlaubt";
    const host = [windows.os, windows.side].find(
      (w) => w && !w.isDestroyed() && w.webContents === event.sender,
    );
    if (!host) return "Browser-Fenster gibt es nur im Ace-OS.";
    const raw = (input ?? {}) as Record<string, unknown>;
    const id = typeof raw.id === "string" ? raw.id.slice(0, 128) : "";
    if (raw.close === true)
      return id
        ? browserViews.close(host, id)
        : "Browser-Fenster: Kennung fehlt.";
    const request = parseRequest(input);
    if (!request) return "Browser-Fenster: Adresse oder Maße ungültig.";
    return browserViews.apply(host, request);
  });
  // Minimise / bring back Ace-OS — only the Ace-OS page itself may ask.
  ipcMain.on(IPC.windowState, (event, state: unknown) => {
    if (!fromOwnPage(event.sender) || !isWindowState(state)) return;
    if (windows.os?.webContents !== event.sender) return;
    setAceWindow?.(state);
  });
  ipcMain.on(IPC.windowClosed, (event, id: unknown) => {
    if (!fromOwnPage(event.sender)) return;
    const surface =
      windows.os &&
      !windows.os.isDestroyed() &&
      event.sender === windows.os.webContents
        ? "os"
        : windows.side &&
            !windows.side.isDestroyed() &&
            event.sender === windows.side.webContents
          ? "side"
          : null;
    if (!surface || typeof id !== "string") return;
    if (windowPayloads.close(id, surface) === "elsewhere") return;
    mediaLinks.close(id);
    browserViews.revoke(id);
  });
  // The side screen exists only while something of Ace is on it.
  ipcMain.on(IPC.sideOccupied, (event, on: unknown) => {
    const side = windows.side;
    if (!side || side.isDestroyed() || event.sender !== side.webContents)
      return;
    sideOccupied = on === true;
    if (sideOccupied && !windows.os?.isMinimized()) side.showInactive();
    else if (!sideOccupied) side.hide();
  });
  // Overlay and side screen: take clicks only while the pointer is over one of Ace's own cards/windows.
  ipcMain.on(IPC.overlayInteractive, (event, on: unknown) => {
    const win = [windows.overlay, windows.side].find(
      (w) => w && !w.isDestroyed() && w.webContents === event.sender,
    );
    if (!win || typeof on !== "boolean") return;
    win.setIgnoreMouseEvents(!on, { forward: true });
    win.setFocusable(on);
  });
}

function harden(): void {
  app.on("web-contents-created", (_event, contents) => {
    contents.on("input-event", (_e, input) =>
      gestures.seen(
        contents.id,
        toSeen(input as unknown as Record<string, unknown>),
      ),
    );
    contents.on("blur", () => gestures.blurred(contents.id));
    contents.once("destroyed", () => gestures.forget(contents.id));
    contents.setWindowOpenHandler(() => ({ action: "deny" }));
    contents.on("will-navigate", (event, url) => {
      // Browser pages enforce their own navigation policy in their isolated session.
      if (contents.session === session.defaultSession && !isOwnPage(url))
        event.preventDefault();
    });
    contents.on("will-attach-webview", (event) => event.preventDefault());
  });
  session.defaultSession.setPermissionRequestHandler(
    (contents, permission, callback, details) => {
      const audioOnly =
        permission === "media" &&
        "mediaTypes" in details &&
        (details.mediaTypes ?? []).every((type) => type === "audio");
      callback(audioOnly && isOwnPage(contents.getURL()));
    },
  );
  // Codex 18.04: the check answers like the request handler — the microphone only, never the camera
  session.defaultSession.setPermissionCheckHandler(
    (contents, permission, _origin, details) =>
      permission === "media" &&
      details.mediaType === "audio" &&
      contents !== null &&
      isOwnPage(contents.getURL()),
  );
}

app.whenReady().then(() => {
  harden();
  protocol.handle(MEDIA_SCHEME, (request) => mediaLinks.respond(request));
  registerIpc();
  windows.os = createOs();
  const side = sideDisplay();
  if (side && process.env.ACE_NO_SIDE !== "1") windows.side = createSide(side);
  if (process.env.ACE_NO_OVERLAY !== "1") windows.overlay = createOverlay();
  setAceWindow = controlAce(
    windows.os,
    () => windows.side,
    () => sideOccupied,
  );
  // The bridge often connects before a page has loaded: each page gets an outbox that holds events until the
  // page subscribed, and replays the current state (bridge, open approval cards) when it does.
  let lastBridge: PageEvent | null = null;
  const outboxes = new Map<number, PageOutbox>();
  const crashes = new CrashBudget();
  let quitting = false;
  app.on("before-quit", () => {
    quitting = true;
  });
  /**
   * One page of Ace (Codex 18.08: one lifecycle for all): its outbox, a bounded reload after a renderer crash,
   * and on close every reference to it goes — Ace-OS closing ends the whole HUD (overlay and side screen
   * never run on without it).
   */
  const attach = (win: BrowserWindow, view: View): void => {
    const contents = win.webContents;
    const contentsId = contents.id;
    const isOverlay = view === "overlay"; // the one page that shows approval cards
    const outbox = new PageOutbox((event) => {
      if (contents.isDestroyed()) return;
      contents.send(IPC.event, event);
      if (isOverlay && event.kind === "approval")
        approvals.markShown((event.payload as { id?: unknown } | null)?.id); // reading time starts now
    });
    outboxes.set(contentsId, outbox);
    contents.on("did-start-loading", () => {
      outbox.reset();
      if (isOverlay) approvals.unshowAll();
    });
    contents.on("render-process-gone", (_event, details) => {
      outbox.reset();
      if (isOverlay) approvals.unshowAll();
      if (quitting || details.reason === "clean-exit") return;
      if (!crashes.allow(view)) {
        console.warn(
          `Ace-Seite „${view}“ stürzt immer wieder ab — kein weiterer Neustart`,
        );
        return;
      }
      setTimeout(() => {
        if (!win.isDestroyed() && !quitting) load(win, view);
      }, 1_000);
    });
    win.once("closed", () => {
      outboxes.delete(contentsId);
      if (windows[view] === win) delete windows[view];
      if (view === "side") {
        sideOccupied = false;
        browserViews.forgetWindow(win);
      }
      if (view === "os" && !quitting) app.quit();
    });
  };
  attach(windows.os, "os");
  if (windows.side) attach(windows.side, "side");
  if (windows.overlay) attach(windows.overlay, "overlay");
  const toOverlay = (event: PageEvent) => {
    const overlay = windows.overlay;
    if (overlay && !overlay.isDestroyed())
      outboxes.get(overlay.webContents.id)?.push(event);
  };
  let osState: PageEvent = { kind: "os.state", payload: { minimized: false } };
  let lastVoice: PageEvent = { kind: "voice.status", payload: OFFLINE };
  let lastVoiceAt = 0;
  // a reloading overlay must not revive a status Ace-OS stopped confirming (it may have hung while speaking)
  const currentVoice = (): PageEvent =>
    Date.now() - lastVoiceAt > VOICE_STALE_MS
      ? { kind: "voice.status", payload: OFFLINE }
      : lastVoice;
  const reportOs = () => {
    const minimized = windows.os?.isMinimized() ?? false;
    osState = { kind: "os.state", payload: { minimized } };
    for (const outbox of outboxes.values()) outbox.push(osState);
  };
  windows.os.on("minimize", reportOs);
  windows.os.on("restore", reportOs);
  windows.os.on("enter-full-screen", reportOs); // a minimised full-screen window comes back this way
  windows.os.on("focus", reportOs);
  const voiceRelay = new StatusRelay((status) => {
    lastVoice = { kind: "voice.status", payload: status };
    lastVoiceAt = Date.now();
    toOverlay(lastVoice);
  });
  const osContents = windows.os.webContents;
  osContents.on("did-start-loading", () => voiceRelay.reset());
  osContents.on("render-process-gone", () => voiceRelay.reset());
  osContents.on("destroyed", () => voiceRelay.reset());
  ipcMain.on(
    IPC.voiceStatus,
    (event, state: unknown, level: unknown, muted: unknown) => {
      const os = windows.os;
      if (!os || os.isDestroyed() || event.sender !== os.webContents) return;
      const frame = event.senderFrame;
      if (
        !frame ||
        frame !== os.webContents.mainFrame ||
        !isOwnView(frame.url, "os")
      )
        return; // only Ace-OS's own top document — never an embedded or navigated one
      const status = asVoiceStatus(state, level, muted);
      if (status) voiceRelay.offer(status);
    },
  );
  const micKey = "Control+Alt+M";
  let lastMicToggle = 0;
  const micToggled = globalShortcut.register(micKey, () => {
    const now = Date.now();
    const quiet = now - lastMicToggle >= MIC_TOGGLE_GAP_MS;
    lastMicToggle = now;
    if (!quiet) return;
    const os = windows.os;
    if (os && !os.isDestroyed())
      outboxes
        .get(os.webContents.id)
        ?.push({ kind: "mic.toggle", payload: {} });
  });
  if (!micToggled)
    console.warn(`${micKey} ist schon vergeben — Mikro nur über Knopf/Palette`);
  app.on("will-quit", () => globalShortcut.unregister(micKey));
  const hotkeys: [string, () => Promise<void>, string][] = [
    ["Control+Alt+A", () => relayWake(voiceToken()), "Wecken"],
    ["Control+Alt+Backspace", () => relayStop(voiceToken()), "Not-Aus"],
  ];
  for (const [key, run, what] of hotkeys) {
    const ok = globalShortcut.register(key, () => {
      run().catch((err: unknown) =>
        console.warn(`${what} per ${key} ging nicht: ${String(err)}`),
      );
    });
    if (!ok)
      console.warn(`${key} ist schon vergeben — ${what} nur per Stimme/Knopf`);
    app.on("will-quit", () => globalShortcut.unregister(key));
  }
  ipcMain.on(IPC.ready, (event) => {
    if (!fromOwnPage(event.sender)) return;
    const forOverlay =
      windows.overlay && event.sender === windows.overlay.webContents
        ? [currentVoice()]
        : [];
    const replay: PageEvent[] = [
      osState,
      ...forOverlay,
      ...(lastBridge ? [lastBridge] : []),
      ...approvals
        .pending()
        .map((card) => ({ kind: "approval", payload: card })),
    ];
    outboxes.get(event.sender.id)?.markReady(replay);
  });
  let saidNoSecondScreen = false;
  const broadcast = (event: PageEvent) => {
    if (event.kind === "bridge") lastBridge = event;
    if (event.kind === "window" || event.kind === "window.update") {
      // media: the paths stay in this process, every page gets links only (main/media.ts)
      const payload = mediaLinks.rewrite(event.payload);
      if (payload === null) return; // a malformed media window never reaches a page
      // a drawing is bounded before it costs IPC and parsing (the page checks the details)
      if (
        (payload as { type?: unknown } | null)?.type === "canvas" &&
        JSON.stringify(payload).length > MAX_CANVAS_JSON
      )
        return;
      event = { ...event, payload };
    }
    if (event.kind === "window.update") {
      // a live refresh: never a browser source (those are authorised only by a real "window")
      const payload = event.payload as { type?: unknown } | null;
      if (payload?.type === "browser") return;
      // only an OPEN window is refreshed (a later move re-sends the current data); a closed one stays closed
      windowPayloads.refresh(event.payload);
    }
    if (event.kind === "window" && !windows.side) {
      const payload = event.payload as { monitor?: unknown } | null;
      if (payload?.monitor === "side") {
        event = { kind: "window", payload: { ...payload, monitor: "os" } };
        if (!saidNoSecondScreen) {
          saidNoSecondScreen = true;
          setTimeout(() =>
            broadcast({
              kind: "toast",
              payload: {
                tone: "warn",
                text: "Kein zweiter Bildschirm — das Fenster liegt auf dem Hauptschirm.",
              },
            }),
          );
        }
      }
    }
    if (event.kind === "window") {
      windowPayloads.remember(event.payload);
      const payload = event.payload as {
        id?: unknown;
        type?: unknown;
        monitor?: unknown;
        source?: { url?: unknown; text_fragment?: unknown } | null;
      } | null;
      // an id that turns into another type loses its browser release (Codex 18.12), like its media links
      if (payload?.type !== "browser" && typeof payload?.id === "string")
        browserViews.revoke(payload.id);
      if (
        payload?.type === "browser" &&
        (payload.monitor === "os" || payload.monitor === "side")
      ) {
        const host = windows[payload.monitor];
        const request = parseRequest({
          id: payload.id,
          url: payload.source?.url,
          fragment: payload.source?.text_fragment,
          rect: null,
        });
        if (host && !host.isDestroyed() && request)
          browserViews.authorize(host, {
            id: request.id,
            url: request.url,
            fragment: request.fragment,
            monitor: payload.monitor,
          });
      }
    }
    if (event.kind === "approval") {
      const card = approvals.offer(
        event.payload,
        (message) => bridge?.send(message) === true,
      ); // keeps the nonce in main
      if (!card) return;
      event = { kind: "approval", payload: card };
    }
    if (event.kind === "approval.closed")
      approvals.close((event.payload as { id?: unknown } | null)?.id);
    for (const outbox of outboxes.values()) outbox.push(event);
  };
  broadcastEvent = broadcast; // browser views can report from now on
  startSystemSampler((sample) =>
    broadcast({ kind: "system", payload: sample }),
  );
  if (process.env.ACE_NO_BRIDGE !== "1")
    bridge = startDesktopBridge(voiceToken, broadcast);
  let osNeedsFit = false;
  const fitOs = () => {
    const os = windows.os;
    const main = screen.getPrimaryDisplay();
    if (!os || os.isDestroyed() || sameRect(os.getBounds(), main.bounds))
      return;
    if (os.isMinimized()) {
      osNeedsFit = true; // leaving full screen while minimised undoes the minimise (minimize.ts) — later
      return;
    }
    osNeedsFit = false;
    os.setFullScreen(false);
    os.setBounds(main.bounds);
    os.setFullScreen(true);
  };
  windows.os.on("focus", () => {
    if (osNeedsFit) setTimeout(fitOs, 300);
  });
  const fitDesk = () => {
    if (quitting) return;
    const { main, side } = deskOf(
      screen.getAllDisplays(),
      screen.getPrimaryDisplay().id,
    );
    if (!main) return;
    fitOs();
    const overlay = windows.overlay;
    if (
      overlay &&
      !overlay.isDestroyed() &&
      !sameRect(overlay.getBounds(), main.workArea)
    )
      overlay.setBounds(main.workArea);
    const current =
      windows.side && !windows.side.isDestroyed() ? windows.side : null;
    const plan = planSide(
      current !== null,
      current?.getBounds() ?? null,
      side,
      process.env.ACE_NO_SIDE !== "1",
    );
    if (plan.do === "create") {
      const win = createSide(plan.display);
      windows.side = win;
      sideOccupied = false;
      attach(win, "side");
    } else if (plan.do === "move") current?.setBounds(plan.bounds);
    else if (plan.do === "remove" && current) {
      delete windows.side; // from now on a window for "side" lands on Ace-OS (broadcast)
      sideOccupied = false;
      browserViews.forgetWindow(current);
      for (const payload of windowPayloads.openOn("side"))
        broadcast({ kind: "window", payload: { ...payload, monitor: "os" } });
      current.destroy();
      broadcast({
        kind: "toast",
        payload: {
          tone: "info",
          text: "Zweiter Bildschirm weg — seine Fenster liegen jetzt im Ace-OS.",
        },
      });
    }
  };
  const onDesk = debounce(fitDesk, 2_000); // a monitor that flickers off and on (loose GPU contact) changes nothing
  screen.on("display-added", onDesk);
  screen.on("display-removed", onDesk);
  screen.on("display-metrics-changed", onDesk);
});

app.on("before-quit", () => {
  bridge?.stop();
  browserViews.closeAll();
});
app.on("window-all-closed", () => app.quit());
