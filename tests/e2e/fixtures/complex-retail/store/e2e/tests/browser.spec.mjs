import { test, expect } from "@playwright/test";

// The browser itself starts and renders inside the build sandbox (no server needed).
test("chromium launches and renders a page in the sandbox", async ({ page }) => {
  await page.setContent("<main><h1>Lumen Market</h1><button>Add to cart</button></main>");
  await expect(page.getByRole("heading", { name: "Lumen Market" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Add to cart" })).toBeEnabled();
});
