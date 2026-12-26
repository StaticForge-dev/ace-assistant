/**
 * Noah's Brain as a galaxy (Noah 2026-11-17, with a screenshot of his Obsidian Galaxy View: „so in der Art, nur
 * 100-mal cooler“). Pure data: parsing the desktop's `brain.graph` event, the curved threads, the decorative
 * field stars, the signals running along the threads, and a seeded demo galaxy for the design preview.
 *
 * The desktop sends shape only — opaque ids, colour groups, link counts, positions — never a note's name.
 * Everything here is validated strictly: one bad entry and the whole message is dropped (the last galaxy stays).
 */
import { hexToLinearRgb } from "./math/easing";
import { createRng, type Rng } from "./math/random";

export const LIMITS = {
  groups: 16,
  nodes: 12_000,
  links: 50_000,
  coord: 12, // radius grows with √notes: 10 000 notes ≈ 5.8 — headroom, never the end of the screen
  idChars: 16,
} as const;

export interface Galaxy {
  /** Linear RGB per colour group. */
  colors: [number, number, number][];
  ids: string[];
  group: Uint8Array;
  degree: Uint32Array;
  /** xyz per node. */
  pos: Float32Array;
  /** Flat node index pairs. */
  links: Uint32Array;
  /** 95th percentile of the disc radius — what the camera keeps in view. */
  radius: number;
}

const HEX = /^#[0-9a-f]{6}$/i;
const ID = /^[0-9a-f]+$/i;

const isInt = (v: unknown, max: number): v is number =>
  typeof v === "number" && Number.isInteger(v) && v >= 0 && v < max;
const isCoord = (v: unknown): v is number =>
  typeof v === "number" && Number.isFinite(v) && Math.abs(v) <= LIMITS.coord;

/** The desktop's `brain.graph` payload → a Galaxy, or null when anything is off. */
export function parseGalaxy(payload: unknown): Galaxy | null {
  if (typeof payload !== "object" || payload === null) return null;
  // exactly these three fields: anything more (a name, a text) is not what the desktop may send (Codex r1)
  if (Object.keys(payload).sort().join() !== "groups,links,nodes") return null;
  const { groups, nodes, links } = payload as Record<string, unknown>;
  if (
    !Array.isArray(groups) ||
    groups.length < 1 ||
    groups.length > LIMITS.groups ||
    !groups.every((g) => typeof g === "string" && HEX.test(g))
  )
    return null;
  if (!Array.isArray(nodes) || nodes.length > LIMITS.nodes) return null;
  if (
    !Array.isArray(links) ||
    links.length % 2 !== 0 ||
    links.length > LIMITS.links * 2
  )
    return null;
  const n = nodes.length;
  const ids: string[] = [];
  const group = new Uint8Array(n);
  const degree = new Uint32Array(n);
  const pos = new Float32Array(n * 3);
  const seen = new Set<string>();
  for (let i = 0; i < n; i++) {
    const node: unknown = nodes[i];
    if (!Array.isArray(node) || node.length !== 6) return null;
    const [id, g, d, x, y, z] = node as unknown[];
    if (
      typeof id !== "string" ||
      id.length > LIMITS.idChars ||
      !ID.test(id) ||
      !isInt(g, groups.length) ||
      !isInt(d, 10_000_000) ||
      !isCoord(x) ||
      !isCoord(y) ||
      !isCoord(z)
    )
      return null;
    if (seen.has(id)) return null; // one note, one id: births track by id
    seen.add(id);
    ids.push(id);
    group[i] = g;
    degree[i] = d;
    pos.set([x, y, z], i * 3);
  }
  const pairs = new Uint32Array(links.length);
  const edges = new Set<number>();
  const counted = new Uint32Array(n);
  for (let i = 0; i < links.length; i += 2) {
    const a: unknown = links[i];
    const b: unknown = links[i + 1];
    if (!isInt(a, n) || !isInt(b, n) || a === b) return null;
    const key = Math.min(a, b) * n + Math.max(a, b);
    if (edges.has(key)) return null; // a thread is listed once
    edges.add(key);
    pairs[i] = a;
    pairs[i + 1] = b;
    counted[a] = (counted[a] ?? 0) + 1;
    counted[b] = (counted[b] ?? 0) + 1;
  }
  for (let i = 0; i < n; i++) if (counted[i] !== degree[i]) return null; // sizes match the threads
  return {
    colors: (groups as string[]).map((g) => hexToLinearRgb(g)),
    ids,
    group,
    degree,
    pos,
    links: pairs,
    radius: discRadius(pos),
  };
}

