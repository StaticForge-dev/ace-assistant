/**
 * <WindowLayer /> — renders the Ace-OS windows (monitor "os") of the active workspace inside a bounds container
 * that fills its parent. Drag/resize (react-rnd), z-order on click, Ion glow on the focused window, minimise tray,
 * Esc / Ctrl+W closes the focused window, Motion open/close, per-workspace layout memory in localStorage.
 */
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { AnimatePresence, MotionConfig, useReducedMotion } from "motion/react";
import { useShallow } from "zustand/react/shallow";
import type { WindowAction } from "@ace/protocol";
import { windowStore, useWindowStore, type WindowStore } from "./store";
import {
  browserStorage,
  clampRect,
  placeRect,
  loadLayouts,
  loadSlot,
  MIN_SIZE,
  rememberRect,
  saveSlot,
  type LayoutSlot,
  type Layouts,
  type Rect,
  type Size,
  type StorageLike,
  MAX_REMEMBERED_PER_WORKSPACE,
} from "./layout";
import { WINDOW_CSS } from "./styles";
import { WindowFrame, type ActionHandler } from "./WindowFrame";
import { useOverlay } from "../state/overlay";

export interface WindowLayerProps {
  /** Which screen this layer is: it shows only the windows addressed to it. */
  monitor?: "os" | "side";
  /** Called when a footer action button is pressed. The layer never executes tools itself. */
  onAction?: ActionHandler;
  /** Defaults to the app-wide store. */
  store?: WindowStore;
  /** Defaults to localStorage when available; pass null to disable layout memory. */
  storage?: StorageLike | null;
}

const noopAction: ActionHandler = () => {};

