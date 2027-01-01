"""THE pack-connector conformance suite (G12): every registered connector — today the six
built-in mocks, tomorrow a real one — passes the same questions. Parametrized over the
registry, so a connector added later is conformance-tested with no change here."""
from __future__ import annotations

import json
import re

import pytest

from boss_engine.connectors.packs import (
    CAPABILITIES,
    REGISTRY,
    ConfigField,
    ConnectorSpec,
    Health,
    OperationFailed,
    OperationNotSupported,
    OperationSpec,
    PackConnectorBase,
    SpecError,
    validate_spec,
)
from boss_engine.connectors.packs.registry import check_class

from .support import all_keys, make

KEYS = all_keys()


@pytest.mark.parametrize("key", KEYS)
def test_spec_is_valid_and_serializable(key):
    spec = REGISTRY.get(key).spec
    validate_spec(spec)                       # registration already did; the suite re-asserts
    assert spec.kind == "mock"                # every built-in is a mock, never a real system
    assert set(spec.capabilities) <= set(CAPABILITIES)
    as_dict = spec.to_dict()
    json.dumps(as_dict)                       # a catalog can show it
    assert as_dict["key"] == key
    assert {o["name"] for o in as_dict["operations"]} == {o.name for o in spec.operations}


@pytest.mark.parametrize("key", KEYS)
def test_class_implements_exactly_its_spec(key):
    cls = REGISTRY.get(key)
    assert issubclass(cls, PackConnectorBase)
    check_class(cls)                          # op_<name> methods == declared operations


@pytest.mark.parametrize("key", KEYS)
def test_health_answers_on_a_fresh_instance(key, tmp_path):
    connector = make(key, tmp_path)
    health = connector.health()
    assert isinstance(health, Health)
    assert health.ok is True
    json.dumps(health.checks)


@pytest.mark.parametrize("key", KEYS)
def test_an_undeclared_operation_is_refused_never_faked(key, tmp_path):
    connector = make(key, tmp_path)
    with pytest.raises(OperationNotSupported) as caught:
        connector.call("no_such_operation_anywhere")
    assert caught.value.connector == key
    assert caught.value.operation == "no_such_operation_anywhere"


@pytest.mark.parametrize("key", KEYS)
def test_a_missing_required_parameter_is_a_bad_request(key, tmp_path):
    connector = make(key, tmp_path)
    needy = next((o for o in connector.spec.operations if o.params), None)
    if needy is None:
        pytest.skip(f"{key} declares no operation with required parameters")
    with pytest.raises(OperationFailed) as caught:
        connector.call(needy.name)
    assert caught.value.code == "bad_request"


@pytest.mark.parametrize("key", KEYS)
def test_an_unknown_parameter_is_a_bad_request(key, tmp_path):
    connector = make(key, tmp_path)
    op = connector.spec.operations[0]
    params = {p: "x" for p in op.params}
    with pytest.raises(OperationFailed) as caught:
        connector.call(op.name, **params, definitely_not_a_parameter="x")
    assert caught.value.code == "bad_request"


@pytest.mark.parametrize("key", KEYS)
def test_every_declared_operation_is_reachable_through_call(key, tmp_path):
    """`call` is the one door: every operation the spec declares dispatches (the read-only ones
    are exercised for real; the ones needing arguments at least resolve to their handler)."""
    connector = make(key, tmp_path)
    for op in connector.spec.operations:
        assert callable(getattr(connector, f"op_{op.name}"))
        if not op.params:
            json.dumps(connector.call(op.name), default=str)


@pytest.mark.parametrize("key", KEYS)
def test_repr_shows_no_config_values(key, tmp_path):
    connector = make(key, tmp_path)
    shown = repr(connector)
    for value in connector.config.values():
        if isinstance(value, str) and value:
            assert value not in shown


_SYNTHETIC_SURNAME = re.compile(
    r"Testerman|Mockridge|Sampleton|Fakenham|Placeholder|Specimen|Dummyfield|Exampleby|"
    r"Fixtureson|Stubbins|Syntheticus|Mockworth")


