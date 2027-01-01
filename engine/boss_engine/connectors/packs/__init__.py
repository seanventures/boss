"""Pack connectors (G12): the contract, the registry and the deterministic mocks that
Solution Packs are written against.

The SMALL public interface a pack (or a test) imports:

    from boss_engine.connectors.packs import (
        REGISTRY,                 # the one registry (built-in mocks already registered)
        create_connector,         # validate config, build an instance
        get_connector_class,      # the class a key names
        ConnectorSpec, OperationSpec, ConfigField, Health,   # the contract shapes
        validate_config, is_vault_ref,                       # the vault-ref-only rule
        SyntheticDataset,                                    # the one seeded data generator
    )

Everything else is an implementation detail. The contract rules live in
:mod:`.contract`; the mock inventory in :mod:`.mocks`. Docs: docs/packs/CONNECTORS.md.
"""
from __future__ import annotations

from .contract import (
    CAPABILITIES,
    ConfigField,
    ConnectorConfigError,
    ConnectorSpec,
    Health,
    OperationFailed,
    OperationNotSupported,
    OperationSpec,
    PackConnectorBase,
    PackConnectorError,
    RawSecretRefused,
    SpecError,
    is_vault_ref,
    validate_config,
    validate_spec,
)
from .registry import REGISTRY, PackConnectorRegistry, create_connector, get_connector_class
from .synthetic import SyntheticDataset

# Importing the mocks package registers every built-in mock with REGISTRY.
from . import mocks as _mocks  # noqa: F401  (import for its registration side effect)

__all__ = [
    "CAPABILITIES", "ConfigField", "ConnectorConfigError", "ConnectorSpec", "Health",
    "OperationFailed", "OperationNotSupported", "OperationSpec", "PackConnectorBase",
    "PackConnectorError", "PackConnectorRegistry", "RawSecretRefused", "REGISTRY", "SpecError",
    "SyntheticDataset", "create_connector", "get_connector_class", "is_vault_ref",
    "validate_config", "validate_spec",
]
