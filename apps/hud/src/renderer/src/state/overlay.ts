import { create } from "zustand";

/**
 * Overlay state (monitor 1): subtitles, toasts and approval cards. Written by useAceEvents from desktop events;
 * the approval cards come from the main process WITHOUT their nonce.
 */
export type Tone = "info" | "live" | "warn" | "alarm";

export interface Toast {
  id: number;
  tone: Tone;
  text: string;
}

export interface ApprovalCard {
  id: string;
  tool: string;
  risk_text: string;
  args_preview: string;
  target: string;
  expires_at: string;
  /** Renderer clock when the card arrived (buttons arm a moment later). */
  shownAt: number;
  /** Set when a click was refused (e.g. desktop not connected). */
  problem?: string;
}

export interface Subtitle {
  who: "noah" | "ace";
  text: string;
  at: number;
}

export const MAX_TOASTS = 4;
/** Same cap as main's MAX_OPEN (main denies the rest) — the DOM never grows past it (Codex 43.07). */
export const MAX_APPROVALS = 8;
const TONES: readonly Tone[] = ["info", "live", "warn", "alarm"];

export interface OverlayStore {
  subtitle: Subtitle | null;
  toasts: Toast[];
  approvals: ApprovalCard[];
  showSubtitle(who: Subtitle["who"], text: string, at?: number): void;
  pushToast(tone: unknown, text: unknown): number | null;
  dismissToast(id: number): void;
  addApproval(card: unknown, now?: number): void;
  closeApproval(id: unknown): void;
  markProblem(id: string, problem: string): void;
}

let nextToast = 1;

function asCard(value: unknown, now: number): ApprovalCard | null {
  if (typeof value !== "object" || value === null) return null;
  const v = value as Record<string, unknown>;
  const fields = [
    "id",
    "tool",
    "risk_text",
    "args_preview",
    "target",
    "expires_at",
  ] as const;
  if (!fields.every((f) => typeof v[f] === "string")) return null;
  return {
    id: v.id as string,
    tool: v.tool as string,
    risk_text: v.risk_text as string,
    args_preview: v.args_preview as string,
    target: v.target as string,
    expires_at: v.expires_at as string,
    shownAt: now,
  };
}

export const useOverlay = create<OverlayStore>((set) => ({
  subtitle: null,
  toasts: [],
  approvals: [],
  showSubtitle: (who, text, at = Date.now()) => {
    const clean = text.trim().slice(0, 300);
    if (clean) set({ subtitle: { who, text: clean, at } });
  },
  pushToast: (tone, text) => {
    if (typeof text !== "string" || !text.trim()) return null;
    const id = nextToast++;
    const t: Tone = TONES.includes(tone as Tone) ? (tone as Tone) : "info";
    set((s) => ({
      toasts: [...s.toasts, { id, tone: t, text: text.slice(0, 300) }].slice(
        -MAX_TOASTS,
      ),
    }));
    return id;
  },
  dismissToast: (id) =>
    set((s) => ({ toasts: s.toasts.filter((t) => t.id !== id) })),
  addApproval: (value, now = Date.now()) => {
    const card = asCard(value, now);
    if (!card) return;
    set((s) => {
      // expired cards leave at admission, in the same step (Codex r1: main may already have pruned them)
      const open = s.approvals.filter((a) => Date.parse(a.expires_at) > now);
      if (open.some((a) => a.id === card.id) || open.length >= MAX_APPROVALS)
        return open.length === s.approvals.length ? s : { approvals: open };
      return { approvals: [...open, card] };
    });
  },
  closeApproval: (id) =>
    set((s) => ({ approvals: s.approvals.filter((a) => a.id !== id) })),
  markProblem: (id, problem) =>
    set((s) => ({
      approvals: s.approvals.map((a) => (a.id === id ? { ...a, problem } : a)),
    })),
}));
