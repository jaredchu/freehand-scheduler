"""Read TOML job definitions and calculate local calendar occurrences."""
from __future__ import annotations

import re
import shutil
import tomllib
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
HHMM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
JOB_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
MAX_WRITE_FILES = 8


@dataclass(frozen=True)
class Evidence:
    helper: str
    sha256: str
    max_age_seconds: int
    timeout_seconds: int


@dataclass(frozen=True)
class Action:
    skill: str
    spec: Evidence
    writer_recipe: str | None = None
    scheduled_worker: bool = False


@dataclass(frozen=True)
class Maintenance:
    notes: str
    context: str
    register: str
    weekly_prefix: str
    timezone: str


@dataclass(frozen=True)
class Job:
    id: str
    at: time
    weekdays: tuple[int, ...]
    working_directory: Path
    prompt_file: Path
    enabled: bool
    timeout_seconds: int
    write_files: tuple[str, ...] = ()
    mode: str = "report"
    model: str | None = None
    effort: str | None = None
    read_files: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    memory: bool = False
    evidence: Evidence | None = None
    maintenance: Maintenance | None = None
    actions: tuple[Action, ...] = ()
    prompt_sha256: str | None = None
    allow_user_commands: bool = False


@dataclass(frozen=True)
class Config:
    path: Path
    zone: ZoneInfo
    freehand: Path | None
    state_directory: Path
    catch_up: timedelta
    jobs: tuple[Job, ...]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def parse_files(value: object, job_id: str, field: str, limit: int) -> tuple[str, ...]:
    require(isinstance(value, list) and len(value) <= limit,
            f"{job_id}: {field} must list at most {limit} Markdown paths")
    seen = set()
    for name in value:
        require(isinstance(name, str) and name.endswith(".md") and "\\" not in name
                and not any(ord(char) < 32 or ord(char) == 127 for char in name)
                and all(part and not part.startswith(".") for part in name.split("/")),
                f"{job_id}: {field} requires relative Markdown paths without hidden or parent components")
        key = unicodedata.normalize("NFC", name).casefold()
        require(key not in seen, f"{job_id}: duplicate path in {field}")
        seen.add(key)
    return tuple(value)


def parse_evidence(value: object, job_id: str, *, limit: int = 60) -> Evidence:
    fields = {"helper", "sha256", "max_age_seconds", "timeout_seconds"}
    require(isinstance(value, dict) and value.keys() == fields,
            f"{job_id}: evidence requires exactly helper, sha256, max_age_seconds and timeout_seconds")
    helper, digest = value["helper"], value["sha256"]
    age, timeout = value["max_age_seconds"], value["timeout_seconds"]
    require(isinstance(helper, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\.py", helper),
            f"{job_id}: evidence helper must be a simple .py filename beside the config")
    require(isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest),
            f"{job_id}: invalid evidence SHA-256")
    require(type(age) is int and 1 <= age <= 86400, f"{job_id}: evidence max_age_seconds must be 1–86400")
    require(type(timeout) is int and 1 <= timeout <= limit, f"{job_id}: evidence timeout_seconds must be 1–{limit}")
    return Evidence(helper, digest, age, timeout)


def parse_actions(value: object, job_id: str, skills: list[str], timeout: int) -> tuple[Action, ...]:
    require(isinstance(value, list) and 1 <= len(value) <= 8, f"{job_id}: declare 1–8 workspace actions")
    actions: list[Action] = []
    for item in value:
        require(isinstance(item, dict) and item.get("skill") in skills,
                f"{job_id}: each action needs a listed skill")
        fields = dict(item)
        skill = fields.pop("skill")
        recipe = fields.pop("writer_recipe", None)
        if recipe is not None:
            require(skill == "agents-collab" and isinstance(recipe, str)
                    and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", recipe),
                    f"{job_id}: invalid agents-collab writer recipe")
        worker = fields.pop("scheduled_worker", False)
        require(type(worker) is bool, f"{job_id}: scheduled_worker must be true or false")
        require(not worker or (skill == "agents-collab" and recipe is not None),
                f"{job_id}: scheduled_worker requires an agents-collab action with writer_recipe")
        spec = parse_evidence(fields, job_id, limit=timeout)
        require(not any(a.spec.helper.casefold() == spec.helper.casefold() or a.spec.sha256 == spec.sha256
                        for a in actions), f"{job_id}: repeated workspace action")
        actions.append(Action(skill, spec, recipe, worker))
    require(sum(a.spec.timeout_seconds for a in actions) < timeout,
            f"{job_id}: reserve time for the workspace report")
    require(sum(a.scheduled_worker for a in actions) <= 1, f"{job_id}: opt in at most one scheduled_worker action")
    return tuple(actions)


