/**
 * Calendar window (PLAN §11 standard app "Kalender", M6a): Ace's own events, reminders and timers.
 *
 * Every time is a wall-clock string the desktop already converted into Noah's time zone — the renderer never
 * derives "today" or "now" from the browser clock, so a window that was opened in Berlin keeps showing Berlin.
 */
import type { CalendarData, CalendarEntry, CalendarKind } from "../schemas";
import { EmptyState } from "./EmptyState";

const KIND_LABEL: Record<CalendarKind, string> = {
  event: "Termin",
  reminder: "Erinnerung",
  timer: "Timer",
};

function KindIcon({ kind }: { kind: CalendarKind }) {
  const common = {
    width: 14,
    height: 14,
    viewBox: "0 0 16 16",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.5,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
  };
  switch (kind) {
    case "event":
      return (
        <svg {...common}>
          <rect x="2.5" y="3.5" width="11" height="10" rx="1.5" />
          <path d="M2.5 6.5h11M5.5 1.5v3M10.5 1.5v3" />
        </svg>
      );
    case "reminder":
      return (
        <svg {...common}>
          <path d="M8 2.5a3.5 3.5 0 0 0-3.5 3.5c0 3-1.5 4-1.5 4h10s-1.5-1-1.5-4A3.5 3.5 0 0 0 8 2.5Z" />
          <path d="M6.75 12.5a1.4 1.4 0 0 0 2.5 0" />
        </svg>
      );
    case "timer":
      return (
        <svg {...common}>
          <circle cx="8" cy="9" r="5.5" />
          <path d="M8 6v3l2 1.5M6 1.5h4" />
        </svg>
      );
  }
}

function time(entry: CalendarEntry): string {
  if (!entry.at) return "ganztägig";
  return entry.until ? `${entry.at}–${entry.until}` : entry.at;
}

export function CalendarView({ data }: { data: CalendarData }) {
  const total = data.days.reduce((n, day) => n + day.entries.length, 0);
  if (total === 0) {
    return (
      <EmptyState
        title="Nichts eingetragen"
        hint={data.empty_text ?? "Sag mir, woran ich dich erinnern soll."}
      />
    );
  }
  return (
    <div className="ace-cal">
      {data.days.map((day) => (
        <section
          key={day.date}
          className="ace-cal__day"
          data-today={day.today ? "true" : "false"}
        >
          <h3 className="ace-cal__date">
            <span>{day.label}</span>
            {day.today && data.now && (
              <span className="ace-cal__now ace-fig">{data.now}</span>
            )}
          </h3>
          {day.entries.length === 0 ? (
            <p className="ace-cal__free">frei</p>
          ) : (
            <ul className="ace-cal__entries">
              {day.entries.map((entry, i) => (
                <li
                  key={entry.id ?? `${i}:${entry.title}`}
                  className="ace-cal__entry"
                  data-tone={entry.state ?? "neutral"}
                  data-past={entry.past ? "true" : "false"}
                >
                  <span className="ace-cal__time ace-fig">{time(entry)}</span>
                  <span
                    className="ace-cal__kind"
                    title={KIND_LABEL[entry.kind]}
                    aria-label={KIND_LABEL[entry.kind]}
                  >
                    <KindIcon kind={entry.kind} />
                  </span>
                  <span className="ace-cal__text">
                    <span className="ace-cal__title">{entry.title}</span>
                    {entry.detail && (
                      <span className="ace-cal__detail">{entry.detail}</span>
                    )}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </section>
      ))}
    </div>
  );
}
