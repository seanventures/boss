#!/usr/bin/env python3
"""THE HOST SELF-INSTALLER: BOSS installs its own approved fixes, and only those.

BOSSAPP-571, docs/product/BOSS_FIXES_ITSELF.md §6.4, §6.5, decisions 1 and 2. Run on the HOST
(never in a container: nothing in a container can build images or restart services, by design,
and the Docker socket is never mounted into one). `boss self-fix …` runs it.

    seed                       record where BOSS was installed from (.boss/selfsrc/install.json)
                               and clone the checkout into its self-source mirror; install.sh
                               runs it on every install and upgrade
    enroll                     mint this installer's own key (sys_self_installer), kept 0600
    enable [--auto]            enroll (when it has no key or BOSS refuses it) and run `watch` as
                               a user service; install.sh runs `--auto` on a development install
                               (a host never set up, nobody opted out)
    opt-out                    keep every installer run from enrolling this host again
    watch [--once]             poll BOSS for tickets every 10 s and run them (opt-in service)
    install SFX                run that self-fix's install now (the "run this command" fallback)
    remove SFX                 run an approved removal of one installed fix (a rebuild without it)
    remove-all                 run an approved removal of every local fix (the plain release)
    watch --install-service    run `watch` as a user service (launchd on macOS, systemd --user on
                               Linux), started now and at login; --remove-service undoes it
    status                     what is installed on the local stack
    plan-upgrade --to REF      each installed fix against a release: dropped, carried, rework
    restack --to REF           after an upgrade to REF: re-apply the carried fixes on it

A TICKET IS THE ONLY ORDER IT TAKES. It is an EdDSA-signed JWS from BOSS (the install's own
signing key, verified here against BOSS's published JWKS with a dependency-free Ed25519), bound
to one approved decision, one base, one fix commit and its tree, single use (BOSS refuses a
second take), expiring in an hour. Before anything changes it re-reads that the decision is
approved, that the stack head is the ticket's base, and that the fix commit it fetched (a git
bundle) has exactly the tree BOSS's gates ran on and the base as its parent. It executes
nothing else: no command, path or image name comes from a ticket.

INSTALL PHASES (each reported to BOSS, shown live on the parked step):
    backup   scripts/install/backup.sh                                on failure: nothing changed
    apply    the fix on refs/boss/stack/<release> + the stack worktree on failure: ref restored
    build    images from the stack worktree; the current ones kept as :prev  failure: nothing restarted
    start    compose up with the new images                           on failure: roll back
    health   the API answers with the new stack head, the worker beats, no restart loop, the job
             error rate no worse than the hour before, for the health window   failure: roll back
    done     BOSS_STACK_REF / BOSS_STACK_HEAD recorded in .boss-release and .env

ROLLBACK re-tags :prev, starts it, checks it, and moves the stack ref back: never a rebuild,
never code from the fix (this file is `never`-protected for self-fixes). The checkout's HEAD is
never moved: it stays on the release, so upgrade.sh's fast-forward rule holds for the base.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import plistlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

TICKET_TYP = "boss-self-fix-ticket+jwt"
SERVICES = ("api", "worker", "mcp-tools", "egress", "web")
STACK_WORKTREE = ".boss/stack-worktree"
MIRROR = ".boss/selfsrc/boss.git"
KEY_FILE = ".boss/self-installer.key"
RECORD = ".boss/selfsrc/install.json"
POLL_SECONDS = 10


class Refused(RuntimeError):
    """The installer will not run this ticket (and changed nothing)."""


class PhaseFailed(RuntimeError):
    def __init__(self, phase: str, detail: str):
        super().__init__(f"{phase}: {detail}")
        self.phase = phase
        self.detail = detail


# ── Ed25519 verification (RFC 8032 §5.1.7), no dependencies ──────────────────────────────────

_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(a: tuple, b: tuple) -> tuple:
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    aa = (y1 - x1) * (y2 - x2) % _P
    bb = (y1 + x1) * (y2 + x2) % _P
    cc = t1 * 2 * _D * t2 % _P
    dd = z1 * 2 * z2 % _P
    e, f, g, h = bb - aa, dd - cc, dd + cc, bb + aa
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s: int, point: tuple) -> tuple:
    out = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            out = _add(out, point)
        point = _add(point, point)
        s >>= 1
    return out


def _recover_x(y: int, sign: int) -> Optional[int]:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _decompress(raw: bytes) -> Optional[tuple]:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


_GY = 4 * pow(5, _P - 2, _P) % _P
_G = (_recover_x(_GY, 0), _GY, 1, _recover_x(_GY, 0) * _GY % _P)


def _equal(a: tuple, b: tuple) -> bool:
    x1, y1, z1, _ = a
    x2, y2, z2, _ = b
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def ed25519_verify(public: bytes, message: bytes, signature: bytes) -> bool:
    if len(public) != 32 or len(signature) != 64:
        return False
    a = _decompress(public)
    r = _decompress(signature[:32])
    if a is None or r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _Q:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % _Q
    return _equal(_mul(s, _G), _add(r, _mul(h, a)))


def _b64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_ticket(token: str, jwks: dict[str, Any], *, now: Optional[float] = None
                  ) -> dict[str, Any]:
    """The ticket's claims, or Refused. Algorithm, type and kid are checked before the key is
    looked up; the key comes only from BOSS's published key set."""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        raise Refused("the ticket is not a signed token")
    try:
        header = json.loads(_b64u(parts[0]))
        claims = json.loads(_b64u(parts[1]))
        signature = _b64u(parts[2])
    except (ValueError, TypeError) as error:
        raise Refused(f"the ticket does not parse ({error})") from error
    if header.get("alg") != "EdDSA" or header.get("typ") != TICKET_TYP or "crit" in header:
        raise Refused("the ticket is not a BOSS self-fix ticket (algorithm or type)")
    key = next((k for k in jwks.get("keys") or [] if k.get("kid") == header.get("kid")
                and k.get("kty") == "OKP" and k.get("crv") == "Ed25519"), None)
    if key is None:
        raise Refused("the ticket was signed by a key BOSS does not publish")
    if not ed25519_verify(_b64u(key["x"]), f"{parts[0]}.{parts[1]}".encode(), signature):
        raise Refused("the ticket's signature is not BOSS's")
    moment = time.time() if now is None else now
    if claims.get("typ") != "self_fix_ticket" or claims.get("kind") not in (
            "install", "rollback", "remove", "remove_all"):
        raise Refused("the ticket is not an install order")
    if int(claims.get("exp") or 0) < moment:
        raise Refused("the ticket expired")
    if int(claims.get("iat") or 0) > moment + 120:
        raise Refused("the ticket is from the future")
    for field in ("ticket_id", "sfx_id", "decision_id", "base_sha", "fix_commit_sha",
                  "fix_tree_sha", "stack_ref", "release"):
        if not claims.get(field):
            raise Refused(f"the ticket has no {field}")
    for field in ("base_sha", "fix_commit_sha", "fix_tree_sha"):
        if not re.fullmatch(r"[0-9a-f]{40}", str(claims[field])):
            raise Refused(f"the ticket's {field} is not a commit id")
    if not re.fullmatch(r"refs/boss/stack/[A-Za-z0-9._-]+", str(claims["stack_ref"])):
        raise Refused("the ticket names a ref that is not a BOSS stack")
    return claims


# ── the host ─────────────────────────────────────────────────────────────────────────────────