@pytest.mark.parametrize("key", KEYS)
def test_everything_a_mock_answers_is_clearly_synthetic(key, tmp_path):
    """No real person, company, email domain or IP can come out of a mock: every record says
    synthetic, people carry a test-data surname, emails live under example.com and every IP is
    TEST-NET-1 (192.0.2.0/24)."""
    connector = make(key, tmp_path)
    dataset = getattr(connector, "dataset", None)
    if dataset is None:
        pytest.skip(f"{key} serves no dataset records")
    rows = (dataset.customers + dataset.accounts + dataset.transactions
            + dataset.policies + dataset.claims + dataset.watchlist + dataset.alerts)
    text = json.dumps(rows)
    for row in rows:
        assert row.get("synthetic") is True
    for email in re.findall(r"[\w.+-]+@([\w.-]+)", text):
        assert email in ("example.com", "example.org")
    for ip in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text):
        assert ip.startswith("192.0.2."), f"IP {ip} is not TEST-NET-1"
    for customer in dataset.customers:
        assert _SYNTHETIC_SURNAME.search(customer["name"]), customer["name"]


def test_the_registry_refuses_a_duplicate_key():
    first = REGISTRY.get(KEYS[0])

    class Imposter(PackConnectorBase):
        spec = ConnectorSpec(
            key=KEYS[0], label="Imposter", description="x", kind="mock",
            capabilities=("read",),
            operations=(OperationSpec("ping", "read"),))

        def op_ping(self):
            return "pong"

    with pytest.raises(SpecError, match="already registered"):
        REGISTRY.register(Imposter)
    assert REGISTRY.get(KEYS[0]) is first


def test_the_registry_refuses_a_class_whose_methods_disagree_with_its_spec():
    class ClaimsTooMuch(PackConnectorBase):
        spec = ConnectorSpec(
            key="fake_overclaimer", label="x", description="x", kind="mock",
            capabilities=("read",),
            operations=(OperationSpec("ping", "read"), OperationSpec("pong", "read")))

        def op_ping(self):
            return "pong"
        # op_pong is declared but not implemented

    with pytest.raises(SpecError, match="op_pong"):
        REGISTRY.register(ClaimsTooMuch)
    assert REGISTRY.get("fake_overclaimer") is None

    class DoesTooMuch(PackConnectorBase):
        spec = ConnectorSpec(
            key="fake_underclaimer", label="x", description="x", kind="mock",
            capabilities=("read",),
            operations=(OperationSpec("ping", "read"),))

        def op_ping(self):
            return "pong"

        def op_sneaky(self):  # implemented but never declared: refused, not silently callable
            return "boo"

    with pytest.raises(SpecError, match="op_sneaky"):
        REGISTRY.register(DoesTooMuch)
    assert REGISTRY.get("fake_underclaimer") is None


def test_a_spec_with_an_operation_outside_its_capabilities_is_refused():
    spec = ConnectorSpec(
        key="fake_capless", label="x", description="x", kind="mock",
        capabilities=("read",),
        operations=(OperationSpec("do_write", "write"),))
    with pytest.raises(SpecError, match="capability 'write'"):
        validate_spec(spec)


def test_a_registered_test_fake_can_be_taken_back_out():
    class Fake(PackConnectorBase):
        spec = ConnectorSpec(
            key="fake_for_removal", label="x", description="x", kind="mock",
            capabilities=("read",),
            operations=(OperationSpec("ping", "read"),))

        def op_ping(self):
            return "pong"

    try:
        REGISTRY.register(Fake)
        assert REGISTRY.create("fake_for_removal").call("ping") == "pong"
    finally:
        REGISTRY.remove("fake_for_removal")
    assert REGISTRY.get("fake_for_removal") is None


def test_a_secret_config_field_never_takes_a_default():
    spec = ConnectorSpec(
        key="fake_defaulted", label="x", description="x", kind="mock",
        capabilities=("read",),
        operations=(OperationSpec("ping", "read"),),
        config_fields=(ConfigField("api_token_ref", secret=True, default="vault:oops"),))
    with pytest.raises(SpecError, match="no default"):
        validate_spec(spec)
