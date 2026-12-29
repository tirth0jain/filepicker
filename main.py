"""FilePicker — Windows background download organiser.

Entry point that ties together the config, folder watcher, popup dialog and
file router. Run with::

    python main.py

The utility stays resident in the background (hidden main window), watches the
configured download folder, and pops up a metadata dialog whenever a download
completes.
"""

from __future__ import annotations

import os
import queue
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

# Ensure the app's own folder is importable no matter the working directory.
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

import customtkinter as ctk

from config import ConfigManager
from instance import WAKE_MAX_AGE as _WAKE_MAX_AGE
import logpush
import skipmemory
from ocr import MAX_CONCURRENT_OCR as _OCR_MAX
from organizer import (OrganizeRequest, organize, output_paths,
                       serial_duplicate_paths)
from popup import FilePickerPopup, ask_duplicate_action
from trace_log import trace
from version import VERSION
from watcher import DownloadWatcher

# How long the FIRST file's read may hold the rest of the batch back. The
# first popup's file is read on its own (it gets the whole gateway, so the
# popup the user is looking at fills in as fast as possible) and the other
# downloads are sent together as soon as that read finishes. This cap is only
# a safety valve: if the first read is genuinely slow (a retry storm, a huge
# scan) the batch is not held hostage — after this many seconds the remaining
# files are sent anyway.
_OCR_FIRST_HEAD_START = 20.0

# Auto-start registration attempts at launch (see _ensure_startup): at login
# the user profile and the registry can still be settling, and a transient
# failure there would silently mean "never starts with Windows" until the next
# manual launch.
_STARTUP_ATTEMPTS = 3
_STARTUP_RETRY_DELAY = 5.0

# How often the UI thread checks the popup queue. 50ms (it was 100ms) so a
# file the watcher just declared complete opens its popup as soon as the
# queue entry exists instead of up to a tenth of a second later — part of
# making the popup feel immediate after a scan lands.
_POPUP_POLL_MS = 50

# UI-thread heartbeat: refreshes the single-instance lock while the app is
# alive (even while a popup is open — wait_window() still runs after() ticks)
# and checks for a wake request from a second launch. If the UI thread ever
# stops ticking for _WATCHDOG_STALL_S the watchdog logs the main-thread stack,
# which is the one thing the old log could not tell us about "no popup".
_HEARTBEAT_MS = 1000
_WATCHDOG_EVERY = 3.0
_WATCHDOG_STALL_S = 10.0
_WATCHDOG_POPUP_S = 8.0
_WATCHDOG_LOG_EVERY = 20.0
# Delay before the startup scan of files already sitting in the watch folder:
# lets the watcher come up first (so it can claim any file whose events arrive
# meanwhile) and lets a just-landed file settle for a moment.
_STARTUP_SCAN_MS = 1500
# How far back the startup scan looks (a scan that landed while the app was
# closed/updating/restarting) and how many times it re-checks a file that is
# still being written/locked.
_STARTUP_SCAN_HOURS = 24.0
_STARTUP_SCAN_RETRIES = 5

# How long to wait for the watch folder (a mapped network drive) to appear
# before giving up: 180 x 10s = 30 minutes, which comfortably covers a drive
# that reconnects a while after login (or after a VPN comes up).
_WATCH_DIR_ATTEMPTS = 180
_WATCH_DIR_RETRY_DELAY = 10.0


def _setup_file_logging() -> None:
    """Mirror all prints to FilePicker.log next to the exe (visible even with --windows-console-mode=disable).

    On a SHARED install (everybody runs the exe from the server folder) the log
    goes to this person's own ``%LOCALAPPDATA%\\FilePicker`` instead: one log
    file on the share would interleave every machine's lines, and writing into
    the shared folder is one more thing that can fail on a read-only share.
    """
    try:
        from localsettings import app_directory, install_is_shared, main_log_path

        app_dir = app_directory()
        shared = install_is_shared(app_dir)
        # Single source of truth, shared with logpush (the hourly upload):
        # app folder normally, per-person %LOCALAPPDATA%\FilePicker on a shared
        # install, FILEPICKER_LOG_FILE override for tests/custom setups.
        log_file = main_log_path()
        import logging

        log_file.parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=str(log_file),
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(message)s",
            filemode="a",
            # Log lines use em-dashes and ellipses ("Saved — …", "reading dc.pdf …").
            # The default handler encoding is the console code page (cp1252 on
            # Windows), which mangled them into stray bytes in the user's log.
            encoding="utf-8",
        )

        class _Writer:
            def __init__(self, level):
                self.level = level
                self._broken = False

            def write(self, msg):
                # A log write must NEVER take the popup path down with it: a
                # locked/full log file, or an error inside the logging handler,
                # used to make print() raise — which aborted _show_popup before
                # the window was created ("OCR ran but no popup appeared").
                try:
                    if msg and msg.strip():
                        logging.log(self.level, msg.strip())
                except Exception:
                    if not self._broken:
                        self._broken = True
                        try:
                            from trace_log import trace as _trace
                            _trace("WARNING: main log write failed — continuing "
                                   "without FilePicker.log (see trace log)")
                        except Exception:
                            pass

            def flush(self):
                pass

        sys.stdout = _Writer(logging.INFO)  # type: ignore
        sys.stderr = _Writer(logging.ERROR)  # type: ignore
        print(f"[filepicker] logging to {log_file} v{VERSION} "
              f"shared={shared} frozen={getattr(sys,'frozen',False)} pid={os.getpid()}")
        trace(f"=== start v{VERSION} pid={os.getpid()} log={log_file} "
              f"shared={shared} ===")
        try:
            from trace_log import trace_path
            print(f"[filepicker] popup trace log: {trace_path()}")
        except Exception:
            pass
    except Exception as exc:
        try:
            print(f"[filepicker] log setup failed: {exc}")
        except Exception:
            pass


# Popup palette (matches popup.py / viewer.py).
_BG = "#15151d"
_BG_SECONDARY = "#1f1f2b"
_BG_FIELD = "#262633"
_ACCENT = "#5b8cff"
_ACCENT_HOVER = "#3f6fe0"
_TEXT = "#f2f2f7"
_TEXT_MUTED = "#b6b6c9"
_DANGER = "#ff6b6b"

# How long the "updating" notice is shown before the update is applied
# automatically (the app then swaps the exe and relaunches on its own).
_UPDATE_APPLY_DELAY_MS = 3000

# Wait this long before re-trying an update whose INSTALL failed (30 min, 1 h,
# 2 h, then 6 h for every further attempt). The periodic check runs every
# 5 minutes and re-downloads the whole asset each time, so a release that
# cannot be installed on this machine (a locked FilePicker.exe.old, a blocked
# relaunch) must back off instead of pulling ~55 MB five times an hour.
_UPDATE_RETRY_BACKOFF = (1800, 3600, 7200, 21600)


def show_update_notice(root, notice: str) -> None:
    """Show a small popup telling the user the app was updated."""
    win = ctk.CTkToplevel(root)
    win.title(f"FilePicker v{VERSION} — Updated")
    win.geometry("440x200")
    win.configure(fg_color=_BG)
    win.transient(root)
    # Intentionally NOT modal (no grab_set): a modal grab here would conflict
    # with the download popup's grab if a file completes while this is open.
    win.attributes("-topmost", True)

    ctk.CTkLabel(
        win, text="✅ FilePicker has been updated",
        font=ctk.CTkFont(size=16, weight="bold"), text_color=_TEXT,
    ).pack(pady=(26, 8))
    ctk.CTkLabel(
        win, text=notice, font=ctk.CTkFont(size=13), text_color=_TEXT_MUTED,
    ).pack(pady=(0, 6))
    ctk.CTkLabel(
        win, text=f"Now running v{VERSION}",
        font=ctk.CTkFont(size=12), text_color=_TEXT_MUTED,
    ).pack(pady=(0, 14))
    ctk.CTkButton(
        win, text="OK", width=120, command=win.destroy,
        fg_color=_ACCENT, hover_color=_ACCENT_HOVER, text_color="#ffffff",
    ).pack(pady=(0, 18))
    win.lift()
    win.focus_force()


def _config_is_shared(config) -> bool:
    """True when *config* says this copy runs from a shared server folder.

    Never raises: the update guards call it from paths that are also exercised
    with a minimal controller/config double, and "not shared" is the safe answer
    there (it keeps the pre-existing single-machine behaviour).
    """
    try:
        return bool(config.shared_install)
    except Exception:
        return False


