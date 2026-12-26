import { useEffect, useMemo, useState } from "react";
import { useHud } from "../state/hud";

export interface Command {
  id: string;
  label: string;
  keys?: string;
  run(): void;
}

/** Filters by every typed word appearing in the label (German, case-insensitive). */
export function filterCommands(
  commands: readonly Command[],
  query: string,
): Command[] {
  const words = query.toLocaleLowerCase("de-DE").split(/\s+/).filter(Boolean);
  return commands.filter((c) =>
    words.every((w) => c.label.toLocaleLowerCase("de-DE").includes(w)),
  );
}

export function CommandPalette({ commands }: { commands: readonly Command[] }) {
  const open = useHud((s) => s.paletteOpen);
  const set = useHud((s) => s.set);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState(0);
  const results = useMemo(
    () => filterCommands(commands, query),
    [commands, query],
  );

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey && event.key.toLowerCase() === "k") {
        event.preventDefault();
        set({ paletteOpen: !useHud.getState().paletteOpen });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [set]);

  useEffect(() => {
    if (open) {
      setQuery("");
      setSelected(0);
    }
  }, [open]);

  if (!open) return null;
  const close = () => set({ paletteOpen: false });
  const run = (command: Command | undefined) => {
    if (!command) return;
    close();
    command.run();
  };

  return (
    <div className="palette-backdrop" onMouseDown={close}>
      <div
        className="palette"
        role="dialog"
        aria-modal="true"
        aria-label="Befehle"
        onMouseDown={(e) => e.stopPropagation()}
      >
        <input
          autoFocus
          className="palette__input"
          placeholder="Was soll Ace tun?"
          value={query}
          aria-controls="palette-list"
          onChange={(e) => {
            setQuery(e.target.value);
            setSelected(0);
          }}
          onKeyDown={(e) => {
            if (e.key === "Escape") close();
            else if (e.key === "ArrowDown")
              setSelected((i) => Math.min(i + 1, results.length - 1));
            else if (e.key === "ArrowUp")
              setSelected((i) => Math.max(i - 1, 0));
            else if (e.key === "Enter") run(results[selected]);
            else return;
            e.preventDefault();
          }}
        />
        {results.length === 0 ? (
          <div className="palette__empty">
            Kein Befehl passt. Versuch „Trading“ oder „System“.
          </div>
        ) : (
          <ul id="palette-list" className="palette__list" role="listbox">
            {results.map((command, i) => (
              <li
                key={command.id}
                role="option"
                aria-selected={i === selected}
                className="palette__item"
                onMouseEnter={() => setSelected(i)}
                onClick={() => run(command)}
              >
                <span>{command.label}</span>
                {command.keys && (
                  <span className="palette__keys">{command.keys}</span>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
