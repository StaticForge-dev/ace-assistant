/**
 * Browser window (PLAN §11, §17 "zeig mir das"): the source page itself, with the passage marked.
 *
 * The page lives in the main process (main/browser.ts) and is drawn above this window, so this component
 * only does three things:
 * 1. report the rectangle the page may use (window coordinates, remeasured while Noah drags or resizes);
 * 2. hide the page (`rect: null`) as soon as another Ace window, the dock or a card covers this spot —
 *    a view always paints on top, so showing it anyway would cover Noah's other windows;
 * 3. say out loud what is going on: loading, marked, "die Stelle steht nicht auf der Seite", error.
 *
 * Outside Electron (unit tests, plain browser) there is no page: the window then shows the address so the
 * information is still there.
 */
import { useEffect, useRef, useState } from "react";
import type { ValidWindow } from "../validate";
import { EmptyState } from "./EmptyState";

export interface BrowserSource {
  url: string;
  text_fragment?: string;
}

const STATUS_DE: Record<string, string> = {
  loading: "lädt …",
  ready: "geladen",
  marked: "Stelle markiert",
  unmarked: "Stelle nicht gefunden",
  error: "Fehler",
};

/** Point probes are throttled because hit tests cost more than rectangle checks. */
const OCCLUSION_EVERY = 8;

function host(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

interface AreaRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

/** Shared edges and empty rectangles do not cover any part of the page. */
export function intersects(a: AreaRect, b: AreaRect): boolean {
  return (
    a.left < a.right &&
    a.top < a.bottom &&
    b.left < b.right &&
    b.top < b.bottom &&
    a.left < b.right &&
    a.right > b.left &&
    a.top < b.bottom &&
    a.bottom > b.top
  );
}

/** Small windows and cards can cover the page between every probe point. */
/** Shell parts that may lie over a browser window — the class names the shell really uses (Codex 43.05:
 * the old `.ace-dock`/`.ace-toast` matched nothing). The test checks each one still exists. */
export const COVERING = ".dock, .palette, .ov-toast, .ov-card";

function isCovered(el: Element, rect: AreaRect): boolean {
  const frame = el.closest(".ace-win") ?? el;
  const zIndex = (element: Element): number => {
    const wrapper = element.closest(".ace-win-rnd") ?? element;
    return Number.parseFloat(getComputedStyle(wrapper).zIndex) || 0;
  };
  const ownZ = zIndex(frame);
  for (const other of el.ownerDocument.querySelectorAll(".ace-win")) {
    if (
      other !== frame &&
      zIndex(other) > ownZ &&
      intersects(rect, other.getBoundingClientRect())
    )
      return true;
  }
  for (const overlay of el.ownerDocument.querySelectorAll(COVERING)) {
    if (intersects(rect, overlay.getBoundingClientRect())) return true;
  }
  return false;
}

/** True when every probe point of the rectangle belongs to this very window. */
export function ownsArea(
  el: Element,
  at: (x: number, y: number) => Element | null,
  rect: AreaRect,
): boolean {
  const frame = el.closest(".ace-win") ?? el;
  const inset = 2;
  const points: [number, number][] = [
    [rect.left + inset, rect.top + inset],
    [rect.right - inset, rect.top + inset],
    [rect.left + inset, rect.bottom - inset],
    [rect.right - inset, rect.bottom - inset],
    [(rect.left + rect.right) / 2, (rect.top + rect.bottom) / 2],
  ];
  for (const [x, y] of points) {
    const hit = at(x, y);
    if (!hit || !frame.contains(hit)) return false;
  }
  return true;
}

export function BrowserFrame({ win }: { win: ValidWindow }) {
  const holder = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<{ status: string; message?: string }>({
    status: "loading",
  });
  const source = win.source as BrowserSource | undefined;
  const url = source?.url ?? "";
  const fragment = source?.text_fragment;
  const id = win.id;
  const [currentUrl, setCurrentUrl] = useState(url);

  useEffect(() => setCurrentUrl(url), [id, url]);

  // Main reports the actual navigation target; the source remains the authorized request.
  useEffect(() => {
    if (!window.ace) return;
    return window.ace.onEvent((event) => {
      if (event.kind !== "browser") return;
      const payload = (event.payload ?? {}) as Record<string, unknown>;
      if (payload.id !== id) return;
      if (payload.status === "navigated") {
        if (typeof payload.url === "string") setCurrentUrl(payload.url);
        return;
      }
      setStatus({
        status: typeof payload.status === "string" ? payload.status : "error",
        message:
          typeof payload.message === "string" ? payload.message : undefined,
      });
    });
  }, [id]);

  // Geometry updates must not revoke the desktop's authorization.
  useEffect(() => {
    const el = holder.current;
    if (!el || !window.ace || !url) return;
    let frame = 0;
    let tick = 0;
    let visible = true;
    let last = "";
    const send = (
      rect: { x: number; y: number; w: number; h: number } | null,
    ): void => {
      const key = rect ? `${rect.x}:${rect.y}:${rect.w}:${rect.h}` : "hidden";
      if (key === last) return;
      last = key;
      void window.ace.showBrowser({ id, url, fragment, rect });
    };
    const measure = (): void => {
      frame = requestAnimationFrame(measure);
      const box = el.getBoundingClientRect();
      if (box.width < 1 || box.height < 1) return send(null);
      if (tick++ % OCCLUSION_EVERY === 0)
        visible = ownsArea(el, (x, y) => document.elementFromPoint(x, y), box);
      send(
        visible && !isCovered(el, box)
          ? {
              x: Math.round(box.left),
              y: Math.round(box.top),
              w: Math.round(box.width),
              h: Math.round(box.height),
            }
          : null,
      );
    };
    measure();
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [fragment, id, url]);

  // Closing belongs to the window lifetime, not to source or geometry updates.
  useEffect(() => {
    return () => {
      void window.ace?.closeBrowser(id);
    };
  }, [id]);

  if (!url) {
    return (
      <EmptyState
        title="Keine Quelle"
        hint="Dieses Browser-Fenster hat keine Adresse — Ace muss die Quelle mitschicken."
      />
    );
  }
  if (!window.ace) {
    return (
      <EmptyState
        title="Nur im Ace-HUD"
        hint={`Die Seite ${host(url)} zeigt Ace im HUD; hier steht nur die Adresse: ${url}`}
      />
    );
  }
  const note =
    typeof (win.data as { note?: unknown }).note === "string"
      ? (win.data as { note: string }).note
      : "";
  return (
    <div className="ace-browser">
      <div ref={holder} className="ace-browser__page" aria-hidden="true" />
      <p className="ace-browser__bar">
        <span className="ace-browser__host">{host(currentUrl)}</span>
        {note && <span className="ace-browser__note">{note}</span>}
        <span className="ace-browser__status" data-status={status.status}>
          {status.message ?? STATUS_DE[status.status] ?? status.status}
        </span>
      </p>
    </div>
  );
}