/**
 * The radius the camera must keep in view: the farthest note from the centre (any direction — the disc turns),
 * (Codex r1: the 95th percentile let outer notes leave the screen; the threads' arcs are in fitDisc's rim).
 */
export function discRadius(pos: Float32Array): number {
  let far = 0;
  for (let i = 0; i < pos.length; i += 3)
    far = Math.max(
      far,
      Math.hypot(pos[i] ?? 0, pos[i + 1] ?? 0, pos[i + 2] ?? 0),
    );
  return far * 1.03; // Noah 23:50: closer — every note stays in view, only a bowing thread may touch the edge
}

/** Point size factor per node: hubs (many links) are bigger, like Noah's „size by degree“. */
export function nodeSize(degree: number): number {
  return Math.min(6, 1 + Math.sqrt(degree) * 0.45);
}

const CURVE = 0.32; // Galaxy View: link curve 1 × 0.32

/**
 * Threads arc outwards, away from the galaxy's centre — exactly as Noah's Galaxy View draws them (link curve 1:
 * the control point sits 0.32 × the thread's length beyond the midpoint, along the midpoint's direction).
 */
export function curvePoint(
  pos: Float32Array,
  a: number,
  b: number,
  t: number,
  out: Float32Array,
  at = 0,
): void {
  const ax = pos[a * 3] ?? 0;
  const ay = pos[a * 3 + 1] ?? 0;
  const az = pos[a * 3 + 2] ?? 0;
  const bx = pos[b * 3] ?? 0;
  const by = pos[b * 3 + 1] ?? 0;
  const bz = pos[b * 3 + 2] ?? 0;
  const len = Math.hypot(bx - ax, by - ay, bz - az);
  const mx = (ax + bx) * 0.5;
  const my = (ay + by) * 0.5;
  const mz = (az + bz) * 0.5;
  const m = Math.hypot(mx, my, mz);
  let dx: number;
  let dy = 0;
  let dz: number;
  if (m > 1e-3) {
    dx = mx / m;
    dy = my / m;
    dz = mz / m;
  } else {
    // a thread right through the centre bends sideways in the disc
    const side = Math.hypot(bz - az, bx - ax);
    dx = side > 1e-6 ? (bz - az) / side : 1;
    dz = side > 1e-6 ? -(bx - ax) / side : 0;
  }
  const bend = CURVE * len;
  const cx = mx + dx * bend;
  const cy = my + dy * bend;
  const cz = mz + dz * bend;
  const u = 1 - t;
  out[at] = u * u * ax + 2 * u * t * cx + t * t * bx;
  out[at + 1] = u * u * ay + 2 * u * t * cy + t * t * by;
  out[at + 2] = u * u * az + 2 * u * t * cz + t * t * bz;
}

/** Segments per thread: smooth arcs while few, cheaper ones when the Brain gets huge. */
export function segmentsFor(links: number): number {
  return links > 20_000 ? 3 : links > 8_000 ? 5 : 8;
}

/** Noah 17.11. 20:30: threads in their notes' colour (blue to blue, pink to pink) — only a hint of white. */
const WHITE = 0.06;

/** Line-segment vertices (pairs) + vertex colours for every thread. */
export function threadBuffers(g: Galaxy): {
  positions: Float32Array;
  colors: Float32Array;
} {
  const count = g.links.length / 2;
  const seg = segmentsFor(count);
  const positions = new Float32Array(count * seg * 2 * 3);
  const colors = new Float32Array(count * seg * 2 * 3);
  let v = 0;
  for (let l = 0; l < count; l++) {
    const a = g.links[l * 2] ?? 0;
    const b = g.links[l * 2 + 1] ?? 0;
    const ca = g.colors[g.group[a] ?? 0] ?? [1, 1, 1];
    const cb = g.colors[g.group[b] ?? 0] ?? [1, 1, 1];
    for (let s = 0; s < seg; s++) {
      for (const t of [s / seg, (s + 1) / seg]) {
        curvePoint(g.pos, a, b, t, positions, v * 3);
        // the colour of both ends, a gradient between two groups
        colors[v * 3] = WHITE + (1 - WHITE) * (ca[0] + (cb[0] - ca[0]) * t);
        colors[v * 3 + 1] = WHITE + (1 - WHITE) * (ca[1] + (cb[1] - ca[1]) * t);
        colors[v * 3 + 2] = WHITE + (1 - WHITE) * (ca[2] + (cb[2] - ca[2]) * t);
        v++;
      }
    }
  }
  return { positions, colors };
}

