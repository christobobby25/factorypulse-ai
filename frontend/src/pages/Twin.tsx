import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, errorMessage } from "../api/client";
import type { TwinGraph, TwinNode } from "../api/types";
import { FactorySelect, label, QueryState } from "../components/data";
import { Badge, Card, Empty, Health, KeyValues, PageHeader, Time } from "../components/ui";

const NODE_W = 128, NODE_H = 50, GAP_X = 34, LANE_H = 84, LANE_LABEL = 200, PAD = 12;
const STATES = ["RUNNING", "IDLE", "FAULT", "OFFLINE", "MAINTENANCE"];

const trim = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

interface Placed { node: TwinNode; x: number; y: number }
interface Lane { line: TwinNode; group: string; y: number; machines: Placed[] }

/** Lanes per production line (grouped by factory and department), machines in line order, process edges as arrows. */
function layout(g: TwinGraph) {
  const byId = new Map(g.nodes.map((n) => [n.id, n]));
  const lines = g.nodes.filter((n) => n.kind === "line");
  const machinesOf = new Map<string, TwinNode[]>();
  for (const n of g.nodes) {
    if (n.kind !== "machine" || !n.parent_id) continue;
    machinesOf.set(n.parent_id, [...(machinesOf.get(n.parent_id) ?? []), n]);
  }
  const groupOf = (line: TwinNode) => {
    const dept = line.parent_id ? byId.get(line.parent_id) : undefined;
    const factory = dept?.parent_id ? byId.get(dept.parent_id) : undefined;
    return [factory?.code, dept?.name].filter(Boolean).join(" · ");
  };
  const sorted = [...lines].sort((a, b) => groupOf(a).localeCompare(groupOf(b)) || (a.code ?? "").localeCompare(b.code ?? ""));
  const lanes: Lane[] = sorted.map((line, i) => {
    const ms = [...(machinesOf.get(line.id) ?? [])].sort((a, b) => Number(a.properties?.line_position ?? 0) - Number(b.properties?.line_position ?? 0) || (a.code ?? "").localeCompare(b.code ?? ""));
    const y = PAD + i * LANE_H;
    return { line, group: groupOf(line), y, machines: ms.map((node, j) => ({ node, x: LANE_LABEL + PAD + j * (NODE_W + GAP_X), y: y + (LANE_H - NODE_H) / 2 - 4 })) };
  });
  const placed = new Map(lanes.flatMap((l) => l.machines.map((p) => [p.node.id, p] as const)));
  const width = Math.max(600, ...lanes.map((l) => LANE_LABEL + PAD * 2 + l.machines.length * (NODE_W + GAP_X)));
  return { lanes, placed, width, height: PAD * 2 + lanes.length * LANE_H };
}

