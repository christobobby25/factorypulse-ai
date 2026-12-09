# ADR-0006: Entra ID for identity, scoped RBAC stored in PostgreSQL

* Status: Proposed · Date: 2026-12-08

## Context
Roles must be scoped to org, factory, department or line. Entra app roles are flat (they cannot express "Plant Manager of Factory 3"). Groups can be mapped, but scope still needs to be modelled somewhere.

## Decision
* Entra ID authenticates users (SPA with auth code + PKCE via MSAL; the API validates JWTs for issuer, audience, signature and expiry).
* The `users.entra_object_id` → organization mapping and **scoped role assignments** live in PostgreSQL, managed through the RBAC UI and API with anti-escalation rules. An optional later feature syncs Entra groups to assignments.
* Workloads authenticate to Azure services with managed identities. GitHub authenticates through OIDC federation.
* Local development uses a dev OIDC issuer that issues the same claims. It refuses to start in production configuration.

## Consequences
* Fine-grained, auditable authorization that is testable without Entra.
* Entra remains the identity source; disabling a user in Entra blocks login immediately, and the DB `status` blocks API use.
