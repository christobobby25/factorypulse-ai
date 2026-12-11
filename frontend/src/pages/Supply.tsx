import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { AtRisk, InventoryItem, Movement, PurchaseOrder, Supplier, SupplierPerformance } from "../api/types";
import { useSession } from "../auth";
import { FactorySelect, Kpi, label, money, num, Pager, pct, QueryState, SearchInput, usePagedList } from "../components/data";
import { Badge, Card, Empty, KeyValues, PageHeader, Time } from "../components/ui";

const SUPPLIER_STATUSES = ["", "ACTIVE", "AT_RISK", "DISRUPTED", "INACTIVE"];
const PO_STATUSES = ["", "PENDING_APPROVAL", "APPROVED", "SENT", "PARTIALLY_RECEIVED", "DELAYED", "RECEIVED", "CANCELLED"];
const ITEM_TYPES = ["", "RAW_MATERIAL", "COMPONENT", "CONSUMABLE", "SPARE_PART", "FINISHED_GOOD"];

/** Supply Chain: supplier reliability and status, and purchase orders with their delivery state. */
export function SupplyPage() {
  const { can } = useSession();
  const [status, setStatus] = useState("");
  const [q, setQ] = useState("");
  const [poStatus, setPoStatus] = useState("");
  const [factory, setFactory] = useState("");
  const [selected, setSelected] = useState<Supplier | null>(null);
  const suppliers = usePagedList<Supplier>("/suppliers", { status: status || undefined, q: q || undefined }, 15, can("supplier:read"));
  const orders = usePagedList<PurchaseOrder>("/purchase-orders", { status: poStatus || undefined, factory_id: factory || undefined, supplier_id: selected?.id }, 15, can("purchase_order:read"));
  const perf = useQuery({
    queryKey: ["supplier-perf", selected?.id],
    queryFn: () => api<SupplierPerformance>(`/suppliers/${selected!.id}/performance`),
    enabled: !!selected,
  });
  const supplierCode = (id: string) => suppliers.items.find((s) => s.id === id)?.code ?? id.slice(-6);
  return (
    <>
      <PageHeader title="Supply chain" subtitle="Supplier reliability and purchase orders. Select a supplier to see its performance and orders." />
      {can("supplier:read") && (
        <>
          <div className="filters">
            <SearchInput value={q} onChange={setQ} placeholder="Supplier name or code" />
            <label>Status
              <select value={status} onChange={(e) => setStatus(e.target.value)}>
                {SUPPLIER_STATUSES.map((s) => <option key={s} value={s}>{s ? label(s) : "any"}</option>)}
              </select>
            </label>
          </div>
          <div className="grid-2">
            <Card title="Suppliers">
              <QueryState query={suppliers.query}>
                {suppliers.items.length === 0 ? <Empty>No suppliers match.</Empty> : (
                  <div className="table-wrap">
                    <table>
                      <thead><tr><th>Supplier</th><th>Status</th><th className="num-cell">On time</th><th className="num-cell">Quality</th><th className="num-cell">Lead time</th></tr></thead>
                      <tbody>
                        {suppliers.items.map((s) => (
                          <tr key={s.id} className={`clickable ${selected?.id === s.id ? "selected-row" : ""}`} onClick={() => setSelected(selected?.id === s.id ? null : s)} aria-selected={selected?.id === s.id}>
                            <td><strong>{s.code}</strong> <span className="muted">{s.name} · {s.country}</span>{s.status_note && <div className="muted">{s.status_note}</div>}</td>
                            <td><Badge value={s.status} /></td>
                            <td className="num-cell">{pct(s.on_time_delivery_rate, 0)}</td>
                            <td className="num-cell">{s.quality_rating != null ? Number(s.quality_rating).toFixed(1) : "—"}</td>
                            <td className="num-cell">{s.lead_time_days} d</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                <Pager page={suppliers.page} next={suppliers.next} prev={suppliers.prev} busy={suppliers.query.isFetching} />
              </QueryState>
            </Card>
            <Card title={selected ? `${selected.code} performance` : "Supplier performance"}>
              {!selected ? <p className="muted">Select a supplier.</p> : (
                <QueryState query={perf}>
                  {perf.data && (
                    <KeyValues items={[
                      ["Status", <Badge value={perf.data.status} />],
                      ["On-time delivery", pct(perf.data.on_time_delivery_rate, 0)],
                      ["Quality rating", perf.data.quality_rating != null ? Number(perf.data.quality_rating).toFixed(1) : "—"],
                      ["Lead time", `${perf.data.lead_time_days} days`],
                      ["Open orders", `${perf.data.open_purchase_orders} (${money(Number(perf.data.open_order_value))})`],
                      ["Delayed orders", perf.data.delayed_purchase_orders],
                      ["Preferred for", `${perf.data.items_preferred} items`],
                    ]} />
                  )}
                </QueryState>
              )}
            </Card>
          </div>
        </>
      )}
      {can("purchase_order:read") && (
        <Card title={selected ? `Purchase orders from ${selected.code}` : "Purchase orders"} className="section-gap" actions={
          <div className="actions">
            <FactorySelect value={factory} onChange={setFactory} />
            <label>Status
              <select value={poStatus} onChange={(e) => setPoStatus(e.target.value)}>
                {PO_STATUSES.map((s) => <option key={s} value={s}>{s ? label(s) : "any"}</option>)}
              </select>
            </label>
          </div>
        }>
          <QueryState query={orders.query}>
            {orders.items.length === 0 ? <Empty>No purchase orders.</Empty> : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>PO</th><th>Supplier</th><th>Status</th><th className="num-cell">Amount</th><th>Expected</th><th>Promised</th><th>Approval</th></tr></thead>
                  <tbody>
                    {orders.items.map((o) => (
                      <tr key={o.id}>
                        <td className="mono">{o.po_number}</td>
                        <td>{supplierCode(o.supplier_id)}</td>
                        <td><Badge value={o.status} /></td>
                        <td className="num-cell">{money(Number(o.total_amount), o.currency)}</td>
                        <td>{o.expected_delivery ?? "—"}</td>
                        <td>{o.promised_delivery ?? "—"}</td>
                        <td>{o.approval_request_id ? <Link to={`/approvals/${o.approval_request_id}`}>request</Link> : "—"}</td>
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
  );
}

/** Inventory: stock-out risk first, then every stocked item with search, filters and its movements. */
export function InventoryPage() {
  const [factory, setFactory] = useState("");
  const [q, setQ] = useState("");
  const [type, setType] = useState("");
  const [below, setBelow] = useState(false);
  const [selected, setSelected] = useState<InventoryItem | null>(null);
  const risk = useQuery({
    queryKey: ["at-risk", factory],
    queryFn: () => api<AtRisk[]>("/inventory/at-risk", { params: { factory_id: factory || undefined } }),
  });
  const items = usePagedList<InventoryItem>("/inventory", { factory_id: factory || undefined, q: q || undefined, item_type: type || undefined, below_reorder_point: below || undefined }, 20);
  const movements = useQuery({
    queryKey: ["movements", selected?.id],
    queryFn: () => api<{ items: Movement[] }>(`/inventory/${selected!.id}/movements`, { params: { limit: 15 } }),
    enabled: !!selected,
  });
  const atRisk = risk.data ?? [];
  const bySeverity = (s: string) => atRisk.filter((r) => r.severity === s).length;
  return (
    <>
      <PageHeader title="Inventory" subtitle="Stock-out risk over the next 14 days, counting only reliable incoming orders, and every stocked item." />
      <div className="filters"><FactorySelect value={factory} onChange={setFactory} /></div>
      <div className="kpis">
        {risk.data ? (
          <>
            <Kpi title="Critical" value={bySeverity("CRITICAL")} tone={bySeverity("CRITICAL") ? "critical" : "ok"} />
            <Kpi title="High risk" value={bySeverity("HIGH")} tone={bySeverity("HIGH") ? "warn" : "ok"} />
            <Kpi title="Medium risk" value={bySeverity("MEDIUM")} />
          </>
        ) : <Kpi title="Stock-out risk" value="—" hint={risk.isError ? "unavailable" : "loading"} />}
      </div>
      <Card title="Items at risk">
        <QueryState query={risk}>
          {atRisk.length === 0 ? <Empty>No item is at risk of running out in the next 14 days.</Empty> : (
            <div className="table-wrap">
              <table>
                <thead><tr><th>Item</th><th>Risk</th><th className="num-cell">Available</th><th className="num-cell">Daily use</th><th className="num-cell">Cover</th><th className="num-cell">Reliable incoming</th><th>Next delivery</th><th>Supplier</th></tr></thead>
                <tbody>
                  {atRisk.map((r) => (
                    <tr key={r.inventory_item_id}>
                      <td><strong>{r.sku}</strong><div className="muted">{r.description}</div></td>
                      <td><Badge value={r.severity} /></td>
                      <td className="num-cell">{num(r.available)} {r.unit}</td>
                      <td className="num-cell">{num(r.daily_usage)}</td>
                      <td className="num-cell">{r.days_of_cover != null ? `${r.days_of_cover.toFixed(1)} d` : "—"}</td>
                      <td className="num-cell">{num(r.reliable_incoming)}{r.unreliable_incoming > 0 && <div className="muted">+{num(r.unreliable_incoming)} unreliable</div>}</td>
                      <td>{r.next_reliable_delivery ?? "—"}</td>
                      <td>{r.supplier_status ? <Badge value={r.supplier_status} /> : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </QueryState>
      </Card>
      <div className="filters section-gap">
        <SearchInput value={q} onChange={setQ} placeholder="SKU or description" />
        <label>Type
          <select value={type} onChange={(e) => setType(e.target.value)}>
            {ITEM_TYPES.map((t) => <option key={t} value={t}>{t ? label(t) : "any"}</option>)}
          </select>
        </label>
        <label style={{ flexDirection: "row", alignItems: "center", gap: "0.4rem" }}>
          <input type="checkbox" checked={below} onChange={(e) => setBelow(e.target.checked)} /> Below reorder point
        </label>
      </div>
      <div className="grid-2">
        <Card title="Stock">
          <QueryState query={items.query}>
            {items.items.length === 0 ? <Empty>No items match.</Empty> : (
              <div className="table-wrap">
                <table>
                  <thead><tr><th>SKU</th><th>Type</th><th className="num-cell">On hand</th><th className="num-cell">Reserved</th><th className="num-cell">Reorder at</th><th className="num-cell">Unit cost</th></tr></thead>
                  <tbody>
                    {items.items.map((i) => (
                      <tr key={i.id} className="clickable" onClick={() => setSelected(i)} aria-selected={selected?.id === i.id}>
                        <td><strong>{i.sku}</strong><div className="muted">{i.description}</div></td>
                        <td>{label(i.item_type)}</td>
                        <td className="num-cell">{num(Number(i.quantity_on_hand))} {i.unit}{Number(i.quantity_on_hand) < Number(i.reorder_point) && <> <Badge value="LOW" title="Below reorder point" /></>}</td>
                        <td className="num-cell">{num(Number(i.quantity_reserved))}</td>
                        <td className="num-cell">{num(Number(i.reorder_point))}</td>
                        <td className="num-cell">{Number(i.unit_cost).toFixed(2)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pager page={items.page} next={items.next} prev={items.prev} busy={items.query.isFetching} />
          </QueryState>
        </Card>
        <Card title={selected ? `${selected.sku} movements` : "Movements"}>
          {!selected ? <p className="muted">Select an item.</p> : (
            <QueryState query={movements}>
              {movements.data?.items.length === 0 ? <Empty>No movements.</Empty> : (
                <table>
                  <tbody>
                    {movements.data?.items.map((m) => (
                      <tr key={m.id}>
                        <td>{label(m.movement_type)}<div className="muted">{m.reason ?? m.reference_type ?? ""}</div></td>
                        <td className="num-cell">{Number(m.quantity_delta) > 0 ? "+" : ""}{num(Number(m.quantity_delta))}</td>
                        <td className="num-cell muted">→ {num(Number(m.quantity_after))}</td>
                        <td><Time iso={m.occurred_at} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </QueryState>
          )}
        </Card>
      </div>
    </>
  );
}
