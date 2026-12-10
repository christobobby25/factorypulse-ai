import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, errorMessage, request } from "../api/client";
import type { Approval, ApprovalDetail, Page } from "../api/types";
import { useSession } from "../auth";
import { Badge, Card, Empty, ErrorBox, JsonBlock, KeyValues, Loading, PageHeader, short, Time } from "../components/ui";

const ACTION_LABELS: Record<string, string> = {
  MAINTENANCE_WORK_ORDER: "Maintenance work order",
  MACHINE_SHUTDOWN: "Machine shutdown",
  SCHEDULE_CHANGE: "Schedule change",
  PURCHASE_REQUEST: "Purchase request",
  INVENTORY_ADJUSTMENT: "Inventory adjustment",
};
const actionLabel = (t: string) => ACTION_LABELS[t] ?? t.toLowerCase().replace(/_/g, " ");
const money = (v: number | null | undefined) =>
  v == null ? null : v.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const TABS = [
  { key: "mine", label: "Awaiting my decision", params: { mine: "pending_my_decision" } },
  { key: "pending", label: "All pending", params: { status: "PENDING" } },
  { key: "all", label: "All", params: {} },
] as const;

export function ApprovalList() {
  const [tab, setTab] = useState<(typeof TABS)[number]["key"]>("mine");
  const current = TABS.find((t) => t.key === tab)!;
  const list = useQuery({
    queryKey: ["approvals", tab],
    queryFn: () => api<Page<Approval>>("/approvals", { params: { ...current.params, limit: 100 } }),
  });
  return (
    <>
      <PageHeader title="Approvals" subtitle="Actions proposed by agents or people. Nothing runs until the required approvers decide." />
      <div className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t.key} type="button" role="tab" aria-selected={tab === t.key} className={tab === t.key ? "active" : ""} onClick={() => setTab(t.key)}>
            {t.label}
          </button>
        ))}
      </div>
      <Card>
        {list.isLoading && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={() => void list.refetch()} />}
        {list.data?.items.length === 0 && <Empty>{tab === "mine" ? "Nothing is waiting for your decision." : "No approval requests."}</Empty>}
        {!!list.data?.items.length && (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Request</th><th>Action</th><th>Risk</th><th>Status</th><th>Proposed by</th><th>Created</th><th>Expires</th></tr></thead>
              <tbody>
                {list.data.items.map((a) => (
                  <tr key={a.id}>
                    <td><Link to={`/approvals/${a.id}`} data-testid="approval-row">{a.title}</Link></td>
                    <td>{actionLabel(a.action_type)}{a.amount != null && <span className="muted"> · {money(a.amount)}</span>}</td>
                    <td><Badge value={a.risk_level} /></td>
                    <td><Badge value={a.status} /></td>
                    <td>{a.proposed_by_agent_run_id ? <Link to={`/agent-runs/${a.proposed_by_agent_run_id}`}>agent</Link> : "person"}</td>
                    <td><Time iso={a.created_at} /></td>
                    <td>{a.status === "PENDING" ? <Time iso={a.expires_at} /> : "—"}</td>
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

export function ApprovalView() {
  const { id = "" } = useParams();
  const { me } = useSession();
  const qc = useQueryClient();
  const [comment, setComment] = useState("");
  // One key per decision attempt: a retried network call replays instead of deciding twice.
  const idemKey = useRef<string>(crypto.randomUUID());
  const approval = useQuery({
    queryKey: ["approval", id],
    queryFn: () => request<ApprovalDetail>(`/approvals/${id}`),
    refetchInterval: (q) => (q.state.data && q.state.data.data.status === "APPROVED" ? 2000 : false),
  });
  const invalidate = () => {
    for (const key of [["approval", id], ["approvals"], ["approval-count"], ["work-orders"], ["incidents"]]) void qc.invalidateQueries({ queryKey: key });
  };
  const decide = useMutation({
    mutationFn: (decision: "APPROVE" | "REJECT") =>
      request<ApprovalDetail>(`/approvals/${id}/decision`, {
        method: "POST",
        ifMatch: approval.data?.etag,
        idempotencyKey: idemKey.current,
        body: { decision, comment: comment.trim() || null },
      }),
    onSuccess: () => {
      idemKey.current = crypto.randomUUID();
      invalidate();
    },
  });
  const cancel = useMutation({
    mutationFn: () => request(`/approvals/${id}/cancel`, { method: "POST", ifMatch: approval.data?.etag }),
    onSuccess: invalidate,
  });
  const retry = useMutation({
    mutationFn: () => request(`/approvals/${id}/retry-execution`, { method: "POST", ifMatch: approval.data?.etag }),
    onSuccess: invalidate,
  });

  if (approval.isLoading) return <Loading />;
  if (approval.error) return <ErrorBox error={approval.error} retry={() => void approval.refetch()} />;
  const a = approval.data!.data;
  const error = decide.error ?? cancel.error ?? retry.error;
  return (
    <>
      <PageHeader
        title={a.title}
        subtitle={<><Badge value={a.status} /> <Badge value={a.risk_level} title="Risk level" /> · {actionLabel(a.action_type)} · created <Time iso={a.created_at} /></>}
      />
      {error && <div className="state error" role="alert">{errorMessage(error)}</div>}
      {a.status === "APPROVED" && <div className="notice"><span className="spinner" aria-hidden /> Approved. Executing…</div>}
      {a.status === "EXECUTED" && (
        <div className="notice ok" data-testid="executed">
          Executed <Time iso={a.executed_at} />.
          {a.work_order_id && <> Work order: <Link to={`/work-orders/${a.work_order_id}`} data-testid="work-order-link">open work order</Link>.</>}
          {a.purchase_order_id && <> Purchase order <span className="mono" data-testid="purchase-order">{String((a.execution_result?.result_ref as { number?: string } | undefined)?.number ?? short(a.purchase_order_id))}</span> created.</>}
          {a.inventory_movement_id && <> Stock adjusted (movement <span className="mono">{short(a.inventory_movement_id)}</span>).</>}
          {a.action_type === "SCHEDULE_CHANGE" && <> Production order rescheduled.</>}
        </div>
      )}
      {a.status === "EXECUTION_FAILED" && <div className="notice warn">Execution failed: {String(a.execution_result?.error ?? "unknown error")}</div>}
      <div className="grid-2">
        <div className="stack">
          <Card title="Justification">
            <p style={{ whiteSpace: "pre-wrap" }}>{a.justification}</p>
            {a.evidence.length > 0 && (
              <>
                <h3>Evidence</h3>
                <ul className="findings">
                  {a.evidence.map((e, i) => {
                    const ev = e as { ref?: string; tool_key?: string; summary?: string };
                    return (
                      <li key={i}>
                        {ev.ref && a.proposed_by_agent_run_id ? <Link to={`/agent-runs/${a.proposed_by_agent_run_id}#step-${ev.ref.replace(/^T/, "")}`} className="mono">{ev.ref}</Link> : null}{" "}
                        {ev.tool_key ?? ""} {ev.summary ?? (ev.ref ? "" : JSON.stringify(e))}
                      </li>
                    );
                  })}
                </ul>
              </>
            )}
          </Card>
          <Card title="Proposed action">
            <JsonBlock value={a.payload} />
          </Card>
          <Card title="Decisions">
            {a.decisions.length === 0 && <p className="muted">No decisions yet.</p>}
            <ul className="findings">
              {a.decisions.map((d) => (
                <li key={d.decided_by_user_id + d.decided_at}>
                  <Badge value={d.decision === "APPROVE" ? "APPROVED" : "REJECTED"} /> {d.decided_by_name} · <Time iso={d.decided_at} />
                  {d.comment && <div className="muted">“{d.comment}”</div>}
                </li>
              ))}
            </ul>
          </Card>
        </div>
        <div className="stack">
          {a.status === "PENDING" && (
            <Card title="Your decision">
              {a.can_decide ? (
                <>
                  {!a.can_approve && (
                    <p className="notice warn" data-testid="cannot-approve">
                      {a.cannot_approve_reason ?? "You may reject this request but not approve it."}
                    </p>
                  )}
                  <label className="filters" style={{ flexDirection: "column", alignItems: "stretch" }}>
                    Comment (optional)
                    <textarea rows={3} value={comment} onChange={(e) => setComment(e.target.value)} maxLength={2000} />
                  </label>
                  <div className="actions">
                    <button type="button" className="btn primary" disabled={decide.isPending || !a.can_approve} onClick={() => decide.mutate("APPROVE")}>Approve</button>
                    <button type="button" className="btn danger" disabled={decide.isPending} onClick={() => decide.mutate("REJECT")}>Reject</button>
                  </div>
                </>
              ) : (
                <p className="muted" data-testid="cannot-decide">{a.cannot_decide_reason ?? "You cannot decide this request."}</p>
              )}
            </Card>
          )}
          <Card title="Request">
            <KeyValues items={[
              ["Approvals", `${a.approvals_count} of ${a.required_approvals}`],
              ["Amount", money(a.amount)],
              ["Target", `${a.target_type.replace(/_/g, " ")} ${short(a.target_id)}`],
              ["Escalation", typeof a.policy?.senior_reason === "string" ? `${a.policy.senior_reason}; a Plant Manager must approve` : null],
              ["Requested by", a.agent_run ? `${a.agent_run.agent_key} agent` : a.requested_by_name],
              ["Agent run", a.agent_run ? <Link to={`/agent-runs/${a.agent_run.id}`} className="mono">{short(a.agent_run.id)}</Link> : null],
              ["Incident", a.incident_id ? <Link to={`/incidents/${a.incident_id}`}>open incident</Link> : null],
              ["Expires", <Time iso={a.expires_at} />],
              ["Decided", <Time iso={a.decided_at} />],
            ]} />
            <div className="actions" style={{ marginTop: "0.75rem" }}>
              {a.status === "PENDING" && a.requested_by_user_id === me?.user.id && (
                <button type="button" className="btn small" onClick={() => cancel.mutate()} disabled={cancel.isPending}>Cancel request</button>
              )}
              {a.status === "EXECUTION_FAILED" && (
                <button type="button" className="btn small" onClick={() => retry.mutate()} disabled={retry.isPending}>Retry execution</button>
              )}
            </div>
          </Card>
        </div>
      </div>
    </>
  );
}
