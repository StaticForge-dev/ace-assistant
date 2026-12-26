import { useEffect, useRef, useState } from "react";
import { useSubtitles } from "../state/subtitles";
import { useHud } from "../state/hud";
import { clampVolume, toggleMute, useVoice } from "../state/voice";
import { connectVoice, type VoiceConnection } from "../voice/connection";
import { startVoiceReport } from "../voice/report";

const RETRY_MS = 5_000;
const LABEL = {
  offline: "Stimme nicht verbunden",
  sleeping: "Schläft — „Ace, wach auf“ weckt",
  listening: "Hört zu",
  thinking: "Denkt nach",
  speaking: "Spricht",
} as const;

/** Electron wraps errors from main as "Error invoking remote method '…': Error: <message>" — show only the message. */
export function friendlyError(message: string): string {
  return message.replace(
    /^Error invoking remote method '[^']+': (Error: )?/,
    "",
  );
}

export function VoiceBar({ revealed }: { revealed: boolean }) {
  const { state, heard, said, privateMode, muted, volume } = useVoice();
  const subtitles = useSubtitles();
  const audio = useRef<HTMLAudioElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const connection = useRef<VoiceConnection | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    if (audio.current) audio.current.volume = clampVolume(volume);
  }, [volume]);

  // connect, keep retrying while the voice server is not running, and reconnect after a drop
  useEffect(() => {
    let cancelled = false;
    let connecting = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const schedule = () => {
      clearTimeout(timer);
      if (!cancelled) timer = setTimeout(() => void attempt(), RETRY_MS);
    };
    const attempt = async () => {
      if (cancelled || connecting || !audio.current || !window.ace) return;
      connecting = true;
      try {
        const next = await connectVoice(audio.current);
        if (cancelled) next.close();
        else connection.current = next;
        setError("");
      } catch (exc) {
        setError(exc instanceof Error ? friendlyError(exc.message) : "");
        schedule();
      } finally {
        connecting = false;
      }
    };
    const unsubscribe = useVoice.subscribe((s) => {
      if (s.state !== "offline" || !connection.current) return;
      const dropped = connection.current;
      connection.current = null; // before close(): close() sets "offline" again
      dropped.close();
      schedule();
    });
    void attempt();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      unsubscribe();
      const open = connection.current;
      connection.current = null;
      open?.close();
    };
  }, []);

  useEffect(() => {
    if (!window.ace?.reportVoice) return;
    return startVoiceReport((s, level, muted) =>
      window.ace.reportVoice(s, level, muted),
    );
  }, []);

  // waveform from real frequency data (mic or Ace's voice)
  useEffect(() => {
    const el = canvas.current;
    const ctx = el?.getContext("2d");
    if (!el || !ctx) return;
    const bins = new Uint8Array(128);
    const bars = 48;
    let frame = 0;
    let rest: ReturnType<typeof setTimeout> | undefined;
    const draw = () => {
      // minimised: nobody sees the waveform — look again twice a second instead of drawing 60 times
      if (useHud.getState().minimized) {
        rest = setTimeout(() => {
          frame = requestAnimationFrame(draw);
        }, 500);
        return;
      }
      const { state: s } = useVoice.getState();
      const { width, height } = el;
      ctx.clearRect(0, 0, width, height);
      if (connection.current && s !== "offline")
        connection.current.spectrum(bins);
      else bins.fill(0);
      const tint =
        s === "speaking"
          ? "#ffffff"
          : s === "listening"
            ? "#c9ced6"
            : "#4a4d53";
      const w = width / bars;
      for (let i = 0; i < bars; i++) {
        const v = (bins[Math.floor((i / bars) * 64)] ?? 0) / 255;
        const h = Math.max(2, v * height * 0.9);
        ctx.fillStyle = tint;
        ctx.globalAlpha = 0.35 + v * 0.65;
        ctx.fillRect(i * w + w * 0.25, (height - h) / 2, w * 0.5, h);
      }
      frame = requestAnimationFrame(draw);
    };
    frame = requestAnimationFrame(draw);
    return () => {
      cancelAnimationFrame(frame);
      clearTimeout(rest);
    };
  }, []);

  const line =
    state === "speaking" || state === "thinking"
      ? said || heard
      : heard || said;

  return (
    <section
      className={`voicebar reveal${revealed ? " is-in" : ""}`}
      data-state={state}
      aria-label="Stimme"
    >
      <audio ref={audio} autoPlay />
      <div className="voicebar__status">
        <span className="voicebar__dot" aria-hidden="true" />
        <span>
          {muted ? "Mikro aus — Strg+Alt+M schaltet es an" : LABEL[state]}
        </span>
      </div>
      <canvas
        ref={canvas}
        className="voicebar__wave"
        width={336}
        height={40}
        aria-hidden="true"
      />
      <p className="voicebar__line" aria-live="polite">
        {state === "offline"
          ? error ||
            "Sprach-Server nicht erreichbar — `ace voice serve` starten."
          : line || "Sag etwas."}
      </p>
      <div className="voicebar__actions">
        <button
          className="voicebar__button"
          disabled={state === "offline"}
          title={
            state === "sleeping"
              ? "Ace hört wieder zu"
              : "Ace hört auf zuzuhören — „Ace, wach auf“ weckt ihn"
          }
          onClick={() => {
            const waking = state === "sleeping";
            // the server confirms the real state too; this keeps the button honest if a message got lost
            void (waking ? window.ace.voice.wake() : window.ace.voice.sleep())
              .then(() =>
                useVoice
                  .getState()
                  .set({ state: waking ? "listening" : "sleeping" }),
              )
              .catch(() => undefined);
          }}
        >
          {state === "sleeping" ? "Wecken" : "Schlafen"}
        </button>
        <button
          className="voicebar__button"
          aria-pressed={privateMode}
          disabled={state === "offline"}
          onClick={() =>
            void window.ace.voice
              .setPrivate(!privateMode)
              .then((on) => useVoice.getState().set({ privateMode: on }))
              .catch(() => undefined)
          }
        >
          {privateMode ? "Privat an" : "Privat aus"}
        </button>
        <button
          className="voicebar__button"
          aria-pressed={muted}
          title="Mikro für Ace aus/an (Strg+Alt+M) — aus: Ace hört gar nichts, auch nicht „Ace, wach auf“"
          onClick={() => toggleMute()}
        >
          {muted ? "Mikro aus" : "Mikro an"}
        </button>
        <button
          className="voicebar__button"
          aria-pressed={subtitles.on}
          title="Untertitel im Overlay ein- oder ausblenden"
          onClick={() => subtitles.setOn(!subtitles.on)}
        >
          {subtitles.on ? "Untertitel an" : "Untertitel aus"}
        </button>
        <label
          className="voicebar__volume"
          title="Wie laut Ace spricht (nur seine Stimme)"
        >
          <span>Lautstärke {Math.round(volume * 100)} %</span>
          <input
            type="range"
            min={0}
            max={100}
            step={5}
            value={Math.round(volume * 100)}
            aria-label="Lautstärke von Ace"
            onChange={(e) =>
              useVoice
                .getState()
                .set({ volume: clampVolume(Number(e.target.value) / 100) })
            }
          />
        </label>
      </div>
    </section>
  );
}
