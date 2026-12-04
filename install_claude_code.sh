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

# --- 1. locate or install the CLI ---
if ! command -v claude >/dev/null 2>&1; then
    echo "Claude Code is not installed yet. Installing..."
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL https://claude.ai/install.sh | bash
    elif command -v npm >/dev/null 2>&1; then
        npm install -g @anthropic-ai/claude-code
    else
        echo "Neither curl nor npm was found."
        echo "Install Node.js from https://nodejs.org and re-run this script."
        exit 1
    fi
fi

if ! command -v claude >/dev/null 2>&1; then
    echo "Installed, but 'claude' is not on PATH in this console yet."
    echo "Open a NEW terminal and re-run this script to continue."
    exit 1
fi
echo "Claude Code found: $(claude --version 2>/dev/null || echo '?')"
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
    claude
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
if claude -p "Reply with just: OK" --model haiku --output-format json \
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
