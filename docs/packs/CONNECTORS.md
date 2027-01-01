# Pack connectors (G12): the contract, the registry, the mocks

Solution Packs name the outside systems they work against — a core banking system, a screening
service, a card network — through **pack connectors**. This document is the contract those
connectors keep, the registry a pack resolves them from, how to write one, the built-in mock
inventory, and the one credential rule.

Code: `engine/boss_engine/connectors/packs/`. The package deliberately follows the shape of the
existing connector families (`connectors/intake/`, `connectors/tickets/`): capabilities that
promise operations, a registry that refuses a mismatch at registration, typed errors, a health
check, and secrets that never enter a config.

## The public interface

A pack (or a test) imports only this:

```python
from boss_engine.connectors.packs import (
    REGISTRY,                # the one registry; built-in mocks are already in it
    create_connector,        # resolve a key, validate the config, build an instance
    get_connector_class,     # the class behind a key
    ConnectorSpec, OperationSpec, ConfigField, Health,
    validate_config, is_vault_ref,
    SyntheticDataset,        # the one seeded synthetic-data generator
)

bank = create_connector("mock_core_banking", {"api_token_ref": "vault:kv/bank"}, seed=7)
customers = bank.call("list_customers", limit=10)
assert bank.health().ok
```

Everything else under `connectors/packs/` is an implementation detail a pack must not import.

## The contract

A connector is one class extending `PackConnectorBase` with a `ConnectorSpec` at `.spec`:

| Piece            | What it says                                                                 |
|------------------|------------------------------------------------------------------------------|
| `key`            | lowercase identifier a pack names (`mock_core_banking`)                      |
| `kind`           | `mock` or `real`                                                             |
| `capabilities`   | promises, from the fixed vocabulary `read, search, write, poll, ingest, screen, dispute` |
| `operations`     | one `OperationSpec` per operation: name, the capability it serves, required and optional parameters |
| `config_fields`  | the config schema: one `ConfigField` per field; a credential field is `secret=True` |

Rules the contract enforces (each with a test in `engine/tests/pack_connectors/`):

* **One door.** Operations are invoked as `connector.call(name, **params)`, which dispatches to
  the matching `op_<name>` method. An operation the spec does not declare raises
  `OperationNotSupported` — nothing is faked. Missing or unknown parameters are
  `OperationFailed(code="bad_request")`.
* **The spec is the truth.** The registry refuses, at registration, a class that declares an
  operation it does not implement or implements an `op_*` method it does not declare, a spec
  whose operation names a capability it does not carry, a capability that promises no
  operation, and a duplicate key.
* **Health is mandatory.** Every connector answers `health() -> Health(ok, detail, checks)`.
* **Typed failures.** A declared operation that cannot answer raises `OperationFailed` with a
  one-word `code`: `not_found | bad_request | deadline_passed | invalid_transition | conflict`.
* **No wall clock in a mock.** Every date-dependent mock operation takes its date as a
  parameter, so the same calls answer the same way forever.

## Credentials: vault refs ONLY

A connector config **never holds a secret value** — it holds a *reference* to where the secret
lives, resolved server-side at the moment of use (the intake/tickets rule). Accepted reference
forms (`is_vault_ref`):

* a stored secret-reference id: `sr_…` (`services.secret_refs` rows);
* `<kind>:<key>` with a kind from `services.secret_refs.SecretRefService.ALLOWED_REF_KINDS`
  (`vault:…`, `env:NAME` — upper-case variable names only, `platform_secret_store:…`, …);
* the repository-wide reference grammar (`identity.redaction.is_secret_reference`):
  `secret://…`, `vault://…`, an AWS Secrets Manager ARN, an Azure Key Vault URL, `${VAR}` ….

The refusal is enforced **as a class**, not field by field, in `validate_config`:

* a `secret=True` field accepts nothing but a vault ref (`RawSecretRefused`);
* a schema cannot dodge the flag: a secret-*named* field (`is_sensitive_key`: `*_token`,
  `*_secret`, `api_key`, …) must be declared `secret=True`, or the spec is refused at
  registration; a secret field takes no default;
* every string anywhere in a config instance — nested mappings and lists included — is scanned
  with THE repository redactor (`services.redaction.redact_secrets`): a value shaped like raw
  secret material (provider tokens, PEM blocks, JWTs, `password=…` assignments) is refused
  wherever it hides, and a credential-named key must hold a reference;
* a refusal names the field path and never repeats the value.

So a new secret shape added to the redactor is refused here with no change to this package.
`engine/tests/pack_connectors/test_a_raw_secret_in_connector_config_is_refused.py` runs the
whole battery over every registered connector and holds the reference-kind list equal to the
secret-ref service's.

