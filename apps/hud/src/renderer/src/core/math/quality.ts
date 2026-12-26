/**
 * Adaptive quality for the particle core. Levels go from richest (0) to leanest. The controller steps down
 * quickly when fps stays below the target and steps up slowly (with growing patience after each failed
 * attempt) so it does not oscillate.
 */

export interface QualityLevel {
  /** Particles drawn (a prefix of the preallocated cloud). */
  particles: number;
  /** Upper bound for proximity lines. */
  maxLines: number;
  /** Lines per particle. */
  maxNeighbours: number;
  /** Line distance in world units (sparser clouds get a slightly longer reach so the look stays similar). */
  lineDistance: number;
  /** Device pixel ratio cap. */
  maxDpr: number;
}

export const QUALITY_LEVELS: readonly QualityLevel[] = [
  {
    particles: 2600,
    maxLines: 7000,
    maxNeighbours: 5,
    lineDistance: 0.3,
    maxDpr: 1.5,
  },
  {
    particles: 2000,
    maxLines: 5000,
    maxNeighbours: 4,
    lineDistance: 0.33,
    maxDpr: 1.5,
  },
  {
    particles: 1400,
    maxLines: 3200,
    maxNeighbours: 4,
    lineDistance: 0.37,
    maxDpr: 1.25,
  },
  {
    particles: 900,
    maxLines: 1800,
    maxNeighbours: 3,
    lineDistance: 0.43,
    maxDpr: 1,
  },
  {
    particles: 500,
    maxLines: 900,
    maxNeighbours: 3,
    lineDistance: 0.52,
    maxDpr: 1,
  },
];

export const MAX_PARTICLES = Math.max(
  ...QUALITY_LEVELS.map((q) => q.particles),
);
export const MAX_LINES = Math.max(...QUALITY_LEVELS.map((q) => q.maxLines));
export const MAX_LINE_DISTANCE = Math.max(
  ...QUALITY_LEVELS.map((q) => q.lineDistance),
);
export const MIN_LINE_DISTANCE = Math.min(
  ...QUALITY_LEVELS.map((q) => q.lineDistance),
);

export interface QualityControllerOptions {
  levels?: number;
  initialLevel?: number;
  /** Below this fps a sample counts as "slow". */
  lowFps?: number;
  /** At/above this fps a sample counts as "stable". */
  stableFps?: number;
  /** Consecutive slow samples (≈ seconds) before stepping down. */
  downAfter?: number;
  /** Consecutive stable samples before trying one level up. */
  upAfter?: number;
  /** Samples to ignore after any change (the new level needs time to settle). */
  settle?: number;
  /** Upper bound for the growing up-patience. */
  maxUpAfter?: number;
}

export class QualityController {
  private readonly levels: number;
  private readonly lowFps: number;
  private readonly stableFps: number;
  private readonly downAfter: number;
  private readonly baseUpAfter: number;
  private readonly maxUpAfter: number;
  private readonly settle: number;
  private current: number;
  private slow = 0;
  private stable = 0;
  private cooldown = 0;
  private upAfter: number;
  /** Level we last stepped up to and then had to leave again. */
  private failedUp = -1;

  constructor(options: QualityControllerOptions = {}) {
    this.levels = options.levels ?? QUALITY_LEVELS.length;
    this.lowFps = options.lowFps ?? 55;
    this.stableFps = options.stableFps ?? 58;
    this.downAfter = options.downAfter ?? 2;
    this.baseUpAfter = options.upAfter ?? 8;
    this.maxUpAfter = options.maxUpAfter ?? 64;
    this.settle = options.settle ?? 2;
    this.upAfter = this.baseUpAfter;
    this.current = Math.min(
      Math.max(options.initialLevel ?? 1, 0),
      this.levels - 1,
    );
  }

  get level(): number {
    return this.current;
  }

  /** Feed one fps sample (about once per second). Returns the (possibly new) level. */
  sample(fps: number): number {
    if (!Number.isFinite(fps) || fps <= 0) return this.current;
    if (this.cooldown > 0) {
      this.cooldown--;
      return this.current;
    }
    if (fps < this.lowFps) {
      this.stable = 0;
      this.slow++;
      if (this.slow >= this.downAfter && this.current < this.levels - 1) {
        // Stepping down right after stepping up: that level is too expensive, wait longer next time.
        if (this.failedUp === this.current)
          this.upAfter = Math.min(this.upAfter * 2, this.maxUpAfter);
        this.current++;
        this.slow = 0;
        this.cooldown = this.settle;
      }
      return this.current;
    }
    this.slow = 0;
    if (fps >= this.stableFps) {
      this.stable++;
      if (this.stable >= this.upAfter && this.current > 0) {
        this.current--;
        this.failedUp = this.current;
        this.stable = 0;
        this.cooldown = this.settle;
      }
    } else {
      this.stable = 0;
    }
    return this.current;
  }
}

/** Counts frames and reports fps once per `windowSeconds`. Long gaps (hidden window) reset the window. */
export class FpsMeter {
  private frames = 0;
  private elapsed = 0;
  constructor(
    private readonly windowSeconds = 1,
    private readonly maxGapSeconds = 0.5,
  ) {}

  /** Returns fps when a window completes, otherwise null. */
  tick(dtSeconds: number): number | null {
    if (!(dtSeconds > 0)) return null;
    if (dtSeconds > this.maxGapSeconds) {
      this.frames = 0;
      this.elapsed = 0;
      return null;
    }
    this.frames++;
    this.elapsed += dtSeconds;
    if (this.elapsed < this.windowSeconds) return null;
    const fps = this.frames / this.elapsed;
    this.frames = 0;
    this.elapsed = 0;
    return fps;
  }
}