class Host:
    """The install directory, its git, its Docker, its BOSS API. Every command it runs is fixed
    here; `docker` and `backup` may be replaced by a test (BOSS_SELF_FIX_DOCKER,
    BOSS_SELF_FIX_BACKUP) and nothing else can be."""

    def __init__(self, install_dir: Path, *, api: Optional[str] = None,
                 key: Optional[str] = None, out: Callable[[str], None] = print):
        self.dir = Path(install_dir).resolve()
        self.out = out
        self.env_file = self.dir / ".env"
        self.release_file = self.dir / ".boss-release"
        self._api = api
        self._key = key
        self.docker = shlex.split(os.environ.get("BOSS_SELF_FIX_DOCKER") or "docker")

    # -- small helpers --------------------------------------------------------------------
    def env_value(self, name: str) -> str:
        try:
            for line in self.env_file.read_text(encoding="utf-8").splitlines():
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip()
        except OSError:
            pass
        return ""

    def set_env(self, path: Path, values: dict[str, str]) -> None:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        seen = set()
        out = []
        for line in lines:
            name = line.split("=", 1)[0]
            if name in values:
                out.append(f"{name}={values[name]}")
                seen.add(name)
            else:
                out.append(line)
        out += [f"{k}={v}" for k, v in values.items() if k not in seen]
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600 if path.name == ".env" else 0o644)
        tmp.replace(path)

    def git(self, *args: str, cwd: Optional[Path] = None, check: bool = True) -> str:
        done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args],
                              cwd=str(cwd or self.dir), capture_output=True, text=True)
        if check and done.returncode != 0:
            raise PhaseFailed("git", (done.stderr or done.stdout).strip()[-400:])
        return done.stdout.strip()

    def run(self, argv: list[str], *, env: Optional[dict[str, str]] = None, timeout: int = 3600,
            cwd: Optional[Path] = None) -> tuple[int, str]:
        merged = {**os.environ, **(env or {})}
        try:
            done = subprocess.run(argv, cwd=str(cwd or self.dir), env=merged, text=True,
                                  capture_output=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            return 124, str(error)
        return done.returncode, ((done.stdout or "") + (done.stderr or ""))[-4000:]

    def compose_env(self) -> dict[str, str]:
        project = os.environ.get("COMPOSE_PROJECT_NAME") or "boss-community"
        return {"COMPOSE_PROJECT_NAME": project,
                "BOSS_COMMUNITY_IMAGE_TAG": os.environ.get("BOSS_COMMUNITY_IMAGE_TAG") or project}

    def compose_files(self, compose_file: Optional[Path] = None) -> list[str]:
        """The `-f` arguments from THE ONE RESOLVER (scripts/install/compose_files.sh), which every
        lifecycle path uses: the base file, plus the engine inner-sandbox overlay when this
        install's .env opts in. Without it a self-fix install recreated api and worker on the
        default profile and Codex's sandbox stopped again. A build from a worktree passes its own
        base file; the overlay is still this install's."""
        base = str(compose_file or self.dir / "scripts/install/community-compose.yml")
        resolver = self.dir / "scripts/install/compose_files.sh"
        if not resolver.exists():
            return ["-f", base]
        try:
            done = subprocess.run(["bash", str(resolver), str(self.dir), str(self.env_file)],
                                  text=True, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"compose_files.sh could not run: {error}") from error
        if done.returncode != 0:
            raise RuntimeError((done.stderr or done.stdout or "compose_files.sh failed").strip())
        files = done.stdout.splitlines()
        files[1] = base
        return files

    def ensure_worker_mem_limit(self) -> None:
        """`up` (re)creates the worker: its memory cap goes into .env first when absent
        (scripts/install/worker_mem_limit.sh, BOSSAPP-1540), measured on this install's Docker.
        Best effort: the helper never fails and never rewrites .env."""
        # Then every other container's cap (host_mem_limits.sh, Phase 0b-B).
        for name in ("worker_mem_limit.sh", "host_mem_limits.sh"):
            helper = self.dir / "scripts/install" / name
            if not helper.is_file():
                continue
            try:
                subprocess.run(["bash", str(helper), str(self.env_file)], text=True,
                               capture_output=True, timeout=60, stdin=subprocess.DEVNULL,
                               env={**os.environ, "BOSS_DOCKER_CMD": " ".join(self.docker)})
            except (OSError, subprocess.TimeoutExpired):
                pass

    def compose(self, *args: str, compose_file: Optional[Path] = None,
                project_dir: Optional[Path] = None, env: Optional[dict[str, str]] = None
                ) -> tuple[int, str]:
        profiles: list[str] = []
        if self.env_value("BOSS_COMMUNITY_WEB_ENABLED") != "0":
            profiles += ["--profile", "web"]
        if self.env_value("BOSS_COMMUNITY_SECRET_STORE") == "infisical":
            profiles += ["--profile", "secrets"]
        try:
            files = self.compose_files(compose_file)
        except RuntimeError as error:
            return 1, str(error)
        if args and args[0] == "up":
            self.ensure_worker_mem_limit()
        argv = [*self.docker, "compose", *files,
                *(["--project-directory", str(project_dir)] if project_dir else []),
                "--env-file", str(self.env_file), *profiles, *args]
        return self.run(argv, env={**self.compose_env(), **(env or {})})

    def build_images(self, *, project_dir: Path,
                     env: Optional[dict[str, str]] = None) -> tuple[int, str]:
        """Build the images of a source tree (the stack worktree) the installer's way
        (BOSSAPP-1458). WHAT RUNS ON THIS HOST IS THE RELEASE'S, never the tree's: build_images.sh
        and the base compose file are read from the release checkout, and the tree is only the
        build context (`--project-directory`). A tree whose fixes touch a host-effect path is
        refused before anything builds (`host_effect_changes`)."""
        tree = project_dir.parent.parent
        touched = host_effect_changes(self, self.release_sha(), "HEAD", cwd=tree)
        if touched:
            return 1, refusal_for(touched)
        compose_file = self.dir / "scripts/install/community-compose.yml"
        script = self.dir / "scripts/install/build_images.sh"
        if not script.is_file():
            return self.compose("build", compose_file=compose_file, project_dir=project_dir, env=env)
        profiles: list[str] = []
        if self.env_value("BOSS_COMMUNITY_WEB_ENABLED") != "0":
            profiles += ["--profile", "web"]
        if self.env_value("BOSS_COMMUNITY_SECRET_STORE") == "infisical":
            profiles += ["--profile", "secrets"]
        try:
            files = self.compose_files(compose_file)
        except RuntimeError as error:
            return 1, str(error)
        argv = ["bash", str(script), "--dir", str(self.dir), "--",
                *self.docker, "compose", *files, "--project-directory", str(project_dir),
                "--env-file", str(self.env_file), *profiles]
        return self.run(argv, env={**self.compose_env(), **(env or {})})

    # -- the API --------------------------------------------------------------------------
    def api_url(self) -> str:
        if self._api:
            return self._api.rstrip("/")
        bind, port = self.env_value("BOSS_API_BIND"), self.env_value("BOSS_API_PORT") or "8000"
        if bind in ("", "127.0.0.1", "0.0.0.0"):
            return f"http://127.0.0.1:{port}"
        return f"http://[{bind}]:{port}" if ":" in bind else f"http://{bind}:{port}"

    def key(self) -> str:
        if self._key:
            return self._key
        value = (os.environ.get("BOSS_SELF_INSTALLER_KEY") or "").strip()
        if value:
            return value
        path = self.dir / KEY_FILE
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise Refused("this host has no self-installer key yet: run `boss self-fix enroll`"
                          ) from error

    def call(self, method: str, path: str, body: Optional[dict] = None, *,
             auth: bool = True, timeout: int = 30) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.api_url() + path, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if auth:
            request.add_header("Authorization", f"Bearer {self.key()}")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            detail = error.read()[:500].decode("utf-8", "replace")
            raise Refused(f"BOSS answered {error.code}: {detail}") from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise Refused(f"BOSS did not answer at {self.api_url()} ({error})") from error

    def report(self, ticket_id: str, phase: str, ok: bool, detail: str = "",
               stack_head: Optional[str] = None) -> None:
        self.out(f"  {phase}: {'ok' if ok else 'FAILED'}{' — ' + detail[:200] if detail else ''}")
        try:
            self.call("POST", f"/v1/self-fixes/tickets/{ticket_id}/report",
                      {"phase": phase, "ok": ok, "detail": detail[:1500],
                       **({"stack_head": stack_head} if stack_head else {})})
        except Refused as error:
            self.out(f"  (BOSS did not take the report: {error})")

    # -- the stack ------------------------------------------------------------------------
    def release_sha(self) -> str:
        return self.git("rev-parse", "HEAD")

    def stack_head(self, ref: str) -> str:
        found = self.git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False)
        return found or self.release_sha()

    def worktree(self) -> Path:
        return self.dir / STACK_WORKTREE

    def checkout_stack(self, commit: str) -> None:
        wt = self.worktree()
        if (wt / ".git").exists():
            self.git("checkout", "-q", "--detach", "--force", commit, cwd=wt)
        else:
            wt.parent.mkdir(parents=True, exist_ok=True)
            self.git("worktree", "add", "-q", "--detach", "--force", str(wt), commit)

    def images(self) -> list[str]:
        tag = self.compose_env()["BOSS_COMMUNITY_IMAGE_TAG"]
        project = self.compose_env()["COMPOSE_PROJECT_NAME"]
        out = []
        for service in SERVICES:
            name = f"{project}-{service}:{tag}"
            code, _ = self.run([*self.docker, "image", "inspect", name])
            if code == 0:
                out.append(name)
        return out

    def keep_previous(self) -> list[str]:
        kept = []
        for image in self.images():
            prev = image.rsplit(":", 1)[0] + ":prev"
            code, said = self.run([*self.docker, "tag", image, prev])
            if code != 0:
                raise PhaseFailed("build", f"could not keep {image} as :prev ({said[-200:]})")
            kept.append(prev)
        return kept

    def restore_previous(self) -> None:
        tag = self.compose_env()["BOSS_COMMUNITY_IMAGE_TAG"]
        project = self.compose_env()["COMPOSE_PROJECT_NAME"]
        restored = 0
        for service in SERVICES:
            prev = f"{project}-{service}:prev"
            code, _ = self.run([*self.docker, "image", "inspect", prev])
            if code != 0:
                continue
            code, said = self.run([*self.docker, "tag", prev, f"{project}-{service}:{tag}"])
            if code != 0:
                raise PhaseFailed("rollback", f"could not put {prev} back ({said[-200:]})")
            restored += 1
        if not restored:
            raise PhaseFailed("rollback", "there are no :prev images to put back")

    def restart_counts(self) -> dict[str, int]:
        out = {}
        for service in ("api", "worker"):
            code, said = self.compose("ps", "-q", service)
            ids = [i for i in said.split() if re.fullmatch(r"[0-9a-f]{6,}", i)]
            if code != 0 or not ids:
                continue
            code, count = self.run([*self.docker, "inspect", "-f", "{{.RestartCount}}", ids[0]])
            if code == 0 and count.strip().isdigit():
                out[service] = int(count.strip())
        return out

    def healthy(self, stack_head: str, *, minutes: float, settle: int = 90) -> None:
        """The health window, or PhaseFailed('health', why)."""
        window = float(os.environ.get("BOSS_SELF_FIX_HEALTH_SECONDS") or minutes * 60)
        poll = float(os.environ.get("BOSS_SELF_FIX_HEALTH_POLL") or 15)
        settle = int(os.environ.get("BOSS_SELF_FIX_SETTLE_SECONDS") or settle)
        deadline = time.time() + settle
        report: dict[str, Any] = {}
        while True:
            try:
                self.call("GET", "/health", auth=False, timeout=10)
                report = self.call("GET", "/v1/self-fixes/health", timeout=10)
                if report.get("stack_head") == stack_head:
                    break
                why = f"BOSS answers as {str(report.get('stack_head'))[:12]}, not {stack_head[:12]}"
            except Refused as error:
                why = str(error)
            if time.time() > deadline:
                raise PhaseFailed("health", f"the API did not come back as the new build in "
                                            f"{settle}s ({why})")
            time.sleep(min(poll, 5))
        restarts = self.restart_counts()
        end = time.time() + window
        while True:
            heartbeat = report.get("worker_heartbeat_age_seconds")
            if heartbeat is not None and float(heartbeat) > 120:
                raise PhaseFailed("health", f"the worker has not beaten for {int(heartbeat)}s")
            if report.get("regressed"):
                raise PhaseFailed("health", f"the job error rate went from "
                                            f"{report.get('error_rate_before')} to "
                                            f"{report.get('error_rate')}")
            now = self.restart_counts()
            looping = [s for s, n in now.items() if n > restarts.get(s, n)]
            if looping:
                raise PhaseFailed("health", f"{', '.join(looping)} restarted during the window")
            if time.time() >= end:
                return
            time.sleep(poll)
            try:
                self.call("GET", "/health", auth=False, timeout=10)
                report = self.call("GET", "/v1/self-fixes/health", timeout=10)
            except Refused as error:
                raise PhaseFailed("health", str(error)) from error
            if report.get("stack_head") != stack_head:
                raise PhaseFailed("health", "BOSS stopped answering as the new build")

    def record(self, ref: str, head: str) -> None:
        values = {"BOSS_STACK_REF": ref, "BOSS_STACK_HEAD": head}
        self.set_env(self.release_file, values)
        self.set_env(self.env_file, {"BOSS_STACK_HEAD": head})
        # The next self-fix starts from this stack head, so the mirror must hold it. Best
        # effort: a stale mirror is said on Govern › Self-fix, never a failed install.
        try:
            seed_mirror(self)
        except (PhaseFailed, OSError) as error:
            self.out(f"  (the self-fix source mirror was not refreshed: {error})")


