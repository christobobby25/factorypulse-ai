/**
 * Milestone 8 acceptance: administration flows run end to end against the real API: role grant and
 * revoke, audit hash-chain verification, the telemetry simulator, system monitoring, technician
 * availability, and an Administration menu that follows permissions.
 *
 * The simulator run targets Lansing (LAN02), never the Joliet demo line, so first-demo.spec.ts (which
 * refuses to start while the demo line has recent telemetry) still runs straight after this file.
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

test("org admin grants a role, then removes it", async ({ page }) => {
  page.on("dialog", (d) => void d.accept());
  await signIn(page, "org_admin");
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Users", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Users" })).toBeVisible();
  await page.getByLabel("Search").fill("data.analyst@");
  await page.getByRole("link", { name: /Data Analyst/ }).first().click();
  await expect(page.getByRole("heading", { name: "Role assignments" })).toBeVisible();
  await expectLoaded(page);

  const assignments = page.locator(".card", { has: page.getByRole("heading", { name: "Role assignments" }) });
  const auditorRows = assignments.locator("tbody tr", { hasText: "Auditor" });
  await expect(auditorRows).toHaveCount(0);

  await page.getByLabel("Role").selectOption({ label: "Auditor" });
  await page.getByLabel("Scope").selectOption("ORG");
  await page.getByRole("button", { name: "Grant role" }).click();
  await expect(auditorRows).toHaveCount(1);

  await auditorRows.getByRole("button", { name: "Remove" }).click();
  await expect(auditorRows).toHaveCount(0);
});

test("audit log: hash chain verifies and filters by action prefix", async ({ page }) => {
  await signIn(page, "org_admin");
  await page.goto("/admin/audit");
  await expect(page.getByRole("heading", { level: 1, name: "Audit log" })).toBeVisible();
  await page.getByRole("button", { name: "Verify hash chain" }).click();
  await expect(page.getByTestId("chain-result")).toContainText("Chain intact");

  await page.getByLabel("Action").fill("role_assignment.*");
  await expectLoaded(page);
  // The break-glass sessions card (M9) has its own table on this page.
  const rows = page.getByTestId("audit-events").locator("tbody tr");
  await expect(rows.first()).toContainText("role_assignment.");
  await rows.first().getByRole("button", { name: "Details" }).click();
  await expect(page.locator(".detail-row")).toBeVisible();
});

test("simulator: start a short run on another factory, watch it, stop it", async ({ page }) => {
  await signIn(page, "org_admin");
  await page.goto("/admin/simulator");
  await expect(page.getByRole("heading", { level: 1, name: "Telemetry simulator" })).toBeVisible();
  await expectLoaded(page);
  const start = page.getByRole("button", { name: "Start run" });
  await expect(start, "another simulator run is active: wait for it to finish").toBeEnabled();

  await page.getByLabel("Scenario").selectOption("healthy");
  await page.getByRole("combobox", { name: /^Factory/ }).selectOption({ label: "LAN02 — Lansing Plant" });
  await page.getByLabel("Duration (minutes)").fill("1");
  await page.getByLabel("Lines (max)").fill("1");
  await start.click();

  const current = page.getByTestId("sim-current");
  await expect(current).toContainText("LAN02");
  await expect(page.getByRole("button", { name: "A run is in progress" })).toBeDisabled();
  await current.getByRole("button", { name: "Stop run" }).click();
  await expect(current).toHaveCount(0, { timeout: 30_000 });
  await expect(page.getByRole("button", { name: "Start run" })).toBeEnabled();
  const latest = page.locator(".card", { has: page.getByRole("heading", { name: "History" }) }).locator("tbody tr").first();
  await expect(latest).toContainText("LAN02");
  await expect(latest).toContainText(/stopped/i);
});

test("system monitoring shows platform status and workers", async ({ page }) => {
  await signIn(page, "org_admin");
  await page.goto("/admin/system");
  await expect(page.getByRole("heading", { level: 1, name: "System monitoring" })).toBeVisible();
  await expect(page.getByTestId("system-status")).toBeVisible();
  await expectLoaded(page);
  const workers = page.locator(".card", { has: page.getByRole("heading", { name: "Workers" }) });
  for (const w of ["stream-processor", "agent", "executor", "simulator"]) {
    await expect(workers.locator("tbody tr", { hasText: new RegExp(`^${w}`) })).toHaveCount(1);
  }
  await expect(page.getByText("Sensor readings per hour")).toBeVisible();
});

test("maintenance manager toggles a technician's availability", async ({ page }) => {
  await signIn(page, "maintenance_manager");
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Technicians" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Technicians" })).toBeVisible();
  await expectLoaded(page);
  const box = page.getByRole("checkbox", { name: / available$/ }).first();
  const before = await box.isChecked();
  await box.click();
  await expect(box).toBeChecked({ checked: !before });
  await expect(box).toBeEnabled();
  await box.click();
  await expect(box).toBeChecked({ checked: before });
});

test("executive sees no Administration menu", async ({ page }) => {
  await signIn(page, "executive");
  const nav = page.getByRole("navigation", { name: "Main" });
  await expect(nav.getByText("Administration")).toHaveCount(0);
  await expect(nav.getByRole("link", { name: "Audit log" })).toHaveCount(0);
});

test("auditor sees audit and monitoring, but cannot run the simulator or add users", async ({ page }) => {
  await signIn(page, "auditor");
  const nav = page.getByRole("navigation", { name: "Main" });
  await expect(nav.getByText("Administration")).toBeVisible();
  await expect(nav.getByRole("link", { name: "Audit log" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "System monitoring" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "Simulator" })).toHaveCount(0);
  await page.goto("/admin/users");
  await expectLoaded(page);
  await expect(page.getByRole("button", { name: "Add user" })).toHaveCount(0);
});
