"""The pack's tests import the pack app's API package (app/api/case_mgmt)."""
from __future__ import annotations

import sys
from pathlib import Path

API = Path(__file__).resolve().parents[1] / "app" / "api"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))
