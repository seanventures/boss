"""THE CORE USE CASES SMOKE CHECK: does the product still do what every operator does first?

    scripts/core-smoke.sh                     boot a disposable stack from this checkout, check, tear down
    scripts/core-smoke.sh --boss-root DIR     the same, BOSS under test from another checkout
    scripts/core-smoke.sh --api-only          no console (no `next build`, no browser): the CI job
    scripts/core-smoke.sh --stack latest      against the stack `scripts/e2e.sh up` left running

Born 2026-11-29. A merge to main (#408) lost one `END $$;` in db/schema.sql; ensure_schema skipped
every statement after it, every workflow start answered 503 "Required database relation is not
applied on this runtime" — and nothing noticed, because the merge ran no gate that starts a
workflow. The same week Identity › Overview took 64 s on an install with 1,100 agent identities (a
query per agent) and every test passed, because no test database held 1,100 agents.

So this runs what a person does on day one against the real processes (the e2e harness's stack:
the API, the worker, the console, `next start`, transport auth on), on the scripted model (the
harness's stubs: no model spend, no outside network), and fails loudly when any of it breaks:

  schema     ensure_schema logged zero FAILED statements since the API started, its ledger row
             (schema_apply_runs) says the same, and db/schema.sql applies to a FRESH database
             twice with zero failures (engine/tests/test_schema_applies_clean.py)
  workflows  from a template (fork a catalogue workflow, start it, it runs a build to its PR
             and through its approval to completed) and from scratch (create, save, start: it
             advances step by step, waits at its approval gate, resumes when approved); a step
             that fails can be retried (and skipped); a waiting run can be cancelled
  builds     the template's build (a code task) reached its PR on the scripted engine and its
             detail reads back
  api        the workflow engine's latency budget (scripts/latency-budget.sh) and the SQL
             statements of each main list endpoint: constant per page, not per row (measured
             before and after the database gains hundreds of rows and 1,100 agent identities)
  console    signed in through /login as the seeded Owner, every main page reaches its loaded
             state within the page budget with no error boundary, no console error and no 5xx —
             Identity included, on an org holding 1,100 agent identities

One line per check (PASS/FAIL, seconds, what it saw), a summary, exit 1 on any failure.

AS PEOPLE DO IT. Every call is the signed-in Owner's session (the console key is retired once an
Owner is claimed); --api-only claims and signs in over HTTP. What an operator sets up once is set
up through the same screens' APIs: the ceo/cao approval seats, the org's GitHub token and the
project's repository (the GitHub fake's), the identity policy of a one-operator install. Consent
at Start, a build's plan approval (two people, never the requester, each stepping up), and its
grant card are answered as the sheets answer them. The egress proxy runs beside the API, as on an
install. The storage watch keeps watching; the stack's own rule sets its floor at 5 GB.

KNOWN FAILURES are never hidden: BOSS_CORE_SMOKE_KNOWN=<check>[,<check>…] (or --known) prints such
a check as KNOWN-FAIL and leaves it out of the exit status, and prints a loud note the day it
passes so it comes off the list. The checks themselves are never relaxed for them.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import secrets
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from e2e.harness import REPO_ROOT  # noqa: E402
from e2e.harness.client import Api, ApiError, owner_api  # noqa: E402
from e2e.harness.target import Target, TargetError  # noqa: E402
from e2e.layout_stability import cls as layout_cls  # noqa: E402

PROJECT = "boss-dogfood"
ORG = "org_boss"
#: A page must reach its loaded state within this (seconds, navigation start to loaded).
PAGE_BUDGET_S = float(os.environ.get("BOSS_CORE_SMOKE_PAGE_BUDGET_S", "3"))
#: How long a workflow run may take to finish on the scripted engine before it is a failure.
RUN_TIMEOUT_S = float(os.environ.get("BOSS_CORE_SMOKE_RUN_TIMEOUT_S", "300"))
#: A list endpoint may need this many more statements on a big page than on a small one (a
#: lazily-filled cache, one extra lookup for a second kind of row). One per row is the bug.
STATEMENT_SLACK = 3
#: The agent identities Identity must cope with: the operator's install held ~1,100 (29 projects
#: x 38 roles) when Identity › Overview took 64 s.
SEED_PROJECTS, SEED_ROLES = 29, 38
#: The template the template check forks: build -> report -> deploy gate -> notify. The build
#: is a real code task on the scripted engine and ends at a pull request on the GitHub fake.
TEMPLATE_KEY = "fast_fix"
#: Who approves a code change's cards: never the person who asked for it, and a tier-3 plan
#: needs two different people.
APPROVER_ROLES = ("admin", "operator")
TERMINAL = {"completed", "failed", "deadlettered", "cancelled", "compensated"}


# ---- results ----------------------------------------------------------------------------------

@dataclass
class Result:
    check: str
    status: str            # PASS | FAIL | KNOWN-FAIL | SKIP
    seconds: float
    detail: str = ""


class CheckFailed(AssertionError):
    pass


class Skip(Exception):
    pass


@dataclass
class Smoke:
    known: set[str] = field(default_factory=set)
    skip: set[str] = field(default_factory=set)
    results: list[Result] = field(default_factory=list)
    started: float = field(default_factory=time.time)

    def run(self, name: str, fn: Callable[[], Optional[str]]) -> bool:
        t0 = time.time()
        if any(name == s or name.startswith(s + ".") for s in self.skip):
            self.results.append(Result(name, "SKIP", 0.0, "skipped by --skip"))
            print(f"{'SKIP':<10} {name:<44} {0.0:>6.1f}s  skipped by --skip", flush=True)
            return False
        try:
            detail = fn() or ""
            status = "PASS"
        except Skip as exc:
            status, detail = "SKIP", str(exc)
        except CheckFailed as exc:
            status, detail = "FAIL", str(exc)
        except ApiError as exc:
            status, detail = "FAIL", str(exc)
        except Exception as exc:  # noqa: BLE001 — a broken check is a failed check, never a crash
            status = "FAIL"
            detail = f"{type(exc).__name__}: {str(exc)[:400]} | " + \
                     " ".join(traceback.format_exc().splitlines()[-3:])[:300]
        if status == "FAIL" and name in self.known:
            status = "KNOWN-FAIL"
        if status == "PASS" and name in self.known:
            detail = f"{detail} [listed as KNOWN but PASSED: take it off the known list]".strip()
        result = Result(name, status, round(time.time() - t0, 1), " ".join(detail.split()))
        self.results.append(result)
        print(f"{result.status:<10} {result.check:<44} {result.seconds:>6.1f}s  "
              f"{result.detail[:600]}", flush=True)
        return status == "PASS"

    def summary(self) -> int:
        failed = [r for r in self.results if r.status == "FAIL"]
        known = [r for r in self.results if r.status == "KNOWN-FAIL"]
        skipped = [r for r in self.results if r.status == "SKIP"]
        passed = [r for r in self.results if r.status == "PASS"]
        verdict = "PASS" if not failed and self.results else "FAIL"
        print(f"\n{verdict}: core smoke — {len(passed)} passed, {len(failed)} failed, "
              f"{len(known)} known failures, {len(skipped)} not run; "
              f"{int(time.time() - self.started)}s in all")
        for r in failed:
            print(f"  FAIL {r.check}: {r.detail[:300]}")
        for r in known:
            print(f"  KNOWN-FAIL {r.check}: {r.detail[:200]}")
        return 0 if verdict == "PASS" else 1


def need(cond: Any, message: str) -> None:
    if not cond:
        raise CheckFailed(message)


# ---- the stack under test ---------------------------------------------------------------------

@dataclass
class Under:
    """What the checks point at: the harness stack's state (keys, ports, DB, logs)."""
    state: Any
    target: Target
    boss_root: Path
    api_log: Path
    with_web: bool

    @property
    def db_url(self) -> str:
        return self.state.database_url.replace("postgresql+psycopg://", "postgresql://")

    def db(self):
        import psycopg

        return psycopg.connect(self.db_url, autocommit=True)


