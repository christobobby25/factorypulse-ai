import { defineConfig, devices } from "@playwright/test";

// Needs the backend running (docker compose up -d, or `make api` plus `fp-worker agent` and `fp-worker executor`).
// The Vite dev server is started here and proxies /api to FP_API_URL.
const port = Number(process.env.FP_WEB_PORT ?? 5173);

export default defineConfig({
  testDir: "e2e",
  timeout: 120_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["list"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL: process.env.FP_WEB_URL ?? `http://localhost:${port}`,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: process.env.FP_WEB_URL
    ? undefined
    : { command: "npm run dev", port, reuseExistingServer: !process.env.CI, timeout: 60_000 },
});
