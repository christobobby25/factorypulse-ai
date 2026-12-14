/**
 * Milestone 9 acceptance: notifications reach the right people and lead to the item, break-glass access is
 * read-only, visible to the customer and ends on demand, the AI usage page shows real runs, the dead-letter card
 * is there for triage, and every page carries the security headers.
 *
 * Nothing here sends telemetry, so first-demo.spec.ts (which needs a quiet demo line) can still run after it.
 */
import { type APIRequestContext, expect, type Page, test } from "@playwright/test";

const ORG = "acme-precision";
const PLATFORM = "factorypulse-platform";

interface DemoUser { org: string; role: string; oid: string; email: string; name: string }

async function signIn(page: Page, role: string, org = ORG): Promise<void> {
  await page.goto("/login");
  await page.getByTestId(`login-${org}-${role}`).first().click();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
}

async function token(request: APIRequestContext, role: string, org = ORG): Promise<string> {
  const users = (await (await request.get("/api/v1/dev-auth/users")).json()) as DemoUser[];
  const u = users.find((x) => x.org === org && x.role === role)!;
  const resp = await request.post("/api/v1/dev-auth/token", { data: { oid: u.oid, email: u.email, name: u.name } });
  expect(resp.ok()).toBeTruthy();
  return ((await resp.json()) as { access_token: string }).access_token;
}

test("the app shell and API carry the security headers", async ({ request }) => {
  const shell = await request.get("/dashboard");
  test.skip(!(shell.headers()["server"] ?? "").includes("nginx"), "headers are set by nginx; the Vite dev server has none");
  for (const path of ["/", "/dashboard", "/config.js", "/api/v1/me"]) {
    const h = (await request.get(path)).headers();
    expect(h["content-security-policy"], path).toContain("frame-ancestors 'none'");
    expect(h["x-frame-options"], path).toBe("DENY");
    expect(h["x-content-type-options"], path).toBe("nosniff");
    expect(h["strict-transport-security"], path).toContain("max-age=");
    expect(h["referrer-policy"], path).toBe("no-referrer");
  }
});

test("an approval request notifies the approver, and the bell leads to it", async ({ page, request }) => {
  const mgr = { Authorization: `Bearer ${await token(request, "maintenance_manager")}` };
  const machines = (await (await request.get("/api/v1/machines", { headers: mgr, params: { limit: 1 } })).json()) as { items: { id: string }[] };
  const machine = machines.items[0];
  if (!machine) throw new Error("no machine visible to the maintenance manager");
  const title = `E2E notification check ${Date.now()}`;
  const created = await request.post("/api/v1/approvals", {
    headers: mgr,
    data: {
      action_type: "MAINTENANCE_WORK_ORDER",
      payload: { machine_id: machine.id, priority: "P4", title, description: "Playwright M9" },
      justification: "End-to-end notification test",
    },
  });
  expect(created.status()).toBe(201);
  const approval = (await created.json()) as { id: string };
  try {
    await signIn(page, "plant_manager");
    const bell = page.getByTestId("notification-bell");
    // The correlator worker's notifications consumer writes the row; the bell polls every 30 s.
    await expect(async () => {
      await page.reload();
      await bell.click();
      await expect(page.getByRole("region", { name: "Notifications" }).getByText(title)).toBeVisible({ timeout: 2_000 });
    }).toPass({ timeout: 60_000 });
    await page.getByRole("region", { name: "Notifications" }).getByText(title).click();
    await expect(page).toHaveURL(new RegExp(`/approvals/${approval.id}$`));
    await expect(page.getByRole("heading", { level: 1 })).toContainText(title);
  } finally {
    const etag = (await request.get(`/api/v1/approvals/${approval.id}`, { headers: mgr })).headers()["etag"] ?? "";
    await request.post(`/api/v1/approvals/${approval.id}/cancel`, { headers: { ...mgr, "If-Match": etag } });
  }
});