## Writing a connector

```python
from boss_engine.connectors.packs import (
    ConfigField, ConnectorSpec, OperationSpec, PackConnectorBase, REGISTRY,
)

@REGISTRY.register
class MyConnector(PackConnectorBase):
    spec = ConnectorSpec(
        key="my_system",
        label="My system",
        description="What it is.",
        kind="real",                       # or "mock"
        capabilities=("read",),
        operations=(
            OperationSpec("get_thing", "read", "One thing.", params=("thing_id",)),
        ),
        config_fields=(
            ConfigField("base_url", "Where the system lives.", required=True),
            ConfigField("api_token_ref", "Vault ref of the API token.", secret=True),
        ),
    )

    def op_get_thing(self, thing_id: str): ...
```

That is all: registration validates the spec and the class; `create_connector("my_system", …)`
validates the config (vault refs only) and builds it. A mock should take `seed` and build its
world from `SyntheticDataset(seed)` so tests can assert exact values. New connectors are
covered by the conformance and determinism suites automatically (they parametrize over the
registry) — add behaviour-specific tests beside them and register the files in
`tests/tiers.yaml`.

## The synthetic data generator

`SyntheticDataset(seed)` is the ONE seeded generator every mock shares: customers, accounts,
transactions, insurance policies with endorsements and claims, a sanctions/PEP watchlist, and
alert payloads. Guarantees, each tested:

* the same seed builds the same world **byte for byte**; a different seed a different world;
* everything is **clearly synthetic**: every record carries `"synthetic": true`, every surname
  comes from a test-data pool (Testerman, Mockridge, Sampleton, …), every email lives under
  `example.com`, every company name carries "Example", country codes are user-assigned ISO
  codes (ZZ, XA–XE), and every IP is TEST-NET-1 (`192.0.2.0/24`);
* no wall clock: dates derive from a fixed epoch (2025-01-01).

## The mock inventory

| Key                           | What it mocks                                | Capabilities | Operations |
|-------------------------------|----------------------------------------------|--------------|------------|
| `mock_file_drop`              | file/SFTP alert drop: seeded alert files appearing in a watched drop directory | ingest, poll, read | `seed_drop`, `poll_drops`, `list_drops`, `read_drop` |
| `mock_rest`                   | generic REST system with canned endpoints configured per instance; unknown routes answer 404 | read, write | `request`, `calls` |
| `mock_core_banking`           | core banking: customers, accounts, transactions, balances | read, search | `list_customers`, `get_customer`, `list_accounts`, `get_account`, `get_balance`, `list_transactions`, `get_transaction`, `search_customers` |
| `mock_screening`              | sanctions/PEP screening: fuzzy name matching with 0..1 scores over a synthetic watchlist | screen, read | `screen_name`, `list_watchlist` |
| `mock_card_network`           | card network disputes: reason codes, deadline arithmetic, the representment flow | read, dispute | `list_reason_codes`, `open_dispute`, `get_dispute`, `submit_representment`, `decide` |
| `mock_insurance_policy_admin` | insurance policy admin: policies, endorsements, claims basics | read, write, search | `list_policies`, `get_policy`, `search_policies`, `add_endorsement`, `open_claim`, `get_claim`, `list_claims` |
| `mock_payments_sandbox`       | a sandbox payments rail: credits (provisional credit, final credit, refund) and their reversals; idempotent by key, a payment reverses once, nothing leaves the process | read, write | `credit`, `reverse`, `get_payment`, `list_payments` |

Every mock is in-process (nothing listens, nothing leaves), seeded and reproducible, and writes
(disputes, endorsements, claims, payments, dropped files) stay inside the instance — two instances on one
seed start equal and stay independent.

## Tests

| File (under `engine/tests/pack_connectors/`)                 | What it holds                       |
|--------------------------------------------------------------|-------------------------------------|
| `test_pack_connector_conformance.py`                         | the contract, over every registered connector (parametrized) |
| `test_pack_connector_determinism.py`                         | same seed → same world, same answers; writes never leak |
| `test_a_raw_secret_in_connector_config_is_refused.py`        | the vault-ref-only rule, as a class |
| `test_screening_scores_rank_sanely.py`                       | exact > near-miss > unrelated, thresholds, ordering |
| `test_card_dispute_deadlines.py`                             | deadline arithmetic and the representment flow |
| `test_payments_sandbox_never_moves_money_twice.py`          | idempotency, conflicts on a reused key, reverse-once |

All are registered in `tests/tiers.yaml` (P1, engine suite).
