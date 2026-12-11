"""The api and worker images carry Operation Vigil's statistics libraries (#541 review: the e2e
stack needed a PYTHONUSERBASE workaround). Every image installs the union of the api's and the
worker's requirements (Dockerfile.community's `pins` -> `pydeps` -> `python-app`), so the pins
must be in apps/api/requirements.txt, and python-app must refuse to build when they do not
import. This test reads the files; the build's own RUN is the in-image check."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LIBS = ("numpy", "scipy", "statsmodels", "ruptures", "pyarrow", "pandas", "patsy")


def test_the_stats_libraries_are_pinned_where_every_image_reads_them():
    pins = {m.group(1).lower() for m in re.finditer(
        r"^([A-Za-z0-9_.-]+)==", (ROOT / "apps/api/requirements.txt").read_text(), re.M)}
    assert set(LIBS) <= pins, sorted(set(LIBS) - pins)


def test_the_app_image_refuses_to_build_without_them():
    text = (ROOT / "Dockerfile.community").read_text()
    stage = text.split("FROM python-runtime AS python-app", 1)[1].split("\nFROM ", 1)[0]
    m = re.search(r'RUN python -c "import ([^"]+)"', stage)
    assert m, "python-app has no import check for the stats libraries"
    assert set(LIBS) <= {x.strip() for x in m.group(1).split(",")}
    for target in ("api", "worker"):
        assert f"FROM python-app AS {target}" in text
