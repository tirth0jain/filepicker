@echo off
setlocal EnableExtensions
title Claude Code setup for FilePicker OCR

rem ================================================================
rem  Installs Claude Code (if missing) and walks the sign-in, so
rem  FilePicker can read delivery notes with Claude Haiku through
rem  the SIGNED-IN CLI - no API key and no key file.
rem
rem  The password is typed ONLY on Anthropic's sign-in page in the
rem  browser. This script asks for the account email for reference,
rem  never for the password, and stores nothing.
rem ================================================================

echo ============================================
echo  Claude Code setup for FilePicker OCR
echo ============================================
echo.
set "EMAIL="
set /p EMAIL=Your Claude account email, for reference only: 
if not defined EMAIL set "EMAIL=(not given)"
echo.
echo Signing in as: %EMAIL%
echo The password is typed ONLY on Anthropic's sign-in page in your browser.
echo This script never sees or stores it.
echo.

rem --- 1. locate or install the CLI ---
where claude >nul 2>nul
if %errorlevel%==0 goto have_cli

echo Claude Code is not installed yet. Installing the native build...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex"
if errorlevel 1 (
    echo Native install failed - trying npm instead...
    where npm >nul 2>nul
    if errorlevel 1 (
        echo npm was not found either. Install Node.js from https://nodejs.org and re-run this script.
        pause
        exit /b 1
    )
    call npm install -g @anthropic-ai/claude-code
)

:have_cli
where claude >nul 2>nul
if not %errorlevel%==0 (
    echo Installed, but "claude" is not on PATH in this console yet.
    echo Open a NEW console and re-run this script to continue.
    pause
    exit /b 1
)
for /f "delims=" %%v in ('claude --version 2^>nul') do set "CLAUDE_VER=%%v"
echo Claude Code found: %CLAUDE_VER%
echo.

rem --- 2. sign in (subscription, not an API key) ---
if exist "%USERPROFILE%\.claude\.credentials.json" goto signed_in

echo Not signed in yet. Starting Claude Code sign-in:
echo   - a browser page opens, or a link is printed
echo   - choose "Claude account with subscription"
echo   - sign in as %EMAIL% and approve the access prompt
echo.
echo Sign-in takes over this console; when the browser step is done,
echo quit Claude Code with /exit to continue this script.
echo.
claude

if not exist "%USERPROFILE%\.claude\.credentials.json" (
    echo.
    echo Sign-in did not complete. Run this script again.
    pause
    exit /b 1
)

:signed_in
echo Signed in - credentials found in %USERPROFILE%\.claude
echo.

rem --- 3. verify a real read works on Haiku ---
echo Verifying Haiku with a one-line read...
claude -p "Reply with just: OK" --model haiku --output-format json > "%TEMP%\claude_check.json" 2>nul
if errorlevel 1 (
    echo The check read FAILED. FilePicker will show the same error until this works.
    type "%TEMP%\claude_check.json" 2>nul
    echo.
    pause
    exit /b 1
)
echo The check read worked - Haiku answered on your subscription.
echo.

echo Done. In FilePicker: right-click the tray icon, then OCR model, then
echo "Claude Haiku (Claude Code)". No key file is needed on this machine.
echo.
pause
