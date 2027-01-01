"""The obligation / control / mapping interface the gap analysis reads (Phase 3, feat/p3-gaps).

The obligation register (rulebook ingestion, feat/p3-ingest) and the control library with its
mapping to systems and code (feat/p3-mapping) are built in their own streams. Gap analysis and
remediation are written against THIS interface only, so either source can stand behind it:

  * ``SnapshotRegister`` — a register given as one JSON document (two obligation-set versions, the
    control library and the obligation→control mapping). The synthetic pack data, the tests and
    the API's inline ``register`` use it; it is the stub until the KG-backed register lands.
  * a KG-backed register (the ingest/mapping streams) implements the same ``Register`` protocol.

Every value here is plain, frozen data with a canonical JSON form, so an analysis stores exactly
what it read (``canonical``/``digest``) and can be re-derived from its stored inputs.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Protocol, Sequence

SEVERITIES = ("high", "medium", "low")
#: A mapping's status (feat/p3-mapping's mapped_to edge): a missing status is confirmed.
MAPPING_STATUSES = ("confirmed", "proposed", "rejected")


class RegisterRefused(ValueError):
    """The register cannot be read, for a reason the person supplying it has to change."""

    def __init__(self, reason: str):
        super().__init__(reason)
        #: The user-facing words, written at raise time.
        self.reason = str(reason)


def canonical(value: Any) -> str:
    """Sorted-key, compact JSON: the form every digest in this package is taken over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def normalized_text(text: str) -> str:
    """Whitespace-insensitive text: a re-flowed paragraph is not a changed obligation."""
    return " ".join(str(text or "").split())


@dataclass(frozen=True)
class Obligation:
    """One requirement of a rulebook, at one version of that rulebook."""

    id: str
    title: str
    text: str
    citation: str = ""
    severity: str = "medium"
    attrs: Mapping[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        """What makes two versions of an obligation the same requirement: its words and the
        fields that change what it asks (severity, effective date, thresholds)."""
        return digest({"text": normalized_text(self.text), "severity": self.severity,
                       "attrs": dict(self.attrs)})

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "text": self.text,
                "citation": self.citation, "severity": self.severity, "attrs": dict(self.attrs)}


@dataclass(frozen=True)
class ObligationSet:
    regime: str
    version: str
    obligations: tuple[Obligation, ...]

    def by_id(self) -> dict[str, Obligation]:
        return {o.id: o for o in self.obligations}

    def as_dict(self) -> dict[str, Any]:
        return {"regime": self.regime, "version": self.version,
                "obligations": [o.as_dict() for o in sorted(self.obligations, key=lambda o: o.id)]}


@dataclass(frozen=True)
class Implementation:
    """Where a control is implemented: a repository and a path (and symbol) in it."""

    repo: str
    path: str
    symbol: str = ""
    kind: str = "code"

    def as_dict(self) -> dict[str, Any]:
        return {"repo": self.repo, "path": self.path, "symbol": self.symbol, "kind": self.kind}


@dataclass(frozen=True)
class Control:
    id: str
    title: str
    description: str
    owner: str = ""
    category: str = ""
    #: Touches authentication, approvals or payments: a remediation is high risk (ROADMAP rule).
    sensitive: bool = False
    implementations: tuple[Implementation, ...] = ()

    def repos(self) -> list[str]:
        return sorted({i.repo for i in self.implementations if i.repo})

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "description": self.description,
                "owner": self.owner, "category": self.category, "sensitive": self.sensitive,
                "implementations": [i.as_dict() for i in self.implementations]}


class Register(Protocol):
    """What gap analysis reads. The ingest/mapping streams' KG register implements this."""

    regime: str

    def obligation_set(self, version: str) -> ObligationSet: ...

    def control(self, control_id: str) -> Optional[Control]: ...

    def mapped_controls(self, obligation_id: str) -> list[str]: ...

    def snapshot(self, from_version: str, to_version: str) -> dict[str, Any]:
        """The register as one JSON document (what an analysis stores as its inputs)."""
        ...


# ── The snapshot register (the stub, and the API's inline register) ─────────────────────────

def _str(raw: Mapping[str, Any], key: str, *, required: bool = False, where: str = "") -> str:
    value = " ".join(str(raw.get(key) or "").split()) if key != "text" else str(raw.get(key) or "")
    if required and not value.strip():
        raise RegisterRefused(f"{where} has no {key!r}.")
    return value.strip()


def _obligation(raw: Any, where: str) -> Obligation:
    if not isinstance(raw, Mapping):
        raise RegisterRefused(f"{where} is not an object.")
    oid = _str(raw, "id", required=True, where=where)
    severity = _str(raw, "severity").lower() or "medium"
    if severity not in SEVERITIES:
        raise RegisterRefused(f"{where} ({oid}) has severity {severity!r}; use one of "
                              f"{', '.join(SEVERITIES)}.")
    attrs = raw.get("attrs") or {}
    if not isinstance(attrs, Mapping):
        raise RegisterRefused(f"{where} ({oid}) attrs is not an object.")
    return Obligation(id=oid, title=_str(raw, "title") or oid,
                      text=_str(raw, "text", required=True, where=f"{where} ({oid})"),
                      citation=_str(raw, "citation"), severity=severity, attrs=dict(attrs))


def _obligation_set(regime: str, raw: Any, where: str) -> ObligationSet:
    if not isinstance(raw, Mapping):
        raise RegisterRefused(f"{where} is not an object with a version and obligations.")
    version = _str(raw, "version", required=True, where=where)
    items = raw.get("obligations")
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise RegisterRefused(f"{where} has no obligations list.")
    obligations = tuple(_obligation(o, f"{where}.obligations[{i}]") for i, o in enumerate(items))
    seen: set[str] = set()
    for o in obligations:
        if o.id in seen:
            raise RegisterRefused(f"{where} lists obligation {o.id!r} twice.")
        seen.add(o.id)
    return ObligationSet(regime=regime, version=version, obligations=obligations)


