import { beforeEach, describe, expect, it } from "vitest";
import {
  adjacency,
  curvePoint,
  demoGalaxy,
  discRadius,
  fieldStars,
  LIMITS,
  MAX_SIGNALS,
  parseGalaxy,
  signalRate,
  stepSignals,
  threadBuffers,
  segmentsFor,
  type Signal,
} from "../../../src/renderer/src/core/galaxyData";
import { createRng } from "../../../src/renderer/src/core/math/random";
import { useGalaxy } from "../../../src/renderer/src/state/galaxy";
import { applyAceEvent } from "../../../src/renderer/src/state/useAceEvents";

const payload = (extra: Record<string, unknown> = {}) => ({
  groups: ["#c13584", "#515bd4"],
  nodes: [
    ["a1", 0, 1, 0.5, 0, 0],
    ["b2", 1, 2, -0.5, 0.01, 0.2],
    ["c3", 1, 1, 0, 0, -0.6],
  ],
  links: [0, 1, 1, 2],
  ...extra,
});

describe("Noah's Brain as a galaxy (2026-11-17)", () => {
  beforeEach(() => useGalaxy.setState({ galaxy: null, births: new Map() }));

  it("parses the desktop's shape-only graph", () => {
    const g = parseGalaxy(payload())!;
    expect(g.ids).toEqual(["a1", "b2", "c3"]);
    expect(Array.from(g.group)).toEqual([0, 1, 1]);
    expect(Array.from(g.links)).toEqual([0, 1, 1, 2]);
    expect(g.colors).toHaveLength(2);
    expect(g.radius).toBeGreaterThan(0.4);
  });

  it("drops a message with anything off — the last galaxy stays", () => {
    const bad = [
      null,
      "x",
      payload({ groups: ["red"] }),
      payload({ groups: [] }),
      payload({ links: [0] }), // odd
      payload({ links: [0, 3] }), // unknown node
      payload({ links: [1, 1] }), // self loop
      payload({ nodes: [["Geheime Notiz", 0, 0, 0, 0, 0]] }), // a name instead of an id
      payload({ nodes: [["a1", 2, 0, 0, 0, 0]] }), // unknown group
      payload({ nodes: [["a1", 0, 0, 0, 0, 99]] }), // far outside
      payload({ nodes: [["a1", 0, 0, 0, Number.NaN, 0]] }),
      payload({ nodes: [["a1", 0, -1, 0, 0, 0]] }),
      { ...payload(), text: "Geheime Notiz" }, // anything beyond the shape (Codex r1)
      payload({ links: [0, 1, 1, 2, 1, 0] }), // a thread twice
      payload({
        nodes: payload().nodes.map((n, i) =>
          i === 2 ? ["a1", ...n.slice(1)] : n,
        ),
      }), // same id
      payload({
        nodes: payload().nodes.map((n, i) =>
          i === 0 ? ["a1", 0, 5, 0.5, 0, 0] : n,
        ),
      }), // size lies
      payload({
        nodes: Array.from({ length: LIMITS.nodes + 1 }, (_, i) => [
          i.toString(16),
          0,
          0,
          0,
          0,
          0,
        ]),
      }),
    ];
    for (const b of bad) expect(parseGalaxy(b)).toBeNull();
    applyAceEvent("brain.graph", payload());
    applyAceEvent("brain.graph", payload({ links: [0, 9] }));
    expect(useGalaxy.getState().galaxy?.ids).toHaveLength(3);
  });

  it("a note that is new since the last galaxy is born now (it lights up)", () => {
    useGalaxy.getState().accept(payload(), 10);
    expect(useGalaxy.getState().births.size).toBe(0); // the first galaxy: nothing is „new“
    const grown = payload({
      nodes: [
        ["a1", 0, 2, 0.5, 0, 0],
        ...payload().nodes.slice(1),
        ["d4", 0, 1, 0.2, 0, 0.3],
      ],
      links: [0, 1, 1, 2, 3, 0],
    });
    useGalaxy.getState().accept(grown, 20);
    expect(useGalaxy.getState().births.get("d4")).toBe(20);
    useGalaxy.getState().accept(grown, 60);
    expect(useGalaxy.getState().births.has("d4")).toBe(false); // old news after 30 s
  });

  it("threads arc between their notes, cheaper when the Brain is huge", () => {
    const g = parseGalaxy(payload())!;
    const out = new Float32Array(3);
    curvePoint(g.pos, 0, 1, 0, out);
    expect(Array.from(out)).toEqual([0.5, 0, 0]);
    curvePoint(g.pos, 0, 1, 1, out);
    expect(out[0]).toBeCloseTo(-0.5);
    curvePoint(g.pos, 0, 1, 0.5, out);
    expect(out[2]).toBeGreaterThan(0.15); // bends outwards, away from the centre (midpoint z is 0.1)
    const { positions, colors } = threadBuffers(g);
    expect(positions.length).toBe(2 * segmentsFor(2) * 2 * 3);
    expect(colors.length).toBe(positions.length);
    expect(segmentsFor(30_000)).toBeLessThan(segmentsFor(100));
  });

  it("the galaxy grows with the notes: twice the notes, twice the area", () => {
    const small = demoGalaxy(300);
    const big = demoGalaxy(1200);
    expect(big.radius / small.radius).toBeGreaterThan(1.6);
    expect(big.radius / small.radius).toBeLessThan(2.5);
    expect(discRadius(new Float32Array(0))).toBe(0);
  });

  it("signals: a few at rest, more while thinking, never more than the cap", () => {
    expect(signalRate("off", 1)).toBe(0);
    expect(signalRate("rest", 0)).toBeGreaterThan(0);
    expect(signalRate("thinking", 0)).toBeGreaterThan(
      signalRate("rest", 0) * 4,
    );
    expect(signalRate("speaking", 1)).toBeGreaterThan(
      signalRate("speaking", 0),
    );
    expect(signalRate("speaking", 0.5) / signalRate("rest", 0)).toBeCloseTo(
      1.5,
      1,
    );
    expect(signalRate("listening", 0.5) / signalRate("rest", 0)).toBeCloseTo(
      1.5,
      1,
    );
    const g = demoGalaxy(200);
    const adj = adjacency(g);
    const rng = createRng(1);
    const signals: Signal[] = [];
    let peak = 0;
    for (let t = 0; t < 20; t += 0.016) {
      stepSignals(
        signals,
        g,
        adj,
        t,
        0.016,
        signalRate("thinking", 0),
        0.75,
        rng,
      );
      peak = Math.max(peak, signals.length);
    }
    expect(peak).toBeGreaterThan(2);
    expect(peak).toBeLessThanOrEqual(MAX_SIGNALS);
    for (const s of signals) expect(s.link).toBeLessThan(g.links.length / 2);
    const quiet: Signal[] = [];
    for (let t = 0; t < 20; t += 0.016)
      stepSignals(quiet, g, adj, t, 0.016, signalRate("rest", 0), 0.25, rng);
    expect(quiet.length).toBeLessThan(15); // Noah 23:55: many more small dots, rest still calm
    expect(quiet.length).toBeLessThan(peak / 3);
  });

  it("adjacency lists every thread at both of its notes", () => {
    const g = parseGalaxy(payload())!;
    const { start, list } = adjacency(g);
    const at = (n: number) =>
      Array.from(list.slice(start[n], start[n + 1])).sort();
    expect(at(0)).toEqual([0]);
    expect(at(1)).toEqual([0, 1]);
    expect(at(2)).toEqual([1]);
  });

  it("field stars are decoration far behind the Brain, not notes", () => {
    const s = fieldStars(500);
    for (let i = 0; i < 500; i++) {
      const r = Math.hypot(
        s.positions[i * 3]!,
        s.positions[i * 3 + 1]!,
        s.positions[i * 3 + 2]!,
      );
      expect(r).toBeGreaterThan(6.9);
    }
  });
});

