"""Apply a job's proposed full-text replacements to explicitly listed Markdown files."""
from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import secrets
import stat
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path

from .config import require


DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY
MAX_DOCUMENT = 64 * 1024
MAX_DOCUMENTS = 192 * 1024
RENAME_SWAP = 0x00000002
RENAME_EXCL = 0x00000004
RENAME_NOFOLLOW_ANY = 0x00000010


def metadata(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_nlink,
            getattr(info, "st_flags", 0), info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class Snapshot:
    content: bytes
    metadata: tuple[int, ...]
    mode: int


def snapshot(directory: int, name: str, *, limit: int = MAX_DOCUMENT, label: str = "Write target") -> Snapshot | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(source.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1,
                f"{label} must be a regular file without hard links: {name}")
        content = source.read(limit + 1)
        require(len(content) <= limit, f"{label} exceeds {limit // 1024} KiB: {name}")
        require(metadata(before) == metadata(os.fstat(source.fileno())), f"{label} changed while reading: {name}")
    return Snapshot(content, metadata(before), stat.S_IMODE(before.st_mode) & 0o777)


def displaced_snapshot(directory: int, name: str, limit: int = MAX_DOCUMENT) -> Snapshot | None:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit:
        return snapshot(directory, name, limit=limit)
    # A late replacement could be a link, a directory, or another ineligible
    # entry. Track its identity for restoration without opening it.
    return Snapshot(b"", metadata(info), stat.S_IMODE(info.st_mode) & 0o777)


def same_after_rename(actual: Snapshot | None, expected: Snapshot | None) -> bool:
    if actual is None or expected is None:
        return actual is expected
    # The rename changes ctime. Compare identity, contents and other metadata.
    return actual.metadata[:-1] == expected.metadata[:-1] and actual.content == expected.content


@cache
def native_rename():
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameatx_np
    except AttributeError:
        raise OSError(errno.ENOTSUP, "Write-enabled jobs require macOS atomic rename support") from None
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    return rename


def rename_entry(directory: int, source: str, destination: str, flags: int) -> None:
    if native_rename()(directory, os.fsencode(source), directory, os.fsencode(destination),
                       flags | RENAME_NOFOLLOW_ANY) != 0:
        failure = ctypes.get_errno()
        raise OSError(failure, os.strerror(failure), source, None, destination)


def open_parent(root: int, path: str) -> int:
    directory = os.dup(root)
    try:
        for part in path.split("/")[:-1]:
            child = os.open(part, DIRECTORY_FLAGS | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


@dataclass(frozen=True)
class Document:
    directory: int
    name: str
    before: Snapshot | None
    # Only the separate maintenance journal raises this for bounded insertions into large documents.
    limit: int = MAX_DOCUMENT


def unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), "Freehand returned duplicate keys in the file update proposal")
    return result


def decode_proposal(answer: str, documents: dict[str, Document]) -> tuple[str, dict[str, bytes]]:
    if answer.startswith("```json\n") and answer.endswith("\n```"):
        answer = answer.removeprefix("```json\n").removesuffix("\n```")
    try:
        proposal = json.loads(answer, object_pairs_hook=unique_keys)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("Freehand did not return a JSON file update proposal") from None
    require(isinstance(proposal, dict) and proposal.keys() == {"summary", "files"},
            "The file update proposal must contain summary and files")
    summary, files = proposal["summary"], proposal["files"]
    require(isinstance(summary, str) and 0 < len(summary.strip()) <= 4096,
            "The file update proposal requires a summary of at most 4096 characters")
    require(isinstance(files, dict), "The file update proposal requires an object of path and content pairs")
    changes = {}
    for path, text in files.items():
        require(path in documents, "The file update proposal contains a path outside write_files")
        require(isinstance(text, str) and "\0" not in text, f"Invalid Markdown content for {path}")
        content = text.encode("utf-8")
        require(len(content) <= MAX_DOCUMENT, f"Proposed content exceeds 64 KiB: {path}")
        before = documents[path].before
        if before is None or content != before.content:
            changes[path] = content
    require(sum(map(len, changes.values())) <= MAX_DOCUMENTS, "Combined proposed file updates exceed 192 KiB")
    summary.encode("utf-8")
    return summary.strip(), changes


