/**
 * Overlay on monitor 1 (PLAN §11): transparent and click-through. Passive: subtitles and toasts. Interactive only
 * while the pointer is over an approval card — then the main process lets clicks reach this window.
 */
import "./overlay.css";
import {
  AnimatePresence,
  motion,
  useDragControls,
  useIsPresent,
  useReducedMotion,
  type DragControls,
} from "motion/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useAceEvents } from "../state/useAceEvents";
import { useOverlay, type ApprovalCard, type Toast } from "../state/overlay";
import { useSubtitles } from "../state/subtitles";
import {
  miniLook,
  useMini,
  waveHeights,
  WAVE_BARS,
  type MiniStore,
} from "../state/mini";

export const SUBTITLE_MS = 6_000;
export const ARM_MS = 800; // same as the main process gate
const TOAST_MS = { info: 6_000, live: 6_000, warn: 9_000, alarm: 12_000 };

export function remaining(expiresAt: string, now: number): string {
  const s = Math.max(0, Math.ceil((Date.parse(expiresAt) - now) / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** Indented JSON for the card; falls back to the raw text — Noah must see everything he approves. Re-indents
 * the TEXT, never parse → stringify: that rounds 9007199254740993 or 1e400 to other values (Codex 43.01). */
/** Deeper or longer than this: the raw text (a 2000-char preview must never blow up — Codex 43.r1.01). */
const PRETTY_MAX_DEPTH = 12;
const PRETTY_MAX_OUT = 20_000;

export function prettyArgs(preview: string): string {
  try {
    JSON.parse(preview);
    let out = "";
    let depth = 0;
    let inString = false;
    let escaped = false;
    let opened = false; // a { or [ waits for its first item: an empty {} / [] stays on one line
    const line = () => "\n" + "  ".repeat(depth);
    for (const ch of preview) {
      if (depth > PRETTY_MAX_DEPTH || out.length > PRETTY_MAX_OUT)
        return preview;
      if (inString) {
        out += ch;
        if (escaped) escaped = false;
        else if (ch === "\\") escaped = true;
        else if (ch === '"') inString = false;
        continue;
      }
      if (/\s/.test(ch)) continue;
      if (ch === "}" || ch === "]") {
        depth--;
        out += opened ? ch : line() + ch;
        opened = false;
        continue;
      }
      if (opened) {
        out += line();
        opened = false;
      }
      if (ch === '"') {
        inString = true;
        out += ch;
      } else if (ch === "{" || ch === "[") {
        depth++;
        out += ch;
        opened = true;
      } else if (ch === ",") out += "," + line();
      else if (ch === ":") out += ": ";
      else out += ch;
    }
    return out;
  } catch {
    return preview;
  }
}

function useNow(periodMs: number): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), periodMs);
    return () => clearInterval(t);
  }, [periodMs]);
  return now;
}

function Subtitles() {
  const subtitle = useOverlay((s) => s.subtitle);
  const on = useSubtitles((s) => s.on); // off by default (Noah 2026-09-21)
  const now = useNow(500);
  const visible = on && subtitle !== null && now - subtitle.at < SUBTITLE_MS;
  return (
    <div className="ov-subtitles" aria-live="polite">
      <AnimatePresence>
        {visible && (
          <motion.p
            key={subtitle.at}
            className="ov-subtitle"
            data-who={subtitle.who}
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -6 }}
            transition={{ duration: 0.26, ease: [0.16, 1, 0.3, 1] }}
          >
            <span className="ov-subtitle__who">
              {subtitle.who === "noah" ? "Du" : "Ace"}
            </span>
            {subtitle.text}
          </motion.p>
        )}
      </AnimatePresence>
    </div>
  );
}

