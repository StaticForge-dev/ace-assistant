/**
 * Minimal, safe Markdown parser for the markdown window.
 *
 * Produces a plain AST that is rendered with React elements only (no dangerouslySetInnerHTML). Raw HTML is never
 * interpreted: `<b>` stays the literal text "<b>". Supported: ATX headings, paragraphs, unordered/ordered lists,
 * emphasis (*em*, **strong**), inline code, fenced code blocks and links. Links are NOT navigable — the renderer
 * shows the link text plus the URL as text, because the app must never leave its own origin.
 */

export type Inline =
  | { kind: "text"; text: string }
  | { kind: "strong"; children: Inline[] }
  | { kind: "em"; children: Inline[] }
  | { kind: "code"; text: string }
  | { kind: "link"; children: Inline[]; url: string };

export type Block =
  | { kind: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; children: Inline[] }
  | { kind: "paragraph"; children: Inline[] }
  | { kind: "list"; ordered: boolean; items: Inline[][] }
  | { kind: "code"; text: string };

/** Hard caps so a pathological document cannot blow up rendering. */
export const MD_MAX_BLOCKS = 2000;
const MAX_INLINE_DEPTH = 4;

const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const FENCE = /^\s*(```|~~~)/;
const UL = /^\s*[-*+]\s+(.*)$/;
const OL = /^\s*\d{1,9}[.)]\s+(.*)$/;

export function parseMarkdown(source: string): Block[] {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length && blocks.length < MD_MAX_BLOCKS) {
    const line = lines[i]!;
    if (line.trim() === "") {
      i++;
      continue;
    }
    const fence = FENCE.exec(line);
    if (fence) {
      const marker = fence[1]!;
      const body: string[] = [];
      i++;
      while (i < lines.length && !lines[i]!.trimStart().startsWith(marker))
        body.push(lines[i++]!);
      i++; // closing fence (or end of document)
      blocks.push({ kind: "code", text: body.join("\n") });
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      blocks.push({
        kind: "heading",
        level: heading[1]!.length as 1 | 2 | 3 | 4 | 5 | 6,
        children: parseInline(heading[2]!),
      });
      i++;
      continue;
    }
    const ordered = OL.test(line);
    if (ordered || UL.test(line)) {
      const re = ordered ? OL : UL;
      const items: Inline[][] = [];
      while (i < lines.length) {
        const m = re.exec(lines[i]!);
        if (!m) break;
        items.push(parseInline(m[1]!));
        i++;
      }
      blocks.push({ kind: "list", ordered, items });
      continue;
    }
    const para: string[] = [];
    while (i < lines.length) {
      const l = lines[i]!;
      if (
        l.trim() === "" ||
        FENCE.test(l) ||
        HEADING.test(l) ||
        UL.test(l) ||
        OL.test(l)
      )
        break;
      para.push(l.trim());
      i++;
    }
    blocks.push({ kind: "paragraph", children: parseInline(para.join(" ")) });
  }
  return blocks;
}

/** Closing markers are only searched this far ahead, which keeps inline parsing linear-ish on hostile input. */
const MAX_SPAN = 1000;

function findWithin(src: string, needle: string, from: number): number {
  const idx = src.indexOf(needle, from);
  return idx >= 0 && idx - from <= MAX_SPAN ? idx : -1;
}

function pushText(out: Inline[], text: string): void {
  if (text === "") return;
  const last = out[out.length - 1];
  if (last && last.kind === "text") last.text += text;
  else out.push({ kind: "text", text });
}

export function parseInline(src: string, depth = 0): Inline[] {
  const out: Inline[] = [];
  let i = 0;
  while (i < src.length) {
    const ch = src[i]!;
    if (
      ch === "\\" &&
      i + 1 < src.length &&
      /[\\`*_[\]()#+\-.!<>]/.test(src[i + 1]!)
    ) {
      pushText(out, src[i + 1]!);
      i += 2;
      continue;
    }
    if (ch === "`") {
      const end = findWithin(src, "`", i + 1);
      if (end > i) {
        out.push({ kind: "code", text: src.slice(i + 1, end) });
        i = end + 1;
        continue;
      }
    }
    const wordInside = ch === "_" && i > 0 && /[\p{L}\p{N}]/u.test(src[i - 1]!);
    if (depth < MAX_INLINE_DEPTH && (ch === "*" || ch === "_") && !wordInside) {
      const double = src[i + 1] === ch;
      const marker = double ? ch + ch : ch;
      const start = i + marker.length;
      const end = findWithin(src, marker, start);
      if (end > start && src[start] !== " ") {
        const children = parseInline(src.slice(start, end), depth + 1);
        out.push(
          double ? { kind: "strong", children } : { kind: "em", children },
        );
        i = end + marker.length;
        continue;
      }
    }
    if (ch === "[" && depth < MAX_INLINE_DEPTH) {
      const close = findWithin(src, "](", i + 1);
      const urlEnd = close > i ? findWithin(src, ")", close + 2) : -1;
      if (close > i && urlEnd > close) {
        const url = src.slice(close + 2, urlEnd).trim();
        out.push({
          kind: "link",
          children: parseInline(src.slice(i + 1, close), depth + 1),
          url,
        });
        i = urlEnd + 1;
        continue;
      }
    }
    pushText(out, ch);
    i++;
  }
  return out;
}
