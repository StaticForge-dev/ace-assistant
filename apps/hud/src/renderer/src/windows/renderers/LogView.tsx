import { useCallback, useLayoutEffect, useRef, useState } from "react";
import type { LogData } from "../schemas";
import {
  distanceFromBottom,
  formatLogTime,
  shouldAutoScroll,
} from "../logBuffer";
import { EmptyState } from "./EmptyState";

const LEVEL_LABEL = { info: "Info", warn: "Warnung", error: "Fehler" } as const;

export function LogView({ data }: { data: LogData }) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const hovered = useRef(false);
  const [paused, setPaused] = useState(false);

  const jumpToNewest = useCallback(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
    setPaused(false);
  }, []);

  // New lines: follow them unless the reader is hovering or has scrolled up.
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (
      shouldAutoScroll({
        hovered: hovered.current,
        distanceFromBottom: distanceFromBottom(el),
      })
    ) {
      el.scrollTop = el.scrollHeight;
    } else {
      setPaused(true);
    }
  }, [data.lines]);

  if (data.lines.length === 0) {
    return (
      <EmptyState
        title="Noch keine Meldungen"
        hint="Neue Zeilen erscheinen hier automatisch."
      />
    );
  }

  return (
    <div className="ace-log">
      <div
        ref={scrollRef}
        className="ace-log__scroll"
        role="log"
        aria-live="polite"
        tabIndex={0}
        onMouseEnter={() => {
          hovered.current = true;
        }}
        onMouseLeave={() => {
          hovered.current = false;
          const el = scrollRef.current;
          if (el && distanceFromBottom(el) <= 24) setPaused(false);
        }}
        onScroll={(e) => {
          if (distanceFromBottom(e.currentTarget) <= 24) setPaused(false);
        }}
      >
        {data.lines.map((line, i) => (
          <div key={i} className="ace-log__line" data-level={line.level}>
            <time className="ace-log__time" dateTime={line.ts}>
              {formatLogTime(line.ts)}
            </time>
            <span className="ace-log__level">{LEVEL_LABEL[line.level]}</span>
            <span className="ace-log__text">{line.text}</span>
          </div>
        ))}
      </div>
      {paused && (
        <button
          type="button"
          className="ace-log__paused"
          onClick={jumpToNewest}
        >
          Pausiert – zu den neuesten Zeilen
        </button>
      )}
    </div>
  );
}
