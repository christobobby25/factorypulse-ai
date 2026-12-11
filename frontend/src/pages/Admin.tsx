import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, Fragment, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { AuditEvent, ChainVerification, MetricsSummary, Role, Scenario, SimulatorRun, SystemHealth, Technician } from "../api/types";
import { useSession } from "../auth";
import { FactorySelect, Kpi, label, money, num, Pager, pct, QueryState, TrendChart, useFactories, usePagedList } from "../components/data";
import { Badge, Card, Empty, JsonBlock, PageHeader, Time } from "../components/ui";

// ---------------------------------------------------------------- RBAC

const ACTIONS: [string, string][] = [["read", "R"], ["create", "C"], ["update", "U"], ["delete", "D"], ["approve", "A"], ["execute", "X"]];

export function RolesPage() {
  const roles = useQuery({ queryKey: ["roles"], queryFn: () => api<Role[]>("/roles") });
  const [focus, setFocus] = useState("");
  const list = roles.data ?? [];
  const resources = [...new Set(list.flatMap((r) => r.permissions.map((p) => p.split(":")[0]!)))].sort();
  const letters = (role: Role, resource: string) =>
    ACTIONS.filter(([a]) => role.permissions.includes(`${resource}:${a}`)).map(([, l]) => l).join("");
  return (
    <>
      <PageHeader title="Roles and permissions" subtitle="What each role may do. Roles are defined in the permission catalog (permissions.yaml, doc 03) and granted per scope on the Users page; the API enforces them and checks scope on every request." />
      <QueryState query={roles}>
        <Card title="Roles">
          <div className="table-wrap">
            <table>
              <thead><tr><th>Role</th><th>Can be granted at</th><th className="num-cell">Permissions</th><th>Grantable here</th></tr></thead>
              <tbody>
                {list.map((r) => (
                  <tr key={r.key} className={focus === r.key ? "selected" : ""} onClick={() => setFocus(focus === r.key ? "" : r.key)} style={{ cursor: "pointer" }}>
                    <td><strong>{r.name}</strong> <span className="muted small">{r.key}</span></td>
                    <td>{r.scope_types.map((s) => label(s)).join(", ")}</td>
                    <td className="num-cell">{r.permissions.length}</td>
                    <td>{r.assignable ? "yes" : "no"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
        <Card title="Permission matrix" actions={<span className="muted small">R read · C create · U update · D delete · A approve · X execute</span>}>
          <div className="table-wrap matrix">
            <table>
              <thead>
                <tr><th>Resource</th>{list.map((r) => <th key={r.key} className={focus === r.key ? "selected" : ""} title={r.name}>{r.name.replace(/ /g, " ")}</th>)}</tr>
              </thead>
              <tbody>
                {resources.map((res) => (
                  <tr key={res}>
                    <td><code>{res}</code></td>
                    {list.map((r) => <td key={r.key} className={`cell ${focus === r.key ? "selected" : ""}`}>{letters(r, res) || <span className="muted">·</span>}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      </QueryState>
    </>
  );
}

// ---------------------------------------------------------------- audit log

export function AuditPage() {
  const [action, setAction] = useState("");
  const [outcome, setOutcome] = useState("");
  const [resourceType, setResourceType] = useState("");
  const [from, setFrom] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const events = usePagedList<AuditEvent>("/audit-events", {
    action: action || undefined, outcome: outcome || undefined, resource_type: resourceType || undefined,
    from: from ? new Date(from).toISOString() : undefined,
  }, 25);
  const verify = useMutation({ mutationFn: () => api<ChainVerification>("/audit-events/verify") });
  return (
    <>
      <PageHeader
        title="Audit log"
        subtitle="Every change, decision and denied request, in a hash chain per organization: each event includes the hash of the one before, so an edited or deleted event breaks the chain."
        actions={<button type="button" className="btn" onClick={() => verify.mutate()} disabled={verify.isPending}>{verify.isPending ? "Verifying…" : "Verify hash chain"}</button>}
      />
      {verify.data && (verify.data.intact
        ? <div className="state ok" role="status" data-testid="chain-result">Chain intact: every event's hash matches its contents and its predecessor.</div>
        : <div className="state error" role="alert" data-testid="chain-result">Chain broken at event #{verify.data.first_invalid_event_id}: it or an earlier event was altered.</div>)}
      {verify.error && <div className="state error" role="alert">{errorMessage(verify.error)}</div>}
      <div className="filters">
        <label>Action<input value={action} onChange={(e) => setAction(e.target.value.trim())} placeholder="approval.* or exact" /></label>
        <label>Outcome
          <select value={outcome} onChange={(e) => setOutcome(e.target.value)}>
            <option value="">any</option><option value="SUCCESS">success</option><option value="DENIED">denied</option><option value="ERROR">error</option>
          </select>
        </label>
        <label>Resource
          <select value={resourceType} onChange={(e) => setResourceType(e.target.value)}>
            <option value="">any</option>
            {["user", "role_assignment", "approval_request", "maintenance_work_order", "incident", "agent_run", "simulator_run", "technician", "machine", "factory", "purchase_order", "inventory_item"].map((t) => <option key={t} value={t}>{label(t)}</option>)}
          </select>
        </label>
        <label>Since<input type="date" value={from} onChange={(e) => setFrom(e.target.value)} /></label>
      </div>
      <Card>
        <QueryState query={events.query}>
          {events.items.length === 0 ? <Empty>No events match.</Empty> : (
            <div className="table-wrap">
              <table>
                <thead><tr><th>#</th><th>When</th><th>Actor</th><th>Action</th><th>Resource</th><th>Outcome</th><th /></tr></thead>
                <tbody>
                  {events.items.map((e) => (
                    <Fragment key={e.id}>
                      <tr>
                        <td className="mono">{e.id}</td>
                        <td><Time iso={e.occurred_at} /></td>
                        <td>{e.actor_name ?? label(e.actor_type)}</td>
                        <td className="mono">{e.action}</td>
                        <td>{label(e.resource_type)}{e.resource_id && <span className="muted mono"> {e.resource_id.slice(-8)}</span>}</td>
                        <td><Badge value={e.outcome} /></td>
                        <td><button type="button" className="btn small" aria-expanded={open === e.id} onClick={() => setOpen(open === e.id ? null : e.id)}>{open === e.id ? "Hide" : "Details"}</button></td>
                      </tr>
                      {open === e.id && (
                        <tr className="detail-row"><td colSpan={7}>
                          <JsonBlock value={{ details: e.details, request_id: e.request_id, actor_id: e.actor_id, hash: e.hash }} />
                        </td></tr>
                      )}
                    </Fragment>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <Pager page={events.page} next={events.next} prev={events.prev} busy={events.query.isFetching} />
        </QueryState>
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- technicians

export function TechniciansPage() {
  const { can } = useSession();
  const qc = useQueryClient();
  const [factory, setFactory] = useState("");
  const [onlyAvailable, setOnlyAvailable] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [skills, setSkills] = useState("");
  const factories = useFactories();
  const techs = useQuery({
    queryKey: ["technicians", factory, onlyAvailable],
    queryFn: () => api<Technician[]>("/technicians", { params: { factory_id: factory || undefined, available: onlyAvailable ? true : undefined } }),
  });
  const update = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Record<string, unknown> }) => api<Technician>(`/technicians/${id}`, { method: "PATCH", body }),
    onSuccess: () => { setEditing(null); void qc.invalidateQueries({ queryKey: ["technicians"] }); },
  });
  const editable = can("technician:update");
  const factoryCode = (id: string) => factories.data?.items.find((f) => f.id === id)?.code ?? "";
  return (
    <>
      <PageHeader title="Technicians" subtitle="Who can be assigned maintenance work: availability, shift and skills. Changes are audited." />
      <div className="filters">
        <FactorySelect value={factory} onChange={setFactory} />
        <label className="checkbox"><input type="checkbox" checked={onlyAvailable} onChange={(e) => setOnlyAvailable(e.target.checked)} /> Available only</label>
      </div>
      <Card>
        <QueryState query={techs}>
          {(techs.data ?? []).length === 0 ? <Empty>No technicians in this scope.</Empty> : (
            <div className="table-wrap">
              <table>
                <thead><tr><th>Name</th><th>Factory</th><th>Shift</th><th>Skills</th><th>Available</th></tr></thead>
                <tbody>
                  {techs.data!.map((t) => (
                    <tr key={t.id}>
                      <td>{t.name}</td>
                      <td>{factoryCode(t.factory_id)}</td>
                      <td>{editable ? (
                        <select aria-label={`Shift of ${t.name}`} value={t.shift} disabled={update.isPending} onChange={(e) => update.mutate({ id: t.id, body: { shift: e.target.value } })}>
                          {["DAY", "SWING", "NIGHT"].map((s) => <option key={s} value={s}>{label(s)}</option>)}
                        </select>
                      ) : label(t.shift)}</td>
                      <td>
                        {editing === t.id ? (
                          <form className="inline-form" onSubmit={(e: FormEvent) => { e.preventDefault(); update.mutate({ id: t.id, body: { skills: skills.split(",").map((s) => s.trim()).filter(Boolean) } }); }}>
                            <input aria-label={`Skills of ${t.name}`} value={skills} onChange={(e) => setSkills(e.target.value)} placeholder="CNC, HYDRAULICS" />
                            <button type="submit" className="btn small primary">Save</button>
                            <button type="button" className="btn small" onClick={() => setEditing(null)}>Cancel</button>
                          </form>
                        ) : (
                          <>{t.skills.map(label).join(", ") || "—"}{editable && <button type="button" className="btn small link" onClick={() => { setEditing(t.id); setSkills(t.skills.join(", ")); }}>edit</button>}</>
                        )}
                      </td>
                      <td>{editable ? (
                        <label className="checkbox"><input type="checkbox" aria-label={`${t.name} available`} checked={t.available} disabled={update.isPending} onChange={(e) => update.mutate({ id: t.id, body: { available: e.target.checked } })} /> {t.available ? "yes" : "no"}</label>
                      ) : t.available ? "yes" : "no"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </QueryState>
        {update.error && <div className="state error" role="alert">{errorMessage(update.error)}</div>}
      </Card>
    </>
  );
}

// ---------------------------------------------------------------- simulator

const ACTIVE = ["QUEUED", "RUNNING", "STOPPING"];
const duration = (s: number) => (s >= 3600 ? `${(s / 3600).toFixed(s % 3600 ? 1 : 0)} h` : s < 60 ? `${s} s` : `${Math.round(s / 60)} min`);

export function SimulatorPage() {
  const { can } = useSession();
  const qc = useQueryClient();
  const scenarios = useQuery({ queryKey: ["scenarios"], queryFn: () => api<Scenario[]>("/simulator/scenarios") });
  const runs = usePagedList<SimulatorRun>("/simulator/runs", {}, 10);
  const active = runs.page === 1 ? runs.items.find((r) => ACTIVE.includes(r.status)) : undefined;
  // Poll while a run is active; otherwise the list only changes when someone starts one.
  const live = useQuery({
    queryKey: ["sim-run", active?.id],
    queryFn: () => api<SimulatorRun>(`/simulator/runs/${active!.id}`),
    enabled: !!active,
    refetchInterval: (q) => (q.state.data && !ACTIVE.includes(q.state.data.status) ? false : 3000),
  });
  const current = live.data ?? active;
  // When the polled run finishes, refresh the list so the page stops treating it as active.
  const finished = live.data && !ACTIVE.includes(live.data.status) ? live.data.id : null;
  useEffect(() => { if (finished) void qc.invalidateQueries({ queryKey: ["/simulator/runs"] }); }, [finished, qc]);
  const [form, setForm] = useState({ scenario: "overheating", factory_id: "", minutes: 30, seed: 42, line_limit: "" });
  const start = useMutation({
    mutationFn: () => api<SimulatorRun>("/simulator/runs", {
      method: "POST",
      body: { scenario: form.scenario, factory_id: form.factory_id || null, duration_s: form.minutes * 60, seed: form.seed, line_limit: form.line_limit ? Number(form.line_limit) : null },
    }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["/simulator/runs"] }),
  });
  const stop = useMutation({
    mutationFn: (id: string) => api<SimulatorRun>(`/simulator/runs/${id}/stop`, { method: "POST" }),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ["/simulator/runs"] }); void qc.invalidateQueries({ queryKey: ["sim-run"] }); },
  });
  const chosen = scenarios.data?.find((s) => s.key === form.scenario);
  const executable = can("simulator:execute");
  return (
    <>
      <PageHeader title="Telemetry simulator" subtitle="Stream synthetic machine telemetry in real time through the same pipeline as real gateways, to demonstrate detection, incidents and agents. One run at a time per organization." />
      <div className="grid-2">
        <Card title="Current run">
          {current && ACTIVE.includes(current.status) ? <RunProgress run={current} onStop={executable ? () => stop.mutate(current.id) : undefined} stopping={stop.isPending} />
            : current ? <RunProgress run={current} /> : <Empty>No run in progress.</Empty>}
          {stop.error && <div className="state error" role="alert">{errorMessage(stop.error)}</div>}
        </Card>
        {executable ? (
          <Card title="Start a run">
            <QueryState query={scenarios}>
              <form className="stack" onSubmit={(e) => { e.preventDefault(); start.mutate(); }}>
                <label>Scenario
                  <select value={form.scenario} onChange={(e) => { const s = scenarios.data?.find((x) => x.key === e.target.value); setForm({ ...form, scenario: e.target.value, minutes: s ? Math.ceil(s.suggested_duration_s / 60) : form.minutes }); }}>
                    {scenarios.data?.map((s) => <option key={s.key} value={s.key}>{s.name}</option>)}
                  </select>
                </label>
                {chosen && <p className="muted small">{chosen.description}</p>}
                <FactorySelect value={form.factory_id} onChange={(v) => setForm({ ...form, factory_id: v })} allLabel="every factory" />
                <div className="filters">
                  <label>Duration (minutes)<input type="number" min={1} max={1440} required value={form.minutes} onChange={(e) => setForm({ ...form, minutes: Number(e.target.value) })} /></label>
                  <label>Lines (max)<input type="number" min={1} max={100} placeholder="all" value={form.line_limit} onChange={(e) => setForm({ ...form, line_limit: e.target.value })} /></label>
                  <label>Seed<input type="number" min={0} value={form.seed} onChange={(e) => setForm({ ...form, seed: Number(e.target.value) })} /></label>
                </div>
                {start.error && <div className="state error" role="alert">{errorMessage(start.error)}</div>}
                <button type="submit" className="btn primary" disabled={start.isPending || !!active}>{active ? "A run is in progress" : "Start run"}</button>
                <p className="muted small">Runs are real time and start within a minute (the simulator worker picks them up). The same seed gives the same telemetry and the same faulty machines.</p>
              </form>
            </QueryState>
          </Card>
        ) : (
          <Card title="Scenarios"><p className="muted">Your role can watch runs but not start them.</p>
            <ul className="findings">{scenarios.data?.map((s) => <li key={s.key}><strong>{s.name}</strong>: {s.description}</li>)}</ul>
          </Card>
        )}
      </div>
      <Card title="History">
        <QueryState query={runs.query}>
          {runs.items.length === 0 ? <Empty>No runs yet.</Empty> : (
            <div className="table-wrap">
              <table>
                <thead><tr><th>Requested</th><th>Scenario</th><th>Scope</th><th>Status</th><th className="num-cell">Machines</th><th className="num-cell">Messages</th><th>Ran</th><th>By</th></tr></thead>
                <tbody>
                  {runs.items.map((r) => (
                    <tr key={r.id}>
                      <td><Time iso={r.queued_at} /></td>
                      <td>{label(r.scenario)} <span className="muted small">seed {r.seed}</span></td>
                      <td>{r.factory_code ?? "all factories"}{r.line_limit ? ` · ${r.line_limit} line${r.line_limit > 1 ? "s" : ""}` : ""}</td>
                      <td><Badge value={r.status} title={r.error ?? undefined} /></td>
                      <td className="num-cell">{num(r.machines)}</td>
                      <td className="num-cell">{num(r.messages_sent)}</td>
                      <td>{duration(r.simulated_s)} of {duration(r.duration_s)}</td>
                      <td>{r.requested_by_name ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <Pager page={runs.page} next={runs.next} prev={runs.prev} busy={runs.query.isFetching} />
        </QueryState>
      </Card>
    </>
  );
}

function RunProgress({ run, onStop, stopping }: { run: SimulatorRun; onStop?: () => void; stopping?: boolean }) {
  const share = run.duration_s ? Math.min(1, run.simulated_s / run.duration_s) : 0;
  return (
    <div className="stack" data-testid="sim-current">
      <div><strong>{label(run.scenario)}</strong> · {run.factory_code ?? "all factories"} · <Badge value={run.status} /></div>
      <div className="progress" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(share * 100)} aria-label="Run progress">
        <span style={{ width: `${share * 100}%` }} />
      </div>
      <div className="muted small">
        {run.status === "QUEUED" ? "Waiting for the simulator worker…" : `${duration(run.simulated_s)} of ${duration(run.duration_s)} · ${num(run.machines)} machines · ${num(run.messages_sent)} messages`}
        {run.heartbeat_at && <> · updated <Time iso={run.heartbeat_at} /></>}
      </div>
      {run.error && <div className="state error">{run.error}</div>}
      {onStop && <button type="button" className="btn danger" onClick={onStop} disabled={stopping || run.status === "STOPPING"}>{run.status === "STOPPING" ? "Stopping…" : "Stop run"}</button>}
      {ACTIVE.includes(run.status) && <Link to="/monitoring">Watch the machines →</Link>}
    </div>
  );
}

// ---------------------------------------------------------------- system monitoring

const TONE: Record<string, "ok" | "warn" | "critical" | undefined> = { ok: "ok", up: "ok", degraded: "warn", stale: "warn", idle: undefined, down: "critical", not_seen: "critical" };

export function SystemPage() {
  const [hours, setHours] = useState(24);
  const health = useQuery({ queryKey: ["system-health"], queryFn: () => api<SystemHealth>("/system/health"), refetchInterval: 15_000 });
  const metrics = useQuery({ queryKey: ["system-metrics", hours], queryFn: () => api<MetricsSummary>("/system/metrics/summary", { params: { hours } }), refetchInterval: 60_000 });
  const h = health.data;
  const m = metrics.data;
  const hourLabel = (iso: string) => new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  return (
    <>
      <PageHeader title="System monitoring" subtitle="Whether the platform is processing your data: workers, queues, telemetry freshness and agents. Shared services are shown by name only; everything else is your organization's own."
        actions={<label>Activity over
          <select value={hours} onChange={(e) => setHours(Number(e.target.value))}>
            {[6, 24, 72, 168].map((x) => <option key={x} value={x}>{x < 48 ? `last ${x} h` : `last ${x / 24} days`}</option>)}
          </select>
        </label>} />
      <QueryState query={health}>
        {h && (
          <>
            <div className={`banner status-${h.status}`} role="status" data-testid="system-status">
              <strong>{h.status === "ok" ? "All systems normal" : h.status === "degraded" ? "Degraded" : h.status === "down" ? "Down" : "Idle"}</strong>
              <span className="muted"> · checked <Time iso={h.checked_at} /> · database {h.database_ms} ms · bus: {h.event_bus} · time series: {h.timeseries_backend}</span>
            </div>
            <div className="kpis">
              {h.components.map((c) => <Kpi key={c.name} title={c.name} value={label(c.status)} hint={c.detail} tone={TONE[c.status]} />)}
            </div>
            <div className="grid-halves">
              <Card title="Workers">
                <table>
                  <thead><tr><th>Worker</th><th>Status</th><th className="num-cell">Instances</th><th>Last seen</th></tr></thead>
                  <tbody>{h.workers.map((w) => (
                    <tr key={w.worker}><td>{w.worker}</td><td><Badge value={w.status.toUpperCase()} /></td><td className="num-cell">{w.instances}</td><td>{w.last_seen_at ? <Time iso={w.last_seen_at} /> : "—"}</td></tr>
                  ))}</tbody>
                </table>
              </Card>
              <Card title="Telemetry and agents">
                <div className="kpis">
                  <Kpi title="Machines reporting" value={`${h.pipeline.reporting} / ${h.pipeline.machines}`} hint="in the last 5 min" />
                  <Kpi title="Newest reading" value={h.pipeline.freshness_s == null ? "—" : `${Math.round(h.pipeline.freshness_s)} s`} hint={h.pipeline.last_observed_at ? "applied to machine state" : "no telemetry yet"} tone={h.pipeline.freshness_s != null && h.pipeline.freshness_s > 120 ? "warn" : undefined} />
                  <Kpi title="Agent runs (24 h)" value={h.agents.runs_24h} hint={`${h.agents.failed_24h} failed${h.agents.failure_rate != null ? ` (${pct(h.agents.failure_rate, 0)})` : ""}`} tone={h.agents.failure_rate != null && h.agents.failure_rate > 0.2 ? "warn" : undefined} />
                  <Kpi title="Agent runs queued" value={h.agents.queued} hint={h.agents.oldest_queued_s ? `oldest ${Math.round(h.agents.oldest_queued_s)} s` : undefined} />
                </div>
              </Card>
            </div>
            <div className="grid-halves">
              <Card title="Queues">
                {h.queues === null ? <p className="muted">Azure Service Bus holds the queues in this deployment; see Azure Monitor.</p> : h.queues.length === 0 ? <Empty>No messages for your organization yet.</Empty> : (
                  <table>
                    <thead><tr><th>Queue</th><th className="num-cell">Waiting</th><th className="num-cell">Oldest</th><th className="num-cell">Done (1 h)</th><th className="num-cell">Dead</th></tr></thead>
                    <tbody>{h.queues.map((q) => (
                      <tr key={q.queue}><td className="mono">{q.queue}</td><td className="num-cell">{q.pending}</td><td className="num-cell">{q.oldest_pending_s ? `${Math.round(q.oldest_pending_s)} s` : "—"}</td><td className="num-cell">{q.done_last_hour}</td><td className="num-cell">{q.dead ? <strong className="critical-text">{q.dead}</strong> : 0}</td></tr>
                    ))}</tbody>
                  </table>
                )}
              </Card>
              <Card title="Dead letters" actions={<span className="muted small">replay and triage: M9</span>}>
                {h.dead_letters.length === 0 ? <Empty>None.</Empty> : (
                  <table>
                    <thead><tr><th>Queue</th><th>Type</th><th className="num-cell">Tries</th><th>Error</th><th>When</th></tr></thead>
                    <tbody>{h.dead_letters.map((d) => (
                      <tr key={d.seq}><td className="mono">{d.queue}</td><td className="mono small">{d.type}</td><td className="num-cell">{d.attempts}</td><td className="small">{d.last_error ?? "—"}</td><td><Time iso={d.created_at} /></td></tr>
                    ))}</tbody>
                  </table>
                )}
              </Card>
            </div>
          </>
        )}
      </QueryState>
      <QueryState query={metrics}>
        {m && (
          <>
            <div className="kpis">
              <Kpi title="Sensor readings" value={num(m.readings)} />
              <Kpi title="Anomalies" value={num(m.anomalies)} />
              <Kpi title="Incidents" value={num(m.incidents_opened)} hint={`${m.incidents_resolved} resolved`} />
              <Kpi title="Agent runs" value={num(m.agent_runs)} hint={`${m.agent_failures} failed · ${num(m.agent_tokens)} tokens · ${money(m.agent_cost_usd)}`} />
              <Kpi title="Approvals" value={num(m.approvals_decided)} hint={`decided · ${m.approvals_requested} requested · ${m.actions_executed} executed`} />
              <Kpi title="Audit events" value={num(m.audit_events)} hint={`${m.denied_requests} denied requests`} tone={m.denied_requests > 0 ? "warn" : undefined} />
            </div>
            <div className="grid-halves">
              <Card title="Sensor readings per hour"><TrendChart series={[{ name: "Readings", points: m.hourly.map((p) => ({ label: hourLabel(p.hour), value: p.readings })) }]} /></Card>
              <Card title="Events per hour">
                <TrendChart series={[
                  { name: "Anomalies", points: m.hourly.map((p) => ({ label: hourLabel(p.hour), value: p.anomalies })) },
                  { name: "Incidents", points: m.hourly.map((p) => ({ label: hourLabel(p.hour), value: p.incidents })) },
                  { name: "Agent runs", points: m.hourly.map((p) => ({ label: hourLabel(p.hour), value: p.agent_runs })) },
                  { name: "Approvals decided", points: m.hourly.map((p) => ({ label: hourLabel(p.hour), value: p.approvals_decided })) },
                ]} />
              </Card>
            </div>
          </>
        )}
      </QueryState>
    </>
  );
}
