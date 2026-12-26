import { describe, expect, it } from "vitest";
import { validateWindow } from "../../../src/renderer/src/windows/validate";
import { LIMITS } from "../../../src/renderer/src/windows/schemas";
import { baseWindow, VALID_DATA, VALID_EXTRA } from "./fixtures";

describe("validateWindow: valid input per type", () => {
  for (const [type, data] of Object.entries(VALID_DATA)) {
    it(`accepts a valid ${type} window`, () => {
      const r = validateWindow(
        baseWindow(type, data, VALID_EXTRA[type] ?? {}),
        "system",
      );
      expect(r.ok, r.ok ? "" : r.text).toBe(true);
      if (r.ok) expect(r.window.type).toBe(type);
    });
  }

  it("keeps actions and source", () => {
    const r = validateWindow(
      baseWindow("list", VALID_DATA.list!, {
        actions: [{ id: "approve", label_de: "Freigeben", tool: "mail.send" }],
        source: { url: "https://example.org/a" },
      }),
      "system",
    );
    expect(r.ok).toBe(true);
    if (r.ok) {
      expect(r.window.actions).toHaveLength(1);
      expect(r.window.source?.url).toBe("https://example.org/a");
    }
  });
});

describe("validateWindow: invalid input", () => {
  it("rejects a non-object with a German text and an error window", () => {
    const r = validateWindow("kaputt", "content");
    expect(r.ok).toBe(false);
    if (r.ok) return;
    expect(r.text).toContain("konnte nicht geöffnet werden");
    expect(r.errorWindow.type).toBe("list");
    expect(r.errorWindow.workspace).toBe("content");
    expect(r.errorWindow.monitor).toBe("os");
    // The error window must itself be a valid window.
    expect(validateWindow(r.errorWindow, "system").ok).toBe(true);
  });

  it("names the failing envelope field", () => {
    const r = validateWindow(
      { ...baseWindow("list", VALID_DATA.list!), type: "hologram" },
      "system",
    );
    expect(r.ok).toBe(false);
    if (r.ok) return;
    expect(r.text).toContain("type");
    expect(r.text).toContain("ungültiger Wert");
    expect(r.errorWindow.title).toContain("Test list");
    expect(r.errorWindow.workspace).toBe("trading");
  });

  it("names the failing data path and message", () => {
    const r = validateWindow(
      baseWindow("table", {
        columns: [{ key: "a", label: "A" }],
        rows: [[1, 2]],
      }),
      "system",
    );
    expect(r.ok).toBe(false);
    if (r.ok) return;
    expect(r.text).toContain("data.rows[0]");
    expect(r.text).toContain("2 Zellen, erwartet 1");
    const data = r.errorWindow.data as {
      items: { title: string; detail?: string }[];
    };
    expect(data.items[0]!.title).toBe("data.rows[0]");
  });

  it("rejects unknown keys (strict)", () => {
    const r = validateWindow(
      baseWindow("markdown", { text: "x", html: "<b>" }),
      "system",
    );
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.text).toContain("unbekannte Felder: html");
  });

  it("requires a reason when a figure has no value (no fake numbers)", () => {
    const r = validateWindow(
      baseWindow("stats", { figures: [{ label: "CPU", value: null }] }),
      "system",
    );
    expect(r.ok).toBe(false);
    if (!r.ok) expect(r.text).toContain("data.figures[0].reason");
  });

  it("rejects mismatching chart lengths, non-finite and string numbers", () => {
    const bad = [
      {
        kind: "line",
        categories: ["a", "b"],
        series: [{ name: "s", values: [1] }],
      },
      {
        kind: "line",
        categories: ["a"],
        series: [{ name: "s", values: [Number.NaN] }],
      },
      { kind: "pie", categories: ["a"], series: [{ name: "s", values: [1] }] },
    ];
    for (const data of bad)
      expect(validateWindow(baseWindow("chart", data), "system").ok).toBe(
        false,
      );
    const numericText = {
      columns: [{ key: "p", label: "P", numeric: true }],
      rows: [["zehn"]],
    };
    expect(validateWindow(baseWindow("table", numericText), "system").ok).toBe(
      false,
    );
  });

  it("rejects duplicate column keys and bad log timestamps", () => {
    const dup = {
      columns: [
        { key: "a", label: "A" },
        { key: "a", label: "B" },
      ],
      rows: [],
    };
    expect(validateWindow(baseWindow("table", dup), "system").ok).toBe(false);
    const log = { lines: [{ ts: "gestern", level: "info", text: "x" }] };
    expect(validateWindow(baseWindow("log", log), "system").ok).toBe(false);
  });

  it("uses a counter id for error windows when the input id is unusable, and reuses a usable id", () => {
    const a = validateWindow({ id: "bad id!" }, "system");
    const b = validateWindow({ id: "w.x", type: "nope" }, "system");
    expect(a.ok || b.ok).toBe(false);
    if (!a.ok) expect(a.errorWindow.id).toMatch(/^fehler:\d+$/);
    if (!b.ok) expect(b.errorWindow.id).toBe("fehler:w.x");
  });
});

describe("validateWindow: oversize data", () => {
  const cases: [string, Record<string, unknown>][] = [
    [
      "stats",
      {
        figures: Array.from({ length: LIMITS.statsFigures + 1 }, (_, i) => ({
          label: `f${i}`,
          value: i,
        })),
      },
    ],
    [
      "list",
      {
        items: Array.from({ length: LIMITS.listItems + 1 }, (_, i) => ({
          title: `t${i}`,
        })),
      },
    ],
    [
      "table",
      {
        columns: [{ key: "a", label: "A" }],
        rows: Array.from({ length: LIMITS.tableRows + 1 }, () => ["x"]),
      },
    ],
    [
      "table",
      {
        columns: [{ key: "a", label: "A" }],
        rows: [["x".repeat(LIMITS.tableCellChars + 1)]],
      },
    ],
    [
      "chart",
      {
        kind: "bar",
        categories: Array.from({ length: LIMITS.chartPoints + 1 }, (_, i) => i),
        series: [
          {
            name: "s",
            values: Array.from({ length: LIMITS.chartPoints + 1 }, () => 1),
          },
        ],
      },
    ],
    [
      "log",
      {
        lines: Array.from({ length: LIMITS.logLines + 1 }, () => ({
          ts: "2026-01-01T00:00:00Z",
          level: "info",
          text: "x",
        })),
      },
    ],
    ["markdown", { text: "a".repeat(LIMITS.markdownChars + 1) }],
    ["browser", { note: "a".repeat(201) }],
  ];

  for (const [type, data] of cases) {
    it(`rejects oversize ${type} data`, () => {
      const r = validateWindow(
        baseWindow(type, data, VALID_EXTRA[type] ?? {}),
        "system",
      );
      expect(r.ok).toBe(false);
      if (!r.ok) expect(r.text).toMatch(/zu (viele|lang|groß)/);
    });
  }

  it("rejects an oversize title via the protocol schema", () => {
    const r = validateWindow(
      { ...baseWindow("markdown", { text: "" }), title: "x".repeat(201) },
      "system",
    );
    expect(r.ok).toBe(false);
  });

  it("caps the number of listed issues", () => {
    const items = Array.from({ length: 100 }, () => ({ title: "" }));
    const r = validateWindow(baseWindow("list", { items }), "system");
    expect(r.ok).toBe(false);
    if (r.ok) return;
    const data = r.errorWindow.data as { items: unknown[] };
    expect(data.items.length).toBeLessThanOrEqual(9);
    expect(r.text).toContain("weitere");
  });
});