def boot(args: argparse.Namespace, smoke: Smoke) -> Optional[Under]:
    from e2e.harness import stack as stack_mod

    if args.stack == "latest":
        try:
            state = stack_mod.StackState.load()
        except TargetError as exc:
            said = str(exc)
            smoke.run("stack.up", lambda: (_ for _ in ()).throw(CheckFailed(said)))
            return None
        return Under(state, state.target(), stack_mod.BOSS_ROOT,
                     Path(state.run_dir) / "logs" / "api.log", bool(state.web_port))
    # Server-Timing on the API, so the statement-count checks can read each response's count.
    extra = json.loads(os.environ.get("BOSS_E2E_SERVICE_ENV") or "{}")
    extra.setdefault("BOSS_SERVER_TIMING", "1")
    # AND WHICH STATEMENTS (request_metrics._log_line): a page that grows by a statement per row
    # is named with the statement that grew, from this log, instead of only its count. Under
    # artifacts/e2e/*/logs, so CI keeps it with the stack's logs.
    METRICS_LOG.parent.mkdir(parents=True, exist_ok=True)
    METRICS_LOG.unlink(missing_ok=True)
    extra.setdefault("BOSS_METRICS_LOG", str(METRICS_LOG))
    extra.setdefault("BOSS_METRICS_KEEP_SQL", "1")
    # THE EGRESS PROXY, as an install runs it (apps/egress, compose `egress`): under identity
    # enforcement a build gets its clone and GitHub access only through it, and without one every
    # build parks at awaiting_grant (identity/runs.py: egress_not_configured). Its port and the
    # server-to-server key are this run's own; the key is never printed or written down.
    egress_port = stack_mod.free_port()
    extra.setdefault("BOSS_EGRESS_URL", f"http://127.0.0.1:{egress_port}")
    extra.setdefault("BOSS_EGRESS_SERVICE_KEY", secrets.token_urlsafe(32))
    os.environ["BOSS_E2E_SERVICE_ENV"] = json.dumps(extra)
    holder: dict[str, Any] = {}

    def up() -> str:
        stack = stack_mod.LocalStack(with_web=not args.api_only, web_mode="prod")
        holder["stack"] = stack
        try:
            stack.up()
            env = stack_mod.service_env(stack.state, extra={
                "BOSS_EGRESS_PORT": str(egress_port), "BOSS_EGRESS_HOST": "127.0.0.1",
                "BOSS_EGRESS_CONNECT_PORT": "0", "BOSS_LINK_GATEWAY": "off"})
            proc = stack._spawn("egress", [sys.executable, "-m", "apps.egress.boss_egress"], env=env)
            stack_mod.wait_http(f"http://127.0.0.1:{egress_port}/_boss/healthz", timeout=60,
                                what="egress proxy", log=stack._log("egress"), proc=proc)
            if args.api_only:
                claim_without_console(stack)
        except TargetError as exc:
            raise CheckFailed(f"the stack did not come up: {str(exc)[:900]}") from None
        return (f"API, worker, egress{', console (next build + start)' if not args.api_only else ''} "
                f"from {stack_mod.BOSS_ROOT} ({_short_sha(stack_mod.BOSS_ROOT)})")

    ok = smoke.run("stack.up", up)
    stack = holder.get("stack")
    if stack is None:
        return None
    under = Under(stack.state, stack.state.target(), stack_mod.BOSS_ROOT,
                  Path(stack.state.run_dir) / "logs" / "api.log", not args.api_only)
    under.ok = ok  # type: ignore[attr-defined]
    return under


def _short_sha(root: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip() or "?"
    except Exception:  # noqa: BLE001
        return "?"


# ---- the host's disk ----------------------------------------------------------------------------

#: The disposable stack judges the disk it shares with everything else on this machine. A
#: developer laptop or the shared merge-queue box often sits under BOSS's install defaults (warn
#: < 20 % free, critical < 15 %), and at critical the storage watch rightly holds every new step —
#: so every workflow check would fail on the machine, not on the change. The stack's OWN rule says
#: what this run needs instead: the absolute floor (5 GB; the gate wrappers refuse to start under
#: 25 GB) and percentages a few points above it. The storage watch itself is untouched; a disk
#: that really is full still holds the work and fails the checks, loudly.
STACK_THRESHOLDS = {"warn_free_pct": 4.0, "warn_exit_free_pct": 4.5, "critical_free_pct": 3.0,
                    "target_free_pct": 5.0, "floor_free_pct": 2.0, "floor_free_gb": 5.0}


def check_host_disk(u: Under) -> str:
    with u.db() as conn:
        conn.execute("INSERT INTO retention_rules (id, host_id, kind, rule, enabled, source, created_by) "
                     "VALUES ('rule_coresmoke_threshold', NULL, 'threshold', CAST(%s AS JSONB), true, "
                     "'operator', 'core-smoke') ON CONFLICT (kind, COALESCE(host_id, '')) DO UPDATE "
                     "SET rule = retention_rules.rule || EXCLUDED.rule",
                     (json.dumps(STACK_THRESHOLDS),))
        deadline = time.time() + 150
        held = None
        while time.time() < deadline:
            raw = conn.execute("SELECT value FROM system_state WHERE key = 'infra_hold'").fetchone()
            held = (raw[0] if raw else None) or {}
            if not held.get("active"):
                break
            time.sleep(3)
    import shutil

    free = shutil.disk_usage(str(u.boss_root))
    pct = 100.0 * free.free / free.total
    need(not (held or {}).get("active"), f"the storage watch still holds all work "
         f"({str((held or {}).get('reason') or '')[:160]}); {free.free / 2**30:.0f} GB "
         f"({pct:.0f} %) free here")
    return f"{free.free / 2**30:.0f} GB ({pct:.0f} %) free; no infra hold"


# ---- schema -----------------------------------------------------------------------------------

def check_schema_log(u: Under) -> str:
    text_ = u.api_log.read_text(errors="replace") if u.api_log.exists() else ""
    need(text_, f"no API log at {u.api_log}")
    applied = re.findall(r"\[ensure_schema\] applied (\d+)/(\d+) statements", text_)
    failed = [line.split("FAILED:", 1)[1].strip()[:200]
              for line in text_.splitlines() if "[ensure_schema] FAILED" in line]
    need(applied, "the API never logged '[ensure_schema] applied …': the schema was not applied")
    need(not failed, f"{len(failed)} statement(s) FAILED in ensure_schema: " + " || ".join(failed[:3]))
    ok, total = applied[-1]
    need(ok == total, f"ensure_schema applied {ok}/{total} statements")
    return f"ensure_schema applied {ok}/{total} statements, 0 FAILED"


def check_schema_ledger(u: Under) -> str:
    with u.db() as conn:
        row = conn.execute("SELECT statements, failed, failures FROM schema_apply_runs "
                           "ORDER BY id DESC LIMIT 1").fetchone()
    need(row, "schema_apply_runs has no row: the apply was never recorded")
    statements, failed, failures = row
    need(int(failed or 0) == 0, f"the last apply recorded {failed} failure(s): "
         f"{json.dumps(failures)[:400]}")
    return f"last apply: {statements} statements, 0 failed"


def _scratch_db(u: Under, name: str) -> str:
    """A boss_test_* database on the STACK's own Postgres (thrown away with the stack): the
    suites' guard refuses any other name, and the shared test database is never touched."""
    with u.db() as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{name}"')
    return u.state.database_url.rsplit("/", 1)[0] + "/" + name


def _pytest(u: Under, url: str, argv: list[str], env_extra: Optional[dict[str, str]] = None,
            timeout: int = 300) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BOSS_", "DATABASE_URL"))}
    env.update({"PYTHONPATH": f"{u.boss_root}{os.pathsep}{u.boss_root / 'engine'}",
                "DATABASE_URL": url, "BOSS_TEST_DATABASE_URL": url, "PYTHONDONTWRITEBYTECODE": "1",
                **(env_extra or {})})
    return subprocess.run([sys.executable, *argv], cwd=str(u.boss_root), env=env,
                          capture_output=True, text=True, timeout=timeout)


def _tail(done: subprocess.CompletedProcess, n: int = 6) -> str:
    lines = [l for l in (done.stdout + done.stderr).splitlines() if l.strip()]
    # Never echo a connection string, whatever a failing test printed.
    return " | ".join(re.sub(r"postgresql(\+psycopg)?://\S+", "<db>", l)[:240] for l in lines[-n:])


def check_schema_fresh(u: Under) -> str:
    url = _scratch_db(u, "boss_test_core_schema")
    done = _pytest(u, url, ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-x",
                            "engine/tests/test_schema_applies_clean.py"])
    need(done.returncode == 0, f"test_schema_applies_clean failed: {_tail(done)}")
    need(" passed" in done.stdout and "skipped" not in done.stdout.split("passed")[-1],
         f"test_schema_applies_clean did not run: {_tail(done, 2)}")
    return "db/schema.sql applies to a fresh database twice, 0 failures"


# ---- workflows --------------------------------------------------------------------------------

