"""Scheduled, pinned local Bash scripts without any model or Freehand profile access,
plus the operator-maintained timer registry (list, status, enable, disable).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config as scheduler_config
from .config import HHMM, JOB_ID, WEEKDAYS, ZONE_NAME, Job, due_slot, require

BASH = "/bin/bash"
SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
MAX_CONFIG = 64 * 1024
MAX_SCRIPT = 1024 * 1024
MAX_TIMEOUT = 12 * 3600
FIELDS = {"id", "enabled", "allow_script", "script", "arguments", "sha256",
          "timezone", "weekdays", "at", "grace_minutes", "timeout_seconds"}
# Same columns as the scheduler ledger in __main__.TABLE.
TABLE = """
CREATE TABLE IF NOT EXISTS runs (
    job_id TEXT NOT NULL,
    slot TEXT NOT NULL,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    session_id TEXT,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    report TEXT,
    error TEXT,
    PRIMARY KEY (job_id, slot, trigger)
)
"""


@dataclass(frozen=True)
class ScriptJob:
    path: Path
    id: str
    enabled: bool
    allow_script: bool
    script: Path
    arguments: tuple[str, ...]
    sha256: str
    zone: ZoneInfo
    weekdays: tuple[int, ...]
    at: time
    grace: timedelta
    timeout_seconds: int

    def calendar_job(self) -> Job:
        """Adapt to config.Job so the scheduler's due_slot rules are reused unchanged."""
        return Job(self.id, self.at, self.weekdays, Path("."), Path("."), self.enabled, 1)

    @property
    def state_directory(self) -> Path:
        return self.path.parent / ".local-script-state" / self.id


def timestamp(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


def check_owned(info: os.stat_result, what: str, *, private: bool = False, regular: bool = False) -> None:
    """Require an entry owned by this user, not group/other writable (or accessible if private)."""
    require(info.st_uid == os.getuid(), f"{what} must be owned by the current user")
    require(not info.st_mode & (0o077 if private else 0o022),
            f"{what} must not be {'accessible' if private else 'writable'} by group or others")
    if regular:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"{what} must be a single-link regular file")
    else:
        require(stat.S_ISDIR(info.st_mode), f"{what} must be a directory")


def read_private(path: Path, what: str, limit: int, *, private: bool) -> bytes:
    """Read a file without following a final symlink; verify its directory and inode."""
    require(path.is_absolute(), f"{what} requires an absolute path")
    require(Path(os.path.realpath(path)) == path, f"{what} path must not contain symlinks or relative parts")
    check_owned(os.lstat(path.parent), f"{what} directory")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        check_owned(os.fstat(source.fileno()), what, private=private, regular=True)
        payload = source.read(limit + 1)
    require(len(payload) <= limit, f"{what} is too large")
    return payload


def parse(payload: bytes, path: Path) -> ScriptJob:
    try:
        cfg = tomllib.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ValueError("Local script config is not valid UTF-8 TOML") from None
    unknown = cfg.keys() - FIELDS
    require(not unknown, f"Unknown local script keys: {', '.join(sorted(unknown))}")
    missing = (FIELDS - {"arguments"}) - cfg.keys()
    require(not missing, f"Missing local script keys: {', '.join(sorted(missing))}")
    ident = cfg["id"]
    require(isinstance(ident, str) and bool(JOB_ID.fullmatch(ident)), "Invalid local script id")
    enabled, allowed = cfg["enabled"], cfg["allow_script"]
    require(type(enabled) is bool and type(allowed) is bool, f"{ident}: enabled and allow_script must be booleans")
    require(not enabled or allowed, f"{ident}: enabled local scripts require allow_script = true")
    script = cfg["script"]
    require(isinstance(script, str) and Path(script).is_absolute() and "\x00" not in script,
            f"{ident}: script must be an absolute path")
    arguments = cfg.get("arguments", [])
    require(isinstance(arguments, list) and len(arguments) <= 32
            and all(isinstance(a, str) and "\x00" not in a and len(a) <= 4096 for a in arguments),
            f"{ident}: arguments must be at most 32 literal strings")
    digest = cfg["sha256"]
    require(isinstance(digest, str) and bool(re.fullmatch(r"[a-f0-9]{64}", digest)), f"{ident}: invalid sha256")
    zone = cfg["timezone"]
    require(isinstance(zone, str) and bool(ZONE_NAME.fullmatch(zone)), f"{ident}: invalid timezone")
    try:
        zone_info = ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        raise ValueError(f"{ident}: unknown timezone") from None
    days = cfg["weekdays"]
    require(isinstance(days, list) and bool(days) and all(d in WEEKDAYS for d in days) and len(set(days)) == len(days),
            f"{ident}: weekdays must use mon through sun")
    at = cfg["at"]
    require(isinstance(at, str) and bool(HHMM.fullmatch(at)), f"{ident}: at must be HH:MM")
    grace, timeout = cfg["grace_minutes"], cfg["timeout_seconds"]
    require(type(grace) is int and 1 <= grace <= 60, f"{ident}: grace_minutes must be 1–60")
    require(type(timeout) is int and 1 <= timeout <= MAX_TIMEOUT, f"{ident}: timeout_seconds must be 1–{MAX_TIMEOUT}")
    return ScriptJob(path, ident, enabled, allowed, Path(script), tuple(arguments), digest, zone_info,
                     tuple(sorted(WEEKDAYS.index(d) for d in days)), time.fromisoformat(at),
                     timedelta(minutes=grace), timeout)


