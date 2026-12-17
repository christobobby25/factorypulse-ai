# Runbook: deploy and roll back

**Audience:** maintainers releasing FactoryPulse to an Azure environment (`free`, `dev`, `staging`, `prod`).
**Status:** the pipeline is built and validated, but no environment is deployed ([ADR-0007](../adr/0007-zero-cost-delivery.md)).
This runbook describes what `.github/workflows/deploy.yml` does and what to do when it does not finish. First-time
setup of an environment is in doc 07 §10 (tier B) and `infra/bootstrap`.

## 1. What a deploy is

* **Artifacts:** images `fp-api` (API, MCP server and every worker, by command) and `fp-web`, built for a commit by
  `build.yml` and pushed to GHCR with the full commit SHA as tag, after Trivy scans them and build provenance and an SBOM are attached.
* **Trigger:** manual only (`workflow_dispatch`), and only when the repository variable `DEPLOY_ENABLED` is `true`.
  Each target is a GitHub environment, so `staging` and `prod` can require a reviewer.
* **Credentials:** GitHub OIDC into an Entra federated credential per environment. No Azure secret exists in GitHub.
* **Source of truth:** Terraform state. Image tags change only through `terraform apply -var image_tag=…`, never
  through the portal, so state and reality do not drift.

## 2. Deploy

1. Pick the commit and confirm `build.yml` succeeded for it (both images exist; the workflow also checks).
2. **Actions → deploy → Run workflow**, choose the environment, paste the full 40-character SHA.
3. The workflow then:
   1. records the image currently running on the API app (`previous_tag`);
   2. runs the **migrate** Container Apps job with the new image and waits for it (10 minutes at most);
   3. rolls every app forward with `terraform apply -var image_tag=<sha>`;
   4. smoke-tests the public URL for up to 5 minutes: `/healthz` answers, `/api/v1/me` returns 401 without a token
      (the API is up and authentication is on), `/config.js` is served;
   5. **on any failure after step 1, applies `previous_tag` again** (automatic roll back of the apps).
4. After a green run, open the web app, sign in, and check **System monitoring**: all workers have a recent
   heartbeat and telemetry is fresh.

## 3. Roll back

**Automatic:** a failed migration, apply or smoke test re-applies the previous image. Check the run log for
`Roll back` and confirm the apps are on the old tag (`az containerapp show … --query
properties.template.containers[0].image`).

**Manual** (a problem found after a green deploy): run **deploy** again with the previous good SHA. This is the
same path as a deploy, so it migrates (a no-op, see below), applies and smoke-tests.

**Migrations are not rolled back automatically.** They are written expand-then-contract: a release only adds
(columns, tables, indexes) or changes things the previous release does not read, and removals come one release
later. So the previous image keeps working on the newer schema, and rolling back the apps is enough. If a migration
itself is wrong:

1. Stop and think before downgrading: a downgrade that drops a column drops its data.
2. Every migration has a `downgrade()`, and CI runs upgrade → downgrade to base → upgrade
   (`test_migrations.py`). To run one, start the
   migrate job with the image of the release you are leaving and override its command:
   `alembic downgrade <target revision>`. The job runs as the migrations identity, the Postgres Entra administrator.
3. Restore from a point-in-time backup instead if data was changed: Postgres Flexible Server keeps 7 days of
   PITR, or 35 days where high availability is on (prod). A restore creates a new server; point the environment's `postgres` settings at it and apply.

## 4. Things that go wrong

| Symptom | Cause and fix |
|---|---|
| `image_tag must be a full commit SHA` | A short SHA or a branch name was entered. Use `git rev-parse <commit>` |
| `docker manifest inspect` fails | `build.yml` did not run or failed for that commit, or the GHCR packages are private and the environment cannot pull them |
| `azure/login` fails with `AADSTS70021` | The federated credential does not match: the run is not in the GitHub environment the bootstrap created, or the repository was renamed. Re-apply `infra/bootstrap` with the right `github_repository` |
| Migration job `Failed` | Read the job execution's console logs (Log Analytics, Container Apps console logs). A lock timeout means a long transaction on the server: retry off-peak. Anything else is a migration bug: fix forward with a new commit |
| Terraform plan wants to replace a stateful resource | Stop before applying anything that replaces Postgres, Event Hubs, ADX, Key Vault or storage. The deploy applies without review, so check `terraform plan` locally for changes other than image tags first. Postgres has `prevent_destroy`, so a plan that replaces it fails; the others do not have it |
| Smoke test fails, roll back succeeds | The new image does not start or does not serve. Check the API app's revision logs for the start-up exception (usually a missing setting: the app refuses to start on invalid configuration) |
| Smoke test fails, roll back fails | Both images fail: the cause is outside the release (Postgres down, Key Vault access, an expired federated credential). Work through [alerts → api-5xx](alerts.md#api-5xx) |

## 5. Secrets and keys

The platform holds no long-lived Azure credentials: workloads use managed identities, CI uses OIDC. What remains:

| Secret | Where | Rotation |
|---|---|---|
| Tier B database URLs (Neon) | GitHub environment secret `TF_VAR_DATABASE_URLS` → Container Apps secrets | Change the role password in Neon, update the secret, redeploy the current SHA |
| GitHub Models token (tier B) | `TF_VAR_GITHUB_MODELS_TOKEN` | Create a new fine-grained token, update the secret, redeploy, revoke the old token |
| Azure OpenAI, AI Search, Content Safety (tier C) | None: managed identity with RBAC | Nothing to rotate |
| Audit hash chain | Not a secret: SHA-256 chain anyone with the audit permission can verify | — |