# ── what a fix may not change on this host ───────────────────────────────────────────────────

#: The paths THIS HOST executes or that decide what it executes, refused whatever BOSS's API
#: says: the API's own gate (the never-list) is no defence if the API or its database (which
#: holds the ticket signing key) is compromised. The floor, always; plus every `never` glob of
#: packages/specpack/policies/self_fix_paths.yaml AS THE RELEASE CHECKOUT HAS IT (never a copy
#: from the API). A fix touching one is installed by a person, by hand, never by a ticket.
HOST_EFFECT_FLOOR = (
    "install.sh", "Makefile", "scripts/install/**", "scripts/sandbox/**", "scripts/*.sh",
    "**/*compose*.yml", "**/*compose*.yaml", "**/Dockerfile*", "**/.dockerignore", ".boss/**",
    ".env*", "packages/specpack/policies/**", ".git*", "**/.gitattributes", "**/.gitmodules",
)
POLICY_FILE = "packages/specpack/policies/self_fix_paths.yaml"


def _glob_re(pattern: str) -> "re.Pattern[str]":
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    # Case-folded: on a case-insensitive filesystem (macOS) `dockerfile.community` IS
    # Dockerfile.community once checked out.
    return re.compile(out + r"\Z", re.I)


def host_effect_globs(host: "Host") -> list[str]:
    """The floor plus the release checkout's `never` path globs (hunk rules `path#group` are
    engine code the API's gate judges; the host refuses the whole file only for its floor)."""
    globs = list(HOST_EFFECT_FLOOR)
    in_never = False
    for line in _read_lines(host.dir / POLICY_FILE):
        if re.match(r"^[A-Za-z_][\w-]*:", line):
            in_never = line.startswith("never:")
            continue
        found = re.match(r"^\s+-\s+(\"[^\"]+\"|'[^']+'|[^\s#]+)", line) if in_never else None
        if found:
            rule = found.group(1).strip("\"'")
            if "#" not in rule:
                globs.append(rule)
    return globs


def host_effect_changes(host: "Host", base: str, head: str, *,
                        cwd: Optional[Path] = None) -> list[str]:
    """Every path `base..head` changes (a rename is its delete and its add) that this host
    refuses, matched without regard to case. A tree holding two paths that differ only by case
    is refused whole: checked out on a case-insensitive filesystem, one silently becomes the
    other."""
    where = cwd or host.dir
    listing = host.git("diff", "-z", "--name-only", "--no-renames", f"{base}..{head}", cwd=where)
    paths = {p for p in listing.split("\0") if p}
    rules = [_glob_re(g) for g in host_effect_globs(host)]
    touched = {p for p in paths if any(r.match(p) for r in rules)}
    seen: dict[str, str] = {}
    for path in host.git("ls-tree", "-r", "-z", "--name-only", head, cwd=where).split("\0"):
        if not path:
            continue
        other = seen.setdefault(path.lower(), path)
        if other != path:
            touched.update({other, f"{path} (differs from {other} only by case)"})
    return sorted(touched)


def refusal_for(touched: list[str]) -> str:
    shown = ", ".join(touched[:5]) + (f" and {len(touched) - 5} more" if len(touched) > 5 else "")
    return (f"this fix changes what this host runs ({shown}); the self-installer never "
            "installs that from a ticket: a person reviews and installs it by hand")


# ── one ticket ───────────────────────────────────────────────────────────────────────────────

def _fetch_fix(host: Host, claims: dict[str, Any], bundle_b64: Optional[str]) -> None:
    if not bundle_b64:
        raise Refused("BOSS sent no commit for this ticket")
    fd, name = tempfile.mkstemp(prefix="boss-self-fix-", suffix=".bundle")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(base64.b64decode(bundle_b64))
        host.git("bundle", "verify", "-q", name)
        branch = str(claims.get("branch") or "")
        if not re.fullmatch(r"boss/self-fix/[A-Za-z0-9._/-]+", branch):
            raise Refused("the ticket names a branch that is not a self-fix branch")
        host.git("fetch", "-q", name, f"+refs/heads/{branch}:refs/heads/{branch}")
    finally:
        Path(name).unlink(missing_ok=True)
    commit = host.git("rev-parse", f"refs/heads/{branch}^{{commit}}")
    if commit != claims["fix_commit_sha"]:
        raise Refused("the fix BOSS sent is not the commit the ticket names")
    tree = host.git("rev-parse", f"{commit}^{{tree}}")
    if tree != claims["fix_tree_sha"]:
        raise Refused("the fix's tree is not the one BOSS's gates ran on")
    parent = host.git("rev-parse", f"{commit}^")
    if parent != claims["base_sha"]:
        raise Refused("the fix is not built on the ticket's base")


def take_and_check(host: Host, ticket: dict[str, Any], jwks: dict[str, Any]
                   ) -> tuple[dict[str, Any], Optional[str]]:
    """Verify the ticket, take it ONCE, re-read its decision. (claims, the bundle)."""
    claims = verify_ticket(ticket["token"], jwks)
    if claims["ticket_id"] != ticket.get("ticket_id"):
        raise Refused("the ticket's id does not match its listing")
    taken = host.call("POST", f"/v1/self-fixes/tickets/{claims['ticket_id']}/take", {})
    if taken.get("token") != ticket["token"]:
        raise Refused("BOSS handed back a different ticket than the one verified")
    if taken.get("decision_status") != "approved":
        raise Refused(f"the decision behind this ticket is {taken.get('decision_status')!r}, "
                      "not approved")
    return claims, taken.get("bundle_b64")


