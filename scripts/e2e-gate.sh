#!/usr/bin/env bash
# The end-to-end release gate (docs/operations/TEST_TIERS.md).
#
#   scripts/e2e-gate.sh plumbing [--boss-root DIR] [--image IMAGE] [--keep]
#       Tier A, <= 5 min, no model calls: BOSS's real post-agent pipeline on a known-good app
#       (tests/e2e/fixtures/helpdesk-mini): clone through a GitHub 502, package.json hardening,
#       the clean install as the run's uid, the web gate composed from what the app defines (and
#       on a second, plain Node ESM fixture: tests/e2e/fixtures/plain-node), the app-start proof with the connector's
#       wiring smoke, the connector's own suite, the blocked-build words, the pull request
#       through a 502, a deploy to a local target, the retry policy, and an approval that needs
#       step-up. One PASS/FAIL table; exit 1 on any FAIL.
#   scripts/e2e-gate.sh engines [--boss-root DIR] [--image IMAGE] [--keep]
#       Tier A, no model calls: BOSS's REAL governed build pipeline end to end on the scripted
#       conformance engine (engine/boss_engine/services/scripted_engine.py), as the poorest engine
#       (no sessions, no read-only mode) and the richest (every Claude Code capability), over a
#       clean build, a failing test, a reviewer BLOCKER, a server that crashes on start and an
#       engine that cannot run. Every engine must show the same stages, gates, fix rounds, PR,
#       events, profile fields and failure words (tests/e2e/gate/engines.py). Same container.
#   scripts/e2e-gate.sh journeys [--boss-root DIR] [--image IMAGE] [--keep]
#       Tier A, no model calls: the golden journeys' runner (engine/boss_engine/services/
#       golden_journeys, BOSSAPP-1284) plays every journey that runs on the scripted engine
#       against BOSS's REAL API app, and each must come out green on the Acceptance Agent's
#       verdict (tests/e2e/gate/journeys.py). Same container and world as `engines`.
#   scripts/e2e-gate.sh onboarding_chain [--under-test DIR] [--image IMAGE] [--keep] [--steps 1,2,3,4,5] [--known CHECK]
#       Tier A, no model, ~2.5 min: "Onboard a config file" end to end on BOSS's real API and
#       worker laid out as the installer's compose lays them out: the API in the api image
#       through its sandbox entrypoint (NET_ADMIN: fenced builds, a sealed Acceptance sandbox),
#       the worker in its own worker-image container with no fence — bad file, corrected file,
#       cancel, unsafe file, no production target; one row per assertion (tests/e2e/gate/onboarding_chain.py).
#   --inner-sandbox seccomp|seccomp+apparmor  (plumbing, engines) create the gate container with the
#       security profiles an install with BOSS_ENGINE_INNER_SANDBOX gives its api and worker
#       (scripts/install/compose_files.sh): BOSS's seccomp profile, plus AppArmor `boss-engine`
#       (loaded on the host first: scripts/sandbox/load_apparmor.sh). The enterprise lane
#       (scripts/enterprise-lane.sh) runs both tiers this way. Default: Docker's own profiles.
#   --enterprise-env FILE  give the gate containers the company network an install's .env
#       names: the package mirrors, the outbound proxy and the extra CA (docs/community/
#       ENTERPRISE_NETWORK.md). Only those settings are read; nothing else in FILE is used. Without
#       it, a box whose only way out is a proxy fails the gate's dependency installs.
#   scripts/e2e-gate.sh complex_app [--boss-root DIR] [--image IMAGE] [--keep] [--only CHECK]
#       Tier A, no model calls, ~5-10 min: a full governed build of a REALISTIC multi-package app
#       (tests/e2e/fixtures/complex-retail: Next.js web, a Node API on Postgres with migrations and
#       seed data, a root boss.preview.command, Playwright tests) on the scripted engine, in the
#       api image through this checkout's sandbox entrypoint (NET_ADMIN: the build uids really
#       fenced, Docker's embedded DNS really there), with a separate build-services Postgres as
#       an install has. Every platform failure the Marquee Retail builds hit is one row: sandbox
#       DNS and refused ports, honest gates (an injected red test is never "passed"), the preview
#       of the declared web app on its own database with health that catches a dead API,
#       Playwright in the sandbox, a host sleep that keeps the live build, an oversized context
#       compacted, and no orphan processes. A row whose fix is still in flight is KNOWN-FAIL
#       (expected-fail, named with its workstream in tests/e2e/gate/complex_app.py) until it
#       lands. The npm and Playwright downloads go to a gate-owned cache volume
#       (BOSS_E2E_GATE_TOOLCHAIN_VOLUME, default boss-e2egate-complex-toolchain) kept between runs.
#   scripts/e2e-gate.sh core [--boss-root DIR] [--api-only] [--known CHECK]
#       Tier A, no model calls, < 6 min of checks: the core use cases on a disposable stack (the
#       e2e harness's real API, worker and console; scripts/core-smoke.sh): schema applied with
#       zero FAILED statements, workflows from a template and from scratch run to completed
#       (approval, retry, cancel), a build to its PR, statements per page and the latency budget,
#       and every main console page loaded in a headless browser within its budget — Identity on
#       an org with 1,100 agent identities. Runs on this machine, not in the gate container.
#   scripts/e2e-gate.sh perf_budget [--boss-root DIR] [--report FILE]
#       Tier A, no model calls, ~15 min: SPEED, which no other tier checks. On a disposable stack
#       seeded with a realistic dataset (~30 projects, thousands of jobs, a ~1M-edge knowledge
#       graph), the key console pages' time to interactive in headless Chromium and the p95 of the
#       read APIs they call, idle and again while a repository index and two scripted builds run,
#       against tests/e2e/perf_budget/budgets.yaml (2.5 s a page, 400 ms a read route); a table of
#       the slowest items and the database's slowest statements (pg_stat_statements). Runs on
#       this machine (scripts/perf-budget.sh), not in the gate container.
#   scripts/e2e-gate.sh agent [--brief <name>] [--with-connector] [--budget-min N] [--keep]
#       Tier B: ONE real, model-driven build of a known-good brief (tests/e2e/briefs/), started
#       on the local install as the test owner through BOSS's API, watched to an opened PR,
#       asserted, timed, and cleaned up after a PASS (scripts/e2e_gate_agent.py).
#
# WHERE IT RUNS. In a THROWAWAY container of the installed worker image (it has boss-sandbox-exec,
# the run uid pool, Node and npm: commands run as a build's own uid, umask 007), next to a
# throwaway Postgres, on a private Docker network; all three are removed afterwards. The
# install's own containers are never restarted, upgraded or written to. The BOSS under test is
# this checkout (or --boss-root: an older commit's checkout, to prove the gate catches its bugs),
# mounted read-only; the gate's own code and fixture always come from this checkout.
#
# Credentials: the throwaway Postgres gets a random password that lives only in a 0600 env file
# in a temporary directory; nothing prints it.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TIER="${1:-}"; shift || true

