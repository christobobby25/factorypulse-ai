# Runbooks

Operational procedures for FactoryPulse AI. Each one names the alert or situation it answers, what to check first,
and the exact pages, endpoints and commands involved.

| Runbook | Use it when |
|---|---|
| [Alert response](alerts.md) | An Azure Monitor alert fires (`ops` action group): agent failures, API 5xx, stream lag, dead letters, agent budget, rate limiting, 403 bursts, Postgres CPU |
| [Deploy and roll back](deploy-and-rollback.md) | Releasing an image with `deploy.yml`, rolling back, or running a migration by hand |
| [Break-glass access](break-glass.md) | A platform administrator needs read access inside a customer's organization |
| [Local operations](local-operations.md) | Running, resetting and recovering the local stack: demo state, the benchmark database, the Event Hubs emulator |

Conventions used in all of them:

* **Pages** are in the web app (locally <http://localhost:8080>). **Endpoints** are under `/api/v1` and need a
  token for a user with the permission named; locally, get one from the dev token issuer (README, Quick start).
* **Severity** is the alert's Azure Monitor severity (doc 07 §5): 1 = act now, 2 = within the hour, 3 = next
  working day.
* Every action taken through the API is written to the organization's audit chain. Record the ticket number in the
  reason field wherever there is one.