describe("the camera keeps the whole galaxy on screen (Codex r2: in perspective)", () => {
  it("every rim point of a turning disc stays inside, and a bigger Brain moves the camera back", async () => {
    const { fitDisc, project } =
      await import("../../../src/renderer/src/core/galaxyData");
    for (const aspect of [16 / 9, 4 / 3, 21 / 9, 9 / 16]) {
      const r = 1.9;
      const d = fitDisc(40, 0.47, r, aspect);
      for (let k = 0; k < 360; k += 5) {
        const a = (k * Math.PI) / 180;
        for (const h of [-0.1 * r, 0.2 * r]) {
          const s = project(
            [r * Math.cos(a), h, r * Math.sin(a)],
            d,
            40,
            0.47,
            aspect,
          )!;
          expect(Math.abs(s[0])).toBeLessThanOrEqual(0.99);
          expect(Math.abs(s[1])).toBeLessThanOrEqual(0.99);
        }
      }
      expect(fitDisc(40, 0.47, 2 * r, aspect)).toBeCloseTo(2 * d, 1);
    }
  });

  it("Noah 18.11. shooting stars fly in from outside and leave the picture, far ones slower", async () => {
    const { meteorPath, project } =
      await import("../../../src/renderer/src/core/galaxyData");
    const rng = createRng(7);
    const up = { y: 0.38 / Math.hypot(0.38, 1) }; // VIEW.y
    for (const aspect of [16 / 9, 21 / 9, 4 / 3]) {
      for (let i = 0; i < 200; i++) {
        const far = i % 2 === 0;
        const m = meteorPath(rng, up.y, 30, aspect, far);
        const at = (k: number, back: number): [number, number, number] => [
          m.from[0] + m.dir[0] * (m.travel * k - back),
          m.from[1] + m.dir[1] * (m.travel * k - back),
          m.from[2] + m.dir[2] * (m.travel * k - back),
        ];
        // start: head and tail outside on the left/right; end: the tail too
        for (const p of [at(0, 0), at(0, m.len), at(1, 0), at(1, m.len)]) {
          const s = project(p, 4, 30, up.y, aspect)!;
          expect(Math.abs(s[0])).toBeGreaterThanOrEqual(0.999);
        }
        // half-way it is in the picture
        const mid = project(at(0.5, 0), 4, 30, up.y, aspect)!;
        expect(Math.abs(mid[0])).toBeLessThan(1);
        expect(Math.abs(mid[1])).toBeLessThan(1); // Codex r1: not already out at the bottom
        if (far) expect(m.dur).toBeGreaterThanOrEqual(4.5);
        else expect(m.dur).toBeLessThan(2.7);
      }
    }
  });

  it("the galaxy's screen ellipse covers its outline (where shooting stars fade behind it)", async () => {
    const { fitDisc, outline, project, screenEllipse } =
      await import("../../../src/renderer/src/core/galaxyData");
    const pos = new Float32Array([0, 0.3, 0, 1, -0.2, 0.3, -1.2, 0.1, 0.5]);
    const profile = outline(pos, 1.5);
    const d = fitDisc(30, 0.35, 1.5, 16 / 9, profile);
    // Codex r1: every projected outline point lies in (or right on) the ellipse — also with the camera lifted
    for (const lift of [0, 0.12]) {
      const [ex, ey, rx, ry] = screenEllipse(
        30,
        0.35,
        1.5,
        16 / 9,
        d,
        profile,
        lift,
      );
      for (let k = 0; k < 360; k += 5) {
        const a = (k * Math.PI) / 180;
        for (const [rho, h] of profile)
          for (const y of [-h, h]) {
            const s = project(
              [rho * Math.cos(a), y - lift, rho * Math.sin(a)],
              d,
              30,
              0.35,
              16 / 9,
            )!;
            expect(
              ((s[0] - ex) / rx) ** 2 + ((s[1] - ey) / ry) ** 2,
            ).toBeLessThanOrEqual(1.01); // the code samples 32 angles, this test 72;
          }
      }
    }
    const [cx, cy, ax, ay] = screenEllipse(30, 0.35, 1.5, 16 / 9, d, profile);
    expect(Math.abs(cx)).toBeLessThan(0.01); // symmetric left/right
    expect(ax).toBeGreaterThan(0.6); // the disc fills most of the picture
    expect(ay).toBeGreaterThan(0.1);
    expect(ay).toBeLessThan(ax);
    expect(Math.abs(cy)).toBeLessThan(0.5);
  });

  it("Noah 18.11. thick lens: every real note stays inside, also a high one far out (Codex r1)", async () => {
    const { fitDisc, outline, project } =
      await import("../../../src/renderer/src/core/galaxyData");
    const r = 1.5;
    // a lens, plus one note at the very rim and high above it — outside an ideal oval
    const pos = new Float32Array([
      0, 0.4, 0, 0.7, -0.3, 0.2, -1.1, 0.15, 0.4, 1.45, 0.42, 0,
    ]);
    for (const aspect of [16 / 9, 4 / 3, 9 / 16]) {
      const d = fitDisc(30, 0.3, r, aspect, outline(pos, r));
      for (let k = 0; k < 360; k += 5) {
        const a = (k * Math.PI) / 180;
        for (let i = 0; i < pos.length; i += 3) {
          const x = pos[i]!;
          const z = pos[i + 2]!;
          const s = project(
            [
              x * Math.cos(a) - z * Math.sin(a),
              pos[i + 1]!,
              x * Math.sin(a) + z * Math.cos(a),
            ],
            d,
            30,
            0.3,
            aspect,
          )!;
          expect(Math.abs(s[0])).toBeLessThanOrEqual(0.99);
          expect(Math.abs(s[1])).toBeLessThanOrEqual(0.99);
        }
      }
    }
  });
});