class UpdateFailure(OSError):
    def __init__(self, error: BaseException, report: str):
        super().__init__(str(error))
        self.report = report


@dataclass
class Replacement:
    path: str
    document: Document
    staged: str
    owned: bool = False
    moved: bool = False
    installed: Snapshot | None = None
    saved: Snapshot | None = None
    removable: Snapshot | None = None

    def stage(self, content: bytes) -> None:
        directory, before = self.document.directory, self.document.before
        fd = os.open(self.staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        self.owned = True
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(content)
                target.flush()
                os.fchmod(target.fileno(), before.mode if before else 0o600)
                os.fsync(target.fileno())
        except BaseException:
            with contextlib.suppress(OSError, ValueError):
                self.removable = snapshot(directory, self.staged, limit=self.document.limit)
            raise
        self.removable = snapshot(directory, self.staged, limit=self.document.limit)

    def install(self) -> None:
        directory, name, before = self.document.directory, self.document.name, self.document.before
        limit = self.document.limit
        rename_entry(directory, self.staged, name, RENAME_EXCL if before is None else RENAME_SWAP)
        self.moved = True
        expected, self.removable = self.removable, None
        current = snapshot(directory, name, limit=limit)
        require(same_after_rename(current, expected), f"Write target changed during installation: {self.path}")
        self.installed = current
        self.saved = displaced_snapshot(directory, self.staged, limit)
        require(same_after_rename(self.saved, before), f"Write target changed during replacement: {self.path}")

    def restore(self) -> None:
        if not self.moved:
            return
        directory, name, before = self.document.directory, self.document.name, self.document.before
        limit = self.document.limit
        require(self.installed is not None and snapshot(directory, name, limit=limit) == self.installed,
                f"Write target changed before rollback: {self.path}")
        require(displaced_snapshot(directory, self.staged, limit) == self.saved,
                f"Saved version changed before rollback: {self.path}")
        if before is None:
            rename_entry(directory, name, self.staged, RENAME_EXCL)
        else:
            rename_entry(directory, self.staged, name, RENAME_SWAP)
        displaced = displaced_snapshot(directory, self.staged, limit)
        if same_after_rename(displaced, self.installed):
            self.moved = False
            self.removable = displaced
            return

        # An editor won the race after the check. Restore its version if the
        # destination still holds what we put there, and keep any staged copy.
        if same_after_rename(displaced_snapshot(directory, name, limit), self.saved):
            rename_entry(directory, self.staged, name, RENAME_EXCL if before is None else RENAME_SWAP)
        raise ValueError(f"Write target changed during rollback: {self.path}")

    def recovery_path(self) -> str:
        return str(Path(self.path).with_name(self.staged))

    def cleanup(self, *, committed: bool) -> str | None:
        if not self.owned:
            return None
        directory = self.document.directory
        try:
            if self.moved and not committed:
                # Never discard the saved version when rollback could not finish.
                os.stat(self.staged, dir_fd=directory, follow_symlinks=False)
                return f"Retained recovery file {self.recovery_path()}"
            current = snapshot(directory, self.staged, limit=self.document.limit)
            if current is None:
                return None
            expected = self.saved if committed else self.removable
            require(current == expected, "the staged file changed")
            os.unlink(self.staged, dir_fd=directory)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            return f"Could not remove staging file {self.recovery_path()}: {error}"
        return None


def cleanup_notes(replacements: list[Replacement], *, committed: bool) -> list[str]:
    return [note for change in replacements if (note := change.cleanup(committed=committed))]


@dataclass(frozen=True)
class Workspace:
    path: Path
    root: int
    documents: dict[str, Document]

    def prompt(self, instruction: str, *, agent: bool = False) -> str:
        files = {path: None if doc.before is None else doc.before.content.decode("utf-8")
                 for path, doc in self.documents.items()}
        return (
            "This scheduled maintenance job accepts only a JSON object with two keys: "
            '"summary" (a short string) and "files" (an object of exact path keys and complete replacement text). '
            + ("Use only the scheduled document reader for tools. " if agent else
               "Do not call tools. Use only the provided task and Markdown content. ")
            + "Preserve unrelated text. "
            "Include only paths that need changes. A null value in the input identifies a file you may create. "
            "Use an empty files object when no updates are needed.\n\n"
            + json.dumps({"task": instruction, "files": files}, ensure_ascii=False)
        )

    def unchanged(self, path: str, document: Document) -> None:
        require(os.path.samestat(self.path.stat(), os.fstat(self.root)), "Job working directory changed during the run")
        parent = open_parent(self.root, path)
        try:
            require(os.path.samestat(os.fstat(parent), os.fstat(document.directory)),
                    f"Write target directory changed during the run: {path}")
            require(snapshot(parent, document.name, limit=document.limit) == document.before,
                    f"Write target changed during the run: {path}")
        finally:
            os.close(parent)

    def apply(self, answer: str) -> str:
        summary, changes = decode_proposal(answer, self.documents)
        return self.commit(summary, changes)

    def commit(self, summary: str, changes: dict[str, bytes], *, journal: bool = False) -> str:
        """Install validated complete contents in dict order, rolling back in reverse on failure."""
        if not changes:
            return f"{summary}\n\nNo files changed."
        for path, doc in self.documents.items():
            self.unchanged(path, doc)
        replacements = []
        expected = self.documents.copy()

        def revalidate():
            for target, doc in expected.items():
                self.unchanged(target, doc)

        try:
            for path, content in changes.items():
                change = Replacement(path, self.documents[path], ".freehand-update-" + secrets.token_hex(12))
                replacements.append(change)
                change.stage(content)
            for change in replacements:
                # In a journal the last write is the cursor. Never advance it on
                # top of a replaced notes file or an intervening human edit.
                if journal:
                    revalidate()
                else:
                    self.unchanged(change.path, change.document)
                change.install()
                expected[change.path] = replace(change.document, before=change.installed)
            if journal:
                revalidate()
        except BaseException as error:
            notes = []
            for change in reversed(replacements):
                try:
                    change.restore()
                except (OSError, ValueError) as failure:
                    notes.append(f"Could not confirm restoration of {change.path}: {failure}")
                    if journal:
                        # A possibly advanced cursor must never lose its supporting
                        # notes. Keep installed predecessors and their recovery files.
                        notes.append("Earlier journal writes retained for manual reconciliation.")
                        break
            notes.extend(cleanup_notes(replacements, committed=False))
            if notes:
                raise UpdateFailure(error, "File update recovery:\n" + "\n".join(f"- {note}" for note in notes)) from error
            raise
        report = f"{summary}\n\nUpdated files:\n" + "\n".join(f"- {path}" for path in changes)
        notes = cleanup_notes(replacements, committed=True)
        if notes:
            report += "\n\nCleanup warnings:\n" + "\n".join(f"- {note}" for note in notes)
        return report


@contextlib.contextmanager
def open_workspace(path: Path, paths: tuple[str, ...]):
    with contextlib.ExitStack() as stack:
        root = os.open(path, DIRECTORY_FLAGS)
        stack.callback(os.close, root)
        documents = {}
        inodes = set()
        for target in paths:
            parent = open_parent(root, target)
            stack.callback(os.close, parent)
            name = target.rsplit("/", 1)[-1]
            current = snapshot(parent, name)
            if current:
                require("\0" not in current.content.decode("utf-8"), f"Write target must contain UTF-8 Markdown: {target}")
                require(current.metadata[:2] not in inodes, f"Write targets refer to the same file: {target}")
                inodes.add(current.metadata[:2])
            documents[target] = Document(parent, name, current)
        require(sum(len(doc.before.content) for doc in documents.values() if doc.before) <= MAX_DOCUMENTS,
                "Combined write targets exceed 192 KiB")
        yield Workspace(path, root, documents)