/** Per node: the links touching it (CSR) — signals hop on from where they arrive. */
export function adjacency(g: Galaxy): {
  start: Uint32Array;
  list: Uint32Array;
} {
  const n = g.ids.length;
  const start = new Uint32Array(n + 1);
  for (const node of g.links) start[node + 1] = (start[node + 1] ?? 0) + 1;
  for (let i = 0; i < n; i++)
    start[i + 1] = (start[i + 1] ?? 0) + (start[i] ?? 0);
  const fill = start.slice(0, n);
  const list = new Uint32Array(g.links.length);
  for (let i = 0; i < g.links.length; i++) {
    const node = g.links[i] ?? 0;
    list[fill[node]!++] = i >> 1;
  }
  return { start, list };
}

/** Decorative field stars — NOT notes (Noah: „die Sterne gehören nicht zum Gehirn“): a shell far behind. */
export function fieldStars(
  count: number,
  seed = 0x57a2,
  near = 7,
  far = 16,
): {
  positions: Float32Array;
  colors: Float32Array;
  seeds: Float32Array;
  sizes: Float32Array;
} {
  const rng = createRng(seed);
  const positions = new Float32Array(count * 3);
  const colors = new Float32Array(count * 3);
  const seeds = new Float32Array(count);
  const sizes = new Float32Array(count);
  const tints: [number, number, number][] = [
    [1, 1, 1],
    [0.78, 0.84, 1],
    [1, 0.82, 0.95],
    [1, 0.95, 0.85],
  ];
  for (let i = 0; i < count; i++) {
    const u = rng() * 2 - 1;
    const phi = rng() * Math.PI * 2;
    const r = near + rng() * (far - near);
    const s = Math.sqrt(1 - u * u);
    positions.set([r * s * Math.cos(phi), r * u, r * s * Math.sin(phi)], i * 3);
    const tint = tints[rng() < 0.7 ? 0 : 1 + Math.floor(rng() * 3)] ?? [
      1, 1, 1,
    ];
    colors.set(tint, i * 3);
    seeds[i] = rng();
    sizes[i] = rng() < 0.04 ? 2.2 + rng() * 1.6 : 0.6 + rng() * 1.1;
  }
  return { positions, colors, seeds, sizes };
}

export type SignalMood = "off" | "rest" | "listening" | "thinking" | "speaking";

/** Signals per second by what Ace does — „nicht zu viel, aber auch nicht zu wenig“ (Noah 2026-11-17). */
export function signalRate(mood: SignalMood, level: number): number {
  switch (mood) {
    case "off":
      return 0;
    case "rest":
      return 5;
    case "listening":
    case "speaking":
      return 5 + level * 5;
    case "thinking":
      return 38;
  }
}

export interface Signal {
  link: number;
  forward: boolean;
  start: number;
  duration: number;
  /** How many hops this chain may still take (thinking: a thought travels on). */
  hops: number;
}

export const MAX_SIGNALS = 420; // Noah 17.11. 23:55: one small white dot each, many more

/**
 * Advances the pulses: spawns new ones at `rate`, lets arrived ones hop on along another thread of the node
 * they reached (more often while thinking) and drops the finished. Mutates and returns `signals`.
 */
