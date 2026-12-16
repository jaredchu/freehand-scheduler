"""Operator-pinned, single-use evidence collection. Never accepts instructions from the agent."""
from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .config import Config, Evidence, require
from .reader import MAX_OUTPUT

# fromisoformat alone normalizes malformed offsets such as +00:60.
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                       r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
MAX_SOURCE = 128 * 1024
MAX_PACKET = 192 * 1024
MAX_TEXT = 128 * 1024


def verified_source(config: Config, spec: Evidence, project: Path) -> bytes:
    """Validate without executing. The checked bytes, not the filename, are run."""
    directory = config.path.parent
    require(not directory.is_relative_to(project), "Keep the evidence config and helper outside the working directory")
    for path in (directory, config.path):
        info = path.stat()
        require(info.st_uid == os.getuid() and not info.st_mode & 0o022,
                "Evidence config and directory must be user-owned and not writable by others")
    fd = os.open(directory / spec.helper, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o022, "Evidence helper must be a user-owned regular file without links or shared writes")
        data = stream.read(MAX_SOURCE + 1)
    require(0 < len(data) <= MAX_SOURCE, "Evidence helper must be 1 byte to 128 KiB")
    require(hashlib.sha256(data).hexdigest() == spec.sha256, "Evidence helper does not match the approved SHA-256")
    return data


def _unique(items: list[tuple]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def decode_packet(raw: bytes, spec: Evidence, now: datetime) -> str:
    # Never propagate helper text or decoder diagnostics into the job log.
    require(0 < len(raw) <= MAX_PACKET, "Missing or oversized evidence packet")
    try:
        packet = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        if not isinstance(packet, dict) or packet.keys() != {'healthy', 'observed_at', 'text'}:
            raise ValueError
        if not TIMESTAMP.fullmatch(packet['observed_at']):
            raise ValueError
        stamp = datetime.fromisoformat(packet['observed_at'])
        age = (now - stamp).total_seconds()
        text = packet['text']
        if not isinstance(text, str) or not text.strip() or '\x00' in text:
            raise ValueError
        if len(text.encode('utf-8')) > MAX_TEXT:
            raise ValueError
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError('Invalid evidence packet; coverage unknown') from None
    require(packet['healthy'] is True, 'Evidence source unhealthy; coverage unknown')
    require(0 <= age <= spec.max_age_seconds, 'Evidence stale or future-dated; coverage unknown')
    return f"Observed at {stamp.astimezone(UTC).isoformat()}\n{text}"


def parts(text: str) -> dict[str, str]:
    """Split by UTF-8 byte budget without cutting a code point or dropping evidence."""
    data = text.encode("utf-8")
    if len(data) <= MAX_OUTPUT:
        return {"@evidence": text}
    chunks = {}
    while data:
        end = min(len(data), MAX_OUTPUT)
        while end < len(data) and data[end] & 0xC0 == 0x80:
            end -= 1
        chunks[f"@evidence/{len(chunks) + 1}"] = data[:end].decode("utf-8")
        data = data[end:]
    return chunks


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Evidence helper timed out; coverage unknown')
    return remaining


def collect(config: Config, spec: Evidence, source: bytes, slot: str, deadline: float) -> str:
    raw = run_helper(config, spec, source, slot, deadline)
    return decode_packet(raw, spec, datetime.now(UTC))


def run_helper(config: Config, spec: Evidence, source: bytes, slot: str, deadline: float,
               *, context: dict[str, str] | None = None) -> bytes:
    """One fixed helper, isolated Python imports, bounded output/time and no shell or model arguments."""
    deadline = min(deadline, time.monotonic() + spec.timeout_seconds)
    env = {'PATH': '/usr/bin:/bin', 'SCHEDULED_SLOT': slot}
    if context:
        env.update(context)
    with tempfile.TemporaryFile(dir=config.state_directory) as script:
        script.write(source)
        script.seek(0)
        _remaining(deadline)
        child = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-'], cwd=config.path.parent,
                                 stdin=script, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 env=env, start_new_session=True)
        try:
            output = bytearray()
            with selectors.DefaultSelector() as poll:
                poll.register(child.stdout, selectors.EVENT_READ)
                while True:
                    if not poll.select(_remaining(deadline)):
                        raise TimeoutError('Evidence helper timed out; coverage unknown')
                    chunk = os.read(child.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    output.extend(chunk)
                    require(len(output) <= MAX_PACKET, 'Oversized evidence packet')
            try:
                status = child.wait(timeout=_remaining(deadline))
            except subprocess.TimeoutExpired:
                raise TimeoutError('Evidence helper timed out; coverage unknown') from None
            require(status == 0, 'Evidence helper failed; coverage unknown')
        finally:
            child.stdout.close()
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
    return bytes(output)
