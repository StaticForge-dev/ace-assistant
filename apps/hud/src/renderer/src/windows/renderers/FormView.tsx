import { useEffect, useReducer, useRef } from "react";
import { dropForm, ensureForm, rawValue, setFormValue } from "../formValues";
import { codePointLength } from "../guard";
import { DEFAULT_MAX_LENGTH, type FormData, type FormField } from "../schemas";

/**
 * A form window (PLAN §6): plain inputs the desktop described. No password field exists — Ace never asks for
 * one; autocomplete is off so the browser never offers saved logins. The footer's submit button sends the
 * values (App → main → desktop), which the desktop checks against the fields it sent.
 */
export function FormView({
  windowId,
  data,
}: {
  windowId: string;
  data: FormData;
}) {
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  // set up BEFORE the inputs render: a new instance never shows the previous instance's draft
  ensureForm(windowId, data);
  const latest = useRef(data);
  latest.current = data;
  const instance = data.submit;
  useEffect(() => {
    ensureForm(windowId, latest.current); // React may run setup twice: never leave the form without its draft
    return () => dropForm(windowId, instance); // closed or replaced: only THIS instance's draft goes
  }, [windowId, instance]);

  const change = (key: string, value: string | boolean) => {
    setFormValue(windowId, key, value);
    redraw();
  };

  return (
    <form
      className="ace-form"
      autoComplete="off"
      onSubmit={(e) => e.preventDefault()} // only the footer button sends
    >
      {data.fields.map((field) => (
        <FieldRow
          key={field.key}
          id={`${windowId}-${field.key}`}
          field={field}
          value={rawValue(windowId, field)}
          onChange={(v) => change(field.key, v)}
        />
      ))}
      {data.note && <p className="ace-form__note">{data.note}</p>}
    </form>
  );
}

function FieldRow({
  id,
  field,
  value,
  onChange,
}: {
  id: string;
  field: FormField;
  value: string | boolean;
  onChange: (value: string | boolean) => void;
}) {
  const text = typeof value === "string" ? value : "";
  const max =
    field.kind === "text" || field.kind === "textarea"
      ? (field.max_length ?? DEFAULT_MAX_LENGTH[field.kind])
      : undefined;
  let input;
  switch (field.kind) {
    case "checkbox":
      input = (
        <input
          id={id}
          type="checkbox"
          className="ace-form__check"
          checked={value === true}
          onChange={(e) => onChange(e.target.checked)}
        />
      );
      break;
    case "select":
      input = (
        <select
          id={id}
          className="ace-form__input"
          value={text}
          onChange={(e) => onChange(e.target.value)}
        >
          {field.options?.map((o) => (
            <option key={o.value} value={o.value}>
              {o.label}
            </option>
          ))}
        </select>
      );
      break;
    case "textarea":
      input = (
        <textarea
          id={id}
          className="ace-form__input ace-form__input--area"
          value={text}
          rows={5}
          spellCheck
          onChange={(e) => onChange(e.target.value)}
        />
      );
      break;
    default:
      input = (
        <input
          id={id}
          type="text"
          inputMode={field.kind === "number" ? "decimal" : "text"}
          className="ace-form__input"
          value={text}
          autoComplete="off"
          onChange={(e) => onChange(e.target.value)}
        />
      );
  }
  return (
    <div className="ace-form__row" data-kind={field.kind}>
      <label className="ace-form__label" htmlFor={id}>
        {field.label}
        {field.required && <span className="ace-form__req"> *</span>}
      </label>
      {input}
      {max !== undefined && (
        <span className="ace-form__count">
          {codePointLength(text)}/{max}
        </span>
      )}
      {field.hint && <span className="ace-form__hint">{field.hint}</span>}
    </div>
  );
}
