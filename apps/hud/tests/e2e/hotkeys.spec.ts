/**
 * Plan audit 1.21 / 1.57: the global hotkeys of the BUILT HUD, pressed system-wide like Noah's keyboard.
 * Strg+Alt+A wakes Ace (the voice server's /api/wake), Strg+Alt+Rücktaste sets the REAL kill switch through
 * the voice server's /api/stop. Needs port 8766 free and no other Ace HUD (it would hold the hotkeys).
 */
import { spawnSync } from "node:child_process";
import { resolve } from "node:path";
import { expect, test, type ElectronApplication } from "@playwright/test";
import {
  launchHud,
  pageFor,
  portFree,
  startToolHost,
  type ToolHost,
} from "./fixtures/host";

const REPO = resolve(__dirname, "../../../..");
let host: ToolHost;
let app: ElectronApplication;

test.beforeAll(async () => {
  test.skip(!(await portFree(8766)), "port 8766 busy (voice server running)");
  host = await startToolHost();
  app = await launchHud(host.root);
  await pageFor(app, "os");
});

test.afterAll(async () => {
  await app?.close();
  await host?.close();
});

function press(...keys: string[]): void {
  const done = spawnSync(
    "uv",
    ["run", "python", resolve(__dirname, "fixtures/press_keys.py"), ...keys],
    { cwd: REPO },
  );
  expect(done.status).toBe(0);
}

type Hotkeys = { stopped: boolean; wakes: number };

test("Strg+Alt+A wakes Ace and Strg+Alt+Rücktaste sets the kill switch", async () => {
  const state = () => host.request<Hotkeys>({ hotkeys: true });
  // the bridge is up once the token file exists and main reads it: retry the chord until it lands
  await expect
    .poll(
      async () => {
        press("ctrl", "alt", "a");
        return (await state()).wakes;
      },
      { timeout: 20_000, intervals: [1000] },
    )
    .toBeGreaterThan(0);
  expect((await state()).stopped).toBe(false);
  press("ctrl", "alt", "backspace");
  await expect
    .poll(async () => (await state()).stopped, { timeout: 10_000 })
    .toBe(true);
});
