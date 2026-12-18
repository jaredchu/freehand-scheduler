"""Host-controlled ordered actions, never model-dispatched commands."""
from __future__ import annotations

import json
import math
import time
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from . import evidence
from .config import Config, Job, require


def _anchor(path: Path, *, project_path: bool = False) -> tuple[Path, tuple[str, ...]]:
    """Existing prefix identity plus a conservative key for any missing suffix."""
    path = path.resolve()
    for parent in (path, *path.parents):
        try:
            parent.stat()
        except FileNotFoundError:
            continue
        except NotADirectoryError:
            # An unavailable project may have a regular-file prefix. Find
            # its identity, but never tolerate a broken shared storage path.
            if not project_path:
                raise
            continue
        suffix = tuple(unicodedata.normalize('NFD', part).casefold()
                       for part in path.relative_to(parent).parts)
        return parent, suffix
    raise ValueError('Cannot establish workspace placement')


def check_placement(config: Config, project: Path) -> None:
    """Check shared locations before writes, not availability of unrelated jobs."""
    root, missing = _anchor(project, project_path=True)
    for location in (config.path.parent, config.state_directory):
        base, tail = _anchor(location)
        if missing:
            # An absent root can only contain a new path below the same
            # existing ancestor. Don't let state creation make that project.
            inside = root.samefile(base) and tail[:len(missing)] == missing
        else:
            inside = any(root.samefile(parent) for parent in (base, *base.parents))
        require(not inside, 'Keep workspace config and state outside the project')


def prepare(config: Config, job: Job, project: Path) -> tuple[bytes, ...]:
    # Freeze the entire chain before starting even the first action. The
    # external operator controls these programs, not the project or model.
    require(job.mode == 'workspace' and job.actions, 'Missing workspace actions')
    require(project.resolve(strict=True).is_dir(), 'Workspace working directory is unavailable')
    check_placement(config, project)
    return tuple(evidence.verified_source(config, action.spec, project) for action in job.actions)


def invoke(config: Config, job: Job, project: Path, sources: tuple[bytes, ...],
           slot: str, deadline: float, *, session: Path | None = None,
           verify: Callable[[], Path] | None = None) -> dict[str, str]:
    require(job.enabled and job.mode == 'workspace' and len(sources) == len(job.actions) > 0,
            'Invalid workspace invocation')
    # The verified session and its recheck are supplied by run_job only for an opted-in job,
    # never from the environment.
    require((session is not None) == (verify is not None) == any(a.scheduled_worker for a in job.actions)
            and (session is None or session.is_absolute()), 'Invalid workspace worker handoff')
    packets: list[bytes] = []
    text = ""
    for index, (action, source) in enumerate(zip(job.actions, sources, strict=True), 1):
        context = {'SCHEDULED_JOB': job.id, 'SCHEDULED_PROJECT': str(project),
                   'SCHEDULED_SKILL': action.skill, 'SCHEDULED_STEP': str(index)}
        if action.writer_recipe:
            context['SCHEDULED_WRITER_RECIPE'] = action.writer_recipe
            context['SCHEDULED_WRITER_EFFORT'] = 'high'
        limit = deadline
        if action.scheduled_worker:
            # Earlier actions may have changed trust or retired the session. Recheck with the
            # original profile, session ID, project and job immediately before the handoff.
            try:
                require(verify() == session, 'Worker session path changed')
            except (ValueError, OSError, TypeError) as exc:
                raise ValueError(f'Workspace action {index} handoff not revalidated ({exc}); '
                                 'verify previous effects before continuing') from exc
        try:
            if action.scheduled_worker:
                # Effective helper deadline, computed after revalidation: the earlier of the
                # job deadline and this action's own timeout.
                now = time.monotonic()
                limit = min(deadline, now + action.spec.timeout_seconds)
                require(math.isfinite(limit) and 0 < limit - now <= 3600, 'Workspace worker deadline unavailable')
                context['FREEHAND_SESSION'] = str(session)
                context['SCHEDULED_DEADLINE_MONOTONIC'] = repr(limit)
            raw = evidence.run_helper(config, action.spec, source, slot, limit, context=context)
            packets.append(raw)
            # Validate the full prefix before allowing another action. This
            # also rechecks freshness and the exact final serialized size.
            now = datetime.now(UTC)
            results = [dict(step=i, skill=job.actions[i-1].skill,
                            result=evidence.decode_packet(packet, job.actions[i-1].spec, now))
                       for i, packet in enumerate(packets, 1)]
            text = json.dumps(results, ensure_ascii=False)
            require(len(text.encode()) <= evidence.MAX_TEXT, 'Workspace results exceed total disclosure budget')
            require(time.monotonic() < deadline, 'Workspace action deadline expired')
        except (ValueError, OSError) as exc:
            raise ValueError(f'Workspace action {index} failed; verify previous effects before continuing') from exc
    return evidence.parts(text)
