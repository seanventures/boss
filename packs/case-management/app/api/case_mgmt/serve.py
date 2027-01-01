"""Run the pack API under the app runtime contract: bind 127.0.0.1 on the first internal port
(BOSS_SANDBOX_LOOPBACK_PORT_START), Postgres from DATABASE_URL, migrations applied at start.

Environment:
  DATABASE_URL                 the app's own Postgres. REQUIRED: without it the app refuses
                               to start (there is no in-memory fallback outside tests)
  CASE_MGMT_OVERLAY            path of the customer overlay YAML (optional)
  CASE_MGMT_TOKEN_DIGESTS      path of a YAML mapping sha256(token) -> user id; the file holds
                               digests only, never a token
  CASE_MGMT_SEED               "42" seeds the synthetic bank on an empty database
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

from .api import create_app
from .config import PackConfig
from .service import CaseCore
from .store import PgStore


def build():
    overlay_path = os.environ.get("CASE_MGMT_OVERLAY")
    overlay = yaml.safe_load(Path(overlay_path).read_text(encoding="utf-8")) \
        if overlay_path else None
    config = PackConfig.from_overlay(overlay, version=overlay_path or "defaults")
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise SystemExit("case-mgmt: DATABASE_URL is not set. The pack app keeps alerts, cases, "
                         "attachments and the audit log in its own Postgres (the app runtime "
                         "contract sets DATABASE_URL); it does not start without one.")
    store = PgStore(url.replace("postgresql+psycopg://", "postgresql://"))
    store.migrate()
    ready = _pg_ready(store)
    core = CaseCore(store, config)
    seed = os.environ.get("CASE_MGMT_SEED")
    if seed:
        from .seed import load_seed
        load_seed(core, seed=int(seed), only_if_empty=True)
    digests_path = os.environ.get("CASE_MGMT_TOKEN_DIGESTS")
    digests = yaml.safe_load(Path(digests_path).read_text(encoding="utf-8")) \
        if digests_path else {}
    return create_app(core, token_digests=digests or {}, ready=ready)


def _pg_ready(store: PgStore):
    def ready() -> bool:
        try:
            store._exec("SELECT 1")
            return True
        except Exception:
            return False
    return ready


def main() -> None:
    import uvicorn

    port = int(os.environ.get("BOSS_SANDBOX_LOOPBACK_PORT_START", "4100"))
    uvicorn.run(build(), host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