def read_config(path: Path) -> ScriptJob:
    path = Path(path).expanduser()
    require(path.is_absolute(), "Local script config requires an absolute path")
    return parse(read_private(path, "Local script config", MAX_CONFIG, private=True), path)


def read_script(job: ScriptJob) -> bytes:
    payload = read_private(job.script, f"{job.id}: script", MAX_SCRIPT, private=False)
    require(hashlib.sha256(payload).hexdigest() == job.sha256, f"{job.id}: script does not match approved SHA-256")
    return payload


def check(path: Path) -> int:
    """Validate config and pinned script bytes. Never executes anything."""
    job = read_config(path)
    read_script(job)
    days = ",".join(WEEKDAYS[d] for d in job.weekdays)
    auth = "authorized" if job.allow_script else "NOT authorized (draft)"
    print(f"{job.id}: local script {auth}; enabled={job.enabled}; {days} {job.at:%H:%M} {job.zone.key}; "
          f"{len(job.arguments)} literal argument(s); script digest verified")
    return 0


def kill_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


LATE = "Grace window ended before launch"


def within_grace(job: ScriptJob, slot_time: datetime, current: datetime) -> bool:
    """True only from the slot through the inclusive end of its grace window."""
    return slot_time <= current and current - slot_time <= job.grace


def execute_script(job: ScriptJob, payload: bytes, slot: str, *, slot_time: datetime,
                   clock) -> tuple[str, str | None]:
    """Run the verified bytes from an inherited descriptor; stdin is /dev/null and output is discarded.

    The bytes go to an anonymous 0600 file in the private state directory, so the
    mutable source is never reopened and children cannot consume the script via stdin.
    The claimed slot's window is rechecked after the file is prepared, directly before spawning.
    """
    env = {"HOME": str(Path.home()), "PATH": SAFE_PATH, "TZ": job.zone.key, "LANG": "C",
           "SCHEDULED_JOB": job.id, "SCHEDULED_SLOT": slot}
    with tempfile.TemporaryFile(dir=job.state_directory) as source:
        fd = source.fileno()
        os.fchmod(fd, 0o600)
        source.write(payload)
        source.flush()
        source.seek(0)
        return launch_script(job, fd, env, slot_time, clock)


@contextlib.contextmanager
def defer_launch_stop():
    """Catch stops in the CLI parent without passing a blocked signal mask to Bash."""
    pending = False

    def defer(signum, frame):
        nonlocal pending
        pending = True

    handlers = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, defer)
        yield
    finally:
        # Restore both handlers even if another stop arrives during restoration.
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, set(handlers))
        try:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        if pending:
            raise KeyboardInterrupt


def launch_script(job: ScriptJob, fd: int, env: dict[str, str], slot_time: datetime,
                  clock) -> tuple[str, str | None]:
    # Check grace after preparation, immediately before entering the launch section.
    if not within_grace(job, slot_time, clock()):
        return "failed", LATE
    child = None
    try:
        with defer_launch_stop():
            child = subprocess.Popen([BASH, f"/dev/fd/{fd}", *job.arguments], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=env["HOME"],
                                     env=env, start_new_session=True, close_fds=True, pass_fds=(fd,))
        child.wait(timeout=job.timeout_seconds)
    except BaseException as exc:
        if child is None:
            raise
        kill_group(child.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=5)
        if isinstance(exc, subprocess.TimeoutExpired):
            return "failed", "Timed out; process group stopped"
        raise
    finally:
        if child is not None:
            # A stop during TERM grace must not skip group cleanup or reaping before lock release.
            previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
            try:
                kill_group(child.pid, signal.SIGKILL)
                if child.returncode is None:
                    child.wait()
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    if child.returncode == 0:
        return "succeeded", None
    return "failed", f"Exit status {child.returncode}"