function ToastItem({ toast }: { toast: Toast }) {
  const dismiss = useOverlay((s) => s.dismissToast);
  useEffect(() => {
    const t = setTimeout(() => dismiss(toast.id), TOAST_MS[toast.tone]);
    return () => clearTimeout(t);
  }, [dismiss, toast.id, toast.tone]);
  return (
    <motion.div
      layout
      className="ov-toast"
      data-tone={toast.tone}
      role={toast.tone === "alarm" ? "alert" : "status"}
      initial={{ opacity: 0, x: 24 }}
      animate={{ opacity: 1, x: 0 }}
      exit={{ opacity: 0, x: 24 }}
      transition={{ duration: 0.26, ease: [0.16, 1, 0.3, 1] }}
    >
      {toast.text}
    </motion.div>
  );
}

export function Toasts() {
  const toasts = useOverlay((s) => s.toasts);
  return (
    <div className="ov-toasts">
      <AnimatePresence>
        {toasts.map((t) => (
          <ToastItem key={t.id} toast={t} />
        ))}
      </AnimatePresence>
    </div>
  );
}

function Card({
  card,
  now,
  drag,
  onSettled,
}: {
  card: ApprovalCard;
  now: number;
  drag: DragControls;
  onSettled: () => void;
}) {
  const close = useOverlay((s) => s.closeApproval);
  const markProblem = useOverlay((s) => s.markProblem);
  const [sending, setSending] = useState(false);
  const present = useIsPresent(); // false while the card only fades out — it takes no clicks then
  const armed = now - card.shownAt >= ARM_MS;
  const expired = Date.parse(card.expires_at) <= now;

  useEffect(() => {
    if (expired) close(card.id);
  }, [card.id, close, expired]);

  const args = useMemo(() => prettyArgs(card.args_preview), [card.args_preview]);
  // Only a real pointer click on this button decides (Codex 43.02): the press must start on THIS button of
  // this live card while it is armed, and the click must be pointer-made (a keyboard "click" has detail 0).
  // Main enforces it too — an approval accepts only a mouse/touch press (userGesture).
  const pressed = useRef<"approved" | "denied" | null>(null);
  const live = present && !expired;
  const press = (event: React.PointerEvent, decision: "approved" | "denied") => {
    pressed.current =
      event.isTrusted && live && (decision === "denied" || armed)
        ? decision
        : null;
  };
  const answer = (event: React.MouseEvent, decision: "approved" | "denied") => {
    const started = pressed.current === decision;
    pressed.current = null;
    if (!started || !live || event.detail === 0 || !event.nativeEvent.isTrusted)
      return;
    if (!window.ace || sending) return;
    setSending(true);
    void window.ace
      .decideApproval(card.id, decision)
      .then((problem) => {
        if (problem) markProblem(card.id, problem);
        // sent: the desktop closes the card (approval.closed) and reports the result as a toast
      })
      .catch(() =>
        markProblem(card.id, "Freigabe konnte nicht gesendet werden"),
      )
      .finally(() => setSending(false));
  };

  return (
    <motion.article
      layout
      className="ov-card"
      data-approval-id={card.id}
      data-exiting={present ? undefined : "true"}
      aria-label={`Freigabe: ${card.risk_text}`}
      onAnimationComplete={onSettled} // it may have slid under a resting pointer: check again
      onLayoutAnimationComplete={onSettled}
      initial={{ opacity: 0, x: 40, scale: 0.98 }}
      animate={{ opacity: 1, x: 0, scale: 1 }}
      exit={{ opacity: 0, x: 40 }}
      transition={{ duration: 0.3, ease: [0.16, 1, 0.3, 1] }}
    >
      <header
        className="ov-card__head"
        title="Zum Verschieben ziehen"
        onPointerDown={(event) => drag.start(event)}
      >
        <span className="ov-card__badge">Freigabe nötig</span>
        <span className="ov-card__timer" title="Läuft ab in">
          {remaining(card.expires_at, now)}
        </span>
      </header>
      <p className="ov-card__risk">{card.risk_text}</p>
      <p className="ov-card__tool">
        {card.tool} <span>· {card.target}</span>
      </p>
      <pre className="ov-card__args">{args}</pre>
      {card.problem && (
        <p className="ov-card__problem" role="alert">
          {card.problem}
        </p>
      )}
      <footer className="ov-card__actions">
        <button
          className="ov-button"
          disabled={sending}
          onPointerDown={(event) => press(event, "denied")}
          onClick={(event) => answer(event, "denied")}
        >
          Ablehnen
        </button>
        <button
          className="ov-button ov-button--approve"
          data-armed={armed}
          disabled={!armed || sending}
          onPointerDown={(event) => press(event, "approved")}
          onClick={(event) => answer(event, "approved")}
        >
          Freigeben
        </button>
      </footer>
    </motion.article>
  );
}

