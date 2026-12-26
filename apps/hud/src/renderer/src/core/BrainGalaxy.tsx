import { Canvas, useFrame, useThree } from "@react-three/fiber";
import { Bloom, EffectComposer } from "@react-three/postprocessing";
import type { BloomEffect } from "postprocessing";
import { useEffect, useMemo, useRef, type RefObject } from "react";
import {
  AddEquation,
  BufferAttribute,
  BufferGeometry,
  CustomBlending,
  DynamicDrawUsage,
  Group,
  OneFactor,
  PerspectiveCamera,
  PlaneGeometry,
  ShaderMaterial,
  SrcAlphaFactor,
  Vector2,
  Vector3,
  Vector4,
  ZeroFactor,
  type ShaderMaterialParameters,
} from "three";
import { useGalaxy, galaxyNow } from "../state/galaxy";
import { useHud } from "../state/hud";
import type { VoiceState } from "../state/voice";
import { demoFrom } from "./demo";
import {
  adjacency,
  burstFrom,
  curvePoint,
  demoGalaxy,
  fitDisc,
  meteorPath,
  outline,
  screenEllipse,
  fieldStars,
  MAX_SIGNALS,
  nodeSize,
  signalRate,
  stepSignals,
  threadBuffers,
  type Galaxy,
  type Meteor,
  type Signal,
  type SignalMood,
} from "./galaxyData";
import {
  meteorFragment,
  nebulaFragment,
  nebulaVertex,
  nodeFragment,
  nodeVertex,
  signalFragment,
  signalVertex,
  starFragment,
  starVertex,
  threadFragment,
  threadVertex,
} from "./galaxyShaders";
import { dampFactor, hexToLinearRgb } from "./math/easing";
import { FpsMeter, QualityController, QUALITY_LEVELS } from "./math/quality";
import { createRng } from "./math/random";
import { useReducedMotion } from "./useReducedMotion";

/**
 * Ace's background is Noah's Brain (Noah 2026-11-17, with a screenshot of his Obsidian Galaxy View): every note a
 * glowing point in its folder's colour, every [[link]] a faint arcing thread, the whole a flat spiral galaxy that
 * turns to the right. Decorative field stars and a light nebula around it are NOT notes. When the vault grows the
 * galaxy grows (its area follows the number of notes) and the camera zooms out only when it would leave the
 * screen; a new note lights up where it is born.
 *
 * Honesty rule (as for the old core): every reaction follows the real voice state and level — signals run along
 * the threads now and then at rest, more while listening, chains of them while thinking, with the voice while
 * speaking; asleep the galaxy dims and slows. Nothing clickable, no note names (a shared screen shows the shape).
 */

export interface BrainGalaxyProps {
  state: VoiceState;
  /** 0..1 smoothed audio level. */
  level: number;
  /** Boot sequence: 0 = dark, 1 = fully ignited. */
  ignition: number;
  onFps?: (fps: number) => void;
  /** Design preview only (plain browser): a demo galaxy and a synthetic voice level. */
  demo?: boolean;
}

/** `?demo=…` design preview — only in a plain browser, never in Ace-OS (`window.ace` exists); see `demo.ts`. */
export function demoState(): VoiceState | null {
  if (typeof window === "undefined") return null;
  return demoFrom(window.location.search, Boolean(window.ace));
}

const FOV = 30; // Noah 23:50: less perspective — the far cloud is not squeezed smaller than the near one
/** The camera keeps at least this radius in view: room to grow before it has to zoom out. */
const MIN_FIT = 1.2; // Noah 17.11.: „zoom noch ein wenig weiter rein“
/** The camera looks onto the galaxy from ~21° above (Noah 18.11.: „die Angle von der Kamera 10 bis 20 Grad
 * abflachen“ — it was ~32°, then ~17°; 15:40 „vielleicht 3-4 Grad höher“). */
const VIEW = new Vector3(0, 0.38, 1).normalize();
/** Shooting stars (Noah 18.11.): decoration behind the Brain, at most this many at once, never a note. */
const METEORS = 3;
const SPIN = 0.075; // rad/s (Noah 17.11.: „ein wenig schneller“), to the right (Noah: „das Ganze dreht sich nach rechts“)
const NODE_SIZE = 0.024; // Noah 18.11.: the notes a little bigger, the net a little quieter — more sorted
const STARS = 8500; // Noah 17.11.: „noch mehr Sterne“, 18.11.: „ganz bisschen mehr Weltraumstaub“

