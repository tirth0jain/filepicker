"""Remember files the user Skipped, so a startup scan does not re-pop them.

A Skip deliberately leaves the download in the watch folder (the scanner often
re-uses a name such as ``dc.pdf`` for the next document), and since 0.6.54
FilePicker also looks at startup for recent files that landed while it was not
running or were left unhandled. The same untouched file the user already said
"skip" to must NOT pop up again on every restart — while a NEW document written
at the same path MUST (the scanner regularly re-uses names).

The identity is ``(size, mtime_ns)``: identical file -> still skipped; new
content at the same path -> a new document, so it pops up. Entries live in
``%LOCALAPPDATA%\\FilePicker\\skipped.json`` (per user, like the other local
state) and are pruned when the file disappears or changes.

Everything is best-effort: an unwritable store simply forgets (the worst case
is one skipped file popping up again after a restart).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

# Prune entries older than a week; the scan itself only looks at the last 24 h.
MAX_AGE_SECONDS = 7 * 24 * 3600.0
MAX_ENTRIES = 500


def store_path() -> Path:
    override = os.environ.get("FILEPICKER_SKIP_MEMORY", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        from localsettings import settings_directory
        return settings_directory() / "skipped.json"
    except Exception:
        return Path.home() / ".config" / "filepicker" / "skipped.json"


def _key(path) -> str:
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except Exception:
        return os.path.normcase(str(path))


def _identity(path) -> Optional[list]:
    """``[size, mtime_ns]`` of the document at *path*, or None when gone."""
    try:
        st = Path(path).stat()
        return [int(st.st_size), int(st.st_mtime_ns)]
    except OSError:
        return None


def _load() -> dict:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    try:
        path = store_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _prune(data: dict) -> dict:
    """Drop entries whose file is gone, changed, or is too old to matter."""
    now = time.time()
    out: dict = {}
    for key, entry in data.items():
        if not isinstance(entry, dict):
            continue
        try:
            ident = entry.get("ident")
            at = float(entry.get("at", 0.0))
        except (TypeError, ValueError):
            continue
        if now - at > MAX_AGE_SECONDS:
            continue
        path = Path(key)
        if _identity(path) != ident:
            continue
        out[key] = {"ident": ident, "at": at}
    if len(out) > MAX_ENTRIES:
        out = dict(sorted(out.items(),
                          key=lambda kv: kv[1]["at"], reverse=True)[:MAX_ENTRIES])
    return out


def remember(path) -> bool:
    """Remember that the user Skipped the document currently at *path*."""
    ident = _identity(path)
    if ident is None:
        return False
    data = _prune(_load())
    data[_key(path)] = {"ident": ident, "at": time.time()}
    _save(data)
    return True


def is_skipped(path) -> bool:
    """True when the document currently at *path* is one the user Skipped."""
    entry = _prune(_load()).get(_key(path))
    return bool(entry and entry.get("ident") == _identity(path))


def forget(path) -> None:
    """Drop the note for *path* (the document was saved/replaced/removed)."""
    data = _load()
    if data.pop(_key(path), None) is not None:
        _save(data)