def tick(path: Path, *, now: datetime | None = None) -> int:
    job = read_config(path)
    if not job.enabled:
        return 0
    require(job.allow_script, f"{job.id}: local script is not authorized")
    slot_time = due_slot(job.calendar_job(), now or utcnow(), job.zone, job.grace)
    if slot_time is None:
        return 0
    state = job.state_directory
    state.parent.mkdir(mode=0o700, exist_ok=True)
    state.mkdir(mode=0o700, exist_ok=True)
    check_owned(os.lstat(state.parent), "Local script state directory", private=True)
    check_owned(os.lstat(state), "Local script state directory", private=True)
    with (state / "runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # Another tick is running; never overlap.
        with contextlib.closing(sqlite3.connect(state / "runs.sqlite3")) as db:
            db.execute(TABLE)
            db.execute("UPDATE runs SET status='interrupted', finished_at=?, error=? WHERE status='running'",
                       (timestamp(), "Previous tick exited while this run was active"))
            db.commit()
            slot = timestamp(slot_time)
            key = (job.id, slot, "scheduled")
            # Claim before any verification or execution: one attempt per slot, even after failure.
            claimed = db.execute("INSERT INTO runs(job_id,slot,trigger,started_at,status) "
                                 "VALUES (?, ?, ?, ?, 'running') ON CONFLICT(job_id,slot,trigger) DO NOTHING",
                                 (*key, timestamp())).rowcount
            db.commit()
            if not claimed:
                return 0
            status, error = "failed", None
            try:
                payload = read_script(job)
                # Live ticks read the real clock at each check; tests may inject a fixed `now`.
                clock = (lambda: now) if now is not None else (lambda: utcnow())
                # Recheck grace before preparing the launch; a late claim is recorded, never retried.
                if not within_grace(job, slot_time, clock()):
                    status, error = "failed", LATE
                else:
                    status, error = execute_script(job, payload, slot, slot_time=slot_time, clock=clock)
            except KeyboardInterrupt:
                status, error = "interrupted", "Tick received a stop signal"
                raise
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                status, error = "failed", type(exc).__name__ if isinstance(exc, OSError) else str(exc)
            finally:
                db.execute("UPDATE runs SET finished_at=?, status=?, error=? WHERE job_id=? AND slot=? AND trigger=?",
                           (timestamp(), status, error, *key))
                db.commit()
    print(f"{job.id}: {status}" + (f" ({error})" if error else ""), file=sys.stderr)
    return 0 if status == "succeeded" else 1


def last_outcome(job: ScriptJob, slot: datetime) -> str | None:
    """Return the recorded status for one slot (read-only), or None when not recorded."""
    db_path = job.state_directory / "runs.sqlite3"
    if not db_path.is_file():
        return None
    with contextlib.closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT status FROM runs WHERE job_id=? AND slot=? AND trigger='scheduled'",
                         (job.id, timestamp(slot))).fetchone()
    return row[0] if row else None


# ============================================================ timer registry
# Explicitly enrolled by the operator at ~/.config/freehand-scheduler/registry.toml.
# Nothing is discovered or scanned. Output never includes paths, command text,
# reports or run error text.

LAUNCHCTL = "/bin/launchctl"
LABEL_PREFIX = "io.freehand-scheduler."
NOT_FOUND = 113  # launchctl print: service not found
BUFFER = timedelta(minutes=2)
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
MAX_OUTPUT = 1024 * 1024
KINDS = ("scheduler", "local-timer", "script", "draft")
COMMON = {"id", "kind", "timezone", "weekdays", "at"}
KEYS = {
    "scheduler": COMMON | {"plist_sha256", "catch_up_minutes", "config", "config_sha256"},
    "script": COMMON | {"plist_sha256", "catch_up_minutes", "config", "config_sha256"},
    "local-timer": COMMON | {"plist_sha256", "catch_up_minutes", "report_directory"},
    "draft": COMMON,
}
# An existing plist label may differ from the job ID (e.g. io.freehand-scheduler.user).
OPTIONAL = {"scheduler": {"label_suffix"}, "script": {"label_suffix"}, "local-timer": set(), "draft": set()}
LEDGER_OUTCOMES = frozenset({"running", "succeeded", "failed", "interrupted"})
OVERRIDE = re.compile(r'"([^"]+)" => (disabled|enabled|true|false)')
WRAPPER = re.compile(r"gui/[0-9]+ = \{")


class Unavailable(Exception):
    """Information needed to verify an entry cannot be read."""


class Drift(Exception):
    """An enrolled entry no longer matches its installed plist or configuration."""


