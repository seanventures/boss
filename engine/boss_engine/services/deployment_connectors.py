"""Deployment connectors — one pipeline, many destinations.

Design: docs/product/DEPLOYMENT_CONNECTORS_DESIGN.md

Every connector implements the same five verbs and nothing else in BOSS knows which one is in
use. Branching per destination inside the deploy path is the defect this codebase keeps
paying for — the preview resolver had one decision copied into two paths and served the wrong
app; the failure taxonomy was written twice; test-oracle logic was inferred two ways. A rule
implemented per-path drifts per-path, and here it would drift across four clouds.

    validate(target, settings) -> list[str]   what is missing, BEFORE anything is attempted
    plan(target, run_id)       -> dict        what WOULD change; never mutates
    apply(target, run_id, plan)-> dict        place the artifact; idempotent by receipt
    observe(target)            -> dict        is it SERVING? from the destination, not exit 0
    rollback(target, to)       -> dict        return to a point recorded BEFORE apply

Only the SSH/container connector is implemented. Cloudflare, Kubernetes and Terraform are
designed but deliberately unbuilt: nine empty deployment tables are what happened last time
generalisation came before one working case.
"""
from __future__ import annotations

import json as _json
import os
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional, Protocol

from ..config import Settings
from ..db import begin as begin_conn
from ..ports import sql as sql_text


# What a connector needs before it can place anything. Machine-readable rather than prose in a
# design doc, so `validate()` can check bindings generically instead of each connector
# hard-coding a look at two global settings — which is what made every SSH target share one key.
SecretRequirement = dict[str, Any]  # {"name", "kind", "required", "purpose"}


def resolve_deploy_app_folder(target: dict, *, app_map: Any = None) -> Optional[str]:
    """Resolve the repository-relative app folder for deployment connectors from the canonical
    App Map (BOSSAPP-555), falling back to target['app_root'] if explicitly configured.
    Never guesses the repository root when an App Map places the app in a subfolder."""
    from . import app_map as _app_map

    entry = _app_map.coerce_entry(app_map) or _app_map.coerce_entry(
        (target or {}).get("app_map") if isinstance(target, dict) else None
    )
    if entry is not None:
        return entry.rel_or_none()
    if isinstance(target, dict) and target.get("app_root"):
        from .app_root import clean_rel

        return clean_rel(target.get("app_root"))
    return None


class DeploymentConnector(Protocol):
    kind: str

    def required_secrets(self) -> list[SecretRequirement]: ...
    def validate(self, target: dict, settings: Settings, connection=None) -> list[str]: ...
    def bootstrap(self, target: dict, settings: Settings,
                  connection=None) -> dict[str, Any]: ...
    def destroy(self, target: dict, settings: Settings, connection=None, *,
                include_data: bool = False, stop_only: bool = False) -> dict[str, Any]: ...
    def plan(self, engine, settings: Settings, target: dict, run_id: str,
             ref: Optional[str] = None) -> dict: ...
    def _ensure_port(self, engine, settings: Settings, target: dict,
                     connection=None) -> dict:
        """Keep a declared port and domain aligned without changing the host.

        The onboarding form says "blank = BOSS picks", and nothing did the picking: an undeclared
        port fell through to the 8080 default, which is occupied on the first real host and made
        `docker run` fail on external connectivity. A default is a guess about someone else's
        machine, and here it was a wrong one.

        Direct host bootstrap is disabled until Resource Plane can record its effects.
        """
        # Two separate obligations, and conflating them hid the second: a target may already
        # KNOW its port while its domain still fails to name it. Returning early on the first
        # left the stored domain pointing at the host's default port — which on a shared machine
        # is another service entirely, so the console linked to somebody else's app.
        chosen = _app_port(target, default=0)
        if not chosen:
            return target

        resources = [r for r in (target.get("required_resources") or [])
                     if not (isinstance(r, dict) and r.get("kind") == "app_port")]
        resources.append({"kind": "app_port", "name": str(chosen)})

        from ..db import begin

        with begin(engine) as c:
            c.execute(sql_text(
                "UPDATE deployment_targets SET required_resources = CAST(:r AS JSONB), "
                "updated_at = now() WHERE id = :i"),
                {"r": _json.dumps(resources), "i": target.get("id")})
            # Fill the domain when absent AND correct it when it names no port — see
            # domain_with_port for why an unported domain is dangerous rather than untidy.
            _u, host, _p = _split_ref(target.get("target_ref", ""))
            fixed = domain_with_port((target.get("domains") or [None])[0], host, chosen)
            if fixed:
                c.execute(sql_text(
                    "UPDATE deployment_targets SET domains = CAST(:d AS JSONB) WHERE id = :i"),
                    {"d": _json.dumps([fixed]), "i": target.get("id")})
                target = {**target, "domains": [fixed]}

        return {**target, "required_resources": resources}

    def apply(self, engine, settings: Settings, target: dict, run_id: str,
              plan: dict, ref: Optional[str] = None, *,
              governance: Optional[dict] = None) -> dict: ...
def _check_kind(check: dict) -> str:
    """What kind of probe this check describes.

    THE FIELD WAS NEVER WRITTEN. Every target in production stores

        {"path": "/", "scheme": "http", "expect_status": 200}

    and `observe` asked for `check["kind"] == "http"`, so every check was skipped — and a
    skipped check left `healthy` at its optimistic default. Three apps reported "up · 100%
    uptime · 0ms latency" for two days with nothing ever probed. A green light that is not
    wired to anything is worse than a red one.

    So the kind is INFERRED from the shape when it is not declared: a `scheme` or a `path`
    describes an HTTP request, and a bare port describes a socket.
    """
    kind = str(check.get("kind") or "").strip().lower()
    if kind:
        return kind
    # `{"url": "http://host:8080/readyz", "expected_status": 200}` is the OTHER shape a target
    # declares (a config_dir target writes it). A URL is an HTTP request by definition.
    if check.get("url") or check.get("scheme") or check.get("path") is not None:
        return "http"
    if check.get("port"):
        return "tcp"
    return ""


def _expected_status(check: dict) -> int:
    """Both spellings. The writer used `expect_status`, the reader asked for `expect`."""
    for key in ("expect_status", "expect", "expected_status"):
        value = check.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return 200


def tcp_probe(host: str, port: int, *, timeout: float = 8.0) -> dict:
    """Can anything be connected to on that port?

    The honest floor of a health check, and the one an operator asks for by name: not "does the
    page render" but "is the socket open". It needs no path, no status code and no cooperation
    from the app, so it is the check that still works when everything else is unconfigured — and
    unlike a skipped check, it always answers.
    """
    import socket

    started = time.monotonic()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, int(port)))
        return {"ok": True, "latency_ms": int((time.monotonic() - started) * 1000)}
    except OSError as exc:
        return {"ok": False, "latency_ms": int((time.monotonic() - started) * 1000),
                "error": f"{type(exc).__name__}: {exc}"[:120]}
    finally:
        sock.close()


    def observe(self, target: dict, settings: Settings) -> dict: ...
    def rollback(self, engine, settings: Settings, target: dict,
                 to: dict, *, governance: Optional[dict] = None) -> dict: ...


def _app_port(target: dict, default: int = 8080) -> int:
    """The host port the app is published on, declared by the target.

    A default of 8080 is a guess about someone else's machine. The first real target already
    had 8080 occupied by an unrelated service, so `docker run -p 8080:80` would have failed
    after the build and transfer were paid for. A target that shares a host with anything else
    must be able to SAY which port is its own.
    """
    for res in target.get("required_resources") or []:
        if isinstance(res, dict) and res.get("kind") == "app_port":
            try:
                return int(res.get("name") or res.get("value") or default)
            except (TypeError, ValueError):
                break
    return default


def domain_with_port(existing: Optional[str], host: str, port: int) -> Optional[str]:
    """The domain, guaranteed to name the port the app is published on.

    A domain of "1.2.3.4" with the app on :3005 points at port 80 — and on a shared host that
    is somebody ELSE's web server, which cheerfully returns 200. That is a false green on the
    strength of an unrelated service, and on this host port 80 really is another product.

    Returns None when nothing needs changing, so callers can skip the write. One function
    because two callers need the rule — the connector when it deploys, and bootstrap when it
    picks the port — and they were only ever going to drift.
    """
    base = str(existing).split("/")[0] if existing else (host or "")
    if not base:
        return None
    if ":" in base:
        # A STALE PORT IS NOT "NOTHING NEEDS CHANGING".
        #
        # Any port at all counted as correct, so a target created with one port and deployed on
        # another kept pointing at the first — Change Calendar's domain said :3000 while the
        # container published :3013, and the health check dutifully probed the empty port and
        # called a working app unhealthy. Returning None when the port is WRONG is how the one
        # function that exists to keep these in step let them drift.
        head, _, tail = base.rpartition(":")
        if tail.isdigit() and int(tail) == int(port):
            return None                      # genuinely nothing to change
        if tail.isdigit() and head:
            return f"{head}:{int(port)}"     # correct it
        return None                          # not a port we understand; leave it alone
    return f"{base}:{int(port)}"


