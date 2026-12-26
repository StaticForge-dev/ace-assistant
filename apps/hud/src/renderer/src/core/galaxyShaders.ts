/** GLSL for the Brain galaxy (BrainGalaxy.tsx). All parts blend additively; bloom does the glow. */

/** A note: soft halo + bright core; hubs bigger; a new note grows in with a flash; twinkle like Noah's „2“. */
export const nodeVertex = /* glsl */ `
attribute vec3 aColor;
attribute float aSize;
attribute float aSeed;
attribute float aBirth;
attribute float aFocus;
uniform float uSize;
uniform float uViewport;
uniform float uTime;
uniform float uTwinkle;
uniform float uBright;
uniform float uPulse;
varying vec3 vColor;
varying float vAlpha;
varying float vFlash;
void main() {
  vec4 mv = modelViewMatrix * vec4(position, 1.0);
  float age = uTime - aBirth;
  float born = aBirth < -1.0 ? 1.0 : smoothstep(0.0, 2.4, age);
  vFlash = aBirth < -1.0 ? 0.0 : exp(-age * 0.8) * 2.2;
  // Ace reads this note right now: it flares and fades over a few seconds
  vFlash += aFocus < -1.0 ? 0.0 : exp(-max(uTime - aFocus, 0.0) * 0.55) * 1.0;
  float tw = 0.78 + 0.22 * sin(uTime * (0.8 + aSeed * 2.4) * uTwinkle + aSeed * 61.0);
  vAlpha = uBright * tw;
  vColor = aColor;
  float size = uSize * aSize * (1.0 + uPulse * 0.22 + vFlash * 1.6) * born;
  gl_PointSize = clamp(size * uViewport / max(-mv.z, 0.05), 0.0, 96.0);
  gl_Position = projectionMatrix * mv;
}`;

export const nodeFragment = /* glsl */ `
varying vec3 vColor;
varying float vAlpha;
varying float vFlash;
void main() {
  vec2 p = gl_PointCoord * 2.0 - 1.0;
  float d = dot(p, p);
  if (d > 1.0) discard;
  float disc = 1.0 - smoothstep(0.16, 0.32, d);
  float halo = exp(-d * 4.0) * 0.5;
  float core = exp(-d * 30.0);
  vec3 c = vColor * (disc * 1.35 + halo) + vec3(1.0) * core * (0.35 + vFlash * 0.7);
  gl_FragColor = vec4(c * vAlpha, 1.0);
}`;

/** The threads between notes: vertex colours of both ends, faint (Noah's „link opacity 0.12“). */
export const threadVertex = /* glsl */ `
attribute vec3 aColor;
varying vec3 vColor;
void main() {
  vColor = aColor;
  gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
}`;

export const threadFragment = /* glsl */ `
uniform float uOpacity;
varying vec3 vColor;
void main() {
  gl_FragColor = vec4(vColor * uOpacity, 1.0);
}`;

/** Shooting stars (Noah 18.11.): they fly BEHIND the Brain — where the galaxy sits on screen (`uEllipse`:
 * centre, half-axes in -1..1) they almost vanish instead of crossing in front of it. */
export const meteorFragment = /* glsl */ `
uniform float uOpacity;
uniform vec2 uRes;
uniform vec4 uEllipse;
varying vec3 vColor;
void main() {
  vec2 ndc = gl_FragCoord.xy / uRes * 2.0 - 1.0;
  vec2 q = (ndc - uEllipse.xy) / max(uEllipse.zw, vec2(1e-3));
  float behind = mix(0.08, 1.0, smoothstep(0.65, 1.0, length(q)));
  gl_FragColor = vec4(vColor * uOpacity * behind, 1.0);
}`;