@dataclass(frozen=True)
class Entry:
    id: str
    kind: str
    zone: ZoneInfo
    weekdays: tuple[int, ...]
    at: time
    catch_up: timedelta = timedelta(0)
    plist_sha256: str | None = None
    config: Path | None = None
    config_sha256: str | None = None
    report_directory: Path | None = None
    label_suffix: str | None = None

    @property
    def label(self) -> str:
        return LABEL_PREFIX + (self.label_suffix or self.id)

    def calendar_job(self) -> Job:
        return Job(self.id, self.at, self.weekdays, Path("."), Path("."), True, 1)


@dataclass(frozen=True)
class Probe:
    loaded: bool | None
    path_ok: bool | None = None
    running: bool | None = None
    disabled: bool | None = None


def utcnow() -> datetime:
    return datetime.now(UTC)


def registry_path() -> Path:
    return Path.home() / ".config" / "freehand-scheduler" / "registry.toml"


def agents_directory() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def domain() -> str:
    return f"gui/{os.getuid()}"


def read_pinned(path: Path, what: str, limit: int, *, private: bool) -> bytes:
    try:
        return read_private(path, what, limit, private=private)
    except FileNotFoundError:
        raise Unavailable(f"{what} is missing") from None
    except OSError:
        raise Unavailable(f"{what} is unreadable or not a regular file") from None
    except ValueError as exc:
        raise Drift(str(exc)) from None


def parse_entry(item: object) -> Entry:
    require(isinstance(item, dict), "Each [[timers]] entry must be a table")
    ident = item.get("id")
    require(isinstance(ident, str) and bool(JOB_ID.fullmatch(ident)), "Registry entry has an invalid id")
    kind = item.get("kind")
    require(kind in KINDS, f"{ident}: kind must be one of {', '.join(KINDS)}")
    require(KEYS[kind] <= set(item) <= KEYS[kind] | OPTIONAL[kind],
            f"{ident}: {kind} entries require exactly {', '.join(sorted(KEYS[kind]))}"
            + (f" (optional: {', '.join(sorted(OPTIONAL[kind]))})" if OPTIONAL[kind] else ""))
    zone = item["timezone"]
    require(isinstance(zone, str) and bool(ZONE_NAME.fullmatch(zone)), f"{ident}: invalid timezone")
    try:
        zone_info = ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        raise ValueError(f"{ident}: unknown timezone") from None
    days = item["weekdays"]
    require(isinstance(days, list) and bool(days) and all(d in WEEKDAYS for d in days)
            and len(set(days)) == len(days), f"{ident}: weekdays must use mon through sun")
    weekdays = tuple(sorted(WEEKDAYS.index(d) for d in days))
    require(kind != "local-timer" or len(weekdays) == 7, f"{ident}: local timers are daily; list all weekdays")
    at = item["at"]
    require(isinstance(at, str) and bool(HHMM.fullmatch(at)), f"{ident}: at must be HH:MM")
    fields: dict = {}
    if "catch_up_minutes" in item:
        grace = item["catch_up_minutes"]
        require(type(grace) is int and 1 <= grace <= 1440, f"{ident}: catch_up_minutes must be 1–1440")
        fields["catch_up"] = timedelta(minutes=grace)
    for key in ("plist_sha256", "config_sha256"):
        if key in item:
            require(isinstance(item[key], str) and bool(re.fullmatch(r"[a-f0-9]{64}", item[key])),
                    f"{ident}: {key} must be a lowercase SHA-256")
            fields[key] = item[key]
    for key in ("config", "report_directory"):
        if key in item:
            require(isinstance(item[key], str) and Path(item[key]).is_absolute() and "\x00" not in item[key],
                    f"{ident}: {key} must be an absolute path")
            fields[key] = Path(item[key])
    if "label_suffix" in item:
        suffix = item["label_suffix"]
        require(isinstance(suffix, str) and bool(JOB_ID.fullmatch(suffix)),
                f"{ident}: label_suffix must follow job ID syntax")
        fields["label_suffix"] = suffix
    return Entry(ident, kind, zone_info, weekdays, time.fromisoformat(at), **fields)


