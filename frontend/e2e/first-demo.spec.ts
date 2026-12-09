/**
 * Milestone 3 acceptance ("first demo"):
 * overheating → incident → agent proposes a work order → Maintenance Manager approves → work order exists →
 * audit trail complete and its hash chain intact.
 */
import { execFileSync } from "node:child_process";
import { resolve } from "node:path";
import { type APIRequestContext, type Browser, expect, type Page, test } from "@playwright/test";

const ORG = "acme-precision";
const BACKEND = resolve(import.meta.dirname, "../../backend");

interface DemoIncident {
  incident_id: string;
  title: string;
  asset_tag: string;
}

/** Inject a fault on the demo line and run it through detection and correlation (`fp-demo incident`). */
function runDemo(): DemoIncident {
  const cmd = process.env.FP_DEMO_CMD?.split(" ") ?? ["uv", "run", "fp-demo", "incident", "--kind", "overheating", "--org", ORG];
  const out = execFileSync(cmd[0]!, cmd.slice(1), { cwd: BACKEND, encoding: "utf8", timeout: 90_000 });
  return JSON.parse(out.trim().split("\n").at(-1)!) as DemoIncident;
}

async function signIn(page: Page, role: string): Promise<void> {
  await page.goto("/login");
  await page.getByTestId(`login-${ORG}-${role}`).click();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
}

async function newSession(browser: Browser, role: string): Promise<Page> {
  const page = await (await browser.newContext()).newPage();
  await signIn(page, role);
  return page;
}

async function token(request: APIRequestContext, role: string): Promise<string> {
  const users = (await (await request.get("/api/v1/dev-auth/users")).json()) as { org: string; role: string; oid: string; email: string; name: string }[];
  const u = users.find((x) => x.org === ORG && x.role === role)!;
  const resp = await request.post("/api/v1/dev-auth/token", { data: { oid: u.oid, email: u.email, name: u.name } });
  expect(resp.ok()).toBeTruthy();
  return ((await resp.json()) as { access_token: string }).access_token;
}

test("overheating → agent proposal → approval → work order → audit trail", async ({ page, browser, request }) => {
  const startedAt = new Date(Date.now() - 5_000).toISOString();
  const demo = runDemo();

  // 1. The Maintenance Manager sees the incident the stream correlated.
  await signIn(page, "maintenance_manager");
  await page.goto(`/incidents/${demo.incident_id}`);
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(demo.title);

  // 2. The maintenance agent investigated it automatically; its findings cite evidence from its own trace.
  const runLink = page.locator('a[href^="/agent-runs/"]').first();
  await expect(runLink).toBeVisible({ timeout: 30_000 });
  await runLink.click();
  await expect(page.getByTestId("findings-summary")).toBeVisible({ timeout: 60_000 });
  await expect(page.locator(".timeline .step").first()).toBeVisible();
  await expect(page.locator(".findings .refs a").first()).toHaveText(/^T\d+$/);
  const proposal = page.getByTestId("proposal-link").first();
  await expect(proposal).toBeVisible();
  await proposal.click();
  await expect(page).toHaveURL(/\/approvals\/[0-9a-f-]{36}$/);
  const approvalUrl = page.url();
  await expect(page.locator(".page-header [data-value=PENDING]")).toBeVisible();

  // 3. Separation of duties, as the UI presents it: an executive can see the proposal but not decide it.
  const exec = await newSession(browser, "executive");
  await exec.goto(approvalUrl);
  await expect(exec.getByTestId("cannot-decide")).toBeVisible();
  await expect(exec.getByRole("button", { name: "Approve" })).toHaveCount(0);
  await exec.context().close();

  // 4. The Maintenance Manager approves; the executor creates the work order exactly once.
  await page.getByLabel("Comment (optional)").fill("Approved in the M3 end-to-end test.");
  await page.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByTestId("executed")).toBeVisible({ timeout: 30_000 });
  await page.getByTestId("work-order-link").click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText(/WO-\d+/);
  await expect(page.getByTestId("wo-description")).not.toBeEmpty();
  await expect(page.getByText(demo.asset_tag).first()).toBeVisible();

  // 5. The audit trail records every step, by the right kind of actor, and the hash chain verifies.
  const auth = { Authorization: `Bearer ${await token(request, "auditor")}` };
  const events: { actor_type: string; action: string }[] = [];
  let cursor: string | null = null;
  do {
    const resp = await request.get("/api/v1/audit-events", { headers: auth, params: { from: startedAt, limit: 200, ...(cursor ? { cursor } : {}) } });
    expect(resp.ok()).toBeTruthy();
    const body = (await resp.json()) as { items: typeof events; next_cursor: string | null };
    events.push(...body.items);
    cursor = body.next_cursor;
  } while (cursor);
  const seen = new Set(events.map((e) => `${e.actor_type} ${e.action}`));
  for (const expected of [
    "SYSTEM incident.open",
    "SYSTEM agent_run.create",
    "AGENT approval.request",
    "AGENT agent_run.complete",
    "USER approval.decide",
    "SYSTEM work_order.create",
    "SYSTEM approval.execute",
  ]) {
    expect(seen, `audit event ${expected}`).toContain(expected);
  }
  const verify = await request.get("/api/v1/audit-events/verify", { headers: auth });
  expect(await verify.json()).toMatchObject({ intact: true });
});
