import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ListView } from "../../../src/renderer/src/windows/renderers/ListView";
import { validateWindow } from "../../../src/renderer/src/windows/validate";
import { baseWindow } from "./fixtures";

const data = {
  items: [
    {
      title: "Tägliche Trading-Analyse",
      detail: "8 Schritte",
      action: "project_show:abc",
    },
    { title: "Ohne Klick" },
  ],
};

describe("list entries with an action (Noah 23.11.)", () => {
  it("validates an entry action like a window action id", () => {
    expect(validateWindow(baseWindow("list", data), "system").ok).toBe(true);
    const bad = {
      items: [{ title: "x", action: "<script>" }],
    };
    expect(validateWindow(baseWindow("list", bad), "system").ok).toBe(false);
  });

  it("renders only entries with an action as a button, and only with a handler", () => {
    const clickable = renderToStaticMarkup(
      createElement(ListView, { data, onOpen: () => undefined }),
    );
    expect(clickable.match(/<button/g)?.length).toBe(1);
    expect(clickable).toContain("ace-list__open");
    const plain = renderToStaticMarkup(createElement(ListView, { data }));
    expect(plain).not.toContain("<button");
  });
});
