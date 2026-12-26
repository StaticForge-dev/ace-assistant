import { resolve } from "node:path";
import react from "@vitejs/plugin-react";
import { defineConfig } from "electron-vite";
import type { Plugin } from "vite";

/** The renderer CSP lives in index.html. Only the dev server needs inline scripts (React refresh preamble). */
function devCsp(): Plugin {
  return {
    name: "ace-dev-csp",
    apply: "serve",
    transformIndexHtml: (html) =>
      html.replace("script-src 'self'", "script-src 'self' 'unsafe-inline'"),
  };
}

export default defineConfig({
  main: {},
  preload: {},
  renderer: {
    resolve: { alias: { "@renderer": resolve("src/renderer/src") } },
    plugins: [react(), devCsp()],
  },
});
