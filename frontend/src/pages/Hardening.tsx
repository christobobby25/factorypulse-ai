import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, Fragment, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { AgentUsage, BreakGlassSession, DeadLetter, DeadLetterDetail, Organization, Page } from "../api/types";
import { useSession } from "../auth";
import { BarList, Kpi, label, money, num, pct, QueryState, TrendChart } from "../components/data";
import { Badge, Card, Empty, JsonBlock, PageHeader, Time } from "../components/ui";

// ---------------------------------------------------------------- AI usage (tokens and cost)

export function UsagePage() {
  const [days, setDays] = useState(7);
  const usage = useQuery({ queryKey: ["agent-usage", days], queryFn: () => api<AgentUsage>("/agent-runs/usage", { params: { days } }) });
  const u = usage.data;
  const dayLabel = (d: string) => new Date(`${d}T00:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return (
    <>
      <PageHeader
        title="AI usage"
        subtitle="Agent runs, tokens and estimated model cost in your scope. Run counts are investigations people or incidents started; tokens and cost include the specialists they consulted."
        actions={<label>Period
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {[1, 7, 30, 90].map((d) => <option key={d} value={d}>{d === 1 ? "today" : `last ${d} days`}</option>)}
          </select>
        </label>}
      />
      <QueryState query={usage}>
        {u && (
          <>
            <div className="kpis" data-testid="usage-kpis">
              <Kpi title="Agent runs" value={num(u.totals.runs)} hint={`${u.totals.succeeded} succeeded · ${u.totals.failed} failed`} tone={u.totals.runs && u.totals.failed / u.totals.runs > 0.2 ? "warn" : undefined} />
              <Kpi title="Tokens" value={num(u.totals.prompt_tokens + u.totals.completion_tokens)} hint={`${num(u.totals.prompt_tokens)} in · ${num(u.totals.completion_tokens)} out`} />
              <Kpi title="Estimated cost" value={money(u.totals.cost_usd)} hint={u.totals.avg_cost_per_run != null ? `${money(u.totals.avg_cost_per_run)} per run` : undefined} />
              <Kpi title="Tokens per run" value={num(u.totals.avg_tokens_per_run)} />
              <Kpi title="Stopped by budget" value={num(u.totals.budget_exceeded)} tone={u.totals.budget_exceeded ? "warn" : undefined} />
            </div>
            {u.budget && (
              <Card title="Organization budget" actions={<span className="muted small">set by your organization admin; runs beyond it stop with “budget exceeded”</span>}>
                <div className="grid-halves">
                  <BudgetMeter title="Runs in the last hour" used={u.budget.runs_last_hour} limit={u.budget.runs_per_hour} />
                  <BudgetMeter title="Tokens today (UTC)" used={u.budget.tokens_today} limit={u.budget.tokens_per_day} />
                </div>
              </Card>
            )}
            <div className="grid-halves">
              <Card title="Tokens per day">
                <TrendChart series={[{ name: "Tokens", points: u.daily.map((d) => ({ label: dayLabel(d.day), value: d.tokens })) }]} />
              </Card>
              <Card title="Runs per day">
                <TrendChart series={[
                  { name: "Runs", points: u.daily.map((d) => ({ label: dayLabel(d.day), value: d.runs })) },
                  { name: "Failed", tone: "3", points: u.daily.map((d) => ({ label: dayLabel(d.day), value: d.failed })) },
                ]} />
              </Card>
            </div>
            <div className="grid-halves">
              <Card title="By agent">
                {u.by_agent.length === 0 ? <Empty>No runs in this period.</Empty> : (
                  <table>
                    <thead><tr><th>Agent</th><th className="num-cell">Runs</th><th className="num-cell">Failed</th><th className="num-cell">Tokens</th><th className="num-cell">Cost</th><th className="num-cell">p95 time</th></tr></thead>
                    <tbody>{u.by_agent.map((a) => (
                      <tr key={a.agent_key}>
                        <td>{label(a.agent_key)}</td><td className="num-cell">{a.runs}</td><td className="num-cell">{a.failed}</td>
                        <td className="num-cell">{num(a.tokens)}</td><td className="num-cell">{money(a.cost_usd)}</td>
                        <td className="num-cell">{a.p95_duration_s == null ? "—" : `${a.p95_duration_s.toFixed(1)} s`}</td>
                      </tr>
                    ))}</tbody>
                  </table>
                )}
              </Card>
              <Card title="Tokens by model">
                {u.by_model.length === 0 ? <Empty>No model calls in this period.</Empty> : (
                  <BarList items={u.by_model.map((m) => ({
                    key: m.model, label: <span className="mono">{m.model}</span>, value: m.prompt_tokens + m.completion_tokens,
                    note: `${m.calls} calls`,
                  }))} />
                )}
              </Card>
            </div>
          </>
        )}
      </QueryState>
    </>
  );
}

function BudgetMeter({ title, used, limit }: { title: string; used: number; limit: number }) {
  const share = limit > 0 ? used / limit : 0;
  const tone = share >= 1 ? "critical" : share >= 0.8 ? "warn" : "ok";
  return (
    <div>
      <div className="muted small">{title}</div>
      <div><strong>{num(used)}</strong> <span className="muted">of {num(limit)} ({pct(share, 0)})</span></div>
      <div className="progress" role="progressbar" aria-label={title} aria-valuemin={0} aria-valuemax={limit} aria-valuenow={used}>
        <span className={`tone-${tone}`} style={{ width: `${Math.min(100, share * 100)}%` }} />
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- dead-letter triage (System monitoring)

export function DeadLettersCard({ serviceBus }: { serviceBus: boolean }) {
  const { can } = useSession();
  const qc = useQueryClient();
  const [open, setOpen] = useState<number | null>(null);
  const list = useQuery({
    queryKey: ["dead-letters"],
    queryFn: () => api<DeadLetter[]>("/system/dead-letters", { params: { limit: 100 } }),
    enabled: !serviceBus,
    refetchInterval: 30_000,
  });
  const detail = useQuery({
    queryKey: ["dead-letter", open],
    queryFn: () => api<DeadLetterDetail>(`/system/dead-letters/${open}`),
    enabled: open !== null,
  });
  const resolve = useMutation({
    mutationFn: ({ seq, action }: { seq: number; action: "replay" | "discard" }) =>
      api(`/system/dead-letters/${seq}/${action}`, { method: "POST" }),
    onSuccess: () => {
      setOpen(null);
      void qc.invalidateQueries({ queryKey: ["dead-letters"] });
      void qc.invalidateQueries({ queryKey: ["system-health"] });
    },
  });
  const canAct = can("system_monitoring:execute");
  function act(seq: number, action: "replay" | "discard") {
    const msg = action === "replay"
      ? "Put this message back on its queue? Its handler runs again; handlers are idempotent."
      : "Discard this message? It is kept for the record but never delivered.";
    if (window.confirm(msg)) resolve.mutate({ seq, action });
  }
  return (
    <Card title="Dead letters" actions={<span className="muted small">messages that failed every retry</span>}>
      {serviceBus ? <p className="muted">Dead letters live in Azure Service Bus in this deployment: triage them with Service Bus Explorer.</p> : (
        <QueryState query={list}>
          {resolve.error && <div className="state error" role="alert">{errorMessage(resolve.error)}</div>}
          {list.data && list.data.length === 0 ? <Empty>None: every message was delivered.</Empty> : (
            <div className="table-wrap">
              <table data-testid="dead-letters">
                <thead><tr><th>Queue</th><th>Type</th><th className="num-cell">Tries</th><th>Error</th><th>When</th><th /></tr></thead>
                <tbody>{list.data?.map((d) => (
                  <Fragment key={d.seq}>
                    <tr>
                      <td className="mono">{d.queue}</td><td className="mono small">{d.type}</td><td className="num-cell">{d.attempts}</td>
                      <td className="small">{d.last_error ?? "—"}</td><td><Time iso={d.created_at} /></td>
                      <td><button type="button" className="btn small" aria-expanded={open === d.seq} onClick={() => setOpen(open === d.seq ? null : d.seq)}>{open === d.seq ? "Hide" : "Inspect"}</button></td>
                    </tr>
                    {open === d.seq && (
                      <tr className="detail-row"><td colSpan={6}>
                        <QueryState query={detail}>
                          {detail.data && (
                            <div className="stack">
                              <div className="muted small">
                                key <span className="mono">{detail.data.message_key}</span> · {detail.data.attempts} of {detail.data.max_attempts} attempts
                                {detail.data.replay_count > 0 && ` · replayed ${detail.data.replay_count}×`}
                              </div>
                              {detail.data.replay_note && <div className="notice">{detail.data.replay_note}</div>}
                              <JsonBlock value={detail.data.envelope} />
                              {canAct ? (
                                <div className="actions">
                                  <button type="button" className="btn primary" disabled={!detail.data.replayable || resolve.isPending} onClick={() => act(d.seq, "replay")}>Replay</button>
                                  <button type="button" className="btn" disabled={resolve.isPending} onClick={() => act(d.seq, "discard")}>Discard</button>
                                </div>
                              ) : <p className="muted small">Your role can inspect dead letters but not replay or discard them.</p>}
                            </div>
                          )}
                        </QueryState>
                      </td></tr>
                    )}
                  </Fragment>
                ))}</tbody>
              </table>
            </div>
          )}
        </QueryState>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- break-glass

/** Platform admins: open a time-boxed, read-only, audited session into a customer organization. */
export function BreakGlassPage() {
  const { me, enterBreakGlass } = useSession();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const orgs = useQuery({ queryKey: ["organizations"], queryFn: () => api<Page<Organization>>("/organizations", { params: { limit: 200 } }) });
  const sessions = useQuery({ queryKey: ["break-glass-mine"], queryFn: () => api<BreakGlassSession[]>("/platform/break-glass") });
  const [form, setForm] = useState({ organization_id: "", reason: "", ticket: "", duration_minutes: 60 });
  const start = useMutation({
    mutationFn: () => api<BreakGlassSession>("/platform/break-glass", { method: "POST", body: form }),
    onSuccess: () => {
      setForm({ organization_id: "", reason: "", ticket: "", duration_minutes: 60 });
      void qc.invalidateQueries({ queryKey: ["break-glass-mine"] });
    },
  });
  const end = useMutation({
    mutationFn: (id: string) => api(`/break-glass-sessions/${id}/end`, { method: "POST", noBreakGlass: true }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["break-glass-mine"] }),
  });
  const tenants = (orgs.data?.items ?? []).filter((o) => o.id !== me?.organization.id && o.status === "ACTIVE");
  function submit(e: FormEvent) {
    e.preventDefault();
    start.mutate();
  }
  function act(s: BreakGlassSession) {
    enterBreakGlass(s.id);
    navigate("/admin/audit");
  }
  return (
    <>
      <PageHeader
        title="Break-glass access"
        subtitle="Emergency, read-only access to a customer organization for support. Each session needs a reason and a ticket, lasts at most 4 hours, notifies the organization's administrators, and every request is recorded in their audit log and ours."
      />
      <div className="grid-halves">
        <Card title="Open a session">
          <form className="stack" onSubmit={submit} data-testid="break-glass-form">
            <label>Organization
              <select required value={form.organization_id} onChange={(e) => setForm({ ...form, organization_id: e.target.value })}>
                <option value="">Choose…</option>
                {tenants.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
              </select>
            </label>
            <label>Reason (shown to the organization)
              <textarea required minLength={20} maxLength={1000} rows={3} value={form.reason} onChange={(e) => setForm({ ...form, reason: e.target.value })} placeholder="What you need to look at, and why" />
            </label>
            <div className="grid-halves">
              <label>Ticket
                <input required minLength={3} maxLength={64} pattern="[A-Za-z0-9][A-Za-z0-9._#\/\-]*" value={form.ticket} onChange={(e) => setForm({ ...form, ticket: e.target.value })} placeholder="SUP-1042" />
              </label>
              <label>Duration
                <select value={form.duration_minutes} onChange={(e) => setForm({ ...form, duration_minutes: Number(e.target.value) })}>
                  {[15, 30, 60, 120, 240].map((m) => <option key={m} value={m}>{m < 60 ? `${m} min` : `${m / 60} h`}</option>)}
                </select>
              </label>
            </div>
            {start.error && <div className="state error" role="alert">{errorMessage(start.error)}</div>}
            <div><button type="submit" className="btn danger" disabled={start.isPending}>{start.isPending ? "Opening…" : "Open break-glass session"}</button></div>
          </form>
        </Card>
        <Card title="Your sessions">
          <QueryState query={sessions}>
            {end.error && <div className="state error" role="alert">{errorMessage(end.error)}</div>}
            {sessions.data?.length === 0 ? <Empty>No sessions.</Empty> : (
              <table data-testid="break-glass-sessions">
                <thead><tr><th>Organization</th><th>Ticket</th><th>Status</th><th>Until</th><th /></tr></thead>
                <tbody>{sessions.data?.map((s) => (
                  <tr key={s.id}>
                    <td>{s.organization_name ?? s.organization_id}</td>
                    <td className="mono">{s.ticket}</td>
                    <td><Badge value={s.active ? "ACTIVE" : s.ended_at ? "ENDED" : "EXPIRED"} /></td>
                    <td><Time iso={s.ended_at ?? s.expires_at} /></td>
                    <td className="actions">
                      {s.active && <>
                        <button type="button" className="btn small primary" onClick={() => act(s)}>Act in organization</button>
                        <button type="button" className="btn small" disabled={end.isPending} onClick={() => end.mutate(s.id)}>End</button>
                      </>}
                    </td>
                  </tr>
                ))}</tbody>
              </table>
            )}
          </QueryState>
        </Card>
      </div>
    </>
  );
}

/** Shown on every page while a platform admin acts under a break-glass session. */
export function BreakGlassBanner() {
  const { me, breakGlass, exitBreakGlass } = useSession();
  const navigate = useNavigate();
  const end = useMutation({
    mutationFn: () => api(`/break-glass-sessions/${breakGlass}/end`, { method: "POST", noBreakGlass: true }),
    onSettled: () => leave(),
  });
  if (!breakGlass) return null;
  function leave() {
    exitBreakGlass();
    navigate("/platform/break-glass");
  }
  const until = me?.break_glass?.expires_at;
  return (
    <div className="banner break-glass" role="alert" data-testid="break-glass-banner">
      <strong>Break-glass: read-only access to {me?.organization.name ?? "another organization"}</strong>
      <span> · every request is recorded in their audit log{until && <> · expires <Time iso={until} /></>}</span>
      <span className="actions">
        <button type="button" className="btn small" onClick={leave}>Leave</button>
        <button type="button" className="btn small danger" disabled={end.isPending} onClick={() => end.mutate()}>End session</button>
      </span>
    </div>
  );
}

/** Organization side (Audit log page): who has had break-glass access, and a way to cut it short. */
export function BreakGlassSessionsCard() {
  const { can } = useSession();
  const qc = useQueryClient();
  const sessions = useQuery({ queryKey: ["break-glass-sessions"], queryFn: () => api<BreakGlassSession[]>("/break-glass-sessions") });
  const end = useMutation({
    mutationFn: (id: string) => api(`/break-glass-sessions/${id}/end`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["break-glass-sessions"] }),
  });
  if (sessions.data?.length === 0) return null; // nothing to show: keep the audit page quiet
  return (
    <Card title="Platform break-glass access" actions={<span className="muted small">FactoryPulse support, read-only, time-boxed</span>}>
      <QueryState query={sessions}>
        {end.error && <div className="state error" role="alert">{errorMessage(end.error)}</div>}
        <table data-testid="tenant-break-glass">
          <thead><tr><th>Who</th><th>Ticket</th><th>Reason</th><th>Started</th><th>Status</th><th /></tr></thead>
          <tbody>{sessions.data?.map((s) => (
            <tr key={s.id}>
              <td>{s.user_name ?? "Platform admin"}</td>
              <td className="mono">{s.ticket}</td>
              <td className="small">{s.reason}</td>
              <td><Time iso={s.started_at} /></td>
              <td><Badge value={s.active ? "ACTIVE" : s.ended_at ? "ENDED" : "EXPIRED"} /></td>
              <td>{s.active && can("role_assignment:delete") && (
                <button type="button" className="btn small danger" disabled={end.isPending}
                  onClick={() => window.confirm("End this break-glass session now?") && end.mutate(s.id)}>End now</button>
              )}</td>
            </tr>
          ))}</tbody>
        </table>
      </QueryState>
    </Card>
  );
}