const ADDITIVE: ShaderMaterialParameters = {
  transparent: true,
  depthWrite: false,
  depthTest: false,
  blending: CustomBlending,
  blendEquation: AddEquation,
  blendSrc: SrcAlphaFactor,
  blendDst: OneFactor,
  blendEquationAlpha: AddEquation,
  blendSrcAlpha: ZeroFactor,
  blendDstAlpha: OneFactor,
};

function setUniform(material: ShaderMaterial, name: string, value: number) {
  const u = material.uniforms[name];
  if (u) u.value = value;
}

function moodOf(state: VoiceState): SignalMood {
  switch (state) {
    case "listening":
    case "thinking":
    case "speaking":
      return state;
    default:
      return "rest";
  }
}

function seedOf(id: string): number {
  let h = 2166136261;
  for (let i = 0; i < id.length; i++)
    h = Math.imul(h ^ id.charCodeAt(i), 16777619);
  return ((h >>> 0) % 10_000) / 10_000;
}

interface Cloud {
  position: [number, number, number];
  scale: number;
  color: Vector3;
  alpha: number;
  seed: number;
}

/** Light nebula behind the big groups, plus a deep violet haze in the middle. */
function clouds(g: Galaxy | null): Cloud[] {
  const deep = hexToLinearRgb("#3b1f6e");
  const blue = hexToLinearRgb("#1d2a6b");
  const core = hexToLinearRgb("#9b5cf6"); // violet between the two clouds, as in Noah's Galaxy View (was pale pink)
  const base: Cloud[] = [
    {
      position: [0, -0.05, 0],
      scale: 1.8,
      color: new Vector3(...deep),
      alpha: 0.22,
      seed: 0.13,
    },
    {
      position: [0, 0.04, 0],
      scale: 0.75,
      color: new Vector3(...core),
      alpha: 0.32,
      seed: 0.42,
    },
    {
      position: [-0.6, -0.1, 0.3],
      scale: 1.2,
      color: new Vector3(...blue),
      alpha: 0.12,
      seed: 0.71,
    },
  ];
  if (!g || g.ids.length === 0) return base;
  const n = g.ids.length;
  const sums = new Map<number, [number, number, number, number]>();
  for (let i = 0; i < n; i++) {
    const k = g.group[i] ?? 0;
    const s = sums.get(k) ?? [0, 0, 0, 0];
    s[0] += g.pos[i * 3] ?? 0;
    s[1] += g.pos[i * 3 + 1] ?? 0;
    s[2] += g.pos[i * 3 + 2] ?? 0;
    s[3] += 1;
    sums.set(k, s);
  }
  const scale = Math.max(g.radius, 0.5);
  for (const cloud of base) cloud.scale *= scale; // the haze and the core grow with the galaxy
  const out = [...base];
  for (const [k, [x, y, z, count]] of sums) {
    if (count < Math.max(4, n * 0.03)) continue;
    const c = g.colors[k] ?? [1, 1, 1];
    out.push({
      position: [x / count, y / count - 0.05, z / count],
      scale: scale * (0.45 + 1.0 * Math.sqrt(count / n)),
      color: new Vector3(c[0], c[1], c[2]),
      alpha: 0.18,
      seed: (k * 0.37) % 1,
    });
  }
  const hubs = Array.from(g.degree.keys())
    .filter((i) => (g.degree[i] ?? 0) >= 12)
    .sort((a, b) => (g.degree[b] ?? 0) - (g.degree[a] ?? 0))
    .slice(0, 8);
  for (const i of hubs) {
    const c = g.colors[g.group[i] ?? 0] ?? [1, 1, 1];
    out.push({
      position: [
        g.pos[i * 3] ?? 0,
        g.pos[i * 3 + 1] ?? 0,
        g.pos[i * 3 + 2] ?? 0,
      ],
      scale: scale * 0.32,
      color: new Vector3(0.5 + c[0] * 0.5, 0.5 + c[1] * 0.5, 0.5 + c[2] * 0.5),
      alpha: 0.55,
      seed: seedOf(g.ids[i] ?? ""),
    });
  }
  return out;
}

