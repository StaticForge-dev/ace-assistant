/**
 * Noah's desk (2026-09-17): Ace-OS lives on his MAIN screen; the second monitor is a pure window surface.
 * Default is always the main screen — a window only goes to the side when Noah asked for it ("links").
 */
import {
  expect,
  test,
  type ElectronApplication,
  type Page,
} from "@playwright/test";
import {
  launchHud,
  pageFor,
  portFree,
  startToolHost,
  type ToolHost,
} from "./fixtures/host";

let host: ToolHost;
let app: ElectronApplication;
let os: Page;
let side: Page | null = null;

const openWindow = (args: Record<string, unknown>) =>
  host.request<{ status: string }>({ tool: "ui.open_window", args });

test.beforeAll(async () => {
  test.skip(
    !(await portFree(8766)),
    "Port 8766 belegt (läuft `ace voice serve`?) — Abnahme-Test braucht ihn frei",
  );
  host = await startToolHost();
  app = await launchHud(host.root, { side: true });
  os = await pageFor(app, "os");
  await expect(os.getByText("Desktop verbunden")).toBeVisible({
    timeout: 20_000,
  });
  side = await pageFor(app, "side").catch(() => null); // one monitor: no side screen
});

test.afterAll(async () => {
  await app?.close();
  await host?.close();
});

test("Ace-OS sits on the main screen, the side surface on the other one", async () => {
  const layout = await app.evaluate(({ BrowserWindow, screen }) => {
    const primary = screen.getPrimaryDisplay();
    const find = (view: string) =>
      BrowserWindow.getAllWindows().find((w) =>
        w.webContents.getURL().includes(`view=${view}`),
      );
    const on = (win?: Electron.BrowserWindow) => {
      if (!win) return null;
      const b = win.getBounds();
      return screen.getDisplayNearestPoint({
        x: b.x + Math.floor(b.width / 2),
        y: b.y + Math.floor(b.height / 2),
      }).id;
    };
    return {
      primaryId: primary.id,
      displays: screen.getAllDisplays().length,
      os: on(find("os")),
      side: on(find("side")),
    };
  });
  expect(layout.os).toBe(layout.primaryId);
  if (layout.displays > 1) expect(layout.side).not.toBe(layout.primaryId);
});

test("without a word about screens the window stays on the main screen", async () => {
  expect(
    await openWindow({
      type: "markdown",
      title: "E2E Haupt",
      workspace: "system",
      data: { text: "Hauptschirm" },
    }),
  ).toMatchObject({ status: "ok" });
  await expect(
    os.locator("[data-window-id]", { hasText: "E2E Haupt" }),
  ).toBeVisible();
  if (side)
    await expect(
      side.locator("[data-window-id]", { hasText: "E2E Haupt" }),
    ).toHaveCount(0);
});

test('"links" puts the window on the second screen, not on the main one', async () => {
  test.skip(side === null, "nur ein Monitor an diesem Rechner");
  expect(
    await openWindow({
      type: "markdown",
      title: "E2E Links",
      workspace: "system",
      screen: "links",
      data: { text: "Nebenschirm" },
    }),
  ).toMatchObject({ status: "ok" });
  await expect(
    side!.locator("[data-window-id]", { hasText: "E2E Links" }),
  ).toBeVisible();
  await expect(
    os.locator("[data-window-id]", { hasText: "E2E Links" }),
  ).toHaveCount(0);
});

test("the side screen shows windows only — no core, no dock, no status bar", async () => {
  test.skip(side === null, "nur ein Monitor an diesem Rechner");
  expect(
    await side!
      .locator(".dock, .statusbar, [data-testid=particle-core]")
      .count(),
  ).toBe(0);
  await expect(side!.locator(".side__windows")).toBeVisible();
});

test("the side screen floats above Noah's own apps until he lets Ace take it over", async () => {
  test.skip(side === null, "nur ein Monitor an diesem Rechner");
  const ignored = () =>
    app.evaluate(({ BrowserWindow }) => {
      const win = BrowserWindow.getAllWindows().find((w) =>
        w.webContents.getURL().includes("view=side"),
      );
      return {
        transparent: win?.isAlwaysOnTop(),
        focusable: win?.isFocusable(),
      };
    });
  const ground = () =>
    side!.evaluate(() => {
      const main = document.querySelector("main");
      return main
        ? getComputedStyle(main).background +
            getComputedStyle(document.body).backgroundColor
        : "";
    });
  const painted = (css: string) =>
    css.includes("gradient") || /rgba?\((?!0, 0, 0(, 0)?\))/.test(css);
  expect(painted(await ground())).toBe(false);
  expect(
    await side!.evaluate(() => document.querySelector("main")?.className),
  ).toContain("side--float");
  expect(await ignored()).toEqual({ transparent: true, focusable: false });

  // Ace asks first; only then does it take the screen (tool ui.side_screen)
  expect(
    await host.request<{ status: string }>({
      tool: "ui.side_screen",
      args: { mode: "voll" },
    }),
  ).toMatchObject({ status: "ok" });
  await expect(side!.locator("main.side--full")).toBeVisible();
  expect(painted(await ground())).toBe(true); // now Ace paints the ground
  await expect.poll(async () => (await ignored()).focusable).toBe(true);

  await host.request({ tool: "ui.side_screen", args: { mode: "schweben" } });
  await expect(side!.locator("main.side--float")).toBeVisible();
  await expect.poll(async () => (await ignored()).focusable).toBe(false);
});
