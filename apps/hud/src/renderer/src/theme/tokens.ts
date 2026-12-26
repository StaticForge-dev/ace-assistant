/** The same tokens as tokens.css, for canvas/three.js/ECharts code that cannot read CSS variables. */
export const color = {
  void: "#0A0612",
  nebula: "#140D22",
  rim: "#2E1D4A",
  ion: "#A855F7",
  deep: "#7C3AED",
  lumen: "#E9D5FF",
  lilac: "#C084FC", // the core's hottest particles — lumen made them glare white under bloom
  signal: "#22D3EE",
  flare: "#FB923C",
  alarm: "#F43F5E",
} as const;

export const font = {
  ui: '"Sora Variable", "Segoe UI", system-ui, sans-serif',
  figure: '"Rajdhani", "Sora Variable", "Segoe UI", sans-serif',
} as const;
