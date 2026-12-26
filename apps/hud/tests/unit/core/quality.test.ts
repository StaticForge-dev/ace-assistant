import { describe, expect, it } from "vitest";
import {
  FpsMeter,
  MAX_LINES,
  MAX_PARTICLES,
  QualityController,
  QUALITY_LEVELS,
} from "../../../src/renderer/src/core/math/quality";

describe("quality levels", () => {
  it("get strictly leaner from level to level", () => {
    for (let i = 1; i < QUALITY_LEVELS.length; i++) {
      const prev = QUALITY_LEVELS[i - 1]!;
      const cur = QUALITY_LEVELS[i]!;
      expect(cur.particles).toBeLessThan(prev.particles);
      expect(cur.maxLines).toBeLessThan(prev.maxLines);
      expect(cur.maxNeighbours).toBeLessThanOrEqual(prev.maxNeighbours);
      expect(cur.lineDistance).toBeGreaterThanOrEqual(prev.lineDistance);
      expect(cur.maxDpr).toBeLessThanOrEqual(prev.maxDpr);
    }
    expect(MAX_PARTICLES).toBe(QUALITY_LEVELS[0]!.particles);
    expect(MAX_LINES).toBe(QUALITY_LEVELS[0]!.maxLines);
  });
});

describe("QualityController", () => {
  it("steps down after sustained low fps, not after a single dip", () => {
    const q = new QualityController({
      initialLevel: 1,
      downAfter: 2,
      settle: 2,
    });
    expect(q.sample(40)).toBe(1);
    expect(q.sample(60)).toBe(1); // dip recovered
    expect(q.sample(40)).toBe(1);
    expect(q.sample(40)).toBe(2);
    // settling: the next samples are ignored
    expect(q.sample(20)).toBe(2);
    expect(q.sample(20)).toBe(2);
    expect(q.sample(20)).toBe(2);
    expect(q.sample(20)).toBe(3);
  });

  it("never leaves the valid range", () => {
    const q = new QualityController({ initialLevel: 99, settle: 0 });
    expect(q.level).toBe(QUALITY_LEVELS.length - 1);
    for (let i = 0; i < 20; i++) q.sample(10);
    expect(q.level).toBe(QUALITY_LEVELS.length - 1);
    const top = new QualityController({
      initialLevel: -3,
      settle: 0,
      upAfter: 1,
    });
    for (let i = 0; i < 20; i++) top.sample(60);
    expect(top.level).toBe(0);
  });

  it("steps up only after long stability and backs off after a failed attempt", () => {
    const q = new QualityController({
      initialLevel: 2,
      upAfter: 4,
      downAfter: 2,
      settle: 0,
    });
    for (let i = 0; i < 3; i++) expect(q.sample(60)).toBe(2);
    expect(q.sample(60)).toBe(1); // 4 stable samples
    // level 1 is too expensive
    q.sample(45);
    expect(q.sample(45)).toBe(2);
    // now it needs 8 stable samples
    for (let i = 0; i < 7; i++) expect(q.sample(60)).toBe(2);
    expect(q.sample(60)).toBe(1);
  });

  it("ignores in-between fps and invalid samples", () => {
    const q = new QualityController({ initialLevel: 2, upAfter: 2, settle: 0 });
    q.sample(60);
    q.sample(56.5); // neither slow nor stable: resets the stable streak
    q.sample(60);
    expect(q.level).toBe(2);
    q.sample(Number.NaN);
    q.sample(0);
    expect(q.level).toBe(2);
    q.sample(60);
    expect(q.level).toBe(1);
  });
});

describe("FpsMeter", () => {
  it("reports about once per second", () => {
    const m = new FpsMeter(1);
    const reports: number[] = [];
    for (let i = 0; i < 125; i++) {
      const fps = m.tick(1 / 60);
      if (fps !== null) reports.push(fps);
    }
    expect(reports).toHaveLength(2);
    expect(reports[0]).toBeCloseTo(60, 0);
  });

  it("resets after a long gap instead of reporting a fake low value", () => {
    const m = new FpsMeter(1, 0.5);
    for (let i = 0; i < 30; i++) m.tick(1 / 60);
    expect(m.tick(3)).toBeNull();
    const reports: number[] = [];
    for (let i = 0; i < 61; i++) {
      const fps = m.tick(1 / 60);
      if (fps !== null) reports.push(fps);
    }
    expect(reports).toHaveLength(1);
    expect(reports[0]).toBeCloseTo(60, 0);
    expect(m.tick(0)).toBeNull();
    expect(m.tick(-1)).toBeNull();
  });
});