class FilePickerController:
    """Owns the hidden root window, the watcher and the popup flow."""

    def __init__(self, config: ConfigManager,
                 instance=None, handoff_paths=None) -> None:
        self.config = config
        # SingleInstance (or a test double): heartbeats + wake requests; None
        # when the controller is driven directly (tests, smoke scripts).
        self._instance = instance
        # Files a taken-over (wedged) copy was still holding; queued as soon as
        # this copy's watcher is up so they are not stranded in the folder.
        self._handoff_paths: List[Path] = [Path(p) for p in (handoff_paths or [])]
        self._popup_queue: "queue.Queue[Path]" = queue.Queue()
        self._popup_active = False
        self._organize_active = False
        self._quitting = False  # set on tray Quit so the poll loop stops
        # --- Popup-loop liveness / diagnostics (see _watchdog_loop) ---------
        self._main_thread_ident = threading.get_ident()
        self._run_started_at = 0.0
        self._loop_started_at: Optional[float] = None
        self._last_poll_tick = 0.0
        self._last_ui_tick = 0.0
        self._popup_active_since: Optional[float] = None
        self._popup_building_path: Optional[Path] = None
        self._wake_checked_at = 0.0
        # Wake requests are polled (and the instance heartbeat written) by a
        # dedicated I/O thread — no %LOCALAPPDATA% file I/O on the popup loop.
        self._wake_age: Optional[float] = None
        self._instance_io_thread: Optional[threading.Thread] = None
        self._popup_build_failures: Dict[Path, int] = {}
        self._scan_results: "queue.Queue" = queue.Queue()
        self._trace_beat = 0
        self._watchdog_stop = threading.Event()
        self._watchdog_logged: Dict[str, float] = {}
        # Hourly log upload to GitHub (logpush.py) — runs on its own daemon
        # thread, never on the popup loop.
        self._log_sync_stop = threading.Event()
        self._log_sync_thread: Optional[threading.Thread] = None
        self._pending_update = None  # (update_dict, staged_path) awaiting install
        self._update_dialog_open = False  # true while the "updating" dialog is up
        # Failed install attempts per release tag -> (attempts, next try at
        # monotonic). Without this a build that cannot be installed (a locked
        # FilePicker.exe.old, a blocked relaunch) made the app re-download the
        # whole ~55 MB asset every 5 minutes, forever.
        self._update_retries: Dict[str, tuple] = {}
        self._ui_commands: "queue.Queue[str]" = queue.Queue()  # tray -> main thread
        self._tray = None
        self._root = None
        self._current_popup = None  # the popup currently on screen (so live config can refresh it)
        # Last "config cannot be written" reason the user was shown (see
        # _warn_config_blocked): shown once per distinct reason, never nagging.
        self._config_blocked_warned = ""
        self._ocr_pool = None  # OcrPool — reads every download at once (see _OCR_MAX)
        self._watcher = None     # DownloadWatcher, started once the folder exists
        self._file_order: list = []  # completed files in arrival order
        self._popups_shown = 0       # popups displayed so far (1-based next)
        self._ocr_submitted = 0      # how many of _file_order were OCR-submitted
        self._ocr_lock = threading.Lock()  # guards _ocr_submitted (watcher + UI threads)
        self._ocr_released = False   # True once the rest of the batch may be sent
        self._ocr_head_timer = None  # safety valve for a slow first read
        # --- Shared install (everybody runs this exe from one server folder) --
        # The folder THIS copy watches (per person), the registry that says what
        # colleagues watch (so a file that landed in a colleague's folder never
        # pops up here), and a generation counter so switching the folder from
        # the tray cannot leave the previous watcher thread running.
        from localsettings import UserRegistry
        self._registry = UserRegistry()
        self._watch_dir = self.config.watch_directory
        self._watch_generation = 0
        self._foreign_logged: set = set()  # owners already reported (log once)
        self._same_folder_warned: set = set()

    # ------------------------------------------------------------------
    def _build_root(self) -> None:
        self._root = ctk.CTk()
        self._root.withdraw()  # hidden background window
        self._root.title(f"FilePicker v{VERSION}")
        self._root.protocol("WM_DELETE_WINDOW", self._root.destroy)

    def _cleanup_old_files(self) -> None:
        """Remove leftover '.old' files from a previous update swap.

        During an update the running exe/DLLs are renamed to '.old' so the new
        build can take their place; those leftovers can't be deleted while the
        old process is alive, so they're cleaned up on the next launch.
        Uses recursive scan because the batch updater and old in-place code
        leave `.old` files deep inside subfolders (e.g. `PIL/*.old`).
        """
        try:
            if getattr(sys, "frozen", False):
                app_dir = Path(sys.executable).parent
            else:
                app_dir = Path(__file__).resolve().parent
            # Try updater's deep cleaner first (handles rglob)
            try:
                from updater import _cleanup_old_files_deep
                _cleanup_old_files_deep(app_dir)
                return
            except ImportError:
                pass
            for old in app_dir.rglob("*.old"):
                try:
                    if old.is_dir():
                        shutil.rmtree(old, ignore_errors=True)
                    else:
                        old.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception:
            pass

    def _schedule_old_cleanup_retries(self, minutes: float = 2.0) -> None:
        """Keep retrying the `.old` cleanup shortly after startup.

        Right after a relaunch, leftover `*.old` files can still be briefly
        locked (the dying process's image, a Defender scan, Explorer), so the
        single startup pass can miss them. Retry every 15s for the first few
        minutes until no `.old` files remain.
        """
        try:
            from updater import _cleanup_old_files_deep
        except ImportError:
            return

        def retry() -> None:
            if getattr(sys, "frozen", False) or bool(getattr(sys, "nuitka_standalone", False)):
                app_dir = Path(sys.executable).resolve().parent
            else:
                app_dir = Path(__file__).resolve().parent
            deadline = time.monotonic() + minutes * 60
            while time.monotonic() < deadline:
                try:
                    _cleanup_old_files_deep(app_dir)
                    if not list(app_dir.rglob("*.old")):
                        return
                except Exception:
                    pass
                time.sleep(15)

        threading.Thread(target=retry, name="filepicker-old-cleanup", daemon=True).start()

    def _show_update_notice_if_any(self) -> None:
        """Show a popup if the app was just updated (old -> new)."""
        try:
            from updater import consume_update_notice
            notice = consume_update_notice()
            if notice:
                self._root.after(400, lambda: show_update_notice(self._root, notice))
        except Exception as exc:
            print(f"[filepicker] update notice error: {exc}")

    def _on_file_completed(self, path: Path) -> None:
        """Called from the watcher's worker thread when a file settles."""
        if self._belongs_to_a_colleague(path):
            return
        self._popup_queue.put(path)
        self._file_order.append(Path(path))
        # Say when a file enters the popup queue: a log that has the OCR lines
        # but no "popup N for <file>" line can then tell "never queued" from
        # "queued, but the popup loop never got to it" (see _watchdog_loop).
        print(f"[filepicker] file ready: {path.name} — queued for popup "
              f"({self._popup_queue.qsize()} waiting)")
        trace(f"file ready: {path.name} (queued, waiting={self._popup_queue.qsize()})")
        # OCR starts the moment the file lands: the FIRST file — the one whose
        # popup opens first — is read on its own so the popup the user is
        # looking at fills in as fast as possible, and the rest of the batch is
        # sent together the instant that read finishes (see _submit_ocr_all).
        try:
            self._submit_ocr_all()
        except Exception as exc:
            print(f"[filepicker] background OCR submit error: {exc}")

    def _queue_resumed(self, path: Path) -> bool:
        """Queue a file found by a handoff/startup scan (not by a new event).

        Claims it in the watcher first so a later modified event for the same
        document does not open a second popup. Returns True when queued.
        """
        watcher = getattr(self, "_watcher", None)
        claim = getattr(watcher, "claim", None)
        if callable(claim):
            try:
                if not claim(path):
                    return False
            except Exception:
                pass
        self._on_file_completed(path)
        return True

    def _resume_recent_watch_folder(self, attempt: int = 1) -> None:
        """Start a BACKGROUND scan for files that landed while we were not running.

        The watcher only reacts to NEW file events, so a scan that arrived
        while the app was closed / restarting / updating (or that a wedged
        copy read but could never show) used to sit in the watch folder with
        no popup forever. On startup this looks at files modified in the last
        :data:`_STARTUP_SCAN_HOURS`, skips anything already queued, still being
        written/locked (re-checked a few times), or remembered as Skipped by
        the user (``skipmemory``; a new document at the same path has a
        different identity and does pop up).

        The directory walk, stat calls, lock probes and skip-memory reads run
        in a daemon thread — a slow/disconnected network watch folder or a
        stalled lock probe must never block the popup loop. Results are drained
        on the UI thread by :meth:`_drain_scan_results` (called from
        ``_poll_popups`` and ``_heartbeat_tick``).
        """
        if getattr(self, "_quitting", False):
            return
        threading.Thread(
            target=self._startup_scan_worker, args=(attempt,),
            name="filepicker-startup-scan", daemon=True).start()

    def _startup_scan_worker(self, attempt: int) -> None:
        """Worker-thread half of the startup scan (no Tk calls in here)."""
        try:
            found, waiting = self._scan_recent_watch_folder()
        except Exception as exc:
            trace(f"startup scan error: {exc!r}")
            return
        try:
            self._scan_results.put((found, waiting, attempt))
        except Exception:
            pass

    def _scan_recent_watch_folder(self):
        """Return ``(found, waiting)`` — files to queue, and "still settling".

        Safe to call off the UI thread (snapshots the queues, then does file
        I/O only).
        """
        try:
            watch = Path(self._watch_dir or self.config.watch_directory)
        except Exception:
            return [], False
        if not watch.is_dir():
            return [], False
        try:
            from watcher import file_is_locked, is_temp_name
        except Exception:
            return [], False
        now = time.time()
        seen: set = set()

        def mark(item) -> None:
            try:
                seen.add(str(Path(item).resolve()).lower())
            except Exception:
                pass

        try:
            for p in list(self._file_order):
                mark(p)
            for p in list(self._popup_queue.queue):
                mark(p)
            for p in list(getattr(self, "_handoff_paths", [])):
                mark(p)
        except Exception:
            pass
        try:
            entries = list(watch.iterdir())
        except OSError:
            return [], False
        found: List[Path] = []
        waiting = False
        for path in entries:
            try:
                if not path.is_file() or is_temp_name(path.name):
                    continue
                st = path.stat()
            except OSError:
                continue
            age = now - st.st_mtime
            if age > _STARTUP_SCAN_HOURS * 3600.0:
                continue
            key = str(path.resolve()).lower()
            if key in seen:
                continue
            try:
                if skipmemory.is_skipped(path):
                    continue
            except Exception:
                pass
            # Still settling: give the writer/lock a moment. The watcher's own
            # event covers it if it changes again; the re-check covers a file
            # that was already complete but briefly locked.
            if age < 2.0:
                waiting = True
                continue
            try:
                if file_is_locked(path) and age < 10.0:
                    waiting = True
                    continue
            except Exception:
                pass
            found.append(path)
        found.sort(key=lambda p: p.stat().st_mtime)
        return found, waiting

    def _drain_scan_results(self) -> None:
        """Apply startup-scan results on the UI thread (non-blocking)."""
        while True:
            try:
                found, waiting, attempt = self._scan_results.get_nowait()
            except queue.Empty:
                return
            queued: List[Path] = []
            for path in found:
                try:
                    if self._queue_resumed(path):
                        queued.append(path)
                except Exception as exc:
                    print(f"[filepicker] could not resume {path.name}: {exc}")
            if queued:
                msg = (f"found {len(queued)} recent file(s) in the watch folder "
                       f"not yet handled — opening popup(s): "
                       f"{', '.join(p.name for p in queued)}")
                print(f"[filepicker] {msg}")
                trace(f"startup scan: {msg}")
            if waiting and attempt < _STARTUP_SCAN_RETRIES \
                    and not getattr(self, "_quitting", False):
                try:
                    self._root.after(
                        1500,
                        lambda a=attempt + 1: self._resume_recent_watch_folder(a))
                except Exception:
                    pass

    def pending_paths_for_handoff(self) -> List[Path]:
        """Files still waiting for their popup when this copy is taken over.

        A takeover only happens while the UI thread is wedged, so the pending
        files live in the popup queue / the popup being built — NOT in
        ``_file_order`` (which still lists files the user already skipped: a
        skip deliberately leaves the file in the watch folder, and handing
        those over would pop them again).
        """
        out: List[Path] = []
        seen: set = set()

        def add(item) -> None:
            if item is None:
                return
            try:
                path = Path(item)
            except Exception:
                return
            key = str(path).lower()
            if key in seen:
                return
            seen.add(key)
            try:
                if path.exists():
                    out.append(path)
            except OSError:
                pass

        add(self._popup_building_path)
        popup = self._current_popup
        if popup is not None:
            add(getattr(popup, "file_path", None))
        try:
            for pending in list(self._popup_queue.queue):
                add(pending)
        except Exception:
            pass
        # Files still settling in the watcher (locked / being written) have
        # not reached the popup queue yet, but they are exactly the ones a
        # takeover must not strand in the watch folder.
        watcher = getattr(self, "_watcher", None)
        pending_paths = getattr(watcher, "pending_paths", None)
        if callable(pending_paths):
            try:
                for pending in pending_paths():
                    add(pending)
            except Exception:
                pass
        return out

    def _belongs_to_a_colleague(self, path: Path) -> bool:
        """True when *path* landed inside a colleague's own watch folder.

        On a shared install every running copy publishes the folder it watches
        (localsettings.UserRegistry), so a copy that watches a WIDER folder —
        the shared default, a parent folder — can tell that a file inside a
        colleague's narrower folder is theirs. Their popup opens; this one does
        not, which is what makes "the popup only opens on the person who dropped
        the file" hold even before everybody has set their own folder.

        Always False on a normal single-machine install (no registry, no
        colleagues, nothing to guard against).
        """
        if not _config_is_shared(getattr(self, "config", None)):
            return False
        try:
            from localsettings import foreign_owner
            owner = foreign_owner(path, self._watch_dir, self._registry.entries())
        except Exception as exc:
            print(f"[filepicker] watch-owner check failed: {exc}")
            return False
        if owner is None:
            return False
        key = str(owner.get("_key") or owner.get("watch_directory"))
        if key not in self._foreign_logged:
            self._foreign_logged.add(key)
            who = owner.get("user") or "a colleague"
            where = owner.get("machine") or "another PC"
            print(f"[filepicker] ignoring {path.name}: it landed in {who}'s "
                  f"watch folder on {where} ({owner.get('watch_directory')}) — "
                  f"their popup will handle it")
        return True

    def _poll_popups(self) -> None:
        """Main-thread polling loop that shows one popup at a time.

        This is the app's heartbeat: the ONLY place a queued download becomes
        a popup, and the ONLY caller of ``_root.after(_POPUP_POLL_MS, ...)``
        that keeps the loop alive. An exception escaping ANY step below used
        to skip that reschedule and kill the loop for good — the app kept
        running, the watcher kept queuing files and OCR kept reading them,
        but no popup ever appeared again until a restart (the user's
        "recently it wasn't opening, but works now" report). Every step is
        therefore guarded, and the reschedule is in a ``finally`` so the loop
        survives a bug anywhere in it.
        """
        self._last_poll_tick = time.monotonic()
        if getattr(self, "_loop_started_at", None) is None:
            # The first tick proves the main loop is actually running. A log
            # with OCR lines but without this line means the UI thread never
            # reached mainloop() — and _watchdog_loop names where it is stuck.
            self._loop_started_at = self._last_poll_tick
            print("[filepicker] popup loop running (main loop started)")
            trace("popup loop running (first poll)")
        try:
            self._check_wake()
            self._drain_scan_results()
        except Exception as exc:
            print(f"[filepicker] wake check error: {exc}")
        try:
            # Drain tray/background commands on the main thread. One failing
            # command must not swallow the rest of the queue.
            while True:
                try:
                    cmd = self._ui_commands.get_nowait()
                except queue.Empty:
                    break
                try:
                    if cmd == "check_update":
                        self._check_update_now()
                    elif cmd == "force_sync":
                        self._force_sync_now()
                    elif cmd == "push_config":
                        self._push_config_now()
                    elif cmd == "toggle_startup":
                        self._toggle_auto_start()
                    elif cmd == "change_watch":
                        self._change_watch_folder()
                    elif cmd.startswith("set_ocr_model:"):
                        self._set_ocr_model_now(cmd.split(":", 1)[1])
                    elif cmd == "quit":
                        self._quitting = True
                        self._root.destroy()
                except Exception as exc:
                    print(f"[filepicker] tray command {cmd!r} error: {exc}")

            if not self._popup_active:
                try:
                    path = self._popup_queue.get_nowait()
                except queue.Empty:
                    path = None
                if path is not None:
                    trace(f"poll: picked {path.name} from the popup queue "
                          f"(loop tick {self._last_poll_tick:.3f})")
                    self._popup_active = True
                    try:
                        self._show_popup(path)
                    except Exception as exc:  # never wedge the popup loop
                        print(f"[filepicker] popup error: {exc}")
                        # The file could not be shown; say so instead of
                        # leaving it looking like a silent miss, and keep the
                        # loop alive for the next one.
                        name = getattr(path, "name", str(path))
                        try:
                            self._set_status(
                                f"Could not open the popup for {name} "
                                f"({exc}) — the file is still in the watch "
                                f"folder."
                            )
                        except Exception:
                            pass
                    finally:
                        self._popup_active = False
            try:
                self._maybe_install_update()
            except Exception as exc:
                print(f"[filepicker] update apply error: {exc}")
            try:
                self._warn_config_blocked()
            except Exception as exc:
                print(f"[filepicker] config warning error: {exc}")
        finally:
            # ALWAYS reschedule: losing this one call is what stopped every
            # later popup from ever appearing. Skipped only on an explicit quit
            # (the root is being destroyed, so rescheduling would just error).
            if not getattr(self, "_quitting", False):
                try:
                    self._root.after(_POPUP_POLL_MS, self._poll_popups)
                except Exception as exc:
                    print(f"[filepicker] could not reschedule popup polling: "
                          f"{exc}")

    def _warn_config_blocked(self) -> None:
        """Tell the user — once — when the catalog cannot be written.

        A refused write is the one failure the app must never hide: the popups
        keep working, so without this a person would go on filing documents while
        every catalog change waited in the queue (see ConfigManager.save). The
        change is not lost — the first save that can write applies it — but
        somebody has to fix the file, and only the person at the screen can.
        """
        reason = str(getattr(self.config, "write_blocked_reason", "") or "")
        if not reason or reason == self._config_blocked_warned:
            return
        self._config_blocked_warned = reason
        print(f"[filepicker] CONFIG NOT WRITABLE: {reason}")
        try:
            import tkinter.messagebox as mb
            mb.showwarning("FilePicker — config not writable", reason)
        except Exception:
            pass

    def _show_popup(self, path: Path) -> None:
        self._popups_shown += 1
        waiting = self._popup_queue.qsize()
        trace(f"popup {self._popups_shown} start: {path.name} "
              f"(waiting={waiting})")
        # Log the start FIRST, before anything that can raise or block: with
        # the popup invisible (or never built) the queue is blocked, and the
        # log then says which of the two happened instead of leaving a silent
        # gap next to the OCR lines (see popup._ensure_popup_visible and
        # _watchdog_loop for the two watchdogs).
        print(f"[filepicker] popup {self._popups_shown} for {path.name} "
              f"({waiting} more waiting)")
        self._popup_active_since = time.monotonic()
        self._popup_building_path = path
        # Safety net: if this file arrived before the OCR pool existed (pool
        # created at startup, or OCR enabled later), make sure it is queued.
        # A file still held back by the first-read sequencing is submitted by
        # the popup itself (_start_ocr), so the file on screen never waits.
        try:
            self._submit_ocr_all()
        except Exception as exc:
            # Never let the OCR safety net stop the popup itself from opening.
            print(f"[filepicker] OCR submit at popup open failed: {exc}")
        shown = False
        try:
            popup = FilePickerPopup(
                config=self.config,
                file_path=path,
                on_submit=self._handle_submit,
                on_skip=lambda p=path: self._handle_skip(p),
                on_skip_all=lambda p=path: self._handle_skip_all(p),
                ocr_pool=self._ocr_pool,
            )
            self._current_popup = popup
            self._popup_building_path = None
            trace(f"popup {self._popups_shown} constructed: {path.name}; "
                  f"entering show()")
            # Blocking until the modal is dismissed.
            popup.show()
            shown = True
            trace(f"popup {self._popups_shown} show() returned: {path.name}")
        except Exception as exc:
            if not shown:
                # The window never opened: put the file back (a bounded retry)
                # instead of silently dropping it from the queue.
                try:
                    self._requeue_failed_popup(path, exc)
                except Exception:
                    pass
            raise
        finally:
            self._current_popup = None
            self._popup_building_path = None
            self._popup_active_since = None
            trace(f"popup {self._popups_shown} closed: {path.name} "
                  f"(shown={shown})")
            print(f"[filepicker] popup {self._popups_shown} closed ({path.name})")

    def _requeue_failed_popup(self, path: Path, exc: Exception) -> None:
        """Retry a file whose popup could not be created (bounded, delayed)."""
        attempts = self._popup_build_failures.get(path, 0) + 1
        self._popup_build_failures[path] = attempts
        trace(f"popup failed for {path.name} (attempt {attempts}): {exc!r}")
        if attempts > 3:
            print(f"[filepicker] giving up on the popup for {path.name} after "
                  f"{attempts} attempts ({exc}) — the file is still in the "
                  f"watch folder")
            return
        print(f"[filepicker] popup for {path.name} failed ({exc}) — retrying "
              f"in 1.5s")
        try:
            self._root.after(1500, lambda p=path: self._popup_queue.put(p))
        except Exception:
            try:
                self._popup_queue.put(path)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # UI-thread heartbeat, wake requests and the liveness watchdog
    # ------------------------------------------------------------------
    def _heartbeat_tick(self) -> None:
        """Runs every second on the Tk main thread (also while a popup is open).

        Two jobs: keep the single-instance heartbeat fresh (so a second launch
        knows this copy is alive, even with a popup on screen) and service a
        wake request from that second launch (the user double-clicked the exe
        because they saw no popup — bring the open popup back to the front).
        """
        try:
            self._last_ui_tick = time.monotonic()
            inst = getattr(self, "_instance", None)
            # The instance I/O (lock heartbeat, wake file) runs on its own
            # thread; only when no I/O thread was started (tests / direct
            # controller use) do it here, so the popup loop never touches
            # %LOCALAPPDATA% when it should not.
            if inst is not None and self._instance_io_thread is None:
                try:
                    inst.heartbeat(force=True)
                except Exception:
                    pass
            try:
                self._check_wake()
                self._drain_scan_results()
            except Exception as exc:
                print(f"[filepicker] wake check error: {exc}")
            self._trace_beat += 1
            if self._trace_beat % 15 == 0:
                if self._last_poll_tick:
                    trace(f"ui heartbeat: loop="
                          f"{'yes' if self._loop_started_at else 'no'} "
                          f"popup_active={self._popup_active} "
                          f"waiting={self._waiting_files()} "
                          f"poll_age="
                          f"{time.monotonic() - self._last_poll_tick:.1f}s")
                else:
                    trace("ui heartbeat: no poll yet")
        finally:
            if not getattr(self, "_quitting", False):
                try:
                    self._root.after(_HEARTBEAT_MS, self._heartbeat_tick)
                except Exception:
                    pass

    def _instance_io_loop(self) -> None:
        """Heartbeat + wake polling OFF the UI thread (see _check_wake).

        The lock heartbeat is only refreshed while the UI thread is actually
        ticking (``_last_ui_tick`` fresh), so a wedged copy still goes stale
        and a second launch can take over. Keeping this file I/O out of the UI
        thread means a slow/antivirus-scanned ``%LOCALAPPDATA%`` can never
        freeze the popup loop.
        """
        inst = getattr(self, "_instance", None)
        if inst is None:
            return
        while not self._watchdog_stop.wait(0.75):
            try:
                if getattr(self, "_quitting", False):
                    return
                ui_tick = getattr(self, "_last_ui_tick", 0.0)
                if ui_tick and (time.monotonic() - ui_tick) <= 2.5:
                    inst.heartbeat(force=True)
                age = inst.take_wake()
                if age is not None and age <= _WAKE_MAX_AGE:
                    self._wake_age = age
            except Exception:
                continue

    def _check_wake(self) -> None:
        """Bring the popup to the front when a second launch asked us to."""
        inst = getattr(self, "_instance", None)
        if inst is None:
            return
        if self._instance_io_thread is not None:
            # Polled by _instance_io_loop; the UI thread only reads the flag.
            age, self._wake_age = self._wake_age, None
        else:
            # No I/O thread (tests / direct controller use): poll here.
            now = time.monotonic()
            last = getattr(self, "_wake_checked_at", 0.0)
            if now - last < 0.5:
                return
            self._wake_checked_at = now
            try:
                age = inst.take_wake()
            except Exception:
                return
        if age is None or age > _WAKE_MAX_AGE:
            return
        popup = self._current_popup
        print(f"[filepicker] wake request ({age:.1f}s old) from a second launch "
              f"— bringing the popup to the front")
        trace(f"wake request ({age:.1f}s old): popup_open={popup is not None} "
              f"building={getattr(self._popup_building_path, 'name', None)!r} "
              f"waiting={self._waiting_files()}")
        if popup is not None:
            self._raise_open_popup(popup)
        elif self._popup_building_path is not None:
            print(f"[filepicker] popup for {self._popup_building_path.name} is "
                  f"still being built — it will open as soon as it is ready")
        else:
            waiting = self._waiting_files()
            print(f"[filepicker] no popup is open to raise (waiting files: "
                  f"{waiting})")
            tray = getattr(self, "_tray", None)
            if tray is not None:
                try:
                    tray.notify(
                        "FilePicker is already running — a popup will open "
                        "for the waiting file." if waiting else
                        "FilePicker is already running and watching for "
                        "downloads.")
                except Exception:
                    pass

    def _waiting_files(self) -> int:
        """Files not yet shown: popup queue + files still settling/queued."""
        n = self._popup_queue.qsize()
        watcher = getattr(self, "_watcher", None)
        count = getattr(watcher, "pending_count", None)
        if callable(count):
            try:
                n += max(0, int(count()))
            except Exception:
                pass
        return n

    def _raise_open_popup(self, popup) -> None:
        """De-minimise / re-raise / focus an already open popup (wake request)."""
        try:
            import winfocus
            win = popup.window
            try:
                win.deiconify()
            except Exception:
                pass
            try:
                win.lift()
                win.attributes("-topmost", True)
                win.focus_force()
            except Exception:
                pass
            try:
                winfocus.claim(win)
            except Exception:
                pass
            visible = False
            try:
                visible = bool(winfocus.visible(win))
            except Exception:
                pass
            print(f"[filepicker] popup re-raised (visible={visible}, "
                  f"state={self._safe_window_state(win)!r})")
            if not visible:
                repair = getattr(popup, "_ensure_popup_visible", None)
                if callable(repair):
                    repair()
        except Exception as exc:
            print(f"[filepicker] could not re-raise the open popup: {exc}")

    @staticmethod
    def _safe_window_state(win) -> str:
        try:
            return str(win.state())
        except Exception:
            return "?"

    def _main_thread_stack(self) -> str:
        """The main thread's current stack (where it is blocked right now)."""
        try:
            import sys as _sys
            import traceback as _tb
            frame = _sys._current_frames().get(self._main_thread_ident)
            if frame is None:
                return "    (main thread frame not available)"
            lines = _tb.format_stack(frame)
            return "".join(lines[-14:]).rstrip() or "    (no stack)"
        except Exception as exc:
            return f"    (could not read main-thread stack: {exc})"

    def _watchdog_log(self, key: str, message: str) -> None:
        """Rate-limited diagnostic line from the background watchdog."""
        now = time.monotonic()
        last = self._watchdog_logged.get(key, 0.0)
        if now - last < _WATCHDOG_LOG_EVERY:
            return
        self._watchdog_logged[key] = now
        print(message)

    def _start_watchdog(self) -> None:
        """Start the daemon thread that reports a stalled UI thread / popup."""
        self._watchdog_stop.clear()
        threading.Thread(target=self._watchdog_loop,
                         name="filepicker-ui-watchdog", daemon=True).start()

    def _watchdog_loop(self) -> None:
        """Diagnose the two "OCR ran but no popup" failure modes from a thread.

        The Tk watchdogs (``_poll_popups`` reschedule, popup
        ``_ensure_popup_visible``) only run while the UI thread is pumping
        events. If the UI thread itself is blocked, they cannot log anything —
        which is exactly how a silent no-popup happens. This thread keeps
        running, and when the heartbeat stops or a popup stays hidden it logs
        the main thread's stack so the next log names the blocking call.
        """
        while not self._watchdog_stop.wait(_WATCHDOG_EVERY):
            if getattr(self, "_quitting", False):
                return
            try:
                self._watchdog_check()
            except Exception:
                continue

    def _watchdog_check(self) -> None:
        """One watchdog pass (separate method so tests can drive it directly)."""
        now = time.monotonic()
        ui_age = (now - self._last_ui_tick) if self._last_ui_tick \
            else (now - self._run_started_at)
        if ui_age >= _WATCHDOG_STALL_S:
            msg = (f"[filepicker] WATCHDOG: UI thread has not ticked for "
                   f"{ui_age:.0f}s — popup loop="
                   f"{'running' if self._loop_started_at else 'NOT started'}"
                   f", popup_active={self._popup_active}"
                   f", files waiting={self._waiting_files()}"
                   f", building="
                   f"{getattr(self._popup_building_path, 'name', None)!r}\n"
                   f"--- main thread stack ---\n{self._main_thread_stack()}"
                   f"\n--- end stack ---")
            self._watchdog_log("stall", msg)
            trace(f"WATCHDOG stall: ui_age={ui_age:.0f}s "
                  f"popup_active={self._popup_active} "
                  f"waiting={self._waiting_files()} "
                  f"building={getattr(self._popup_building_path, 'name', None)!r}")
            return
        if self._loop_started_at is None \
                and now - self._run_started_at >= 5.0:
            msg = (f"[filepicker] WATCHDOG: main loop has not reached its "
                   f"first popup poll after "
                   f"{now - self._run_started_at:.0f}s\n"
                   f"--- main thread stack ---\n{self._main_thread_stack()}"
                   f"\n--- end stack ---")
            self._watchdog_log("nostart", msg)
            trace(f"WATCHDOG nostart: run_age={now - self._run_started_at:.0f}s")
            return
        if self._popup_active and self._popup_active_since:
            popup_age = now - self._popup_active_since
            if popup_age >= _WATCHDOG_POPUP_S:
                popup = self._current_popup
                if popup is None:
                    msg = (f"[filepicker] WATCHDOG: popup for "
                           f"{getattr(self._popup_building_path, 'name', '?')} "
                           f"has been under construction for "
                           f"{popup_age:.0f}s (FilePickerPopup.__init__ has "
                           f"not returned)\n"
                           f"--- main thread stack ---\n"
                           f"{self._main_thread_stack()}\n--- end stack ---")
                    self._watchdog_log("build", msg)
                    trace(f"WATCHDOG build: {getattr(self._popup_building_path, 'name', '?')} "
                          f"for {popup_age:.0f}s")
                    self._notify_popup_hidden(None, "popup constructor stuck")
                else:
                    visible = getattr(popup, "_watch_visible", None)
                    state = getattr(popup, "_watch_state", "?")
                    foreground = getattr(popup, "_watch_foreground", None)
                    geometry = getattr(popup, "_watch_geometry", "?")
                    hwnd = getattr(popup, "_watch_hwnd", 0)
                    if visible is False and state != "iconic":
                        msg = (f"[filepicker] WATCHDOG: popup for "
                               f"{getattr(popup, 'file_path', '?')} has been "
                               f"active for {popup_age:.0f}s but its window "
                               f"is NOT visible (state={state!r}, "
                               f"hwnd={hwnd}, foreground={foreground}, "
                               f"geometry={geometry}) — "
                               f"the visibility watchdog could not repair it\n"
                               f"--- main thread stack ---\n"
                               f"{self._main_thread_stack()}\n--- end stack ---")
                        self._watchdog_log("hidden", msg)
                        trace(f"WATCHDOG hidden: {getattr(popup, 'file_path', '?')} "
                              f"age={popup_age:.0f}s state={state!r} hwnd={hwnd} "
                              f"fg={foreground} geo={geometry}")
                        # Last-resort Win32 rescue from this thread (ShowWindow +
                        # SetWindowPos(HWND_TOPMOST) + foreground + taskbar flash).
                        rescued = False
                        try:
                            import winfocus
                            if hwnd:
                                rescued = winfocus.force_show_hwnd(hwnd)
                        except Exception:
                            rescued = False
                        trace(f"watchdog rescue: hwnd={hwnd} force_show={rescued}")
                        self._notify_popup_hidden(popup, "popup hidden")
                    elif state != "iconic":
                        # Shown popup: record what the OS says about it. If the
                        # user reports "no popup" while this says visible=True
                        # foreground=True, the window exists and was on screen.
                        self._watchdog_log(
                            "status",
                            f"[filepicker] popup status: {self._popups_shown} "
                            f"for {getattr(popup, 'file_path', '?')} open "
                            f"{popup_age:.0f}s — visible={visible} "
                            f"state={state!r} foreground={foreground} "
                            f"geometry={geometry}")
                        trace(f"popup status: {getattr(popup, 'file_path', '?')} "
                              f"age={popup_age:.0f}s visible={visible} "
                              f"state={state!r} fg={foreground} geo={geometry}")
            return
        # UI thread alive, no popup on screen, yet files are waiting: the poll
        # chain must have stopped (or be stuck) — say so with the stack.
        if self._loop_started_at is not None and not self._popup_active:
            waiting = self._waiting_files()
            if waiting > 0:
                poll_age = (now - self._last_poll_tick) \
                    if self._last_poll_tick else 999.0
                if poll_age > 4.0:
                    msg = (f"[filepicker] WATCHDOG: {waiting} file(s) waiting "
                           f"but the popup loop has not ticked for "
                           f"{poll_age:.0f}s (UI alive: last tick "
                           f"{ui_age:.1f}s ago, popup_active="
                           f"{self._popup_active})\n"
                           f"--- main thread stack ---\n"
                           f"{self._main_thread_stack()}\n--- end stack ---")
                    self._watchdog_log("queued", msg)
                    trace(f"WATCHDOG queued: waiting={waiting} "
                          f"poll_age={poll_age:.1f}s")

    def _notify_popup_hidden(self, popup, reason: str) -> None:
        """Alert the user once (tray balloon) when a popup is not on screen."""
        if popup is not None and getattr(popup, "_notified_hidden", False):
            return
        now = time.monotonic()
        if now - self._watchdog_logged.get("notify", 0.0) < 60.0:
            return
        self._watchdog_logged["notify"] = now
        if popup is not None:
            try:
                popup._notified_hidden = True
            except Exception:
                pass
        trace(f"notify: popup not on screen ({reason}) — tray balloon")
        tray = getattr(self, "_tray", None)
        if tray is not None:
            try:
                tray.notify(
                    "A delivery note is ready, but its popup is not on screen. "
                    "Click the FilePicker tray icon or launch FilePicker.exe "
                    "again to bring it to the front.")
            except Exception:
                pass

    def _submit_ocr_all(self) -> None:
        """Queue OCR for the files that have landed, first popup first.

        Order matters: the FIRST file — the one whose popup opens first — is
        read ON ITS OWN, so the popup the user is actually looking at gets the
        whole gateway and fills in as fast as possible. The rest of the batch
        is then sent TOGETHER the moment that first read finishes (or after
        :data:`_OCR_FIRST_HEAD_START` seconds if it is slow), so they are
        still all read simultaneously while the user works through the queue.
        Files that arrive after the batch was released are read immediately.

        Called from two places:
        - every file arrival (``_on_file_completed``, watcher thread);
        - when a popup opens (``_show_popup``) — a safety net for a file that
          arrived before the OCR pool was ready. (A popup whose file is still
          held back reads it anyway: the popup subscribes its own file to the
          pool, so the file being looked at never waits.)

        Submissions are deduped by the pool, and the cursor is lock-guarded
        because arrivals come from the watcher thread.
        """
        pool = getattr(self, "_ocr_pool", None)
        if pool is None:
            return
        head = None
        pending = None
        with self._ocr_lock:
            if not self._file_order:
                return
            if self._ocr_submitted == 0:
                head = self._file_order[0]
                self._ocr_submitted = 1
            elif self._ocr_released:
                pending = self._file_order[self._ocr_submitted:]
                self._ocr_submitted = len(self._file_order)
            else:
                return  # the first read is still going: batch stays held
        if head is not None:
            # Read the first file alone, then release the batch. The callback
            # fires on a worker thread when the read finishes (immediately
            # when the result is already cached or OCR has no API key).
            self._arm_ocr_first_head_start()
            try:
                pool.submit(head, self._on_first_ocr_done)
            except Exception as exc:
                print(f"[filepicker] OCR submit error: {exc}")
                self._release_ocr_rest()
            return
        for path in pending:
            try:
                pool.submit(path)
            except Exception as exc:
                print(f"[filepicker] OCR submit error: {exc}")

    def _arm_ocr_first_head_start(self) -> None:
        """Start the safety valve for the first (popup) file's read."""
        timer = threading.Timer(_OCR_FIRST_HEAD_START, self._release_ocr_rest)
        timer.daemon = True
        with self._ocr_lock:
            if self._ocr_released:
                return
            self._ocr_head_timer = timer
        timer.start()

    def _on_first_ocr_done(self, _result=None) -> None:
        """The first popup's read finished — send the rest of the batch."""
        self._release_ocr_rest()

    def _release_ocr_rest(self) -> None:
        """Allow the remaining files to be submitted (idempotent)."""
        with self._ocr_lock:
            if self._ocr_released:
                return
            self._ocr_released = True
            timer = self._ocr_head_timer
            self._ocr_head_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        self._submit_ocr_all()

    # ------------------------------------------------------------------
    def _handle_submit(self, payload: dict) -> None:
        # De-dup, BEFORE organizing — two questions, one dialog:
        #   * the exact output filename already exists in the sorted folders;
        #   * another file in the SAME Doc Type folder already carries this
        #     serial number ("check for duplicates based on serial number
        #     alone") — the same delivery note scanned twice usually lands on
        #     a slightly different name (another material, a wrong FY, the
        #     other status folder), which the exact-name check cannot see.
        # The user answers: Keep Both / Replace Old / Skip New File. Runs on
        # the main thread while _popup_active is still True, so no other popup
        # can appear above the question dialog.
        # A document always has a material; an empty payload must never reach
        # the organizer (it would produce a dangling "-" in the filename).
        materials = [m for m in (payload.get("materials") or [])
                     if str(m).strip()]
        if not materials:
            print(f"[filepicker] not saving {payload.get('file_path')}: "
                  "no material selected")
            try:
                self._set_status("Not saved — select at least one Material.")
            except Exception:
                pass
            return
        request = OrganizeRequest(
            source=payload["file_path"],
            company=payload["company"],
            client=payload["client"],
            site=payload["site"],
            doc_type=payload["doc_type"],
            materials=materials,
            materials_map=self.config.materials,
            serial=payload["serial"],
            # Financial year read from the document's Delivery Note No. and
            # editable in the popup (None -> today's year).
            fy=payload.get("fy"),
            status=payload["status"],
            root=Path(self.config.root_directory),
            initials_map=self.config.company_initials,
        )
        targets = []
        try:
            targets = output_paths(request)
            existing = [p for p in targets if p.exists()]
        except Exception as exc:
            print(f"[filepicker] duplicate check error (proceeding): {exc}")
            existing = []
        same_serial = []
        if getattr(self.config, "check_serial_duplicates", True):
            try:
                same_serial = [p for p in serial_duplicate_paths(request)
                               if p not in existing]
            except Exception as exc:
                print(f"[filepicker] serial duplicate check error "
                      f"(proceeding): {exc}")
                same_serial = []
        duplicates = existing + same_serial
        if duplicates:
            reason = "name" if existing else "serial"
            print(f"[filepicker] duplicate {reason} for {request.source.name}: "
                  + "; ".join(str(p) for p in duplicates[:5]))
            choice = ask_duplicate_action(
                self._root, request.source.name, duplicates[0],
                reason=reason, serial=request.serial, duplicates=duplicates,
            )
            if choice == "skip":
                # Skip New File: the filed copy wins, and the new download is
                # removed from the watch folder (the popup already released the
                # file, so nothing holds it open).
                if self._delete_original(request.source):
                    self._set_status(
                        f"Skipped — '{duplicates[0].name}' is already filed "
                        f"({reason}); new download deleted from watch folder."
                    )
                else:
                    self._set_status(
                        f"Skipped — '{duplicates[0].name}' is already filed "
                        f"({reason}); could not delete the new download "
                        "(still locked) — remove it manually."
                    )
                return
            if choice == "replace":
                # Delete the serial duplicates that are NOT one of the paths we
                # are about to write: those are overwritten in place, so the
                # old copy only disappears once the new file is safely there.
                victims = [p for p in duplicates if p not in targets] if targets else []
                if victims:
                    self._remove_duplicates(victims)
                request.replace = True
            # "keep": nothing is deleted — the filed copy keeps its name and
            # this one is written alongside it (resolve_collision adds _1 when
            # the name is identical).

        self._organize_active = True

        def run() -> None:
            try:
                self._organize(request)
            finally:
                self._organize_active = False

        threading.Thread(target=run, name="filepicker-organize", daemon=True).start()

    def _forget_handoff(self, path: Path) -> None:
        """Tell the watcher a path can be handed off again.

        The watcher remembers a path was handed off so modified events for the
        same download never open a second popup. A Skip deliberately leaves
        the file in the watch folder, so no delete event ever clears that
        memory: the next scan that re-used the same name (the user's scanner
        always writes dc.pdf / des.pdf / desc.pdf) was then silently ignored
        and its popup never opened until FilePicker was restarted. Clearing it
        on Skip (and after a save removed the original) makes the next
        document at that path pop up normally.
        """
        watcher = getattr(self, "_watcher", None)
        forget = getattr(watcher, "forget", None)
        if forget is None:
            return
        try:
            forget(Path(path))
        except Exception as exc:
            print(f"[filepicker] could not re-arm watcher for {path}: {exc}")

    def _handle_skip(self, path=None) -> None:
        self._set_status("Skipped — file left untouched in watch folder.")
        if path is not None:
            # Remember the exact document so the startup scan does not re-pop
            # it; new content at the same path has a different identity.
            try:
                skipmemory.remember(Path(path))
            except Exception:
                pass
            self._forget_handoff(Path(path))

    def _skip_all_pending(self, current_path: Path) -> List[Path]:
        """Collect and clear every pending popup file (current + queued).

        Called after the popup already closed itself, so the files can be
        deleted. Returns the paths in deletion order (current popup's file
        first, then the remaining queue).
        """
        pending = [Path(p) for p in list(self._popup_queue.queue)]
        try:
            while True:
                self._popup_queue.get_nowait()
        except queue.Empty:
            pass
        current = Path(current_path)
        if current not in pending:
            pending.insert(0, current)
        return pending

    def _handle_skip_all(self, current_path) -> None:
        """"Skip All & Delete": drop every queued popup and remove those files
        from the watch folder.

        The popup that triggered this already released itself (preview closed,
        window destroyed) before calling back — an open popup holds the file
        open on Windows and would block the deletion. Deletion runs on a
        background thread with the same in-use retry as the normal flow.
        """
        paths = self._skip_all_pending(Path(current_path))

        def work() -> None:
            removed = 0
            for p in paths:
                if self._delete_original(p):
                    removed += 1
                try:
                    if p.exists():
                        skipmemory.remember(p)   # lock kept it: don't re-pop
                    else:
                        skipmemory.forget(p)
                except Exception:
                    pass
                # Re-arm the path whatever happened: a file still locked in the
                # folder must be able to pop up again when re-scanned, and a
                # deleted one can be re-written at any moment.
                self._forget_handoff(p)
            if removed == len(paths):
                self._set_status(
                    f"Skipped all — {removed} file(s) removed from watch folder."
                )
            else:
                self._set_status(
                    f"Skipped all — removed {removed}/{len(paths)} file(s) "
                    "(some were still locked; remove them manually)."
                )

        threading.Thread(
            target=work, name="filepicker-skip-all-delete", daemon=True
        ).start()

    def _organize(self, request: OrganizeRequest) -> None:
        source = request.source
        result = organize(request)

        if result.success:
            # Original temporary download is deleted only after all copies
            # succeeded. On Windows the file may briefly be "in use" by another
            # program, so retry for a short while before giving up.
            if not self._delete_original(source):
                # The original is still in the watch folder (locked by another
                # program). Re-arm its path so the next scan that reuses the
                # name — or a later retry — is still handed off.
                try:
                    skipmemory.remember(source)   # saved already: don't re-pop
                except Exception:
                    pass
                self._forget_handoff(source)
                return
            # The original is gone, so a later download may re-use this name:
            # clear the watcher's hand-off memory explicitly (a network drive
            # can miss the delete event, and a re-used name would otherwise
            # never open its popup).
            try:
                skipmemory.forget(source)
            except Exception:
                pass
            self._forget_handoff(source)
            # The file was saved — only now may config changes made while
            # filling the popup (new sites/clients/materials/...) be pushed
            # to GitHub ("no config push unless a file is saved").
            try:
                pushed = self.config.flush_pending_push()
                if pushed:
                    print("[filepicker] pushing config additions to GitHub (file saved)")
            except Exception as exc:
                print(f"[filepicker] pending config push error: {exc}")
            n = len(result.destinations)
            self._set_status(f"Saved to {n} folder(s): {', '.join(str(d) for d in result.destinations)}")
        else:
            self._set_status("ERROR: " + "; ".join(result.errors))

    def _remove_duplicates(self, paths: List[Path]) -> None:
        """Delete the already-filed files the user chose to REPLACE.

        Called only from the duplicate dialog's "Replace" answer, and only for
        files that are not one of the paths about to be written (those are
        overwritten in place, so the old copy disappears only once the new one
        is safely there). A file that cannot be deleted (locked, read-only) is
        reported and left alone — the new file is still saved, so nothing is
        lost, but the user is told what remains.
        """
        for path in paths:
            try:
                path.unlink()
                print(f"[filepicker] replaced (deleted) {path}")
            except OSError as exc:
                print(f"[filepicker] could not delete the duplicate {path}: {exc}")
                self._set_status(
                    f"Could not delete the old copy {path.name} ({exc}) — "
                    "the new file is saved next to it"
                )

    @staticmethod
    def _delete_original(source: Path) -> bool:
        """Delete the watch-folder original, retrying while it is in use.

        Returns True when deleted (or already gone). If it is still locked
        after retries (e.g. another program has it open), the copy has already
        been made, so the user can delete it manually.
        """
        for _ in range(5):
            try:
                source.unlink(missing_ok=True)
                return True
            except PermissionError:
                time.sleep(0.3)  # wait for the lock to be released
            except OSError as exc:
                print(f"[filepicker] could not delete original: {exc}")
                return False
        print(f"[filepicker] original still in use by another program; "
              f"left in watch folder: {source}")
        return False

    def _set_status(self, message: str) -> None:
        print(f"[filepicker] {message}")

    # ------------------------------------------------------------------
    def _is_busy(self) -> bool:
        """True while the app is processing files and must not be interrupted."""
        return (
            self._popup_active
            or self._organize_active
            or not self._popup_queue.empty()
        )

    def _maybe_install_update(self) -> None:
        """Stage an update install once the app is fully idle.

        Called from the main-thread poll loop. A staged update is downloaded
        immediately when detected, but the swap (which replaces the running exe
        and exits) only happens after every file has been processed. The user is
        shown a brief "updating" notice, then the update is applied
        automatically.
        """
        if (self._pending_update is None
                or self._is_busy()
                or self._update_dialog_open):
            return
        update, staged = self._pending_update
        self._update_dialog_open = True
        self._show_updating_dialog(update, staged)

    def _show_updating_dialog(self, update: dict, staged) -> None:
        """Show a brief informational notice, then auto-apply the update."""
        win = ctk.CTkToplevel(self._root)
        win.title(f"FilePicker v{VERSION} — Updating")
        win.geometry("460x200")
        win.configure(fg_color=_BG)
        win.transient(self._root)
        win.attributes("-topmost", True)

        ctk.CTkLabel(
            win, text="🔄 Updating FilePicker",
            font=ctk.CTkFont(size=16, weight="bold"), text_color=_TEXT,
        ).pack(pady=(26, 10))
        ctk.CTkLabel(
            win,
            text=f"Applying version {update['version']}.\n"
                 "The app will restart automatically.",
            font=ctk.CTkFont(size=13), text_color=_TEXT_MUTED, justify="center",
        ).pack(pady=(0, 8))

        def go() -> None:
            win.destroy()
            self._finish_update(update, staged)

        # Auto-apply shortly so the user sees the notice without any click.
        # Closing the window early also triggers the install.
        win.after(_UPDATE_APPLY_DELAY_MS, go)
        win.protocol("WM_DELETE_WINDOW", go)
        win.lift()
        win.focus_force()

    def _finish_update(self, update: dict, staged) -> None:
        """Perform the actual swap + relaunch after the user confirms."""
        self._update_dialog_open = False
        self._pending_update = None
        if _config_is_shared(getattr(self, "config", None)):
            # Belt and braces: nothing may replace the exe everybody runs from
            # the server folder (see _schedule_update_checks / _check_update_now).
            print("[filepicker] refusing to self-update a shared install — "
                  "replace the server copy instead")
            self._set_status("Shared install — update the server copy")
            return
        try:
            from updater import install_update
            print(f"[filepicker] idle; installing update {update['version']}…")
            ok = install_update(update, staged)
            if not ok:
                # install_update aborted (e.g. the exe is locked); never leave
                # the user thinking it worked.
                print(f"[filepicker] update install FAILED ({update['version']}).")
                self._note_update_failure(update["version"])
                self._show_update_failed(update)
        except Exception as exc:
            print(f"[filepicker] install error: {exc}")
            self._note_update_failure(update["version"])
            try:
                self._show_update_failed(update, str(exc))
            except Exception:
                pass

    def _note_update_failure(self, version: str) -> None:
        """Back off after a failed install instead of re-downloading forever."""
        attempts, _next_at = self._update_retries.get(version, (0, 0.0))
        attempts += 1
        delay = _UPDATE_RETRY_BACKOFF[
            min(attempts - 1, len(_UPDATE_RETRY_BACKOFF) - 1)]
        self._update_retries[version] = (attempts, time.monotonic() + delay)
        print(f"[filepicker] update {version} could not be installed "
              f"({attempts}x); next automatic attempt in {delay / 60:.0f} min "
              f"(the tray's Check for updates retries immediately)")

    def _update_retry_blocked(self, version: str) -> Optional[float]:
        """Seconds left before another automatic install attempt (None = now)."""
        entry = self._update_retries.get(version)
        if not entry:
            return None
        _attempts, next_at = entry
        remaining = next_at - time.monotonic()
        return remaining if remaining > 0 else None

    def _show_update_failed(self, update: dict, detail: str = "") -> None:
        """Surface a failed update so it is never a silent no-op."""
        win = ctk.CTkToplevel(self._root)
        win.title(f"FilePicker v{VERSION} — Update Failed")
        win.geometry("480x300")
        win.configure(fg_color=_BG)
        win.transient(self._root)
        win.attributes("-topmost", True)

        msg = (f"Could not install {update['version']}.\n"
               "The app is still on the current version.")
        if detail:
            msg += f"\n\n{detail}"

        ctk.CTkLabel(
            win, text="⚠ Update Failed", font=ctk.CTkFont(size=16, weight="bold"),
            text_color=_DANGER,
        ).pack(pady=(20, 8))
        ctk.CTkLabel(
            win, text=msg, font=ctk.CTkFont(size=13), text_color=_TEXT_MUTED,
            justify="center", wraplength=420,
        ).pack(pady=(0, 10))
        ctk.CTkLabel(
            win,
            text="What to do: quit FilePicker (tray → Quit) and start it again.\n"
                 "Its startup cleanup removes the leftover .old file, and the\n"
                 "next check installs the update.",
            font=ctk.CTkFont(size=11), text_color=_TEXT_MUTED,
            justify="center", wraplength=420,
        ).pack(pady=(0, 10))
        ctk.CTkButton(
            win, text="OK", width=120, height=34, command=win.destroy,
            fg_color=_ACCENT, hover_color=_ACCENT_HOVER, text_color="#ffffff",
        ).pack(pady=(0, 14))
        win.lift()
        win.focus_force()

    # ------------------------------------------------------------------
    def run(self) -> None:
        self._run_started_at = time.monotonic()
        self._last_ui_tick = self._run_started_at
        self._build_root()
        # Finish any interrupted in-place update: the process that applied an
        # update swaps the exe and exits; the freshly launched process must
        # remove the leftover `.old` files and retry file copies that were
        # locked while the old process was still alive.
        try:
            from updater import resume_pending_update
            if getattr(sys, "frozen", False) or bool(getattr(sys, "nuitka_standalone", False)):
                app_dir = Path(sys.executable).resolve().parent
            else:
                app_dir = Path(__file__).resolve().parent
            resume_pending_update(app_dir)
        except Exception as exc:
            print(f"[filepicker] update resume error: {exc}")
        self._cleanup_old_files()
        self._schedule_old_cleanup_retries()
        self._show_update_notice_if_any()

        # Background OCR pool: EVERY file that lands is read immediately, all
        # together (up to _OCR_MAX simultaneous vision calls), so each popup
        # opens with its fields already filled.
        if self.config.enable_ocr:
            self._start_ocr_pool()
        else:
            # Never silent: a later "OCR didn't run" is diagnosable from the
            # log alone (this flag reads LOCAL config.json only).
            print('[filepicker] OCR disabled — "enable_ocr" is false/missing '
                  "in config.json (set it to true to auto-fill delivery notes)")

        watch_dir = self.config.watch_directory
        self._watcher = None
        self._start_watcher_when_ready(watch_dir)
        # Files a wedged previous copy was still holding (takeover): the
        # watcher only reacts to NEW events, so queue these explicitly.
        if self._handoff_paths:
            handed = list(self._handoff_paths)
            self._handoff_paths = []
            print(f"[filepicker] resuming {len(handed)} file(s) handed over by "
                  f"the previous copy: "
                  f"{', '.join(getattr(p, 'name', str(p)) for p in handed)}")
            for pending in handed:
                try:
                    self._queue_resumed(pending)
                except Exception as exc:
                    print(f"[filepicker] could not resume handed-over "
                          f"{getattr(pending, 'name', pending)}: {exc}")

        self._root.after(_POPUP_POLL_MS, self._poll_popups)
        # Files already in the watch folder when we start (landed while the app
        # was closed/restarting, or read by a copy that could never show them):
        # the watcher only sees NEW events, so scan once shortly after it is up.
        self._root.after(_STARTUP_SCAN_MS, self._resume_recent_watch_folder)
        # Heartbeat + wake service run even while a popup is open: wait_window()
        # keeps pumping after() ticks, so the single-instance lock stays fresh
        # and a second launch can ask us to re-raise the popup.
        self._root.after(_HEARTBEAT_MS, self._heartbeat_tick)
        self._schedule_update_checks()
        # Push FilePicker.log + FilePicker.trace.log to the repo's single
        # rolling logs/FilePicker.log (3-day window): ~1 min after startup,
        # then hourly. On its own daemon thread — never on the popup loop.
        self._start_log_sync()
        # NOTE: no background config pull — the config is fetched only when a
        # popup opens (see popup._start_config_poll). A periodic pull would
        # fight the user edit/push workflow (it kept reverting hand-made
        # deletions and raced the tray push).
        self._start_watchdog()
        # Lock heartbeat + wake-file polling off the UI thread (no
        # %LOCALAPPDATA% I/O on the popup loop; see _instance_io_loop).
        if getattr(self, "_instance", None) is not None:
            self._instance_io_thread = threading.Thread(
                target=self._instance_io_loop,
                name="filepicker-instance-io", daemon=True)
            self._instance_io_thread.start()
        # The tray is deliberately started OFF the UI thread: pystray does
        # Windows shell/ctypes work and imports on its first use, and nothing
        # there (or a slow antivirus scan of it) may delay or block the popup
        # loop. The icon itself already runs in its own thread; menu actions
        # and callbacks are marshalled to the UI thread through _ui_commands.
        threading.Thread(target=self._start_tray,
                         name="filepicker-tray-start", daemon=True).start()
        print("[filepicker] main loop starting — popup loop armed")
        trace("main loop starting")
        try:
            self._root.mainloop()
        finally:
            trace("main loop exited")
            print("[filepicker] main loop exited")
            self._watchdog_stop.set()
            self._log_sync_stop.set()
            watcher = self._watcher
            if watcher is not None:
                watcher.stop()
            self._stop_tray()
            if self._ocr_pool is not None:
                try:
                    self._ocr_pool.shutdown()
                except Exception:
                    pass

    def _start_watcher_when_ready(self, watch_dir: str) -> None:
        """Start the folder watcher as soon as the watch folder exists.

        The watch folder is normally a mapped network drive (``Z:\\Unsorted``)
        and Windows launches auto-start programs BEFORE it reconnects mapped
        drives. The old code called ``mkdir()`` on that path during startup, so
        at login it raised FileNotFoundError, the controller died on the spot
        and the app never came up — which looks exactly like "auto-start does
        not work", while starting it by hand (drive already connected) worked
        perfectly. The watcher is therefore started from a background thread
        that waits for the folder, so the app always comes up and starts
        watching the moment the drive appears.

        On a shared install the folder is also published to the colleague
        registry (and the current one retired) BEFORE the watcher starts, so the
        ownership guard is in place before the first file can arrive. The
        generation counter makes a folder switch from the tray safe: a worker
        that was waiting for the old folder stops instead of starting a second
        watcher.
        """
        self._watch_dir = str(watch_dir)
        generation = self._watch_generation
        self._publish_watch_folder(watch_dir)

        def _worker() -> None:
            logged = 0
            for attempt in range(1, _WATCH_DIR_ATTEMPTS + 1):
                if generation != self._watch_generation:
                    return  # the folder was changed from the tray meanwhile
                try:
                    Path(watch_dir).mkdir(parents=True, exist_ok=True)
                    watcher = DownloadWatcher(
                        watch_directory=watch_dir,
                        on_completed=self._on_file_completed,
                        # How long a finished file waits before its popup
                        # opens (config: popup_delay_seconds, default 1.0s).
                        # The watcher still requires the file to be unlocked,
                        # so a download in progress never pops up early.
                        stable_window=self.config.popup_delay_seconds,
                    )
                    watcher.start()
                except Exception as exc:
                    # Only the first few failures and then an occasional
                    # reminder: a drive that is slow to mount must not fill
                    # the log with the same line every 10 seconds.
                    if logged < 3 or attempt % 30 == 0:
                        print(f"[filepicker] watch folder {watch_dir} is not "
                              f"available yet ({exc}) — retrying "
                              f"({attempt}/{_WATCH_DIR_ATTEMPTS})")
                        logged += 1
                    time.sleep(_WATCH_DIR_RETRY_DELAY)
                    continue
                if generation != self._watch_generation:
                    # Superseded while the folder was being mounted: drop this
                    # watcher instead of leaving two of them running.
                    try:
                        watcher.stop()
                    except Exception:
                        pass
                    return
                self._watcher = watcher
                self._set_status(
                    f"Watching {watch_dir} for completed downloads…")
                print(f"[filepicker] watching {watch_dir} for completed "
                      f"downloads (attempt {attempt})")
                return
            print(f"[filepicker] gave up waiting for {watch_dir} after "
                  f"{_WATCH_DIR_ATTEMPTS * _WATCH_DIR_RETRY_DELAY / 60:.0f} "
                  f"minutes — check that the drive is connected, then restart "
                  f"FilePicker")
            self._set_status(f"Watch folder {watch_dir} is unavailable — "
                             f"restart FilePicker once the drive is connected")

        threading.Thread(target=_worker, daemon=True,
                         name="filepicker-watch-start").start()

    # ------------------------------------------------------------------
    # Per-person watch folder (shared install)
    # ------------------------------------------------------------------
    def _publish_watch_folder(self, watch_dir: str) -> None:
        """Tell colleagues which folder this copy watches (shared install only).

        Also warns (once per colleague) when somebody else watches exactly the
        same folder: two copies watching one folder means both pop up for every
        file, which is precisely what a shared install is meant to avoid.
        """
        if not _config_is_shared(getattr(self, "config", None)):
            return
        try:
            self._registry.publish(watch_dir, self.config.root_directory, VERSION)
            entries = self._registry.entries()
            from localsettings import same_folder_users
            for entry in same_folder_users(watch_dir, entries):
                key = str(entry.get("_key") or entry.get("watch_directory"))
                if key in self._same_folder_warned:
                    continue
                self._same_folder_warned.add(key)
                who = entry.get("user") or "a colleague"
                where = entry.get("machine") or "another PC"
                print(f"[filepicker] WARNING: {who} on {where} watches the SAME "
                      f"folder ({watch_dir}) — you will both get a popup for "
                      f"every file there. Use the tray's 'Change watch folder…' "
                      f"to give each person their own folder.")
                self._set_status(
                    f"Note: {who} also watches {watch_dir} — set your own "
                    f"folder from the tray")
        except Exception as exc:
            print(f"[filepicker] could not publish this watch folder: {exc}")

    def _restart_watcher(self, watch_dir: str) -> None:
        """Point the watcher at a different folder (tray → Change watch folder)."""
        self._watch_generation += 1
        watcher = self._watcher
        self._watcher = None
        if watcher is not None:
            try:
                watcher.stop()
            except Exception as exc:
                print(f"[filepicker] could not stop the old watcher: {exc}")
        print(f"[filepicker] watch folder changed to {watch_dir}")
        self._start_watcher_when_ready(watch_dir)

    def _change_watch_folder(self) -> None:
        """Tray → "Change watch folder…" (per person on a shared install).

        The chosen folder is remembered for this Windows account only, so
        colleagues running the same exe from the same server folder keep theirs.
        """
        try:
            from setup import choose_watch_folder
        except Exception as exc:
            self._set_status(f"Watch-folder dialog unavailable: {exc}")
            return
        current = self.config.watch_directory
        chosen = choose_watch_folder(
            initial=current,
            heading="Where do YOUR files land?",
            note=("Pick the folder this PC's scanned or downloaded files land in.\n"
                  "The popup will then open on this PC only — colleagues running "
                  "FilePicker from the same folder keep their own."),
            button="Save & watch this folder",
        )
        if not chosen or chosen == current:
            return
        self.config.set_watch_directory(chosen)
        self._restart_watcher(chosen)
        self._set_status(f"Watching {chosen} from now on")

    def _watch_label(self) -> str:
        """Tray label showing the folder this copy watches (live)."""
        folder = self._watch_dir or self.config.watch_directory or "not set"
        return f"Watching: {folder}"

    # ------------------------------------------------------------------
    # Tray icon + manual update
    # ------------------------------------------------------------------
    def _start_tray(self) -> None:
        started = time.monotonic()
        try:
            from tray import TrayIcon
            self._tray = TrayIcon(
                on_check_update=self._tray_check_update,
                on_quit=self._tray_quit,
                on_force_sync=self._tray_force_sync,
                on_force_push=self._tray_force_push,
                on_toggle_startup=self._tray_toggle_startup,
                on_change_watch=self._tray_change_watch,
                startup_enabled=self._auto_start_enabled,
                watch_label=self._watch_label,
                shared_install=_config_is_shared(getattr(self, "config", None)),
                ocr_models=self._ocr_model_entries(),
                ocr_model=lambda: self.config.ocr_model,
                on_set_ocr_model=self._tray_set_ocr_model,
            )
            self._tray.start()
            print(f"[filepicker] tray icon ready in "
                  f"{(time.monotonic() - started) * 1000:.0f} ms")
        except Exception as exc:
            print(f"[filepicker] tray start error: {exc}")

    def _auto_start_enabled(self) -> bool:
        """Whether auto-start is switched on (tray menu label; never raises)."""
        try:
            return bool(self.config.auto_start)
        except Exception:
            return False

    def _stop_tray(self) -> None:
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass

    # -- OCR pool + model switching (tray menu) -----------------------------
    def _ocr_model_entries(self) -> list:
        """Every model the tray offers, each labelled with its provider."""
        try:
            from ocr import OCR_PROVIDERS, ocr_models
        except Exception:
            return []
        entries = []
        for name, spec in OCR_PROVIDERS.items():
            for entry in ocr_models(name):
                item = dict(entry)
                item["provider"] = name
                item["provider_label"] = spec.get("label") or name
                entries.append(item)
        return entries

    def _start_ocr_pool(self) -> None:
        """(Re)create the background OCR pool from the config as it is NOW.

        Called at startup and again after the tray switches model, so the next
        download is read by the new model without restarting the app.
        """
        try:
            from ocr import OcrPool
            pool = OcrPool(
                token=self.config.ocr_token,
                model=self.config.ocr_model,
                api_base=self.config.ocr_api_base,
                provider=self.config.ocr_provider,
                # How hard the model may think before answering. Thinking is
                # ON by default on these APIs and its chain of thought is what
                # made a read take 30s+ (see ocr.OCR_THINKING); "off" is the
                # default, and each model gets the cheapest effort IT defines
                # (GLM has no "none", so off means "low" there).
                thinking=self.config.ocr_thinking,
            )
        except Exception as exc:
            print(f"[filepicker] OCR pool init error: {exc}")
            self._ocr_pool = None
            return
        self._ocr_pool = pool
        if pool.available:
            self._set_status(
                f"OCR enabled — every delivery note is read on arrival "
                f"({_OCR_MAX} at once)")
        else:
            self._set_status("OCR enabled but no API key found")
        print(f"[filepicker] OCR pool ready (provider={self.config.ocr_provider}, "
              f"model={self.config.ocr_model}, concurrent={_OCR_MAX}, "
              f"thinking={self.config.ocr_thinking}, "
              f"token={'yes' if pool.available else 'MISSING'})")

    def _stop_ocr_pool(self) -> None:
        """Stop the old pool (in-flight reads finish, queued ones are dropped)."""
        pool = getattr(self, "_ocr_pool", None)
        self._ocr_pool = None
        if pool is not None:
            try:
                pool.shutdown()
            except Exception:
                pass

    def _tray_set_ocr_model(self, model_id: str) -> None:
        # Called from the pystray thread; marshal onto the Tk main thread.
        self._ui_commands.put(f"set_ocr_model:{model_id}")

    def _set_ocr_model_now(self, model_id: str) -> None:
        """Tray → switch the OCR model, then read with it immediately."""
        try:
            from ocr import model_spec, provider_for_model, provider_spec
        except Exception as exc:
            self._set_status(f"OCR model switch unavailable: {exc}")
            return
        provider = provider_for_model(model_id) or self.config.ocr_provider
        if not self.config.set_ocr_model(model_id):
            self._set_status(f"OCR model not changed: {model_id}")
            print(f"[filepicker] OCR model switch refused: {model_id}")
            return
        label = (model_spec(model_id, provider) or {}).get("label") or model_id
        efforts = (model_spec(model_id, provider) or {}).get("efforts") or []
        self._stop_ocr_pool()
        if self.config.enable_ocr:
            self._start_ocr_pool()
        self._set_status(f"OCR model → {label} ({provider_spec(provider)['label']})")
        print(f"[filepicker] OCR model switched to {model_id} "
              f"(provider={provider}, efforts={'/'.join(efforts) or 'default'}); "
              f"next reads use it")
        try:
            if getattr(self, "_tray", None) is not None:
                self._tray.refresh()
        except Exception:
            pass

    def _tray_check_update(self) -> None:
        # Called from the pystray thread; marshal onto the Tk main thread.
        self._ui_commands.put("check_update")

    def _tray_force_sync(self) -> None:
        # Called from the pystray thread; marshal onto the Tk main thread.
        self._ui_commands.put("force_sync")

    def _tray_force_push(self) -> None:
        # Called from the pystray thread; marshal onto the Tk main thread.
        self._ui_commands.put("push_config")

    def _tray_toggle_startup(self) -> None:
        # Called from the pystray thread; marshal onto the Tk main thread.
        self._ui_commands.put("toggle_startup")

    def _tray_change_watch(self) -> None:
        # Called from the pystray thread; marshal onto the Tk main thread.
        self._ui_commands.put("change_watch")

    def _toggle_auto_start(self) -> None:
        """Tray → turn "launch at Windows login" on or off.

        Writes the choice to config.json and immediately installs/removes the
        Windows entries, so the tray label (which reads the live state) is
        never out of step with reality.
        """
        try:
            import startup
        except Exception as exc:
            self._set_status(f"Auto-start unavailable: {exc}")
            return
        wanted = not self.config.auto_start
        self.config.set_auto_start(wanted)
        if wanted:
            ok = startup.install() and startup.verify()
            self._set_status(
                "Auto-start at login: ON" if ok
                else "Auto-start could NOT be enabled — see the log")
        else:
            startup.remove()
            self._set_status("Auto-start at login: OFF")
        print(f"[filepicker] auto-start toggled to {wanted} ({startup.state()})")

    def _tray_quit(self) -> None:
        self._ui_commands.put("quit")

    def _force_sync_now(self) -> None:
        """Manual "Force sync with repo" from the tray.

        Replaces the local catalog with the GitHub config (deletions
        included) on a background thread, then refreshes the open popup if
        anything changed.
        """
        def work() -> None:
            try:
                sync_result = self.config.force_sync_from_github(timeout=10.0)
                if sync_result is None:
                    print("[filepicker] force sync FAILED (could not fetch repo config)")
                    return
                if not sync_result:
                    print("[filepicker] force sync: local config already matches repo")
                    return

                def done() -> None:
                    popup = getattr(self, "_current_popup", None)
                    if popup is not None:
                        try:
                            if popup.window.winfo_exists():
                                popup.refresh_from_config()
                        except Exception as exc:
                            print(f"[filepicker] force sync refresh error: {exc}")
                    print("[filepicker] force sync applied: local catalog now matches repo")

                try:
                    self._root.after(0, done)
                except Exception:
                    pass
            except Exception as exc:
                print(f"[filepicker] force sync error: {exc}")

        threading.Thread(target=work, name="filepicker-force-sync", daemon=True).start()

    def _push_config_now(self) -> None:
        """Manual "Push local config to GitHub" from the tray.

        The opposite of Force sync: deletes what is on GitHub and replaces it
        with THIS machine's local config (current sites, clients, companies,
        materials, doc types — deletions included) on a background thread.
        Failures are surfaced in a dialog so a refused push is never a
        silent "nothing happened".
        """
        def work() -> None:
            try:
                ok = self.config.force_push_to_github(
                    reason="FilePicker: tray push — replace remote with local"
                )
                if ok:
                    self._set_status(
                        "Pushed local config to GitHub (remote replaced)."
                    )
                else:
                    self._set_status(
                        "Push FAILED — see the log for the reason "
                        "(token / enable_github_push / empty config)."
                    )

                    def show_error() -> None:
                        try:
                            import tkinter.messagebox as mb
                            mb.showerror(
                                "FilePicker — Config Push Failed",
                                "The local config could NOT be pushed to "
                                "GitHub.\n\n"
                                "Check FilePicker.log for the exact reason "
                                "(missing FILEPICKER_GITHUB_TOKEN / "
                                "github_token.txt, enable_github_push set to "
                                "false, or an empty/broken local config.json).",
                                parent=self._root,
                            )
                        except Exception:
                            pass

                    try:
                        self._root.after(0, show_error)
                    except Exception:
                        pass
            except Exception as exc:
                print(f"[filepicker] tray push error: {exc}")

        threading.Thread(target=work, name="filepicker-tray-push", daemon=True).start()

    def _check_update_now(self) -> None:
        """Manual 'Check for updates' from the tray (runs on the main thread).

        A manual check always tries immediately: it clears any install-failure
        backoff for the version it finds, so the user is never told to wait.
        On a SHARED install it only *reports*: replacing the exe everybody runs
        from the server folder is the admin's job, done when nobody is running
        it — never a self-update in the middle of somebody's working day.
        """
        try:
            from updater import check_for_update, download_update
            update = check_for_update(strict=False)
            if not update:
                self._set_status("Already up to date.")
                return
            if _config_is_shared(getattr(self, "config", None)):
                self._set_status(
                    f"Update {update['version']} available — this is a shared "
                    f"install: update the server copy")
                print(f"[filepicker] shared install: update {update['version']} "
                      f"available but NOT installed here — replace the files in "
                      f"{self.config.path.parent} when nobody is running "
                      f"FilePicker")
                self._show_shared_update_notice(update)
                return
            self._update_retries.pop(update["version"], None)
            staged = download_update(update)
            if staged:
                self._pending_update = (update, staged)
                print(f"[filepicker] update {update['version']} downloaded; installing…")
                self._maybe_install_update()
            else:
                self._set_status("Update download failed.")
        except Exception as exc:
            print(f"[filepicker] manual update error: {exc}")

    def _show_shared_update_notice(self, update: dict) -> None:
        """Tell the user (once per click) that the server copy needs updating."""
        def show() -> None:
            try:
                import tkinter.messagebox as mb
                mb.showinfo(
                    "FilePicker — Shared install",
                    f"Version {update['version']} is available.\n\n"
                    "This copy runs from a shared folder, so it will NOT update "
                    "itself (other people are using the same files).\n\n"
                    "Ask whoever looks after the server folder to replace the "
                    "FilePicker files there — best when nobody is running it.",
                    parent=self._root,
                )
            except Exception:
                pass

        try:
            self._root.after(0, show)
        except Exception:
            pass

    def _schedule_update_checks(self) -> None:
        """Check for updates periodically, without blocking the UI.

        The network check (and download) run on a background thread so the
        popup loop never stalls. Only when a genuinely newer build is found do
        we stage it and (once idle) show the updating dialog — never when the
        app is already on the latest version.

        On a SHARED install the automatic check is skipped entirely: the exe in
        the server folder is shared by everybody, so updating it is a deliberate
        admin action (the tray's manual check reports the available version).
        """
        if _config_is_shared(getattr(self, "config", None)):
            print("[filepicker] shared install — automatic updates are OFF; "
                  "update the server copy to move everybody to a new version "
                  "(the tray's 'Check for updates' reports what is available)")
            return
        try:
            from updater import CHECK_INTERVAL, check_for_update, download_update

            def check() -> None:
                # If an update is already staged and waiting for idle, skip
                # re-checking until it has been installed.
                if self._pending_update is not None:
                    try:
                        self._root.after(int(CHECK_INTERVAL * 1000), check)
                    except Exception:
                        pass
                    return

                def work() -> None:
                    try:
                        update = check_for_update()
                        if not update:
                            return
                        blocked = self._update_retry_blocked(update["version"])
                        if blocked is not None:
                            print(f"[filepicker] update {update['version']} is in "
                                  f"backoff after a failed install; next attempt "
                                  f"in {blocked / 60:.0f} min")
                            return
                        staged = download_update(update)
                        if staged:
                            self._root.after(0, lambda: self._stage_update(update, staged))
                    except Exception as exc:
                        print(f"[filepicker] updater check error: {exc}")

                threading.Thread(target=work, name="filepicker-updater", daemon=True).start()
                try:
                    self._root.after(int(CHECK_INTERVAL * 1000), check)
                except Exception:
                    pass

            self._root.after(1000, check)  # first check shortly after start
        except Exception as exc:
            print(f"[filepicker] updater unavailable: {exc}")

    def _start_log_sync(self) -> None:
        """Start the hourly log upload (logpush.py) on its own daemon thread.

        The compiled app uploads this copy's logs to the repo's single rolling
        ``logs/FilePicker.log`` (last 3 days, all copies merged) about a minute
        after startup and then hourly. A source checkout (``python main.py``)
        stays off unless ``FILEPICKER_LOG_PUSH=1``, so dev runs and tests never
        touch the repo; ``python main.py --push-logs`` pushes once explicitly.

        Nothing here may disturb the popup loop: the thread only reads the log
        files and calls the GitHub API, and every failure is swallowed into a
        log line.
        """
        try:
            if self._log_sync_thread is not None:
                return
            if not logpush.push_enabled(self.config):
                reason = logpush.disabled_reason(self.config)
                if logpush.is_compiled() or os.environ.get("FILEPICKER_LOG_PUSH"):
                    print(f"[logpush] hourly log push is off — {reason}")
                trace(f"logpush off: {reason}")
                return
            self._log_sync_stop.clear()
            thread = threading.Thread(
                target=logpush.run_hourly,
                kwargs={"stop": self._log_sync_stop, "config": self.config,
                        "echo": print},
                name="filepicker-log-push", daemon=True)
            self._log_sync_thread = thread
            thread.start()
            print(f"[logpush] hourly log push armed — {logpush.remote_display()} "
                  f"(last {logpush.RETENTION_DAYS} days; first push in "
                  f"{int(logpush.INITIAL_DELAY)}s, then every "
                  f"{int(logpush.SYNC_INTERVAL // 60)} min)")
            trace(f"logpush armed: {logpush.remote_display()}")
        except Exception as exc:
            print(f"[logpush] log push unavailable: {exc}")

    def _stage_update(self, update: dict, staged) -> None:
        """Record a staged update (main thread) and apply once idle."""
        self._pending_update = (update, staged)
        print(
            f"[filepicker] update {update['version']} downloaded; "
            "will install once all files are processed"
        )


