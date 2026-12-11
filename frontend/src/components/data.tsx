import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useEffect, useState } from "react";
import { api } from "../api/client";
import type { Factory, Page } from "../api/types";
import { ErrorBox, Loading } from "./ui";

type Params = Record<string, string | number | boolean | null | undefined>;

/** A cursor-paginated list: the API returns `next_cursor`; we keep the cursors of earlier pages to go back. */
export function usePagedList<T>(path: string, params: Params, pageSize = 25, enabled = true) {
  const key = JSON.stringify(params);
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  useEffect(() => setCursors([null]), [key]); // a new filter starts again at page 1
  const cursor = cursors[cursors.length - 1] ?? null;
  const query = useQuery({
    queryKey: [path, key, cursor, pageSize],
    queryFn: () => api<Page<T>>(path, { params: { ...params, cursor, limit: pageSize } }),
    enabled,
    placeholderData: (prev) => prev,
  });
  return {
    query,
    items: query.data?.items ?? [],
    page: cursors.length,
    next: query.data?.next_cursor ? () => setCursors((c) => [...c, query.data!.next_cursor]) : undefined,
    prev: cursors.length > 1 ? () => setCursors((c) => c.slice(0, -1)) : undefined,
  };
}

export function Pager({ page, next, prev, busy }: { page: number; next?: () => void; prev?: () => void; busy?: boolean }) {
  if (!next && !prev) return null;
  return (
    <nav className="pager" aria-label="Pagination">
      <button type="button" className="btn small" onClick={prev} disabled={!prev || busy}>← Previous</button>
      <span className="muted">Page {page}</span>
      <button type="button" className="btn small" onClick={next} disabled={!next || busy}>Next →</button>
    </nav>
  );
}

/** Text search that waits for the user to pause before querying. */
export function SearchInput({ value, onChange, placeholder = "Search…", label = "Search" }: { value: string; onChange: (v: string) => void; placeholder?: string; label?: string }) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  useEffect(() => {
    if (draft === value) return;
    const t = setTimeout(() => onChange(draft), 300);
    return () => clearTimeout(t);
  }, [draft, value, onChange]);
  return (
    <label>{label}
      <input type="search" value={draft} placeholder={placeholder} onChange={(e) => setDraft(e.target.value)} />
    </label>
  );
}

/** The factories in the caller's scope, for filter selects. */
export function useFactories() {
  return useQuery({ queryKey: ["factories"], queryFn: () => api<Page<Factory>>("/factories", { params: { limit: 100 } }), staleTime: 300_000 });
}

export function FactorySelect({ value, onChange, allLabel = "all factories" }: { value: string; onChange: (v: string) => void; allLabel?: string }) {
  const factories = useFactories();
  return (
    <label>Factory
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{allLabel}</option>
        {factories.data?.items.map((f) => <option key={f.id} value={f.id}>{f.code} — {f.name}</option>)}
      </select>
    </label>
  );
}

export function QueryState({ query, children }: { query: { isLoading: boolean; error: unknown; refetch: () => unknown }; children?: ReactNode }) {
  if (query.isLoading) return <Loading />;
  if (query.error) return <ErrorBox error={query.error} retry={() => void query.refetch()} />;
  return <>{children}</>;
}

// ---------------------------------------------------------------- formatting

export const pct = (v: number | null | undefined, digits = 1) => (v == null ? "—" : `${(v * 100).toFixed(digits)}%`);
export const num = (v: number | null | undefined) => (v == null ? "—" : Math.round(v).toLocaleString());
export const money = (v: number | null | undefined, currency = "USD") =>
  v == null ? "—" : v.toLocaleString(undefined, { style: "currency", currency, maximumFractionDigits: 0 });
export const label = (s: string | null | undefined) => (s ? s.toLowerCase().replace(/_/g, " ") : "—");

export function Kpi({ title, value, hint, tone }: { title: string; value: ReactNode; hint?: ReactNode; tone?: "ok" | "warn" | "critical" }) {
  return (
    <div className={`kpi ${tone ? `kpi-${tone}` : ""}`}>
      <div className="k">{title}</div>
      <div className="v">{value}</div>
      {hint && <div className="h">{hint}</div>}
    </div>
  );
}

