import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { parse } from "../../../src/renderer/src/windows/guard";
import {
  calendarData,
  type CalendarData,
} from "../../../src/renderer/src/windows/schemas";
import { CalendarView } from "../../../src/renderer/src/windows/renderers/CalendarView";
import { validateWindow } from "../../../src/renderer/src/windows/validate";
import { baseWindow, VALID_DATA } from "./fixtures";

const check = (data: unknown) => parse(calendarData, data, ["data"]);
const messages = (data: unknown) => {
  const r = check(data);
  return r.ok ? [] : r.issues.map((i) => `${i.path.join(".")}: ${i.message}`);
};

const day = (entries: unknown[], extra: Record<string, unknown> = {}) => ({
  days: [
    { date: "2026-09-22", label: "Heute", today: true, entries, ...extra },
  ],
});

const render = (data: CalendarData): string =>
  renderToStaticMarkup(createElement(CalendarView, { data }));

describe("calendar schema", () => {
  it("accepts the sample window", () => {
    expect(check(VALID_DATA.calendar).ok).toBe(true);
  });

  it("accepts an empty week", () => {
    expect(check({ days: [] }).ok).toBe(true);
  });

  it("rejects a clock that is not HH:MM", () => {
    for (const at of ["9:00", "24:00", "10:60", "10:00:00", "abends"]) {
      expect(
        messages(day([{ kind: "reminder", title: "X", at }])),
      ).toHaveLength(1);
    }
    expect(check(day([{ kind: "reminder", title: "X", at: "09:05" }])).ok).toBe(
      true,
    );
  });

  it("rejects a date that does not exist", () => {
    expect(messages({ days: [{ ...day([]).days[0], date: "2026-02-31" }] })).toEqual([
      "data.days.0.date: kein gültiges Datum",
    ]);
  });

  it("rejects an end time without a start", () => {
    expect(
      messages(day([{ kind: "event", title: "Call", until: "15:00" }])),
    ).toEqual(["data.days.0.entries.0.at: fehlt (Pflicht, wenn „until“ gesetzt ist)"]);
  });

  it("rejects the same day twice", () => {
    const one = day([]).days[0]!;
    expect(messages({ days: [one, one] })).toEqual([
      "data.days.1.date: doppelter Tag „2026-09-22“",
    ]);
  });

  it("rejects an unknown kind and unknown fields", () => {
    expect(messages(day([{ kind: "geburtstag", title: "X" }]))).toHaveLength(1);
    expect(messages(day([{ kind: "event", title: "X", farbe: "rot" }]))).toHaveLength(1);
  });
});

describe("calendar window", () => {
  it("goes through the window validation with type calendar", () => {
    const result = validateWindow(
      baseWindow("calendar", VALID_DATA.calendar!),
      "system",
    );
    expect(result.ok).toBe(true);
  });

  it("shows entries with time, title and detail", () => {
    const html = render(VALID_DATA.calendar as unknown as CalendarData);
    expect(html).toContain("Trading Review");
    expect(html).toContain("10:00");
    expect(html).toContain("14:00–15:00");
    expect(html).toContain("Website-Angebot");
    expect(html).toContain("09:41"); // "now" only next to today
  });

  it("marks today, empty days and past entries", () => {
    const html = render({
      days: [
        {
          date: "2026-09-22",
          label: "Heute",
          today: true,
          entries: [
            { kind: "reminder", title: "Vorbei", at: "08:00", past: true },
          ],
        },
        { date: "2026-09-23", label: "Morgen", entries: [] },
      ],
    });
    expect(html).toContain('data-today="true"');
    expect(html).toContain('data-past="true"');
    expect(html).toContain("frei");
  });

  it("says honestly when nothing is planned at all", () => {
    const html = render({
      days: [{ date: "2026-09-22", label: "Heute", entries: [] }],
      empty_text: "Diese Woche steht nichts an.",
    });
    expect(html).toContain("Nichts eingetragen");
    expect(html).toContain("Diese Woche steht nichts an.");
  });
});
