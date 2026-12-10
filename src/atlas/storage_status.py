"""storage.status: row counts and cached scope, pool and overlap totals.

The provider overlap is frozen (INGEST-OVERLAP-OFF-1): imports stopped counting it, so each row
says since when, the table's last update (the last import that added a shared IP: at or a
little before the switch). Nothing else writes the table, or that date would move.

The pools' and scopes' lifetime unique IPs are frozen too (schema v25, IP-RETENTION-2): each row's
unique_ips_window names the date the setting lifetime_counters.frozen_at holds (the migration's).
"""

from __future__ import annotations

from psycopg import sql

from .storage_read import connect

FROZEN = "lifetime, frozen since {} (INGEST-OVERLAP-OFF-1)"
UNIQUE_FROZEN = "lifetime, frozen since {} (IP-RETENTION-2)"
SINCE = "SELECT value #>> '{}' FROM settings WHERE key='lifetime_counters.frozen_at'"


def status(credentials_file):
    with connect(credentials_file) as conn:
        counts = {}
        for table in (
            "test_runs",
            "ip_addresses",
            "product_ips",
            "provider_overlap",
            "ip_observations",
            "run_buckets",
            "run_geo_buckets",
            "dbip_releases",
            "ip_enrichment",
            "run_enrichments",
            "scope_stats",
        ):
            counts[table] = conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
            ).fetchone()[0]
        since = conn.execute(SINCE).fetchone()  # None only before schema v25
        window = UNIQUE_FROZEN.format(since[0] if since else "schema v25")
        return {
            "counts": counts,
            "cached_scopes": [
                {
                    "provider": row[0],
                    "product": row[1],
                    "target": row[2],
                    "scope_hash": row[3],
                    "metrics": row[4],
                    "unique_ips_window": window,
                }
                for row in conn.execute(
                    "SELECT provider,product,target,scope_hash,metrics FROM scope_details "
                    "ORDER BY scope_id"
                )
            ],
            "cached_pools": [
                {"provider": p, "product": product, "pool_hash": digest, "unique_ips": count}
                | {"unique_ips_window": window}
                for p, product, digest, count in conn.execute(
                    "SELECT p.provider,p.name,s.pool_hash,s.unique_ips FROM pool_stats s "
                    "JOIN products p USING(product_id) ORDER BY p.provider,p.name,s.pool_hash"
                )
            ],
            "provider_overlaps": [
                {"provider_a": a, "provider_b": b, "shared_ips": n, "window": FROZEN.format(at)}
                for a, b, n, at in conn.execute(
                    "SELECT provider_a,provider_b,shared_ips,to_char(max(updated_at) OVER () "
                    "AT TIME ZONE 'UTC','YYYY-MM-DD\"T\"HH24:MI\"Z\"') FROM provider_overlap "
                    "ORDER BY provider_a,provider_b"
                )
            ],
        }