export const oeeTone = (v: number | null | undefined) => (v == null ? undefined : v >= 0.75 ? "ok" : v >= 0.6 ? "warn" : "critical");

// ---------------------------------------------------------------- charts (plain SVG, no dependency)

export interface Point { label: string; value: number | null }

/** One or more series over the same labels, values 0..max (or 0..1 as a percentage). */
export function TrendChart({ series, percent = false, height = 170, target }: { series: { name: string; points: Point[]; tone?: string }[]; percent?: boolean; height?: number; target?: number }) {
  const labels = series[0]?.points.map((p) => p.label) ?? [];
  const values = series.flatMap((s) => s.points.map((p) => p.value)).filter((v): v is number => v != null);
  if (labels.length < 2 || values.length === 0) return <p className="muted">Not enough data in this period.</p>;
  const W = 640, H = height, P = { l: 40, r: 10, t: 10, b: 24 };
  const hi = percent ? 1 : Math.max(...values, target ?? 0) * 1.1 || 1;
  const lo = percent ? Math.max(0, Math.floor((Math.min(...values) - 0.1) * 10) / 10) : 0;
  const x = (i: number) => P.l + (i / (labels.length - 1)) * (W - P.l - P.r);
  const y = (v: number) => H - P.b - ((v - lo) / (hi - lo || 1)) * (H - P.t - P.b);
  const fmt = (v: number) => (percent ? `${Math.round(v * 100)}%` : v >= 1000 ? `${(v / 1000).toFixed(1)}k` : `${Math.round(v)}`);
  const ticks = [lo, (lo + hi) / 2, hi];
  const every = Math.ceil(labels.length / 8);
  return (
    <figure className="chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={series.map((s) => s.name).join(", ")}>
        {ticks.map((t) => (
          <g key={t}>
            <line className="grid" x1={P.l} x2={W - P.r} y1={y(t)} y2={y(t)} />
            <text className="axis" x={P.l - 6} y={y(t) + 3} textAnchor="end">{fmt(t)}</text>
          </g>
        ))}
        {labels.map((l, i) => ((i % every === 0 && labels.length - 1 - i >= every / 2) || i === labels.length - 1) && (
          <text key={l + i} className="axis" x={x(i)} y={H - 6} textAnchor={labels.length > 1 && i === labels.length - 1 ? "end" : "middle"}>{l}</text>
        ))}
        {target != null && <line className="limit warn" x1={P.l} x2={W - P.r} y1={y(target)} y2={y(target)} />}
        {series.map((s, si) => {
          const d = s.points.map((p, i) => (p.value == null ? "" : `${i && s.points[i - 1]?.value != null ? "L" : "M"}${x(i).toFixed(1)},${y(p.value).toFixed(1)}`)).join("");
          return (
            <g key={s.name}>
              <path className={`line series-${s.tone ?? si}`} d={d} />
              {s.points.map((p, i) => p.value != null && <circle key={i} className={`dot series-${s.tone ?? si}`} cx={x(i)} cy={y(p.value)} r={2.5}><title>{`${s.name} ${p.label}: ${fmt(p.value)}`}</title></circle>)}
            </g>
          );
        })}
      </svg>
      {series.length > 1 && (
        <figcaption className="legend">
          {series.map((s, si) => <span key={s.name}><i className={`swatch series-${s.tone ?? si}`} /> {s.name}</span>)}
        </figcaption>
      )}
    </figure>
  );
}

/** Horizontal bars scaled to the largest value, e.g. a Pareto. */
export function BarList({ items, format = num }: { items: { key: string; label: ReactNode; value: number; note?: ReactNode; tone?: string }[]; format?: (v: number) => string }) {
  if (items.length === 0) return <p className="muted">Nothing in this period.</p>;
  const max = Math.max(...items.map((i) => i.value)) || 1;
  return (
    <ul className="bars">
      {items.map((i) => (
        <li key={i.key}>
          <span className="bl">{i.label}</span>
          <span className="bt"><span className={`bb ${i.tone ? `tone-${i.tone}` : ""}`} style={{ width: `${Math.max(2, (i.value / max) * 100)}%` }} /></span>
          <span className="bv">{format(i.value)}{i.note && <span className="muted"> {i.note}</span>}</span>
        </li>
      ))}
    </ul>
  );
}
