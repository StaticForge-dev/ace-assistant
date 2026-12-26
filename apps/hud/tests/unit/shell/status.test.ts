import { describe, expect, it } from "vitest";
import { parseStatus } from "../../../src/renderer/src/state/hud";

const good = {
  jobs: { running: 2, queued: 1, unclear: 0 },
  subs: {
    claude: { state: "limit", seen: "20:00", until: "22:00" },
    codex: { state: "ok", seen: "19:00", until: null },
  },
};

describe("status bar message from the desktop (jobs + subscriptions)", () => {
  it("takes a well-formed status", () => {
    expect(parseStatus(good)).toEqual(good);
  });

  it("drops anything odd instead of showing a guess", () => {
    expect(parseStatus(null)).toBeNull();
    expect(
      parseStatus({ ...good, jobs: { running: -1, queued: 0, unclear: 0 } }),
    ).toBeNull();
    expect(
      parseStatus({ ...good, jobs: { running: 1.5, queued: 0, unclear: 0 } }),
    ).toBeNull();
    expect(
      parseStatus({
        ...good,
        subs: {
          ...good.subs,
          claude: { state: "great", seen: null, until: null },
        },
      }),
    ).toBeNull();
    expect(
      parseStatus({
        ...good,
        subs: {
          ...good.subs,
          codex: { state: "ok", seen: "<b>", until: null },
        },
      }),
    ).toBeNull();
    expect(
      parseStatus({ jobs: good.jobs, subs: { claude: good.subs.claude } }),
    ).toBeNull();
  });

  it("only real clock times, and a limit always says since when (Codex)", () => {
    for (const bad of ["24:00", "99:99", "12:60"])
      expect(
        parseStatus({
          ...good,
          subs: {
            ...good.subs,
            codex: { state: "ok", seen: bad, until: null },
          },
        }),
      ).toBeNull();
    expect(
      parseStatus({
        ...good,
        subs: {
          ...good.subs,
          claude: { state: "limit", seen: null, until: null },
        },
      }),
    ).toBeNull();
  });
});

describe("Spar-Modus in the status bar (PLAN §15)", () => {
  const base = {
    jobs: { running: 0, queued: 0, unclear: 0 },
    subs: {
      claude: { state: "ok", seen: "10:00", until: null },
      codex: { state: "unknown", seen: null, until: null },
    },
  };
  it("takes the budget state when it is well-formed", () => {
    expect(
      parseStatus({
        ...base,
        budget: { spar: true, reason: "55,00 € von 50 €" },
      })?.budget,
    ).toEqual({
      spar: true,
      reason: "55,00 € von 50 €",
    });
    expect(parseStatus(base)?.budget).toBeUndefined();
  });
  it("keeps the bar and shows red when the budget part is odd", () => {
    const odd = parseStatus({ ...base, budget: { spar: "ja", reason: "x" } });
    expect(odd?.jobs.running).toBe(0);
    expect(odd?.budget).toEqual({
      spar: true,
      reason: "Budget-Status unlesbar",
    });
  });
});

describe("Not-Aus in the status bar (live test 2026-10-14)", () => {
  const base = {
    jobs: { running: 0, queued: 0, unclear: 0 },
    subs: {
      claude: { state: "ok", seen: "10:00", until: null },
      codex: { state: "unknown", seen: null, until: null },
    },
  };
  it("shows the Not-Aus unless the desktop clearly says it is off", () => {
    expect(parseStatus({ ...base, stopped: true })?.stopped).toBe(true);
    expect(parseStatus({ ...base, stopped: false })?.stopped).toBe(false);
    expect(parseStatus({ ...base, stopped: "ja" })?.stopped).toBe(true);
    expect(parseStatus(base)?.stopped).toBeUndefined();
  });
});
