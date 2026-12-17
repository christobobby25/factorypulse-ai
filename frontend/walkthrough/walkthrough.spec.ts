/**
 * The demo walkthrough (docs/demo-script.md), paced for people and recorded as video: `make walkthrough`.
 *
 * It drives the real stack exactly like the e2e tests do, but holds on each screen and shows a caption, so the
 * silent recording explains itself. Set FP_WALKTHROUGH_SHOTS to a directory to also save the README screenshots.
 */
import { execFileSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { join, resolve } from "node:path";
import { type APIRequestContext, expect, type Locator, type Page, test } from "@playwright/test";

const ORG = "acme-precision";
const BACKEND = resolve(import.meta.dirname, "../../backend");
const SHOTS = process.env.FP_WALKTHROUGH_SHOTS;
const API_DOCS = `${process.env.FP_API_URL ?? "http://localhost:8000"}/api/v1/docs`; // the web origin's CSP blocks Swagger UI's CDN
const PACE = Number(process.env.FP_WALKTHROUGH_PACE ?? 1.2); // holds scale with it; 0.2 for a quick dry run

interface DemoIncident {
  incident_id: string;
  title: string;
  asset_tag: string;
}

const hold = (page: Page, ms: number) => page.waitForTimeout(ms * PACE);

/** A caption bar at the bottom of the screen; it survives client-side navigation (it lives outside #root). */
async function caption(page: Page, text: string, ms = 4_000): Promise<void> {
  await page.evaluate((t) => {
    let el = document.getElementById("wt-caption");
    if (!el) {
      el = document.createElement("div");
      el.id = "wt-caption";
      Object.assign(el.style, {
        position: "fixed", left: "50%", bottom: "28px", transform: "translateX(-50%)", zIndex: "99999",
        maxWidth: "1100px", padding: "14px 22px", borderRadius: "10px", background: "rgba(15, 23, 42, 0.92)",
        color: "#f8fafc", font: "500 19px/1.45 system-ui, -apple-system, Segoe UI, sans-serif",
        boxShadow: "0 8px 30px rgba(0,0,0,.35)", pointerEvents: "none", transition: "opacity .25s",
      });
      document.body.appendChild(el);
    }
    el.textContent = t;
    el.style.display = t ? "block" : "none";
  }, text);
  if (ms) await hold(page, ms);
}

/** Outline the element for a moment, so the viewer sees what is about to be clicked, then click it. */
async function point(page: Page, target: Locator, ms = 900): Promise<void> {
  await target.scrollIntoViewIfNeeded();
  await target.evaluate((el) => {
    (el as HTMLElement).dataset.wtOutline = (el as HTMLElement).style.outline;
    (el as HTMLElement).style.outline = "3px solid #f59e0b";
    (el as HTMLElement).style.outlineOffset = "3px";
  });
  await hold(page, ms);
  await target.evaluate((el) => { (el as HTMLElement).style.outline = (el as HTMLElement).dataset.wtOutline ?? ""; });
  await target.click();
}

async function shot(page: Page, name: string): Promise<void> {
  if (!SHOTS) return;
  mkdirSync(SHOTS, { recursive: true });
  await caption(page, "", 0);
  await page.screenshot({ path: join(SHOTS, `${name}.png`) });
}

async function loaded(page: Page): Promise<void> {
  await expect(page.getByText("Loading…")).toHaveCount(0);
  await expect(page.getByRole("alert")).toHaveCount(0);
}

async function signIn(page: Page, role: string, label: string): Promise<void> {
  const signOut = page.getByRole("button", { name: "Sign out" });
  if (await signOut.isVisible().catch(() => false)) await point(page, signOut, 600);
  else await page.goto("/login");
  await expect(page.getByTestId(`login-${ORG}-${role}`)).toBeVisible();
  await caption(page, `Signing in as ${label}.`, 1_500);
  await point(page, page.getByTestId(`login-${ORG}-${role}`));
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
}

async function nav(page: Page, link: string): Promise<void> {
  await point(page, page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: link }).first(), 700);
  await loaded(page);
}

async function token(request: APIRequestContext, role: string): Promise<string> {
  const users = (await (await request.get("/api/v1/dev-auth/users")).json()) as { org: string; role: string; oid: string; email: string; name: string }[];
  const u = users.find((x) => x.org === ORG && x.role === role)!;
  const resp = await request.post("/api/v1/dev-auth/token", { data: { oid: u.oid, email: u.email, name: u.name } });
  expect(resp.ok()).toBeTruthy();
  return ((await resp.json()) as { access_token: string }).access_token;
}

/**
 * Start healthy telemetry (the simulator worker streams it) and wait for live state. It runs on the factory without
 * the demo line: `fp-demo` back-dates its readings and refuses to run on machines that are sending live telemetry.
 */
