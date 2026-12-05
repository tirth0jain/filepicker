#!/usr/bin/env bash
# ================================================================
#  Installs Claude Code (if missing) and walks the sign-in, so
#  FilePicker can read delivery notes with Claude Haiku through
#  the SIGNED-IN CLI - no API key and no key file.
#
#  The password is typed ONLY on Anthropic's sign-in page in the
#  browser. This script asks for the account email for reference,
#  never for the password, and stores nothing.
#
#  Re-run safe: the CLI is looked up on PATH and in every folder
#  the installers use; if you have it somewhere else, the script
#  ASKS for its path before installing anything.
#
#  Usage:  ./install_claude_code.sh
# ================================================================
set -u

echo "============================================"
echo " Claude Code setup for FilePicker OCR"
echo "============================================"
echo
read -r -p "Your Claude account email, for reference only: " EMAIL
EMAIL="${EMAIL:-(not given)}"
echo
echo "Signing in as: $EMAIL"
echo "The password is typed ONLY on Anthropic's sign-in page in your browser."
echo "This script never sees or stores it."
echo

# --- resolve the CLI: PATH, then every folder an installer uses ---
find_claude() {
    # 1. an explicit path always wins (file OR the folder holding it)
    for env_key in FILEPICKER_CLAUDE_PATH CLAUDE_CLI_PATH CLAUDE_PATH; do
        eval "given=\${$env_key:-}"
        [ -n "$given" ] || continue
        if [ -d "$given" ]; then
            for leaf in claude claude.exe; do
                if [ -x "$given/$leaf" ]; then echo "$given/$leaf"; return 0; fi
            done
        elif [ -x "$given" ]; then
            echo "$given"
            return 0
        fi
    done
    # 2. PATH
    if command -v claude >/dev/null 2>&1; then
        command -v claude
        return 0
    fi
    for p in "$HOME/.local/bin/claude" "$HOME/.local/bin/claude.exe" \
             "$HOME/.claude/local/claude" "$HOME/.claude/local/claude.exe" \
             "/usr/local/bin/claude" \
             "$HOME/.npm-global/bin/claude" \
             "$HOME/AppData/Roaming/npm/claude.cmd"; do
        if [ -x "$p" ]; then
            echo "$p"
            return 0
        fi
    done
    return 1
}

CLAUDE_EXE="$(find_claude || true)"
if [ -z "$CLAUDE_EXE" ]; then
    echo "Claude Code was not found on PATH or in the usual folders:"
    echo "  ~/.local/bin, ~/.claude/local, /usr/local/bin, the npm bin."
    echo
    echo "If it IS installed somewhere else, type the FULL path to the claude"
    echo "binary now and press Enter. If you only use Claude Code inside VS"
    echo "Code, the command-line CLI still needs installing - press Enter."
    echo
    read -r -p "Full path to claude, or Enter to install now: " GIVEN
    if [ -n "${GIVEN:-}" ]; then
        if [ -d "$GIVEN" ] && [ -x "$GIVEN/claude" ]; then
            GIVEN="$GIVEN/claude"
        fi
        if [ -x "$GIVEN" ]; then
            CLAUDE_EXE="$GIVEN"
            echo "Using the copy you pointed at: $CLAUDE_EXE"
        fi
    fi
fi

if [ -z "$CLAUDE_EXE" ]; then
    echo "Installing the native build..."
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL https://claude.ai/install.sh | bash
    elif command -v npm >/dev/null 2>&1; then
        npm install -g @anthropic-ai/claude-code
    else
        echo "Neither curl nor npm was found."
        echo "Install Node.js from https://nodejs.org and re-run this script."
        exit 1
    fi
    CLAUDE_EXE="$(find_claude || true)"
fi

if [ -z "$CLAUDE_EXE" ]; then
    echo "Install finished but no claude binary was found."
    echo "Open a NEW terminal and re-run this script."
    exit 1
fi
echo "Claude Code found: $CLAUDE_EXE"
echo

# --- 2. sign in (subscription, not an API key) ---
# macOS note: signed-in tokens can live in the Keychain rather than this
# file; there the file check just means the sign-in step runs once more and
# exits immediately because the CLI is already authenticated.
CREDS="$HOME/.claude/.credentials.json"
if [ ! -f "$CREDS" ]; then
    echo "Not signed in yet. Starting Claude Code sign-in:"
    echo "  - a browser page opens, or a link is printed"
    echo "  - choose \"Claude account with subscription\""
    echo "  - sign in as $EMAIL and approve the access prompt"
    echo
    echo "Sign-in takes over this console; quit Claude Code with /exit to"
    echo "continue this script."
    echo
    "$CLAUDE_EXE"
    if [ ! -f "$CREDS" ]; then
        echo
        echo "Sign-in did not complete. Run this script again."
        exit 1
    fi
fi
echo "Signed in - credentials found in $CREDS"
echo

# --- 3. verify a real read works on Haiku ---
echo "Verifying Haiku with a one-line read..."
if "$CLAUDE_EXE" -p "Reply with just: OK" --model haiku --output-format json \
        >/tmp/claude_check.json 2>&1; then
    echo "The check read worked - Haiku answered on your subscription."
else
    echo "The check read FAILED. FilePicker will show the same error until"
    echo "this works. Output:"
    cat /tmp/claude_check.json 2>/dev/null
    echo
    exit 1
fi

echo
echo "Done. In FilePicker: right-click the tray icon > OCR model >"
echo "\"Claude Haiku (Claude Code)\". No key file is needed on this machine."
