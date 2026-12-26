import { defineConfig } from "vitest/config";

/** Unit tests only. tests/e2e belongs to Playwright (`pnpm test:e2e`), which launches the built Electron app. */
export default defineConfig({
  test: {
    include: ["src/**/*.test.{ts,tsx}", "tests/unit/**/*.test.{ts,tsx}"],
    exclude: ["tests/e2e/**", "node_modules/**", "out/**"],
    passWithNoTests: true,
  },
});
