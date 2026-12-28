"""Independent UI/popup trace — survives a broken or cut-off FilePicker.log.

Why this exists
---------------
Two field reports (2026-12-28) ended their ``FilePicker.log`` excerpt at the
exact OCR result line, with no popup line and no watchdog line — and the
0.6.55 log proved the main loop had started.  Whether the main log was cut by
a copy/paste, locked by an editor, or blocked behind a wedged logging handler,
the popup trace must not depend on it.

This module writes a tiny second log (``FilePicker.trace.log`` next to the app,
falling back to ``%LOCALAPPDATA%\\FilePicker`` and the temp dir) with its own
lock and file handle per write, so it cannot be entangled with the ``logging``
module.  Every call is best-effort and never raises.  If the app-dir file cannot
be written (locked / read-only), the next write automatically falls back to the
next candidate.

Usage: ``from trace_log import trace`` then ``trace("popup 1 start: x.pdf")``.
The file is truncated on first use in a process when it exceeds ~1 MB.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Optional

_MAX_BYTES = 1_000_000
_lock = threading.Lock()
_path: Optional[Path] = None
_initialised = False


def _candidates():
    override = os.environ.get("FILEPICKER_TRACE_LOG", "").strip()
    if override:
        yield Path(override).expanduser()
        return
    app_dir = None
    settings_dir = None
    shared = False
    try:
        from localsettings import (app_directory, install_is_shared,
                                   settings_directory)
        app_dir = app_directory()
        settings_dir = settings_directory()
        shared = bool(install_is_shared(app_dir))
    except Exception:
        pass
    # On a SHARED install (everybody runs the exe from one server folder) the
    # trace goes to this person's own %LOCALAPPDATA%\FilePicker first, exactly
    # like FilePicker.log: one trace on the share would interleave every
    # colleague's lines (and `logpush` would upload that shared mixture).
    dirs = []
    if shared and settings_dir is not None:
        dirs.append(settings_dir)
    if app_dir is not None:
        dirs.append(app_dir)
    if settings_dir is not None and settings_dir not in dirs:
        dirs.append(settings_dir)
    for directory in dirs:
        yield directory / "FilePicker.trace.log"
    import tempfile
    yield Path(tempfile.gettempdir()) / "FilePicker.trace.log"


def _open_target(truncate: bool = True) -> Optional[Path]:
    """Pick a writable target once (rotate/truncate an oversized one).

    ``truncate=False`` leaves an oversized file alone — used by ``logpush``
    when a one-shot ``--push-logs`` touches the trace before the app has
    started, so inspecting/uploading the trace can never wipe it.
    """
    global _path, _initialised
    for candidate in _candidates():
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            if not _initialised and truncate:
                try:
                    if candidate.exists() and candidate.stat().st_size > _MAX_BYTES:
                        candidate.write_text("", encoding="utf-8")
                except OSError:
                    pass
            with open(candidate, "a", encoding="utf-8") as fh:
                fh.write("")
            _path = candidate
            _initialised = True
            return candidate
        except OSError:
            continue
    return None


def trace(message: str, truncate_if_big: bool = True) -> None:
    """Append one line to the independent trace log. Never raises."""
    global _path
    try:
        with _lock:
            target = _path if _path is not None \
                else _open_target(truncate_if_big)
            if target is None:
                return
            now = time.time()
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
            line = (f"{stamp},{int(now * 1000) % 1000:03d} "
                    f"[{threading.current_thread().name}] {message}\n")
            try:
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
            except OSError:
                # Target became unwritable (locked / removed): re-pick on the
                # next write, and try the fallback once right now.
                _path = None
                fallback = _open_target(truncate_if_big)
                if fallback is not None and fallback != target:
                    try:
                        with open(fallback, "a", encoding="utf-8") as fh:
                            fh.write(line)
                            fh.flush()
                    except OSError:
                        pass
    except Exception:
        pass


def trace_path(create: bool = True) -> Optional[Path]:
    """The trace file in use, for the log header / logpush.

    ``create=False`` never opens, creates or truncates anything: it returns the
    file in use if this process already initialised the trace, else the first
    existing candidate (or None).  logpush uses that so uploading/merging a
    trace can never disturb the live trace file.
    """
    try:
        with _lock:
            if _path is not None:
                return _path
            if not create:
                for candidate in _candidates():
                    try:
                        if candidate.exists():
                            return candidate
                    except OSError:
                        continue
                return None
            return _open_target()
    except Exception:
        return None
