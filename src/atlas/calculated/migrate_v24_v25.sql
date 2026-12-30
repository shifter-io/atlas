-- Transactional calculated v24 → v25 migration (HOUR-TOTALS-1), applied by storage.migrate() after
-- the earlier calculated steps: the closed hours' batch-run totals (schema.sql describes them),
-- three empty tables without a foreign key: no stored table is locked, no row read or written.
-- The builds fill them while the setting calculate.hour_totals is "shadow".
CREATE TABLE IF NOT EXISTS calculated_hour_cells (
 hour timestamptz NOT NULL, product_id integer NOT NULL, slot timestamptz NOT NULL,
 target text NOT NULL, test text NOT NULL, role text NOT NULL, light boolean NOT NULL,
 loaded boolean NOT NULL, outcome boolean NOT NULL, census bigint[] NOT NULL,
 mask smallint NOT NULL, last_observed timestamptz NOT NULL, completed bigint NOT NULL,
 successes bigint NOT NULL, response_body_bytes bigint NOT NULL, challenges bigint NOT NULL,
 blocks bigint NOT NULL, timeouts bigint NOT NULL, proxy_errors bigint NOT NULL,
 bytes_up bigint NOT NULL, bytes_down bigint NOT NULL, errors jsonb NOT NULL,
 ms integer[] NOT NULL, n bigint[] NOT NULL
);
CREATE INDEX IF NOT EXISTS calculated_hour_cells_hour ON calculated_hour_cells(hour);
CREATE TABLE IF NOT EXISTS calculated_hour_countries (
 hour timestamptz NOT NULL, product_id integer NOT NULL, slot timestamptz NOT NULL,
 country text, region text, concurrency integer, test text NOT NULL, light boolean NOT NULL,
 loaded boolean NOT NULL, during_census boolean NOT NULL, successes bigint NOT NULL,
 ms integer[] NOT NULL, n integer[] NOT NULL
);
CREATE INDEX IF NOT EXISTS calculated_hour_countries_hour ON calculated_hour_countries(hour);
CREATE TABLE IF NOT EXISTS calculated_hour_marks (
 hour timestamptz PRIMARY KEY, state text NOT NULL, digest text NOT NULL, runs bigint[] NOT NULL,
 masks smallint[] NOT NULL, left_out integer[] NOT NULL
);