export function stepSignals(
  signals: Signal[],
  g: Galaxy,
  adj: { start: Uint32Array; list: Uint32Array },
  now: number,
  dt: number,
  rate: number,
  hopChance: number,
  rng: Rng,
): Signal[] {
  const count = g.links.length / 2;
  if (count === 0) {
    signals.length = 0;
    return signals;
  }
  const keep: Signal[] = [];
  for (const s of signals) {
    if (now - s.start < s.duration) {
      keep.push(s);
      continue;
    }
    if (s.hops <= 0 || rng() > hopChance) continue;
    const node = g.links[s.link * 2 + (s.forward ? 1 : 0)] ?? 0;
    const from = adj.start[node] ?? 0;
    const to = adj.start[node + 1] ?? 0;
    if (to - from < 2) continue;
    const next = adj.list[from + Math.floor(rng() * (to - from))] ?? 0;
    if (next === s.link) continue;
    keep.push({
      link: next,
      forward: (g.links[next * 2] ?? 0) === node,
      start: now,
      duration: 0.7 + rng() * 0.8,
      hops: s.hops - 1,
    });
  }
  let budget = rate * dt;
  while (keep.length < MAX_SIGNALS && (budget >= 1 || rng() < budget)) {
    budget -= 1;
    keep.push({
      link: Math.floor(rng() * count),
      forward: rng() < 0.5,
      start: now,
      duration: 0.8 + rng() * 0.9,
      hops: hopChance > 0.3 ? 3 : 1,
    });
  }
  signals.splice(0, signals.length, ...keep);
  return signals;
}

/**
 * Design preview only (plain browser, `?demo=…`): a seeded galaxy shaped like Noah's — two big clouds (AI Brain
 * pink, Ace blue) with hubs, a few small groups. `notes` lets the preview show the growth and the zoom-out.
 */
export function demoGalaxy(notes = 370, seed = 0xace2): Galaxy {
  const rng = createRng(seed);
  const colors = [
    "#c13584",
    "#515bd4",
    "#dd2a7b",
    "#8134af",
    "#5fa8f5", // Noah 18.11.: no orange/yellow (same as brain_graph.GROUPS)
    "#a77bf3",
    "#e1306c",
    "#9aa3c7",
  ].map((c) => hexToLinearRgb(c));
  const n = Math.max(2, notes);
  const scale = Math.sqrt(n / 300);
  const group = new Uint8Array(n);
  const pos = new Float32Array(n * 3);
  const centres: [number, number][] = [
    [0.45, 0.05],
    [-0.5, -0.05],
    [0.05, 0.55],
    [-0.1, -0.6],
    [0.7, -0.5],
    [-0.7, 0.5],
    [0.2, -0.3],
    [0, 0],
  ];
  for (let i = 0; i < n; i++) {
    const roll = rng();
    const g = roll < 0.48 ? 0 : roll < 0.92 ? 1 : 2 + Math.floor(rng() * 6);
    group[i] = g;
    const [cx, cz] = centres[g] ?? [0, 0];
    const r = Math.sqrt(rng()) * (g < 2 ? 0.62 : 0.2);
    const a = rng() * Math.PI * 2;
    const x = (cx + r * Math.cos(a)) * scale;
    const z = (cz + r * Math.sin(a)) * scale;
    const twist = Math.hypot(x, z) * 0.9;
    pos.set(
      [
        x * Math.cos(twist) - z * Math.sin(twist),
        (rng() - 0.5) * 0.12 * scale,
        x * Math.sin(twist) + z * Math.cos(twist),
      ],
      i * 3,
    );
  }
  const pairs: number[] = [];
  const hubs = Array.from({ length: Math.ceil(n / 60) }, () =>
    Math.floor(rng() * n),
  );
  for (let i = 1; i < n; i++) {
    const links = 1 + Math.floor(rng() * 4);
    for (let k = 0; k < links; k++) {
      const same = rng() < 0.75;
      let j = Math.floor(rng() * i);
      if (same) {
        for (let tries = 0; tries < 12 && group[j] !== group[i]; tries++)
          j = Math.floor(rng() * i);
      }
      if (rng() < 0.3) j = hubs[Math.floor(rng() * hubs.length)] ?? j;
      if (j !== i) pairs.push(Math.min(i, j), Math.max(i, j));
    }
  }
  const links = new Uint32Array(pairs);
  const degree = new Uint32Array(n);
  for (const node of links) degree[node] = (degree[node] ?? 0) + 1;
  return {
    colors,
    ids: Array.from({ length: n }, (_, i) => i.toString(16)),
    group,
    degree,
    pos,
    links,
    radius: discRadius(pos),
  };
}

/** [distance from the axis, half-height] pairs the outline must enclose. */
export type Profile = [number, number][];

