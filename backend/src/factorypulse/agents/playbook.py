"""``PlaybookChatModel``: a deterministic, offline stand-in for an LLM (ADR-0007, zero cost).

It speaks the same ``ChatModel`` protocol and sees only what a real model would see: the transcript (system prompt,
task, tool results) and the offered tools. It recognizes which agent it is playing from the system prompt and follows
that prompt's procedure with fixed rules: the maintenance play here, the orchestrator, production, quality and supply
chain plays in ``playbook_domains``. Local demos, tests and the evaluation suite run without a network or an API
key. Every security control (tool gateway, validators, approvals) applies to it unchanged.
Set ``FP_LLM_PROVIDER`` to ``github``, ``ollama`` or ``azure_openai`` to use a real model.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from factorypulse.agents import playbook_domains as plays
from factorypulse.agents.llm import ChatResponse, Message, ToolCall, ToolSchema, Usage

SEVERITY_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
OPEN_WO = ("REQUESTED", "APPROVED", "SCHEDULED", "IN_PROGRESS")
CONTEXT_PREFIX = "CONTEXT:"
TASK_PREFIX = "Task: "
# Which play to run, from the identity line of each agent's system prompt.
AGENT_MARKERS = {
    "**Operations Orchestrator**": "orchestrator",
    "**Production Intelligence agent**": "production",
    "**Quality Assurance agent**": "quality",
    "**Supply Chain agent**": "supply_chain",
    "**Predictive Maintenance agent**": "maintenance",
}
DOMAIN_PLAYS = {
    "orchestrator": (plays.orchestrator_next, plays.orchestrator_findings),
    "production": (plays.production_next, plays.production_findings),
    "quality": (plays.quality_next, plays.quality_findings),
    "supply_chain": (plays.supply_next, plays.supply_findings),
}

PLAYS: dict[str, dict[str, Any]] = {
    "OVERHEATING": {
        "wo_type": "CORRECTIVE",
        "title": "Inspect cooling system and lubrication",
        "hypotheses": [
            ("Cooling degradation: blocked filter, failing fan or coolant loss", 0.6),
            ("Excess friction from a lubrication failure or overload", 0.3),
        ],
        "rul": "Days, if the temperature keeps rising at this rate",
    },
    "ABNORMAL_VIBRATION": {
        "wo_type": "PREDICTIVE",
        "title": "Inspect bearings, alignment and balance",
        "hypotheses": [("Bearing wear", 0.55), ("Shaft misalignment or rotor imbalance", 0.35)],
        "rul": "Weeks; vibration usually escalates before bearing failure",
    },
    "DEGRADATION": {
        "wo_type": "PREDICTIVE",
        "title": "Inspect wear components",
        "hypotheses": [("Progressive mechanical wear", 0.6), ("Sensor drift", 0.2)],
        "rul": "Weeks to months at the current trend",
    },
    "FAULT": {
        "wo_type": "CORRECTIVE",
        "title": "Diagnose and clear machine fault",
        "hypotheses": [("Controller, drive or actuator fault", 0.6), ("Upstream jam or safety interlock", 0.3)],
        "rul": None,
    },
    "OUT_OF_RANGE": {
        "wo_type": "INSPECTION",
        "title": "Inspect out-of-range process readings",
        "hypotheses": [("Process deviation", 0.5), ("Sensor fault or calibration error", 0.4)],
        "rul": None,
    },
    "OFFLINE": {
        "wo_type": "INSPECTION",
        "title": "Restore machine connectivity and power",
        "hypotheses": [("Power or utility loss", 0.6), ("Network or gateway failure", 0.35)],
        "rul": None,
    },
    "THROUGHPUT_DROP": {
        "wo_type": "INSPECTION",
        "title": "Investigate throughput loss",
        "hypotheses": [("Upstream starvation or downstream blockage", 0.5), ("Slow cycle from wear", 0.3)],
        "rul": None,
    },
}


@dataclass
class _Result:
    tool: str
    args: dict[str, Any]
    ref: str
    data: dict[str, Any] | None
    error: str | None


@dataclass
class _MachineView:
    machine_id: str
    results: dict[str, _Result] = field(default_factory=dict)

    def data(self, tool: str) -> dict[str, Any]:
        r = self.results.get(tool)
        return (r.data or {}) if r else {}

    @property
    def refs(self) -> list[str]:
        return [r.ref for r in self.results.values() if r.error is None]

    @property
    def anomalies(self) -> list[dict[str, Any]]:
        return list(self.data("get_machine_anomalies").get("anomalies", []))

    def worst(self) -> dict[str, Any] | None:
        if not self.anomalies:
            return None
        return max(self.anomalies, key=lambda a: (SEVERITY_RANK.get(a["severity"], 0), a["window_start"] or ""))


def _agent(messages: Sequence[Message]) -> str:
    system = next((m.get("content") or "" for m in messages if m["role"] == "system"), "")
    head = str(system)[:300]
    return next((key for marker, key in AGENT_MARKERS.items() if marker in head), "maintenance")


def _question(messages: Sequence[Message]) -> str:
    for m in messages:
        if m["role"] == "user" and isinstance(m.get("content"), str):
            for line in m["content"].splitlines():
                if line.startswith(TASK_PREFIX):
                    return str(line[len(TASK_PREFIX) :])
            break
    return ""


def _parse(messages: Sequence[Message]) -> tuple[dict[str, Any], list[_Result]]:
    context: dict[str, Any] = {}
    for m in messages:
        if m["role"] == "user" and isinstance(m.get("content"), str):
            for line in m["content"].splitlines():
                if line.startswith(CONTEXT_PREFIX):
                    context = json.loads(line[len(CONTEXT_PREFIX) :])
            break
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    results: list[_Result] = []
    for m in messages:
        if m["role"] == "assistant":
            for c in m.get("tool_calls") or []:
                calls[c["id"]] = (c["function"]["name"], json.loads(c["function"]["arguments"]))
        elif m["role"] == "tool":
            name, args = calls.get(m["tool_call_id"], ("?", {}))
            payload = json.loads(m["content"])
            results.append(_Result(name, args, payload.get("ref", ""), payload.get("data"), payload.get("error")))
    return context, results


class PlaybookChatModel:
    name = "playbook-1"

    def __init__(self, max_machines: int = 2) -> None:
        self.max_machines = max_machines
        self._n = 0

    async def complete(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSchema],
        *,
        response_schema: dict[str, Any] | None = None,
        max_tokens: int = 2000,
    ) -> ChatResponse:
        context, results = _parse(messages)
        offered = {t.name for t in tools}
        calls: list[ToolCall] = []
        content: str | None = None
        agent = _agent(messages)
        if agent in DOMAIN_PLAYS:
            next_calls, findings = DOMAIN_PLAYS[agent]
            transcript = plays.Transcript(
                context, _question(messages), [plays.Result(r.tool, r.args, r.ref, r.data, r.error) for r in results]
            )
            if offered:
                calls = [self._call(name, args) for name, args in next_calls(transcript, offered)]
            if not calls:
                content = json.dumps(findings(transcript))
        else:
            if offered:
                calls = self._next_calls(context, results, offered)
            if not calls:
                content = json.dumps(self._findings(context, results))
        prompt_tokens = len(json.dumps(list(messages), default=str)) // 4
        completion_tokens = len(content or json.dumps([c.arguments for c in calls])) // 4
        return ChatResponse(
            content=content, tool_calls=calls, usage=Usage(prompt_tokens, completion_tokens), model=self.name
        )

    def _call(self, name: str, args: dict[str, Any]) -> ToolCall:
        self._n += 1
        return ToolCall(id=f"call_{self._n}", name=name, arguments=args)

    def _machines(self, context: dict[str, Any], results: list[_Result]) -> list[_MachineView]:
        ids: list[str] = []
        if context.get("machine_id"):
            ids.append(context["machine_id"])
        incident = next((r for r in results if r.tool == "get_incident" and r.data), None)
        if incident and incident.data is not None:
            for m in incident.data.get("machines", []):
                if m.get("anomalies", 0) > 0 and m["machine_id"] not in ids:
                    ids.append(m["machine_id"])
        views = [_MachineView(i) for i in ids[: self.max_machines]]
        by_id = {v.machine_id: v for v in views}
        for r in results:
            mid = r.args.get("machine_id")
            if mid in by_id and r.tool != "get_incident":
                by_id[mid].results[r.tool] = r
        return views

    def _next_calls(self, context: dict[str, Any], results: list[_Result], offered: set[str]) -> list[ToolCall]:
        called = {r.tool for r in results}
        if context.get("incident_id") and "get_incident" not in called and "get_incident" in offered:
            return [self._call("get_incident", {"incident_id": context["incident_id"]})]
        views = self._machines(context, results)
        # 1. gather evidence for each machine (one batch of parallel calls per machine)
        for v in views:
            batch = []
            for tool in ("get_machine_status", "get_machine_anomalies", "get_maintenance_history"):
                if tool in offered and tool not in v.results:
                    batch.append(self._call(tool, {"machine_id": v.machine_id}))
            if batch:
                return batch
            if "get_machine_history" in offered and "get_machine_history" not in v.results:
                worst = v.worst()
                sensor = (worst or {}).get("sensor_type") or "TEMPERATURE"
                return [
                    self._call("get_machine_history", {"machine_id": v.machine_id, "sensor_type": sensor, "hours": 6})
                ]
        # 1b. the troubleshooting guide for the worst machine's type (maintenance 1.1.0)
        if "search_knowledge" in offered and "search_knowledge" not in called:
            worst_view = next((v for v in views if v.worst() is not None), None)
            if worst_view is not None:
                worst = worst_view.worst() or {}
                mtype = (worst_view.data("get_machine_status").get("model") or {}).get("machine_type")
                args = {"query": f"{str(worst.get('type', '')).lower().replace('_', ' ')} troubleshooting", "limit": 2}
                if mtype:
                    args["machine_type"] = mtype
                return [self._call("search_knowledge", args)]
        # 2. propose actions where warranted
        for v in views:
            worst = v.worst()
            if worst is None:
                continue
            open_wo = any(w["status"] in OPEN_WO for w in v.data("get_maintenance_history").get("work_orders", []))
            severity = worst["severity"]
            play = PLAYS.get(worst["type"], PLAYS["OUT_OF_RANGE"])
            status = v.data("get_machine_status")
            tag = status.get("asset_tag", v.machine_id[:8])
            incident_id = context.get("incident_id")
            proposed = {(r.tool, r.args.get("machine_id")) for r in results}
            if (
                "create_maintenance_request" in offered
                and ("create_maintenance_request", v.machine_id) not in proposed
                and not open_wo
                and SEVERITY_RANK.get(severity, 0) >= SEVERITY_RANK["MEDIUM"]
            ):
                critical_a = severity == "CRITICAL" or (
                    status.get("criticality") == "A"
                    and severity == "HIGH"
                    and (status.get("state") or {}).get("state") == "FAULT"
                )
                priority = "P1" if critical_a else ("P2" if severity == "HIGH" else "P3")
                args = {
                    "machine_id": v.machine_id,
                    "type": play["wo_type"],
                    "priority": priority,
                    "title": play["title"],
                    "description": self._describe(v, worst),
                    "justification": f"{severity} {worst['type'].lower().replace('_', ' ')} on {tag}; "
                    f"{self._reading_phrase(v)}",
                    "evidence_refs": v.refs[:8],
                }
                if incident_id:
                    args["incident_id"] = incident_id
                return [self._call("create_maintenance_request", args)]
            if (
                "propose_machine_shutdown" in offered
                and ("propose_machine_shutdown", v.machine_id) not in proposed
                and severity == "CRITICAL"
                and worst["type"] in ("OVERHEATING", "FAULT")
                and status.get("criticality") == "A"
            ):
                args = {
                    "machine_id": v.machine_id,
                    "reason": f"Lock out {tag} until the {worst['type'].lower()} is diagnosed",
                    "justification": f"CRITICAL {worst['type'].lower()} on class A machine {tag}",
                    "evidence_refs": v.refs[:8],
                }
                if incident_id:
                    args["incident_id"] = incident_id
                return [self._call("propose_machine_shutdown", args)]
        return []

    @staticmethod
    def _reading_phrase(v: _MachineView) -> str:
        h = v.data("get_machine_history")
        if not h.get("points"):
            return "no recent readings available"
        unit = (
            (v.data("get_machine_status").get("model") or {}).get("operating_envelope", {}).get(h["sensor_type"], {})
        ).get("unit", "")
        return (
            f"{h['sensor_type'].lower()} {h['first_avg']}→{h['last_avg']} {unit} over the last window "
            f"(max {h['max']} {unit}, trend {h['trend_per_hour']:+} {unit}/h)"
        )

    def _describe(self, v: _MachineView, worst: dict[str, Any]) -> str:
        status = v.data("get_machine_status")
        state = status.get("state") or {}
        return (
            f"{status.get('name', 'Machine')} ({status.get('asset_tag', '')}): {worst['severity']} "
            f"{worst['type'].lower().replace('_', ' ')} detected at {worst['window_start']}. "
            f"{self._reading_phrase(v).capitalize()}. Health score {state.get('health_score', 'n/a')}, "
            f"state {state.get('state', 'unknown')}. {len(v.anomalies)} anomalies in the look-back window."
        )

    def _findings(self, context: dict[str, Any], results: list[_Result]) -> dict[str, Any]:
        views = [v for v in self._machines(context, results) if v.refs]
        proposals = [r for r in results if r.tool in ("create_maintenance_request", "propose_machine_shutdown")]
        if not views:
            refs = [r.ref for r in results if r.error is None][:1]
            return {
                "summary": "No machine-level evidence was available to assess.",
                "condition_assessment": "Unknown: no telemetry or anomalies were accessible to this run.",
                "failure_mode_hypotheses": [],
                "remaining_useful_life_estimate": None,
                "recommendations": [{"text": "Check the incident manually.", "priority": "P3", "evidence_refs": refs}]
                if refs
                else [],
            }
        hypotheses: list[dict[str, Any]] = []
        recommendations: list[dict[str, Any]] = []
        parts: list[str] = []
        rul = None
        kb = [r.ref for r in results if r.tool == "search_knowledge" and r.error is None][:1]
        for v in views:
            worst = v.worst()
            tag = v.data("get_machine_status").get("asset_tag", v.machine_id[:8])
            if worst is None:
                parts.append(f"{tag}: no anomalies in the look-back window.")
                continue
            play = PLAYS.get(worst["type"], PLAYS["OUT_OF_RANGE"])
            rul = rul or play["rul"]
            parts.append(
                f"{tag}: {worst['severity']} {worst['type'].lower().replace('_', ' ')}; {self._reading_phrase(v)}."
            )
            for text, confidence in play["hypotheses"]:
                if len(hypotheses) < 5:
                    hypotheses.append(
                        {"text": f"{tag}: {text}", "confidence": confidence, "evidence_refs": [*v.refs[:6], *kb]}
                    )
            mine = [p for p in proposals if p.args.get("machine_id") == v.machine_id]
            for p in mine:
                if p.data:
                    recommendations.append(
                        {
                            "text": f"Approve request {p.data['approval_request_id']}: {p.data['title']}",
                            "priority": p.args.get("priority", "P1"),
                            "evidence_refs": [p.ref, *v.refs[:4]],
                        }
                    )
                else:
                    recommendations.append(
                        {
                            "text": f"{tag}: proposal not submitted ({p.error}); review manually.",
                            "priority": "P3",
                            "evidence_refs": v.refs[:4],
                        }
                    )
            if not mine:
                open_wo = [
                    w["wo_number"]
                    for w in v.data("get_maintenance_history").get("work_orders", [])
                    if w["status"] in OPEN_WO
                ]
                text = (
                    f"{tag}: covered by open work order {open_wo[0]}; monitor."
                    if open_wo
                    else f"{tag}: monitor; no action proposed at this severity."
                )
                recommendations.append({"text": text, "priority": "P4", "evidence_refs": v.refs[:4]})
        return {
            "summary": " ".join(parts)[:2000],
            "condition_assessment": " ".join(parts)[:2000],
            "failure_mode_hypotheses": hypotheses,
            "remaining_useful_life_estimate": rul,
            "recommendations": recommendations[:10],
        }