function Approvals({
  bounds,
}: {
  bounds: React.RefObject<HTMLElement | null>;
}) {
  const approvals = useOverlay((s) => s.approvals);
  const now = useNow(250);
  const hovering = useRef(false);
  const dragging = useRef(false);
  const drag = useDragControls();
  const stack = useRef<HTMLDivElement>(null);

  const pointer = useRef<{ x: number; y: number } | null>(null);

  const apply = (on: boolean) => {
    if (hovering.current === on) return;
    hovering.current = on;
    window.ace?.setOverlayInteractive(on);
  };

  const reconcile = () => {
    const live = () =>
      stack.current?.querySelector(
        '[data-approval-id]:not([data-exiting="true"])',
      ) != null;
    if (dragging.current) {
      apply(live()); // the pointer may outrun the cards mid-drag; without a live card even a drag lets go
      return;
    }
    const at = pointer.current;
    const under = at ? document.elementFromPoint(at.x, at.y) : null;
    const card = under?.closest(
      '[data-approval-id]:not([data-exiting="true"])',
    );
    apply(Boolean(card && stack.current?.contains(card)));
  };

  const track = (x: number, y: number) => {
    pointer.current = { x, y };
    reconcile(); // cheap (one hit test) — no frame wait: frames stall in an occluded window
  };

  // the overlay gets forwarded mouse moves even while click-through: a card that appears under a resting
  // pointer, or one that leaves, is noticed on the next move or the next change of the stack
  useEffect(() => {
    const move = (event: PointerEvent | MouseEvent) =>
      track(event.clientX, event.clientY);
    window.addEventListener("pointermove", move);
    window.addEventListener("mousemove", move);
    return () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("mousemove", move);
    };
  }, []);

  useEffect(() => {
    reconcile(); // after every change of the cards (committed DOM, incl. the exiting marks)
  }, [approvals]);

  return (
    <motion.div
      ref={stack}
      className="ov-approvals"
      drag
      dragControls={drag}
      dragListener={false}
      dragMomentum={false}
      dragConstraints={bounds}
      dragElastic={0}
      onDragStart={() => {
        dragging.current = true;
      }}
      onDragEnd={(event) => {
        dragging.current = false;
        const { clientX, clientY } = event as PointerEvent;
        pointer.current = { x: clientX, y: clientY };
        reconcile();
      }}
      onPointerEnter={(event) => track(event.clientX, event.clientY)}
      onPointerLeave={(event) => track(event.clientX, event.clientY)}
    >
      <AnimatePresence onExitComplete={reconcile}>
        {approvals.map((card) => (
          <Card
            key={card.id}
            card={card}
            now={now}
            drag={drag}
            onSettled={reconcile}
          />
        ))}
      </AnimatePresence>
    </motion.div>
  );
}

const MINI_LABEL = {
  asleep: "Ace schläft",
  listening: "Ace hört zu",
  thinking: "Ace denkt nach",
  speaking: "Ace spricht",
  muted: "Mikro aus — Strg+Alt+M schaltet es an",
} as const;

/** The short word next to the waveform. */
const MINI_WORD = {
  asleep: "schläft",
  listening: "hört zu",
  thinking: "denkt",
  speaking: "spricht",
  muted: "Mikro aus",
} as const;