def load_registry(path: Path | None = None) -> tuple[Entry, ...]:
    path = path or registry_path()
    check_owned(os.lstat(path.parent.parent), "Config directory")
    check_owned(os.lstat(path.parent), "Registry directory", private=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        check_owned(os.fstat(source.fileno()), "Registry", private=True, regular=True)
        payload = source.read(64 * 1024 + 1)
    require(len(payload) <= 64 * 1024, "Registry exceeds 64 KiB")
    try:
        data = tomllib.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ValueError("Registry is not valid UTF-8 TOML") from None
    require(data.keys() <= {"timers"}, "Registry accepts only [[timers]] entries")
    items = data.get("timers", [])
    require(isinstance(items, list) and len(items) <= 64, "Registry timers must be a list of at most 64 tables")
    entries = tuple(parse_entry(item) for item in items)
    require(len({e.id for e in entries}) == len(entries), "Registry contains duplicate ids")
    require(len({e.label for e in entries}) == len(entries), "Registry contains duplicate LaunchAgent labels")
    return entries


def find(entries: tuple[Entry, ...], ident: str) -> Entry | None:
    return next((entry for entry in entries if entry.id == ident), None)


# ---------------------------------------------------------------- verification

def plist_path(entry: Entry) -> Path:
    return agents_directory() / f"{entry.label}.plist"


def verify_plist(entry: Entry) -> dict:
    try:
        check_owned(os.lstat(agents_directory().parent), "Library directory")
        check_owned(os.lstat(agents_directory()), "LaunchAgents directory")
    except OSError:
        raise Unavailable("LaunchAgents directory is unavailable") from None
    except ValueError as exc:
        raise Drift(str(exc)) from None
    payload = read_pinned(plist_path(entry), "LaunchAgent plist", 256 * 1024, private=False)
    if hashlib.sha256(payload).hexdigest() != entry.plist_sha256:
        raise Drift("plist digest differs from registry")
    try:
        plist = plistlib.loads(payload)
    except Exception:
        raise Drift("plist cannot be parsed") from None
    if not isinstance(plist, dict) or plist.get("Label") != entry.label:
        raise Drift("plist label differs from registry")
    interval = plist.get("StartInterval")
    if type(interval) is not int or interval != 60 or "StartCalendarInterval" in plist or plist.get("KeepAlive"):
        raise Drift("plist schedule is not StartInterval 60")
    if entry.kind == "local-timer" and plist.get("RunAtLoad") is not True:
        raise Drift("local timer plist must use RunAtLoad")
    return plist


def program_tail(plist: dict, tail: list[str]) -> None:
    argv = plist.get("ProgramArguments")
    if not (isinstance(argv, list) and all(isinstance(a, str) for a in argv) and argv[-len(tail):] == tail):
        raise Drift("plist command does not target the registered config")


def verify_scheduler(entry: Entry, plist: dict) -> scheduler_config.Config:
    program_tail(plist, ["--config", str(entry.config), "launchd-tick"])
    payload = read_pinned(entry.config, "Scheduler config", 1024 * 1024, private=False)
    if hashlib.sha256(payload).hexdigest() != entry.config_sha256:
        raise Drift("config digest differs from registry")
    try:
        cfg = scheduler_config.read_config(entry.config)
    except RuntimeError:
        # Path.expanduser can fail if a referenced home directory is unavailable.
        raise Unavailable("scheduler config path unavailable") from None
    except (OSError, KeyError, TypeError, ValueError):
        raise Drift("scheduler config failed validation") from None
    if len(cfg.jobs) != 1 or cfg.jobs[0].id != entry.id:
        raise Drift("config must contain exactly the registered job")
    job = cfg.jobs[0]
    if not job.enabled:
        raise Drift("config job must keep enabled = true; use disable instead")
    if (job.at, tuple(sorted(job.weekdays)), cfg.zone.key, cfg.catch_up) != (
            entry.at, entry.weekdays, entry.zone.key, entry.catch_up):
        raise Drift("config schedule differs from registry")
    return cfg


def verify_script(entry: Entry, plist: dict) -> ScriptJob:
    program_tail(plist, ["script-tick", str(entry.config)])
    payload = read_pinned(entry.config, "Local script config", MAX_CONFIG, private=True)
    if hashlib.sha256(payload).hexdigest() != entry.config_sha256:
        raise Drift("config digest differs from registry")
    try:
        job = parse(payload, entry.config)
    except ValueError:
        raise Drift("local script config failed validation") from None
    if job.id != entry.id or not (job.enabled and job.allow_script):
        raise Drift("local script config must be the registered, enabled and authorized job")
    if (job.at, job.weekdays, job.zone.key, job.grace) != (entry.at, entry.weekdays, entry.zone.key, entry.catch_up):
        raise Drift("config schedule differs from registry")
    # Check ownership, availability and pin of the script itself (read, never executed).
    script = read_pinned(job.script, "Local script", MAX_SCRIPT, private=False)
    if hashlib.sha256(script).hexdigest() != job.sha256:
        raise Drift("script digest differs from its pin")
    return job


def verify(entry: Entry):
    """Return verified source details or raise Drift/Unavailable. Never executes anything."""
    require(entry.kind != "draft", f"{entry.id}: draft entries are not installed and cannot be activated")
    plist = verify_plist(entry)
    if entry.kind == "scheduler":
        return verify_scheduler(entry, plist)
    if entry.kind == "script":
        return verify_script(entry, plist)
    return None


# ---------------------------------------------------------------- launchctl

def launchctl(*args: str) -> tuple[int, str]:
    """Bounded argv-only call; returns (exit status, stdout) or (-1, '') on failure or oversized output."""
    try:
        result = subprocess.run([LAUNCHCTL, *args], stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=15, env={"PATH": "/usr/bin:/bin"})
        if len(result.stdout) > MAX_OUTPUT:
            return -1, ""  # Bound bytes, not decoded characters. Never parse truncated output.
        return result.returncode, result.stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return -1, ""


def top_level(output: str) -> dict[str, str] | None:
    """Parse only depth-1 'key = value' lines of launchctl print; None if ambiguous."""
    depth, values = 0, {}
    for raw in output.splitlines():
        line = raw.strip()
        if line.endswith("{"):
            depth += 1
        elif line.startswith("}"):
            depth -= 1
        elif depth == 1 and " = " in line:
            key, value = line.split(" = ", 1)
            if key in values:
                return None
            values[key] = value
    return values if depth == 0 and values else None


def disabled_overrides(output: str) -> dict[str, bool] | None:
    """Parse exactly one complete `disabled services` block, standalone or inside `gui/UID = {...}`.

    Returns None (unknown) for empty, unrecognized, malformed, duplicated or unterminated output.
    """
    found: dict[str, bool] = {}
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    wrapped = bool(lines and WRAPPER.fullmatch(lines[0]))
    if wrapped:
        if lines[-1] != "}":
            return None
        lines = lines[1:-1]
    seen = False
    depth = 0
    inside = False
    for line in lines:
        if line == "}":
            if not depth:
                return None
            depth -= 1
            inside = False
        elif inside:
            match = OVERRIDE.fullmatch(line)
            if not match:
                return None
            value = match.group(2) in ("disabled", "true")
            if found.get(match.group(1), value) != value:
                return None
            found[match.group(1)] = value
        elif line == "disabled services = {":
            if seen or depth:
                return None
            seen = inside = True
            depth = 1
        elif wrapped and re.fullmatch(r"[^{}=]+ = \{", line) and not WRAPPER.fullmatch(line):
            depth += 1  # Other sections, e.g. login item associations, are opaque.
        elif not depth or "{" in line or "}" in line:
            return None
    return found if seen and depth == 0 else None


def probe(entry: Entry) -> Probe:
    code, out = launchctl("print", f"{domain()}/{entry.label}")
    if code == NOT_FOUND:
        loaded, path_ok, running = False, None, False
    elif code == 0 and (top := top_level(out)) is not None and "state" in top:
        loaded = True
        path_ok = top.get("path") == str(plist_path(entry))
        running = top["state"] != "not running" or "pid" in top
    else:
        return Probe(None)
    code, out = launchctl("print-disabled", domain())
    overrides = disabled_overrides(out) if code == 0 else None
    disabled = None if overrides is None else overrides.get(entry.label, False)
    return Probe(loaded, path_ok, running, disabled)


def classify(p: Probe) -> str:
    if p.loaded is None or p.disabled is None:
        return "unknown"
    if p.loaded and p.path_ok and not p.disabled:
        return "active"
    if not p.loaded and p.disabled:
        return "disabled"
    return "drift"


# ---------------------------------------------------------------- calendar

def nominal_slots(entry: Entry, now: datetime, step: int):
    today = now.astimezone(entry.zone).date()
    # A weekly wall time may not exist on the spring-forward date. Include day 14.
    for offset in range(15):
        day = today + timedelta(days=offset * step)
        if day.weekday() not in entry.weekdays:
            continue
        local = datetime.combine(day, entry.at, entry.zone)
        slot = local.astimezone(UTC)
        if slot.astimezone(entry.zone).replace(tzinfo=None) == local.replace(tzinfo=None):
            yield slot


def next_slot(entry: Entry, now: datetime) -> datetime | None:
    return next((s for s in nominal_slots(entry, now, 1) if s > now), None)


def last_slot(entry: Entry, now: datetime) -> datetime | None:
    return next((s for s in nominal_slots(entry, now, -1) if s <= now), None)


def in_window(entry: Entry, now: datetime) -> bool:
    """True within [slot - 2 min, slot + catch-up + 2 min] of any scheduled slot."""
    return due_slot(entry.calendar_job(), now + BUFFER, entry.zone, entry.catch_up + 2 * BUFFER) is not None


# ---------------------------------------------------------------- outcomes

def ledger_outcome(db_path: Path, job_id: str, slot: datetime) -> str | None:
    if not db_path.is_file():
        return None
    with contextlib.closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT status FROM runs WHERE job_id=? AND slot=? AND trigger='scheduled'",
                         (job_id, timestamp(slot))).fetchone()
    return row[0] if row else None


