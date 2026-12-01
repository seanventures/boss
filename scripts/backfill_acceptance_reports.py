#!/usr/bin/env python3
"""Rebuild old runs' reports to v2, with the acceptance record they already had (AA-M).

    python3 scripts/backfill_acceptance_reports.py                 # dry run: what it would do
    python3 scripts/backfill_acceptance_reports.py --days 90 --project boss-dogfood --json
    BOSS_ACCEPTANCE_BACKFILL=on python3 scripts/backfill_acceptance_reports.py --apply

What it does, and what it never does, is in engine/boss_engine/services/acceptance/backfill.py
and docs/operations/ACCEPTANCE_ROLLOUT.md. On an install the same command is
`python3 -m boss_engine.services.acceptance.backfill`, inside the API container. In short: a dry
run by default (one transaction, rolled back); `--apply` writes only with
BOSS_ACCEPTANCE_BACKFILL=on; it never files, comments on or moves a ticket. The database is DATABASE_URL (or --database-url); it is never printed.
Exit codes: 0 done, 1 some records could not be backfilled (listed), 2 refused.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "engine")):
    if p not in sys.path:
        sys.path.insert(0, p)


def main(argv: list[str] | None = None) -> int:
    from boss_engine.services.acceptance import backfill

    return backfill.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
