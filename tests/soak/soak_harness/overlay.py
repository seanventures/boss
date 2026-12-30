"""THE SCRIPTED-ENGINE OVERLAY, derived from the install's compose file, and the commands that
apply and remove it (`soak.py enable` / `soak.py disable`).

WHY DERIVED. Builds moved from the api into the `build-runner` service (#645) and the overlay,
written by hand for api and worker, did not follow: a soak build could have run in the runner on
the install's own, paid, engine. So the overlay is not a list anybody keeps. Every compose
service is classed from what it IS:

  EXECUTOR      it can run a build or an agent turn: its command is one of BOSS's build-host /
                engine entrypoints, it runs on the api / worker / runner image, it mounts a coding
                CLI's home, or it sets an engine selector. It gets the scripted engine, the
                read-only fixture, the provider lock `scripted`, every model credential blanked
                and an empty tmpfs over each CLI home (no subscription login is reachable).
  KEY HOLDER    it holds a model credential (the model gateway): every one is blanked.
  OTHER         nothing.

A service on an executor image that is NOT an executor must be named in NOT_EXECUTORS with the
reason, so a new service is an executor until somebody says otherwise (and the self-test fails
until the checked-in tests/soak/compose.scripted.yml covers it).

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
#: The coding CLIs' homes, where a subscription login lives (subscription_shield._LOGIN_FILES).
CLI_HOMES = ("/home/boss/.claude", "/home/boss/.codex", "/home/boss/.grok")
LOGIN_FILES = ("auth.json", "credentials.json", ".credentials.json", "mcp_credentials.json")
#: Services on an executor image that run no build and no agent turn, and why.
NOT_EXECUTORS = {
    "kg-mcp": "serves the knowledge graph over MCP: no engine entrypoint, no CLI home, no model key",
}
#: Model credentials by name, beyond the pattern below (an endpoint that bills is a credential).
MODEL_ENV_EXTRA = frozenset({"AZURE_OPENAI_ENDPOINT"})
#: A model credential: a provider's key or a CLI's login (never BOSS's own keys, BOSS_*).
MODEL_ENV = re.compile(r"^(?!BOSS_)[A-Z0-9_]*(API_KEY|AUTH_JSON|OAUTH_TOKEN)$")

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
# scripted, every model credential blanked and an empty tmpfs over each coding CLI's home, so no
# key and no subscription login is reachable; every other holder of a model key ({holders}) has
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
    if any(t in CLI_HOMES for t in _mount_targets(svc)):
        reasons.append("mounts a coding CLI's home")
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


def generate(doc: dict[str, Any]) -> str:
    """The overlay for this compose file, as YAML text (deterministic)."""
    cls = classify(doc)
    services: dict[str, Any] = {}
    every_key = sorted({k for keys in cls["model_env"].values() for k in keys} | MODEL_ENV_EXTRA)
    for name in cls["executors"]:
        environment = dict(SCRIPTED_ENV)
        environment.update({k: "" for k in every_key})
        volumes: list[Any] = [f"{FIXTURE_SOURCE}:{FIXTURE_TARGET}:ro"]
        volumes += [{"type": "tmpfs", "target": h} for h in CLI_HOMES]
        services[name] = {"environment": environment, "volumes": volumes}
    for name in cls["key_holders"]:
        services[name] = {"environment": {k: "" for k in cls["model_env"][name]}}
    head = HEADER.format(executors=", ".join(cls["executors"]),
                         holders=", ".join(cls["key_holders"]) or "none")
    return head + yaml.safe_dump({"services": services}, sort_keys=False, width=200)


def covered(doc: dict[str, Any], overlay: dict[str, Any]) -> list[str]:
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
        if not any(FIXTURE_TARGET in str(v) and str(v).endswith(":ro") for v in svc.get("volumes") or []):
            gaps.append(f"{name}: no read-only fixture mount")
        tmpfs = {v.get("target") for v in svc.get("volumes") or [] if isinstance(v, dict)
                 and v.get("type") == "tmpfs"}
        gaps += [f"{name}: {h} not masked" for h in CLI_HOMES if h not in tmpfs]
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