def private_file(info: os.stat_result | None) -> bool:
    return (info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.getuid() and not info.st_mode & 0o077)


def report_outcome(entry: Entry, slot: datetime) -> str | None:
    """Inspect only metadata (lstat) of the day's report and claim; never open them.

    `published` needs a nonempty private report plus a safe claim; a lone safe claim is `held`.
    """
    directory = entry.report_directory
    check_owned(os.lstat(directory), "Report directory")
    day = slot.astimezone(entry.zone).date().isoformat()
    report = claim = None
    with contextlib.suppress(FileNotFoundError):
        report = os.lstat(directory / f"{day}.md")
    with contextlib.suppress(FileNotFoundError):
        claim = os.lstat(directory / f".{day}.claim")
    if report is None and claim is None:
        return None
    if not private_file(claim):
        return "unknown"
    if report is None:
        return "held"
    return "published" if private_file(report) and report.st_size > 0 else "unknown"


def outcome(entry: Entry, source, slot: datetime | None, now: datetime) -> str:
    if slot is None:
        return "none"
    try:
        if entry.kind == "scheduler":
            result = ledger_outcome(source.state_directory / "runs.sqlite3", entry.id, slot)
        elif entry.kind == "script":
            result = last_outcome(source, slot)
        else:
            result = report_outcome(entry, slot)
    except (OSError, ValueError, sqlite3.Error):
        return "unknown"
    if result is None:
        return "pending" if now - slot <= entry.catch_up else "not-recorded"
    if entry.kind in ("scheduler", "script") and result not in LEDGER_OUTCOMES:
        return "unknown"  # Never print arbitrary database text.
    return result


