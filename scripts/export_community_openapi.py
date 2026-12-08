"""Write api/openapi.yaml, the Community HTTP contract, from the routes the API mounts.

    PYTHONPATH=.:engine python3 scripts/export_community_openapi.py          # write it
    PYTHONPATH=.:engine python3 scripts/export_community_openapi.py --check  # exit 1 when stale

The app is built with BOSS_EDITION=community and no database (as the Community image mounts it),
and each operation's `operationId` is rewritten to the stable method+path ID the terminal
(scripts/metatron_tui.operation_records) and the MCP matrix use, so a FastAPI-generated ID that
collides or changes never reaches the contract. The `info` block (title, version, description) is
kept from the file already there: the version is the release's to bump.
"""
from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "api" / "openapi.yaml"
HTTP_METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}


def build() -> dict[str, Any]:
    os.environ["BOSS_EDITION"] = "community"
    os.environ.pop("DATABASE_URL", None)
    sys.path[:0] = [str(ROOT), str(ROOT / "engine")]
    warnings.simplefilter("ignore")
    from apps.api.app.main import app
    from scripts.metatron_tui import stable_operation_id

    document = app.openapi()
    for path, methods in (document.get("paths") or {}).items():
        for method, spec in methods.items():
            if method in HTTP_METHODS and isinstance(spec, dict):
                spec["operationId"] = stable_operation_id(method, path)
    if CONTRACT.exists():
        import yaml

        kept = (yaml.safe_load(CONTRACT.read_text(encoding="utf-8")) or {}).get("info")
        if kept:
            document["info"] = kept
    return document


def render(document: dict[str, Any]) -> str:
    import yaml

    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True, width=100)


def main(argv: list[str]) -> int:
    text = render(build())
    if "--check" in argv:
        current = CONTRACT.read_text(encoding="utf-8") if CONTRACT.exists() else ""
        if current != text:
            print("api/openapi.yaml is not the mounted Community contract; run "
                  "PYTHONPATH=.:engine python3 scripts/export_community_openapi.py", file=sys.stderr)
            return 1
        return 0
    CONTRACT.write_text(text, encoding="utf-8")
    print(f"wrote {CONTRACT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
