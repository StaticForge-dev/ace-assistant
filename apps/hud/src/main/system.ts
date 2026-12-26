/**
 * Real machine figures for the status bar (PLAN §11: "Statusleiste (CPU, RAM …)", no fake numbers).
 * Sampled in the main process from Node's `os` — the renderer has no access to the system.
 */
import os from "node:os";

export interface SystemSample {
  /** 0..100 CPU load over the last interval; null for the very first sample. */
  cpu: number | null;
  /** 0..100 memory in use. */
  ram: number;
  ramTotalGb: number;
}

type CpuTimes = { idle: number; total: number };

export function cpuTimes(cpus: os.CpuInfo[] = os.cpus()): CpuTimes {
  let idle = 0;
  let total = 0;
  for (const { times } of cpus) {
    idle += times.idle;
    total += times.user + times.nice + times.sys + times.irq + times.idle;
  }
  return { idle, total };
}

export function cpuPercent(before: CpuTimes, after: CpuTimes): number | null {
  const total = after.total - before.total;
  if (total <= 0) return null;
  return Math.max(
    0,
    Math.min(100, Math.round(100 * (1 - (after.idle - before.idle) / total))),
  );
}

export function startSystemSampler(
  emit: (sample: SystemSample) => void,
  intervalMs = 1_000,
): () => void {
  let previous = cpuTimes();
  const tick = () => {
    const current = cpuTimes();
    const total = os.totalmem();
    emit({
      cpu: cpuPercent(previous, current),
      ram: Math.round((100 * (total - os.freemem())) / total),
      ramTotalGb: Math.round(total / 1024 ** 3),
    });
    previous = current;
  };
  const timer = setInterval(tick, intervalMs);
  return () => clearInterval(timer);
}
