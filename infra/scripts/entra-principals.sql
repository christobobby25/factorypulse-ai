-- Manual equivalent of `fp-db upgrade-azure` (normally run by the migrate job after `alembic upgrade head`).
-- Run as the Entra administrator of the flexible server (the migrate identity), connected to the `postgres` database
-- for pgaadauth_create_principal and to `factorypulse` for the grants. Replace the identity names with the outputs of
-- `terraform output` (id-fp-<env>-<region>-<workload>).
--
-- Each workload identity becomes a login role that inherits one application role. Row-level security and every
-- grant are defined on fp_app / fp_worker by the migrations, so nothing here widens access.

-- 1. In database `postgres`: create a login role per managed identity (is_admin => false, is_mfa => false).
SELECT * FROM pgaadauth_create_principal('id-fp-dev-swc-api', false, false);
SELECT * FROM pgaadauth_create_principal('id-fp-dev-swc-stream', false, false);
SELECT * FROM pgaadauth_create_principal('id-fp-dev-swc-correlator', false, false);
SELECT * FROM pgaadauth_create_principal('id-fp-dev-swc-agent', false, false);
SELECT * FROM pgaadauth_create_principal('id-fp-dev-swc-executor', false, false);
SELECT * FROM pgaadauth_create_principal('id-fp-dev-swc-sim', false, false);

-- 2. In database `factorypulse`: map identities to application roles.
GRANT fp_app    TO "id-fp-dev-swc-api";
GRANT fp_worker TO "id-fp-dev-swc-stream", "id-fp-dev-swc-correlator", "id-fp-dev-swc-agent",
                   "id-fp-dev-swc-executor", "id-fp-dev-swc-sim";
