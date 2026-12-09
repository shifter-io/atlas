-- Transactional v23 → v24 migration, applied by storage.migrate() (atlas db-migrate), alone from
-- v23 or after the earlier steps (PULSE-REFUSED-SKIP-1). batch_runs.refused_count and
-- payment_count: the refusal counts of a run whose upload was mostly refused for our account and
-- so not imported (orchestrator/upload_refused.py), which the pulse evaluator reads. Two nullable
-- columns without a default: no row changes and no rewrite.
ALTER TABLE batch_runs ADD COLUMN refused_count bigint, ADD COLUMN payment_count bigint;