def http_sign_in(api_url: str, origin: str, person: Any) -> str:
    """Sign in over HTTP as the sign-in page does (POST /v1/auth/login, then the authenticator
    code when the role has one): the API-only run's people, with no console to sign in through."""
    from e2e.harness.identity import fresh_totp

    jar: dict[str, str] = {}      # by hand: the session cookie is Secure, which urllib's jar keeps off http

    def post(path: str, body: dict) -> dict:
        headers = {"Content-Type": "application/json", "Origin": origin, "Sec-Fetch-Site": "same-origin"}
        if jar:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        req = urllib.request.Request(api_url.rstrip("/") + path, data=json.dumps(body).encode(),
                                     method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=60) as res:
            for c in res.headers.get_all("Set-Cookie") or []:
                name, _, value = c.split(";", 1)[0].partition("=")
                jar[name.strip()] = value.strip()
            return json.loads(res.read() or b"{}")
    got = post("/v1/auth/login", {"email": person.email, "password": person.password})
    if got.get("next") == "mfa":
        need(person.totp_secret, f"{person.role}: asked for a code but the seed gave no TOTP secret")
        got = post("/v1/auth/mfa/totp", {"code": fresh_totp(person.totp_secret)})
    need(got.get("next") in (None, "done"), f"{person.role}: sign-in stopped at {got.get('next')!r}")
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def claim_without_console(stack: Any) -> None:
    """--api-only: claim the first Owner and seed one person per role exactly as the stack does
    for the console (harness/identity.py), with the API's own origin as the public origin (there
    is no console to bind). Credentials go only to the run dir's 0600 seed file."""
    from e2e.harness import identity
    from e2e.harness import stack as stack_mod

    host = identity.local_host(stack_mod.service_env(stack.state), stack_mod.BOSS_ROOT)
    origin = f"http://127.0.0.1:{stack.state.api_port}"
    claimant = identity.Claimant(password=identity.claim_password())
    if not identity.setup_status(origin).get("claimed"):
        identity.claim_owner(origin, identity.setup_token(host), claimant)
    out = Path(stack.state.run_dir) / "seed-accounts.json"
    identity.seed_accounts(host, claimant.email, out)
    stack.state.accounts_file = str(out)
    stack.state.save()


