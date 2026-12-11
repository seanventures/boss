"""Operation Vigil: scheduled health and anomaly reviews for large fleets (epic BOSSAPP-1670).

THE DATA RULE (operator, 2026-12-11): metric aggregates, findings, validation evidence, reports
and root-cause notes are customer data and NEVER go into Postgres. They are files on the Vigil
store (`vigil.store`), kept 21 days by default. Postgres holds configuration (regions, groups,
settings) and an index of runs: ids, status, counts, the folder URI, checksums and expiry.
"""
