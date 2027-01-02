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
| Virtualization turned on in the BIOS/UEFI (Docker Desktop says so if it is off) | |

Docker needs about 8 GB of memory to run BOSS and 10 GB to build apps with agents (16 GB
recommended). With the WSL 2 backend, Windows gives Docker **half** of the machine's memory by
default, so a 16 GB laptop gets about 8 GB: enough to run, not to build. Docker Desktop's
Resources page has no memory slider on WSL 2. Set it in `%USERPROFILE%\.wslconfig` (create the
file if it is not there) **before you install**:

```ini
[wsl2]
memory=12GB
```

Then run `wsl --shutdown` in PowerShell and start Docker Desktop again. `install.ps1` prints
Docker's memory in GB and warns when it is under 10 GB. BOSS sizes each container from Docker's
memory when it installs and keeps those sizes. If you raise the memory after installing, delete
the `BOSS_*_MEM_LIMIT=` lines from the install's `.env` and run `boss update`.

## Install

From PowerShell, in a checkout of the release (BOSS Community 1.5.5, tag `v1.5.5`):

```powershell
git clone --branch v1.5.5 https://github.com/seanventures/boss.git boss-src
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

Windows Python reports every file as mode 0o666, so the helpers' POSIX permission check
(`chmod 600`) cannot work on Windows. They check the file's NTFS permissions instead. They read each
entry's security ID with PowerShell's `Get-Acl`, so localised account names such as `Jeder` do not
matter, and fall back to `icacls`.
A file is private when only you, `SYSTEM` and `Administrators` have access. The `.env`, which
holds the console password and keys, and the backups are refused if `Everyone`, `Users`,
`Authenticated Users` or any other account can read them. When BOSS writes one of these files, it
sets the owner-only permissions itself.

When neither can settle it (for example, an account it does not recognise),
BOSS warns and goes on if the file is under `%USERPROFILE%`, which is private by default. Outside
your profile, for example with `--dir D:\boss`, it refuses. The root of a non-system drive usually
lets every signed-in user change files. To make a file private, run this from the install
directory:

```bash
python3 scripts/install/windows_acl.py secure .env
```

## Differences from Linux and macOS

- **The sandbox network fence** works as on Linux: the containers' iptables owner rules run
  inside Docker Desktop's VM. That VM's kernel has no `CONNMARK`, so the Acceptance Agent's sealed
  loopback sandbox keeps its per-uid connection marks in a native nftables table
  (`inet boss_sealed`) instead. The API log prints the iptables error and says so at start. BOSS
  uses this fallback only when that error is about `CONNMARK` or the conntrack match. On any
  other iptables error, the sealed sandbox is not set up, and acceptance runs that run commands
  are refused.
- **Install tier.** As on a Mac, a local Windows install is the `dev` tier: BOSS acts on its own
  approval cards. Pass `--install-tier prod` to have it ask you instead.
- **The self-fix watcher** is a script in your Startup folder
  (`shell:startup\boss-self-fix-watch-*.vbs`). It starts at sign-in, with no window. Remove it with
  `boss self-fix watch --remove-service`.
- **Ollama.** `boss connect --install-ollama` runs
  `winget install --id Ollama.Ollama --exact --source winget`. That pins one package: the exact id
  `Ollama.Ollama` from the community `winget` source, so another configured source cannot answer
  for that id. The version is the latest, the same as the macOS and Linux installs. The Ollama app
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

**A script fails with `$'\r': command not found`.** The checkout predates `.gitattributes`, so
its files still have CRLF line endings. The simplest fix touches nothing of yours: clone the
repository again into a new folder and install from there.

To fix the checkout in place, rewrite its tracked files with LF line endings. **This overwrites
every tracked file in the checkout, so first make sure it holds no work of yours.** In Git Bash, in
the checkout:

```bash
git status --short --untracked-files=no
```

If that prints anything, stop: commit those changes or copy them somewhere else first. When it
prints nothing, run:

```bash
if [ -z "$(git status --porcelain --untracked-files=no)" ]; then
  git checkout-index --force --all   # rewrites tracked files from git, with LF line endings
else
  echo "Not rewriting: commit or back up these changes first:"; git status --short
fi
```

It rewrites only files git tracks. It leaves untracked files, the index and your branch alone,
and it refuses if any tracked file has changes. Then run `git status` again: it should still be
clean.
