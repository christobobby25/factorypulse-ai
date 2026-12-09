import { useQuery } from "@tanstack/react-query";
import { NavLink, Outlet } from "react-router-dom";
import { api } from "../api/client";
import type { Approval, Page } from "../api/types";
import { useSession } from "../auth";
import { useLive } from "../live";

const LIVE_LABEL = { connecting: "Connecting…", live: "Live", reconnecting: "Reconnecting…", offline: "Offline" };

export function Layout() {
  const { me, can, logout } = useSession();
  const live = useLive();
  const pending = useQuery({
    queryKey: ["approval-count"],
    queryFn: () => api<Page<Approval>>("/approvals", { params: { mine: "pending_my_decision", limit: 50 } }),
    enabled: can("approval_request:read"),
  });
  const pendingCount = pending.data?.items.length ?? 0;
  const role = me?.roles[0];
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <img src="/favicon.svg" alt="" /> FactoryPulse AI
        </div>
        <nav className="nav" aria-label="Main">
          {can("telemetry:read") && <NavLink to="/monitoring">Machine monitoring</NavLink>}
          {can("incident:read") && <NavLink to="/incidents">Incidents</NavLink>}
          {can("agent_run:read") && <NavLink to="/agent-runs">Agent activity</NavLink>}
          {can("approval_request:read") && (
            <NavLink to="/approvals">
              Approvals {pendingCount > 0 && <span className="count" aria-label={`${pendingCount} awaiting your decision`}>{pendingCount}</span>}
            </NavLink>
          )}
          {can("maintenance_work_order:read") && <NavLink to="/work-orders">Work orders</NavLink>}
        </nav>
        <div className="who">
          <strong>{me?.user.display_name}</strong>
          {me?.organization.name}
          <div className="muted">{role ? `${role.role_key.replace(/_/g, " ")} · ${role.scope_type.toLowerCase()}` : ""}</div>
          <button type="button" className="btn small" style={{ marginTop: "0.5rem" }} onClick={logout}>
            Sign out
          </button>
        </div>
      </aside>
      <main className="main">
        <div className="topbar">
          <span className={`live live-${live.status}`} aria-live="polite">
            <span className="dot" aria-hidden /> {LIVE_LABEL[live.status]}
          </span>
        </div>
        <Outlet />
      </main>
    </div>
  );
}
