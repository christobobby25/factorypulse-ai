import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { NavLink, Outlet, useLocation } from "react-router-dom";
import { api } from "../api/client";
import type { Approval, Page } from "../api/types";
import { useSession } from "../auth";
import { useLive } from "../live";

const ADMIN: [string, string, string][] = [
  ["user:read", "/admin/users", "Users"],
  ["role_assignment:read", "/admin/roles", "Roles and permissions"],
  ["audit_event:read", "/admin/audit", "Audit log"],
  ["simulator:read", "/admin/simulator", "Simulator"],
  ["system_monitoring:read", "/admin/system", "System monitoring"],
];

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
  const [open, setOpen] = useState(false);
  const location = useLocation();
  useEffect(() => setOpen(false), [location.pathname]);
  return (
    <div className="shell">
      <aside className={`sidebar ${open ? "open" : ""}`}>
        <div className="brand">
          <img src="/favicon.svg" alt="" /> FactoryPulse AI
          <button type="button" className="menu-toggle" aria-expanded={open} aria-controls="main-nav" onClick={() => setOpen((o) => !o)}>
            {open ? "Close" : "Menu"}
          </button>
        </div>
        <nav className="nav" id="main-nav" aria-label="Main">
          {can("asset:read") && <NavLink to="/dashboard">Executive dashboard</NavLink>}
          {can("asset:read") && <NavLink to="/twin">Digital twin</NavLink>}
          <div className="group">Operations</div>
          {can("asset:read") && <NavLink to="/lines">Production lines</NavLink>}
          {can("telemetry:read") && <NavLink to="/monitoring">Machine monitoring</NavLink>}
          {can("telemetry:read") && <NavLink to="/maintenance">Predictive maintenance</NavLink>}
          {(can("defect:read") || can("quality_inspection:read")) && <NavLink to="/quality">Quality</NavLink>}
          {(can("supplier:read") || can("purchase_order:read")) && <NavLink to="/supply-chain">Supply chain</NavLink>}
          {can("inventory_item:read") && <NavLink to="/inventory">Inventory</NavLink>}
          <div className="group">Response</div>
          {can("incident:read") && <NavLink to="/incidents">Incidents</NavLink>}
          {can("agent_run:read") && <NavLink to="/agent-runs">Agent activity</NavLink>}
          {can("approval_request:read") && (
            <NavLink to="/approvals">
              Approvals {pendingCount > 0 && <span className="count" aria-label={`${pendingCount} awaiting your decision`}>{pendingCount}</span>}
            </NavLink>
          )}
          {can("maintenance_work_order:read") && <NavLink to="/work-orders">Work orders</NavLink>}
          {can("technician:read") && <NavLink to="/technicians">Technicians</NavLink>}
          {ADMIN.some(([p]) => can(p)) && <div className="group">Administration</div>}
          {ADMIN.filter(([p]) => can(p)).map(([, to, text]) => <NavLink key={to} to={to}>{text}</NavLink>)}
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
