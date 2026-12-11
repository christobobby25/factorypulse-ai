import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import React, { useEffect, useState } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { AgentRun, AgentRunDetail, AgentStep, Page } from "../api/types";
import { useSession } from "../auth";
import { Badge, Card, Empty, ErrorBox, JsonBlock, KeyValues, Loading, PageHeader, short, Time } from "../components/ui";

const ACTIVE = new Set(["QUEUED", "RUNNING"]);

type Findings = Record<string, unknown>;

interface RunOutput {
  findings: Findings | null;
  approval_request_ids: string[];
  evidence: Record<string, { step_id: string; tool_key: string }>;
  handoffs?: Record<string, number>;
}

const label = (key: string) => key.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());

/** Renders any agent's findings (maintenance, production, quality, supply chain, recovery plan): every schema is
 * a summary plus strings and lists of items with text, confidence or priority, and evidence references. */
function FindingsView({ findings, refLink }: { findings: Findings; refLink: (ref: string) => React.ReactNode }) {
  const entries = Object.entries(findings).filter(([k]) => k !== "summary");
  return (
    <>
      <p data-testid="findings-summary">{String(findings.summary ?? "")}</p>
      {entries.map(([key, value]) => {
        if (value == null || (Array.isArray(value) && value.length === 0)) return null;
        if (!Array.isArray(value)) return <p key={key}><strong>{label(key)}:</strong> {String(value)}</p>;
        return (
          <div key={key}>
            <h3>{label(key)}</h3>
            <ul className="findings">
              {value.map((item, i) => <FindingItem key={i} item={item} refLink={refLink} />)}
            </ul>
          </div>
        );
      })}
    </>
  );
}

function FindingItem({ item, refLink }: { item: unknown; refLink: (ref: string) => React.ReactNode }) {
  if (typeof item !== "object" || item === null) return <li>{String(item)}</li>;
  const o = item as Record<string, unknown>;
  const refs = Array.isArray(o.evidence_refs) ? (o.evidence_refs as string[]) : [];
  return (
    <li>
      {typeof o.priority === "string" && <><Badge value={o.priority} /> </>}
      {typeof o.action_type === "string" && <><Badge value={o.action_type} /> </>}
      {String(o.text ?? o.title ?? "")}
      {typeof o.proposed_by === "string" && <span className="muted"> (proposed by {o.proposed_by})</span>}
      {typeof o.confidence === "number" && <span className="muted"> ({Math.round(o.confidence * 100)}% confidence)</span>}
      {typeof o.approval_request_id === "string" && <> · <Link to={`/approvals/${o.approval_request_id}`}>approval {short(o.approval_request_id)}</Link></>}
      {" "}<span className="refs">{refs.map(refLink)}</span>
    </li>
  );
}

