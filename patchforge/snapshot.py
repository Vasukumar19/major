"""Read-only view of a repository's Python files, from a folder or a git commit."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

_SKIP_DIRS = {".git", ".hg", ".tox", ".venv", "venv", "node_modules", "__pycache__", "build", "dist"}
_NOT_SOURCE = re.compile(
    r"(^|/)(tests?|testing|docs?|examples?)/|(^|/)(test_[^/]*|[^/]*_test|conftest|setup)\.py$"
)
_DOC_DIR = re.compile(r"(^|/)(docs?|examples?)/")
_TEST_FUNCTION = re.compile(r"^\s*(async )?def test", re.M)
_PYTEST_FILES = ("pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")  # Where pytest looks for its settings, in this order.


def is_source_file(path: str) -> bool:
    """True for library code: not tests, docs, examples or packaging."""
    return path.endswith(".py") and not _NOT_SOURCE.search(path)


def is_virtual_env(folder: Path) -> bool:
    return (folder / "pyvenv.cfg").is_file()


def _fits(path: str, patterns: list[str]) -> bool:
    """Compare like pytest: a pattern without a slash only has to fit the last part of the path."""
    name = path.rsplit("/", 1)[-1]
    return any(fnmatchcase(f"/{path}", f"*/{p}") if "/" in p else fnmatchcase(name, p) for p in patterns)


@dataclass(frozen=True)
class RepoSnapshot:
    """Maps repository-relative POSIX paths to text.

    Undecodable bytes survive a round trip because text is decoded with
    ``surrogateescape``; write it back with the same error handler.
    """

    files: dict[str, str]
    settings: str = ""  # The project's settings for pytest.

    @property
    def source_paths(self) -> list[str]:
        return [p for p in self.files if is_source_file(p)]

    @property
    def test_paths(self) -> list[str]:
        """Files that pytest collects in this project. Helpers that are only named like tests are left out."""
        names = self._setting("python_files") or ["test_*.py", "*_test.py"]
        skipped = self._setting("norecursedirs")
        return [path for path, text in self.files.items()
                if _fits(path, names) and not any(_fits(path[: slash.start()], skipped) for slash in re.finditer("/", path))
                and not _DOC_DIR.search(path) and _TEST_FUNCTION.search(text)]

    def _setting(self, name: str) -> list[str]:
        """A list from the pytest settings, in the style of INI or TOML."""
        found = re.search(rf"^{name}\s*=(.*(?:\n[ \t]+\S.*)*)", self.settings, re.M)
        items = re.findall(r"\"([^\"]*)\"|'([^']*)'|([^\s\"',\[\]][^\s\"',]*)", found[1]) if found else []
        return ["".join(item) for item in items]

    @classmethod
    def from_dir(cls, root: str | Path) -> RepoSnapshot:
        root = Path(root)
        if not root.is_dir():
            raise FileNotFoundError(f"Repository folder not found: {root}")
        files: dict[str, str] = {}
        for folder, dirs, names in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not is_virtual_env(Path(folder, d)))
            for name in sorted(names):
                path = Path(folder, name)
                if name.endswith(".py") and path.is_file() and not path.is_symlink():
                    rel = path.relative_to(root).as_posix()
                    files[rel] = path.read_bytes().decode("utf-8", "surrogateescape")
        settings = [path.read_bytes().decode("utf-8", "surrogateescape") for name in _PYTEST_FILES if (path := root / name).is_file()]
        return cls(files, "\n".join(settings))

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
            if kind == "blob" and mode != "120000" and (path.endswith(".py") and not in_skipped or path in _PYTEST_FILES):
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
        settings = [files.pop(name) for name in _PYTEST_FILES if name in files]
        return cls(files, "\n".join(settings))