async function startTelemetry(request: APIRequestContext): Promise<void> {
  const headers = { Authorization: `Bearer ${await token(request, "org_admin")}` };
  const runs = (await (await request.get("/api/v1/simulator/runs", { headers, params: { limit: 5 } })).json()) as { items: { status: string }[] };
  if (!runs.items.some((r) => r.status === "QUEUED" || r.status === "RUNNING")) {
    const factories = (await (await request.get("/api/v1/factories", { headers })).json()) as { items: { id: string; code: string }[] };
    const other = factories.items.find((f) => f.code !== "JOL01")!; // JOL01 holds the demo line
    const resp = await request.post("/api/v1/simulator/runs", { headers, data: { scenario: "healthy", duration_s: 1200, factory_id: other.id } });
    expect(resp.ok(), await resp.text()).toBeTruthy();
  }
  await expect.poll(async () => {
    const g = (await (await request.get("/api/v1/twin/graph", { headers })).json()) as { nodes: { state?: unknown }[] };
    return g.nodes.filter((n) => n.state).length;
  }, { timeout: 180_000, intervals: [5_000] }).toBeGreaterThan(30);
}

function raiseIncident(): DemoIncident {
  const out = execFileSync("uv", ["run", "fp-demo", "incident", "--kind", "overheating", "--org", ORG], {
    cwd: BACKEND, encoding: "utf8", timeout: 90_000,
  });
  return JSON.parse(out.trim().split("\n").at(-1)!) as DemoIncident;
}

/** Stop the telemetry run: an organization has one active run at a time, and the e2e tests start their own. */
async function stopTelemetry(request: APIRequestContext): Promise<void> {
  const headers = { Authorization: `Bearer ${await token(request, "org_admin")}` };
  const runs = (await (await request.get("/api/v1/simulator/runs", { headers, params: { limit: 5 } })).json()) as { items: { id: string; status: string }[] };
  for (const r of runs.items.filter((x) => x.status === "QUEUED" || x.status === "RUNNING")) {
    await request.post(`/api/v1/simulator/runs/${r.id}/stop`, { headers });
  }
}

// Outside the test, so the recording (which starts with the test's page) does not open on a blank wait.
test.beforeAll(async ({ playwright }, info) => {
  const request = await playwright.request.newContext({ baseURL: info.project.use.baseURL });
  await startTelemetry(request);
  await request.dispose();
});

test.afterAll(async ({ playwright }, info) => {
  const request = await playwright.request.newContext({ baseURL: info.project.use.baseURL });
  await stopTelemetry(request);
  await request.dispose();
});

