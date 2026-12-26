import type { CanvasData, CanvasShape } from "../schemas";
import { EmptyState } from "./EmptyState";

const TONES: Record<string, string> = {
  neutral: "var(--text-dim)",
  live: "var(--signal)",
  ok: "var(--ion)",
  warn: "var(--flare)",
  error: "var(--alarm)",
};

/** A Paint the schema allowed → a CSS colour (tone token, #RRGGBB or none). */
function color(paint: string | undefined, fallback: string): string {
  if (paint === undefined) return fallback;
  return TONES[paint] ?? paint; // "#RRGGBB" or "none" (the schema allows nothing else)
}

/**
 * A drawing (PLAN §6 canvas): plain SVG shapes the desktop described — rectangles, circles, lines, paths and
 * text. No links, images, scripts or foreign objects exist in the schema, so nothing here can load or run.
 */
export function CanvasView({ data }: { data: CanvasData }) {
  if (data.shapes.length === 0)
    return (
      <EmptyState
        title="Leere Zeichenfläche"
        hint={data.empty_text ?? "Ace hat hier noch nichts gezeichnet."}
      />
    );
  return (
    <svg
      className="ace-canvas"
      viewBox={`0 0 ${data.width} ${data.height}`}
      preserveAspectRatio="xMidYMid meet"
      role="img"
    >
      {data.background && (
        <rect
          x={0}
          y={0}
          width={data.width}
          height={data.height}
          fill={color(data.background, "none")}
        />
      )}
      {data.shapes.map((shape, i) => (
        <Shape key={i} shape={shape} />
      ))}
    </svg>
  );
}

function Shape({ shape: s }: { shape: CanvasShape }) {
  const paint = {
    stroke: color(s.stroke, s.kind === "text" ? "none" : "var(--ion)"),
    fill: color(s.fill, s.kind === "text" ? "var(--lumen)" : "none"),
    strokeWidth: s.width ?? (s.kind === "text" ? 0 : 2),
    opacity: s.opacity,
  };
  const title = s.title ? <title>{s.title}</title> : null;
  switch (s.kind) {
    case "rect":
      return (
        <rect x={s.x} y={s.y} width={s.w} height={s.h} rx={s.r} {...paint}>
          {title}
        </rect>
      );
    case "circle":
      return (
        <circle cx={s.x} cy={s.y} r={s.r} {...paint}>
          {title}
        </circle>
      );
    case "line":
      return (
        <line x1={s.x1} y1={s.y1} x2={s.x2} y2={s.y2} {...paint}>
          {title}
        </line>
      );
    case "polyline":
      return (
        <polyline points={s.points!.join(" ")} {...paint}>
          {title}
        </polyline>
      );
    case "path":
      return (
        <path d={s.d} {...paint}>
          {title}
        </path>
      );
    case "text":
      return (
        <text
          x={s.x}
          y={s.y}
          fontSize={s.size ?? 14}
          textAnchor={s.anchor ?? "start"}
          {...paint}
        >
          {title}
          {s.text}
        </text>
      );
  }
}
