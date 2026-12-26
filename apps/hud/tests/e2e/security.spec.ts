/**
 * M4 acceptance "Renderer ohne Secrets" + Electron hardening (PLAN §11), against the real built app.
 */
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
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
const TOKEN = "e2eSecretBridgeToken_7f3a9c2d4b1e";
let app: ElectronApplication;
let os: Page;

test.beforeAll(async () => {
  root = mkdtempSync(join(tmpdir(), "ace-hud-sec-"));
  mkdirSync(join(root, "data"));
  writeFileSync(join(root, "data", "hud_token"), TOKEN);
  app = await launchHud(root);
  os = await pageFor(app, "os");
});

test.afterAll(async () => {
  await app?.close();
  rmSync(root, { recursive: true, force: true });
});

test("renderer has no Node, no require, no process", async () => {
  const globals = await os.evaluate(() => ({
    require: typeof (window as unknown as { require?: unknown }).require,
    process: typeof (window as unknown as { process?: unknown }).process,
    module: typeof (window as unknown as { module?: unknown }).module,
    buffer: typeof (window as unknown as { Buffer?: unknown }).Buffer,
  }));
  expect(globals).toEqual({
    require: "undefined",
    process: "undefined",
    module: "undefined",
    buffer: "undefined",
  });
});

test("window.ace exposes exactly the narrow API and is frozen", async () => {
  const api = await os.evaluate(() => ({
    keys: Object.keys(window.ace).sort(),
    frozen: Object.isFrozen(window.ace),
    view: window.ace.view,
  }));
  expect(api.keys).toEqual([
    "brainGraph", // asks the desktop for the galaxy: no argument, main sends a fixed message
    "closeBrowser",
    "decideApproval",
    "minimize",
    "moveWindow",
    "onEvent",
    "openApp",
    "reportVoice",
    "restore",
    "setOverlayInteractive",
    "setSideOccupied",
    "showBrowser",
    "view",
    "voice",
    "windowAction",
    "windowClosed", // ends the media links of a closed window (main/media.ts)
  ]);
  const voice = await os.evaluate(() => ({
    keys: Object.keys(window.ace.voice).sort(),
    frozen: Object.isFrozen(window.ace.voice),
  }));
  expect(voice).toEqual({
    keys: ["offer", "setPrivate", "sleep", "wake"],
    frozen: true,
  });
  expect(api.frozen).toBe(true);
  expect(api.view).toBe("os");
});

test("no secrets reach the renderer: environment and storage carry no keys", async () => {
  const text = await os.evaluate(() =>
    JSON.stringify({
      html: document.documentElement.outerHTML,
      storage: { ...localStorage },
      ace: Object.keys(window.ace),
    }),
  );
  for (const pattern of [
    /sk-[A-Za-z0-9]{10,}/,
    /csk-[a-z0-9]{10,}/,
    /gsk_[A-Za-z0-9]{10,}/,
    /API_KEY/,
    /BOT_TOKEN/,
    new RegExp(TOKEN),
  ]) {
    expect(text).not.toMatch(pattern);
  }
});

test("web preferences: context isolation, sandbox, no node integration", async () => {
  const prefs = await app.evaluate(({ BrowserWindow }) =>
    BrowserWindow.getAllWindows().map((w) => {
      const p = w.webContents.getLastWebPreferences();
      return {
        contextIsolation: p?.contextIsolation,
        sandbox: p?.sandbox,
        nodeIntegration: p?.nodeIntegration,
      };
    }),
  );
  expect(prefs.length).toBeGreaterThan(0);
  for (const p of prefs)
    expect(p).toEqual({
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
    });
});

test("popups and foreign navigation are blocked", async () => {
  const opened = await os.evaluate(
    () => window.open("https://example.com") === null,
  );
  expect(opened).toBe(true);
  const before = os.url();
  await os.evaluate(() => {
    window.location.href = "https://example.com/";
  });
  await os.waitForTimeout(500);
  expect(os.url()).toBe(before);
});

test("CSP forbids inline scripts in the packaged renderer", async () => {
  const blocked = await os.evaluate(
    () =>
      new Promise<boolean>((resolveBlocked) => {
        document.addEventListener(
          "securitypolicyviolation",
          () => resolveBlocked(true),
          { once: true },
        );
        const s = document.createElement("script");
        s.textContent = "window.__inline = 1";
        document.body.appendChild(s);
        setTimeout(
          () =>
            resolveBlocked(
              !(window as unknown as { __inline?: number }).__inline,
            ),
          300,
        );
      }),
  );
  expect(blocked).toBe(true);
});
