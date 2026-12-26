/**
 * Safe Markdown rendering: the AST from markdown.ts becomes React elements; all text goes through React's
 * escaping. No dangerouslySetInnerHTML, no <a href> — links show their text and the URL, and are not navigable.
 */
import { createElement, type ReactNode } from "react";
import type { MarkdownData } from "../schemas";
import { parseMarkdown, type Block, type Inline } from "../markdown";
import { EmptyState } from "./EmptyState";

function renderInline(nodes: Inline[]): ReactNode[] {
  return nodes.map((n, i) => {
    switch (n.kind) {
      case "text":
        return n.text;
      case "strong":
        return <strong key={i}>{renderInline(n.children)}</strong>;
      case "em":
        return <em key={i}>{renderInline(n.children)}</em>;
      case "code":
        return <code key={i}>{n.text}</code>;
      case "link":
        return (
          <span key={i}>
            <span className="ace-md__link">{renderInline(n.children)}</span>
            {n.url && <span className="ace-md__url"> ({n.url})</span>}
          </span>
        );
    }
  });
}

function renderBlock(b: Block, i: number): ReactNode {
  switch (b.kind) {
    case "heading":
      return createElement(`h${b.level}`, { key: i }, renderInline(b.children));
    case "paragraph":
      return <p key={i}>{renderInline(b.children)}</p>;
    case "list": {
      const items = b.items.map((item, j) => (
        <li key={j}>{renderInline(item)}</li>
      ));
      return b.ordered ? <ol key={i}>{items}</ol> : <ul key={i}>{items}</ul>;
    }
    case "code":
      return (
        <pre key={i}>
          <code>{b.text}</code>
        </pre>
      );
  }
}

export function MarkdownBlocks({ text }: { text: string }) {
  return <div className="ace-md">{parseMarkdown(text).map(renderBlock)}</div>;
}

export function MarkdownView({ data }: { data: MarkdownData }) {
  if (data.text.trim() === "") {
    return (
      <EmptyState
        title="Noch kein Text"
        hint="Bitte Ace, hier eine Notiz oder Zusammenfassung anzuzeigen."
      />
    );
  }
  return <MarkdownBlocks text={data.text} />;
}
