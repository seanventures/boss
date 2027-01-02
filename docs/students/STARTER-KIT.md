# BOSS student starter kit

This kit is for students who install BOSS on their own laptop and build small web apps with it.
You do not need to have built an app before. Go through it in order, and do not skip
**Before you start**: most first-day problems come from that section.

Short on time? The printable [one-page quickstart](QUICKSTART.md) has the same steps in brief.

## What BOSS is

BOSS is a team of AI agents that runs on your own laptop and builds software with you. You
describe an idea, the agents plan it with you, and then they write the code. You check their plan
and their work before anything goes out.

## Before you start

### 1. What your laptop needs

| | Minimum | Better |
|---|---|---|
| Computer | A Mac (Apple chip or Intel) or a Windows 10/11 64-bit PC | |
| Memory (RAM) | 16 GB if you want agents to build apps | 16 GB or more |
| Free disk space | 25 GB | 50 GB or more |
| Internet | Needed for the install (about 5 GB to download) and while agents work | |
| Time | About 1 hour for the first install | |

**About memory.** BOSS runs inside Docker, and Docker only gets part of your laptop's memory.
BOSS needs Docker to have about **8 GB to run** and **10 GB to build apps with agents**
(16 GB is better). On a laptop with 8 GB in total, BOSS can start, but agents cannot build apps.
If that is your laptop, tell your organiser before the event.

### 2. Install Docker Desktop

Docker is the program that runs BOSS's parts in small, separate boxes called containers.

**On a Mac**

1. Download Docker Desktop from [docker.com/products/docker-desktop](https://www.docker.com/products/docker-desktop/).
   Pick **Apple chip** or **Intel chip** to match your Mac ( › About This Mac says which).
2. Open the downloaded file and drag Docker into Applications. Open Docker from Applications and
   accept its terms. You can skip signing in to Docker.
3. Open Docker's **Settings › Resources** and set **Memory** to at least **10 GB** (12 GB if
   your Mac has 16 GB). Click **Apply & restart**.
4. Open the **Terminal** app (press Cmd+Space and type *Terminal*) and run:

   ```bash
   xcode-select --install
   ```

   A window asks to install Apple's command line tools. Click **Install** and wait for it to
   finish. If it says they are already installed, that is fine.

**On Windows**

BOSS on Windows uses Docker Desktop with its WSL 2 engine. You do not install Ubuntu or open WSL
yourself.

1. Open **PowerShell** (Start menu, type *PowerShell*) and run these three lines, one at a time:

   ```powershell
   winget install Git.Git
   winget install Docker.DockerDesktop
   winget install Python.Python.3.12
   ```

   Say yes to each installer. If Windows asks you to restart, restart.
