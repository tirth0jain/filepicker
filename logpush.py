"""Push FilePicker's logs to the GitHub repo — one rolling file, updated hourly.

Field reports used to end with "copy ``FilePicker.log`` from the scanner PC and
paste it here".  FilePicker now does that itself: every running copy uploads
its own ``FilePicker.log`` and ``FilePicker.trace.log`` to ONE file in the
repository, ``logs/FilePicker.log``.  The upload runs about a minute after
startup and then once an hour; the uploaded copy is a rolling window:

* **last 3 days only** — lines older than 72 hours are pruned on every push;
* **all copies are merged** — the remote file and this copy's logs are
  union-merged and ordered by timestamp, so two PCs pushing the same file never
  clobber each other's lines;
* **trace heartbeats are thinned** — ``FilePicker.trace.log`` writes a
  ``ui heartbeat`` line every 15 s, which is most of the file; the upload keeps
  one per 10-minute bucket (liveness is still visible, with far less noise);
* **capped at 8 MB** — if three busy days exceed that, the oldest lines are
  dropped first and the header says so.

The **local** log files are never modified or pruned; only the uploaded copy is
a 3-day window.  Nothing here runs on the Tk/popup loop: the sync lives on its
own daemon thread and only reads the logs and talks to the GitHub Contents API.

Enable / disable
----------------
In the compiled app the hourly push is **on by default** when a GitHub token is
configured (``github_token.txt`` next to the exe, or ``FILEPICKER_GITHUB_TOKEN``
/ ``GITHUB_TOKEN``) and ``push_logs_to_github`` is not false in ``config.json``.
On a **shared install** it is off by default (the shared config or a person's
local settings must set ``push_logs_to_github`` true), so a token in the server
folder does not upload every colleague's logs.
A source checkout (``python main.py``) never pushes unless
``FILEPICKER_LOG_PUSH=1`` is set, so dev runs and tests cannot pollute the repo.
``python main.py --push-logs`` pushes once, explicitly.

Environment overrides (mostly for tests / alternate setups):
  FILEPICKER_LOG_PUSH=0|1   force the automatic hourly push off/on
  FILEPICKER_LOG_FILE       main log file to upload
  FILEPICKER_TRACE_LOG      trace log file to upload (see trace_log.py)
  FILEPICKER_LOG_API        API base URL (default https://api.github.com)
  FILEPICKER_LOG_REPO       owner/name (default tirth0jain/filepicker)
  FILEPICKER_LOG_BRANCH     branch (default main)
  FILEPICKER_LOG_PATH       repo file path (default logs/FilePicker.log)

Notes / limits
--------------
The repository is **public**: anything in the logs is public too (file names,
company/client/site names, local paths, OCR field values, truncated model
replies, gateway error bodies).  Set ``"push_logs_to_github": false`` on a
machine that must not upload.

Entries are uploaded verbatim and are **not tagged with a machine name**; they
are merged by their local wall-clock timestamps, so copies sharing the file are
expected to be in the same timezone.  Each hourly upload is a commit: the file
itself is a rolling 3-day window, but Git keeps the history.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

from version import VERSION

# --- What / where ------------------------------------------------------------
GITHUB_REPO = "tirth0jain/filepicker"
GITHUB_BRANCH = "main"
REMOTE_PATH = "logs/FilePicker.log"
API_BASE = "https://api.github.com"

# --- Rolling-window policy ---------------------------------------------------
RETENTION_DAYS = 3
RETENTION_SECONDS = RETENTION_DAYS * 24 * 60 * 60
# Inherited trace heartbeats are written every 15 s; the upload keeps the first
# one in each 10-minute wall-clock bucket.
HEARTBEAT_BUCKET_MS = 10 * 60 * 1000
# Safety cap for one uploaded file (GitHub handles this comfortably, and it
# bounds both the request and the merge work on a slow office PC).
MAX_FILE_BYTES = 8 * 1024 * 1024

# Never read more than this from a local log (old installs can have huge logs;
# 3 days of normal use is far below this) or from the remote file.
MAX_LOCAL_READ_BYTES = 24 * 1024 * 1024
MAX_REMOTE_READ_BYTES = 32 * 1024 * 1024

# --- Timing ------------------------------------------------------------------
INITIAL_DELAY = 60.0        # first push ~1 min after startup
SYNC_INTERVAL = 3600.0      # then hourly
RETRY_INTERVAL = 600.0      # transient failure: try again in 10 min
HTTP_TIMEOUT = 60.0
CONFLICT_ATTEMPTS = 3       # 1 push + 2 re-merge retries on 409

_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off"}

# Log lines start with a local timestamp in the format both `logging` and
# trace_log.py produce: "2026-12-28 15:16:19,878 ...".
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3})\s+")


# ---------------------------------------------------------------------------
# Log entries
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LogEntry:
    """One log record: a timestamped first line plus any continuation lines."""

    ts_ms: int
    lines: Tuple[str, ...]
    source: str = field(default="", compare=False)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _parse_ts_ms(line: str) -> Optional[int]:
    """Epoch milliseconds for a timestamped log line, else None."""
    match = _TS_RE.match(line)
    if not match:
        return None
    try:
        base = time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None
    return int(round(base)) * 1000 + int(match.group(2))


def parse_entries(text: str, source: str = "") -> List[LogEntry]:
    """Split log text into timestamped entries.

    Continuation lines (stack traces, multi-line messages) are attached to the
    entry before them.  Anything before the first timestamp — including the
    ``# ...`` header of the uploaded file — is ignored, so the same parser
    reads local logs and the remote merged file.
    """
    if not text:
        return []
    normalised = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalised.endswith("\n"):
        normalised = normalised[:-1]
    entries: List[LogEntry] = []
    current_ts: Optional[int] = None
    current_lines: List[str] = []

    def flush() -> None:
        if current_ts is not None and current_lines:
            entries.append(LogEntry(current_ts, tuple(current_lines), source))

    for line in normalised.split("\n"):
        ts = _parse_ts_ms(line)
        if ts is not None:
            flush()
            current_ts = ts
            current_lines = [line]
        elif current_ts is not None:
            current_lines.append(line)
        # else: leading header / orphan line before the first entry — skip
    flush()
    return entries


def read_entries(path: Path, source: str = "",
                 max_bytes: Optional[int] = None,
                 warnings: Optional[List[str]] = None) -> List[LogEntry]:
    """Read the tail of a local log file and return its entries.

    Missing/unreadable files yield ``[]`` (with a warning).  A trailing line
    without a newline is treated as a write in progress and dropped, and when
    only the last *max_bytes* are read the first partial line is skipped too.
    """
    limit = MAX_LOCAL_READ_BYTES if max_bytes is None else int(max_bytes)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - limit)
            handle.seek(start)
            data = handle.read()
    except OSError as exc:
        if warnings is not None:
            warnings.append(f"{source or path}: {exc}")
        return []
    if start > 0:
        newline = data.find(b"\n")
        data = data[newline + 1:] if newline != -1 else b""
    if data and not data.endswith(b"\n"):
        newline = data.rfind(b"\n")
        data = data[:newline + 1] if newline != -1 else b""
    entries = parse_entries(data.decode("utf-8", errors="replace"), source)
    if data and not entries and warnings is not None:
        warnings.append(f"{source or path}: no timestamped lines found")
    return entries


# ---------------------------------------------------------------------------
# Merging, pruning, thinning, capping
# ---------------------------------------------------------------------------
def _is_heartbeat(entry: LogEntry) -> bool:
    """True for a trace_log.py ``ui heartbeat`` line (never a main-log line)."""
    first = entry.lines[0] if entry.lines else ""
    match = _TS_RE.match(first)
    rest = first[match.end():] if match else first
    # trace_log.py writes "timestamp [ThreadName] message"; the main log writes
    # "timestamp LEVEL message" — so only a "[thread]" line can be a heartbeat.
    return rest.startswith("[") and "ui heartbeat:" in rest


def thin_heartbeats(entries: Sequence[LogEntry]) -> List[LogEntry]:
    """Keep one ``ui heartbeat`` line per 10-minute wall-clock bucket.

    Bucketing by timestamp (not by "10 minutes since the last kept line") makes
    the result deterministic whichever copy pushes, so merging the remote file
    with a fresh local trace cannot accumulate duplicates or shift the grid.
    Entries must be sorted by timestamp first.
    """
    kept: List[LogEntry] = []
    seen_buckets = set()
    for entry in entries:
        if _is_heartbeat(entry):
            bucket = entry.ts_ms // HEARTBEAT_BUCKET_MS
            if bucket in seen_buckets:
                continue
            seen_buckets.add(bucket)
        kept.append(entry)
    return kept


def format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        value = num_bytes / (1024.0 * 1024.0)
        return f"{value:.1f} MB".replace(".0 MB", " MB")
    if num_bytes >= 1024:
        value = num_bytes / 1024.0
        return f"{value:.1f} KB".replace(".0 KB", " KB")
    return f"{int(num_bytes)} bytes"


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, "") or "").strip() or default


def remote_repo() -> str:
    return _env("FILEPICKER_LOG_REPO", GITHUB_REPO)


def remote_branch() -> str:
    return _env("FILEPICKER_LOG_BRANCH", GITHUB_BRANCH)


def remote_path() -> str:
    return _env("FILEPICKER_LOG_PATH", REMOTE_PATH)


def api_base() -> str:
    return _env("FILEPICKER_LOG_API", API_BASE).rstrip("/")


def remote_display() -> str:
    return f"{remote_path()} ({remote_repo()}@{remote_branch()})"


def _raw_url() -> str:
    return (f"https://raw.githubusercontent.com/{remote_repo()}/"
            f"{remote_branch()}/{remote_path()}")


def build_header(now_ms: int, max_bytes: int, trimmed: bool = False) -> str:
    """The fixed ``#`` header written at the top of the uploaded file."""
    stamp = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC")
    lines = [
        "# FilePicker logs — rolling 3-day window, all copies merged, oldest first.",
        (f"# Last sync: {stamp} · FilePicker {VERSION} · sources: "
         "FilePicker.log + FilePicker.trace.log"),
        ("# Times are local to the PC that wrote each line. Trace `ui heartbeat` "
         "lines are thinned to one per 10 min."),
        f"# Full file: {_raw_url()}",
    ]
    if trimmed:
        lines.append("# NOTE: capped at "
                     f"{format_size(max_bytes)} — oldest lines were dropped.")
    return "\n".join(lines)


