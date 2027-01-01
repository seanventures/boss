"""Start the claims app on $PORT (app runtime contract). `python -m claims_app.main`."""
from __future__ import annotations

import os

import uvicorn

from .api import create_app


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    uvicorn.run(create_app(), host=os.environ.get("HOST", "0.0.0.0"), port=port,
                log_level="info", proxy_headers=True)


if __name__ == "__main__":
    main()