SAMPLE_WEEKLY = "2000-01-03.md"
ZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]{0,63}(?:/[A-Za-z0-9_+-]{1,64}){0,3}")


def parse_maintenance(value: object, job_id: str, reads: tuple[str, ...]) -> Maintenance:
    fields = {"notes", "context", "register", "weekly_prefix", "timezone"}
    require(isinstance(value, dict) and value.keys() == fields,
            f"{job_id}: maintenance requires exactly notes, context, register, weekly_prefix and timezone")
    targets = parse_files([value["notes"], value["context"], value["register"]], job_id, "maintenance", 3)
    require(all(target in reads for target in targets),
            f"{job_id}: maintenance notes, context and register must also be listed in read_files")
    prefix = value["weekly_prefix"]
    require(isinstance(prefix, str) and 0 < len(prefix) <= 200,
            f"{job_id}: maintenance weekly_prefix must be a short relative path prefix")
    parse_files([prefix + SAMPLE_WEEKLY], job_id, "maintenance weekly_prefix", 1)
    weekly = re.compile(re.escape(unicodedata.normalize("NFC", prefix).casefold()) + r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.md")
    require(not any(weekly.fullmatch(unicodedata.normalize("NFC", target).casefold()) for target in targets),
            f"{job_id}: maintenance weekly reviews must not share a path with notes, context or register")
    zone = value["timezone"]
    require(isinstance(zone, str) and bool(ZONE_NAME.fullmatch(zone)), f"{job_id}: invalid maintenance timezone")
    try:
        ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        raise ValueError(f"{job_id}: unknown maintenance timezone") from None
    return Maintenance(*targets, prefix, zone)


def read_config(path: Path) -> Config:
    path = path.expanduser().resolve(strict=True)
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    unknown = cfg.keys() - {"timezone", "freehand", "state_directory", "catch_up_minutes", "jobs"}
    require(not unknown, f"Unknown configuration keys: {', '.join(sorted(unknown))}")
    zone = ZoneInfo(cfg["timezone"])

    def local_path(value: str, *, defer_home: bool = False) -> Path:
        configured = Path(value)
        if defer_home and configured.parts and configured.parts[0].startswith("~"):
            return configured
        return path.parent / configured.expanduser()

    bin_name = cfg.get("freehand")
    discovered = shutil.which("freehand") if bin_name is None else None
    freehand = None
    if bin_name is not None:
        freehand = local_path(bin_name).resolve()
    elif discovered:
        freehand = Path(discovered).absolute()
    state = local_path(cfg.get("state_directory", ".freehand-scheduler")).resolve()
    grace = cfg.get("catch_up_minutes", 30)
    require(type(grace) is int and 1 <= grace <= 1440, "catch_up_minutes must be 1–1440")
    entries = cfg.get("jobs")
    require(isinstance(entries, list) and bool(entries), "Define at least one [[jobs]] table")

    jobs = []
    ids = set()
    allowed = {"id", "at", "weekdays", "working_directory", "prompt_file", "enabled", "timeout_seconds",
               "write_files", "mode", "model", "effort", "read_files", "skills", "memory", "evidence", "maintenance", "actions",
               "allow_user_commands", "prompt_sha256"}
    for entry in entries:
        require(isinstance(entry, dict), "Each job must be a table")
        invalid = entry.keys() - allowed
        require(not invalid, f"Unknown job keys: {', '.join(sorted(invalid))}")
        identifier = entry["id"]
        require(isinstance(identifier, str) and bool(JOB_ID.fullmatch(identifier)), "Invalid job ID")
        require(identifier not in ids, f"Duplicate job ID: {identifier}")
        ids.add(identifier)
        at = entry["at"]
        require(isinstance(at, str) and bool(HHMM.fullmatch(at)), f"{identifier}: at must be HH:MM")
        days = entry.get("weekdays", list(WEEKDAYS))
        require(isinstance(days, list) and bool(days) and all(day in WEEKDAYS for day in days),
                f"{identifier}: weekdays must use mon through sun")
        timeout = entry.get("timeout_seconds", 120)
        require(type(timeout) is int and 1 <= timeout <= 3600, f"{identifier}: timeout_seconds must be 1–3600")
        enabled = entry.get("enabled", False)
        require(type(enabled) is bool, f"{identifier}: enabled must be true or false")
        mode = entry.get("mode", "report")
        require(mode in ("report", "agent", "workspace", "native"),
                f"{identifier}: mode must be report, agent, workspace or native")
        agent_keys = {"read_files", "skills", "memory", "model", "effort", "evidence", "maintenance", "actions"}
        require(mode in ("agent", "workspace", "native") or not agent_keys.intersection(entry),
                f"{identifier}: read_files, skills, memory, model, effort, evidence and maintenance require agent mode or workspace mode")
        model, effort = entry.get("model"), entry.get("effort")
        require(model is None or isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", model),
                f"{identifier}: invalid model")
        require(effort in (None, "none", "low", "medium", "high", "xhigh", "max"), f"{identifier}: invalid effort")
        pin = entry.get("prompt_sha256")
        authorized = entry.get("allow_user_commands", False)
        if mode == "native":
            incompatible = (agent_keys - {"model", "effort"}) | {"write_files"}
            require(not incompatible.intersection(entry),
                    f"{identifier}: native jobs cannot use scheduler inputs, actions, memory or updates")
            require(type(entry.get("allow_user_commands")) is bool,
                    f"{identifier}: native jobs require explicit boolean allow_user_commands")
            require(not enabled or authorized,
                    f"{identifier}: enabled native jobs require allow_user_commands = true")
            require(isinstance(pin, str) and re.fullmatch(r"[a-f0-9]{64}", pin),
                    f"{identifier}: native jobs require a lowercase prompt_sha256")
            require(model and effort and isinstance(entry.get("working_directory"), str)
                    and Path(entry["working_directory"]).is_absolute(),
                    f"{identifier}: native jobs require absolute working_directory, model and effort")
        else:
            require(not {"allow_user_commands", "prompt_sha256"}.intersection(entry),
                    f"{identifier}: command authorization and prompt_sha256 require native mode")
        memory = entry.get("memory", False)
        require(type(memory) is bool, f"{identifier}: memory must be true or false")
        skills = entry.get("skills", [])
        require(isinstance(skills, list) and len(skills) <= 8
                and all(isinstance(item, str) and JOB_ID.fullmatch(item) for item in skills)
                and len(set(skills)) == len(skills), f"{identifier}: invalid skills list")
        reads = parse_files(entry.get("read_files", []), identifier, "read_files", 32)
        writes = parse_files(entry.get("write_files", []), identifier, "write_files", MAX_WRITE_FILES)
        evidence = parse_evidence(entry["evidence"], identifier) if "evidence" in entry else None
        require(mode != "agent" or bool(reads or skills or evidence),
                f"{identifier}: agent mode requires read_files, skills or evidence")
        maintenance = parse_maintenance(entry["maintenance"], identifier, reads) if "maintenance" in entry else None
        require(maintenance is None or (evidence is not None and not writes),
                f"{identifier}: maintenance requires pinned evidence and no write_files")
        require(mode == "workspace" or "actions" not in entry, f"{identifier}: actions require workspace mode")
        actions = ()
        if mode == "workspace":
            require(not (memory or writes or evidence or maintenance),
                    f"{identifier}: workspace jobs cannot combine actions with memory, evidence or updates")
            require("working_directory" in entry and model and effort == "high",
                    f"{identifier}: workspace jobs require working_directory, model and high effort")
            actions = parse_actions(entry.get("actions"), identifier, skills, timeout)
        jobs.append(Job(identifier, time.fromisoformat(at), tuple(WEEKDAYS.index(day) for day in days),
                        local_path(entry.get("working_directory", "."), defer_home=True),
                        local_path(entry["prompt_file"], defer_home=True), enabled, timeout,
                        writes, mode, model, effort, reads, tuple(skills), memory, evidence, maintenance, actions, pin, authorized))
    return Config(path, zone, freehand, state, timedelta(minutes=grace), tuple(jobs))


def due_slot(job: Job, now: datetime, zone: ZoneInfo, grace: timedelta) -> datetime | None:
    now = now.astimezone(UTC)
    today = now.astimezone(zone).date()
    for offset in range(grace.days + 2):
        day = today - timedelta(days=offset)
        if day.weekday() not in job.weekdays:
            continue
        local = datetime.combine(day, job.at, zone)
        slot = local.astimezone(UTC)
        # Skip a missing local hour and choose the first occurrence of a repeated hour.
        if slot.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
            continue
        if now - grace <= slot <= now:
            return slot
    return None
