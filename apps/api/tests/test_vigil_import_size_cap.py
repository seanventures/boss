"""A dashboard import over 5 MB is refused with 413 before the API parses it (#554 review)."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from apps.api.app.main import app
from apps.api.app.routers.vigil import MAX_IMPORT_BYTES
from apps.api.tests.identity_fixtures import IdentityWorld


@pytest.fixture(scope="module")
def world(engine) -> IdentityWorld:
    w = IdentityWorld.create(engine)
    owner = w.person("vigil-cap-owner")
    w.bind(owner, "owner")
    w.owner = owner
    return w


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_an_import_over_the_cap_is_refused_with_413_and_words(world, client):
    big = json.dumps({"dashboard": {"title": "x", "panels": [], "pad": "a" * (MAX_IMPORT_BYTES + 10)}})
    with world.acting_as(world.ctx(world.owner, mfa=True)):
        got = client.post("/v1/vigil/signal-sets/import", content=big, headers={"content-type": "application/json"})
        again = client.post("/v1/vigil/signal-sets/vss_x/reimport", content=big, headers={"content-type": "application/json"})
    assert got.status_code == 413, got.text[:200]
    assert "too large" in got.json()["detail"] and "5 MB" in got.json()["detail"]
    assert again.status_code == 413


def test_an_import_under_the_cap_is_parsed_as_before(world, client):
    with world.acting_as(world.ctx(world.owner, mfa=True)):
        got = client.post("/v1/vigil/signal-sets/import", json={"dashboard": {"title": "tiny", "panels": []}})
    assert got.status_code != 413, got.text[:200]
    assert "too large" not in got.text