test("FactoryPulse AI walkthrough", async ({ page }) => {
  // 0:00 Sign in
  await page.goto("/login");
  await expect(page.getByTestId(`login-${ORG}-executive`)).toBeVisible();
  await caption(page, "FactoryPulse AI: a multi-tenant control tower for manufacturers. Two customer organizations, one demo identity per role (Entra ID in Azure).", 6_000);
  await shot(page, "01-sign-in");

  // 0:15 Executive dashboard
  await signIn(page, "executive", "an Executive at Acme Precision Manufacturing");
  await expect(page.getByRole("heading", { name: "Executive dashboard" })).toBeVisible();
  await loaded(page);
  await caption(page, "OEE, open incidents, quality and supply risk across every factory, from one read model.", 5_500);
  await shot(page, "02-executive-dashboard");
  await page.mouse.wheel(0, 500);
  await caption(page, "Each factory card drills down to its lines and machines.", 4_000);
  await page.mouse.wheel(0, -500);

  // 0:35 Digital twin
  await nav(page, "Digital twin");
  await expect(page.getByTestId("twin")).toBeVisible();
  await caption(page, "The digital twin: the plant as a graph, with process flow between machines and live state from telemetry.", 5_000);
  const live = page.locator('[data-testid^="twin-node-"]:not([aria-label$="no live data"])');
  await point(page, (await live.count()) > 3 ? live.nth(3) : page.locator('[data-testid^="twin-node-"]').nth(10));
  await caption(page, "Select a machine for its state and relationships. The model exports as DTDL for Azure Digital Twins.", 5_000);
  await shot(page, "03-digital-twin");

  // 0:55 A fault
  await caption(page, "Now a fault: overheating injected on a machine. Its readings go through the real stream processor and detectors…", 0);
  const demo = raiseIncident();
  await hold(page, 3_000);

  // 1:05 Live state, then the incident
  await signIn(page, "maintenance_manager", "the Maintenance Manager");
  await nav(page, "Machine monitoring");
  await caption(page, "Machine monitoring streams live state over server-sent events. Telemetry arrives through Event Hubs.", 4_500);
  const tile = page.getByTestId(`tile-${demo.asset_tag}`);
  if (await tile.isVisible().catch(() => false)) {
    await point(page, tile);
    await caption(page, `${demo.asset_tag} is running hot: its temperature is climbing faster than its normal range allows.`, 5_000);
  }
  await nav(page, "Incidents");
  await loaded(page);
  await caption(page, "…and became an incident. Rules and statistics found it; no LLM has been called yet.", 3_500);
  await point(page, page.getByRole("link", { name: demo.title }).first());
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(demo.title);
  await caption(page, `The incident groups the anomalies on ${demo.asset_tag}, with severity and the readings behind them.`, 5_500);

  // 1:25 The agent run
  const runLink = page.locator('a[href^="/agent-runs/"]').first();
  await expect(runLink).toBeVisible();
  await caption(page, "Only now does an AI agent investigate, automatically, within the organization's budget.", 3_000);
  await point(page, runLink);
  await expect(page.getByTestId("findings-summary")).toBeVisible();
  await loaded(page);
  await caption(page, "A supervisor agent hands off to the maintenance specialist. Its findings rank root-cause hypotheses, each citing evidence.", 6_500);
  await shot(page, "04-agent-run");
  await page.locator(".timeline .step").first().scrollIntoViewIfNeeded();
  await caption(page, "Every step is a typed tool call through the same authorization as the API, logged with its result, tokens and timing.", 6_500);
  await caption(page, "The findings cite those steps (T1, T2…), so a reviewer can check the evidence before deciding.", 5_000);

  // 2:05 The proposal
  const proposal = page.getByTestId("proposal-link").first();
  await caption(page, "The agent cannot act. It can only propose.", 2_500);
  await point(page, proposal);
  await expect(page.locator(".page-header [data-value=PENDING]")).toBeVisible();
  await loaded(page);
  await caption(page, "A maintenance work order, with priority and reasoning. No agent identity holds an approve permission.", 5_500);
  await caption(page, "Separation of duties: the requester, the approver and whoever started the run must all be different people.", 5_500);
  await shot(page, "05-approval");

  // 2:20 Separation of duties, as an executive sees it
  const approvalUrl = page.url();
  await signIn(page, "executive", "the Executive, to try to approve it");
  await page.goto(approvalUrl);
  await expect(page.getByTestId("cannot-decide")).toBeVisible();
  await page.getByTestId("cannot-decide").scrollIntoViewIfNeeded();
  await caption(page, "The executive can see the proposal but cannot decide it. Only roles that hold that approval permission can, and never the requester.", 6_000);
  await signIn(page, "maintenance_manager", "the Maintenance Manager again");
  await page.goto(approvalUrl);
  await expect(page.getByRole("button", { name: "Approve" })).toBeVisible();

  // 2:45 Approve → work order
  await page.getByLabel("Comment (optional)").fill("Approved: schedule the inspection this shift.");
  await point(page, page.getByRole("button", { name: "Approve" }));
  await expect(page.getByTestId("executed")).toBeVisible();
  await caption(page, "A separate executor service performs the action exactly once, using an idempotency key.", 4_500);
  await point(page, page.getByTestId("work-order-link"));
  await expect(page.getByRole("heading", { level: 1 })).toContainText(/WO-\d+/);
  await loaded(page);
  await caption(page, "The work order exists, linked back to the incident, the agent run and the approval.", 5_000);

  // 2:50 Audit log
  await signIn(page, "org_admin", "the Organization Administrator");
  await page.goto("/admin/audit");
  await expect(page.getByRole("heading", { level: 1, name: "Audit log" })).toBeVisible();
  await loaded(page);
  await caption(page, "Every step, by system, agent and user, is in a hash-chained audit log.", 4_000);
  await point(page, page.getByRole("button", { name: "Verify hash chain" }));
  await expect(page.getByTestId("chain-result")).toContainText("Chain intact");
  await caption(page, "Verification recomputes the chain: any edited or deleted event breaks it.", 5_000);
  await shot(page, "06-audit-log");

  // 3:10 AI usage
  await nav(page, "AI usage");
  await expect(page.getByTestId("usage-kpis")).toBeVisible();
  await caption(page, "Token use, estimated cost and per-organization budgets. Agents stop when a budget is spent; incidents still open.", 6_000);

  // 3:25 System monitoring
  await nav(page, "System monitoring");
  await expect(page.getByTestId("system-status")).toBeVisible();
  await caption(page, "Worker heartbeats, queue depth, dead letters with replay, and telemetry freshness. In Azure: Application Insights workbooks and alerts.", 6_500);
  await shot(page, "07-system-monitoring");

  // 3:45 API docs
  await page.goto(API_DOCS);
  await expect(page.locator(".swagger-ui")).toBeVisible();
  await caption(page, "Everything is a documented REST API, also offered to AI clients through an MCP server with the same security tests.", 5_500);
  await caption(page, "Azure deployment: Terraform, validated in CI. Benchmarks, threat model and runbooks: in the repository.", 5_500);
});