interface SceneProps {
  input: RefObject<BrainGalaxyProps>;
  reducedMotion: boolean;
  host: RefObject<HTMLDivElement | null>;
  galaxy: Galaxy | null;
  births: ReadonlyMap<string, number>;
}

function GalaxyScene({
  input,
  reducedMotion,
  host,
  galaxy,
  births,
}: SceneProps) {
  const camera = useThree((s) => s.camera);
  const gl = useThree((s) => s.gl);
  const width = useThree((s) => s.size.width);
  const height = useThree((s) => s.size.height);
  const setDpr = useThree((s) => s.setDpr);
  const bloom = useRef<BloomEffect>(null);
  const spin = useRef<Group>(null);
  const sky = useRef<Group>(null);
  const shoot = useRef<Group>(null);
  const meteorList = useRef<(Meteor & { start: number })[]>([]);
  const nextMeteor = useRef(2);
  const distance = useRef(0);
  const quality = useMemo(() => new QualityController({ initialLevel: 1 }), []);
  const meter = useMemo(() => new FpsMeter(1), []);
  const rng = useMemo(() => createRng(0x5167), []);
  const signals = useRef<Signal[]>([]);

  const meteors = useMemo(() => {
    const geometry = new BufferGeometry();
    const position = new BufferAttribute(new Float32Array(METEORS * 6), 3);
    const color = new BufferAttribute(new Float32Array(METEORS * 6), 3);
    for (const a of [position, color]) a.setUsage(DynamicDrawUsage);
    geometry.setAttribute("position", position);
    geometry.setAttribute("aColor", color);
    const material = new ShaderMaterial({
      ...ADDITIVE,
      vertexShader: threadVertex,
      fragmentShader: meteorFragment,
      uniforms: {
        uOpacity: { value: 0 },
        uRes: { value: new Vector2(1, 1) },
        uEllipse: { value: new Vector4(0, 0, 0, 0) },
      },
    });
    return { geometry, material, position, color };
  }, []);

  const stars = useMemo(() => {
    const data = fieldStars(STARS);
    const geometry = new BufferGeometry();
    geometry.setAttribute("position", new BufferAttribute(data.positions, 3));
    geometry.setAttribute("aColor", new BufferAttribute(data.colors, 3));
    geometry.setAttribute("aSeed", new BufferAttribute(data.seeds, 1));
    geometry.setAttribute("aSize", new BufferAttribute(data.sizes, 1));
    const material = new ShaderMaterial({
      ...ADDITIVE,
      vertexShader: starVertex,
      fragmentShader: starFragment,
      uniforms: {
        uViewport: { value: 1080 },
        uTime: { value: 0 },
        uTwinkle: { value: 1 },
        uBright: { value: 0 },
        uPersp: { value: 0 },
      },
    });
    return { geometry, material };
  }, []);

  const nodes = useMemo(() => {
    const geometry = new BufferGeometry();
    const n = galaxy?.ids.length ?? 0;
    const color = new Float32Array(n * 3);
    const size = new Float32Array(n);
    const seed = new Float32Array(n);
    const birth = new Float32Array(n).fill(-10);
    for (let i = 0; i < n && galaxy; i++) {
      color.set(galaxy.colors[galaxy.group[i] ?? 0] ?? [1, 1, 1], i * 3);
      size[i] = nodeSize(galaxy.degree[i] ?? 0);
      const id = galaxy.ids[i] ?? "";
      seed[i] = seedOf(id);
      birth[i] = births.get(id) ?? -10;
    }
    geometry.setAttribute(
      "position",
      new BufferAttribute(galaxy?.pos ?? new Float32Array(0), 3),
    );
    geometry.setAttribute("aColor", new BufferAttribute(color, 3));
    geometry.setAttribute("aSize", new BufferAttribute(size, 1));
    geometry.setAttribute("aSeed", new BufferAttribute(seed, 1));
    geometry.setAttribute("aBirth", new BufferAttribute(birth, 1));
    const focus = new BufferAttribute(new Float32Array(n).fill(-10), 1);
    focus.setUsage(DynamicDrawUsage);
    geometry.setAttribute("aFocus", focus);
    const material = new ShaderMaterial({
      ...ADDITIVE,
      vertexShader: nodeVertex,
      fragmentShader: nodeFragment,
      uniforms: {
        uSize: { value: NODE_SIZE },
        uViewport: { value: 1080 },
        uTime: { value: 0 },
        uTwinkle: { value: 2 },
        uBright: { value: 0 },
        uPulse: { value: 0 },
      },
    });
    return { geometry, material, focus };
  }, [galaxy, births]);
  const index = useMemo(
    () => new Map((galaxy?.ids ?? []).map((id, i) => [id, i])),
    [galaxy],
  );

  const threads = useMemo(() => {
    const geometry = new BufferGeometry();
    const data = galaxy
      ? threadBuffers(galaxy)
      : { positions: new Float32Array(0), colors: new Float32Array(0) };
    geometry.setAttribute("position", new BufferAttribute(data.positions, 3));
    geometry.setAttribute("aColor", new BufferAttribute(data.colors, 3));
    const material = new ShaderMaterial({
      ...ADDITIVE,
      vertexShader: threadVertex,
      fragmentShader: threadFragment,
      uniforms: { uOpacity: { value: 0 } },
    });
    return { geometry, material };
  }, [galaxy]);

  const adj = useMemo(() => (galaxy ? adjacency(galaxy) : null), [galaxy]);
  // the real outline the camera keeps in view (MIN_FIT: room to grow before it zooms out)
  const thickness = useMemo(
    () =>
      outline(
        galaxy?.pos ?? new Float32Array(0),
        Math.max(MIN_FIT, galaxy?.radius ?? 0),
      ),
    [galaxy],
  );
  const lift = useMemo(() => {
    if (!galaxy || galaxy.ids.length === 0) return 0;
    let sum = 0;
    for (let i = 1; i < galaxy.pos.length; i += 3) sum += galaxy.pos[i] ?? 0;
    return (sum / galaxy.ids.length) * 0.6;
  }, [galaxy]);

  const pulses = useMemo(() => {
    const count = MAX_SIGNALS;
    const geometry = new BufferGeometry();
    const position = new BufferAttribute(new Float32Array(count * 3), 3);
    const color = new BufferAttribute(new Float32Array(count * 3), 3);
    const alpha = new BufferAttribute(new Float32Array(count), 1);
    const size = new BufferAttribute(new Float32Array(count), 1);
    for (const a of [position, color, alpha, size])
      a.setUsage(DynamicDrawUsage);
    geometry.setAttribute("position", position);
    geometry.setAttribute("aColor", color);
    geometry.setAttribute("aAlpha", alpha);
    geometry.setAttribute("aSize", size);
    geometry.setDrawRange(0, 0);
    const material = new ShaderMaterial({
      ...ADDITIVE,
      vertexShader: signalVertex,
      fragmentShader: signalFragment,
      uniforms: { uViewport: { value: 1080 }, uSize: { value: NODE_SIZE } },
    });
    return { geometry, material, position, color, alpha, size };
  }, []);

  const nebula = useMemo(() => {
    const geometry = new PlaneGeometry(1, 1);
    return clouds(galaxy).map((c) => ({
      ...c,
      geometry,
      material: new ShaderMaterial({
        ...ADDITIVE,
        vertexShader: nebulaVertex,
        fragmentShader: nebulaFragment,
        uniforms: {
          uScale: { value: c.scale },
          uColor: { value: c.color },
          uAlpha: { value: 0 },
          uTime: { value: 0 },
          uSeed: { value: c.seed },
        },
      }),
    }));
  }, [galaxy]);

  useEffect(
    () => () => {
      for (const part of [nodes, threads]) {
        part.geometry.dispose();
        part.material.dispose();
      }
    },
    [nodes, threads],
  );
  useEffect(
    () => () => {
      nebula[0]?.geometry.dispose();
      for (const c of nebula) c.material.dispose();
    },
    [nebula],
  );
  useEffect(
    () => () => {
      for (const part of [stars, pulses, meteors]) {
        part.geometry.dispose();
        part.material.dispose();
      }
    },
    [stars, pulses, meteors],
  );
  useEffect(() => {
    signals.current = []; // a new galaxy: old link indexes mean nothing any more
  }, [galaxy]);

  // Ace reads notes right now (brain.focus): they flare and signals leave them — his real thinking
  const focus = useGalaxy((s) => s.focus);
  useEffect(() => {
    if (!focus || !galaxy || !adj || galaxyNow() - focus.at > 2) return; // fresh only, not on a redraw
    for (const id of focus.ids) {
      const i = index.get(id);
      if (i === undefined) continue;
      nodes.focus.setX(i, focus.at);
      if (!reducedMotion)
        burstFrom(signals.current, galaxy, adj, i, focus.at, rng);
    }
    nodes.focus.needsUpdate = true;
  }, [focus, galaxy, adj, index, nodes, reducedMotion, rng]);

  useFrame((_, delta) => {
    const props = input.current;
    const now = galaxyNow();
    const dt = Math.min(delta, 0.1);
    const asleep = props.state === "sleeping" || props.state === "offline";
    const level = props.demo
      ? Math.max(0, 0.38 + 0.32 * Math.sin(now * 7.3) * Math.sin(now * 1.7))
      : props.level;
    const talking = props.state === "speaking" || props.state === "listening";
    const pulse = talking
      ? level
      : props.state === "thinking"
        ? 0.3 + 0.15 * Math.sin(now * 3.1)
        : 0;
    const bright = props.ignition * (asleep ? 0.6 : 1);

    // camera: the galaxy always fits — it grows on screen until it would leave it, then the camera backs off
    if (camera instanceof PerspectiveCamera && height > 0) {
      const target = fitDisc(
        FOV,
        VIEW.y,
        Math.max(MIN_FIT, galaxy?.radius ?? 0),
        width / height,
        thickness,
      );
      distance.current =
        distance.current === 0
          ? target
          : distance.current +
            (target - distance.current) * dampFactor(dt, 1.4);
      camera.fov = FOV;
      camera.position.copy(VIEW).multiplyScalar(distance.current);
      camera.position.y += lift;
      camera.lookAt(0, lift, 0);
      camera.updateProjectionMatrix();
      sky.current?.scale.setScalar(distance.current / 4);
      if (shoot.current) {
        // the sky's frame: camera at VIEW·4 looking at the origin (meteorPath), whatever the zoom and lift
        shoot.current.scale.setScalar(distance.current / 4);
        shoot.current.position.y = lift;
      }
      const e = screenEllipse(
        FOV,
        VIEW.y,
        Math.max(MIN_FIT, galaxy?.radius ?? 0),
        width / height,
        distance.current,
        thickness,
        lift,
      );
      const u = meteors.material.uniforms;
      (u.uEllipse?.value as Vector4 | undefined)?.set(...e);
      (u.uRes?.value as Vector2 | undefined)?.set(
        gl.domElement.width,
        gl.domElement.height,
      );
    }
    if (!reducedMotion) {
      if (spin.current)
        spin.current.rotation.y += dt * SPIN * (asleep ? 0.45 : 1);
      if (sky.current) sky.current.rotation.y += dt * SPIN * 0.3;
    }

    const viewport = gl.domElement.height;
    setUniform(stars.material, "uViewport", viewport);
    setUniform(stars.material, "uTime", now);
    setUniform(stars.material, "uTwinkle", reducedMotion ? 0 : 1);
    setUniform(stars.material, "uBright", props.ignition * (asleep ? 0.7 : 1));
    setUniform(nodes.material, "uViewport", viewport);
    setUniform(nodes.material, "uTime", now);
    setUniform(nodes.material, "uTwinkle", reducedMotion ? 0 : 2);
    setUniform(nodes.material, "uBright", bright * 0.78); // Noah 18.11.: the notes a little darker
    setUniform(nodes.material, "uPulse", pulse);
    // coloured threads are darker than the old near-white ones: a little more opacity keeps the net visible
    setUniform(threads.material, "uOpacity", bright * (0.13 + pulse * 0.05)); // Noah 18.11.: more see-through
    for (const c of nebula) {
      setUniform(c.material, "uAlpha", c.alpha * 0.48 * props.ignition); // Noah 17.11.: Nebel kleiner, mehr Schwarz; 18.11.: a touch more dust
      setUniform(c.material, "uTime", reducedMotion ? 0 : now);
    }

    // signals along the threads
    let drawn = 0;
    if (galaxy && adj && !reducedMotion && props.ignition > 0.6) {
      const mood = moodOf(props.state);
      const rate = signalRate(mood, level) * (asleep ? 0.4 : 1);
      stepSignals(
        signals.current,
        galaxy,
        adj,
        now,
        dt,
        rate,
        mood === "thinking" ? 0.75 : 0.25,
        rng,
      );
      const point = new Float32Array(3);
      for (const s of signals.current) {
        const a = galaxy.links[s.link * 2] ?? 0;
        const b = galaxy.links[s.link * 2 + 1] ?? 0;
        const t = (now - s.start) / s.duration;
        if (t < 0 || t > 1) continue;
        curvePoint(galaxy.pos, s.forward ? a : b, s.forward ? b : a, t, point);
        pulses.position.setXYZ(
          drawn,
          point[0] ?? 0,
          point[1] ?? 0,
          point[2] ?? 0,
        );
        pulses.color.setXYZ(drawn, 1, 1, 1);
        pulses.alpha.setX(drawn, bright * Math.sin(Math.PI * t) ** 0.5);
        pulses.size.setX(drawn, 1.0 * (1 + pulse * 0.3));
        drawn++;
      }
    }
    pulses.geometry.setDrawRange(0, drawn);
    for (const a of [pulses.position, pulses.color, pulses.alpha, pulses.size])
      a.needsUpdate = true;
    setUniform(pulses.material, "uViewport", viewport);

    const list = meteorList.current;
    if (reducedMotion) list.length = 0; // Codex r1: switched on mid-flight — gone at once
    if (!reducedMotion && props.ignition > 0.6 && now >= nextMeteor.current) {
      nextMeteor.current = now + (asleep ? 8 : 3) + rng() * 6;
      if (list.length < METEORS && height > 0)
        list.push({
          start: now,
          ...meteorPath(rng, VIEW.y, FOV, width / height, rng() < 0.4),
        });
    }
    for (let i = list.length - 1; i >= 0; i--) {
      const m = list[i];
      if (m && now - m.start > m.dur) list.splice(i, 1);
    }
    for (let i = 0; i < METEORS; i++) {
      const m = list[i];
      const k = m ? Math.min(1, (now - m.start) / m.dur) : 0;
      const dir = m ? new Vector3(...m.dir) : new Vector3();
      const head = m
        ? new Vector3(...m.from).addScaledVector(dir, k * m.travel)
        : new Vector3();
      const tail = head.clone().addScaledVector(dir, -(m?.len ?? 0));
      const glow = m ? m.glow : 0;
      meteors.position.setXYZ(i * 2, head.x, head.y, head.z);
      meteors.position.setXYZ(i * 2 + 1, tail.x, tail.y, tail.z);
      meteors.color.setXYZ(i * 2, glow, glow, glow);
      meteors.color.setXYZ(i * 2 + 1, 0, 0, 0);
    }
    meteors.position.needsUpdate = true;
    meteors.color.needsUpdate = true;
    setUniform(
      meteors.material,
      "uOpacity",
      props.ignition * (asleep ? 0.5 : 0.9),
    );

    if (bloom.current)
      bloom.current.intensity =
        (0.85 + pulse * 0.7) * props.ignition * (asleep ? 0.7 : 1);

    const fps = meter.tick(delta);
    if (fps !== null) {
      props.onFps?.(fps);
      const q = QUALITY_LEVELS[quality.sample(fps)];
      if (q) setDpr(Math.min(window.devicePixelRatio || 1, q.maxDpr));
      const el = host.current;
      if (el) {
        el.dataset.nodes = String(galaxy?.ids.length ?? 0);
        el.dataset.links = String((galaxy?.links.length ?? 0) / 2);
        el.dataset.signals = String(signals.current.length);
        el.dataset.fps = fps.toFixed(1);
      }
    }
  });

  return (
    <>
      <group ref={shoot}>
        <lineSegments
          geometry={meteors.geometry}
          material={meteors.material}
          renderOrder={0}
          frustumCulled={false}
        />
      </group>
      <group ref={sky}>
        <points
          geometry={stars.geometry}
          material={stars.material}
          renderOrder={0}
          frustumCulled={false}
        />
      </group>
      <group ref={spin}>
        {nebula.map((c, i) => (
          <mesh
            key={i}
            position={c.position}
            geometry={c.geometry}
            material={c.material}
            renderOrder={1}
            frustumCulled={false}
          />
        ))}
        <lineSegments
          geometry={threads.geometry}
          material={threads.material}
          renderOrder={2}
          frustumCulled={false}
        />
        <points
          geometry={nodes.geometry}
          material={nodes.material}
          renderOrder={3}
          frustumCulled={false}
        />
        <points
          geometry={pulses.geometry}
          material={pulses.material}
          renderOrder={4}
          frustumCulled={false}
        />
      </group>
      <EffectComposer multisampling={0} enableNormalPass={false}>
        <Bloom
          ref={bloom}
          mipmapBlur
          intensity={0}
          luminanceThreshold={0.08}
          luminanceSmoothing={0.3}
          radius={0.72}
        />
      </EffectComposer>
    </>
  );
}

