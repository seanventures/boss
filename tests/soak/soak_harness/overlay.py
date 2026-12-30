"""THE SCRIPTED-ENGINE OVERLAY, derived from the install's compose file, and the commands that
apply and remove it (`soak.py enable` / `soak.py disable`).

WHY DERIVED. Builds moved from the api into the `build-runner` service (#645) and the overlay,
written by hand for api and worker, did not follow: a soak build could have run in the runner on
the install's own, paid, engine. So the overlay is not a list anybody keeps. Every compose
service is classed from what it IS:

  EXECUTOR      it can run a build or an agent turn: its command is one of BOSS's build-host /
                engine entrypoints, it runs on the api / worker / runner image, it mounts a coding
                CLI's home, or it sets an engine selector. It gets the scripted engine, the
                read-only fixture, the provider lock `scripted`, every model credential blanked,
                and its user's HOME masked by an empty tmpfs with every coding-CLI credential
                location under it an empty READ-ONLY tmpfs (credential_dirs).
  KEY HOLDER    it holds a model credential (the model gateway): every one is blanked.
  OTHER         nothing.

A service on an executor image that is NOT an executor must be named in NOT_EXECUTORS with the
reason, so a new service is an executor until somebody says otherwise (and the self-test fails
until the checked-in tests/soak/compose.scripted.yml covers it).

WHY READ-ONLY. An empty, writable mask was not enough (2026-12-30, laptop): BOSS itself writes a
connected CLI's login back from the secret store (cli_harness._authorise_from_file, the
subscription keepalive's codex_login.refresh_if_due), so /home/boss/.codex/auth.json reappeared
inside the fresh tmpfs. A root-owned 0555 tmpfs cannot be written by the uid BOSS runs as, so
nothing restores a login into it, and the guard's check after `enable` proves the result.

WHERE THE CREDENTIALS LIVE is derived, never kept by hand: the image's HOME (Dockerfile
`HOME=`, or the service's own HOME), every compose mount under it, every *_HOME / *_CONFIG_DIR
variable pointing under it, every coding CLI's `default_home` in the engine's CLI specs
(engine/boss_engine/services/cli_harness.py). Everything else under HOME (~/.config/*, ~/.local/
share/*, a new CLI's dot-dir) starts empty under the HOME tmpfs, which stays writable for caches
and tools, and the guard searches ALL of HOME for a login file after `enable` and before every
build, so a login that appears anywhere there still refuses the soak.

Nothing here reads a credential's value: the compose file names variables, never their values.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

#: BOSS's build-host and engine entrypoints: a service running one of these executes builds or
#: agent turns (api: in-process build host and agent chat; build-runner: every long job's build
#: host; worker: workflow agent steps; runner: coding-agent processes).
EXECUTOR_MODULES = frozenset({
    "apps.api.serve", "apps.api.build_runner", "apps.worker.boss_worker.main",
    "apps.runner.boss_runner",
})
#: Images that carry the engine and the coding CLIs (the compose `image:` names them).
EXECUTOR_IMAGE = re.compile(r"boss-community-(api|worker|runner)\b")
#: Environment a service sets only when it chooses or hosts an engine.
ENGINE_ENV = frozenset({"BOSS_CODE_AGENT_ENGINE", "BOSS_LLM_ENGINE", "BOSS_CHAT_LLM_ENGINE",
                        "BOSS_BUILD_HOST", "CLAUDE_CONFIG_DIR", "BOSS_PROVIDER_LOCK"})
#: A coding CLI's login file names (subscription_shield._LOGIN_FILES), searched for under HOME.
LOGIN_FILES = ("auth.json", "credentials.json", ".credentials.json", "mcp_credentials.json")
#: Services on an executor image that run no build and no agent turn, and why.
NOT_EXECUTORS = {
    "kg-mcp": "serves the knowledge graph over MCP: no engine entrypoint, no CLI home, no model key",
}
#: Model credentials by name, beyond the pattern below (an endpoint that bills is a credential).
MODEL_ENV_EXTRA = frozenset({"AZURE_OPENAI_ENDPOINT"})
#: A model credential: a provider's key or a CLI's login (never BOSS's own keys, BOSS_*).
MODEL_ENV = re.compile(r"^(?!BOSS_)[A-Z0-9_]*(API_KEY|AUTH_JSON|OAUTH_TOKEN)$")

#: Variables that name a CLI's home or config directory.
HOME_VAR = re.compile(r"^[A-Z0-9_]*(_HOME|_CONFIG_DIR|_CONFIG_HOME|_DATA_HOME)$")
FALLBACK_HOME = "/home/boss"
#: tmpfs modes, as compose takes them (decimal): HOME stays usable (01777), a credential location
#: is root-owned 0555, so the uid BOSS runs as cannot put a login back.
HOME_MODE, LOCKED_MODE = 0o1777, 0o555
ROOT = Path(__file__).resolve().parents[3]

FIXTURE_TARGET = "/opt/boss-soak/fixture"
FIXTURE_SOURCE = "${BOSS_SOAK_FIXTURE:?set BOSS_SOAK_FIXTURE to tests/e2e/fixtures/complex-retail}"
SCRIPTED_ENV = {
    "BOSS_SCRIPTED_ENGINE": "1",
    "BOSS_SCRIPTED_FIXTURE": f"{FIXTURE_TARGET}/store",
    "BOSS_SCRIPTED_DESIGN": f"{FIXTURE_TARGET}/design.txt",
    "BOSS_SCRIPTED_APP_DIR": "",
    "BOSS_SCRIPTED_FAULTS": "",
    # Every surface on the scripted engine (config._apply_provider_lock): the coding lanes, the
    # reviewers, the strong/low-cost routes, agent chat, meetings and discovery.
    "BOSS_PROVIDER_LOCK": "scripted",
    # The operator's real CLI logins are left exactly as they are (engine soak_mode.py): with
    # every CLI home masked, the keep-alive would otherwise mark them signed out, a restore would
    # fail and be recorded, and the operator would have to sign in again after the soak.
    "BOSS_SOAK_PAUSE_CLI_LOGINS": "1",
}

HEADER = """\
# THE SCRIPTED ENGINE ON AN INSTALL, for the soak and the restart drills (tests/soak/soak.py).
#
# GENERATED from scripts/install/community-compose.yml by tests/soak/soak_harness/overlay.py;
# never edit by hand (test_soak_harness.py fails when it falls behind the compose file). Apply
# and remove it with one command each, from any directory (refused while a heavy run holds
# ~/boss-ops/heavy.lock):
#
#   python3 tests/soak/soak.py enable  [--install ~/boss]
#   python3 tests/soak/soak.py disable [--install ~/boss]
#
# EVERY service that can run a build or an agent turn ({executors}) gets
# BOSS_SCRIPTED_ENGINE=1 with the complex-retail fixture mounted read-only, BOSS_PROVIDER_LOCK
# scripted, every model credential blanked, HOME masked by an empty tmpfs and every coding-CLI
# credential location under it an empty READ-ONLY tmpfs (BOSS cannot restore a login into it), so
# no key and no subscription login is reachable; every other holder of a model key ({holders}) has
# its keys blanked. Builds the soak starts also ask for model_config {{"default": "scripted"}}.
"""


# -- reading the compose file ------------------------------------------------------------------

def load(path: Path) -> dict[str, Any]:
    doc = yaml.safe_load(Path(path).read_text())
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        raise ValueError(f"{path}: not a compose file (no services)")
    return doc


def _env_names(svc: dict[str, Any]) -> list[str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        return [str(e).split("=", 1)[0] for e in env]
    return [str(k) for k in env]


def _mount_targets(svc: dict[str, Any]) -> list[str]:
    out = []
    for v in svc.get("volumes") or []:
        if isinstance(v, dict):
            out.append(str(v.get("target") or ""))
        else:
            parts = str(v).split(":")
            out.append(parts[1] if len(parts) > 1 else parts[0])
    return out


def _module(svc: dict[str, Any]) -> str:
    cmd = svc.get("command")
    if isinstance(cmd, list) and "-m" in cmd[:-1]:
        return str(cmd[cmd.index("-m") + 1])
    if isinstance(cmd, str):
        m = re.search(r"-m\s+(\S+)", cmd)
        return m.group(1) if m else ""
    return ""


def executor_reasons(name: str, svc: dict[str, Any]) -> list[str]:
    """Why this service can run a build or an agent turn (empty: it cannot)."""
    reasons = []
    if _module(svc) in EXECUTOR_MODULES:
        reasons.append(f"runs {_module(svc)}")
    if EXECUTOR_IMAGE.search(str(svc.get("image") or "")) and name not in NOT_EXECUTORS:
        reasons.append("runs on an engine image")
    if any(t.startswith("/home/") for t in _mount_targets(svc)):
        reasons.append("mounts into a user's home (a coding CLI's login)")
    sel = sorted(set(_env_names(svc)) & ENGINE_ENV)
    if sel:
        reasons.append("sets " + ", ".join(sel))
    return reasons


def model_env(svc: dict[str, Any]) -> list[str]:
    return sorted(n for n in _env_names(svc) if MODEL_ENV.match(n) or n in MODEL_ENV_EXTRA)


def classify(doc: dict[str, Any]) -> dict[str, Any]:
    """{"executors": [...], "key_holders": [...], "model_env": {service: [names]}}."""
    executors, holders, env = [], [], {}
    for name, svc in doc["services"].items():
        svc = svc or {}
        keys = model_env(svc)
        if executor_reasons(name, svc):
            executors.append(name)
        elif keys:
            holders.append(name)
        if keys:
            env[name] = keys
    return {"executors": executors, "key_holders": holders, "model_env": env}


def _env_map(svc: dict[str, Any]) -> dict[str, str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        return dict(str(e).split("=", 1) if "=" in str(e) else (str(e), "") for e in env)
    return {str(k): "" if v is None else str(v) for k, v in env.items()}


def image_home(root: Path = ROOT) -> str:
    """The engine image's HOME, from its Dockerfile (`HOME=/home/boss`)."""
    try:
        m = re.search(r"\bHOME=(/[^\s\\]+)", (Path(root) / "Dockerfile.community").read_text())
    except OSError:
        m = None
    return m.group(1) if m else FALLBACK_HOME


