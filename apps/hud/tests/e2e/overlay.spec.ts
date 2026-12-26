/**
 * M4 acceptance (PLAN Build-Plan): "Overlay passiv/interaktiv" — plus the whole approval card path:
 * real kernel policy (payment.purchase = ask) → HudApprovals → bridge → main keeps the nonce → overlay card →
 * click → main → desktop ApprovalStore → exactly the approved call runs once → toast.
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
let overlay: Page;

/** Every setIgnoreMouseEvents(ignore) the main process makes on the overlay window from now on. */
async function spyClickThrough(): Promise<void> {
  await app.evaluate(({ BrowserWindow }) => {
    const win = BrowserWindow.getAllWindows().find((w) =>
      w.webContents.getURL().includes("view=overlay"),
    );
    if (!win) throw new Error("no overlay window");
    const g = globalThis as unknown as { __ignore: boolean[] };
    g.__ignore = [];
    const original = win.setIgnoreMouseEvents.bind(win);
    win.setIgnoreMouseEvents = (ignore, options) => {
      g.__ignore.push(ignore);
      original(ignore, options);
    };
  });
}

const clickThrough = () =>
  app.evaluate(
    () => (globalThis as unknown as { __ignore: boolean[] }).__ignore,
  );

async function requestPurchase(item: string): Promise<string> {
  const reply = await host.request<{ status: string; approval_id: string }>({
    tool: "payment.purchase",
    args: { item, euro: 30 },
  });
  expect(reply.status).toBe("needs_approval");
  return reply.approval_id;
}

/** A card's entry animation is over (motion leaves no transform behind). */
async function settled(card: ReturnType<Page["locator"]>): Promise<void> {
  await expect
    .poll(() => card.evaluate((el) => getComputedStyle(el).transform))
    .toBe("none");
}

