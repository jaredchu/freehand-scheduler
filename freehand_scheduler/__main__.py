"""Run file-configured Freehand jobs through ACP."""
from __future__ import annotations

import argparse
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
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from . import agent, evidence, local_script, maintenance, workspace as actions
from .acp import ACP, ACPError
from .config import JOB_ID, Config, Job, due_slot, read_config, require
from .updates import UpdateFailure, open_workspace

SUPPORTED_VERSIONS = ("freehand 0.1.5", "freehand 0.1.6", "freehand 0.2.0")
LABEL_PREFIX = "io.freehand-scheduler."
DEFAULT_LABEL = LABEL_PREFIX + "user"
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


def expand_job_path(config: Config, job: Job, path: Path, label: str) -> Path:
    try:
        return config.path.parent / path.expanduser()
    except RuntimeError as exc:
        raise ValueError(f"{job.id}: cannot resolve home directory for {label}") from exc


def check_workspace_locations(config: Config) -> None:
    # The log, state directory and ledger are shared by all jobs in a config.
    for job in config.jobs:
        if job.actions or job.mode == "native":
            project = expand_job_path(config, job, job.working_directory, "working directory")
            actions.check_placement(config, project)


def prepare_inputs(
    config: Config, job: Job, project: Path, profile: Path,
) -> tuple[dict[str, str], bytes | None, tuple[bytes, ...]]:
    """Validate and freeze reader inputs without invoking any helper or action."""
    docs = agent.documents(job, project, profile)
    if job.maintenance:
        maintenance.check_recovery(config.state_directory / "maintenance-reconcile.json")
        maintenance.inspect(job.maintenance, project)
    source = evidence.verified_source(config, job.evidence, project) if job.evidence else None
    frozen = actions.prepare(config, job, project) if job.actions else ()
    return docs, source, frozen


def check_files(config: Config) -> None:
    check_workspace_locations(config)
    check_executable(config)
    for job in config.jobs:
        working_directory = expand_job_path(config, job, job.working_directory, "working directory")
        require(working_directory.is_dir(), f"{job.id}: working directory is unavailable")
        prompt_file = expand_job_path(config, job, job.prompt_file, "prompt file")
        require(prompt_file.is_file(), f"{job.id}: prompt file is unavailable")
        if job.mode == "native":
            check_native_project(config, job, working_directory)
            read_prompt(config, job)
        if job.mode in ("agent", "workspace"):
            prepare_inputs(config, job, working_directory.resolve(strict=True), freehand_profile())
        if job.write_files:
            with open_workspace(working_directory, job.write_files):
                pass


def freehand_profile() -> Path:
    return Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand").expanduser().resolve()


def runtime_path(config: Config) -> str:
    inherited = (os.path.abspath(entry) for entry in os.get_exec_path() if entry)
    directories = (*inherited, str(config.freehand.parent), str(Path(sys.executable).parent),
                   *os.defpath.split(os.pathsep), "/usr/sbin", "/sbin")
    return os.pathsep.join(dict.fromkeys(directories))


def check_native_project(config: Config, job: Job, directory: Path) -> None:
    require(directory == directory.resolve(strict=True), f"{job.id}: use the canonical project path")
    actions.check_placement(config, directory)
    agent.check_project(job, directory, freehand_profile())


def freehand_environment(config: Config, guard: Path | None, *, writing: bool) -> dict[str, str]:
    profile = freehand_profile()
    settings = profile / "config.json"
    if settings.is_file():
        try:
            profile_config = json.loads(settings.read_text(encoding="utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("Freehand profile config contains invalid JSON") from None
        require(isinstance(profile_config, dict), "Freehand profile config must be a JSON object")
        hooks = profile_config.get("hooks")
        require(hooks is None or (isinstance(hooks, dict) and not any(hooks.values())),
                "Report jobs require a Freehand profile without lifecycle hooks")
        require(not writing or not profile_config.get("mcp_servers"),
                "Write-enabled jobs require a Freehand profile without configured MCP servers")
    env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "TMPDIR") if key in os.environ}
    env["FREEHAND_HOME"] = str(profile)
    env["PATH"] = runtime_path(config)
    if guard is not None:
        env["PATH"] = os.pathsep.join((str(guard), env["PATH"]))
    return env


