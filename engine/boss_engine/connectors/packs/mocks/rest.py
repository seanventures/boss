"""Mock: a generic REST system (G12). Canned endpoints, configured per instance: the config's
``endpoints`` maps ``"<METHOD> <path>"`` to the canned answer (``{"status": …, "body": …}`` or
a bare body, which answers 200). Everything else is a deterministic 404. In-process only:
nothing listens on a socket, nothing leaves the process.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from ..contract import (
    ConfigField,
    ConnectorSpec,
    Health,
    OperationFailed,
    OperationSpec,
    PackConnectorBase,
)
from ..registry import REGISTRY

_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")


@REGISTRY.register
class GenericRestMock(PackConnectorBase):
    spec = ConnectorSpec(
        key="mock_rest",
        label="Generic REST (mock)",
        description="A REST system answered from canned endpoints the config declares. "
                    "Unknown routes answer 404; nothing touches the network.",
        kind="mock",
        capabilities=("read", "write"),
        operations=(
            OperationSpec("request", "write",
                          "One HTTP-shaped exchange: method + path (+ optional body) in, "
                          "{status, body} out. Counted, so a test can assert call volume.",
                          params=("method", "path"), optional=("body",)),
            OperationSpec("calls", "read", "Every request made so far, in order."),
        ),
        config_fields=(
            ConfigField("endpoints",
                        "Mapping of '<METHOD> <path>' to the canned answer: either "
                        "{'status': int, 'body': any} or a bare body (answers 200)."),
        ),
    )

    def __init__(self, config: Optional[Mapping[str, Any]] = None, *, seed: int = 0):
        super().__init__(config, seed=seed)
        self._routes: dict[str, dict[str, Any]] = {}
        for route, canned in dict(self.config.get("endpoints") or {}).items():
            method, _, path = str(route).strip().partition(" ")
            method, path = method.upper(), path.strip()
            if method not in _METHODS or not path.startswith("/"):
                raise OperationFailed(
                    f"endpoint route {route!r} must read '<METHOD> /path'",
                    code="bad_request", connector=self.spec.key)
            if isinstance(canned, Mapping) and set(canned) <= {"status", "body"}:
                answer = {"status": int(canned.get("status", 200)), "body": canned.get("body")}
            else:
                answer = {"status": 200, "body": canned}
            self._routes[f"{method} {path}"] = answer
        self._calls: list[dict[str, Any]] = []

    def op_request(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        route = f"{str(method).upper()} {path}"
        self._calls.append({"method": str(method).upper(), "path": path, "body": body})
        canned = self._routes.get(route)
        if canned is None:
            return {"status": 404, "body": {"error": "not_found", "route": route}}
        return dict(canned)

    def op_calls(self) -> list[dict[str, Any]]:
        return list(self._calls)

    def health(self) -> Health:
        return Health(ok=True, detail=f"{len(self._routes)} canned endpoint(s)",
                      checks={"endpoints": len(self._routes)})


__all__ = ["GenericRestMock"]
