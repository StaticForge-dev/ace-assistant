import { memo } from "react";
import { Rnd } from "react-rnd";
import { motion } from "motion/react";
import type { WindowAction } from "@ace/protocol";
import type { ValidWindow } from "./validate";
import { MIN_SIZE, type Rect } from "./layout";
import { isFlush, WindowBody } from "./renderers/WindowBody";

export type ActionHandler = (windowId: string, action: WindowAction) => void;

export interface WindowFrameProps {
  win: ValidWindow;
  rect: Rect;
  zIndex: number;
  focused: boolean;
  isError: boolean;
  reducedMotion: boolean;
  onFocus(id: string): void;
  onClose(id: string): void;
  onMinimize(id: string): void;
  onRect(id: string, rect: Rect): void;
  onAction: ActionHandler;
  /** To the other screen: `null` = the button, an edge = dragged against it. */
  onMove?(id: string, edge: "left" | "right" | null): void;
}

/** Where the pointer let go, for a drag that ended against the page edge. */
export function edgeOf(
  event: MouseEvent | TouchEvent,
  width = window.innerWidth,
): "left" | "right" | null {
  const x =
    "changedTouches" in event
      ? (event.changedTouches[0]?.clientX ?? -1)
      : event.clientX;
  if (x < 0) return null;
  if (x <= 3) return "left";
  if (x >= width - 4) return "right";
  return null;
}

/** Token easing --ease-out as a cubic-bezier tuple for Motion. */
const EASE_OUT = [0.16, 1, 0.3, 1] as const;

function sourceLabel(url: string): string {
  try {
    const u = new URL(url);
    return `${u.host}${u.pathname === "/" ? "" : u.pathname}`;
  } catch {
    return url;
  }
}

export const WindowFrame = memo(function WindowFrame(props: WindowFrameProps) {
  const {
    win,
    rect,
    zIndex,
    focused,
    isError,
    reducedMotion,
    onFocus,
    onClose,
    onMinimize,
    onRect,
    onAction,
    onMove,
  } = props;
  const min = MIN_SIZE[win.type];
  const titleId = `ace-win-title-${win.id}`;
  const hasFooter = win.actions.length > 0 || win.source !== undefined;
  const transition = { duration: reducedMotion ? 0 : 0.26, ease: EASE_OUT };

  return (
    <Rnd
      className="ace-win-rnd"
      style={{ zIndex }}
      position={{ x: rect.x, y: rect.y }}
      size={{ width: rect.w, height: rect.h }}
      minWidth={min.w}
      minHeight={min.h}
      bounds="parent"
      dragHandleClassName="ace-win__bar"
      cancel=".ace-win__controls"
      onDragStart={() => onFocus(win.id)}
      onDragStop={(e, d) => {
        if (d.x !== rect.x || d.y !== rect.y)
          onRect(win.id, { ...rect, x: d.x, y: d.y });
        const edge = edgeOf(e as MouseEvent | TouchEvent);
        if (edge && onMove) onMove(win.id, edge); // pulled against the edge: over to the other screen
      }}
      onResizeStart={() => onFocus(win.id)}
      onResizeStop={(_e, _dir, el, _delta, pos) => {
        onRect(win.id, {
          x: pos.x,
          y: pos.y,
          w: el.offsetWidth,
          h: el.offsetHeight,
        });
      }}
    >
      <motion.section
        className="ace-win"
        data-window-id={win.id}
        data-focused={focused ? "true" : "false"}
        aria-labelledby={titleId}
        tabIndex={0}
        initial={{ opacity: 0, scale: 0.96 }}
        animate={{ opacity: 1, scale: 1 }}
        exit={{ opacity: 0, scale: 0.96 }}
        transition={transition}
        onPointerDownCapture={() => onFocus(win.id)}
        onFocusCapture={() => onFocus(win.id)}
      >
        <header className="ace-win__bar">
          {isError && <span className="ace-win__dot" aria-hidden="true" />}
          <h2 id={titleId} className="ace-win__title" title={win.title}>
            {win.title}
          </h2>
          <div className="ace-win__controls">
            {onMove && (
              <button
                type="button"
                className="ace-win__btn"
                data-kind="move"
                aria-label={`Fenster „${win.title}“ auf den anderen Bildschirm`}
                title="Auf den anderen Bildschirm"
                onClick={() => onMove(win.id, null)}
              >
                <svg
                  width="12"
                  height="12"
                  viewBox="0 0 12 12"
                  aria-hidden="true"
                >
                  <path
                    d="M1.5 6 H10.5 M4 3.5 L1.5 6 L4 8.5 M8 3.5 L10.5 6 L8 8.5"
                    stroke="currentColor"
                    strokeWidth="1.3"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    fill="none"
                  />
                </svg>
              </button>
            )}
            <button
              type="button"
              className="ace-win__btn"
              data-kind="minimize"
              aria-label={`Fenster „${win.title}“ minimieren`}
              title="Minimieren"
              onClick={() => onMinimize(win.id)}
            >
              <svg
                width="12"
                height="12"
                viewBox="0 0 12 12"
                aria-hidden="true"
              >
                <path
                  d="M2.5 6 H9.5"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                />
              </svg>
            </button>
            <button
              type="button"
              className="ace-win__btn"
              data-kind="close"
              aria-label={`Fenster „${win.title}“ schließen`}
              title="Schließen"
              onClick={() => onClose(win.id)}
            >
              <svg
                width="12"
                height="12"
                viewBox="0 0 12 12"
                aria-hidden="true"
              >
                <path
                  d="M3 3 L9 9 M9 3 L3 9"
                  stroke="currentColor"
                  strokeWidth="1.5"
                  strokeLinecap="round"
                />
              </svg>
            </button>
          </div>
        </header>
        <div
          className="ace-win__body"
          data-flush={isFlush(win.type) ? "true" : "false"}
        >
          <WindowBody win={win} onAction={onAction} />
        </div>
        {hasFooter && (
          <footer className="ace-win__footer">
            {win.source && (
              <span className="ace-win__source" title={win.source.url}>
                Quelle: {sourceLabel(win.source.url)}
              </span>
            )}
            {win.actions.map((action) => (
              <button
                key={action.id}
                type="button"
                className="ace-win__action"
                onClick={() => onAction(win.id, action)}
              >
                {action.label_de}
              </button>
            ))}
          </footer>
        )}
      </motion.section>
    </Rnd>
  );
});