def _render(entries: Sequence[LogEntry], header: str) -> str:
    return header + "\n" + "".join(entry.text + "\n" for entry in entries)


def merge_entries(remote_entries: Sequence[LogEntry],
                  local_entries: Sequence[LogEntry],
                  now: Optional[float] = None,
                  max_bytes: Optional[int] = None) -> Tuple[str, List[LogEntry], bool]:
    """Merge remote + local entries into the single rolling file.

    Returns ``(content, entries, trimmed)``.  Pure (no I/O, no clock except the
    optional *now*) so the retention rules are easy to test.  Order is
    timestamp-first, then entry text, so the same set of lines always renders
    byte-for-byte identically.
    """
    now_s = time.time() if now is None else float(now)
    now_ms = int(round(now_s * 1000))
    cutoff_ms = now_ms - RETENTION_SECONDS * 1000
    limit = MAX_FILE_BYTES if max_bytes is None else max(0, int(max_bytes))

    # Dedupe by timestamp + first line, keeping the most complete version:
    # if a read caught a multi-line record (e.g. a stack trace) half-written,
    # the next push has the full record and replaces the short fragment instead
    # of leaving both in the file for three days.
    unique: dict = {}
    for entry in list(remote_entries) + list(local_entries):
        key = (entry.ts_ms, entry.lines[0] if entry.lines else "")
        previous = unique.get(key)
        if previous is None or len(entry.text) > len(previous.text):
            unique[key] = entry
    entries = sorted(unique.values(), key=lambda e: (e.ts_ms, e.text))
    entries = [e for e in entries if e.ts_ms >= cutoff_ms]
    entries = thin_heartbeats(entries)

    header = build_header(now_ms, limit, trimmed=False)
    content = _render(entries, header)
    trimmed = False
    if len(content.encode("utf-8")) > limit:
        trimmed = True
        header = build_header(now_ms, limit, trimmed=True)
        available = limit - len((header + "\n").encode("utf-8"))
        kept: List[LogEntry] = []
        used = 0
        marker = "\n… [entry truncated by the size cap]"
        marker_cost = len(marker.encode("utf-8"))
        for entry in reversed(entries):
            cost = len(entry.text.encode("utf-8")) + 1
            if used + cost <= available:
                kept.append(entry)
                used += cost
                continue
            if not kept:
                # The newest entry alone is larger than the whole cap: keep
                # its beginning (marked) instead of dropping every older entry
                # as well and uploading a header-only file.
                room = available - marker_cost - 1
                if room > 0:
                    raw = entry.text.encode("utf-8")[:room]
                    text = raw.decode("utf-8", "ignore") + marker
                    kept.append(LogEntry(entry.ts_ms,
                                         tuple(text.split("\n")),
                                         entry.source))
            break
        entries = list(reversed(kept))
        content = _render(entries, header)
    return content, entries, trimmed


