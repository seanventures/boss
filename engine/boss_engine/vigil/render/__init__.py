"""Renderers for the anomaly report (``vigil.report``, schema ``anomaly_report.v1``).

- ``html``: one self-contained, themed page (light and dark), with inline SVG sparklines and no
  script, no external font, image or stylesheet: it opens from a file, an email or the API's
  sandboxed file route exactly the same.
- ``confluence``: Confluence storage format (XHTML with ``ac:`` macros) for a page body.
- ``markdown``: the same report as plain Markdown (what the Confluence publish flow proposes).
- ``sparkline``: the inline SVG sparkline with its normal band and the anomaly window.

Every renderer is a pure function of the report JSON: same report, same bytes.
"""
