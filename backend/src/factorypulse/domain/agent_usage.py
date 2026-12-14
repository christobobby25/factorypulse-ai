"""Agent usage: tokens, cost and budgets (M9, doc 06 §8): the data behind the AI usage page.

Scope-filtered like the run list (``agent_run:read``): a factory-scoped manager sees the runs in their factories.
Budgets are the organization's (``organizations.settings.agent_budgets``) and count every run, which is how the
worker enforces them; they are shown only to holders of ``agent_run:read`` at organization scope.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import text

from factorypulse.agents.service import org_budgets
from factorypulse.authz.engine import org_path
from factorypulse.domain.common import require
from factorypulse.domain.context import Ctx


class UsageTotals(BaseModel):
    runs: int
    succeeded: int
    failed: int  # FAILED, TIMED_OUT
    budget_exceeded: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    avg_tokens_per_run: float | None
    avg_cost_per_run: float | None


class UsageDay(BaseModel):
    day: date
    runs: int
    tokens: int
    cost_usd: float
    failed: int


class UsageByAgent(BaseModel):
    agent_key: str
    runs: int
    tokens: int
    cost_usd: float
    failed: int
    p95_duration_s: float | None


class UsageByModel(BaseModel):
    model: str
    calls: int
    prompt_tokens: int
    completion_tokens: int


class Budget(BaseModel):
    runs_per_hour: int
    runs_last_hour: int
    tokens_per_day: int
    tokens_today: int


class AgentUsage(BaseModel):
    days: int
    since: datetime
    totals: UsageTotals
    daily: list[UsageDay]
    by_agent: list[UsageByAgent]
    by_model: list[UsageByModel]
    budget: Budget | None  # organization-wide readers only


# Run counts are of top-level runs (what users start); tokens and cost include the specialists they delegate to.
# ``by_agent`` counts every run of each agent, children included.
TOP = "r.parent_run_id IS NULL"


def _scope(ctx: Ctx) -> tuple[str, dict[str, Any]]:
    paths = ctx.principal.allowed_paths("agent_run:read")
    if paths is None:
        return "TRUE", {}
    return "r.scope_path <@ CAST(:paths AS ltree[])", {"paths": paths}


async def usage(ctx: Ctx, days: int) -> AgentUsage:
    if not ctx.principal.has_anywhere("agent_run:read"):
        await require(ctx, "agent_run:read", org_path(ctx.org_id), "agent_run", None)
    since = (datetime.now(UTC) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    where, params = _scope(ctx)
    params |= {"since": since}
    s = ctx.session
    t = (
        (
            await s.execute(
                text(f"""SELECT count(*) FILTER (WHERE {TOP}) AS runs,
                            count(*) FILTER (WHERE {TOP} AND status = 'SUCCEEDED') AS succeeded,
                            count(*) FILTER (WHERE {TOP} AND status IN ('FAILED','TIMED_OUT')) AS failed,
                            count(*) FILTER (WHERE {TOP} AND status = 'BUDGET_EXCEEDED') AS budget_exceeded,
                            coalesce(sum(prompt_tokens), 0) AS prompt_tokens,
                            coalesce(sum(completion_tokens), 0) AS completion_tokens,
                            coalesce(sum(cost_usd), 0)::float8 AS cost_usd
                     FROM agent_runs r WHERE r.queued_at >= :since AND {where}"""),  # noqa: S608 - fixed fragments
                params,
            )
        )
        .mappings()
        .one()
    )
    top = t["runs"]
    tokens = t["prompt_tokens"] + t["completion_tokens"]
    totals = UsageTotals(
        **t,
        avg_tokens_per_run=round(tokens / top, 1) if top else None,
        avg_cost_per_run=round(t["cost_usd"] / top, 6) if top else None,
    )
    daily = [
        UsageDay.model_validate(dict(r))
        for r in (
            await s.execute(
                text(f"""SELECT d::date AS day, count(r.id) FILTER (WHERE r.parent_run_id IS NULL) AS runs,
                            coalesce(sum(r.prompt_tokens + r.completion_tokens), 0) AS tokens,
                            coalesce(sum(r.cost_usd), 0)::float8 AS cost_usd,
                            count(r.id) FILTER (WHERE r.parent_run_id IS NULL
                                                AND r.status IN ('FAILED','TIMED_OUT')) AS failed
                     FROM generate_series(CAST(:since AS date), CAST(now() AS date), interval '1 day') d
                     LEFT JOIN agent_runs r ON r.queued_at >= d AND r.queued_at < d + interval '1 day' AND {where}
                     GROUP BY d ORDER BY d"""),  # noqa: S608
                params,
            )
        ).mappings()
    ]
    by_agent = [
        UsageByAgent.model_validate(dict(r))
        for r in (
            await s.execute(
                text(f"""SELECT r.agent_key, count(*) AS runs,
                            coalesce(sum(r.prompt_tokens + r.completion_tokens), 0) AS tokens,
                            coalesce(sum(r.cost_usd), 0)::float8 AS cost_usd,
                            count(*) FILTER (WHERE r.status IN ('FAILED','TIMED_OUT')) AS failed,
                            percentile_cont(0.95) WITHIN GROUP (
                              ORDER BY extract(epoch FROM r.ended_at - r.started_at))::float8 AS p95_duration_s
                     FROM agent_runs r WHERE r.queued_at >= :since AND {where}
                     GROUP BY r.agent_key ORDER BY tokens DESC, runs DESC"""),  # noqa: S608
                params,
            )
        ).mappings()
    ]
    by_model = [
        UsageByModel.model_validate(dict(r))
        for r in (
            await s.execute(
                text(f"""SELECT coalesce(st.model, 'unknown') AS model, count(*) AS calls,
                            coalesce(sum(st.prompt_tokens), 0) AS prompt_tokens,
                            coalesce(sum(st.completion_tokens), 0) AS completion_tokens
                     FROM agent_steps st JOIN agent_runs r ON r.id = st.agent_run_id
                     WHERE st.kind = 'MODEL_CALL' AND r.queued_at >= :since AND {where}
                     GROUP BY 1 ORDER BY sum(st.prompt_tokens) + sum(st.completion_tokens) DESC"""),  # noqa: S608
                params,
            )
        ).mappings()
    ]
    budget = None
    if ctx.principal.allowed_paths("agent_run:read") is None or ctx.principal.has(
        "agent_run:read", org_path(ctx.org_id)
    ):
        limits = await org_budgets(s, ctx.org_id)
        b = (
            await s.execute(
                text("""SELECT count(*) FILTER (WHERE queued_at > now() - interval '1 hour'
                                                  AND status <> 'BUDGET_EXCEEDED' AND parent_run_id IS NULL) AS hour,
                               coalesce(sum(prompt_tokens + completion_tokens)
                                        FILTER (WHERE queued_at >= date_trunc('day', now())), 0) AS today
                        FROM agent_runs WHERE queued_at >= now() - interval '1 day'""")
            )
        ).one()
        budget = Budget(
            runs_per_hour=limits["runs_per_hour"],
            runs_last_hour=b.hour,
            tokens_per_day=limits["tokens_per_day"],
            tokens_today=b.today,
        )
    return AgentUsage(
        days=days, since=since, totals=totals, daily=daily, by_agent=by_agent, by_model=by_model, budget=budget
    )
