import "./theme/tokens.css";
import "./shell/shell.css";
import type { Workspace } from "@ace/protocol";
import { useEffect, useMemo } from "react";
import { BrainGalaxy, demoState } from "./core/BrainGalaxy";
import { Overlay } from "./overlay/Overlay";
import { APPS } from "../../shared/apps";
import { CommandPalette, type Command } from "./shell/CommandPalette";
import { Toasts } from "./overlay/Overlay";
import { Dock, openApp } from "./shell/Dock";
import { restoreOnWake } from "./shell/restoreOnWake";
import { StatusBar } from "./shell/StatusBar";
import { useIgnition } from "./shell/useIgnition";
import { VoiceBar } from "./shell/VoiceBar";
import { WORKSPACES, Workspaces } from "./shell/Workspaces";
import { SideScreen } from "./side/SideScreen";
import { useHud } from "./state/hud";
import { useSubtitles } from "./state/subtitles";
import { useAceEvents } from "./state/useAceEvents";
import { toggleMute, useVoice } from "./state/voice";
import { WindowLayer } from "./windows/WindowLayer";
import { openAceWindow } from "./windows/open";
import { runWindowAction } from "./windows/runAction";
import { windowStore } from "./windows/store";

const GALAXY_REFRESH_MS = 180_000;

function AceOs() {
  const ignition = useIgnition();
  useAceEvents(openAceWindow);
  const set = useHud((s) => s.set);
  const workspace = useHud((s) => s.workspace);
  const liveState = useVoice((s) => s.state);
  const voiceLevel = useVoice((s) => s.level);
  // design preview in a plain browser only (never inside Ace-OS, where window.ace exists)
  const demo = useMemo(demoState, []);
  const voiceState = demo ?? liveState;

  useEffect(() => restoreOnWake(), []);

  const connected = useHud((s) => s.desktop.connected);
  useEffect(() => {
    if (!connected) return;
    const ask = () => void window.ace?.brainGraph();
    ask();
    const timer = setInterval(ask, GALAXY_REFRESH_MS);
    return () => clearInterval(timer);
  }, [connected]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!event.ctrlKey || event.altKey || event.key.toLowerCase() !== "m")
        return;
      event.preventDefault();
      window.ace?.minimize();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // one workspace for the whole shell: tabs, palette and window manager
  useEffect(() => {
    windowStore.getState().setWorkspace(workspace);
  }, [workspace]);

  const commands = useMemo<Command[]>(
    () => [
      ...APPS.map((a) => ({
        id: `app.${a.id}`,
        label: `App ${a.label} öffnen — ${a.hint}`,
        run: () => void openApp(a.id),
      })),
      {
        id: "ace.minimize",
        label:
          "Ace minimieren — Stimme hört weiter, „Ace, wach auf“ holt ihn zurück",
        keys: "Strg+M",
        run: () => window.ace?.minimize(),
      },
      {
        id: "voice.mute",
        label: "Mikro für Ace aus/an — aus: Ace hört gar nichts",
        keys: "Strg+Alt+M",
        run: () => toggleMute(),
      },
      {
        id: "ui.subtitles",
        label: "Untertitel ein-/ausblenden",
        run: () => {
          const { on, setOn } = useSubtitles.getState();
          setOn(!on);
        },
      },
      ...([1, 2, 3] as const).flatMap((slot) => [
        {
          id: `layout.save.${slot}`,
          label: `Layout ${slot} speichern — offene App-Fenster dieses Arbeitsbereichs`,
          run: () =>
            window.dispatchEvent(
              new CustomEvent("ace-layout", {
                detail: { action: "save", slot },
              }),
            ),
        },
        {
          id: `layout.load.${slot}`,
          label: `Layout ${slot} laden — öffnet die gespeicherten App-Fenster an ihrem Platz`,
          run: () =>
            window.dispatchEvent(
              new CustomEvent("ace-layout", {
                detail: { action: "load", slot },
              }),
            ),
        },
      ]),
      ...WORKSPACES.map((w, i) => ({
        id: `workspace.${w.id}`,
        label: `Arbeitsbereich ${w.label} öffnen`,
        keys: `Strg+${i + 1}`,
        run: () => set({ workspace: w.id as Workspace }),
      })),
    ],
    [set],
  );

  return (
    <main className="os" data-view="os">
      {/* Noah 2026-11-17: the background is his Brain (the Obsidian vault) as a galaxy — nothing to click in it */}
      <div className="os__layer os__layer--space">
        <BrainGalaxy
          state={voiceState}
          level={voiceLevel}
          ignition={ignition}
          demo={demo !== null}
          onFps={(fps) => useHud.getState().set({ fps: Math.round(fps) })}
        />
      </div>
      <div className="os__windows">
        <WindowLayer onAction={runWindowAction} />
      </div>
      <StatusBar revealed={ignition > 0.45} />
      <Workspaces revealed={ignition > 0.6} />
      <Dock side="left" revealed={ignition > 0.65} />
      <Dock side="right" revealed={ignition > 0.65} />
      <VoiceBar revealed={ignition > 0.7} />
      <Toasts />
      <CommandPalette commands={commands} />
    </main>
  );
}

export function App() {
  const view = window.ace?.view ?? "os";
  if (view === "overlay") return <Overlay />;
  if (view === "side") return <SideScreen />;
  return <AceOs />;
}
