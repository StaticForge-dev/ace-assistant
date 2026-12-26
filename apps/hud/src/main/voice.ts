/**
 * Voice control relayed by the main process (M4). The renderer is a file:// page without an allowed Origin, and it
 * must not hold the local session token — so main talks to the voice server (127.0.0.1:8766) with the token and
 * the server's own Origin. Media still flows renderer ↔ server directly over WebRTC.
 */
const BASE = "http://127.0.0.1:8766";
export const NOT_RUNNING =
  "Sprach-Server läuft nicht — `ace voice serve` starten.";

export type SessionDescription = { sdp: string; type: "offer" | "answer" };

export function isOffer(value: unknown): value is SessionDescription {
  if (typeof value !== "object" || value === null) return false;
  const { sdp, type } = value as { sdp?: unknown; type?: unknown };
  return (
    type === "offer" &&
    typeof sdp === "string" &&
    sdp.length > 0 &&
    sdp.length < 20_000
  );
}

async function post(
  path: string,
  token: string,
  body: unknown,
): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(`${BASE}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Ace-Token": token,
        Origin: BASE,
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(10_000),
    });
  } catch {
    // refused or timed out — e.g. a token file left behind by a server that crashed
    throw new Error(NOT_RUNNING);
  }
  if (response.status === 403)
    throw new Error("Sprach-Server lehnt ab — HUD neu starten.");
  if (!response.ok)
    throw new Error(`Sprach-Server antwortet mit Fehler ${response.status}`);
  return response.json();
}

export async function relayOffer(
  token: string | null,
  offer: unknown,
): Promise<SessionDescription> {
  if (!token) throw new Error(NOT_RUNNING);
  if (!isOffer(offer)) throw new Error("Ungültiges Angebot");
  const answer = (await post("/api/offer", token, {
    sdp: offer.sdp,
    type: offer.type,
  })) as SessionDescription;
  if (typeof answer?.sdp !== "string" || answer.type !== "answer")
    throw new Error("Ungültige Antwort vom Sprach-Server");
  return { sdp: answer.sdp, type: "answer" };
}

export async function relayWake(token: string | null): Promise<void> {
  if (!token) throw new Error(NOT_RUNNING);
  await post("/api/wake", token, {});
}

/** Not-Aus from the hotkey (PLAN §12): the voice server sets the persisted kill switch. */
export async function relayStop(token: string | null): Promise<void> {
  if (!token) throw new Error(NOT_RUNNING);
  await post("/api/stop", token, {});
}

export async function relaySleep(token: string | null): Promise<void> {
  if (!token) throw new Error(NOT_RUNNING);
  await post("/api/sleep", token, {});
}

export async function relayPrivate(
  token: string | null,
  on: unknown,
): Promise<boolean> {
  if (!token) throw new Error(NOT_RUNNING);
  const result = (await post("/api/private", token, { on: on === true })) as {
    private?: unknown;
  };
  return result.private === true;
}