# ---------------------------------------------------------------- views

def describe(entry: Entry, now: datetime) -> dict:
    days = "daily" if len(entry.weekdays) == 7 else ",".join(WEEKDAYS[d] for d in entry.weekdays)
    nxt = next_slot(entry, now)
    row = {"id": entry.id, "mode": entry.kind, "state": "unknown", "running": None,
           "schedule": {"weekdays": [WEEKDAYS[d] for d in entry.weekdays], "at": f"{entry.at:%H:%M}",
                        "timezone": entry.zone.key},
           "schedule_text": f"{days} {entry.at:%H:%M} {entry.zone.key}",
           "next_slot": nxt.astimezone(entry.zone).isoformat(timespec="minutes") if nxt else None,
           "last_slot": None, "last_outcome": "unknown", "detail": None}
    if entry.kind == "draft":
        row["next_slot"], row["last_outcome"] = None, "none"
        try:
            os.lstat(plist_path(entry))
            row["state"], row["detail"] = "drift", "a plist exists for a draft entry"
        except FileNotFoundError:
            row["state"] = "draft"
        except OSError:
            pass
        return row
    try:
        source = verify(entry)
    except Drift as exc:
        row["state"], row["detail"] = "drift", str(exc)
        return row
    except (Unavailable, OSError, ValueError) as exc:
        row["detail"] = str(exc) if isinstance(exc, Unavailable) else "verification unavailable"
        return row
    if entry.kind == "scheduler":
        row["mode"] = f"scheduler/{source.jobs[0].mode}"
    p = probe(entry)
    row["state"], row["running"] = classify(p), p.running
    last = last_slot(entry, now)
    row["last_slot"] = last.astimezone(entry.zone).isoformat(timespec="minutes") if last else None
    row["last_outcome"] = outcome(entry, source, last, now)
    return row


def print_rows(rows: list[dict]) -> None:
    for r in rows:
        running = " (running)" if r["running"] else ""
        print(f"{r['id']}  {r['mode']}  {r['state']}{running}  {r['schedule_text']}  "
              f"next={r['next_slot'] or '-'}  last={r['last_slot'] or '-'} {r['last_outcome']}")
        if r["detail"]:
            print(f"  {r['detail']}")


def show_list(as_json: bool, now: datetime) -> int:
    rows = [describe(entry, now) for entry in load_registry()]
    if as_json:
        print(json.dumps({"timers": rows}, indent=2))
    elif rows:
        print_rows(rows)
    else:
        print("No registered timers.")
    return 0


# ---------------------------------------------------------------- toggles

def checked_entry(ident: str) -> Entry:
    entry = find(load_registry(), ident)
    require(entry is not None, "Not registered")
    require(entry.kind != "draft", f"{entry.id}: draft entries are not installed and cannot be toggled")
    try:
        verify(entry)
    except (Drift, Unavailable) as exc:
        raise ValueError(f"{entry.id}: refusing; {exc}") from None
    return entry