def _render_pool(pool: list[int]) -> str:
    """The pool as an operator wrote it — abbreviated, so a range does not print 500 numbers."""
    return ", ".join(str(p) for p in pool[:8]) + ("…" if len(pool) > 8 else "")


def _publishable_ports(target: dict) -> Optional[list[int]]:
    """Ports on this host that are actually reachable from outside, if the target says.

    BOSS was choosing "the first port nothing on the host is listening on", which is a correct
    answer to the wrong question. A free port behind a closed firewall passes every check the
    deployment can make locally — docker binds it, the transfer succeeds, preflight is happy —
    and then the health check times out, with nothing in the failure naming the firewall. That
    is what happened to nqueens-app on :3010: the app was running perfectly and unreachable.

    Declared as `{"kind": "publishable_ports", "name": "3003,4000,10000-10001"}`. Optional:
    with no pool the old scan applies, because most hosts publish freely and demanding this
    everywhere would block onboarding on information the operator may not have.
    """
    raw = _resource(target, "publishable_ports")
    if not raw:
        return None
    ports: list[int] = []
    for chunk in str(raw).replace(" ", "").split(","):
        if not chunk:
            continue
        if "-" in chunk:
            lo, _, hi = chunk.partition("-")
            if lo.isdigit() and hi.isdigit():
                ports.extend(range(int(lo), min(int(hi), int(lo) + 500) + 1))
        elif chunk.isdigit():
            ports.append(int(chunk))
    return ports or None


def _resource(target: dict, kind: str) -> Optional[str]:
    """Read a declared resource off the target — one accessor, so a new kind cannot be read
    two slightly different ways."""
    for res in target.get("required_resources") or []:
        if isinstance(res, dict) and res.get("kind") == kind:
            return str(res.get("name") or "") or None
    return None


def _app_entry(target: dict) -> Optional[str]:
    """Which file or directory IS this app, when there is no code task lineage to infer it from.

    A repo holding several apps cannot be guessed at — guessing is what once deployed Sudoku to
    a stock-app target — so a target in a shared repo has to say. Single-app repos can leave it
    unset and the resolver finds the only candidate.
    """
    return _resource(target, "app_entry")


def _health_url(domain: str, check: dict, app_port: Optional[int] = None) -> str:
    """Where observe() looks. `scheme` is explicit, never inferred from the shape of a domain.

    Inferring it (e.g. "has a port, so http") is the kind of rule that is invisible until it is
    wrong. A staging box reached by IP is plain http; a real domain is https; the target says
    which rather than the code guessing.
    """
    scheme = str(check.get("scheme") or "https").lower()
    # THE PORT THE APP WAS ACTUALLY PUBLISHED ON WINS.
    #
    # This only filled the port in when the domain had NONE, so a domain carrying a STALE port
    # silently beat the real one. HookWatch published on 3020 and was health-checked on
    # 192.0.2.202:8000 — its target's `domains` still held the port issued when the target was
    # first created. Connection refused, every time, on every redeploy.
    #
    # And the failure was diagnosed as a firewall: the checker saw the app answering on
    # localhost:3020 and the outside probe refused, and concluded the port was blocked. It was
    # not blocked — a sibling app on this very host answers on 3010 from outside. Nothing was
    # ever wrong except which port was asked. An operator was told four times to open a
    # firewall rule that would have changed nothing.
    #
    # Restricted to http, as before: an https domain is a real name in front of a proxy, where
    # the public port is deliberately NOT the container's.
    host_part = str(domain).split("/")[0]
    if app_port and scheme == "http":
        domain = f"{host_part.split(':')[0]}:{app_port}"
    return f"{scheme}://{domain}{check.get('path', '/')}"


def _probe_base(target: dict) -> tuple[Optional[str], str, Optional[int]]:
    """(scheme or None, host, port or None) a target's RELATIVE checks are asked against.

    The address the app serves on, from the first of: its domain, its public URL, the URL its
    newest healthy stack deploy opened, and finally the host in `target_ref` (whose port is the
    SSH port, never the app's, so it is dropped). A domain may be a bare `host:port` or a full
    URL — a config_dir target stores its health URL as its domain.
    """
    from urllib.parse import urlsplit

    candidates = list(target.get("domains") or []) + [
        target.get("public_url"), target.get("stack_open_url")]
    for raw in candidates:
        text = str(raw or "").strip()
        if not text:
            continue
        if "://" in text:
            parts = urlsplit(text)
            if parts.hostname:
                return parts.scheme.lower() or None, parts.hostname, parts.port
            continue
        hostport = text.split("/")[0]
        host, _, port = hostport.partition(":")
        if host:
            return None, host, int(port) if port.isdigit() else None
    ref = str(target.get("target_ref") or "").strip()
    if ref and "/" not in ref:
        host = ref.split("@", 1)[-1].split(":")[0]
        if host:
            return None, host, None
    return None, "", None