case "$TIER" in
  plumbing|engines|journeys|onboarding_chain|complex_app) ;;
  agent) exec python3 "$ROOT/scripts/e2e_gate_agent.py" "$@" ;;
  large-repo) exec python3 "$ROOT/scripts/e2e_gate_large_repo.py" "$@" ;;
  core) exec "$ROOT/scripts/core-smoke.sh" "$@" ;;
  perf_budget) exec "$ROOT/scripts/perf-budget.sh" "$@" ;;
  *) echo "usage: scripts/e2e-gate.sh plumbing|engines|journeys|onboarding_chain|complex_app|core|perf_budget [--boss-root DIR] [--image IMAGE] [--keep] [--inner-sandbox MODE]" >&2
     echo "       scripts/e2e-gate.sh agent [--brief <name>] [--with-connector] [--budget-min N] [--keep]" >&2
     echo "       scripts/e2e-gate.sh large-repo [--project ID] [--binding-branch BRANCH] [--budget-min 20] [--self-check]" >&2; exit 2 ;;
esac

BOSS_ROOT="$ROOT"
GIVEN_ROOT=0
UNDER_TEST=""
IMAGE=""
KEEP=0
INNER=off
ENT_ENV=""
ONB_STEPS=""
ONLY=""
ONB_KNOWN="${BOSS_ONBOARDING_KNOWN:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --steps) ONB_STEPS="${2:?--steps needs a list, e.g. 1,2,3}"; shift 2 ;;
    --only) ONLY="${ONLY:+$ONLY,}${2:?--only needs a check group, e.g. sandbox}"; shift 2 ;;
    --known) ONB_KNOWN="${ONB_KNOWN:+$ONB_KNOWN,}${2:?--known needs a check name}"; shift 2 ;;
    --boss-root) BOSS_ROOT="$(cd "${2:?--boss-root needs a directory}" && pwd)"; GIVEN_ROOT=1; shift 2 ;;
    --under-test) UNDER_TEST="$(cd "${2:?--under-test needs a directory}" && pwd)"; shift 2 ;;
    --image) IMAGE="${2:?--image needs an image}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --enterprise-env) ENT_ENV="${2:?--enterprise-env needs an install .env}"; shift 2
      [ -r "$ENT_ENV" ] || { echo "e2e-gate: cannot read $ENT_ENV" >&2; exit 2; } ;;
    --inner-sandbox)
      case "${2:-}" in
        off|seccomp|seccomp+apparmor) INNER="$2"; shift 2 ;;
        *) echo "--inner-sandbox takes off, seccomp or seccomp+apparmor" >&2; exit 2 ;;
      esac ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# THE ONBOARDING CHAIN TESTS THE CODE IT SHIPS WITH. Its checks exercise what this checkout's