describe("Ace's real thinking lights up the notes he reads (brain.focus)", () => {
  beforeEach(() => useGalaxy.setState({ focus: null }));

  it("takes ids only, and drops anything else", async () => {
    const { parseFocus, MAX_FOCUS } =
      await import("../../../src/renderer/src/core/galaxyData");
    expect(parseFocus({ ids: ["a1", "b2"] })).toEqual(["a1", "b2"]);
    for (const bad of [
      null,
      { ids: "a1" },
      { ids: ["Geheime Notiz"] },
      { ids: ["a1"], text: "x" },
      { ids: Array.from({ length: MAX_FOCUS + 1 }, (_, i) => i.toString(16)) },
    ])
      expect(parseFocus(bad)).toBeNull();
    applyAceEvent("brain.focus", { ids: ["a1"] });
    expect(useGalaxy.getState().focus?.ids).toEqual(["a1"]);
    applyAceEvent("brain.focus", { ids: [] });
    expect(useGalaxy.getState().focus?.ids).toEqual(["a1"]); // nothing read: the last focus stays
  });

  it("a burst of signals leaves the note Ace reads, within the cap", async () => {
    const { burstFrom } =
      await import("../../../src/renderer/src/core/galaxyData");
    const g = demoGalaxy(200);
    const adj = adjacency(g);
    const hub = Array.from(g.degree).indexOf(Math.max(...g.degree));
    const signals = burstFrom([], g, adj, hub, 5, createRng(3));
    expect(signals.length).toBe(3);
    for (const s of signals) {
      const a = g.links[s.link * 2];
      const b = g.links[s.link * 2 + 1];
      expect(s.forward ? a : b).toBe(hub); // it starts at the note being read
    }
    const full: Signal[] = Array.from({ length: MAX_SIGNALS }, () => ({
      ...signals[0]!,
    }));
    expect(burstFrom(full, g, adj, hub, 5, createRng(3)).length).toBe(
      MAX_SIGNALS,
    );
  });
});

describe("Ace wrote into the Brain (brain.changed)", () => {
  it("a burst of writes asks for the galaxy once, shortly after", async () => {
    const { vi } = await import("vitest");
    const { GALAXY_DEBOUNCE_MS } =
      await import("../../../src/renderer/src/state/useAceEvents");
    vi.useFakeTimers();
    const asked: number[] = [];
    const ace = { brainGraph: () => (asked.push(1), Promise.resolve(true)) };
    vi.stubGlobal("window", { ace });
    for (let i = 0; i < 50; i++) applyAceEvent("brain.changed", {});
    expect(asked).toHaveLength(0);
    vi.advanceTimersByTime(GALAXY_DEBOUNCE_MS);
    expect(asked).toHaveLength(1);
    applyAceEvent("brain.changed", {});
    vi.advanceTimersByTime(GALAXY_DEBOUNCE_MS);
    expect(asked).toHaveLength(2); // a later write is drawn too
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });
});
