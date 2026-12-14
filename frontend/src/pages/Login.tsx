import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { DemoUser } from "../api/types";
import { useSession } from "../auth";
import { ErrorBox, Loading } from "../components/ui";

/** Sign-in: Entra ID when FP_AUTH_MODE=entra, otherwise a choice of seeded demo identities (local development). */
export function Login() {
  const { mode } = useSession();
  return mode === "entra" ? <EntraLogin /> : <DevLogin />;
}

function EntraLogin() {
  const { login, token, ready, error } = useSession();
  if (ready && token) return <Navigate to="/" replace />;
  return (
    <div className="login">
      <div className="panel card">
        <div className="brand" style={{ color: "var(--text)", padding: 0, marginBottom: "0.5rem" }}>
          <img src="/favicon.svg" alt="" width={28} /> FactoryPulse AI
        </div>
        <h1>Sign in</h1>
        <p className="muted">Sign in with your organization's Microsoft Entra ID account. Your role and scope are assigned in FactoryPulse.</p>
        {error && <div className="state error" role="alert">{error}</div>}
        {!ready ? (
          <Loading label="Completing sign-in…" />
        ) : (
          <button type="button" className="btn primary" onClick={() => void login()} data-testid="login-entra">
            Sign in with Microsoft
          </button>
        )}
      </div>
    </div>
  );
}

const PLATFORM = "factorypulse-platform";

function DevLogin() {
  const { login } = useSession();
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);
  const users = useQuery({ queryKey: ["demo-users"], queryFn: () => api<DemoUser[]>("/dev-auth/users") });
  const byOrg = new Map<string, DemoUser[]>();
  // Tenants first; the platform operator (organizations, break-glass) last.
  const sorted = [...(users.data ?? [])].sort((a, b) => Number(a.org === PLATFORM) - Number(b.org === PLATFORM));
  for (const u of sorted) byOrg.set(u.org, [...(byOrg.get(u.org) ?? []), u]);
  async function choose(u: DemoUser) {
    setError(null);
    try {
      await login(u);
      navigate(u.org === PLATFORM ? "/platform/break-glass" : u.role === "maintenance_manager" || u.role === "plant_manager" ? "/approvals" : "/");
    } catch (e) {
      setError(errorMessage(e));
    }
  }
  return (
    <div className="login">
      <div className="panel card">
        <div className="brand" style={{ color: "var(--text)", padding: 0, marginBottom: "0.5rem" }}>
          <img src="/favicon.svg" alt="" width={28} /> FactoryPulse AI
        </div>
        <h1>Sign in</h1>
        <p className="muted">
          Local development sign-in. Choose a demo identity; each holds one role at one scope. Permissions are enforced by
          the API.
        </p>
        {error && <div className="state error" role="alert">{error}</div>}
        {users.isLoading && <Loading />}
        {users.error && <ErrorBox error={users.error} retry={() => void users.refetch()} />}
        {[...byOrg.entries()].map(([org, list]) => (
          <section key={org} style={{ marginTop: "1rem" }}>
            <h2 style={{ marginBottom: "0.5rem" }}>{list[0]?.name.match(/\((.*)\)$/)?.[1] ?? org}</h2>
            <div className="users">
              {list.map((u) => (
                <button key={u.oid} type="button" className="user" onClick={() => void choose(u)} data-testid={`login-${org}-${u.role}`}>
                  <strong>{u.name.replace(/ \(.*\)$/, "")}</strong>
                  <span className="muted">{u.role.replace(/_/g, " ")} · {u.scope.toLowerCase()}</span>
                </button>
              ))}
            </div>
          </section>
        ))}
      </div>
    </div>
  );
}