def build_merged_content(remote_text: str,
                         local_texts: Sequence[str],
                         now: Optional[float] = None,
                         max_bytes: Optional[int] = None
                         ) -> Tuple[str, List[LogEntry], bool]:
    """Convenience wrapper around :func:`merge_entries` for raw text inputs."""
    remote_entries = parse_entries(remote_text or "", "remote")
    local_entries: List[LogEntry] = []
    for index, text in enumerate(local_texts or ()):
        local_entries.extend(parse_entries(text or "", f"local{index}"))
    return merge_entries(remote_entries, local_entries, now=now,
                         max_bytes=max_bytes)


# ---------------------------------------------------------------------------
# Configuration / token
# ---------------------------------------------------------------------------
def github_token() -> Optional[str]:
    """The GitHub PAT (same files/env as the config push), or None."""
    for env_key in ("FILEPICKER_GITHUB_TOKEN", "GITHUB_TOKEN"):
        token = (os.environ.get(env_key, "") or "").strip()
        if token:
            return token
    try:
        from localsettings import app_directory
        token_path = app_directory() / "github_token.txt"
        if token_path.exists():
            text = token_path.read_text(encoding="utf-8").strip()
            if "=" in text:
                text = text.split("=", 1)[1].strip().strip("\"' ")
            return text or None
    except Exception:
        pass
    return None