/**
 * The galaxy's real outline (Noah 18.11.: a thick lens, not flat): per ring of distance from the axis, the
 * highest note in it (Codex r1: an ideal oval would let a high note far out leave the screen) — plus the threads'
 * arcs a little above the rim.
 */
export function outline(pos: Float32Array, r: number): Profile {
  const rings = 8;
  const high = new Array<number>(rings).fill(-1);
  for (let i = 0; i < pos.length; i += 3) {
    const rho = Math.hypot(pos[i] ?? 0, pos[i + 2] ?? 0);
    const ring = Math.min(
      rings - 1,
      Math.floor((rho / Math.max(r, 1e-6)) * rings),
    );
    high[ring] = Math.max(high[ring] ?? -1, Math.abs(pos[i + 1] ?? 0));
  }
  const out: Profile = high.flatMap((h, ring): Profile =>
    h < 0 ? [] : [[((ring + 1) / rings) * r, h * 1.05]],
  );
  out.push([r, 0.1 * r]);
  return out;
}

/** Outline points every way the galaxy turns; without a profile: a flat disc with the threads' arcs. */
function rim(r: number, profile?: Profile): [number, number, number][] {
  const out: [number, number, number][] = [];
  for (let k = 0; k < 32; k++) {
    const a = (k / 32) * Math.PI * 2;
    for (const [rho, h] of profile ?? [[r, 0.2 * r]])
      for (const y of [-h, h])
        out.push([rho * Math.cos(a), y, rho * Math.sin(a)]);
  }
  return out;
}

/** Where a point lands on screen (-1..1 both ways) for a camera at `d` along (0, up, √(1-up²)) → origin. */
export function project(
  p: [number, number, number],
  d: number,
  fovDeg: number,
  up: number,
  aspect: number,
): [number, number] | null {
  const back = Math.sqrt(1 - up * up);
  const t = Math.tan((fovDeg * Math.PI) / 360);
  const q = [p[0], p[1] - up * d, p[2] - back * d];
  const depth = -(q[1]! * up + q[2]! * back); // along the view direction
  if (depth <= 0.01) return null;
  const y = q[1]! * back - q[2]! * up;
  return [q[0]! / (depth * t * aspect), y / (depth * t)];
}

/**
 * Camera distance that keeps a turning disc of radius `r` fully on screen in perspective (Codex r2: the near rim
 * looms larger than a flat estimate) — the smallest distance at which every rim point stays inside a margin.
 */
export function fitDisc(
  fovDeg: number,
  up: number,
  r: number,
  aspect: number,
  profile?: Profile,
): number {
  const points = rim(r, profile);
  const inside = (d: number) =>
    points.every((p) => {
      const s = project(p, d, fovDeg, up, aspect);
      return (
        s !== null && Math.abs(s[0]) <= 0.98 && s[1] <= 0.95 && s[1] >= -0.82
      );
    });
  let lo = r * 0.5;
  let hi = r * 40;
  for (let i = 0; i < 40; i++) {
    const mid = (lo + hi) / 2;
    if (inside(mid)) hi = mid;
    else lo = mid;
  }
  return hi;
}

/**
 * Where the galaxy sits on screen — [centre x, centre y, half-width, half-height] in -1..1 — the box of its turning
 * outline (Noah 18.11.: shooting stars pass BEHIND it, so they fade there). `lift`: camera and aim raised by it.
 */
export function screenEllipse(
  fovDeg: number,
  up: number,
  r: number,
  aspect: number,
  d: number,
  profile?: Profile,
  lift = 0,
): [number, number, number, number] {
  const pts: [number, number][] = [];
  for (const p of rim(r, profile)) {
    const s = project([p[0], p[1] - lift, p[2]], d, fovDeg, up, aspect);
    if (s) pts.push(s);
  }
  if (pts.length === 0) return [0, 0, 0, 0];
  const xs = pts.map((s) => s[0]);
  const ys = pts.map((s) => s[1]);
  const [x0, x1] = [Math.min(...xs), Math.max(...xs)];
  const [y0, y1] = [Math.min(...ys), Math.max(...ys)];
  const cx = (x0 + x1) / 2;
  const cy = (y0 + y1) / 2;
  const ax = Math.max((x1 - x0) / 2, 1e-6);
  const ay = Math.max((y1 - y0) / 2, 1e-6);
  // the lens is boxy (thick in the middle): grow the box's ellipse until every outline point is inside (Codex r1)
  const grow = Math.sqrt(
    Math.max(
      1,
      ...pts.map((s) => ((s[0] - cx) / ax) ** 2 + ((s[1] - cy) / ay) ** 2),
    ),
  );
  return [cx, cy, ax * grow, ay * grow];
}

