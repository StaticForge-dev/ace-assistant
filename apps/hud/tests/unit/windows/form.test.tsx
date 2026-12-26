import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { formValues } from "../../../src/main/formValues";
import { parse } from "../../../src/renderer/src/windows/guard";
import {
  collectForm,
  resetForm,
  setFormValue,
} from "../../../src/renderer/src/windows/formValues";
import { FormView } from "../../../src/renderer/src/windows/renderers/FormView";
import {
  formData,
  type FormData,
} from "../../../src/renderer/src/windows/schemas";
import { validateWindow } from "../../../src/renderer/src/windows/validate";
import { baseWindow, VALID_DATA, VALID_EXTRA } from "./fixtures";

const SAMPLE = VALID_DATA.form as unknown as FormData;
const check = (data: unknown) => parse(formData, data, ["data"]).ok;
const withField = (field: Record<string, unknown>) => ({
  fields: [field],
  submit: "save",
});

describe("form schema", () => {
  it("accepts the sample form", () => {
    expect(check(SAMPLE)).toBe(true);
  });

  it("has no password field — Ace never asks for one", () => {
    expect(
      check(withField({ key: "pw", label: "Passwort", kind: "password" })),
    ).toBe(false);
  });

  it("rejects fields that do not fit their kind", () => {
    expect(check(withField({ key: "a", label: "A", kind: "select" }))).toBe(
      false,
    ); // no options
    expect(
      check(
        withField({
          key: "a",
          label: "A",
          kind: "text",
          options: [{ value: "x", label: "x" }],
        }),
      ),
    ).toBe(false);
    expect(
      check(withField({ key: "a", label: "A", kind: "number", value: "3" })),
    ).toBe(false);
    expect(
      check(withField({ key: "a", label: "A", kind: "checkbox", value: "ja" })),
    ).toBe(false);
    expect(
      check(
        withField({
          key: "a",
          label: "A",
          kind: "text",
          max_length: 5,
          value: "zu lang",
        }),
      ),
    ).toBe(false);
    expect(
      check(
        withField({
          key: "a",
          label: "A",
          kind: "select",
          value: "z",
          options: [{ value: "x", label: "x" }],
        }),
      ),
    ).toBe(false);
    expect(
      check(withField({ key: "Böse Taste", label: "A", kind: "text" })),
    ).toBe(false);
  });

  it("rejects duplicate keys and a submit that is no button of the window", () => {
    const twice = {
      fields: [SAMPLE.fields[0], SAMPLE.fields[0]],
      submit: "save",
    };
    expect(check(twice)).toBe(false);
    const noButton = validateWindow(baseWindow("form", VALID_DATA.form!));
    expect(noButton.ok).toBe(false);
    const ok = validateWindow(
      baseWindow("form", VALID_DATA.form!, VALID_EXTRA.form),
    );
    expect(ok.ok).toBe(true);
  });
});

describe("collecting what Noah typed", () => {
  it("starts from the desktop's values and sends typed ones", () => {
    resetForm("w1", SAMPLE);
    expect(collectForm("w1", SAMPLE)).toEqual({
      values: {
        text: "ich gehe montags ins Gym",
        menge: 3,
        aktiv: true,
        art: "fakt",
      },
    });
    setFormValue("w1", "text", "ich gehe dienstags ins Gym");
    setFormValue("w1", "menge", "2,5");
    setFormValue("w1", "aktiv", false);
    expect(collectForm("w1", SAMPLE)).toEqual({
      values: {
        text: "ich gehe dienstags ins Gym",
        menge: 2.5,
        aktiv: false,
        art: "fakt",
      },
    });
  });

  it("says what is missing or wrong instead of sending", () => {
    resetForm("w2", SAMPLE);
    setFormValue("w2", "text", "   ");
    expect(collectForm("w2", SAMPLE)).toEqual({
      problem: "„Was Ace sich merkt“ fehlt noch.",
    });
    setFormValue("w2", "text", "x".repeat(501));
    expect("problem" in collectForm("w2", SAMPLE)).toBe(true);
    setFormValue("w2", "text", "ok");
    setFormValue("w2", "menge", "drei");
    expect(collectForm("w2", SAMPLE)).toEqual({
      problem: "„Menge“ ist keine Zahl.",
    });
  });
});

describe("the form window", () => {
  it("renders plain inputs only, never a password field, autocomplete off", () => {
    const html = renderToStaticMarkup(
      createElement(FormView, { windowId: "w3", data: SAMPLE }),
    );
    expect(html).toContain('autoComplete="off"');
    expect(html).not.toContain('type="password"');
    expect(html).toContain("<textarea");
    expect(html).toContain('type="checkbox"');
    expect(html).toContain("<select");
    expect(html).toContain("Herkunft: von dir");
  });
});

describe("form values in the main process", () => {
  it("passes plain text, numbers and yes/no for known-looking keys", () => {
    expect(formValues(undefined)).toBeUndefined();
    expect(formValues({ text: "hallo", menge: 2, aktiv: true })).toEqual({
      text: "hallo",
      menge: 2,
      aktiv: true,
    });
  });

  it("refuses anything else whole", () => {
    expect(formValues("text")).toBe("invalid");
    expect(formValues([1])).toBe("invalid");
    expect(formValues({ "../x": "a" })).toBe("invalid");
    expect(formValues({ a: { b: 1 } })).toBe("invalid");
    expect(formValues({ a: Number.NaN })).toBe("invalid");
    expect(formValues({ a: "x".repeat(4001) })).toBe("invalid");
    expect(
      formValues({
        a: "x".repeat(4000),
        b: "x".repeat(4000),
        c: "x".repeat(4000),
      }),
    ).toBe("invalid"); // together over the message size the desktop reads
    expect(
      formValues(
        Object.fromEntries(Array.from({ length: 21 }, (_, i) => [`f${i}`, 1])),
      ),
    ).toBe("invalid");
    expect(formValues(new Map([["a", 1]]))).toBe("invalid");
  });
});

describe("drafts belong to one form instance", () => {
  it("keeps Noah's draft for the same form, starts fresh for a new one", async () => {
    const { ensureForm } =
      await import("../../../src/renderer/src/windows/formValues");
    ensureForm("w9", SAMPLE);
    setFormValue("w9", "text", "Entwurf");
    ensureForm("w9", { ...SAMPLE }); // same instance re-rendered
    expect(collectForm("w9", SAMPLE)).toMatchObject({
      values: { text: "Entwurf" },
    });
    const next = { ...SAMPLE, submit: "memory_save:neu" };
    expect("problem" in collectForm("w9", next)).toBe(true); // not set up yet: nothing is sent
    ensureForm("w9", next);
    expect(collectForm("w9", next)).toMatchObject({
      values: { text: "ich gehe montags ins Gym" },
    });
  });

  it("refuses values whose JSON would not fit the desktop's message", () => {
    expect(formValues({ a: "\u0000".repeat(4000) })).toBe("invalid");
  });
});

describe("main counts like the desktop", () => {
  it("counts characters (code points) and keeps numbers in the desktop's range", () => {
    expect(formValues({ a: "😀".repeat(3000) })).not.toBe("invalid"); // 3000 characters, 6000 UTF-16 units
    expect(formValues({ a: 1e16 })).toBe("invalid");
  });
});
