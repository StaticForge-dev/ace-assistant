import { defineConfig } from "@playwright/test";

/** Electron end-to-end tests: they launch the BUILT app (out/), so run `pnpm test:e2e`. */
export default defineConfig({
  testDir: "tests/e2e",
  timeout: 60_000,
  workers: 1, // one Electron instance at a time: both windows open on the real monitors
  reporter: "list",
});
