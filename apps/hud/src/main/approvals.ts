/**
 * Approval cards, main-process side (M4 overlay, PLAN §12). The desktop sends the full bound request incl. its
 * nonce; the nonce stays HERE — the renderer only gets the card and can only say "approved"/"denied" for an id.
 * A decision is accepted only after the card has been on screen for ARM_MS (no instant scripted click) and
 * before it expires. "On screen" starts when main hands the card to the loaded overlay (`markShown`), not
 * when the desktop sent it; an overlay reload starts it over (`unshowAll`) — Codex M8 part 2. The desktop's ApprovalStore still checks nonce, expiry and single use.
 */
export const ARM_MS = 800;
/** Open cards at most (Codex 43.07): one more is DENIED at once — never silently dropped or stacked. */
export const MAX_OPEN = 8;
const ID = /^[A-Za-z0-9_.:-]{1,128}$/;

export interface ApprovalCard {
  id: string;
  tool: string;
  risk_text: string;
  args_preview: string;
  target: string;
  expires_at: string;
}

export type Decision = "approved" | "denied";

export interface ApprovalMessage {
  kind: "approval.decide";
  payload: { id: string; nonce: string; decision: Decision };
}

function text(value: unknown, max: number): value is string {
  return typeof value === "string" && value.length <= max;
}

export function parseApproval(
  payload: unknown,
): { card: ApprovalCard; nonce: string } | null {
  if (typeof payload !== "object" || payload === null) return null;
  const p = payload as Record<string, unknown>;
  if (
    !(typeof p.id === "string" && ID.test(p.id)) ||
    !(text(p.nonce, 128) && p.nonce.length >= 16) ||
    !(text(p.tool, 128) && p.tool.length > 0) ||
    !text(p.risk_text, 500) ||
    !text(p.args_preview, 2000) ||
    !text(p.target, 64) ||
    !(text(p.expires_at, 40) && !Number.isNaN(Date.parse(p.expires_at)))
  )
    return null;
  return {
    card: {
      id: p.id,
      tool: p.tool,
      risk_text: p.risk_text,
      args_preview: p.args_preview,
      target: p.target,
      expires_at: p.expires_at,
    },
    nonce: p.nonce,
  };
}

export class ApprovalGate {
  private readonly open = new Map<
    string,
    { card: ApprovalCard; nonce: string; shownAt: number | null }
  >();

  constructor(private readonly now: () => number = Date.now) {}

  /** Stores the nonce; returns the card for the renderer, or null if the payload is not a valid request or
   * too many cards are open — then ``refuse`` gets a denial for the desktop (a denial needs no click). */
  offer(
    payload: unknown,
    refuse?: (message: ApprovalMessage) => boolean,
  ): ApprovalCard | null {
    const parsed = parseApproval(payload);
    if (!parsed) return null;
    this.prune();
    if (this.open.size >= MAX_OPEN && !this.open.has(parsed.card.id)) {
      refuse?.({
        kind: "approval.decide",
        payload: { id: parsed.card.id, nonce: parsed.nonce, decision: "denied" },
      });
      return null;
    }
    this.open.set(parsed.card.id, { ...parsed, shownAt: null }); // not on screen yet
    return parsed.card;
  }

  /** Main delivered the card to the loaded overlay page just now — the reading time starts (again). */
  markShown(id: unknown): void {
    const entry = typeof id === "string" ? this.open.get(id) : undefined;
    if (entry) entry.shownAt = this.now();
  }

  /** The overlay (re)loads: no card is on screen until it is delivered again. */
  unshowAll(): void {
    for (const entry of this.open.values()) entry.shownAt = null;
  }

  close(id: unknown): void {
    if (typeof id === "string") this.open.delete(id);
  }

  /**
   * Noah's decision → handed to `deliver` (the desktop bridge). The card is used up only once `deliver` says
   * it went out (Codex 18.16): with the desktop away it stays open, so a click after reconnecting still
   * counts instead of "nicht mehr offen" while the desktop waits forever. null = sent, else a German reason.
   * A decision lost AFTER the send (connection breaks in flight) is not lost either: the desktop still holds
   * the request as open and sends the card again when the HUD reconnects (`HudApprovals.replay`, same id/nonce).
   */
  decide(
    id: unknown,
    decision: unknown,
    deliver: (message: ApprovalMessage) => boolean,
  ): string | null {
    if (typeof id !== "string") return "Unbekannte Freigabe";
    if (decision !== "approved" && decision !== "denied")
      return "Ungültige Entscheidung";
    const entry = this.open.get(id);
    if (!entry) return "Freigabe ist nicht mehr offen";
    const now = this.now();
    if (now >= Date.parse(entry.card.expires_at)) {
      this.open.delete(id);
      return "Freigabe ist abgelaufen";
    }
    if (
      decision === "approved" &&
      (entry.shownAt === null || now - entry.shownAt < ARM_MS)
    )
      return "Zu schnell — bitte die Karte erst lesen";
    if (
      !deliver({
        kind: "approval.decide",
        payload: { id, nonce: entry.nonce, decision },
      })
    )
      return "Desktop nicht verbunden — Freigabe nicht gesendet, die Karte bleibt offen";
    this.open.delete(id); // one decision per card; the desktop answers with a toast
    return null;
  }

  pending(): ApprovalCard[] {
    this.prune();
    return [...this.open.values()].map((e) => e.card);
  }

  private prune(): void {
    const now = this.now();
    for (const [id, entry] of this.open)
      if (now >= Date.parse(entry.card.expires_at)) this.open.delete(id);
  }
}
