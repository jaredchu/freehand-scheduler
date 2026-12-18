"""Isolated document reader for Freehand 0.1.5's bash -lc interface. No shell evaluation."""
from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path


MAX_OUTPUT = 24 * 1024
EVIDENCE = re.compile(r"@evidence(?:/[1-9][0-9]*)?")


def read_command(command: str, documents: dict[str, str]) -> tuple[str, str]:
    # Never use a model-supplied token as a filesystem path or an executable.
    words = shlex.split(command)
    if len(words) >= 2 and EVIDENCE.fullmatch(words[1]) and words[0] != "cat":
        raise ValueError
    match words:
        case ["cat", name]:
            result = documents[name]
        case ["lines", name, start, end] if start.isdecimal() and end.isdecimal():
            first, last = int(start), int(end)
            if not 1 <= first <= last:
                raise ValueError
            result = "\n".join(documents[name].splitlines()[first - 1:last])
        case ["search", name, needle] if needle:
            result = "\n".join(f"{n}: {line}" for n, line in enumerate(documents[name].splitlines(), 1)
                               if needle in line and line.strip())
        case _:
            raise ValueError
    if len(result.encode()) > MAX_OUTPUT:
        raise OverflowError
    return name, result


def main() -> int:
    root = Path(__file__).parent
    try:
        if len(sys.argv) != 3 or sys.argv[1] != "-lc":
            raise ValueError
        docs = json.loads((root / "documents.json").read_text(encoding="utf-8"))
        try:
            name, result = read_command(sys.argv[2], docs)
        except OverflowError:
            print("Result exceeds 24 KiB. Request a smaller lines range.", flush=True)
        else:
            # Preserve exact UTF-8 part boundaries and the byte budget checked above.
            sys.stdout.buffer.write(result.encode('utf-8'))
            sys.stdout.buffer.flush()
            if result.strip() or EVIDENCE.fullmatch(name):
                (root / f"read-{list(docs).index(name)}").touch()
        # One receipt per finished reader invocation, including recoverable size hints.
        # Earlier source markers cannot compensate for a later reader that never completed.
        with (root / "receipts").open("ab") as receipts:
            receipts.write(b".")
        return 0
    except (ValueError, KeyError, OSError):
        # The ACP transport can report a nonzero command exit as a completed tool.
        (root / "refused").touch()
        print("Denied: use only the scheduled document reader.", file=sys.stderr)
        return 126


if __name__ == "__main__":
    raise SystemExit(main())