/**
 * Mini voice indicator (Noah 2026-09-25: "damit ich gerade weiß, okay, er hört aktiv zu"; 2026-10-13: „geiler,
 * mehr animiert"): only while Ace-OS is minimised, top centre, click-through. A glowing orb that swells with the
 * real level, a waveform in which the last moments of Noah's (listening) or Ace's (speaking) voice ripple
 * outwards, the state as a word. Thinking = a travelling wave + a turning rim, asleep = the orb breathes.
 * Real levels only — silence is a flat line.
 */
export function MiniVoice() {
  const minimized = useMini((s) => s.minimized);
  const state = useMini((s) => s.state);
  const level = useMini((s) => s.level);
  const muted = useMini((s) => s.muted);
  const at = useMini((s) => s.at);
  const now = useNow(1_000); // Ace-OS went silent (hung, closed): the indicator must not stay frozen
  const [history, setHistory] = useState<number[]>([]);
  useEffect(() => {
    // every real level that arrives (≤ 15/s) moves the wave one step; a new state starts it flat
    setHistory((h) => [...h.slice(-(WAVE_BARS - 1)), level]);
  }, [level, at]);
  useEffect(() => setHistory([]), [state, minimized]);
  return (
    <MiniVoiceView
      minimized={minimized}
      state={state}
      level={level}
      history={history}
      muted={muted}
      at={at}
      now={now}
    />
  );
}

export function MiniVoiceView({
  minimized,
  state,
  level,
  history,
  muted = false,
  at,
  now,
}: Pick<MiniStore, "minimized" | "state" | "level"> & {
  history?: readonly number[];
  muted?: boolean;
  at?: number;
  now?: number;
}) {
  const look = miniLook({ minimized, state, at, muted }, now);
  const voiced = look === "listening" || look === "speaking";
  const heights = waveHeights(voiced ? (history ?? [level]) : []);
  const glow = voiced ? Math.min(1, Math.max(0, level)) : 0;
  return (
    <AnimatePresence>
      {look && (
        <motion.div
          key="mini"
          className="ov-mini"
          data-look={look}
          role="status"
          aria-label={MINI_LABEL[look]}
          title={MINI_LABEL[look]}
          style={{ "--l": glow } as React.CSSProperties}
          layout
          initial={{ opacity: 0, y: -10, scale: 0.92 }}
          animate={{ opacity: 1, y: 0, scale: 1 }}
          exit={{ opacity: 0, y: -10, scale: 0.92 }}
          transition={{ duration: 0.28, ease: [0.16, 1, 0.3, 1] }}
        >
          <span className="ov-mini__rim" aria-hidden="true" />
          {look === "muted" ? (
            <svg
              className="ov-mini__mic"
              viewBox="0 0 24 24"
              aria-hidden="true"
            >
              <rect x="9" y="3" width="6" height="11" rx="3" />
              <path d="M5 11a7 7 0 0 0 14 0M12 18v3" />
              <path className="ov-mini__slash" d="M4 4l16 16" />
            </svg>
          ) : (
            <span
              className={
                look === "asleep" ? "ov-mini__orb ov-mini__dot" : "ov-mini__orb"
              }
              aria-hidden="true"
            />
          )}
          {look !== "asleep" && look !== "muted" && (
            <span className="ov-mini__wave" aria-hidden="true">
              {heights.map((h, i) => (
                <span
                  key={i}
                  className="ov-mini__bar"
                  style={
                    {
                      "--h": h,
                      "--i": Math.abs(i - Math.floor(WAVE_BARS / 2)),
                    } as React.CSSProperties
                  }
                />
              ))}
            </span>
          )}
          <span className="ov-mini__word" aria-hidden="true">
            {MINI_WORD[look]}
          </span>
        </motion.div>
      )}
    </AnimatePresence>
  );
}

export function Overlay() {
  useAceEvents();
  const reduced = useReducedMotion();
  const screen = useRef<HTMLElement>(null);
  return (
    <main
      ref={screen}
      className="overlay"
      data-view="overlay"
      data-reduced={reduced ? "true" : "false"}
    >
      <MiniVoice />
      <Toasts />
      <Approvals bounds={screen} />
      <Subtitles />
    </main>
  );
}
