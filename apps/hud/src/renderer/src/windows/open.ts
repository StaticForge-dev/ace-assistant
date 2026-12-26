/**
 * A window Ace opened (ui.open_window, standard apps) arrives on every HUD page; each page shows the ones for
 * its own screen. The page whose screen it is also follows the window's workspace, so what Ace opened is
 * actually visible instead of hiding in another workspace.
 */
import { useHud } from "../state/hud";
import { windowStore } from "./store";

export function openAceWindow(payload: unknown): void {
  const store = windowStore.getState();
  store.openWindow(payload);
  const id = (payload as { id?: unknown } | null)?.id;
  const opened = windowStore.getState().windows.find((w) => w.window.id === id);
  if (!opened) return;
  const view = window.ace?.view ?? "os";
  const mine =
    opened.window.monitor === view ||
    (view === "os" && opened.window.monitor === "overlay");
  if (!mine) return;
  windowStore.getState().setWorkspace(opened.window.workspace);
  useHud.getState().set({ workspace: opened.window.workspace });
}
