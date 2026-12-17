-- Benchmark DB only (factorypulse_bench): remove the operational state a load run created after :'since', so the
-- next run starts clean. Seeded data, history, telemetry and the audit chain (append-only) are kept.
--   docker compose exec -T postgres psql -U fp_owner -d factorypulse_bench -v since=2026-12-14T20:00:00Z \
--     -f /dev/stdin < bench/reset-ops.sql
\set ON_ERROR_STOP on
BEGIN;
SELECT current_database() = 'factorypulse_bench' AS is_bench \gset
\if :is_bench
\else
  \echo 'refusing: this script only runs against factorypulse_bench'
  \quit
\endif
CREATE TEMP TABLE gone_incidents ON COMMIT DROP AS SELECT id FROM incidents WHERE opened_at >= :'since';
CREATE TEMP TABLE gone_runs ON COMMIT DROP AS
  SELECT id FROM agent_runs WHERE queued_at >= :'since' OR incident_id IN (SELECT id FROM gone_incidents);
CREATE TEMP TABLE gone_approvals ON COMMIT DROP AS
  SELECT id FROM approval_requests
  WHERE created_at >= :'since' OR incident_id IN (SELECT id FROM gone_incidents)
     OR proposed_by_agent_run_id IN (SELECT id FROM gone_runs);
DELETE FROM notifications WHERE created_at >= :'since';
DELETE FROM maintenance_work_orders WHERE approval_request_id IN (SELECT id FROM gone_approvals)
                                       OR incident_id IN (SELECT id FROM gone_incidents);
DELETE FROM machine_shutdowns WHERE approval_request_id IN (SELECT id FROM gone_approvals)
                                 OR incident_id IN (SELECT id FROM gone_incidents);
ALTER TABLE approval_decisions DISABLE TRIGGER USER;  -- immutable in the product; a benchmark reset is the exception
DELETE FROM approval_decisions WHERE approval_request_id IN (SELECT id FROM gone_approvals);
ALTER TABLE approval_decisions ENABLE TRIGGER USER;
DELETE FROM approval_requests WHERE id IN (SELECT id FROM gone_approvals);
DELETE FROM agent_steps WHERE agent_run_id IN (SELECT id FROM gone_runs);
DELETE FROM agent_runs WHERE parent_run_id IN (SELECT id FROM gone_runs);
DELETE FROM agent_runs WHERE id IN (SELECT id FROM gone_runs);
DELETE FROM machine_anomalies WHERE detected_at >= :'since' OR incident_id IN (SELECT id FROM gone_incidents);
DELETE FROM incidents WHERE id IN (SELECT id FROM gone_incidents);
DELETE FROM bus_messages WHERE created_at >= :'since';
DELETE FROM processed_messages WHERE processed_at >= :'since';
COMMIT;
VACUUM ANALYZE bus_messages;
VACUUM ANALYZE machine_anomalies;
