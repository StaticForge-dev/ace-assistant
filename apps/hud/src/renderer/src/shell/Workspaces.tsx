import type { Workspace } from "@ace/protocol";
import { useEffect } from "react";
import { useHud } from "../state/hud";

export const WORKSPACES: readonly { id: Workspace; label: string }[] = [
  { id: "trading", label: "Trading" },
  { id: "content", label: "Content" },
  { id: "business", label: "Business" },
  { id: "system", label: "System" },
];

/** Ctrl+1…4 → a workspace; anything else (Ctrl+0 — the old star-map switch is gone, PLAN §11) → null. */
export function workspaceForKey(key: string): Workspace | null {
  if (!/^[1-9]$/.test(key)) return null;
  return WORKSPACES[Number(key) - 1]?.id ?? null;
}

export function Workspaces({
  revealed,
  onChange,
}: {
  revealed: boolean;
  onChange?: (w: Workspace) => void;
}) {
  const workspace = useHud((s) => s.workspace);
  const set = useHud((s) => s.set);

  const choose = (id: Workspace) => {
    set({ workspace: id });
    onChange?.(id);
  };

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!event.ctrlKey || event.altKey) return;
      const target = workspaceForKey(event.key);
      if (target) {
        event.preventDefault();
        choose(target);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  return (
    <nav
      className={`workspaces reveal reveal--top${revealed ? " is-in" : ""}`}
      aria-label="Arbeitsbereiche"
    >
      <div role="tablist" style={{ display: "flex", gap: 4 }}>
        {WORKSPACES.map((w, i) => (
          <button
            key={w.id}
            role="tab"
            className="workspaces__tab"
            aria-selected={workspace === w.id}
            title={`Strg+${i + 1}`}
            onClick={() => choose(w.id)}
          >
            {w.label}
          </button>
        ))}
      </div>
      <span className="workspaces__hint">Strg+K für Befehle</span>
    </nav>
  );
}
