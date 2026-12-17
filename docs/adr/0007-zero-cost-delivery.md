# ADR-0007: Zero-cost delivery (local-first, Terraform validated but not applied)

* Status: Accepted · Date: 2026-12-09

## Context
FactoryPulse AI is a portfolio project with a US$0 budget and no Azure credits. The reference architecture (doc 07, tier C) would cost about US$300–500/month for a dev environment.

## Decision
1. **Local is the primary runtime.** docker compose runs every service against emulators or adapters.
2. **Azure is reached through adapters** (`EventBus`, `TelemetryIngress`, `TimeSeriesStore`, `ChatModel`, `KnowledgeIndex`), each with a local or free implementation and an Azure implementation. Postgres is the default `EventBus` (outbox + `SKIP LOCKED` queue with DLQ, max-delivery and per-key ordering), with Service Bus as the Azure implementation.
3. **LLM:** GitHub Models (free, rate-limited, OpenAI-compatible) or Ollama. Azure OpenAI when configured. Tests use a scripted fake model.
4. **Terraform for the full reference architecture is written and validated in CI** (`fmt`, `validate`, `tflint`, Checkov) but not applied.
5. **Optional live link** on Azure free tiers (tier B) at the end, behind a US$1 budget alert.
6. **Benchmarks run locally** and state the hardware used.

## Consequences
* No spend. The engineering (contracts, security, streaming semantics, agents) is identical to a funded build.
* Claims are stated honestly: "deployable to Azure; Terraform validated; demonstrated locally". Performance numbers reflect a laptop, not Azure SKUs.
* Adapter interfaces add a small amount of abstraction, which also improves testability.

## Update 2026-12-17 (M11): the live link is not taken
Decision 5 stays optional and is **not exercised**. Every Azure subscription, the free one included, needs a credit
card on file, and the project's constraint is no card as well as no spend. The portfolio instead links a recorded
walkthrough (`make walkthrough`, `docs/media/walkthrough.mp4`) and a local quick start. The tier-B configuration
(`infra/envs/free`) and its runbook (doc 07 §10) stay in the repository and keep passing `make infra-check`, so
anyone with a subscription can deploy it.
