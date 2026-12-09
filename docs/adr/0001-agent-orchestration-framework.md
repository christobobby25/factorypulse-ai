# ADR-0001: Agent orchestration with LangGraph behind a framework-agnostic tool layer

* Status: Proposed · Date: 2026-12-08

## Context
The spec allows Microsoft Agent Framework (MAF) or LangGraph. We need supervisor/handoff orchestration, durable checkpointing (resume after a crash), deterministic control flow for tests, structured outputs, and Azure OpenAI / Foundry model support.

## Decision
Use **LangGraph** (Python) for orchestration, with the Postgres checkpointer. Tools, authorization, validation and logging live in `factorypulse.tools`, which has **no** LangGraph dependency. The same registry serves the MCP server.

## Consequences
* Mature graph semantics, interrupts and checkpointing; easy to unit test with a scripted fake model.
* The models are still Azure OpenAI deployments in Microsoft Foundry, so the Azure story is intact.
* Swapping to MAF later means rewriting only the graph wiring (`agents/graphs/*`), not tools, prompts or evals. We re-evaluate MAF at M5 if the project owner prefers Microsoft-ecosystem alignment.
* Pin the exact `langgraph` and `langchain-openai` versions at M3.
