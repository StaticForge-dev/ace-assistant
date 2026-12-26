import { describe, expect, it } from "vitest";
import {
  AUDIBLE_LEVEL,
  AUDIBLE_WAIT_MS,
  QUIET_BEFORE_MS,
  createAudibleProbe,
} from "./audible";

type Report = { type: string; id: string; delay_ms: number };

function probeAt(start: number) {
  const clock = { t: start };
  const sent: Report[] = [];
  const probe = createAudibleProbe(
    (m) => sent.push(m),
    () => clock.t,
  );
  return { clock, sent, probe };
}

describe("audible probe (latency „hörbar“)", () => {
  it("reports the delay of the first audible sample once, with the answer's id", () => {
    const { clock, sent, probe } = probeAt(1000);
    probe.sample(1); // nothing announced yet
    probe.started("a1");
    clock.t += 40;
    probe.sample(AUDIBLE_LEVEL / 2); // the voice's leading silence
    clock.t += 125.4;
    probe.sample(0.2);
    clock.t += 5;
    probe.sample(0.3);
    expect(sent).toHaveLength(1);
    expect(sent[0]?.id).toBe("a1");
    // unrounded: the server compares it with its own span (Codex r2)
    expect(sent[0]?.delay_ms).toBeCloseTo(165.4, 6);
    expect(probe.waiting).toBe(false);
  });

  it("a new answer replaces the one still waiting", () => {
    const { clock, sent, probe } = probeAt(0);
    probe.started("old");
    clock.t += 100;
    probe.started("new");
    clock.t += 30;
    probe.sample(0.5);
    expect(sent.map((r) => r.id)).toEqual(["new"]);
  });

  it("a sound after the deadline belongs to nothing (Codex r1)", () => {
    const { clock, sent, probe } = probeAt(0);
    probe.started("a");
    clock.t += AUDIBLE_WAIT_MS + 1;
    probe.sample(0.5); // first sample after the deadline is loud
    expect(sent).toEqual([]);
    expect(probe.waiting).toBe(false);
  });

  it("the answer before still sounding: a pause, then its next syllable is never the new answer (Codex r3)", () => {
    const { clock, sent, probe } = probeAt(10_000);
    probe.heard(0.3); // the previous answer plays …
    clock.t += 200; // … a short pause in it
    probe.started("next");
    clock.t += 10;
    probe.sample(0); // still the pause
    clock.t += 60;
    probe.sample(0.4); // the previous answer's next syllable
    expect(sent).toEqual([]);
  });

  it("after a real quiet gap the new answer is measured", () => {
    const { clock, sent, probe } = probeAt(10_000);
    probe.heard(0.3);
    clock.t += QUIET_BEFORE_MS + 1;
    probe.heard(0);
    probe.started("next");
    clock.t += 80;
    probe.sample(0.4);
    expect(sent.map((r) => r.id)).toEqual(["next"]);
  });
});
