"""A STAGE'S TIME BUDGET FITS THE CHANGE, AND A STAGE THAT IS WORKING IS NOT CUT OFF (G18).

WHY. The implement stage had one wall-time budget for every change (governed
`build_implement_budget_minutes`, 25 minutes): a one-file fix and an eight-package feature on
BOSS's own repository got the same 25 minutes, and a stage still streaming agent turns at minute
25 was ended like a stalled one. The retry then paid for the same work again.

THE RULE.
  * `scaled_budget_seconds`: the configured budget covers a change of up to BASE_FILES planned
    files and one work package; each planned file beyond that adds SECONDS_PER_EXTRA_FILE and
    each work package beyond the first SECONDS_PER_EXTRA_PACKAGE, at most MAX_SCALE times the
    budget. 0 (no budget) stays 0. The change size is read from the design (`planned_change`).
  * `may_extend`: at the deadline a stage that produced an agent turn or a state change within
    PROGRESS_WINDOW_SECONDS gets EXTENSION_SECONDS more, at most MAX_EXTENSIONS times. A silent
    stage stops at its deadline as before.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

BASE_FILES = 8
SECONDS_PER_EXTRA_FILE = 120
SECONDS_PER_EXTRA_PACKAGE = 300
MAX_SCALE = 3.0
EXTENSION_SECONDS = 600
MAX_EXTENSIONS = 2
PROGRESS_WINDOW_SECONDS = 180

#: A repository path in a plan: at least one directory and a file extension.
_PATH = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8}(?![\w/])")


def planned_change(design: Optional[Mapping[str, Any]]) -> dict[str, int]:
    """{files, packages}: the distinct repository paths the design names and its work
    packages. An empty or missing design is {0, 0} (the configured budget applies)."""
    if not isinstance(design, Mapping):
        return {"files": 0, "packages": 0}
    text = "\n".join(str(design.get(key) or "") for key in ("plan", "spec", "packages"))
    files = len(set(_PATH.findall(text)))
    packages = 0
    try:
        from . import parallel_build

        packages = len(parallel_build.parse_packages(design.get("packages")))
    except Exception:  # noqa: BLE001 — no packages read: the files alone
        packages = 0
    return {"files": files, "packages": packages}


def scaled_budget_seconds(base_seconds: int, *, files: int = 0, packages: int = 0) -> int:
    """The stage's budget for a change of `files` planned files in `packages` work packages."""
    base = max(0, int(base_seconds or 0))
    if not base:
        return 0
    extra = (max(0, int(files) - BASE_FILES) * SECONDS_PER_EXTRA_FILE
             + max(0, int(packages) - 1) * SECONDS_PER_EXTRA_PACKAGE)
    return int(min(base * MAX_SCALE, base + extra))


def may_extend(*, seconds_since_activity: Optional[float], extensions_used: int) -> bool:
    """Does a stage at its deadline get EXTENSION_SECONDS more? Only while it is visibly working
    (activity within PROGRESS_WINDOW_SECONDS) and it has extensions left. Unknown activity: no."""
    if extensions_used >= MAX_EXTENSIONS or seconds_since_activity is None:
        return False
    return float(seconds_since_activity) <= PROGRESS_WINDOW_SECONDS
