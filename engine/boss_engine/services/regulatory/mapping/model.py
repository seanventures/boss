"""The vocabulary of the control library and the mappings, and the narrow shapes this stream needs.

An OBLIGATION is accepted as a plain mapping (the obligation register is another stream's code and
this package does not import it): ``id``, ``text``, and optionally ``section``, ``version`` and
``scope``. A CONTROL is what the library holds. A MAPPING is an edge in the knowledge graph:

* ``obligation -mapped_to-> control``  (many to many)
* ``control -implemented_by-> code node`` (a symbol, endpoint or file of the code graph)

Every mapping edge carries ``status`` (proposed, confirmed, rejected), ``confidence``,
``rationale`` and, once a person has decided, who and when.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Optional

PACK_ID = "regulatory-controls"
CONTROL_KIND = "control"
OBLIGATION_KIND = "obligation"
EDGE_OBLIGATION_CONTROL = "mapped_to"
EDGE_CONTROL_CODE = "implemented_by"

CONTROL_TYPES = ("preventive", "detective")
CONTROL_STATUSES = ("draft", "active", "retired")
DATA_CLASSES = ("public", "internal", "confidential", "restricted")
FREQUENCIES = ("continuous", "daily", "weekly", "monthly", "quarterly", "semi_annual", "annual",
               "event_driven", "ad_hoc")
DOMAINS = ("access", "change", "records", "monitoring", "third_party", "other")
MAPPING_STATUSES = ("proposed", "confirmed", "rejected")
#: The code nodes a control can be mapped to.
CODE_KINDS = ("symbol", "endpoint", "file")

MAX_TITLE = 200
MAX_DESCRIPTION = 4000
MAX_RATIONALE = 2000
MAX_NOTE = 2000
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class MappingError(ValueError):
    """A request that cannot be honoured, for a reason a person can act on (HTTP 422)."""


class NotFound(LookupError):
    """A control, obligation, code node or mapping that does not exist (HTTP 404)."""


def control_key(control_id: str) -> str:
    return f"control:{control_id}"


def obligation_key(obligation_id: str) -> str:
    return f"obligation:{obligation_id}"


def _text(value: Any, field: str, limit: int, *, required: bool = True) -> str:
    out = " ".join(str(value if value is not None else "").split()) if field != "description" else \
        str(value if value is not None else "").strip()
    if required and not out:
        raise MappingError(f"{field} is required")
    if len(out) > limit:
        raise MappingError(f"{field} is longer than {limit} characters")
    return out


def _choice(value: Any, field: str, allowed: tuple[str, ...], default: Optional[str] = None) -> str:
    raw = str(value if value not in (None, "") else (default or "")).strip().lower().replace("-", "_").replace(" ", "_")
    if raw not in allowed:
        raise MappingError(f"{field} must be one of {', '.join(allowed)} (got {raw or 'nothing'!r})")
    return raw


def normalize_control(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A control as the library stores it. Unknown keys are ignored; bad values are refused."""
    control_id = str(raw.get("control_id") or raw.get("id") or "").strip()
    if not _ID.match(control_id):
        raise MappingError("control_id must be 1-64 letters, digits, '.', '_' or '-' and start with a letter or digit")
    return {
        "control_id": control_id,
        "title": _text(raw.get("title"), "title", MAX_TITLE),
        "description": _text(raw.get("description"), "description", MAX_DESCRIPTION),
        "owner_role": _text(raw.get("owner_role") or raw.get("owner"), "owner_role", 80),
        "frequency": _choice(raw.get("frequency"), "frequency", FREQUENCIES),
        "control_type": _choice(raw.get("control_type") or raw.get("type"), "type", CONTROL_TYPES),
        "control_status": _choice(raw.get("control_status") or raw.get("status"), "status",
                                  CONTROL_STATUSES, "active"),
        "data_class": _choice(raw.get("data_class"), "data_class", DATA_CLASSES, "internal"),
        "domain": _choice(raw.get("domain"), "domain", DOMAINS, "other"),
    }


def normalize_obligation(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The narrow shape this stream needs of an obligation: id, text, section, version, scope.

    Anything else in the mapping is ignored, so the register's own richer record can be passed as
    it is."""
    if not isinstance(raw, Mapping):
        raise MappingError("an obligation must be a mapping with id and text")
    oid = str(raw.get("id") or raw.get("obligation_id") or "").strip()
    if not oid or len(oid) > 200:
        raise MappingError("an obligation needs an id (1-200 characters)")
    body = str(raw.get("text") or raw.get("statement") or "").strip()
    if not body:
        raise MappingError(f"obligation {oid!r} has no text")
    scope = raw.get("scope")
    if scope is not None and not isinstance(scope, (str, int, float, bool, list, dict)):
        scope = str(scope)
    return {"id": oid, "text": body[:8000], "section": str(raw.get("section") or "").strip(),
            "version": str(raw.get("version") or "").strip(), "scope": scope}


def scope_text(scope: Any) -> str:
    if scope in (None, ""):
        return ""
    if isinstance(scope, str):
        return scope
    return json.dumps(scope, sort_keys=True, default=str)