def _ensure_personal_watch_folder(config: ConfigManager) -> None:
    """Give THIS person their own watch folder on a SHARED install.

    Everybody running the exe from the server folder shares one config.json, so
    it can only hold ONE watch folder — which would make every copy pop up for
    every file. The folder therefore comes from, in order:

    1. this person's own settings file (chosen once, remembered per Windows
       account, and changeable any time from the tray);
    2. a folder the admin pre-assigned in the shared config.json's
       ``watch_directories`` map (no dialog at all — best for a rollout);
    3. a one-time question on this machine, pre-filled with the shared default.

    Cancelling keeps the shared default (the ownership guard in the controller
    still keeps colleagues' files out of this copy's popups).
    """
    try:
        from localsettings import assigned_watch_folder, current_machine, current_user
        from setup import choose_watch_folder
    except Exception as exc:
        print(f"[filepicker] watch-folder setup unavailable: {exc}")
        return

    mine = config.local_override("watch_directory")
    if mine:
        print(f"[filepicker] shared install — your watch folder: {mine}")
        return

    assigned = assigned_watch_folder(config.watch_directories)
    if assigned:
        config.set_watch_directory(assigned)
        print(f"[filepicker] shared install — watch folder assigned to "
              f"{current_user()}@{current_machine()} in config.json: {assigned}")
        return

    shared_default = str(config.load().get("watch_directory", "") or "")
    # Asked and declined once already for this same shared default? Do not nag
    # at every login — the tray's "Change watch folder…" is always there. A
    # *changed* shared default asks again (it is a different question).
    if config.local_setting("watch_folder_declined_for") == shared_default:
        print(f"[filepicker] shared install — keeping the shared default "
              f"{shared_default or '(none)'} (you declined the folder question; "
              f"tray → 'Change watch folder…' to set your own)")
        return
    print(f"[filepicker] shared install — asking {current_user()}@"
          f"{current_machine()} for their own watch folder "
          f"(shared default: {shared_default or 'none'})")
    chosen = choose_watch_folder(
        initial=shared_default,
        heading="Where do YOUR files land?",
        note=("FilePicker is running from a shared folder, so every person has "
              "their own watch folder.\nPick the folder YOUR scanned or "
              "downloaded files land in — the popup then opens on this PC only, "
              "never on a colleague's."),
        button="Save & start watching",
    )
    if chosen:
        config.set_watch_directory(chosen)
        config.set_local_setting("watch_folder_declined_for", None)
        print(f"[filepicker] shared install — watch folder set to {chosen} "
              f"(remembered for {current_user()}@{current_machine()})")
    else:
        config.set_local_setting("watch_folder_declined_for", shared_default)
        print("[filepicker] shared install — no folder chosen; using the shared "
              f"default {shared_default or '(none)'}. Files dropped inside a "
              "colleague's own folder are ignored here; set your own folder any "
              "time from the tray's 'Change watch folder…'")


