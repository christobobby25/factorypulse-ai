import type { Telemetry } from "../api/types";

/** Avg line with a min–max band. Plain SVG: no charting dependency. */
export function SeriesChart({ series, unit, limits }: { series: Telemetry; unit?: string; limits?: { warn?: number; crit?: number } }) {
  const pts = series.points;
  if (pts.length < 2) return <p className="muted">Not enough readings in this window.</p>;
  const W = 640, H = 180, P = { l: 44, r: 12, t: 10, b: 22 };
  const xs = pts.map((p) => new Date(p.ts).getTime());
  const lo = Math.min(...pts.map((p) => p.min), limits?.warn ?? Infinity);
  const hi = Math.max(...pts.map((p) => p.max), limits?.crit ?? -Infinity, limits?.warn ?? -Infinity);
  const pad = (hi - lo) * 0.08 || 1;
  const y0 = lo - pad, y1 = hi + pad;
  const x = (t: number) => P.l + ((t - xs[0]!) / (xs[xs.length - 1]! - xs[0]! || 1)) * (W - P.l - P.r);
  const y = (v: number) => H - P.b - ((v - y0) / (y1 - y0)) * (H - P.t - P.b);
  const line = pts.map((p, i) => `${i ? "L" : "M"}${x(xs[i]!).toFixed(1)},${y(p.avg).toFixed(1)}`).join("");
  const band =
    pts.map((p, i) => `${i ? "L" : "M"}${x(xs[i]!).toFixed(1)},${y(p.max).toFixed(1)}`).join("") +
    [...pts].reverse().map((p, i) => `L${x(xs[pts.length - 1 - i]!).toFixed(1)},${y(p.min).toFixed(1)}`).join("") + "Z";
  const ticks = [y0 + pad, (y0 + y1) / 2, y1 - pad];
  const last = pts[pts.length - 1]!;
  return (
    <figure className="chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={`${series.sensor_type} over time, latest ${last.avg.toFixed(1)} ${unit ?? ""}`}>
        {ticks.map((t) => (
          <g key={t}>
            <line x1={P.l} x2={W - P.r} y1={y(t)} y2={y(t)} className="grid" />
            <text x={P.l - 6} y={y(t) + 4} textAnchor="end" className="axis">{t.toFixed(1)}</text>
          </g>
        ))}
        {limits?.warn !== undefined && <line x1={P.l} x2={W - P.r} y1={y(limits.warn)} y2={y(limits.warn)} className="limit warn" />}
        {limits?.crit !== undefined && <line x1={P.l} x2={W - P.r} y1={y(limits.crit)} y2={y(limits.crit)} className="limit crit" />}
        <path d={band} className="band" />
        <path d={line} className="line" />
        <text x={P.l} y={H - 4} className="axis">{new Date(xs[0]!).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</text>
        <text x={W - P.r} y={H - 4} textAnchor="end" className="axis">{new Date(xs[xs.length - 1]!).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</text>
      </svg>
      <figcaption className="muted">
        {series.sensor_type.toLowerCase()} · {series.bin_seconds}s bins · latest {last.avg.toFixed(2)} {unit}
      </figcaption>
    </figure>
  );
}
