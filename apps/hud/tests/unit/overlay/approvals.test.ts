import { beforeEach, describe, expect, it } from "vitest";
import {
  ARM_MS,
  ApprovalGate,
  parseApproval,
} from "../../../src/main/approvals";
import {
  useOverlay,
  MAX_TOASTS,
} from "../../../src/renderer/src/state/overlay";
import { applyAceEvent } from "../../../src/renderer/src/state/useAceEvents";
import { asSideMode, useSide } from "../../../src/renderer/src/state/side";
import {
  prettyArgs,
  remaining,
} from "../../../src/renderer/src/overlay/Overlay";

const T0 = Date.parse("2026-09-17T12:00:00Z");
const sent: unknown[] = [];
const deliver = (message: unknown) => (sent.push(message), true);
const offline = () => false;
const request = (over: Record<string, unknown> = {}) => ({
  id: "apr-0123456789abcdef",
  tool: "payment.purchase",
  risk_text: "Käufe brauchen Noahs Freigabe",
  args_preview: '{"euro":30,"item":"Mikro"}',
  target: "desktop",
  expires_at: "2026-09-17T12:05:00Z",
  nonce: "a".repeat(32),
  ...over,
});

describe("ApprovalGate (main process)", () => {
  it("keeps the nonce in main: the renderer card has none", () => {
    const gate = new ApprovalGate(() => T0);
    const card = gate.offer(request());
    expect(card).not.toBeNull();
    expect(Object.keys(card!)).not.toContain("nonce");
  });

  it("rejects malformed requests", () => {
    const gate = new ApprovalGate(() => T0);
    expect(gate.offer(null)).toBeNull();
    expect(gate.offer(request({ nonce: "short" }))).toBeNull();
    expect(gate.offer(request({ id: "../evil" }))).toBeNull();
    expect(gate.offer(request({ args_preview: "x".repeat(2001) }))).toBeNull();
    expect(gate.offer(request({ expires_at: "morgen" }))).toBeNull();
    expect(parseApproval(request())?.nonce).toBe("a".repeat(32));
  });

  it("approval is armed only after the card was shown for a moment, and decides once", () => {
    let now = T0;
    const gate = new ApprovalGate(() => now);
    gate.offer(request());
    now += ARM_MS * 5; // received long ago, but never on screen (overlay still loading)
    expect(gate.decide("apr-0123456789abcdef", "approved", deliver)).toMatch(
      /Zu schnell/,
    );
    gate.markShown("apr-0123456789abcdef");
    expect(gate.decide("apr-0123456789abcdef", "approved", deliver)).toMatch(
      /Zu schnell/,
    );
    gate.unshowAll(); // overlay reloads: reading starts over
    now += ARM_MS;
    expect(gate.decide("apr-0123456789abcdef", "approved", deliver)).toMatch(
      /Zu schnell/,
    );
    gate.markShown("apr-0123456789abcdef");
    now += ARM_MS;
    expect(gate.decide("apr-0123456789abcdef", "approved", offline)).toMatch(
      /bleibt offen/,
    ); // Codex 18.16: the desktop was away — the card is not used up
    sent.length = 0;
    expect(gate.decide("apr-0123456789abcdef", "approved", deliver)).toBeNull();
    expect(sent).toEqual([
      {
        kind: "approval.decide",
        payload: {
          id: "apr-0123456789abcdef",
          nonce: "a".repeat(32),
          decision: "approved",
        },
      },
    ]);
    expect(gate.decide("apr-0123456789abcdef", "approved", deliver)).toMatch(
      /nicht mehr offen/,
    );
  });

  it("deny needs no waiting; expired, unknown ids and bad decisions are refused", () => {
    let now = T0;
    const gate = new ApprovalGate(() => now);
    gate.offer(request());
    expect(gate.decide("apr-0123456789abcdef", "yes", deliver)).toMatch(/Ungültig/);
    expect(gate.decide("apr-other", "denied", deliver)).toMatch(/nicht mehr offen/);
    expect(gate.decide("apr-0123456789abcdef", "denied", deliver)).toBeNull();
    gate.offer(request({ id: "apr-2" }));
    now = Date.parse("2026-09-17T12:06:00Z");
    expect(gate.decide("apr-2", "approved", deliver)).toMatch(/abgelaufen/);
    expect(gate.pending()).toEqual([]);
  });

  it("a card closed by the desktop can no longer be decided", () => {
    const gate = new ApprovalGate(() => T0);
    gate.offer(request());
    gate.close("apr-0123456789abcdef");
    expect(gate.pending()).toEqual([]);
  });
});

describe("overlay store and events", () => {
  beforeEach(() =>
    useOverlay.setState({ subtitle: null, toasts: [], approvals: [] }),
  );

  it("voice events become subtitles for Noah and Ace", () => {
    applyAceEvent("voice", { type: "transcript", text: "Öffne YouTube" });
    expect(useOverlay.getState().subtitle).toMatchObject({
      who: "noah",
      text: "Öffne YouTube",
    });
    applyAceEvent("voice", { type: "say", text: "Erledigt." });
    expect(useOverlay.getState().subtitle).toMatchObject({ who: "ace" });
  });

  it("toasts are bounded and get a safe tone", () => {
    for (let i = 0; i < MAX_TOASTS + 3; i++)
      applyAceEvent("toast", { tone: "boom", text: `t${i}` });
    const { toasts } = useOverlay.getState();
    expect(toasts).toHaveLength(MAX_TOASTS);
    expect(toasts.every((t) => t.tone === "info")).toBe(true);
    applyAceEvent("toast", { tone: "alarm", text: "" });
    expect(useOverlay.getState().toasts).toHaveLength(MAX_TOASTS);
  });

  it("approval cards open once and close on approval.closed", () => {
    const { nonce: _n, ...card } = request();
    applyAceEvent("approval", card);
    applyAceEvent("approval", card);
    expect(useOverlay.getState().approvals).toHaveLength(1);
    applyAceEvent("approval.closed", { id: card.id });
    expect(useOverlay.getState().approvals).toEqual([]);
    applyAceEvent("approval", { id: 1 });
    expect(useOverlay.getState().approvals).toEqual([]);
  });

  it("card helpers: countdown and full, readable arguments", () => {
    expect(remaining("2026-09-17T12:05:00Z", T0)).toBe("5:00");
    expect(remaining("2026-09-17T12:00:00Z", T0 + 5000)).toBe("0:00");
    expect(prettyArgs('{"a":1}')).toBe('{\n  "a": 1\n}');
    expect(prettyArgs("kein json")).toBe("kein json");
  });
});

describe("side screen mode", () => {
  beforeEach(() => useSide.setState({ mode: "float" }));

  it("takes the mode from the desktop and ignores anything else", () => {
    applyAceEvent("side.mode", { mode: "full" });
    expect(useSide.getState().mode).toBe("full");
    applyAceEvent("side.mode", { mode: "quatsch" });
    expect(useSide.getState().mode).toBe("full"); // unchanged, never guessed
    applyAceEvent("side.mode", { mode: "float" });
    expect(useSide.getState().mode).toBe("float");
    expect(asSideMode("full")).toBe("full");
    expect(asSideMode(2)).toBeNull();
  });
});
