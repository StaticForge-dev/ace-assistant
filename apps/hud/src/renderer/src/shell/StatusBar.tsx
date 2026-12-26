import { useEffect, useState } from "react";
import { useHud, type DeskStatus } from "../state/hud";
import { openApp } from "./Dock";
import { useVoice, type VoiceState } from "../state/voice";

const VOICE_TEXT: Record<VoiceState, string> = {
  offline: "Stimme nicht verbunden",
  sleeping: "schläft",
  listening: "hört zu",
  thinking: "denkt nach",
  speaking: "spricht",
};

function useClock(): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 1_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

function Vital({
  label,
  value,
  unit,
}: {
  label: string;
  value: number | null;
  unit: string;
}) {
  return (
    <div className="vital">
      <span className="vital__label">{label}</span>
      <span className="vital__value" data-unknown={value === null}>
        {value === null ? "–" : `${value}${unit}`}
      </span>
    </div>
  );
}

export function StatusBar({ revealed }: { revealed: boolean }) {
  const now = useClock();
  const voice = useVoice((s) => s.state);
  const { desktop, cpu, ram, fps, status } = useHud();
  return (
    <header
      className={`statusbar reveal reveal--top${revealed ? " is-in" : ""}`}
    >
      <div className="ace-mark">
        <span
          className="ace-mark__glyph"
          data-state={voice}
          aria-hidden="true"
        />
        <div>
          <div className="ace-mark__name">Ace</div>
          <div className="ace-mark__state">{VOICE_TEXT[voice]}</div>
        </div>
      </div>

      <div className="clock" aria-label="Uhrzeit">
        <div className="clock__time">
          {now.toLocaleTimeString("de-DE", {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          })}
        </div>
        <div className="clock__date">
          {now.toLocaleDateString("de-DE", {
            weekday: "long",
            day: "numeric",
            month: "long",
          })}
        </div>
      </div>

      <div className="vitals">
        <div
          className="link-chip"
          data-connected={desktop.connected}
          title={desktop.connected ? "Desktop verbunden" : desktop.reason}
        >
          <span className="link-chip__dot" aria-hidden="true" />
          {desktop.connected ? "Desktop verbunden" : desktop.reason}
        </div>
        {status && desktop.connected && <JobsChip jobs={status.jobs} />}
        {status && desktop.connected && <SubsChip subs={status.subs} />}
        {status?.stopped && desktop.connected && (
          <button
            type="button"
            className="link-chip"
            data-connected={false}
            data-alarm="true"
            title="Not-Aus aktiv — Ace ändert nichts. Klick: Fenster „System“ mit „Not-Aus aufheben“. Oder sagen: „Not-Aus aufheben“, Telegram: /weiter"
            onClick={() => void openApp("system")}
          >
            <span className="link-chip__dot" aria-hidden="true" />
            NOT-AUS
          </button>
        )}
        {status?.budget?.spar && desktop.connected && (
          <div
            className="link-chip"
            data-connected={false}
            data-alarm="true"
            title={`Spar-Modus: ${status.budget.reason} — alles mit Kosten ist gesperrt, Gratis läuft weiter. config/budget.yaml prüfen.`}
          >
            <span className="link-chip__dot" aria-hidden="true" />
            Spar-Modus
          </div>
        )}
        <Vital label="CPU" value={cpu} unit=" %" />
        <Vital label="RAM" value={ram} unit=" %" />
        <Vital label="Bilder/s" value={fps} unit="" />
        <button
          type="button"
          className="minimize-btn"
          aria-label="Ace minimieren"
          title="Ace minimieren (Strg+M) — „Ace, wach auf“ oder die Taskleiste holt ihn zurück"
          onClick={() => window.ace?.minimize()}
        >
          <span aria-hidden="true" />
        </button>
      </div>
    </header>
  );
}

function JobsChip({ jobs }: { jobs: DeskStatus["jobs"] }) {
  const parts = [
    jobs.running ? `${jobs.running} läuft` : "",
    jobs.queued ? `${jobs.queued} wartet` : "",
    jobs.unclear ? `${jobs.unclear} unklar` : "",
  ].filter(Boolean);
  return (
    <div
      className="link-chip"
      data-connected={jobs.unclear === 0}
      title="Aufträge: laufend / wartend / Abgleich nötig (Fenster „Jobs“ und „Agenten“)"
    >
      <span className="link-chip__dot" aria-hidden="true" />
      {parts.length ? `Jobs: ${parts.join(" · ")}` : "Jobs: keine"}
    </div>
  );
}

const SUB_NAME = { claude: "Claude", codex: "Codex" } as const;

function subText(
  name: "claude" | "codex",
  s: DeskStatus["subs"]["claude"],
): string {
  if (s.state === "limit")
    return s.until
      ? `${SUB_NAME[name]}-Limit, weiter um ${s.until}`
      : `${SUB_NAME[name]}-Limit (seit ${s.seen})`;
  if (s.state === "login") return `${SUB_NAME[name]}: Anmeldung nötig`;
  if (s.state === "ok") return `${SUB_NAME[name]} ok`;
  return `${SUB_NAME[name]}: Status unbekannt`;
}

function SubsChip({ subs }: { subs: DeskStatus["subs"] }) {
  const bad =
    subs.claude.state === "limit" ||
    subs.claude.state === "login" ||
    subs.codex.state === "limit" ||
    subs.codex.state === "login";
  return (
    <div
      className="link-chip"
      data-connected={!bad}
      title="Abos laut letzter Antwort der CLI — „unbekannt“: seit dem Start nicht benutzt oder die genannte Wartezeit ist vorbei"
    >
      <span className="link-chip__dot" aria-hidden="true" />
      {subText("claude", subs.claude)} · {subText("codex", subs.codex)}
    </div>
  );
}