class SessionApi(Api):
    """The API as the signed-in Owner's browser calls it: the session cookie, the console's
    Origin and the X-Boss-CSRF token GET /v1/identity/me hands out. Once an install is claimed
    the legacy console key is retired (identity/legacy.py), so this is the only Owner there is."""

    def __init__(self, base_url: str, cookie: str, origin: str):
        super().__init__(base_url, None, "", PROJECT)
        self.cookie, self.origin = cookie, origin
        req = urllib.request.Request(base_url.rstrip("/") + "/v1/identity/me",
                                     headers={"Cookie": cookie, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as res:
            self.csrf = str(json.loads(res.read()).get("csrf_token") or "")
        need(self.csrf, "GET /v1/identity/me gave the signed-in Owner no csrf_token")

    def _request(self, method: str, path: str, *, body: Any = None,
                 query: Optional[dict[str, Any]] = None, idempotency: bool = False) -> Any:
        import urllib.parse
        import uuid

        url = self.base_url.rstrip("/") + path
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(
                {k: v for k, v in query.items() if v is not None}, doseq=True)
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json", "Cookie": self.cookie, "Origin": self.origin,
                   "X-Boss-CSRF": self.csrf}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if idempotency:
            headers["Idempotency-Key"] = f"core-{uuid.uuid4().hex}"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                rotated = response.headers.get_all("Set-Cookie") or []
            if rotated:
                # A step-up (or any re-authentication) rotates the session: keep the new cookie
                # and the CSRF token that belongs to it, as the browser would.
                jar = dict(c.split("=", 1) for c in self.cookie.split("; ") if "=" in c)
                for c in rotated:
                    name, _, value = c.split(";", 1)[0].partition("=")
                    jar[name.strip()] = value.strip()
                self.cookie = "; ".join(f"{k}={v}" for k, v in jar.items())
                me = urllib.request.Request(self.base_url.rstrip("/") + "/v1/identity/me",
                                            headers={"Cookie": self.cookie, "Accept": "application/json"})
                with urllib.request.urlopen(me, timeout=30) as res:
                    self.csrf = str(json.loads(res.read()).get("csrf_token") or self.csrf)
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed: Any = json.loads(raw)
            except ValueError:
                parsed = raw.decode(errors="replace")[:300]
            if isinstance(parsed, dict) and parsed.get("detail") is None:
                parsed = {"detail": parsed}      # {error, message} bodies: say what they said
            raise ApiError(method, path, exc.code, parsed) from None

class Flow:
    """The workflow calls the console makes (apps/web/app/api/delivery-workflows/route.ts proxies
    each action to exactly these /v1 routes), as the Owner's key — the console's principal."""

    def __init__(self, u: Under, api: Optional[Api] = None):
        self.u = u
        # The Owner's session when the console is up (the key is retired once an Owner is
        # claimed); the install's owner key on an unclaimed, API-only stack.
        self.api: Api = api or owner_api(u.target)
        self.notes: dict[str, Any] = {}

    def body(self, **kw: Any) -> dict[str, Any]:
        # No `actor`: under identity enforce the API binds it to the key's principal and refuses
        # any name (403 actor_mismatch), as the console's own calls name nobody.
        return {"project_id": PROJECT, **kw}

    def start(self, key: str, run_input: dict[str, Any]) -> str:
        """POST start, as the console's Start does (lib/identity/consent.ts withConsent): a 409
        consent_required is answered as the Owner answers the consent sheet — "For this run
        only" (POST /v1/identity/me/delegations) — and the same start is sent again, once."""
        body = self.body(workflow_key=key, input=run_input, dedupe_key=f"core-{key}-{time.time_ns()}")
        try:
            out = self.api.post("/v1/delivery-workflows/start", body)
        except ApiError as exc:
            ask = exc.body.get("detail") if isinstance(exc.body, dict) else None
            ask = ask if isinstance(ask, dict) else exc.body
            if exc.status != 409 or not isinstance(ask, dict) or ask.get("error") != "consent_required":
                raise
            self.consent(ask)
            out = self.api.post("/v1/delivery-workflows/start", body)
        run = out.get("run") or out
        need(run.get("id"), f"start answered without a run id: {json.dumps(out)[:300]}")
        return str(run["id"])

    def consent(self, ask: dict[str, Any]) -> None:
        grant: dict[str, Any] = {"agents": [a["id"] for a in ask.get("agents") or []],
                                 "permissions": list(ask.get("permissions") or []),
                                 "projects": list(ask.get("projects") or []),
                                 "kind": "task", "purpose": ask.get("task") or "core smoke"}
        if ask.get("task_run_id"):
            grant["task_run_id"] = ask["task_run_id"]
        if not any(d.get("kind") == "task" for d in ask.get("durations") or []):
            grant["kind"], grant["days"] = "standing", 1
        github, local = ask.get("github") or {}, ask.get("local") or {}
        if github.get("repos"):
            grant["github"] = {"repos": list(github["repos"]), **(github.get("permissions") or {})}
        if local.get("repos"):
            grant["local"] = {"repos": list(local["repos"])}
        self.api.post("/v1/identity/me/delegations", grant)

    def read(self, run_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        body = self.api.get(f"/v1/workflow-runs/{run_id}", project_id=PROJECT)
        run = body.get("run", body)
        return run, body.get("steps") or run.get("steps") or []

    def wait(self, run_id: str, until: Callable[[dict, list], bool], what: str,
             timeout: float = 60.0) -> tuple[dict, list]:
        deadline = time.time() + timeout
        run: dict = {}
        steps: list = []
        while time.time() < deadline:
            run, steps = self.read(run_id)
            if until(run, steps):
                return run, steps
            if run.get("status") in TERMINAL and not until(run, steps):
                break
            time.sleep(0.5)
        raise CheckFailed(f"run {run_id} never {what} within {int(timeout)}s: run "
                          f"{run.get('status')} ({str(run.get('error') or '')[:200]}); steps "
                          + ", ".join(f"{s.get('step_id')}={s.get('status')}"
                                      f"{'(' + str(s.get('last_error'))[:120] + ')' if s.get('last_error') else ''}"
                                      for s in steps))

    def create(self, name: str, steps: list[dict[str, Any]], entry: str) -> str:
        made = self.api.post("/v1/delivery-workflows/create", self.body(name=name))
        definition = made.get("definition") or {}
        need(definition.get("id") and definition.get("workflow_key"),
             f"create answered no definition: {json.dumps(made)[:300]}")
        saved = self.api.post("/v1/delivery-workflows/save", self.body(
            definition_id=definition["id"], spec={"entry_step": entry, "steps": steps}))
        need(saved.get("version"), f"save published no version: {json.dumps(saved)[:300]}")
        return str(definition["workflow_key"])


def _noop(step_id: str, nxt: list[str]) -> dict[str, Any]:
    return {"id": step_id, "kind": "capability", "binding": {"capability": "cost_check"},
            "next": nxt}


def _gate(step_id: str, nxt: list[str]) -> dict[str, Any]:
    # A PERSON'S gate: the author's "ask me" (approval mode manual). Without it, dev autonomy
    # (BOSSAPP-1441) answers an Approval gate on a development install by itself, and its sweep
    # raced the check's own approve: "409 Decision is already approved" on main and branches.
    return {"id": step_id, "kind": "decision", "question": "Core smoke: go on?", "next": nxt,
            "approval": {"mode": "manual"}}


def _ts(value: Any) -> Optional[float]:
    if not value:
        return None
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def take_approval_seat(f: Flow) -> Optional[str]:
    """A tier-2 gate is approved from the ceo seat (identity/approvals.py), which the claimant
    holds. The signed-in Owner takes it beside them, as an Owner does in Identity › Approval
    seats (PUT /v1/identity/seats/ceo) — what tests/e2e/multirepo does too."""
    if not isinstance(f.api, SessionApi) or not f.u.target.accounts_file:
        return None
    from e2e.harness.identity import load_accounts

    people = load_accounts(Path(f.u.target.accounts_file))
    me = people["owner"].principal_id

    def seat(key: str, who: str) -> None:
        with f.u.db() as conn:
            held = [r[0] for r in conn.execute(
                "SELECT s.principal_id FROM identity_approval_seats s JOIN identity_principals p "
                "ON p.id = s.principal_id WHERE s.seat_key = %s AND p.kind = 'user' "
                "AND p.status = 'active' AND NOT p.network_bound", (key,)).fetchall()]
        if who not in held:
            f.api._request("PUT", f"/v1/identity/seats/{key}", body={"principal_ids": held + [who]},
                           idempotency=True)
    # The Owner approves the workflow's own gates; the code change is approved by others
    # (separation of duties): the Admin and the Operator, from the cao seat — a tier-3 plan
    # needs two people.
    seat("ceo", me)
    for role in APPROVER_ROLES:
        seat("ceo", people[role].principal_id)
        seat("cao", people[role].principal_id)
    # The stack seeds one person per role, so BOSS treats it as a multi-person install and asks
    # each granter to hold GitHub access to the repo themselves (the confused-deputy guard). The
    # e2e GitHub is the install's token on the fake, no person links an account, so the Owner
    # says what a one-operator install says by default (Identity › Policy, the same PUT).
    f.api._request("PUT", "/v1/identity/policy", body={"github_require_user_repo_access": False},
                   idempotency=True)
    # The project's repository, connected as Setup › GitHub connects it (POST easy-connect with
    # the install's token by NAME, never the token): the GitHub fake's e2e-org/e2e-app.
    from e2e.harness.stack import E2E_GITHUB_TOKEN, E2E_REPO_NAME, E2E_REPO_OWNER

    repo = f"{E2E_REPO_OWNER}/{E2E_REPO_NAME}"
    # The org's GitHub access (Setup › GitHub access › Paste a token): what egress mints a run's
    # clone credential from. The token is the GitHub FAKE's fixed one, not a secret.
    f.api.post("/v1/identity/github/token", {"token": E2E_GITHUB_TOKEN, "repos": [repo]})
    bound = f.api.get("/v1/github/repository-bindings", project_id=PROJECT)
    items = bound.get("items") if isinstance(bound, dict) else bound
    if not any(b.get("full_name") == repo and b.get("status", "active") == "active" for b in items or []):
        got = f.api.post("/v1/github/easy-connect", f.body(
            connection_label="core smoke", env_credential_key="BOSS_GITHUB_TOKEN", repository=repo,
            required_permissions=["pull", "push"]))
        need((got.get("repository_binding") or {}).get("full_name") == repo,
             f"connecting {repo} bound no repository: {json.dumps(got)[:300]}")
    return (f"the Owner holds the ceo seat, {' and '.join(APPROVER_ROLES)} the ceo and cao seats; GitHub access is the install's (one operator); "
            f"{repo} connected")


def check_catalogue(f: Flow) -> str:
    seat = take_approval_seat(f)
    f.api.post("/v1/delivery-workflows/catalogue/install", f.body())
    cat = f.api.get("/v1/delivery-workflows/catalogue", project_id=PROJECT)
    items = cat.get("items") if isinstance(cat, dict) else cat
    keys = {str(i.get("key") or i.get("workflow_key")) for i in (items or [])}
    need(TEMPLATE_KEY in keys, f"the catalogue has no {TEMPLATE_KEY} ({len(keys)} templates)")
    listed = f.api.get("/v1/delivery-workflows", project_id=PROJECT)
    rows = listed.get("items") if isinstance(listed, dict) else listed
    need(rows, "GET /v1/delivery-workflows lists no workflows after the catalogue install")
    return (f"{len(keys)} templates in the catalogue, {len(rows)} workflows listed"
            + (f"; {seat}" if seat else ""))


def check_from_scratch(f: Flow) -> str:
    """Create, save, start: it advances step by step, waits at its gate, resumes on approval."""
    key = f.create(f"Core smoke {secrets.token_hex(3)}",
                   [_noop("first", ["second"]), _noop("second", ["gate"]),
                    _gate("gate", ["after"]), _noop("after", [])], "first")
    f.notes["scratch_key"] = key
    spec = f.api.get(f"/v1/delivery-workflows/{key}/spec", project_id=PROJECT)
    got = spec.get("spec") if isinstance(spec.get("spec"), dict) else spec
    need(len(got.get("steps") or []) == 4, f"the saved spec reads back with "
         f"{len(got.get('steps') or [])} steps, not 4")
    run_id = f.start(key, {"title": "core smoke from scratch"})
    f.notes["scratch_run"] = run_id

    def at_gate(run: dict, steps: list) -> bool:
        return any(s.get("step_id") == "gate" and s.get("status") == "waiting"
                   and s.get("decision_id") for s in steps)
    run, steps = f.wait(run_id, at_gate, "reached its approval gate")
    by = {s["step_id"]: s for s in steps}
    for sid in ("first", "second"):
        need(by[sid]["status"] == "succeeded", f"step {sid} is {by[sid]['status']}")
    need(by["after"]["status"] == "pending", f"the step after the gate ran before approval "
         f"({by['after']['status']})")
    boundary = None
    if _ts(by["first"].get("completed_at")) and _ts(by["second"].get("started_at")):
        boundary = _ts(by["second"]["started_at"]) - _ts(by["first"]["completed_at"])
    decision = by["gate"]["decision_id"]
    approved_at = time.time()
    f.api.post(f"/v1/decisions/{decision}/approve", {"note": "core smoke"})
    run, steps = f.wait(run_id, lambda r, s: r.get("status") == "completed",
                        "completed after its gate was approved")
    by = {s["step_id"]: s for s in steps}
    need(all(s.get("status") in ("succeeded", "skipped") for s in steps),
         "completed with a step not green: " + ", ".join(f"{s['step_id']}={s['status']}" for s in steps))
    resume = (_ts(by["after"].get("started_at")) or approved_at) - approved_at
    return (f"run {run_id}: 4 steps green; step boundary "
            f"{'%.2fs' % boundary if boundary is not None else '?'}, approval → resume "
            f"{max(resume, 0):.2f}s")


def check_cancel(f: Flow) -> str:
    key = f.notes.get("scratch_key") or f.create(
        f"Core smoke cancel {secrets.token_hex(3)}", [_gate("gate", ["after"]), _noop("after", [])], "gate")
    run_id = f.start(key, {"title": "core smoke cancel"})
    f.wait(run_id, lambda r, s: any(x.get("status") == "waiting" for x in s), "waited at its gate")
    f.api.post(f"/v1/workflow-runs/{run_id}/cancel", f.body(reason="core smoke", compensate=False))
    run, steps = f.wait(run_id, lambda r, s: r.get("status") == "cancelled", "was cancelled",
                        timeout=30)
    ran_after = [s["step_id"] for s in steps if s.get("step_id") == "after"
                 and s.get("status") not in ("pending", "cancelled", "skipped", None)]
    need(not ran_after, f"a step ran after the cancel: {ran_after}")
    return f"run {run_id} cancelled while waiting at its gate; nothing after it ran"


def check_retry(f: Flow) -> str:
    """A step that fails (a smoke test of an address nothing answers) is retried — it runs again,
    a second attempt — and the operator then skips it, and the run goes on to completed."""
    key = f.create(f"Core smoke retry {secrets.token_hex(3)}", [
        _noop("before", ["probe"]),
        {"id": "probe", "kind": "capability",
         "binding": {"capability": "smoke_test", "inputs": {"url": {"from_input": "probe_url"}}},
         "next": ["after"]},
        _noop("after", [])], "before")
    run_id = f.start(key, {"title": "core smoke retry", "probe_url": "http://core-smoke.invalid/health"})

    def probe(steps: list) -> dict:
        return next((s for s in steps if s.get("step_id") == "probe"), {})
    failed_states = {"failed", "deadlettered"}
    run, steps = f.wait(run_id, lambda r, s: probe(s).get("status") in failed_states,
                        "had its probe step fail")
    def leased() -> int:       # every attempt the runner makes is one step_leased event
        with f.u.db() as conn:
            return int(conn.execute(
                "SELECT count(*) FROM events WHERE entity_id = %s AND event_type = "
                "'workflow.step_leased' AND data->>'step_id' = 'probe'", (run_id,)).fetchone()[0])
    first = leased()
    answer = f.api.post(f"/v1/delivery-workflows/runs/{run_id}/retry-step",
                        f.body(step_id="probe", note="core smoke retry"))
    need(answer.get("status") in ("ready", "pending", "running"),
         f"retry-step did not put the step back: {json.dumps(answer)[:300]}")
    run, steps = f.wait(
        run_id, lambda r, s: leased() > first and probe(s).get("status") in failed_states,
        "ran its probe step again after the retry")
    attempts = leased()
    f.api.post(f"/v1/delivery-workflows/runs/{run_id}/skip-step",
               f.body(step_id="probe", reason="core smoke: the address is unreachable on purpose"))
    run, steps = f.wait(run_id, lambda r, s: r.get("status") == "completed",
                        "completed after the failed step was skipped")
    return (f"run {run_id}: probe failed ({first} attempts), retry ran it again ({attempts} in "
            f"all), skip let the run complete")


def check_from_template(f: Flow) -> str:
    """Fork the catalogue's fast_fix, start the copy, and let the harness's driver follow it:
    the build runs on the scripted engine to a PR, the approval is answered, the run completes."""
    from e2e.harness.drive import Driver, Outcome, run_marker, template_input

    forked = f.api.post("/v1/delivery-workflows/fork", f.body(
        workflow_key=TEMPLATE_KEY, new_name=f"Core smoke fast fix {secrets.token_hex(3)}"))
    key = str((forked.get("definition") or {}).get("workflow_key") or "")
    need(key and forked.get("version"), f"fork answered no copy: {json.dumps(forked)[:300]}")
    stamp = time.strftime("%H%M%S")
    outcome = Outcome("template", key, markers=[run_marker(TEMPLATE_KEY, stamp)])
    # The driver names `owner_principal` as the actor on every call; empty, the API binds it.
    driver = Driver(dataclasses.replace(f.u.target, owner_principal=""), install_catalogue=False,
                    api=_OthersApprove(f.api))
    # What an operator sets up once before a template that deploys can start: a verified host
    # (the harness's stub `ssh` plays it), through the same API the Setup screen uses.
    driver.fixtures.deploy_host_id = driver.fixtures.attempt(
        "adding and verifying the e2e deployment host", driver.fixtures._deploy_host)
    from e2e.harness.stack import E2E_REPO_NAME, E2E_REPO_OWNER

    # The repository the build works in, named as the console's repository picker names it, so
    # the consent covers it (identity/consent._repos_for) — the GitHub fake's bare repo.
    run_input = {**template_input(TEMPLATE_KEY, stamp), "repository": f"{E2E_REPO_OWNER}/{E2E_REPO_NAME}"}
    outcome.run_id = f.start(key, run_input)
    f.notes["template_run"] = outcome.run_id
    import threading

    cards = BuildCards(f, str(outcome.run_id), f.notes.get("login"))
    follower = threading.Thread(target=driver.follow, args=(outcome,),
                                kwargs={"timeout": RUN_TIMEOUT_S}, daemon=True)
    follower.start()
    while follower.is_alive():
        cards.tick()
        follower.join(2.0)
    if cards.errors:
        outcome.problems.insert(0, f"answering the build's cards failed: {cards.errors[-1]}")
    driver.settle_abandoned()
    steps = ", ".join(f"{s['step']}={s['status']}" for s in outcome.steps)
    build = next((s for s in outcome.steps if s["capability"] == "build"), None)
    run, run_steps = f.read(str(outcome.run_id))
    for s in run_steps:
        out = s.get("output") or {}
        if isinstance(out, dict) and out.get("code_task_run_id"):
            f.notes["build_run"] = str(out["code_task_run_id"])
    with f.u.db() as conn:      # what the step says it waits on (not on the API's step summary)
        why = "; ".join(f"{r[0]} {r[1]}: {str(r[2] or '')[:80]} {str(r[3] or '')[:160]}".strip()
                        for r in conn.execute(
                            "SELECT step_id, status, waiting_reason, COALESCE(waiting_detail::text, last_error) "
                            "FROM workflow_step_runs WHERE workflow_run_id = %s AND status NOT IN "
                            "('succeeded', 'skipped', 'pending')", (str(outcome.run_id),)).fetchall())
    f.notes["template_outcome"] = {"status": outcome.status, "verdict": outcome.verdict, "why": why,
                                   "problems": outcome.problems, "steps": steps,
                                   "seconds": outcome.seconds,
                                   "gates": ", ".join(f"{g.step}:{g.answered}" for g in outcome.gates)}
    need(build and build["status"] not in ("pending", "ready", None),
         f"run {outcome.run_id} never started its build: {why} | {'; '.join(outcome.problems)[:400]}; "
         f"steps {steps}")
    need(f.notes.get("build_run"), f"the build step of run {outcome.run_id} names no code task: {steps}")
    return f"run {outcome.run_id} (a fork of {TEMPLATE_KEY}) started its build {f.notes['build_run']}"


def check_template_completed(f: Flow) -> str:
    """The forked template's run, followed through its build, review and approvals, ended
    completed with every step green (the driver's verdict, tests/e2e/harness/drive.py)."""
    got = f.notes.get("template_outcome")
    if not got:
        raise CheckFailed("the template run did not start (see workflows.from_template_starts_its_build)")
    need(got["status"] == "completed" and got["verdict"] == "pass",
         f"run {f.notes.get('template_run')} ended {got['status']} ({got['verdict']}): {got['why']} | "
         f"{'; '.join(got['problems'])[:400]}; steps {got['steps']}")
    return f"completed in {got['seconds']}s; steps {got['steps']}; gates {got['gates'] or 'none'}"


class _OthersApprove:
    """The Owner's API for the driver, except that a gate the Owner may not approve — they asked
    for the code change it releases (separation of duties) — is left to the other people
    (BuildCards approves it), and the driver hears "already answered", not a failure."""

    def __init__(self, api: Api):
        self._api = api

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)

    def post(self, path: str, body: Any = None, **query: Any) -> Any:
        try:
            return self._api.post(path, body, **query)
        except ApiError as exc:
            if path.endswith("/approve") and exc.status == 409 and "Separation of duties" in str(exc):
                raise ApiError("POST", path, 409, {"detail": "already answered: another person "
                               "approves it (separation of duties)"}) from None
            raise


class BuildCards:
    """The cards a build raises, answered as people answer them in Approvals, on the MAIN thread
    while the driver follows the run on another (the browser is not thread-safe):

      * its plan (and merge) approval — by people other than the one who asked for the change
        (separation of duties; a tier-3 plan needs two), each signed in FRESH at that moment, so
        the approval carries a second factor inside the step-up window, as a person's press does;
      * "Let <builder> build for you in this project: give it a standing grant…" — the standing
        grant it names, from My account › Agents acting for me (POST /v1/identity/me/delegations).
    Each card is answered once; a refusal is recorded and reported with the run."""

    def __init__(self, f: "Flow", workflow_run_id: str, login: Optional[Callable[[str], str]]):
        self.f, self.run_id, self.login = f, workflow_run_id, login
        self.seen: set[str] = set()
        self.answered: list[str] = []
        self.errors: list[str] = []

    def _approvers(self) -> list[tuple[Api, Any]]:
        if self.login is None or not isinstance(self.f.api, SessionApi):
            return [(self.f.api, None)]
        from e2e.harness.identity import load_accounts

        people = load_accounts(Path(self.f.u.target.accounts_file or ""))
        return [(SessionApi(self.f.u.target.api_url, self.login(role), self.f.api.origin),
                 people[role]) for role in APPROVER_ROLES]

    @staticmethod
    def _approve(api: Api, person: Any, decision_id: str) -> None:
        """Approve; asked to step up (401 step_up_required), step up as the person does in the
        sheet — their authenticator code, or their password when their role has no second
        factor (POST /v1/auth/step-up) — and send the SAME approval again, once."""
        body = {"note": "core smoke"}
        try:
            api.post(f"/v1/decisions/{decision_id}/approve", body)
        except ApiError as exc:
            said = exc.body.get("detail") if isinstance(exc.body, dict) else None
            if exc.status != 401 or person is None or "step_up_required" not in json.dumps(said or exc.body):
                raise
            from e2e.harness.identity import fresh_totp

            step = ({"method": "totp", "code": fresh_totp(person.totp_secret)} if person.totp_secret
                    else {"method": "password", "password": person.password})
            api.post("/v1/auth/step-up", step)
            api.post(f"/v1/decisions/{decision_id}/approve", body)

    def tick(self) -> None:
        try:
            with self.f.u.db() as conn:
                asks = conn.execute(
                    "SELECT r.id, r.decision_id FROM code_task_runs r JOIN decisions d ON "
                    "d.id = r.decision_id WHERE r.finalize_ctx->>'workflow_run_id' = %s AND "
                    "d.status = 'pending'", (self.run_id,)).fetchall()
                # The run's own gates the Owner may not approve (a deploy after their change),
                # a few seconds after they wait, so the driver answers the rest first.
                asks += conn.execute(
                    "SELECT s.step_id, s.decision_id FROM workflow_step_runs s JOIN decisions d ON "
                    "d.id = s.decision_id WHERE s.workflow_run_id = %s AND s.status = 'waiting' AND "
                    "d.status = 'pending' AND s.updated_at < now() - interval '4 seconds'",
                    (self.run_id,)).fetchall()
                waits = conn.execute(
                    "SELECT id, finalize_ctx->'person_wait' FROM code_task_runs WHERE "
                    "finalize_ctx->>'workflow_run_id' = %s AND phase = 'awaiting_grant'",
                    (self.run_id,)).fetchall()
            for build_id, decision_id in asks:
                if decision_id in self.seen:
                    continue
                self.seen.add(decision_id)
                for approver, person in self._approvers():   # one approval each; tier 3 needs two
                    try:
                        self._approve(approver, person, decision_id)
                    except ApiError as exc:
                        if exc.status != 409:           # 409: this person already approved it
                            raise
                self.answered.append(f"approved {decision_id}")
            for build_id, found in waits:
                for w in found if isinstance(found, list) else [found]:
                    scope = (w or {}).get("scope") or {}
                    key = f"{build_id}:{(w or {}).get('decision_id')}"
                    if not scope.get("agents") or key in self.seen:
                        continue
                    self.seen.add(key)
                    grant = {"agents": list(scope["agents"]),
                             "permissions": list(scope.get("permissions") or []),
                             "projects": [PROJECT], "kind": "standing", "days": 1,
                             "purpose": "core smoke: let the builder build"}
                    if scope.get("repos"):
                        grant["github"] = {"repos": list(scope["repos"])}
                    self.f.api.post("/v1/identity/me/delegations", grant)
                    self.answered.append(f"granted {build_id}")
        except Exception as exc:  # noqa: BLE001 — reported with the run's outcome
            self.errors.append(str(exc)[:300])


def check_build(f: Flow) -> str:
    build = f.notes.get("build_run")
    if not build:
        raise CheckFailed("the template run recorded no code_task_run_id: no build to read")
    detail = f.api.get(f"/v1/code-tasks/{build}", project_id=PROJECT)
    run = detail.get("run", detail) if isinstance(detail, dict) else {}
    pr = run.get("pull_request_url") or (detail.get("pull_request") or {}).get("url") \
        if isinstance(detail, dict) else None
    status = str(run.get("status"))
    need(status in ("succeeded", "completed", "blocked", "failed", "done"), f"build {build} is still {status} "
         f"(phase {run.get('phase')}): {str(run.get('error') or '')[:300]}")
    need(pr, f"build {build} ended {status} without a pull request: {str(run.get('error') or '')[:300]}")
    listed = f.api.get("/v1/code-tasks", project_id=PROJECT)
    ids = {str(i.get("id")) for i in (listed.get("code_tasks") or listed.get("items") or [])}
    need(build in ids, f"build {build} is not in GET /v1/code-tasks")
    note = "" if status in ("succeeded", "completed") else f" ({str(run.get('error') or '')[:200]})"
    return f"build {build} ran on the scripted engine to PR {pr}; it ended {status}{note}"


# ---- seeding (the stack's own database; never anyone else's) -----------------------------------

def seed_agents(u: Under, projects: int, roles: int, tag: str) -> int:
    """`projects` x `roles` agent identities in org_boss, the shape an install grows: one role
    agent per role per project, each with its Passport and role row (bulk SQL, about a second)."""
    try:
        from boss_engine.identity.permissions_gen import PASSPORT_PRESETS

        ceiling = sorted(PASSPORT_PRESETS["builder"].permissions)
    except Exception:  # noqa: BLE001 — an older checkout: Passports without a ceiling still list
        ceiling = []
    with u.db() as conn:
        sponsor = conn.execute("SELECT id FROM identity_principals WHERE org_id = %s AND kind = "
                               "'user' ORDER BY created_at LIMIT 1", (ORG,)).fetchone()
        if sponsor is None:
            # --api-only: no console, so nobody was claimed. A sponsor row of its own.
            conn.execute("INSERT INTO identity_principals (id, org_id, kind, status, display_name) "
                         "VALUES ('usr_coresmoke', %s, 'user', 'active', 'Core smoke sponsor') "
                         "ON CONFLICT DO NOTHING", (ORG,))
            sponsor = ("usr_coresmoke",)
        ws = conn.execute("SELECT workspace_id FROM projects WHERE id = %s", (PROJECT,)).fetchone()
        p = {"t": tag, "n": projects, "nr": roles, "o": ORG, "s": sponsor[0], "w": ws[0], "k": ceiling}
        agent = "'agt_' || %(t)s || lpad(p::text, 3, '0') || lpad(r::text, 2, '0')"
        conn.execute("INSERT INTO projects (id, workspace_id, name, slug) SELECT %(t)s || '-p' || g, "
                     "%(w)s, 'Seeded project ' || g, %(t)s || '-p' || g FROM generate_series(1, %(n)s) g "
                     "ON CONFLICT DO NOTHING", p)
        conn.execute(f"INSERT INTO identity_principals (id, org_id, kind, status, display_name) "
                     f"SELECT {agent}, %(o)s, 'agent', 'active', 'Seeded role ' || lpad(r::text, 2, '0') "
                     f"FROM generate_series(1, %(n)s) p, generate_series(1, %(nr)s) r ON CONFLICT DO NOTHING", p)
        conn.execute(f"INSERT INTO identity_agent_passports (agent_id, role_key, sponsor_principal_id, "
                     f"ceiling_preset) SELECT {agent}, 'seeded_role_' || lpad(r::text, 2, '0'), %(s)s, "
                     f"'builder' FROM generate_series(1, %(n)s) p, generate_series(1, %(nr)s) r "
                     f"ON CONFLICT DO NOTHING", p)
        if ceiling:
            conn.execute(f"INSERT INTO identity_agent_ceilings (agent_id, permission_key) SELECT {agent}, k "
                         f"FROM generate_series(1, %(n)s) p, generate_series(1, %(nr)s) r, "
                         f"unnest(CAST(%(k)s AS TEXT[])) k ON CONFLICT DO NOTHING", p)
        conn.execute(f"INSERT INTO roles (id, project_id, role_key, display_name, agent_id, born_by, "
                     f"born_from) SELECT 'role-' || %(t)s || '-' || p || '-' || r, %(t)s || '-p' || p, "
                     f"'seeded_role_' || lpad(r::text, 2, '0'), 'Seeded role ' || lpad(r::text, 2, '0'), "
                     f"{agent}, 'spec-pack', '{{\"kind\": \"pack\"}}'::jsonb "
                     f"FROM generate_series(1, %(n)s) p, generate_series(1, %(nr)s) r ON CONFLICT DO NOTHING", p)
        n = conn.execute("SELECT count(*) FROM identity_principals WHERE org_id = %s AND kind = 'agent'",
                         (ORG,)).fetchone()[0]
    return int(n)


# ---- api: statements per page and the latency budget --------------------------------------------

#: The list endpoints the main screens page through. {name: path}
LIST_ENDPOINTS = {
    "code_tasks": f"/v1/code-tasks?project_id={PROJECT}&limit=50",
    "workflow_runs": f"/v1/workflow-runs?project_id={PROJECT}&limit=50",
    "workflows": f"/v1/delivery-workflows?project_id={PROJECT}",
    "approvals": f"/v1/decisions/inbox?project_id={PROJECT}",
    "tasks": f"/v1/tasks?project_id={PROJECT}",
    "events": f"/v1/events?project_id={PROJECT}&limit=50",
    "projects": "/v1/projects",
    "identity_agents": "/v1/identity/agents",
}


#: The API's per-request log (BOSS_METRICS_LOG): each request's statement texts.
METRICS_LOG = REPO_ROOT / "artifacts" / "e2e" / "core-smoke-metrics" / "logs" / "api-requests.jsonl"


def _logged_sql(path: str, since: int) -> Optional[list[str]]:
    """The statements of the last request to `path` logged after line `since`, or None."""
    try:
        lines = METRICS_LOG.read_text(encoding="utf-8").splitlines()[since:]
    except OSError:
        return None
    want = path.split("?", 1)[0]
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("path") == want and isinstance(row.get("sql"), list):
            return [str(x) for x in row["sql"]]
    return None


def _log_lines() -> int:
    try:
        return len(METRICS_LOG.read_text(encoding="utf-8").splitlines())
    except OSError:
        return 0


def measure_statements(u: Under, session: Optional["SessionApi"]) -> dict[str, dict[str, Any]]:
    """Each endpoint's statements (Server-Timing `db;desc="N queries"`) and time, warm."""
    out: dict[str, dict[str, Any]] = {}
    for name, path in LIST_ENDPOINTS.items():
        headers = {"Accept": "application/json"}
        if session is not None:                 # the Owner's session: the console's own reads
            headers.update({"Cookie": session.cookie, "Origin": session.origin,
                            "X-Boss-CSRF": session.csrf})
        else:
            headers["Authorization"] = f"Bearer {u.target.owner_key}"
        got: dict[str, Any] = {}
        # ONE CONNECTION for the warm-up and the measured read: with several API worker processes
        # (BOSSAPP-1642) a new connection may land on a worker whose caches are still cold, and
        # the measured read would count that worker's first fill, not the page.
        import http.client
        from urllib.parse import urlsplit

        base = urlsplit(u.target.api_url)
        conn_cls = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(base.hostname, base.port, timeout=120)
        for _ in range(2):                       # the first warms caches; the second is measured
            logged = _log_lines()
            t0 = time.perf_counter()
            conn.request("GET", (base.path.rstrip("/") + path), headers=headers)
            res = conn.getresponse()
            body = res.read()
            timing = res.getheader("server-timing") or ""
            status = res.status
            ms = (time.perf_counter() - t0) * 1000
            found = re.search(r'db;dur=[\d.]+;desc="(\d+) queries"', timing)
            rows = None
            try:
                parsed = json.loads(body)
                for k in ("items", "code_tasks", "agents", "events", "projects"):
                    if isinstance(parsed, dict) and isinstance(parsed.get(k), list):
                        rows = len(parsed[k])
                        break
                if rows is None and isinstance(parsed, list):
                    rows = len(parsed)
            except ValueError:
                pass
            got = {"status": status, "ms": round(ms), "rows": rows,
                   "queries": int(found.group(1)) if found else None,
                   "sql": _logged_sql(path, logged)}
        conn.close()
        out[name] = got
    return out


def compare_statements(small: dict, big: dict) -> list[str]:
    problems = []
    for name in LIST_ENDPOINTS:
        a, b = small.get(name) or {}, big.get(name) or {}
        if b.get("status") != 200 or a.get("status") != 200:
            problems.append(f"{name}: HTTP {a.get('status')}/{b.get('status')}")
            continue
        if a.get("queries") is None or b.get("queries") is None:
            problems.append(f"{name}: no statement count (is BOSS_SERVER_TIMING on?)")
            continue
        grew_rows = (b.get("rows") or 0) - (a.get("rows") or 0)
        if b["queries"] > a["queries"] + STATEMENT_SLACK:
            problems.append(f"{name}: {a['queries']} statements for {a.get('rows')} rows, "
                            f"{b['queries']} for {b.get('rows')} rows (+{grew_rows} rows) — a "
                            f"statement per row{_grew(a.get('sql'), b.get('sql'))}")
    return problems


def _grew(small: Optional[list[str]], big: Optional[list[str]]) -> str:
    """The statements the big page ran more often than the small one, most first."""
    if not small or not big:
        return ""
    from collections import Counter

    more = Counter(big)
    more.subtract(Counter(small))
    top = [(n, q) for q, n in more.most_common(3) if n > 0]
    return ("; grew: " + " | ".join(f"+{n}x {q[:160]}" for n, q in top)) if top else ""


def check_latency_budget(u: Under) -> str:
    url = _scratch_db(u, "boss_test_core_latency")
    script = u.boss_root / "scripts" / "latency-budget.sh"
    need(script.exists(), f"{script} is missing")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BOSS_", "DATABASE_URL"))}
    env["BOSS_LATENCY_BUDGET_DATABASE_URL"] = url
    env["BOSS_LATENCY_ROUNDS"] = os.environ.get("BOSS_CORE_SMOKE_LATENCY_ROUNDS", "3")
    done = subprocess.run(["bash", str(script)], cwd=str(u.boss_root), env=env,
                          capture_output=True, text=True, timeout=420)
    rows = [l.strip() for l in done.stdout.splitlines()
            if re.match(r"^\s*(run_start|step_boundary|decision_resume|timer_late|child_resume|"
                        r"fanout_first|fanout_last)\b", l)]
    need(done.returncode == 0, f"the latency budget failed: {_tail(done, 8)}")
    return " ; ".join(" ".join(r.split()) for r in rows)[:500] or "within every threshold"


# ---- console ----------------------------------------------------------------------------------

@dataclass
class Page:
    name: str
    path: str                  # with {org} {build} {run} {wf} placeholders
    area: Optional[str] = None # main[data-active=<area>] marks the loaded state of a console area
    ready: str = "h1"          # otherwise: this selector is on screen


#: The key pages whose layout shift is held to layout_cls.BUDGET (the operator's recordings).
LAYOUT_KEY_PAGES = frozenset({"command_center", "projects", "project", "code_tasks", "build_detail",
                              "workflows", "approvals", "setup"})


def console_pages() -> list[Page]:
    a = lambda name, area, extra="": Page(name, f"/?org={{org}}&area={area}{extra}", area)  # noqa: E731
    return [
        a("command_center", "overview"),
        a("projects", "projects"),
        a("project", "project", f"&project_id={PROJECT}"),
        a("code_tasks", "code_tasks"),
        a("build_detail", "code_tasks", "&build={build}"),
        a("workflows", "delivery_workflows"),
        a("workflow_editor", "delivery_workflows", "&wf={wf}"),
        a("workflow_run", "delivery_workflows", "&wfr={run}"),
        a("agent_studio", "workforce"),
        a("approvals", "decisions"),
        Page("identity_overview", "/identity"),
        Page("identity_people", "/identity/people"),
        Page("identity_agents", "/identity/agents"),
        Page("identity_roles", "/identity/roles"),
        Page("identity_groups", "/identity/groups"),
        a("setup", "setup"),
        a("settings", "budget"),            # Settings › Govern (/v2/settings redirects to Setup)
        a("activity", "activity"),
        a("observability", "observability"),
        a("knowledge_graph", "knowledge"),
    ]


class Browser:
    def __init__(self, u: Under):
        from playwright.sync_api import sync_playwright

        self.u = u
        self.origin = u.target.console_url.rstrip("/")
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(headless=True)
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 900})
        # Layout shift on every page the walk opens (tests/e2e/layout_stability/cls.py).
        layout_cls.install(self.context)
        self.page = self.context.new_page()
        self.errors: list[str] = []
        self.bad: list[str] = []
        self.page.on("console", lambda m: self.errors.append(m.text[:300]) if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.errors.append(f"uncaught: {str(e)[:300]}"))
        self.page.on("response", self._response)

    def _response(self, response) -> None:
        # Any 4xx/5xx on the console's origin, named, so a "Failed to load resource" says which.
        if not response.url.startswith(self.origin) or response.status < 400:
            return
        path = response.url[len(self.origin):]
        self.bad.append(f"{response.status} {response.request.method} {path[:160]}")

    def take(self) -> tuple[list[str], list[str]]:
        e, b = self.errors, self.bad
        self.errors, self.bad = [], []
        return e, b

    def sign_in(self) -> str:
        from e2e.harness.identity import load_accounts, sign_in

        owner = load_accounts(Path(self.u.target.accounts_file or ""))["owner"]
        sign_in(self.page, self.origin, owner, next_path=f"/?org={ORG}")
        try:
            self.page.wait_for_selector("main[data-active]", timeout=60_000)
        except Exception:  # noqa: BLE001 — the org gate may stand first; the pages carry ?org
            pass
        self.take()            # the 401 that sends a fresh browser to /login is not a finding
        return "; ".join(f"{c['name']}={c['value']}" for c in self.context.cookies())

    def cookie_for(self, role: str) -> str:
        """A second person's session (its own browser context): the code change's approver,
        who is never the person who asked for it (separation of duties)."""
        from e2e.harness.identity import load_accounts, sign_in

        person = load_accounts(Path(self.u.target.accounts_file or ""))[role]
        context = self.browser.new_context()
        try:
            page = context.new_page()
            sign_in(page, self.origin, person, next_path=f"/?org={ORG}")
            return "; ".join(f"{c['name']}={c['value']}" for c in context.cookies())
        finally:
            context.close()

    def visit(self, page: Page, values: dict[str, str]) -> str:
        from e2e.harness.console import ERROR_TEXT

        path = page.path
        for k, v in values.items():
            path = path.replace("{" + k + "}", v)
        need("{" not in path, f"nothing to open for {path} (an earlier check made none)")
        t0 = time.time()
        self.page.goto(self.origin + path, wait_until="commit", timeout=120_000)
        budget_ms = int(PAGE_BUDGET_S * 1000)
        slow = None
        try:
            self._loaded(page, budget_ms)
        except Exception:  # noqa: BLE001 — over budget: how long it really takes, up to 90 s
            try:
                self._loaded(page, 90_000)
                slow = time.time() - t0
            except Exception:  # noqa: BLE001
                slow = -1
        took = time.time() - t0
        try:
            self.page.wait_for_load_state("networkidle", timeout=4_000)
        except Exception:  # noqa: BLE001 — live panels poll; what loaded is what counts
            pass
        # The infra strip and host advice speak about THIS MACHINE (its disk, its host helper),
        # not the screen: reported beside the result, never failing it (as the console walk does).
        banners, host = self.page.evaluate("""() => {
            const vis = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
            const hostish = (e) => !!e.closest('[data-testid=infra-strip], [data-testid=host-advice]');
            const all = Array.from(document.querySelectorAll('[role=alert], .error-banner')).filter(vis);
            const text = (e) => (e.innerText || '').trim().split('\\n')[0].slice(0, 120);
            return [all.filter(e => !hostish(e)).map(text).filter(Boolean),
                    all.filter(hostish).map(text).filter(Boolean)];
        }""") or [[], []]
        # NOTHING JUMPS WHILE IT FILLS IN (console-no-jank, 2027-01-02): a key page whose layout
        # shift is over the budget fails, naming what moved most.
        shift = layout_cls.read(self.page)
        body = self.page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 20000)") or ""
        boundary = ERROR_TEXT.search(body)
        errors, bad = self.take()
        problems = []
        if slow == -1:
            problems.append(f"never reached its loaded state ({self._ready_desc(page)}) in 90s")
        elif slow:
            problems.append(f"loaded in {slow:.1f}s, over the {PAGE_BUDGET_S:g}s budget")
        if boundary:
            problems.append(f"error boundary: '{boundary.group(0)}'")
        if banners:
            problems.append("error banner: " + " | ".join(banners[:2]))
        if bad:
            problems.append("failed requests: " + ", ".join(sorted(set(bad))[:4]))
        if errors:
            problems.append("console errors: " + " | ".join(sorted(set(errors))[:3]))
        if page.name in LAYOUT_KEY_PAGES:
            over = layout_cls.verdict(page.name, shift)
            if over:
                problems.append(over)
        need(not problems, f"{path}: " + "; ".join(problems))
        note = f" (host: {host[0]})" if host else ""
        cls_note = f", CLS {shift['cls']:g}" if shift.get("cls") is not None else ""
        return f"{path} loaded in {took:.2f}s{cls_note}{note}"

    def _ready_desc(self, page: Page) -> str:
        return f'main[data-active="{page.area}"]' if page.area else page.ready

    def _loaded(self, page: Page, timeout_ms: int) -> None:
        deadline = time.time() + timeout_ms / 1000
        if page.area:
            self.page.wait_for_selector(f'main[data-active="{page.area}"]', timeout=timeout_ms)
            left = max(100, int((deadline - time.time()) * 1000))
            self.page.wait_for_selector('[data-testid="console-loading"]', state="detached",
                                        timeout=left)
        else:
            self.page.wait_for_selector(page.ready, timeout=timeout_ms)
        left = max(100, int((deadline - time.time()) * 1000))
        # A skeleton or spinner still standing is not "loaded".
        self.page.wait_for_function("""() => {
            const vis = (e) => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
            return !Array.from(document.querySelectorAll('[aria-busy=true], [data-loading=true]')).some(vis);
        }""", timeout=left)

    def close(self) -> None:
        for close in (self.context.close, self.browser.close, self._pw.stop):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