def install(host: Host, claims: dict[str, Any], bundle_b64: Optional[str]) -> str:
    """The install phases. Returns the new stack head; raises PhaseFailed (after rolling back
    whatever it had started) or Refused (nothing changed)."""
    ticket_id = claims["ticket_id"]
    ref = claims["stack_ref"]
    base = claims["base_sha"]
    fix = claims["fix_commit_sha"]
    current = host.stack_head(ref)
    if current != base:
        raise Refused(f"the stack moved: its head is {current[:12]}, the ticket's base is "
                      f"{base[:12]}; BOSS checks the fix again on the new stack")
    _fetch_fix(host, claims, bundle_b64)
    touched = host_effect_changes(host, base, fix)
    if touched:
        raise Refused(refusal_for(touched))
    backup = os.environ.get("BOSS_SELF_FIX_BACKUP")
    argv = shlex.split(backup) if backup else ["bash", str(host.dir / "scripts/install/backup.sh"),
                                               "--dir", str(host.dir)]
    code, said = host.run(argv, timeout=1800)
    host.report(ticket_id, "backup", code == 0, said.strip().splitlines()[-1] if said.strip()
                else "")
    if code != 0:
        raise PhaseFailed("backup", said[-300:])
    # APPLY: the stack ref moves from the base to the fix (compare-and-swap) and the stack
    # worktree checks it out. The checkout's own HEAD never moves.
    previous_ref = host.git("rev-parse", "-q", "--verify", ref, check=False)
    host.git("update-ref", "-m", f"self-fix {claims['sfx_id']}", ref, fix,
             previous_ref or "0" * 40)
    try:
        host.checkout_stack(fix)
    except PhaseFailed as error:
        _restore_ref(host, ref, previous_ref)
        host.report(ticket_id, "apply", False, error.detail)
        raise PhaseFailed("apply", error.detail) from error
    host.report(ticket_id, "apply", True, f"{ref} → {fix[:12]}")
    # BUILD from the stack worktree; the running images are kept as :prev first.
    try:
        host.keep_previous()
        wt = host.worktree()
        code, said = host.build_images(project_dir=wt / "scripts/install",
                                  env={"BOSS_SOURCE_SHA": host.release_sha(),
                                       "BOSS_STACK_HEAD": fix})
        if code != 0:
            raise PhaseFailed("build", said[-600:])
    except PhaseFailed as error:
        _restore_ref(host, ref, previous_ref)
        host.checkout_stack(previous_ref or host.release_sha())
        host.report(ticket_id, "build", False, error.detail)
        raise
    host.report(ticket_id, "build", True)
    # START with the new images; from here a failure puts the previous build back.
    host.set_env(host.env_file, {"BOSS_STACK_HEAD": fix})
    code, said = host.compose("up", "-d", "--no-build", env={"BOSS_STACK_HEAD": fix})
    if code != 0:
        host.report(ticket_id, "start", False, said[-300:])
        rollback(host, claims, previous_head=base, previous_ref=previous_ref,
                 trigger=f"start failed: {said[-200:]}")
        raise PhaseFailed("start", said[-300:])
    host.report(ticket_id, "start", True, stack_head=fix)
    try:
        host.healthy(fix, minutes=float(claims.get("health_minutes") or 10))
    except PhaseFailed as error:
        host.report(ticket_id, "health", False, error.detail)
        rollback(host, claims, previous_head=base, previous_ref=previous_ref,
                 trigger=f"health: {error.detail}")
        raise
    host.report(ticket_id, "health", True, stack_head=fix)
    host.record(ref, fix)
    host.report(ticket_id, "done", True, stack_head=fix)
    return fix


def _restore_ref(host: Host, ref: str, previous: str) -> None:
    if previous:
        host.git("update-ref", ref, previous, check=False)
    else:
        host.git("update-ref", "-d", ref, check=False)


def rollback(host: Host, claims: dict[str, Any], *, previous_head: str,
             previous_ref: Optional[str], trigger: str) -> None:
    """R7: :prev back, started, checked, the stack ref moved back. Reported as `rollback`."""
    ticket_id = claims["ticket_id"]
    ref = claims["stack_ref"]
    try:
        host.restore_previous()
        host.set_env(host.env_file, {"BOSS_STACK_HEAD": previous_head})
        code, said = host.compose("up", "-d", "--no-build", env={"BOSS_STACK_HEAD": previous_head})
        if code != 0:
            raise PhaseFailed("rollback", f"the previous build did not start: {said[-300:]}")
        host.healthy(previous_head, minutes=0, settle=120)
        _restore_ref(host, ref, previous_ref or "")
        host.checkout_stack(previous_head)
        host.record(ref, previous_head)
    except PhaseFailed as error:
        host.report(ticket_id, "rollback", False, f"{error.detail} — restore the backup: "
                                                  "scripts/install/restore.sh")
        raise
    host.report(ticket_id, "rollback", True, f"{trigger}; {previous_head[:12]} is running again",
                stack_head=previous_head)


def run_rollback_ticket(host: Host, claims: dict[str, Any]) -> None:
    """A rollback ticket: BOSS saw the fix not hold. Only the top of the stack can be put back
    this way (its :prev images are the build before it)."""
    ref = claims["stack_ref"]
    fix = claims["fix_commit_sha"]
    if host.stack_head(ref) != fix:
        raise Refused("this fix is not the top of the stack, so :prev is not the build before "
                      "it; Remove it instead (a rebuild without it)")
    rollback(host, claims, previous_head=claims["base_sha"],
             previous_ref=claims["base_sha"] if claims["base_sha"] != host.release_sha() else "",
             trigger=str(claims.get("trigger") or "BOSS asked for a rollback"))


def _cherry_pick(host: Host, commit: str, wt: Path) -> Optional[str]:
    """Apply one fix commit on the stack worktree; None, or why it did not apply."""
    done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "cherry-pick",
                           "--allow-empty", commit], cwd=str(wt), capture_output=True, text=True,
                          env={**os.environ, "GIT_COMMITTER_NAME": "BOSS",
                               "GIT_COMMITTER_EMAIL": "boss@boss.invalid"})
    if done.returncode == 0:
        return None
    subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(wt), capture_output=True)
    return (done.stderr or done.stdout).strip()[-300:] or "it does not apply"


def remove(host: Host, claims: dict[str, Any]) -> str:
    """A `remove` / `remove_all` ticket (spec §6.5): rebuild the stack WITHOUT the fixes it names
    (all of them: the plain release), on the same phases as an install — backup, apply (the new
    stack on the worktree, the stack ref moved with compare-and-swap), build (the running images
    kept as :prev), start, health, done — and the current build put back if start or health
    fails. Returns the new stack head."""
    ticket_id = claims["ticket_id"]
    ref = claims["stack_ref"]
    release = host.release_sha()
    current = host.stack_head(ref)
    fixes = stack_fixes(host, ref)
    if claims["kind"] == "remove_all":
        keep: list[dict[str, Any]] = []
    else:
        targets = {str(x) for x in claims.get("remove") or [claims["sfx_id"]]}
        if not any(f["self_fix_id"] in targets for f in fixes):
            raise Refused("the fix this ticket removes is not on the local stack")
        keep = [f for f in fixes if f["self_fix_id"] not in targets]
    if not fixes:
        raise Refused("no local fixes are installed; there is nothing to remove")
    backup = os.environ.get("BOSS_SELF_FIX_BACKUP")
    argv = shlex.split(backup) if backup else ["bash", str(host.dir / "scripts/install/backup.sh"),
                                               "--dir", str(host.dir)]
    code, said = host.run(argv, timeout=1800)
    host.report(ticket_id, "backup", code == 0, said.strip().splitlines()[-1] if said.strip()
                else "")
    if code != 0:
        raise PhaseFailed("backup", said[-300:])
    # APPLY: the release, then every fix that stays, in their order.
    host.checkout_stack(release)
    wt = host.worktree()
    for fix in keep:
        why = _cherry_pick(host, fix["commit"], wt)
        if why:
            host.checkout_stack(current)
            host.report(ticket_id, "apply", False, f"{fix['self_fix_id']} does not apply "
                                                   f"without the removed fix: {why}")
            raise PhaseFailed("apply", why)
    new_head = host.git("rev-parse", "HEAD", cwd=wt) if keep else release
    previous_ref = host.git("rev-parse", "-q", "--verify", ref, check=False)
    host.git("update-ref", "-m", f"self-fix {claims['kind']} {claims['sfx_id']}", ref, new_head,
             previous_ref or "0" * 40)
    host.report(ticket_id, "apply", True, f"{ref} → {new_head[:12]} ({len(keep)} fix(es) stay)")
    try:
        host.keep_previous()
        code, said = host.build_images(project_dir=wt / "scripts/install",
                                  env={"BOSS_SOURCE_SHA": release, "BOSS_STACK_HEAD": new_head})
        if code != 0:
            raise PhaseFailed("build", said[-600:])
    except PhaseFailed as error:
        _restore_ref(host, ref, previous_ref)
        host.checkout_stack(current)
        host.report(ticket_id, "build", False, error.detail)
        raise
    host.report(ticket_id, "build", True)
    host.set_env(host.env_file, {"BOSS_STACK_HEAD": new_head})
    code, said = host.compose("up", "-d", "--no-build", env={"BOSS_STACK_HEAD": new_head})
    if code != 0:
        host.report(ticket_id, "start", False, said[-300:])
        rollback(host, claims, previous_head=current, previous_ref=previous_ref,
                 trigger=f"start failed: {said[-200:]}")
        raise PhaseFailed("start", said[-300:])
    host.report(ticket_id, "start", True, stack_head=new_head)
    try:
        host.healthy(new_head, minutes=float(claims.get("health_minutes") or 10))
    except PhaseFailed as error:
        host.report(ticket_id, "health", False, error.detail)
        rollback(host, claims, previous_head=current, previous_ref=previous_ref,
                 trigger=f"health: {error.detail}")
        raise
    host.report(ticket_id, "health", True, stack_head=new_head)
    host.record(ref, new_head)
    host.report(ticket_id, "done", True, stack_head=new_head)
    return new_head


