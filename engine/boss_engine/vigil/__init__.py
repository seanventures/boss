"""Operation Vigil: scheduled health and anomaly reviews for large fleets (epic BOSSAPP-1670).

THE DATA RULE (operator, 2026-12-11): metric aggregates, findings, validation evidence, reports
and root-cause notes are customer data and NEVER go into Postgres. They are files on the Vigil
store (`vigil.store`), kept 21 days by default. Postgres holds configuration (regions, groups,
settings) and an index of runs: ids, status, counts, the folder URI, checksums and expiry.

The statistical heart (S2) is pure computation on numpy, scipy, statsmodels, ruptures and
pyarrow: no database, no network, no model calls. The same input and the same settings always
give the same output.

Modules:

- ``series``: the canonical time-series contract every source produces, and Parquet bytes.
- ``settings``: detector settings with org defaults, task overrides and per-series overrides.
- ``tz``: local time per region (IANA timezones, daylight saving) for seasonal slots.
- ``profile``: a cheap look at each series (counter or gauge, seasonality, sparsity, gaps)
  that picks the detectors to run.
- ``detect``: the detectors, false-discovery control, the ensemble, severity and the
  ``Finding`` contract; ``detect.suite.detect`` is the one entry point.
- ``group``: findings into problems (time + topology), candidate origin and lifecycle.
- ``health``: the standard availability-first health model, health-skill overrides and the
  service -> region -> group -> fleet roll-up.
- ``replay``: precision and recall of the whole suite against labelled series.
- ``sources``: metric sources (Prometheus with push-down, Grafana, tables, MCP, BOSS's floor)
  and region discovery; these do network and database I/O, the rest of the package does not.
- ``grafana_import``: dashboard JSON -> signal drafts, and the re-import diff.
- ``demo``: the seeded demo fleet, its labels and its dashboard.
- ``store``: the Vigil file store (local or S3), manifests and leased retention (S1).
- ``runs``: the run index (vigil_runs: ids, status, counts, URI, checksum, expiry; no content).
- ``regions``: the region catalogue, groups, rules, discovery and selector resolution.
- ``settings_store``: the org's Vigil settings in Postgres, versioned, with history.
- ``operations``: the repo-less Operations project per org.
- ``pipeline``, ``capabilities``, ``catalogue``: the workflow's steps (S4), each on the run folder.
- ``tasks``, ``sources_config``, ``publish``: tasks and runs, configured sources (allowlisted),
  Confluence publishing by reference (S4).
- ``companion``: the ops companion for Solution Packs (docs/packs/OPS.md): detect -> root
  cause -> governed fix -> deploy -> verify -> close, on the same detectors and root-cause agent.
- ``report``, ``render``, ``verify``, ``impact``, ``engines``: the report and its formats, the
  deterministic validation checks, ticket matching (S5) and the agents' engines (S4).
"""
