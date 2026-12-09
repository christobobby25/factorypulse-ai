"""Structured agent outputs (doc 06 §2). Every claim cites ``evidence_refs``: ids of tool results from the same
run. ``check_evidence`` rejects references the run did not produce (doc 06 §5.5)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=1000)
    confidence: float = Field(ge=0, le=1)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)


class Recommendation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=1000)
    priority: Literal["P1", "P2", "P3", "P4"]
    evidence_refs: list[str] = Field(min_length=1, max_length=20)


class MaintenanceFindings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(max_length=2000)
    condition_assessment: str = Field(max_length=2000)
    failure_mode_hypotheses: list[Hypothesis] = Field(max_length=5)
    remaining_useful_life_estimate: str | None = Field(default=None, max_length=300)
    recommendations: list[Recommendation] = Field(max_length=10)


def cited_refs(findings: BaseModel) -> set[str]:
    refs: set[str] = set()

    def walk(value: object) -> None:
        if isinstance(value, BaseModel):
            for name in type(value).model_fields:
                item = getattr(value, name)
                if name == "evidence_refs" and isinstance(item, list):
                    refs.update(str(r) for r in item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(findings)
    return refs


def check_evidence(findings: BaseModel, known_refs: set[str]) -> list[str]:
    """References not produced by this run (empty = valid)."""
    return sorted(cited_refs(findings) - known_refs)
