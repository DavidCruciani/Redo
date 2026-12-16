"""Capture files before and after a coding turn without changing the Git index."""

from dataclasses import dataclass
from difflib import unified_diff
from itertools import islice
from pathlib import Path
import os
import stat
import subprocess


MAX_FILES = 12_000
MAX_FILE_BYTES = 192 * 1024
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
MAX_CHANGED_FILES = 250
MAX_PATCH_BYTES = 128 * 1024
MAX_TURN_PATCH_BYTES = 2 * 1024 * 1024
EXCLUDED_DIRECTORIES = {".git", ".venv", "venv", "node_modules", "__pycache__", ".cache"}


@dataclass
class FileState:
    content: bytes | None
    stamp: tuple
    mode: int

    def matches(self, other):
        if self.mode != other.mode:
            return False
        if self.content is not None and other.content is not None:
            return self.content == other.content
        return self.stamp == other.stamp


@dataclass
class Snapshot:
    files: dict
    limited: bool


def _project_paths(root):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "."],
            capture_output=True, timeout=5, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        for directory, subdirectories, files in os.walk(root, followlinks=False):
            # Include symlink entries in the listing without walking their targets.
            subdirectories[:] = sorted(name for name in subdirectories if name not in EXCLUDED_DIRECTORIES)
            links = [name for name in subdirectories if (Path(directory) / name).is_symlink()]
            for name in sorted(files + links):
                if name != ".git":
                    yield (Path(directory) / name).relative_to(root)
            subdirectories[:] = [name for name in subdirectories if name not in links]
    else:
        for name in sorted(set(result.stdout.split(b"\0")) - {b""}):
            yield Path(os.fsdecode(name))


def _file_state(root, relative, budget):
    path = root / relative
    try:
        # A tracked directory can be replaced by a symlink during a turn.
        if not path.parent.resolve().is_relative_to(root):
            return None
        info = path.lstat()
        mode = stat.S_IFMT(info.st_mode) | (info.st_mode & 0o111)
        stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if stat.S_ISLNK(info.st_mode):
            return FileState(os.fsencode(os.readlink(path)), stamp, mode)
        if not stat.S_ISREG(info.st_mode):
            return None
        data = None
        limit = min(MAX_FILE_BYTES, budget)
        if info.st_size <= limit:
            try:
                with open(path, "rb", opener=_open_file) as file:
                    if stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                        data = file.read(limit + 1)
            except FileNotFoundError:
                return None
            except OSError:
                pass
            if data is not None and len(data) > limit:
                data = None
        return FileState(data, stamp, mode)
    except FileNotFoundError:
        return None


def _open_file(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def snapshot(directory):
    root = Path(directory).resolve(strict=True)
    files = {}
    budget = MAX_SNAPSHOT_BYTES
    limited = False
    for index, path in enumerate(_project_paths(root)):
        if index == MAX_FILES:
            limited = True
            break
        try:
            state = _file_state(root, path, budget)
        except (OSError, RuntimeError):
            limited = True
            continue
        if state is not None:
            files[path] = state
            if state.content is not None:
                budget -= len(state.content)
    return Snapshot(files, limited)


def _text(state):
    if state is None:
        return ""
    if state.content is None or b"\0" in state.content:
        return None
    try:
        return state.content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _patch(old, new, budget):
    before, after = _text(old), _text(new)
    if before is None or after is None:
        return "", 0, 0, "Diff preview unavailable for binary, large, or unreadable files."
    before, after = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if max(len(before), len(after)) > 10_000:
        return "", 0, 0, "This file is too large to preview."

    rows, added, removed, size = [], 0, 0, 0
    note = ""
    for line in islice(unified_diff(before, after, lineterm=""), 2, None):
        added += line.startswith("+")
        removed += line.startswith("-")
        if note:
            continue
        row = line.rstrip("\r\n")
        if not line.startswith("@@") and not line.endswith(("\r", "\n")):
            row += "\n\\ No newline at end of file"
        size += len(row.encode("utf-8")) + 1
        if size > budget:
            note = "Diff preview truncated."
            continue
        rows.append(row)
    if not rows and not note:
        note = "File metadata changed." if old and new else "Empty file."
    return "\n".join(rows), added, removed, note


def compare(before, after):
    changes = []
    remaining = MAX_TURN_PATCH_BYTES
    limited = before.limited or after.limited
    for path in sorted(before.files.keys() | after.files.keys()):
        old, new = before.files.get(path), after.files.get(path)
        # Missing files on an incomplete scan cannot establish an addition or deletion.
        if (old is None and before.limited) or (new is None and after.limited):
            continue
        if old is not None and new is not None and old.matches(new):
            continue
        if len(changes) == MAX_CHANGED_FILES:
            limited = True
            break
        patch, added, removed, note = _patch(old, new, min(remaining, MAX_PATCH_BYTES))
        remaining -= len(patch.encode("utf-8"))
        changes.append({
            "path": str(path).encode("utf-8", errors="replace").decode(),
            "kind": "added" if old is None else "deleted" if new is None else "modified",
            "patch": patch, "added": added, "removed": removed, "note": note,
        })
    return changes, limited
