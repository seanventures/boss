"""`prd_stage_plan.parse_stage_plan` turns a PRD's plan section into typed stages instead of
matching heading text against a fixed `## Increment k` sequence, and `enforce_ceiling` refuses
an over-long plan before anything is spent.

Criteria covered: #1 (8-stage heading PRD), #1 (legacy `## Increment k` still parses), #1 (no
readable plan -> question, never a silent empty list), #5 (ceiling named in the refusal).
"""
from __future__ import annotations

from boss_engine.services.prd_stage_plan import enforce_ceiling, parse_stage_plan

EIGHT_STAGE_PRD = """# Sample Store PRD

## Plan

#### Stage 1 — Catalog browsing
Scope: list products with price and stock.
Acceptance tests: test_catalog_lists_products
Dependencies: none

#### Stage 2 — Cart
Scope: add and remove items from a cart.
Acceptance tests: test_cart_add, test_cart_remove
Dependencies: Stage 1

#### Stage 3 — Checkout
Scope: collect shipping details and place an order.
Acceptance tests: test_checkout_places_order
Dependencies: Stage 2

#### Stage 4 — Payment
Scope: charge a card on checkout.
Acceptance tests: test_payment_charges_card
Dependencies: Stage 3

#### Stage 5 — Order history
Scope: a customer can see their past orders.
Acceptance tests: test_order_history_lists_orders
Dependencies: Stage 3

#### Stage 6 — Admin inventory
Scope: an admin can adjust stock levels.
Acceptance tests: test_admin_adjusts_stock
Dependencies: Stage 1

#### Stage 7 — Search
Scope: search products by name.
Acceptance tests: test_search_finds_products
Dependencies: Stage 1

#### Stage 8 — Notifications
Scope: email a customer when their order ships.
Acceptance tests: test_notify_on_ship
Dependencies: Stage 4
"""

INCREMENT_PRD = """# Sample Store PRD

## Plan

## Increment 1
Scope: list products.
Acceptance tests: test_catalog_lists_products

## Increment 2
Scope: a cart.
Acceptance tests: test_cart_add

## Increment 3
Scope: checkout.
Acceptance tests: test_checkout_places_order
"""

NO_PLAN_PRD = "# Sample Store PRD\n\nWe will build a store. It should be nice.\n"


class TestHeadingPlanParsesIntoEightStages:
    def test_eight_stages_parse_in_order_with_fields(self):
        result = parse_stage_plan(EIGHT_STAGE_PRD)
        assert result.question is None
        assert result.source == "heading"
        assert [s.index for s in result.stages] == list(range(1, 9))
        assert [s.title for s in result.stages][:2] == [
            "Catalog browsing", "Cart"]
        first, second = result.stages[0], result.stages[1]
        assert first.acceptance_tests == ["test_catalog_lists_products"]
        assert second.dependencies == ["Stage 1"]
        assert all(isinstance(s.acceptance_tests, list) for s in result.stages)


class TestLegacyIncrementHeadingsStillParse:
    def test_increment_headings_parse_as_stages(self):
        result = parse_stage_plan(INCREMENT_PRD)
        assert result.question is None
        assert result.source == "increment"
        assert len(result.stages) == 3
        assert result.stages[0].acceptance_tests == ["test_catalog_lists_products"]


class TestUnreadablePlanAsksRatherThanRunningNothingSilently:
    def test_no_plan_returns_a_question_not_an_empty_list(self):
        result = parse_stage_plan(NO_PLAN_PRD)
        assert result.stages == []
        assert result.source is None
        assert result.question and isinstance(result.question, str)

    def test_a_plan_block_with_zero_stages_is_also_unreadable(self):
        result = parse_stage_plan("# PRD\n\n## Plan\n\n```json\n[]\n```\n")
        assert result.stages == []
        assert result.question is not None


class TestCeilingIsNamedAndEnforced:
    def test_over_ceiling_names_the_number_in_the_refusal(self):
        refusal = enforce_ceiling(25, 20)
        assert refusal is not None
        assert "20" in refusal
        assert enforce_ceiling(20, 20) is None
