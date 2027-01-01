"""The pack-connector contract (G12).

One formal shape for a connector a Solution Pack names, whether it is real or a mock:

  * a :class:`ConnectorSpec` says what it is — key, label, capabilities, the operations each
    capability promises, and the config schema (:class:`ConfigField` per field);
  * every connector extends :class:`PackConnectorBase`: ``call(operation, **params)`` dispatches
    to an ``op_<name>`` method, ``health()`` answers a :class:`Health`;
  * an operation the spec does not declare raises :class:`OperationNotSupported` — nothing is
    faked (the intake/tickets rule);
  * **credentials are referenced by vault ref ONLY**: a config value holding raw secret material
    is refused as a class (:func:`validate_config` / :class:`RawSecretRefused`), not field by
    field. The detector is THE repository redactor (`services.redaction.redact_secrets`) plus
    the sensitive-key classifier (`identity.redaction.is_sensitive_key`), so a new secret shape
    added there is refused here with no change to this module.

This module deliberately mirrors the vocabulary of ``connectors/intake/contract.py`` and
``connectors/tickets/contract.py`` (capabilities -> promised hooks, Health, typed errors) rather
than inventing a rival one. Docs: docs/packs/CONNECTORS.md.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from ...identity.redaction import is_secret_reference, is_sensitive_key
from ...services.redaction import redact_secrets

#: The capability vocabulary. A capability is a promise a pack can rely on; each operation a
#: spec declares names exactly one of these. `health` is NOT a capability: every connector
#: answers `health()` (the base class makes it mandatory).
CAPABILITIES = ("read", "search", "write", "poll", "ingest", "screen", "dispute")

_KEY = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_OP = re.compile(r"^[a-z][a-z0-9_]{1,60}$")

#: Reference kinds a `<kind>:<key>` credential reference may use. Mirrors
#: `services.secret_refs.SecretRefService.ALLOWED_REF_KINDS` (not imported: that module needs
#: sqlalchemy); `test_pack_connector_config_refuses_raw_secrets.py` holds the two equal.
VAULT_REF_KINDS = frozenset({
    "env", "vault", "local_vault", "local_runner", "platform_secret_store",
    "infisical", "database", "identity_github",
})
_SR_ID = re.compile(r"^sr_[A-Za-z0-9][A-Za-z0-9_-]{3,}$")
_KIND_REF = re.compile(r"^(?P<kind>[a-z_]+):(?P<key>[A-Za-z0-9._~/#@+=-]+)$")


def is_vault_ref(value: Any) -> bool:
    """The WHOLE value names where a secret lives — never the secret itself.

    Accepted forms (every one is a pointer BOSS resolves server-side at the moment of use):
      * a stored secret reference id: ``sr_…`` (services.secret_refs rows, as vigil uses);
      * ``<kind>:<key>`` with a kind from :data:`VAULT_REF_KINDS` (``vault:…``, ``env:NAME`` —
        env keys must be spelled as environment variable names, never values);
      * anything the repository-wide reference grammar accepts
        (`identity.redaction.is_secret_reference`): ``secret://…``, ``vault://…``, an AWS
        Secrets Manager ARN, an Azure Key Vault URL, ``${VAR}`` and the rest.
    """
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if _SR_ID.match(text):
        return True
    if is_secret_reference(text):
        return True
    m = _KIND_REF.match(text)
    if m and m.group("kind") in VAULT_REF_KINDS:
        if m.group("kind") == "env":
            return re.fullmatch(r"[A-Z_][A-Z0-9_]*", m.group("key")) is not None
        return True
    return False


def holds_raw_secret(value: str) -> bool:
    """`value` LOOKS like raw secret material (a provider token, a PEM block, a JWT, a
    ``password=…`` assignment). One detector for every shape: the repository redactor — if
    masking would change the text, a credential shape is in it."""
    if not isinstance(value, str) or not value:
        return False
    if is_vault_ref(value):
        return False
    return redact_secrets(value) != value


# ---------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------


class PackConnectorError(RuntimeError):
    """A pack-connector call failed. The message never contains a credential."""

    def __init__(self, message: str, *, connector: str = ""):
        super().__init__(message)
        self.connector = connector


class SpecError(ValueError):
    """A ConnectorSpec is invalid (named every problem at registration, never at call time)."""


class ConnectorConfigError(PackConnectorError):
    """A connector config does not satisfy its spec's schema."""


class RawSecretRefused(ConnectorConfigError):
    """A config value holds raw secret material. Credentials are referenced by vault ref ONLY
    (``sr_…``, ``vault:…``, ``env:NAME``, ``secret://…`` …); the value itself never enters a
    connector config. ``path`` names the offending field; the message never repeats the value."""

    def __init__(self, path: str, *, connector: str = "", why: str = "raw secret material"):
        super().__init__(
            f"config.{path}: {why}; store the credential and reference it by vault ref "
            "(sr_…, vault:…, env:NAME, secret://…) — a raw secret value is refused.",
            connector=connector)
        self.path = path