def main() -> None:
    # Handle one-shot CLI flags before file logging so console output is visible
    # (file logging redirects stdout to FilePicker.log).
    args = sys.argv[1:]
    if "--install-startup" in args:
        from startup import install
        print("Auto-start installed." if install() else "Failed to install auto-start.")
        return
    if "--remove-startup" in args:
        from startup import remove
        print("Auto-start removed." if remove() else "Failed to remove auto-start.")
        return
    if "--check-startup" in args:
        from startup import verify
        print("Auto-start verified and ready." if verify()
              else "Auto-start NOT working (shortcut missing or stale).")
        return
    if "--push-config" in args:
        cfg = ConfigManager()
        cfg.load()
        print(f"Push enabled: {cfg._github_push_enabled()} (live={cfg.enable_live_config}, push={cfg.enable_github_push})")
        ok = cfg.push_to_github(reason="FilePicker: manual --push-config")
        print("Push succeeded." if ok else "Push skipped/failed (check token and enable_github_push).")
        return
    if "--push-logs" in args:
        # Explicit one-shot upload of the rolling 3-day log (logpush.py). Works
        # from source and from the exe regardless of push_logs_to_github /
        # FILEPICKER_LOG_PUSH; only a GitHub token is required. One-shot flags
        # run before file logging so console output stays visible.
        result = logpush.sync_once(echo=print)
        if result.pushed:
            print(f"[logpush] done — {result.entries} line(s), "
                  f"{logpush.format_size(result.bytes)}")
        elif result.ok:
            print("[logpush] done — nothing new to push")
        else:
            print(f"[logpush] FAILED: {result.error or result.skipped}")
            raise SystemExit(1)
        return

    _setup_file_logging()
    print(f"[filepicker] start v{VERSION} args={args} exe={sys.executable} cwd={os.getcwd()}")

    # --- Single instance ---------------------------------------------------
    # Double-clicking the exe again while FilePicker already runs must not start
    # a second watcher/OCR/popup loop. If the live copy's UI thread is ticking,
    # leave it a wake request (its popup is brought back to the front, or it
    # says what is queued) and exit. If its heartbeat is stale, the UI thread
    # is wedged: take over — the old copy's monitor thread then exits it.
    import instance as instance_mod
    guard = instance_mod.SingleInstance()
    acquired, previous, age = guard.acquire()
    if not acquired:
        pid = (previous or {}).get("pid")
        woke = guard.request_wake()
        print(f"[filepicker] another FilePicker is already running (pid={pid}, "
              f"heartbeat {age:.1f}s ago) — "
              + ("asked it to bring its popup to the front"
                 if woke else "could not write a wake request")
              + "; this launch exits")
        trace(f"second launch: live pid={pid} age={age:.1f}s woke={woke}; exiting")
        return
    if previous is not None:
        print(f"[filepicker] took over from an unresponsive FilePicker "
              f"(pid={previous.get('pid')}, heartbeat {age:.1f}s ago)")
        trace(f"takeover from pid={(previous or {}).get('pid')} age={age:.1f}s")
    instance_mod.set_current(guard)
    # Shared with _lost (monitor thread) / _run_app (main thread): lets a
    # taken-over copy hand its pending popup files to the new copy.
    state = {"controller": None}

    def _lost(owner) -> None:
        trace(f"instance monitor: lost ownership to "
              f"{(owner or {}).get('pid')} handoff="
              f"{instance_mod.handoff_pending()}")
        if instance_mod.handoff_pending():
            print("[filepicker] an update relaunched FilePicker — exiting "
                  "this old copy")
        else:
            print(f"[filepicker] another FilePicker launch took over (pid="
                  f"{(owner or {}).get('pid')}) — this copy exits")
            try:
                ctl = state.get("controller")
                if ctl is not None:
                    paths = ctl.pending_paths_for_handoff()
                    if paths and instance_mod.write_handoff(paths):
                        print(f"[filepicker] handed over {len(paths)} pending "
                              f"file(s) to the new copy: "
                              f"{', '.join(p.name for p in paths)}")
            except Exception as exc:
                print(f"[filepicker] handoff write error: {exc}")
        try:
            import logging
            logging.shutdown()
        except Exception:
            pass
        os._exit(0)

    guard.start_monitor(_lost)
    try:
        _run_app(args, guard, state, expect_handoff=previous is not None)
    finally:
        guard.stop_monitor()
        guard.release()
        instance_mod.clear_current(guard)