# BOSS does (its engine, API, worker and scripted engine), so the BOSS under test is THIS checkout.
# The merge gate passes `--boss-root ~/boss` (the installed source) to every tier; for this tier
# that would test the install's older code with newer checks (PR #448's gate run: 15 of 24
# failed on main 5521f456a). --boss-root is therefore ignored here, and said; --under-test DIR
# names another checkout deliberately (an older commit, to prove a check bites).
if [ "$TIER" = onboarding_chain ]; then
  if [ "$GIVEN_ROOT" = 1 ] && [ "$BOSS_ROOT" != "$ROOT" ]; then
    echo "e2e-gate onboarding_chain: --boss-root $BOSS_ROOT ignored; the journey tests this" \
         "checkout ($(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || echo '?')). Use --under-test DIR for another." >&2
  fi
  BOSS_ROOT="${UNDER_TEST:-$ROOT}"
fi

started=$(date +%s)
command -v docker >/dev/null || { echo "e2e-gate: docker is not available" >&2; exit 2; }
docker info >/dev/null 2>&1 || { echo "e2e-gate: the Docker daemon is not answering" >&2; exit 2; }
if [ -z "$IMAGE" ]; then
  if [ "$TIER" = onboarding_chain ] || [ "$TIER" = complex_app ]; then
    # The API image: its own sandbox entrypoint seals the Acceptance sandbox (NET_ADMIN below).
    IMAGE="$(docker inspect -f '{{.Config.Image}}' boss-community-api-1 2>/dev/null || true)"
    [ -n "$IMAGE" ] || IMAGE="boss-community-api:boss-community"
  else
    IMAGE="$(docker inspect -f '{{.Config.Image}}' boss-community-worker-1 2>/dev/null || true)"
    [ -n "$IMAGE" ] || IMAGE="boss-community-worker:boss-community"
  fi
fi
docker image inspect "$IMAGE" >/dev/null 2>&1 || {
  echo "e2e-gate: no worker image $IMAGE (install BOSS, or pass --image)" >&2; exit 2; }
