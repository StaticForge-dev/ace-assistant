/**
 * Starts fixtures/tool_host.py (real desktop kernel + HUD bridge on 127.0.0.1:8766, token in a temp ACE_ROOT)
 * and the built HUD pointed at that ACE_ROOT.
 */
import {
  spawn,
  spawnSync,
  type ChildProcessWithoutNullStreams,
} from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";
import {
  _electron as electron,
  type ElectronApplication,
} from "@playwright/test";

const REPO = resolve(__dirname, "../../../../..");

export function portFree(port: number): Promise<boolean> {
  return new Promise((done) => {
    const probe = createServer()
      .once("error", () => done(false))
      .once("listening", () => probe.close(() => done(true)))
      .listen(port, "127.0.0.1");
  });
}

export interface ToolHost {
  root: string;
  request<T = Record<string, unknown>>(
    message: Record<string, unknown>,
  ): Promise<T>;
  close(): Promise<void>;
}

export async function startToolHost(): Promise<ToolHost> {
  const root = mkdtempSync(join(tmpdir(), "ace-hud-e2e-"));
  const child: ChildProcessWithoutNullStreams = spawn(
    "uv",
    ["run", "python", resolve(__dirname, "tool_host.py")],
    { cwd: REPO, env: { ...process.env, ACE_ROOT: root } },
  );
  child.stderr.on("data", (d) => process.stderr.write(d));
  const outputs: string[] = [];
  const waiters: ((line: string) => void)[] = [];
  createInterface({ input: child.stdout }).on("line", (line) => {
    const waiter = waiters.shift();
    if (waiter) waiter(line);
    else outputs.push(line);
  });
  const nextLine = (): Promise<string> => {
    const ready = outputs.shift();
    if (ready !== undefined) return Promise.resolve(ready);
    return new Promise((done) => waiters.push(done));
  };
  // requests are answered strictly in order: serialize them
  let chain: Promise<unknown> = Promise.resolve();
  const first = await nextLine();
  if (first !== "ready") throw new Error(`tool host did not start: ${first}`);
  return {
    root,
    request(message) {
      const run = chain.then(async () => {
        child.stdin.write(`${JSON.stringify(message)}\n`);
        return JSON.parse(await nextLine());
      });
      chain = run.catch(() => undefined);
      return run;
    },
    async close() {
      // EOF ends the host's read loop. Killing `uv` alone leaves its python child running on Windows, which
      // keeps the SQLite files in `root` open (EPERM on removal): wait for the exit, else end the whole tree.
      const exited = new Promise<void>((done) => {
        if (child.exitCode !== null || child.signalCode !== null) done();
        else child.once("exit", () => done());
      });
      child.stdin.end();
      const timedOut = await Promise.race([
        exited.then(() => false),
        new Promise<boolean>((done) => setTimeout(() => done(true), 10_000)),
      ]);
      if (timedOut && child.pid !== undefined) {
        spawnSync("taskkill", ["/pid", String(child.pid), "/T", "/F"]);
        await exited;
      }
      rmSync(root, {
        recursive: true,
        force: true,
        maxRetries: 20,
        retryDelay: 250,
      });
    },
  };
}

export interface HudScreens {
  /** transparent overlay above the main screen */
  overlay?: boolean;
  /** window surface on the second monitor — off by default, so tests stay off Noah's portrait screen */
  side?: boolean;
}

export function launchHud(
  root: string,
  screens: HudScreens = {},
): Promise<ElectronApplication> {
  return electron.launch({
    args: [resolve(__dirname, "../../../out/main/index.js")],
    env: {
      ...process.env,
      ACE_NO_OVERLAY: screens.overlay ? "" : "1",
      ACE_NO_SIDE: screens.side ? "" : "1",
      ACE_USER_DATA: join(root, "hud-profile"), // never Noah’s real HUD profile
      ELECTRON_RENDERER_URL: "",
      ACE_REPO_ROOT: root,
    },
  });
}

/** The page of one screen; Electron creates them in order, so wait for the one we mean. */
export async function pageFor(
  app: ElectronApplication,
  view: "os" | "side" | "overlay",
  timeoutMs = 20_000,
): Promise<Page> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const page = app.windows().find((p) => p.url().includes(`view=${view}`));
    if (page) {
      await page.waitForLoadState("domcontentloaded");
      return page;
    }
    if (Date.now() > deadline) throw new Error(`no ${view} window`);
    await new Promise((r) => setTimeout(r, 100));
  }
}
