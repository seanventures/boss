"""Operation Vigil: scheduled health and anomaly reviews for large fleets.

This package is the statistical heart of Vigil. Everything in it is pure computation on numpy,
scipy, statsmodels, ruptures and pyarrow: no database, no network, no model calls. The same
input and the same settings always give the same output.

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
"""
