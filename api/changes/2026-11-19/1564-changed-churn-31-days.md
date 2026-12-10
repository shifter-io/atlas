- changed (values only, no shape change): `pool.churnRate` and `windowStats.churnRate` count an
  IP as new when its network has not seen it in the previous 31 days, no longer only when it was
  never seen. The database keeps each network's IPs 31 days after their last sighting
  (IP-RETENTION), so an IP that comes back after more than 31 days counts as new again. Only the
  churn of networks whose IPs return after a gap of over a month changes, from the first daily
  retention sweep on; every other field keeps its value. Not breaking: the contract stays
  2026-11-19 (`api/FIELDS.md`, "Window statistics of a measured provider").
