"""Health skills: the skill kind ``health_model`` (DESIGN §6.2; BUILD decision 9).

A health skill is the customer's own definition of "healthy" for some services, plus the
context Vigil's validator and root-cause agents investigate with. It is a BOSS SKILL: a row in
``skill_definitions`` of the org's Operations project, versioned by ``skill_versions``, changed
only through a diff a person approves (``change_consent``), given to the Vigil roles through
``role_skills``, and read by those agents as a playbook. Its kind is declared in its content:
the skill's body is a short heading and ONE fenced YAML document whose ``kind`` is
``health_model`` (so every skill surface — the Skills page, versions, diffs, sources, grants —
works unchanged, and ``is_health_model`` tells the kind apart).

THE SCHEMA (``schema: vigil.health_model/v1``)::

    kind: health_model
    schema: vigil.health_model/v1
    name: checkout-fleet                 # required
    description: What this model is for.
    services: [checkout-api, payments-db]   # or "*"
    planes: {data-plane-request-rate: data, control-plane-5xx-ratio: control}
    slis:                                # component -> the signal (and optional query) it reads
      availability: {signal: data-plane-availability, source: request}   # request|probe|time
      latency: {signal: data-plane-p99-latency}
      errors: {signal: data-plane-5xx-ratio}
    targets: {availability: 0.995, error_slo: 0.99, latency_share: 0.95,
              latency: {data-plane-p99-latency: 0.5}}
    weights: {availability: 0.5, latency: 0.2, errors: 0.15, saturation: 0.1, anomaly: 0.05}
    grades: {healthy: 90, watch: 75, at_risk: 60}
    availability_cap: 69
    outage: {rule: "5xx above 1% for 5 minutes", errors_above: 0.01, for_minutes: 5}
    maintenance: [{start: 2026-12-06T02:00:00Z, end: 2026-12-06T04:00:00Z, every: week,
                   title: Saturday patching, services: [payments-db], regions: [na-east-1]}]
    depends_on: {checkout-api: [payments-db, auth-api]}
    exclude_signals: [memory-working-set]
    investigate:
      repos:    [{service: checkout-api, repo: example/checkout, paths: [services/checkout/],
                  project: <the BOSS project that builds it, for "Create fix">}]
      logs:     [{service: checkout-api, source: <telemetry source id>, query: '{app="checkout"}'}]
      hosts:    [{name: checkout-pods, service: checkout-api, mcp_server: k8s-readonly},
                 {name: edge-01, host_id: <host registry id>},
                 {name: prod, kubectl_context: prod-eu, secret_ref: sr_...}]
      runbooks: [{service: checkout-api, title: Checkout 5xx, url: https://...}]
      owners:   [{service: checkout-api, team: Payments, oncall: payments-primary,
                  channel: "#payments-oncall"}]
      tickets:  {services: {checkout-api: {components: [Checkout], labels: [checkout],
                                           ci: [checkout-prod], keywords: [payment page]}},
                 regions: {eu-central-1: [frankfurt, eu central]}}
      alternates: {data-plane-5xx-ratio: 'sum(rate(lb_5xx_total[5m])) / ...'}

NO CREDENTIALS, EVER. Hosts are references (an MCP server name, a host-registry id, a kubectl
context with a ``secret_ref``). A literal secret anywhere in the skill, or a secret-looking key
with a literal value, refuses the skill.

THREE WAYS IN, ONE WAY TO GO LIVE (``propose``): drafted WITH a BOSS agent (``draft_with_boss``:
the ``vigil-skill-author`` agent inspects the org's dashboards, metrics, repos and logs through
the MCP servers it holds and writes the YAML), imported from a FILE (``import_text``), or
sourced from a REPOSITORY through the existing ``skill_sources`` (``from_repo``: a markdown file
holding the YAML fence). Whatever the origin, the skill-author agent normalises it, BOSS
validates it (schema, no secrets, and against LIVE data: every SLI returns data and every target
is plausible against the last 4 weeks, ``validate_live``), and it is proposed as a diff. Nothing
goes live until a person approves; each approval is a new version.

TASKS reference skills by key and optionally version (``health_model: {standard: true, skills:
[{skill_key: health_checkout, version: 3}]}``); a run resolves each to its content at scope time
and the report records the versions it used. A plain dict is still accepted (tests).
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping, Optional, Sequence

import yaml

KIND = "health_model"
SCHEMA = "vigil.health_model/v1"
KEY_PREFIX = "health_"
LIVE_WEEKS = 4
#: Hours are sampled every 3 h: enough to judge a target, cheap on a 4-week window.
LIVE_STEP_S = 3 * 3600
#: An SLI whose target was met in fewer hours than this, over the last 4 weeks, is implausible.
MET_MIN = 0.5
#: The whole live check ends within this many seconds (#549 re-test P-4: a 4-week read of a slow
#: source hung an API worker until it was recycled). Every query it did not finish in time is a
#: check that says so; nothing waits past it. Well under the proxy's request timeout.
LIVE_DEADLINE_S = 20.0
#: Each SQL read a database-backed source makes for the live check is cut off at this.
LIVE_STATEMENT_MS = 15_000

_FENCE = re.compile(r"```ya?ml[^\n]*\n(.*?)```", re.S)
_SECRET_KEY = re.compile(r"(pass(word|wd)?|secret|token|api[_-]?key|private[_-]?key|"
                         r"credential|bearer|auth(orization)?)$", re.I)
_REF = re.compile(r"^(sr|sref|vault|secretref)[_:][A-Za-z0-9_./:-]{3,}$")
_TOP = {"kind", "schema", "name", "description", "version", "services", "planes", "slis",
        "targets", "weights", "grades", "availability_cap", "outage", "maintenance",
        "depends_on", "exclude_signals", "investigate"}
_INVESTIGATE = {"repos", "logs", "hosts", "runbooks", "owners", "tickets", "alternates"}
_HOST_KEYS = {"name", "service", "kind", "mcp_server", "host_id", "kubectl_context",
              "secret_ref", "notes"}


class SkillError(ValueError):
    def __init__(self, message: str, status: int = 422, problems: Sequence[str] = ()):
        super().__init__(message)
        self.status = status
        self.problems = list(problems) or [message]


# ── text <-> document ─────────────────────────────────────────────────────────────────────────

#: Bounds on a health-skill document, checked on the YAML EVENTS before anything is built or
#: walked: an alias "bomb" (a few hundred bytes that expand to billions of nodes) never expands.
MAX_TEXT_BYTES = 200_000
MAX_NODES = 20_000
MAX_DEPTH = 24


class _NoAliasLoader(yaml.SafeLoader):
    """SafeLoader that refuses anchors and aliases (a health skill never needs them) and caps
    the number of nodes and the nesting depth while composing."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._nodes = 0
        self._depth = 0

    def compose_node(self, parent: Any, index: Any) -> Any:  # noqa: D401
        event = self.peek_event()
        if isinstance(event, yaml.AliasEvent):
            raise SkillError("the health skill uses a YAML alias (*name); aliases and anchors "
                             "are not allowed")
        if getattr(event, "anchor", None):
            raise SkillError("the health skill uses a YAML anchor (&name); aliases and anchors "
                             "are not allowed")
        self._nodes += 1
        if self._nodes > MAX_NODES:
            raise SkillError(f"the health skill has more than {MAX_NODES:,} YAML nodes")
        self._depth += 1
        try:
            if self._depth > MAX_DEPTH:
                raise SkillError(f"the health skill nests deeper than {MAX_DEPTH} levels")
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def load_yaml(body: str) -> Any:
    """``yaml.safe_load`` without anchors/aliases and within the node and depth caps."""
    if len(body.encode("utf-8", "ignore")) > MAX_TEXT_BYTES:
        raise SkillError(f"the health skill is larger than {MAX_TEXT_BYTES // 1000} KB")
    loader = _NoAliasLoader(body)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def parse(text: str) -> dict[str, Any]:
    """The health-model document in ``text``: a YAML file, or markdown holding one YAML fence."""
    raw = str(text or "")
    m = _FENCE.search(raw)
    body = m.group(1) if m else raw
    try:
        doc = load_yaml(body)
    except yaml.YAMLError as error:
        raise SkillError(f"the health skill is not valid YAML: {str(error)[:200]}") from None
    if not isinstance(doc, dict):
        raise SkillError("the health skill must be a YAML mapping (kind: health_model, ...)")
    return doc


def is_health_model(knowledge: str) -> bool:
    m = _FENCE.search(str(knowledge or ""))
    if not m:
        return False
    return bool(re.search(r"(?m)^kind:\s*health_model\s*$", m.group(1)))


def dump(doc: Mapping[str, Any]) -> str:
    """Canonical YAML: the schema's key order, nothing else."""
    order = ["kind", "schema", "name", "description", "services", "planes", "slis", "targets",
             "weights", "grades", "availability_cap", "outage", "maintenance", "depends_on",
             "exclude_signals", "investigate"]
    ordered = {k: doc[k] for k in order if k in doc and doc[k] not in (None, {}, [])}
    return yaml.safe_dump(ordered, sort_keys=False, default_flow_style=False, width=100,
                          allow_unicode=True)