free_gb=$(df -Pk "${TMPDIR:-/tmp}" | awk 'NR==2 {print int($4/1048576)}')
if [ "${free_gb:-0}" -lt 5 ]; then
  echo "e2e-gate: only ${free_gb} GB free; need 5 GB" >&2; exit 2
fi
[ -f "$BOSS_ROOT/engine/boss_engine/__init__.py" ] || {
  echo "e2e-gate: $BOSS_ROOT is not a BOSS checkout" >&2; exit 2; }
# The install's engine inner-sandbox profiles (the same options compose_files.sh writes).
SECURITY=()
if [ "$INNER" != off ]; then
  [ -f "$ROOT/scripts/sandbox/engine-seccomp.json" ] || {
    echo "e2e-gate: $ROOT/scripts/sandbox/engine-seccomp.json is missing" >&2; exit 2; }
  SECURITY=(--security-opt "seccomp=$ROOT/scripts/sandbox/engine-seccomp.json"
            -e "BOSS_ENGINE_INNER_SANDBOX=$INNER")
  if [ "$INNER" = seccomp+apparmor ]; then
    # The profile list is readable by root only; when this user cannot read it, Docker says so.
    if _aa="$(cat /sys/kernel/security/apparmor/profiles 2>/dev/null)" &&
       ! grep -q '^boss-engine (' <<<"$_aa"; then
      echo "e2e-gate: AppArmor profile boss-engine is not loaded: sudo scripts/sandbox/load_apparmor.sh" >&2; exit 2
    fi
    SECURITY+=(--security-opt apparmor=boss-engine)
  fi
fi

ID="$(date +%s)-$$"
NET="boss-e2egate-$ID"
PG="boss-e2egate-pg-$ID"
GATE="boss-e2egate-$ID"
WORK="$(mktemp -d -t boss-e2egate-XXXX)"
chmod 700 "$WORK"
mkdir -p "$WORK/out"

cleanup() {
  # -v: the Postgres image declares a data VOLUME, and `rm -f` without it left a ~435 MB
  # anonymous volume behind on every run (BOSSAPP-1459). The label sweeps any a crash left.
  docker rm -f -v "$GATE" >/dev/null 2>&1 || true
  docker rm -f -v "$GATE-worker" >/dev/null 2>&1 || true
  docker volume rm "$GATE-work" >/dev/null 2>&1 || true
  docker rm -f -v "$PG" >/dev/null 2>&1 || true
  docker rm -f -v "$PG-bsvc" >/dev/null 2>&1 || true
  docker volume ls -q --filter label=boss-e2egate=1 --filter dangling=true 2>/dev/null |
    xargs docker volume rm >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -f "$WORK/pg.env" "$WORK/gate.env"
  if [ "$KEEP" = 1 ]; then echo "e2e-gate: kept $WORK/out"; else rm -rf "$WORK"; fi
}
trap cleanup EXIT INT TERM HUP

PW="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
umask 077
printf 'POSTGRES_PASSWORD=%s\n' "$PW" > "$WORK/pg.env"
printf 'BOSS_E2E_GATE_PG_URL=postgresql://postgres:%s@%s:5432/postgres\n' "$PW" "$PG" > "$WORK/gate.env"
# BOSS_API_WORKERS (BOSSAPP-1642): the API the tiers start runs this many worker processes.
[ -n "${BOSS_API_WORKERS:-}" ] && printf 'BOSS_API_WORKERS=%s\n' "$BOSS_API_WORKERS" >> "$WORK/gate.env"
umask 022
unset PW

