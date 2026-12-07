# Onboard partner configs on your own API gateway

A partner sends you a config file for your API gateway. BOSS checks it with your own checker, fixes what your rules let an agent fix, and leaves the rest for a person. Once the fix is merged, it ships the file to staging and runs your contract tests. After two people approve, it ships the same bytes to production.

The workflow is **Onboard a config file** (key `onboard_config_file`). This page sets it up on your gateway's repository. Our sample, Northgate, shows the same files filled in (`tests/e2e/fixtures/northgate-gateway/repo` in the BOSS repository).

You need about an hour the first time.

Earlier releases also seeded a workflow named **Northgate API Gateway Onboarding** (key `api_gateway_onboarding`). It is retired: a new project does not get it, and in a project that has it BOSS takes it out of **Workflows** and renames its key `api_gateway_onboarding__retired`. Its past runs still open. Use **Onboard a config file**. If your team wants its own editable copy, install **API gateway onboarding** from the Library; it is a copy of **Onboard a config file** and takes over the freed key `api_gateway_onboarding`.

## Before you begin

- BOSS from `main`, or the first release after v1.3.1, installed and claimed ([the path](QUICKSTART.md)). v1.3.1 and earlier lack `boss check-onboarding`, the console's Reload URL and GitHub Enterprise Server fields, and `BOSS_CONFIG_TARGET_DIRS`.
- One connected model ([Models](MODEL_CONNECTIONS.md)).
- Your gateway's repository on GitHub, GitHub Enterprise Server, or as a folder on the install machine.
- A staging gateway and a production gateway that read partner files from a directory: on machines BOSS can reach over SSH, or on the install machine itself (step 3).
- Three people with accounts on the install: one who starts runs, and two who approve production. See [People and access](PEOPLE_AND_ACCESS.md#invite-people).
- `boss doctor` passes, including its **sandbox** check. The checker and the Acceptance Agent both run in the sandbox.

## 1. Connect the gateway repository

1. In the console, click **Add project**.
2. Choose **Bring existing code**.
3. In the search box, paste `owner/repo` or the repository's GitHub URL. Pick it, then click **Create and start**.

If GitHub is not connected yet, follow [Connect GitHub](CONNECT_GITHUB.md) first.

For GitHub Enterprise Server, connect with a token: in **Setup › GitHub**, under **Other ways**, paste the token, open **GitHub Enterprise Server** under the token field, and type the server's https address, such as `https://github.example.com`. BOSS checks the token on that server and the connection stays on it. A token is never sent to a loopback or link-local address. If the server is on a private network, the operator first lists it in `.env` and runs `boss update`:

```
BOSS_GITHUB_PRIVATE_SERVERS=github.corp.example
```

The other ways to point BOSS at the server are in [Connect GitHub › Other ways](CONNECT_GITHUB.md#other-ways).

To use a folder instead, copy the repository into `.boss/import/` in the install directory. Then search for its name under **This machine** and choose **Copy it here**.

## 2. Add three files to the repository

BOSS reads these files from the repository's default branch. Merge them there before your first run. BOSS ignores edits to them on a run's own branch.

| File | What it is |
| --- | --- |
| `.boss/validators.yaml` | Which checker runs on which files |
| `.boss/rulesets/<name>.yaml` | How serious each finding is, and who may fix it |
| `.boss/contract_tests.yaml` | What staging must answer after the file ships |

The templates below are for a generic gateway that keeps one YAML file per partner, under `config/partners/`. Change the paths and rules to match your gateway.

### The checker: `.boss/validators.yaml`

```yaml
validators:
  - id: partner-lint
    applies_to: ["config/partners/*.yaml"]
    run: "python3 tools/partner_lint.py {file}"
    ruleset: gateway
```

- `id`, `run` and `applies_to` are required. `applies_to` is a glob, or a list of them.
- `{file}` is required in `run`. BOSS replaces it with the file to check.
- `fix` (optional) is a command that fixes findings without an agent. It also needs `{file}`.
- `ruleset` names the file in `.boss/rulesets/`.
- `output.adapter` (optional) reads your checker's own format: `sarif`, `eslint-json`, `ruff-json` or `gwlint-json`. Leave it out for plain JSON (below).

The command runs without a shell and without a network. It must start with a program the sandbox allows, such as `python3`, `node`, `go`, `java` or `make`. A bare binary such as `mylinter` is refused unless the operator adds it to `BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS` in `.env`. That setting replaces the default list, so it must keep the programs you still use ([Build sandbox](SANDBOX.md)). Otherwise wrap the binary in a script, and keep everything it needs inside the repository.

Without an adapter, the checker prints JSON with a `violations` list. Each item has `rule_id`, `severity`, `file`, `line` and `message`. Print the list even when it is empty. Output that is not JSON means "couldn't validate here", not "passed".

A starting checker, `tools/partner_lint.py`:

```python
"""Check one partner config file and print the findings as JSON."""
import json
import re
import sys

import yaml

SECRET_KEYS = re.compile(r"(?i)(api_key|secret|password|token)$")


def line_of(text, needle):
    for number, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return number
    return 1


def check(path):
    text = open(path, encoding="utf-8").read()
    doc = yaml.safe_load(text) or {}
    found = []

    def add(rule, needle, message):
        found.append({"rule_id": rule, "severity": "error", "file": path,
                      "line": line_of(text, needle), "message": message})

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if SECRET_KEYS.search(str(key)) and isinstance(value, str) and value:
                    add("no-inlined-secrets", f"{key}:", f"`{key}` holds a literal value.")
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(doc)
    for route in doc.get("routes") or []:
        name = route.get("path", "?")
        where = f"path: {name}"
        if not route.get("auth"):
            add("auth-required", where, f"Route {name} has no auth.")
        if str(route.get("upstream", "")).startswith("http://"):
            add("upstream-https-required", where, f"Route {name} calls its upstream over http.")
        cors = route.get("cors") or {}
        if "*" in (cors.get("allow_origins") or []) and cors.get("allow_credentials"):
            add("cors-no-wildcard-with-credentials", where,
                f"Route {name} allows any origin with credentials.")
        if not route.get("rate_limit"):
            add("rate-limit-required", where, f"Route {name} has no rate limit.")
        if not route.get("max_body_bytes"):
            add("request-size-capped", where, f"Route {name} has no request-size cap.")
    return found


if __name__ == "__main__":
    print(json.dumps({"violations": check(sys.argv[1])}, indent=2))
```

Run it once on your machine before you commit: `python3 tools/partner_lint.py config/partners/<a partner>.yaml`.

### The rules: `.boss/rulesets/gateway.yaml`

```yaml
ruleset: gateway
version: 1
validator: partner-lint
rules:
  no-inlined-secrets:
    severity: P0
    autofix: never
    guide: "Replace the value with a secret reference, such as api_key_ref: vault://partners/<name>. Never invent a value."
  auth-required:
    severity: P0
    autofix: human
    guide: "Which sign-in a route needs is a product decision. Leave it for a person."
  cors-no-wildcard-with-credentials:
    severity: P0
    autofix: agent
    guide: "Set allow_credentials: false, unless the partner named exact origins."
  upstream-https-required:
    severity: P0
    autofix: agent
    guide: "Change http:// to https:// and keep the host."
  rate-limit-required:
    severity: P1
    autofix: agent
    guide: "Add rate_limit: {rps: 50, burst: 50}, unless the request names a quota."
  request-size-capped:
    severity: P1
    autofix: agent
    guide: "Add max_body_bytes: 1048576."
```

- **Severity**: `P0` and `P1` block the merge. `P2` is listed. `P3` is folded away.
- **Autofix**: `mechanical` is fixed by your `fix` command. `agent` is fixed by the agent, following `guide` word for word. `human` and `never` are never fixed by an agent: the finding stays open for a person.
- A rule id is the `rule_id` your checker prints.
- Every `P0` rule also becomes an item the Acceptance Agent checks.

### The contract tests: `.boss/contract_tests.yaml`

```yaml
cases:
  - name: the gateway is healthy
    method: GET
    path: /healthz
    expect_status: 200
  - name: a protected route refuses a request with no token
    method: GET
    path: /v1/accounts
    expect_status: [401, 403]
  - name: an admin path is not published
    method: GET
    path: /admin
    expect_status: [403, 404]
```

- Each case gives a `path`, never a full URL. BOSS sends it to the staging gateway.
- A case can also set `headers`, `json` or `body`, and check `expect_json`, `expect_json_exists` or `expect_body_contains`.
- A failed case rolls staging back to the previous files.

### Check the files before a run

Run this on the install machine, where the `boss` command is installed. It needs the install's `.env` and compose file, so a working copy you check must be on that machine too. On another machine, use `--default-branch`, which reads what is merged.

It signs as you, with a personal access token (`boss_pat_…`) made in **Account › Access tokens**. It reads `BOSS_TOKEN` or the token `boss login` kept. Otherwise it asks for one on the terminal. `<project>` is the project's id, the one in the console's address bar. Inside a working copy made with `boss clone`, you can leave `--project` out.


```bash
boss check-onboarding --project <project>                    # this folder
boss check-onboarding path/to/repo --project <project>       # another working copy
boss check-onboarding --default-branch --project <project>   # what the next run will read
```

It reads `.boss/validators.yaml`, `.boss/rulesets/*.yaml` and `.boss/contract_tests.yaml` with the same readers a run uses, together with this install's sandbox allowlist and the project's config targets. It runs nothing: not the checker, and no request to a target. Each problem is listed with its fix. It exits 1 when there is an error, such as a file that does not parse, a `run` the sandbox refuses, a script that is not in the repository, a ruleset that is named but missing, a contract test with a `url`, or a loopback health URL. `--json` prints the report as JSON. The same check is `POST /v1/projects/{id}/onboarding/check`.

## 3. Add the staging and production targets

A target is the directory a gateway reads partner files from, plus a health URL. BOSS writes the file there, reloads the gateway if you ask it to, and checks the health URL.

**First, allow the directories.** A person with access to the install machine adds this to `.env` in the install directory, then runs `boss update`:

```
BOSS_CONFIG_DEPLOY_ROOTS=/srv/gateway
```

A target's directory must sit under one of these roots (comma-separated). If your gateway needs a reload command, list it too: `BOSS_CONFIG_RELOAD_COMMANDS=nginx -s reload`. For several commands, write a JSON list on the one line: `BOSS_CONFIG_RELOAD_COMMANDS=["cmd a","cmd b"]`. BOSS runs only commands that match exactly. A reload URL must be a loopback address, the target's own host, or one of `BOSS_CONFIG_RELOAD_URLS` (comma-separated exact URLs). A gateway that watches its directory needs no reload.

**Then add each gateway's machine.** In **Infra › Fleet**, click **+ Add › Host**, and follow [Deploy an app](DEPLOY_A_STACK.md) to verify the SSH connection. Choose the machine, not **This machine**: on an install, **This machine** is BOSS's own container, which your gateway cannot read.

**A gateway on the install machine itself** needs no Fleet host. Make a dedicated folder that holds only the partner files, name it in `.env`, and run `boss update`:

```
BOSS_CONFIG_TARGET_DIRS=/srv/gateway-partners
```

Each folder is mounted into BOSS under `/var/lib/boss/config-targets/<folder name>`, which only BOSS's own user can open, and becomes a deploy root. The target then uses **This machine** and the path inside BOSS, below the folder: `/srv/gateway-partners/staging` becomes `/var/lib/boss/config-targets/gateway-partners/staging`. The folders are mounted only while `BOSS_SANDBOX_ISOLATION` is `required`, the default; with `auto` or `off`, `boss update` refuses and says why. Ownership, and which folders are refused, are in [Deploying configuration › A folder on the install machine](DEPLOY_CONFIG.md#a-folder-on-the-install-machine).

**Then add the two targets.**

1. Go to **Infra › Fleet › + Add › App target**.
2. Choose **Config folder**.
3. Fill in:
   - **App**: your gateway's name, the same for both targets.
   - **Environment**: `staging`.
   - **VM**: the staging gateway's machine, or **This machine** for a `BOSS_CONFIG_TARGET_DIRS` folder. Picking a VM shows its **Host id** (`dh_…`) with **Copy**.
   - **Directory**: for example `/srv/gateway/staging/partners`, or `/var/lib/boss/config-targets/gateway-partners/staging` on the install machine.
   - **Health URL**: for example `https://192.0.2.10:8443/readyz`. It must answer 200 after a reload.
   - **Reload command**: optional. It must be one of `BOSS_CONFIG_RELOAD_COMMANDS`.
   - **Reload URL**: optional. BOSS POSTs to it after writing the files. It must be loopback, the target's own host, or one of `BOSS_CONFIG_RELOAD_URLS`.
4. Click **Create**.
5. Repeat with **Environment** `production` and the production machine.

The health URL's host is the only host the contract tests and the Acceptance Agent may reach. Use the gateway machine's own address, or `host.docker.internal` for a gateway on the install machine. Never use a loopback address such as `localhost`: on an install it is BOSS's own container, and the Acceptance Agent's sealed sandbox can never reach it. The form warns as soon as you type one, and a run with a loopback staging target stops its Acceptance step at once with the fix.

From a terminal, the same target:

```bash
boss targets hosts --project <project>
boss targets add config --project <project> --app "<your gateway>" --env staging \
  --dir /srv/gateway/staging/partners --health-url https://192.0.2.10:8443/readyz \
  --reload-url https://192.0.2.10:8443/-/reload --host <host id, name or address>
```

`boss targets hosts` lists each machine's host id, name and address. `--host` takes any of them; a name or address that matches more than one machine is refused with the ids to choose from. Leave `--host` out for **This machine**.

`boss targets list --project <project>` shows both targets when you are done.

## 4. Name two approvers

Production always needs two different people. Neither may be the person who started the run. Agents and API keys can never approve.

1. Go to **Identity › Approval seats**.
2. On the **CAO** seat (or **CEO**), use **Add a person…** and **Add** for each approver.
3. Check that the line reads **Tier 3 needs two different people**. If it reads **One person approves every tier**, click **Require two people**.

Each approver needs an access role that can approve, such as **Operator** or **Admin**. When they approve, BOSS asks them to confirm it is them.

The staging card follows the same rule: someone other than the requester approves it. To ship to staging without a card, open **Infra › Deploys › ⋯ › Rules**, choose **Staging**, and untick **Needs approval**. Production always asks.

## 5. Run it with a partner file

1. Open the project and go to **Workflows**.
2. Find **Onboard a config file** and click **Start**.
3. **Original file**: upload the partner's file.
4. **Where the fixed file goes**: its path in your repository, such as `config/partners/example-partner.yaml`.
5. **Title**: a short name, such as "Example partner onboarding".
6. Click **Start**. If BOSS asks **Let … act for you?**, choose **For this run only**.

The run then goes through these steps:

1. **Fix the file**: your checker runs on the partner's file. The agent fixes what your rules let it fix, then your checker runs again. If `.boss/validators.yaml` or its ruleset is broken, the run stops here, before the merge, and the run page says **Checker settings broken** with the file, the line and the fix. If your checker could not run (a missing module, say), the file was not judged: the run goes on to a person's merge, and the run page and every later card, production included, say **Not validated here** with the reason.
2. **Review**: a reviewer agent reads the change.
3. **Checks pass?**: if a `P0` or `P1` finding is still open, the run ends **rejected**. Its report starts "Not onboarded", lists the findings, and links the proposed fix. Nothing is merged. Send the findings to the partner, or fix the file yourself and start a new run.
4. **Merge**: approve the merge card in **Approvals**. If your install does not merge for you, merge the pull request in GitHub. The run notices the merge.
5. **Staging**: the file ships to the staging directory.
6. **Contract tests**: your cases run against staging. A failure rolls staging back.
7. **Acceptance**: the Acceptance Agent checks the result (below).
8. **Production**: the same bytes ship after two people approve.

## 6. Read the Acceptance report

The run page shows an **Acceptance** strip with a verdict and two buttons, **Report** and **Findings**.

The verdict is one of:

- **Accepted**: every item is met, with proof.
- **Not accepted**: something is missing. **Report** lists each item as **Met**, **Partial**, **Missing**, **Needs a person** or **Not judged**, missing first.
- **Couldn't check: no contract**: BOSS found nothing to hold the file to. Check that `.boss/validators.yaml` is on the default branch.

BOSS builds the items from your repository and the partner's file. You do not write them:

- the file passes your checker;
- each `P0` rule in your ruleset holds;
- staging answers each contract test as it should;
- every security setting in the partner's file is kept or tightened, never loosened.

The Acceptance Agent works in a sealed sandbox. It may reach only the staging target's host.

## 7. Approve staging, then production

1. Open **Approvals**.
2. Approve the staging card, unless your staging rule ships without one.
3. On the production card, read the **Acceptance** line and open **Run report** if it shows gaps.
4. The first approver clicks **Approve** and confirms it is them. The card then says it needs one more approver.
5. The second approver does the same. The file ships to production.

If the card shows open gaps or findings, the approver ticks **I've read the … gaps** and writes why production may ship with them. **Approve** stays off until both are done. The reason is recorded with the approval.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| "couldn't validate here: its program is not installed here" | Your checker needs a module or program the sandbox lacks. Python 3.11 and Node 20 are always present, and PyYAML comes with BOSS. Go and Java can be turned off: `boss toolchains list`, then `boss toolchains enable go` ([Toolchains](TOOLCHAINS.md)). |
| "couldn't validate here: it could not download what it needs (no network in the sandbox)" | The checker tried to download packages. Vendor them into the repository (for Go, `go mod vendor`). |
| "Executable is not allowlisted" | `run` starts with a program the sandbox does not allow. Start it with `python3`, `node`, `go`, `java` or `make`, or ask the operator to add the program to `BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS` ([Build sandbox](SANDBOX.md)). |
| "… is shell syntax, and sandbox commands run WITHOUT a shell" | Remove pipes, `&&` and redirects from `run`. Put them in a script. |
| **Checker settings broken** on the run page | `.boss/validators.yaml` or its ruleset does not parse, or names a ruleset that is not there. Fix it on the default branch, run `boss check-onboarding --default-branch --project <project>`, then start a new run. |
| **Not validated here** on the run page or a card | Your checker could not run, so the file was not judged. The reason follows the words. Fix the checker (rows above), or approve knowing the file was not checked. |
| The run went to the merge, but no checker findings are shown | `.boss/validators.yaml` is not on the default branch. `boss check-onboarding --default-branch --project <project>` says "There is no checker". Merge it, then start a new run. |
| "Sandbox unavailable" or "The Acceptance Agent's sealed sandbox is not available on this host." | This host cannot fence the sandbox's network. Run `boss doctor` and follow [Build sandbox › A host that cannot fence builds](SANDBOX.md#a-host-that-cannot-fence-builds). |
| Acceptance stops at once: "… a loopback address …" | The staging health URL is on `localhost` or another loopback address. Change it in Infra › Fleet › the target to the gateway machine's own address, or `host.docker.internal` for a gateway on the install machine. |
| Contract tests or Acceptance say the target refused, timed out, did not resolve, or failed TLS | BOSS cannot reach the health URL. The message names the cause and the fix. |
| `boss update` says "Fix BOSS_CONFIG_TARGET_DIRS" | A folder breaks a rule, or `BOSS_SANDBOX_ISOLATION` is not `required`. The message says which; see [Deploying configuration › A folder on the install machine](DEPLOY_CONFIG.md#a-folder-on-the-install-machine). |
| "… is not one of this project's deployment targets" | A contract test reached another host. Cases give a `path` only. |
| "No production target for …" | Add the production target (step 3). The run goes on by itself once it exists. |
| "… is outside the allowed config deploy roots" | Put the directory under `BOSS_CONFIG_DEPLOY_ROOTS` (or below a `BOSS_CONFIG_TARGET_DIRS` folder's path inside BOSS), or add a root and run `boss update`. |
| "… sign-in expired." or "… key or sign-in was rejected." | The model credential is stale. Run `boss connect`, or go to **Setup › Models** and sign in again. |
| "Token expired" in **Setup › GitHub**, or "This build could not reach its GitHub repository" | Replace the GitHub token in **Setup › GitHub**, then retry the run. |
| "Separation of duties: … asked for this, so someone else approves it" | The person who started the run cannot approve it. Ask one of the approvers. |
| "You have approved this already. A tier-3 decision needs a second person." | A second approver must approve. |
