/**
 * Desktop bridge (M4, PLAN §11): the MAIN process — never the renderer — connects to the local desktop
 * (ws://127.0.0.1:8766/api/hud). The session token travels as WebSocket subprotocol `ace.<token>`; the desktop
 * refuses foreign origins. Messages are shape-checked here and forwarded to the renderers over IPC, where the
 * window manager validates them again against the protocol schema.
 */
export type BridgeEvent = { kind: string; payload: unknown };

const URL = "ws://127.0.0.1:8766/api/hud";
const RETRY_MIN_MS = 1_000;
const RETRY_MAX_MS = 15_000;
const MAX_MESSAGE_CHARS = 1_000_000;
/**
 * The only kinds the DESKTOP may send (Codex M8 part 2). Everything else — `mic.toggle`, `voice.status`,
 * `os.state`, `system`, `bridge`, `browser` … — is produced by the main process alone; a desktop message must
 * never impersonate Noah's hotkey or the Ace-OS voice state.
 */
export const DESKTOP_KINDS: ReadonlySet<string> = new Set([
  "window",
  "window.update",
  "toast",
  "voice",
  "approval",
  "approval.closed",
  "side.mode",
  "status",
  "brain.graph", // Noah's Brain as a galaxy (shape only, validated in the renderer: core/galaxyData.ts)
  "brain.focus", // the notes Ace reads right now (ids only) — they light up and send signals
  "brain.changed", // Ace just wrote into the Brain: the HUD asks for the galaxy again (no data)
]);

export function parseBridgeMessage(raw: unknown): BridgeEvent | null {
  if (typeof raw !== "string" || raw.length > MAX_MESSAGE_CHARS) return null;
  try {
    const value: unknown = JSON.parse(raw);
    if (typeof value !== "object" || value === null) return null;
    const { kind, payload } = value as { kind?: unknown; payload?: unknown };
    if (typeof kind !== "string" || !DESKTOP_KINDS.has(kind)) return null;
    return { kind, payload };
  } catch {
    return null;
  }
}

export function startDesktopBridge(
  token: () => string | null,
  emit: (event: BridgeEvent) => void,
): { stop(): void; send(message: BridgeEvent): boolean } {
  let socket: WebSocket | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let retry = RETRY_MIN_MS;
  let stopped = false;

  const schedule = () => {
    if (stopped) return;
    timer = setTimeout(connect, retry);
    retry = Math.min(retry * 2, RETRY_MAX_MS);
  };

  function connect(): void {
    const current = token();
    if (!current) {
      emit({
        kind: "bridge",
        payload: { connected: false, reason: "Desktop läuft nicht" },
      });
      return schedule();
    }
    socket = new WebSocket(URL, [`ace.${current}`]);
    socket.onopen = () => {
      retry = RETRY_MIN_MS;
      emit({ kind: "bridge", payload: { connected: true } });
    };
    socket.onmessage = (message) => {
      const event = parseBridgeMessage(message.data);
      if (event) emit(event);
    };
    socket.onclose = () => {
      socket = null;
      emit({
        kind: "bridge",
        payload: { connected: false, reason: "Verbindung getrennt" },
      });
      schedule();
    };
    socket.onerror = () => socket?.close();
  }

  connect();
  return {
    stop() {
      stopped = true;
      if (timer) clearTimeout(timer);
      socket?.close();
    },
    /** false = not connected; the caller tells Noah instead of pretending it was sent. */
    send(message) {
      if (socket?.readyState !== WebSocket.OPEN) return false;
      socket.send(JSON.stringify(message));
      return true;
    },
  };
}
