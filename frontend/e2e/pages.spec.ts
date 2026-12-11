/**
 * Milestone 7 acceptance: every core page loads from the real API (no error state), with filters,
 * pagination and drill-down working; navigation follows permissions; the layout works on a phone.
 */
import { expect, type Page, test } from "@playwright/test";

const ORG = "acme-precision";

async function signIn(page: Page, role: string): Promise<void> {
  await page.goto("/login");
  await page.getByTestId(`login-${ORG}-${role}`).click();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
}

async function expectLoaded(page: Page): Promise<void> {
  await expect(page.getByText("Loading…")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
}

test("executive tours every core page", async ({ page }) => {
  await signIn(page, "executive");
  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByRole("heading", { name: "Executive dashboard" })).toBeVisible();
  await expect(page.getByTestId("kpis").getByText("OEE", { exact: true })).toBeVisible();
  await expectLoaded(page);

  const pages: [string, string][] = [
    ["Production lines", "Production lines"],
    ["Digital twin", "Digital twin"],
    ["Predictive maintenance", "Predictive maintenance"],
    ["Quality", "Quality"],
    ["Supply chain", "Supply chain"],
    ["Inventory", "Inventory"],
  ];
  for (const [link, heading] of pages) {
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: link, exact: true }).click();
    await expect(page.getByRole("heading", { level: 1, name: heading })).toBeVisible();
    await expectLoaded(page);
  }
});

test("drill down: factory → line → machine, with trend granularity", async ({ page }) => {
  await signIn(page, "executive");
  await page.locator("table a[href^='/factories/']").first().click();
  await expect(page).toHaveURL(/\/factories\/[0-9a-f-]{36}$/);
  await expectLoaded(page);
  await page.goto("/lines");
  await page.locator("table a[href^='/lines/']").first().click();
  await expect(page.getByText("Machines (live, 24 h)")).toBeVisible();
  for (const g of ["hour", "day", "shift"]) {
    await page.getByRole("tab", { name: g }).click();
    await expectLoaded(page);
  }
  await expect(page.locator(".chart path.series-0")).toBeVisible();
});

test("search, filter and paginate", async ({ page }) => {
  await signIn(page, "executive");
  await page.goto("/supply-chain");
  await page.getByLabel("Search").fill("zzz-no-such-supplier");
  await expect(page.getByText(/No supplier/i)).toBeVisible();
  await page.getByLabel("Search").fill("SUP-001");
  await expect(page.locator("table").first().locator("tbody tr")).toHaveCount(1);

  await page.goto("/quality");
  await expectLoaded(page);
  const pager = page.getByRole("navigation", { name: "Pagination" }).first();
  await expect(pager.getByText("Page 1")).toBeVisible();
  if (await pager.getByRole("button", { name: "Next →" }).isEnabled()) {
    await pager.getByRole("button", { name: "Next →" }).click();
    await expect(pager.getByText("Page 2")).toBeVisible();
    await pager.getByRole("button", { name: "← Previous" }).click();
    await expect(pager.getByText("Page 1")).toBeVisible();
  }
});

test("digital twin: select a machine, see its process links; DTDL export downloads", async ({ page }) => {
  await signIn(page, "executive");
  await page.goto("/twin");
  await expect(page.getByTestId("twin")).toBeVisible();
  await page.locator("[data-testid^='twin-node-']").first().click();
  await expect(page.getByRole("heading", { name: "Process links" })).toBeVisible();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export DTDL" }).click();
  expect((await download).suggestedFilename()).toMatch(/\.dtdl\.json$/);
});

test("navigation follows permissions", async ({ page }) => {
  await signIn(page, "supply_chain_manager");
  const nav = page.getByRole("navigation", { name: "Main" });
  await expect(nav.getByRole("link", { name: "Supply chain" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "Machine monitoring" })).toHaveCount(0);
  await expect(nav.getByRole("link", { name: "Predictive maintenance" })).toHaveCount(0);
});

test("phone layout: menu toggles the navigation", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/login");
  await page.getByTestId(`login-${ORG}-executive`).click();
  await expect(page.getByRole("heading", { name: "Executive dashboard" })).toBeVisible();
  const nav = page.getByRole("navigation", { name: "Main" });
  await expect(nav).toBeHidden();
  await page.getByRole("button", { name: "Menu" }).click();
  await expect(nav).toBeVisible();
  await nav.getByRole("link", { name: "Quality" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Quality" })).toBeVisible();
  await expect(nav).toBeHidden();
});
