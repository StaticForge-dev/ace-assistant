import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { parse } from "../../../src/renderer/src/windows/guard";
import { CanvasView } from "../../../src/renderer/src/windows/renderers/CanvasView";
import {
  canvasData,
  type CanvasData,
} from "../../../src/renderer/src/windows/schemas";
import { VALID_DATA } from "./fixtures";

const SAMPLE = VALID_DATA.canvas as unknown as CanvasData;
const check = (data: unknown) => parse(canvasData, data, ["data"]).ok;
const one = (shape: Record<string, unknown>) => ({
  width: 100,
  height: 100,
  shapes: [shape],
});

describe("canvas schema", () => {
  it("accepts the sample drawing", () => {
    expect(check(SAMPLE)).toBe(true);
  });

  it("knows only plain shapes — nothing that can load or run", () => {
    for (const kind of ["image", "foreignObject", "a", "use", "script"])
      expect(check(one({ kind, x: 1, y: 1, href: "https://x" }))).toBe(false);
    expect(
      check(one({ kind: "rect", x: 1, y: 1, w: 2, h: 2, href: "x" })),
    ).toBe(false); // unknown key
  });

  it("accepts only tone names, #RRGGBB or none as colours", () => {
    for (const bad of ["red", "url(#a)", "#fff", "var(--x)", "javascript:1"])
      expect(check(one({ kind: "circle", x: 1, y: 1, r: 1, fill: bad }))).toBe(
        false,
      );
    expect(check(one({ kind: "circle", x: 1, y: 1, r: 1, fill: "ok" }))).toBe(
      true,
    );
  });

  it("accepts only path commands and numbers in a path", () => {
    expect(check(one({ kind: "path", d: "M 0 0 L 10 10 Z" }))).toBe(true);
    expect(check(one({ kind: "path", d: "M 0 0 url(x)" }))).toBe(false);
  });

  it("insists on each shape's own fields", () => {
    expect(check(one({ kind: "rect", x: 1, y: 1, w: 2 }))).toBe(false); // no h
    expect(check(one({ kind: "polyline", points: [1, 2, 3, 4, 5] }))).toBe(
      false,
    ); // odd
    expect(check(one({ kind: "text", x: 1, y: 1 }))).toBe(false); // no text
    expect(check(one({ kind: "circle", x: Infinity, y: 1, r: 1 }))).toBe(false);
  });
});

describe("the canvas window", () => {
  it("draws the shapes as SVG and nothing else", () => {
    const html = renderToStaticMarkup(
      createElement(CanvasView, { data: SAMPLE }),
    );
    expect(html).toContain('<svg class="ace-canvas" viewBox="0 0 400 200"');
    for (const tag of [
      "<rect",
      "<circle",
      "<line",
      "<polyline",
      "<path",
      "<text",
    ])
      expect(html).toContain(tag);
    expect(html).toContain("Einstieg");
    expect(html).toContain("<title>Kasten</title>");
    for (const bad of ["href", "<image", "<script", "<foreignObject"])
      expect(html).not.toContain(bad);
  });

  it("says so when there is nothing to draw", () => {
    const html = renderToStaticMarkup(
      createElement(CanvasView, {
        data: { width: 10, height: 10, shapes: [] } as CanvasData,
      }),
    );
    expect(html).toContain("Leere Zeichenfläche");
  });
});

describe("canvas paths and budgets (Codex review)", () => {
  it("checks the path grammar and number range", () => {
    for (const bad of [
      "M",
      "e",
      "M0 0L1e100 0",
      "M0 0L1e999 0",
      "L 1 1",
      "M 0 0 L 1",
      "M 0 0 Z 5",
    ])
      expect(check(one({ kind: "path", d: bad })), bad).toBe(false);
    expect(
      check(one({ kind: "path", d: "M0,0 C 1 1 2 2 3 3 S 4 4 5 5 z" })),
    ).toBe(true);
  });

  it("lets no stray fields ride on another shape", () => {
    expect(check(one({ kind: "circle", x: 1, y: 1, r: 1, d: "M 0 0" }))).toBe(
      false,
    );
    expect(
      check(
        one({ kind: "rect", x: 1, y: 1, w: 1, h: 1, points: [1, 2, 3, 4] }),
      ),
    ).toBe(false);
  });

  it("limits the whole drawing, not just each shape", () => {
    const many = Array.from({ length: 6 }, () => ({
      kind: "polyline",
      points: Array(4000).fill(1),
    }));
    expect(check({ width: 10, height: 10, shapes: many })).toBe(false);
  });
});

it("rejects a number with a trailing dot (SVG 2)", () => {
  expect(check(one({ kind: "path", d: "M0 0 L1. 2" }))).toBe(false);
});