# ---- the run ----------------------------------------------------------------------------------

def run_checks(args: argparse.Namespace, smoke: Smoke, u: Under) -> None:
    api_only = args.api_only or not u.with_web
    smoke.run("stack.host_disk", lambda: check_host_disk(u))
    smoke.run("schema.ensure_schema_log", lambda: check_schema_log(u))
    smoke.run("schema.apply_ledger", lambda: check_schema_ledger(u))
    smoke.run("schema.fresh_database", lambda: check_schema_fresh(u))

    browser: Optional[Browser] = None
    cookie: Optional[str] = None
    if not api_only:
        holder: dict[str, Any] = {}

        def sign_in() -> str:
            holder["b"] = Browser(u)
            holder["cookie"] = holder["b"].sign_in()
            return "signed in through /login as the seeded Owner"
        if smoke.run("console.sign_in", sign_in):
            browser, cookie = holder["b"], holder["cookie"]
        elif holder.get("b"):
            holder["b"].close()

    # THE OWNER'S SESSION for every API call: once an Owner is claimed the install's console key
    # is retired (identity/legacy.py), so this is what the console itself uses.
    session: Optional[Api] = None
    login: Optional[Callable[[str], str]] = None
    people = None
    if u.target.accounts_file:
        from e2e.harness.identity import load_accounts

        people = load_accounts(Path(u.target.accounts_file))
    if browser is not None and cookie:
        origin = u.target.console_url.rstrip("/")
        login = browser.cookie_for
    elif people is not None:
        origin = u.target.api_url.rstrip("/")
        login = lambda role: http_sign_in(u.target.api_url, origin, people[role])  # noqa: E731

        def sign_in_http() -> str:
            holder["cookie"] = login("owner")
            return "signed in over HTTP (password + code) as the seeded Owner"
        holder: dict[str, Any] = {}
        if smoke.run("api.sign_in", sign_in_http):
            cookie = holder["cookie"]
    if cookie and login is not None:
        try:
            session = SessionApi(u.target.api_url, cookie, origin)
        except Exception as exc:  # noqa: BLE001
            print(f"note: no session API ({exc}); using the owner key", flush=True)
    f = Flow(u, session)
    f.notes["login"] = login
    smoke.run("workflows.catalogue", lambda: check_catalogue(f))
    smoke.run("workflows.from_scratch_to_completed", lambda: check_from_scratch(f))
    smoke.run("workflows.cancel", lambda: check_cancel(f))
    smoke.run("workflows.retry_failed_step", lambda: check_retry(f))
    smoke.run("workflows.from_template_starts_its_build", lambda: check_from_template(f))
    smoke.run("builds.code_task_reached_pr", lambda: check_build(f))
    smoke.run("workflows.from_template_to_completed", lambda: check_template_completed(f))

    # The small page carries every kind of card whose reads are paid once per page (a pending
    # guarded card), so the big page's growth is what a ROW costs, not whether a workflow left a
    # gate pending at that moment (tests/e2e/harness/perf_seed.seed_guarded).
    try:
        from e2e.harness.perf_seed import seed_guarded

        seed_guarded(u.state.database_url)
    except Exception as exc:  # noqa: BLE001 — the measure below names what is missing
        print(f"note: no guarded cards seeded ({exc})", flush=True)
    small = measure_statements(u, session)
    tag = f"cs{secrets.token_hex(2)}"
    seeded: dict[str, Any] = {}

    def seed() -> str:
        from e2e.harness.perf_seed import seed as perf_seed

        seeded.update(perf_seed(u.state.database_url))
        seeded["agents"] = seed_agents(u, SEED_PROJECTS, SEED_ROLES, tag)
        need(seeded["agents"] >= SEED_PROJECTS * SEED_ROLES, f"only {seeded['agents']} agents seeded")
        return ", ".join(f"{k} {v}" for k, v in seeded.items())
    seeded_ok = smoke.run("api.seed_volume", seed)

    def statements() -> str:
        if not seeded_ok:
            raise Skip("the volume was not seeded")
        big = measure_statements(u, session)
        problems = compare_statements(small, big)
        if session is None:
            problems = [p for p in problems if not p.startswith("identity_agents: HTTP 401")]
        need(not problems, "; ".join(problems))
        return "; ".join(f"{n} {small[n]['queries']}→{big[n]['queries']}q "
                         f"({small[n]['rows']}→{big[n]['rows']} rows, {big[n]['ms']}ms)"
                         for n in LIST_ENDPOINTS if big.get(n, {}).get("status") == 200)
    smoke.run("api.statements_per_page", statements)
    smoke.run("api.workflow_latency_budget", lambda: check_latency_budget(u))

    if browser is not None:
        values = {"org": ORG, "build": f.notes.get("build_run") or "{build}",
                  "run": f.notes.get("template_run") or f.notes.get("scratch_run") or "{run}",
                  "wf": f.notes.get("scratch_key") or "{wf}"}
        try:
            for page in console_pages():
                name = f"console.{page.name}"
                if page.name.startswith("identity") and seeded_ok:
                    name += "_1100_agents"     # a fixed name, so a known-failure list can name it
                smoke.run(name, lambda p=page: browser.visit(p, values))
        finally:
            browser.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/core-smoke.sh", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stack", choices=["new", "latest"], default="new",
                        help="boot a disposable stack (default) or use the one `scripts/e2e.sh up` left")
    parser.add_argument("--api-only", action="store_true", help="no console: no next build, no browser")
    parser.add_argument("--keep", action="store_true", help="leave the stack up afterwards")
    parser.add_argument("--known", action="append", default=[],
                        help="a check expected to fail (reported KNOWN-FAIL); also BOSS_CORE_SMOKE_KNOWN")
    parser.add_argument("--skip", action="append", default=[],
                        help="leave a check (or a group: `api`) out, reported SKIP — for a lighter CI run")
    parser.add_argument("--report", help="write the results as JSON here")
    args = parser.parse_args(argv)
    known = {k.strip() for k in (os.environ.get("BOSS_CORE_SMOKE_KNOWN", "").split(",") + args.known)
             if k.strip()}
    smoke = Smoke(known=known, skip=set(args.skip))
    under: Optional[Under] = None
    try:
        under = boot(args, smoke)
        if under is not None and getattr(under, "ok", True):
            run_checks(args, smoke, under)
    except KeyboardInterrupt:
        smoke.results.append(Result("interrupted", "FAIL", 0.0, "interrupted"))
    finally:
        if under is not None and args.stack == "new" and not args.keep:
            from e2e.harness.stack import stop_state

            left = stop_state(under.state)
            if left:
                smoke.results.append(Result("stack.down", "FAIL", 0.0, "; ".join(left)[:400]))
                print(f"FAIL       stack.down: still running: {'; '.join(left)[:400]}")
        elif under is not None and args.keep:
            print(f"kept the stack: {under.state.run_dir} (scripts/e2e.sh down stops it)")
    if args.report:
        Path(args.report).write_text(json.dumps([r.__dict__ for r in smoke.results], indent=2))
    return smoke.summary()


if __name__ == "__main__":
    sys.exit(main())