def run_ticket(host: Host, ticket: dict[str, Any], jwks: dict[str, Any]) -> str:
    """One ticket, end to end. Returns what happened, in a word."""
    try:
        claims, bundle = take_and_check(host, ticket, jwks)
    except Refused as error:
        host.out(f"Refused ticket {ticket.get('ticket_id')}: {error}")
        return "refused"
    host.out(f"Ticket {claims['ticket_id']} ({claims['kind']}) for {claims['sfx_id']}")
    try:
        if claims["kind"] == "install":
            install(host, claims, bundle)
            return "installed"
        if claims["kind"] == "rollback":
            run_rollback_ticket(host, claims)
            return "rolled_back"
        if claims["kind"] in ("remove", "remove_all"):
            remove(host, claims)
            return "removed"
        raise Refused(f"{claims['kind']} tickets are not supported by this installer")
    except Refused as error:
        host.report(claims["ticket_id"], "apply", False, str(error))
        return "refused"
    except PhaseFailed as error:
        host.out(f"  stopped at {error.phase}: {error.detail[:300]}")
        return "failed"


def poll_once(host: Host) -> list[str]:
    tickets = host.call("GET", "/v1/self-fixes/tickets").get("tickets") or []
    if not tickets:
        return []
    jwks = host.call("GET", "/.well-known/boss-jwks.json", auth=False)
    return [run_ticket(host, t, jwks) for t in tickets]


# ── upgrades (R8) ────────────────────────────────────────────────────────────────────────────

def _git(source: str, *args: str, check: bool = True) -> str:
    done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=source,
                          capture_output=True, text=True)
    if check and done.returncode != 0:
        raise PhaseFailed("git", (done.stderr or done.stdout).strip()[-400:])
    return done.stdout.strip()


def plan_stack(source: str, to_ref: str, fixes: list[dict[str, Any]], *,
               behaviour: Optional[Callable[[str, str], bool]] = None) -> list[dict[str, Any]]:
    """Each fix of the stack (in order) against the release `to_ref` (§6.4):
    dropped_upstream — `git cherry` sees an equivalent patch upstream, an upstream commit carries
                       this fix's `BOSS-Self-Fix:` trailer, or (`behaviour`) its regression test
                       passes on the release without it;
    carried          — it applies cleanly on the rebuilt stack;
    needs_rework     — it conflicts (a re-port self-fix goes through the normal loop)."""
    to_sha = _git(source, "rev-parse", f"{to_ref}^{{commit}}")
    head = to_sha
    out = []
    scratch = tempfile.mkdtemp(prefix="boss-stack-plan-")
    try:
        _git(source, "worktree", "add", "-q", "--detach", scratch, to_sha)
        for fix in fixes:
            commit = str(fix.get("commit") or "")
            sfx = str(fix.get("self_fix_id") or "")
            item = {"self_fix_id": sfx, "commit": commit}
            merged = subprocess.run(["git", "merge-base", "--is-ancestor", commit, to_sha],
                                    cwd=source, capture_output=True).returncode == 0
            cherry = _git(source, "cherry", to_sha, commit, f"{commit}^", check=False)
            trailer = _git(source, "log", "--format=%H", f"--grep=BOSS-Self-Fix: {sfx}",
                           to_sha, check=False) if sfx else ""
            if merged or cherry.startswith("-"):
                # The release holds this very commit (merged as it is), or an equivalent patch.
                item.update(outcome="dropped_upstream", how="commit")
            elif trailer:
                item.update(outcome="dropped_upstream", how="trailer")
            elif behaviour is not None and behaviour(commit, to_sha):
                item.update(outcome="dropped_upstream", how="behaviour")
            else:
                done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "cherry-pick",
                                       "--allow-empty", "-x", commit], cwd=scratch,
                                      capture_output=True, text=True,
                                      env={**os.environ, "GIT_COMMITTER_NAME": "BOSS",
                                           "GIT_COMMITTER_EMAIL": "boss@boss.invalid"})
                if done.returncode == 0:
                    head = _git(scratch, "rev-parse", "HEAD")
                    item.update(outcome="carried", new_commit=head)
                else:
                    subprocess.run(["git", "cherry-pick", "--abort"], cwd=scratch,
                                   capture_output=True)
                    item.update(outcome="needs_rework",
                                why=(done.stderr or done.stdout).strip()[-300:])
            out.append(item)
    finally:
        _git(source, "worktree", "remove", "--force", scratch, check=False)
    return out


def stack_fixes(host: Host, ref: str) -> list[dict[str, Any]]:
    """The fixes on a stack ref, oldest first, from their BOSS-Self-Fix trailers."""
    release = host.release_sha()
    head = host.stack_head(ref)
    if head == release:
        return []
    out = []
    log = host.git("log", "--reverse", "--format=%H%x09%(trailers:key=BOSS-Self-Fix,valueonly)",
                   f"{release}..{head}")
    for line in log.splitlines():
        commit, _, sfx = line.partition("\t")
        out.append({"commit": commit.strip(), "self_fix_id": sfx.strip()})
    return out


# ── commands ─────────────────────────────────────────────────────────────────────────────────

#: Exit codes of `seed`: the mirror holds the running commit / the mirror could not be made
#: (the record says why) / an archive install (no git, so no self-fix, said plainly) / self-fix
#: is off (the record is written, nothing is mirrored).
SEED_OK, SEED_FAILED, SEED_ARCHIVE, SEED_OFF = 0, 1, 3, 5
ARCHIVE_WHY = ("BOSS was installed from an archive, not a git checkout, so it has no history of "
               "its own code to fix itself from. To let BOSS fix itself, install it from a git "
               "clone: git clone https://github.com/seanventures/boss.git && cd boss && "
               "./install.sh")


def _public_url(url: str) -> str:
    """The checkout's origin without any credential in it: no userinfo (up to the last `@`
    before the host, so a password holding `@` goes too), no query, no fragment. The twin of
    engine/boss_engine/services/remote_url.py `public_remote` (this file cannot import the
    engine); a test holds both to the same cases."""
    text = re.split(r"[?#]", (url or "").strip(), maxsplit=1)[0]
    found = re.match(r"^([a-z][a-z0-9+.-]*://)(.*)$", text, flags=re.I)
    if not found:
        return text
    scheme, rest = found.groups()
    slash = rest.find("/")
    at = rest.rfind("@", 0, slash if slash >= 0 else len(rest))
    return scheme + (rest[at + 1:] if at >= 0 else rest)