export function TwinPage() {
  const [params, setParams] = useSearchParams();
  const root = params.get("root") ?? "";
  const [selected, setSelected] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<string | null>(null);
  const graph = useQuery({
    queryKey: ["twin", root],
    queryFn: () => api<TwinGraph>("/twin/graph", { params: { root: root || undefined } }),
    refetchInterval: 15_000, // live state
  });
  const g = graph.data;
  const view = useMemo(() => (g ? layout(g) : null), [g]);
  const sel = g?.nodes.find((n) => n.id === selected) ?? null;
  const counts = useMemo(() => {
    const c: Record<string, number> = {};
    g?.nodes.forEach((n) => { c[n.kind] = (c[n.kind] ?? 0) + 1; });
    return c;
  }, [g]);
  const processEdges = g?.edges.filter((e) => e.relation !== "CONTAINS" && e.relation !== "INSTRUMENTS") ?? [];

  async function download() {
    setDownloading("Preparing…");
    try {
      const doc = await api<unknown>("/twin/export", { params: { format: "dtdl", root: root || undefined } });
      const url = URL.createObjectURL(new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" }));
      const a = document.createElement("a");
      a.href = url;
      a.download = `factorypulse-twin${root ? `-${root.slice(-8)}` : ""}.dtdl.json`;
      a.click();
      URL.revokeObjectURL(url);
      setDownloading(null);
    } catch (e) {
      setDownloading(errorMessage(e));
    }
  }

  return (
    <>
      <PageHeader
        title="Digital twin"
        subtitle="The plant as a graph: hierarchy, process flow between machines and live state. Read from the same tables as every page (ADR-0003)."
        actions={
          <>
            <FactorySelect value={g?.root_kind === "factory" ? root : ""} onChange={(v) => { setSelected(null); setParams(v ? { root: v } : {}); }} allLabel="whole organization" />
            <button type="button" className="btn" onClick={() => void download()} disabled={downloading === "Preparing…"}>Export DTDL</button>
          </>
        }
      />
      {downloading && downloading !== "Preparing…" && <div className="state error" role="alert">{downloading}</div>}
      <QueryState query={graph}>
        {g && view && (
          <>
            <div className="twin-legend" aria-label="Legend">
              <span>{counts.factory ?? 0} factories · {counts.line ?? 0} lines · {counts.machine ?? 0} machines · {processEdges.length} process links</span>
              {STATES.map((s) => <span key={s}><i className={`s-${s}`} />{label(s)}</span>)}
              <span><i className="s-none" />no live data</span>
            </div>
            <div className="twin-layout">
              <Card>
                {view.lanes.length === 0 ? <Empty>No production lines in this scope.</Empty> : (
                  <div className="twin" data-testid="twin">
                    <svg width={view.width} height={view.height} role="img" aria-label="Digital twin graph">
                      <defs>
                        <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                          <path d="M0,0 L10,5 L0,10 z" fill="#94a3b8" />
                        </marker>
                      </defs>
                      {view.lanes.map((lane) => (
                        <g key={lane.line.id}>
                          <rect className="lane" x={4} y={lane.y + 2} width={view.width - 8} height={LANE_H - 6} rx={8} />
                          <text className="lane-title" x={16} y={lane.y + 30}><a href={`/lines/${lane.line.id}`}>{lane.line.code} {trim(lane.line.name.replace(/^Line \d+\s*[—-]\s*/, ""), 22)}</a></text>
                          <text className="lane-sub" x={16} y={lane.y + 46}>{lane.group}</text>
                          <text className="lane-sub" x={16} y={lane.y + 60}>{lane.machines.length} machines</text>
                        </g>
                      ))}
                      {processEdges.map((e, i) => {
                        const a = view.placed.get(e.source), b = view.placed.get(e.target);
                        if (!a || !b) return null;
                        const sameLane = a.y === b.y;
                        const x1 = a.x + NODE_W, y1 = a.y + NODE_H / 2, x2 = b.x, y2 = b.y + NODE_H / 2;
                        const d = sameLane && x2 > x1 ? `M${x1},${y1} L${x2 - 2},${y2}` : `M${a.x + NODE_W / 2},${a.y + NODE_H} C${a.x + NODE_W / 2},${(a.y + b.y) / 2 + NODE_H} ${b.x + NODE_W / 2},${(a.y + b.y) / 2} ${b.x + NODE_W / 2},${b.y - 2}`;
                        return <path key={i} className={`edge ${e.relation.toLowerCase()}`} d={d} markerEnd="url(#arrow)"><title>{`${a.node.code} ${label(e.relation)} ${b.node.code}`}</title></path>;
                      })}
                      {[...view.placed.values()].map(({ node, x, y }) => (
                        <g key={node.id} className={`node ${selected === node.id ? "selected" : ""}`} transform={`translate(${x},${y})`} tabIndex={0} role="button"
                          aria-label={`${node.code} ${node.state?.state ?? "no live data"}`} data-testid={`twin-node-${node.code}`}
                          onClick={() => setSelected(node.id)} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") setSelected(node.id); }}>
                          <rect width={NODE_W} height={NODE_H} rx={7} />
                          <rect className={`stripe s-${node.state?.state ?? "none"}`} width={6} height={NODE_H} rx={3} />
                          <text className="tag" x={14} y={19}>{node.code}</text>
                          <text className="meta" x={14} y={34}>{label(String(node.properties?.machine_type ?? ""))}{node.properties?.criticality ? ` · ${String(node.properties?.criticality)}` : ""}</text>
                          {node.state && <text className="meta" x={NODE_W - 8} y={19} textAnchor="end">{Math.round(node.state.health_score)}</text>}
                          {node.state && node.state.active_anomalies > 0 && <circle cx={NODE_W - 8} cy={36} r={5} className="s-FAULT"><title>{`${node.state.active_anomalies} active anomalies`}</title></circle>}
                        </g>
                      ))}
                    </svg>
                  </div>
                )}
              </Card>
              <Card title={sel ? `${sel.code ?? ""} ${sel.name}` : "Details"}>
                {!sel ? <p className="muted">Select a machine to see its properties, live state and relationships.</p> : <NodeDetails node={sel} graph={g} />}
              </Card>
            </div>
          </>
        )}
      </QueryState>
    </>
  );
}

function NodeDetails({ node, graph }: { node: TwinNode; graph: TwinGraph }) {
  const byId = new Map(graph.nodes.map((n) => [n.id, n]));
  const links = graph.edges.filter((e) => e.relation !== "CONTAINS" && (e.source === node.id || e.target === node.id));
  const line = node.parent_id ? byId.get(node.parent_id) : undefined;
  return (
    <div className="stack">
      <KeyValues items={[
        ["Kind", label(node.kind)],
        ["Line", line ? <Link to={`/lines/${line.id}`}>{line.code}</Link> : "—"],
        ...Object.entries(node.properties ?? {}).map(([k, v]) => [label(k), String(v)] as [string, string]),
      ]} />
      {node.state ? (
        <KeyValues items={[
          ["State", <Badge value={node.state.state} />],
          ["Health", <Health score={node.state.health_score} />],
          ["Active anomalies", node.state.active_anomalies],
          ["Observed", <Time iso={node.state.observed_at} />],
        ]} />
      ) : <p className="muted">No live state: no telemetry yet, or your role cannot read telemetry.</p>}
      {links.length > 0 && (
        <div>
          <h3>Process links</h3>
          <ul className="findings">
            {links.map((e, i) => {
              const out = e.source === node.id;
              const other = byId.get(out ? e.target : e.source);
              return <li key={i}>{out ? `${label(e.relation)} →` : `← ${label(e.relation)} from`} <button type="button" className="btn small" onClick={() => document.querySelector<SVGGElement>(`[data-testid="twin-node-${other?.code}"]`)?.dispatchEvent(new MouseEvent("click", { bubbles: true }))}>{other?.code}</button></li>;
            })}
          </ul>
        </div>
      )}
      {node.kind === "machine" && <Link to={`/monitoring?machine=${node.id}`}>Open in machine monitoring →</Link>}
    </div>
  );
}
