import { describe, expect, it } from "vitest";
import {
  clamp01,
  dampFactor,
  easeOutCubic,
  hexToLinearRgb,
  hexToRgb,
  lerp,
  smoothstep,
  srgbToLinear,
  tauForDuration,
} from "../../../src/renderer/src/core/math/easing";

describe("easing", () => {
  it("clamps, lerps and smoothsteps", () => {
    expect(clamp01(-1)).toBe(0);
    expect(clamp01(2)).toBe(1);
    expect(lerp(2, 4, 0.5)).toBe(3);
    expect(smoothstep(0, 1, -1)).toBe(0);
    expect(smoothstep(0, 1, 0.5)).toBeCloseTo(0.5);
    expect(smoothstep(0, 1, 2)).toBe(1);
    expect(easeOutCubic(0)).toBe(0);
    expect(easeOutCubic(1)).toBe(1);
    expect(easeOutCubic(0.5)).toBeGreaterThan(0.5);
  });

  it("damps frame-rate independently", () => {
    const tau = tauForDuration(550);
    // one 0.3 s step equals ten 0.03 s steps
    let a = 0;
    a += (1 - a) * dampFactor(0.3, tau);
    let b = 0;
    for (let i = 0; i < 10; i++) b += (1 - b) * dampFactor(0.03, tau);
    expect(a).toBeCloseTo(b, 6);
    // ~95 % after the nominal duration
    let c = 0;
    for (let t = 0; t < 0.55; t += 1 / 60)
      c += (1 - c) * dampFactor(1 / 60, tau);
    expect(c).toBeGreaterThan(0.93);
    expect(dampFactor(0, tau)).toBe(0);
    expect(dampFactor(1, 0)).toBe(1);
  });

  it("converts token colours", () => {
    expect(hexToRgb("#A855F7")).toEqual([168 / 255, 85 / 255, 247 / 255]);
    expect(() => hexToRgb("purple")).toThrow();
    expect(srgbToLinear(0)).toBe(0);
    expect(srgbToLinear(1)).toBeCloseTo(1);
    const [r, g, b] = hexToLinearRgb("#7C3AED");
    expect(r).toBeLessThan(124 / 255);
    expect(g).toBeLessThan(58 / 255);
    expect(b).toBeLessThan(237 / 255);
  });
});
