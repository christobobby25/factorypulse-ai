import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, apiAll } from "../api/client";
import type { Anomaly, MachineState, Page, Telemetry } from "../api/types";
import { SeriesChart } from "../components/Chart";
import { Badge, Card, Empty, ErrorBox, Health, KeyValues, Loading, PageHeader, Time } from "../components/ui";
import { useLive } from "../live";

const SENSORS = ["TEMPERATURE", "VIBRATION", "PRESSURE", "RPM", "POWER"] as const;
const UNITS: Record<string, string> = { TEMPERATURE: "°C", VIBRATION: "mm/s", PRESSURE: "bar", RPM: "rpm", POWER: "kW" };
const STATES = ["", "RUNNING", "IDLE", "STOPPED", "FAULT", "MAINTENANCE", "OFFLINE"];

export function Monitoring() {
  const live = useLive();
  const [state, setState] = useState("");
  const [q, setQ] = useState("");
  const [params] = useSearchParams();
  const [selected, setSelected] = useState<string | null>(() => params.get("machine"));
  const base = useQuery({ queryKey: ["machine-states"], queryFn: () => apiAll<MachineState>("/machine-states") });

  // REST snapshot, overlaid with whatever the live stream has pushed since.
  const machines = useMemo(() => {
    const merged = new Map((base.data ?? []).map((m) => [m.machine_id, m]));
    for (const [id, s] of live.machines) if (merged.has(id) || !base.data) merged.set(id, { ...merged.get(id), ...s });
    return [...merged.values()];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [base.data, live.version]);

  const visible = machines
    .filter((m) => !state || m.state === state)
    .filter((m) => !q || `${m.asset_tag} ${m.name}`.toLowerCase().includes(q.toLowerCase()))
    .sort((a, b) => a.asset_tag.localeCompare(b.asset_tag));
  const lines = new Map<string, MachineState[]>();
  for (const m of visible) {
    const key = m.asset_tag.split("-").slice(0, 2).join("-");
    lines.set(key, [...(lines.get(key) ?? []), m]);
  }
  const count = (s: string) => machines.filter((m) => m.state === s).length;
  const current = machines.find((m) => m.machine_id === selected) ?? null;

  return (
    <>
      <PageHeader title="Machine monitoring" subtitle="Live state of every machine in your scope. Updates stream in as telemetry arrives." />
      <div className="stats">
        <div className="stat"><div className="v">{machines.length}</div><div className="k">machines</div></div>
        <div className="stat"><div className="v">{count("RUNNING")}</div><div className="k">running</div></div>
        <div className="stat"><div className="v">{count("FAULT")}</div><div className="k">fault</div></div>
        <div className="stat"><div className="v">{count("OFFLINE")}</div><div className="k">offline</div></div>
        <div className="stat"><div className="v">{machines.filter((m) => m.active_anomalies > 0).length}</div><div className="k">with active anomalies</div></div>
      </div>
      <div className="filters">
        <label>State
          <select value={state} onChange={(e) => setState(e.target.value)}>
            {STATES.map((s) => <option key={s} value={s}>{s ? s.toLowerCase() : "all"}</option>)}
          </select>
        </label>
        <label>Search
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Asset tag or name" />
        </label>
      </div>
      <div className={current ? "grid-2" : ""}>
        <div>
          {base.isLoading && <Loading label="Loading machine states…" />}
          {base.error && <ErrorBox error={base.error} retry={() => void base.refetch()} />}
          {base.data && visible.length === 0 && (
            <Empty>{machines.length === 0 ? "No telemetry received yet. Start the simulator (make sim) or run fp-demo incident." : "No machines match these filters."}</Empty>
          )}
          {[...lines.entries()].map(([line, ms]) => (
            <section key={line} className="line-group">
              <h3>Line {line}</h3>
              <div className="tiles">
                {ms.map((m) => (
                  <button key={m.machine_id} type="button" className={`tile s-${m.state} ${selected === m.machine_id ? "selected" : ""}`}
                    onClick={() => setSelected(m.machine_id)} aria-pressed={selected === m.machine_id} data-testid={`tile-${m.asset_tag}`}>
                    <div className="row"><span className="tag">{m.asset_tag}</span><Badge value={m.state} /></div>
                    <div className="row"><span className="muted">{m.name}</span><Health score={m.health_score} /></div>
                    <div className="readings">
                      {m.last_readings.TEMPERATURE !== undefined && <span>{m.last_readings.TEMPERATURE.toFixed(1)} °C</span>}
                      {m.last_readings.VIBRATION !== undefined && <span>{m.last_readings.VIBRATION.toFixed(2)} mm/s</span>}
                      {m.active_anomalies > 0 && <span style={{ color: "var(--critical)" }}>{m.active_anomalies} anomal{m.active_anomalies === 1 ? "y" : "ies"}</span>}
                    </div>
                  </button>
                ))}
              </div>
            </section>
          ))}
        </div>
        {current && <MachinePanel machine={current} onClose={() => setSelected(null)} />}
      </div>
    </>
  );
}

function MachinePanel({ machine, onClose }: { machine: MachineState; onClose: () => void }) {
  const [sensor, setSensor] = useState<(typeof SENSORS)[number]>("TEMPERATURE");
  const series = useQuery({
    queryKey: ["telemetry", machine.machine_id, sensor],
    queryFn: () =>
      api<Telemetry>(`/machines/${machine.machine_id}/telemetry`, {
        params: { sensor_type: sensor, from: new Date(Date.now() - 3600_000).toISOString(), to: new Date().toISOString() },
      }),
    refetchInterval: 30_000,
  });
  const anomalies = useQuery({
    queryKey: ["anomalies", machine.machine_id],
    queryFn: () => api<Page<Anomaly>>("/anomalies", { params: { machine_id: machine.machine_id, limit: 10 } }),
  });
  return (
    <div className="stack" style={{ position: "sticky", top: "1rem" }}>
      <Card title={`${machine.asset_tag} · ${machine.name}`} actions={<button type="button" className="btn small" onClick={onClose}>Close</button>}>
        <KeyValues items={[
          ["State", <Badge value={machine.state} />],
          ["Health", <Health score={machine.health_score} />],
          ["Last reading", <Time iso={machine.observed_at} />],
          ["Error code", machine.last_error_code],
          ...SENSORS.filter((s) => machine.last_readings[s] !== undefined).map((s): [string, string] => [s.toLowerCase(), `${machine.last_readings[s]!.toFixed(2)} ${UNITS[s]}`]),
        ]} />
      </Card>
      <Card title="Last hour" actions={
        <select value={sensor} onChange={(e) => setSensor(e.target.value as typeof sensor)} aria-label="Sensor">
          {SENSORS.map((s) => <option key={s} value={s}>{s.toLowerCase()}</option>)}
        </select>}>
        {series.isLoading && <Loading />}
        {series.error && <ErrorBox error={series.error} />}
        {series.data && <SeriesChart series={series.data} unit={UNITS[sensor]} />}
      </Card>
      <Card title="Recent anomalies">
        {anomalies.data?.items.length === 0 && <p className="muted">None.</p>}
        <ul style={{ margin: 0, paddingLeft: "1.1rem" }}>
          {anomalies.data?.items.map((a) => (
            <li key={a.id}>
              <Badge value={a.severity} /> {a.anomaly_type.toLowerCase().replace(/_/g, " ")} · <Time iso={a.window_start} />
              {a.incident_id && <> · <Link to={`/incidents/${a.incident_id}`}>incident</Link></>}
            </li>
          ))}
        </ul>
      </Card>
    </div>
  );
}