2. Open **Docker Desktop** from the Start menu and accept its terms. If it asks to install or
   update WSL, say yes and let it finish. If it says **virtualization** is off, see
   [When you're stuck](#when-youre-stuck), problem 10.
3. Give Docker enough memory. On Windows, Docker gets only **half** of your laptop's memory unless
   you say otherwise, so a 16 GB laptop gives it 8 GB, which is not enough to build. Open
   Notepad, paste these two lines:

   ```ini
   [wsl2]
   memory=12GB
   ```

   and save the file as `.wslconfig` in your user folder (`C:\Users\<your name>\.wslconfig`).
   In Notepad's **Save as type** box, pick **All files**, so it does not become
   `.wslconfig.txt`. Then, in PowerShell:

   ```powershell
   wsl --shutdown
   ```

   and start Docker Desktop again.
4. Close PowerShell and open a new one, so it finds the programs you just installed.

**Keep Docker Desktop open** whenever you use BOSS. On a Mac you see the whale icon in the menu
bar; on Windows, in the system tray.

### 3. A GitHub account

GitHub is where your code can live online. You need an account to publish your app and to deploy
it. You must be **13 or older** to have a GitHub account.

1. Go to [github.com/signup](https://github.com/signup) and create an account.
2. Pick a username you are happy for others to see. Do not use your full name or your school.
3. Turn on two-factor authentication when GitHub asks.

You can start your first project without GitHub and connect it later.

## Install BOSS

Run one command. It downloads BOSS and installs it. It takes 20 to 40 minutes the first time,
mostly downloading. Leave the window open and the laptop plugged in and awake.

**On a Mac**, in Terminal:

```bash
git clone --branch v1.5.5 https://github.com/seanventures/boss.git boss-release && cd boss-release && ./install.sh --dir "$PWD" --ref "$(git rev-parse HEAD)"
```

**On Windows**, in a new PowerShell window, run these three lines, one at a time:

```powershell
git clone --branch v1.5.5 https://github.com/seanventures/boss.git boss-src
cd boss-src
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

On Windows, BOSS installs into `C:\Users\<your name>\boss`. Do not move it into OneDrive.

**What you should see.** The installer prints steps with a tick (**✓** or **ok**) next to each
one it finishes. Lines with **!** are warnings: read them, but the install carries on. The most
important warning is about memory: if it says Docker has too little memory *to build with
agents*, fix Docker's memory (above) now, before you go further.

If the installer asks about model keys, sign-ins or a local model, press **Enter** to skip them.
You connect your Claude access in the console, in a later step.

At the end you see a **Next** box like this:

```text
Next

  boss identity setup-link   # first: a one-hour link to claim this BOSS
  boss open        # finish setup in the console
  boss doctor      # check the install can do its job
```

If a step fails, the installer says **Stopped during:** and the step's name, with the reason
above it. Nothing is deleted. Fix the reason (see [When you're stuck](#when-youre-stuck)) and run
the same command again from the same folder. On a Mac, that is
`./install.sh --dir "$PWD" --ref "$(git rev-parse HEAD)"` inside `boss-release`; on Windows,
`powershell -ExecutionPolicy Bypass -File .\install.ps1` inside `boss-src`.

### Claim your BOSS

Your BOSS has no owner until you claim it. Open a **new** Terminal or PowerShell window and run:

```bash
boss identity setup-link
```

It prints a link. Open it in your browser (it works once, for one hour).

1. **Claim this BOSS:** type your first name, an email address, and a password of 12 characters
   or more. Click **Claim and continue**.
2. **Protect your account:** pick **Passkey on this device** and follow your browser (Touch ID,
   Windows Hello or your PIN).
3. **Save your recovery codes:** download them, tick **I've stored them somewhere safe**, and
   click **Continue setup**.

From now on, open BOSS at **http://localhost:3000**. Always type `localhost`, not `127.0.0.1`:
your passkey only works on the exact address where you made it.

## Connect your Claude access

BOSS's agents think with Claude. Your organiser gives you a **Claude token**: a long line of
letters and numbers that starts with `sk-ant-`.

<!-- feature: paste-a-claude-token (a first-class "Paste a token" choice under Add model ›
Subscription). Today the only paste box is Setup › Advanced › Account pools, and Setup's Models
step may not count a pool as a connected model. Check this section after the feature lands. -->

1. In BOSS, open **Setup** and go to **② Models**.
2. Click **Add model**, pick the **Subscription** tab, then **Claude Code**.
3. Choose **Paste a token**, paste the token your organiser gave you, and click **Connect**.
4. Wait a few seconds. The row turns **green** when Claude answers a short test question.

**Keep your token secret.** It is like a password that spends your organiser's Claude allowance.

- Never share it with anyone, even a teammate. Each person uses their own.
- Never post it online, in a chat, in a screenshot, or in your app's code. If you pasted it
  somewhere by mistake, tell your organiser straight away so they can switch it off.
- It stops working after **January 23**. After that, agents stop answering: that is expected.

## Your first project, step by step

Here you build a small app on your laptop, then improve it, publish it and put it online. Read
each step, then do it.

### Step 1: start a project on your laptop

1. Open **Projects › Add project**.
2. Pick **Start a new app**, then **This machine**. Your code stays on your laptop for now.
3. Give the project a short name, like `idea-wall`.

Want to see BOSS work before you try your own idea? Pick **Try a sample** instead. It builds a
small example app.

### Step 2: describe your idea

Type what your app should do in a few sentences. Use the [idea brief](#writing-a-good-idea-brief)
below. For example:

> A web page where my class can post ideas on sticky notes and vote for the best ones. No sign-in.
> Sample ideas to start with. Works on a phone.

Click **Build it**.

### Step 3: discuss it with the agents

<!-- feature: prd-discussion (agents discuss the idea in a meeting and ask you questions) -->
<!-- feature: join-the-meeting (you join the agents' meeting and talk with them) -->

The agents meet to plan your app: a product manager, a designer, an engineer and a tester. You
can open the meeting under **Meetings** and join in. They may ask you questions. Answer in plain
words. Good things to say:

- "Keep it simple: one page is fine."
- "It is for students aged 12 to 16, so use big buttons and short words."
- "Use made-up sample data only."
- "What would you cut to make the first version smaller?"

### Step 4: review the PRD, and ask for changes

<!-- feature: prd-discussion (review and iterate on the PRD before approving) -->

The meeting ends with a **PRD** (product requirements document): the plan for your app, with
what it does, what it does not do, and how you will know it works. Read it all. If something is
wrong or missing, say so and ask for a new version. For example:

- "Add a button to delete a note."
- "Remove the sign-in part. We don't need accounts."
- "The first version should not need a database. Keep the notes in the browser."

Ask for as many versions as you need. The plan is cheap to change; code is not.

### Step 5: approve

When the PRD says what you want, click **Approve PRD**. Building starts on its own.

The first time, BOSS asks **Let … act for you?** and lists the agents and what they may do.
Pick **For this build only**.

### Step 6: watch it build, and chat with the agent

<!-- feature: build-chat (chat with the building agent while it works) -->

You can watch each step: writing code, running tests, and a review. You can chat with the agent
while it works. For example:

- "What are you working on now?"
- "Why did that test fail?"
- "Please make the buttons bigger."

A small app usually takes 15 to 30 minutes. If a card says it is waiting for you, it needs an
answer before it can go on (see problem 5 in [When you're stuck](#when-youre-stuck)).

### Step 7: run it on your laptop

When the build is done, BOSS shows a **pull request**: the agents' change, ready for you to
check. Open the project and click **Open preview** to try the app in your browser. Click every
button. Try it on a narrow window, like a phone. Write down anything that is wrong.

If something is wrong, tell the agent what you saw ("The vote button does nothing"). It fixes it
in the same pull request. When you are happy, accept the change.

<!-- check: the exact button that accepts (merges) a local project's pull request -->



### Step 8: publish it to GitHub

1. On the project page, click **Publish to GitHub**.
2. If BOSS asks, connect GitHub first: click **Connect GitHub**. GitHub opens with BOSS's app
   filled in. Click **Create**, then **Install**. When GitHub asks which repositories, choose
   **All repositories** (recommended for your own account, see below).
3. Pick your GitHub account as the owner, name the repository (for example `idea-wall`), and
   click **Publish**.

If your owner is **your own (personal) GitHub account**, GitHub doesn't let an app create a
repository there. BOSS says so, and shows the steps in the same window:

1. Click **Create idea-wall on GitHub**. GitHub opens its *Create a new repository* page with the
   name and **Private** already filled in. Don't add a README, a .gitignore or a licence: leave it
   empty. Click **Create repository**.
2. Go back to BOSS and click **I created it, continue**.
3. If BOSS says it **can't see** the repository yet, BOSS's app was installed for *selected
   repositories only*. Click **Open BOSS's access on GitHub**. Under **Repository access**, add
   `idea-wall` (or choose **All repositories**), then click **Save**.
4. Go back to the BOSS tab. BOSS checks again when you return, and publishes on its own once it
   can see the repository. You don't need to click Publish again. (After 10 minutes, click
   **Check now** instead.)

**All repositories or only selected ones?** With **All repositories**, every repository you create
later works straight away. The trade-off: BOSS's app may read and write every repository in your
account. (BOSS still only works on the repositories you add to a project.) With **Only select
repositories**, BOSS sees less, but you must add each new repository by hand (step 3). GitHub
doesn't let an app choose this for you; you pick it on GitHub's install page, and you can change
it any time on the app's configure page.

A GitHub token you added to **another** project is not used for this one, unless whoever manages
that project shares it with your organisation on purpose. So BOSS never offers an account it
then can't use.

Your code is now on GitHub. Anyone can see a public repository, so check it holds no personal
information first (see [Rules](#rules)).

### Step 9: add a feature

On the project, click **New work** and describe one small change. One change at a time works
best. For example:

> Add a "Sort by most votes" button above the notes.

The same loop runs again: plan, build, review, preview. Each change is its own pull request.

### Step 10: deploy to your organiser's server

<!-- check: the organiser's server (address, SSH user, how students get access) -->

Your organiser gives you a server address and a login. This puts your app on the internet.

1. Open **Infra › Add a server**, type the address, and follow the steps. BOSS shows one line
   that lets it into the server. Your organiser may run that line for you.
2. On your project, click **Deploy** and pick that server.
3. BOSS prints your app's address when it is up. Open it on your phone to check.

Check the app once more before you share the link: it is now public.

## Writing a good idea brief

Agents build exactly what you describe, so a clear brief saves a lot of time. Copy this template
and fill it in:

```text
App name:
In one sentence: (what it does, for whom)
Who uses it: (for example: students in my class, aged 14 to 16)
The 3 things it must do:
  1.
  2.
  3.
What it will NOT do (for now):
Sample data: (made-up examples it starts with)
Looks like: (colours, style, phone or laptop)
Done when: (how you will know it works)
```

**Tips:** keep the first version tiny (one or two screens). Say what it should *not* do. Always
ask for made-up sample data. Add features later, one at a time.

### Example 1: Idea Wall

```text
App name: Idea Wall
In one sentence: A shared board where a class posts ideas as sticky notes and votes for the best.
Who uses it: A class of 25 students during a brainstorm, on phones and laptops.
The 3 things it must do:
  1. Post an idea (up to 140 characters) as a coloured sticky note.
  2. Vote for an idea once per idea; show the vote count on the note.
  3. Show the notes with the most votes first.
What it will NOT do (for now): no sign-in, no comments, no pictures.
Sample data: 6 made-up ideas, such as "Plant a school herb garden" and "Silent reading Friday".
Looks like: Bright sticky-note colours on a white board; big text; works on a phone.
Done when: I can post a note, vote on it, and see it move to the top.
```

### Example 2: Word of the Day flashcards

```text
App name: Word a Day
In one sentence: Shows one new English word each day as a flashcard, with its meaning on the back.
Who uses it: Students learning new vocabulary, aged 12 and up.
The 3 things it must do:
  1. Show today's word on a card; tap the card to flip it and see the meaning and an example.
  2. Buttons "I knew it" and "Still learning"; keep a count of each in the browser.
  3. A "Past words" list of the last 7 days.
What it will NOT do (for now): no accounts, no sound, no sharing.
Sample data: A built-in list of 30 words with meanings and example sentences.
Looks like: One big card in the middle, calm colours, a flip animation.
Done when: Today's word shows, the card flips, and my counts are still there after a reload.
```

### Example 3: Study Group Helper

```text
App name: Study Buddy Board
In one sentence: Helps a small study group plan sessions and split up topics to revise.
Who uses it: Groups of 3 to 6 students preparing for the same exam.
The 3 things it must do:
  1. Create a group with a made-up group name and a list of topics.
  2. Each member picks topics to explain to the others; show who has which topic.
  3. Plan the next session: a date, a time and a topic list, with a countdown.
What it will NOT do (for now): no real names or emails, no chat, no calendar sync.
Sample data: A sample group "Biology Squad" with 5 topics and 4 made-up members (Sam, Alex, Jo, Rui).
Looks like: Clean cards, a colour per member, works on a phone.
Done when: I can make a group, assign every topic, and see the next session's countdown.
```

## When you're stuck

First, run this in a Terminal or PowerShell window. It checks BOSS and says what is wrong:

```bash
boss doctor
```

| # | What you see | What to do |
|---|---|---|
| 1 | **Docker is not running**, or *Cannot connect to the Docker daemon* | Open Docker Desktop and wait until it says it is running (the whale icon stops moving). Then run the same command again. |
| 2 | **Port 3000 is already in use** | Another program (often another app you are coding) is using it. Stop that program (Ctrl+C in its window) and run the installer again. Or install on another port: add `--web-port 3100` to the install command, then open `http://localhost:3100`. |
| 3 | **Too little memory to build with agents**, a build *stopped* for memory, or the laptop is very slow | Give Docker more memory ([Before you start](#2-install-docker-desktop)). Then, in the BOSS folder, delete the lines that start with `BOSS_` and contain `_MEM_LIMIT=` from the `.env` file, and run `boss update`. Close other big programs (games, many browser tabs). Run one build at a time. |
| 4 | Claude says **not connected**, *Sign in again*, or agents stop answering | Check the token was pasted whole, with no spaces. After **January 23** the token stops working: that is expected. Before then, ask your organiser for help. |
| 5 | **The build is waiting** or blocked | Open the build and look for a card that is waiting for you (an approval or a question). Answer it. If a step failed, read its reason and click **Retry**. If it is still stuck, run `boss doctor`. |
| 6 | **boss: command not found** | Open a new Terminal or PowerShell window. On a Mac you can also run `~/.local/bin/boss`. |
| 7 | **The setup link has expired**, or you lost it | Run `boss identity setup-link` again. It makes a new link. |
| 8 | **The passkey does not work**, or BOSS asks you to sign in again and again | Open `http://localhost:3000`, exactly that. `127.0.0.1` is a different address to your browser. |
| 9 | **No space left on device** | Free space on your disk (a first install needs about 21 GB). Then run `boss prune` to clear BOSS's old files, and run the command again. |
| 10 | Publish says **a GitHub App cannot create repositories in a personal account**, or **can't see** the repository | Follow the steps in the Publish window: create the repository on GitHub (empty), click **I created it, continue**, then add it to BOSS's access on GitHub. See [Step 8](#step-8-publish-it-to-github). |
| 11 | Windows only: *virtualization is not enabled*, *WSL needs updating*, *Python was not found*, or `$'\r': command not found` | **Virtualization:** restart the PC into its BIOS/UEFI settings and turn on *Intel VT-x* or *AMD-V / SVM* (ask an adult who knows the PC). **WSL:** run `wsl --update` in PowerShell. **Python:** run `winget install Python.Python.3.12`, then open a new PowerShell. **`$'\r'`:** delete the `boss-src` folder and clone it again. |

To stop BOSS when you are done for the day: `boss stop`. To start it again: `boss start`.
Your projects are kept.

### How to ask for help

1. Run `boss doctor` and `boss status`.
2. Take a screenshot of the error, or copy the last 20 lines of text.
3. **Check it holds no token, password or `.env` contents.** Cover them up if it does.
4. Post it in your competition's help channel, with: your laptop (Mac or Windows, and how much
   memory), what you were doing, and what you expected to happen.

Never send anyone your token, your recovery codes or your `.env` file, even someone who offers to
help.

## Rules

- **Made-up data only.** Every name, email, message or number in your app is invented. Use
  sample people like "Sam" or "Alex", and addresses like `sam@example.com`.
- **No personal information in your apps.** Do not collect, store or show real names, addresses,
  phone numbers, photos, school names or anything that could identify a real person, including
  you. This applies to your code, your GitHub repository and your deployed app.
- **Keep your token and passwords secret.** Never put them in your app, in GitHub or in a chat.
- **Be kind.** Build things that help people. No apps that mock, rate or target real people.
  Be kind to your teammates, to other teams and to the helpers.
- **Check before you share.** Anything on GitHub or on the organiser's server can be seen by
  anyone. Look at it once more before you send the link.
