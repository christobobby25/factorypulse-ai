import { type ReactNode, useEffect, useState } from "react";
import { errorMessage } from "../api/client";

const TONES: Record<string, string> = {
  // severities
  LOW: "neutral",
  MEDIUM: "warn",
  HIGH: "danger",
  CRITICAL: "critical",
  // machine states
  RUNNING: "ok",
  IDLE: "neutral",
  STOPPED: "neutral",
  FAULT: "critical",
  MAINTENANCE: "info",
  OFFLINE: "danger",
  // incidents
  OPEN: "danger",
  INVESTIGATING: "warn",
  MITIGATING: "info",
  RESOLVED: "ok",
  // runs
  QUEUED: "neutral",
  SUCCEEDED: "ok",
  FAILED: "critical",
  TIMED_OUT: "danger",
  CANCELLED: "neutral",
  BUDGET_EXCEEDED: "danger",
  // approvals
  PENDING: "warn",
  APPROVED: "info",
  REJECTED: "neutral",
  EXPIRED: "neutral",
  EXECUTED: "ok",
  EXECUTION_FAILED: "critical",
  // work orders
  REQUESTED: "warn",
  SCHEDULED: "info",
  IN_PROGRESS: "warn",
  COMPLETED: "ok",
  // M8: users, simulator runs, workers, audit outcomes
  ACTIVE: "ok",
  DISABLED: "neutral",
  STOPPING: "warn",
  UP: "ok",
  STALE: "warn",
  NOT_SEEN: "critical",
  SUCCESS: "ok",
  DENIED: "critical",
  ERROR: "danger",
  // authz
  ALLOW: "ok",
  DENY: "critical",
};

export function Badge({ value, title }: { value: string | null | undefined; title?: string }) {
  if (!value) return null;
  const label = value.replace(/_/g, " ").toLowerCase();
  return (
    <span className={`badge tone-${TONES[value] ?? "neutral"}`} title={title ?? value} data-value={value}>
      {label}
    </span>
  );
}

export function PageHeader({ title, subtitle, actions }: { title: ReactNode; subtitle?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
        {subtitle && <p className="muted">{subtitle}</p>}
      </div>
      {actions && <div className="actions">{actions}</div>}
    </header>
  );
}

export function Card({ title, actions, children, className }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`card ${className ?? ""}`}>
      {(title || actions) && (
        <div className="card-head">
          {title && <h2>{title}</h2>}
          {actions}
        </div>
      )}
      {children}
    </section>
  );
}

export function Loading({ label = "Loading…" }: { label?: string }) {
  return (
    <div className="state" role="status">
      <span className="spinner" aria-hidden /> {label}
    </div>
  );
}

export function ErrorBox({ error, retry }: { error: unknown; retry?: () => void }) {
  return (
    <div className="state error" role="alert">
      <strong>Something went wrong.</strong> {errorMessage(error)}
      {retry && (
        <button type="button" className="btn small" onClick={retry}>
          Retry
        </button>
      )}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="state empty">{children}</div>;
}

export function KeyValues({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="kv">
      {items.map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v ?? <span className="muted">—</span>}</dd>
        </div>
      ))}
    </dl>
  );
}

function useNow(intervalMs = 15_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(t);
  }, [intervalMs]);
  return now;
}

export function formatAgo(iso: string, now = Date.now()): string {
  const s = Math.round((now - new Date(iso).getTime()) / 1000);
  const abs = Math.abs(s);
  const unit = abs < 60 ? [abs, "s"] : abs < 3600 ? [Math.round(abs / 60), "min"] : abs < 86400 ? [Math.round(abs / 3600), "h"] : [Math.round(abs / 86400), "d"];
  return s >= 0 ? `${unit[0]} ${unit[1]} ago` : `in ${unit[0]} ${unit[1]}`;
}

export function Time({ iso }: { iso: string | null | undefined }) {
  const now = useNow();
  if (!iso) return <span className="muted">—</span>;
  return (
    <time dateTime={iso} title={new Date(iso).toLocaleString()}>
      {formatAgo(iso, now)}
    </time>
  );
}

export function JsonBlock({ value }: { value: unknown }) {
  return <pre className="json">{JSON.stringify(value, null, 2)}</pre>;
}

export function Health({ score }: { score: number }) {
  const tone = score >= 80 ? "ok" : score >= 50 ? "warn" : "critical";
  return (
    <span className="health" title={`Health score ${score}`}>
      <span className={`bar tone-${tone}`} style={{ width: `${Math.max(2, score)}%` }} />
      <span className="num">{Math.round(score)}</span>
    </span>
  );
}

export function short(id: string | null | undefined): string {
  return id ? id.slice(-8) : "—";
}