def read_prompt(config: Config, job: Job) -> str:
    limit = 64 * 1024
    prompt_file = expand_job_path(config, job, job.prompt_file, "prompt file")
    fd = os.open(prompt_file, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        require(stat.S_ISREG(os.fstat(source.fileno()).st_mode), f"{job.id}: prompt must be a regular file")
        payload = source.read(limit + 1)
    require(len(payload) <= limit, f"{job.id}: prompt exceeds 64 KiB")
    if job.mode == "native":
        require(hashlib.sha256(payload).hexdigest() == job.prompt_sha256,
                f"{job.id}: native prompt does not match approved SHA-256")
    prompt = payload.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").strip()
    require(bool(prompt), f"{job.id}: prompt is empty")
    return prompt


def run_job(config: Config, db: sqlite3.Connection, job: Job, slot: str, trigger: str) -> bool:
    native = job.mode == "native"
    if native:
        require(job.allow_user_commands is True, "Native commands are not authorized")
        require(trigger == "scheduled" and job.enabled, "Native jobs are enabled scheduled-only jobs")
    worker = any(action.scheduled_worker for action in job.actions)
    if worker:
        # Direct guard: the session handoff exists only for an enabled scheduled tick.
        require(job.mode == "workspace" and trigger == "scheduled" and job.enabled,
                "Worker handoff jobs are enabled scheduled-only jobs")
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
    memory_key = None
    is_agent = job.mode in ("agent", "workspace")
    writes = bool(job.write_files or job.maintenance)
    journal = review = None
    marker = config.state_directory / "maintenance-reconcile.json"
    deferred = False
    stop_handlers = {}

    def defer_stop(signum, frame):
        nonlocal deferred
        deferred = True

    try:
        working_directory = expand_job_path(config, job, job.working_directory, "working directory")
        require(working_directory.is_dir(), f"{job.id}: working directory is unavailable")
        prompt = read_prompt(config, job)
        with contextlib.ExitStack() as stack:
            workspace = stack.enter_context(open_workspace(working_directory, job.write_files)) if job.write_files else None
            guard = None
            if not native:
                guard_dir = stack.enter_context(tempfile.TemporaryDirectory(prefix="shell-guard-", dir=config.state_directory))
                guard = Path(guard_dir)
                require(os.pathsep not in str(guard), "Guard directory must be a single PATH entry")
            env = freehand_environment(config, guard, writing=writes or native)
            command = [config.freehand]
            if native or is_agent:
                profile = Path(env["FREEHAND_HOME"])
                if job.model:
                    command.extend(["--model", job.model])
                if job.effort:
                    command.extend(["--effort", job.effort])
            if native:
                check_native_project(config, job, working_directory)
            elif is_agent:
                working_directory = working_directory.resolve(strict=True)
                docs, source, frozen = prepare_inputs(config, job, working_directory, profile)
                agent.prepare_reader(guard)
                env["PATH"] = str(guard)
                previous = None
                if job.memory:
                    memory_key = agent.memory_scope(config, job, working_directory, profile)
                    db.execute(agent.MEMORY_TABLE)
                    row = db.execute("SELECT summary FROM agent_memory WHERE scope=?", (memory_key,)).fetchone()
                    previous = row[0] if row else None
            else:
                bash = guard / "bash"
                bash.write_text("#!/bin/sh\nprintf '%s\\n' 'Bash is disabled for scheduled reports.' >&2\nexit 126\n")
                bash.chmod(0o700)
            version = subprocess.run([config.freehand, "--version"], env=env, cwd=working_directory,
                                     capture_output=True, text=True, check=True, timeout=10)
            require(version.stdout.strip() in SUPPORTED_VERSIONS,
                    f"Command guard requires {' or '.join(SUPPORTED_VERSIONS)}")
            with (config.state_directory / "acp.stderr.log").open("ab") as diagnostics:
                if native:
                    # Share the same monotonic clock budget with local tools. These
                    # hints identify a run; they are not permission or attestation.
                    deadline = time.monotonic() + job.timeout_seconds
                    env.update(SCHEDULED_JOB=job.id, SCHEDULED_SLOT=slot,
                               SCHEDULED_PROJECT=str(working_directory),
                               SCHEDULED_DEADLINE_MONOTONIC=str(deadline))
                child = subprocess.Popen([*command, "acp"], cwd=working_directory, env=env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                                         start_new_session=True)
                if not native:
                    deadline = time.monotonic() + job.timeout_seconds
                client = ACP(child, deadline, agent=is_agent, native=native)
                completed = False
                try:
                    hello = client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
                    require(hello.get("protocolVersion") == 1, "Freehand did not negotiate ACP v1")
                    created = client.request("session/new", {"cwd": str(working_directory), "mcpServers": []})
                    session_id = created.get("sessionId")
                    require(isinstance(session_id, str) and bool(session_id), "Freehand returned an invalid session ID")
                    client.session_id = session_id
                    db.execute("UPDATE runs SET session_id=? WHERE job_id=? AND slot=? AND trigger=?",
                               (client.session_id, *key))
                    db.commit()
                    handoff = None
                    if worker:
                        # Do not open the worker config through the ordinary blocking reader first.
                        handoff = agent.worker_session(profile, session_id, working_directory, job)
                    elif is_agent or native:
                        agent.verify_session(profile, session_id, working_directory, job)
                    if is_agent:
                        if job.evidence:
                            packet = evidence.collect(config, job.evidence, source, slot, client.deadline)
                            if job.maintenance:
                                # Open only a requested weekly path; compare the three original
                                # reader snapshots before exposing any evidence to the model.
                                review = maintenance.review_input(packet, job.maintenance, slot)
                                weekly = maintenance.weekly_path(job.maintenance, slot) if review.weekly else None
                                journal = stack.enter_context(maintenance.open_journal(
                                    working_directory, job.maintenance, weekly))
                                maintenance.check_state(journal, job.maintenance, review, docs)
                            docs.update(evidence.parts(packet))
                        if job.actions:
                            recheck = None
                            if worker:
                                # Never hand an earlier run's session to the coordinator.
                                reused = db.execute(
                                    "SELECT 1 FROM runs WHERE session_id=? AND NOT (job_id=? AND slot=? AND trigger=?)",
                                    (session_id, *key)).fetchone()
                                require(reused is None, "Freehand reused a session from a previous run")

                                # Bound to the original trusted inputs; invoke repeats it just before the coordinator.
                                def recheck(profile=profile, session_id=session_id, cwd=working_directory, job=job):
                                    return agent.worker_session(profile, session_id, cwd, job)
                            docs.update(actions.invoke(config, job, working_directory, frozen, slot, client.deadline,
                                                       session=handoff, verify=recheck))
                        prompt = agent.agent_prompt(guard, prompt, docs, previous)
                        if journal:
                            prompt = maintenance.instructions(prompt, job.maintenance, review)
                    if workspace:
                        prompt = workspace.prompt(prompt, agent=is_agent)
                    result = client.request("session/prompt", {
                        "sessionId": client.session_id, "prompt": [{"type": "text", "text": prompt}]
                    })
                    require(result.get("stopReason") == "end_turn", f"ACP stopped with {result.get('stopReason')}")
                    if is_agent or native:
                        require(not client.active_tool, "Agent finished with an incomplete tool call")
                    if is_agent:
                        require(client.tool_calls > 0, "Agent completed without document tools")
                        agent.verify_reads(guard, job, docs, client.tool_calls)
                    answer = "".join(client.answer).strip()
                    require(bool(answer), "Freehand completed without a report")
                    completed = True
                finally:
                    client.close(cancel=not completed)
            if workspace or journal:
                # Keep stop signals from splitting file operations and their ledger record.
                if threading.current_thread() is threading.main_thread():
                    for sig in (signal.SIGINT, signal.SIGTERM):
                        stop_handlers[sig] = signal.signal(sig, defer_stop)
                try:
                    if workspace:
                        report = workspace.apply(answer)
                    else:
                        report = maintenance.apply(journal, job.maintenance, review, slot, answer, marker=marker)
                except (OSError, ValueError) as exc:
                    # Record the failed outcome before ExitStack runs cleanup.
                    error = str(exc).encode("utf-8", errors="backslashreplace").decode("utf-8")
                    if isinstance(exc, UpdateFailure):
                        report = exc.report
                        if isinstance(exc.__cause__, KeyboardInterrupt):
                            status, deferred = "interrupted", True
                except KeyboardInterrupt:
                    status, error, deferred = "interrupted", "Scheduler received a stop signal", True
                else:
                    status = "succeeded"
            else:
                status, report = "succeeded", answer
    except KeyboardInterrupt:
        if writes and (report is not None or error is not None):
            report = "\n\n".join(filter(None, (report, "Cleanup interrupted by a stop signal.")))
        else:
            status, error = "interrupted", "Scheduler received a stop signal"
        raise
    except (OSError, ValueError, TypeError, KeyError, ACPError, subprocess.SubprocessError) as exc:
        message = str(exc).encode("utf-8", errors="backslashreplace").decode("utf-8")
        if writes and (report is not None or error is not None):
            report = "\n\n".join(filter(None, (report, f"Cleanup warning: {message}")))
        else:
            status, error = "failed", message
    finally:
        try:
            if memory_key and status == "succeeded":
                agent.save_memory(db, memory_key, report)
            db.execute("UPDATE runs SET finished_at=?, status=?, tool_calls=?, report=?, error=? "
                       "WHERE job_id=? AND slot=? AND trigger=?",
                       (timestamp(), status, client.tool_calls if client else 0, report, error, *key))
            db.commit()
            if journal and status == "succeeded":
                marker.unlink(missing_ok=True)
        finally:
            for sig, handler in stop_handlers.items():
                signal.signal(sig, handler)
    if deferred:
        raise KeyboardInterrupt
    print(f"{job.id}: {status}" + (f" ({error_text(error)})" if error else ""), file=sys.stderr)
    return status == "succeeded"


def execute(config: Config, job_id: str | None = None, *, now: datetime | None = None) -> int:
    current = now or datetime.now(UTC)
    manual = job_id is not None
    trigger = "manual" if manual else "scheduled"
    if manual:
        jobs = [(job, current) for job in config.jobs if job.id == job_id]
        require(bool(jobs), f"Unknown job: {job_id}")
        require(jobs[0][0].mode != "native", "Native jobs are scheduled-only; manual run refused")
        require(not jobs[0][0].actions, "Workspace actions are scheduled-only; manual run refused")
    else:
        jobs = [(job, slot) for job in config.jobs if job.enabled
                and (slot := due_slot(job, current, config.zone, config.catch_up))]
    check_workspace_locations(config)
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


def launch_agent(config: Config, *, label: str = DEFAULT_LABEL) -> dict:
    require(label.startswith(LABEL_PREFIX) and bool(JOB_ID.fullmatch(label[len(LABEL_PREFIX):])),
            f"LaunchAgent label must be {LABEL_PREFIX} followed by a valid job ID")
    check_executable(config)
    return {
        "Label": label,
        "ProgramArguments": [sys.executable, "-B", "-m", "freehand_scheduler", "--config", str(config.path), "launchd-tick"],
        "EnvironmentVariables": {
            "PATH": runtime_path(config),
            "FREEHAND_HOME": str(freehand_profile()),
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
    parser.add_argument("--config", type=Path, default=None,
                        help="scheduler job file (default: jobs.toml); not used by registry or script commands")
    cmds = parser.add_subparsers(dest="action", required=True)
    cmds.add_parser("check", help="validate the job file without running jobs")
    cmds.add_parser("tick", help="run due enabled jobs (live)")
    cmds.add_parser("launchd-tick", help="tick from a LaunchAgent, logging beside the config")
    cmds.add_parser("run", help="run one report or agent job now (live)").add_argument("job_id")
    status = cmds.add_parser("status", help="show run history; a registered ID without --config shows its timer")
    status.add_argument("job_id", nargs="?")
    status.add_argument("--report", action="store_true")
    launch = cmds.add_parser("launch-agent", allow_abbrev=False, help="print a LaunchAgent plist")
    launch.add_argument("--label", default=DEFAULT_LABEL, help="LaunchAgent label (default: %(default)s)")
    cmds.add_parser("list", help="list registered timers (read-only)").add_argument("--json", action="store_true")
    cmds.add_parser("enable", help="enable a verified disabled registered timer").add_argument("id")
    cmds.add_parser("disable", help="disable an idle registered timer").add_argument("id")
    cmds.add_parser("script-check", help="validate a pinned local script without running it").add_argument(
        "file", type=Path)
    cmds.add_parser("script-tick", help="run a due pinned local script once").add_argument("file", type=Path)
    args = parser.parse_args(argv)
    if args.action in local_script.ACTIONS:
        if args.config is not None:
            parser.error(f"{args.action} does not use --config")
        return local_script.command(args)
    if args.action == "status" and args.config is None and args.job_id is not None:
        # Same parsed arguments as the ledger view: abbreviations and "--" cannot bypass this route.
        handled = local_script.registered_status(args.job_id, args.report)
        if handled is not None:
            return handled
    try:
        config = read_config(args.config or Path("jobs.toml"))
        if args.action == "launchd-tick":
            check_workspace_locations(config)
            log = config.path.parent / "launchd.log"
            with log.open("a") as diagnostics, contextlib.redirect_stderr(diagnostics):
                try:
                    return execute(config)
                except (OSError, KeyError, ValueError, TypeError, sqlite3.Error) as exc:
                    print(f"{timestamp()} {error_text(str(exc))}", file=diagnostics)
                    return 1
        if args.action == "check":
            check_files(config)
            for job in config.jobs:
                if job.mode == "native":
                    if job.allow_user_commands:
                        print(f"{job.id}: native (scheduled-only; commands run as your user; NOT sandboxed)")
                    else:
                        print(f"{job.id}: native draft (disabled; commands NOT authorized)")
                if job.mode in ("agent", "workspace"):
                    label = f"workspace ({len(job.actions)} fixed actions; scheduled-only)" if job.actions else "document agent"
                    print(f"{job.id}: {label}; {len(job.read_files)} read, {len(job.skills)} skills, "
                          f"{len(job.write_files)} whole-file write, memory={job.memory}, evidence={bool(job.evidence)}, "
                          f"maintenance={bool(job.maintenance)}")
                    if m := job.maintenance:
                        print(f"  Bounded updates: {m.notes}, {m.context}, {m.register}; "
                              f"create-only: {m.weekly_prefix}YYYY-MM-DD.md")
            print(f"Valid: {len(config.jobs)} job(s), {sum(j.enabled for j in config.jobs)} enabled")
        elif args.action == "status":
            show_status(config, args.job_id, args.report)
        elif args.action == "launch-agent":
            sys.stdout.buffer.write(plistlib.dumps(launch_agent(config, label=args.label)))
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
