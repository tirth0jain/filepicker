"""Single-instance guard for FilePicker — and "bring the popup back" on relaunch.

FilePicker is a hidden tray app: it has no window of its own, so a user who sees
no popup naturally double-clicks ``FilePicker.exe`` again. Without a guard that
started a SECOND full copy on the same machine — a second folder watcher, a
second OCR pool and a second popup queue all handling the same downloads (the
2026-12-28 log had two starts 43 seconds apart, pid 12724 and pid 19400). Two
copies also make "why is there no popup?" impossible to answer from the log:
the file is read once by whichever copy won the race.

This module keeps exactly one live instance per Windows user:

* ``instance.lock`` under the per-user settings folder (see
  :func:`localsettings.settings_directory`) holds the owner's pid + a token. Its
  **mtime is a heartbeat**, written from the Tk main thread (see
  ``FilePickerController._heartbeat_tick``). A live instance keeps it fresh
  even while a popup is open (``wait_window`` still pumps ``after`` ticks).
* A second launch that finds a fresh lock does NOT start a second app. It
  writes a **wake request** (``instance.wake``) and exits; the live copy's UI
  thread sees the request, re-raises its open popup (or says what is queued),
  and logs that it did.
* A second launch that finds a STALE lock (no heartbeat for
  :data:`STALE_SECONDS`) takes over: a UI thread that has not ticked for that
  long is not going to show a popup. The stuck old copy's monitor thread then
  notices it lost ownership and exits the process (``os._exit``), so it cannot
  keep watching/OCR'ing next to the new instance.

Everything here is best-effort: a lock folder that cannot be written simply
disables the guard (the app still runs). The functions are kept free of Tk so
they can be unit-tested without a display.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

from version import VERSION as _VERSION

# How long a heartbeat may be missing before the owner counts as unresponsive.
# The UI thread ticks this every second (see _heartbeat_tick), so a fresh owner
# is never near this limit; a blocked UI thread crosses it quickly enough that
# double-clicking the exe recovers the app.
STALE_SECONDS = 8.0

# Monitor wake-up period (a second launch waits at most this long to be seen).
MONITOR_EVERY = 1.5

# Wake requests older than this are leftovers from an earlier launch, not the
# user asking now; ignore them.
WAKE_MAX_AGE = 15.0

# Set while an in-place update hands over to the relaunched copy: the old
# process must not "retake" the lock it just released (see
# :func:`release_current_process`), or the new copy would think the old one is
# still alive and exit.
_HANDOFF = False

# The process's live SingleInstance (set by main()), so the updater can release
# / reclaim THIS process's lock/token without knowing it.
_CURRENT: Optional["SingleInstance"] = None


def _parse_version(text: str) -> tuple:
    """``0.6.57`` -> (0, 6, 57); unparsable parts count as 0."""
    out = []
    for part in str(text or "").strip().lstrip("vV").split("."):
        digits = ""
        for ch in part:
            if ch.isdigit():
                digits += ch
            else:
                break
        out.append(int(digits) if digits else 0)
    while len(out) < 3:
        out.append(0)
    return tuple(out[:3])


def _pid_alive(pid) -> bool:
    """Best-effort "is *pid* still running?" — used to drop a dead owner's lock.

    Deliberately conservative: when liveness cannot be determined, True is
    returned and the heartbeat decides instead. On Windows ``os.kill(pid, 0)``
    is NOT a probe (it would terminate the process), so OpenProcess is used.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            handle = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                # 5 = access denied (a protected process: it exists);
                # anything else (87 invalid parameter) = no such process.
                return ctypes.get_last_error() == 5
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return int(code.value) == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def set_current(inst: "SingleInstance") -> None:
    global _CURRENT
    _CURRENT = inst


def clear_current(inst: "SingleInstance") -> None:
    global _CURRENT
    if _CURRENT is inst:
        _CURRENT = None


def handoff_pending() -> bool:
    """True while an update has released the lock for the relaunched copy."""
    return bool(_HANDOFF)


def release_current_process(handoff: bool = True) -> bool:
    """Release THIS process's lock (called by the updater before relaunch).

    Keeps the token/ownership bookkeeping of the live :class:`SingleInstance`
    intact, and (with *handoff*) stops its monitor from retaking the lock while
    the relaunched copy starts.
    """
    global _HANDOFF
    if handoff:
        _HANDOFF = True
    inst = _CURRENT
    if inst is not None:
        if not inst.owns():
            return False
        inst.release()
        return True
    path = lock_path()
    data = _read_json(path)
    if data and int(data.get("pid", -1)) == os.getpid():
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    return False


