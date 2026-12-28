"""Folder watcher for FilePicker.

Uses ``watchdog`` to monitor the configured download folder. Temporary files
(``.crdownload``, ``.part``, ``.tmp``) and hidden files are ignored. When a
file appears or changes we wait for it to stabilise: the size stops growing and
the file is no longer locked by another process (the browser has finished
writing). Only then is the file handed off to the callback.

Completed files are queued so several simultaneous downloads are handled one at
a time.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

# Extensions that browsers/other tools use while still writing a file.
_TEMP_SUFFIXES = (".crdownload", ".part", ".tmp", ".download", ".opdownload", ".partial")
# The default size to assume a file has when only metadata is available.
_DEFAULT_SIZE = 0
# Seconds to require a stable size before declaring a file "done" — i.e. how
# long the popup waits after the scan/download stops growing. It was 3.0s,
# which the user felt as "the popup takes ages to appear"; 1.0s is still
# longer than the pause between write bursts of a real transfer while making
# the popup appear about two seconds sooner. The LOCK check below is the
# primary guard for a browser that is still downloading (it holds the file
# open), and `popup_delay_seconds` in config.json tunes this per machine.
_STABLE_WINDOW = 1.0
# Retry back-off for files that are still locked.
_LOCK_RETRY_DELAY = 0.1
# How long to wait for a file that vanished (a create event racing a move, a
# scanner rewriting via delete+create) before giving up on it. A missing file
# used to keep wait_until_stable() spinning for the whole 6 minutes and then
# log "never stabilised" for a path that no longer existed.
_MISSING_GRACE = 5.0
# How long a 0-byte file may sit unlocked before it is handed off anyway.
# Scanners create an empty placeholder and fill it a moment later; handing the
# placeholder off immediately opened a popup that said "Cannot open empty
# file" and then read the same document fine ten seconds later (user log).
_EMPTY_HANDOFF_S = 30.0


def is_temp_name(name: str) -> bool:
    """Return True if ``name`` looks like an in-progress or hidden file."""
    lowered = name.lower()
    if lowered.startswith("."):          # hidden files (macOS zip artefacts, etc.)
        return True
    return lowered.endswith(_TEMP_SUFFIXES)


def _is_locked(path: Path) -> bool:
    """Try to open the file for exclusive write access to test the lock.

    On Windows, opening with ``a+b`` raises PermissionError while another
    process still holds a write lock on the file.
    """
    try:
        with open(path, "a+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        # Missing mid-check or some other OS error -> treat as not ready.
        return True


def file_is_locked(path) -> bool:
    """Public wrapper around the lock probe (used by the startup scan)."""
    return _is_locked(Path(path))


def _file_identity(path: Path):
    """``(size, mtime_ns)`` of the document at *path*, or None when it is gone.

    Used to tell whether the document at a path is still the one that was
    handed off: a Skip leaves the old file in the watch folder, and the next
    scan re-uses the same name (``dc.pdf`` / ``des.pdf``), so ``forget()``
    compares this to what was queued and immediately re-queues a new document
    that was written while the popup was open.
    """
    try:
        st = path.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _path_key(path) -> str:
    """A stable key for a path — case- and separator-insensitive on Windows.

    ``DESCX.pdf`` and ``desxc.pdf`` are the SAME file on Windows, and the
    user's log shows both spellings for one drop. Keying the hand-off memory
    by the raw string let a case-differing re-drop look like a new document
    (and conversely, an event in the other case could swallow it).
    """
    try:
        return os.path.normcase(str(path))
    except Exception:
        return str(path)


class _StableTracker:
    """Tracks size/size-time per path so we only fire once a file settles."""

    def __init__(self, stable_window: float = _STABLE_WINDOW) -> None:
        self._stable_window = stable_window
        self._sizes: dict = {}      # path -> (size, last_change_time)
        self._lock = threading.Lock()

    def is_stable(self, path: Path, size: int) -> bool:
        """Return True when ``size`` has been unchanged for the stable window."""
        key = _path_key(path)
        now = time.monotonic()
        with self._lock:
            prev = self._sizes.get(key)
            if prev is None or prev[0] != size:
                self._sizes[key] = (size, now)
                return False
            return (now - prev[1]) >= self._stable_window


class WatcherHandler(FileSystemEventHandler):
    """watchdog handler that debounces completion of downloaded files."""

    def __init__(
        self,
        on_completed: Callable[[Path], None],
        handle_dirs: bool = False,
    ) -> None:
        super().__init__()
        self.on_completed = on_completed
        self.handle_dirs = handle_dirs
        self._tracker = _StableTracker()
        # path -> (time last seen, document identity). Events for the SAME
        # document within the TTL are debounced (modified-event storms, a slow
        # download). The TTL really expires now: the old code only consulted it
        # once the map exceeded 500 entries, so an entry for a file left in the
        # folder after Skip lived forever.
        self._recently_handled: Dict[str, tuple] = {}
        # Paths that were already handed off to the popup queue, mapped to the
        # identity that was handed off. A file is handed off at most once per
        # download: without this, a file that keeps growing past the 60s
        # dedupe TTL (huge/slow transfer) would be debounced again and pop up
        # a SECOND (partial) popup. A *new* document at the same path is let
        # through by forget(), called when the user Skips (the file stays in
        # the folder) but the next scan re-uses its name, or after the app
        # saved and removed the previous document.
        self._handed_off: Dict[str, object] = {}
        self._handled_lock = threading.Lock()
        self._handled_ttl = 60.0

    # -- watchdog overrides --------------------------------------------
    def on_created(self, event) -> None:
        self._maybe_queue(event)

    def on_modified(self, event) -> None:
        self._maybe_queue(event)

    def on_moved(self, event) -> None:
        # A file finished downloading often lands first as a .crdownload then
        # gets renamed to its final name. Handle the destination.
        if event.is_directory:
            return
        self._maybe_queue_path(Path(event.dest_path))

    def on_deleted(self, event) -> None:
        # A file was removed (e.g. organised away or deleted by Skip All).
        # Forget it so a later download with the same name is detected again.
        key = _path_key(event.src_path)
        with self._handled_lock:
            self._recently_handled.pop(key, None)
            self._handed_off.pop(key, None)

    def mark_handed_off(self, path: Path) -> bool:
        """Record that *path* was handed off to the popup queue.

        Returns False when it was already handed off (the caller then skips
        enqueuing again), so several debounce workers finishing for the same
        document only ever produce one popup.
        """
        key = _path_key(path)
        with self._handled_lock:
            if key in self._handed_off:
                return False
            self._handed_off[key] = _file_identity(path)
            return True

    def forget(self, path: Path) -> None:
        """Forget a path that was handed off, so a NEW document there pops up.

        Called when the user Skips a popup (the file is deliberately left in
        the watch folder, so no delete event ever clears the path) and after
        the app saved and removed the original. If a different document is
        already sitting at the path when the Skip happens (the scanner
        re-wrote it while the popup was open), it is queued right away —
        otherwise its events were swallowed and its popup would never open.
        """
        key = _path_key(path)
        current = _file_identity(path)
        with self._handled_lock:
            old = self._handed_off.get(key)
            self._handed_off.pop(key, None)
            self._recently_handled.pop(key, None)
        if current is not None and old is not None and current != old:
            # A new document was written while the previous one was on screen.
            try:
                self.on_completed(path)
            except Exception as exc:
                print(f"[watcher] re-queue error for {path.name}: {exc}")

    def _maybe_queue(self, event) -> None:
        if event.is_directory and not self.handle_dirs:
            return
        self._maybe_queue_path(Path(event.src_path))

    def _maybe_queue_path(self, path: Path) -> None:
        name = path.name
        if not name or is_temp_name(name) or path.is_dir():
            return

        # Only hand a file off once; remember it so modified events don't
        # re-trigger after it's moved out of the watch folder. Prune stale
        # entries so the map never grows unbounded.
        key = _path_key(path)
        now = time.monotonic()
        ident = _file_identity(path)
        with self._handled_lock:
            if len(self._recently_handled) > 500:
                self._recently_handled = {
                    k: v for k, v in self._recently_handled.items()
                    if now - v[0] <= self._handled_ttl}
            if len(self._handed_off) > 500:
                for k in list(self._handed_off):
                    try:
                        if not Path(k).exists():
                            del self._handed_off[k]
                    except OSError:
                        del self._handed_off[k]
            recent = self._recently_handled.get(key)
            if recent is not None:
                when, old_ident = recent
                # Same document, seen moments ago -> debounce. The old code
                # kept the entry forever (the TTL was only consulted once the
                # map exceeded 500 entries), so a file left in the folder by
                # Skip blocked every later scan that re-used its name.
                if old_ident == ident and now - when <= self._handled_ttl:
                    return
            self._recently_handled[key] = (now, ident)

        self.on_completed(path)


def wait_until_stable(
    path: Path,
    on_completed: Callable[[Path], None],
    stable_window: float = _STABLE_WINDOW,
    max_attempts: int = 3600,
) -> None:
    """Block until ``path`` is no longer growing and is not locked.

    Runs in its own worker thread. Calls ``on_completed`` once the file is
    ready, or logs a warning if it never settles in time (0.1s between checks
    → 3600 attempts = 6 minutes of *continuous* activity before forcing a
    hand-off, so a multi-GB copy over a slow connection — which can write for
    minutes on end — is never handed off mid-write; only a file that truly
    never stops growing (e.g. a streaming log dropped into the folder) is
    handed off anyway).
    """
    last_size = _DEFAULT_SIZE
    stable_since: Optional[float] = None
    attempts = 0
    missing_since: Optional[float] = None
    empty_since: Optional[float] = None

    while attempts < max_attempts:
        if not path.exists():
            # The file vanished (removed by the scanner/antivirus, a create
            # racing a move). Wait briefly for a delete+recreate, then drop it
            # instead of spinning for six minutes and handing a missing path
            # to settled() (which then queued nothing and no popup opened).
            if missing_since is None:
                missing_since = time.monotonic()
            elif time.monotonic() - missing_since >= _MISSING_GRACE:
                print(f"[watcher] {path.name} disappeared before it settled; "
                      f"ignoring.")
                return
            attempts += 1
            time.sleep(_LOCK_RETRY_DELAY)
            continue
        missing_since = None

        try:
            size = path.stat().st_size
        except OSError:
            size = _DEFAULT_SIZE

        locked = _is_locked(path)

        # A 0-byte file is not ready: scanners write an empty placeholder and
        # fill it moments later. Handing the placeholder off opened a popup
        # that could only say "Cannot open empty file", then the same document
        # was read fine a few seconds later. Wait for content; an empty file
        # that stays empty is handed off anyway after _EMPTY_HANDOFF_S.
        if size == 0:
            if not locked:
                if empty_since is None:
                    empty_since = time.monotonic()
                elif time.monotonic() - empty_since >= _EMPTY_HANDOFF_S:
                    print(f"[watcher] {path.name} is still empty after "
                          f"{_EMPTY_HANDOFF_S:.0f}s; handing off anyway.")
                    on_completed(path)
                    return
            else:
                empty_since = None
            stable_since = None
            last_size = size
            attempts += 1
            time.sleep(_LOCK_RETRY_DELAY)
            continue
        empty_since = None

        if not locked and size == last_size:
            if stable_since is None:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= stable_window:
                on_completed(path)
                return
        else:
            stable_since = None
            last_size = size

        attempts += 1
        time.sleep(_LOCK_RETRY_DELAY)

    print(f"[watcher] {path.name} never stabilised after {max_attempts} checks; "
          f"handing off anyway.")
    on_completed(path)


class DownloadWatcher:
    """High-level watcher that debounces completions and feeds a callback."""

    def __init__(
        self,
        watch_directory: str,
        on_completed: Callable[[Path], None],
        stable_window: float = _STABLE_WINDOW,
    ) -> None:
        self.watch_directory = str(watch_directory)
        self.on_completed = on_completed
        self.stable_window = stable_window
        self._queue: "queue.Queue[Path]" = queue.Queue()
        self._observer: Optional[Observer] = None
        self._worker: Optional[threading.Thread] = None
        self._running = False
        # Paths with a debounce worker currently running. The handler can see
        # several events for one document (create + modified, or a rapid
        # delete+recreate); without this a burst spawned one wait loop per
        # event, and each loop printed "never stabilised" after six minutes.
        # key -> (time it started debouncing, the path as it was reported).
        # The path is kept so a takeover can hand over a file that is still
        # settling (locked / being written) even before it reached the queue.
        self._debouncing: Dict[str, tuple] = {}
        self._debounce_lock = threading.Lock()
        self._event_handler: Optional[WatcherHandler] = None

    # ------------------------------------------------------------------
    def start(self) -> None:
        """Begin watching and process completions in a background thread."""
        target = Path(self.watch_directory)
        target.mkdir(parents=True, exist_ok=True)

        def handler_callback(path: Path) -> None:
            # Debounce in a dedicated worker thread. This MUST NOT run on the
            # watchdog dispatch thread: wait_until_stable sleeps, and blocking
            # that thread would stall detection of every subsequent file.
            key = _path_key(path)
            with self._debounce_lock:
                if key in self._debouncing:
                    return  # a worker is already watching this path
                self._debouncing[key] = (time.monotonic(), str(path))

            def settled(p: Path) -> None:
                # The file may have been deleted meanwhile (e.g. "Skip All &
                # Delete"): never queue a popup for a file that is gone. And
                # hand each download off at most once (forget() re-arms a path
                # when a Skip leaves the old document behind).
                if not Path(p).exists():
                    return
                if not event_handler.mark_handed_off(p):
                    return
                self._queue.put(p)

            def _run() -> None:
                try:
                    wait_until_stable(path, settled, self.stable_window)
                finally:
                    with self._debounce_lock:
                        self._debouncing.pop(key, None)

            threading.Thread(
                target=_run,
                name="filepicker-debounce",
                daemon=True,
            ).start()

        event_handler = WatcherHandler(handler_callback)
        self._event_handler = event_handler
        self._observer = Observer()
        self._observer.schedule(event_handler, str(target), recursive=False)
        self._observer.daemon = True
        self._observer.start()

        self._worker = threading.Thread(
            target=self._consume, name="filepicker-consumer", daemon=True
        )
        self._running = True
        self._worker.start()

    def _consume(self) -> None:
        while self._running:
            try:
                path = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.on_completed(path)
            except Exception as exc:  # noqa: BLE001 - keep watcher alive
                print(f"[watcher] consumer error for {path}: {exc}")

    def forget(self, path: Path) -> None:
        """Let a NEW document written at *path* open its own popup.

        Called by the controller when the user Skips a popup: the file is
        deliberately left in the watch folder, so no delete event clears the
        "already handed off" memory and the next scan — which re-uses the same
        name — would otherwise be ignored until a restart.
        """
        handler = self._event_handler
        if handler is not None:
            handler.forget(Path(path))

    def pending_count(self) -> int:
        """Files being debounced/waited on or queued for hand-off right now.

        Used by the controller's wake/watchdog diagnostics: "no popup is open"
        right after a scan must not look like "nothing is happening" while the
        file is still settling (the 1 s stable window + lock check).
        """
        debouncing = 0
        try:
            with self._debounce_lock:
                debouncing = len(self._debouncing)
        except Exception:
            pass
        try:
            queued = self._queue.qsize()
        except Exception:
            queued = 0
        return debouncing + queued

    def pending_paths(self) -> list:
        """Paths still settling or queued for hand-off (for a takeover)."""
        out = []
        try:
            with self._debounce_lock:
                for entry in self._debouncing.values():
                    if isinstance(entry, tuple) and len(entry) > 1:
                        out.append(Path(entry[1]))
        except Exception:
            pass
        try:
            out.extend(Path(p) for p in list(self._queue.queue))
        except Exception:
            pass
        return out

    def claim(self, path) -> bool:
        """Mark *path* as handed off, so watcher events don't duplicate it.

        Used when the controller queues a file itself (takeover handoff or the
        startup scan of recent files). Returns False when the watcher already
        handed this document off (same identity) — the caller then skips it
        instead of opening a second popup. True when there is no handler yet
        (the watcher is still starting; the caller proceeds).
        """
        handler = self._event_handler
        if handler is None:
            return True
        try:
            return bool(handler.mark_handed_off(Path(path)))
        except Exception:
            return True

    def stop(self) -> None:
        self._running = False
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=2)
