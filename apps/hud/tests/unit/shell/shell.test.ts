import { describe, expect, it } from "vitest";
import { cpuPercent } from "../../../src/main/system";
import {
  filterCommands,
  type Command,
} from "../../../src/renderer/src/shell/CommandPalette";
import { ignitionAt } from "../../../src/renderer/src/shell/useIgnition";
import { useHud } from "../../../src/renderer/src/state/hud";
import { applyAceEvent } from "../../../src/renderer/src/state/useAceEvents";

const cmd = (label: string): Command => ({
  id: label,
  label,
  run: () => undefined,
});

describe("command palette filter", () => {
  const commands = [
    cmd("Arbeitsbereich Trading öffnen"),
    cmd("Arbeitsbereich System öffnen"),
  ];
  it("matches every word, case-insensitive, in any order", () => {
    expect(filterCommands(commands, "system öff").map((c) => c.label)).toEqual([
      "Arbeitsbereich System öffnen",
    ]);
    expect(filterCommands(commands, "")).toHaveLength(2);
    expect(filterCommands(commands, "shop")).toEqual([]);
  });
});

describe("ignition curve", () => {
  it("starts dark, ends at 1, never overshoots", () => {
    expect(ignitionAt(0)).toBe(0);
    expect(ignitionAt(1_800)).toBe(1);
    expect(ignitionAt(10_000)).toBe(1);
    expect(ignitionAt(900)).toBeGreaterThan(0.5); // ease-out: most of the light early
  });
});

describe("event routing", () => {
  it("system figures reach the store; broken values stay unknown", () => {
    applyAceEvent("system", { cpu: 23, ram: 61, ramTotalGb: 16 });
    expect(useHud.getState()).toMatchObject({
      cpu: 23,
      ram: 61,
      ramTotalGb: 16,
    });
    applyAceEvent("system", { cpu: "viel", ram: null });
    expect(useHud.getState()).toMatchObject({ cpu: null, ram: null });
  });

  it("bridge state and window events", () => {
    applyAceEvent("bridge", {
      connected: false,
      reason: "Desktop läuft nicht",
    });
    expect(useHud.getState().desktop).toEqual({
      connected: false,
      reason: "Desktop läuft nicht",
    });
    applyAceEvent("bridge", { connected: true });
    expect(useHud.getState().desktop.connected).toBe(true);
    const seen: unknown[] = [];
    applyAceEvent("window", { id: "win-1" }, (p) => seen.push(p));
    expect(seen).toEqual([{ id: "win-1" }]);
  });
});

describe("cpu percent", () => {
  it("computes load from idle/total deltas and refuses empty intervals", () => {
    expect(
      cpuPercent({ idle: 100, total: 200 }, { idle: 175, total: 300 }),
    ).toBe(25);
    expect(cpuPercent({ idle: 1, total: 1 }, { idle: 1, total: 1 })).toBeNull();
  });
});
