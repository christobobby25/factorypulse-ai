import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api } from "../api/client";
import type { DashboardSummary, Factory, ProductionTotals } from "../api/types";
import { BarList, Kpi, label, money, num, oeeTone, pct, QueryState, TrendChart } from "../components/data";
import { Badge, Card, Empty, Health, PageHeader } from "../components/ui";

const SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW"];
const PERIODS = [1, 7, 14, 30];

/** Executive Dashboard (whole scope) and Factory Overview (`/factories/:id`): one read model, `GET /dashboards/summary`. */
export function Dashboard() {
  const { id } = useParams();
  const [days, setDays] = useState(id ? 1 : 7);
  const summary = useQuery({
    queryKey: ["dashboard", id ?? "", days],
    queryFn: () => api<DashboardSummary>("/dashboards/summary", { params: { factory_id: id, days } }),
    refetchInterval: 60_000,
  });
  const factory = useQuery({
    queryKey: ["factory", id],
    queryFn: () => api<Factory>(`/factories/${id}`),
    enabled: !!id,
  });
  const s = summary.data;
  const title = id ? factory.data ? `${factory.data.code} — ${factory.data.name}` : "Factory overview" : "Executive dashboard";
  return (
    <>
      <PageHeader
        title={title}
        subtitle={id ? <>Factory overview · <Link to="/dashboard">all factories</Link> · <Link to={`/twin?root=${id}`}>digital twin</Link></> : "Operations across every factory in your scope."}
        actions={
          <label style={{ flexDirection: "row", alignItems: "center", gap: "0.4rem" }}>Period
            <select value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label="Period">
              {PERIODS.map((d) => <option key={d} value={d}>{d === 1 ? "last 24 h" : `last ${d} days`}</option>)}
            </select>
          </label>
        }
      />
      <QueryState query={summary}>
        {s && <Sections s={s} factoryView={!!id} days={days} />}
      </QueryState>
    </>
  );
}

