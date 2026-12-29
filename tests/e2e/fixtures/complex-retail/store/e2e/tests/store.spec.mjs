import { test, expect } from "@playwright/test";

// The storefront against a running preview (PREVIEW_URL); skipped when there is none.
test("the storefront lists the seeded catalogue", async ({ page }) => {
  test.skip(!process.env.PREVIEW_URL, "no PREVIEW_URL");
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Lumen Market" })).toBeVisible();
  await expect(page.locator('[data-sku="LMN-001"]')).toContainText("Lumen Desk Lamp");
});