def knowledge_of(doc: Mapping[str, Any]) -> str:
    """The skill body: a heading, one line, and the YAML fence."""
    desc = str(doc.get("description") or "Operation Vigil health model.").strip().splitlines()[0]
    return f"# Health model: {doc['name']}\n\n{desc}\n\n```yaml\n{dump(doc)}```\n"


def skill_key_for(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")
    return (KEY_PREFIX + slug)[:48] if slug else ""


def normalise(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Defaults filled, aliases folded (``dependencies`` -> ``depends_on``), version dropped (the
    version is BOSS's, not the file's)."""
    out = {k: v for k, v in dict(doc).items() if k != "version"}
    out["kind"] = KIND
    out["schema"] = SCHEMA
    if "dependencies" in out and "depends_on" not in out:
        out["depends_on"] = out.pop("dependencies")
    out.pop("dependencies", None)
    out.setdefault("services", "*")
    if isinstance(out.get("name"), str):
        out["name"] = out["name"].strip()
    return out


# ── validation ────────────────────────────────────────────────────────────────────────────────

#: Words that make a key a credential's name (matched on the key's words, so a service called
#: "auth-api" is not one): aws_secret_access_key, db_passphrase, pwd, client_secret, api-key ...
_SECRET_WORDS = frozenset({"password", "passwd", "passphrase", "pwd", "pass", "secret",
                           "token", "apikey", "credential", "credentials", "bearer",
                           "authorization", "privatekey", "accesskey", "secretkey", "cookie",
                           "webhook", "dsn", "connectionstring"})
_JOINED = re.compile(r"api[_-]?key|access[_-]?key|private[_-]?key|secret[_-]?key|client[_-]?"
                     r"secret|connection[_-]?string|webhook[_-]?url", re.I)
#: Credential shapes in free text, beyond services.redaction's.
_TEXT_SECRETS = (
    re.compile(r"(?i)\b(password|passwd|passphrase|pwd|pass|secret|token|api[_-]?key)\b\s*"
               r"(?:is\s+|[:=]\s*)['\"]?[^\s'\"]{4,}"),
    re.compile(r"https://hooks\.slack\.com/(services|workflows|triggers)/\S+", re.I),
    re.compile(r"https://[a-z0-9.-]*\.(?:webhook\.office\.com|discord(?:app)?\.com/api/webhooks)"
               r"/\S+", re.I),
    re.compile(r"[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@", re.I),          # user:pass@ in a URL
    re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"),                            # AWS access key id
    re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}\b"),                        # Slack token
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
_TOKENISH = re.compile(r"[A-Za-z0-9+/_=-]{24,}")


def _key_words(key: str) -> set[str]:
    parts = re.split(r"[^a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", str(key)).lower())
    words = {p for p in parts if p}
    joined = "".join(parts)
    return words | ({"apikey"} if "apikey" in joined else set())


def is_secret_key(key: Any) -> bool:
    k = str(key)
    return bool(_key_words(k) & _SECRET_WORDS) or bool(_JOINED.search(k))


def _entropy(token: str) -> float:
    from collections import Counter
    import math as _m

    n = len(token)
    return -sum(c / n * _m.log2(c / n) for c in Counter(token).values())


def high_entropy(text: str) -> bool:
    """A long token of mixed letters and digits with high entropy: an API key's shape. Hex
    commit/ids under 40 characters and ordinary words never qualify."""
    for tok in _TOKENISH.findall(str(text or "")):
        if "/" in tok and tok.count("/") > 1:
            continue                       # a path, not a key
        has_digit = any(ch.isdigit() for ch in tok)
        has_upper = any(ch.isupper() for ch in tok)
        has_lower = any(ch.islower() for ch in tok)
        if has_digit and has_lower and (has_upper or len(tok) >= 40) and _entropy(tok) >= 4.0:
            return True
    return False


def text_secret(text: str) -> bool:
    from ..services.redaction import redact_secrets

    t = str(text or "")
    return (redact_secrets(t) != t or any(p.search(t) for p in _TEXT_SECRETS)
            or high_entropy(t))


def secret_problems(doc: Any, path: str = "") -> list[str]:
    """Literal credentials anywhere in the document: a credential-named key with a literal
    value, a ``secret_ref`` that is not a vault reference, and free text holding a credential
    (known token shapes, passwords in prose, webhook URLs, user:pass@ URLs, high-entropy keys)."""
    out: list[str] = []
    if isinstance(doc, Mapping):
        for k, v in doc.items():
            here = f"{path}.{k}" if path else str(k)
            scalar = isinstance(v, (str, int, float)) and not isinstance(v, bool)
            if str(k) == "secret_ref":
                if scalar and not _REF.match(str(v)):
                    out.append(f"{here}: must be a vault reference (sr_...), never the secret")
                continue
            if scalar and is_secret_key(k) and not _REF.match(str(v)):
                out.append(f"{here}: a credential cannot be written in a skill; name a vault "
                           "reference (secret_ref: sr_...) or a connection instead")
                continue
            out += secret_problems(v, here)
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            out += secret_problems(v, f"{path}[{i}]")
    elif isinstance(doc, str) and text_secret(doc):
        out.append(f"{path}: looks like a credential; a skill holds references only")
    return out


def _listed(value: Any, where: str, shape: str, p: list[str]) -> list[Any]:
    """``value`` as a list to check item by item; any other shape is a problem, not a crash."""
    if value in (None, "", {}, []):
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    p.append(f"{where}: a list of {shape}, not {type(value).__name__}")
    return []


def validate(doc: Any) -> list[str]:
    """Every problem with a (normalised) health-skill document; empty when it can go live.

    TOTAL (#549 re-test P-2): whatever shape a document has (an agent's draft is untrusted),
    the answer is a list of problems naming the field and the shape it needs — never an
    exception, which used to leave a job retrying its finish forever."""
    if not isinstance(doc, Mapping):
        return [f"the health skill must be an object (kind: health_model, name, ...), not "
                f"{type(doc).__name__}"]
    try:
        return _validate(doc)
    except Exception as error:  # noqa: BLE001 — the last guard: a refusal, never a crash
        return [f"the health skill could not be read ({type(error).__name__}); check every "
                "field has the shape the health_model schema gives it"]


def _validate(doc: Mapping[str, Any]) -> list[str]:
    from .health_schema import validate_skill

    p: list[str] = []
    if doc.get("kind") != KIND:
        p.append("kind: must be health_model")
    if doc.get("schema") not in (None, SCHEMA):
        p.append(f"schema: {SCHEMA}")
    if not isinstance(doc.get("name"), str) or not skill_key_for(doc.get("name") or ""):
        p.append("name: required (letters, digits, spaces, - or _)")
    extra = set(map(str, doc)) - _TOP
    if extra:
        p.append(f"unknown fields {sorted(extra)} (see the health_model schema)")
    p += validate_skill(to_model(doc))
    planes = doc.get("planes") or {}
    if not isinstance(planes, Mapping) or any(not isinstance(v, str) or v not in (
            "control", "data") for v in planes.values()):
        p.append("planes: signal -> control | data")
    dep = doc.get("depends_on") or {}
    if not isinstance(dep, Mapping) or not all(
            isinstance(v, list) and all(isinstance(x, str) for x in v) for v in dep.values()):
        p.append("depends_on: service -> [services it depends on]")
    out = doc.get("outage")
    if out is not None and not isinstance(out, Mapping):
        p.append("outage: {rule, errors_above?, for_minutes?}")
    for i, w in enumerate(_listed(doc.get("maintenance"), "maintenance", "windows", p)):
        from .changes import _ts

        if not isinstance(w, Mapping) or _ts(w.get("start")) is None or _ts(w.get("end")) is None \
                or (_ts(w.get("end")) or 0) <= (_ts(w.get("start")) or 0) \
                or w.get("every") not in (None, "day", "week"):
            p.append(f"maintenance[{i}]: start and end (ISO time), end after start, optional "
                     "every (day | week), title, services, regions")
    inv = doc.get("investigate") or {}
    if not isinstance(inv, Mapping):
        p.append("investigate: an object")
        inv = {}
    if set(map(str, inv)) - _INVESTIGATE:
        p.append(f"investigate: unknown fields {sorted(set(map(str, inv)) - _INVESTIGATE)}")
    for i, r in enumerate(_listed(inv.get("repos"), "investigate.repos", "{repo: owner/name}", p)):
        if not isinstance(r, Mapping) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",
                                                         str(r.get("repo") or "")):
            p.append(f"investigate.repos[{i}]: {{repo: owner/name, service?, paths?, project?}}")
    for i, lg in enumerate(_listed(inv.get("logs"), "investigate.logs", "{source, query?}", p)):
        if not isinstance(lg, Mapping) or not (lg.get("source") or lg.get("name")):
            p.append(f"investigate.logs[{i}]: {{source: <telemetry source id>, query?, service?}}")
    for i, h in enumerate(_listed(inv.get("hosts"), "investigate.hosts", "host references", p)):
        if not isinstance(h, Mapping):
            p.append(f"investigate.hosts[{i}]: an object")
            continue
        if set(h) - _HOST_KEYS:
            p.append(f"investigate.hosts[{i}]: only {sorted(_HOST_KEYS)} (hosts are references; "
                     "a connection string or credential is refused)")
        if not (h.get("mcp_server") or h.get("host_id") or h.get("kubectl_context")):
            p.append(f"investigate.hosts[{i}]: reach it through mcp_server, host_id (the host "
                     "registry) or kubectl_context")
    tk = inv.get("tickets") or {}
    if not isinstance(tk, Mapping) or set(tk) - {"services", "regions", "jira_mcp", "require_region", "alarm_checks"}:
        p.append("investigate.tickets: {services: {svc: {components, labels, ci, keywords}}, "
                 "regions: {region: [aliases]}, jira_mcp?, require_region?, alarm_checks?}")
    alts = inv.get("alternates") or {}
    if not isinstance(alts, Mapping) or not all(isinstance(v, str) for v in alts.values()):
        p.append("investigate.alternates: signal -> query")
    p += secret_problems(doc)
    return p


def to_model(doc: Mapping[str, Any], *, skill_key: str = "", version: Any = None
             ) -> dict[str, Any]:
    """The dict the pipeline reads (S2's health model overrides + S5's context): what a run's
    scope.json carries for each skill."""
    out: dict[str, Any] = {"name": doc.get("name"), "services": doc.get("services", "*")}
    for k in ("targets", "weights", "grades", "availability_cap", "slis", "exclude_signals",
              "planes", "outage", "maintenance", "investigate", "description"):
        if doc.get(k) not in (None, {}, []):
            out[k] = doc[k]
    if doc.get("depends_on"):
        out["dependencies"] = doc["depends_on"]
    if skill_key:
        out["skill_key"] = skill_key
    out["version"] = str(version) if version is not None else "draft"
    return out


# ── live validation ───────────────────────────────────────────────────────────────────────────

def _ratio(vals: Any) -> Any:
    import numpy as np

    v = np.asarray(vals, dtype=float)
    v = v[~np.isnan(v)]
    if v.size and np.nanmedian(v) > 1.0 and np.nanmax(v) <= 100.0:
        v = v / 100.0            # a percentage
    return v


def plausibility(component: str, values: Any, target: Optional[float]) -> dict[str, Any]:
    """Is a target plausible against observed hourly values? Met in at least half the hours,
    and not so loose that nothing could ever breach it."""
    import numpy as np

    v = np.asarray(values, dtype=float)
    v = v[~np.isnan(v)]
    out: dict[str, Any] = {"points": int(v.size)}
    if not v.size:
        return {**out, "returns_data": False, "plausible": False, "note": "no data"}
    out["returns_data"] = True
    if target is None:
        return {**out, "plausible": True, "median": float(np.median(v)), "note": "no target"}
    if component == "availability":
        v = _ratio(v)
        met = float(np.mean(v >= target))
        loose = target < float(np.min(v)) - 0.05
    elif component == "errors":
        v = _ratio(v)
        met = float(np.mean(v <= 1 - target))
        loose = (1 - target) > 20 * max(float(np.max(v)), 1e-6)
    else:
        met = float(np.mean(v <= target))
        loose = target > 10 * float(np.median(v))
    out.update(median=float(np.median(v)), target=float(target), met_share=round(met, 4))
    if met < MET_MIN:
        return {**out, "plausible": False,
                "note": f"the target was met in only {met:.0%} of the sampled hours of the last "
                        f"{LIVE_WEEKS} weeks: too strict, or the wrong signal"}
    if loose:
        return {**out, "plausible": False,
                "note": "the target is far looser than anything seen in the last 4 weeks: it "
                        "would never be breached"}
    return {**out, "plausible": True, "note": f"met in {met:.0%} of hours"}


def _bounded_connect(engine_db: Any):
    """``connect()`` for a source used by the live check: a connection of its own (the check's
    queries run off the request's thread) whose every statement is cut off at
    LIVE_STATEMENT_MS."""
    import contextlib

    from sqlalchemy import text as sql

    @contextlib.contextmanager
    def connect():
        with engine_db.connect() as c:
            c.execute(sql(f"SET statement_timeout = {int(LIVE_STATEMENT_MS)}"))
            try:
                yield c
            finally:
                c.rollback()

    return connect


def validate_live(connection: Any, app_settings: Any, org_id: str, doc: Mapping[str, Any], *,
                  source_id: str, signal_set_id: str = "", now: Optional[int] = None,
                  source: Any = None, deadline_s: Optional[float] = None) -> dict[str, Any]:
    """Against the last 4 weeks of the metric source: every SLI query returns data, and every
    target is plausible. ``{ok, checks: [...]}``; a source that cannot be read is said, not
    passed.

    BOUNDED (#549 re-test P-4): the queries run off the caller's thread, on connections of their
    own with a statement timeout, and the whole check ends by ``deadline_s`` (LIVE_DEADLINE_S);
    a query still running then is a check that says it timed out, and the rest say they were
    not checked. No request ever waits on a source past the deadline."""
    import concurrent.futures as cf
    import time as _time

    from . import pipeline as pl
    from . import sources_config as sc
    from . import tasks as tk

    budget = float(LIVE_DEADLINE_S if deadline_s is None else deadline_s)
    t0 = _time.monotonic()
    sset = tk.get_signal_set(connection, org_id, signal_set_id) if signal_set_id else None
    sigs = {s["id"]: s for s in (sset or {}).get("signals") or []}
    end = int(now or _time.time())
    end -= end % LIVE_STEP_S
    start = end - LIVE_WEEKS * 7 * 86400
    scope = {"org_id": org_id, "source_id": source_id, "variables": {},
             "region_variable": (sset or {}).get("region_variable") or "region",
             "region_label": (sset or {}).get("region_label") or "region",
             "service_label": "service", "project_id": ""}
    if source is None:
        engine_db = getattr(connection, "engine", None)
        try:
            with _savepoint(connection):
                source = sc.build(connection, app_settings, org_id, source_id,
                                  connect=_bounded_connect(engine_db) if engine_db is not None
                                  else None)
        except Exception as error:  # noqa: BLE001
            return {"ok": False, "checks": [], "error": f"the metric source cannot be read: "
                                                         f"{str(error)[:200]}"}
    targets = doc.get("targets") if isinstance(doc.get("targets"), Mapping) else {}
    lat_targets = targets.get("latency") if isinstance(targets.get("latency"), Mapping) else {}
    slis = doc.get("slis") if isinstance(doc.get("slis"), Mapping) else {}
    checks: list[dict[str, Any]] = []
    plan: list[tuple[dict[str, Any], Any, Optional[float], str]] = []
    for comp, sli in slis.items():
        if not isinstance(sli, Mapping):
            continue
        sig_id = str(sli.get("signal") or "")
        sig = dict(sigs.get(sig_id) or {"id": sig_id, "title": sig_id, "datasource": None,
                                        "kind": comp, "query": sli.get("query")})
        if sli.get("query"):
            sig["query"] = sli["query"]
        if not sig.get("query"):
            checks.append({"sli": comp, "signal": sig_id, "returns_data": False,
                           "plausible": False, "note": "no query: the signal is not in the "
                           "signal set and the SLI names no query"})
            continue
        target = targets.get(comp) if comp == "availability" else (
            targets.get("error_slo") if comp == "errors" else
            lat_targets.get(sig_id) if comp == "latency" else None)
        plan.append(({"sli": comp, "signal": sig_id}, sig, target, comp))
    for sig_id, tgt in lat_targets.items():
        if any(c["signal"] == sig_id for c, *_ in plan) or any(
                c["signal"] == sig_id for c in checks):
            continue
        sig = sigs.get(sig_id)
        if not sig:
            checks.append({"sli": "latency", "signal": sig_id, "returns_data": False,
                           "plausible": False, "note": "not a signal of the signal set"})
            continue
        plan.append(({"sli": "latency", "signal": sig_id}, dict(sig), tgt, "latency"))

    def one(sig: Mapping[str, Any]) -> Any:
        sq = pl.signal_query(sig, "$__all", scope)
        sq.variables[scope["region_variable"]] = "$__all"
        return source.query_range(sq, start, end, LIVE_STEP_S, None)

    pool = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="vigil-live-check")
    try:
        for n, (head, sig, target, comp) in enumerate(plan):
            left = budget - (_time.monotonic() - t0)
            if left <= 0:
                for h, *_ in plan[n:]:
                    checks.append({**h, "returns_data": False, "plausible": False,
                                   "note": f"not checked: the live check stops after "
                                           f"{budget:.0f} s"})
                break
            fut = pool.submit(one, sig)
            try:
                got = fut.result(timeout=left)
            except cf.TimeoutError:
                checks.append({**head, "returns_data": False, "plausible": False,
                               "note": f"timed out: the source did not answer within the live "
                                       f"check's {budget:.0f} s"})
                for h, *_ in plan[n + 1:]:
                    checks.append({**h, "returns_data": False, "plausible": False,
                                   "note": f"not checked: the live check stops after "
                                           f"{budget:.0f} s"})
                break
            except Exception as error:  # noqa: BLE001 — a query that fails is a failed check
                checks.append({**head, "returns_data": False, "plausible": False,
                               "note": f"query failed: {str(error)[:160]}"})
                continue
            import numpy as np

            vals = np.concatenate([g.v for g in got]) if got else np.array([])
            try:
                tv = float(target) if target is not None else None
            except (TypeError, ValueError):
                tv = None
            checks.append({**head, "series": len(got), **plausibility(comp, vals, tv)})
    finally:
        pool.shutdown(wait=False)        # a query past the deadline is left to finish alone
    ok = bool(checks) and all(c.get("returns_data") and c.get("plausible") for c in checks)
    for c in checks:
        for k, v in list(c.items()):
            if isinstance(v, float) and not math.isfinite(v):
                c[k] = None
    return {"ok": ok, "checks": checks, "window": {"start": start, "end": end,
                                                    "weeks": LIVE_WEEKS}}


def _savepoint(connection: Any):
    """A savepoint, so a source query that fails does not abort the caller's transaction."""
    import contextlib

    return connection.begin_nested() if connection is not None else contextlib.nullcontext()


# ── reading skills ────────────────────────────────────────────────────────────────────────────

def list_skills(connection: Any, project_id: str) -> list[dict[str, Any]]:
    """The health skills of the Operations project, with their current version."""
    from sqlalchemy import text

    rows = connection.execute(text(
        "SELECT d.skill_key, d.label, d.summary, d.knowledge, d.enabled, v.version_no "
        "FROM skill_definitions d LEFT JOIN skill_versions v ON v.id = d.current_version_id "
        "WHERE d.project_id = :p AND d.behaviour_kind = 'guide' ORDER BY d.skill_key"),
        {"p": project_id}).mappings().all()
    out = []
    for r in rows:
        if not is_health_model(r["knowledge"]):
            continue
        try:
            doc = parse(r["knowledge"])
        except SkillError:
            doc = {}
        out.append({"skill_key": r["skill_key"], "label": r["label"], "summary": r["summary"],
                    "enabled": bool(r["enabled"]), "version": r["version_no"],
                    "name": doc.get("name"), "services": doc.get("services")})
    return out


def resolve(connection: Any, project_id: str, ref: Any) -> dict[str, Any]:
    """A task's skill reference ({skill_key, version?}) -> the model dict at that version (the
    current one when no version is named). A dict without ``skill_key`` is a literal model
    (tests and older tasks) and is returned as it is."""
    from ..services import skill_versions

    if isinstance(ref, Mapping) and not ref.get("skill_key"):
        return dict(ref)
    key = str(ref.get("skill_key") if isinstance(ref, Mapping) else ref or "").strip()
    version = ref.get("version") if isinstance(ref, Mapping) else None
    try:
        v = (skill_versions.get_version(connection, project_id, key, version) if version
             else skill_versions.current(connection, project_id, key))
    except skill_versions.SkillVersionError as error:
        raise SkillError(str(error), 404) from None
    if v is None:
        raise SkillError(f"no health skill {key!r} in the Operations project", 404)
    knowledge = str((v.get("content") or {}).get("knowledge") or "")
    if not is_health_model(knowledge):
        raise SkillError(f"skill {key!r} is not a health skill (kind: health_model)")
    doc = normalise(parse(knowledge))
    problems = validate(doc)
    if problems:
        raise SkillError(f"health skill {key!r} v{v['version_no']}: {problems[0]}",
                         problems=problems)
    return to_model(doc, skill_key=key, version=v["version_no"])


# ── proposing (the one way in) ────────────────────────────────────────────────────────────────

def propose(connection: Any, app_settings: Any, org_id: str, project_id: str, doc: Mapping,
            *, actor: str, origin: str, live: Optional[Mapping[str, Any]] = None,
            review: Optional[Mapping[str, Any]] = None, source_meta: Optional[Mapping] = None,
            authored_by: str = "") -> dict[str, Any]:
    """Validate a normalised document and park it as a diff a person approves. Refused (422)
    when the schema or the no-secrets rule fails; live-data problems are shown in the proposal
    for the person to weigh (a new service may have no data yet)."""
    from ..services.skill_definitions import (SkillDefinitionError, get_skill, prepare_skill,
                                              propose_change)

    doc = normalise(doc)
    problems = validate(doc)
    if problems:
        raise SkillError(f"the health skill is not valid: {problems[0]}", problems=problems)
    key = skill_key_for(doc["name"])
    exists = get_skill(connection, project_id, key) is not None
    live_line = ""
    if live is not None:
        bad = [c for c in live.get("checks") or [] if not (c.get("returns_data")
                                                           and c.get("plausible"))]
        live_line = (f"Live check against the last {LIVE_WEEKS} weeks: "
                     + ("every SLI returns data and every target is plausible."
                        if live.get("ok") else
                        f"{len(bad)} problem(s): " + "; ".join(
                            f"{c.get('sli')} ({c.get('signal')}): {c.get('note')}"
                            for c in bad[:4]) if bad else str(live.get("error") or "not run")))
    warnings: list[str] = []
    checks = list((live or {}).get("checks") or [])
    if live is not None and checks and not any(c.get("returns_data") for c in checks):
        # NEVER PROPOSED SILENTLY (#549 re-test): a skill none of whose SLIs returns data
        # would score nothing; the person sees that before approving.
        warnings.append("WARNING: no SLI of this skill returns any data from the metric "
                        "source: approved as is it would score nothing. Check its signal "
                        "names against the signal set before approving.")
    sod = _sod_words(connection, project_id, actor)
    note = " ".join(x for x in (
        *warnings,
        f"Health skill from {origin}.",
        sod,
        (f"Reviewed by {review.get('by')}: {review.get('note')}" if review else ""),
        (f"The agent's review cost {int((review.get('cost') or {}).get('tokens') or 0):,} tokens, "
         f"${float((review.get('cost') or {}).get('usd') or 0):.2f}"
         + (f" (agent run {review.get('agent_run_id')})." if review.get("agent_run_id") else ".")
         if review and review.get("cost") else ""),
        live_line) if x)
    try:
        prepared = prepare_skill(
            connection, project_id=project_id, skill_key=key,
            label=f"Health model: {doc['name']}"[:120], behaviour_kind="guide",
            summary=str(doc.get("description") or f"Operation Vigil health model for "
                        f"{doc.get('services')}")[:400],
            knowledge=knowledge_of(doc), risk_tier=0, mode="update" if exists else "create")
        from ..services import skill_policy

        skill_policy.check(connection, project_id, action="edit" if exists else "create",
                           skill_key=key, risk_tier=0, actor=authored_by or actor,
                           actor_kind="agent" if authored_by else None, role_key=None)
        parked = propose_change(connection, project_id=project_id, actor=actor,
                                prepared=prepared, mode="update" if exists else "create",
                                reason="vigil_health_skill", meta=dict(source_meta or {}),
                                note=note[:1500])
    except SkillDefinitionError as error:
        raise SkillError(str(error), 409 if "already" in str(error) else 422) from None
    return {"skill_key": key, "status": parked["status"], "decision_id": parked["decision_id"],
            "consent_id": parked["consent_id"], "diff": parked["diff"], "origin": origin,
            "warnings": warnings,
            "live": dict(live) if live is not None else None,
            "review": dict(review) if review is not None else None, "document": dump(doc)}


SKILL_ASK = ("SKILL AUTHOR. {brief} Write the health skill as ONE YAML document "
             "(kind: health_model, schema: vigil.health_model/v1) following the schema in your "
             "playbook and the facts given: services, planes, SLIs (the signals and queries), "
             "targets, weights, outage rule, maintenance windows, depends_on and investigate "
             "(repos, logs, hosts by reference only, runbooks, owners, ticket mapping). Use the "
             "MCP servers you hold to look at the dashboards, metrics, repos and logs. Never "
             "write a credential. Answer skill_yaml (the YAML) and notes (one line: what you "
             "checked).\n\n" + "{schema}")
SKILL_FIELDS = ("skill_yaml", "notes")

#: The exact schema the skill author writes to, with an example (#549 re-test P-2: a draft wrote
#: ``slis`` as a list). Top-level fields are ONLY these; nothing else is accepted.
SCHEMA_GUIDE = """THE SCHEMA (exact; use ONLY these top-level fields, never add others):
kind: health_model            # always
schema: vigil.health_model/v1 # always
name: <text>
description: <one line>
services: "*" | [<service>, ...]
planes: {<signal>: control | data}
slis: {availability|latency|errors|saturation: {signal: <signal id>, query?: <query>, source?: request|probe|time}}   # an OBJECT keyed by component, never a list
targets: {availability?: 0.5-0.999, error_slo?: 0.5-0.999, latency_share?: 0.5-0.999, latency?: {<signal>: <positive number>}}
weights: {availability|latency|errors|saturation|anomaly: <number >= 0>}
grades: {healthy: n, watch: n, at_risk: n}     # healthy > watch > at_risk, in (0, 100]
availability_cap: 0-100
outage: {rule: <text>, errors_above?: n, for_minutes?: n}
maintenance: [{start: <ISO time>, end: <ISO time>, every?: day|week, title?, services?, regions?}]
depends_on: {<service>: [<service>, ...]}
exclude_signals: [<signal>, ...]
investigate:
  repos: [{repo: owner/name, service?, paths?, project?}]
  logs: [{source: <telemetry source id>, query?, service?}]
  hosts: [{name?, service?, kind?, mcp_server | host_id | kubectl_context, secret_ref?, notes?}]
  runbooks: [<url or title>]
  owners: [<team or channel>]
  tickets:
    services: {<svc>: {components?, labels?, ci?, keywords?}}
    regions: {<region>: [<alias>]}
    require_region: <boolean, optional; default true: a ticket naming no selected region is left out>
    jira_mcp: {server_id: <registered ID>, site: <HTTPS URL>, projects: [<service project key>], upstream_projects?: [<upstream operations project key>], service_names?: [<exact Jira service value>], fields?: <field mapping>, channels?: {values?: {alarm|support_case|manual: [<channel value>]}, alarm_markers?: [<regex>], support_case_pattern?: <regex with one group>, support_case_phrases?: [<regex>]}}
    alarm_checks: [{name: <alarm>, ticket_term: <literal>, query: <positive predicate>, entity_label: <label>, signal_id?: <dashboard signal for this alarm>, target?: <metric target>}]
    # Preserve supplied connector IDs and predicates. Omit optional fields without a supplied value.
  alternates: {<signal>: <query>}
EXAMPLE:
kind: health_model
schema: vigil.health_model/v1
name: checkout
services: [checkout-api]
slis:
  availability: {signal: http_success_ratio}
  latency: {signal: p95_latency_ms}
targets: {availability: 0.995, latency: {p95_latency_ms: 400}}
weights: {availability: 2, latency: 1, errors: 1}
investigate:
  repos: [{repo: example-org/checkout, service: checkout-api}]
  logs: [{source: loki-main, query: '{app="checkout-api"} |= "error"'}]
"""

SKILL_FIX_ASK = ("SKILL AUTHOR, ONE CORRECTION. The health skill you wrote does not pass BOSS's "
                 "checks. Fix ONLY these problems and answer the whole corrected YAML as "
                 "skill_yaml (and notes). Do not call tools. Do not add fields that are not in "
                 "the schema. Your YAML is vigil_existing in the reference data below."
                 "\n\nPROBLEMS:\n{problems}\n\n{schema}")
#: A finish that keeps failing (a bug, a store outage) is retried this many times, then the job
#: is marked failed with the reason (#549 re-test P-2: it was retried 143 times, "running").
MAX_FINISH_TRIES = 3


def _author_engine(connection: Any, org_id: str) -> tuple[str, str]:
    from . import settings_store

    st = settings_store.to_settings(settings_store.get_org(connection, org_id)["settings"])
    # The validator's engine and model (never an engine's own default, such as its largest
    # model, #549 re-test P-3); with no validator model set, the root-cause model when the two
    # share an engine.
    model = st.validator.model or (st.root_cause.model if st.root_cause.engine ==
                                   st.validator.engine else "")
    return st.validator.engine, model


def start_review(connection: Any, app_settings: Any, org_id: str, project_id: str, *,
                 given: Mapping[str, Any], brief: str, facts: Mapping[str, Any], origin: str,
                 draft: bool, actor: str, source_id: str = "", signal_set_id: str = "",
                 now: Optional[int] = None, source_meta: Optional[Mapping] = None,
                 given_problems: Sequence[str] = ()) -> dict[str, Any]:
    """Start the skill-author agent ON THE WORKER for a draft or a normalisation (N-2: never
    inside the HTTP request). Returns {"job_id", "status": "running"} at once; the proposal is
    made when the run ends (``finish_job``) and ``job_status`` reports it."""
    import time as _time

    from . import agents, jobs

    engine, model = _author_engine(connection, org_id)
    key = f"skill:{org_id}:{skill_key_for(str(given.get('name') or 'draft'))}:" \
          f"{int(_time.time() * 1000)}"
    job = {"kind": "skill", "org_id": org_id, "project_id": project_id, "origin": origin,
           "draft": bool(draft), "given": dict(given), "actor": actor, "source_id": source_id,
           "signal_set_id": signal_set_id, "now": now, "source_meta": dict(source_meta or {}),
           "engine": engine, "model": model, "given_problems": list(given_problems)[:20]}
    try:
        rid = jobs.admit(connection, app_settings, project_id, key=key, role="skill_author",
                         engine=engine, model=model, ask=SKILL_ASK.format(brief=brief, schema=SCHEMA_GUIDE),
                         facts=dict(facts), produces=SKILL_FIELDS, max_steps=20, job=job,
                         actor=actor)
    except jobs.EngineBusy as busy:
        raise SkillError(f"not started: {busy}; try again in a minute", 409) from None
    except Exception as error:  # noqa: BLE001 — no agent: a draft cannot exist, an import can
        if draft:
            raise SkillError(f"BOSS could not start the skill-author agent: {str(error)[:200]}",
                             422) from None
        review = {"by": "nobody", "answered": False,
                  "note": f"the skill-author agent could not run ({str(error)[:160]}); "
                          "validated by BOSS only"}
        return {"status": "proposed", "job_id": None,
                "proposal": _finish(connection, app_settings, org_id, project_id, given,
                                    actor=actor, origin=origin, review=review,
                                    source_id=source_id, signal_set_id=signal_set_id, now=now,
                                    source_meta=source_meta)}
    return {"status": "running", "job_id": rid, "skill_key": skill_key_for(
        str(given.get("name") or "")) or None, "engine": engine, "model": model}


def review_of(answer: Any, given: Mapping[str, Any]) -> tuple[dict, dict]:
    """The document and review from the skill author's answer (as ``_review`` did inline)."""
    from . import agents

    text = str(answer.fields.get("skill_yaml") or "")
    review = {"by": f"agent:{agents.ROLES['skill_author']['key']} ({answer.engine})",
              "note": str(answer.fields.get("notes") or answer.reason or "")[:300],
              "agent_run_id": answer.agent_run_id, "cost": answer.cost(),
              "answered": bool(text.strip())}
    if not text.strip():
        review["note"] = (f"the agent returned no YAML ({answer.reason}); the document is kept "
                          "as given")
        return dict(given), review
    try:
        drafted = parse(text)
    except SkillError as error:
        review["note"] = f"the agent's YAML did not parse ({error}); kept as given"
        review["answered"] = False
        return dict(given), review
    if given.get("name"):
        drafted["name"] = given["name"]
    # THE AGENT NEVER ADDS A FIELD THE SCHEMA DOES NOT HAVE (#549 re-test P-3: it added "org"
    # to a valid file): unknown top-level or investigate fields it introduced are dropped; ones
    # the person's own document had stay, so validation still names them.
    for k in [k for k in drafted if k not in _TOP and k not in given]:
        drafted.pop(k)
    inv = drafted.get("investigate")
    if isinstance(inv, Mapping):
        mine = given.get("investigate") if isinstance(given.get("investigate"), Mapping) else {}
        drafted["investigate"] = {k: v for k, v in inv.items()
                                  if k in _INVESTIGATE or k in mine}
    return ({**dict(given), **drafted} if given else drafted), review


def _base_key(key: str) -> str:
    for suffix in (":final", ":fix"):
        if key.endswith(suffix):
            return key[:-len(suffix)]
    return key


def finish_job(engine_db: Any, app_settings: Any, project_id: str, job: Mapping[str, Any], *,
               key: str) -> None:
    """When the skill author's run (or its final-answer or correction follow-up) has ended:
    propose the diff, or record why not. The outcome is an audited event the job's status reads.

    TOTAL (#549 re-test P-2): whatever the agent wrote, the job ends proposed or failed with the
    reason — a malformed draft is refused by ``validate`` (never an exception). A draft that
    fails BOSS's checks gets ONE correction turn (``<key>:fix``: the problems and the schema);
    an import whose agent output still fails is failed with the ORIGINAL file's problems."""
    from ..services.core import emit_event
    from . import jobs

    base_key = _base_key(key)
    with engine_db.begin() as c:
        # The hook and a poll (a lost hook) may both finish it: one at a time; the second
        # finds the done event.
        jobs.lock(c, project_id, f"finish:{base_key}")
        st = jobs.step(c, app_settings, project_id, key=base_key, role="skill_author",
                       engine=str(job.get("engine") or ""), model=str(job.get("model") or ""),
                       ask="", facts={}, produces=SKILL_FIELDS, max_steps=20,
                       actor=str(job.get("actor") or "vigil"), job=job)
        if st["status"] != "ended":
            return                               # its final-answer run is on the way
        first = jobs.find(c, project_id, base_key) or {}
        job_id = str(first.get("id") or "")
        if done_event(c, project_id, job_id):
            return                               # already finished (a re-delivered hook)
        answer = st["answer"]
        fix = jobs.state(c, project_id, f"{base_key}:fix", SKILL_FIELDS)
        if fix["status"] == "pending":
            return                               # its correction turn is on the way
        if fix["status"] == "ended":
            answer = jobs.merged(answer, fix["answer"])
        given = job.get("given") or {}
        doc, review = review_of(answer, given)
        out: dict[str, Any] = {"job_id": job_id, "cost": answer.cost()}
        problems = (validate(normalise(doc)) + substance_problems(normalise(doc))
                    if review.get("answered") else [])
        live = None
        if review.get("answered") and not problems:
            # The LIVE CHECK FEEDS THE CORRECTION TOO (#549 re-test): an SLI whose signal returns
            # no data is a problem the author can fix before a person ever sees it.
            with c.begin_nested():
                live = live_for(c, app_settings, str(job["org_id"]), normalise(doc),
                                source_id=str(job.get("source_id") or ""),
                                signal_set_id=str(job.get("signal_set_id") or ""),
                                now=job.get("now"))
            if fix["status"] == "none":
                problems = no_data_problems(live)
        if problems and fix["status"] == "none":
            text = str(answer.fields.get("skill_yaml") or "")
            try:
                jobs.admit(c, app_settings, project_id, key=f"{base_key}:fix",
                           role="skill_author", engine=str(job.get("engine") or ""),
                           model=str(job.get("model") or ""),
                           ask=SKILL_FIX_ASK.format(problems="\n".join(
                               f"- {x}" for x in problems[:20]), schema=SCHEMA_GUIDE),
                           facts={"existing": text[-6000:]}, produces=SKILL_FIELDS,
                           max_steps=jobs.FINAL_STEPS,
                           actor=str(job.get("actor") or "vigil"), job=job)
            except jobs.EngineBusy:
                return                  # the engine is full: the next poll or sweep starts it
            return
        try:
            if job.get("draft") and not review.get("answered"):
                raise SkillError(f"BOSS could not draft the skill: {review.get('note')}")
            problems = [p for p in problems if not p.startswith("slis.") or
                        "returns no data" not in p]           # shown as a warning instead
            if problems and not job.get("draft"):
                # The person's file was refused only because of what the agent changed: say
                # what is wrong with THEIR file (it was checked before the agent saw it).
                theirs = list(job.get("given_problems") or [])
                if theirs:
                    raise SkillError(f"the health skill is not valid: {theirs[0]}",
                                     problems=theirs)
            with c.begin_nested():
                proposal = _finish(c, app_settings, str(job["org_id"]), project_id, doc,
                                   actor=str(job.get("actor") or ""),
                                   origin=str(job.get("origin") or ""), review=review,
                                   source_id=str(job.get("source_id") or ""),
                                   signal_set_id=str(job.get("signal_set_id") or ""),
                                   now=job.get("now"), source_meta=job.get("source_meta"),
                                   live=live)
            sid = (job.get("source_meta") or {}).get("source_id")
            if sid:
                from sqlalchemy import text as sql

                c.execute(sql("UPDATE skill_sources SET pending_consent_id = :c WHERE id = :i"),
                          {"c": proposal["consent_id"], "i": sid})
            out.update(status="proposed", proposal=proposal)
        except SkillError as error:
            out.update(status="failed", error=str(error), problems=list(error.problems))
        except Exception as error:  # noqa: BLE001 — a refusal with the reason, never a retry loop
            out.update(status="failed", error=f"BOSS could not check the skill: "
                                              f"{type(error).__name__}: {str(error)[:200]}",
                       problems=[])
        emit_event(c, project_id, "vigil.skill_job.finished", str(job.get("actor") or "vigil"),
                   "agent_run", job_id, out)


def finish_failed(engine_db: Any, project_id: str, job: Mapping[str, Any], *, key: str,
                  error: BaseException) -> None:
    """A finish raised (outside the checks: the database, the store). Counted; after
    MAX_FINISH_TRIES the job is marked failed with the reason, so it never stays "running"."""
    from sqlalchemy import text as sql

    from ..services.core import emit_event
    from . import jobs

    base_key = _base_key(key)
    with engine_db.begin() as c:
        jobs.lock(c, project_id, f"finish:{base_key}")
        first = jobs.find(c, project_id, base_key) or {}
        job_id = str(first.get("id") or "")
        if not job_id or done_event(c, project_id, job_id):
            return
        reason = f"{type(error).__name__}: {str(error)[:200]}"
        emit_event(c, project_id, "vigil.skill_job.finish_error", str(job.get("actor") or "vigil"),
                   "agent_run", job_id, {"error": reason})
        tries = c.execute(sql(
            "SELECT count(*) FROM events WHERE project_id = :p AND event_type = "
            "'vigil.skill_job.finish_error' AND entity_type = 'agent_run' AND entity_id = :i"),
            {"p": project_id, "i": job_id}).scalar() or 0
        if int(tries) >= MAX_FINISH_TRIES:
            emit_event(c, project_id, "vigil.skill_job.finished", str(job.get("actor") or "vigil"),
                       "agent_run", job_id,
                       {"job_id": job_id, "status": "failed", "problems": [],
                        "error": f"BOSS could not finish this job after {int(tries)} tries: "
                                 f"{reason}"})


def done_event(connection: Any, project_id: str, job_id: str) -> Optional[dict[str, Any]]:
    from sqlalchemy import text as sql

    row = connection.execute(sql(
        "SELECT data FROM events WHERE project_id = :p AND event_type = "
        "'vigil.skill_job.finished' AND entity_type = 'agent_run' AND entity_id = :i "
        "ORDER BY created_at DESC LIMIT 1"), {"p": project_id, "i": job_id}).scalar()
    return dict(row) if isinstance(row, dict) else (json.loads(row) if row else None)


#: A draft/import job with no live agent run and no outcome after this long is failed with the
#: reason (#549 re-test: a draft from a broken build showed "Working" for ever).
STALE_HOURS = 6


def sweep_stale_jobs(engine_db: Any, project_id: str, *, now: Any = None) -> int:
    """Settle every skill job left without an outcome: one whose agent run ENDED is finished
    (idempotent, the same finish the worker's hook does); one older than STALE_HOURS whose run
    is not live (no queued or leased job) is failed, saying why. One sweeper at a time (a
    transaction-scoped try-lock); returns how many it failed."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import text as sql

    from ..services.core import emit_event
    from . import jobs

    now = now or datetime.now(timezone.utc)
    with engine_db.begin() as c:
        if c.dialect.name == "postgresql" and not c.execute(sql(
                "SELECT pg_try_advisory_xact_lock(hashtext(:k))"),
                {"k": f"vigil.skill_sweep:{project_id}"}).scalar():
            return 0
        rows = c.execute(sql(
            "SELECT r.id, r.status, r.created_at, r.finalize_ctx->'agent_step'->>'vigil_key' AS k, "
            "r.finalize_ctx->'agent_step'->'vigil_job' AS job FROM agent_runs r "
            "WHERE r.project_id = :p AND r.finalize_ctx->'agent_step'->'vigil_job'->>'kind' = "
            "'skill' AND r.created_at > :since "
            "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.project_id = r.project_id AND "
            "  e.event_type = 'vigil.skill_job.finished' AND e.entity_type = 'agent_run' "
            "  AND e.entity_id = r.id) ORDER BY r.created_at LIMIT 50"),
            {"p": project_id, "since": now - timedelta(days=30)}).mappings().all()
    failed = 0
    for r in rows:
        key = str(r["k"] or "")
        if key != _base_key(key) or re.search(r":r\d+$", key):
            continue                                     # follow-ups belong to their job
        if str(r["status"] or "") in jobs.ENDED:
            jobs.on_agent_run_settled(engine_db, str(r["id"]))
        with engine_db.begin() as c:
            if done_event(c, project_id, str(r["id"])):
                continue
            live = c.execute(sql(
                "SELECT 1 FROM jobs j JOIN agent_runs a ON a.id = j.payload->>'run_id' "
                "WHERE j.kind = 'agent.run' AND a.project_id = :p AND starts_with("
                "a.finalize_ctx->'agent_step'->>'vigil_key', :k) AND j.status NOT IN "
                "('succeeded', 'failed', 'cancelled', 'deadlettered', 'completed') LIMIT 1"),
                {"p": project_id, "k": key}).first()
            age = now - r["created_at"]
            if live or age < timedelta(hours=STALE_HOURS):
                continue
            jobs.lock(c, project_id, f"finish:{key}")
            if done_event(c, project_id, str(r["id"])):
                continue
            job = r["job"] if isinstance(r["job"], dict) else {}
            emit_event(c, project_id, "vigil.skill_job.finished", str(job.get("actor") or "vigil"),
                       "agent_run", str(r["id"]),
                       {"job_id": str(r["id"]), "status": "failed", "problems": [],
                        "error": f"this job stopped without an outcome: its agent run is "
                                 f"{r['status'] or 'gone'} and nothing has run for it in "
                                 f"{int(age.total_seconds() // 3600)} h; start it again"})
            failed += 1
    return failed


def sweep_all_stale(engine_db: Any) -> int:
    """Every Operations project's stale skill jobs (the leased retention pass)."""
    from sqlalchemy import text as sql

    with engine_db.begin() as c:
        projects = c.execute(sql(
            "SELECT DISTINCT project_id FROM agent_runs WHERE finalize_ctx->'agent_step'->"
            "'vigil_job'->>'kind' = 'skill' AND created_at > now() - interval '30 days'")
        ).scalars().all()
    return sum(sweep_stale_jobs(engine_db, str(p)) for p in projects)


def recent_jobs(connection: Any, project_id: str, limit: int = 8) -> list[dict[str, Any]]:
    """The newest Draft with BOSS / import / repo jobs and how each ended (#549 re-test P-2: a
    failed draft was visible only to whoever polled its job): running, proposed (with its
    consent) or failed (with why and the problems)."""
    from sqlalchemy import text as sql

    rows = connection.execute(sql(
        "SELECT id, status, created_at, finalize_ctx->'agent_step'->'vigil_job' AS job, "
        "finalize_ctx->'agent_step'->>'vigil_key' AS vkey FROM agent_runs "
        "WHERE project_id = :p AND finalize_ctx->'agent_step'->'vigil_job'->>'kind' = 'skill' "
        "AND NOT (finalize_ctx->'agent_step'->>'vigil_key' LIKE :fin "
        "         OR finalize_ctx->'agent_step'->>'vigil_key' LIKE :fix "
        "         OR finalize_ctx->'agent_step'->>'vigil_key' ~ :retry) "
        "ORDER BY created_at DESC LIMIT :n"),
        {"p": project_id, "n": int(max(1, min(limit, 50))), "fin": "%:final",
         "fix": "%:fix", "retry": ":r[0-9]+$"}).mappings().all()
    out = []
    for r in rows:
        job = r["job"] if isinstance(r["job"], dict) else {}
        done = done_event(connection, project_id, str(r["id"])) or {}
        out.append({"job_id": str(r["id"]), "status": done.get("status") or "running",
                    "agent_run_status": r["status"],
                    "name": str((job.get("given") or {}).get("name") or "") or None,
                    "origin": str(job.get("origin") or "") or None,
                    "draft": bool(job.get("draft")),
                    "error": done.get("error"), "problems": list(done.get("problems") or [])[:5],
                    "consent_id": ((done.get("proposal") or {}).get("consent_id")),
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None})
    return out


def job_status(connection: Any, project_id: str, job_id: str) -> dict[str, Any]:
    """Where a health-skill job stands, read-only: running (with the agent run's status),
    proposed (with the proposal), or failed (with why), and what the agent cost."""
    from sqlalchemy import text as sql

    run = connection.execute(sql(
        "SELECT status, usage, finalize_ctx FROM agent_runs WHERE id = :i AND project_id = :p"),
        {"i": job_id, "p": project_id}).mappings().first()
    if run is None:
        raise SkillError("no such health-skill job", 404)
    if (((run["finalize_ctx"] or {}).get("agent_step") or {}).get("vigil_job") or {}).get(
            "kind") != "skill":
        raise SkillError("no such health-skill job", 404)
    done = done_event(connection, project_id, job_id)
    if done:
        return done
    from . import jobs

    key = str(((run["finalize_ctx"] or {}).get("agent_step") or {}).get("vigil_key") or "")
    if str(run["status"] or "") in jobs.ENDED and not key.endswith(":final"):
        # Ended with no done event: the worker's after-commit hook was lost. Finishing is
        # idempotent (and locked against the hook); do it here, then read again.
        engine_db = getattr(connection, "engine", None)
        if engine_db is not None:
            jobs.on_agent_run_settled(engine_db, job_id)
            done = done_event(connection, project_id, job_id)
            if done:
                return done
    return {"job_id": job_id, "status": "running", "agent_run_status": run["status"]}


#: How much of the org's signal catalogue a skill author is shown (signal sets, signals each).
FACT_SETS = 6
FACT_SIGNALS = 60


def _facts(connection: Any, org_id: str, *, signal_set_id: str, existing: Any = None,
           name: str = "", services: Sequence[str] = ()) -> dict[str, Any]:
    """What the skill author writes FROM: the org's real signal sets (their exact signal ids,
    titles, kinds and queries) and metric sources. An SLI's ``signal`` must be one of these ids
    (#549 re-test: a draft invented ``p99_latency_ms`` and every live check said "no data")."""
    from . import sources_config as sc
    from . import tasks as tk

    def signals_of(sset: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
        return [{k: s.get(k) for k in ("id", "title", "kind", "direction", "unit", "query",
                                       "plane")}
                for s in (sset or {}).get("signals") or []][:FACT_SIGNALS]

    chosen = tk.get_signal_set(connection, org_id, signal_set_id) if signal_set_id else None
    sets = []
    for row in ([chosen] if chosen else
                [tk.get_signal_set(connection, org_id, str(x["id"]))
                 for x in tk.list_signal_sets(connection, org_id)[:FACT_SETS]]):
        if row:
            sets.append({"signal_set_id": row.get("id"), "name": row.get("name"),
                         "signals": signals_of(row)})
    sources = [{"source_id": x.get("id"), "name": x.get("name"), "kind": x.get("kind")}
               for x in sc.list_sources(connection, org_id)][:10]
    sigs = [s for st in sets for s in st["signals"]][:FACT_SIGNALS]
    return {"org_id": org_id, "name": name, "services": list(services), "signals": sigs,
            "signal_sets": sets, "metric_sources": sources,
            "signal_rule": ("Every SLI's signal MUST be one of the signal ids listed in "
                            "vigil_signal_sets (exactly as written); never invent a signal name. "
                            "If no listed signal fits, leave that SLI out and say so in notes."),
            "existing": existing or None}


def draft_with_boss(connection: Any, app_settings: Any, org_id: str, *, actor: str,
                    brief: str, name: str, services: Sequence[str] = (), signal_set_id: str = "",
                    source_id: str = "", now: Optional[int] = None) -> dict[str, Any]:
    """"Draft with BOSS": the skill-author agent writes the skill from the org's own data — on
    the worker. Returns the job at once; when the agent ends BOSS validates its draft (schema,
    secrets, substance, live data) and proposes it as a diff, or records why it could not."""
    from . import operations

    project_id = operations.ensure(connection, app_settings, org_id, actor=actor)["project_id"]
    facts = _facts(connection, org_id, signal_set_id=signal_set_id, name=name,
                   services=services)
    return start_review(connection, app_settings, org_id, project_id,
                        given={"name": name} if name else {},
                        brief=brief or "Draft a health skill for these services.", facts=facts,
                        origin="a draft with BOSS", draft=True, actor=actor,
                        source_id=source_id, signal_set_id=signal_set_id, now=now)


def import_text(connection: Any, app_settings: Any, org_id: str, *, actor: str, text: str,
                source_id: str = "", signal_set_id: str = "", now: Optional[int] = None,
                origin: str = "a file", source_meta: Optional[Mapping] = None) -> dict[str, Any]:
    """Import from a file (YAML, or markdown holding the YAML).

    (#549 re-test P-3) A file that is ALREADY a valid, substantive, secret-free health skill is
    proposed AS IS — no agent reads or rewrites it (it once added fields and broke a valid file).
    Only a file with problems goes to the skill-author agent (on the worker; the job is returned
    now), which may fix those problems but never add a field the schema does not have; if its
    output still fails, the job fails with the FILE's problems. A credential is refused before
    anything else."""
    from . import operations

    project_id = operations.ensure(connection, app_settings, org_id, actor=actor)["project_id"]
    given = normalise(parse(text))
    early = secret_problems(given)
    if early:
        # Refused BEFORE any agent reads it: a credential never travels further.
        raise SkillError(f"the health skill is not valid: {early[0]}", problems=early)
    problems = validate(given) + substance_problems(given)
    if not problems:
        review = {"by": "BOSS", "answered": False, "agent_run_id": None, "cost": None,
                  "note": "valid as given: proposed as is, no agent changed it"}
        with connection.begin_nested():
            proposal = _finish(connection, app_settings, org_id, project_id, given, actor=actor,
                               origin=origin, review=review, source_id=source_id,
                               signal_set_id=signal_set_id, now=now, source_meta=source_meta,
                               by_agent=False)
        return {"status": "proposed", "job_id": None, "proposal": proposal,
                "skill_key": proposal.get("skill_key")}
    if any("defines nothing" in p for p in problems) and len(problems) == 1:
        # Nothing to fix: an agent would have to invent the skill. Said at once.
        raise SkillError(f"the health skill is not valid: {problems[0]}", problems=problems)
    facts = _facts(connection, org_id, signal_set_id=signal_set_id, existing=dump(given),
                   name=str(given.get("name") or ""))
    return start_review(connection, app_settings, org_id, project_id, given=given,
                        brief=("Fix ONLY these problems in this health skill (vigil_existing), "
                               "keeping everything else exactly as it is; never add a field the "
                               "schema does not have. Problems: " + "; ".join(problems[:10])),
                        facts=facts, origin=origin, draft=False, actor=actor,
                        source_id=source_id, signal_set_id=signal_set_id, now=now,
                        source_meta=source_meta, given_problems=problems)


def from_repo(connection: Any, app_settings: Any, org_id: str, *, actor: str, kind: str,
              locator: str, ref: str = "", source_id: str = "", signal_set_id: str = "",
              fetcher: Any = None, now: Optional[int] = None) -> dict[str, Any]:
    """From a repository through the existing ``skill_sources``: the markdown file holding the
    YAML fence is fetched (BOSS's clone path), a source row keeps the link for later syncs, and
    the content goes through the same agent review, validation and diff."""
    from ..services import skill_sources as ss
    from ..services.core import make_id
    from sqlalchemy import text as sql

    from . import operations

    project_id = operations.ensure(connection, app_settings, org_id, actor=actor)["project_id"]
    fetch = fetcher or ss.default_fetcher(connection.engine, app_settings, project_id)
    try:
        shown = ss.preview(fetch, kind=kind, locator=locator, ref=ref)
    except ss.SkillSourceError as error:
        raise SkillError(str(error)) from None
    knowledge = str(shown["skill"].get("knowledge") or "")
    if not is_health_model(knowledge):
        raise SkillError("that file holds no health_model YAML fence (```yaml with kind: "
                         "health_model)")
    key = skill_key_for(parse(knowledge).get("name") or "")
    existing = connection.execute(sql(
        "SELECT id FROM skill_sources WHERE project_id = :p AND skill_key = :k"),
        {"p": project_id, "k": key}).scalar()
    sid = existing or make_id("sks")
    if not existing:
        connection.execute(sql(
            "INSERT INTO skill_sources (id, project_id, org_id, scope, kind, locator, ref, "
            "skill_key, pinned_sha, upstream_sha, auto_update, last_sync_at, created_by) "
            "VALUES (:id, :p, :o, 'project', :k, :l, :r, :key, '', :sha, false, now(), :by)"),
            {"id": sid, "p": project_id, "o": org_id, "k": ss.parse_locator(kind, locator).kind,
             "l": locator.strip(), "r": str(ref or ""), "key": key, "sha": shown["sha"],
             "by": actor})
    out = import_text(connection, app_settings, org_id, actor=actor, text=knowledge,
                      source_id=source_id, signal_set_id=signal_set_id, now=now,
                      origin=f"{kind}:{locator}@{str(shown['sha'])[:12]}",
                      source_meta={"source_id": sid, "upstream_sha": shown["sha"]})
    if out.get("status") == "proposed" and (out.get("proposal") or {}).get("consent_id"):
        # Proposed as is (a valid file): the source waits on that diff, as after an agent's.
        connection.execute(sql("UPDATE skill_sources SET pending_consent_id = :c WHERE id = :i"),
                           {"c": out["proposal"]["consent_id"], "i": sid})
    return {**out, "skill_source_id": sid}


def substance_problems(doc: Mapping[str, Any]) -> list[str]:
    """A health skill must DEFINE something: an SLI, a target, a weight, a grade cutoff, an
    outage rule, a maintenance window, a dependency or investigation context. One that only
    names itself (``services: '*'``) would replace nothing and still read as "in use"
    (acceptance D-01/D-02: an empty draft went live)."""
    defines = ("slis", "targets", "weights", "grades", "availability_cap", "outage",
               "maintenance", "depends_on", "exclude_signals", "planes")
    inv = doc.get("investigate") or {}
    if any(doc.get(k) not in (None, {}, [], "") for k in defines) or any(
            v not in (None, {}, []) for v in (inv.values() if isinstance(inv, Mapping) else [])):
        return []
    return ["the health skill defines nothing (no SLIs, targets, weights, outage rule, "
            "maintenance, dependencies or investigation context)"]


def default_source(connection: Any, org_id: str, skill_key: str = "") -> tuple[str, str]:
    """The metric source and signal set the live check reads when none is named: those of a
    task that uses this skill, else the org's newest source and signal set."""
    from sqlalchemy import text as sql

    if skill_key:
        row = connection.execute(sql(
            "SELECT v.definition FROM vigil_tasks t JOIN vigil_task_versions v ON v.task_id = "
            "t.id AND v.version = t.current_version WHERE t.org_id = :o AND "
            "v.definition::text LIKE :k ORDER BY t.updated_at DESC LIMIT 1"),
            {"o": org_id, "k": f'%"{skill_key}"%'}).scalar()
        if isinstance(row, dict) and row.get("source_id"):
            return str(row["source_id"]), str(row.get("signal_set_id") or "")
    src = connection.execute(sql("SELECT id FROM vigil_sources WHERE org_id = :o "
                                 "ORDER BY created_at DESC LIMIT 1"), {"o": org_id}).scalar()
    sset = connection.execute(sql("SELECT id FROM vigil_signal_sets WHERE org_id = :o "
                                  "ORDER BY updated_at DESC LIMIT 1"), {"o": org_id}).scalar()
    return str(src or ""), str(sset or "")


def _finish(connection: Any, app_settings: Any, org_id: str, project_id: str, doc: Mapping, *,
            actor: str, origin: str, review: Mapping, source_id: str, signal_set_id: str,
            now: Optional[int], source_meta: Optional[Mapping] = None,
            by_agent: bool = True, live: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    doc = normalise(doc)
    problems = validate(doc) + substance_problems(doc)
    if problems:
        raise SkillError(f"the health skill is not valid: {problems[0]}", problems=problems)
    if live is None:
        live = live_for(connection, app_settings, org_id, doc, source_id=source_id,
                        signal_set_id=signal_set_id, now=now)
    # The REQUESTER is the person who pressed Draft / Import / From a repo (separation of
    # duties reads it); the agent that wrote or fixed it is recorded as its author.
    return propose(connection, app_settings, org_id, project_id, doc,
                   actor=actor, authored_by=f"agent:{_author_key()}" if by_agent else "",
                   origin=origin, live=live, review=review,
                   source_meta=source_meta)


def live_for(connection: Any, app_settings: Any, org_id: str, doc: Mapping[str, Any], *,
             source_id: str = "", signal_set_id: str = "", now: Optional[int] = None
             ) -> dict[str, Any]:
    """THE LIVE CHECK IS ON BY DEFAULT: with no source named, the source of a task that uses the
    skill (else the org's) is checked; only an org with no metric source at all skips it."""
    if not source_id:
        source_id, found_set = default_source(connection, org_id,
                                              skill_key_for(str(doc.get("name") or "")))
        signal_set_id = signal_set_id or found_set
    if not source_id:
        return {"ok": False, "checks": [], "error": "no metric source to check against: add one "
                                                    "in Signals first"}
    return validate_live(connection, app_settings, org_id, doc, source_id=source_id,
                         signal_set_id=signal_set_id, now=now)


def no_data_problems(live: Optional[Mapping[str, Any]]) -> list[str]:
    """The live check's SLIs that returned no data, as problems the author can fix (a signal
    that is not in the signal set, a query that matches nothing). A timeout is not one."""
    out = []
    for c in (live or {}).get("checks") or []:
        note = str(c.get("note") or "")
        if c.get("returns_data") or note.startswith(("timed out", "not checked")):
            continue
        out.append(f"slis.{c.get('sli')}: the signal {c.get('signal')!r} returns no data from "
                   f"the metric source ({note or 'no data'}); use one of the signal ids in "
                   "vigil_signal_sets, exactly as written")
    return out


def _sod_words(connection: Any, project_id: str, requester: str) -> str:
    """The card says honestly who may approve (#550 review): the person who asked for this skill
    never also approves it, unless they are the only person here (that is allowed and recorded,
    separation_of_duties' single-person exception)."""
    from ..services import separation_of_duties as sod
    from ..services.agent_identity import is_person

    try:
        if not is_person(requester, connection, project_id):
            return ""
        people = sod.active_people(connection, project_id)
    except Exception:  # noqa: BLE001 — a courtesy line; the rule itself is enforced on approval
        return ""
    if people <= 1:
        return ("Asked for by the only person here: they may approve it themselves, and that "
                "approval is recorded as a separation-of-duties exception.")
    return ("Asked for by a person: someone else approves it (separation of duties: whoever "
            "asks for a change never also approves it).")


def _author_key() -> str:
    from .agents import ROLES

    return ROLES["skill_author"]["key"]


def demo_skill_text() -> str:
    """The demo fleet's health skill (``vigil/demo/health_skill.yaml``)."""
    from pathlib import Path

    return (Path(__file__).parent / "demo" / "health_skill.yaml").read_text()


def sync_proposal(connection: Any, app_settings: Any, project_id: str, *, knowledge: str,
                  source_id: str, upstream_sha: str, locator: str) -> dict[str, Any]:
    """An upstream change to a repo-sourced HEALTH skill (``skill_sources.sync_one``): never
    applied by itself, even with auto-update on. It goes the same way as the other two ways in
    — the skill-author agent normalises it, BOSS validates it (schema, no secrets, and live data
    against the metric source of a task that uses the skill, when there is one) — and is parked
    as the diff a person approves."""
    from sqlalchemy import text as sql

    org_id = connection.execute(sql(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()
    if not org_id:
        raise SkillError("the skill source's project has no organization", 404)
    key = skill_key_for(parse(knowledge).get("name") or "")
    # The metric source and signal set of a task that uses this skill: the live check's data.
    row = connection.execute(sql(
        "SELECT v.definition FROM vigil_tasks t JOIN vigil_task_versions v ON v.task_id = t.id "
        "AND v.version = t.current_version WHERE t.org_id = :o AND v.definition::text LIKE :k "
        "ORDER BY t.updated_at DESC LIMIT 1"), {"o": org_id, "k": f'%"{key}"%'}).scalar()
    d = row if isinstance(row, dict) else {}
    # The requester of a synced change is the person who linked the source (From a repo):
    # separation of duties then keeps them from approving it alone in a multi-person org.
    linked_by = connection.execute(sql("SELECT created_by FROM skill_sources WHERE id = :i"),
                                   {"i": source_id}).scalar()
    return import_text(connection, app_settings, str(org_id),
                       actor=str(linked_by or "skill_sync"), text=knowledge,
                       source_id=str(d.get("source_id") or ""),
                       signal_set_id=str(d.get("signal_set_id") or ""),
                       origin=f"an upstream change to {locator}@{upstream_sha[:12]}",
                       source_meta={"source_id": source_id, "upstream_sha": upstream_sha})
