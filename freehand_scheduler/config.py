"""Read version-one TOML job definitions and calculate local calendar occurrences."""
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
class Job:
    id: str
    at: time
    weekdays: tuple[int, ...]
    working_directory: Path
    prompt_file: Path
    enabled: bool
    timeout_seconds: int
    write_files: tuple[str, ...] = ()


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


def parse_write_files(value: object, job_id: str) -> tuple[str, ...]:
    require(isinstance(value, list) and len(value) <= MAX_WRITE_FILES,
            f"{job_id}: write_files must list at most {MAX_WRITE_FILES} Markdown paths")
    seen = set()
    for name in value:
        require(isinstance(name, str) and name.endswith(".md") and "\\" not in name
                and not any(ord(char) < 32 or ord(char) == 127 for char in name)
                and all(part and not part.startswith(".") for part in name.split("/")),
                f"{job_id}: write_files requires relative Markdown paths without hidden or parent components")
        key = unicodedata.normalize("NFC", name).casefold()
        require(key not in seen, f"{job_id}: duplicate path in write_files")
        seen.add(key)
    return tuple(value)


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
    allowed = {"id", "at", "weekdays", "working_directory", "prompt_file", "enabled", "timeout_seconds", "write_files"}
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
        jobs.append(Job(identifier, time.fromisoformat(at), tuple(WEEKDAYS.index(day) for day in days),
                        local_path(entry.get("working_directory", "."), defer_home=True),
                        local_path(entry["prompt_file"], defer_home=True), enabled, timeout,
                        parse_write_files(entry.get("write_files", []), identifier)))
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
