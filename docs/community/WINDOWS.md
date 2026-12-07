# BOSS on Windows

BOSS runs in Linux containers. On Windows, **Docker Desktop** provides them, the same way it does
on a Mac. You do not install a Linux distribution, and you do not open WSL yourself. Docker
Desktop runs its own small VM, which it manages.

The installer and the `boss` command are the same bash scripts as on Linux and macOS. On Windows
they run in **Git for Windows' bash**, through a small Windows host layer in
[`scripts/install/windows/`](https://github.com/seanventures/boss/blob/main/scripts/install/windows/env.sh).

## What you need

| | Install with |
|---|---|
| Windows 10 or 11, 64-bit | |
| Git for Windows (provides bash, git, curl, OpenSSL) | `winget install Git.Git` |
| Docker Desktop, WSL 2 backend (the default) | `winget install Docker.DockerDesktop` |
| Python 3.9 or newer from python.org. The Microsoft Store alias does not count | `winget install Python.Python.3.12` |
| About 21 GB free for the first build; about 100 GB of working room is recommended | |

Docker Desktop's memory setting must allow the build. The defaults on a 16 GB machine are enough.

## Install

From PowerShell, in a checkout of this repository:

```powershell
git clone https://github.com/seanventures/boss.git boss-src
cd boss-src
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` checks Git, Python and Docker Desktop, and starts Docker Desktop if it is stopped.
It adds `%USERPROFILE%\.local\bin` to your user PATH, which is where `boss.cmd` goes. Then it runs
`install.sh`. Every flag goes to `install.sh`, for example `--no-web`, `--yes`,
`--console-origin`. Run `.\install.ps1 --help` to list them.

**Where it installs.** The default is `%USERPROFILE%\boss`. Choose another place with
`--dir D:\boss`. Keep it outside OneDrive: the install keeps credentials in a private `.env`, and
OneDrive would upload it.

The installer copies the checkout you run it from into the install directory at its current
commit. Commit local changes first.

When it finishes, open `http://localhost:3000` and claim the install, as in the
[quickstart](QUICKSTART.md).

## The `boss` command

`boss.cmd` runs from PowerShell and cmd.exe, and `boss` runs from Git Bash. Both run the same
lifecycle helper: `boss status`, `boss doctor`, `boss upgrade`, `boss password`,
`boss uninstall`, and the rest.

Run `boss password` from PowerShell or Windows Terminal. It shows the console password only to an
interactive console, and Git Bash's default mintty window does not count as one.

## How the Windows layer works

Sourcing `scripts/install/windows/env.sh` (every host script does it) changes five things:

1. **`python3`** runs the real Python, not the Microsoft Store stub. A `sitecustomize` makes its
   output and the files it writes use LF. Windows Python writes CRLF, and a `\r` caught by
   `$(...)` changes values such as `prod` and API keys.
2. **`docker`** turns off Git Bash's path rewriting, which would otherwise send
   `/var/run/docker.sock` to Docker as `C:/Program Files/Git/var/run/docker.sock`. It converts
   only real host drive paths: `/c/Users/...` becomes `C:/Users/...`.
3. **`uname -s`** prints `Windows`, so the scripts can branch on it the way they do for `Darwin`.
4. **`sudo`** refuses. BOSS never needs root with Docker Desktop, and Windows 11's own `sudo`
   would otherwise open an elevation prompt.
5. **Host Python's own `bash` and `python3` calls** go to Git Bash and the same Python. Windows
   searches `System32` before PATH when it starts a program, and `System32\bash.exe` is WSL's
   launcher, not Git Bash.

`.gitattributes` keeps every file LF on checkout. The scripts and config copied into Linux images
would otherwise arrive as CRLF and fail, for example `/bin/sh^M: bad interpreter`.

Windows Python reports every file as mode 0o666, so the helpers' POSIX permission checks
(`chmod 600`) are skipped on Windows. The install directory under your user profile is private
through its NTFS permissions instead.

## Differences from Linux and macOS

- **The sandbox network fence** works as on Linux: the containers' iptables owner rules run
  inside Docker Desktop's VM. That VM's kernel has no `CONNMARK`, so the Acceptance Agent's sealed
  loopback sandbox keeps its per-uid connection marks in a native nftables table
  (`inet boss_sealed`) instead. The API log says so at start.
- **Install tier.** As on a Mac, a local Windows install is the `dev` tier: BOSS acts on its own
  approval cards. Pass `--install-tier prod` to have it ask you instead.
- **The self-fix watcher** is a script in your Startup folder
  (`shell:startup\boss-self-fix-watch-*.vbs`). It starts at sign-in, with no window. Remove it with
  `boss self-fix watch --remove-service`.
- **Ollama.** `boss connect --install-ollama` uses `winget install Ollama.Ollama`. The Ollama app
  listens on `127.0.0.1:11434`, and the containers reach it through `host.docker.internal`.
- **The host steward** (`scripts/install/steward.sh`, a launchd or systemd timer) has no Windows
  service. `boss doctor` and `boss prune` do the same cleanup on demand.

## Troubleshooting

**Docker Desktop quits at start** with `listening on unix://C:/Users/.../dockerInference: remove
...: The file cannot be accessed by the system`, or the same for `docker-secrets-engine/engine.sock`.
After an unclean stop, Windows can leave a Unix-domain socket file that nothing can delete.
`install.ps1` moves the folder holding it aside while Docker Desktop is stopped, and Docker
Desktop creates the folder again. To fix it by hand, quit Docker Desktop and rename
`%LOCALAPPDATA%\Docker\run` or `%LOCALAPPDATA%\docker-secrets-engine`, then start Docker Desktop.

**`Python was not found; run without arguments to install from the Microsoft Store`.** Install
Python from python.org or with winget. You can also turn off the `python.exe` and `python3.exe`
aliases in Settings › Apps › Advanced app settings › App execution aliases.

**A script fails with `$'\r': command not found`.** The checkout predates `.gitattributes`.
Re-check it out: `git rm -r --cached . && git reset --hard`. This discards uncommitted changes.
