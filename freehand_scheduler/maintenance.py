"""Opt-in, bounded review-journal maintenance for pinned-evidence agent jobs.

The model never chooses paths, cursors, headings or attachment records. The scheduler derives them
from the validated ``REVIEW_INPUT`` line of the evidence packet, inserts bounded text into the
explicitly declared Markdown files, and installs the results with the existing exchange-and-rollback
transaction from ``updates``. This is a separate path from ``write_files``: its targets may be larger
than 64 KiB, but the model can only supply short inserts, never complete files.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import SAMPLE_WEEKLY, Maintenance, require
from .updates import DIRECTORY_FLAGS, Document, Workspace, open_parent, snapshot

MAX_JOURNAL = 2 * 1024 * 1024
MAX_JOURNALS = 6 * 1024 * 1024
MAX_UPDATES = 10000
MAX_ID = 2 ** 63 - 1
PREFIX = "REVIEW_INPUT "
INPUT_KEYS = {"base", "updates", "attachments", "weekly"}
ANSWER_KEYS = {"complete", "reviewed_updates", "report", "evidence_note", "register_insert",
               "context_insert", "weekly"}
LIMITS = {"report": 8192, "evidence_note": 8192, "register_insert": 2048, "context_insert": 1024, "weekly": 32768}
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
NOTE_HEADING = re.compile(r"## [0-9]{4}-[0-9]{2}-[0-9]{2} — \S.*")
NOTES_CURSOR = re.compile(r"Latest successfully reviewed cursor \*\*([0-9]+)\*\*")
CONTEXT_CURSOR = re.compile(r"Latest reviewed cursor \*\*([0-9]+)\*\*")
REGISTER_HEADING = "## Current monitoring status"
CONTEXT_HEADING = "## Current state"
# Scheduler- and human-only records. Model text containing them is rejected, never rewritten.
RESERVED = re.compile(r"pending\s+attachment|attachment\s+reviewed|reviewed\s+cursor|review_input", re.I)
UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f  ‪-‮⁦-⁩﻿\ud800-\udfff]")
STRUCTURE = re.compile(r" {0,3}(?:#|```|~~~|<!--|\|)")



@dataclass(frozen=True)
class Review:
    base: int
    updates: tuple[int, ...]
    attachments: tuple[tuple[int, int], ...]
    weekly: date | None


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _reject(value: str):
    raise ValueError


def _int(value: object, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= MAX_ID


def slot_days(spec: Maintenance, slot: str) -> tuple[date, date]:
    local = datetime.fromisoformat(slot).astimezone(ZoneInfo(spec.timezone)).date()
    return local, local - timedelta(days=local.weekday())


def period(monday: date) -> tuple[str, str]:
    """A weekly review named for a Monday reconciles the preceding Monday–Sunday week."""
    return (monday - timedelta(days=7)).isoformat(), (monday - timedelta(days=1)).isoformat()


def weekly_path(spec: Maintenance, slot: str) -> str:
    return f"{spec.weekly_prefix}{slot_days(spec, slot)[1].isoformat()}.md"


def review_input(packet: str, spec: Maintenance, slot: str) -> Review:
    """Parse the trusted first line of the helper text. Anything after it is untrusted."""
    monday = slot_days(spec, slot)[1]
    try:
        observed, separator, rest = packet.partition("\n")
        line, newline, _ = rest.partition("\n")
        if not (observed.startswith("Observed at ") and separator and newline and line.startswith(PREFIX)):
            raise ValueError
        data = json.loads(line[len(PREFIX):], object_pairs_hook=_unique, parse_float=_reject, parse_constant=_reject)
        if not isinstance(data, dict) or data.keys() != INPUT_KEYS:
            raise ValueError
        base, updates, attachments, weekly = (data[key] for key in ("base", "updates", "attachments", "weekly"))
        if not (_int(base, 0) and isinstance(updates, list) and isinstance(attachments, list)
                and len(updates) <= MAX_UPDATES and len(attachments) <= MAX_UPDATES):
            raise ValueError
        previous = base
        for update in updates:
            if not _int(update, 1) or update <= previous:
                raise ValueError
            previous = update
        known = set(updates)
        pairs = []
        for item in attachments:
            if not (isinstance(item, list) and len(item) == 2 and all(_int(value, 1) for value in item)
                    and item[0] in known):
                raise ValueError
            pairs.append((item[0], item[1]))
        if len({uid for uid, _ in pairs}) != len(pairs):
            raise ValueError
        if weekly is not None:
            if not (isinstance(weekly, str) and DATE.fullmatch(weekly) and date.fromisoformat(weekly) == monday):
                raise ValueError
            weekly = monday
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("Invalid REVIEW_INPUT in evidence; coverage unknown") from None
    return Review(base, tuple(updates), tuple(pairs), weekly)


@contextlib.contextmanager
def open_journal(path: Path, spec: Maintenance, weekly: str | None = None):
    """Snapshot the declared targets (and the optional weekly path) with the existing link and race guards."""
    with contextlib.ExitStack() as stack:
        root = os.open(path, DIRECTORY_FLAGS)
        stack.callback(os.close, root)
        # Weekly reviews go into an existing directory; the scheduler never creates directories.
        os.close(open_parent(root, spec.weekly_prefix + SAMPLE_WEEKLY))
        documents, inodes, total = {}, set(), 0
        for target in (spec.notes, spec.register, weekly, spec.context):
            if target is None:
                continue
            parent = open_parent(root, target)
            stack.callback(os.close, parent)
            name = target.rsplit("/", 1)[-1]
            current = snapshot(parent, name, limit=MAX_JOURNAL, label="Maintenance target")
            require(current is not None or target == weekly, f"Missing maintenance target: {target}")
            if current is not None:
                require("\0" not in current.content.decode("utf-8"), f"Maintenance target must be UTF-8 Markdown: {target}")
                require(current.metadata[:2] not in inodes, f"Maintenance targets refer to the same file: {target}")
                inodes.add(current.metadata[:2])
                if target != weekly:
                    total += len(current.content)
            documents[target] = Document(parent, name, current, MAX_JOURNAL)
        require(total <= MAX_JOURNALS, "Combined maintenance targets exceed 6 MiB")
        yield Workspace(path, root, documents)


def _text(journal: Workspace, path: str) -> str:
    return journal.documents[path].before.content.decode("utf-8")


def _visible(lines: list[str]):
    """Yield physical indexes and lines outside top-level Markdown fences."""
    closing = None
    for index, raw in enumerate(lines):
        line = raw.removesuffix("\r")
        if closing is not None:
            if closing.fullmatch(line):
                closing = None
            continue
        fence = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if fence:
            mark = fence[1]
            # A backtick info string cannot contain backticks. An inline
            # span like ```literal``` must not invert all following fences.
            if mark[0] != "`" or "`" not in line[fence.end():]:
                closing = re.compile(r" {0,3}" + mark[0] + "{" + str(len(mark)) + r",}[ \t]*")
                continue
        yield index, line


def _heading(lines: list[str], heading: str, path: str) -> int:
    found = [index for index, line in _visible(lines) if line.rstrip() == heading]
    require(len(found) == 1, f"{path} must contain exactly one '{heading}' heading")
    return found[0]


def _first_dated(lines: list[str], path: str) -> int:
    for index, line in _visible(lines):
        if NOTE_HEADING.fullmatch(line.rstrip()):
            return index
    raise ValueError(f"{path} has no dated '## YYYY-MM-DD — topic' heading to insert before")


def _context_cursor(lines: list[str], path: str) -> tuple[int, int]:
    visible = dict(_visible(lines))
    require(sum(len(CONTEXT_CURSOR.findall(line)) for line in visible.values()) == 1,
            f"{path} must contain exactly one 'Latest reviewed cursor **N**'")
    start = _heading(lines, CONTEXT_HEADING, path)
    for index, line in visible.items():
        if index <= start:
            continue
        if line.startswith('## ') or line.startswith('# '):
            break
        match = CONTEXT_CURSOR.search(line)
        if not match:
            continue
        top = index
        while top > start + 1 and visible.get(top - 1, '').lstrip().startswith('|'):
            top -= 1
        rows = [visible[i].strip() for i in range(top, index + 1)]
        require(len(rows) >= 3 and all(r.startswith('|') and r.endswith('|') for r in rows)
                and all(r.count('|') == rows[0].count('|') >= 3 for r in rows)
                and all(re.fullmatch(r':?-{3,}:?', cell.strip()) for cell in rows[1][1:-1].split('|')),
                f"{path}: the reviewed cursor must be in a data row of a Markdown table")
        return index, int(match.group(1))
    raise ValueError(f"{path}: the reviewed cursor must be under '{CONTEXT_HEADING}'")


def _structure(journal: Workspace, spec: Maintenance) -> tuple[int, int | None]:
    notes = _text(journal, spec.notes)
    _first_dated(notes.split("\n"), spec.notes)
    _heading(_text(journal, spec.register).split("\n"), REGISTER_HEADING, spec.register)
    cursor = _context_cursor(_text(journal, spec.context).split("\n"), spec.context)[1]
    notes_max = max((int(m[1]) for _, line in _visible(notes.split("\n"))
                     if (m := NOTES_CURSOR.fullmatch(line))), default=None)
    # Notes are written first and context last, so a notes cursor ahead of context means an
    # earlier multi-file run was interrupted. Never guess which part landed.
    require(notes_max is None or notes_max <= cursor,
            f"Interrupted or inconsistent maintenance: {spec.notes} records cursor {notes_max}, ahead of the "
            f"context cursor {cursor}. Reconcile the files manually before the next run.")
    return cursor, notes_max


def inspect(spec: Maintenance, project: Path) -> None:
    """Read-only check-time validation. Never runs the helper or writes."""
    with open_journal(project, spec) as journal:
        _structure(journal, spec)


def check_state(journal: Workspace, spec: Maintenance, review: Review, docs: dict[str, str]) -> None:
    for path in (spec.notes, spec.context, spec.register):
        require(docs.get(path) == _text(journal, path), f"Maintenance target changed between snapshots: {path}")
    cursor = _structure(journal, spec)[0]
    require(review.base == cursor, f"Evidence base {review.base} does not match the context cursor {cursor}; "
                                   "evidence is stale or out of order")


def instructions(prompt: str, spec: Maintenance, review: Review) -> str:
    if review.weekly:
        start, end = period(review.weekly)
        weekly = (f"Markdown body (at most 32768 bytes, no level-1 heading) reconciling {start} to {end}. "
                  f"Include the exact line 'Period: {start} to {end}' and a non-empty action on a line starting 'Actions:'.")
    else:
        weekly = "null; no weekly review is requested."
    contract = {
        "complete": "true only if you read every listed source, skill and evidence part and reviewed every update",
        "reviewed_updates": "the exact REVIEW_INPUT updates IDs in ascending order; [] when there are none",
        "report": "nonblank run summary, at most 8192 bytes",
        "evidence_note": "null when there are no updates; otherwise concise facts and actions, at most 8192 bytes",
        "register_insert": "null, or one line of at most 2048 bytes for the monitoring status; null without updates",
        "context_insert": "null, or one line of at most 1024 bytes for the current state; null without updates",
        "weekly": weekly,
    }
    targets = ", ".join((spec.notes, spec.context, spec.register))
    return (prompt + f"\n\nReview maintenance contract. Read a nonblank excerpt of each of {targets} and every "
            "evidence part before answering. Reply with ONLY one JSON object containing exactly the keys "
            "below. Do not propose file paths or complete files: the scheduler chooses targets, cursors, headings "
            "and attachment records from verified evidence. In evidence_note, inserts and weekly, never write "
            "headings, pipes, underlines, code fences, less-than signs, or the phrases 'Pending attachment', "
            "'Attachment reviewed', 'reviewed cursor' or 'REVIEW_INPUT'. Do not infer missing events from numeric "
            "gaps; report gaps instead. Set complete to false if anything could not be reviewed.\n"
            + json.dumps({"maintenance_contract": contract}, ensure_ascii=False))


def _structural(line: str) -> bool:
    # Check the content of nested block quotes and list items too. Consume
    # each container once, without repeatedly copying a potentially long line.
    containers = re.compile(r"(?:>|(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)[ \t]*")
    text = line.strip()
    start = 0
    while match := containers.match(text, start):
        start = match.end()
    content = text[start:]
    return bool(STRUCTURE.match(content) or re.fullmatch(r"=+|-+", content))


def _field(data: dict, key: str, kind: str) -> str:
    value = data[key]
    require(isinstance(value, str) and bool(value.strip()), f"Maintenance answer field {key} must be nonblank text")
    require(not UNSAFE.search(value), f"Maintenance answer field {key} contains control characters")
    require(len(value.encode("utf-8")) <= LIMITS[key], f"Maintenance answer field {key} is too long")
    if kind != "report":
        require(not RESERVED.search(value), f"Maintenance answer field {key} contains a scheduler-only marker")
        require(kind != "line" or "\n" not in value, f"Maintenance answer field {key} must be a single line")
        require("|" not in value and "<" not in value and "```" not in value and "~~~" not in value
                and not any(_structural(line) for line in value.split("\n")),
                f"Maintenance answer field {key} contains a heading or structural Markdown")
    return value.strip()


def decode_answer(answer: str, review: Review) -> dict[str, str | None]:
    if answer.startswith("```json\n") and answer.endswith("\n```"):
        answer = answer.removeprefix("```json\n").removesuffix("\n```")
    try:
        data = json.loads(answer, object_pairs_hook=_unique, parse_float=_reject, parse_constant=_reject)
    except (ValueError, RecursionError):
        raise ValueError("Maintenance answer is not a strict JSON object; no files changed") from None
    require(isinstance(data, dict) and data.keys() == ANSWER_KEYS,
            "Maintenance answer must contain exactly " + ", ".join(sorted(ANSWER_KEYS)))
    require(data["complete"] is True, "Agent reported an incomplete review; no files changed")
    ids = data["reviewed_updates"]
    require(isinstance(ids, list) and all(type(item) is int for item in ids) and tuple(ids) == review.updates,
            "Reviewed update IDs do not match the evidence; no files changed")
    result = {"report": _field(data, "report", "report")}
    optional = {"evidence_note": "note", "register_insert": "line", "context_insert": "line"}
    if review.updates:
        require(data["evidence_note"] is not None, "evidence_note is required when there are new updates")
    else:
        require(all(data[key] is None for key in optional),
                "Without new updates, evidence_note, register_insert and context_insert must be null")
    for key, kind in optional.items():
        result[key] = None if data[key] is None else _field(data, key, kind)
    require((data["weekly"] is None) == (review.weekly is None),
            "weekly must be supplied exactly when a weekly review is requested")
    result["weekly"] = None
    if review.weekly:
        body = _field(data, "weekly", "weekly")
        start, end = period(review.weekly)
        lines = [line.strip() for line in body.split("\n")]
        require(f"Period: {start} to {end}" in lines and any(line.startswith("Actions:") and line[8:].strip() for line in lines),
                f"Weekly review must state 'Period: {start} to {end}' and an 'Actions:' line")
        result["weekly"] = body
    return result


def _encode(lines: list[str], path: str) -> bytes:
    content = "\n".join(lines).encode("utf-8")
    require(len(content) <= MAX_JOURNAL, f"Updated maintenance target would exceed 2 MiB: {path}")
    return content


def check_recovery(marker: Path) -> None:
    try:
        marker.lstat()
    except FileNotFoundError:
        return
    raise ValueError(f"Maintenance requires manual reconciliation; inspect {marker.name} before retrying")


def apply(journal: Workspace, spec: Maintenance, review: Review, slot: str, answer: str,
          *, marker: Path) -> str:
    data = decode_answer(answer, review)
    local, monday = slot_days(spec, slot)
    cursor, notes_max = _structure(journal, spec)
    require(review.base == cursor, "Evidence base no longer matches the context cursor")
    changes: dict[str, bytes] = {}
    label = local.isoformat()
    if review.updates:
        first, last = review.updates[0], review.updates[-1]
        require(last > cursor and (notes_max is None or last > notes_max), "Maintenance cursor would roll back")
        lines = _text(journal, spec.notes).split("\n")
        at = _first_dated(lines, spec.notes)
        # Control records are standalone, unindented lines. The helper uses
        # the same grammar; never deduplicate against code or an example.
        existing = {line for _, line in _visible(lines) if line.startswith("Pending attachment:")}
        pending = dict.fromkeys(f"Pending attachment: update ID {u}; message ID {m}" for u, m in review.attachments)
        pending = [line for line in pending if line not in existing]
        block = [f"## {label} — Scheduled review of updates {first}–{last}", "",
                 f"Latest successfully reviewed cursor **{last}**", "",
                 f"Reviewed {len(review.updates)} update(s) from ID {first} to {last} after base {review.base}.", ""]
        if pending:
            block += [*pending, ""]
        block += ["Agent summary (unverified; check against the source):", "", data["evidence_note"], ""]
        if at and lines[at - 1].strip():
            block.insert(0, "")
        changes[spec.notes] = _encode(lines[:at] + block + lines[at:], spec.notes)
        if data["register_insert"]:
            lines = _text(journal, spec.register).split("\n")
            at = _heading(lines, REGISTER_HEADING, spec.register) + 1
            entry = ["", f"- {label} (updates {first}–{last}): {data['register_insert']}"]
            if at < len(lines) and lines[at].strip():
                entry.append("")
            changes[spec.register] = _encode(lines[:at] + entry + lines[at:], spec.register)
    skipped = ""
    if review.weekly:
        path = weekly_path(spec, slot)
        if journal.documents[path].before is None:
            changes[path] = _encode([f"# Weekly review {monday.isoformat()}", "", data["weekly"], ""], path)
        else:
            skipped = f"\n\nWeekly review {path} already exists; left unchanged."
    if review.updates:
        # Context carries the cursor of record and is installed last.
        lines = _text(journal, spec.context).split("\n")
        index = _context_cursor(lines, spec.context)[0]
        lines[index] = CONTEXT_CURSOR.sub(f"Latest reviewed cursor **{last}**", lines[index], count=1)
        if data["context_insert"]:
            end = index
            while end < len(lines) and lines[end].lstrip().startswith("|"):
                end += 1
            entry = ["", f"Scheduled review {label}: {data['context_insert']}"]
            if end < len(lines) and lines[end].strip():
                entry.append("")
            lines[end:end] = entry
        changes[spec.context] = _encode(lines, spec.context)
    if not changes:
        for path, doc in journal.documents.items():
            journal.unchanged(path, doc)
        return f"{data['report']}\n\nNo files changed.{skipped}"
    # An exclusive intent survives a crash, uncertain rollback or failed
    # ledger commit. Only the caller can retire it after recording success.
    with marker.open("x", encoding="utf-8") as intent:
        json.dump({"slot": slot, "base": review.base, "updates": review.updates,
                   "attachments": review.attachments, "targets": list(changes)}, intent)
        intent.flush()
        os.fsync(intent.fileno())
    return journal.commit(data["report"], changes, journal=True) + skipped