def spec_homes(root: Path = ROOT) -> tuple[list[str], list[str]]:
    """Every coding CLI's declared home (`default_home="~/.codex"`) and home variable
    (`home_env="CODEX_HOME"`), from the engine's CLI specs."""
    try:
        text = (Path(root) / "engine" / "boss_engine" / "services" / "cli_harness.py").read_text()
    except OSError:
        return [], []
    homes = sorted(set(re.findall(r'default_home="~/([^"]+)"', text)))
    envs = sorted(set(re.findall(r'home_env="([A-Z0-9_]+)"', text)))
    return homes, envs


def user_home(svc: dict[str, Any], root: Path = ROOT) -> str:
    home = _env_map(svc).get("HOME", "")
    return home if home.startswith("/") and "$" not in home else image_home(root)


def credential_dirs(svc: dict[str, Any], root: Path = ROOT) -> list[str]:
    """Every place under this service's HOME a coding CLI keeps (or BOSS writes) a login."""
    home = user_home(svc, root).rstrip("/")
    under = lambda p: p.startswith(home + "/") and p != home  # noqa: E731
    found = {t.rstrip("/") for t in _mount_targets(svc) if under(t.rstrip("/"))}
    homes, home_vars = spec_homes(root)
    env = _env_map(svc)
    for name, value in env.items():
        if (HOME_VAR.match(name) or name in home_vars) and value.startswith("/") and under(value):
            found.add(value.rstrip("/"))
    found |= {f"{home}/{h.strip('/')}" for h in homes}
    return sorted(found)


