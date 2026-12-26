import type { Figure, StatsData } from "../schemas";
import { formatNumber } from "../tableSort";

const TREND_LABEL = {
  up: "steigend",
  down: "fallend",
  flat: "gleichbleibend",
} as const;

function TrendIcon({ dir }: { dir: NonNullable<Figure["trend"]> }) {
  const d =
    dir === "up"
      ? "M2 9 L6 4 L10 9"
      : dir === "down"
        ? "M2 4 L6 9 L10 4"
        : "M2 6.5 H10";
  return (
    <span
      className="ace-trend"
      data-dir={dir}
      role="img"
      aria-label={TREND_LABEL[dir]}
    >
      <svg width="12" height="12" viewBox="0 0 12 13" aria-hidden="true">
        <path
          d={d}
          fill="none"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    </span>
  );
}

function FigureView({ figure }: { figure: Figure }) {
  const { value } = figure;
  return (
    <div className="ace-stat">
      <div className="ace-stat__label">
        {figure.state && (
          <span
            className="ace-tone"
            data-tone={figure.state}
            aria-hidden="true"
          />
        )}
        <span>{figure.label}</span>
      </div>
      {value === null ? (
        <>
          <div className="ace-stat__value">
            <span className="ace-stat__missing" aria-label="Kein Wert">
              –
            </span>
          </div>
          <div className="ace-stat__reason">{figure.reason}</div>
        </>
      ) : (
        <>
          <div className="ace-stat__value">
            {typeof value === "number" ? (
              <span className="ace-stat__num">{formatNumber(value)}</span>
            ) : (
              <span className="ace-stat__text">{value}</span>
            )}
            {figure.unit && (
              <span className="ace-stat__unit">{figure.unit}</span>
            )}
            {figure.trend && <TrendIcon dir={figure.trend} />}
          </div>
          {figure.reason && (
            <div className="ace-stat__reason">{figure.reason}</div>
          )}
        </>
      )}
    </div>
  );
}

export function StatsView({ data }: { data: StatsData }) {
  return (
    <div className="ace-stats">
      {data.figures.map((f, i) => (
        <FigureView key={`${i}:${f.label}`} figure={f} />
      ))}
    </div>
  );
}