def _control(raw: Any, where: str) -> Control:
    if not isinstance(raw, Mapping):
        raise RegisterRefused(f"{where} is not an object.")
    cid = _str(raw, "id", required=True, where=where)
    impls = []
    for j, imp in enumerate(raw.get("implementations") or []):
        if not isinstance(imp, Mapping):
            raise RegisterRefused(f"{where} ({cid}) implementations[{j}] is not an object.")
        impls.append(Implementation(repo=_str(imp, "repo"), path=_str(imp, "path"),
                                    symbol=_str(imp, "symbol"),
                                    kind=_str(imp, "kind") or "code"))
    return Control(id=cid, title=_str(raw, "title") or cid,
                   description=_str(raw, "description"), owner=_str(raw, "owner"),
                   category=_str(raw, "category").lower(),
                   sensitive=bool(raw.get("sensitive")), implementations=tuple(impls))


class SnapshotRegister:
    """A register read from one JSON document::

        {"regime": "SPR",
         "versions": [{"version": "2026.1", "obligations": [...]},
                      {"version": "2026.2", "obligations": [...]}],
         "controls": [{"id", "title", "description", "owner", "category", "sensitive",
                       "implementations": [{"repo", "path", "symbol", "kind"}]}],
         "mappings": [{"obligation_id", "control_id", "status"?}]}

    Mappings are keyed by the obligation's id, which is stable across versions (a re-worded
    obligation keeps its id; a new one has a new id and, until someone maps it, no control)."""

    def __init__(self, document: Mapping[str, Any]):
        if not isinstance(document, Mapping):
            raise RegisterRefused("The register is not a JSON object.")
        self.regime = _str(document, "regime", required=True, where="The register")
        versions = document.get("versions")
        if not isinstance(versions, Sequence) or isinstance(versions, (str, bytes)) or not versions:
            raise RegisterRefused("The register has no versions list.")
        self._sets: dict[str, ObligationSet] = {}
        for i, raw in enumerate(versions):
            s = _obligation_set(self.regime, raw, f"versions[{i}]")
            if s.version in self._sets:
                raise RegisterRefused(f"The register lists version {s.version!r} twice.")
            self._sets[s.version] = s
        self._controls: dict[str, Control] = {}
        for i, raw in enumerate(document.get("controls") or []):
            c = _control(raw, f"controls[{i}]")
            if c.id in self._controls:
                raise RegisterRefused(f"The control library lists {c.id!r} twice.")
            self._controls[c.id] = c
        self._mapped: dict[str, set[str]] = {}
        for i, raw in enumerate(document.get("mappings") or []):
            if not isinstance(raw, Mapping):
                raise RegisterRefused(f"mappings[{i}] is not an object.")
            oid = _str(raw, "obligation_id", required=True, where=f"mappings[{i}]")
            cid = _str(raw, "control_id", required=True, where=f"mappings[{i}]")
            status = _str(raw, "status").lower() or "confirmed"
            if status not in MAPPING_STATUSES:
                raise RegisterRefused(f"mappings[{i}] has status {status!r}; use one of "
                                      f"{', '.join(MAPPING_STATUSES)}.")
            # ONLY A CONFIRMED MAPPING IS COVER: a proposed one is an agent's guess and a rejected
            # one a person's no (the mapping stream's mapped_to edge status).
            if status == "confirmed":
                self._mapped.setdefault(oid, set()).add(cid)

    def versions(self) -> list[str]:
        return list(self._sets)

    def obligation_set(self, version: str) -> ObligationSet:
        if version not in self._sets:
            raise RegisterRefused(f"The register has no version {version!r} (it has "
                                  f"{', '.join(self._sets)}).")
        return self._sets[version]

    def control(self, control_id: str) -> Optional[Control]:
        return self._controls.get(control_id)

    def controls(self) -> list[Control]:
        return [self._controls[k] for k in sorted(self._controls)]

    def mapped_controls(self, obligation_id: str) -> list[str]:
        return sorted(self._mapped.get(obligation_id, ()))

    def snapshot(self, from_version: str, to_version: str) -> dict[str, Any]:
        wanted = {from_version, to_version}
        ob_ids = {o.id for v in wanted for o in self.obligation_set(v).obligations}
        return {
            "regime": self.regime,
            "versions": [self.obligation_set(v).as_dict() for v in (from_version, to_version)
                         if v in wanted],
            "controls": [c.as_dict() for c in self.controls()],
            "mappings": sorted(({"obligation_id": o, "control_id": c}
                                for o in sorted(ob_ids) for c in self.mapped_controls(o)),
                               key=lambda m: (m["obligation_id"], m["control_id"])),
        }


def controls_only_for(register: Register, obligation_ids: Iterable[str],
                      live_ids: Iterable[str]) -> dict[str, list[str]]:
    """{control id: the removed obligations it served} for controls mapped ONLY to removed
    obligations — what a removal may retire."""
    live = set(live_ids)
    serving: dict[str, set[str]] = {}
    for oid in live:
        for cid in register.mapped_controls(oid):
            serving.setdefault(cid, set()).add(oid)
    out: dict[str, list[str]] = {}
    for oid in sorted(set(obligation_ids)):
        for cid in register.mapped_controls(oid):
            if not serving.get(cid):
                out.setdefault(cid, []).append(oid)
    return out