def masks(svc: dict[str, Any], root: Path = ROOT) -> list[dict[str, Any]]:
    home = user_home(svc, root).rstrip("/")
    return ([{"type": "tmpfs", "target": home, "tmpfs": {"mode": HOME_MODE}}]
            + [{"type": "tmpfs", "target": d, "tmpfs": {"mode": LOCKED_MODE}}
               for d in credential_dirs(svc, root)])


def generate(doc: dict[str, Any], root: Path = ROOT) -> str:
    """The overlay for this compose file, as YAML text (deterministic). `root` is the source tree
    (this checkout, or the install) whose Dockerfile and CLI specs say where logins live."""
    cls = classify(doc)
    services: dict[str, Any] = {}
    every_key = sorted({k for keys in cls["model_env"].values() for k in keys} | MODEL_ENV_EXTRA)
    for name in cls["executors"]:
        environment = dict(SCRIPTED_ENV)
        environment.update({k: "" for k in every_key})
        volumes: list[Any] = [f"{FIXTURE_SOURCE}:{FIXTURE_TARGET}:ro"]
        volumes += masks(doc["services"][name] or {}, root)
        services[name] = {"environment": environment, "volumes": volumes}
    for name in cls["key_holders"]:
        services[name] = {"environment": {k: "" for k in cls["model_env"][name]}}
    head = HEADER.format(executors=", ".join(cls["executors"]),
                         holders=", ".join(cls["key_holders"]) or "none")
    return head + yaml.safe_dump({"services": services}, sort_keys=False, width=200)


