import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, errorMessage, request } from "../api/client";
import type { AgentRun, Approval, Incident, IncidentDetail, Page, WorkOrder } from "../api/types";
import { useSession } from "../auth";
import { Badge, Card, Empty, ErrorBox, KeyValues, Loading, PageHeader, short, Time } from "../components/ui";

const STATUSES = ["", "OPEN", "INVESTIGATING", "MITIGATING", "RESOLVED"];
const NEXT: Record<string, string[]> = {
  OPEN: ["INVESTIGATING", "MITIGATING", "RESOLVED"],
  INVESTIGATING: ["MITIGATING", "RESOLVED"],
  MITIGATING: ["RESOLVED"],
  RESOLVED: [],
};

export function IncidentList() {
  const [status, setStatus] = useState("");
  const [openOnly, setOpenOnly] = useState(true);
  const list = useQuery({
    queryKey: ["incidents", status, openOnly],
    queryFn: () => api<Page<Incident>>("/incidents", { params: { status, open_only: !status && openOnly, limit: 100 } }),
  });
  return (
    <>
      <PageHeader title="Incidents" subtitle="Correlated anomalies, grouped per line. Newest activity first." />
      <div className="filters">
        <label>Status
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            {STATUSES.map((s) => <option key={s} value={s}>{s ? s.toLowerCase() : "any"}</option>)}
          </select>
        </label>
        <label style={{ flexDirection: "row", alignItems: "center", gap: "0.4rem" }}>
          <input type="checkbox" checked={openOnly} disabled={!!status} onChange={(e) => setOpenOnly(e.target.checked)} /> Open only
        </label>
      </div>
      <Card>
        {list.isLoading && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={() => void list.refetch()} />}
        {list.data?.items.length === 0 && <Empty>No incidents. Run <code>fp-demo incident</code> to create one.</Empty>}
        {!!list.data?.items.length && (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Incident</th><th>Severity</th><th>Status</th><th>Anomalies</th><th>Opened</th><th>Last anomaly</th></tr></thead>
              <tbody>
                {list.data.items.map((i) => (
                  <tr key={i.id}>
                    <td><Link to={`/incidents/${i.id}`}>{i.title}</Link></td>
                    <td><Badge value={i.severity} /></td>
                    <td><Badge value={i.status} /></td>
                    <td>{i.anomaly_count} · <span className="muted">{i.anomaly_types.map((t) => t.toLowerCase().replace(/_/g, " ")).join(", ")}</span></td>
                    <td><Time iso={i.opened_at} /></td>
                    <td><Time iso={i.last_anomaly_at} /></td>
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

export function IncidentView() {
  const { id = "" } = useParams();
  const { can } = useSession();
  const qc = useQueryClient();
  const navigate = useNavigate();
  const [note, setNote] = useState("");
  const [error, setError] = useState<string | null>(null);
  const incident = useQuery({ queryKey: ["incident", id], queryFn: () => request<IncidentDetail>(`/incidents/${id}`) });
  const runs = useQuery({
    queryKey: ["agent-runs", "incident", id],
    queryFn: () => api<Page<AgentRun>>("/agent-runs", { params: { incident_id: id, limit: 20 } }),
    enabled: can("agent_run:read"),
  });
  const approvals = useQuery({
    queryKey: ["approvals", "incident", id],
    queryFn: () => api<Page<Approval>>("/approvals", { params: { incident_id: id, limit: 20 } }),
    enabled: can("approval_request:read"),
  });
  const workOrders = useQuery({
    queryKey: ["work-orders", "incident", id],
    queryFn: () => api<Page<WorkOrder>>("/work-orders", { params: { incident_id: id, limit: 20 } }),
    enabled: can("maintenance_work_order:read"),
  });
  const investigate = useMutation({
    mutationFn: () => api<AgentRun>(`/incidents/${id}/investigate`, { method: "POST" }),
    onSuccess: (run) => navigate(`/agent-runs/${run.id}`),
    onError: (e) => setError(errorMessage(e)),
  });
  const update = useMutation({
    mutationFn: (status: string) =>
      request<Incident>(`/incidents/${id}`, {
        method: "PATCH",
        ifMatch: incident.data?.etag,
        body: status === "RESOLVED" ? { status, resolution_note: note } : { status },
      }),
    onSuccess: () => {
      setError(null);
      void qc.invalidateQueries({ queryKey: ["incident", id] });
      void qc.invalidateQueries({ queryKey: ["incidents"] });
    },
    onError: (e) => setError(errorMessage(e)),
  });

  if (incident.isLoading) return <Loading />;
  if (incident.error) return <ErrorBox error={incident.error} retry={() => void incident.refetch()} />;
  const inc = incident.data!.data;
  const next = NEXT[inc.status] ?? [];
  return (
    <>
      <PageHeader
        title={inc.title}
        subtitle={<><Badge value={inc.severity} /> <Badge value={inc.status} /> · opened <Time iso={inc.opened_at} /></>}
        actions={can("agent_run:execute") && inc.status !== "RESOLVED" && (
          <button type="button" className="btn primary" disabled={investigate.isPending} onClick={() => investigate.mutate()}>
            {investigate.isPending ? "Starting…" : "Investigate with AI"}
          </button>
        )}
      />
      {error && <div className="state error" role="alert">{error}</div>}
      <div className="grid-2">
        <div className="stack">
          <Card title="Anomalies">
            <div className="table-wrap">
              <table>
                <thead><tr><th>Type</th><th>Severity</th><th>Sensor</th><th>Detector</th><th>Window</th><th>Status</th></tr></thead>
                <tbody>
                  {inc.anomalies.map((a) => (
                    <tr key={a.id}>
                      <td>{a.anomaly_type.toLowerCase().replace(/_/g, " ")}</td>
                      <td><Badge value={a.severity} /></td>
                      <td>{a.sensor_type?.toLowerCase() ?? "—"}</td>
                      <td className="mono">{a.detector}</td>
                      <td><Time iso={a.window_start} /></td>
                      <td><Badge value={a.status} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
          {can("agent_run:read") && (
            <Card title="Agent investigations">
              {runs.data?.items.length === 0 && <p className="muted">No investigations yet.</p>}
              <ul className="findings">
                {runs.data?.items.map((r) => (
                  <li key={r.id}>
                    <Link to={`/agent-runs/${r.id}`}>{r.agent_key} run {short(r.id)}</Link> <Badge value={r.status} /> · {r.trigger.toLowerCase()} · <Time iso={r.queued_at} />
                  </li>
                ))}
              </ul>
            </Card>
          )}
          {can("approval_request:read") && (
            <Card title="Proposed actions">
              {approvals.data?.items.length === 0 && <p className="muted">None.</p>}
              <ul className="findings">
                {approvals.data?.items.map((a) => (
                  <li key={a.id}><Link to={`/approvals/${a.id}`}>{a.title}</Link> <Badge value={a.status} /> <Badge value={a.risk_level} title="Risk" /></li>
                ))}
              </ul>
            </Card>
          )}
          {can("maintenance_work_order:read") && (
            <Card title="Work orders">
              {workOrders.data?.items.length === 0 && <p className="muted">None.</p>}
              <ul className="findings">
                {workOrders.data?.items.map((w) => (
                  <li key={w.id}><Link to={`/work-orders/${w.id}`}>{w.wo_number}</Link> {w.title} <Badge value={w.status} /></li>
                ))}
              </ul>
            </Card>
          )}
        </div>
        <div className="stack">
          <Card title="Details">
            <KeyValues items={[
              ["Machines", inc.machine_ids.length],
              ["Anomalies", inc.anomaly_count],
              ["Last anomaly", <Time iso={inc.last_anomaly_at} />],
              ["Resolved", <Time iso={inc.resolved_at} />],
            ]} />
            {inc.resolution_note && <p><strong>Resolution:</strong> {inc.resolution_note}</p>}
          </Card>
          {can("incident:update") && next.length > 0 && (
            <Card title="Update status">
              <label className="filters" style={{ flexDirection: "column", alignItems: "stretch" }}>
                Resolution note (required to resolve)
                <textarea rows={3} value={note} onChange={(e) => setNote(e.target.value)} />
              </label>
              <div className="actions">
                {next.map((s) => (
                  <button key={s} type="button" className="btn small" disabled={update.isPending} onClick={() => update.mutate(s)}>
                    Mark {s.toLowerCase()}
                  </button>
                ))}
              </div>
            </Card>
          )}
        </div>
      </div>
    </>
  );
}
