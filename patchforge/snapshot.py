"""Read-only view of a repository's Python files, from a folder or a git commit."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SKIP_DIRS = {".git", ".hg", ".tox", ".venv", "venv", "node_modules", "__pycache__", "build", "dist"}
_NOT_SOURCE = re.compile(
    r"(^|/)(tests?|testing|docs?|examples?)/|(^|/)(test_[^/]*|[^/]*_test|conftest|setup)\.py$"
)
_COLLECTABLE_TEST = re.compile(r"(^|/)(test_[^/]*|[^/]*_test)\.py$")
_DOC_DIR = re.compile(r"(^|/)(docs?|examples?)/")
_TEST_FUNCTION = re.compile(r"^\s*(async )?def test", re.M)


def is_source_file(path: str) -> bool:
    """True for library code: not tests, docs, examples or packaging."""
    return path.endswith(".py") and not _NOT_SOURCE.search(path)


def is_test_file(path: str) -> bool:
    """True for files pytest collects by default."""
    return bool(_COLLECTABLE_TEST.search(path)) and not _DOC_DIR.search(path)


@dataclass(frozen=True)
class RepoSnapshot:
    """Maps repository-relative POSIX paths to text.

    Undecodable bytes survive a round trip because text is decoded with
    ``surrogateescape``; write it back with the same error handler.
    """

    files: dict[str, str]

    @property
    def source_paths(self) -> list[str]:
        return [p for p in self.files if is_source_file(p)]

    @property
    def test_paths(self) -> list[str]:
        """Files with tests in them. Some projects also have helpers that are only named like tests."""
        return [path for path, text in self.files.items() if is_test_file(path) and _TEST_FUNCTION.search(text)]

    @classmethod
    def from_dir(cls, root: str | Path) -> RepoSnapshot:
        root = Path(root)
        if not root.is_dir():
            raise FileNotFoundError(f"Repository folder not found: {root}")
        files: dict[str, str] = {}
        for folder, dirs, names in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for name in sorted(names):
                path = Path(folder, name)
                if name.endswith(".py") and path.is_file() and not path.is_symlink():
                    rel = path.relative_to(root).as_posix()
                    files[rel] = path.read_bytes().decode("utf-8", "surrogateescape")
        return cls(files)

    @classmethod
    def from_git(cls, repo: str | Path, commit: str) -> RepoSnapshot:
        """Read a commit straight from git, without touching any checkout."""
        listing = subprocess.run(
            ["git", "-C", str(repo), "ls-tree", "-r", "-z", commit],
            capture_output=True, check=True,
        ).stdout.decode("utf-8", "surrogateescape")
        entries: list[tuple[str, str]] = []
        for record in filter(None, listing.split("\0")):
            meta, path = record.split("\t", 1)
            mode, kind, sha = meta.split()
            in_skipped = any(part in _SKIP_DIRS for part in path.split("/")[:-1])
            if kind == "blob" and mode != "120000" and path.endswith(".py") and not in_skipped:
                entries.append((path, sha))
        blobs = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            input="".join(f"{sha}\n" for _, sha in entries).encode(),
            capture_output=True, check=True,
        ).stdout
        files: dict[str, str] = {}
        pos = 0
        for path, _ in entries:
            end = blobs.index(b"\n", pos)
            size = int(blobs[pos:end].split()[-1])
            files[path] = blobs[end + 1 : end + 1 + size].decode("utf-8", "surrogateescape")
            pos = end + 1 + size + 1
        return cls(files)
