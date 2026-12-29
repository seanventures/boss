import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./tests",
  // Results go to the run's own temporary directory, never the checkout.
  outputDir: process.env.TMPDIR ? `${process.env.TMPDIR}/pw-results` : "test-results",
  reporter: "line",
  workers: 1,
  use: { baseURL: process.env.PREVIEW_URL, headless: true },
});
