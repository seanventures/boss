# BOSS quickstart for students (one page)

BOSS is a team of AI agents on your laptop that builds web apps with you. You describe the idea,
you check the plan and the work. The full guide is the [starter kit](STARTER-KIT.md).

**1. Get ready (once).**
A Mac or a Windows 10/11 PC, 16 GB memory to build apps, 25 GB free disk, 1 hour.
Make a [GitHub](https://github.com/signup) account (13+; no real name as username).
- **Mac:** install [Docker Desktop](https://www.docker.com/products/docker-desktop/), open it,
  set **Settings › Resources › Memory** to 10 GB or more. In Terminal: `xcode-select --install`.
- **Windows:** in PowerShell: `winget install Git.Git`, `winget install Docker.DockerDesktop`,
  `winget install Python.Python.3.12`. Open Docker Desktop. Save `C:\Users\<you>\.wslconfig`
  with the two lines `[wsl2]` and `memory=12GB`, run `wsl --shutdown`, start Docker again,
  open a **new** PowerShell.

**2. Install (20–40 min; keep Docker Desktop open).**
- **Mac** (Terminal):
  `git clone --branch v1.5.5 https://github.com/seanventures/boss.git boss-release && cd boss-release && ./install.sh --dir "$PWD" --ref "$(git rev-parse HEAD)"`
- **Windows** (PowerShell, one line at a time):
  `git clone --branch v1.5.5 https://github.com/seanventures/boss.git boss-src` ·
  `cd boss-src` · `powershell -ExecutionPolicy Bypass -File .\install.ps1`

Press **Enter** to skip questions about keys. You should end at a **Next** box. A memory warning
means: give Docker more memory first.

**3. Claim it.** New window: `boss identity setup-link`. Open the link, claim with a 12+ character
password, add a passkey, save your recovery codes. Always use **http://localhost:3000**.

**4. Connect Claude.** **Setup › ② Models › Add model › Subscription › Claude Code › Paste a
token**, paste the token your organiser gave you, **Connect**. It turns green.
<!-- feature: paste-a-claude-token -->
**Never share or post your token.** It stops working after **January 23**.

**5. Build your first app.**
1. **Projects › Add project › Start a new app › This machine.** Describe your idea. **Build it.**
2. The agents meet and ask you questions; join under **Meetings**. <!-- feature: prd-discussion --> <!-- feature: join-the-meeting -->
3. Read the **PRD**. Ask for changes until it is right, then **Approve PRD**.
4. Watch it build. Chat with the agent: "What are you doing now?" <!-- feature: build-chat -->
5. **Open preview**, try every button, tell the agent what to fix.
6. **Publish to GitHub.** Then **New work** to add one feature at a time.
7. **Infra › Add a server** with the address your organiser gave you, then **Deploy**.

**Good brief:** name · one sentence · who uses it · 3 must-dos · what it will NOT do ·
made-up sample data · how it looks · done when.

**Stuck?** Run `boss doctor`.
Docker not running → open Docker Desktop, rerun.
Port 3000 in use → stop the other app, or add `--web-port 3100`.
Too little memory → raise Docker memory, delete the `BOSS_..._MEM_LIMIT=` lines in `.env`, `boss update`.
`boss` not found → open a new window.
Link expired → `boss identity setup-link`.
Build waiting → answer its card.
Ask in the help channel with a screenshot, **never** your token or `.env`.

**Rules:** made-up data only · no personal information in apps, code or GitHub · keep tokens
secret · be kind · check before you share.
