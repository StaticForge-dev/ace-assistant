import { describe, expect, it } from "vitest";
import {
  appendBounded,
  shouldAutoScroll,
  STICKY_THRESHOLD_PX,
} from "../../../src/renderer/src/windows/logBuffer";
import {
  nextSort,
  sortRowIndices,
} from "../../../src/renderer/src/windows/tableSort";
import {
  clampRect,
  LAYOUT_STORAGE_KEY,
  loadLayouts,
  MAX_REMEMBERED_PER_WORKSPACE,
  rememberRect,
  type StorageLike,
} from "../../../src/renderer/src/windows/layout";
import {
  buildChartOption,
  SERIES_COLORS,
} from "../../../src/renderer/src/windows/chartOption";
import { color } from "../../../src/renderer/src/theme/tokens";

describe("log buffer", () => {
  it("appends and keeps only the newest entries", () => {
    expect(appendBounded([1, 2, 3], [4, 5], 4)).toEqual([2, 3, 4, 5]);
    expect(appendBounded([1], [2], 5)).toEqual([1, 2]);
    expect(appendBounded([1, 2], [3, 4, 5, 6, 7], 3)).toEqual([5, 6, 7]);
    expect(appendBounded([1, 2], [3], 0)).toEqual([]);
  });

  it("does not mutate the input", () => {
    const current = [1, 2, 3];
    appendBounded(current, [4], 3);
    expect(current).toEqual([1, 2, 3]);
  });

  it("stays bounded under many appends", () => {
    let buf: number[] = [];
    for (let i = 0; i < 10_000; i++) buf = appendBounded(buf, [i], 1000);
    expect(buf).toHaveLength(1000);
    expect(buf[0]).toBe(9000);
  });

  it("auto-scrolls only when not hovered and at the bottom", () => {
    expect(shouldAutoScroll({ hovered: false, distanceFromBottom: 0 })).toBe(
      true,
    );
    expect(shouldAutoScroll({ hovered: true, distanceFromBottom: 0 })).toBe(
      false,
    );
    expect(
      shouldAutoScroll({
        hovered: false,
        distanceFromBottom: STICKY_THRESHOLD_PX + 1,
      }),
    ).toBe(false);
  });
});

describe("table sort", () => {
  const rows = [
    ["b", 2],
    ["a", null],
    ["c", 10],
    ["A2", 1],
  ];
  it("sorts numbers numerically with empty cells last", () => {
    expect(sortRowIndices(rows, { column: 1, dir: "asc" })).toEqual([
      3, 0, 2, 1,
    ]);
    expect(sortRowIndices(rows, { column: 1, dir: "desc" })).toEqual([
      2, 0, 3, 1,
    ]);
  });
  it("sorts text with German collation and cycles asc → desc → none", () => {
    expect(sortRowIndices(rows, { column: 0, dir: "asc" })).toEqual([
      1, 3, 0, 2,
    ]);
    expect(sortRowIndices(rows, null)).toEqual([0, 1, 2, 3]);
    expect(nextSort(null, 1)).toEqual({ column: 1, dir: "asc" });
    expect(nextSort({ column: 1, dir: "asc" }, 1)).toEqual({
      column: 1,
      dir: "desc",
    });
    expect(nextSort({ column: 1, dir: "desc" }, 1)).toBeNull();
    expect(nextSort({ column: 1, dir: "desc" }, 0)).toEqual({
      column: 0,
      dir: "asc",
    });
  });
});

function memoryStorage(): StorageLike & { data: Map<string, string> } {
  const data = new Map<string, string>();
  return {
    data,
    getItem: (k) => data.get(k) ?? null,
    setItem: (k, v) => void data.set(k, v),
  };
}

describe("layout", () => {
  it("clamps into bounds and enforces min size", () => {
    expect(
      clampRect(
        { x: -10, y: 900, w: 100, h: 100 },
        { w: 1000, h: 800 },
        { w: 300, h: 200 },
      ),
    ).toEqual({
      x: 0,
      y: 600,
      w: 300,
      h: 200,
    });
    expect(
      clampRect(
        { x: 50, y: 50, w: 5000, h: 5000 },
        { w: 800, h: 600 },
        { w: 300, h: 200 },
      ),
    ).toEqual({
      x: 0,
      y: 0,
      w: 800,
      h: 600,
    });
  });

  it("remembers rects per workspace and survives broken or missing storage", () => {
    const storage = memoryStorage();
    const next = rememberRect(storage, {}, "trading", "a", {
      x: 1,
      y: 2,
      w: 300,
      h: 200,
    });
    expect(loadLayouts(storage)).toEqual(next);
    expect(loadLayouts(storage).content).toBeUndefined();

    storage.data.set(LAYOUT_STORAGE_KEY, "{kaputt");
    expect(loadLayouts(storage)).toEqual({});
    storage.data.set(
      LAYOUT_STORAGE_KEY,
      JSON.stringify({ trading: { a: { x: "1" } } }),
    );
    expect(loadLayouts(storage)).toEqual({ trading: {} });

    const throwing: StorageLike = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
    };
    expect(loadLayouts(throwing)).toEqual({});
    expect(
      rememberRect(throwing, {}, "system", "x", { x: 0, y: 0, w: 1, h: 1 })
        .system?.x,
    ).toBeDefined();
    expect(loadLayouts(null)).toEqual({});
  });

  it("caps remembered rects per workspace", () => {
    let layouts = {};
    for (let i = 0; i < MAX_REMEMBERED_PER_WORKSPACE + 20; i++) {
      layouts = rememberRect(null, layouts, "trading", `w${i}`, {
        x: 0,
        y: 0,
        w: 1,
        h: 1,
      });
    }
    const trading = (layouts as { trading: Record<string, unknown> }).trading;
    expect(Object.keys(trading)).toHaveLength(MAX_REMEMBERED_PER_WORKSPACE);
    expect(trading[`w${MAX_REMEMBERED_PER_WORKSPACE + 19}`]).toBeDefined();
  });
});

describe("chart option", () => {
  it("uses purple series, Signal for highlight and Rim gridlines", () => {
    const opt = buildChartOption(
      {
        kind: "area",
        categories: ["a", "b"],
        series: [
          { name: "x", values: [1, 2] },
          { name: "y", values: [2, 1], highlight: true },
        ],
      },
      true,
    ) as {
      animation: boolean;
      series: {
        itemStyle: { color: string };
        type: string;
        areaStyle?: unknown;
      }[];
      yAxis: { splitLine: { lineStyle: { color: string } } };
    };
    expect(opt.animation).toBe(false);
    expect(opt.series[0]!.itemStyle.color).toBe(SERIES_COLORS[0]);
    expect(opt.series[1]!.itemStyle.color).toBe(color.signal);
    expect(opt.series[0]!.type).toBe("line");
    expect(opt.series[0]!.areaStyle).toBeDefined();
    expect(opt.yAxis.splitLine.lineStyle.color).toBe(color.rim);
  });
});