def covered(doc: dict[str, Any], overlay: dict[str, Any], root: Path = ROOT) -> list[str]:
    """What the overlay misses for this compose file (empty: nothing)."""
    cls = classify(doc)
    services = (overlay or {}).get("services") or {}
    gaps = []
    for name in cls["executors"]:
        svc = services.get(name) or {}
        env = svc.get("environment") or {}
        if str(env.get("BOSS_SCRIPTED_ENGINE")) != "1":
            gaps.append(f"{name}: no BOSS_SCRIPTED_ENGINE=1")
        if env.get("BOSS_PROVIDER_LOCK") != "scripted":
            gaps.append(f"{name}: no BOSS_PROVIDER_LOCK=scripted")
        if str(env.get("BOSS_SOAK_PAUSE_CLI_LOGINS")) != "1":
            gaps.append(f"{name}: no BOSS_SOAK_PAUSE_CLI_LOGINS=1 (the keep-alive would mark "
                        "the operator's login lost)")
        if not any(FIXTURE_TARGET in str(v) and str(v).endswith(":ro") for v in svc.get("volumes") or []):
            gaps.append(f"{name}: no read-only fixture mount")
        tmpfs = {v.get("target"): (v.get("tmpfs") or {}).get("mode")
                 for v in svc.get("volumes") or [] if isinstance(v, dict) and v.get("type") == "tmpfs"}
        base = doc["services"][name] or {}
        home = user_home(base, root).rstrip("/")
        if home not in tmpfs:
            gaps.append(f"{name}: HOME {home} not masked")
        for d in credential_dirs(base, root):
            if d not in tmpfs:
                gaps.append(f"{name}: {d} not masked")
            elif tmpfs[d] is None or int(tmpfs[d]) & 0o222:
                gaps.append(f"{name}: {d} masked but writable (BOSS would restore a login into it)")
    for name, keys in cls["model_env"].items():
        env = (services.get(name) or {}).get("environment") or {}
        gaps += [f"{name}: {k} not blanked" for k in keys if env.get(k, None) != ""]
    return gaps


# -- the install -------------------------------------------------------------------------------

DEFAULT_INSTALL = Path.home() / "boss"   # the installer's default location
HEAVY_LOCKS = ("heavy.lock", "heavy.lock2")


def install_compose(install: Path) -> Path:
    return Path(install) / "scripts" / "install" / "community-compose.yml"


def env_values(env_file: Path, names: Iterable[str]) -> dict[str, str]:
    """Only the NAMED, non-secret settings of an .env (the project name, the image tag)."""
    want, out = set(names), {}
    try:
        text = Path(env_file).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if m and m.group(1) in want:
            out[m.group(1)] = m.group(2).split(" #", 1)[0].strip().strip("'\"")
    return out


def heavy_lock_holder(ops_dir: Optional[Path] = None) -> Optional[str]:
    """The heavy run holding ~/boss-ops/heavy.lock (or its second slot), else None. A lock whose
    pid is gone is stale (heavy.sh reclaims it the same way) and does not count."""
    ops = Path(ops_dir or os.environ.get("BOSS_SOAK_OPS_DIR") or Path.home() / "boss-ops")
    for name in HEAVY_LOCKS:
        lock = ops / name
        if not lock.exists():
            continue
        try:
            pid = int((lock / "pid").read_text().strip())
        except (OSError, ValueError):
            return f"{lock} (no pid yet)"
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        what = ""
        try:
            what = (lock / "what").read_text().strip()[:120]
        except OSError:
            pass
        return f"{lock} (pid {pid}{': ' + what if what else ''})"
    return None


