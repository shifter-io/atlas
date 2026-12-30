"""Calculated-layer schema version, checksums and migration steps that storage.migrate() reads
from store.py, kept here because store.py is at its size limit (store.py re-exports every name)
and store_retention.py checks the layer without importing store.py."""

import hashlib
from pathlib import Path

SCHEMA_VERSION = 25
# Checksums of the unmodified v1 and v2 calculated schemas that storage.migrate() upgrades in place.
V1_CHECKSUM = "2d4157aeadac7da566ab1edde723ad425cb068318c4a3722ca94f3c57d9f68a0"
V2_CHECKSUM = "19bf2db0cd112b87d2de06aa0156d2693f36d8e21c2c2b1215ecc00ccb7f7699"
V3_CHECKSUM = "5f24879fc7f37486903881c91f5334f85cfa83dcffd90fc00a972508424b394d"
V4_CHECKSUM = "83d3794413bb56b371ff04ac7f9978652310b20013077c0400d1477d7fb24938"
V5_CHECKSUM = "ccb566016dba5d6d18b09da7cb88ced16758f0fbf446fcac88495d67d94b8782"
V6_CHECKSUM = "140ad11f64d300f4e8104da53421bcf00816464fa052d854082831775286dd26"
V7_CHECKSUM = "66c66164b5915e2015382de9f640d997d1cece6df88f2ab3436f265a597a661a"
V8_CHECKSUM = "65f217a8497750078be93711d245f9de7c873c933a67146f38b6520bcb4de277"
V9_CHECKSUM = "0efaf3f1c8b25cf7866263c851499edf73ee997dce8211c265c1707c1bd49a54"


def schema():
    ddl = Path(__file__).with_name("schema.sql").read_text()
    return ddl, hashlib.sha256(ddl.encode()).hexdigest()


# Checksum of the unmodified calculated v10 schema (contract K6's memo tables).
V10_CHECKSUM = "1923805874141815e1af2beaf7176cc3f25a3101ad9b33d3501ae7346f5870eb"
# A v10 layer gains the empty per-hour geo rollups (CALC-PULSE-1a); its lists stay as they were.
V10_SNAPSHOT = "CREATE TEMP TABLE v10_before ON COMMIT DROP AS SELECT * FROM calculated_lists"
V10_CHECKS = {
    "lists kept with the geo rollups": "SELECT count(*) FROM v10_before o FULL JOIN "
    "calculated_lists n USING(list_id) WHERE row(o.*)::text IS DISTINCT FROM row(n.*)::text",
}

# Checksum of the unmodified calculated v11 schema (CALC-PULSE-1a's geo rollups).
V11_CHECKSUM = "8a3393f67ce3d90c374fb106b27a47da909f9b3ad3a226f5eb3df0c795652f3b"
# A v11 layer gains the empty per-hour batch-run buckets (CALC-PULSE-1b); its lists stay.
V11_SNAPSHOT = "CREATE TEMP TABLE v11_before ON COMMIT DROP AS SELECT * FROM calculated_lists"
V11_CHECKS = {
    "lists kept with the pulse buckets": "SELECT count(*) FROM v11_before o FULL JOIN "
    "calculated_lists n USING(list_id) WHERE row(o.*)::text IS DISTINCT FROM row(n.*)::text",
}

# Checksum of the unmodified calculated v12 schema (CALC-PULSE-1b's pulse buckets).
V12_CHECKSUM = "2051da8ffb4b9cf9b91cbf2c8469a96d9899f4a1570e0da018f34818f9da3efd"
# A v12 layer's list rows lose their foreign key to calculated_lists; every row stays.
V12_SNAPSHOT = (
    "CREATE TEMP TABLE v12_before ON COMMIT DROP AS "
    "SELECT list_id,count(*) AS n FROM calculated_list_rows GROUP BY list_id"
)
V12_CHECKS = {
    "list rows kept without the key": "SELECT count(*) FROM v12_before o FULL JOIN (SELECT "
    "list_id,count(*) AS n FROM calculated_list_rows GROUP BY list_id) n USING(list_id) "
    "WHERE o.n IS DISTINCT FROM n.n",
    "every list row has its list": "SELECT count(*) FROM calculated_list_rows r WHERE NOT EXISTS "
    "(SELECT FROM calculated_lists l WHERE l.list_id=r.list_id)",
}

# Checksum of the unmodified calculated v13 schema (LISTS-WRITE-1's list rows without the key).
V13_CHECKSUM = "4fb1e90cab6d8185a9f4cc58fa13351247ecdac689e0eb17a0b76a5a3ff2ffbd"
# A v13 layer's snapshots gain api_head, which no stored build gets; every head and hash stays.
V13_SNAPSHOT = (
    "CREATE TEMP TABLE v13_before ON COMMIT DROP AS SELECT build_id,content_hash,"
    "sha256(convert_to(payload::text,'UTF8')) AS payload FROM calculated_snapshots"
)
V13_CHECKS = {
    "snapshots kept with the API head": "SELECT count(*) FROM v13_before o FULL JOIN "
    "calculated_snapshots n USING(build_id) WHERE (o.content_hash,o.payload) IS DISTINCT FROM "
    "(n.content_hash,sha256(convert_to(n.payload::text,'UTF8')))",
}

