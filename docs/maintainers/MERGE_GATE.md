# Maintainer Guide: Reproducible Merge Gate (`boss/merge-gate`)

**Ticket:** `BOSSAPP-1547`  
**Entrypoint:** `scripts/boss-merge-gate.sh` (wraps `scripts/boss_merge_gate.py`)  
**Makefile target:** `make merge-gate`  
**Workflow template:** `docs/maintainers/ci/boss-merge-gate.workflow.yaml`

`boss/merge-gate` is the single, deterministic, in-repo runner that executes all five canonical
pre-merge checks locally, on self-hosted CI runners, and in GitHub Actions so there is zero drift
between developer laptops and CI.

---

## The 5 Canonical Checks

| Check | Mode(s) | What it verifies |
| --- | --- | --- |
| `schema-x2` | `lexical` / `db x2` | Always runs a full PostgreSQL lexical, dollar-quote, `DO` block, and top-level `IF NOT EXISTS` idempotency lint over `db/schema.sql` (catches unclosed `DO $$` / missing `END $$;` regressions like PR #412 and non-idempotent DDL). When `--database-url` or `DATABASE_URL` is supplied (and `--offline` is not set), applies `db/schema.sql` **twice in a row** via `psql -v ON_ERROR_STOP=1` against the target Postgres database to prove live idempotency. |
| `markers` | `git ls-files` | Scans every tracked, non-binary regular file (`git ls-files -z`) for leftover git merge conflict markers (`<<<<<<< `, `=======`, `>>>>>>> `, diff3 `||||||| `). Zero false positives on SQL/code divider comments (`-- =======`) or Markdown/reST setext headings (`Title` followed by `=======`). |
| `web-types` | `local tsc` / `pnpm exec tsc` / `web-node-modules` | Runs `tsc --noEmit` in `apps/web`. Auto-detects `apps/web/node_modules/.bin/tsc`, repo-root `node_modules/.bin/tsc`, or `pnpm exec tsc`. Supports `--web-node-modules <dir>` (or `BOSS_WEB_NODE_MODULES`) so git worktrees can reuse an existing `node_modules` tree without reinstalling. |
| `py3.11` | `>=3.11` | Verifies the Python runtime is `>= 3.11`, runs `ruff check --select E9,F63,F7,F82 engine apps scripts`, runs `python -m compileall -q engine apps scripts`, validates `tests/known-failures/` via `scripts/known_failures.py check`, and runs `PYTHONPATH=".:engine" python -m apps.api.tests.identity_matrix` verifying `0 undeclared` operations. |
| `p0-tier` | `P0` (or `--tier`) | Runs `scripts/test-tier.sh <tier>` (default `P0`, configurable via `--tier P0\|P1\|P2\|major\|changed` and `--since <ref>`). Enforces the shrinking `tests/known-failures/` baselines and all security guards. |

---

## Local Usage

### Fast offline subset (no Postgres or Node required)

```bash
./scripts/boss-merge-gate.sh --only markers,schema-x2,py3.11
```

Or via `Makefile`:

```bash
make merge-gate MERGE_GATE_ARGS="--only markers,schema-x2,py3.11"
```

### Full local gate (with Postgres + web types + P0 tier)

```bash
./scripts/boss-merge-gate.sh \
  --database-url "postgresql://boss:boss@127.0.0.1:55700/boss_merge_gate" \
  --json /tmp/boss-merge-gate.json \
  --markdown /tmp/boss-merge-gate.md
```

### Using a git worktree (shared venv + shared `node_modules`)

```bash
PYTHON_BIN=/path/to/main/.venv/bin/python \
./scripts/boss-merge-gate.sh \
  --offline \
  --web-node-modules /path/to/main/apps/web/node_modules \
  --skip p0-tier
```

### CLI Options

| Flag | Purpose |
| --- | --- |
| `--only <csv>` | Run only the named checks (`schema-x2,markers,web-types,py3.11,p0-tier`). |
| `--skip <csv>` | Skip one or more checks from the selected set. |
| `--tier <tier>` | Tier passed to `scripts/test-tier.sh` (`P0`, `P1`, `P2`, `major`, `changed`; default `P0`). |
| `--since <ref>` | Base ref passed to `scripts/test-tier.sh changed --since <ref>`. |
| `--database-url <url>` | Postgres URL for live 2x `schema-x2` apply (also used to derive `BOSS_TEST_PG_URL` for `p0-tier` if unset). Passwords are always redacted from logs, JSON, and Markdown reports. |
| `--offline` | Force `schema-x2` into `lexical` mode even if `DATABASE_URL` is exported. |
| `--web-node-modules <path>` | Override `node_modules` directory for `web-types` in worktrees. |
| `--python <path>` | Override Python interpreter for `py3.11`. |
| `--psql <path>` | Override `psql` binary path for `schema-x2 (db x2)`. |
| `--json <path>` | Write structured JSON report (`status`, `exit_code`, `summary`, per-check `subchecks` and `metadata`). |
| `--markdown <path>` | Write GitHub Step Summary-ready Markdown report (table + collapsible failure diagnostics). |
| `--fail-fast` | Stop after the first failing check (default runs all selected checks). |

### Exit Codes

- `0` — Every selected check passed.
- `1` — One or more checks failed.
- `2` — Invalid CLI arguments (for example, an unknown check name in `--only` or `--skip`).

---

## Self-Hosted CI Usage

On a self-hosted Linux/macOS CI host with Python 3.11+, Node 20 + pnpm 9.15.0, `psql`, and a
disposable Postgres 16 (`pgvector`, optional `age`) server:

```bash
export BOSS_TEST_PG_URL="postgresql://boss:boss@127.0.0.1:5432"
export TEST_TIER_SUITES="engine,api,worker,scripts"

# Prepare fresh disposable databases for schema-x2 and P0
psql "$BOSS_TEST_PG_URL/postgres" -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS boss_merge_gate;"
psql "$BOSS_TEST_PG_URL/postgres" -v ON_ERROR_STOP=1 -c "CREATE DATABASE boss_merge_gate;"
python3 scripts/ci_apply_schema.py boss_test

./scripts/boss-merge-gate.sh \
  --database-url "$BOSS_TEST_PG_URL/boss_merge_gate" \
  --json .merge-gate/report.json \
  --markdown .merge-gate/summary.md
```

---

## GitHub Actions Activation

The GitHub Actions workflow template lives at:

```text
docs/maintainers/ci/boss-merge-gate.workflow.yaml
```

To enable it on a repository:

1. Review `docs/maintainers/ci/boss-merge-gate.workflow.yaml` (check `runs-on`, Postgres image
   `pgvector/pgvector:pg16`, Python `3.11`, Node `20`, and pnpm `9.15.0`).
2. Copy the template into `.github/workflows/`:
   ```bash
   cp docs/maintainers/ci/boss-merge-gate.workflow.yaml .github/workflows/boss-merge-gate.yml
   ```
3. Open a PR with the workflow file, verify the `boss/merge-gate` check posts a GitHub Step
   Summary and passes, and then mark `boss/merge-gate` as a required status check in branch
   protection settings for `main`.
