import { useState } from "react";
import { Link } from "react-router-dom";
import type { Anomaly, MachineState, WorkOrder } from "../api/types";
import { useSession } from "../auth";
import { FactorySelect, Kpi, label, Pager, QueryState, usePagedList } from "../components/data";
import { Badge, Card, Empty, Health, PageHeader, Time } from "../components/ui";

const STATES = ["", "RUNNING", "IDLE", "STOPPED", "FAULT", "MAINTENANCE", "OFFLINE"];

/** Predictive Maintenance: machines ranked by health (live), open anomalies and the work-order queue. */
export function MaintenancePage() {
  const { can } = useSession();
  const [factory, setFactory] = useState("");
  const [state, setState] = useState("");
  const [maxHealth, setMaxHealth] = useState("80");
  const fleet = usePagedList<MachineState>("/machine-states", { factory_id: factory || undefined, state: state || undefined, max_health: maxHealth || undefined }, 20, can("telemetry:read"));
  const anomalies = usePagedList<Anomaly>("/anomalies", { factory_id: factory || undefined, status: "OPEN" }, 10, can("anomaly:read"));
  const orders = usePagedList<WorkOrder>("/work-orders", { status: undefined }, 10, can("maintenance_work_order:read"));
  const worst = [...fleet.items].sort((a, b) => a.health_score - b.health_score);
  return (
    <>
      <PageHeader title="Predictive maintenance" subtitle="Machines ranked by live health score, what the detectors flagged, and the maintenance queue." />
      <div className="filters">
        <FactorySelect value={factory} onChange={setFactory} />
        <label>State
          <select value={state} onChange={(e) => setState(e.target.value)}>
            {STATES.map((s) => <option key={s} value={s}>{s ? label(s) : "any"}</option>)}
          </select>
        </label>
        <label>Health at most
          <select value={maxHealth} onChange={(e) => setMaxHealth(e.target.value)}>
            {["", "90", "80", "60", "40"].map((h) => <option key={h} value={h}>{h || "any"}</option>)}
          </select>
        </label>
      </div>
      {can("telemetry:read") && (
        <Card title="Machines by health">
          <QueryState query={fleet.query}>
            {worst.length === 0 ? (
              <Empty>{maxHealth ? `No machine at or below health ${maxHealth}.` : "No live telemetry yet."} Machines appear when the simulator or gateways send telemetry.</Empty>
            ) : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Machine</th><th>State</th><th>Health</th><th className="num-cell">Active anomalies</th><th>Last error</th><th className="num-cell">Operating hours</th><th>Observed</th></tr></thead>
                  <tbody>
                    {worst.map((m) => (
                      <tr key={m.machine_id}>
                        <td><Link to={`/monitoring?machine=${m.machine_id}`}>{m.asset_tag}</Link><div className="muted">{m.name}</div></td>
                        <td><Badge value={m.state} /></td>
                        <td><Health score={m.health_score} /></td>
                        <td className="num-cell">{m.active_anomalies}</td>
                        <td className="mono">{m.last_error_code ?? "—"}</td>
                        <td className="num-cell">{m.operating_hours != null ? Math.round(m.operating_hours).toLocaleString() : "—"}</td>
                        <td><Time iso={m.observed_at} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pager page={fleet.page} next={fleet.next} prev={fleet.prev} busy={fleet.query.isFetching} />
          </QueryState>
        </Card>
      )}
      <div className="grid-halves section-gap">
        {can("anomaly:read") && (
          <Card title="Open anomalies">
            <QueryState query={anomalies.query}>
              {anomalies.items.length === 0 ? <Empty>No open anomalies.</Empty> : (
                <table>
                  <tbody>
                    {anomalies.items.map((a) => (
                      <tr key={a.id}>
                        <td>{label(a.anomaly_type)}<div className="muted">{a.sensor_type ? label(a.sensor_type) : a.detector}</div></td>
                        <td><Badge value={a.severity} /></td>
                        <td>{a.incident_id ? <Link to={`/incidents/${a.incident_id}`}>incident</Link> : "—"}</td>
                        <td><Time iso={a.detected_at} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              <Pager page={anomalies.page} next={anomalies.next} prev={anomalies.prev} busy={anomalies.query.isFetching} />
            </QueryState>
          </Card>
        )}
        {can("maintenance_work_order:read") && (
          <Card title="Work orders" actions={<Link to="/work-orders">All work orders</Link>}>
            <QueryState query={orders.query}>
              {orders.items.length === 0 ? <Empty>No work orders.</Empty> : (
                <table>
                  <tbody>
                    {orders.items.map((w) => (
                      <tr key={w.id}>
                        <td><Link to={`/work-orders/${w.id}`}>{w.wo_number}</Link><div className="muted">{w.title}</div></td>
                        <td><Badge value={w.priority} /></td>
                        <td><Badge value={w.status} /></td>
                        <td>{w.due_at ? <>due <Time iso={w.due_at} /></> : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              <Pager page={orders.page} next={orders.next} prev={orders.prev} busy={orders.query.isFetching} />
            </QueryState>
          </Card>
        )}
      </div>
      {!can("telemetry:read") && !can("maintenance_work_order:read") && <Kpi title="Access" value="—" hint="Your role has no maintenance data." />}
    </>
  );
}