def install_files(install: Path, env_file: Path) -> list[str]:
    """The install's own -f arguments, from its one resolver (compose_files.sh), so its opt-ins
    (engine sandbox, config targets, host companion) survive the soak's recreate."""
    resolver = Path(install) / "scripts" / "install" / "compose_files.sh"
    if resolver.is_file():
        done = subprocess.run(["bash", str(resolver), str(install), str(env_file)],
                              capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            raise RuntimeError(f"compose_files.sh refused: {done.stderr.strip()[:400]}")
        args = [a for a in done.stdout.splitlines() if a.strip()]
        if args:
            return args
    return ["-f", str(install_compose(install))]


def compose_base(install: Path, project: str, files: list[str], env_file: Path,
                 overlay: Optional[Path]) -> list[str]:
    """`docker compose` exactly as the install's lifecycle runs it, from any directory: the
    project name, the project directory the compose file's relative paths are written against
    (scripts/install), the install's .env and its own -f files, then the soak overlay."""
    cmd = ["docker", "compose", "--project-name", project,
           "--project-directory", str(Path(install) / "scripts" / "install"), *files]
    if overlay is not None:
        cmd += ["-f", str(overlay)]
    return cmd + ["--env-file", str(env_file)]


def rm_command(base: list[str], services: list[str], profiles: Iterable[str]) -> list[str]:
    """Stop and remove the containers first. COMPOSE KEEPS A RECREATED CONTAINER'S VOLUMES: on
    `up --force-recreate` it carries the old container's volume mounts over to the new one at the
    same target, so the overlay's tmpfs over ~/.codex lost to the old named volume (2026-12-30,
    laptop: `docker inspect` showed `volume /home/boss/.codex` under a correct `compose config`).
    A container created from nothing takes the merged mounts as written. Named volumes are kept
    (no -v): only the containers go."""
    prof = [a for p in sorted(set(profiles)) for a in ("--profile", p)]
    return base[:2] + prof + base[2:] + ["rm", "--stop", "--force", *services]


def config_command(base: list[str], profiles: Iterable[str]) -> list[str]:
    prof = [a for p in sorted(set(profiles)) for a in ("--profile", p)]
    return base[:2] + prof + base[2:] + ["config", "--format", "json"]


def mask_problems(merged: dict[str, Any], doc: dict[str, Any], services: Iterable[str],
                  root: Path = ROOT, *, live: Optional[dict[str, dict[str, Any]]] = None) -> list[str]:
    """What is NOT masked, read from compose's own merged config (`config --format json`) or,
    with `live`, from a container's actual mounts ({target: {"type", "mode"}}). Every credential
    location must be a tmpfs nobody but root can write, and HOME a tmpfs."""
    out = []
    for name in services:
        base = doc["services"].get(name) or {}
        if live is not None:
            mounts = live.get(name) or {}
        else:
            mounts = {}
            for v in ((merged.get("services") or {}).get(name) or {}).get("volumes") or []:
                mounts[str(v.get("target"))] = {"type": v.get("type"),
                                               "mode": (v.get("tmpfs") or {}).get("mode")}
        home = user_home(base, root).rstrip("/")
        if (mounts.get(home) or {}).get("type") != "tmpfs":
            out.append(f"{name}: HOME {home} is not a tmpfs")
        for d in credential_dirs(base, root):
            m = mounts.get(d) or {}
            if m.get("type") != "tmpfs":
                out.append(f"{name}: {d} is a {m.get('type') or 'missing'} mount, not the masking tmpfs")
            elif m.get("mode") is None or int(m["mode"]) & 0o222:
                out.append(f"{name}: {d} is a writable tmpfs")
    return out


def up_command(base: list[str], services: list[str], profiles: Iterable[str]) -> list[str]:
    prof = [a for p in sorted(set(profiles)) for a in ("--profile", p)]
    return base[:2] + prof + base[2:] + ["up", "-d", "--no-deps", "--no-build", "--force-recreate",
                                         *services]


def profiles_of(doc: dict[str, Any], services: Iterable[str]) -> list[str]:
    return sorted({p for s in services for p in (doc["services"].get(s) or {}).get("profiles") or []})


if __name__ == "__main__":
    # Regenerate the checked-in overlay from this checkout's compose file.
    _here = Path(__file__).resolve().parents[1]
    _doc = load(_here.parents[1] / "scripts" / "install" / "community-compose.yml")
    (_here / "compose.scripted.yml").write_text(generate(_doc))
    print(f"wrote {_here / 'compose.scripted.yml'}: executors {', '.join(classify(_doc)['executors'])}")