export interface Meteor {
  dur: number; // seconds to cross
  from: [number, number, number]; // head at the start
  dir: [number, number, number]; // unit direction of flight
  travel: number; // how far the head flies
  len: number; // tail length
  glow: number; // brightness 0..1
}

/**
 * A shooting star in the sky's own frame: camera at `(0, up, √(1-up²))·4` looking at the origin (Noah 18.11.):
 * it starts fully outside one side of the picture and flies until it is out past the other — never pops up or
 * vanishes in view. Near ones (just behind the Brain) cross in ~2 s; `far` ones lie deep in the background,
 * dimmer, and take 4–7 s.
 */
export function meteorPath(
  rnd: () => number,
  up: number,
  fovDeg: number,
  aspect: number,
  far: boolean,
): Meteor {
  const back = Math.sqrt(1 - up * up);
  const k = far ? 16 + rnd() * 10 : 7 + rnd() * 4; // depth behind the origin
  const halfH = (4 + k) * Math.tan((fovDeg * Math.PI) / 360);
  const halfW = halfH * aspect;
  const side = rnd() < 0.5 ? -1 : 1;
  const tilt = 0.06 + rnd() * 0.19; // a little downwards
  const len = halfW * (0.12 + rnd() * 0.1);
  const x = -side * (halfW + len); // the whole streak starts outside the picture
  // on screen: the upper part — high enough that it is still in the picture half-way (Codex r1)
  const y = (0.15 + rnd() * 0.7) * halfH;
  // screen up in the world: (0, back, -up); the picture's plane lies at -view·k
  const from: [number, number, number] = [
    x,
    -up * k + y * back,
    -back * k - y * up,
  ];
  const c = Math.cos(tilt);
  const s = -Math.sin(tilt);
  return {
    dur: far ? 4.5 + rnd() * 2.5 : 1.8 + rnd() * 0.8,
    from,
    dir: [side * c, s * back, -s * up],
    travel: (2 * (halfW + len)) / c,
    len,
    glow: far ? 0.4 + rnd() * 0.15 : 0.8 + rnd() * 0.2,
  };
}

export const MAX_FOCUS = 8;

/** The desktop's `brain.focus`: ids of the notes Ace just read (never names) — null when anything is off. */
export function parseFocus(payload: unknown): string[] | null {
  if (typeof payload !== "object" || payload === null) return null;
  if (Object.keys(payload).join() !== "ids") return null;
  const { ids } = payload as { ids: unknown };
  if (
    !Array.isArray(ids) ||
    ids.length > MAX_FOCUS ||
    !ids.every(
      (id) =>
        typeof id === "string" && id.length <= LIMITS.idChars && ID.test(id),
    )
  )
    return null;
  return ids as string[];
}

/**
 * Ace reads a note (Noah: „Signale, wie er gerade denkt“): a burst of signals leaves that note along up to
 * `count` of its threads, each may hop on once more. Respects MAX_SIGNALS; mutates and returns `signals`.
 */
export function burstFrom(
  signals: Signal[],
  g: Galaxy,
  adj: { start: Uint32Array; list: Uint32Array },
  node: number,
  now: number,
  rng: Rng,
  count = 3,
): Signal[] {
  const from = adj.start[node] ?? 0;
  const to = adj.start[node + 1] ?? 0;
  for (let k = 0; k < count && from + k < to; k++) {
    if (signals.length >= MAX_SIGNALS) break;
    const link =
      adj.list[from + Math.floor(rng() * (to - from))] ?? adj.list[from] ?? 0;
    signals.push({
      link,
      forward: (g.links[link * 2] ?? 0) === node,
      start: now + k * 0.12,
      duration: 0.9 + rng() * 0.6,
      hops: 2,
    });
  }
  return signals;
}
