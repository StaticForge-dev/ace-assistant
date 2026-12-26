/**
 * Window-layer stylesheet, rendered once by <WindowLayer /> as a <style> element (CSP allows inline styles; a .css
 * side-effect import would need vite/client typings the web tsconfig does not load). Uses tokens.css variables only.
 */
export const WINDOW_CSS = `
.ace-wl { position: relative; width: 100%; height: 100%; overflow: hidden; pointer-events: none; }
/* Noah 18.11.: windows black and white like the bars (no purple) — the palette is swapped once for the whole
   layer, so every window, app and chip inside follows; status colours (live, warning, error) stay */
.ace-wl {
  --void: #000; --nebula: #08080a; --rim: color-mix(in oklab, white 16%, transparent);
  --ion: #fff; --deep: #6b6b73; --lumen: #f1f1f3; --glass: var(--gx-glass); --glow-ion: var(--gx-glow);
  --text-dim: color-mix(in oklab, #f1f1f3 62%, #000); --text-faint: color-mix(in oklab, #f1f1f3 38%, #000);
}
.ace-wl > * { pointer-events: auto; } /* only windows and the tray take clicks — the overview below stays clickable */
.ace-wl__tray { position: absolute; left: var(--space-4); bottom: var(--space-4); display: flex; flex-wrap: wrap; gap: var(--space-2); z-index: 10000; max-width: calc(100% - 2 * var(--space-4)); }
.ace-wl__chip { display: inline-flex; align-items: center; gap: var(--space-2); max-width: 240px; padding: 6px 14px; border-radius: var(--radius-chip); border: 1px solid var(--rim); background: var(--glass); color: var(--text-dim); font: inherit; font-size: var(--step--1); cursor: pointer; backdrop-filter: blur(14px); transition: color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out); }
.ace-wl__chip:hover { color: var(--lumen); border-color: color-mix(in oklab, var(--ion) 45%, var(--rim)); }
.ace-wl__chip span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.ace-win { box-sizing: border-box; width: 100%; height: 100%; display: flex; flex-direction: column; border-radius: var(--radius-window); border: 1px solid var(--rim); background: var(--glass); backdrop-filter: blur(18px) saturate(1.2); color: var(--lumen); overflow: hidden; outline: none; transition: border-color var(--dur-base) var(--ease-out), box-shadow var(--dur-base) var(--ease-out); }
.ace-win[data-focused="true"] { border-color: color-mix(in oklab, var(--ion) 55%, var(--rim)); box-shadow: var(--glow-ion); }
.ace-win:focus-visible { outline: 2px solid var(--signal); outline-offset: 2px; }
.ace-win__bar { flex: none; display: flex; align-items: center; gap: var(--space-2); min-height: 40px; padding: 0 var(--space-2) 0 var(--space-4); border-bottom: 1px solid var(--rim); cursor: grab; user-select: none; }
.ace-win__bar:active { cursor: grabbing; }
.ace-win__title { flex: 1; min-width: 0; margin: 0; font-size: var(--step-0); font-weight: 560; letter-spacing: 0.005em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ace-win[data-focused="false"] .ace-win__title { color: var(--text-dim); }
.ace-win__dot { flex: none; width: 7px; height: 7px; border-radius: var(--radius-chip); background: var(--alarm); }
.ace-win__controls { display: flex; gap: var(--space-1); }
.ace-win__btn { display: grid; place-items: center; width: 28px; height: 28px; padding: 0; border: 0; border-radius: var(--radius-control); background: transparent; color: var(--text-dim); cursor: pointer; transition: background var(--dur-fast) var(--ease-out), color var(--dur-fast) var(--ease-out); }
.ace-win__btn:hover { background: color-mix(in oklab, var(--rim) 70%, transparent); color: var(--lumen); }
.ace-win__btn[data-kind="close"]:hover { background: color-mix(in oklab, var(--alarm) 22%, transparent); color: var(--lumen); }
.ace-win__body { flex: 1; min-height: 0; overflow: auto; padding: var(--space-4); scrollbar-width: thin; scrollbar-color: var(--rim) transparent; }
.ace-win__body[data-flush="true"] { padding: 0; overflow: hidden; display: flex; flex-direction: column; }
.ace-win__footer { flex: none; display: flex; align-items: center; flex-wrap: wrap; gap: var(--space-2); padding: var(--space-2) var(--space-4); border-top: 1px solid var(--rim); }
.ace-win__source { flex: 1; min-width: 0; font-size: var(--step--1); color: var(--text-faint); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; user-select: text; }
.ace-win__action { padding: 6px 14px; border-radius: var(--radius-control); border: 1px solid var(--rim); background: color-mix(in oklab, var(--deep) 22%, transparent); color: var(--lumen); font: inherit; font-size: var(--step--1); cursor: pointer; transition: background var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out); }
.ace-win__action:hover { background: color-mix(in oklab, var(--deep) 40%, transparent); border-color: color-mix(in oklab, var(--ion) 50%, var(--rim)); }

.ace-empty { display: grid; place-content: center; gap: var(--space-2); height: 100%; min-height: 80px; text-align: center; color: var(--text-dim); font-size: var(--step--1); }
.ace-empty strong { color: var(--lumen); font-size: var(--step-0); font-weight: 560; }

.ace-fig { font-family: var(--font-figure); font-variant-numeric: tabular-nums; }
.ace-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(128px, 1fr)); gap: var(--space-4) var(--space-5); }
.ace-stat { min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.ace-stat__label { display: flex; align-items: center; gap: 6px; font-size: var(--step--1); color: var(--text-dim); }
.ace-stat__value { display: flex; align-items: baseline; gap: 6px; line-height: 1.05; }
.ace-stat__num { font-family: var(--font-figure); font-variant-numeric: tabular-nums; font-weight: 600; font-size: var(--step-3); }
.ace-stat__text { font-size: var(--step-1); font-weight: 560; }
.ace-stat__unit { font-family: var(--font-figure); font-weight: 500; font-size: var(--step-0); color: var(--text-dim); }
.ace-stat__missing { font-family: var(--font-figure); font-weight: 600; font-size: var(--step-3); color: var(--text-faint); }
.ace-stat__reason { font-size: var(--step--1); color: var(--text-faint); }
.ace-trend { display: inline-flex; align-self: center; }
.ace-trend[data-dir="up"] { color: var(--signal); }
.ace-trend[data-dir="down"] { color: var(--flare); }
.ace-trend[data-dir="flat"] { color: var(--text-faint); }

.ace-tone { flex: none; width: 6px; height: 6px; border-radius: var(--radius-chip); background: var(--text-faint); }
[data-tone="live"] { --tone: var(--signal); }
[data-tone="ok"] { --tone: var(--ion); }
[data-tone="warn"] { --tone: var(--flare); }
[data-tone="error"] { --tone: var(--alarm); }
[data-tone="neutral"] { --tone: var(--text-dim); }
.ace-tone[data-tone] { background: var(--tone); }

.ace-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
.ace-list__item { display: flex; align-items: flex-start; gap: var(--space-3); padding: var(--space-3) 0; border-bottom: 1px solid color-mix(in oklab, var(--rim) 70%, transparent); }
.ace-list__item:first-child { padding-top: 0; }
.ace-list__item:last-child { border-bottom: 0; }
.ace-list__text { flex: 1; min-width: 0; }
.ace-list__open { display: flex; align-items: flex-start; gap: var(--space-3); width: 100%; margin: 0; padding: var(--space-2); border: 0; border-radius: 8px; background: transparent; color: inherit; font: inherit; text-align: left; cursor: pointer; }
.ace-list__open:hover, .ace-list__open:focus-visible { background: color-mix(in oklab, var(--ion) 14%, transparent); outline: none; }
.ace-list__open > .ace-chip { flex: 0 1 auto; min-width: 0; max-width: 35%; overflow: hidden; text-overflow: ellipsis; }
.ace-list__item > .ace-chip { flex: 0 1 auto; min-width: 0; max-width: 35%; overflow: hidden; text-overflow: ellipsis; }
.ace-list__title { font-size: var(--step-0); overflow-wrap: anywhere; }
.ace-list__detail { margin-top: 2px; font-size: var(--step--1); color: var(--text-dim); overflow-wrap: anywhere; }
.ace-chip { flex: none; padding: 2px 10px; border-radius: var(--radius-chip); border: 1px solid color-mix(in oklab, var(--tone, var(--text-dim)) 45%, transparent); background: color-mix(in oklab, var(--tone, var(--text-dim)) 14%, transparent); color: color-mix(in oklab, var(--tone, var(--lumen)) 60%, var(--lumen)); font-size: var(--step--1); white-space: nowrap; }

.ace-media { list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: var(--space-3); }
.ace-media__item { display: flex; flex-direction: column; gap: var(--space-2); min-width: 0; }
.ace-media__item[data-kind="audio"] { grid-column: 1 / -1; }
.ace-media__view { width: 100%; aspect-ratio: 9 / 16; object-fit: contain; border-radius: 10px; border: 1px solid var(--rim); background: color-mix(in oklab, var(--nebula) 70%, transparent); }
.ace-media__audio { width: 100%; }
.ace-media__title { font-size: var(--step--1); overflow-wrap: anywhere; }
.ace-media__caption { font-size: var(--step--1); color: var(--text-dim); overflow-wrap: anywhere; }
.ace-canvas { display: block; width: 100%; height: 100%; min-height: 160px; font-family: inherit; }
.ace-form { display: flex; flex-direction: column; gap: var(--space-4); margin: 0; }
.ace-form__row { display: grid; grid-template-columns: 1fr auto; gap: var(--space-1) var(--space-2); align-items: center; }
.ace-form__row[data-kind="checkbox"] { grid-template-columns: auto 1fr; }
.ace-form__row[data-kind="checkbox"] .ace-form__label { order: 2; }
.ace-form__label { font-size: var(--step--1); color: var(--text-dim); letter-spacing: 0.01em; }
.ace-form__req { color: var(--signal); }
.ace-form__input { grid-column: 1 / -1; box-sizing: border-box; width: 100%; padding: 8px 12px; border-radius: 10px; border: 1px solid var(--rim); background: color-mix(in oklab, var(--nebula) 70%, transparent); color: var(--lumen); font: inherit; font-size: var(--step-0); transition: border-color var(--dur-fast) var(--ease-out), box-shadow var(--dur-fast) var(--ease-out); }
.ace-form__input:focus { outline: none; border-color: color-mix(in oklab, var(--ion) 60%, var(--rim)); box-shadow: 0 0 0 3px color-mix(in oklab, var(--ion) 22%, transparent); }
.ace-form__input--area { resize: vertical; min-height: 96px; line-height: 1.45; }
.ace-form__check { width: 18px; height: 18px; accent-color: var(--ion); }
.ace-form__count { grid-column: 2; grid-row: 1; font-size: var(--step--1); color: var(--text-dim); font-variant-numeric: tabular-nums; }
.ace-form__hint { grid-column: 1 / -1; font-size: var(--step--1); color: var(--text-dim); }
.ace-form__note { margin: 0; font-size: var(--step--1); color: var(--text-dim); }

.ace-table-wrap { flex: 1; min-height: 0; overflow: auto; scrollbar-width: thin; scrollbar-color: var(--rim) transparent; }
.ace-table { width: 100%; border-collapse: collapse; font-size: var(--step--1); }
.ace-table th { position: sticky; top: 0; z-index: 1; padding: 0; text-align: left; font-weight: 500; background: var(--nebula); border-bottom: 1px solid var(--rim); }
.ace-table th[data-numeric="true"] { text-align: right; }
.ace-table__sort { display: inline-flex; align-items: center; justify-content: inherit; gap: 4px; width: 100%; padding: var(--space-2) var(--space-3); border: 0; background: transparent; color: var(--text-dim); font: inherit; text-align: inherit; cursor: pointer; }
.ace-table th[data-numeric="true"] .ace-table__sort { justify-content: flex-end; }
.ace-table__sort:hover, .ace-table th[aria-sort="ascending"] .ace-table__sort, .ace-table th[aria-sort="descending"] .ace-table__sort { color: var(--lumen); }
.ace-table td { padding: 7px var(--space-3); border-bottom: 1px solid color-mix(in oklab, var(--rim) 60%, transparent); overflow-wrap: anywhere; }
.ace-table td[data-numeric="true"] { text-align: right; font-family: var(--font-figure); font-variant-numeric: tabular-nums; font-size: var(--step-0); font-weight: 500; white-space: nowrap; }
.ace-table td[data-empty="true"] { color: var(--text-faint); }
.ace-table tbody tr:hover td { background: color-mix(in oklab, var(--rim) 30%, transparent); }

.ace-chart { flex: 1; min-height: 0; width: 100%; padding: var(--space-2); box-sizing: border-box; }

.ace-log { position: relative; flex: 1; min-height: 0; display: flex; flex-direction: column; }
.ace-log__scroll { flex: 1; min-height: 0; overflow: auto; padding: var(--space-3) var(--space-4); font-size: var(--step--1); line-height: 1.55; scrollbar-width: thin; scrollbar-color: var(--rim) transparent; }
.ace-log__line { display: grid; grid-template-columns: auto auto 1fr; gap: var(--space-3); align-items: baseline; }
.ace-log__time { font-family: var(--font-figure); font-variant-numeric: tabular-nums; font-weight: 500; font-size: var(--step-0); color: var(--text-faint); }
.ace-log__level { min-width: 52px; font-size: var(--step--1); color: var(--text-dim); }
.ace-log__line[data-level="warn"] .ace-log__level, .ace-log__line[data-level="warn"] .ace-log__text { color: var(--flare); }
.ace-log__line[data-level="error"] .ace-log__level, .ace-log__line[data-level="error"] .ace-log__text { color: var(--alarm); }
.ace-log__text { overflow-wrap: anywhere; white-space: pre-wrap; }
.ace-log__paused { position: absolute; right: var(--space-4); bottom: var(--space-3); padding: 4px 12px; border-radius: var(--radius-chip); border: 1px solid var(--rim); background: var(--nebula); color: var(--lumen); font: inherit; font-size: var(--step--1); cursor: pointer; }

.ace-md { font-size: var(--step-0); line-height: 1.6; overflow-wrap: anywhere; }
.ace-md > :first-child { margin-top: 0; }
.ace-md h1, .ace-md h2, .ace-md h3, .ace-md h4, .ace-md h5, .ace-md h6 { margin: 1.1em 0 0.4em; line-height: 1.25; font-weight: 600; }
.ace-md h1 { font-size: var(--step-2); }
.ace-md h2 { font-size: var(--step-1); }
.ace-md h3, .ace-md h4, .ace-md h5, .ace-md h6 { font-size: var(--step-0); }
.ace-md p { margin: 0 0 0.8em; color: color-mix(in oklab, var(--lumen) 88%, var(--void)); }
.ace-md ul, .ace-md ol { margin: 0 0 0.8em; padding-left: 1.3em; }
.ace-md li { margin: 0.2em 0; }
.ace-md li::marker { color: var(--ion); }
.ace-md code { padding: 1px 6px; border-radius: 6px; background: color-mix(in oklab, var(--rim) 60%, transparent); font-family: "Cascadia Mono", Consolas, monospace; font-size: 0.88em; }
.ace-md pre { margin: 0 0 0.8em; padding: var(--space-3); border-radius: var(--radius-control); border: 1px solid var(--rim); background: color-mix(in oklab, var(--void) 70%, transparent); overflow: auto; }
.ace-md pre code { padding: 0; background: none; }
.ace-md__link { color: var(--ion); text-decoration: underline; text-decoration-color: color-mix(in oklab, var(--ion) 40%, transparent); text-underline-offset: 3px; }
.ace-md__url { color: var(--text-faint); font-size: var(--step--1); user-select: text; }

.ace-cal { display: flex; flex-direction: column; gap: var(--space-4); }
.ace-cal__day { display: flex; flex-direction: column; gap: var(--space-2); }
.ace-cal__date { display: flex; align-items: baseline; justify-content: space-between; gap: var(--space-2); margin: 0; padding-bottom: 4px; border-bottom: 1px solid var(--rim); font-size: var(--step--1); font-weight: 560; letter-spacing: 0.04em; text-transform: uppercase; color: var(--text-dim); }
.ace-cal__day[data-today="true"] .ace-cal__date { color: var(--ion); border-bottom-color: color-mix(in oklab, var(--ion) 45%, var(--rim)); }
.ace-cal__now { font-size: var(--step--1); font-variant-numeric: tabular-nums; color: var(--signal); letter-spacing: 0; }
.ace-cal__free { margin: 0; font-size: var(--step--1); color: var(--text-faint); }
.ace-cal__entries { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
.ace-cal__entry { display: grid; grid-template-columns: auto auto 1fr; align-items: baseline; gap: var(--space-2) var(--space-3); padding: var(--space-2) 0; border-bottom: 1px solid color-mix(in oklab, var(--rim) 55%, transparent); }
.ace-cal__entry:last-child { border-bottom: 0; }
.ace-cal__entry[data-past="true"] { color: var(--text-faint); }
.ace-cal__entry[data-past="true"] .ace-cal__title { text-decoration: line-through; color: var(--text-faint); }
.ace-cal__time { min-width: 6.5ch; font-variant-numeric: tabular-nums; font-size: var(--step--1); color: var(--text-dim); }
.ace-cal__entry[data-tone]:not([data-tone="neutral"]) .ace-cal__time { color: var(--tone); }
.ace-cal__kind { display: inline-flex; align-self: center; color: var(--text-faint); }
.ace-cal__entry[data-tone]:not([data-tone="neutral"]) .ace-cal__kind { color: var(--tone); }
.ace-cal__text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.ace-cal__title { font-size: var(--step-0); overflow-wrap: anywhere; }
.ace-cal__detail { font-size: var(--step--1); color: var(--text-dim); overflow-wrap: anywhere; }

.ace-browser { display: flex; flex-direction: column; height: 100%; min-height: 0; }
.ace-browser__page { flex: 1; min-height: 0; background: color-mix(in oklab, var(--void) 80%, transparent); }
.ace-browser__bar { flex: none; display: flex; align-items: center; gap: var(--space-3); margin: 0; padding: var(--space-2) var(--space-4); border-top: 1px solid var(--rim); font-size: var(--step--1); color: var(--text-dim); }
.ace-browser__host { flex: none; color: var(--lumen); user-select: text; }
.ace-browser__note { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ace-browser__status { flex: none; margin-left: auto; color: var(--text-faint); }
.ace-browser__status[data-status="marked"] { color: var(--ion); }
.ace-browser__status[data-status="unmarked"] { color: var(--flare); }
.ace-browser__status[data-status="error"] { color: var(--alarm); }

@media (prefers-reduced-motion: reduce) {
  .ace-win, .ace-wl__chip, .ace-win__btn, .ace-win__action { transition: none; }
}
`;