export function WindowLayer({
  monitor = "os",
  onAction = noopAction,
  store = windowStore,
  storage,
}: WindowLayerProps) {
  const layerRef = useRef<HTMLDivElement>(null);
  const [bounds, setBounds] = useState<Size | null>(null);
  const storageRef = useRef<StorageLike | null>(
    storage === undefined ? browserStorage() : storage,
  );
  const [layouts, setLayouts] = useState<Layouts>(() =>
    loadLayouts(storageRef.current),
  );
  const reducedMotion = useReducedMotion() ?? false;

  const { windows, workspace, focusedId } = useWindowStore(
    useShallow((s) => ({
      windows: s.windows,
      workspace: s.workspace,
      focusedId: s.focused[s.workspace],
    })),
    store,
  );

  const visible = useMemo(
    () =>
      windows.filter(
        (w) =>
          w.window.monitor === monitor &&
          w.window.workspace === workspace &&
          !w.minimized,
      ),
    [monitor, windows, workspace],
  );
  const minimized = useMemo(
    () =>
      windows.filter(
        (w) =>
          w.window.monitor === monitor &&
          w.window.workspace === workspace &&
          w.minimized,
      ),
    [monitor, windows, workspace],
  );

  // Measure the bounds container.
  useLayoutEffect(() => {
    const el = layerRef.current;
    if (!el) return;
    const measure = (): void => {
      const next = { w: el.clientWidth, h: el.clientHeight };
      // A hidden or not yet laid out container reports 0×0; wait for a real size before placing windows.
      if (next.w === 0 || next.h === 0) return;
      setBounds((prev) =>
        prev && prev.w === next.w && prev.h === next.h ? prev : next,
      );
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  // Place new windows once (in memory only; storage is written when the user moves or resizes).
  useEffect(() => {
    if (!bounds) return;
    const known = layouts[workspace] ?? {};
    const missing = visible.filter((w) => !known[w.window.id]);
    if (missing.length === 0) return;
    setLayouts((prev) => {
      const current = { ...(prev[workspace] ?? {}) };
      const occupied = visible
        .map((w) => current[w.window.id])
        .filter((r): r is Rect => r !== undefined);
      let index = occupied.length;
      for (const w of missing) {
        if (current[w.window.id]) continue;
        const rect = placeRect(w.window.type, occupied, index++, bounds);
        current[w.window.id] = rect;
        occupied.push(rect);
      }
      // Same cap as stored layouts (Codex 43.06): the oldest rects of windows not on screen go first.
      const onScreen = new Set(visible.map((w) => w.window.id));
      let extra = Object.keys(current).length - MAX_REMEMBERED_PER_WORKSPACE;
      for (const id of Object.keys(current)) {
        if (extra <= 0) break;
        if (onScreen.has(id)) continue;
        delete current[id];
        extra--;
      }
      return { ...prev, [workspace]: current };
    });
  }, [bounds, layouts, visible, workspace]);

  const ranks = useMemo(() => {
    const order = [...visible].sort((a, b) => a.z - b.z);
    return new Map(order.map((w, i) => [w.window.id, i + 1]));
  }, [visible]);

  const focus = useCallback(
    (id: string) => store.getState().focusWindow(id),
    [store],
  );
  const minimize = useCallback(
    (id: string) => store.getState().minimizeWindow(id),
    [store],
  );
  const close = useCallback(
    (id: string) => {
      store.getState().closeWindow(id);
      window.ace?.windowClosed?.(id); // its media links end now (main/media.ts)
    },
    [store],
  );
  const commitRect = useCallback(
    (id: string, rect: Rect) => {
      const ws = store.getState().workspace;
      setLayouts((prev) =>
        rememberRect(storageRef.current, prev, ws, id, rect),
      );
    },
    [store],
  );
  const handleAction = useCallback(
    (id: string, action: WindowAction) => onAction(id, action),
    [onAction],
  );
  // To the other screen (Ace-OS <-> side screen): the main process re-sends the desktop's window with the new
  // monitor; a reason ("kein zweiter Bildschirm") comes back as a toast. "" = edge in the wrong direction.
  const moveToOtherScreen = useCallback(
    (id: string, edge: "left" | "right" | null) => {
      void window.ace
        ?.moveWindow(id, edge)
        .then((problem) => {
          if (problem) useOverlay.getState().pushToast("warn", problem);
        })
        .catch(() => undefined);
    },
    [],
  );

  // Saved layouts (palette „Layout 1 speichern / laden“): the command arrives as a DOM event on this page.
  useEffect(() => {
    const onLayout = (event: Event): void => {
      const detail = (
        event as CustomEvent<{ action?: unknown; slot?: unknown }>
      ).detail;
      const slot = detail?.slot;
      if (slot !== 1 && slot !== 2 && slot !== 3) return;
      const toast = useOverlay.getState().pushToast;
      const state = store.getState();
      const ws = state.workspace;
      if (detail.action === "save") {
        const known = layouts[ws] ?? {};
        const entries = state.windows
          .filter(
            (w) =>
              w.window.monitor === monitor &&
              w.window.workspace === ws &&
              !w.minimized,
          )
          .map((w) => ({ id: w.window.id, rect: known[w.window.id]! }))
          .filter((e) => e.rect !== undefined);
        const saved = saveSlot(
          storageRef.current,
          ws,
          slot as LayoutSlot,
          entries,
        );
        const skipped = entries.length - saved;
        toast(
          saved > 0 ? "info" : "warn",
          saved > 0
            ? `Layout ${slot} gespeichert: ${saved} App-Fenster` +
                (skipped
                  ? ` (${skipped} andere Fenster nicht — die gehören zu einem Satz, keiner App)`
                  : "")
            : "Nichts gespeichert — kein App-Fenster offen (oder Speicher blockiert). Der alte Platz bleibt.",
        );
        return;
      }
      if (detail.action === "load") {
        const saved = loadSlot(storageRef.current, ws, slot as LayoutSlot);
        if (!saved || saved.windows.length === 0) {
          toast("warn", `Layout ${slot} ist in diesem Arbeitsbereich leer.`);
          return;
        }
        let next = layouts;
        for (const w of saved.windows)
          next = rememberRect(storageRef.current, next, ws, w.id, w.rect);
        setLayouts(next);
        for (const w of saved.windows)
          void window.ace?.openApp(w.id.slice(4) as never);
        toast(
          "info",
          `Layout ${slot}: ${saved.windows.length} App-Fenster werden geöffnet.`,
        );
      }
    };
    window.addEventListener("ace-layout", onLayout);
    return () => window.removeEventListener("ace-layout", onLayout);
  }, [layouts, monitor, store]);

  // Esc or Ctrl+W closes the focused window — only while focus is in this layer or nowhere in particular.
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => {
      if (e.defaultPrevented) return;
      const isClose =
        e.key === "Escape" ||
        (e.ctrlKey && !e.altKey && !e.shiftKey && e.key.toLowerCase() === "w");
      if (!isClose) return;
      const active = document.activeElement;
      const layer = layerRef.current;
      if (
        !layer ||
        (active && active !== document.body && !layer.contains(active))
      )
        return;
      const state = store.getState();
      const id = state.focused[state.workspace];
      // Only a window SHOWN in this layer: the focus id is shared by both screens (Codex 43.08) — Ctrl+W
      // here must never close an invisible side-screen window. shortcut: one focus per workspace, not per
      // screen; upgrade = focus map keyed by monitor + workspace in the store.
      const target = state.windows.find((w) => w.window.id === id);
      if (!target || target.window.monitor !== monitor || target.minimized)
        return;
      e.preventDefault();
      close(target.window.id);
      const next = store.getState().focused[state.workspace];
      if (next) {
        requestAnimationFrame(() => {
          const el = layer.querySelector<HTMLElement>(
            `[data-window-id="${CSS.escape(next)}"]`,
          );
          el?.focus({ preventScroll: true });
        });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [monitor, store]);

  const wsLayout = layouts[workspace] ?? {};

  return (
    <div ref={layerRef} className="ace-wl" data-workspace={workspace}>
      <style>{WINDOW_CSS}</style>
      <MotionConfig reducedMotion="user">
        <AnimatePresence>
          {bounds &&
            visible.map((w) => {
              const stored = wsLayout[w.window.id];
              if (!stored) return null;
              const rect = clampRect(stored, bounds, MIN_SIZE[w.window.type]);
              return (
                <WindowFrame
                  key={`${workspace}:${w.window.id}`}
                  win={w.window}
                  rect={rect}
                  zIndex={ranks.get(w.window.id) ?? 1}
                  focused={focusedId === w.window.id}
                  isError={w.isError}
                  reducedMotion={reducedMotion}
                  onFocus={focus}
                  onClose={close}
                  onMinimize={minimize}
                  onRect={commitRect}
                  onAction={handleAction}
                  onMove={moveToOtherScreen}
                />
              );
            })}
        </AnimatePresence>
      </MotionConfig>
      {minimized.length > 0 && (
        <div
          className="ace-wl__tray"
          role="toolbar"
          aria-label="Minimierte Fenster"
        >
          {minimized.map((w) => (
            <button
              key={w.window.id}
              type="button"
              className="ace-wl__chip"
              aria-label={`Fenster „${w.window.title}“ wiederherstellen`}
              onClick={() => store.getState().restoreWindow(w.window.id)}
            >
              {w.isError && (
                <span
                  className="ace-tone"
                  data-tone="error"
                  aria-hidden="true"
                />
              )}
              <span>{w.window.title}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
