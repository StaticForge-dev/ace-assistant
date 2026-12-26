import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { parse } from "../../../src/renderer/src/windows/guard";
import { MediaView } from "../../../src/renderer/src/windows/renderers/MediaView";
import {
  mediaData,
  type MediaData,
} from "../../../src/renderer/src/windows/schemas";
import { VALID_DATA } from "./fixtures";

const SAMPLE = VALID_DATA.media as unknown as MediaData;
const withSrc = (src: string) => ({
  items: [{ id: "a", kind: "image", title: "x", src }],
});

describe("media schema", () => {
  it("accepts only links the main process issued", () => {
    expect(parse(mediaData, SAMPLE, ["data"]).ok).toBe(true);
    for (const src of [
      "https://example.com/a.jpg",
      "file:///C:/Users/olduser/a.jpg",
      "data:image/png;base64,AAAA",
      "javascript:alert(1)",
      "ace-media://f/../../etc",
      "ace-media://f/0123456789ABCDEF0123456789ABCDEF",
    ])
      expect(parse(mediaData, withSrc(src), ["data"]).ok).toBe(false);
  });

  it("never carries a file path", () => {
    const item = {
      id: "a",
      kind: "image",
      title: "x",
      src: "ace-media://f/" + "0".repeat(32),
      file: "C:\a.jpg",
    };
    expect(parse(mediaData, { items: [item] }, ["data"]).ok).toBe(false);
  });
});

describe("the media window", () => {
  it("shows pictures and clips from their links", () => {
    const html = renderToStaticMarkup(
      createElement(MediaView, { data: SAMPLE }),
    );
    expect(html).toContain(
      '<img class="ace-media__view" src="ace-media://f/0123456789abcdef0123456789abcdef"',
    );
    expect(html).toContain("<video");
    expect(html).toContain("Hook: Trading-Fehler");
  });
});
