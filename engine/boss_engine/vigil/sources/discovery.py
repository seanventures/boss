"""Region discovery: the values a region label takes in a source (DESIGN §3.1, "Discover from
metrics"). The region catalogue (S1, ``vigil.regions``) calls this; it is here, beside the
sources, so the catalogue does not depend on how each source lists labels."""
from __future__ import annotations

import re
from typing import Iterable, Optional

from .base import MetricSource

#: Dashboard variable / label names that mean "region" (configurable per call).
REGION_LABELS = ("region", "cluster", "datacenter", "dc", "zone", "stamp")


def discover_regions(source: MetricSource, label: str = "region", match: Optional[str] = None,
                     *, exclude: Iterable[str] = ()) -> list[str]:
    """Sorted, de-duplicated, non-empty values of ``label`` (optionally only on series matching
    ``match``). Values matching an ``exclude`` regex are dropped (``^test-``, ``^$``)."""
    drop = [re.compile(p) for p in exclude]
    vals = source.label_values(label, match)
    out = {str(v).strip() for v in vals if str(v).strip()}
    return sorted(v for v in out if not any(p.search(v) for p in drop))


def guess_region_label(source: MetricSource, match: Optional[str] = None,
                       candidates: Iterable[str] = REGION_LABELS) -> Optional[str]:
    """The first candidate label with at least two values on the source, or None."""
    for label in candidates:
        try:
            if len(discover_regions(source, label, match)) >= 2:
                return label
        except Exception:  # noqa: BLE001 — a label a source cannot list is not the region label
            continue
    return None
