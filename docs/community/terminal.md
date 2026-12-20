# Terminal

Metatron is the terminal for your BOSS install: the native Rust binary `metatron`, the only BOSS CLI client (the Python terminal was retired). It calls the same authenticated HTTP API as the console, so every rule the API enforces applies here too.

## Open the terminal

```bash
boss metatron        # or, from the install directory: make metatron
```

This runs `metatron` with the host tools' key (`BOSS_HOST_API_KEY`, issued for you if missing) and the install's project. The key is never printed. The first run installs the binary from the latest [GitHub release](https://github.com/seanventures/boss/releases): its SHA-256 must match `SHA256SUMS`, and its build attestation is verified with `gh attestation verify ... --repo seanventures/boss` when the GitHub CLI is available. See [Terminal and API](TERMINAL_API.md#the-rust-binary-no-python-required).

## Run it from another machine

Install the binary (`metatron/scripts/install-metatron.sh` from a checkout), set `BOSS_API_URL` and `BOSS_PROJECT_ID` (sourcing `boss-community.env.sh` does), and put your own key in `BOSS_API_KEY`: a personal key from **My account › API keys**. Then run `metatron`, or sign in once with `metatron login --url URL`.

!!! warning
    Load the API key from the environment. Never pass it on the command line.

## Find an operation without knowing a route

`/api` lists the API's capability domains — on a rich terminal it opens a picker for a domain and then an operation. `/api DOMAIN` (or `/api *`) lists the operations in a numbered list, and `/api NUMBER` shows that operation's path template with ready-to-edit examples. `/api run NUMBER [JSON]` then sends it.

## Learn the commands

- [Terminal and API access](TERMINAL_API.md) is the command reference.
- The [terminal capability matrix](TERMINAL_CAPABILITY_MATRIX.md) lists the operations the running API exposes.
- [Ask the terminal](walkthroughs.md#ask-the-terminal) walks through a first session.