docker network create "$NET" >/dev/null
# The data lives in memory (--tmpfs over the image's declared VOLUME): no volume exists, so a run
# killed before its trap (SIGKILL, a closed terminal) or a copy of these lines that forgets `-v`
# cannot leave one. 43 anonymous Postgres volumes (9.1 GB) had piled up on the operator's laptop
# by 2026-12-03. The gate's databases peak at ~450 MB; BOSS_E2E_GATE_PG_TMPFS raises the ceiling.
docker run -d --name "$PG" --network "$NET" --env-file "$WORK/pg.env" --label boss-e2egate=1 \
  --tmpfs "/var/lib/postgresql/data:rw,size=${BOSS_E2E_GATE_PG_TMPFS:-2g}" \
  postgres:16-alpine >/dev/null || { echo "e2e-gate: could not start Postgres" >&2; exit 2; }
for _ in $(seq 1 60); do
  docker exec "$PG" pg_isready -U postgres -q >/dev/null 2>&1 && break
  sleep 0.5
done
if [ "$TIER" = complex_app ]; then
  # BUILD SERVICES AS AN INSTALL HAS THEM (scripts/install/community-compose.yml `build-services`):
  # a SEPARATE Postgres on port 5433, named build-services on the network, pg_hba `sameuser`, so a
  # build's or a preview's throwaway database is reached the way it is on a laptop install (the
  # fence allows 5433 to the sandbox uids and refuses the BOSS database's 5432).
  docker run -d --name "$PG-bsvc" --network "$NET" --network-alias build-services \
    --env-file "$WORK/pg.env" --label boss-e2egate=1 \
    --tmpfs "/var/lib/postgresql/data:rw,size=${BOSS_E2E_GATE_PG_TMPFS:-2g}" \
    postgres:16-alpine sh -c "printf 'local all postgres trust\nhost sameuser all all scram-sha-256\nhost all postgres all scram-sha-256\n' > /tmp/boss_pg_hba.conf && exec docker-entrypoint.sh postgres -p 5433 -c hba_file=/tmp/boss_pg_hba.conf -c password_encryption=scram-sha-256 -c max_connections=200 -c fsync=off -c synchronous_commit=off -c full_page_writes=off" \
    >/dev/null || { echo "e2e-gate: could not start the build-services Postgres" >&2; exit 2; }
  for _ in $(seq 1 60); do
    docker exec "$PG-bsvc" pg_isready -h 127.0.0.1 -p 5433 -U postgres -q >/dev/null 2>&1 && break
    sleep 0.5
  done
  umask 077
  sed -n 's/^POSTGRES_PASSWORD=//p' "$WORK/pg.env" |
    awk '{printf "BOSS_BUILD_SERVICES_PG_URL=postgresql://postgres:%s@build-services:5433/postgres\n", $0}' >> "$WORK/gate.env"
  umask 022
fi

# The company network (an install's enterprise block), when asked: URLs only, never a credential
# (the installer refuses a URL carrying one), and the CA certificate, mounted read-only.
ENTERPRISE=()
ENTRY=()
if [ -n "$ENT_ENV" ]; then
  for key in BOSS_NPM_REGISTRY BOSS_PIP_INDEX_URL BOSS_UPSTREAM_PROXY BOSS_UPSTREAM_HTTP_PROXY \
             BOSS_UPSTREAM_NO_PROXY BOSS_EGRESS_PRIVATE_ALLOW BOSS_GOPROXY BOSS_MAVEN_MIRROR; do
    val="$(grep -m 1 "^$key=" "$ENT_ENV" | cut -d= -f2- || true)"
    [ -z "$val" ] || ENTERPRISE+=(-e "$key=$val")
  done
  proxy="$(grep -m 1 '^BOSS_UPSTREAM_PROXY=' "$ENT_ENV" | cut -d= -f2- || true)"
  if [ -n "$proxy" ]; then
    no_proxy="localhost,127.0.0.1,$PG,$GATE"
    extra="$(grep -m 1 '^BOSS_UPSTREAM_NO_PROXY=' "$ENT_ENV" | cut -d= -f2- || true)"
    [ -z "$extra" ] || no_proxy="$no_proxy,$extra"
    # with-extra-ca REBUILDS NO_PROXY from its own service list + BOSS_UPSTREAM_NO_PROXY when
    # BOSS_UPSTREAM_PROXY is set, clobbering a plain -e NO_PROXY. The gate's throwaway names
    # ($GATE is the worker's control plane, $PG its Postgres) must survive that rebuild, or the
    # worker's own polls leave through the company proxy and die (first proxy-only-box run).
    ENTERPRISE+=(-e "HTTPS_PROXY=$proxy" -e "https_proxy=$proxy" -e "NO_PROXY=$no_proxy" -e "no_proxy=$no_proxy"
                 -e "BOSS_UPSTREAM_NO_PROXY=${extra:+$extra,}$PG,$GATE")
  fi
  ca="$(grep -m 1 '^BOSS_EXTRA_CA_FILE=' "$ENT_ENV" | cut -d= -f2- || true)"
  if [ -n "$ca" ] && [ -s "$ca" ]; then
    ENTERPRISE+=(-v "$ca:/etc/boss/extra-ca.pem:ro")
    ENTRY=(/usr/local/libexec/boss/with-extra-ca)
  fi
