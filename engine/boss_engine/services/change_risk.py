"""THE GATE TIER COMES FROM WHAT THE CHANGE TOUCHES, NOT FROM THE BRIEF'S WORDS (G19).

WHY. The rule tier read the whole brief (`pipeline_profiles._task_haystack`) for words such as
"login" or "payment". A build whose plan changed only engine workflow modules was rated tier 3
because its brief DESCRIBED a sample app with sign-in and checkout; the plan card then waited
for a second person and an autonomous run stopped. Every template apply did the same: BOSS's own
template text says "Never commit a secret".

THE RULE.

  * Before a plan exists, the brief's words pick planning RIGOR only (`pipeline_profiles`); they
    never open a person gate. Here they are at most a "review this" hint.
  * The PERSON-GATE tier is `gate_tier(...)`: the one function the plan gate, the final-diff
    record and the plan card's reason text use. It reads the paths the plan names (and, again,
    the paths the final diff changes), the declared SENSITIVE AREAS they fall in, any new or
    widened grants and new egress hosts the change asks for.
  * Sensitive areas are DECLARED (`AreaMap`): generic defaults for any repository, plus the
    repository's own `boss.risk.yaml` (BOSS's lists its identity, vault, GitHub credentials,
    release, budget, migration and governance modules). A change to BOSS's own approval or
    governance code is always tier 3, whatever tier the owner set.
  * An owner's explicit `risk_tier` is honoured and recorded with its reason.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

#: The repository file that declares its sensitive areas. Read from the checkout before any
#: agent edits it; a change to it is itself a governance change (always tier 3).
CONFIG_FILE = "boss.risk.yaml"

#: The area whose changes no explicit tier lowers: who approves what.
GOVERNANCE = "governance"

#: Generic sensitive areas, for a repository that declares none of its own. Path globs, matched
#: against repository-relative POSIX paths (`**/` also matches the repository root).
DEFAULT_AREAS: dict[str, tuple[str, ...]] = {
    "auth": ("**/auth/**", "**/authn/**", "**/authz/**", "**/login/**", "**/sessions/**",
             "**/oauth/**", "**/sso/**"),
    "payments": ("**/payments/**", "**/billing/**", "**/checkout/**", "**/invoices/**"),
    "secrets": ("**/.env", "**/.env.*", "**/secrets/**", "**/vault/**", "**/*.pem",
                "**/*.key"),
    "migrations": ("**/migrations/**", "**/alembic/**", "**/db/migrate/**", "**/schema.sql"),
    "infra": ("**/*.tf", "**/*.tfvars", ".github/workflows/**", "**/k8s/**", "**/helm/**",
              "**/terraform/**"),
    "permissions": ("**/permissions/**", "**/rbac/**", "**/policies/**"),
    GOVERNANCE: (CONFIG_FILE, "boss.verify.yaml"),
}

_AREA_WORDS = {
    "auth": "authentication", "identity": "identity and sign-in", "payments": "payments",
    "secrets": "secrets", "migrations": "the data schema", "infra": "infrastructure",
    "permissions": "permissions", GOVERNANCE: "BOSS's approval and governance code",
    "github_credentials": "GitHub connections and credentials", "release": "the release path",
    "budget": "the budget and spend ledger", "grants": "grants and scopes",
    "egress": "network egress",
}

#: A path the plan names: `dir/file.ext`, `dir/sub/`, or a bare `file.ext` with a code suffix.
_PATH = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]*|[\w-]+\.(?:py|ts|tsx|js|jsx|go|java|kt|rb|"
                   r"rs|sql|ya?ml|json|toml|tf|tfvars|env|sh|md|css|html))(?![\w/-])")
#: A Python module the plan names by its dotted name (`boss_engine.identity.authz`).
_MODULE = re.compile(r"\b(boss_engine(?:\.[A-Za-z_]\w*)+)\b")


def _glob(pattern: str) -> re.Pattern:
    """`**/` matches zero or more directories; `*` stays inside one."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += r"(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += r".*"
            i += 2
        elif pattern[i] == "*":
            out += r"[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += r"[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r"\Z")


@dataclass(frozen=True)
class AreaMap:
    """Declared sensitive areas: {area: path globs}, and the ROOTS whose every module must be
    mapped (the guard test, `unmapped`)."""

    areas: Mapping[str, tuple[str, ...]]
    roots: tuple[str, ...] = ()

    def area_of(self, path: str) -> Optional[str]:
        p = _norm(path)
        if not p:
            return None
        for area, globs in self.areas.items():
            for g in globs:
                if _glob(g).match(p) or (p.endswith("/") and _glob(g).match(p + "x")):
                    return area
        return None

    def matches(self, paths: Iterable[str]) -> dict[str, list[str]]:
        """{area: [paths]} for the paths that fall in a sensitive area."""
        out: dict[str, list[str]] = {}
        for p in paths:
            area = self.area_of(p)
            if area:
                out.setdefault(area, [])
                if _norm(p) not in out[area]:
                    out[area].append(_norm(p))
        return out


def _norm(path: str) -> str:
    p = str(path or "").strip().strip("`'\"()[],;:").replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def parse_config(text: Optional[str]) -> AreaMap:
    """A repository's `boss.risk.yaml` merged over DEFAULT_AREAS. A file that cannot be read
    leaves the defaults (it never lowers anything: the defaults stay, it can only add)."""
    areas = {k: tuple(v) for k, v in DEFAULT_AREAS.items()}
    roots: tuple[str, ...] = ()
    if text:
        try:
            import yaml

            data = yaml.safe_load(text) or {}
        except Exception:  # noqa: BLE001 — an unreadable file adds nothing
            data = {}
        declared = data.get("sensitive_areas") if isinstance(data, dict) else None
        if isinstance(declared, dict):
            for area, globs in declared.items():
                if isinstance(globs, (list, tuple)):
                    extra = tuple(str(g) for g in globs if str(g).strip())
                    areas[str(area)] = tuple(dict.fromkeys(areas.get(str(area), ()) + extra))
        if isinstance(data, dict) and isinstance(data.get("roots"), (list, tuple)):
            roots = tuple(_norm(r) for r in data["roots"] if str(r).strip())
    return AreaMap(areas=areas, roots=roots)


def load(root: Any) -> AreaMap:
    """The area map of the repository checked out at `root` (defaults when it has no file)."""
    try:
        path = Path(str(root)) / CONFIG_FILE
        return parse_config(path.read_text(encoding="utf-8") if path.is_file() else None)
    except Exception:  # noqa: BLE001 — the defaults stand
        return parse_config(None)


def unmapped(repo_root: Any, area_map: AreaMap) -> list[str]:
    """Every module under a declared root that no sensitive-area glob covers. The guard test
    asserts this is empty for BOSS's own repository."""
    base = Path(str(repo_root))
    missing: list[str] = []
    for r in area_map.roots:
        for f in sorted((base / r).rglob("*.py")):
            rel = f.relative_to(base).as_posix()
            if "__pycache__" in rel:
                continue
            if area_map.area_of(rel) is None:
                missing.append(rel)
    return missing


def paths_named(text: Optional[str]) -> list[str]:
    """The repository paths a plan's text names: file paths, directories, and dotted Python
    modules (`boss_engine.identity.authz` -> `engine/boss_engine/identity/authz.py`)."""
    out: list[str] = []
    s = str(text or "")
    for m in _PATH.finditer(s):
        p = _norm(m.group(1))
        if p and "://" not in s[max(0, m.start() - 8):m.start() + 3] and p not in out:
            out.append(p)
    for m in _MODULE.finditer(s):
        p = "engine/" + m.group(1).replace(".", "/") + ".py"
        if p not in out:
            out.append(p)
    return out


def plan_paths(design: Mapping[str, Any]) -> list[str]:
    """The paths a design names: a structured `files` list when the planner gave one, and every
    path its plan and refined spec mention."""
    out: list[str] = []
    for f in (design.get("files") or []) if isinstance(design.get("files"), list) else []:
        p = _norm(f.get("path") if isinstance(f, dict) else f)
        if p and p not in out:
            out.append(p)
    for key in ("plan", "spec"):
        for p in paths_named(design.get(key)):
            if p not in out:
                out.append(p)
    return out


def spec_paths(spec: Mapping[str, Any]) -> list[str]:
    """The paths the build DECLARES it changes, whatever its plan's prose names: the remediate
    contract's input and output (a "Start from a file" build writes exactly that file) and a
    `target_path`. A planner that does not repeat the file in its plan cannot hide it."""
    out: list[str] = []
    rem = spec.get("remediate") if isinstance(spec.get("remediate"), Mapping) else {}
    for v in (rem.get("output"), rem.get("input"), spec.get("target_path")):
        p = _norm(v) if isinstance(v, str) else ""
        if p and p not in out:
            out.append(p)
    return out


@dataclass(frozen=True)
class GateTier:
    """The person-gate tier and why, in words that name paths, never "it mentions ..."."""

    tier: int
    reason: str
    by: str                              # explicit | plan | diff | brief
    sensitive: Mapping[str, list[str]] = field(default_factory=dict)
    hints: tuple[str, ...] = ()

    @property
    def needs_person(self) -> bool:
        return self.tier >= 3

    def record(self) -> dict:
        return {"tier": self.tier, "by": self.by, "reason": self.reason[:400],
                "sensitive": {a: list(p)[:10] for a, p in self.sensitive.items()},
                **({"hints": list(self.hints)} if self.hints else {})}


def _say(sensitive: Mapping[str, list[str]], *, limit: int = 3) -> str:
    parts = []
    for area, paths in sensitive.items():
        shown = ", ".join(f"`{p}`" for p in paths[:limit])
        more = f" and {len(paths) - limit} more" if len(paths) > limit else ""
        parts.append(f"{_AREA_WORDS.get(area, area)} ({shown}{more})")
    return "; ".join(parts)


def gate_tier(*, rigor_tier: int, paths: Optional[Iterable[str]] = None,
              area_map: Optional[AreaMap] = None, grants: Iterable[str] = (),
              egress: Iterable[str] = (), explicit: Any = None, explicit_reason: str = "",
              hints: Iterable[str] = (), stage: str = "plan") -> GateTier:
    """THE ONE FUNCTION that says whether a build needs a person, and how many (tier 3 is the
    two-person rule). `paths` None means no plan yet: the tier is then rigor only, capped at 2,
    so the brief's words alone never open a person gate. `hints` (the brief's sensitive words)
    are said, never counted."""
    amap = area_map or parse_config(None)
    hint_t = tuple(dict.fromkeys(str(h) for h in hints if str(h).strip()))
    hint_s = (" The brief mentions " + ", ".join(hint_t[:4]) + "; review it, but words alone "
              "do not raise the tier.") if hint_t else ""
    rigor = max(0, min(3, int(rigor_tier or 0)))
    if paths is None:
        tier = min(rigor, 2)
        if isinstance(explicit, int) and 0 <= explicit <= 3:
            tier = explicit
            why = f"tier {tier}: the owner set it" + (f" ({explicit_reason})" if explicit_reason else "")
            return GateTier(tier, why + "." + hint_s, "explicit", {}, hint_t)
        return GateTier(tier, f"tier {tier} before the plan: rigor only, no person gate yet."
                        + hint_s, "brief", {}, hint_t)
    named = [_norm(p) for p in paths if _norm(p)]
    sensitive = amap.matches(named)
    grants_l = [str(g) for g in grants if str(g).strip()]
    egress_l = [str(h) for h in egress if str(h).strip()]
    if grants_l:
        sensitive = {**sensitive, "grants": grants_l}
    if egress_l:
        sensitive = {**sensitive, "egress": egress_l}
    what = "the plan" if stage == "plan" else "the change"
    if isinstance(explicit, int) and 0 <= explicit <= 3:
        why = f"tier {explicit}: the owner set it" + (f" ({explicit_reason})" if explicit_reason else "")
        if explicit < 3 and GOVERNANCE in sensitive:
            gov = {GOVERNANCE: sensitive[GOVERNANCE]}
            return GateTier(3, f"tier 3: {what} changes {_say(gov)}; an owner's tier "
                            f"({explicit}) does not lower a governance change.",
                            stage, sensitive, hint_t)
        return GateTier(explicit, why + "." + hint_s, "explicit", sensitive, hint_t)
    if sensitive:
        return GateTier(3, f"tier 3: {what} changes {_say(sensitive)}.", stage, sensitive, hint_t)
    tier = min(rigor, 2)
    count = f"{len(named)} file(s)" if named else "no files it names"
    return GateTier(tier, f"tier {tier}: {what} changes no declared sensitive area "
                    f"({count}).{hint_s}", stage, {}, hint_t)


def for_plan(spec: Mapping[str, Any], design: Mapping[str, Any], *, rigor_tier: int,
             root: Any = None) -> GateTier:
    """`gate_tier` for a build's plan: its named paths, the repository's declared areas, and the
    grants and egress the run asks for beyond its allow-list."""
    from .pipeline_profiles import sensitive_markers_in

    return gate_tier(
        rigor_tier=rigor_tier, paths=spec_paths(spec) + [p for p in plan_paths(design)
                                                          if p not in spec_paths(spec)],
        area_map=load(root) if root is not None else None,
        grants=_list(spec.get("requested_grants")), egress=_list(spec.get("new_egress_hosts")),
        explicit=spec.get("risk_tier"), explicit_reason=str(spec.get("risk_tier_reason") or ""),
        hints=sensitive_markers_in(dict(spec)), stage="plan")


def for_diff(spec: Mapping[str, Any], changed: Iterable[str], *, rigor_tier: int,
             root: Any = None, area_map: Optional[AreaMap] = None) -> GateTier:
    """`gate_tier` for the final diff. The owner's explicit tier does not hide a sensitive path
    the diff changes: the diff can only RAISE (callers compare against the plan's tier)."""
    return gate_tier(rigor_tier=rigor_tier, paths=list(changed),
                     area_map=area_map or (load(root) if root is not None else None),
                     stage="diff")


def raised_by_diff(plan_gate: Optional[Mapping[str, Any]], diff: GateTier) -> Optional[dict]:
    """The paths the diff changes in a sensitive area that the plan did not name, when that
    raises the tier to 3; else None."""
    before = int((plan_gate or {}).get("tier") or 0)
    if diff.tier < 3 or before >= 3:
        return None
    named = {p for ps in ((plan_gate or {}).get("sensitive") or {}).values() for p in ps}
    new = {a: [p for p in ps if p not in named] for a, ps in diff.sensitive.items()}
    new = {a: ps for a, ps in new.items() if ps}
    if not new:
        return None
    return {"from": before, "to": 3, "sensitive": new,
            "reason": f"tier 3 at the merge gate: the change touches {_say(new)}, "
                      "which the plan did not name."}


def _list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return []


__all__ = ["AreaMap", "CONFIG_FILE", "DEFAULT_AREAS", "GOVERNANCE", "GateTier", "for_diff",
           "for_plan", "gate_tier", "load", "parse_config", "paths_named", "plan_paths", "spec_paths",
           "raised_by_diff", "unmapped"]