def is_compiled() -> bool:
    """True when running from the compiled (Nuitka) app.

    Nuitka standalone does **not** set ``sys.frozen`` in the build we ship and
    reports its phantom ``<folder>\\python.exe`` as ``sys.executable`` (the
    release zip contains no python.exe), so checking only those two things
    called the installed exe a "source checkout".  0.6.58 therefore never
    armed the hourly push on the scanner PC (its log had no ``[logpush]``
    lines at all).  Delegate to ``updater._is_frozen()`` — the same helper the
    updater and auto-start use, which sees Nuitka's ``__compiled__`` marker —
    and keep the direct checks plus the ``FilePicker.exe`` next to the app as
    fallbacks.
    """
    try:
        from updater import _is_frozen
        if _is_frozen():
            return True
    except Exception:
        pass
    try:
        if globals().get("__compiled__"):
            return True
        if getattr(sys, "frozen", False) \
                or bool(getattr(sys, "nuitka_standalone", False)):
            return True
        if Path(sys.executable).name.lower() == "filepicker.exe":
            return True
        # A compiled standalone folder has no main.py next to this module; a
        # source checkout always does.  (Nuitka synthesises __file__ pointing
        # into the app folder.)
        if not (Path(__file__).resolve().parent / "main.py").exists():
            return True
        # Last resort: the release folder holds FilePicker.exe next to the
        # phantom python.exe; a source checkout has no FilePicker.exe.
        from localsettings import app_directory
        return (app_directory() / "FilePicker.exe").exists()
    except Exception:
        return False


