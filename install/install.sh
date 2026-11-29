#!/usr/bin/env bash
# DATA - macOS / Linux / ChromeOS installer
# Checks Python, installs optional deps, creates the start_data.sh launcher.
set -e
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OFFLINE=0
case "${1:-}" in
    --offline) OFFLINE=1 ;;
    '') ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
esac

echo ""
echo "  D.A.T.A: Dashboard for Agentic Thought and Action"
echo "  macOS / Linux / ChromeOS installer"
echo ""

# 1. Find Python 3.10+
PYTHON=""
for cmd in "$ROOT/runtime/python/bin/python3" python3 python; do
    if command -v "$cmd" >/dev/null 2>&1; then
        if "$cmd" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
            PYTHON="$cmd"; break
        fi
    fi
done
if [ -z "$PYTHON" ]; then
    echo "  [X] Python 3.10+ not found."
    echo "      Debian/Ubuntu/ChromeOS: sudo apt install python3 python3-pip"
    echo "      macOS:                  brew install python3"
    exit 1
fi
echo "  [OK] $("$PYTHON" --version) found ($PYTHON)"

if [ "$OFFLINE" = 0 ]; then
# 2. Optional: psutil for the system-vitals panel
if "$PYTHON" -c 'import psutil' 2>/dev/null; then
    echo "  [OK] psutil already installed"
else
    echo "  [..] Installing psutil (system vitals - optional but recommended)..."
    if "$PYTHON" -m pip install --quiet --user psutil 2>/dev/null || \
       "$PYTHON" -m pip install --quiet --user --break-system-packages psutil 2>/dev/null; then
        echo "  [OK] psutil installed"
    else
        echo "  [!!] psutil install failed - vitals will read zero. Continuing."
    fi
fi

# 2b. Optional: pyautogui + pillow for screen control (click/type/scroll).
#     Without these, DATA can still screenshot but cannot move the mouse or type.
if "$PYTHON" -c 'import pyautogui' 2>/dev/null; then
    echo "  [OK] pyautogui already installed (screen control ready)"
else
    echo "  [..] Installing pyautogui + pillow (screen control - optional)..."
    if "$PYTHON" -m pip install --quiet --user pyautogui pillow 2>/dev/null || \
       "$PYTHON" -m pip install --quiet --user --break-system-packages pyautogui pillow 2>/dev/null; then
        echo "  [OK] screen control ready"
    else
        echo "  [!!] pyautogui install failed - screen control stays off. Re-run later: pip install pyautogui pillow"
    fi
fi

# 2c. Optional: clawdcursor - the desktop-takeover MCP server (last-mile GUI
#     automation for the CLI brain). Registered in .mcp.json (seeded below) but
#     stays DISARMED until you flip the switch in Settings > UPGRADES > Desktop
#     Takeover. Installed globally via npm; needs Node.js. Skipped cleanly if npm
#     is absent - DATA runs fine without it and you can install it later.
if command -v npm >/dev/null 2>&1; then
    if npm ls -g clawdcursor >/dev/null 2>&1; then
        echo "  [OK] clawdcursor already installed (desktop takeover available - arm it in Settings)"
    else
        echo "  [..] Installing clawdcursor (desktop-takeover MCP server - optional)..."
        if npm install -g clawdcursor >/dev/null 2>&1; then
            echo "  [OK] clawdcursor installed (stays disarmed until you flip the switch in Settings)"
        else
            echo "  [!!] clawdcursor install failed - desktop takeover stays off. Re-run later: npm install -g clawdcursor"
        fi
    fi
else
    echo "  [--] npm not found - skipping clawdcursor (desktop takeover). Install Node.js then: npm install -g clawdcursor"
fi
else
    echo "  [OK] Offline setup: using bundled dependencies. Optional integrations can be installed later."
fi

# 3. Check for an AI provider CLI
FOUND=""
for p in claude codex agy grok ollama; do
    command -v "$p" >/dev/null 2>&1 && FOUND="$FOUND $p"
done
# The Antigravity CLI (DATA's Gemini brain) installs to ~/.local/bin.
case "$FOUND" in *agy*) ;; *) [ -x "$HOME/.local/bin/agy" ] && FOUND="$FOUND agy" ;; esac
# Grok Build's installer puts grok in ~/.grok/bin, which reaches PATH only in a
# new shell.
case "$FOUND" in *grok*) ;; *) [ -x "${GROK_HOME:-$HOME/.grok}/bin/grok" ] && FOUND="$FOUND grok" ;; esac
if [ -n "$FOUND" ]; then
    echo "  [OK] AI provider(s) found:$FOUND"
else
    echo "  [!!] No AI provider CLI found (claude / codex / agy / grok / ollama)."
    echo "      The dashboard will load, but chat needs one. Recommended:"
    echo "      https://docs.claude.com/en/docs/claude-code"
    echo "      NOTE: install the Claude Code COMMAND-LINE tool, not the"
    echo "      Claude Desktop app. The CLI installs via npm, which needs"
    echo "      Node.js first: https://nodejs.org (LTS). Then run:"
    echo "        npm install -g @anthropic-ai/claude-code"
    echo "      After installing, run 'claude' in a terminal and type"
    echo "      '/login' once to sign in (DATA can't show the login"
    echo "      prompt itself; if chat says 'run /login', that's why)."
    echo "      Verify with 'claude --version'."
fi

# 4. Seed .env from the example if missing
if [ ! -f "$ROOT/.env" ]; then
    cp "$ROOT/.env.example" "$ROOT/.env"
    echo "  [OK] Created .env (edit it to set weather coords, port, etc.)"
fi

# 4a. Seed .mcp.json from the example if missing. This registers the bundled
#     MCP servers (clawdcursor - desktop takeover) with the CLI brain. The file
#     is local-only (gitignored) so your own edits never travel; the .example is
#     the shipped default. clawdcursor stays disarmed until you flip the switch.
if [ ! -f "$ROOT/.mcp.json" ] && [ -f "$ROOT/.mcp.json.example" ]; then
    cp "$ROOT/.mcp.json.example" "$ROOT/.mcp.json"
    echo "  [OK] Created .mcp.json (registers clawdcursor - stays disarmed until armed in Settings)"
fi

# 4b. Install the bundled DATA-core skills (idempotent; never clobbers your own copies)
if [ -f "$ROOT/dashboard/install_skills.py" ]; then
    echo "  [..] Installing bundled DATA-core skills..."
    if "$PYTHON" "$ROOT/dashboard/install_skills.py" >/dev/null 2>&1; then
        echo "  [OK] DATA-core skills installed"
    else
        echo "  [!!] Skill install hit an issue - DATA still runs. Re-run later: python dashboard/install_skills.py"
    fi
fi

# 5. Write the launcher
cp "$ROOT/install/start_data.sh" "$ROOT/start_data.sh"
chmod +x "$ROOT/start_data.sh"
echo "  [OK] Launcher written: start_data.sh"

# 6. App-menu launcher with the DATA icon (Linux / ChromeOS)
if [ "$(uname -s)" = "Linux" ]; then
    mkdir -p "$HOME/.local/share/applications"
    cat > "$HOME/.local/share/applications/data-dashboard.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=DATA
Comment=Dashboard for Agentic Thought and Action
Exec=$ROOT/start_data.sh
Icon=$ROOT/dashboard/assets/icon-256.png
Terminal=false
Categories=Utility;Development;
DESK
    echo "  [OK] App launcher installed - find DATA in your application menu"
fi

echo ""
echo "  Done. Run ./start_data.sh to launch DATA."
echo "  Dashboard: http://localhost:7777"
echo ""
