import { defineConfig } from "vitest/config";
import { fileURLToPath } from "node:url";
export default defineConfig({
  resolve: { alias: { "@": fileURLToPath(new URL(".", import.meta.url)) } },
  test: {
    environment: "jsdom",
    setupFiles: ["./tests/workbench-setup.ts"],
    include: ["**/*.test.{ts,tsx}"],
    testTimeout: 15000,
  },
});