# Checksum of the unmodified calculated v14 schema (API-LOAD-STATEMENTS-1's API head).
V14_CHECKSUM = "66e085808d95234e95758e282577b5944f6460b03957868124b8d6b98840a256"
# A v14 layer's list rows gain ips_rank and ips_peers, which no stored row gets; every row stays.
V14_SNAPSHOT = (
    "CREATE TEMP TABLE v14_before ON COMMIT DROP AS "
    "SELECT list_id,count(*) AS n,sum(ips) AS ips FROM calculated_list_rows GROUP BY list_id"
)
V14_CHECKS = {
    "list rows kept with the IP ranks": "SELECT count(*) FROM v14_before o FULL JOIN (SELECT "
    "list_id,count(*) AS n,sum(ips) AS ips FROM calculated_list_rows GROUP BY list_id) n "
    "USING(list_id) WHERE (o.n,o.ips) IS DISTINCT FROM (n.n,n.ips)",
}

# Checksum of the unmodified calculated v15 schema (COVERAGE-IPS-RANK-1's list row IP ranks).
V15_CHECKSUM = "7474acb4525dd3b1b032ffe2b0e61829380b1995522b02abc84a1e5aff636c68"
# A v15 layer gains the empty per-scope IP state (CALC-SCALE-1); its bucket memo rows stay.
V15_SNAPSHOT = (
    "CREATE TEMP TABLE v15_before ON COMMIT DROP AS "
    "SELECT bucket_start,runs_digest,unique_ips FROM calculated_bucket_ips"
)
V15_CHECKS = {
    "bucket memos kept with the IP state": "SELECT count(*) FROM v15_before o FULL JOIN "
    "calculated_bucket_ips n USING(bucket_start) WHERE (o.runs_digest,o.unique_ips) "
    "IS DISTINCT FROM (n.runs_digest,n.unique_ips)",
}

# Checksum of the unmodified calculated v16 schema (CALC-SCALE-1's per-scope IP state).
V16_CHECKSUM = "290a1c58b590a12da6e44feb9686f953d90fbcad178ef9bf00686fff4279a3b0"
# A v16 layer gains the empty per-network unique IPs (CALC-SCALE-1); its IP vectors stay.
V16_SNAPSHOT = (
    "CREATE TEMP TABLE v16_before ON COMMIT DROP AS "
    "SELECT window_hours,scopes,ips FROM calculated_ip_vectors"
)
V16_CHECKS = {
    "IP vectors kept with the unique IPs": "SELECT count(*) FROM v16_before o FULL JOIN "
    "calculated_ip_vectors n USING(window_hours,scopes) WHERE o.ips IS DISTINCT FROM n.ips",
}

# Checksum of the unmodified calculated v17 schema (CALC-SCALE-1's per-network unique IPs).
V17_CHECKSUM = "b9754411c38301082b9d8ce3bedb822653d7d592ed5c925b737c8b6d38a60b73"
# A v17 layer gains the empty per-day latency store (LATENCY-DAY-STORE-1); its unique IPs stay.
V17_SNAPSHOT = "CREATE TEMP TABLE v17_before ON COMMIT DROP AS SELECT * FROM calculated_unique_ips"
V17_CHECKS = {
    "unique IPs kept with the latency days": "SELECT count(*) FROM v17_before o FULL JOIN "
    "calculated_unique_ips n USING(provider,kind,period,starts) "
    "WHERE row(o.*)::text IS DISTINCT FROM row(n.*)::text",
}

# Checksum of the unmodified calculated v18 schema (LATENCY-DAY-STORE-1's per-day latency store).
V18_CHECKSUM = "a1b084d6721738d794cd930b88ddf346c7a4649b2e4207e6a8a96cdda5292211"
# A v18 layer gains the Atlas Score history (ATLAS-SCORE-SPARK-1), filled from the published
# builds; its latency days stay.
V18_SNAPSHOT = (
    "CREATE TEMP TABLE v18_before ON COMMIT DROP AS SELECT * FROM calculated_latency_days"
)
V18_CHECKS = {
    "latency days kept with the score history": "SELECT count(*) FROM v18_before o FULL JOIN "
    "calculated_latency_days n USING(provider,kind,target,day) "
    "WHERE row(o.*)::text IS DISTINCT FROM row(n.*)::text",
}