def disable(ident: str) -> int:
    entry = checked_entry(ident)
    target = f"{domain()}/{entry.label}"
    p = probe(entry)
    if classify(p) == "disabled":
        print(f"{entry.id}: already disabled")
        return 0
    require(p.loaded is not None and p.disabled is not None, f"{entry.id}: refusing; launchd state is unknown")
    require(not p.loaded or p.path_ok, f"{entry.id}: refusing; the loaded service uses a different plist")
    require(p.running is False, f"{entry.id}: refusing; the job is running or its process state is unclear")
    # Setting the override on a verified unloaded service cannot stop or start work, so it is
    # allowed in a window; this restores the disabled state after a partial enable.
    require(not p.loaded or not in_window(entry, utcnow()),
            f"{entry.id}: refusing inside a due or catch-up window; retry later")
    if not p.disabled:
        code, _ = launchctl("disable", target)
        p = probe(entry)
        if p.disabled is not True:
            print(f"{entry.id}: launchctl disable not confirmed (status {code}); observed state {classify(p)}",
                  file=sys.stderr)
            return 1 if p.disabled is False and p.loaded is not None else 3
    if p.loaded:
        # Recheck immediately before unloading: never stop active work or a due slot.
        if not (p.path_ok and p.running is False) or in_window(entry, utcnow()):
            print(f"{entry.id}: PARTIAL: disable override set but the service is still loaded "
                  "(busy, unclear or due); rerun disable later", file=sys.stderr)
            return 3
        code, _ = launchctl("bootout", target)
        p = probe(entry)
        if classify(p) != "disabled":
            print(f"{entry.id}: PARTIAL: override set but unload not confirmed (status {code}; state {classify(p)})",
                  file=sys.stderr)
            return 3
    if classify(p) != "disabled":
        print(f"{entry.id}: PARTIAL: observed state {classify(p)}", file=sys.stderr)
        return 3
    print(f"{entry.id}: disabled")
    return 0


def enable(ident: str) -> int:
    entry = checked_entry(ident)
    p = probe(entry)
    state = classify(p)
    if state == "active":
        print(f"{entry.id}: already active")
        return 0
    require(state == "disabled", f"{entry.id}: refusing; only verified disabled entries can be enabled (state {state})")
    require(not in_window(entry, utcnow()), f"{entry.id}: refusing inside a due or catch-up window; retry later")
    code, _ = launchctl("enable", f"{domain()}/{entry.label}")
    p = probe(entry)
    if not (p.disabled is False and p.loaded is False):
        print(f"{entry.id}: launchctl enable not confirmed (status {code}); observed state {classify(p)}",
              file=sys.stderr)
        return 1 if classify(p) == "disabled" else 3
    # Recheck pins and the window immediately before loading: bootstrap can dispatch a RunAtLoad timer.
    try:
        verify(entry)
        reason = "inside a due or catch-up window" if in_window(entry, utcnow()) else None
    except (Drift, Unavailable, OSError, ValueError):
        reason = "verification failed"
    if reason:
        print(f"{entry.id}: PARTIAL: override cleared but not loaded ({reason}); run disable to restore "
              "the disabled state, then enable outside the window", file=sys.stderr)
        return 3
    code, _ = launchctl("bootstrap", domain(), str(plist_path(entry)))
    p = probe(entry)
    if classify(p) != "active":
        print(f"{entry.id}: PARTIAL: override cleared but load not confirmed (status {code}; state {classify(p)}); "
              "run disable to restore the disabled state", file=sys.stderr)
        return 3
    print(f"{entry.id}: active")
    return 0


# ---------------------------------------------------------------- CLI

ACTIONS = ("list", "enable", "disable", "script-check", "script-tick")


def redacted(call):
    """Run a registry or script command; errors print only messages or exception type names."""
    try:
        return call()
    except KeyboardInterrupt:
        return 130
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        message = CONTROL.sub("", str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        print(f"freehand-scheduler: {message}", file=sys.stderr)
        return 1


def registered_status(ident: str, report: bool) -> int | None:
    """Registry view of parsed `status ID` without --config; None when there is no registry or ID."""
    def view() -> int | None:
        try:
            os.lstat(registry_path())
        except FileNotFoundError:
            return None
        entry = find(load_registry(), ident)
        if entry is None:
            return None
        require(not report,
                f"{entry.id} is a registered timer; registry status has no --report (pass --config with its file)")
        print_rows([describe(entry, utcnow())])
        return 0
    return redacted(view)


def command(args) -> int:
    """Dispatch a parsed registry or local-script command from the main CLI."""
    def dispatch() -> int:
        if args.action == "list":
            return show_list(args.json, utcnow())
        if args.action == "enable":
            return enable(args.id)
        if args.action == "disable":
            return disable(args.id)
        if args.action == "script-check":
            return check(args.file)
        return tick(args.file)
    return redacted(dispatch)