def _run_app(args, guard, state=None, expect_handoff: bool = False) -> None:
    # Keep the single-instance heartbeat fresh across startup work, so a slow
    # start is not mistaken for a wedged UI thread by a second launch.
    try:
        guard.heartbeat(force=True)
    except Exception:
        pass
    config = ConfigManager()

    # First run = the config file doesn't exist yet. Show a one-time setup
    # dialog asking for the watch/root directories, pre-filled with defaults.
    first_run = not config.path.exists()
    config.load()
    try:
        guard.heartbeat(force=True)
    except Exception:
        pass
    if first_run:
        try:
            from setup import run_first_time_setup
            run_first_time_setup(config)
        except Exception as exc:
            print(f"[filepicker] first-run setup error: {exc}")

    # Shared install (everybody runs this exe from the server folder): each
    # person needs their OWN watch folder, or every copy pops up for every file.
    if config.shared_install:
        try:
            _ensure_personal_watch_folder(config)
        except Exception as exc:
            print(f"[filepicker] per-person watch folder setup error: {exc}")
    try:
        guard.heartbeat(force=True)
    except Exception:
        pass

    # Verify auto-start will actually work at next login (unless disabled in
    # config.json): the per-user Run key (primary) and/or the Startup-folder
    # shortcut must exist, point at the currently running app, and their
    # target must still exist — otherwise reinstall. Retried a few times
    # because at login the user profile is still settling. Runs in a
    # background thread so it never delays startup, and logs the state before
    # AND after so "it does not start with Windows" is answerable from
    # FilePicker.log alone.
    if config.auto_start:
        try:
            import startup

            def _ensure_startup() -> None:
                print(f"[filepicker] auto-start check: {startup.state()}")
                for attempt in range(1, _STARTUP_ATTEMPTS + 1):
                    if startup.ensure():
                        print("[filepicker] auto-start OK — FilePicker will "
                              "launch at Windows login")
                        return
                    if attempt < _STARTUP_ATTEMPTS:
                        time.sleep(_STARTUP_RETRY_DELAY)
                print("[filepicker] auto-start FAILED — FilePicker will NOT "
                      "launch at login. Use the tray menu (Auto-start at "
                      "login) or run: FilePicker.exe --install-startup")

            threading.Thread(target=_ensure_startup, daemon=True,
                             name="filepicker-startup").start()
        except Exception as exc:
            print(f"[filepicker] auto-start setup failed: {exc}")
    else:
        print("[filepicker] auto-start is switched off in config.json "
              '("auto_start": false)')

    # Config changes made from a popup (new sites/clients/...) are pushed to
    # GitHub ONLY after a file is actually saved (see _organize) or via the
    # tray's manual "Push local config to GitHub" — never at startup.

    # Taking over from a wedged copy: its monitor thread writes the files it
    # was still holding just before exiting (up to ~MONITOR_EVERY seconds
    # after we took the lock), so wait briefly for that handoff.
    handoff_paths: list = []
    try:
        from instance import take_handoff
        # Even a normal launch consumes a leftover handoff (e.g. the takeover
        # launch itself died before reading it): those files were pending.
        handoff_paths = take_handoff(wait=2.5 if expect_handoff else 0.0)
        if handoff_paths:
            print(f"[filepicker] received {len(handoff_paths)} pending "
                  f"file(s) from the previous copy")
    except Exception as exc:
        print(f"[filepicker] handoff read error: {exc}")

    controller = FilePickerController(config, instance=guard,
                                      handoff_paths=handoff_paths)
    if state is not None:
        state["controller"] = controller
    try:
        controller.run()
    except Exception as exc:
        import traceback

        msg = f"FilePicker crashed: {exc}\n{traceback.format_exc()}"
        print(msg)
        try:
            import tkinter.messagebox as mb

            mb.showerror("FilePicker — Crash", msg[:2000])
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
