# D.A.T.A: Dashboard for Agentic Thought and Action

[![Release](https://img.shields.io/github/v/release/huntermixhunter/D.A.T.A?color=4ade80)](https://github.com/huntermixhunter/D.A.T.A/releases/latest)
![License](https://img.shields.io/badge/license-Apache%202.0-4ade80)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20macOS%20%7C%20Linux%20%7C%20Chromebook-lightgrey)
![Themes](https://img.shields.io/badge/themes-Minimal%20%7C%20Terminal%20%7C%20Cyber%20%7C%20Event%20Horizon-4ade80)

A self-hosted, local-first AI operations dashboard. D.A.T.A gives you a mission-control
interface for working with AI: a main chat channel wired to the provider of your choice,
a crew of ten specialist agents, persistent per-user memory, project workspaces,
standing orders (cron-scheduled AI tasks), and live system vitals.

Everything runs on your machine. No online account is required and no telemetry is collected.

## Demo

[![Watch the D.A.T.A dashboard tour on YouTube](docs/images/demo-video.jpg)](https://www.youtube.com/watch?v=LzzKZVD_axY)

**[Watch the full dashboard tour (5:36)](https://www.youtube.com/watch?v=LzzKZVD_axY)**: AI providers, projects,
memory, the crew, and automation, walked through end to end.

![D.A.T.A in the Terminal theme](docs/images/theme-terminal.png)

## Highlights

- **Bring your own brain.** One dashboard over Claude Code, OpenAI Codex, Google Antigravity (Gemini),
  Grok Build, and local Ollama models. No API keys in the project, each person signs in with their own
  subscriptions, and provider failover keeps a chat alive when a usage limit is hit.
- **A crew, not a chatbot.** Ten specialist agents (strategy, build, review, security, test, ops, advice,
  counsel, health, drafting) with their own profiles, plus a live **Crew Deck** that shows who is working on what.
- **Parallel workspaces.** Spawn chat panes rooted in any project folder, each with its own provider and role.
- **Memory that persists.** Per-user long-term memory plus a searchable archive of every conversation.
- **Standing orders.** Cron-scheduled AI tasks: reports, checks, refreshes, and the nightly self-update.
- **Voice.** Local speech-to-text dictation, spoken replies, and a hands-free wake word.
- **Four themes with a customizer.** Change colors and fonts per theme, saved per profile.
- **Safe by design.** Local-first, no telemetry, optional bridge token, and remote access only over a private
  Tailscale link or a paired Telegram bot.

## Themes

Four themes ship in the box. Switch in **Settings > Appearance**; the choice applies instantly and is saved
for each dashboard profile.

| | |
|---|---|
| ![Minimal](docs/images/theme-minimal.png) **MINIMAL** (default). Professional and utilitarian. Near-black surfaces, hairline borders, one electric-blue accent, built for long sessions. | ![Terminal](docs/images/theme-terminal.png) **TERMINAL**. Phosphor green on black with monospace type and color-coded nav buttons, in the spirit of a classic console. |
| ![Cyber](docs/images/theme-cyber.png) **CYBER**. Neon cyan and magenta, chamfered edges, scanlines. | ![Event Horizon](docs/images/theme-event-horizon.png) **EVENT HORIZON**. A violet orbital interface with a drifting planet backdrop. |

The **theme customizer** edits background, panels, borders, text, muted text, accent, and both fonts for the
active theme. Each theme keeps its own overrides. Terminal adds a **Nav buttons** option: color-coded (default),
one color, or plain rows.

![Theme customizer](docs/images/theme-customizer.png)

## A look around

**Crew Deck**: a live ship view of the crew, system gauges, missions and a duty roster.

![Crew Deck](docs/images/crew-deck.png)

**Arcade**: Void Patrol, a free-roaming space shooter built into the dashboard, with a refit bay between
sectors, a permanent hangar, and mouse, keyboard, gamepad and touch controls. Details in
[`dashboard/ARCADE.md`](dashboard/ARCADE.md).

![Arcade](docs/images/arcade.png)

Other pages include **Osiris** (a live map of public camera feeds), **Standing Orders**, **Connections**,
a local **Marketplace** for themes, skills and tools, and an optional **Community Forum**.

## Engineering notes

D.A.T.A is a real product with installers, releases and a test suite, built to stay small and dependency-light.

- **Python bridge, no required packages.** `dashboard/bridge_server.py` is a stdlib HTTP server that
  dispatches to whichever AI provider CLI is installed. `psutil` is optional, for vitals.
- **Plain JavaScript front end.** No build step and no framework: `index.html`, `app.js`, ES modules, and
  theme CSS, about 27,000 lines of JS and 73,000 of Python in `dashboard/`.
- **Tested.** Roughly 990 test cases across 39 files, covering routing, failover, background jobs,
  remote access, memory, the marketplace and more, plus Playwright browser checks for the UI.
  Run one module from `dashboard/` with `python -m unittest tests.test_auto_router -v`.
- **Cross-platform releases.** A Windows installer (Inno Setup), two macOS DMGs (Apple Silicon and Intel)
  built on GitHub-hosted Apple runners, and a source ZIP for Linux and Chromebooks. Cut from tracked files
  only, so no personal state ships.
- **Self-updating.** A nightly standing order downloads changed files in place, with backups, and restarts.
- **Agent-written, human-gated.** A scheduled loop proposes improvements as pull requests and never merges
  its own work. See [Self-improvement loop](#self-improvement-loop-with-a-human-gate).

## The Crew

| Agent | Role |
|-------|------|
| **DATA** | The main computer, your primary working channel |
| **Atlas** | Strategy & planning, turns vague ideas into structured plans |
| **Forge** | Builder, implements code, configs, automations |
| **Vector** | Reviewer, evaluates work before it ships |
| **Sentinel** | Security, threats, vulnerabilities, hardening |
| **Probe** | Test & debug, isolates faults to root cause |
| **Relay** | Operations, deployment, infrastructure, uptime |
| **Sage** | Advisor, second opinions and the long view |
| **Echo** | Counselor, reflection, clarity, steadiness |
| **Pulse** | Health coach, body, energy, rest, recovery |
| **Scout** | Drafter, quick drafts, copy, prototypes |

Pick the agent for the main channel from the panel-header dropdown.

## Requirements

- **Python 3.10+**: no required packages (`psutil` is optional, for system vitals)
- **An AI provider CLI**: the bridge talks to whichever you have installed:
  - [Claude Code](https://docs.claude.com/en/docs/claude-code) (recommended) -
    the command-line tool, **not** the Claude Desktop app (see note below)
  - OpenAI Codex CLI, Google's Antigravity CLI (Gemini), Grok Build, or a local
    [Ollama](https://ollama.com) model
- **[Node.js](https://nodejs.org) (LTS)**, required for the Claude Code and Codex
  CLIs, which install via `npm`. Not needed for Antigravity, Grok Build or Ollama.
- A modern browser

Works on **Windows**, **macOS**, **Linux**, and **Chromebooks** (via the built-in
Linux container, see below).

## Install

### Windows

1. **Get the code.** Clone `git clone https://github.com/huntermixhunter/D.A.T.A.git`,
   or download the ZIP from the green **Code** button on GitHub, and **extract it** to a
   folder you'll remember (for example, your `Documents` folder).
2. Open the `DATA` folder and run the installer:

```powershell
.\install\install.bat
```

**Double-click `install\install.bat`** (or run the line above), that is the only file
you need to launch on Windows. It bypasses Windows' unsigned-script block and pauses on
exit so you can always read the output. (Prerequisite: install **Python 3.10+** from
python.org first, checking **"Add python.exe to PATH"**.)

The installer asks **"Add a DATA icon to your desktop? [Y/n]"**: press **Enter**
for yes. Then just **double-click the DATA icon** to launch (it runs
`start_data.bat` and opens the dashboard for you).

### After install, your DATA icon

When the installer finishes, you'll have a **DATA** icon on your desktop:

![DATA desktop icon](dashboard/assets/icon-256.png)

**Double-click it** to start DATA. It launches the bridge and opens the dashboard
in its own window automatically (Chrome or Edge app mode with a separate profile,
so no tabs or address bar; it falls back to your browser at **http://localhost:7777**
if neither is installed). The same mark appears on the window and in the taskbar
while DATA is running. Set `DATA_APP_WINDOW=0` to use a normal browser tab instead. If you skipped the Windows
shortcut, use `start_data.bat`. The Mac DMG uses `Start DATA.command`;
Mac source ZIP and Linux installs use `bash start_data.sh`.

### macOS

Use the Mac **.dmg** for your processor: Apple Silicon / arm64 or Intel /
x86_64 (check Apple menu > About This Mac). It includes Python and system
vitals. Copy the **DATA folder out of the mounted disk image into Downloads**,
then double-click **Start DATA.command** in the copied folder. Keep its
Terminal window open while using DATA.

DATA is unsigned and not notarized. If a trusted copy is blocked, try opening
the launcher once, then use **System Settings > Privacy & Security > Open
Anyway**. Recent macOS versions no longer offer a right-click override.
See [Apple's opening instructions](https://support.apple.com/en-us/102445).
If startup is still blocked, open Terminal and paste:

```bash
bash "$HOME/Downloads/DATA/install/mac_first_run.command"
```

This clears downloaded-file quarantine only for the copied DATA folder and
starts setup. It does not disable Gatekeeper system-wide or require `sudo`.
If the folder is elsewhere, type `bash` and a space, then drag
`install/mac_first_run.command` from the copied folder into Terminal and
press Return. Do not assume a damaged-file or malware warning is just an
unsigned-app warning; get a fresh official copy and contact support if it persists.

The Mac DMG uses offline setup. The cross-platform source ZIP needs Python
3.10+ installed first and may download optional dependencies. The same
first-run helper handles either download. For later ZIP launches, use
`bash start_data.sh` from the installed folder.

Full walkthrough, including Downloads permissions and startup troubleshooting:
[READ-ME-FIRST-MAC.txt](READ-ME-FIRST-MAC.txt). This guide also appears as
**READ ME FIRST.txt** beside the DATA folder inside each newly built DMG.

### Linux

**Get the code.** Run `git clone https://github.com/huntermixhunter/D.A.T.A.git` (or
download and extract the ZIP from the green **Code** button on GitHub), then from
the `DATA` folder run:

```bash
bash install/install.sh
./start_data.sh
```

### Chromebook

1. Turn on the Linux development environment: **Settings → About ChromeOS → Linux**.
2. Open the Terminal app, then follow the Linux steps above.

The dashboard opens at **http://localhost:7777**. (Not technical? See
[INSTALL.txt](INSTALL.txt) for a plain-language walkthrough.)

Once it's running, two guides take you the rest of the way:

- The [Capabilities Guide](CAPABILITIES_GUIDE.md), the full catalog of everything
  DATA can do (files, web, crew, workspaces, standing orders, memory, voice, computer
  use, integrations, design) with the exact way to ask for each.
- The [Dashboard Guide](DASHBOARD_GUIDE.md), how to customize the UI by conversation
  and have DATA rewrite its own source to add features and capabilities.

### Keeping DATA up to date

DATA can update itself. A standing order named **Dashboard self-update** ships enabled
and runs automatically every night at 04:00. It checks this GitHub repo, downloads any
changed dashboard files in place, and restarts to activate them.

**Right after installing, update once so you're on the latest build:**

1. Open the dashboard (**http://localhost:7777**).
2. Go to the **Standing Orders** page.
3. Find **Dashboard self-update** and click **RUN NOW**.
4. If any code changed, DATA applies it and restarts itself. Give it a few seconds to
   come back up.

Or just ask DATA in chat: **"update yourself"** / **"run the dashboard self-update."**

This works on **any provider**: Claude, Codex, Gemini, or a local model. The update is a
direct download from GitHub, not an AI task, so it never depends on which brain you have
connected. Every replaced file is backed up under `dashboard/.update_backups/` so an
update can be rolled back by hand. (On a developer `git clone` the updater no-ops, so use
`git pull` there instead.)

### Uninstall

DATA is almost entirely self-contained, but the installer does place a desktop
shortcut and a set of bundled skills **outside** the folder. To remove everything
cleanly, run the uninstaller, then delete the folder:

- **Windows:** double-click `install\uninstall.bat`
- **macOS / Linux / ChromeOS:** `bash install/uninstall.sh`

It stops DATA, removes the desktop shortcut and the generated launchers, and, if
you confirm, removes the bundled skills it added (only the untouched copies; any
skill you edited or already had is left alone). Your settings in `.env` are kept
unless you ask to remove them. The shared `psutil` package and your AI provider CLI
are never touched. After it finishes, delete the DATA folder and you're done.

## Connect your AI

DATA doesn't need API keys. You manage every brain from the **AI Connectors** page in
the dashboard, which **scans your hardware**, **recommends and installs a local model**
that fits your machine, and **connects cloud providers** through subscriptions you
already pay for. Whatever you connect there is exactly what the model menu on the main
channel offers, no config files, no restart.

| Provider | One-time setup | Billing |
|----------|---------------|---------|
| **Claude** (Opus / Sonnet / Haiku) | Install [Claude Code](https://docs.claude.com/en/docs/claude-code), then in a terminal run `claude` and type `/login` once to sign in | Your Claude subscription (Pro/Max) |
| **Codex** (GPT-6 Astra · Sol · Luna) | `npm i -g @openai/codex`, then `codex login` | Your ChatGPT subscription |
| **Gemini 4 Hydrogen** (Antigravity CLI) | Official installer: `irm https://antigravity.google/cli/install.ps1 \| iex` (Windows) or `curl -fsSL https://antigravity.google/cli/install.sh \| bash`, then run `agy` once to sign in | Free with a personal Google account |
| **Grok Build** (xAI) | Official installer: `irm https://x.ai/cli/install.ps1 \| iex` (Windows) or `curl -fsSL https://x.ai/cli/install.sh \| bash`, then `grok login` | Your SuperGrok or X Premium+ subscription |
| **Ollama** (local models) | Install [Ollama](https://ollama.com), then `ollama pull qwen2.5-coder:7b` | Free, runs on your hardware |

> **Claude Code CLI vs. Claude Desktop: don't confuse them.** DATA drives the
> **Claude Code command-line tool** (`claude` in a terminal), which you install
> from the link above. The **Claude Desktop app** is a separate GUI program and
> DATA cannot use it. Symptom of having the wrong one: the Claude Desktop window
> opens every time you send a message in DATA. Fix: install [Node.js](https://nodejs.org)
> (the CLI installs via npm, `npm install -g @anthropic-ai/claude-code`), run
> `claude` in a terminal and log in, then restart DATA. Verify with
> `claude --version`, a version number means you have the right tool.
>
> **Log in once by hand.** After installing, open a normal terminal, run
> `claude`, and type `/login` to sign in through the browser. DATA runs
> Claude in the background and cannot display the login prompt, so until
> you've authenticated this once, DATA's chat will error asking you to
> run `/login`. Once you log in by hand, the credentials are cached and
> DATA inherits them automatically, you won't need to do it again.
>
> **Windows: if `claude` errors with "running scripts is disabled on this
> system",** Windows is blocking the command under its default policy. Run
> this once in PowerShell, then try `claude` again:
> ```powershell
> Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned -Force
> ```
> It affects only your own user account and is safe.

Each person who installs DATA logs in with **their own** accounts on **their own
machine**, nothing is shared through the repo, and no keys ever live in the
project folder. Install any one of the five and chat works; install several and
you can switch per-conversation (project workspaces can even run different
providers side-by-side).

## Configuration

Copy `.env.example` to `.env` and edit as needed:

| Variable | Purpose |
|----------|---------|
| `DATA_BRIDGE_TOKEN` | Optional shared secret for the bridge API (leave empty for localhost) |
| `DATA_LIFECYCLE_MODE` | `daemon` (default: bridge keeps running when the tab closes) or `auto` (legacy: bridge exits with the tab) |
| `DATA_PORT` | Port for the bridge server (default `7777`) |

## What's inside

```
DATA/
├── dashboard/
│   ├── bridge_server.py    # the bridge, HTTP server + AI provider dispatch
│   ├── index.html          # the dashboard UI
│   ├── app.js              # dashboard logic
│   ├── theme.css           # Minimal and Cyber theme base styles
│   ├── terminal.css        # Terminal theme
│   ├── event_horizon.css   # Event Horizon theme
│   ├── appearance.mjs      # theme switching and the customizer
│   └── assets/             # schematics & images
├── install/                # per-OS install scripts
├── users/                  # created at runtime, per-user memory & history
└── .env.example
```

All state, memory, conversation history, standing orders, caches, is created at
runtime inside this folder and stays on your machine. A fresh install starts with a
completely blank memory.

## Features

- **Main channel**: full working chat with your chosen provider; markdown, images,
  file links, streaming
- **Project workspaces**: spawn parallel chat panes rooted in any folder, each with
  its own provider and role
- **Memory banks**: persistent per-user memory plus a searchable archive of every
  conversation
- **Voice**: local speech-to-text dictation and spoken replies, plus a hands-free
  **wake word** (tap the **◌ WAKE** pill on desktop Chrome, then say "Computer",
  "Hey data", or an officer's name). See the Capabilities Guide for the full command list.
- **Standing orders**: cron-scheduled AI tasks (reports, checks, refreshes)
- **AI Connectors**: hardware scan, one-click local-model install (via Ollama), and
  cloud-provider connect; populates the main-channel model menu live
- **Neural Matrix**: a live node-graph of the system: skills, memory, crew
- **System vitals**: available RAM, battery charge, free disk space, and dashboard
  response time, with hover explanations and a detailed systems display

## Self-improvement loop, with a human gate

DATA writes features for itself. A scheduled job selects an improvement to the
dashboard, implements it on a dated `auto/` branch, runs the syntax and compile
checks, and opens a pull request explaining what it changed and why.

It never merges its own work. Every change waits for a person to read the diff
and decide.

Each one is tagged [`auto-feature`](https://github.com/huntermixhunter/D.A.T.A/pulls?q=is%3Apr+label%3Aauto-feature),
so machine-authored changes stay separable from hand-written ones at every point
in the history. The record so far:

| | |
|---|---|
| Opened by the loop | 38 |
| Reviewed and merged | 14 |
| Reviewed and declined | 24 |
| Awaiting review | 0 |

Declining is the gate working. In December 2026 the remaining 31 were reviewed
against the current dashboard: 7 earned their place (chat code blocks, tables,
headings and numbered lists, Standing Orders schedules in plain English, run
history, drag-and-drop attachments, and retry on a failed reply), and 24 were
declined as clutter or as already covered by features built since. Every
decision is recorded on its pull request and summarized in
[#57](https://github.com/huntermixhunter/D.A.T.A/pull/57).

How the loop runs, how failed runs are handled, and the verified current state:
**[AUTONOMOUS_BUILD_LOOP.md](AUTONOMOUS_BUILD_LOOP.md)**. To see what an
agent-authored change actually looks like, open any PR carrying that label and
read the diff.

## License

Open source under the **Apache License 2.0**. You are free to use, modify,
and redistribute DATA, including commercially, provided you keep the license
and [NOTICE](NOTICE) intact. The license includes an express patent grant.
See [LICENSE](LICENSE) and [NOTICE](NOTICE). No warranty is provided; see
[DISCLAIMER.md](DISCLAIMER.md).

If DATA saves you time, paid courses, custom setups, integrations, and
consultations are available at [magimatix.com](https://magimatix.com).