fi

# An install directory as --boss-root holds the install's own .env (0600, the host user): the
# gate's processes run as another uid and pydantic's env_file read hit "Permission denied: '.env'"
# (boss-1, v1.0.1). The gate must never read an install's settings or credentials anyway, so the
# file is masked with an empty one.
MASK_ENV=()
[ -e "$BOSS_ROOT/.env" ] && MASK_ENV=(-v /dev/null:/boss/.env:ro)

echo "== e2e-gate $TIER: BOSS $(git -C "$BOSS_ROOT" rev-parse --short HEAD 2>/dev/null || echo '?') in $IMAGE$([ "$INNER" = off ] || echo " (inner sandbox $INNER)")"
# THE ONBOARDING CHAIN (tests/e2e/gate/onboarding_chain.py) runs BOSS's API and worker as an
# install does: through the image's own sandbox entrypoint, as root with NET_ADMIN only long
# enough to fence the build uids and SEAL the Acceptance sandbox, then as `boss`. Every other
# tier starts the gate directly, its builds' network unfenced.
RUNMODE=(--entrypoint "" -e BOSS_SANDBOX_NETWORK=off)
INNER_ENTRY=()
if [ "$TIER" = complex_app ]; then
  # AS AN INSTALL'S API RUNS: THIS CHECKOUT'S sandbox entrypoint (scripts/sandbox/entrypoint.sh)
  # starts as root with NET_ADMIN, fences the build uid pool (Docker's embedded DNS on this
  # private network, the build-services port 5433 allowed, 5432 refused), seals the Acceptance
  # range, then becomes `boss` for the gate's driver. BOSS_SANDBOX_NETWORK=required: a fence that
  # cannot be installed fails the run instead of testing an unfenced sandbox.
  TOOLCHAIN_VOLUME="${BOSS_E2E_GATE_TOOLCHAIN_VOLUME:-boss-e2egate-complex-toolchain}"
  docker volume create "$TOOLCHAIN_VOLUME" >/dev/null
  docker run --rm --entrypoint "" -u 0:0 -v "$TOOLCHAIN_VOLUME":/c "$IMAGE" chown boss:boss /c
  RUNMODE=(--entrypoint "" --cap-add NET_ADMIN -u 0:0 --init -e BOSS_SANDBOX_NETWORK=required
           -e BOSS_BUILD_SERVICES_SANDBOX_PORT=5433 -e "BOSS_COMPLEX_APP_ONLY=$ONLY"
           -v "$TOOLCHAIN_VOLUME":/var/lib/boss/toolchain-cache)
  INNER_ENTRY=(sh /boss/scripts/sandbox/entrypoint.sh)
