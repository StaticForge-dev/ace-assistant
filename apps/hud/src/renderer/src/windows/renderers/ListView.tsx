import type { ListData } from "../schemas";
import { EmptyState } from "./EmptyState";

/** Noah 23.11.: an entry with an ``action`` is clickable (opens e.g. the order's tab). */
export type OpenItem = (actionId: string, title: string) => void;

export function ListView({
  data,
  onOpen,
}: {
  data: ListData;
  onOpen?: OpenItem;
}) {
  if (data.items.length === 0) {
    return (
      <EmptyState
        title="Noch keine Einträge"
        hint={data.empty_text ?? "Bitte Ace, diese Liste zu füllen."}
      />
    );
  }
  return (
    <ul className="ace-list">
      {data.items.map((item, i) => {
        const body = (
          <>
            <div className="ace-list__text">
              <div className="ace-list__title">{item.title}</div>
              {item.detail && (
                <div className="ace-list__detail">{item.detail}</div>
              )}
            </div>
            {item.chip && (
              <span
                className="ace-chip"
                data-tone={item.chip.tone ?? "neutral"}
                title={item.chip.label}
              >
                {item.chip.label}
              </span>
            )}
          </>
        );
        const action = item.action;
        return (
          <li key={item.id ?? `${i}:${item.title}`} className="ace-list__item">
            {action && onOpen ? (
              <button
                type="button"
                className="ace-list__open"
                onClick={() => onOpen(action, item.title)}
              >
                {body}
              </button>
            ) : (
              body
            )}
          </li>
        );
      })}
    </ul>
  );
}