def _config_flag(config) -> bool:
    if config is None:
        return True
    try:
        return bool(config.push_logs_to_github)
    except Exception:
        return True


def _push_env() -> str:
    return (os.environ.get("FILEPICKER_LOG_PUSH", "") or "").strip().lower()


def _shared_default_off(config) -> bool:
    """True when a shared install is off only because the key is unset."""
    try:
        if config is None or not getattr(config, "shared_install", False):
            return False
        if config.local_override("push_logs_to_github") is not None:
            return False
        return config.load().get("push_logs_to_github", None) is None
    except Exception:
        return False


def push_enabled(config=None) -> bool:
    """Whether the automatic hourly push should run in this process."""
    env = _push_env()
    if env in _FALSE_VALUES:
        return False
    if env in _TRUE_VALUES:
        return bool(github_token())
    if not _config_flag(config):
        return False
    if not github_token():
        return False
    return is_compiled()


def disabled_reason(config=None) -> str:
    """Human-readable reason for :func:`push_enabled` being False."""
    env = _push_env()
    if env in _FALSE_VALUES:
        return "FILEPICKER_LOG_PUSH=0"
    if env not in _TRUE_VALUES and not _config_flag(config):
        if _shared_default_off(config):
            return ("shared install — log push is off by default (set "
                    '"push_logs_to_github": true in the shared config or in '
                    "your local settings to enable it)")
        return '"push_logs_to_github": false in config.json'
    if not github_token():
        return ("no GitHub token (github_token.txt next to the app, or "
                "FILEPICKER_GITHUB_TOKEN)")
    if not is_compiled() and env not in _TRUE_VALUES:
        return ("running from source — set FILEPICKER_LOG_PUSH=1 to push "
                "from a dev run, or run the compiled FilePicker.exe")
    return ""


def local_source_paths() -> List[Tuple[str, Path]]:
    """The local files to upload: this copy's main log and trace log."""
    paths: List[Tuple[str, Path]] = []
    override = _env("FILEPICKER_LOG_FILE")
    if override:
        main_path: Optional[Path] = Path(override).expanduser()
    else:
        try:
            from localsettings import main_log_path
            main_path = main_log_path()
        except Exception:
            main_path = None
    if main_path is not None:
        paths.append(("log", main_path))

    trace_override = _env("FILEPICKER_TRACE_LOG")
    trace_file: Optional[Path] = None
    if trace_override:
        trace_file = Path(trace_override).expanduser()
    else:
        try:
            from trace_log import trace_path as _trace_path
            # create=False: resolving the trace for an upload must never open,
            # create or truncate the live trace file (e.g. a one-shot
            # --push-logs before the app started).
            trace_file = _trace_path(create=False)
        except Exception:
            trace_file = None
    if trace_file is not None:
        if all(str(trace_file) != str(p) for _, p in paths):
            paths.append(("trace", trace_file))
    return paths


# ---------------------------------------------------------------------------
# GitHub Contents API
# ---------------------------------------------------------------------------
class _HttpFailure(Exception):
    def __init__(self, status: int, body: str = "", reason: str = ""):
        super().__init__(f"HTTP {status}: {reason or body[:120]}")
        self.status = status
        self.body = body or ""
        self.reason = reason or ""


