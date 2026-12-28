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
    try:
        from localsettings import app_directory
        yield app_directory() / "FilePicker.trace.log"
    except Exception:
        pass
    try:
        from localsettings import settings_directory
        yield settings_directory() / "FilePicker.trace.log"
    except Exception:
        pass
    import tempfile
    yield Path(tempfile.gettempdir()) / "FilePicker.trace.log"


def _open_target() -> Optional[Path]:
    """Pick a writable target once (rotate/truncate an oversized one)."""
    global _path, _initialised
    for candidate in _candidates():
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            if not _initialised:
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


def trace(message: str) -> None:
    """Append one line to the independent trace log. Never raises."""
    global _path
    try:
        with _lock:
            target = _path if _path is not None else _open_target()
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
                fallback = _open_target()
                if fallback is not None and fallback != target:
                    try:
                        with open(fallback, "a", encoding="utf-8") as fh:
                            fh.write(line)
                            fh.flush()
                    except OSError:
                        pass
    except Exception:
        pass


def trace_path() -> Optional[Path]:
    """The trace file in use (or the first candidate), for the log header."""
    try:
        with _lock:
            target = _path if _path is not None else _open_target()
            return target
    except Exception:
        return None
