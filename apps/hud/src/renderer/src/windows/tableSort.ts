/** Pure sorting for the table window. Empty cells (null) always sort last. */
export type Cell = string | number | null;
export type SortDir = "asc" | "desc";
export interface SortState {
  column: number;
  dir: SortDir;
}

const collator = new Intl.Collator("de", {
  numeric: true,
  sensitivity: "base",
});

export function compareCells(a: Cell, b: Cell): number {
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "number") return -1;
  if (typeof b === "number") return 1;
  return collator.compare(a ?? "", b ?? "");
}

/** Stable sort; returns row indices so React keys stay tied to the original rows. */
export function sortRowIndices(
  rows: readonly (readonly Cell[])[],
  sort: SortState | null,
): number[] {
  const idx = rows.map((_, i) => i);
  if (!sort) return idx;
  const sign = sort.dir === "asc" ? 1 : -1;
  return idx.sort((i, j) => {
    const a = rows[i]![sort.column] ?? null;
    const b = rows[j]![sort.column] ?? null;
    if (a === null && b === null) return i - j;
    if (a === null) return 1;
    if (b === null) return -1;
    return compareCells(a, b) * sign || i - j;
  });
}

/** Click cycle on a header: asc → desc → unsorted. */
export function nextSort(
  current: SortState | null,
  column: number,
): SortState | null {
  if (!current || current.column !== column) return { column, dir: "asc" };
  if (current.dir === "asc") return { column, dir: "desc" };
  return null;
}

const numberFormat = new Intl.NumberFormat("de-DE", {
  maximumFractionDigits: 4,
});

export function formatNumber(n: number): string {
  return numberFormat.format(n);
}
