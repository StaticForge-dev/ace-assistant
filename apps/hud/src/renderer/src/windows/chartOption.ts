/**
 * Pure ECharts option builder for the chart window (no echarts import here, so it is unit-testable and the
 * chart modules stay in ChartView). Themed from tokens.ts: dark ground, purple series, Signal for highlight,
 * Rim gridlines, Sora for text and Rajdhani for axis figures.
 */
import { color, font } from "../theme/tokens";
import type { ChartData } from "./schemas";

function hexToRgb(hex: string): [number, number, number] {
  const n = Number.parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

/** Linear mix of two token colours, t = share of `b`. */
export function mixHex(a: string, b: string, t: number): string {
  const ca = hexToRgb(a);
  const cb = hexToRgb(b);
  const c = ca.map((v, i) => Math.round(v + (cb[i]! - v) * t));
  return `#${c.map((v) => v.toString(16).padStart(2, "0")).join("")}`;
}

export function alpha(hex: string, a: number): string {
  const [r, g, b] = hexToRgb(hex);
  return `rgba(${r}, ${g}, ${b}, ${a})`;
}

/** Purple series ramp derived from the tokens; the highlight colour is Signal. */
export const SERIES_COLORS: readonly string[] = [
  color.ion,
  mixHex(color.ion, color.lumen, 0.45),
  color.deep,
  mixHex(color.deep, color.lumen, 0.25),
  mixHex(color.ion, color.void, 0.35),
  mixHex(color.deep, color.ion, 0.5),
  mixHex(color.lumen, color.deep, 0.35),
  mixHex(color.deep, color.void, 0.3),
];

export function buildChartOption(
  data: ChartData,
  reducedMotion: boolean,
): Record<string, unknown> {
  const dim = mixHex(color.lumen, color.void, 0.42);
  const axisText = { color: dim, fontFamily: font.figure, fontSize: 13 };
  let purple = 0;
  const series = data.series.map((s) => {
    const c = s.highlight
      ? color.signal
      : SERIES_COLORS[purple++ % SERIES_COLORS.length]!;
    const base = {
      name: s.name,
      data: s.values,
      itemStyle: { color: c },
      emphasis: { focus: "series" },
    };
    if (data.kind === "bar") {
      return {
        ...base,
        type: "bar",
        barMaxWidth: 28,
        itemStyle: { color: c, borderRadius: [4, 4, 0, 0] },
      };
    }
    return {
      ...base,
      type: "line",
      smooth: 0.25,
      showSymbol: data.categories.length <= 40,
      symbolSize: 5,
      connectNulls: false,
      lineStyle: { color: c, width: s.highlight ? 2.5 : 2 },
      ...(data.kind === "area" ? { areaStyle: { color: alpha(c, 0.18) } } : {}),
    };
  });

  return {
    backgroundColor: "transparent",
    animation: !reducedMotion,
    animationDuration: 260,
    textStyle: { fontFamily: font.ui, color: color.lumen },
    grid: {
      left: 12,
      right: 16,
      top: data.series.length > 1 ? 36 : 20,
      bottom: 12,
      containLabel: true,
    },
    legend:
      data.series.length > 1
        ? {
            top: 4,
            left: 8,
            icon: "roundRect",
            itemWidth: 12,
            itemHeight: 4,
            textStyle: { color: dim, fontFamily: font.ui, fontSize: 12 },
          }
        : undefined,
    tooltip: {
      trigger: "axis",
      backgroundColor: color.nebula,
      borderColor: color.rim,
      borderWidth: 1,
      textStyle: { color: color.lumen, fontFamily: font.ui, fontSize: 13 },
      valueFormatter: (v: unknown) =>
        typeof v === "number"
          ? `${new Intl.NumberFormat("de-DE", { maximumFractionDigits: 4 }).format(v)}${data.unit ? ` ${data.unit}` : ""}`
          : "–",
    },
    xAxis: {
      type: "category",
      data: data.categories,
      name: data.x_label,
      nameTextStyle: { color: dim, fontFamily: font.ui },
      boundaryGap: data.kind === "bar",
      axisLine: { lineStyle: { color: color.rim } },
      axisTick: { show: false },
      axisLabel: axisText,
    },
    yAxis: {
      type: "value",
      name: data.y_label ?? data.unit,
      nameTextStyle: { color: dim, fontFamily: font.ui },
      splitLine: { lineStyle: { color: color.rim } },
      axisLabel: axisText,
    },
    series,
  };
}
