import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, errorMessage, request } from "../api/client";
import type { Page, Technician, WorkOrder, WorkOrderDetail } from "../api/types";
import { useSession } from "../auth";
import { Badge, Card, Empty, ErrorBox, KeyValues, Loading, PageHeader, Time } from "../components/ui";

const STATUSES = ["", "REQUESTED", "SCHEDULED", "IN_PROGRESS", "COMPLETED", "CANCELLED"];
const VERB: Record<string, string> = { SCHEDULED: "Schedule", IN_PROGRESS: "Start work", COMPLETED: "Complete", CANCELLED: "Cancel" };

export function WorkOrderList() {
  const [status, setStatus] = useState("");
  const [openOnly, setOpenOnly] = useState(true);
  const [mine, setMine] = useState(false);
  const list = useQuery({
    queryKey: ["work-orders", status, openOnly, mine],
    queryFn: () =>
      api<Page<WorkOrder>>("/work-orders", { params: { status, open_only: !status && openOnly, assigned_to_me: mine || undefined, limit: 100 } }),
  });
  return (
    <>
      <PageHeader title="Work orders" subtitle="Maintenance work, from request through completion." />
      <div className="filters">
        <label>Status
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            {STATUSES.map((s) => <option key={s} value={s}>{s ? s.toLowerCase().replace(/_/g, " ") : "any"}</option>)}
          </select>
        </label>
        <label style={{ flexDirection: "row", alignItems: "center", gap: "0.4rem" }}>
          <input type="checkbox" checked={openOnly} disabled={!!status} onChange={(e) => setOpenOnly(e.target.checked)} /> Open only
        </label>
        <label style={{ flexDirection: "row", alignItems: "center", gap: "0.4rem" }}>
          <input type="checkbox" checked={mine} onChange={(e) => setMine(e.target.checked)} /> Assigned to me
        </label>
      </div>
      <Card>
        {list.isLoading && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={() => void list.refetch()} />}
        {list.data?.items.length === 0 && <Empty>No work orders match.</Empty>}
        {!!list.data?.items.length && (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Number</th><th>Title</th><th>Priority</th><th>Type</th><th>Status</th><th>Due</th><th>Created</th></tr></thead>
              <tbody>
                {list.data.items.map((w) => (
                  <tr key={w.id}>
                    <td><Link to={`/work-orders/${w.id}`} className="mono">{w.wo_number}</Link></td>
                    <td>{w.title}</td>
                    <td><Badge value={w.priority} /></td>
                    <td>{w.type.toLowerCase()}</td>
                    <td><Badge value={w.status} /></td>
                    <td><Time iso={w.due_at} /></td>
                    <td><Time iso={w.created_at} /></td>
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

export function WorkOrderView() {
  const { id = "" } = useParams();
  const { can } = useSession();
  const qc = useQueryClient();
  const [tech, setTech] = useState("");
  const [notes, setNotes] = useState("");
  const [hours, setHours] = useState("");
  const wo = useQuery({ queryKey: ["work-order", id], queryFn: () => request<WorkOrderDetail>(`/work-orders/${id}`) });
  const technicians = useQuery({
    queryKey: ["technicians"],
    queryFn: () => api<Technician[]>("/technicians"),
    enabled: can("maintenance_work_order:update"),
  });
  const transition = useMutation({
    mutationFn: (to: string) =>
      request<WorkOrderDetail>(`/work-orders/${id}/transition`, {
        method: "POST",
        ifMatch: wo.data?.etag,
        body: {
          to_status: to,
          assigned_technician_id: to === "SCHEDULED" && tech ? tech : undefined,
          resolution_notes: to === "COMPLETED" ? notes : undefined,
          labor_hours: to === "COMPLETED" && hours ? Number(hours) : undefined,
        },
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["work-order", id] });
      void qc.invalidateQueries({ queryKey: ["work-orders"] });
    },
  });

  if (wo.isLoading) return <Loading />;
  if (wo.error) return <ErrorBox error={wo.error} retry={() => void wo.refetch()} />;
  const w = wo.data!.data;
  const allowed = w.allowed_transitions;
  return (
    <>
      <PageHeader
        title={<><span className="mono">{w.wo_number}</span> · {w.title}</>}
        subtitle={<><Badge value={w.status} /> <Badge value={w.priority} /> · {w.type.toLowerCase()} · {w.asset_tag} {w.machine_name}</>}
      />
      {transition.error && <div className="state error" role="alert">{errorMessage(transition.error)}</div>}
      <div className="grid-2">
        <div className="stack">
          <Card title="Description"><p style={{ whiteSpace: "pre-wrap" }} data-testid="wo-description">{w.description}</p></Card>
          {w.resolution_notes && <Card title="Resolution"><p style={{ whiteSpace: "pre-wrap" }}>{w.resolution_notes}</p></Card>}
          {allowed.length > 0 && (
            <Card title="Next step">
              {allowed.includes("SCHEDULED") && (
                <label className="filters" style={{ flexDirection: "column", alignItems: "stretch" }}>
                  Assign technician
                  <select value={tech} onChange={(e) => setTech(e.target.value)}>
                    <option value="">Unassigned</option>
                    {technicians.data?.map((t) => (
                      <option key={t.id} value={t.id} disabled={!t.available}>
                        {t.name} · {t.shift.toLowerCase()} · {t.skills.join(", ")}{t.available ? "" : " (unavailable)"}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              {allowed.includes("COMPLETED") && (
                <>
                  <label className="filters" style={{ flexDirection: "column", alignItems: "stretch" }}>
                    Resolution notes (required)
                    <textarea rows={3} value={notes} onChange={(e) => setNotes(e.target.value)} />
                  </label>
                  <label className="filters" style={{ flexDirection: "column", alignItems: "stretch" }}>
                    Labor hours
                    <input type="number" min={0} step={0.25} value={hours} onChange={(e) => setHours(e.target.value)} />
                  </label>
                </>
              )}
              <div className="actions">
                {allowed.map((s) => (
                  <button key={s} type="button" className={`btn ${s === "CANCELLED" ? "danger" : "primary"} small`} disabled={transition.isPending}
                    onClick={() => transition.mutate(s)}>
                    {VERB[s] ?? s.toLowerCase()}
                  </button>
                ))}
              </div>
            </Card>
          )}
        </div>
        <div className="stack">
          <Card title="Details">
            <KeyValues items={[
              ["Machine", `${w.asset_tag} · ${w.machine_name}`],
              ["Technician", w.technician_name],
              ["Due", <Time iso={w.due_at} />],
              ["Created", <Time iso={w.created_at} />],
              ["Started", <Time iso={w.started_at} />],
              ["Completed", <Time iso={w.completed_at} />],
              ["Labor hours", w.labor_hours],
              ["Approval", w.approval_request_id ? <Link to={`/approvals/${w.approval_request_id}`}>approval request</Link> : null],
              ["Incident", w.incident_id ? <Link to={`/incidents/${w.incident_id}`}>incident</Link> : null],
            ]} />
          </Card>
        </div>
      </div>
    </>
  );
}
