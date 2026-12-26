import type { AppId } from "../shared/apps";
/** Types of `window.ace` — shared by preload (implementation) and renderer (consumer). */
export type AceEvent = { kind: string; payload: unknown };

export interface AceApi {
  /** Which window this renderer is: the full Ace-OS or the transparent overlay. */
  readonly view: "os" | "side" | "overlay";
  /** Voice (M3 server via the main process — the renderer never holds the session token). */
  voice: {
    /** Sends a WebRTC offer; resolves with the server's answer. */
    offer(offer: {
      sdp: string;
      type: "offer";
    }): Promise<{ sdp: string; type: "answer" }>;
    wake(): Promise<void>;
    /** Send Ace to sleep — he stops listening until the wake phrase or the button. */
    sleep(): Promise<void>;
    setPrivate(on: boolean): Promise<boolean>;
  };
  /** Answer an approval card; resolves with null when sent, else a German reason. The nonce never reaches this page. */
  decideApproval(
    id: string,
    decision: "approved" | "denied",
  ): Promise<string | null>;
  /** Ask the desktop to open a standard app window; resolves with null when sent, else a German reason. */
  openApp(app: AppId): Promise<string | null>;
  /** Ask the desktop for Noah's Brain as a galaxy (event `brain.graph`, shape only); true when sent. */
  brainGraph(): Promise<boolean>;
  /**
   * Press a window action button. The desktop decides what that button does; resolves null or a German reason.
   * `values`: only a form's submit button sends what Noah typed (checked in main, then by the desktop).
   */
  windowAction(
    windowId: string,
    actionId: string,
    values?: Record<string, string | number | boolean>,
  ): Promise<string | null>;
  /**
   * Move an Ace window to the other screen (Ace-OS <-> the side screen). `edge`: dragged against that edge of
   * this page — only moves when the other screen really lies on that side; `null` = the button. The main
   * process re-sends the desktop's own window data; this page never supplies content.
   */
  moveWindow(
    windowId: string,
    edge: "left" | "right" | null,
  ): Promise<string | null>;
  /**
   * Browser window: show the source at that rectangle (window coordinates), `rect: null` hides it while
   * another window covers it. The page lives in the main process — this page never touches it.
   */
  showBrowser(request: {
    id: string;
    url: string;
    fragment?: string;
    rect: { x: number; y: number; w: number; h: number } | null;
  }): Promise<string | null>;
  /** Browser window closed: drop the page (it is not kept in the background). */
  closeBrowser(id: string): Promise<string | null>;
  /** Noah closed this window: main revokes its media links (ace-media://) at once. */
  windowClosed(id: string): void;
  /**
   * Ace-OS only: the current voice state and level (0..1) for the overlay's mini indicator while Ace-OS is
   * minimised. Main validates it and passes nothing else on; other pages are ignored.
   */
  reportVoice(state: string, level: number, muted: boolean): void;
  /** Ace-OS to the taskbar (side screen hides with it, overlay stays); `restore` brings it back. */
  minimize(): void;
  restore(): void;
  /**
   * Side screen only: is anything of Ace there (a window, or Ace took the screen over)? Without, the surface
   * is hidden — a transparent always-on-top window over the whole left screen made Noah's apps there freeze.
   */
  setSideOccupied(on: boolean): void;
  /** Overlay only: accept clicks while the pointer is over a card. */
  setOverlayInteractive(on: boolean): void;
  /** Events pushed by the main process; returns an unsubscribe function. */
  onEvent(listener: (event: AceEvent) => void): () => void;
}

declare global {
  interface Window {
    ace: AceApi;
  }
}