def reclaim_current_lock() -> bool:
    """After a failed update relaunch, take this process's lock back."""
    global _HANDOFF
    _HANDOFF = False
    inst = _CURRENT
    if inst is None:
        return False
    _write_json(inst.path, {
        "pid": inst.pid, "started": time.time(), "token": inst.token,
        "version": _VERSION})
    return inst.owns()


def lock_path() -> Path:
    """Where the instance lock lives (env override for tests / portability)."""
    override = os.environ.get("FILEPICKER_INSTANCE_LOCK", "").strip()
    if override:
        return Path(override).expanduser()
    try:
        from localsettings import settings_directory
        return settings_directory() / "instance.lock"
    except Exception:
        return Path.home() / ".config" / "filepicker" / "instance.lock"


def wake_path() -> Path:
    """Where a second launch leaves its "show me the popup" request."""
    override = os.environ.get("FILEPICKER_INSTANCE_WAKE", "").strip()
    if override:
        return Path(override).expanduser()
    return lock_path().with_name("instance.wake")


def handoff_path() -> Path:
    """Where a taken-over copy leaves its pending popup files."""
    override = os.environ.get("FILEPICKER_INSTANCE_HANDOFF", "").strip()
    if override:
        return Path(override).expanduser()
    return lock_path().with_name("instance.handoff")


def write_handoff(paths, max_age: float = 300.0) -> bool:
    """Record files the old copy was still holding, for the new copy to show.

    A takeover happens when the old UI thread is wedged (heartbeat stale), and
    the file it was about to show is still sitting in the watch folder. The
    new instance's watcher only reacts to NEW events, so without this handoff
    that file would stay unshown. Only files that still exist are written.
    """
    existing = []
    for p in paths or []:
        try:
            path = Path(p)
            if path.exists():
                existing.append(str(path))
        except Exception:
            continue
    if not existing:
        return False
    return _write_json(handoff_path(), {"at": time.time(), "paths": existing})


def take_handoff(wait: float = 0.0) -> list:
    """Read the old copy's pending files, waiting up to *wait* s for them.

    The old process notices the takeover in its monitor thread (up to
    :data:`MONITOR_EVERY` seconds) and writes the handoff just before exiting,
    so a new instance that knows it took over waits briefly. Entries older
    than 5 minutes are ignored (a leftover from an unrelated crash).
    """
    path = handoff_path()
    deadline = time.monotonic() + max(0.0, float(wait))
    while True:
        if path.exists():
            data = _read_json(path)
            age = _age_of(path)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            if not data or age is None or age > 300.0:
                return []
            out = []
            for item in data.get("paths") or []:
                try:
                    p = Path(str(item))
                    if p.exists():
                        out.append(p)
                except Exception:
                    continue
            return out
        if time.monotonic() >= deadline:
            return []
        time.sleep(0.1)


def _read_json(path: Path) -> Optional[dict]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict) -> bool:
    """Atomically write *data* (temp file + replace). Never raises."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _age_of(path: Path, now: Optional[float] = None) -> Optional[float]:
    """Seconds since *path*'s mtime (the heartbeat), or None when it is gone."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return max(0.0, (time.time() if now is None else now) - mtime)