fi
if [ "$TIER" = onboarding_chain ]; then
  # AS THE INSTALLER'S COMPOSE LAYS IT OUT (scripts/install/community-compose.yml): the API in
  # the api image through its sandbox entrypoint (root + NET_ADMIN, then boss); the WORKER in its
  # own container of the worker image, its own entrypoint, as boss, NO capabilities — so a job
  # the worker runs itself has no fence (laptop run 9: Acceptance retried for 53 min). They
  # share the work directory as an install's api and worker share their volumes.
  WORKER_IMAGE="$(docker inspect -f '{{.Config.Image}}' boss-community-worker-1 2>/dev/null || true)"
  [ -n "$WORKER_IMAGE" ] || WORKER_IMAGE="boss-community-worker:boss-community"
  docker volume create --label boss-e2egate=1 "$GATE-work" >/dev/null
  docker run --rm --entrypoint "" -u 0:0 -v "$GATE-work":/w "$IMAGE" chown boss:boss /w
  # The worker runs the jobs that fetch dependencies (a sandboxed build's npm, pip, git), so on
  # a box whose only way out is the enterprise proxy it needs the same network block and CA the
  # gate container gets; with-extra-ca is a no-op when none is given.
  docker run -d --name "$GATE-worker" --network "$NET" --label boss-e2egate=1 --init \
    ${ENTERPRISE[@]+"${ENTERPRISE[@]}"} \
    -e PYTHONPATH=/boss:/boss/engine -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONUNBUFFERED=1 \
    -e BOSS_SANDBOX_ISOLATION=required \
    -v "$BOSS_ROOT":/boss:ro ${MASK_ENV[@]+"${MASK_ENV[@]}"} -v "$GATE-work":/tmp/boss-onboarding \
    "$WORKER_IMAGE" ${ENTRY[@]+"${ENTRY[@]}"} sh -c 'until [ -f /tmp/boss-onboarding/worker.env.ready ]; do sleep 1; done
      . /tmp/boss-onboarding/worker.env.ready; cd /boss; exec python -m apps.worker.boss_worker.main' \
    >/dev/null || { echo "e2e-gate: could not start the worker container" >&2; exit 2; }
  RUNMODE=(--cap-add NET_ADMIN -u 0:0 --init -e BOSS_SANDBOX_NETWORK=enforce
           -v "$GATE-work":/tmp/boss-onboarding
           -e BOSS_ONBOARDING_WORKER=container -e "BOSS_ONBOARDING_API_HOST=$GATE"
           -e "BOSS_ONBOARDING_IMAGE=$IMAGE" -e "BOSS_ONBOARDING_WORKER_IMAGE=$WORKER_IMAGE"
           -e "BOSS_ONBOARDING_STEPS=${ONB_STEPS:-1,2,3,4,5}" -e "BOSS_ONBOARDING_KNOWN=$ONB_KNOWN")
  # A slower box finishes the same work later, not differently: the caller may give each
  # workflow run more time than the default 180 s before the harness calls it stuck.
  [ -z "${BOSS_ONBOARDING_RUN_TIMEOUT_S:-}" ] ||
    RUNMODE+=(-e "BOSS_ONBOARDING_RUN_TIMEOUT_S=$BOSS_ONBOARDING_RUN_TIMEOUT_S")
fi
docker run --name "$GATE" --network "$NET" --label boss-e2egate=1 ${SECURITY[@]+"${SECURITY[@]}"} ${ENTERPRISE[@]+"${ENTERPRISE[@]}"} \
  "${RUNMODE[@]}" -w /tmp --env-file "$WORK/gate.env" \
  -e BOSS_SANDBOX_ISOLATION=required \
  -e BOSS_BUILD_SERVICES_PREFIX=boss_e2egate_ -e BOSS_ARTIFACTS_DIR=/tmp/boss-e2egate-artifacts \
  -e PYTHONPATH=/boss:/boss/engine -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONUNBUFFERED=1 \
  -v "$BOSS_ROOT":/boss:ro ${MASK_ENV[@]+"${MASK_ENV[@]}"} -v "$ROOT":/gate-src:ro \
  "$IMAGE" sh -c 'mkdir -p /tmp/boss-gate-output && { [ "$(id -u)" != 0 ] || chown boss /tmp/boss-gate-output; } && exec "$@"' sh \
  ${INNER_ENTRY[@]+"${INNER_ENTRY[@]}"} ${ENTRY[@]+"${ENTRY[@]}"} python3 "/gate-src/tests/e2e/gate/$TIER.py" \
  --out /tmp/boss-gate-output/results.json > "$WORK/out/gate.log" 2>&1
