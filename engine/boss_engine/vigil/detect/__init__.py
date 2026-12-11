"""Vigil detectors. ``suite.detect`` is the entry point; ``windows.Finding`` is the output."""
from .windows import Finding, finding_id, sort_findings

__all__ = ["Finding", "finding_id", "sort_findings", "detect"]


def detect(*args, **kwargs):
    """See :func:`boss_engine.vigil.detect.suite.detect`."""
    from .suite import detect as _detect
    return _detect(*args, **kwargs)