def declared_health_probes(target: dict, *, app_port: Optional[int] = None) -> list[dict]:
    """THE ONE PLACE a target's declared health checks become things to ask.

    Every probe path — a connector's observe(), the stack probe, a target kind with no connector
    (config_dir), the factory briefing's "probe now", the blackbox scrape — reads the checks
    through this, so none of them can quietly ask "/" while the target declared /healthz. That
    drift is what painted a working API gateway "Down": the stack probe GET'd "/" (404 — an API
    has no page there) and ignored the /healthz the target declared, and the config_dir target
    had no connector so its declared /readyz was never asked at all.

    Both shapes are read:
        {"url": "http://h:8080/readyz", "expected_status": 200}
        {"kind": "http", "path": "/healthz", "port": 8080, "scheme": "http", "expect_status": 200}
    and a bare `{"port": N}` / `{"kind": "tcp"}` is a socket check.

    Returns one entry per declared check:
        {"kind": "http", "url", "expected", "check"}
        {"kind": "tcp", "host", "port", "check"}
        {"kind": ..., "skipped": reason, "check"}   — said, never silently dropped
    `app_port` is the port the app was actually published on (the SSH connector knows it); for
    a plain-http check it wins over a stale port in the domain, as it always has.
    """
    base_scheme, host, base_port = _probe_base(target)
    out: list[dict] = []
    for check in target.get("health_checks") or []:
        if not isinstance(check, dict):
            continue
        kind = _check_kind(check)
        if kind == "tcp":
            port = int(check.get("port") or base_port or app_port or 0)
            if not host or not port:
                out.append({"kind": kind, "check": check,
                            "skipped": "no port to connect to on this target"})
                continue
            out.append({"kind": kind, "host": host, "port": port, "check": check})
            continue
        if kind != "http":
            out.append({"kind": kind, "check": check, "skipped": f"unsupported kind {kind!r}"})
            continue
        url = str(check.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            if not host:
                out.append({"kind": kind, "check": check,
                            "skipped": "no address to ask on this target"})
                continue
            # A relative `url` ("/healthz") is a path; `path` wins when both are given.
            path = str(check.get("path") if check.get("path") is not None else (url or "/"))
            if not path.startswith("/"):
                path = "/" + path
            # `scheme` is explicit, never inferred from the shape of a domain (see _health_url);
            # a domain written as a full URL HAS said its scheme.
            scheme = str(check.get("scheme") or base_scheme or "https").lower()
            port = (app_port if app_port and scheme == "http" else None) \
                or (int(check["port"]) if str(check.get("port") or "").isdigit() else None) \
                or base_port
            url = f"{scheme}://{host}{f':{port}' if port else ''}{path}"
        out.append({"kind": kind, "url": url, "expected": _expected_status(check),
                    "check": check})
    return out


def observe_declared(target: dict, *, app_port: Optional[int] = None,
                     diagnose: Any = None, timeout: float = 15) -> dict:
    """Ask every declared check (declared_health_probes) and say whether the target serves.

    `healthy` is None — unknown, not a pass and not a failure — when nothing could be asked.
    `diagnose(url)` explains an unreachable URL when the caller can (the SSH connector asks the
    host); without one the bare error stands.
    """
    results = []
    healthy = True
    probed = 0
    for p in declared_health_probes(target, app_port=app_port):
        if p.get("skipped"):
            results.append({"check": p["check"], "skipped": p["skipped"]})
            continue
        if p["kind"] == "tcp":
            probed += 1
            outcome = tcp_probe(p["host"], p["port"])
            results.append({"socket": f"{p['host']}:{p['port']}", **outcome})
            healthy = healthy and bool(outcome["ok"])
            continue
        probed += 1
        url, expect = p["url"], p["expected"]
        try:
            req = urllib.request.Request(url, method="GET", headers={"User-Agent": "boss-health"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                code = resp.status
            ok = code == expect
        except urllib.error.HTTPError as exc:
            code, ok = exc.code, exc.code == expect
        except Exception as exc:  # noqa: BLE001 — unreachable IS the answer, not an error
            entry = {"url": url, "status": None, "expected": expect, "ok": False,
                     "error": f"{type(exc).__name__}: {exc}"[:120]}
            if diagnose is not None:
                try:
                    entry["diagnosis"] = diagnose(url)
                except Exception:  # noqa: BLE001 — a diagnosis never costs the verdict
                    pass
            results.append(entry)
            healthy = False
            continue
        healthy = healthy and ok
        results.append({"url": url, "status": code, "expected": expect, "ok": ok})

    # A SKIPPED CHECK IS NOT A PASS. `healthy` started True and only a FAILING check set it
    # False, so a target whose every check was skipped came back healthy having probed
    # nothing — which is exactly what happened for two days across three apps. Unknown is
    # the honest answer, and the sweep records it as unknown rather than as up.
    if not probed:
        return {"healthy": None,
                "reason": "nothing was probed: no check on this target could be run",
                "checks": results}
    return {"healthy": healthy, "checks": results}


def _split_ref(target_ref: str) -> tuple[str, str, int]:
    """`user@host:port` in any of its shorter forms -> (user, host, port)."""
    ref = (target_ref or "").strip()
    user = "root"
    if "@" in ref:
        user, ref = ref.split("@", 1)
    port = 22
    if ":" in ref:
        ref, raw = ref.rsplit(":", 1)
        if raw.isdigit():
            port = int(raw)
    return user, ref, port


class SSHContainerConnector:
    """Place a built app on a Linux host over SSH.

    Wraps the existing deploy_service rather than reimplementing it: that module already has
    build/transfer/nginx/health-gate/rollback and is the thing that has been reasoned about.
    This adds the contract, not the mechanism.
    """

    kind = "ssh"

    def required_secrets(self) -> list[SecretRequirement]:
        return [{"name": "ssh_key", "kind": "ssh_private_key", "required": True,
                 "purpose": "authenticate to the host as the deploy user"}]

    def _credential_problems(self, target: dict, settings: Settings,
                             connection=None) -> list[str]:
        """Can this target's declared secrets actually be obtained?

        Resolution order, deliberately explicit:
          1. the target's own binding (a managed secret_ref, or a legacy env-var indirection)
          2. the global BOSS_SSH_HOST_PRIVATE_KEY_FILE / _KEY, so targets predating per-target
             credentials keep deploying while the console migrates them

        Reported as problems rather than raised, because the whole point of validate() is that a
        missing credential costs a query instead of a build and a transfer.
        """
        from .secret_backends import SecretUnavailable, resolve_target_secret

        for req in self.required_secrets():
            name = req["name"]
            if connection is not None:
                try:
                    if resolve_target_secret(connection, target, name, settings):
                        continue
                except SecretUnavailable as exc:
                    return [f"secret {name!r} is bound but unusable: {exc}"]
            elif any(isinstance(b, dict) and b.get("name") == name
                     for b in (target.get("secret_refs") or [])):
                # No connection to resolve with; a binding exists, so defer to deploy time
                # rather than reporting a problem we cannot actually check.
                continue

            if not req.get("required", True):
                continue

            key_path = (getattr(settings, "ssh_host_private_key_file", "") or "").strip()
            key_material = (getattr(settings, "ssh_host_private_key", "") or "").strip()
            if key_path:
                expanded = os.path.expanduser(key_path)
                if not os.path.isfile(expanded):
                    return [f"ssh key file {key_path} does not exist"]
                if os.stat(expanded).st_mode & 0o077:
                    return [f"ssh key {key_path} is group/world readable; ssh will refuse it"]
            elif not key_material:
                return [f"no {name} bound to this target and no global ssh key configured "
                        f"(bind a secret to the target, or set "
                        f"BOSS_SSH_HOST_PRIVATE_KEY_FILE)"]
        return []

    # -- validate ---------------------------------------------------------------
    def validate(self, target: dict, settings: Settings, connection=None) -> list[str]:
        """Everything that would make apply() fail, found up front and for free.

        This exists because `provider_account_id` surfaced only at execution time during the
        first end-to-end run — after the work of getting there. A missing credential must cost
        a query, not a build.
        """
        problems: list[str] = []
        user, host, _port = _split_ref(target.get("target_ref", ""))
        if not host:
            problems.append("target_ref has no host (expected user@host)")
        if not user:
            problems.append("target_ref has no user")

        # The credential THIS target is bound to, resolved from its backend. Checking a global
        # setting instead is what forced every SSH target to share one key; a binding that is
        # recorded but never resolved is not a binding.
        problems.extend(self._credential_problems(target, settings, connection))

        # Reaching the host at all. The legacy container deploy additionally needs
        # BOSS_SSH_HOST_DEPLOY_ALLOWED, which deploy_ssh checks itself; asking for it here made
        # the read-only Verify of a fresh Community host fail before it opened a session.
        from .deployment_fleet import outward_ssh_allowed
        if not outward_ssh_allowed(settings):
            problems.append(
                "outward SSH is disabled (BOSS_SSH_OUTWARD_ALLOWED is false)")

        if not (target.get("domains") or []):
            problems.append("target has no domain, so health cannot be observed")
        if not (target.get("health_checks") or []):
            problems.append("target declares no health_checks; observe() would have no verdict")

        # Local checks passed; now ask the HOST whether it can actually receive a deployment.
        # Skipped when anything above already failed, so a broken config costs no round trip.
        if not problems:
            problems.extend(self._host_problems(target, settings, connection))
        return problems

    # Prerequisites that only the destination can answer. These were discovered the expensive
    # way: the first real deployment built the app, transferred it, and only then failed on
    # `mkdir /opt/boss-apps: Permission denied`. A precondition the host can be ASKED about
    # must not be discovered by attempting the deployment.
    def _resolve_target_key(self, connection, target: dict, settings: Settings, *,
                            actor: str = "deploy") -> tuple[str, Optional[str]]:
        """Resolve the SSH key path for a target (BOSSAPP-1529).

        When the target belongs to a fleet host (`host_id`), always use per-host key isolation
        (`deployment_fleet.resolve_host_ssh_key`) — no silent global key fallback.
        Returns `(key_path, ephemeral_path_or_none)`.
        """
        from .deploy_service import _materialise_key, _ssh_key_file
        from .deployment_fleet import HostKeyRequiredError, get_host, resolve_host_ssh_key
        from .secret_backends import resolve_target_secret

        host_id = target.get("host_id")
        if host_id and connection is not None:
            host_row = get_host(connection, str(host_id))
            if host_row is not None:
                key = resolve_host_ssh_key(connection, settings, host_row, actor=actor)
                return key, key
        material = (resolve_target_secret(connection, target, "ssh_key", settings)
                    if connection is not None else None)
        if material:
            key = _materialise_key(material)
            return key, key
        if bool(target.get("allow_global_ssh_key_fallback")):
            return _ssh_key_file(settings), None
        raise HostKeyRequiredError(
            "Target has no per-host SSH key configured — global SSH key fallback is disabled "
            "unless allow_global_ssh_key_fallback=True is explicitly enabled on the host."
        )

    def _host_problems(self, target: dict, settings: Settings,
                       connection=None) -> list[str]:
        from .deploy_service import REMOTE_BASE, _app_name

        # The directory apply() actually writes, derived the SAME way apply() derives it. A
        # preflight that checks the parent while the deploy writes the child is a check that
        # passes and a deploy that fails — which is exactly what happened here: /opt/boss-apps
        # was writable, /opt/boss-apps/stock-app was root-owned from an earlier attempt.
        app_dir = f"{REMOTE_BASE}/{_app_name(target.get('repo') or '', target.get('app_name'))}"

        # Probe with the credential this target will ACTUALLY deploy with. Probing with the
        # global key while deploying with a bound one would make preflight a test of the wrong
        # thing — green here, refused by the host later.
        from .deploy_service import _discard_key_file
        from .secret_backends import SecretUnavailable

        ephemeral = None
        try:
            key, ephemeral = self._resolve_target_key(
                connection, target, settings, actor="preflight"
            )
        except (SecretUnavailable, Exception) as exc:  # noqa: BLE001 — a problem, never a crash
            return [f"ssh key unusable: {exc}"]

        try:
            return self._probe_host(key, target, app_dir)
        finally:
            if ephemeral:
                _discard_key_file(ephemeral)

    def _probe_host(self, key: str, target: dict, app_dir: str) -> list[str]:
        from .deploy_service import REMOTE_BASE, _ssh, ensure_dir_sh

        user, host, port = _split_ref(target.get("target_ref", ""))

        # One round trip answers everything: reachability, the deploy dir, and the runtime.
        # An absent app dir is fine — apply() creates it. An existing one BOSS cannot write is
        # not, so "missing" and "unwritable" must not collapse into the same answer. The base
        # directory is MADE here when BOSS can make it (ensure_dir_sh): an empty directory the
        # approved deploy is about to use is not a step to hand back to a person.
        probe = (ensure_dir_sh(REMOTE_BASE, user, ok="BASE_OK", created="BASE_OK",
                               need="BASE_NO") + "; "
                 f"{{ test ! -e {app_dir} || test -w {app_dir}; }} && echo APP_OK || echo APP_NO; "
                 f"command -v docker >/dev/null && echo DOCKER_OK || echo DOCKER_NO")
        try:
            res = _ssh(key, host, user, port, probe, timeout=25)
        except Exception as exc:  # noqa: BLE001
            return [f"host {host} unreachable over ssh: {type(exc).__name__}: {exc}"[:200]]

        if res.returncode != 0:
            return [f"ssh to {user}@{host} failed: "
                    f"{(res.stderr or res.stdout or '').strip()[:200]}"]

        out = res.stdout or ""
        problems: list[str] = []
        if "BASE_OK" not in out:
            # Actionable on purpose: an operator should not have to read our source to learn
            # what to grant. This is host provisioning, like installing docker — the operator
            # prepares the destination, BOSS performs the deployment.
            problems.append(
                f"BOSS could not create {REMOTE_BASE} on {host} as {user} (no write access to "
                f"its parent and no passwordless sudo); prepare the host once: "
                f"sudo mkdir -p {REMOTE_BASE} && sudo chown {user} {REMOTE_BASE}")
        if "APP_NO" in out:
            problems.append(
                f"{app_dir} exists on {host} but is not writable by {user}; "
                f"fix once: sudo chown -R {user} {app_dir}")
        if "DOCKER_OK" not in out:
            problems.append(f"docker is not on PATH for {user}@{host}")
        return problems

    # -- bootstrap --------------------------------------------------------------
    def bootstrap(self, target: dict, settings: Settings, connection=None) -> dict[str, Any]:
        """Prepare the host so a deployment can succeed, and choose a free port.

        These are the steps a human ran over SSH to onboard the first two apps: create the
        deploy directory, confirm docker, and hunt for a port nothing else was using. The port
        hunt is the one that actually bit — the connector defaulted to 8080, which another
        service already held, and the deployment failed after the build was paid for.

        Idempotent and non-destructive: it creates and verifies. It never removes anything,
        because on a shared host the things it would remove belong to someone else.
        """
        from .deploy_service import (REMOTE_BASE, _app_name, _discard_key_file,
                                     _ssh, ensure_dir_sh)
        from .secret_backends import SecretUnavailable

        user, host, port = _split_ref(target.get("target_ref", ""))
        app_dir = f"{REMOTE_BASE}/{_app_name(target.get('repo') or '', target.get('app_name'))}"
        ephemeral = None
        try:
            key, ephemeral = self._resolve_target_key(
                connection, target, settings, actor="bootstrap"
            )
        except (SecretUnavailable, Exception) as exc:  # noqa: BLE001
            return {"ok": False, "problems": [f"ssh key unusable: {exc}"], "changed": []}

        try:
            # `sudo -n` so a host without passwordless sudo fails fast with an instruction
            # rather than hanging on a password prompt nobody can answer.
            script = (
                f"set -e; "
                + ensure_dir_sh(REMOTE_BASE, user, ok="BASE_OK", created="CREATED_BASE",
                                need="NEED_SUDO") + "; " +
                f"mkdir -p {app_dir}/data 2>/dev/null && echo APP_OK || echo APP_NO; "
                f"command -v docker >/dev/null && echo DOCKER_OK || echo DOCKER_NO; "
                # Ports this app's OWN container publishes. A live target legitimately holds
                # its port, and counting that as a conflict would move a healthy app to a new
                # port every time someone re-ran bootstrap.
                f"echo OWN_BEGIN; "
                f"docker port {shlex.quote(_app_name(target.get('repo') or '', target.get('app_name')))} "
                f"  2>/dev/null | sed 's/.*://' | sort -n | uniq; "
                f"echo PORTS_BEGIN; "
                f"(ss -lntH 2>/dev/null || netstat -lnt 2>/dev/null) "
                f"  | awk '{{print $4}}' | sed 's/.*://' | sort -n | uniq")
            res = _ssh(key, host, user, port, script, timeout=45)
        finally:
            if ephemeral:
                _discard_key_file(ephemeral)

        if res.returncode != 0:
            return {"ok": False, "changed": [],
                    "problems": [f"ssh to {user}@{host} failed: "
                                 f"{(res.stderr or res.stdout or '').strip()[:200]}"]}

        out = res.stdout or ""
        changed, problems = [], []
        if "CREATED_BASE" in out:
            changed.append(f"created {REMOTE_BASE} owned by {user}")
        if "NEED_SUDO" in out:
            problems.append(
                f"{REMOTE_BASE} is missing and passwordless sudo is unavailable; run once: "
                f"sudo mkdir -p {REMOTE_BASE} && sudo chown {user} {REMOTE_BASE}")
        if "APP_NO" in out:
            problems.append(f"cannot create {app_dir} as {user}")
        elif "APP_OK" in out:
            changed.append(f"ensured {app_dir}/data")
        if "DOCKER_OK" not in out:
            problems.append(f"docker is not on PATH for {user}@{host}")

        def _ports(section: str) -> set[int]:
            if section not in out:
                return set()
            body = out.split(section, 1)[1].split("PORTS_BEGIN", 1)[0] \
                if section == "OWN_BEGIN" else out.split(section, 1)[1]
            return {int(t) for t in (ln.strip() for ln in body.splitlines()) if t.isdigit()}

        own = _ports("OWN_BEGIN")
        # This app's own published ports are not conflicts — they are the status quo.
        taken = _ports("PORTS_BEGIN") - own

        # Free on the host is NOT the same as reachable from outside. When the target declares
        # which ports the host actually publishes, choose only from those — otherwise BOSS picks
        # a port the firewall drops, and the deployment fails at the health check with nothing
        # naming the cause.
        pool = _publishable_ports(target)
        chosen = _app_port(target, default=0) or None
        if chosen and chosen in taken:
            problems.append(f"port {chosen} is already in use on {host}")
            chosen = None
        if chosen and pool and chosen not in pool:
            problems.append(
                f"port {chosen} is not one this host publishes ({_render_pool(pool)}), so the "
                f"app would run but be unreachable. Clear the port to let BOSS choose.")
            chosen = None
        if not chosen:
            if pool:
                chosen = next((p for p in pool if p not in taken), None)
                if chosen:
                    changed.append(f"selected published port {chosen}")
                else:
                    problems.append(
                        f"every port this host publishes ({_render_pool(pool)}) is already in "
                        f"use. Free one, or open another on the host's firewall.")
            else:
                # A high, unremarkable range: low ports collide with the services a shared host
                # already runs, which is precisely how the 8080 collision happened.
                chosen = next((p for p in range(3010, 3200) if p not in taken), None)
                if chosen:
                    changed.append(f"selected free port {chosen} (reachability not verified — "
                                   f"declare publishable_ports to have BOSS check)")

        return {"ok": not problems, "problems": problems, "changed": changed,
                "app_dir": app_dir, "suggested_port": chosen,
                "ports_in_use": sorted(taken)[:40]}

    # -- teardown ---------------------------------------------------------------
    def destroy(self, target: dict, settings: Settings, connection=None, *,
                include_data: bool = False, stop_only: bool = False) -> dict[str, Any]:
        """Remove a deployed app from its host, and report the space reclaimed.

        Three levels, because "remove the app" means different things at different moments:

          stop_only          the container goes, the files stay. Reversible by a redeploy, and
                             the right answer for "take it offline for now".
          destroy            container + release directories (dist, dist.prev). The app is gone;
                             its DATA survives.
          include_data       also the data directory. This is the only irreversible one, so it
                             is never implied — a caller has to ask for it by name.

        OWNERSHIP IS VERIFIED BEFORE ANYTHING IS REMOVED. This host also runs unrelated
        production services, and a teardown that trusted a name would delete somebody else's
        container the first time two apps were called the same thing. A container qualifies only
        if it carries BOSS's label or mounts this app's directory; a path qualifies only if it
        sits under REMOTE_BASE. Anything else is reported as a refusal, not removed.
        """
        from .deploy_service import (REMOTE_BASE, _app_name, _discard_key_file,
                                     _rm_rf_cmd, _ssh)
        from .secret_backends import SecretUnavailable

        user, host, port = _split_ref(target.get("target_ref", ""))
        app = _app_name(target.get("repo") or "", target.get('app_name'))
        remote = f"{REMOTE_BASE}/{app}"

        # Belt and braces: `app` is already sanitised by _app_name, but this is the one code
        # path that deletes, so the guard is worth stating rather than assuming.
        if not app or "/" in app or ".." in app:
            return {"ok": False, "removed": [], "refused": [f"unsafe app name {app!r}"]}

        ephemeral = None
        try:
            key, ephemeral = self._resolve_target_key(
                connection, target, settings, actor="teardown"
            )
        except (SecretUnavailable, Exception) as exc:  # noqa: BLE001
            return {"ok": False, "removed": [], "refused": [f"ssh key unusable: {exc}"]}

        app_q = shlex.quote(app)
        remote_q = shlex.quote(remote)
        try:
            # Establish ownership and measure BEFORE touching anything, so the report can say
            # what was reclaimed and the refusal path costs nothing.
            probe = (
                f"echo OWNER=$(docker inspect -f '{{{{index .Config.Labels \"boss.app\"}}}}' "
                f"  {app_q} 2>/dev/null); "
                f"echo MOUNTED=$(docker inspect -f '{{{{range .Mounts}}}}{{{{.Source}}}} {{{{end}}}}' "
                f"  {app_q} 2>/dev/null | grep -c {remote_q} || true); "
                f"echo EXISTS=$(docker inspect {app_q} >/dev/null 2>&1 && echo yes || echo no); "
                f"echo SIZE=$(du -sk {remote_q} 2>/dev/null | cut -f1); "
                f"echo DATASIZE=$(du -sk {remote_q}/data 2>/dev/null | cut -f1)")
            pre = _ssh(key, host, user, port, probe, timeout=30)
            if pre.returncode != 0:
                return {"ok": False, "removed": [],
                        "refused": [f"ssh to {user}@{host} failed: "
                                    f"{(pre.stderr or '').strip()[:200]}"]}

            info = dict(line.split("=", 1) for line in (pre.stdout or "").splitlines()
                        if "=" in line)
            exists = info.get("EXISTS") == "yes"
            owned = info.get("OWNER") == app or info.get("MOUNTED", "0").strip() not in ("", "0")
            size_kb = int(info.get("SIZE") or 0)
            data_kb = int(info.get("DATASIZE") or 0)

            if exists and not owned:
                # The decisive refusal: a container with the right name that BOSS did not
                # deploy. Removing it would be destroying a stranger's service.
                return {"ok": False, "removed": [],
                        "refused": [f"a container named {app} exists on {host} but is not "
                                    f"BOSS-managed (no boss.app label, and it does not mount "
                                    f"{remote}); refusing to remove it"]}

            steps = [f"docker rm -f {app_q} >/dev/null 2>&1 || true"]
            removed = [f"container {app}"] if exists else []
            reclaimed_kb = 0

            if not stop_only:
                # Only ever paths UNDER this app's directory, never the directory of another.
                steps.append(_rm_rf_cmd(f"{remote}/dist"))
                steps.append(_rm_rf_cmd(f"{remote}/dist.prev"))
                removed.append(f"{remote}/dist (+dist.prev)")
                reclaimed_kb = max(0, size_kb - data_kb)
                if include_data:
                    steps.append(_rm_rf_cmd(f"{remote}/data"))
                    steps.append(_rm_rf_cmd(remote))
                    removed.append(f"{remote} including data")
                    reclaimed_kb = size_kb

            res = _ssh(key, host, user, port, "; ".join(steps), timeout=120)
            after = _ssh(key, host, user, port,
                         "df -Pk / | tail -1 | awk '{print $4}'", timeout=20)
        finally:
            if ephemeral:
                _discard_key_file(ephemeral)

        return {
            "ok": res.returncode == 0,
            "app": app, "host": host, "stop_only": stop_only, "data_removed": include_data,
            "removed": removed, "refused": [],
            "reclaimed_kb": reclaimed_kb,
            "data_kept_kb": 0 if include_data else data_kb,
            "host_free_kb": int((after.stdout or "0").strip() or 0),
            "detail": (res.stderr or "").strip()[:300] or None,
        }

    # -- plan -------------------------------------------------------------------
    def _source_for(self, target: dict, settings: Settings, run_id: str,
                    ref: Optional[str] = None) -> Optional[dict]:
        """Where the build comes from when there is no code task run. ONE definition, used by
        both plan() and apply() — two would drift, which is how plan() kept demanding a run
        after apply() had stopped needing one."""
        if run_id:
            return None
        # A target that names its repository in full (owner/name) says where it lives — a
        # local project's `local_<project>/<name>` above all, which the install's GitHub owner
        # would turn into a GitHub repository (the deploy's clone then asked GitHub for it).
        full = str(target.get("repo") or "")
        owner_named, _, repo_named = full.partition("/") if "/" in full else ("", "", full)
        return {"owner": (owner_named or _resource(target, "repo_owner")
                          or getattr(settings, "target_github_owner", "")),
                "repo": repo_named or target.get("repo"), "ref": ref or "main",
                "project_id": target.get("project_id"),
                "app_entry": _app_entry(target)}

    def plan(self, engine, settings: Settings, target: dict, run_id: str,
             ref: Optional[str] = None) -> dict:
        """Read-only. An operator must be able to see what a promotion would do."""
        from .deploy_service import plan_ssh_deploy

        user, host, _ = _split_ref(target.get("target_ref", ""))
        plan = plan_ssh_deploy(engine, settings, run_id, host=host, user=user,
                               name=target.get("app_name"),
                               source=self._source_for(target, settings, run_id, ref))
        plan["connector"] = self.kind
        plan["domains"] = target.get("domains") or []
        return plan

    # -- apply ------------------------------------------------------------------
    def _ensure_port(self, engine, settings: Settings, target: dict,
                     connection=None) -> dict:
        """Keep a declared port and domain aligned without changing the host.

        The onboarding form says "blank = BOSS picks", and nothing did the picking: an undeclared
        port fell through to the 8080 default, which is occupied on the first real host and made
        `docker run` fail on external connectivity. A default is a guess about someone else's
        machine, and here it was a wrong one.

        Direct host bootstrap is disabled until Resource Plane can record its effects.
        """
        # Two separate obligations, and conflating them hid the second: a target may already
        # KNOW its port while its domain still fails to name it. Returning early on the first
        # left the stored domain pointing at the host's default port — which on a shared machine
        # is another service entirely, so the console linked to somebody else's app.
        chosen = _app_port(target, default=0)
        if not chosen:
            return target

        resources = [r for r in (target.get("required_resources") or [])
                     if not (isinstance(r, dict) and r.get("kind") == "app_port")]
        resources.append({"kind": "app_port", "name": str(chosen)})

        from ..db import begin

        with begin(engine) as c:
            c.execute(sql_text(
                "UPDATE deployment_targets SET required_resources = CAST(:r AS JSONB), "
                "updated_at = now() WHERE id = :i"),
                {"r": _json.dumps(resources), "i": target.get("id")})
            # Fill the domain when absent AND correct it when it names no port — see
            # domain_with_port for why an unported domain is dangerous rather than untidy.
            _u, host, _p = _split_ref(target.get("target_ref", ""))
            fixed = domain_with_port((target.get("domains") or [None])[0], host, chosen)
            if fixed:
                c.execute(sql_text(
                    "UPDATE deployment_targets SET domains = CAST(:d AS JSONB) WHERE id = :i"),
                    {"d": _json.dumps([fixed]), "i": target.get("id")})
                target = {**target, "domains": [fixed]}

        return {**target, "required_resources": resources}

    def apply(self, engine, settings: Settings, target: dict, run_id: str,
              plan: dict, ref: Optional[str] = None, *,
              governance: Optional[dict] = None,
              app_env: Optional[dict] = None) -> dict:
        """Place the artifact. Refuses if validate() is unhappy — a plan built on a broken
        target is not worth executing, and finding out mid-transfer is worse.

        `ref` is the commit the DEPLOYMENT asked for and outranks the code task's branch. The
        two disagree as soon as the PR merges, and deploying the branch while recording the ref
        made the console report a build that was not the one running.

        `governance` is the proof that this call IS the apply of an approved Resource Plane
        ChangeSet (services/governed_host_deploy.py): its run, ChangeSet, receipt dedupe key and
        the run's apply token. It is checked against the database before credentials or SSH
        are touched. Without it, Community refuses: an ungoverned host write has no approval,
        no reservation and no ResourceReceipt.
        """
        from .governed_host_deploy import check_governed, ungoverned_refusal

        if governance is not None:
            try:
                check_governed(engine, governance)
            except PermissionError as refused:
                return {"status": "blocked", "problems": [str(refused)]}
        else:
            return {"status": "blocked", "problems": [
                ungoverned_refusal("Direct SSH deployment")]}
        from ..db import begin

        with begin(engine) as c:
            problems = self.validate(target, settings, c)
        if problems:
            return {"status": "blocked", "problems": problems}
        if not _app_port(target, default=0):
            return {"status": "blocked", "problems": [
                "app_port is required before deployment; automatic host bootstrap is "
                "disabled until it has a Resource Plane ChangeSet and receipt"
            ]}

        # Resolved at the moment of use and handed straight to the deploy; never
        # stored, logged, or written into the run record.
        from .secret_backends import resolve_target_secret

        with begin(engine) as c:
            key_material = resolve_target_secret(c, target, "ssh_key", settings)

        from .deploy_service import deploy_ssh

        user, host, port = _split_ref(target.get("target_ref", ""))
        # No code task run? Build straight from the target's repo at `ref`. The target knows
        # its own repo and (optionally) which entrypoint is its app, which is exactly the
        # information a run would otherwise have carried.
        # Resolve a port BEFORE building: discovering "8080 is taken" after a clone and a
        # transfer wastes the whole build, which is the failure preflight exists to prevent.
        with begin_conn(engine) as _c:
            target = self._ensure_port(engine, settings, target, _c)

        source = self._source_for(target, settings, run_id, ref)
        # The target's own declaration, passed ALWAYS — not only when there is no run. See
        # deploy_ssh: reading it from `source` alone meant the ordinary case ignored it.
        result = deploy_ssh(engine, settings, run_id, host=host, user=user, ssh_port=port,
                            app_entry=_app_entry(target),
                            app_port=_app_port(target), name=target.get("app_name"), ref=ref,
                            key_material=key_material, source=source,
                            governance=governance, app_env=app_env)
        result["connector"] = self.kind
        return result

    # -- observe ----------------------------------------------------------------
    def _why_unreachable(self, target: dict, settings: Settings,
                         probed_url: str = "") -> str:
        """Is the app broken, or just unreachable? Ask the host.

        Same symptom, opposite fixes. `curl localhost:PORT` over SSH answers it in one round
        trip: serving locally means the firewall is dropping the port; not serving means the
        container is the problem. Best-effort — a diagnosis that fails must not turn a health
        verdict into an exception.

        FIRST, THOUGH: WAS IT THE SAME PORT?
        ------------------------------------
        This compared "the app answers on localhost:3020" against "the external check failed"
        and concluded a firewall was blocking 3020. The external check had probed 8000 — the
        stale port in the target's `domains` — so the two facts were about different ports and
        the inference was invalid. The port was not blocked: a sibling app on the same host
        answers on 3010 from outside.

        An operator was told four separate times to open a firewall rule that would have
        changed nothing, because this string is written into failure_reason and the agent then
        repeats it faithfully. A confident wrong diagnosis is worse than "unreachable": it
        sends somebody to work on the wrong machine.

        So the two ports are compared before the network is blamed. It is the cheapest check
        available and it is the one that was missing.
        """
        from .deploy_service import _app_name, _discard_key_file, _materialise_key, _ssh, \
            _ssh_key_file

        app_port = _app_port(target, default=0)
        if not app_port:
            return ""
        # The port that was actually asked, out of the URL that actually failed.
        probed_port = ""
        host_part = str(probed_url).split("//")[-1].split("/")[0]
        if ":" in host_part and host_part.rsplit(":", 1)[1].isdigit():
            probed_port = host_part.rsplit(":", 1)[1]
        if probed_port and probed_port != str(app_port):
            return (f"the check asked for port {probed_port} but this app is published on "
                    f"{app_port} — nothing is listening on {probed_port}, so it refused. This "
                    f"is a stale address on the target, not a firewall: the target's domain "
                    f"still names the port it was first given. Correct the target's domain to "
                    f"port {app_port} and redeploy.")
        user, host, port = _split_ref(target.get("target_ref", ""))
        app = _app_name(target.get("repo") or "", target.get("app_name"))
        ephemeral = None
        try:
            from ..db import get_engine
            from .secret_backends import resolve_target_secret

            # The target's OWN key when it has one; the platform key otherwise. observe() is
            # not handed a connection, so this opens its own — a diagnosis that cannot read the
            # credential would silently report "no container", which is a wrong answer, not a
            # missing one.
            material = None
            try:
                with begin_conn(get_engine(settings)) as c:
                    material = resolve_target_secret(c, target, "ssh_key", settings)
            except Exception:  # noqa: BLE001 — fall back to the platform key
                material = None
            key = ephemeral = _materialise_key(material) if material else _ssh_key_file(settings)
            res = _ssh(key, host, user, port,
                       f"curl -s -o /dev/null -m 5 -w '%{{http_code}}' "
                       f"http://127.0.0.1:{app_port}/ 2>/dev/null || echo 000; "
                       f"docker inspect -f '{{{{.State.Status}}}}' {shlex.quote(app)} "
                       f"2>/dev/null || echo no-container",
                       timeout=25)
        except Exception as exc:  # noqa: BLE001
            return f"(could not reach the host to diagnose: {type(exc).__name__})"
        finally:
            if ephemeral:
                _discard_key_file(ephemeral)

        lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
        local_code = lines[0] if lines else "000"
        state = lines[1] if len(lines) > 1 else "unknown"
        if local_code not in ("000", ""):
            pool = _publishable_ports(target)
            return (f"the app IS serving on the host (localhost:{app_port} returns "
                    f"{local_code}), so port {app_port} is being blocked before it reaches "
                    f"BOSS — a firewall or cloud security group, not the deployment."
                    + (f" This host publishes {_render_pool(pool)}." if pool else
                       " Declare publishable_ports on the target so BOSS picks a port that"
                       " is actually open."))
        if state == "no-container":
            return "no container is running for this app on the host."
        return (f"the container is {state} and localhost:{app_port} does not answer — the app "
                f"itself failed to start. Check the transfer step's log.")

    def observe(self, target: dict, settings: Settings) -> dict:
        """Ask the DESTINATION whether it is serving.

        Deliberately not derived from apply()'s exit status: a process that started is not a
        service that works, and a canary that trusts an exit code will promote a broken build.
        """
        checks = target.get("health_checks") or []
        domains = target.get("domains") or []
        declares_url = any(isinstance(c, dict) and str(c.get("url") or "").startswith(
            ("http://", "https://")) for c in checks)
        if not domains and not declares_url:
            return {"healthy": None, "reason": "no domain declared"}

        # NO CHECK IS NOT A PASS — IT IS A PORT TO KNOCK ON.
        #
        # A target with nothing declared used to return healthy=None and, from the sweep's point
        # of view, an unexplained blank. The socket is always available and always answers: it
        # needs no path, no status code and no cooperation from the app.
        if not checks:
            checks = [{"kind": "tcp"}]

        # The declared checks are resolved and asked by the ONE shared path every probe uses
        # (declared_health_probes / observe_declared), so this connector and the health sweep
        # can never disagree about which URL "healthy" means. `if not probed:` lives there.
        return observe_declared(
            {**target, "health_checks": checks},
            app_port=_app_port(target, default=0) or None,
            diagnose=lambda url: self._why_unreachable(target, settings, url))

    # -- rollback ---------------------------------------------------------------
    def rollback(self, engine, settings: Settings, target: dict, to: dict, *,
                 governance: Optional[dict] = None) -> dict:
        """Return to a point recorded BEFORE apply.

        Rollback points are never derived after the fact: when the change is what broke the
        system, anything computed from the current state is guesswork.

        A rollback writes the host too, so it runs only inside the governed apply whose
        release it is undoing (the same `governance` proof as apply()).
        """
        from ..db import begin
        from .governed_host_deploy import check_governed, ungoverned_refusal

        if governance is not None:
            try:
                check_governed(engine, governance)
            except PermissionError as refused:
                return {"status": "failed", "error": str(refused)}
        else:
            return {"status": "failed", "error": ungoverned_refusal("Direct SSH rollback")}
        from .deploy_service import (
            _app_name, _discard_key_file, _rollback_remote,
        )

        if not to or not to.get("remote"):
            return {"status": "unavailable",
                    "reason": "no rollback point was recorded before this deployment"}
        user, host, port = _split_ref(target.get("target_ref", ""))
        # Same credential apply() used. Rolling back with the global key while the target
        # is bound to a different one fails closed at best and authenticates as the wrong
        # principal at worst.
        ephemeral = None
        try:
            with begin(engine) as c:
                key, ephemeral = self._resolve_target_key(c, target, settings, actor="rollback")
            app = _app_name(target.get("repo") or "", target.get("app_name"))
            _rollback_remote(key, host, user, port, remote=to["remote"],
                             app=app, app_port=_app_port(target),
                             mode=str(to.get("mode") or "static"),
                             entry=str(to.get("entry") or ""))
            return {"status": "rolled_back", "to": to}
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:200]}
        finally:
            if ephemeral:
                _discard_key_file(ephemeral)


class LocalHostConnector:
    """Deploy and observe an app on BOSS's built-in `'this machine'` host without SSH or Docker.

    Uses `owned_process` and `settings.artifact_root / 'local-deploys'` so local-only
    installs (including containers without docker.sock) can deploy end-to-end under full
    Resource Plane governance (ChangeSet, BudgetReservation, Decision, ResourceReceipt).
    """

    kind = "local"

    def required_secrets(self) -> list[SecretRequirement]:
        return []

    def _local_base(self, settings: Settings) -> Path:
        return Path(settings.artifact_root) / "local-deploys"

    def _local_dir(self, target: dict, settings: Settings) -> Path:
        from .deploy_service import _app_name

        app = _app_name(target.get("repo") or "", target.get("app_name"))
        return self._local_base(settings) / app

    def _source_for(self, target: dict, settings: Settings, run_id: str,
                    ref: Optional[str] = None) -> Optional[dict]:
        return SSHContainerConnector()._source_for(target, settings, run_id, ref)

    def _resolve_source(self, engine, target: dict, settings: Settings, run_id: str,
                        ref: Optional[str] = None) -> Optional[dict]:
        source = self._source_for(target, settings, run_id, ref)
        if not source:
            return None
        from ..db import begin
        from . import local_repo as _local_repo
        from .local_projects import local_binding

        project_id = str(source.get("project_id") or target.get("project_id") or "")
        repo_raw = str(target.get("repo") or "")
        if project_id and "/" not in repo_raw and not _resource(target, "repo_owner"):
            repo_name = str(source.get("repo") or repo_raw)
            local_owner = _local_repo.owner_for(project_id)
            if repo_name and _local_repo.exists(local_owner, repo_name, settings):
                source = {**source, "owner": local_owner}
            else:
                try:
                    with begin(engine) as c:
                        bound = local_binding(c, project_id)
                    if bound and (not repo_name or bound.get("name") == repo_name):
                        source = {**source, "owner": bound["owner"],
                                  "repo": repo_name or bound["name"]}
                except Exception:  # noqa: BLE001 — fallback to configured source
                    pass
        return source

    def _ensure_port(self, engine, settings: Settings, target: dict,
                     connection=None) -> dict:
        return SSHContainerConnector()._ensure_port(engine, settings, target, connection)

    def validate(self, target: dict, settings: Settings, connection=None) -> list[str]:
        from .deployment_fleet import this_machine_names

        problems: list[str] = []
        _user, host, _port = _split_ref(target.get("target_ref", ""))
        if not host:
            domains = target.get("domains") or []
            if domains:
                host = str(domains[0]).split(":")[0]
        allowed = this_machine_names()
        if not host or host.lower() not in allowed:
            problems.append(f"local target host {host!r} does not refer to this machine")
        if not (target.get("domains") or []):
            problems.append("target has no domain, so health cannot be observed")
        if not (target.get("health_checks") or []):
            problems.append("target declares no health_checks; observe() would have no verdict")
        if not _app_port(target, default=0):
            problems.append("target has no app_port configured")
        base = self._local_base(settings)
        try:
            base.mkdir(parents=True, exist_ok=True)
            if not os.access(base, os.W_OK):
                problems.append(f"local deploy directory {base} is not writable")
        except OSError as exc:
            problems.append(f"cannot prepare local deploy directory {base}: {exc}")
        return problems

    def bootstrap(self, target: dict, settings: Settings, connection=None) -> dict[str, Any]:
        app_dir = self._local_dir(target, settings)
        data_dir = app_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        chosen = _app_port(target, default=0) or None
        if not chosen and connection is not None:
            from .deployment_fleet import _first_free_port

            chosen = _first_free_port(connection, "127.0.0.1", start=8000, end=8999)
        return {"ok": True, "problems": [], "changed": [f"ensured {data_dir}"],
                "app_dir": str(app_dir), "suggested_port": chosen, "ports_in_use": []}

    def destroy(self, target: dict, settings: Settings, connection=None, *,
                include_data: bool = False, stop_only: bool = False) -> dict[str, Any]:
        from . import owned_process
        from .deploy_service import _app_name

        app = _app_name(target.get("repo") or "", target.get("app_name"))
        local_dir = self._local_dir(target, settings)
        owner_id = f"local-deploy:{target.get('id') or app}"
        ended = owned_process.terminate_owner(owner_id, reason="destroy", grace=2.0)
        removed: list[str] = []
        if ended.get("ended"):
            removed.append(f"process {owner_id}")
        if not stop_only:
            for sub in ("dist", "dist.prev"):
                p = local_dir / sub
                if p.exists():
                    shutil.rmtree(p, ignore_errors=True)
                    removed.append(str(p))
            if include_data and local_dir.exists():
                shutil.rmtree(local_dir, ignore_errors=True)
                removed.append(f"{local_dir} including data")
        return {"ok": True, "app": app, "host": "127.0.0.1", "stop_only": stop_only,
                "data_removed": include_data, "removed": removed, "refused": []}

    def plan(self, engine, settings: Settings, target: dict, run_id: str,
             ref: Optional[str] = None) -> dict:
        from ..db import begin
        from .code_task_service import load_code_task_run
        from .deploy_service import _app_name

        source = self._resolve_source(engine, target, settings, run_id, ref)
        if source:
            owner = source.get("owner") or settings.target_github_owner
            repo = source.get("repo") or settings.target_github_repo
            branch = source.get("ref") or "main"
        else:
            with begin(engine) as c:
                run = load_code_task_run(c, run_id)
            if run is None:
                raise ValueError(f"code task run not found: {run_id}")
            spec = run.get("spec") or {}
            owner = spec.get("owner") or settings.target_github_owner
            repo = spec.get("repo") or settings.target_github_repo
            fctx = run.get("finalize_ctx") or {}
            branch = fctx.get("work_branch") or f"boss/code/{fctx.get('root_run_id') or run_id}"
        app = _app_name(repo, target.get("app_name"))
        port = _app_port(target, default=8000)
        local_dir = self._local_dir(target, settings)
        return {
            "run_id": run_id,
            "app": app,
            "repo": f"{owner}/{repo}",
            "branch": branch,
            "strategy": "local-process — owned_process serving directly on 127.0.0.1 (no SSH/Docker)",
            "target": {"host": "127.0.0.1", "user": "local", "ssh_port": 0, "app_port": port,
                       "url": f"http://127.0.0.1:{port}/"},
            "steps": [
                {"n": 1, "step": "build", "where": "this machine",
                 "cmd": f"build/prepare {owner}/{repo}@{branch}"},
                {"n": 2, "step": "stage", "where": str(local_dir),
                 "cmd": f"stage {local_dir}/dist (previous -> dist.prev)"},
                {"n": 3, "step": "launch", "where": "this machine (owned_process)",
                 "cmd": f"start app on 127.0.0.1:{port}"},
                {"n": 4, "step": "health check", "where": "this machine",
                 "cmd": f"probe http://127.0.0.1:{port}/"},
            ],
            "rollback": {
                "when": "health check fails",
                "how": "restore dist.prev and restart previous process",
                "cmd": f"restore {local_dir}/dist.prev",
            },
            "connector": self.kind,
            "domains": target.get("domains") or [],
            "mode": "dry_run",
        }

    def _start_local_process(self, *, owner_id: str, project_id: Optional[str],
                             dist_dir: Path, data_dir: Path, log_path: Path,
                             mode: str, entry: str, app_port: int,
                             app_env: Optional[dict[str, str]] = None) -> subprocess.Popen:
        from . import owned_process
        from .preview_service import app_environment

        env = app_environment(dist_dir, app_port, app_env)
        env.update({"HOST": "127.0.0.1", "DATA_DIR": str(data_dir),
                    "PYTHONDONTWRITEBYTECODE": "1"})
        py_bin_dir = str(Path(sys.executable).parent)
        cur_path = env.get("PATH") or os.defpath
        if py_bin_dir not in cur_path.split(os.pathsep):
            env["PATH"] = f"{py_bin_dir}{os.pathsep}{cur_path}"

        if mode == "static":
            argv: list[str] = [sys.executable, "-m", "http.server", str(app_port),
                               "--bind", "127.0.0.1", "--directory", str(dist_dir)]
        elif mode == "py":
            argv = ["sh", "-lc", entry]
        elif mode == "node":
            argv = ["sh", "-lc",
                    "if [ ! -d node_modules ]; then "
                    "(npm ci --omit=dev --no-audit --no-fund 2>/dev/null "
                    "|| npm install --omit=dev --no-audit --no-fund); fi && npm start"]
        elif mode == "java":
            argv = ["sh", "-lc",
                    f"exec java -Dserver.port={int(app_port)} -jar {shlex.quote(str(dist_dir / 'app.jar'))}"]
        else:
            argv = [sys.executable, "-m", "http.server", str(app_port),
                    "--bind", "127.0.0.1", "--directory", str(dist_dir)]

        log_path.parent.mkdir(parents=True, exist_ok=True)
        logf = os.fdopen(
            os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
        )
        try:
            return owned_process.popen(
                argv, cwd=str(dist_dir), env=env, stdout=logf,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                owner=owned_process.Owner("deploy", owner_id, project_id),
                resource="process_group",
            )
        finally:
            logf.close()

    def apply(self, engine, settings: Settings, target: dict, run_id: str,
              plan: dict, ref: Optional[str] = None, *,
              governance: Optional[dict] = None,
              app_env: Optional[dict] = None) -> dict:
        from ..db import begin
        from . import local_repo as _local_repo
        from . import owned_process
        from .code_task_service import load_code_task_run
        from .core import emit_event
        from .deploy_service import (
            _app_name, _build_dist, _resolve_repo_branch, _app_env_text,
        )
        from .github_connections import github_access_for
        from .governed_host_deploy import check_governed, ungoverned_refusal
        from .preview_service import lineage_impl_files

        if governance is not None:
            try:
                check_governed(engine, governance)
            except PermissionError as refused:
                return {"status": "blocked", "problems": [str(refused)]}
        else:
            return {"status": "blocked", "problems": [
                ungoverned_refusal("Local host deployment")]}

        with begin(engine) as c:
            problems = self.validate(target, settings, c)
        if problems:
            return {"status": "blocked", "problems": problems}

        target = self._ensure_port(engine, settings, target)
        app_port = _app_port(target, default=0)
        if not app_port:
            return {"status": "blocked", "problems": ["app_port is required before deployment"]}

        run = None
        source = self._resolve_source(engine, target, settings, run_id, ref)
        if source:
            owner = source.get("owner") or settings.target_github_owner
            repo = source.get("repo") or settings.target_github_repo
            branch = source.get("ref") or "main"
            project_id = source.get("project_id") or target.get("project_id") or ""
        else:
            with begin(engine) as c:
                run = load_code_task_run(c, run_id)
            if run is None:
                raise ValueError(f"code task run not found: {run_id}")
            owner, repo, branch = _resolve_repo_branch(run, settings)
            project_id = run["project_id"]

        app = _app_name(repo, target.get("app_name"))
        entry_hint = _app_entry(target) or (source or {}).get("app_entry")
        changed = lineage_impl_files(engine, run) if run is not None else None
        if entry_hint:
            e = str(entry_hint).strip().rstrip("/") or "."
            hint = [e, f"{e}/index.html" if e != "." else "index.html"]
            changed = hint + [c for c in (changed or []) if c not in hint]

        tok, web_base = "", ""
        if not _local_repo.is_local_owner(owner):
            from ..identity import github_urls as _gu

            with begin(engine) as c:
                tok, _api = github_access_for(c, settings, project_id, owner, repo)
            web_base = _gu.web_base_for(_api)

        work: Optional[Path] = None
        local_dir = self._local_dir(target, settings)
        dist_dir = local_dir / "dist"
        prev_dir = local_dir / "dist.prev"
        data_dir = local_dir / "data"
        boss_dir = local_dir / ".boss"
        owner_id = f"local-deploy:{target.get('id') or app}"
        host = _split_ref(target.get("target_ref", ""))[1] or "127.0.0.1"
        prev_meta: Optional[dict[str, Any]] = None
        try:
            work, mode, entry, sha = _build_dist(
                settings, owner, repo, branch, token=tok, web_base=web_base,
                changed=changed, ref=ref)
            deployed_sha = sha or ref or branch
            data_dir.mkdir(parents=True, exist_ok=True)
            boss_dir.mkdir(parents=True, exist_ok=True)
            if (boss_dir / "launch.json").is_file():
                try:
                    prev_meta = _json.loads((boss_dir / "launch.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    prev_meta = None
            if dist_dir.exists():
                shutil.rmtree(prev_dir, ignore_errors=True)
                shutil.copytree(dist_dir, prev_dir)
            shutil.rmtree(dist_dir, ignore_errors=True)
            shutil.copytree(work / "dist", dist_dir)
            if app_env:
                env_file = boss_dir / "app.env"
                env_file.write_text(_app_env_text(app_env), encoding="utf-8")
                os.chmod(env_file, 0o600)
            (boss_dir / "launch.json").write_text(
                _json.dumps({"mode": mode, "entry": entry, "app_port": app_port}),
                encoding="utf-8",
            )
            owned_process.terminate_owner(owner_id, reason="redeploy", grace=2.0)
            log_path = boss_dir / "app.log"
            proc = self._start_local_process(
                owner_id=owner_id, project_id=project_id,
                dist_dir=dist_dir, data_dir=data_dir, log_path=log_path,
                mode=mode, entry=entry, app_port=app_port, app_env=app_env,
            )
            deadline = time.monotonic() + 30.0
            healthy = False
            last_health: dict[str, Any] = {}
            while True:
                last_health = self.observe(target, settings)
                if last_health.get("healthy") is True:
                    healthy = True
                    break
                if proc.poll() is not None or time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
            if not healthy:
                owned_process.terminate_owner(owner_id, reason="health_failed", grace=2.0)
                tail = ""
                if log_path.is_file():
                    tail = log_path.read_text(errors="ignore")[-400:]
                if prev_dir.exists():
                    shutil.rmtree(dist_dir, ignore_errors=True)
                    shutil.copytree(prev_dir, dist_dir)
                    if prev_meta:
                        self._start_local_process(
                            owner_id=owner_id, project_id=project_id,
                            dist_dir=dist_dir, data_dir=data_dir, log_path=log_path,
                            mode=str(prev_meta.get("mode") or "static"),
                            entry=str(prev_meta.get("entry") or ""),
                            app_port=int(prev_meta.get("app_port") or app_port),
                            app_env=app_env,
                        )
                with begin(engine) as c:
                    emit_event(c, project_id, "deploy.rolled_back", "boss",
                               "deployment_target", str(target.get("id") or app),
                               {"app": app, "host": host, "health": last_health})
                return {
                    "status": "rolled_back", "connector": self.kind, "app": app, "host": host,
                    "detail": (f"health check failed on 127.0.0.1:{app_port}; rolled back. "
                               + (tail or "")).strip()[:400],
                }
            url = f"http://{host}:{app_port}/"
            with begin(engine) as c:
                emit_event(c, project_id, "deploy.succeeded", "boss",
                           "deployment_target", str(target.get("id") or app),
                           {"app": app, "host": host, "url": url, "connector": self.kind})
            return {
                "status": "deployed",
                "connector": self.kind,
                "app": app,
                "host": host,
                "url": url,
                "provider_ref": f"local://{host}:{app_port}/{app}",
                "resource_type": "local_host.app",
                "deployed_sha": deployed_sha,
                "owner_id": owner_id,
                "pid": proc.pid,
                "rollback_point": {
                    "local_dir": str(local_dir), "mode": mode, "entry": entry,
                    "app_port": app_port, "owner_id": owner_id,
                    "project_id": project_id, "prev_meta": prev_meta,
                },
            }
        finally:
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)

    def _why_unreachable(self, target: dict, settings: Settings, probed_url: str = "") -> str:
        from . import owned_process

        app_port = _app_port(target, default=0)
        local_dir = self._local_dir(target, settings)
        owner_id = f"local-deploy:{target.get('id') or ''}"
        live = owner_id in owned_process.live_owner_ids("deploy")
        if not live:
            log_path = local_dir / ".boss" / "app.log"
            tail = log_path.read_text(errors="ignore")[-200:] if log_path.is_file() else ""
            return f"no local process is running for {target.get('app_name') or 'this app'} on port {app_port}. {tail}".strip()
        return f"local process is running for {target.get('app_name') or 'this app'} but {probed_url or f'127.0.0.1:{app_port}'} did not answer as expected"

    def observe(self, target: dict, settings: Settings) -> dict:
        checks = target.get("health_checks") or []
        domains = target.get("domains") or []
        declares_url = any(isinstance(c, dict) and str(c.get("url") or "").startswith(
            ("http://", "https://")) for c in checks)
        if not domains and not declares_url:
            return {"healthy": None, "reason": "no domain declared"}
        if not checks:
            checks = [{"kind": "tcp"}]
        return observe_declared(
            {**target, "health_checks": checks},
            app_port=_app_port(target, default=0) or None,
            diagnose=lambda url: self._why_unreachable(target, settings, url),
        )

    def rollback(self, engine, settings: Settings, target: dict, to: dict, *,
                 governance: Optional[dict] = None) -> dict:
        from . import owned_process
        from .governed_host_deploy import check_governed, ungoverned_refusal

        if governance is not None:
            try:
                check_governed(engine, governance)
            except PermissionError as refused:
                return {"status": "failed", "error": str(refused)}
        else:
            return {"status": "failed", "error": ungoverned_refusal("Local host rollback")}

        local_dir = Path(str((to or {}).get("local_dir") or self._local_dir(target, settings)))
        dist_dir = local_dir / "dist"
        prev_dir = local_dir / "dist.prev"
        if not prev_dir.exists():
            return {"status": "unavailable",
                    "reason": "no previous local release was staged before this deployment"}
        owner_id = str((to or {}).get("owner_id") or f"local-deploy:{target.get('id')}")
        owned_process.terminate_owner(owner_id, reason="rollback", grace=2.0)
        shutil.rmtree(dist_dir, ignore_errors=True)
        shutil.copytree(prev_dir, dist_dir)
        meta = (to or {}).get("prev_meta") or to or {}
        self._start_local_process(
            owner_id=owner_id,
            project_id=(to or {}).get("project_id") or target.get("project_id"),
            dist_dir=dist_dir,
            data_dir=local_dir / "data",
            log_path=local_dir / ".boss" / "app.log",
            mode=str(meta.get("mode") or "static"),
            entry=str(meta.get("entry") or ""),
            app_port=int(meta.get("app_port") or _app_port(target, default=8000)),
        )
        return {"status": "rolled_back", "to": to}


# The registry. `target_kind` selects an implementation; adding a connector is a registry
# entry, never a branch in the pipeline.
_CONNECTORS: dict[str, DeploymentConnector] = {
    "ssh": SSHContainerConnector(),
    "container": SSHContainerConnector(),
    "local": LocalHostConnector(),
}


def connector_for(target: dict) -> Optional[DeploymentConnector]:
    kind = str(target.get("target_kind") or "").lower().replace("-", "_")
    return _CONNECTORS.get(kind)


def supported_kinds() -> list[str]:
    return sorted(_CONNECTORS)


def preflight(target: dict, settings: Settings, connection=None) -> dict[str, Any]:
    """Is this target deployable right now? Cheap, read-only, and safe to call from a console.

    Returns `ready` plus the concrete list of what is missing — an operator should never have
    to run a deployment to discover a credential is absent.
    """
    conn = connector_for(target)
    if conn is None:
        return {"ready": False,
                "problems": [f"no connector for target_kind "
                             f"{target.get('target_kind')!r}; have {supported_kinds()}"]}
    problems = conn.validate(target, settings, connection)
    return {"ready": not problems, "problems": problems, "connector": conn.kind,
            "required_secrets": conn.required_secrets()}
