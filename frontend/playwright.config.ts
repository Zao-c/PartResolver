import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  timeout: 100000,
  workers: 1,
  use: {
    baseURL: process.env.PR_FRONTEND_URL || "http://127.0.0.1:5173",
    channel: process.env.CI ? undefined : "chrome",
    viewport: { width: 1440, height: 900 },
    trace: "retain-on-failure",
  },
});
