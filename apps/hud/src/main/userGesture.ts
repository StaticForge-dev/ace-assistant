/**
 * Codex 18.01/18.02 (2026-11-28): an approval or a window button counts only after a REAL click or key press
 * of Noah in that very page. Main sees every input the OS delivers to a WebContents ("input-event"); script in
 * the page cannot fake one (`sendInputEvent` exists only in Main). Before, any code running in an Ace page
 * could have called `decideApproval(id, "approved")` 800 ms after a card appeared — main added the nonce.
 *
 * One physical press = one grant (Codex r2–r4): a mouse press grants on mouseDown, and its mouseUp only
 * refreshes a grant that is still unused (a slow click is not refused); each key grants on its first down
 * event until THAT key is released — auto-repeat never. Every decision uses its grant up (``take``).
 * Upgrade: bind the press to the exact button (a confirm rendered by Main) — page code could still spend
 * Noah's next press on a different pending decision.
 */

/** How long after Noah's press the page may send the decision (a slow click handler, an animation). */
export const GESTURE_WINDOW_MS = 2_000;

export interface SeenInput {
  type: string;
  /** Electron reports repeat in ``modifiers`` ("isautorepeat"); a plain flag is accepted too. */
  modifiers?: string[];
  isAutoRepeat?: boolean;
  keyCode?: string;
}

/** Electron's ``input-event`` object → what the gate needs. The emitted keyboard events carry ``code``/``key``
 * (``keyCode`` only in some builds) — take whichever is there, the same for down and up (Codex r5). */
export function toSeen(input: Record<string, unknown>): SeenInput {
  const name = [input.code, input.key, input.keyCode].find((v) => typeof v === "string" && v !== "");
  const modifiers = Array.isArray(input.modifiers)
    ? input.modifiers.filter((m): m is string => typeof m === "string")
    : [];
  return { type: String(input.type ?? ""), modifiers, keyCode: name as string | undefined };
}

export class UserGestures {
  private readonly last = new Map<number, number>();
  /** Was the unused grant a mouse/touch press? Approvals take only those (Codex 43.02). */
  private readonly byPointer = new Map<number, boolean>();
  private readonly heldKeys = new Map<number, Set<string>>();

  constructor(private readonly now: () => number = Date.now) {}

  /** Called for every input Main sees for a WebContents. */
  seen(contentsId: number, input: SeenInput): void {
    switch (input.type) {
      case "mouseDown":
      case "touchStart":
        this.last.set(contentsId, this.now());
        this.byPointer.set(contentsId, true);
        return;
      case "mouseUp":
      case "touchEnd":
        if (this.last.has(contentsId)) this.last.set(contentsId, this.now()); // the same, unused press
        return;
      case "rawKeyDown":
      case "keyDown": {
        const repeat =
          Boolean(input.isAutoRepeat) ||
          (input.modifiers ?? []).some(
            (m) => m.toLowerCase() === "isautorepeat",
          );
        const key = (input.keyCode ?? "?").toLowerCase();
        const held = this.heldKeys.get(contentsId) ?? new Set<string>();
        if (repeat || held.has(key)) return;
        held.add(key);
        this.heldKeys.set(contentsId, held);
        this.last.set(contentsId, this.now());
        this.byPointer.set(contentsId, false);
        return;
      }
      case "keyUp":
        this.heldKeys
          .get(contentsId)
          ?.delete((input.keyCode ?? "?").toLowerCase());
        return;
      default:
        return; // mouseMove, wheel, char …: no grant
    }
  }

  /** Did Noah press something in this WebContents within the last ``GESTURE_WINDOW_MS`` (not used up)? */
  recent(contentsId: number): boolean {
    const at = this.last.get(contentsId);
    return at !== undefined && this.now() - at <= GESTURE_WINDOW_MS;
  }

  /** Like ``recent``, but the grant is used up: one press = one decision. ``pointerOnly``: a key press never
   * counts (approvals — PLAN §11 „nur per Klick“, Codex 43.02); a key grant is then left for window buttons. */
  take(contentsId: number, pointerOnly = false): boolean {
    const ok =
      this.recent(contentsId) &&
      (!pointerOnly || this.byPointer.get(contentsId) === true);
    if (ok) this.last.delete(contentsId);
    return ok;
  }

  /** The page lost focus: a key released elsewhere never reaches it — no key counts as held (Codex r6). */
  blurred(contentsId: number): void {
    this.heldKeys.delete(contentsId);
  }

  forget(contentsId: number): void {
    this.last.delete(contentsId);
    this.byPointer.delete(contentsId);
    this.heldKeys.delete(contentsId);
  }
}
