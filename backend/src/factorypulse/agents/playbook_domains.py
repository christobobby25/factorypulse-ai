"""Playbook plays for the orchestrator and the Production, Quality and Supply Chain specialists (see
``playbook.py``). Each play is a pure function of the transcript: what to call next, and the final findings.

The rules mirror the prompts: route by incident category, follow up on what the first specialist found, propose
only what the validators would accept, cite only refs from the run's own tool results.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

SEVERITY_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
UNRELIABLE = ("DISRUPTED", "INACTIVE")
ROUTE_BY_CATEGORY = {"EQUIPMENT": "maintenance", "QUALITY": "quality", "SUPPLY": "supply_chain"}
QUESTION_ROUTES = [
    ("supply_chain", re.compile(r"\b(stock|inventory|supplier|purchase|shortage|material|deliver)", re.I)),
    ("quality", re.compile(r"\b(defect|quality|scrap|inspection|lot|reject)", re.I)),
    ("production", re.compile(r"\b(oee|output|throughput|production|schedule|order|line performance)", re.I)),
    ("maintenance", re.compile(r"\b(machine|vibration|temperature|overheat|bearing|maintenance|fault)", re.I)),
]


@dataclass
class Result:
    tool: str
    args: dict[str, Any]
    ref: str
    data: dict[str, Any] | None
    error: str | None

    @property
    def ok(self) -> bool:
        return self.error is None and self.data is not None


class Transcript:
    """What the model has seen so far: the task context, the question and every tool result."""

    def __init__(self, context: dict[str, Any], question: str, results: list[Result]) -> None:
        self.context = context
        self.question = question
        self.results = results

    def first(self, tool: str, **match: Any) -> Result | None:
        for r in self.results:
            if r.tool == tool and all(r.args.get(k) == v for k, v in match.items()):
                return r
        return None

    def data(self, tool: str, **match: Any) -> dict[str, Any]:
        r = self.first(tool, **match)
        return (r.data or {}) if r and r.ok else {}

    def called(self, tool: str, **match: Any) -> bool:
        return self.first(tool, **match) is not None

    def all(self, tool: str) -> list[Result]:
        return [r for r in self.results if r.tool == tool]

    def ref(self, tool: str, **match: Any) -> list[str]:
        r = self.first(tool, **match)
        return [r.ref] if r and r.ok else []

    @property
    def incident(self) -> dict[str, Any]:
        return self.data("get_incident")

    def refs(self, *tools: str) -> list[str]:
        return [r.ref for r in self.results if r.ok and (not tools or r.tool in tools)]


Call = tuple[str, dict[str, Any]]


def _window_hours(inc: dict[str, Any], default: int = 24) -> int:
    """Look back from now to a little before the incident opened."""
    opened = inc.get("opened_at")
    if not opened:
        return default
    age = (datetime.now(UTC) - datetime.fromisoformat(opened)).total_seconds() / 3600
    return max(6, min(168, math.ceil(age) + 6))


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.0%}"


# ====================================================================== orchestrator


def _route(t: Transcript) -> str:
    inc = t.incident
    if inc.get("category") in ROUTE_BY_CATEGORY:
        return ROUTE_BY_CATEGORY[inc["category"]]
    if t.context.get("machine_id"):
        return "maintenance"
    for agent, pattern in QUESTION_ROUTES:
        if pattern.search(t.question):
            return agent
    return "maintenance"


def _handoff_args(t: Transcript, task: str, **ids: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"task": task}
    inc = t.incident
    for key in ("incident_id", "machine_id", "line_id", "factory_id"):
        value = t.context.get(key) or inc.get(key)
        if value:
            args[key] = value
    args.update({k: v for k, v in ids.items() if v})
    return args


def orchestrator_next(t: Transcript, offered: set[str]) -> list[Call]:
    first: list[Call] = []
    if t.context.get("incident_id") and not t.called("get_incident") and "get_incident" in offered:
        first.append(("get_incident", {"incident_id": t.context["incident_id"]}))
    if "get_factory_metrics" in offered and not t.called("get_factory_metrics"):
        first.append(("get_factory_metrics", {"hours": 24}))
    if first:
        return first
    inc = t.incident
    primary = _route(t)
    tool = f"handoff_to_{primary}"
    if tool in offered and not t.called(tool):
        task = {
            "maintenance": "Assess the condition of the affected machines, identify likely failure modes and propose "
            "maintenance actions where warranted.",
            "quality": "Explain the defect spike: dominant defect codes, and whether a machine or a material lot "
            "and its supplier carry it. Recommend containment and inspections.",
            "supply_chain": "Assess the stock-out risk: which items, how soon, supplier reliability and open "
            "orders. Propose sourcing that keeps the lines supplied.",
            "production": "Quantify output shortfalls against target and the production orders at risk.",
        }[primary]
        if not inc:
            task = f"{task} Question: {t.question[:400]}"
        return [(tool, _handoff_args(t, task))]
    # Follow-ups the first specialist's evidence calls for.
    details = inc.get("details") or {}
    lot = details.get("top_lot") or {}
    if (
        primary == "quality"
        and _handoff_ok(t, "quality")
        and lot.get("share", 0) >= 0.5
        and lot.get("supplier_id")
        and "handoff_to_supply_chain" in offered
        and not t.called("handoff_to_supply_chain")
    ):
        task = (
            f"Material lot {lot['lot_number']} ({lot['sku']}) from supplier {lot.get('supplier_code')} carries "
            f"{lot['share']:.0%} of the defects in this quality incident. Assess the supplier, open orders and "
            "alternative sources for the item. Do not buy unless stock is at risk."
        )
        return [
            (
                "handoff_to_supply_chain",
                _handoff_args(t, task, supplier_id=lot["supplier_id"], inventory_item_id=lot.get("inventory_item_id")),
            )
        ]
    items = details.get("items") or []
    if (
        primary == "supply_chain"
        and inc.get("severity") == "CRITICAL"
        and items
        and "handoff_to_production" in offered
        and not t.called("handoff_to_production")
    ):
        worst = items[0]
        task = (
            f"{worst['sku']} has {worst.get('days_of_cover')} days of cover. Which open production orders on the "
            "lines that consume it start before supply can arrive, and what output is at risk?"
        )
        return [("handoff_to_production", _handoff_args(t, task, inventory_item_id=worst["inventory_item_id"]))]
    return []


def _handoff_ok(t: Transcript, agent: str) -> bool:
    d = t.data(f"handoff_to_{agent}")
    return d.get("status") == "SUCCEEDED"


def orchestrator_findings(t: Transcript) -> dict[str, Any]:
    inc = t.incident
    base = t.ref("get_incident")
    hypotheses: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []
    questions: list[str] = []
    consulted: list[str] = []
    parts = [f"{inc['title']} ({inc.get('severity')}, {inc.get('category')})." if inc else ""]
    for r in t.results:
        if not r.tool.startswith("handoff_to_"):
            continue
        agent = r.tool.removeprefix("handoff_to_")
        consulted.append(agent)
        if not r.ok:
            questions.append(f"The {agent} specialist could not be consulted ({r.error}).")
            continue
        d = r.data or {}
        refs = [r.ref, *base]
        if d.get("status") != "SUCCEEDED" or not d.get("findings"):
            questions.append(f"The {agent} specialist ended {d.get('status')}: {d.get('error') or 'no findings'}.")
            continue
        f = d["findings"]
        parts.append(f"{agent.replace('_', ' ').title()}: {f.get('summary', '')[:400]}")
        for h in _child_hypotheses(agent, f)[:2]:
            if len(hypotheses) < 5:
                hypotheses.append({"text": h[0][:1000], "confidence": h[1], "evidence_refs": refs})
        for p in d.get("proposals", []):
            actions.append(
                {
                    "approval_request_id": p["approval_request_id"],
                    "action_type": p["action_type"],
                    "title": p["title"][:300],
                    "proposed_by": agent,
                    "evidence_refs": refs,
                }
            )
        for rec in _child_recommendations(f)[:3]:
            if len(recommendations) < 10:
                recommendations.append(
                    {"text": f"[{agent}] {rec['text']}"[:1000], "priority": rec["priority"], "evidence_refs": refs}
                )
    if not consulted:
        questions.append("No specialist was consulted.")
    metrics = t.data("get_factory_metrics").get("factories") or []
    if metrics and inc:
        mine = next((m for m in metrics if str(m.get("key")) == inc.get("factory_id")), None)
        if mine:
            parts.append(
                f"Factory output over 24 h: {mine['units_produced']} of {mine['units_target']} units "
                f"(attainment {_pct(mine.get('attainment'))}, OEE {_pct(mine.get('oee'))})."
            )
    if actions:
        parts.append(f"{len(actions)} action(s) await human approval.")
    return {
        "summary": " ".join(p for p in parts if p)[:2000] or "No incident context was available.",
        "specialists_consulted": consulted[:8],
        "root_cause_hypotheses": hypotheses,
        "actions": actions[:10],
        "recommendations": recommendations,
        "open_questions": questions[:10],
    }


def _child_hypotheses(agent: str, f: dict[str, Any]) -> list[tuple[str, float]]:
    if agent == "maintenance":
        return [(h["text"], h["confidence"]) for h in f.get("failure_mode_hypotheses", [])]
    if agent == "quality":
        return [(h["text"], h["confidence"]) for h in f.get("correlations", [])]
    if agent == "supply_chain":
        out = [(x["text"], 0.7) for x in f.get("supplier_risks", [])]
        return out + [(x["text"], 0.6) for x in f.get("at_risk_items", [])]
    return [(x["text"], 0.5) for x in f.get("shortfalls", [])]


def _child_recommendations(f: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("recommendations", "recommended_inspections", "sourcing_options", "schedule_recommendations"):
        if f.get(key):
            return list(f[key])
    return []


# ====================================================================== quality


def quality_next(t: Transcript, offered: set[str]) -> list[Call]:
    if t.context.get("incident_id") and not t.called("get_incident") and "get_incident" in offered:
        return [("get_incident", {"incident_id": t.context["incident_id"]})]
    inc = t.incident
    line_id = t.context.get("line_id") or inc.get("line_id")
    if not line_id:
        return []
    hours = _window_hours(inc)
    batch: list[Call] = []
    for group in ("defect_code", "machine"):
        if "get_defect_pareto" in offered and not t.called("get_defect_pareto", group_by=group):
            batch.append(("get_defect_pareto", {"group_by": group, "line_id": line_id, "hours": hours}))
    if "correlate_defects_with_lots" in offered and not t.called("correlate_defects_with_lots"):
        batch.append(("correlate_defects_with_lots", {"line_id": line_id, "hours": hours}))
    if batch:
        return batch
    codes = t.data("get_defect_pareto", group_by="defect_code").get("rows") or []
    if codes and "get_quality_defects" in offered and not t.called("get_quality_defects"):
        # The latest individual records: inspectors' notes often name the cause.
        return [("get_quality_defects", {"line_id": line_id, "hours": hours, "limit": 10})]
    if "search_knowledge" in offered and not t.called("search_knowledge"):
        code = codes[0]["key"] if codes else "defect"
        return [("search_knowledge", {"query": f"{code} defect spike lot", "limit": 3})]
    return []


def quality_findings(t: Transcript) -> dict[str, Any]:
    inc = t.incident
    details = inc.get("details") or {}
    codes = t.data("get_defect_pareto", group_by="defect_code").get("rows") or []
    machines = t.data("get_defect_pareto", group_by="machine").get("rows") or []
    corr = t.data("correlate_defects_with_lots")
    lots = corr.get("lots") or []
    kb = t.ref("search_knowledge")
    inc_ref = t.ref("get_incident")
    code_ref = t.ref("get_defect_pareto", group_by="defect_code")
    machine_ref = t.ref("get_defect_pareto", group_by="machine")
    corr_ref = t.ref("correlate_defects_with_lots")
    trends: list[dict[str, Any]] = []
    correlations: list[dict[str, Any]] = []
    recs: list[dict[str, Any]] = []
    if details.get("defect_rate") is not None and inc_ref:
        trends.append(
            {
                "text": f"Defect rate {details['defect_rate']:.1%} over {details.get('window_hours', 6):g} h "
                f"({details.get('inspections')} inspections, {details.get('sampled_units')} units sampled).",
                "evidence_refs": inc_ref,
            }
        )
    if codes and code_ref:
        top = ", ".join(f"{c['label']} {c['share']:.0%}" for c in codes[:3])
        trends.append({"text": f"Defect mix by code: {top}.", "evidence_refs": code_ref})
    top_lot = lots[0] if lots else None
    if top_lot and corr_ref:
        share = top_lot["share_of_line_defects"]
        text = (
            f"Material lot {top_lot['lot_number']} ({top_lot['sku']}) from supplier {top_lot['supplier_code']} "
            f"carries {share:.0%} of the line's defect units (mostly {top_lot['top_defect_code']})."
        )
        correlations.append(
            {"text": text, "confidence": round(min(0.9, 0.4 + share / 2), 2), "evidence_refs": corr_ref + kb[:1]}
        )
        if share >= 0.5:
            recs.append(
                {
                    "text": f"Quarantine the remaining stock of lot {top_lot['lot_number']}, switch the line to "
                    f"another lot and open a non-conformance report with {top_lot['supplier_code']} (SOP Q-15).",
                    "priority": "P1" if inc.get("severity") == "CRITICAL" else "P2",
                    "evidence_refs": corr_ref + kb[:1],
                }
            )
    if machines and machine_ref:
        m = machines[0]
        if m["key"] != "unattributed":
            confidence = round(min(0.8, 0.2 + m["share"] / 2), 2)
            correlations.append(
                {
                    "text": f"Machine {m['label']} accounts for {m['share']:.0%} of defect units.",
                    "confidence": confidence,
                    "evidence_refs": machine_ref,
                }
            )
            if m["share"] >= 0.5 and (not top_lot or top_lot["share_of_line_defects"] < 0.5):
                recs.append(
                    {
                        "text": f"Request a maintenance inspection of {m['label']}.",
                        "priority": "P2",
                        "evidence_refs": machine_ref,
                    }
                )
    if code_ref or inc_ref:
        recs.append(
            {
                "text": "Tighten sampling on the line until three consecutive inspections pass (SOP Q-12).",
                "priority": "P2",
                "evidence_refs": (kb or code_ref or inc_ref)[:1],
            }
        )
    correlations.sort(key=lambda c: -c["confidence"])
    lead = correlations[0]["text"] if correlations else "No dominant machine or lot."
    return {
        "summary": f"{inc.get('title', 'Defect investigation')}. {lead}"[:2000],
        "trends": trends,
        "correlations": correlations[:10],
        "recommended_inspections": recs[:10],
    }


# ====================================================================== supply chain


def _supply_targets(t: Transcript) -> list[dict[str, Any]]:
    """Items to work on: the item the orchestrator named, else the HIGH/CRITICAL at-risk items (at most two)."""
    item_id = t.context.get("inventory_item_id")
    if item_id:
        inv = t.data("get_inventory", inventory_item_id=item_id).get("items") or []
        risk = next(
            (r for r in t.data("get_inventory_at_risk").get("items") or [] if r["inventory_item_id"] == item_id), None
        )
        if risk:
            return [risk]
        return [{**inv[0], "severity": None, "supplier_status": None}] if inv else []
    risks = t.data("get_inventory_at_risk").get("items") or []
    return [r for r in risks if r["severity"] in ("HIGH", "CRITICAL")][:2]


def supply_next(t: Transcript, offered: set[str]) -> list[Call]:
    if t.context.get("incident_id") and not t.called("get_incident") and "get_incident" in offered:
        return [("get_incident", {"incident_id": t.context["incident_id"]})]
    inc = t.incident
    factory_id = t.context.get("factory_id") or inc.get("factory_id")
    first: list[Call] = []
    if "get_inventory_at_risk" in offered and not t.called("get_inventory_at_risk"):
        first.append(("get_inventory_at_risk", {"factory_id": factory_id, "horizon_days": 14} if factory_id else {}))
    item_id = t.context.get("inventory_item_id")
    if item_id and "get_inventory" in offered and not t.called("get_inventory", inventory_item_id=item_id):
        first.append(("get_inventory", {"inventory_item_id": item_id}))
    if first:
        return first
    targets = _supply_targets(t)
    for item in targets:
        iid = item["inventory_item_id"]
        supplier_id = t.context.get("supplier_id") if item_id else None
        supplier_id = supplier_id or item.get("preferred_supplier_id")
        batch: list[Call] = []
        if (
            supplier_id
            and "get_supplier_status" in offered
            and not t.called("get_supplier_status", supplier_id=supplier_id)
        ):
            batch.append(("get_supplier_status", {"supplier_id": supplier_id}))
        if "get_purchase_orders" in offered and not t.called("get_purchase_orders", inventory_item_id=iid):
            batch.append(("get_purchase_orders", {"inventory_item_id": iid}))
        if batch:
            return batch
        if (
            _needs_alternative(t, item, supplier_id)
            and "find_alternative_suppliers" in offered
            and not t.called("find_alternative_suppliers", inventory_item_id=iid)
        ):
            return [("find_alternative_suppliers", {"inventory_item_id": iid})]
    if "search_knowledge" in offered and not t.called("search_knowledge") and targets:
        return [("search_knowledge", {"query": "stock-out risk supplier disruption purchase", "doc_type": "SOP"})]
    for item in targets:
        proposal = _purchase(t, item, inc)
        already = any(
            r.args.get("lines", [{}])[0].get("inventory_item_id") == item["inventory_item_id"]
            for r in t.all("propose_purchase_request")
        )
        if proposal and "propose_purchase_request" in offered and not already:
            return [("propose_purchase_request", proposal)]
    return []


def _supplier_view(t: Transcript, supplier_id: str | None) -> dict[str, Any]:
    return t.data("get_supplier_status", supplier_id=supplier_id) if supplier_id else {}


def _needs_alternative(t: Transcript, item: dict[str, Any], supplier_id: str | None) -> bool:
    s = _supplier_view(t, supplier_id)
    status = s.get("status") or item.get("supplier_status")
    if status in UNRELIABLE:
        return True
    if item.get("unreliable_incoming", 0) > 0:
        return True
    # A quality problem with this supplier: know the alternatives.
    return bool(t.context.get("inventory_item_id") and t.context.get("supplier_id"))


def _purchase(t: Transcript, item: dict[str, Any], inc: dict[str, Any]) -> dict[str, Any] | None:
    """A purchase that closes the gap, only for a stock-out risk (not for a quality follow-up)."""
    if item.get("severity") not in ("HIGH", "CRITICAL") or inc.get("category") not in ("SUPPLY", None):
        return None
    iid = item["inventory_item_id"]
    preferred = item.get("preferred_supplier_id")
    alt = t.data("find_alternative_suppliers", inventory_item_id=iid)
    s = _supplier_view(t, preferred)
    unreliable = (s.get("status") or item.get("supplier_status")) in UNRELIABLE or item.get(
        "unreliable_incoming", 0
    ) > 0
    if unreliable:
        candidates = alt.get("candidates") or []
        if not candidates:
            return None
        supplier = candidates[0]
        supplier_id, lead, code = supplier["supplier_id"], supplier["lead_time_days"], supplier["code"]
    else:
        if not preferred or not s:
            return None
        supplier_id, lead, code = preferred, s.get("performance", {}).get("lead_time_days", 14), s.get("code")
    usage = float(item["daily_usage"])
    need = (
        usage * (lead + 7)
        + float(item["safety_stock"])
        - float(item["available"])
        - float(item.get("reliable_incoming", 0))
    )
    ceiling = float(alt.get("max_agent_quantity") or usage * 90)
    qty = min(ceiling, max(need, usage * 7))
    qty = float(math.floor(qty)) if qty >= 1 else round(qty, 3)
    if qty <= 0:
        return None
    refs = t.refs("get_inventory_at_risk", "get_supplier_status", "get_purchase_orders", "find_alternative_suppliers")
    factory_id = item.get("factory_id") or inc.get("factory_id")
    why = "preferred supplier unreliable" if unreliable else "cover below lead time"
    return {
        "supplier_id": supplier_id,
        "factory_id": factory_id,
        "lines": [{"inventory_item_id": iid, "quantity": qty}],
        "reason": f"Stock-out risk for {item['sku']}: {item.get('days_of_cover')} days of cover; {why}.",
        "justification": f"{item['sku']} {item.get('severity')}: {item['available']} {item['unit']} available against "
        f"{usage:g}/day usage and {item['safety_stock']} safety stock; ordering {qty:g} from {code} "
        f"({lead}-day lead time) covers lead time plus one week.",
        "evidence_refs": refs[:8],
        **({"incident_id": inc["incident_id"]} if inc.get("incident_id") else {}),
    }


def supply_findings(t: Transcript) -> dict[str, Any]:
    risks = t.data("get_inventory_at_risk").get("items") or []
    risk_ref = t.ref("get_inventory_at_risk")
    at_risk = [
        {
            "text": f"{r['sku']} ({r['severity']}): {r['available']} {r['unit']} available, {r['days_of_cover']} days "
            f"of cover, safety stock {r['safety_stock']}; reliable incoming {r['reliable_incoming']}, unreliable "
            f"{r['unreliable_incoming']}.",
            "evidence_refs": risk_ref,
        }
        for r in risks[:5]
        if risk_ref
    ]
    supplier_risks = []
    for r in t.all("get_supplier_status"):
        if not r.ok:
            continue
        s = r.data or {}
        perf = s.get("performance") or {}
        supplier_risks.append(
            {
                "text": f"Supplier {s['code']} ({s['name']}) is {s['status']}: on-time "
                f"{perf.get('on_time_delivery_rate', 0):.0%}, {perf.get('delayed_purchase_orders', 0)} delayed "
                f"order(s), {perf.get('defect_units_on_lots_90d', 0)} defect units on its lots in 90 days.",
                "evidence_refs": [r.ref],
            }
        )
    skus = {r["inventory_item_id"]: r["sku"] for r in risks}
    for r in t.all("get_inventory"):
        skus.update({i["inventory_item_id"]: i["sku"] for i in (r.data or {}).get("items", [])})
    options: list[dict[str, Any]] = []
    for r in t.all("propose_purchase_request"):
        line = r.args["lines"][0]
        if r.ok:
            d = r.data or {}
            sku = skus.get(line["inventory_item_id"], line["inventory_item_id"])
            options.append(
                {
                    "text": f"Approve purchase request {d['approval_request_id']}: {line['quantity']:g} of {sku} "
                    f"({d['title']}).",
                    "priority": "P1",
                    "evidence_refs": [r.ref, *r.args["evidence_refs"][:3]],
                }
            )
        else:
            options.append(
                {
                    "text": f"Purchase proposal not submitted ({r.error}); review sourcing manually.",
                    "priority": "P2",
                    "evidence_refs": r.args["evidence_refs"][:3] or risk_ref,
                }
            )
    for r in t.all("find_alternative_suppliers"):
        if r.ok:
            for c in (r.data or {}).get("candidates", [])[:2]:
                options.append(
                    {
                        "text": f"Alternative for {(r.data or {}).get('sku')}: {c['code']} {c['name']} "
                        f"({c['lead_time_days']}-day lead, on-time {c['on_time_delivery_rate']:.0%}; "
                        f"{c['qualification']}).",
                        "priority": "P3",
                        "evidence_refs": [r.ref],
                    }
                )
    if not options and (risk_ref or supplier_risks):
        options.append(
            {
                "text": "No purchase needed now; keep monitoring cover against open orders.",
                "priority": "P4",
                "evidence_refs": risk_ref or supplier_risks[0]["evidence_refs"],
            }
        )
    focus = t.context.get("inventory_item_id")
    if focus:  # a follow-up about one item and its supplier (e.g. from a quality investigation)
        mine = [a for a, r in zip(at_risk, risks, strict=False) if r["inventory_item_id"] == focus]
        parts: list[str] = [str(x["text"]) for x in [*supplier_risks[:1], *mine[:1]]]
        if not mine:
            parts.append(f"{skus.get(focus, 'The item')} is not at risk of a stock-out.")
        lead = " ".join(parts)
    else:
        first = at_risk[:1] or supplier_risks[:1]
        lead = str(first[0]["text"]) if first else "No item at risk."
    return {
        "summary": lead[:2000],
        "at_risk_items": at_risk,
        "supplier_risks": supplier_risks[:10],
        "sourcing_options": options[:10],
    }


# ====================================================================== production


def production_next(t: Transcript, offered: set[str]) -> list[Call]:
    if t.context.get("incident_id") and not t.called("get_incident") and "get_incident" in offered:
        return [("get_incident", {"incident_id": t.context["incident_id"]})]
    inc = t.incident
    batch: list[Call] = []
    if "get_factory_metrics" in offered and not t.called("get_factory_metrics"):
        batch.append(("get_factory_metrics", {"hours": 24}))
    if "compare_lines" in offered and not t.called("compare_lines"):
        batch.append(("compare_lines", {"hours": 24}))
    if "get_production_orders" in offered and not t.called("get_production_orders"):
        args: dict[str, Any] = {"open_only": True, "limit": 20}
        if t.context.get("inventory_item_id"):
            args["material_item_id"] = t.context["inventory_item_id"]
        elif t.context.get("line_id") or inc.get("line_id"):
            args["line_id"] = t.context.get("line_id") or inc.get("line_id")
        elif t.context.get("factory_id") or inc.get("factory_id"):
            args["factory_id"] = t.context.get("factory_id") or inc.get("factory_id")
        batch.append(("get_production_orders", args))
    return batch


def production_findings(t: Transcript) -> dict[str, Any]:
    lines = t.data("compare_lines").get("lines") or []
    lines_ref = t.ref("compare_lines")
    orders = t.data("get_production_orders").get("orders") or []
    orders_ref = t.ref("get_production_orders")
    shortfalls = [
        {
            "text": f"{ln['name']}: {ln['units_produced']} of {ln['units_target']} units "
            f"(attainment {_pct(ln.get('attainment'))}, OEE {_pct(ln.get('oee'))}, downtime "
            f"{ln['downtime_minutes']} min) over 24 h.",
            "evidence_refs": lines_ref,
        }
        for ln in lines
        if lines_ref and ln.get("attainment") is not None and ln["attainment"] < 0.85
    ][:5]
    comparison = []
    if len(lines) >= 2 and lines_ref:
        worst, best = lines[0], lines[-1]
        comparison.append(
            {
                "text": f"Lowest OEE: {worst['name']} ({_pct(worst.get('oee'))}); highest: {best['name']} "
                f"({_pct(best.get('oee'))}).",
                "evidence_refs": lines_ref,
            }
        )
    recs: list[dict[str, Any]] = []
    cover_days = None
    item_id = t.context.get("inventory_item_id")
    for it in (t.incident.get("details") or {}).get("items") or []:
        if it.get("inventory_item_id") == item_id:
            cover_days = it.get("days_of_cover")
    if orders and orders_ref:
        at_risk = [
            o
            for o in orders
            if cover_days is not None
            and o["starts_in_hours"] is not None
            and o["starts_in_hours"] > float(cover_days) * 24
        ]
        for o in at_risk[:3]:
            recs.append(
                {
                    "text": f"Order {o['order_number']} ({o['sku']}, priority {o['priority']}) starts in "
                    f"{o['starts_in_hours']} h, after the material runs out; resequence or hold it unless supply "
                    f"arrives first (slack {o['slack_hours']} h).",
                    "priority": "P2",
                    "evidence_refs": orders_ref,
                }
            )
        if not at_risk:
            recs.append(
                {
                    "text": f"{len(orders)} open order(s) on the affected lines; none needs to move yet.",
                    "priority": "P4",
                    "evidence_refs": orders_ref,
                }
            )
    lead = shortfalls[0]["text"] if shortfalls else "No line is below 85 % attainment over the last 24 h."
    return {
        "summary": lead[:2000],
        "shortfalls": shortfalls,
        "line_comparison": comparison,
        "schedule_recommendations": recs[:10],
    }
