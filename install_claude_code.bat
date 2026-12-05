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
rem
rem  Re-run safe: once the CLI is installed (even off-PATH), the
rem  install step is skipped.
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

goto main

rem --- resolve %CLAUDE_EXE%: PATH first, then the installer folders ---
:resolve
set "CLAUDE_EXE="
for /f "delims=" %%p in ('where claude 2^>nul') do if not defined CLAUDE_EXE set "CLAUDE_EXE=%%p"
if defined CLAUDE_EXE goto :eof
if exist "%USERPROFILE%\.local\bin\claude.exe" set "CLAUDE_EXE=%USERPROFILE%\.local\bin\claude.exe"
if defined CLAUDE_EXE goto :eof
if exist "%APPDATA%\npm\claude.cmd" set "CLAUDE_EXE=%APPDATA%\npm\claude.cmd"
if defined CLAUDE_EXE goto :eof
if exist "%LOCALAPPDATA%\Programs\claude\claude.exe" set "CLAUDE_EXE=%LOCALAPPDATA%\Programs\claude\claude.exe"
goto :eof

rem --- how to invoke it: npm's .cmd needs `call`, an exe does not ---
:launch
set "CLAUDE_INVOKER="
if /i "%CLAUDE_EXE:~-4%"==".cmd" set "CLAUDE_INVOKER=call "
goto :eof

:main
call :resolve
if defined CLAUDE_EXE goto have_cli

echo Claude Code is not installed yet. Installing the native build...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex"
call :resolve
if defined CLAUDE_EXE goto have_cli

echo Native install did not produce a claude binary - trying npm instead...
where npm >nul 2>nul
if not %errorlevel%==0 (
    echo npm was not found either. Install Node.js from https://nodejs.org and re-run this script.
    pause
    exit /b 1
)
call npm install -g @anthropic-ai/claude-code
call :resolve
if not defined CLAUDE_EXE (
    echo npm finished but no claude binary was found. Re-run this script in a NEW console.
    pause
    exit /b 1
)

:have_cli
call :launch
echo Claude Code found: %CLAUDE_EXE%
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
%CLAUDE_INVOKER%"%CLAUDE_EXE%"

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
%CLAUDE_INVOKER%"%CLAUDE_EXE%" -p "Reply with just: OK" --model haiku --output-format json > "%TEMP%\claude_check.json" 2>nul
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