def source_facts(host: Host) -> dict[str, Any]:
    """WHERE BOSS WAS INSTALLED FROM (ENT-REC-54): this checkout's path, commit, whether its
    tracked files are clean, and the release it is. Read on the host, every install and upgrade;
    BOSS reads the record, never the checkout (the checkout is never mounted into a container)."""
    facts: dict[str, Any] = {"path": str(host.dir), "kind": "archive", "commit": None,
                             "dirty": False, "changed_files": 0, "release_tag": None,
                             "release_ref": None, "branch": None, "upstream": None}
    for line in _read_lines(host.release_file):
        if line.startswith("BOSS_RELEASE_REF="):
            facts["release_ref"] = line.split("=", 1)[1].strip() or None
    top = host.git("rev-parse", "--show-toplevel", check=False)
    if not top or Path(top).resolve() != host.dir:
        facts["why"] = ARCHIVE_WHY
        return facts
    head = host.git("rev-parse", "--verify", "-q", "HEAD", check=False)
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        facts["why"] = "the checkout has no commit yet"
        return facts
    facts.update(kind="git", commit=head)
    # Tracked files only: an install-local untracked file (a CA, a note) changes nothing that
    # runs, exactly as install.sh's build metadata reads it.
    changed = [ln for ln in host.git("--no-optional-locks", "-c", "core.fsmonitor=false",
                                     "status", "--porcelain", "--untracked-files=no",
                                     check=False).splitlines() if ln]
    facts.update(dirty=bool(changed), changed_files=len(changed))
    facts["release_tag"] = host.git("describe", "--tags", "--exact-match", "HEAD",
                                    check=False) or None
    facts["branch"] = host.git("symbolic-ref", "-q", "--short", "HEAD", check=False) or None
    origin = host.git("config", "--get", "remote.origin.url", check=False)
    facts["upstream"] = _public_url(origin) if origin else None
    if changed:
        facts["why"] = (f"{len(changed)} tracked file(s) in {host.dir} have changes that are not "
                        "committed, so the code running is not a commit BOSS can fix (a fix "
                        "would be built without those changes). Commit or discard them, then "
                        "run the installer again.")
    return facts


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def write_record(host: Host, facts: dict[str, Any]) -> Path:
    """`.boss/selfsrc/install.json`, beside the mirror: mounted read-only into the API and the
    worker with it, so BOSS can say where it is installed without the checkout being mounted.
    Nothing in it is secret (the origin is stripped of credentials)."""
    from datetime import datetime, timezone

    target = host.dir / RECORD
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {**facts, "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(target)
    return target


#: What the mirror holds: the commit that runs, the branch it is on, the release tags, BOSS's
#: own refs (the stack) and the self-fix branches. Never a stash, another local branch or a
#: remote-tracking ref: the mirror is readable by BOSS's agents, and a person's unpushed work is
#: not BOSS's source.
INSTALL_REF = "refs/heads/boss/install"
_KEPT = (re.compile(r"refs/tags/.+"), re.compile(r"refs/boss/.+"),
         re.compile(r"refs/heads/boss/self-fix/.+"))


def seed_mirror(host: Host) -> None:
    mirror = host.dir / MIRROR
    if not (mirror / "HEAD").exists():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        host.git("init", "-q", "--bare", str(mirror))
    branch = host.git("symbolic-ref", "-q", "HEAD", check=False)
    specs = [f"+HEAD:{INSTALL_REF}", "+refs/tags/*:refs/tags/*", "+refs/boss/*:refs/boss/*"]
    keep = {INSTALL_REF}
    if branch.startswith("refs/heads/") and not branch.startswith("refs/heads/boss/"):
        specs.append(f"+{branch}:{branch}")
        keep.add(branch)
    host.git("--git-dir", str(mirror), "fetch", "-q", str(host.dir),
             *specs)
    dropped = 0
    for ref in host.git("--git-dir", str(mirror), "for-each-ref", "--format=%(refname)"
                        ).splitlines():
        if ref and ref not in keep and not any(k.fullmatch(ref) for k in _KEPT):
            host.git("--git-dir", str(mirror), "update-ref", "-d", ref, check=False)
            dropped += 1
    host.git("--git-dir", str(mirror), "symbolic-ref", "HEAD", INSTALL_REF)
    if dropped:
        # A ref that should never have been mirrored (a stash, an unpushed branch, from a mirror
        # an older installer made with `clone --mirror`): its objects go too, not just its name.
        host.git("--git-dir", str(mirror), "reflog", "expire", "--expire=now", "--all",
                 check=False)
        host.git("--git-dir", str(mirror), "gc", "-q", "--prune=now", check=False)
    # Read-only for BOSS's containers (mounted :ro); readable by their user.
    for path in [mirror, *mirror.rglob("*")]:
        try:
            path.chmod(path.stat().st_mode | 0o044 | (0o011 if path.is_dir() else 0))
        except OSError:
            pass


def _self_fix_off(host: Host) -> bool:
    off = ("off", "0", "false", "no", "disabled", "disable", "none")
    return any(v.strip().lower() in off for v in (os.environ.get("BOSS_SELF_FIX") or "",
                                                   host.env_value("BOSS_SELF_FIX")))


def cmd_seed(host: Host) -> int:
    """Record where BOSS was installed from and mirror its source for self-fixes. Offline (a
    local clone of the checkout), safe to run on every install and upgrade; the record is
    written whatever happens, so BOSS can say why self-fix cannot work."""
    facts = source_facts(host)
    mirror = host.dir / MIRROR
    facts["mirror"] = {"path": str(mirror), "seeded": False, "commit": None, "error": None}
    if facts["kind"] != "git":
        write_record(host, facts)
        host.out(f"BOSS cannot fix itself here: {facts.get('why')}")
        return SEED_ARCHIVE
    if _self_fix_off(host):
        facts["why"] = "self-fix is off on this install (BOSS_SELF_FIX), so its source is not mirrored"
        write_record(host, facts)
        host.out(f"BOSS's own source is not mirrored: {facts['why']}.")
        return SEED_OFF
    try:
        seed_mirror(host)
    except (PhaseFailed, OSError) as error:
        facts["mirror"]["error"] = str(error)[-300:]
        write_record(host, facts)
        host.out(f"BOSS's own source could not be mirrored at {mirror}: {error}")
        return SEED_FAILED
    held = subprocess.run(["git", "--git-dir", str(mirror), "cat-file", "-e",
                           f"{facts['commit']}^{{commit}}"], capture_output=True).returncode == 0
    facts["mirror"].update(seeded=held, commit=facts["commit"] if held else None)
    write_record(host, facts)
    tag = f" {facts['release_tag']}" if facts.get("release_tag") else ""
    host.out(f"BOSS's own source is mirrored at {mirror} ({facts['commit'][:12]}{tag}"
             f"{', with uncommitted changes' if facts['dirty'] else ''}).")
    return SEED_OK if held else SEED_FAILED


#: A person said no to the host self-installer on this install (BOSS_SELF_FIX_INSTALLER=off at
#: an install, or `watch --remove-service`): no installer run enrols it again; only `boss
#: self-fix enable`, a person's own command, does.
OPT_OUT = ".boss/self-installer.off"
ENABLE_SKIPPED = 4


def _key_state(host: Host) -> str:
    """ok | none (no key file) | refused (BOSS answered 401/403: revoked, or another install's)
    | unreachable (BOSS did not answer, or answered with an error: say so, never mint)."""
    try:
        host.key()
    except Refused:
        return "none"
    try:
        host.call("GET", "/v1/self-fixes/tickets")
    except Refused as error:
        return "refused" if re.search(r"BOSS answered 40[13]\b", str(error)) else "unreachable"
    return "ok"


def opt_out(host: Host) -> None:
    path = host.dir / OPT_OUT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("A person turned the host self-installer off here. `boss self-fix enable` "
                    "turns it back on.\n", encoding="utf-8")


def cmd_enable(host: Host, *, auto: bool = False) -> int:
    """ENROL THIS HOST'S SELF-INSTALLER and run it as a service: its own key (minted inside the
    API container, kept 0600, never printed; minting ends every earlier installer key) when it
    has none or BOSS refuses it, then `watch` as a user service. What it may do is unchanged:
    install the fixes a decision approved.

    `--auto` is the installer's own run on a development install: it enrols only a host that was
    never set up (no key file, no service file) and nobody opted out of; a removed service or a
    key an Owner revoked is a person's choice it keeps."""
    unit, _ = service_files(host)
    if auto and ((host.dir / OPT_OUT).exists() or (host.dir / KEY_FILE).exists()
                 or unit.exists() or legacy_unit(host)[1] == "ours"):
        return ENABLE_SKIPPED
    state = _key_state(host)
    if state == "unreachable":
        host.out(f"BOSS did not answer at {host.api_url()}; nothing was changed.")
        return 1
    if state != "ok":
        code, said = host.compose("exec", "-T", "-u", "boss", "api", "python", "-m",
                                  "boss_engine.identity.cli", "self-installer-key", "--quiet")
        key = said.strip().splitlines()[-1].strip() if code == 0 and said.strip() else ""
        if not key.startswith("boss_sak_"):
            host.out("BOSS did not issue the self-installer a key (is the api service running?).")
            return 1
        path = host.dir / KEY_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
        host.out(f"This host's self-installer is enrolled (its key is in {path}).")
    (host.dir / OPT_OUT).unlink(missing_ok=True)
    return cmd_service(host, "install")


def cmd_watch(host: Host, once: bool) -> int:
    host.out(f"Watching {host.api_url()} for approved BOSS self-fixes (every {POLL_SECONDS}s).")
    while True:
        try:
            for outcome in poll_once(host):
                host.out(f"  → {outcome}")
        except Refused as error:
            host.out(f"BOSS did not answer: {error}")
        if once:
            return 0
        time.sleep(POLL_SECONDS)


def cmd_install(host: Host, sfx: str) -> int:
    if not re.fullmatch(r"sfx_[0-9a-f]{6,40}", sfx):
        host.out("Name a self-fix (sfx_…)." )
        return 2
    try:
        host.call("POST", "/v1/self-fixes/tickets/reissue", {"self_fix_id": sfx})
    except Refused as error:
        host.out(f"BOSS did not issue a ticket for {sfx}: {error}")
    tickets = [t for t in host.call("GET", "/v1/self-fixes/tickets").get("tickets") or []
               if t.get("self_fix_id") == sfx]
    if not tickets:
        host.out(f"No approved install is waiting for {sfx}.")
        return 1
    jwks = host.call("GET", "/.well-known/boss-jwks.json", auth=False)
    outcomes = [run_ticket(host, t, jwks) for t in tickets]
    return 0 if all(o in ("installed", "rolled_back") for o in outcomes) else 1


def cmd_remove(host: Host, sfx: Optional[str]) -> int:
    """Run an APPROVED removal now (the "run this command" fallback of the watcher). The removal
    is asked for, and approved, in the console; this only runs its ticket."""
    if sfx is not None and not re.fullmatch(r"sfx_[0-9a-f]{6,40}", sfx):
        host.out("Name a self-fix (sfx_…).")
        return 2
    kind = "remove" if sfx else "remove_all"
    tickets = [t for t in host.call("GET", "/v1/self-fixes/tickets").get("tickets") or []
               if t.get("kind") == kind and (sfx is None or t.get("self_fix_id") == sfx)]
    if not tickets:
        host.out("No approved removal is waiting. Ask for it on the Self-fixes page "
                 f"({'Remove' if sfx else 'Govern › Self-fix › Remove all local fixes'}); once "
                 "it is approved, the watcher or this command runs it.")
        return 1
    jwks = host.call("GET", "/.well-known/boss-jwks.json", auth=False)
    outcomes = [run_ticket(host, t, jwks) for t in tickets]
    return 0 if all(o == "removed" for o in outcomes) else 1


# ── the watcher as a user service ───────────────────────────────────────────────────────────

SERVICE_LABEL = "org.boss.self-fix-watch"
SYSTEMD_UNIT = "boss-self-fix-watch.service"


def _platform() -> str:
    return (os.environ.get("BOSS_SELF_FIX_PLATFORM") or sys.platform).lower()


def _windows() -> bool:
    return _platform().startswith("win")


def _service_dir() -> Path:
    override = os.environ.get("BOSS_SELF_FIX_SERVICE_DIR")
    if override:
        return Path(override)
    if _windows():
        # The user's Startup folder: Windows runs what is in it at sign-in, no administrator
        # needed (a Task Scheduler logon trigger needs one).
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    if _platform().startswith("darwin"):
        return Path.home() / "Library" / "LaunchAgents"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"


def _ctl(argv: list[str]) -> tuple[int, str]:
    """launchctl / systemctl — or the test's stand-in (BOSS_SELF_FIX_SERVICE_CTL)."""
    stand_in = os.environ.get("BOSS_SELF_FIX_SERVICE_CTL")
    full = [*shlex.split(stand_in), *argv] if stand_in else argv
    try:
        done = subprocess.run(full, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 127, str(error)
    return done.returncode, (done.stdout + done.stderr).strip()[-400:]


def service_label(host: Host) -> str:
    """This install's own unit name: the base name plus a hash of the install directory, so two
    installs on one account never share (or remove) each other's watcher."""
    base = SERVICE_LABEL if _platform().startswith("darwin") else SYSTEMD_UNIT.removesuffix(".service")
    return f"{base}-{hashlib.sha256(os.fsencode(host.dir)).hexdigest()[:12]}"


def legacy_unit(host: Host) -> tuple[Optional[Path], str]:
    """The unit an earlier release wrote under the one global name, and whose it is: ("ours" when
    its --dir is this install, "other" when it runs another install's watcher, "unreadable" when
    it cannot be parsed, which is never treated as ours) — or (None, "") when there is none."""
    darwin = _platform().startswith("darwin")
    if _windows():  # no release wrote a global-name watcher on Windows
        return None, ""
    legacy = _service_dir() / (f"{SERVICE_LABEL}.plist" if darwin else SYSTEMD_UNIT)
    if not legacy.is_file():
        return None, ""
    try:
        if darwin:
            args = plistlib.loads(legacy.read_bytes()).get("ProgramArguments", [])
        else:
            line = next((s for s in legacy.read_text(encoding="utf-8").splitlines()
                         if s.startswith("ExecStart=")), "")
            args = shlex.split(line.removeprefix("ExecStart="))
        if not isinstance(args, list):
            raise ValueError("ProgramArguments is not a list")
    except Exception:  # noqa: BLE001 - any unreadable unit is simply not this install's
        return legacy, "unreadable"
    ours = any(a == "--dir" and b == str(host.dir) for a, b in zip(args, args[1:]))
    return legacy, "ours" if ours else "other"


def service_files(host: Host) -> tuple[Path, str]:
    """(the unit file, its text): runs this installer's `watch` for this install, logs beside
    the install, restarts when it stops. Nothing in it is a secret: the key stays in its file."""
    label = service_label(host)
    script = Path(__file__).resolve()
    python = sys.executable or "/usr/bin/python3"
    log = host.dir / ".boss" / "self-fix-watch.log"
    args = [python, str(script), "--dir", str(host.dir)]
    if host._api:
        args += ["--api", host._api]
    args.append("watch")
    if _windows():
        return _windows_service_file(host, label, args[1:], log)
    if _platform().startswith("darwin"):
        from xml.sax.saxutils import escape

        items = "".join(f"\n    <string>{escape(a)}</string>" for a in args)
        body = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key>
  <array>{items}
  </array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>{escape(str(log))}</string>
  <key>StandardErrorPath</key><string>{escape(str(log))}</string>
</dict>
</plist>
"""
        return _service_dir() / f"{label}.plist", body
    command = " ".join(shlex.quote(a) for a in args)
    body = f"""[Unit]
Description=BOSS self-installer: installs the BOSS self-fixes a person approved
After=default.target

[Service]
Type=simple
ExecStart={command}
Restart=always
RestartSec=30
StandardOutput=append:{log}
StandardError=append:{log}

[Install]
WantedBy=default.target
"""
    return _service_dir() / f"{label}.service", body


def _windows_pidfile(path: Path) -> Path:
    """Where the watcher records its process id: never beside the script, because Windows opens
    every file in the Startup folder at sign-in."""
    if os.environ.get("BOSS_SELF_FIX_SERVICE_DIR"):
        return path.with_suffix(".pid")
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    state = Path(local) / "BOSS"
    state.mkdir(parents=True, exist_ok=True)
    return state / f"{path.stem}.pid"


def _windows_service_file(host: Host, label: str, args: list[str], log: Path) -> tuple[Path, str]:
    """WINDOWS: a VBScript in the Startup folder that starts the watcher with no window. It runs
    Git Bash with BOSS's Windows host layer (scripts/install/windows/env.sh), because a fix's
    install runs the bash installer; a loop restarts `watch` 30 s after it stops, like systemd's
    Restart=always. Git Bash records its Windows process id so remove can stop it."""
    path = _service_dir() / f"{label}.vbs"
    env_sh = Path(__file__).resolve().parent / "windows" / "env.sh"
    posix = [Path(a).as_posix() if Path(a).is_absolute() else a for a in args]
    watch = " ".join(shlex.quote(a) for a in posix)
    pidfile = shlex.quote(_windows_pidfile(path).as_posix())
    script = (f". {shlex.quote(env_sh.as_posix())} && cat /proc/$$/winpid > {pidfile} && "
              f"while :; do python3 {watch} >> {shlex.quote(log.as_posix())} 2>&1; sleep 30; done")
    bash = os.environ.get("BOSS_WINDOWS_BASH") or r"C:\Program Files\Git\bin\bash.exe"
    command = f'"{bash}" -c "{script}"'.replace('"', '""')
    body = "".join(line + "\r\n" for line in (
        f"' BOSS self-installer ({label}): installs the BOSS self-fixes a person approved.",
        "' Written by scripts/install/self_fix_installer.py; `boss self-fix watch --remove-service` removes it.",
        f'CreateObject("WScript.Shell").Run "{command}", 0, False'))
    return path, body


def _windows_watcher_pid(path: Path) -> Optional[str]:
    """The process id in this watcher's pid file, but only while that process is still the
    watcher: Git Bash (bash.exe) whose command line names this unit (the pid file it wrote is
    called after the unit). Windows reuses process ids, so a pid file left from an earlier sign-in
    can name an unrelated process; that id is never returned, and so never force-killed."""
    try:
        pid = _windows_pidfile(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not (pid.isascii() and pid.isdigit()):  # "²" or "٣" pass isdigit() alone
        return None
    code, said = _ctl(["tasklist", "/FI", f"PID eq {pid}", "/FI", "IMAGENAME eq bash.exe",
                       "/NH", "/FO", "CSV"])
    if code != 0 or f'"{pid}"' not in said:
        return None
    probe = (f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}'; "
             f"if ($p -and $p.Name -ieq 'bash.exe' -and $p.CommandLine -like '*{path.stem}*') "
             "{ 'boss-watcher' }")
    code, said = _ctl(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", probe])
    return pid if code == 0 and "boss-watcher" in said else None


def _windows_running(path: Path) -> bool:
    return _windows_watcher_pid(path) is not None


def _stop_unit(path: Path) -> None:
    """Stop one watcher unit and delete its file (launchd agent, systemd --user unit, or the
    Windows Startup-folder script)."""
    uid = str(os.getuid()) if hasattr(os, "getuid") else "0"
    if _windows():
        pidfile = _windows_pidfile(path)
        pid = _windows_watcher_pid(path)
        if pid:
            _ctl(["taskkill", "/PID", pid, "/T", "/F"])
        pidfile.unlink(missing_ok=True)
    elif _platform().startswith("darwin"):
        _ctl(["launchctl", "bootout", f"gui/{uid}/{path.stem}"])
    else:
        _ctl(["systemctl", "--user", "disable", "--now", path.name])
    path.unlink(missing_ok=True)


def _legacy_for(host: Host) -> Optional[Path]:
    """The global-name unit when it runs THIS install's watcher; says so when one cannot be read."""
    legacy, whose = legacy_unit(host)
    if whose == "unreadable":
        host.out(f"Left {legacy} alone: it could not be read, so it is not treated as this "
                 "install's watcher.")
    return legacy if whose == "ours" else None


def cmd_service(host: Host, action: str) -> int:
    """install / remove / status of the watcher's user service (opt-in, spec §6.5). Each install
    has its own unit (service_label); a unit an earlier release wrote under the global name for
    this same install is retired on install and removed on remove, so one install never ends up
    with two watchers polling it."""
    path, body = service_files(host)
    label = path.stem
    darwin = _platform().startswith("darwin")
    uid = str(os.getuid()) if hasattr(os, "getuid") else "0"
    legacy = _legacy_for(host)
    if action == "status":
        shown = path if path.exists() else legacy
        if shown is None:
            host.out("The self-installer is not set up as a service (run `boss self-fix watch "
                     "--install-service`).")
            return 1
        if _windows():
            code = 0 if _windows_running(shown) else 1
        else:
            code, said = (_ctl(["launchctl", "print", f"gui/{uid}/{shown.stem}"]) if darwin
                          else _ctl(["systemctl", "--user", "is-active", shown.name]))
        host.out(f"The self-installer service is {'running' if code == 0 else 'not running'} "
                 f"({shown}).")
        return 0 if code == 0 else 1
    if action == "remove":
        opt_out(host)
        for unit in (path, legacy):
            if unit is not None:
                _stop_unit(unit)
        if not darwin and not _windows():
            _ctl(["systemctl", "--user", "daemon-reload"])
        host.out("The self-installer service is removed; approved fixes now wait for "
                 "`boss self-fix install SFX`.")
        return 0
    host.key()  # refused before anything is written when this host was never enrolled
    path.parent.mkdir(parents=True, exist_ok=True)
    (host.dir / ".boss").mkdir(exist_ok=True)
    changed = path.is_file() and path.read_text(encoding="utf-8") != body
    if legacy is None and path.is_file() and not changed and cmd_service(host, "status") == 0:
        return 0
    if legacy is not None:
        # Retire the global-name unit first, so the two never run side by side.
        _stop_unit(legacy)
        host.out(f"Moved this install's watcher from {legacy.name} to {path.name}.")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    if _windows():
        # Start it now (Windows starts it at the next sign-in by itself); a changed script
        # replaces the watcher that is running.
        pid = _windows_watcher_pid(path)
        if pid:
            if not changed:
                code, said = 0, ""
            else:
                _ctl(["taskkill", "/PID", pid, "/T", "/F"])
                code, said = _ctl(["wscript.exe", str(path)])
        else:
            code, said = _ctl(["wscript.exe", str(path)])
    elif darwin:
        _ctl(["launchctl", "bootout", f"gui/{uid}/{label}"])
        code, said = _ctl(["launchctl", "bootstrap", f"gui/{uid}", str(path)])
    else:
        _ctl(["systemctl", "--user", "daemon-reload"])
        code, said = _ctl(["systemctl", "--user", "enable", "--now", path.name])
        if changed and code == 0:
            code, said = _ctl(["systemctl", "--user", "restart", path.name])
    if code != 0:
        host.out(f"Wrote {path}, but the service did not start: {said}")
        return 1
    host.out(f"The self-installer now runs as a service ({path}); it installs the fixes you "
             "approve and nothing else.")
    return 0


def cmd_status(host: Host) -> int:
    ref = (host.env_value("BOSS_STACK_REF") or "")
    try:
        for line in host.release_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("BOSS_STACK_REF="):
                ref = line.split("=", 1)[1]
    except OSError:
        pass
    if not ref:
        host.out("No local BOSS fixes are installed: BOSS runs its release as it is.")
        return 0
    fixes = stack_fixes(host, ref)
    host.out(f"{len(fixes)} local fix(es) on {ref}:")
    for f in fixes:
        host.out(f"  {f['commit'][:12]}  {f['self_fix_id']}")
    return 0


def cmd_plan_upgrade(host: Host, to_ref: str, as_json: bool, ref: str) -> int:
    fixes = stack_fixes(host, ref) if ref else []
    plan = plan_stack(str(host.dir), to_ref, fixes) if fixes else []
    if as_json:
        print(json.dumps({"to": to_ref, "fixes": plan}))
    else:
        for item in plan:
            host.out(f"  {item['self_fix_id'] or item['commit'][:12]}: {item['outcome']}")
    return 0


def cmd_restack(host: Host, to_ref: str, without: list[str]) -> int:
    """After upgrade.sh moved the checkout to `to_ref`: rebuild the stack on it with the carried
    fixes, as a new stack ref, and record each fix's fate in `.boss/stack-plan.json` (BOSS reads
    it at the next poll). The images are rebuilt only when a fix is carried."""
    old_ref = ""
    try:
        for line in host.release_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("BOSS_STACK_REF="):
                old_ref = line.split("=", 1)[1]
    except OSError:
        pass
    if not old_ref:
        return 0
    old_fixes = _stack_on(host, old_ref)
    plan = plan_stack(str(host.dir), "HEAD", old_fixes)
    for item in plan:
        if item["self_fix_id"] in without and item["outcome"] != "dropped_upstream":
            item["outcome"] = "removed"
    new_ref = f"refs/boss/stack/{to_ref}"
    head = host.release_sha()
    if any(i["outcome"] == "carried" for i in plan):
        host.checkout_stack(head)
        wt = host.worktree()
        for item in plan:
            if item["outcome"] != "carried":
                continue
            done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "cherry-pick", "-x",
                                   item["commit"]], cwd=str(wt), capture_output=True, text=True,
                                  env={**os.environ, "GIT_COMMITTER_NAME": "BOSS",
                                       "GIT_COMMITTER_EMAIL": "boss@boss.invalid"})
            if done.returncode != 0:
                subprocess.run(["git", "cherry-pick", "--abort"], cwd=str(wt), capture_output=True)
                item["outcome"] = "needs_rework"
                continue
            head = host.git("rev-parse", "HEAD", cwd=wt)
            item["new_commit"] = head
    (host.dir / ".boss").mkdir(exist_ok=True)
    (host.dir / ".boss" / "stack-plan.json").write_text(json.dumps(
        {"release": to_ref, "fixes": plan}, indent=1))
    try:
        # BOSS records each fix's fate (dropped, carried, rework, removed); when it cannot be
        # reached now, .boss/stack-plan.json keeps it for `boss self-fix status`.
        host.call("POST", "/v1/self-fixes/stack-report", {"release": to_ref, "fixes": plan})
    except Refused as error:
        host.out(f"(BOSS did not take the stack plan yet: {error})")
    if head == host.release_sha():
        host.record(new_ref, head)
        host.out("No local fixes carried over; BOSS runs the new release as it is.")
        return 0
    host.git("update-ref", new_ref, head)
    host.keep_previous()
    wt = host.worktree()
    code, said = host.build_images(project_dir=wt / "scripts/install",
                              env={"BOSS_SOURCE_SHA": host.release_sha(), "BOSS_STACK_HEAD": head})
    if code == 0:
        code, said = host.compose("up", "-d", "--no-build", env={"BOSS_STACK_HEAD": head})
    if code != 0:
        host.restore_previous()
        host.compose("up", "-d", "--no-build", env={"BOSS_STACK_HEAD": host.release_sha()})
        host.record(new_ref, host.release_sha())
        host.out(f"The carried fixes did not build or start; the new release runs without them "
                 f"({said[-200:]}).")
        return 1
    host.record(new_ref, head)
    host.out(f"Carried {sum(1 for i in plan if i['outcome'] == 'carried')} local fix(es) onto "
             f"{to_ref}.")
    return 0


