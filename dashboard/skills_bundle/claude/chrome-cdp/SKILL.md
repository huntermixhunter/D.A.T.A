---
name: chrome-cdp
description: Drive the user's real, logged-in Chrome through the Chrome DevTools Protocol. Use when an automation has to act inside an authenticated session (a social site, YouTube Studio, a hosting or DNS panel, webmail, any SaaS dashboard behind a login). Avoids bot detection because the browser, fingerprint, cookies, and IP all match the user's normal browsing.
license: MIT
---

# Chrome CDP attach: drive the user's real Chrome

Pick this when you need a **logged-in session**. For public scraping or testing a local dev server, use `webapp-testing` (clean Playwright Chromium) instead.

## When to use this skill

| Task | Skill to use |
|---|---|
| Public scraping, public screenshots, testing a local dev app | `webapp-testing` (clean Playwright) |
| Anything behind a login the user already has (social sites, YouTube Studio, hosting and DNS panels, webmail) | **`chrome-cdp` (this skill)** |
| Desktop apps or screens with no web page | `clawdcursor` or the desktop / computer-use tools |

## Where the files are

Everything lives in the **DATA install folder**: the folder that contains `dashboard/bridge_server.py`. Your system prompt lists that path under "Your Own Source Files". Run the commands below from the install folder. Setting the `DATA_HOME` environment variable overrides the install folder.

| What | Path inside the install folder |
|---|---|
| Helper script | `dashboard/chrome_cdp.py` |
| Windows launcher | `chrome_debug_launch.bat` |
| Debug Chrome profile | `chrome-debug-profile/` (created on first launch) |
| Screenshots and DOM dumps | `chrome-cdp-output/` |

## Setup (one time)

**Windows:** run the launcher from the install folder.

```bat
chrome_debug_launch.bat
```

**Mac:** there is no launcher script yet. From the install folder, run:

```bash
open -na "Google Chrome" --args --remote-debugging-port=9222 --user-data-dir="$PWD/chrome-debug-profile" --no-first-run --no-default-browser-check --disable-features=AutomationControlled
```

Both start Google Chrome with the DevTools Protocol on port 9222, using a separate profile so it never conflicts with the user's everyday Chrome. **The user logs in once** inside that window to each site they want automated. Sessions persist in the profile folder, so logging in is a one-time step. Ask the user to do the logging in. Never type their passwords or 2FA codes yourself.

The Windows launcher is idempotent: if port 9222 is already listening, it exits without starting a second Chrome.

**Playwright:** page commands need the Playwright Python package, which DATA does not install by default. If a command reports it missing, install it with `python -m pip install playwright` (use the same Python that runs the helper). No browser download is needed, because the helper attaches to the installed Chrome. The `status` command works without Playwright.

## CLI usage

```bash
# Is debug Chrome running? Which tabs are open?
python dashboard/chrome_cdp.py status

# Full-page screenshot (default output: chrome-cdp-output/shot_<time>.png)
python dashboard/chrome_cdp.py screenshot https://example.com/dashboard [out.png]

# Save the fully rendered HTML to disk
python dashboard/chrome_cdp.py dom https://studio.youtube.com [out.html]

# Run a JS expression and print the result as JSON
python dashboard/chrome_cdp.py eval https://example.com "document.title"

# Open a new tab and leave it open (hand off to the user)
python dashboard/chrome_cdp.py open https://example.com/settings
```

On a Mac, use `python3` if `python` is not on the PATH.

## Python usage (write your own automation)

```python
import sys
sys.path.insert(0, r"<DATA install folder>/dashboard")
from chrome_cdp import attach

with attach() as (browser, ctx, page):
    page.goto("https://example.com/account")
    page.wait_for_load_state("networkidle")
    page.click("text=Edit")          # works because the user is logged in
    page.fill("textarea", "New copy")
    page.click("text=Save")
```

`attach()` is a context manager that yields `(browser, context, page)`. It does NOT close the browser on exit, so the user's debug Chrome stays running. It only closes the tab it opened.

It uses the **first existing context** (`browser.contexts[0]`), which is where the logged-in cookies live. A fresh `new_context()` starts with no cookies.

## Pitfalls

- **Use `127.0.0.1`, not `localhost`,** if you write your own CDP code. Chrome listens on IPv4 only, and on many machines `localhost` resolves to the IPv6 address `::1` first, so the connection is refused even though Chrome is running. The helper already does this.
- **Two Chromes on the same profile cause a lockfile error.** That is why debug Chrome uses `chrome-debug-profile/`, separate from the everyday profile. Recent Chrome versions also refuse remote debugging on the default profile, so the separate profile is required, not optional.
- **Never call `browser.close()`.** It would kill the user's session. Let `attach()` handle cleanup.
- **Sites can still detect automation.** `--disable-features=AutomationControlled` suppresses the most common flag, but strict bot protection may still challenge. If a site keeps challenging, ask the user to do that step by hand.
- **Requires Google Chrome itself,** installed in the usual location. The Playwright bundled Chromium used by `webapp-testing` is separate on purpose.
- **First launch shows a clean Chrome profile.** That is expected. After the user logs in, sessions survive restarts.

## Reference

- Helper: `dashboard/chrome_cdp.py`
- Launcher (Windows): `chrome_debug_launch.bat`
- Profile: `chrome-debug-profile/`
- Port: `9222` (constant `DEBUG_PORT` in `chrome_cdp.py`)
- Output: `chrome-cdp-output/`