test("break-glass: read-only, visible to the customer, ended from the banner", async ({ page, browser, request }) => {
  const ticket = `E2E-${Date.now()}`;
  const platform = { Authorization: `Bearer ${await token(request, "platform_admin", PLATFORM)}` };
  // Close any session a previous run left open (one per admin and organization).
  for (const s of (await (await request.get("/api/v1/platform/break-glass", { headers: platform })).json()) as { id: string; active: boolean }[]) {
    if (s.active) await request.post(`/api/v1/break-glass-sessions/${s.id}/end`, { headers: platform });
  }

  await signIn(page, "platform_admin", PLATFORM);
  await expect(page).toHaveURL(/\/platform\/break-glass$/);
  const form = page.getByTestId("break-glass-form");
  await form.getByRole("combobox", { name: /^Organization/ }).selectOption({ label: "Acme Precision Manufacturing" });
  await form.getByLabel(/Reason/).fill("End-to-end test of the break-glass procedure (read-only look)");
  await form.getByLabel("Ticket").fill(ticket);
  await form.getByLabel("Duration").selectOption({ label: "15 min" });
  await form.getByRole("button", { name: "Open break-glass session" }).click();

  const row = page.getByTestId("break-glass-sessions").locator("tr", { hasText: ticket });
  await row.getByRole("button", { name: "Act in organization" }).click();
  const banner = page.getByTestId("break-glass-banner");
  await expect(banner).toContainText("read-only access to Acme Precision Manufacturing");
  await expect(page.getByRole("heading", { level: 1, name: "Audit log" })).toBeVisible();
  // Read-only: the Auditor grants show; nothing that writes does.
  const nav = page.getByRole("navigation", { name: "Main" });
  await expect(nav.getByRole("link", { name: "Audit log" })).toBeVisible();
  await expect(nav.getByRole("link", { name: "Simulator" })).toHaveCount(0);
  await expect(page.getByTestId("tenant-break-glass").locator("tr", { hasText: ticket })).toContainText(/active/i);

  // The customer's admin was told and can see the session, in a separate browser session.
  const admin = await (await browser.newContext()).newPage();
  await signIn(admin, "org_admin");
  await admin.getByTestId("notification-bell").click();
  await expect(admin.getByRole("region", { name: "Notifications" }).getByText(/Break-glass access opened/).first()).toBeVisible();
  await admin.keyboard.press("Escape");
  await admin.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Audit log" }).click();
  await expect(admin.getByTestId("tenant-break-glass").locator("tr", { hasText: ticket })).toContainText(/active/i);

  await banner.getByRole("button", { name: "End session" }).click();
  await expect(page).toHaveURL(/\/platform\/break-glass$/);
  await expect(page.getByTestId("break-glass-banner")).toHaveCount(0);
  await expect(page.getByTestId("break-glass-sessions").locator("tr", { hasText: ticket })).toContainText(/ended/i);

  await admin.reload();
  await expect(admin.getByTestId("tenant-break-glass").locator("tr", { hasText: ticket })).toContainText(/ended/i);
  await admin.getByLabel("Action").fill("break_glass.*");
  await expect(admin.locator("tbody tr", { hasText: "break_glass.access" }).first()).toBeVisible();
  await expect(admin.locator("tbody tr", { hasText: "break_glass.end" }).first()).toBeVisible();
  await admin.context().close();
});

test("AI usage shows runs, tokens and the organization budget", async ({ page }) => {
  await signIn(page, "org_admin");
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "AI usage" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "AI usage" })).toBeVisible();
  const kpis = page.getByTestId("usage-kpis");
  await expect(kpis.getByText("Agent runs")).toBeVisible();
  await expect(kpis.getByText("Tokens", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Organization budget" })).toBeVisible();
  await expect(page.getByRole("progressbar", { name: "Tokens today (UTC)" })).toBeVisible();
});

test("system monitoring has dead-letter triage; auditors cannot act on it", async ({ page }) => {
  await signIn(page, "auditor");
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "System monitoring" }).click();
  const card = page.locator(".card", { has: page.getByRole("heading", { name: "Dead letters" }) });
  await expect(card).toBeVisible();
  await expect(card.getByText(/None: every message was delivered|Service Bus/).or(card.getByTestId("dead-letters"))).toBeVisible();
  await expect(card.getByRole("button", { name: "Replay" })).toHaveCount(0);
});