status=$?
[ "$TIER" = onboarding_chain ] && docker logs "$GATE-worker" > "$WORK/out/worker.log" 2>&1
oom_killed="$(docker inspect -f '{{.State.OOMKilled}}' "$GATE" 2>/dev/null || echo false)"
if [ "$status" -gt 128 ] || [ "$oom_killed" = "true" ]; then
  sig=$(( status > 128 ? status - 128 : 9 ))
  if [ "$sig" -eq 9 ] || [ "$oom_killed" = "true" ]; then
    echo "e2e-gate: gate container exited $status (killed by signal $sig, oom_kill)" >&2
  else
    echo "e2e-gate: gate container exited $status (killed by signal $sig)" >&2
  fi
fi
# A Colima guest may not share the Mac's temporary directory. Collect from the stopped
# container before cleanup just as on a remote daemon.
docker cp "$GATE:/tmp/boss-gate-output/." "$WORK/out" ||
  { echo "e2e-gate: could not copy results out of $GATE"; status=1; }
if [ "$status" -ne 0 ] || [ ! -s "$WORK/out/results.json" ]; then
  tail -30 "$WORK/out/gate.log"
fi

python3 - "$WORK/out/results.json" "$started" <<'PY'
import json, sys, time
path, started = sys.argv[1], int(sys.argv[2])
try:
    data = json.load(open(path))
except (OSError, ValueError):
    print("e2e-gate: the gate wrote no results (the end of its log is above; "
          "rerun with --keep to keep the whole log)")
    sys.exit(1)
rows = data["results"]
w = max(len(r["check"]) for r in rows) if rows else 10
print(f"\n{'check':<{w}}  bug   result   secs  detail")
print(f"{'-' * w}  ----  ------  -----  ------")
for r in rows:
    detail = r.get("detail", "")[:300 if r["status"] != "PASS" else 140]
    print(f"{r['check']:<{w}}  {r.get('bug') or '':<4}  {r['status']:<10}  {r['seconds']:>5}  {detail}")
failed = sum(r["status"] == "FAIL" for r in rows)
skipped = sum(r["status"] == "SKIP" for r in rows)
# A KNOWN-FAIL (a check listed with --known, onboarding_chain) is reported, never relaxed, and does
# not fail the gate; the day it passes its row says so.
verdict = "PASS" if rows and all(r["status"] in ("PASS", "KNOWN-FAIL") for r in rows) else "FAIL"
known = sum(r["status"] == "KNOWN-FAIL" for r in rows)
# ONE LINE PER FAILING CHECK, then the verdict (the merge gate reads only the last line, so the
# verdict also names the first ones).
bad = [r for r in rows if r["status"] in ("FAIL", "SKIP")]
if bad:
    print()
for r in bad:
    print(f"  failed {r['check']}: {' '.join(str(r.get('detail') or '').split())[:200]}")
names = ", ".join(r["check"] for r in bad[:4]) + (f", +{len(bad) - 4} more" if len(bad) > 4 else "")
print(f"\n{verdict}: {len(rows)} checks, {failed} failed{f' ({names})' if bad else ''}, {skipped} not run"
      + (f", {known} known failure(s) (listed, never relaxed)" if known else "") + "; "
      f"{int(time.time()) - started}s in all")
sys.exit(0 if verdict == "PASS" else 1)
PY
report_status=$?

if [ "$KEEP" = 1 ]; then cp "$WORK/out/gate.log" "$WORK/out/gate.log.kept" 2>/dev/null || true; fi
exit $(( status == 0 && report_status == 0 ? 0 : 1 ))
