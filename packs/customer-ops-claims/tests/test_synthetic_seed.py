"""The synthetic generator: same seed, same world; every record clearly synthetic."""
from __future__ import annotations

import json
import re

from conftest import Clock

from boss_engine.connectors.packs import SyntheticDataset
from claims_app.config import build_config
from claims_app.service import ClaimsService
from claims_app.store import MemoryStore
from claims_app.synthetic import fnol_reports, sandbox_date, seed_store, staff

SURNAMES = re.compile(r"Testerman|Mockridge|Sampleton|Fakenham|Placeholder|Specimen|"
                      r"Dummyfield|Exampleby|Fixtureson|Stubbins|Syntheticus|Mockworth")


def _seeded(seed=42):
    clock = Clock(sandbox_date(SyntheticDataset(seed)))
    service = ClaimsService(MemoryStore(),
                            build_config({"integrations": {"connector_seed": seed}}),
                            clock=clock)
    seed_store(service, seed=seed, count=12)
    return service


def _strip(rows):
    return [{k: v for k, v in r.items() if k not in ("created_at", "updated_at")} for r in rows]


def test_at_synthetic_seed():
    a, b = _seeded(), _seeded()
    claims_a = _strip(a.store.list("claim"))
    assert claims_a == _strip(b.store.list("claim"))
    assert fnol_reports(42) == fnol_reports(42) and fnol_reports(42) != fnol_reports(7)
    assert staff(42) == staff(42)
    queues = {c["queue"] for c in claims_a}
    assert queues == {"fast_track", "standard", "complex", "siu_review", "coverage_review"}
    text = json.dumps(claims_a + a.store.list("staff"))
    for email in re.findall(r"[\w.+-]+@([\w.-]+)", text):
        assert email in ("example.com", "claims.example.com"), email
    for ip in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text):
        assert ip.startswith("192.0.2."), ip
    for claim in claims_a:
        assert claim["synthetic"] is True and SURNAMES.search(claim["holder_name"])
    for person in a.store.list("staff"):
        assert person["synthetic"] is True
        assert person["kind"] == "agent" or SURNAMES.search(person["name"])


def test_seeding_is_idempotent():
    service = _seeded()
    before = len(service.store.list("claim"))
    assert seed_store(service, seed=42)["seeded"] is False
    assert len(service.store.list("claim")) == before


def test_the_sandbox_clock_is_anchored_on_the_book():
    service = _seeded()
    setting = service.store.get("setting", "sandbox_clock")
    assert setting["as_of"].startswith(sandbox_date(SyntheticDataset(42)).date().isoformat())
    from claims_app.api import sandbox_clock
    now = sandbox_clock(service.store)()
    assert abs((now - sandbox_date(SyntheticDataset(42))).total_seconds()) < 3600 * 24 * 365 * 5


def test_other_seeds_build_a_usable_desk():
    for seed in (1, 7, 99):
        service = _seeded(seed)
        assert service.store.list("claim"), seed