class SingleInstance:
    """One FilePicker per user: acquire, heartbeat, wake, monitor, release."""

    def __init__(self, path: Optional[Path] = None,
                 wake: Optional[Path] = None,
                 stale_seconds: float = STALE_SECONDS) -> None:
        self.path = Path(path) if path is not None else lock_path()
        self.wake = Path(wake) if wake is not None else wake_path()
        self.stale_seconds = float(stale_seconds)
        self.pid = os.getpid()
        self.token = f"{self.pid}-{time.time_ns()}"
        self._last_beat = 0.0
        self._stop = threading.Event()
        self._monitor: Optional[threading.Thread] = None

    # -- ownership --------------------------------------------------------
    def _owner(self) -> Tuple[Optional[dict], Optional[float]]:
        data = _read_json(self.path)
        return data, _age_of(self.path)

    def owns(self) -> bool:
        """True when the lock still names THIS process's token."""
        data, _age = self._owner()
        return bool(data) and data.get("token") == self.token

    def acquire(self) -> Tuple[bool, Optional[dict], Optional[float]]:
        """Try to become the live instance.

        Returns ``(acquired, previous_owner, age_seconds)``. When another live
        process owns a fresh heartbeat, ``acquired`` is False and
        ``previous_owner``/``age_seconds`` describe it (for the log and for
        sending a wake request). When the previous heartbeat is stale (or there
        is no lock), this process takes ownership and ``previous_owner`` is the
        stale one, if any.

        A **newer build launched while an older one is still running takes
        over**: people update FilePicker by extracting the new release into a
        new folder and launching it. If the lock belongs to an OLDER version
        (or to a pre-version build such as 0.6.55), the old copy must not keep
        the new one from starting — the old process's monitor hands its pending
        files over and exits. A same-version or newer copy is left running and
        woken instead.
        """
        now = time.time()
        previous, age = self._owner()
        if previous is not None and age is not None \
                and age <= self.stale_seconds:
            # A fresh heartbeat from a process that no longer exists (crash,
            # Task Manager, a hard kill) is not a live instance: take over at
            # once instead of making the user wait out the stale timeout.
            if _pid_alive(previous.get("pid", 0)):
                owner_version = str(previous.get("version") or "")
                # No version field = written by 0.6.55 or earlier -> older.
                if owner_version and _parse_version(owner_version) \
                        >= _parse_version(_VERSION):
                    return False, previous, age
                # Else: an older release is holding the lock -> take over below.
        payload = {"pid": self.pid, "started": now, "token": self.token,
                   "version": _VERSION}
        if not _write_json(self.path, payload):
            # Cannot write the lock folder (read-only install, odd permissions):
            # run unguarded rather than refusing to start.
            return True, previous, age
        back, _ = self._owner()
        if back is not None and back.get("token") == self.token:
            self._last_beat = now
            return True, previous, age
        # Lost a simultaneous-launch race: someone else wrote after us.
        return False, back, age

    def heartbeat(self, force: bool = False) -> bool:
        """Refresh the lock mtime from the UI thread (throttled to ~1s)."""
        now = time.monotonic()
        if not force and (now - self._last_beat) < 0.9:
            return self.owns()
        data, _age = self._owner()
        if not data or data.get("token") != self.token:
            return False
        try:
            os.utime(self.path, None)
            self._last_beat = now
            return True
        except OSError:
            return False

    def release(self) -> None:
        """Remove the lock when we still own it (called on normal exit)."""
        try:
            data, _age = self._owner()
            if data and data.get("token") == self.token:
                self.path.unlink(missing_ok=True)
        except OSError:
            pass

    # -- wake request -----------------------------------------------------
    def request_wake(self) -> bool:
        """Ask the live instance to bring its popup to the front."""
        return _write_json(self.wake, {"at": time.time(), "from": self.pid})

    def take_wake(self) -> Optional[float]:
        """Consume a wake request; return its age in seconds (None if none)."""
        try:
            age = _age_of(self.wake)
            if age is None:
                return None
            self.wake.unlink(missing_ok=True)
            return age
        except OSError:
            return None

    # -- monitor ----------------------------------------------------------
    def start_monitor(self, on_lost: Callable[[Optional[dict]], None]) -> None:
        """Watch for another launch taking over; call *on_lost* when it does.

        Runs in a daemon thread so it keeps working even when the UI thread is
        wedged — that is exactly when the new launch takes over and the old
        process must let go.
        """
        def loop() -> None:
            while not self._stop.wait(MONITOR_EVERY):
                try:
                    data, _age = self._owner()
                    if data is None:
                        # Lock vanished (cleaned by hand/temp sweep): retake it
                        # so a second live process cannot slip in unnoticed.
                        # EXCEPT during an update handoff: the relaunched copy
                        # is about to take the lock, and fighting it there
                        # would make the new copy think we are still alive.
                        if _HANDOFF:
                            continue
                        _write_json(self.path, {
                            "pid": self.pid,
                            "started": time.time(),
                            "token": self.token,
                            "version": _VERSION,
                        })
                        continue
                    if data.get("token") != self.token:
                        on_lost(data)
                        return
                except Exception:
                    continue

        self._monitor = threading.Thread(
            target=loop, name="filepicker-instance-monitor", daemon=True)
        self._monitor.start()

    def stop_monitor(self) -> None:
        self._stop.set()
