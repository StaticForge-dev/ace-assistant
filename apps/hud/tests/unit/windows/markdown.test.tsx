import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  parseMarkdown,
  parseInline,
  type Block,
  type Inline,
} from "../../../src/renderer/src/windows/markdown";
import { MarkdownBlocks } from "../../../src/renderer/src/windows/renderers/MarkdownView";

const render = (text: string): string =>
  renderToStaticMarkup(createElement(MarkdownBlocks, { text }));

describe("markdown parser", () => {
  it("parses headings, paragraphs, lists and code blocks", () => {
    const blocks = parseMarkdown(
      "# Titel\n\nEin *Absatz* mit `code`.\n\n- eins\n- zwei\n\n1. a\n2. b\n\n```\nx < y\n```",
    );
    expect(blocks.map((b) => b.kind)).toEqual([
      "heading",
      "paragraph",
      "list",
      "list",
      "code",
    ]);
    expect((blocks[2] as Extract<Block, { kind: "list" }>).ordered).toBe(false);
    expect((blocks[3] as Extract<Block, { kind: "list" }>).ordered).toBe(true);
    expect((blocks[4] as Extract<Block, { kind: "code" }>).text).toBe("x < y");
  });

  it("parses emphasis, strong, code and links", () => {
    const kinds = (nodes: Inline[]) => nodes.map((n) => n.kind);
    expect(
      kinds(
        parseInline("**fett** und *kursiv* und `c` und [Text](https://x.org)"),
      ),
    ).toEqual(["strong", "text", "em", "text", "code", "text", "link"]);
    expect(kinds(parseInline("snake_case_name bleibt Text"))).toEqual(["text"]);
  });

  it("does not hang on hostile input", () => {
    const start = Date.now();
    parseMarkdown("*[`_".repeat(5000));
    expect(Date.now() - start).toBeLessThan(2000);
  });
});

describe("markdown rendering safety", () => {
  it("never passes raw HTML through", () => {
    const html = render(
      '<script>alert(1)</script>\n\n<img src=x onerror="alert(1)">\n\n# <b>fett</b>',
    );
    expect(html).not.toContain("<script");
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<b>");
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("&lt;b&gt;fett&lt;/b&gt;");
  });

  it("renders links as text with the URL, never as a navigable anchor", () => {
    const html = render(
      "Siehe [Doku](https://example.org/doku) und [böse](javascript:alert(1)).",
    );
    expect(html).not.toMatch(/<a[\s>]/);
    expect(html).not.toContain("href");
    expect(html).toContain("Doku");
    expect(html).toContain("(https://example.org/doku)");
    expect(html).toContain("javascript:alert(1)");
  });

  it("keeps code content escaped", () => {
    const html = render("```\n<div onclick=x>\n```\n\n`<i>`");
    expect(html).not.toContain("<div onclick");
    expect(html).not.toContain("<i>");
  });
});