# Checksum of the unmodified calculated v19 schema (ATLAS-SCORE-SPARK-1's Atlas Score history).
V19_CHECKSUM = "8b6a24e5c23b56e0b86aaa614617000b5a0e4c367212e59b1b330e3d636640c2"
# A v19 layer gains the empty per-day geo rollups and an index (CALC-SCALE-2); the step writes no
# row, so its hour rollups' count and counter sums stay (a copy of the table would take minutes).
_GEO_HOURS = "SELECT count(*) AS n,sum(completed) AS c,sum(successes) AS s,sum(challenges) AS ch,"
_GEO_HOURS += "sum(blocks) AS b FROM calculated_geo_hours"
V19_SNAPSHOT = f"CREATE TEMP TABLE v19_before ON COMMIT DROP AS {_GEO_HOURS}"
V19_CHECKS = {
    "geo hours kept with the geo days": f"SELECT count(*) FROM (SELECT * FROM v19_before "
    f"EXCEPT {_GEO_HOURS}) d",
}

# Checksum of the unmodified calculated v20 schema (CALC-SCALE-2's per-day geo rollups).
V20_CHECKSUM = "af7a0aa14fb351c58c079e51d7bcd7066b2a933c946ed367c8dd25bc5e01a2c2"
# A v20 layer's Atlas Score history gains its source (SCORE-HISTORY-BACKFILL-1): every row stays,
# as published ('build').
V20_SNAPSHOT = (
    "CREATE TEMP TABLE v20_before ON COMMIT DROP AS SELECT * FROM calculated_score_history"
)
V20_CHECKS = {
    "score history kept with its source": "SELECT count(*) FROM v20_before o FULL JOIN "
    "calculated_score_history n USING(provider,kind,period,as_of) WHERE n.source IS DISTINCT "
    "FROM 'build' OR (o.score,o.methodology_id) IS DISTINCT FROM (n.score,n.methodology_id)",
}

# Checksum of the unmodified calculated v21 schema (SCORE-HISTORY-BACKFILL-1's history source).
V21_CHECKSUM = "44787e11f2a3cae4b7ded806ca9d03ad9c41391041216448e8b3b58c1042b637"
# A v21 layer gains the partial index of the geo hours outside a batch (CALC-PERF-1): no row
# changes, nothing to compare.
V21_SNAPSHOT = "SELECT 1"
V21_CHECKS = {
    "geo hours run index": "SELECT count(*) FROM (SELECT) x "
    "WHERE to_regclass('calculated_geo_hours_run') IS NULL",
}

# Checksum of the unmodified calculated v22 schema (CALC-PERF-1's geo hours run index).
V22_CHECKSUM = "41724eb828e1fc4315fe67ef0721984e4a40c457513efb4902d11a14d2f4953b"
# A v22 layer's list rows lose their foreign keys to place_names and asn_labels (CALC-PERF-4):
# no row changes, and no row is read under the step's locks; the step leaves neither key.
V22_SNAPSHOT = "SELECT 1"
V22_CHECKS = {
    "list rows without label keys": "SELECT count(*) FROM pg_constraint WHERE "
    "conrelid='calculated_list_rows'::regclass AND contype='f'",
}
# The list rows whose place or ASN label is missing, which the dropped keys used to refuse
# (read-only; `db-server analyze` reports it every night, an operator may run it any time).
LABEL_ORPHANS = (
    "SELECT count(*) FROM calculated_list_rows r WHERE r.place_id IS NOT NULL AND NOT EXISTS "
    "(SELECT FROM place_names p WHERE p.place_id=r.place_id) OR r.asn_label_id IS NOT NULL "
    "AND NOT EXISTS (SELECT FROM asn_labels a WHERE a.asn_label_id=r.asn_label_id)"
)

# Checksum of the unmodified calculated v23 schema (CALC-PERF-4's list rows without label keys).
V23_CHECKSUM = "24ff4915d2b74c823d4d24e6cefbc3e270307f3530dc485097f267193f3bc18e"
# A v23 layer's latency days gain their basket countries (NULL) and the empty per-country latency
# days (LATENCY-DELTA-1); every stored day stays as it was.
V23_SNAPSHOT = (
    "CREATE TEMP TABLE v23_before ON COMMIT DROP AS SELECT provider,kind,target,day,minimum,"
    "slots,ms,weights,countries,digest,as_of FROM calculated_latency_days"
)
V23_CHECKS = {
    "latency days kept with their basket": "SELECT count(*) FROM v23_before o FULL JOIN "
    "calculated_latency_days n USING(provider,kind,target,day) WHERE "
    "(o.minimum,o.slots,o.ms,o.weights,o.countries,o.digest,o.as_of) IS DISTINCT FROM "
    "(n.minimum,n.slots,n.ms,n.weights,n.countries,n.digest,n.as_of)",
}

# Checksum of the unmodified calculated v24 schema (LATENCY-DELTA-1's per-country latency days).
V24_CHECKSUM = "70829a250a316ab35aee84590ef5211b17fb76b172f9750c5510e7474f6a7595"
# A v24 layer gains the empty hour totals (HOUR-TOTALS-1): no row changes, nothing to compare.
V24_SNAPSHOT = "SELECT 1"
V24_CHECKS = {
    "empty hour totals": "SELECT count(*) FROM (SELECT hour FROM calculated_hour_cells "
    "UNION ALL SELECT hour FROM calculated_hour_countries "
    "UNION ALL SELECT hour FROM calculated_hour_marks) t",
}