/** Without WebGL: a still violet haze instead of an empty ground. */
function StaticGlow() {
  return (
    <div
      style={{
        position: "absolute",
        inset: 0,
        background:
          "radial-gradient(ellipse at 50% 55%, color-mix(in oklab, var(--ion) 22%, transparent) 0%, transparent 45%)",
      }}
    />
  );
}

function demoNotes(): number {
  if (typeof window === "undefined") return 370;
  const wanted = Number(
    new URLSearchParams(window.location.search).get("notes"),
  );
  return Number.isInteger(wanted) && wanted >= 2 && wanted <= 10_000
    ? wanted
    : 370;
}

/** Fills its parent; transparent background. Paused (no frames) while Ace-OS is minimised. */
export function BrainGalaxy(props: BrainGalaxyProps) {
  const input = useRef<BrainGalaxyProps>(props);
  const host = useRef<HTMLDivElement>(null);
  const reducedMotion = useReducedMotion();
  const minimized = useHud((s) => s.minimized);
  const live = useGalaxy((s) => s.galaxy);
  const births = useGalaxy((s) => s.births);
  const fromFile = useMemo(
    () =>
      props.demo &&
      new URLSearchParams(window.location.search).get("galaxy") === "file",
    [props.demo],
  );
  const demo = useMemo(
    () => (props.demo && !fromFile ? demoGalaxy(demoNotes()) : null),
    [props.demo, fromFile],
  );
  const galaxy = demo ?? live;

  useEffect(() => {
    input.current = props;
  });

  // design preview with a real shape: `?demo=…&galaxy=file` reads galaxy.json next to the page (plain browser only)
  useEffect(() => {
    if (!fromFile) return;
    void fetch("galaxy.json")
      .then((r) => r.json())
      .then((data: unknown) => useGalaxy.getState().accept(data))
      .catch(() => undefined);
  }, [fromFile]);

  // design preview only: while „thinking“, Ace „reads“ a few random notes every few seconds (in Ace-OS the
  // real brain.focus from the Brain search does this)
  useEffect(() => {
    if (!props.demo || props.state !== "thinking" || !galaxy) return;
    const timer = setInterval(() => {
      const ids = Array.from(
        { length: 3 },
        () => galaxy.ids[Math.floor(Math.random() * galaxy.ids.length)] ?? "",
      );
      useGalaxy.getState().focusOn({ ids: ids.filter(Boolean) });
    }, 3500);
    return () => clearInterval(timer);
  }, [props.demo, props.state, galaxy]);

  return (
    <div
      ref={host}
      aria-hidden="true"
      data-testid="brain-core"
      data-nodes={galaxy?.ids.length ?? 0}
      style={{
        position: "relative",
        width: "100%",
        height: "100%",
        overflow: "hidden",
        pointerEvents: "none",
      }}
    >
      <Canvas
        dpr={[1, 1.5]}
        frameloop={minimized ? "never" : "always"}
        gl={{
          alpha: true,
          antialias: false,
          stencil: false,
          powerPreference: "high-performance",
        }}
        camera={{ fov: FOV, near: 0.05, far: 200, position: [0, 2, 5] }}
        fallback={<StaticGlow />}
        style={{ position: "absolute", inset: 0 }}
      >
        <GalaxyScene
          input={input}
          reducedMotion={reducedMotion}
          host={host}
          galaxy={galaxy}
          births={births}
        />
      </Canvas>
    </div>
  );
}
