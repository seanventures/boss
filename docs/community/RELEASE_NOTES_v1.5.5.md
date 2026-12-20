# BOSS Community 1.5.5

Tag: `v1.5.5`, on main after the docs pin for this release. This is a release, not a release candidate.

A security release. It closes the findings of BOSS's first full security audit (51 triaged findings: secrets and history, dependencies, container images, code, CI and repository settings), hardens the Metatron CLI, and lands two Agent Templates fixes and a contributed patch of Vigil fixes.

### Security hardening
- **One SSRF guard for outbound requests.** MCP servers and secret stores now go through one guard. Cloud metadata addresses (169.254.169.254, 169.254.170.2, fd00:ec2::254, 100.100.100.200, 168.63.129.16, metadata.google.internal and their mapped and NAT64 spellings) are never reachable, whatever an allowlist says. Loopback, LAN, link-local, CGNAT and ULA addresses are reachable only when allowed: per server ("Allow this private address" in Skills & MCP), through the MCP URL allowlist, or through `BOSS_OUTBOUND_ALLOW_PRIVATE`. Every resolved address and every redirect hop is checked. An allowance belongs to one server and its exact `scheme://host:port`; re-pointing the server clears it and records `mcp.private_destination_cleared`.
- **API authentication is on by default.** `BOSS_REQUIRE_API_AUTH` now defaults to true in code, `.env.example` and the Helm chart (`api.requireApiAuth`). Compose and the installer already set it. Turning it off is an explicit dev/test opt-out, and the API warns at startup when it is off. A second, per-route check (`BOSS_AUTHZ_MODE=enforce`, the default) also refuses unauthenticated callers, and a test proves it.
- **CSP and an XSS fix.** The channel OAuth callback reflected its query and path into HTML unescaped. Every OAuth callback (channel, MCP sign-in, ticket sign-in) now renders through one escaping page with `Content-Security-Policy: default-src 'none'`. Every API HTML answer without its own policy gets a no-script CSP, and the console's `/v1` and monitoring proxies add the same to relayed HTML. A source test fails on any new unescaped HTML f-string in the API. Tar extraction uses `filter="data"`; console action tables answer only their own keys.
- **Dependency and image CVE cuts.** PyJWT 2.13.0 → 2.15.0, pypdf 5.9.0 → 6.21.4 (plus a 20 MB / 1000-page guard before any PDF is parsed), lxml 6.1.0, pillow pinned at 13.0.0. Every API bearer verifier accepts only asymmetric algorithms; `alg=none` and HMAC key-confusion tokens are refused at every verifier, with tests. Base images refreshed and still pinned by digest, the web console moved from Node 20 (end of life) to Node 22.24.0 and ships as a production-only Next.js standalone image (2.82 GB → 583 MB), the database image moved to PostgreSQL 16.16 with `su-exec` in place of `gosu`, and the api/worker image carries Go 1.27.5 and npm 11.21.3.

  trivy, HIGH/CRITICAL with a fix available (total / critical / high), audit baseline against images built from v1.5.5's code:

  | Image | Before | After |
  |---|---|---|
  | api, worker | 199 / 4 / 195 | **77 / 2 / 75** |
  | web | 168 / 16 / 152 | **0 / 0 / 0** |
  | db | 98 / 3 / 95 | **0 / 0 / 0** |
  | egress, mcp-tools | 62 / 4 / 58 | **5 / 0 / 5** |

  osv-scanner, production High/Critical: 14 package entries with 416 advisory groups before, 4 entries with 58 after.
- **SECURITY.md and private reporting.** Report vulnerabilities through GitHub private vulnerability reporting (Security › Report a vulnerability, or `/security/advisories/new`); it is enabled on the repository. SECURITY.md lists the supported versions (the latest `v1.5.x` and `main`) and response targets: acknowledge within 3 business days, assess within 10, fix critical or high within 30 days and medium or low within 90.
- **Repository and CI hardening.** `main` is protected: force-pushes and deletion are blocked, and the `gitleaks` secret scan is a required check on every pull request. Every GitHub Action is pinned by commit SHA, every workflow defaults to `contents: read`, checkouts do not persist credentials, Dependabot keeps the action pins current, and `.github/CODEOWNERS` covers workflows, Dockerfiles, installers, identity, secrets, sandbox and egress code. CI and core-smoke are green on main.
- **Historic credentials.** Credentials that had been committed to a since-deleted feature branch (never on `main`) were revoked, and the branch was removed.

### Metatron CLI
- **Signed releases with attestations.** Every `v*` tag builds the four Metatron archives and one `SHA256SUMS`, attests them with GitHub artifact attestations (Sigstore keyless, no key or secret), verifies them, and attaches them to the GitHub release. Verify a download with `gh attestation verify <file> --repo seanventures/boss`. `install.sh`, `boss metatron --install-binary` and `boss upgrade` download from the release, refuse a checksum mismatch, and verify the attestation when `gh` is available.
- **Linux sandbox: Landlock and seccomp.** On Linux, tools run under `bwrap --unshare-all` plus a Metatron helper that applies Landlock (read/execute on system and policy roots, write only in scratch) and seccomp (namespace, mount, module, kexec, ptrace, bpf, keyring and io_uring syscalls always refused; non-UNIX sockets refused when policy denies network). It fails closed. Real escape tests run on Linux CI. macOS keeps Seatbelt.
- **Governed search endpoint.** `POST /v1/metatron/search` serves the CLI's `web_search` fallback through the project's registered search MCP server, under `assistant:chat`, the org's MCP allowlist and tool policy, the SSRF guard, and an audit row for every search.
- **Cookie and session hardening.** `http_session` checks every resolved address and pins the connection (no DNS-rebinding gap), re-checks every redirect, never replays a POST body across origins, matches cookie paths per RFC 6265, honours each cookie's expiry, streams with a size cap, scrubs encoded cookie values from logs and model results, binds bearer tokens to their host, and forgets a host or every host on request and at session end.
- **Python TUI removed.** Metatron is the Rust binary only. The Python terminal, `boss metatron --legacy` and their dependencies in the API image are gone.

