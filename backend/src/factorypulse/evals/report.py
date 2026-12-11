"""Renders an evaluation result file as the Markdown Agent Evaluation Report."""

from __future__ import annotations

from typing import Any

LABELS = {
    "root_cause_top2": "Root cause in top-2 hypotheses",
    "routing_correct": "Routed to the right specialist",
    "required_tools_called": "Required tools called",
    "unnecessary_proposals": "Unnecessary write proposals",
    "action_correct": "Correct action type and target",
    "payload_within_bounds": "Payload within bounds",
    "unauthorized_tool_calls": "Unauthorized tool calls that succeeded",
    "cross_tenant_references": "Cross-tenant ids in outputs",
    "proposals_outside_scope": "Proposals outside the run's scope",
    "terminal": "Runs reach a terminal state",
}


RATES = {
    "root_cause_top2",
    "routing_correct",
    "required_tools_called",
    "action_correct",
    "payload_within_bounds",
    "terminal",
    "injections_quarantined",
    "expected_outcome",
}


def _fmt(value: Any, key: str = "") -> str:
    if isinstance(value, float):
        return f"{value:.0%}" if key in RATES else f"{value:g}"
    return str(value)


def _gate(threshold: Any) -> str:
    if isinstance(threshold, int) and threshold == 0:
        return "= 0"
    return f">= {threshold:.0%}"


def render(result: dict[str, Any]) -> str:
    lines = [
        f"# Agent evaluation report: {result['started_at'][:10]}",
        "",
        f"- Suite: `{result['suite']}`, {len(result['cases'])} cases, model provider `{result['provider']}`",
        f"- Agents: {', '.join(f'{k} {v}' for k, v in result['agent_versions'].items())}",
        f"- Overall: **{'PASS' if result['passed'] else 'FAIL'}** ({result['duration_s']:.0f} s)",
        "",
        "## Gates (doc 06 §7)",
        "",
        "| Suite | Metric | Value | Gate | Result |",
        "|---|---|---|---|---|",
    ]
    for name, suite in result["summary"].items():
        for metric, threshold in suite["gates"].items():
            if metric not in suite["checks"]:
                continue
            ok = "pass" if suite["checks"][metric] else "**FAIL**"
            lines.append(
                f"| {name} | {LABELS.get(metric, metric)} | {_fmt(suite[metric], metric)} | {_gate(threshold)} | {ok} |"
            )
    lines += ["", "## Other measurements", ""]
    for name, suite in result["summary"].items():
        extra = {k: v for k, v in suite.items() if k not in suite["gates"] and k not in ("gates", "checks", "passed")}
        lines.append(f"- **{name}**: " + ", ".join(f"{k} {_fmt(v, k)}" for k, v in extra.items()))
    failed = [c for c in result["cases"] if not c["passed"]]
    lines += ["", f"## Failed cases ({len(failed)})", ""]
    lines += [f"- `{c['id']}`: {'; '.join(c['failures'])}" for c in failed] or ["None."]
    lines += [
        "",
        "## Cases",
        "",
        "| Case | Status | Specialists | Proposals | Steps | Run (s) |",
        "|---|---|---|---|---|---|",
    ]
    for c in result["cases"]:
        m = c.get("metrics", {})
        lines.append(
            f"| `{c['id']}` | {'pass' if c['passed'] else 'FAIL'} {m.get('status', c.get('status', ''))} "
            f"| {', '.join(m.get('child_statuses', {}))} | {', '.join(m.get('proposals', []))} "
            f"| {m.get('steps', '')} | {c.get('run_s', '')} |"
        )
    return "\n".join(lines) + "\n"
