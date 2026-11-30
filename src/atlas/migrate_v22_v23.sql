-- Transactional v22 → v23 migration, applied by storage.migrate() (atlas db-migrate), alone from
-- v22 or after the earlier steps (FREEZE-FAULT-1). not_measured_hours: the hours an operator
-- removed as not measured, which a held window's lift rule counts as covered
-- (calculated/standing.py). A new empty table: no row changes and no rewrite. The definition
-- repeats schema.sql exactly (tests compare catalogs).
CREATE TABLE not_measured_hours (
 product_id integer NOT NULL REFERENCES products(product_id),
 hour timestamptz NOT NULL CHECK(extract(epoch FROM hour)::bigint % 3600 = 0),
 reason text NOT NULL CHECK(reason <> ''), recorded_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(product_id,hour)
);
