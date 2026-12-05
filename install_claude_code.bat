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
rem  Re-run safe: the CLI is looked up on PATH and in every folder
rem  the installers use; if you have it somewhere else, the script
rem  ASKS for its path before installing anything.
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

rem --- resolve %CLAUDE_EXE%: PATH, then every folder an installer uses ---
:resolve
set "CLAUDE_EXE="
rem 1. an explicit path always wins - the exe itself, or the folder holding it
if defined FILEPICKER_CLAUDE_PATH (
    if exist "%FILEPICKER_CLAUDE_PATH%\*" (
        if exist "%FILEPICKER_CLAUDE_PATH%\claude.exe" set "CLAUDE_EXE=%FILEPICKER_CLAUDE_PATH%\claude.exe"
        if not defined CLAUDE_EXE if exist "%FILEPICKER_CLAUDE_PATH%\claude.cmd" set "CLAUDE_EXE=%FILEPICKER_CLAUDE_PATH%\claude.cmd"
        if not defined CLAUDE_EXE if exist "%FILEPICKER_CLAUDE_PATH%\claude" set "CLAUDE_EXE=%FILEPICKER_CLAUDE_PATH%\claude"
    ) else (
        if exist "%FILEPICKER_CLAUDE_PATH%" set "CLAUDE_EXE=%FILEPICKER_CLAUDE_PATH%"
    )
)
if defined CLAUDE_EXE goto :eof
rem 2. PATH
for /f "delims=" %%p in ('where claude 2^>nul') do if not defined CLAUDE_EXE set "CLAUDE_EXE=%%p"
if defined CLAUDE_EXE goto :eof
if exist "%USERPROFILE%\.local\bin\claude.exe" set "CLAUDE_EXE=%USERPROFILE%\.local\bin\claude.exe"
if defined CLAUDE_EXE goto :eof
if exist "%APPDATA%\npm\claude.cmd" set "CLAUDE_EXE=%APPDATA%\npm\claude.cmd"
if defined CLAUDE_EXE goto :eof
if exist "%USERPROFILE%\.claude\local\claude.exe" set "CLAUDE_EXE=%USERPROFILE%\.claude\local\claude.exe"
if defined CLAUDE_EXE goto :eof
if exist "%LOCALAPPDATA%\Programs\claude\claude.exe" set "CLAUDE_EXE=%LOCALAPPDATA%\Programs\claude\claude.exe"
if defined CLAUDE_EXE goto :eof
if exist "%LOCALAPPDATA%\Programs\claude-code\claude.exe" set "CLAUDE_EXE=%LOCALAPPDATA%\Programs\claude-code\claude.exe"
if defined CLAUDE_EXE goto :eof
if exist "%LOCALAPPDATA%\AnthropicClaude\claude.exe" set "CLAUDE_EXE=%LOCALAPPDATA%\AnthropicClaude\claude.exe"
if defined CLAUDE_EXE goto :eof
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\claude.exe" set "CLAUDE_EXE=%LOCALAPPDATA%\Microsoft\WinGet\Links\claude.exe"
if defined CLAUDE_EXE goto :eof
rem 3. the copy bundled with the VS Code extension (a VS Code-only user has
rem    the CLI inside the extension, not on PATH)
for /d %%d in ("%USERPROFILE%\.vscode\extensions\anthropic.claude-code-*") do (
    if not defined CLAUDE_EXE if exist "%%d\resources\native\claude.exe" set "CLAUDE_EXE=%%d\resources\native\claude.exe"
    if not defined CLAUDE_EXE if exist "%%d\resources\claude.exe" set "CLAUDE_EXE=%%d\resources\claude.exe"
)
if defined CLAUDE_EXE goto :eof
goto :eof

rem --- how to invoke it: npm's .cmd needs `call`, an exe does not ---
:launch
set "CLAUDE_INVOKER="
if /i "%CLAUDE_EXE:~-4%"==".cmd" set "CLAUDE_INVOKER=call "
goto :eof

:main
call :resolve
if defined CLAUDE_EXE goto have_cli

echo Claude Code was not found on PATH or in the usual folders:
echo   %%USERPROFILE%%\.local\bin, %%APPDATA%%\npm, %%USERPROFILE%%\.claude\local,
echo   %%LOCALAPPDATA%%\Programs, %%LOCALAPPDATA%%\AnthropicClaude, WinGet Links.
echo.
echo If it IS installed somewhere else, type the FULL path to claude.exe
echo or claude.cmd and press Enter. You can also give the FOLDER it sits in.
echo.
echo If you use Claude Code inside VS Code, that extension has its OWN copy of
echo the CLI. Point this script at it when asked, e.g.
echo   %%USERPROFILE%%\.vscode\extensions\anthropic.claude-code-*\resources\native\claude.exe
echo Otherwise press Enter and this script installs the standalone CLI.
echo.
set "GIVEN="
set /p GIVEN=Full path to claude, or Enter to install now: 
if not defined GIVEN goto do_install
set "GIVEN=%GIVEN:"=%"
if "%GIVEN:~-1%"=="\" set "GIVEN=%GIVEN:~0,-1%"
if exist "%GIVEN%\claude.exe" set "GIVEN=%GIVEN%\claude.exe"
if exist "%GIVEN%\claude.cmd" set "GIVEN=%GIVEN%\claude.cmd"
if exist "%GIVEN%" (
    set "CLAUDE_EXE=%GIVEN%"
    echo Using the copy you pointed at: %CLAUDE_EXE%
    goto have_cli
)
echo That path does not exist - installing instead.

:do_install
echo Installing the native build...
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
