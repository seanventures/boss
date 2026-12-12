"""Shared fixtures for the Vigil tests that need a database (skipped without one)."""
from __future__ import annotations

import pytest


@pytest.fixture()
def pg_engine_or_skip():
    from tests._obs_seed import pg_engine

    return pg_engine()