test.beforeAll(async () => {
  test.skip(
    !(await portFree(8766)),
    "Port 8766 belegt (läuft `ace voice serve`?) — Abnahme-Test braucht ihn frei",
  );
  host = await startToolHost();
  app = await launchHud(host.root, { overlay: true });
  const deadline = Date.now() + 20_000;
  while (Date.now() < deadline) {
    const found = app.windows().find((p) => p.url().includes("view=overlay"));
    if (found) {
      overlay = found;
      break;
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  expect(overlay).toBeDefined();
  await overlay.waitForLoadState("domcontentloaded");
  await spyClickThrough();
  // wait until the bridge is up: a broadcast reaches one HUD connection
  await expect
    .poll(
      async () =>
        (
          await host.request<{ sent: number }>({
            broadcast: { kind: "noop", payload: null },
          })
        ).sent,
      { timeout: 20_000 },
    )
    .toBeGreaterThan(0);
});

test.afterAll(async () => {
  await app?.close();
  await host?.close();
});

test("passive overlay: transparent, subtitles and toasts without taking clicks", async () => {
  const background = await overlay.evaluate(
    () => getComputedStyle(document.body).backgroundColor,
  );
  expect(background).toBe("rgba(0, 0, 0, 0)");
  const say = (text: string) =>
    host.request({
      broadcast: { kind: "voice", payload: { type: "transcript", text } },
    });
  await say("Noch aus?");
  await overlay.waitForTimeout(400);
  await expect(overlay.locator(".ov-subtitle")).toHaveCount(0);
  // switched on in Ace-OS → the overlay (another window) follows
  const os = await pageFor(app, "os");
  await os.getByRole("button", { name: "Untertitel aus" }).click();
  await say("Wie spät ist es?");
  await expect(overlay.locator(".ov-subtitles")).toContainText(
    "Wie spät ist es?",
  );
  await os.getByRole("button", { name: "Untertitel an" }).click();
  await host.request({
    broadcast: { kind: "toast", payload: { tone: "live", text: "E2E Toast" } },
  });
  await expect(overlay.getByText("E2E Toast")).toBeVisible();
  expect(await clickThrough()).toEqual([]); // nothing made the overlay interactive
});

test("approval card: interactive only while hovered, approve runs the bound call exactly once", async () => {
  const id = await requestPurchase("E2E Mikro");
  const card = overlay.locator(`[data-approval-id="${id}"]`);
  await expect(card).toBeVisible();
  await expect(card).toContainText("E2E Mikro"); // full arguments on the card
  const renderedNonce = await overlay.evaluate(() =>
    JSON.stringify(document.body.innerHTML).match(/[0-9a-f]{32}/),
  );
  expect(renderedNonce).toBeNull(); // the nonce never reaches the page

  await card.hover();
  await expect.poll(clickThrough).toContain(false); // interactive while over the card

  const approve = card.getByRole("button", { name: "Freigeben" });
  await expect(approve).toBeEnabled(); // armed after a moment
  await approve.click();
  await expect(card).toHaveCount(0);
  await expect(overlay.getByText("Ausgeführt: payment.purchase")).toBeVisible();
  const { bought } = await host.request<{ bought: unknown[] }>({
    bought: true,
  });
  expect(bought).toEqual([{ item: "E2E Mikro", euro: 30 }]);

  await overlay.mouse.move(5, 5); // pointer away: clicks go back to the apps below
  await expect.poll(async () => (await clickThrough()).at(-1)).toBe(true);
});

test("denied card runs nothing", async () => {
  const id = await requestPurchase("E2E Abgelehnt");
  const card = overlay.locator(`[data-approval-id="${id}"]`);
  await card.hover();
  await card.getByRole("button", { name: "Ablehnen" }).click();
  await expect(card).toHaveCount(0);
  await expect(
    overlay.getByText("Abgelehnt — nichts ausgeführt."),
  ).toBeVisible();
  const { bought } = await host.request<{ bought: { item: string }[] }>({
    bought: true,
  });
  expect(bought.map((b) => b.item)).not.toContain("E2E Abgelehnt");
  await overlay.mouse.move(5, 5);
});

test("a card that leaves under a resting pointer gives the clicks back; a new one under it takes them", async () => {
  const first = await requestPurchase("E2E Ruhig");
  const card = overlay.locator(`[data-approval-id="${first}"]`);
  await settled(card); // like a person: point at the card once it has arrived
  await card.hover();
  await expect.poll(async () => (await clickThrough()).at(-1)).toBe(false);
  await card.getByRole("button", { name: "Ablehnen" }).click(); // the pointer stays where it is
  await expect(card).toHaveCount(0);
  await expect.poll(async () => (await clickThrough()).at(-1)).toBe(true);

  const next = await requestPurchase("E2E Darunter"); // appears where the pointer rests
  const again = overlay.locator(`[data-approval-id="${next}"]`);
  await expect(again).toBeVisible();
  await settled(again);
  const box = await again.boundingBox();
  if (!box) throw new Error("card has no box");
  await overlay.mouse.move(box.x + box.width / 2, box.y + 12); // a small move over the new card
  await expect.poll(async () => (await clickThrough()).at(-1)).toBe(false);
  await again.getByRole("button", { name: "Ablehnen" }).click();
  await expect(again).toHaveCount(0);
  await expect.poll(async () => (await clickThrough()).at(-1)).toBe(true);
  await overlay.mouse.move(5, 5);
});

test("the card's head drags the card; the text below it does not (plan-audit 1.44)", async () => {
  const id = await requestPurchase("E2E Verschieben");
  const card = overlay.locator(`[data-approval-id="${id}"]`);
  await settled(card);
  const head = card.locator(".ov-card__head");
  const before = await card.boundingBox();
  const grip = await head.boundingBox();
  if (!before || !grip) throw new Error("card has no box");
  await overlay.mouse.move(grip.x + grip.width / 2, grip.y + grip.height / 2);
  await overlay.mouse.down();
  await overlay.mouse.move(
    grip.x + grip.width / 2 - 120,
    grip.y + grip.height / 2 + 80,
    { steps: 8 },
  );
  await overlay.mouse.up();
  await expect
    .poll(async () => {
      const after = await card.boundingBox();
      return after ? Math.round(after.x - before.x) : 0;
    })
    .toBeLessThan(-60); // moved left with the pointer
  const moved = await card.boundingBox();
  const text = card.locator(".ov-card__risk");
  const body = await text.boundingBox();
  if (!moved || !body) throw new Error("card has no box");
  await overlay.mouse.move(body.x + 10, body.y + body.height / 2);
  await overlay.mouse.down();
  await overlay.mouse.move(body.x + 150, body.y + body.height / 2, {
    steps: 6,
  });
  await overlay.mouse.up();
  const still = await card.boundingBox();
  expect(Math.abs((still?.x ?? 0) - moved.x)).toBeLessThan(3); // only the head drags
  await card.getByRole("button", { name: "Ablehnen" }).click();
  await expect(card).toHaveCount(0);
  await overlay.mouse.move(5, 5);
});