/** Decorative field stars — not notes: tiny, sharp, twinkling stronger. */
export const starVertex = /* glsl */ `
attribute vec3 aColor;
attribute float aSeed;
attribute float aSize;
uniform float uViewport;
uniform float uTime;
uniform float uTwinkle;
uniform float uBright;
uniform float uPersp;
varying vec3 vColor;
varying float vAlpha;
void main() {
  vec4 mv = modelViewMatrix * vec4(position, 1.0);
  float s = 0.5 + 0.5 * sin(uTime * (0.6 + aSeed * 3.0) * uTwinkle + aSeed * 97.0);
  vAlpha = uBright * (0.35 + 0.65 * s * s);
  vColor = aColor;
  // far stars: a fixed tiny size · near stars (uPersp): bigger when close, faded right in front of the lens
  float depth = max(-mv.z, 0.05);
  vAlpha *= uPersp > 0.5 ? smoothstep(0.2, 0.8, depth) : 1.0;
  float px = uPersp > 0.5 ? aSize * 0.01 * uViewport / depth : aSize * uViewport / 1080.0 * 1.6;
  gl_PointSize = clamp(px, 0.5, 9.0);
  gl_Position = projectionMatrix * mv;
}`;

export const starFragment = /* glsl */ `
varying vec3 vColor;
varying float vAlpha;
void main() {
  vec2 p = gl_PointCoord * 2.0 - 1.0;
  float d = dot(p, p);
  if (d > 1.0) discard;
  gl_FragColor = vec4(vColor * exp(-d * 5.0) * vAlpha, 1.0);
}`;

/** A signal (Noah: „kleine Pulse von einem Punkt zum anderen“): a bright head with a fading tail. */
export const signalVertex = /* glsl */ `
attribute vec3 aColor;
attribute float aAlpha;
attribute float aSize;
uniform float uViewport;
uniform float uSize;
varying vec3 vColor;
varying float vAlpha;
void main() {
  vec4 mv = modelViewMatrix * vec4(position, 1.0);
  vColor = aColor;
  vAlpha = aAlpha;
  gl_PointSize = clamp(uSize * aSize * uViewport / max(-mv.z, 0.05), 0.0, 48.0);
  gl_Position = projectionMatrix * mv;
}`;

export const signalFragment = /* glsl */ `
varying vec3 vColor;
varying float vAlpha;
void main() {
  vec2 p = gl_PointCoord * 2.0 - 1.0;
  float d = dot(p, p);
  if (d > 1.0) discard;
  float core = exp(-d * 10.0);
  gl_FragColor = vec4((vColor * exp(-d * 3.0) + vec3(core)) * vAlpha, 1.0);
}`;

/** Nebula: a camera-facing quad with drifting fbm clouds, kept very light (Noah: „ganz leicht gehalten“). */
export const nebulaVertex = /* glsl */ `
uniform float uScale;
varying vec2 vUv;
void main() {
  vUv = uv;
  vec4 mv = modelViewMatrix * vec4(0.0, 0.0, 0.0, 1.0);
  mv.xy += position.xy * uScale;
  gl_Position = projectionMatrix * mv;
}`;

export const nebulaFragment = /* glsl */ `
uniform vec3 uColor;
uniform float uAlpha;
uniform float uTime;
uniform float uSeed;
varying vec2 vUv;
float hash(vec2 p) { return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453); }
float noise(vec2 p) {
  vec2 i = floor(p);
  vec2 f = fract(p);
  vec2 u = f * f * (3.0 - 2.0 * f);
  return mix(mix(hash(i), hash(i + vec2(1.0, 0.0)), u.x), mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), u.x), u.y);
}
float fbm(vec2 p) {
  float v = 0.0;
  float a = 0.5;
  for (int i = 0; i < 5; i++) { v += a * noise(p); p *= 2.03; a *= 0.5; }
  return v;
}
void main() {
  vec2 p = vUv * 2.0 - 1.0;
  float d = length(p);
  float fall = 1.0 - smoothstep(0.0, 1.0, d);
  vec2 q = p * 1.8 + uSeed * 7.0;
  float n = fbm(q + vec2(uTime * 0.012, -uTime * 0.008) + fbm(q * 0.7));
  float a = fall * fall * (0.25 + 1.1 * n * n) * uAlpha;
  gl_FragColor = vec4(uColor * a, 1.0);
}`;
