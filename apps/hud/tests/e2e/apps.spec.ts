/**
 * M4 standard apps + "keine Platzhalter": dock buttons ask the real desktop (fixtures/tool_host.py), which
 * answers with windows built from real data — doctor checklist, job queue, audit log.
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
import { APPS } from "../../src/shared/apps";

let host: ToolHost;
let app: ElectronApplication;
let os: Page;

test.beforeAll(async () => {
  test.skip(
    !(await portFree(8766)),
    "Port 8766 belegt (läuft `ace voice serve`?) — Abnahme-Test braucht ihn frei",
  );
  host = await startToolHost();
  app = await launchHud(host.root);
  os = await app.firstWindow();
  await os.waitForLoadState("domcontentloaded");
  await expect(os.getByText("Desktop verbunden")).toBeVisible({
    timeout: 20_000,
  });
});

test.afterAll(async () => {
  await app?.close();
  await host?.close();
});

const dock = (id: string) => os.locator(`.dock__app[data-app="${id}"]`);
const win = (id: string) => os.locator(`[data-window-id="${id}"]`);

test("the dock offers only apps that exist, enabled while the desktop is connected", async () => {
  await expect(os.locator(".dock__app")).toHaveCount(APPS.length);
  for (const { id } of APPS) await expect(dock(id)).toBeEnabled();
});

test("two docks, left and right, never over the status bar, workspaces, voice bar or toasts", async () => {
  await expect(os.locator(".dock--left")).toBeVisible();
  await expect(os.locator(".dock--right")).toBeVisible();
  // the docks slide in after the core ignited — measure once they stand still
  await expect(os.locator(".dock--right.is-in")).toBeVisible();
  await os.waitForTimeout(800);
  const box = async (sel: string) => {
    const b = await os.locator(sel).first().boundingBox();
    expect(b, sel).not.toBeNull();
    return b!;
  };
  const overlap = (
    a: { x: number; y: number; width: number; height: number },
    b: { x: number; y: number; width: number; height: number },
  ) =>
    a.x < b.x + b.width &&
    b.x < a.x + a.width &&
    a.y < b.y + b.height &&
    b.y < a.y + a.height;
  const others = [".statusbar", ".workspaces", ".voicebar", ".os__windows"];
  for (const side of [".dock--left", ".dock--right"]) {
    const d = await box(side);
    for (const other of others)
      expect(overlap(d, await box(other)), `${side} vs ${other}`).toBe(false);
  }
  await os.screenshot({ path: "test-results/docks.png" });
});

test("Jobs: the real queue — honest empty state", async () => {
  await dock("jobs").click();
  await expect(win("app-jobs")).toBeVisible();
  await expect(win("app-jobs")).toContainText(
    "Keine Jobs in der Warteschlange.",
  );
  await expect(dock("jobs")).toHaveAttribute("data-open", "true");
});

test("Audit: what Ace just did shows up, from the hash-chained log", async () => {
  const reply = await host.request<{ status: string }>({
    tool: "payment.purchase",
    args: { item: "E2E Audit", euro: 1 },
  });
  expect(reply.status).toBe("needs_approval");
  await dock("audit").click();
  await expect(win("app-audit")).toContainText(
    "approval.requested · payment.purchase",
  );
});

test("Einrichtung: doctor checklist with verbunden/fehlt and hints", async () => {
  await dock("setup").click();
  const setup = win("app-setup");
  await expect(setup).toBeVisible({ timeout: 30_000 }); // doctor asks every CLI for its version
  await expect(setup).toContainText("Werkzeuge");
  await expect(setup).toContainText(/fehlt|verbunden|da/);
});

test("reopening an app refreshes its window instead of stacking copies", async () => {
  await dock("jobs").click();
  await os.waitForTimeout(500);
  await expect(win("app-jobs")).toHaveCount(1);
});

test("the command palette opens apps too", async () => {
  await win("app-jobs")
    .getByRole("button", { name: /schließen/ })
    .click();
  await expect(win("app-jobs")).toHaveCount(0);
  await os.keyboard.press("Control+K");
  await os.keyboard.type("App Jobs");
  await os.keyboard.press("Enter");
  await expect(win("app-jobs")).toBeVisible();
});

test("the Aktualisieren button asks the desktop and the window shows the new data", async () => {
  await dock("jobs").click();
  await expect(win("app-jobs")).toContainText(
    "Keine Jobs in der Warteschlange.",
  );
  await host.request({
    enqueue: { agent: "producer", goal: "E2E Clip schneiden" },
  });
  await win("app-jobs").getByRole("button", { name: "Aktualisieren" }).click();
  await expect(win("app-jobs")).toContainText("E2E Clip schneiden");
  await expect(win("app-jobs")).toContainText("producer");
});

test("the background is Noah's Brain as a galaxy — no preview panels any more", async () => {
  await expect(os.locator(".overview__panel")).toHaveCount(0);
  const galaxy = os.getByTestId("brain-core");
  await expect(galaxy).toHaveAttribute("data-nodes", /^\d+$/, {
    timeout: 20_000,
  });
  await os.screenshot({ path: "test-results/galaxy.png" });
});
