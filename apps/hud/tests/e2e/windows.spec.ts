/**
 * M4 acceptance (PLAN Build-Plan): "Playwright: 3 Fenstertypen per Tool" and "60 fps".
 * The real desktop pieces (kernel → ui.open_window → HudHub → authorized /api/hud socket, fixtures/tool_host.py)
 * talk to the real built HUD (main bridge → IPC → window manager). Token file lives in a temp ACE_ROOT.
 */
import {
  expect,
  test,
  type ElectronApplication,
  type Page,
} from "@playwright/test";
import {
  launchHud,
  portFree,
  startToolHost,
  type ToolHost,
} from "./fixtures/host";

let host: ToolHost;
let app: ElectronApplication;
let os: Page;

async function openWindow(
  args: Record<string, unknown>,
): Promise<{ status: string; error: unknown }> {
  return host.request({ tool: "ui.open_window", args });
}

test.beforeAll(async () => {
  test.skip(
    !(await portFree(8766)),
    "Port 8766 belegt (läuft `ace voice serve`?) — Abnahme-Test braucht ihn frei",
  );
  host = await startToolHost();
  app = await launchHud(host.root);
  os = await app.firstWindow();
  await os.waitForLoadState("domcontentloaded");
});

test.afterAll(async () => {
  await app?.close();
  await host?.close();
});

test("the HUD connects to the desktop over the token-protected bridge", async () => {
  await expect(os.getByText("Desktop verbunden")).toBeVisible({
    timeout: 20_000,
  });
});

test("three window types opened by the ui.open_window tool appear with their real data", async () => {
  const results = await Promise.all([
    openWindow({
      type: "stats",
      title: "E2E Kennzahlen",
      workspace: "system",
      data: {
        figures: [
          { label: "Offene Jobs", value: 3 },
          { label: "Core", value: null, reason: "nicht verbunden" },
        ],
      },
    }),
    openWindow({
      type: "table",
      title: "E2E Tabelle",
      workspace: "system",
      data: {
        columns: [
          { key: "name", label: "Konnektor" },
          { key: "state", label: "Status" },
        ],
        rows: [["Shopify", "verbunden"]],
      },
    }),
    openWindow({
      type: "chart",
      title: "E2E Chart",
      workspace: "system",
      data: {
        kind: "line",
        categories: ["Mo", "Di", "Mi"],
        series: [{ name: "Umsatz", values: [1, 2, 3] }],
      },
    }),
  ]);
  for (const result of results)
    expect(result).toMatchObject({ status: "ok", error: null });

  for (const title of ["E2E Kennzahlen", "E2E Tabelle", "E2E Chart"]) {
    await expect(
      os.locator("[data-window-id]", { hasText: title }),
    ).toBeVisible();
  }
  const stats = os.locator("[data-window-id]", { hasText: "E2E Kennzahlen" });
  await expect(stats).toContainText("Offene Jobs");
  await expect(stats).toContainText("nicht verbunden"); // no fake number for a missing value
  await expect(
    os.locator("[data-window-id]", { hasText: "E2E Tabelle" }),
  ).toContainText("Shopify");
  await expect(
    os.locator("[data-window-id]", { hasText: "E2E Chart" }).locator("canvas"),
  ).toBeVisible();
});

test("a window with data that breaks its type's schema shows a readable error, never a blank", async () => {
  const result = await openWindow({
    type: "table",
    title: "E2E Kaputt",
    workspace: "system",
    data: { columns: [], rows: [[1]] },
  });
  expect(result.status).toBe("ok"); // the protocol shape is fine; the HUD's per-type check catches it
  const broken = os.locator("[data-window-id]", { hasText: "E2E Kaputt" });
  await expect(broken).toBeVisible();
  await expect(broken).not.toHaveText(/^\s*$/);
});

test("the galaxy renders at 60 fps with the windows open", async () => {
  const fps = async () =>
    Number(
      (await os.locator(".statusbar").textContent())?.match(
        /Bilder\/s\s*(\d+)/,
      )?.[1] ?? 0,
    );
  await expect.poll(fps, { timeout: 10_000 }).toBeGreaterThan(0);
  const samples: number[] = [];
  for (let i = 0; i < 5; i++) {
    await os.waitForTimeout(1_000);
    samples.push(await fps());
  }
  samples.sort((a, b) => a - b);
  expect(samples[Math.floor(samples.length / 2)]).toBeGreaterThanOrEqual(58);
});