function Sections({ s, factoryView, days }: { s: DashboardSummary; factoryView: boolean; days: number }) {
  const p = s.production;
  const openIncidents = s.incidents ? Object.values(s.incidents.open_by_severity).reduce((a, b) => a + b, 0) : 0;
  const serious = s.incidents ? (s.incidents.open_by_severity.CRITICAL ?? 0) + (s.incidents.open_by_severity.HIGH ?? 0) : 0;
  const atRisk = s.supply ? (s.supply.at_risk_by_severity.CRITICAL ?? 0) + (s.supply.at_risk_by_severity.HIGH ?? 0) : 0;
  return (
    <>
      <div className="kpis" data-testid="kpis">
        {p && <Kpi title="OEE" value={pct(p.totals.oee)} tone={oeeTone(p.totals.oee)} hint={`A ${pct(p.totals.availability, 0)} · P ${pct(p.totals.performance, 0)} · Q ${pct(p.totals.quality, 0)}`} />}
        {p && <Kpi title="Output vs target" value={pct(p.totals.attainment, 0)} hint={`${num(p.totals.units_produced)} of ${num(p.totals.units_target)} units`} tone={p.totals.attainment == null ? undefined : p.totals.attainment >= 0.9 ? "ok" : p.totals.attainment >= 0.75 ? "warn" : "critical"} />}
        {p && <Kpi title="Downtime" value={`${num(p.totals.downtime_minutes / 60)} h`} hint={`scrap ${num(p.totals.units_scrapped)} units`} />}
        {s.incidents && <Kpi title="Open incidents" value={openIncidents} tone={serious ? "critical" : openIncidents ? "warn" : "ok"} hint={`${serious} high or critical`} />}
        {s.fleet && <Kpi title="Machine health" value={s.fleet.mean_health == null ? "—" : Math.round(s.fleet.mean_health)} tone={s.fleet.below_60 ? "warn" : s.fleet.reporting ? "ok" : undefined} hint={s.fleet.reporting ? `${s.fleet.reporting}/${s.fleet.machines} reporting · ${s.fleet.below_60} below 60` : "no live telemetry"} />}
        {s.supply && <Kpi title="Stock-out risk" value={atRisk} tone={atRisk ? "critical" : "ok"} hint={`${s.supply.at_risk_by_severity.MEDIUM ?? 0} more at medium risk`} />}
        {s.quality && <Kpi title="Defect rate" value={pct(s.quality.defect_rate)} hint={`${num(s.quality.defect_units)} defect units`} />}
        {s.approvals && <Kpi title="Awaiting approval" value={s.approvals.pending} hint={s.approvals.pending_amount ? money(s.approvals.pending_amount) : undefined} tone={s.approvals.pending ? "warn" : undefined} />}
      </div>

      {p && (
        <div className="grid-2">
          <Card title={`OEE by local day · last ${days === 1 ? "24 h" : `${days} days`}`}>
            <TrendChart
              percent
              series={[
                { name: "OEE", points: p.trend.map((t) => ({ label: (t.key ?? "").slice(5), value: t.oee })) },
                { name: "Availability", points: p.trend.map((t) => ({ label: (t.key ?? "").slice(5), value: t.availability })) },
                { name: "Performance", points: p.trend.map((t) => ({ label: (t.key ?? "").slice(5), value: t.performance })) },
              ]}
            />
          </Card>
          <Card title={factoryView ? "Lines" : "Factories"}>
            <Breakdown rows={p.breakdown} factoryView={factoryView} />
          </Card>
        </div>
      )}

      <div className="grid-3 section-gap">
        {s.incidents && (
          <Card title="Open incidents" actions={<Link to="/incidents">All incidents</Link>}>
            {openIncidents === 0 ? <Empty>No open incidents.</Empty> : (
              <BarList items={SEVERITIES.filter((sv) => s.incidents!.open_by_severity[sv]).map((sv) => ({ key: sv, label: <Badge value={sv} />, value: s.incidents!.open_by_severity[sv]!, tone: sv === "CRITICAL" ? "critical" : sv === "HIGH" ? "danger" : sv === "MEDIUM" ? "warn" : undefined }))} />
            )}
            <p className="muted" style={{ marginBottom: 0 }}>
              {Object.entries(s.incidents.open_by_category).map(([c, n]) => `${n} ${label(c)}`).join(" · ") || ""}
              {s.incidents.opened > 0 && <> · {s.incidents.opened} opened, {s.incidents.resolved} resolved in the period{s.incidents.mean_hours_to_resolve != null && ` (${s.incidents.mean_hours_to_resolve} h to resolve)`}</>}
            </p>
          </Card>
        )}
        {s.fleet && (
          <Card title="Machines needing attention" actions={<Link to="/maintenance">Predictive maintenance</Link>}>
            {s.fleet.worst.length === 0 ? <Empty>No live telemetry yet. Start the simulator to see machine health.</Empty> : (
              <table>
                <tbody>
                  {s.fleet.worst.map((m) => (
                    <tr key={m.machine_id}>
                      <td><Link to={`/monitoring?machine=${m.machine_id}`}>{m.asset_tag}</Link><div className="muted">{m.name}</div></td>
                      <td><Badge value={m.state} /></td>
                      <td><Health score={m.health_score} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
        )}
        {s.supply && (
          <Card title="Stock-out risk" actions={<Link to="/inventory">Inventory</Link>}>
            {s.supply.at_risk.length === 0 ? <Empty>No item at high risk.</Empty> : (
              <table>
                <tbody>
                  {s.supply.at_risk.map((i) => (
                    <tr key={String(i.inventory_item_id)}>
                      <td>{String(i.sku)}<div className="muted">{String(i.description)}</div></td>
                      <td><Badge value={String(i.severity)} /></td>
                      <td className="num-cell">{i.days_of_cover == null ? "—" : `${Number(i.days_of_cover).toFixed(1)} d`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {s.supply.open_purchase_orders != null && (
              <p className="muted" style={{ marginBottom: 0 }}>{s.supply.open_purchase_orders} open purchase orders ({money(s.supply.open_purchase_value)}), {s.supply.delayed_purchase_orders} delayed</p>
            )}
          </Card>
        )}
        {s.quality && (
          <Card title="Top defects" actions={<Link to="/quality">Quality</Link>}>
            <BarList items={s.quality.top_defects.map((d) => ({ key: String(d.defect_code), label: <>{String(d.defect_code)} <span className="muted">{label(String(d.category))}</span></>, value: Number(d.units) }))} />
          </Card>
        )}
        {s.maintenance && (
          <Card title="Maintenance" actions={<Link to="/work-orders">Work orders</Link>}>
            <BarList items={["P1", "P2", "P3", "P4"].filter((pr) => s.maintenance!.open_by_priority[pr]).map((pr) => ({ key: pr, label: <Badge value={pr} />, value: s.maintenance!.open_by_priority[pr]! }))} />
            <p className="muted" style={{ marginBottom: 0 }}>{s.maintenance.overdue} overdue · {s.maintenance.completed} completed in the period</p>
          </Card>
        )}
        {s.agents && (
          <Card title="AI investigations" actions={<Link to="/agent-runs">Agent activity</Link>}>
            <BarList items={Object.entries(s.agents.by_status).map(([st, n]) => ({ key: st, label: <Badge value={st} />, value: n }))} />
            <p className="muted" style={{ marginBottom: 0 }}>{s.agents.runs} runs{s.agents.mean_seconds != null && ` · ${s.agents.mean_seconds} s average`} · ${s.agents.cost_usd.toFixed(2)} model cost</p>
          </Card>
        )}
      </div>
    </>
  );
}

function Breakdown({ rows, factoryView }: { rows: ProductionTotals[]; factoryView: boolean }) {
  if (rows.length === 0) return <Empty>No production in this period.</Empty>;
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>{factoryView ? "Line" : "Factory"}</th><th className="num-cell">OEE</th><th className="num-cell">Output</th><th className="num-cell">Down</th></tr></thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <td>{factoryView ? <Link to={`/lines/${r.key}`}>{r.label}</Link> : <Link to={`/factories/${r.key}`}>{r.label}</Link>}</td>
              <td className="num-cell"><span className={`badge tone-${oeeTone(r.oee) ?? "neutral"}`}>{pct(r.oee, 0)}</span></td>
              <td className="num-cell">{pct(r.attainment, 0)}</td>
              <td className="num-cell">{num(r.downtime_minutes / 60)} h</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