def _stack_on(host: Host, ref: str) -> list[dict[str, Any]]:
    head = host.git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False)
    if not head:
        return []
    base = host.git("merge-base", head, "HEAD", check=False) or head
    log = host.git("log", "--reverse", "--format=%H%x09%(trailers:key=BOSS-Self-Fix,valueonly)",
                   f"{base}..{head}")
    out = []
    for line in log.splitlines():
        commit, _, sfx = line.partition("\t")
        if commit.strip():
            out.append({"commit": commit.strip(), "self_fix_id": sfx.strip()})
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="boss self-fix", description=__doc__.split("\n")[0])
    parser.add_argument("--dir", default=os.environ.get("BOSS_INSTALL_DIR") or
                        str(Path.home() / "boss"))
    parser.add_argument("--api", default=os.environ.get("BOSS_SELF_FIX_API") or None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed")
    enable = sub.add_parser("enable")
    enable.add_argument("--auto", action="store_true",
                        help="the installer's run: only a host never set up and not opted out")
    sub.add_parser("opt-out")
    watch = sub.add_parser("watch")
    watch.add_argument("--once", action="store_true")
    mode = watch.add_mutually_exclusive_group()
    mode.add_argument("--install-service", action="store_true")
    mode.add_argument("--remove-service", action="store_true")
    mode.add_argument("--service-status", action="store_true")
    inst = sub.add_parser("install")
    inst.add_argument("sfx")
    rem = sub.add_parser("remove")
    rem.add_argument("sfx")
    sub.add_parser("remove-all")
    sub.add_parser("status")
    plan = sub.add_parser("plan-upgrade")
    plan.add_argument("--to", required=True)
    plan.add_argument("--ref", default="")
    plan.add_argument("--json", action="store_true")
    restack = sub.add_parser("restack")
    restack.add_argument("--to", required=True)
    restack.add_argument("--without", action="append", default=[])
    args = parser.parse_args(argv)
    host = Host(Path(args.dir), api=args.api)
    if args.cmd == "seed":
        return cmd_seed(host)
    if args.cmd == "opt-out":
        opt_out(host)
        return 0
    if args.cmd == "enable":
        try:
            return cmd_enable(host, auto=args.auto)
        except Refused as error:
            host.out(str(error))
            return 1
    if args.cmd == "watch":
        if args.install_service or args.remove_service or args.service_status:
            try:
                return cmd_service(host, "install" if args.install_service else
                                   "remove" if args.remove_service else "status")
            except Refused as error:
                host.out(str(error))
                return 1
        return cmd_watch(host, args.once)
    if args.cmd == "install":
        return cmd_install(host, args.sfx)
    if args.cmd == "remove":
        return cmd_remove(host, args.sfx)
    if args.cmd == "remove-all":
        return cmd_remove(host, None)
    if args.cmd == "status":
        return cmd_status(host)
    if args.cmd == "plan-upgrade":
        return cmd_plan_upgrade(host, args.to, args.json, args.ref)
    if args.cmd == "restack":
        return cmd_restack(host, args.to, args.without)
    return 2


if __name__ == "__main__":
    sys.exit(main())
