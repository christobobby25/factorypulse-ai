import { defineConfig, devices } from "@playwright/test";

// Records the demo walkthrough (docs/demo-script.md) against the running container stack: `make walkthrough`.
// Not part of `make e2e`: it is paced for people (holds and captions), so it takes about four minutes.
const size = { width: 1600, height: 900 };

export default defineConfig({
  testDir: "walkthrough",
  outputDir: "walkthrough/out",
  timeout: 10 * 60_000,
  expect: { timeout: 60_000 },
  workers: 1,
  retries: 0,
  reporter: "list",
  use: {
    ...devices["Desktop Chrome"],
    baseURL: process.env.FP_WEB_URL ?? "http://localhost:8080",
    viewport: size,
    deviceScaleFactor: 1,
    video: { mode: "on", size },
    launchOptions: { slowMo: 120 },
  },
});
