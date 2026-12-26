/**
 * Chart window. Only the ECharts modules actually used are registered (tree-shaken core build):
 * line + bar charts, grid/tooltip/legend components, canvas renderer.
 */
import { useEffect, useRef } from "react";
import { useReducedMotion } from "motion/react";
import { init, use, type ECharts } from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import {
  GridComponent,
  LegendComponent,
  TooltipComponent,
} from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";
import type { ChartData } from "../schemas";
import { buildChartOption } from "../chartOption";

use([
  LineChart,
  BarChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  CanvasRenderer,
]);

export function ChartView({ data }: { data: ChartData }) {
  const hostRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<ECharts | null>(null);
  const reducedMotion = useReducedMotion() ?? false;

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const chart = init(host, undefined, { renderer: "canvas" });
    chartRef.current = chart;
    const observer = new ResizeObserver(() => {
      if (!chart.isDisposed()) chart.resize();
    });
    observer.observe(host);
    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    chartRef.current?.setOption(buildChartOption(data, reducedMotion), {
      notMerge: true,
    });
  }, [data, reducedMotion]);

  const label = `Diagramm: ${data.series.map((s) => s.name).join(", ")}`;
  return (
    <div ref={hostRef} className="ace-chart" role="img" aria-label={label} />
  );
}
