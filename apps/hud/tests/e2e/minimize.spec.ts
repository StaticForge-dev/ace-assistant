/**
 * Minimise Ace (Noah 2026-09-19): the button in the status bar (and Strg+M) sends Ace-OS to the taskbar,
 * the floating side screen hides with it, the overlay stays for subtitles and approval cards; restoring
 * brings Ace back full screen. Needs no voice server — runs next to a live `ace voice serve`.
 */
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  expect,
  test,
  type ElectronApplication,
  type Page,
} from "@playwright/test";
import { launchHud, pageFor } from "./fixtures/host";

let root: string;
let app: ElectronApplication;
let os: Page;

type Shown = { os: [boolean, boolean]; side: boolean | null; overlay: boolean };

const windowState = (): Promise<Shown> =>
  app.evaluate(({ BrowserWindow }) => {
    const all = BrowserWindow.getAllWindows();
    const byView = (v: string) =>
      all.find((w) => w.webContents.getURL().includes(`view=${v}`));
    const ace = byView("os")!;
    const side = byView("side");
    const overlay = byView("overlay")!;
    return {
      os: [ace.isMinimized(), ace.isFullScreen()] as [boolean, boolean],
      side: side ? side.isVisible() : null,
      overlay: overlay.isVisible(),
    };
  });

test.beforeAll(async () => {
  root = mkdtempSync(join(tmpdir(), "ace-hud-min-"));
  app = await launchHud(root, { side: true, overlay: true });
  os = await pageFor(app, "os");
  await expect(os.getByRole("button", { name: "Ace minimieren" })).toBeVisible({
    timeout: 20_000,
  });
  await expect.poll(async () => (await windowState()).os[1]).toBe(true);
});

test.afterAll(async () => {
  await app?.close();
  rmSync(root, { recursive: true, force: true });
});

test("the button minimises Ace-OS, hides the side screen and keeps the overlay", async () => {
  await os.getByRole("button", { name: "Ace minimieren" }).click();
  await expect.poll(async () => (await windowState()).os[0]).toBe(true);
  const state = await windowState();
  expect(state.overlay).toBe(true);
  if (state.side !== null) expect(state.side).toBe(false);
});

test("restoring (taskbar) brings Ace back full screen, an empty side screen stays away", async () => {
  await app.evaluate(({ BrowserWindow }) =>
    BrowserWindow.getAllWindows()
      .find((w) => w.webContents.getURL().includes("view=os"))!
      .restore(),
  );
  await expect
    .poll(async () => (await windowState()).os)
    .toEqual([false, true]);
  if ((await windowState()).side !== null)
    expect((await windowState()).side).toBe(false);
});

test("Strg+M minimises too", async () => {
  await os.bringToFront();
  await os.keyboard.press("Control+m");
  await expect.poll(async () => (await windowState()).os[0]).toBe(true);
  await os.evaluate(() => window.ace.restore());
  await expect
    .poll(async () => (await windowState()).os)
    .toEqual([false, true]);
});
