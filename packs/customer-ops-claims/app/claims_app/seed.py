"""Migrate the app's database and load the synthetic seed (staff + claims through the real
service). Idempotent: a database that already holds staff is left alone.
`python -m claims_app.seed [--claims 12]`. The seed is the overlay's
`integrations.connector_seed`, so the claims name policies the policy-admin connector knows."""
from __future__ import annotations

import argparse
import json
import os
import sys

from .config import build_config
from .pg_store import PostgresStore, migrate
from .service import ClaimsService
from .synthetic import seed_store


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claims", type=int, default=12)
    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (the app runtime contract provides it)", file=sys.stderr)
        return 2
    migrate(url)
    service = ClaimsService(PostgresStore(url), build_config())
    result = seed_store(service, count=args.claims)
    print(json.dumps({"seeded": result["seeded"],
                      "claims": len(result["claims"]) if isinstance(result["claims"], list)
                      else result["claims"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
