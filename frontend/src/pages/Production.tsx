import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import type { Line, LineHealth, Metric, MetricSummary, ParetoRow, ProductionOrder } from "../api/types";
import { useSession } from "../auth";
import { BarList, FactorySelect, Kpi, label, num, oeeTone, Pager, pct, QueryState, SearchInput, TrendChart, usePagedList } from "../components/data";
import { Badge, Card, Empty, Health, PageHeader, Time } from "../components/ui";

const ORDER_STATUSES = ["", "PLANNED", "RELEASED", "IN_PROGRESS", "COMPLETED", "CANCELLED"];

/** Production Lines: every line in scope with its OEE over the period, searchable and filterable. */
export function LineList() {
  const [factory, setFactory] = useState("");
  const [q, setQ] = useState("");
  const [days, setDays] = useState(7);
  const lines = usePagedList<Line>("/lines", { factory_id: factory || undefined, q: q || undefined }, 25);
  const from = useMemo(() => new Date(Date.now() - days * 86_400_000).toISOString(), [days]);
  const summary = useQuery({
    queryKey: ["metric-summary", "line", days],
    queryFn: () => api<MetricSummary[]>("/production-metrics/summary", { params: { group_by: "line", from } }),
  });
  const byLine = new Map(summary.data?.map((m) => [m.key, m]));
  return (
    <>
      <PageHeader title="Production lines" subtitle="Output, OEE and downtime per line. Open a line for its health, trend and orders." />
      <div className="filters">
        <FactorySelect value={factory} onChange={setFactory} />
        <SearchInput value={q} onChange={setQ} placeholder="Name or code" />
        <label>Period
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {[1, 7, 14, 30].map((d) => <option key={d} value={d}>{d === 1 ? "last 24 h" : `last ${d} days`}</option>)}
          </select>
        </label>
      </div>
      <Card>
        <QueryState query={lines.query}>
          {lines.items.length === 0 ? <Empty>No lines match.</Empty> : (
            <div className="table-wrap">
              <table>
                <thead><tr><th>Line</th><th>Product family</th><th className="num-cell">Target / h</th><th className="num-cell">OEE</th><th className="num-cell">Availability</th><th className="num-cell">Performance</th><th className="num-cell">Quality</th><th className="num-cell">Output</th><th className="num-cell">Downtime</th></tr></thead>
                <tbody>
                  {lines.items.map((l) => {
                    const m = byLine.get(l.id);
                    return (
                      <tr key={l.id}>
                        <td><Link to={`/lines/${l.id}`}>{l.code}</Link><div className="muted">{l.name}</div></td>
                        <td>{l.product_family ?? "—"}</td>
                        <td className="num-cell">{num(l.target_units_per_hour)}</td>
                        <td className="num-cell"><span className={`badge tone-${oeeTone(m?.oee) ?? "neutral"}`}>{pct(m?.oee, 0)}</span></td>
                        <td className="num-cell">{pct(m?.availability, 0)}</td>
                        <td className="num-cell">{pct(m?.performance, 0)}</td>
                        <td className="num-cell">{pct(m?.quality, 1)}</td>
                        <td className="num-cell">{m ? `${num(m.units_produced)} (${pct(m.attainment, 0)})` : "—"}</td>
                        <td className="num-cell">{m ? `${num(m.downtime_minutes / 60)} h` : "—"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          <Pager page={lines.page} next={lines.next} prev={lines.prev} busy={lines.query.isFetching} />
        </QueryState>
      </Card>
    </>
  );
}

export function LineView() {
  const { id = "" } = useParams();
  const { can } = useSession();
  const [granularity, setGranularity] = useState<"HOUR" | "SHIFT" | "DAY">("SHIFT");
  const [status, setStatus] = useState("");
  const line = useQuery({ queryKey: ["line", id], queryFn: () => api<Line>(`/lines/${id}`) });
  const span = granularity === "HOUR" ? 2 : 14;
  const from = useMemo(() => new Date(Date.now() - span * 86_400_000).toISOString(), [span]);
  const metrics = useQuery({
    queryKey: ["metrics", id, granularity],
    queryFn: () => api<Metric[]>("/production-metrics", { params: { line_id: id, granularity, from } }),
    enabled: can("production_metric:read"),
  });
  const health = useQuery({
    queryKey: ["line-health", id],
    queryFn: () => api<LineHealth>(`/lines/${id}/health`),
    enabled: can("telemetry:read"),
    refetchInterval: 30_000,
  });
  const pareto = useQuery({
    queryKey: ["pareto", "line", id],
    queryFn: () => api<ParetoRow[]>("/defects/pareto", { params: { line_id: id, group_by: "defect_code", limit: 6, from: new Date(Date.now() - 7 * 86_400_000).toISOString() } }),
    enabled: can("defect:read"),
  });
  const orders = usePagedList<ProductionOrder>("/production-orders", { line_id: id, status: status || undefined }, 10, can("production_order:read"));
  const m = metrics.data ?? [];
  const totals = useMemo(() => {
    const produced = m.reduce((a, r) => a + r.units_produced, 0), target = m.reduce((a, r) => a + r.units_target, 0);
    const oee = m.filter((r) => r.oee != null);
    return { produced, target, oee: oee.length ? oee.reduce((a, r) => a + r.oee! * r.units_target, 0) / oee.reduce((a, r) => a + r.units_target, 0) : null, down: m.reduce((a, r) => a + r.downtime_minutes, 0) };
  }, [m]);
  const fmtLabel = (iso: string) => {
    const d = new Date(iso);
    return granularity === "DAY" ? d.toLocaleDateString(undefined, { month: "2-digit", day: "2-digit" }) : d.toLocaleString(undefined, { day: "2-digit", hour: "2-digit" });
  };
  return (
    <QueryState query={line}>
      {line.data && (
        <>
          <PageHeader title={`${line.data.code} — ${line.data.name}`} subtitle={<><Link to="/lines">Production lines</Link> · target {line.data.target_units_per_hour} units/h · <Link to={`/twin?root=${id}`}>digital twin</Link></>} />
          <div className="kpis">
            <Kpi title={`OEE (${span} days)`.replace("2 days", "48 h")} value={pct(totals.oee)} tone={oeeTone(totals.oee)} />
            <Kpi title="Output vs target" value={pct(totals.target ? totals.produced / totals.target : null, 0)} hint={`${num(totals.produced)} of ${num(totals.target)}`} />
            <Kpi title="Downtime" value={`${num(totals.down / 60)} h`} />
            {health.data && <Kpi title="Availability (24 h, live)" value={pct(health.data.availability)} hint={`${health.data.machines.length} machines`} />}
          </div>
          <div className="grid-2">
            <Card title="OEE trend" actions={
              <div className="tabs" role="tablist" style={{ margin: 0, border: 0 }}>
                {(["HOUR", "SHIFT", "DAY"] as const).map((g) => <button key={g} type="button" role="tab" aria-selected={granularity === g} className={granularity === g ? "active" : ""} onClick={() => setGranularity(g)}>{label(g)}</button>)}
              </div>
            }>
              <QueryState query={metrics}>
                <TrendChart percent series={[
                  { name: "OEE", points: m.map((r) => ({ label: fmtLabel(r.period_start), value: r.oee })) },
                  { name: "Availability", points: m.map((r) => ({ label: fmtLabel(r.period_start), value: r.availability })) },
                  { name: "Performance", points: m.map((r) => ({ label: fmtLabel(r.period_start), value: r.performance })) },
                  { name: "Quality", points: m.map((r) => ({ label: fmtLabel(r.period_start), value: r.quality })) },
                ]} />
              </QueryState>
            </Card>
            <Card title="Top defects (7 days)" actions={<Link to={`/quality?line=${id}`}>Quality</Link>}>
              <QueryState query={pareto}>
                <BarList items={(pareto.data ?? []).map((r) => ({ key: r.key, label: r.label, value: r.defect_units, note: `${Math.round(r.share * 100)}%` }))} />
              </QueryState>
            </Card>
          </div>
          {can("telemetry:read") && (
            <Card title="Machines (live, 24 h)" className="section-gap">
              <QueryState query={health}>
                {health.data && (health.data.machines.length === 0 ? <Empty>No machines.</Empty> : (
                  <div className="table-wrap">
                    <table>
                      <thead><tr><th>Machine</th><th>State</th><th>Health</th><th className="num-cell">Availability</th><th className="num-cell">Max temp.</th><th className="num-cell">Max vib.</th><th className="num-cell">Anomalies</th></tr></thead>
                      <tbody>
                        {health.data.machines.map((mc) => (
                          <tr key={mc.machine_id}>
                            <td><Link to={`/monitoring?machine=${mc.machine_id}`}>{mc.asset_tag}</Link><div className="muted">{mc.name}</div></td>
                            <td>{mc.state ? <Badge value={mc.state} /> : <span className="muted">no data</span>}</td>
                            <td>{mc.health_score != null ? <Health score={mc.health_score} /> : "—"}</td>
                            <td className="num-cell">{pct(mc.availability, 0)}</td>
                            <td className="num-cell">{mc.max_temperature != null ? `${mc.max_temperature.toFixed(1)} °C` : "—"}</td>
                            <td className="num-cell">{mc.max_vibration != null ? `${mc.max_vibration.toFixed(2)} mm/s` : "—"}</td>
                            <td className="num-cell">{mc.anomalies}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ))}
              </QueryState>
            </Card>
          )}
          {can("production_order:read") && (
            <Card title="Production orders" className="section-gap" actions={
              <select value={status} onChange={(e) => setStatus(e.target.value)} aria-label="Order status">
                {ORDER_STATUSES.map((st) => <option key={st} value={st}>{st ? label(st) : "any status"}</option>)}
              </select>
            }>
              <QueryState query={orders.query}>
                {orders.items.length === 0 ? <Empty>No orders.</Empty> : (
                  <div className="table-wrap">
                    <table>
                      <thead><tr><th>Order</th><th>SKU</th><th>Status</th><th className="num-cell">Progress</th><th>Planned</th><th>Due</th><th className="num-cell">Priority</th></tr></thead>
                      <tbody>
                        {orders.items.map((o) => (
                          <tr key={o.id}>
                            <td className="mono">{o.order_number}</td>
                            <td>{o.sku}</td>
                            <td><Badge value={o.status} /></td>
                            <td className="num-cell">{num(o.quantity_completed)} / {num(o.quantity_planned)}</td>
                            <td><Time iso={o.planned_start} /> → <Time iso={o.planned_end} /></td>
                            <td><Time iso={o.due_at} /></td>
                            <td className="num-cell">{o.priority}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                <Pager page={orders.page} next={orders.next} prev={orders.prev} busy={orders.query.isFetching} />
              </QueryState>
            </Card>
          )}
        </>
      )}
    </QueryState>
  );
}
