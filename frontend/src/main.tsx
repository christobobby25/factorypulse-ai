import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { ApiError } from "./api/client";
import { SessionProvider, useSession } from "./auth";
import { Layout } from "./components/Layout";
import { Loading } from "./components/ui";
import { LiveProvider } from "./live";
import { AuditPage, RolesPage, SimulatorPage, SystemPage, TechniciansPage } from "./pages/Admin";
import { BreakGlassPage, UsagePage } from "./pages/Hardening";
import { AgentRunList, AgentRunView } from "./pages/AgentRuns";
import { ApprovalList, ApprovalView } from "./pages/Approvals";
import { IncidentList, IncidentView } from "./pages/Incidents";
import { Login } from "./pages/Login";
import { Dashboard } from "./pages/Dashboard";
import { MaintenancePage } from "./pages/Maintenance";
import { Monitoring } from "./pages/Monitoring";
import { LineList, LineView } from "./pages/Production";
import { QualityPage } from "./pages/Quality";
import { InventoryPage, SupplyPage } from "./pages/Supply";
import { TwinPage } from "./pages/Twin";
import { UserList, UserView } from "./pages/Users";
import { WorkOrderList, WorkOrderView } from "./pages/WorkOrders";
import "./styles.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      // 4xx answers are final (and a 404 may mean "outside your scope"); retry only transient failures.
      retry: (count, err) => !(err instanceof ApiError && err.problem.status < 500) && count < 2,
    },
  },
});

function Authed({ children }: { children: ReactNode }) {
  const { token, me, loading, ready } = useSession();
  if (!ready) return <Loading label="Signing in…" />;
  if (!token) return <Navigate to="/login" replace />;
  if (loading || !me) return <Loading label="Signing in…" />;
  return <LiveProvider token={token}>{children}</LiveProvider>;
}

function Home() {
  const { can, me, breakGlass } = useSession();
  if (me?.user.is_platform_admin && !breakGlass) return <Navigate to="/platform/break-glass" replace />;
  return <Navigate to={can("asset:read") ? "/dashboard" : can("telemetry:read") ? "/monitoring" : can("approval_request:read") ? "/approvals" : "/incidents"} replace />;
}

function App() {
  return (
    <Routes>
      <Route path="/login" element={<Login />} />
      <Route element={<Authed><Layout /></Authed>}>
        <Route index element={<Home />} />
        <Route path="dashboard" element={<Dashboard />} />
        <Route path="factories/:id" element={<Dashboard />} />
        <Route path="lines" element={<LineList />} />
        <Route path="lines/:id" element={<LineView />} />
        <Route path="maintenance" element={<MaintenancePage />} />
        <Route path="quality" element={<QualityPage />} />
        <Route path="supply-chain" element={<SupplyPage />} />
        <Route path="inventory" element={<InventoryPage />} />
        <Route path="twin" element={<TwinPage />} />
        <Route path="monitoring" element={<Monitoring />} />
        <Route path="incidents" element={<IncidentList />} />
        <Route path="incidents/:id" element={<IncidentView />} />
        <Route path="agent-runs" element={<AgentRunList />} />
        <Route path="agent-runs/:id" element={<AgentRunView />} />
        <Route path="approvals" element={<ApprovalList />} />
        <Route path="approvals/:id" element={<ApprovalView />} />
        <Route path="work-orders" element={<WorkOrderList />} />
        <Route path="work-orders/:id" element={<WorkOrderView />} />
        <Route path="technicians" element={<TechniciansPage />} />
        <Route path="admin/users" element={<UserList />} />
        <Route path="admin/users/:id" element={<UserView />} />
        <Route path="admin/roles" element={<RolesPage />} />
        <Route path="admin/audit" element={<AuditPage />} />
        <Route path="admin/simulator" element={<SimulatorPage />} />
        <Route path="admin/system" element={<SystemPage />} />
        <Route path="ai-usage" element={<UsagePage />} />
        <Route path="platform/break-glass" element={<BreakGlassPage />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <SessionProvider>
          <App />
        </SessionProvider>
      </BrowserRouter>
    </QueryClientProvider>
  </StrictMode>,
);
