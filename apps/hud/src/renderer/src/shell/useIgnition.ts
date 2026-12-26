import { useEffect, useState } from "react";

export const IGNITION_MS = 1_800;

/** Ease-out cubic — the core flares up fast and settles. */
export function ignitionAt(
  elapsedMs: number,
  durationMs = IGNITION_MS,
): number {
  const t = Math.min(1, Math.max(0, elapsedMs / durationMs));
  return 1 - (1 - t) ** 3;
}

/** The one orchestrated boot moment: 0 → 1 once after mount (instantly with reduced motion). */
export function useIgnition(): number {
  const reduced =
    typeof matchMedia === "function" &&
    matchMedia("(prefers-reduced-motion: reduce)").matches;
  const [value, setValue] = useState(reduced ? 1 : 0);
  useEffect(() => {
    if (reduced) return;
    let frame = 0;
    const start = performance.now();
    const step = (now: number) => {
      const next = ignitionAt(now - start);
      setValue(next);
      if (next < 1) frame = requestAnimationFrame(step);
    };
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [reduced]);
  return value;
}
