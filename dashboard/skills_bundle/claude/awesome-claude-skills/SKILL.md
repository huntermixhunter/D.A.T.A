---
name: awesome-claude-skills
description: Search and install skills from the public ComposioHQ awesome-claude-skills catalog. Clones the catalog once into your home folder, then searches it locally.
---

# Awesome Claude Skills Catalog

Use this skill when the user asks to find, inspect, or install a skill from ComposioHQ's `awesome-claude-skills` repository.

## Locations

All paths are relative to the user's home folder (`~` on Mac and Linux, `%USERPROFILE%` / `$HOME` on Windows).

- Repository: `https://github.com/ComposioHQ/awesome-claude-skills`
- Local clone (created by this skill): `~/src/awesome-claude-skills`
- Installed skills folder: `~/.claude/skills`

## Step 0: Get the catalog (first use only)

Check whether the clone exists. If it does not, make a shallow clone. This needs `git` and an internet connection.

PowerShell (Windows):

```powershell
$catalog = Join-Path $HOME "src\awesome-claude-skills"
if (-not (Test-Path -LiteralPath $catalog)) {
  git clone --depth 1 https://github.com/ComposioHQ/awesome-claude-skills $catalog
} else {
  git -C $catalog pull --ff-only
}
```

Bash (Mac, Linux, Git Bash):

```bash
catalog="$HOME/src/awesome-claude-skills"
if [ ! -d "$catalog" ]; then
  git clone --depth 1 https://github.com/ComposioHQ/awesome-claude-skills "$catalog"
else
  git -C "$catalog" pull --ff-only
fi
```

If `git` is missing, tell the user to install it (https://git-scm.com/downloads) or download the repository ZIP from the GitHub page and unzip it to the same folder. Pull before searching if the clone is more than a few weeks old.

## Search Workflow

1. Search the local catalog before browsing the web.

PowerShell:

```powershell
Select-String -Path "$HOME\src\awesome-claude-skills\README.md" -Pattern "query terms"
Get-ChildItem "$HOME\src\awesome-claude-skills" -Recurse -Filter SKILL.md |
  Select-String -Pattern "query terms" | Select-Object -First 30
```

Bash:

```bash
grep -n -i "query terms" "$HOME/src/awesome-claude-skills/README.md"
grep -rn -i --include=SKILL.md "query terms" "$HOME/src/awesome-claude-skills" | head -30
```

2. Prefer direct top-level skills and `document-skills/*` when they fit.
3. Treat `composio-skills/*-automation` as app-specific automation skills. These often need Composio credentials, API keys, or a connected Composio account.
4. Do not bulk-install all of `composio-skills`; install only the specific app automation skill requested.
5. Validate any plugin with `claude plugin validate <path>` before using it.

## Install Workflow

These are third-party skills. Before installing one, read its `SKILL.md` and any scripts it ships, and run the `sentinel-security-review` skill if it is installed. Tell the user what the skill can touch (files, network, credentials) and let them decide.

Install a specific skill folder into the installed skills folder. Never overwrite an existing skill without the user's approval.

PowerShell:

```powershell
$source = Join-Path $HOME "src\awesome-claude-skills\path\to\skill"
$target = Join-Path $HOME ".claude\skills\skill-name"
if (-not (Test-Path -LiteralPath $target)) {
  Copy-Item -LiteralPath $source -Destination $target -Recurse
}
```

Bash:

```bash
source="$HOME/src/awesome-claude-skills/path/to/skill"
target="$HOME/.claude/skills/skill-name"
[ -e "$target" ] || cp -r "$source" "$target"
```

New skills are picked up on the next request; no restart is needed.

## Connect Apps Plugin

The repository includes a Claude Code plugin at `~/src/awesome-claude-skills/connect-apps-plugin`. It validates with a warning about a missing version field. Use it with:

```
claude --plugin-dir "<path to connect-apps-plugin>"
```

Full app actions require Composio setup and credentials.
