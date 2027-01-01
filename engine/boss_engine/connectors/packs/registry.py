"""The pack-connector registry (G12).

One place a Solution Pack resolves a connector key: ``REGISTRY``. Built-in mocks register at
import of :mod:`boss_engine.connectors.packs`; a real connector (or a test's fake) registers
with :meth:`PackConnectorRegistry.register`, which refuses a class whose spec is invalid, whose
``op_<name>`` methods do not match the spec (either direction), or whose key is taken.
"""
from __future__ import annotations

import threading
from typing import Any, Mapping, Optional, Type

from .contract import (
    ConnectorSpec,
    PackConnectorBase,
    SpecError,
    validate_spec,
)


def _declared_ops(cls: Type[PackConnectorBase]) -> set[str]:
    return {name[3:] for name in dir(cls)
            if name.startswith("op_") and callable(getattr(cls, name, None))}


def check_class(cls: Type[PackConnectorBase]) -> ConnectorSpec:
    """The class is a PackConnectorBase whose methods implement exactly its spec."""
    if not (isinstance(cls, type) and issubclass(cls, PackConnectorBase)):
        raise SpecError(f"{cls!r} must extend PackConnectorBase")
    spec = getattr(cls, "spec", None)
    if not isinstance(spec, ConnectorSpec):
        raise SpecError(f"{cls.__name__} has no ConnectorSpec at .spec")
    validate_spec(spec)
    declared = {op.name for op in spec.operations}
    implemented = _declared_ops(cls)
    problems = []
    missing = sorted(declared - implemented)
    if missing:
        problems.append(f"declares but does not implement op_{', op_'.join(missing)}")
    extra = sorted(implemented - declared)
    if extra:
        problems.append(f"implements op_{', op_'.join(extra)} the spec does not declare "
                        "(declare it, or remove the method)")
    if problems:
        raise SpecError(f"{spec.key}: " + "; ".join(problems))
    return spec


class PackConnectorRegistry:
    def __init__(self) -> None:
        self._classes: dict[str, Type[PackConnectorBase]] = {}
        self._lock = threading.Lock()

    def register(self, cls: Type[PackConnectorBase]) -> Type[PackConnectorBase]:
        """Register a connector class (usable as a decorator). Refuses a duplicate key: two
        connectors answering one key would make a pack's behaviour depend on import order."""
        spec = check_class(cls)
        with self._lock:
            taken = self._classes.get(spec.key)
            if taken is not None and taken is not cls:
                raise SpecError(f"key '{spec.key}' is already registered to {taken.__name__}")
            self._classes[spec.key] = cls
        return cls

    def remove(self, key: str) -> None:
        """For tests only: take a registered fake back out."""
        with self._lock:
            self._classes.pop(key, None)

    def keys(self) -> list[str]:
        with self._lock:
            return sorted(self._classes)

    def get(self, key: str) -> Optional[Type[PackConnectorBase]]:
        with self._lock:
            return self._classes.get((key or "").strip().lower())

    def specs(self) -> list[ConnectorSpec]:
        with self._lock:
            classes = list(self._classes.values())
        return sorted((c.spec for c in classes), key=lambda s: s.key)

    def create(self, key: str, config: Optional[Mapping[str, Any]] = None, *,
               seed: int = 0) -> PackConnectorBase:
        cls = self.get(key)
        if cls is None:
            raise SpecError(
                f"Unknown pack connector '{key}'. Registered: {', '.join(self.keys()) or 'none'}")
        return cls(config, seed=seed)


#: THE registry. `boss_engine.connectors.packs` imports the mocks package, which fills it.
REGISTRY = PackConnectorRegistry()


def get_connector_class(key: str) -> Type[PackConnectorBase]:
    cls = REGISTRY.get(key)
    if cls is None:
        raise SpecError(
            f"Unknown pack connector '{key}'. Registered: {', '.join(REGISTRY.keys()) or 'none'}")
    return cls


def create_connector(key: str, config: Optional[Mapping[str, Any]] = None, *,
                     seed: int = 0) -> PackConnectorBase:
    """Resolve a key, validate the config (vault refs only) and build an instance."""
    return REGISTRY.create(key, config, seed=seed)


__all__ = ["PackConnectorRegistry", "REGISTRY", "check_class", "create_connector",
           "get_connector_class"]
