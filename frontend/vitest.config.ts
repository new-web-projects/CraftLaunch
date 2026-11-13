import path from "node:path";

import { defineConfig } from "vitest/config";

// Component tests run in jsdom; `@/` resolves the same way tsconfig.json's
// "paths" does. Only *.test.ts(x) under src/ are collected — the Next.js
// app itself is built by `next build`, not by this.
export default defineConfig({
  resolve: {
    alias: { "@": path.resolve(__dirname, "src") },
  },
  esbuild: { jsx: "automatic" },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
  },
});