class OperationNotSupported(PackConnectorError):
    """This connector does not declare that operation (its spec says so)."""

    def __init__(self, connector: str, operation: str):
        super().__init__(f"{connector} does not support operation '{operation}'",
                         connector=connector)
        self.operation = operation


class OperationFailed(PackConnectorError):
    """A declared operation refused or failed. ``code`` is one word for the caller to branch
    on: not_found | bad_request | deadline_passed | invalid_transition | conflict."""

    def __init__(self, message: str, *, code: str = "bad_request", connector: str = ""):
        super().__init__(message, connector=connector)
        self.code = code


# ---------------------------------------------------------------------------------------------
# The spec: what a connector is
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfigField:
    """One config schema field. A field that carries a credential is declared ``secret=True``
    and its value MUST be a vault ref (:func:`is_vault_ref`); `validate_spec` refuses a schema
    whose field is secret-named (`is_sensitive_key`) but not declared secret."""

    name: str
    description: str = ""
    required: bool = False
    secret: bool = False
    default: Any = None


@dataclass(frozen=True)
class OperationSpec:
    """One operation. ``params`` are required call parameters; ``optional`` the rest. The
    connector class implements it as ``op_<name>(**params)``."""

    name: str
    capability: str
    description: str = ""
    params: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()


@dataclass(frozen=True)
class Health:
    ok: bool
    detail: str = ""
    checks: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ConnectorSpec:
    key: str
    label: str
    description: str
    kind: str                                   # "mock" | "real"
    capabilities: tuple[str, ...]
    operations: tuple[OperationSpec, ...]
    config_fields: tuple[ConfigField, ...] = ()

    def operation(self, name: str) -> Optional[OperationSpec]:
        for op in self.operations:
            if op.name == name:
                return op
        return None

    def to_dict(self) -> dict[str, Any]:
        """What a catalog/console shows. Never a secret: the spec holds none by construction."""
        return {
            "key": self.key, "label": self.label, "description": self.description,
            "kind": self.kind, "capabilities": list(self.capabilities),
            "operations": [{"name": o.name, "capability": o.capability,
                            "description": o.description, "params": list(o.params),
                            "optional": list(o.optional)} for o in self.operations],
            "config_fields": [{"name": f.name, "description": f.description,
                               "required": f.required, "secret": f.secret}
                              for f in self.config_fields],
        }


def validate_spec(spec: ConnectorSpec) -> None:
    """Every problem in one SpecError, or silence. Called by the registry at registration so a
    bad spec never waits for a call to fail."""
    problems: list[str] = []
    if not _KEY.match(spec.key or ""):
        problems.append("'key' must be lowercase letters, digits and _")
    if spec.kind not in ("mock", "real"):
        problems.append("'kind' is 'mock' or 'real'")
    if not spec.label:
        problems.append("'label' is required")
    if not spec.description:
        problems.append("'description' is required")
    seen_caps = set()
    for cap in spec.capabilities:
        if cap not in CAPABILITIES:
            problems.append(f"unknown capability '{cap}' (one of {', '.join(CAPABILITIES)})")
        if cap in seen_caps:
            problems.append(f"capability '{cap}' repeats")
        seen_caps.add(cap)
    op_names = set()
    used_caps = set()
    for op in spec.operations:
        if not _OP.match(op.name or ""):
            problems.append(f"operation name {op.name!r} must be lowercase letters, digits, _")
        if op.name in op_names:
            problems.append(f"operation '{op.name}' repeats")
        op_names.add(op.name)
        if op.capability not in seen_caps:
            problems.append(f"operation '{op.name}' names capability '{op.capability}' "
                            "the spec does not declare")
        used_caps.add(op.capability)
        if set(op.params) & set(op.optional):
            problems.append(f"operation '{op.name}' lists a param as both required and optional")
    for cap in seen_caps - used_caps:
        problems.append(f"capability '{cap}' promises no operation")
    if not spec.operations:
        problems.append("a connector declares at least one operation")
    field_names = set()
    for f in spec.config_fields:
        if not _KEY.match(f.name or ""):
            problems.append(f"config field {f.name!r} must be lowercase letters, digits, _")
        if f.name in field_names:
            problems.append(f"config field '{f.name}' repeats")
        field_names.add(f.name)
        # The class guard at the SCHEMA level: a field whose NAME says credential is a secret
        # field, so the vault-ref rule cannot be dodged by forgetting the flag.
        if is_sensitive_key(f.name) and not f.secret:
            problems.append(f"config field '{f.name}' is secret-named: declare secret=True")
        if f.secret and f.default not in (None, ""):
            problems.append(f"config field '{f.name}' is secret: it takes no default value")
        if isinstance(f.default, str) and holds_raw_secret(f.default):
            problems.append(f"config field '{f.name}' default holds raw secret material")
    if problems:
        raise SpecError(f"{spec.key or '<connector>'}: " + "; ".join(problems))