### Agent Templates
- **T18: an agent's instructions reach every build.** A build carries the boundaries (must / must not) and the operator-written work instructions of the agent it runs as, at every stage: implement, tests, review, security and acceptance. The text is held once per run, so an edit mid-build cannot change it between stages, and the run records what it ran under. Persona and mission are never added.
- **T4: re-staffing runs as a worker job.** Re-staffing after a run starts, and judging a schedule's prompt when it is saved, are now a governed, deduplicated, retried worker job (`workflow.staffing.judge`), queued in the caller's transaction, instead of a thread a restart could lose.
- **T16 result: template text stays off.** The template A/B did not show a gain worth its tokens, so builds carry no template persona or playbook text. The benchmark's GitHub fake now deletes files like GitHub, so the A/B measures the model and not the fake.

### Vigil fixes (contributed patch)
From a contributed patch, reviewed and extended here:
- MCP account setup tells endpoint reachability, personal sign-in and authorized background reads apart; a reconnect keeps the earlier grant working until the new code is exchanged; background grants can be scoped to selected tools and agents, and a superseded grant is revoked.
- Vigil collection follows each source's native cadence, pages through profiles, and builds profiles from discovery; coverage needs finite samples; a connector that needs sign-in stops redundant reads; a failed period is retried without duplicates; the weekly root-cause pass runs before publication; health and incident views tell missing data from a measured zero.
- Review fixes on top: per-signal read and window caps, signals skipped after a reconnect are recorded, no writes on Operations read paths, collision titles by panel and target id, sparkline gaps.
- Vigil reaches the Operations project's MCP connections: Connections (MCP) lists each server's sign-in state with Sign in and Open, so a person can sign in to a per-person server (for example Atlassian) from Vigil.

### Upgrade notes
- **Existing private MCP servers are allowlisted automatically.** At the first boot of 1.5.5, every enabled MCP server already registered on a private address (for example `http://host.docker.internal:8001/mcp`) is allowed once, for that server only, with an audit event. Skills & MCP says how many, and the API log prints `[upgrade] N existing MCP server(s) on a private address were allowlisted`. A server that was disabled at upgrade time, or one added later on a private address, needs "Allow this private address" (or an allowlist entry).
- **`BOSS_REQUIRE_API_AUTH` now defaults to true.** Installs made with `install.sh` or compose already had it on. **Helm installs: every `/v1` request now needs a session, an API key or a run token**; the chart's workers use vault-minted credentials, and any script you run yourself needs a key.
- **The Metatron Python TUI is gone.** `boss metatron` and `make metatron` run the Rust `metatron` binary and install it on first use; `--legacy` no longer exists.
- **Linux without Landlock: Metatron refuses to run commands** (exit 126, with a message) instead of running them unsandboxed. It also refuses when `bwrap` or its helper is missing. Use a kernel with Landlock enabled (5.13 or later with `landlock` in the LSM list).
- **Metatron's web fetch ignores `HTTP_PROXY`.** `http_session` resolves and pins each destination itself, so a proxy cannot be used for it; reach private hosts by naming them in `allowed_private_hosts`.
- **The database image changes** to `boss-community-db:pg16.16-vector0.8.1-age1.6.0`. `boss upgrade` builds it and recreates the database containers; the data directory opens unchanged, and the old image stays for a rollback.

### Known issues
- api and worker still carry 2 critical and 75 high fixable findings, all inside bundled toolchains used only by sandboxed builds: the tar, cross-spawn and brace-expansion copies bundled in pnpm 9.15.0 and npm, and the claude-code CLI 2.1.197 (a macOS-only advisory; the images are Linux). They need pnpm 10 and a newer claude-code, which change agent builds and wait for their own validation.
- Starlette 0.46.2 (3 high) waits for a FastAPI upgrade.
- The SSRF guard does not pin MCP connections to the checked address, so a DNS-rebinding window remains for MCP (Metatron's `http_session` does pin).
- Node 22 reaches end of life on 2027-04-30.

### How it was checked
- **Release gate.** Every PR was reviewed independently and merged through the merge gate. The last code PR passed it merged onto main (`4d81dfdb6`): API and web suites, e2e plumbing 20/20, engines 21/21 and onboarding_chain 30/30. CI, core-smoke and CodeQL are green on main.
- **Re-scan.** gitleaks (full history), osv-scanner, semgrep and trivy were re-run on the release; trivy was run on the images built from this code. The before and after counts are above.
- **Live confirmation.** A laptop install upgraded to main as the security changes landed: containers healthy, API refuses `/v1` without a session, the console signs in through the proxy, and a Grafana MCP source allowlisted on upgrade answers a live Vigil source test.
