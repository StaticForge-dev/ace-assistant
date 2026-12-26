import { useMemo, useState } from "react";
import type { TableData } from "../schemas";
import {
  formatNumber,
  nextSort,
  sortRowIndices,
  type SortState,
} from "../tableSort";
import { EmptyState } from "./EmptyState";

function SortIcon({ dir }: { dir: "asc" | "desc" | null }) {
  if (!dir) return null;
  return (
    <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true">
      <path
        d={dir === "asc" ? "M2 6.5 L5 3.5 L8 6.5" : "M2 3.5 L5 6.5 L8 3.5"}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
      />
    </svg>
  );
}

export function TableView({ data }: { data: TableData }) {
  const [sort, setSort] = useState<SortState | null>(null);
  // Data can be replaced while a sort is active; ignore a sort column that no longer exists.
  const effective = sort && sort.column < data.columns.length ? sort : null;
  const order = useMemo(
    () => sortRowIndices(data.rows, effective),
    [data.rows, effective],
  );

  if (data.rows.length === 0) {
    return (
      <EmptyState
        title="Noch keine Zeilen"
        hint={data.empty_text ?? "Sobald Daten da sind, erscheinen sie hier."}
      />
    );
  }

  return (
    <div className="ace-table-wrap">
      <table className="ace-table">
        <thead>
          <tr>
            {data.columns.map((col, c) => {
              const dir = effective?.column === c ? effective.dir : null;
              return (
                <th
                  key={col.key}
                  scope="col"
                  data-numeric={col.numeric ? "true" : "false"}
                  aria-sort={
                    dir === "asc"
                      ? "ascending"
                      : dir === "desc"
                        ? "descending"
                        : "none"
                  }
                >
                  <button
                    type="button"
                    className="ace-table__sort"
                    onClick={() => setSort(nextSort(effective, c))}
                    title={`Nach „${col.label}“ sortieren`}
                  >
                    <span>
                      {col.label}
                      {col.unit ? ` (${col.unit})` : ""}
                    </span>
                    <SortIcon dir={dir} />
                  </button>
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {order.map((r) => {
            const row = data.rows[r]!;
            return (
              <tr key={r}>
                {data.columns.map((col, c) => {
                  const v = row[c] ?? null;
                  const numeric = col.numeric === true || typeof v === "number";
                  return (
                    <td
                      key={col.key}
                      data-numeric={numeric ? "true" : "false"}
                      data-empty={v === null ? "true" : "false"}
                    >
                      {v === null
                        ? "–"
                        : typeof v === "number"
                          ? formatNumber(v)
                          : v}
                    </td>
                  );
                })}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