def _describe_http(exc: _HttpFailure) -> str:
    detail = ""
    try:
        parsed = json.loads(exc.body)
        if isinstance(parsed, dict):
            detail = str(parsed.get("message") or "")
    except Exception:
        detail = (exc.body or "").strip()[:200]
    hint = ""
    low = detail.lower()
    if exc.status == 429 or (exc.status == 403 and "rate limit" in low):
        hint = " — GitHub rate limit hit; will retry later"
    elif exc.status in (401, 403):
        hint = " — check github_token.txt and its Contents: write permission"
    elif exc.status == 404:
        hint = " — repo/path/branch not found, or the token cannot see it"
    return f"GitHub HTTP {exc.status}: {detail or exc.reason}{hint}"


def _is_sha_race(status: Optional[int], error: Optional[str]) -> bool:
    """True for a concurrent-push conflict (409, or 422 'sha wasn't supplied').

    Other 422s (validation errors, unsupported content) are real failures and
    must not be retried as if another copy had won a race.
    """
    if status == 409:
        return True
    if status != 422:
        return False
    low = (error or "").lower()
    return "sha" in low and ("supplied" in low or "missing" in low
                             or "does not match" in low or "match" in low)


def _request(url: str, *, method: str = "GET", token: Optional[str] = None,
             accept: str = "application/vnd.github+json",
             data: Optional[bytes] = None,
             timeout: float = HTTP_TIMEOUT,
             max_bytes: Optional[int] = None) -> Tuple[int, bytes]:
    headers = {"User-Agent": "FilePicker", "Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(max_bytes + 1) if max_bytes is not None \
                else response.read()
            return response.status, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(65536)
        except Exception:
            body = b""
        raise _HttpFailure(exc.code, body.decode("utf-8", "replace"),
                           str(exc.reason)) from None


def _contents_url() -> str:
    path = urllib.parse.quote(remote_path(), safe="/")
    return f"{api_base()}/repos/{remote_repo()}/contents/{path}"


def _fetch_remote(token: str, timeout: float = HTTP_TIMEOUT
                  ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return ``(sha, text, error)`` for the remote log file.

    ``(None, None, None)`` means the file does not exist yet.  Files above the
    Contents API's 1 MB inline limit are read via the raw media type, using the
    sha from the metadata response.
    """
    query = urllib.parse.urlencode({"ref": remote_branch()})
    url = f"{_contents_url()}?{query}"
    try:
        _, body = _request(url, token=token, timeout=timeout)
    except _HttpFailure as exc:
        if exc.status == 404:
            return None, None, None
        return None, None, _describe_http(exc)
    try:
        info = json.loads(body.decode("utf-8"))
    except Exception as exc:
        return None, None, f"unreadable GitHub response: {exc}"
    if not isinstance(info, dict):
        return None, None, "unexpected GitHub response"
    sha = info.get("sha")
    size = int(info.get("size") or 0)
    content = info.get("content") or ""
    encoding = info.get("encoding") or ""
    if content and encoding == "base64":
        try:
            raw = base64.b64decode(content)
        except Exception as exc:
            return None, None, f"could not decode the remote log: {exc}"
        return sha, raw.decode("utf-8", "replace"), None
    if size == 0 and not content:
        return sha, "", None
    if size > MAX_REMOTE_READ_BYTES:
        return None, None, (f"remote log is {format_size(size)} — refusing to "
                            f"merge (limit {format_size(MAX_REMOTE_READ_BYTES)})")
    try:
        _, raw = _request(url, token=token,
                          accept="application/vnd.github.raw",
                          timeout=timeout, max_bytes=MAX_REMOTE_READ_BYTES)
    except _HttpFailure as exc:
        if exc.status == 404:
            return None, None, None
        return None, None, _describe_http(exc)
    if len(raw) > MAX_REMOTE_READ_BYTES:
        return None, None, "remote log is too large to merge safely"
    return sha, raw.decode("utf-8", "replace"), None


def _put_remote(content: str, sha: Optional[str], token: str, message: str,
                timeout: float = HTTP_TIMEOUT
                ) -> Tuple[bool, Optional[str], Optional[int], Optional[str]]:
    """Create/update the remote log file. Returns (ok, commit_sha, status, error)."""
    payload = {
        "message": message,
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
        "branch": remote_branch(),
    }
    if sha:
        payload["sha"] = sha
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        status, body = _request(_contents_url(), method="PUT", token=token,
                                data=data, timeout=timeout)
    except _HttpFailure as exc:
        return False, None, exc.status, _describe_http(exc)
    if status not in (200, 201):
        return False, None, status, f"GitHub returned HTTP {status}"
    commit_sha = None
    try:
        info = json.loads(body.decode("utf-8"))
        if isinstance(info, dict):
            commit_sha = (info.get("commit") or {}).get("sha")
    except Exception:
        pass
    return True, commit_sha, status, None


def commit_message(now_s: float) -> str:
    stamp = datetime.fromtimestamp(now_s, tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M UTC")
    return f"FilePicker logs: {stamp} (v{VERSION}, last {RETENTION_DAYS} days)"


# ---------------------------------------------------------------------------
# One sync
# ---------------------------------------------------------------------------
@dataclass
class SyncResult:
    ok: bool = False
    pushed: bool = False
    entries: int = 0
    bytes: int = 0
    skipped: Optional[str] = None
    error: Optional[str] = None
    commit: Optional[str] = None
    conflict_retries: int = 0
    trimmed: bool = False


def _say(echo: Optional[Callable[[str], None]], line: str) -> None:
    if echo is None:
        return
    try:
        echo(line)
    except Exception:
        pass


def _trace(message: str) -> None:
    """Record the sync outcome in the independent trace log too, best-effort."""
    try:
        from trace_log import trace
        trace(f"logpush: {message}", truncate_if_big=False)
    except Exception:
        pass


def _sync_once(token: Optional[str], echo: Optional[Callable[[str], None]],
               now: Optional[float], retry_delay: float, max_attempts: int,
               timeout: float, max_bytes: Optional[int]) -> SyncResult:
    if token is None:
        token = github_token()
    if not token:
        message = ("no GitHub token — put a Contents: write PAT in "
                   "github_token.txt next to the app (or FILEPICKER_GITHUB_TOKEN)")
        _say(echo, f"[logpush] skipped: {message}")
        return SyncResult(ok=False, skipped=message)

    now_s = time.time() if now is None else float(now)
    sources = local_source_paths()
    existing = [(label, path) for label, path in sources if path.exists()]
    if not existing:
        found = ", ".join(str(p) for _, p in sources) or "(none)"
        message = f"no local log files found (looked for: {found})"
        _say(echo, f"[logpush] skipped: {message}")
        return SyncResult(ok=False, skipped=message)

    warnings: List[str] = []
    local_entries: List[LogEntry] = []
    for label, path in existing:
        local_entries.extend(read_entries(path, label, warnings=warnings))
    for warning in warnings:
        _say(echo, f"[logpush] warning: {warning}")

    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        sha, remote_text, error = _fetch_remote(token, timeout)
        if error:
            _say(echo, f"[logpush] push failed: {error}")
            _trace(f"push failed: {error}")
            return SyncResult(ok=False, error=error)

        remote_entries = parse_entries(remote_text or "", "remote")
        content, entries, trimmed = merge_entries(
            remote_entries, local_entries, now=now_s, max_bytes=max_bytes)
        remote_texts = [entry.text for entry in remote_entries]
        merged_texts = [entry.text for entry in entries]

        if remote_text is not None and remote_texts == merged_texts:
            message = (f"no new log lines — {len(entries)} line(s) already in "
                       f"{remote_display()}")
            _say(echo, f"[logpush] {message}")
            return SyncResult(ok=True, pushed=False, entries=len(entries),
                              bytes=len(content.encode("utf-8")),
                              skipped=message, trimmed=trimmed)
        if not entries and remote_text is None:
            message = "no log lines in the last 3 days yet — nothing to push"
            _say(echo, f"[logpush] {message}")
            return SyncResult(ok=True, pushed=False, skipped=message)

        message = commit_message(now_s)
        ok, commit_sha, status, put_error = _put_remote(
            content, sha, token, message, timeout)
        if ok:
            size = len(content.encode("utf-8"))
            short = commit_sha[:7] if commit_sha else "?"
            line = (f"pushed {len(entries)} log line(s) to {remote_display()} "
                    f"({format_size(size)}) — commit {short}")
            if trimmed:
                line += f" [capped at {format_size(max_bytes or MAX_FILE_BYTES)}]"
            _say(echo, f"[logpush] {line}")
            return SyncResult(ok=True, pushed=True, entries=len(entries),
                              bytes=size, commit=commit_sha,
                              conflict_retries=attempt - 1, trimmed=trimmed)
        # 409 = the remote sha moved on (another copy's push); 422 ("sha wasn't
        # supplied") = the file was created between our GET (404) and PUT.
        # Both are races: re-fetch the current remote, re-merge and retry.
        if _is_sha_race(status, put_error) and attempt < attempts:
            _say(echo, "[logpush] the remote log changed at the same moment "
                       f"({status}) — re-merging and retrying "
                       f"({attempt}/{attempts - 1})")
            _trace(f"{status} conflict — retrying with fresh remote")
            if retry_delay > 0:
                time.sleep(retry_delay * attempt)
            continue
        _say(echo, f"[logpush] push failed: {put_error}")
        _trace(f"push failed: {put_error}")
        return SyncResult(ok=False, error=put_error,
                          conflict_retries=attempt - 1)
    # Only reachable if every attempt ended in a 409/422 race.
    return SyncResult(ok=False, error="too many concurrent-push conflicts")


def sync_once(token: Optional[str] = None,
              echo: Optional[Callable[[str], None]] = print,
              now: Optional[float] = None,
              retry_delay: float = 1.5,
              max_attempts: int = CONFLICT_ATTEMPTS,
              timeout: float = HTTP_TIMEOUT,
              max_bytes: Optional[int] = None) -> SyncResult:
    """Merge local logs + remote file, prune to 3 days and upload once.

    ``token=None`` reads ``github_token.txt`` / env; pass ``""`` to simulate a
    missing token.  Never raises: failures are returned in ``SyncResult`` (and
    echoed).  A 409 (another copy's push moved the sha) or 422 ("sha wasn't
    supplied" — another copy created the file first) is retried with a fresh
    fetch and merge.
    """
    try:
        return _sync_once(token, echo, now, retry_delay, max_attempts,
                          timeout, max_bytes)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        _say(echo, f"[logpush] push failed: {error}")
        _trace(f"push failed: {error}")
        return SyncResult(ok=False, error=error)


# ---------------------------------------------------------------------------
# Hourly loop (background daemon thread)
# ---------------------------------------------------------------------------
def run_hourly(stop: threading.Event, config=None,
               echo: Optional[Callable[[str], None]] = print) -> None:
    """Push once after :data:`INITIAL_DELAY`, then every :data:`SYNC_INTERVAL`.

    A failed/skipped attempt is retried after :data:`RETRY_INTERVAL` instead of
    waiting a whole hour (a network that is not up yet at login recovers
    quickly).  Returns when *stop* is set or pushing becomes impossible
    (disabled in config, no token).
    """
    first = INITIAL_DELAY
    if stop.wait(first):
        return
    while not stop.is_set():
        if not push_enabled(config):
            _say(echo, f"[logpush] hourly log push stopped — "
                       f"{disabled_reason(config)}")
            return
        result = sync_once(echo=echo)
        if not result.ok:
            # A skipped or failed attempt only helps if pushing is still
            # possible at all; a missing token/config never fixes itself here.
            if not push_enabled(config):
                _say(echo, f"[logpush] hourly log push stopped — "
                           f"{disabled_reason(config)}")
                return
            _say(echo, f"[logpush] will retry in {int(RETRY_INTERVAL // 60)} min")
        wait = SYNC_INTERVAL if result.ok else RETRY_INTERVAL
        if stop.wait(wait):
            return
