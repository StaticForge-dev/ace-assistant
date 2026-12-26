import { useOverlay } from "../state/overlay";
import { collectForm, type FormValue } from "./formValues";
import { windowStore } from "./store";

/** A window action button: the HUD only names window + button, the desktop decides what it means. A form's
 * submit button also sends what Noah typed (the desktop checks it against the fields it sent). Shared by
 * Ace-OS and the side screen — a button there used to do nothing (Codex 43.04). */
export function runWindowAction(
  windowId: string,
  action: { id: string },
): void {
  const managed = windowStore
    .getState()
    .windows.find((w) => w.window.id === windowId);
  let values: Record<string, FormValue> | undefined;
  if (
    managed?.window.type === "form" &&
    action.id === managed.window.data.submit
  ) {
    const collected = collectForm(windowId, managed.window.data);
    if ("problem" in collected) {
      useOverlay.getState().pushToast("warn", collected.problem);
      return;
    }
    values = collected.values;
  }
  void window.ace?.windowAction(windowId, action.id, values).then((problem) => {
    if (problem) useOverlay.getState().pushToast("warn", problem);
  });
}