# ---------------------------------------------------------------------------------------------
# The config guard: vault refs only, as a class
# ---------------------------------------------------------------------------------------------


def _scan_value(value: Any, path: str, connector: str, problems: list[str]) -> None:
    """Every string anywhere in a config (nested mappings and lists included) is judged: a
    sensitive-named key must hold a vault ref; ANY value shaped like raw secret material is
    refused, whatever its key. One scanner, so a new nesting cannot route around the rule."""
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            child_path = f"{path}.{raw_key}" if path else str(raw_key)
            if is_sensitive_key(raw_key) and isinstance(child, str) and child.strip() \
                    and not is_vault_ref(child):
                raise RawSecretRefused(child_path, connector=connector,
                                       why="a credential-named key must hold a vault ref")
            _scan_value(child, child_path, connector, problems)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _scan_value(child, f"{path}[{index}]", connector, problems)
    elif isinstance(value, str) and holds_raw_secret(value):
        raise RawSecretRefused(path or "<value>", connector=connector)


def validate_config(spec: ConnectorSpec, config: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The config an instance is built from: schema-checked, defaults applied, and the
    vault-ref-only rule enforced as a class. Raises :class:`ConnectorConfigError` (or its
    subclass :class:`RawSecretRefused`); never repeats a refused value in the message."""
    raw = dict(config or {})
    known = {f.name for f in spec.config_fields}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConnectorConfigError(
            f"unknown config field(s) {', '.join(unknown)} (schema: "
            f"{', '.join(sorted(known)) or 'none'})", connector=spec.key)
    out: dict[str, Any] = {}
    for f in spec.config_fields:
        value = raw.get(f.name, f.default)
        if f.required and value in (None, ""):
            raise ConnectorConfigError(f"config.{f.name} is required", connector=spec.key)
        if f.secret and value not in (None, ""):
            if not isinstance(value, str) or not is_vault_ref(value):
                raise RawSecretRefused(f.name, connector=spec.key,
                                       why="a secret field holds only a vault ref")
        if value is not None:
            out[f.name] = value
    # The class-wide sweep: nothing anywhere in the instance holds raw secret material.
    _scan_value(out, "", spec.key, [])
    return out


# ---------------------------------------------------------------------------------------------
# The base class every connector extends
# ---------------------------------------------------------------------------------------------


class PackConnectorBase:
    """Dispatch + the contract's hard rules. A subclass sets ``spec`` and implements one
    ``op_<name>`` method per declared operation; the registry refuses a mismatch either way."""

    spec: ConnectorSpec

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        self.config = validate_config(self.spec, config)
        self.seed = int(seed)

    def __repr__(self) -> str:   # config holds no secrets (validate_config), but stay terse
        return f"{type(self).__name__}(key={self.spec.key!r}, seed={self.seed!r})"

    __str__ = __repr__

    def call(self, operation: str, /, **params: Any) -> Any:
        """Invoke a declared operation by name. The ONE door packs go through."""
        op = self.spec.operation(operation)
        if op is None:
            raise OperationNotSupported(self.spec.key, operation)
        missing = [p for p in op.params if p not in params]
        if missing:
            raise OperationFailed(
                f"{operation} needs parameter(s) {', '.join(missing)}",
                code="bad_request", connector=self.spec.key)
        unknown = sorted(set(params) - set(op.params) - set(op.optional))
        if unknown:
            raise OperationFailed(
                f"{operation} takes no parameter(s) {', '.join(unknown)}",
                code="bad_request", connector=self.spec.key)
        handler = getattr(self, f"op_{operation}", None)
        if handler is None:   # the registry refuses this at registration; belt and braces
            raise OperationNotSupported(self.spec.key, operation)
        return handler(**params)

    def health(self) -> Health:
        """Mandatory. Mocks are healthy by construction; a subclass with a real dependency
        (a drop directory, a remote) overrides this and answers what it checked."""
        return Health(ok=True, detail=f"{self.spec.key} ok", checks={})


__all__ = [
    "CAPABILITIES", "ConfigField", "ConnectorConfigError", "ConnectorSpec", "Health",
    "OperationFailed", "OperationNotSupported", "OperationSpec", "PackConnectorBase",
    "PackConnectorError", "RawSecretRefused", "SpecError", "VAULT_REF_KINDS",
    "holds_raw_secret", "is_vault_ref", "validate_config", "validate_spec",
]
