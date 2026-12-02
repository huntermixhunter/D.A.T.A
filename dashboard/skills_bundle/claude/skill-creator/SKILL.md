---
name: skill-creator
description: "Build new skills for the DATA system: both instruction-based skill files and hard-coded Python bridge tools."
version: 1.1.0
author: DATA
created_by: agent
platforms: [windows, darwin, linux]
metadata:
  hermes:
    tags: [data, skills, tools, bridge, development, self-improvement]
---

# Skill Creator: DATA System

This skill teaches DATA how to extend its own capabilities. There are two distinct types of skills with different scope, complexity, and use cases. Choose the right type before building.

## Where things live

Your system prompt lists the real paths under "Your Own Source Files" and "How to Install New Skills". Use those exact paths. Do not guess. In general:

| What | Location |
|---|---|
| DATA install folder | the folder that contains `dashboard/bridge_server.py` |
| Bridge server (tools live here) | `<install folder>/dashboard/bridge_server.py` |
| Claude Code style skills | `~/.claude/skills/<skill-name>/SKILL.md` (uppercase `SKILL.md`, flat folders) |
| Hermes style skills | `<hermes dir>/skills/<category>/<skill-name>/skill.md` (lowercase `skill.md`, grouped by category) |

Hermes dir: `%LOCALAPPDATA%\hermes` on Windows, `~/.local/share/hermes` on Mac and Linux, or whatever the `HERMES_DIR` environment variable says.

`~` is the user's home folder (`%USERPROFILE%` on Windows). The `load_skill` tool finds a skill in either location by its plain name.

---

## Choosing the Right Type

| | Type 1: Skill File | Type 2: Bridge Tool |
|---|---|---|
| **What it is** | Markdown instructions DATA loads at runtime | Python function wired into the tool loop |
| **What it can do** | Guide multi-step workflows using existing tools | Add a brand-new capability (a new API, system call, or file format) |
| **Requires restart** | No, picked up on the next request | Yes, the bridge must restart to load new code |
| **Complexity** | Write markdown | Write Python and wire it into 3 places |
| **Best for** | Research workflows, creative processes, domain procedures, step-by-step recipes | Anything the current tools cannot do at all |

**Rule of thumb:** If the task can be done with the current tools (`terminal`, `execute_python`, `web_search`, and so on) plus good instructions, use Type 1. Use Type 2 only when a native function is genuinely necessary.

---

## Type 1: Skill Instruction File

A markdown file DATA reads (via the `load_skill` tool, or automatically by Claude Code style brains) that holds a detailed workflow, templates, and domain knowledge for a recurring task.

### Template

```markdown
---
name: your-skill-name
description: "One sentence describing what this skill does and when to use it."
version: 1.0.0
author: DATA
created_by: agent
platforms: [windows, darwin, linux]
metadata:
  hermes:
    tags: [tag1, tag2, tag3]
---

# Skill Name: Brief Title

One paragraph explaining what this skill is for and when to use it.

## When to Use This Skill

- Scenario 1
- Scenario 2

## Step-by-Step Workflow

### Step 1: Do the first thing

Explain what to do and why. Include exact commands, file paths, or API calls.

### Step 2: Do the next thing

Continue with specifics.

## Common Issues and Fixes

| Problem | Cause | Fix |
|---------|-------|-----|
| Error message | Root cause | Solution |

## Notes and Caveats

Anything DATA should know that is not obvious from the steps.
```

### How to create it

1. Pick a skill name (`kebab-case`) and decide where it goes. Default to the Claude Code location: `~/.claude/skills/<skill-name>/SKILL.md`. Use the Hermes location (with a category folder, lowercase `skill.md`) only if the user wants the skill grouped by category.
2. Write the content. Be specific. Vague instructions produce vague results.
3. Save it with `write_file`, using the absolute path (expand `~` yourself; the file tools do not).
4. Verify it exists with `list_directory` on the skill folder.
5. Test it: `load_skill(skill_name="<skill-name>")` should return the text.
6. Open the Skills page in the dashboard and refresh. The skill appears with no restart.

### What makes a good skill file

- **Use install-relative paths.** Say "the DATA install folder" or `~/...`, never a path that exists only on one machine. A skill that hardcodes `C:\Users\<name>\...` breaks on every other computer, and on Mac and Linux.
- **Include real examples.** Show actual commands, not pseudocode. Give both a PowerShell and a Bash form if the skill runs shell commands.
- **Anticipate failure.** Add a short troubleshooting table for the two or three most likely errors.
- **Keep it scannable.** DATA reads this in the middle of a task. Headers and tables beat prose.
- **One skill, one job.** Do not combine unrelated workflows into one file.
- **No secrets.** Never put API keys, tokens, or personal data in a skill file.

---

## Type 2: Bridge Tool (Python)

Adds a new native tool function to `bridge_server.py`, the Python server that connects the dashboard to the models. New tools appear in the tool list and can be called like `web_search` or `terminal`.

**Before you start, tell the user two things:**
- The bridge must restart to load the change.
- `dashboard/bridge_server.py` is part of DATA's own code. A DATA self-update replaces files in `dashboard/`, so a hand-added tool can be overwritten by an update. Keep a copy of the added code (for example in a note or a file outside `dashboard/`) so it can be re-applied. If the capability can be done as a Type 1 skill that calls a standalone script, prefer that, because skills survive updates.

### Three places to edit

Find each spot by searching the file, not by line number. Line numbers change with every release.

**1. Declare the tool.** Find `TOOLS = [` and the `TOOLS.append({...})` blocks after it (search for `"name": "load_skill"` to see one). Add:

```python
TOOLS.append({
    "name": "your_tool_name",
    "description": "Clear description of what this tool does. The model reads this to decide when to use it.",
    "input_schema": {
        "type": "object",
        "properties": {
            "param_one": {"type": "string", "description": "What this parameter is for"},
            "param_two": {"type": "integer", "description": "What this number means"},
        },
        "required": ["param_one"],   # only truly required params
    },
})
```

**2. Write the executor.** Put it above the `TOOL_HANDLERS = {` line (search for `def tool_load_skill` to see the style):

```python
def tool_your_tool_name(param_one: str, param_two: int = 10) -> str:
    """Brief docstring."""
    try:
        result = do_something(param_one, param_two)
        return str(result)
    except Exception as e:
        return f"Error: {e}"
```

Rules for executors:
- Always return a string.
- Always wrap the body in try/except so one bad call cannot break the turn.
- Log with `log.info(f"...")`.
- Keep imports in the existing import block at the top of the file.

**3. Register the handler.** Add one line inside the `TOOL_HANDLERS = {` dict (search for `"load_skill":` to see the style):

```python
"your_tool_name": lambda inp: tool_your_tool_name(inp["param_one"], inp.get("param_two", 10)),
```

Use `inp["key"]` for required params and `inp.get("key", default)` for optional ones.

### Optional wiring

| If the tool... | Also edit |
|---|---|
| only reads data and changes nothing | add its name to `_READ_ONLY_TOOLS` so the auto-router knows a turn that uses it is still read-only |
| must be available to small local models | add it to `OLLAMA_CORE_TOOLS` (keep that set small) |
| should show a friendly status line | add it to the activity-label dict that contains `"load_skill": "Loading skill"` |
| should have a card on the Skills page | add it to `TOOL_META` inside the `/skills` endpoint |

A tool that writes files, runs commands, or touches the network must NOT go in `_READ_ONLY_TOOLS`.

### Workflow

1. Read the relevant parts of `bridge_server.py` with `read_file` or a search. Do not rewrite the whole file with `write_file`; make small targeted edits.
2. Make the three edits (plus any optional ones).
3. Check the file still compiles: `python -m py_compile <path to bridge_server.py>` (use `python3` on Mac and Linux).
4. Tell the user the bridge needs a restart and how to do it (close and reopen DATA, or run the launcher in the install folder).
5. After the restart, the tool shows up in the Skills page automatically.

### Python packages

Check for a package before importing it:

```
python -c "import package_name; print('ok')"
```

If it is missing, install it into the same Python that runs the bridge:

```
python -m pip install package_name
```

Use `python3` where `python` is not the right command. The bridge uses mostly the standard library; do not add a heavy dependency for something small.

---

## Naming Conventions

- Tool function names: `tool_snake_case`, e.g. `tool_send_email`
- Tool API names (in `TOOLS`): `snake_case`, e.g. `send_email`
- Skill folder names: `kebab-case`, e.g. `email-digest`
- Category names (Hermes layout): `kebab-case`, e.g. `communication`
- Keep tool names short. They appear in logs and the Skills page.

## After Creating Any Skill

1. Run `load_skill` on it to verify it loads.
2. Test it on a simple case before using it in a complex workflow.
3. Use `remember()` to note what the skill does and when to use it, so future sessions know it exists.
4. Run the `sentinel-security-review` skill on anything that installs software, opens a network listener, or touches credentials.

---

## Example: a complete Type 1 skill

Goal: summarize YouTube videos from their captions.

Save as `~/.claude/skills/youtube-summarizer/SKILL.md`:

```markdown
---
name: youtube-summarizer
description: "Summarize a YouTube video from its captions."
version: 1.0.0
author: DATA
created_by: agent
platforms: [windows, darwin, linux]
---

# YouTube Summarizer

## Workflow

### Step 1: Get the transcript

Install once if needed: `python -m pip install youtube-transcript-api`

Then run with `execute_python`:

    from youtube_transcript_api import YouTubeTranscriptApi
    video_id = "VIDEO_ID_HERE"
    entries = YouTubeTranscriptApi().fetch(video_id)
    text = " ".join(e.text for e in entries)
    print(text[:5000])

### Step 2: Summarize

Produce a 3-sentence overview, key points as bullets, notable quotes, and follow-up questions.

## Notes

- `video_id` is the part after `?v=` in the URL.
- Some videos have no captions. If so, tell the user and stop.
```

## Example: a complete Type 2 tool (get_weather)

`TOOLS` entry:

```python
TOOLS.append({
    "name": "get_weather",
    "description": "Get current weather for any city.",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string", "description": "City name, e.g. 'New York' or 'London'"}},
        "required": ["city"],
    },
})
```

Executor (standard library only, no install needed):

```python
def tool_get_weather(city: str) -> str:
    try:
        encoded = urllib.parse.quote_plus(city)
        url = f"https://wttr.in/{encoded}?format=j1"
        req = urllib.request.Request(url, headers={"User-Agent": "DATA/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        curr = data["current_condition"][0]
        return (
            f"Weather in {city}: {curr['weatherDesc'][0]['value']}, "
            f"{curr['temp_C']} C / {curr['temp_F']} F, "
            f"humidity {curr['humidity']}%, wind {curr['windspeedKmph']} km/h"
        )
    except Exception as e:
        return f"Weather error: {e}"
```

Handler line:

```python
"get_weather": lambda inp: tool_get_weather(inp["city"]),
```

It only reads public data, so it can also go in `_READ_ONLY_TOOLS`.