export function AgentRunList() {
  const [mine, setMine] = useState(false);
  const [status, setStatus] = useState("");
  const list = useQuery({
    queryKey: ["agent-runs", mine, status],
    queryFn: () => api<Page<AgentRun>>("/agent-runs", { params: { mine, status, limit: 100 } }),
  });
  return (
    <>
      <PageHeader title="Agent activity" subtitle="Every AI agent run in your scope, with its full reasoning and tool trace." />
      <div className="filters">
        <label>Status
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            {["", "QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "BUDGET_EXCEEDED"].map((s) => (
              <option key={s} value={s}>{s ? s.toLowerCase().replace(/_/g, " ") : "any"}</option>
            ))}
          </select>
        </label>
        <label style={{ flexDirection: "row", alignItems: "center", gap: "0.4rem" }}>
          <input type="checkbox" checked={mine} onChange={(e) => setMine(e.target.checked)} /> Started by me
        </label>
      </div>
      <Card>
        {list.isLoading && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={() => void list.refetch()} />}
        {list.data?.items.length === 0 && <Empty>No agent runs yet.</Empty>}
        {!!list.data?.items.length && (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Run</th><th>Agent</th><th>Status</th><th>Trigger</th><th>Steps</th><th>Tokens</th><th>Queued</th></tr></thead>
              <tbody>
                {list.data.items.map((r) => (
                  <tr key={r.id}>
                    <td><Link to={`/agent-runs/${r.id}`} className="mono">{short(r.id)}</Link></td>
                    <td>{r.agent_key}</td>
                    <td><Badge value={r.status} /></td>
                    <td>{r.trigger.toLowerCase()}{r.incident_id && <> · <Link to={`/incidents/${r.incident_id}`}>incident</Link></>}</td>
                    <td>{r.step_count}</td>
                    <td>{r.prompt_tokens + r.completion_tokens}</td>
                    <td><Time iso={r.queued_at} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </>
  );
}

export function AgentRunView() {
  const { id = "" } = useParams();
  const { can, me } = useSession();
  const qc = useQueryClient();
  const { hash } = useLocation();
  const [highlight, setHighlight] = useState<number | null>(null);
  // Evidence links from a parent run land here as /agent-runs/<child>#step-N.
  useEffect(() => {
    const m = /^#step-(\d+)$/.exec(hash);
    setHighlight(m ? Number(m[1]) : null);
  }, [hash, id]);
  const run = useQuery({
    queryKey: ["agent-run", id],
    queryFn: () => api<AgentRunDetail>(`/agent-runs/${id}`),
    // The stream invalidates this too; polling is the fallback while a run is active.
    refetchInterval: (q) => (q.state.data && ACTIVE.has(q.state.data.status) ? 3000 : false),
  });
  const steps = useQuery({
    queryKey: ["agent-steps", id],
    queryFn: () => api<AgentStep[]>(`/agent-runs/${id}/steps`),
    enabled: !!run.data?.can_view_trace,
    refetchInterval: run.data && ACTIVE.has(run.data.status) ? 3000 : false,
  });
  const cancel = useMutation({
    mutationFn: () => api(`/agent-runs/${id}/cancel`, { method: "POST" }),
    onSettled: () => void qc.invalidateQueries({ queryKey: ["agent-run", id] }),
  });

  if (run.isLoading) return <Loading />;
  if (run.error) return <ErrorBox error={run.error} retry={() => void run.refetch()} />;
  const r = run.data!;
  const out = (r.output ?? null) as RunOutput | null;
  const evidence = out?.evidence ?? {};
  const children = r.children ?? [];
  const refLink = (ref: string) => {
    const m = /^(?:([a-z_]+):)?T(\d+)$/.exec(ref);
    const seq = m ? Number(m[2]) : NaN;
    const child = m?.[1] ? children.find((c) => c.agent_key === m[1]) : undefined;
    if (child) {
      return <Link key={ref} to={`/agent-runs/${child.id}#step-${seq}`} title={`${child.agent_key} agent, step ${seq}`}>{ref}</Link>;
    }
    const known = ref in evidence;
    return (
      <a key={ref} href={`#step-${seq}`} title={known ? evidence[ref]!.tool_key : "unknown reference"} onClick={() => setHighlight(seq)}>
        {ref}
      </a>
    );
  };
  return (
    <>
      <PageHeader
        title={<>{r.agent_key} agent · run <span className="mono">{short(r.id)}</span></>}
        subtitle={<><Badge value={r.status} /> · {r.trigger.toLowerCase()} · queued <Time iso={r.queued_at} />{r.parent_run_id && <> · handoff from <Link to={`/agent-runs/${r.parent_run_id}`}>orchestrator run {short(r.parent_run_id)}</Link></>}{r.incident_id && <> · <Link to={`/incidents/${r.incident_id}`}>incident</Link></>}</>}
        actions={(can("incident:update") || r.initiated_by_user_id === me?.user.id) && ACTIVE.has(r.status) && !r.cancel_requested && (
          <button type="button" className="btn danger" onClick={() => cancel.mutate()} disabled={cancel.isPending}>Cancel run</button>
        )}
      />
      {cancel.error && <div className="state error" role="alert">{errorMessage(cancel.error)}</div>}
      {r.error && <div className="notice warn">{r.error}</div>}
      {ACTIVE.has(r.status) && <div className="notice" data-testid="run-active"><span className="spinner" aria-hidden /> The agent is working…</div>}
      <div className="grid-2">
        <div className="stack">
          {out?.findings ? (
            <Card title={r.agent_key === "orchestrator" ? "Recovery plan" : "Findings"} className="findings-card">
              <FindingsView findings={out.findings} refLink={refLink} />
            </Card>
          ) : (
            !ACTIVE.has(r.status) && <Card title="Findings"><p className="muted">This run produced no findings.</p></Card>
          )}
          {children.length > 0 && (
            <Card title="Specialists consulted">
              <p className="muted">Each handoff is a child run with its own trace, budget and agent version.</p>
              <ul className="findings" data-testid="child-runs">
                {children.map((c) => (
                  <li key={c.id}>
                    <Link to={`/agent-runs/${c.id}`}>{c.agent_key} agent · run {short(c.id)}</Link> <Badge value={c.status} />
                    <span className="muted"> · {c.step_count} steps{c.error ? ` · ${c.error}` : ""}</span>
                  </li>
                ))}
              </ul>
            </Card>
          )}
          {!!out?.approval_request_ids.length && (
            <Card title="Proposed actions">
              <p className="muted">The agent cannot act on its own. Each proposal needs a human decision.</p>
              <ul className="findings">
                {out.approval_request_ids.map((a) => <li key={a}><Link to={`/approvals/${a}`} data-testid="proposal-link">Approval request {short(a)}</Link></li>)}
              </ul>
            </Card>
          )}
          <Card title="Trace">
            {!r.can_view_trace && <p className="muted">You can see this run's outcome but not its step-by-step trace.</p>}
            {steps.isLoading && <Loading />}
            {steps.error && <ErrorBox error={steps.error} />}
            <ol className="timeline">
              {steps.data?.map((s) => (
                <li key={s.id} id={`step-${s.seq}`}>
                  <details className={`step ${highlight === s.seq ? "highlight" : ""}`} open={highlight === s.seq}>
                    <summary>
                      <span className="ref mono">T{s.seq}</span>
                      <span className="kind">{s.kind.toLowerCase().replace(/_/g, " ")}</span>
                      {s.tool_key && <strong>{s.tool_key}</strong>}
                      {s.model && <span className="muted">{s.model}</span>}
                      <Badge value={s.authz_decision} />
                      {s.error && <Badge value="FAILED" title={s.error} />}
                      <span className="muted">{s.latency_ms != null ? `${s.latency_ms} ms` : ""}{s.prompt_tokens + s.completion_tokens > 0 ? ` · ${s.prompt_tokens + s.completion_tokens} tok` : ""}</span>
                    </summary>
                    <div className="body">
                      {s.arguments && <><div className="muted">Arguments</div><JsonBlock value={s.arguments} /></>}
                      {s.result_summary && <><div className="muted">Result</div><JsonBlock value={s.result_summary} /></>}
                      {s.error && <div className="state error">{s.error}</div>}
                    </div>
                  </details>
                </li>
              ))}
            </ol>
          </Card>
        </div>
        <div className="stack">
          <Card title="Run">
            <KeyValues items={[
              ["Agent version", r.definition_version],
              ["Model", r.model_deployment],
              ["Started by", r.initiated_by_name ?? "system (incident)"],
              ["Attempts", r.attempts],
              ["Steps", r.step_count],
              ["Tokens", `${r.prompt_tokens} in / ${r.completion_tokens} out`],
              ["Cost", `$${r.cost_usd.toFixed(4)}`],
              ["Started", <Time iso={r.started_at} />],
              ["Ended", <Time iso={r.ended_at} />],
            ]} />
          </Card>
        </div>
      </div>
    </>
  );
}
