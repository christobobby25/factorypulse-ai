import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import type { Defect, Inspection, Line, Page, ParetoRow } from "../api/types";
import { useSession } from "../auth";
import { BarList, FactorySelect, Kpi, label, num, Pager, pct, QueryState, usePagedList } from "../components/data";
import { Badge, Card, Empty, PageHeader, Time } from "../components/ui";

const GROUPS = ["defect_code", "category", "machine", "lot", "supplier", "line"] as const;
const CATEGORIES = ["", "DIMENSIONAL", "SURFACE", "MATERIAL", "ASSEMBLY", "FUNCTIONAL"];

/** Quality: the defect Pareto by any dimension, then the defect and inspection records behind it. */
export function QualityPage() {
  const { can } = useSession();
  const [params, setParams] = useSearchParams();
  const [factory, setFactory] = useState("");
  const line = params.get("line") ?? "";
  const [group, setGroup] = useState<(typeof GROUPS)[number]>("defect_code");
  const [days, setDays] = useState(7);
  const [category, setCategory] = useState("");
  const [result, setResult] = useState("");
  const from = useMemo(() => new Date(Date.now() - days * 86_400_000).toISOString(), [days]);
  const lines = useQuery({ queryKey: ["lines-all", factory], queryFn: () => api<Page<Line>>("/lines", { params: { factory_id: factory || undefined, limit: 100 } }) });
  const pareto = useQuery({
    queryKey: ["pareto", group, factory, line, days],
    queryFn: () => api<ParetoRow[]>("/defects/pareto", { params: { group_by: group, factory_id: line ? undefined : factory || undefined, line_id: line || undefined, from, limit: 12 } }),
    enabled: can("defect:read"),
  });
  const defects = usePagedList<Defect>("/defects", { line_id: line || undefined, category: category || undefined, since: from }, 15, can("defect:read"));
  const inspections = usePagedList<Inspection>("/quality-inspections", { line_id: line || undefined, result: result || undefined }, 10, can("quality_inspection:read"));
  const rows = pareto.data ?? [];
  const total = rows.reduce((a, r) => a + r.defect_units, 0);
  const lineName = (id: string) => lines.data?.items.find((l) => l.id === id)?.code ?? id.slice(-6);
  const setLine = (v: string) => setParams((p) => { if (v) p.set("line", v); else p.delete("line"); return p; });
  return (
    <>
      <PageHeader title="Quality" subtitle="Where defects come from: by code, category, machine, material lot, supplier or line." />
      <div className="filters">
        <FactorySelect value={factory} onChange={(v) => { setFactory(v); setLine(""); }} />
        <label>Line
          <select value={line} onChange={(e) => setLine(e.target.value)}>
            <option value="">all lines</option>
            {lines.data?.items.map((l) => <option key={l.id} value={l.id}>{l.code} — {l.name}</option>)}
          </select>
        </label>
        <label>Period
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {[1, 7, 14, 30].map((d) => <option key={d} value={d}>{d === 1 ? "last 24 h" : `last ${d} days`}</option>)}
          </select>
        </label>
      </div>
      <div className="grid-2">
        <Card title="Defect Pareto" actions={
          <select value={group} onChange={(e) => setGroup(e.target.value as (typeof GROUPS)[number])} aria-label="Group by">
            {GROUPS.map((g) => <option key={g} value={g}>by {label(g)}</option>)}
          </select>
        }>
          <QueryState query={pareto}>
            <BarList items={rows.map((r, i) => ({ key: r.key, label: r.label, value: r.defect_units, note: `${pct(r.share, 0)} · cum. ${pct(r.cumulative_share, 0)}`, tone: i === 0 && r.share >= 0.5 ? "critical" : undefined }))} />
          </QueryState>
        </Card>
        <div className="kpis" style={{ gridTemplateColumns: "1fr", marginBottom: 0 }}>
          <Kpi title="Defect units" value={pareto.data ? num(total) : "—"} hint={pareto.data ? `${rows.length} ${label(group)} groups` : "loading"} />
          {rows[0] && <Kpi title={`Top ${label(group)}`} value={rows[0].label} hint={`${pct(rows[0].share, 0)} of defect units`} tone={rows[0].share >= 0.5 ? "critical" : rows[0].share >= 0.3 ? "warn" : undefined} />}
        </div>
      </div>
      {can("defect:read") && (
        <Card title="Defects" className="section-gap" actions={
          <select value={category} onChange={(e) => setCategory(e.target.value)} aria-label="Category">
            {CATEGORIES.map((c) => <option key={c} value={c}>{c ? label(c) : "any category"}</option>)}
          </select>
        }>
          <QueryState query={defects.query}>
            {defects.items.length === 0 ? <Empty>No defects in this period.</Empty> : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Code</th><th>Category</th><th>Severity</th><th className="num-cell">Units</th><th>Line</th><th>Notes</th><th>Detected</th></tr></thead>
                  <tbody>
                    {defects.items.map((d) => (
                      <tr key={d.id}>
                        <td className="mono">{d.defect_code}</td>
                        <td>{label(d.category)}</td>
                        <td><Badge value={d.severity} /></td>
                        <td className="num-cell">{d.quantity}</td>
                        <td><Link to={`/lines/${d.line_id}`}>{lineName(d.line_id)}</Link></td>
                        <td className="muted">{d.notes ?? ""}</td>
                        <td><Time iso={d.detected_at} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pager page={defects.page} next={defects.next} prev={defects.prev} busy={defects.query.isFetching} />
          </QueryState>
        </Card>
      )}
      {can("quality_inspection:read") && (
        <Card title="Inspections" className="section-gap" actions={
          <select value={result} onChange={(e) => setResult(e.target.value)} aria-label="Result">
            {["", "PASS", "FAIL", "CONDITIONAL"].map((r) => <option key={r} value={r}>{r ? label(r) : "any result"}</option>)}
          </select>
        }>
          <QueryState query={inspections.query}>
            {inspections.items.length === 0 ? <Empty>No inspections.</Empty> : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Type</th><th>Result</th><th>Line</th><th className="num-cell">Sample</th><th className="num-cell">Defective</th><th className="num-cell">Rate</th><th>Inspected</th></tr></thead>
                  <tbody>
                    {inspections.items.map((q) => (
                      <tr key={q.id}>
                        <td>{label(q.inspection_type)}</td>
                        <td><Badge value={q.result} /></td>
                        <td><Link to={`/lines/${q.line_id}`}>{lineName(q.line_id)}</Link></td>
                        <td className="num-cell">{q.sample_size}</td>
                        <td className="num-cell">{q.defective_units}</td>
                        <td className="num-cell">{pct(q.defect_rate)}</td>
                        <td><Time iso={q.inspected_at} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pager page={inspections.page} next={inspections.next} prev={inspections.prev} busy={inspections.query.isFetching} />
          </QueryState>
        </Card>
      )}
    </>
  );
}
