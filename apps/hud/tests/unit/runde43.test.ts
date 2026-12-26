/** Codex round 43 (HUD renderer, 2026-12-05). */
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { ApprovalGate, MAX_OPEN } from "../../src/main/approvals";
import { prettyArgs } from "../../src/renderer/src/overlay/Overlay";
import {
  MAX_APPROVALS,
  useOverlay,
} from "../../src/renderer/src/state/overlay";
import {
  collectForm,
  initialRaw,
  resetForm,
} from "../../src/renderer/src/windows/formValues";
import { COVERING } from "../../src/renderer/src/windows/renderers/BrowserView";
import type { FormData } from "../../src/renderer/src/windows/schemas";

const T0 = Date.parse("2026-12-05T12:00:00Z");
const request = (id: string) => ({
  id,
  tool: "payment.purchase",
  risk_text: "Käufe brauchen Noahs Freigabe",
  args_preview: "{}",
  target: "desktop",
  expires_at: "2026-12-05T12:05:00Z",
  nonce: "n".repeat(32),
});

describe("43.01 the approval card shows exactly the arguments the kernel gets", () => {
  it("keeps every number token as sent", () => {
    const shown = prettyArgs('{"amount":9007199254740993,"big":1e400,"z":-0}');
    expect(shown).toContain("9007199254740993");
    expect(shown).toContain("1e400");
    expect(shown).toContain("-0");
    expect(prettyArgs('{"a":1}')).toBe('{\n  "a": 1\n}');
  });

  it("leaves strings with brackets, commas and escapes untouched", () => {
    const shown = prettyArgs('{"t":"a, {b} [c] \\"d\\" :e","e":[],"o":{}}');
    expect(shown).toContain('"a, {b} [c] \\"d\\" :e"');
    expect(shown).toContain('"e": []');
    expect(shown).toContain('"o": {}');
    expect(prettyArgs("kein json")).toBe("kein json");
  });
});

describe("43.07 open approval cards are capped — the extra one is denied, never dropped silently", () => {
  it("main denies the card over the cap and tells the desktop", () => {
    const gate = new ApprovalGate(() => T0);
    const refused: unknown[] = [];
    for (let i = 0; i < MAX_OPEN; i++)
      expect(
        gate.offer(request(`apr-${i}`), (m) => (refused.push(m), true)),
      ).not.toBeNull();
    expect(
      gate.offer(request("apr-over"), (m) => (refused.push(m), true)),
    ).toBeNull();
    expect(refused).toEqual([
      {
        kind: "approval.decide",
        payload: { id: "apr-over", nonce: "n".repeat(32), decision: "denied" },
      },
    ]);
    expect(gate.offer(request("apr-0"))).not.toBeNull(); // a replay of an open card still counts
  });

  it("the renderer never mounts more than the cap", () => {
    useOverlay.setState({ approvals: [] });
    for (let i = 0; i < MAX_APPROVALS + 5; i++)
      useOverlay.getState().addApproval(request(`apr-r${i}`), T0);
    expect(useOverlay.getState().approvals).toHaveLength(MAX_APPROVALS);
    useOverlay.setState({ approvals: [] });
  });
});

describe("43.03/43.11 forms send what Noah sees", () => {
  const form = (fields: FormData["fields"]): FormData =>
    ({ title: "T", submit: "send-1", fields }) as unknown as FormData;

  it("a one-line text default loses CR/LF like the input does", () => {
    const data = form([
      { key: "name", label: "Name", kind: "text", value: "AB\nCD" },
    ] as never);
    expect(initialRaw(data.fields[0]!)).toBe("ABCD");
    resetForm("w43a", data);
    expect(collectForm("w43a", data)).toEqual({ values: { name: "ABCD" } });
  });

  it("a whitespace option is a real choice, not a blank", () => {
    const data = form([
      {
        key: "pick",
        label: "Wahl",
        kind: "select",
        options: [
          { value: " ", label: "Choice A" },
          { value: "b", label: "Choice B" },
        ],
      },
    ] as never);
    resetForm("w43b", data);
    expect(collectForm("w43b", data)).toEqual({ values: { pick: " " } });
  });
});

describe("43.05 the browser occlusion check names classes the shell really uses", () => {
  it("every selector in COVERING exists in a renderer component", () => {
    const root = join(__dirname, "../../src/renderer/src");
    const files: string[] = [];
    const walk = (dir: string) => {
      for (const name of readdirSync(dir)) {
        const path = join(dir, name);
        if (statSync(path).isDirectory()) walk(path);
        else if (path.endsWith(".tsx")) files.push(readFileSync(path, "utf-8"));
      }
    };
    walk(root);
    const source = files.join("\n");
    for (const selector of COVERING.split(",").map((s) => s.trim())) {
      const cls = selector.replace(/^\./, "");
      expect(source, cls).toMatch(
        new RegExp(`className=\\{?[\`"]${cls}[\\s\`"$]`),
      );
    }
  });
});

describe("Codex r1 follow-ups", () => {
  it("deep or huge JSON stays raw text instead of blowing up", () => {
    const deep = "[".repeat(500) + "]".repeat(500);
    expect(prettyArgs(deep)).toBe(deep);
    expect(prettyArgs('{"a":[1,{"b":[]}]}')).toBe(
      '{\n  "a": [\n    1,\n    {\n      "b": []\n    }\n  ]\n}',
    );
  });

  it("an expired card leaves the renderer at admission, so a new one still fits", () => {
    useOverlay.setState({ approvals: [] });
    for (let i = 0; i < MAX_APPROVALS; i++)
      useOverlay.getState().addApproval(request(`apr-old${i}`), T0);
    const later = Date.parse("2026-12-05T12:06:00Z"); // all eight expired
    useOverlay
      .getState()
      .addApproval({ ...request("apr-new"), expires_at: "2026-12-05T12:10:00Z" }, later);
    expect(useOverlay.getState().approvals.map((a) => a.id)).toEqual(["apr-new"]);
    useOverlay.setState({ approvals: [] });
  });
});
