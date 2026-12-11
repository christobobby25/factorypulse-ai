import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, errorMessage, request } from "../api/client";
import type { Department, Factory, Line, Page, Role, RoleAssignment, User } from "../api/types";
import { useSession } from "../auth";
import { label, Pager, QueryState, SearchInput, usePagedList } from "../components/data";
import { Badge, Card, Empty, KeyValues, PageHeader, Time } from "../components/ui";

export function UserList() {
  const { can } = useSession();
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");
  const users = usePagedList<User>("/users", { q: q || undefined, status: status || undefined }, 20);
  return (
    <>
      <PageHeader title="Users" subtitle="People in your organization, their status and their scoped roles. Sign-in itself is managed in Entra ID." />
      <div className="filters">
        <SearchInput value={q} onChange={setQ} placeholder="Name or email" />
        <label>Status
          <select value={status} onChange={(e) => setStatus(e.target.value)}>
            <option value="">any</option><option value="ACTIVE">active</option><option value="DISABLED">disabled</option>
          </select>
        </label>
      </div>
      <div className="grid-2">
        <Card>
          <QueryState query={users.query}>
            {users.items.length === 0 ? <Empty>No users match.</Empty> : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Name</th><th>Email</th><th>Status</th><th>Since</th></tr></thead>
                  <tbody>
                    {users.items.map((u) => (
                      <tr key={u.id}>
                        <td><Link to={`/admin/users/${u.id}`}>{u.display_name}</Link>{u.is_platform_admin && <span className="muted"> · platform</span>}</td>
                        <td>{u.email}</td>
                        <td><Badge value={u.status} /></td>
                        <td><Time iso={u.created_at} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pager page={users.page} next={users.next} prev={users.prev} busy={users.query.isFetching} />
          </QueryState>
        </Card>
        {can("user:create") && <InviteUser />}
      </div>
    </>
  );
}

function InviteUser() {
  const qc = useQueryClient();
  const [form, setForm] = useState({ email: "", display_name: "", entra_object_id: "" });
  const create = useMutation({
    mutationFn: () => api<User>("/users", { method: "POST", body: form }),
    onSuccess: () => {
      setForm({ email: "", display_name: "", entra_object_id: "" });
      void qc.invalidateQueries({ queryKey: ["/users"] });
    },
  });
  const submit = (e: FormEvent) => { e.preventDefault(); create.mutate(); };
  return (
    <Card title="Add a user">
      <form className="stack" onSubmit={submit}>
        <label>Display name<input required value={form.display_name} onChange={(e) => setForm({ ...form, display_name: e.target.value })} /></label>
        <label>Email<input required type="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} /></label>
        <label>Entra object id
          <input required pattern="[0-9a-fA-F-]{36}" title="The user's object id (a GUID) in your Entra tenant" value={form.entra_object_id} onChange={(e) => setForm({ ...form, entra_object_id: e.target.value })} />
        </label>
        <p className="muted small">The user signs in with Entra ID; this only records who they are here. Give them a role next.</p>
        {create.error && <div className="state error" role="alert">{errorMessage(create.error)}</div>}
        {create.data && <div className="state ok" role="status">Added <Link to={`/admin/users/${create.data.id}`}>{create.data.display_name}</Link>.</div>}
        <button type="submit" className="btn primary" disabled={create.isPending}>Add user</button>
      </form>
    </Card>
  );
}

export function UserView() {
  const { id } = useParams();
  const { can, me } = useSession();
  const qc = useQueryClient();
  const user = useQuery({ queryKey: ["user", id], queryFn: () => request<User>(`/users/${id}`) });
  const assignments = useQuery({ queryKey: ["assignments", id], queryFn: () => api<RoleAssignment[]>(`/users/${id}/role-assignments`) });
  const setStatus = useMutation({
    mutationFn: (status: "ACTIVE" | "DISABLED") => request<User>(`/users/${id}`, { method: "PATCH", ifMatch: user.data?.etag, body: { status } }),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ["user", id] }); void qc.invalidateQueries({ queryKey: ["/users"] }); },
  });
  const revoke = useMutation({
    mutationFn: (assignmentId: string) => api<void>(`/role-assignments/${assignmentId}`, { method: "DELETE" }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["assignments", id] }),
  });
  const u = user.data?.data;
  const self = u?.id === me?.user.id;
  return (
    <>
      <PageHeader title={u?.display_name ?? "User"} subtitle={<><Link to="/admin/users">Users</Link>{u ? ` · ${u.email}` : ""}</>} />
      <QueryState query={user}>
        {u && (
          <div className="grid-2">
            <div className="stack">
              <Card title="Role assignments">
                <QueryState query={assignments}>
                  {(assignments.data ?? []).length === 0 ? <Empty>No roles: this user can sign in but see nothing.</Empty> : (
                    <table>
                      <thead><tr><th>Role</th><th>Scope</th><th>Expires</th><th>Granted</th><th /></tr></thead>
                      <tbody>
                        {assignments.data!.map((a) => (
                          <tr key={a.id}>
                            <td>{label(a.role_key)}</td>
                            <td><ScopeName type={a.scope_type} id={a.scope_id} /></td>
                            <td>{a.expires_at ? <Time iso={a.expires_at} /> : "never"}</td>
                            <td><Time iso={a.created_at} /></td>
                            <td>{can("role_assignment:delete") && (
                              <button type="button" className="btn small danger" disabled={revoke.isPending} onClick={() => { if (confirm(`Remove ${label(a.role_key)}?`)) revoke.mutate(a.id); }}>Remove</button>
                            )}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </QueryState>
                {revoke.error && <div className="state error" role="alert">{errorMessage(revoke.error)}</div>}
              </Card>
              {can("role_assignment:create") && <AssignRole userId={u.id} />}
            </div>
            <Card title="Account">
              <KeyValues items={[
                ["Status", <Badge value={u.status} />],
                ["Email", u.email],
                ["Created", <Time iso={u.created_at} />],
                ["Platform admin", u.is_platform_admin ? "yes" : "no"],
              ]} />
              {can("user:update") && !self && (
                <button type="button" className={`btn ${u.status === "ACTIVE" ? "danger" : ""}`} disabled={setStatus.isPending}
                  onClick={() => setStatus.mutate(u.status === "ACTIVE" ? "DISABLED" : "ACTIVE")}>
                  {u.status === "ACTIVE" ? "Disable account" : "Enable account"}
                </button>
              )}
              {self && <p className="muted small">You cannot disable your own account.</p>}
              {setStatus.error && <div className="state error" role="alert">{errorMessage(setStatus.error)}</div>}
            </Card>
          </div>
        )}
      </QueryState>
    </>
  );
}

function useScopes() {
  const factories = useQuery({ queryKey: ["scope-factories"], queryFn: () => api<Page<Factory>>("/factories", { params: { limit: 200 } }) });
  const departments = useQuery({ queryKey: ["scope-departments"], queryFn: () => api<Page<Department>>("/departments", { params: { limit: 200 } }) });
  const lines = useQuery({ queryKey: ["scope-lines"], queryFn: () => api<Page<Line>>("/lines", { params: { limit: 200 } }) });
  return useMemo(() => {
    const f = new Map((factories.data?.items ?? []).map((x) => [x.id, x]));
    const d = new Map((departments.data?.items ?? []).map((x) => [x.id, x]));
    return {
      FACTORY: (factories.data?.items ?? []).map((x) => ({ id: x.id, name: `${x.code} — ${x.name}` })),
      DEPARTMENT: (departments.data?.items ?? []).map((x) => ({ id: x.id, name: `${f.get(x.factory_id)?.code ?? ""} · ${x.name}` })),
      LINE: (lines.data?.items ?? []).map((x) => {
        const dept = d.get(x.department_id);
        return { id: x.id, name: `${dept ? f.get(dept.factory_id)?.code ?? "" : ""} · ${x.code} ${x.name}` };
      }),
    };
  }, [factories.data, departments.data, lines.data]);
}

function ScopeName({ type, id }: { type: string; id: string }) {
  const { me } = useSession();
  const scopes = useScopes();
  if (type === "ORG") return <>{me?.organization.name ?? "organization"}</>;
  if (type === "PLATFORM") return <>platform</>;
  const found = (scopes[type as keyof typeof scopes] ?? []).find((s) => s.id === id);
  return <>{label(type)}: {found?.name ?? id.slice(-8)}</>;
}

function AssignRole({ userId }: { userId: string }) {
  const { me } = useSession();
  const qc = useQueryClient();
  const roles = useQuery({ queryKey: ["roles"], queryFn: () => api<Role[]>("/roles") });
  const scopes = useScopes();
  const [roleKey, setRoleKey] = useState("");
  const [scopeType, setScopeType] = useState("");
  const [scopeId, setScopeId] = useState("");
  const [expires, setExpires] = useState("");
  const role = roles.data?.find((r) => r.key === roleKey);
  const assignable = (roles.data ?? []).filter((r) => r.assignable);
  const options = scopeType === "ORG" ? [{ id: me?.organization.id ?? "", name: me?.organization.name ?? "organization" }] : scopes[scopeType as keyof typeof scopes] ?? [];
  const create = useMutation({
    mutationFn: () => api<RoleAssignment>(`/users/${userId}/role-assignments`, {
      method: "POST",
      body: { role_key: roleKey, scope_type: scopeType, scope_id: scopeType === "ORG" ? me?.organization.id : scopeId, expires_at: expires ? new Date(expires).toISOString() : null },
    }),
    onSuccess: () => { setRoleKey(""); setScopeType(""); setScopeId(""); setExpires(""); void qc.invalidateQueries({ queryKey: ["assignments", userId] }); },
  });
  const submit = (e: FormEvent) => { e.preventDefault(); create.mutate(); };
  return (
    <Card title="Grant a role">
      <form className="stack" onSubmit={submit}>
        <label>Role
          <select required value={roleKey} onChange={(e) => { setRoleKey(e.target.value); setScopeType(""); setScopeId(""); }}>
            <option value="">choose…</option>
            {assignable.map((r) => <option key={r.key} value={r.key}>{r.name}</option>)}
          </select>
        </label>
        {role && (
          <label>Scope
            <select required value={scopeType} onChange={(e) => { setScopeType(e.target.value); setScopeId(""); }}>
              <option value="">choose…</option>
              {role.scope_types.map((t) => <option key={t} value={t}>{label(t)}</option>)}
            </select>
          </label>
        )}
        {scopeType && scopeType !== "ORG" && (
          <label>{label(scopeType)}
            <select required value={scopeId} onChange={(e) => setScopeId(e.target.value)}>
              <option value="">choose…</option>
              {options.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
            </select>
          </label>
        )}
        <label>Expires (optional)<input type="date" value={expires} onChange={(e) => setExpires(e.target.value)} /></label>
        <p className="muted small">You can only grant roles and scopes within your own (no escalation); the API enforces it.</p>
        {create.error && <div className="state error" role="alert">{errorMessage(create.error)}</div>}
        <button type="submit" className="btn primary" disabled={create.isPending || !roleKey || !scopeType}>Grant role</button>
      </form>
    </Card>
  );
}
