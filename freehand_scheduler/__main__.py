"""Run file-configured Freehand reports through ACP."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import plistlib
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .acp import ACP, ACPError
from .config import Config, Job, due_slot, read_config, require

VERSION = "freehand 0.1.5"
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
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


def timestamp(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="microseconds")


def error_text(message: str) -> str:
    return CONTROL.sub("", message)


def check_executable(config: Config) -> None:
    require(config.freehand is not None and config.freehand.is_file() and os.access(config.freehand, os.X_OK),
            "Install Freehand or set freehand to the path of its CLI")


def check_files(config: Config) -> None:
    check_executable(config)
    for job in config.jobs:
        require(job.working_directory.is_dir(), f"{job.id}: working directory is unavailable")
        require(job.prompt_file.is_file(), f"{job.id}: prompt file is unavailable")


def freehand_environment(config: Config, guard: Path) -> dict[str, str]:
    profile = Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand").expanduser().resolve()
    settings = profile / "config.json"
    if settings.is_file():
        hooks = json.loads(settings.read_text()).get("hooks") or {}
        require(isinstance(hooks, dict) and not any(hooks.values()),
                "Report jobs require a Freehand profile without lifecycle hooks")
    env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "TMPDIR") if key in os.environ}
    env["FREEHAND_HOME"] = str(profile)
    env["PATH"] = os.pathsep.join((str(guard), str(config.freehand.parent), os.defpath, "/usr/sbin", "/sbin"))
    return env


def run_job(config: Config, db: sqlite3.Connection, job: Job, slot: str, trigger: str) -> bool:
    key = (job.id, slot, trigger)
    changed = db.execute(
        "INSERT INTO runs(job_id,slot,trigger,started_at,status) VALUES (?, ?, ?, ?, 'running') "
        "ON CONFLICT(job_id,slot,trigger) DO NOTHING", (*key, timestamp())
    ).rowcount
    db.commit()
    if not changed:
        return True

    status, report, error = "failed", None, None
    client = None
    try:
        require(job.working_directory.is_dir(), f"{job.id}: working directory is unavailable")
        require(job.prompt_file.stat().st_size <= 65536, f"{job.id}: prompt exceeds 64 KiB")
        prompt = job.prompt_file.read_text().strip()
        require(bool(prompt), f"{job.id}: prompt is empty")
        with tempfile.TemporaryDirectory(prefix="shell-guard-", dir=config.state_directory) as guard_dir:
            guard = Path(guard_dir)
            bash = guard / "bash"
            bash.write_text("#!/bin/sh\nprintf '%s\\n' 'Bash is disabled for scheduled reports.' >&2\nexit 126\n")
            bash.chmod(0o700)
            env = freehand_environment(config, guard)
            version = subprocess.run([config.freehand, "--version"], env=env, cwd=job.working_directory,
                                     capture_output=True, text=True, check=True, timeout=10)
            require(version.stdout.strip() == VERSION, f"Report command guard requires {VERSION}")
            with (config.state_directory / "acp.stderr.log").open("ab") as diagnostics:
                child = subprocess.Popen([config.freehand, "acp"], cwd=job.working_directory, env=env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                                         text=True, encoding="utf-8", start_new_session=True)
                client = ACP(child, time.monotonic() + job.timeout_seconds)
                try:
                    hello = client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
                    require(hello.get("protocolVersion") == 1, "Freehand did not negotiate ACP v1")
                    created = client.request("session/new", {"cwd": str(job.working_directory), "mcpServers": []})
                    client.session_id = created["sessionId"]
                    db.execute("UPDATE runs SET session_id=? WHERE job_id=? AND slot=? AND trigger=?",
                               (client.session_id, *key))
                    db.commit()
                    result = client.request("session/prompt", {
                        "sessionId": client.session_id, "prompt": [{"type": "text", "text": prompt}]
                    })
                    require(not client.tool_calls, "The report attempted a tool call")
                    require(result.get("stopReason") == "end_turn", f"ACP stopped with {result.get('stopReason')}")
                    report = "".join(client.answer).strip()
                    require(bool(report), "Freehand completed without a report")
                    status = "succeeded"
                finally:
                    client.close(cancel=status != "succeeded")
    except KeyboardInterrupt:
        status, error = "interrupted", "Scheduler received a stop signal"
        raise
    except (OSError, ValueError, TypeError, KeyError, ACPError, subprocess.SubprocessError) as exc:
        error = str(exc)
    finally:
        db.execute("UPDATE runs SET finished_at=?, status=?, tool_calls=?, report=?, error=? "
                   "WHERE job_id=? AND slot=? AND trigger=?",
                   (timestamp(), status, client.tool_calls if client else 0, report, error, *key))
        db.commit()
    print(f"{job.id}: {status}" + (f" ({error_text(error)})" if error else ""), file=sys.stderr)
    return status == "succeeded"


def execute(config: Config, job_id: str | None = None, *, now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    manual = job_id is not None
    trigger = "manual" if manual else "scheduled"
    if manual:
        jobs = [(job, current) for job in config.jobs if job.id == job_id]
        require(bool(jobs), f"Unknown job: {job_id}")
    else:
        jobs = [(job, slot) for job in config.jobs if job.enabled
                and (slot := due_slot(job, current, config.zone, config.catch_up))]
    if not jobs and not config.state_directory.exists():
        return 0
    check_executable(config)
    config.state_directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (config.state_directory / "runner.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if manual:
                print("The scheduler is busy.", file=sys.stderr)
                return 1
            return 0
        with contextlib.closing(sqlite3.connect(config.state_directory / "runs.sqlite3")) as db:
            db.execute(TABLE)
            db.execute("UPDATE runs SET status='interrupted', finished_at=?, error=? WHERE status='running'",
                       (timestamp(), "Previous scheduler exited while this run was active"))
            db.commit()
            outcomes = []
            for job, slot in jobs:
                if not manual and (now or datetime.now(UTC)) - slot > config.catch_up:
                    continue
                outcomes.append(run_job(config, db, job, timestamp(slot), trigger))
    return 0 if all(outcomes) else 1


def show_status(config: Config, job_id: str | None, include_report: bool) -> None:
    path = config.state_directory / "runs.sqlite3"
    if not path.is_file():
        print("No recorded runs.")
        return
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT slot,job_id,trigger,status,session_id,tool_calls,report,error FROM runs "
                          "WHERE (? IS NULL OR job_id=?) ORDER BY started_at DESC LIMIT ?",
                          (job_id, job_id, 1 if include_report else 20)).fetchall()
    if not rows:
        print("No recorded runs.")
    for slot, jid, trigger, status, sid, calls, report, error in rows:
        local = datetime.fromisoformat(slot).astimezone(config.zone).isoformat(timespec="seconds")
        print(f"{local}  {jid}  {trigger}  {status}  session={sid or '-'}  tool_calls={calls}")
        if error:
            print(error_text(error))
        if include_report and report:
            print("\n" + error_text(report))


def launch_agent(config: Config) -> dict:
    check_executable(config)
    return {
        "Label": "io.freehand-scheduler.user",
        "ProgramArguments": [sys.executable, "-B", "-m", "freehand_scheduler", "--config", str(config.path), "launchd-tick"],
        "EnvironmentVariables": {
            "PATH": os.pathsep.join((str(config.freehand.parent), os.defpath, "/usr/sbin", "/sbin")),
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
        },
        "StartInterval": 60,
        "ProcessType": "Background",
        "Umask": 0o077,
    }


def handle_stop(signum, frame):
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    signal.signal(signal.SIGTERM, handle_stop)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("jobs.toml"))
    cmds = parser.add_subparsers(dest="action", required=True)
    cmds.add_parser("check")
    cmds.add_parser("tick")
    cmds.add_parser("launchd-tick")
    cmds.add_parser("run").add_argument("job_id")
    status = cmds.add_parser("status")
    status.add_argument("job_id", nargs="?")
    status.add_argument("--report", action="store_true")
    cmds.add_parser("launch-agent")
    args = parser.parse_args(argv)
    try:
        if args.action == "launchd-tick":
            log = args.config.expanduser().resolve().parent / "launchd.log"
            with log.open("a") as diagnostics, contextlib.redirect_stderr(diagnostics):
                try:
                    return execute(read_config(args.config))
                except (OSError, KeyError, ValueError, TypeError, sqlite3.Error) as exc:
                    print(f"{timestamp()} {error_text(str(exc))}", file=diagnostics)
                    return 1
        config = read_config(args.config)
        if args.action == "check":
            check_files(config)
            print(f"Valid: {len(config.jobs)} job(s), {sum(j.enabled for j in config.jobs)} enabled")
        elif args.action == "status":
            show_status(config, args.job_id, args.report)
        elif args.action == "launch-agent":
            sys.stdout.buffer.write(plistlib.dumps(launch_agent(config)))
        else:
            return execute(config, getattr(args, "job_id", None))
    except KeyboardInterrupt:
        return 130
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        print(f"freehand-scheduler: {error_text(str(exc))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
