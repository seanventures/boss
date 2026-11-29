"""A project with no eligible model source still gets its pull request.

v1.0.1 (BOSSAPP-1460, edition removal) moved every install onto the real entitlement port. A
scripted-engine, CLI-only or local-first project has no entitlement source, so the review-packet
route that propose_pull_request asks for came back denied, raised a "No eligible model
entitlement source" card and returned `blocked`: every such build ended "PR not created after 3
attempts: blocked" (e2e gate: engines 12/15, journeys J1/J5, plumbing local-first). The review
packet is optional; only its model call needs a route.
"""
from __future__ import annotations

import inspect
from unittest.mock import MagicMock

from boss_engine.config import Settings
from boss_engine.services import software_factory
from boss_engine.services.software_factory import SoftwareFactoryService


def _sf_with_no_source():
    settings = Settings(
        BOSS_TARGET_GITHUB_OWNER="example-user",
        BOSS_TARGET_GITHUB_REPO="boss-sandbox",
        BOSS_GITHUB_TOKEN="legacy-token",
    )
    sf = SoftwareFactoryService(settings, owner="example-user", repo="boss-sandbox")
    sf.entitlements = MagicMock()
    sf.entitlements.preview_route.return_value = {
        "source_id": None, "model_id": None, "denial_reason": "no_eligible_source",
        "route_decision_log_id": "rlog_1", "rejected_sources": [],
    }
    sf.decisions = MagicMock()
    sf._data_boundary_for_task = lambda *_a, **_k: "internal"
    return sf


def test_an_optional_route_with_no_source_raises_no_card():
    sf = _sf_with_no_source()
    route = sf._route_model_execution(MagicMock(), "p1", task_id=None, task_kind="review",
                                      preferred_capabilities=["review"], optional=True)
    assert route.get("unavailable") is True
    assert "blocked" not in route
    sf.decisions.create_blocking.assert_not_called()


def test_a_required_route_with_no_source_still_blocks():
    sf = _sf_with_no_source()
    route = sf._route_model_execution(MagicMock(), "p1", task_id=None, task_kind="review",
                                      preferred_capabilities=["review"])
    assert route["blocked"]["status"] == "blocked"
    sf.decisions.create_blocking.assert_called_once()


def test_propose_pull_request_asks_for_an_optional_route_and_never_returns_its_block():
    src = inspect.getsource(software_factory.SoftwareFactoryService.propose_pull_request)
    call = src[src.index("self._route_model_execution("):]
    call = call[:call.index("\n            )\n")]
    assert "optional=True" in call
    assert 'route["blocked"]' not in src
    # The PR event reads the route without assuming a source answered.
    assert 'route["source_id"]' not in src and 'route["route_decision_log_id"]' not in src
