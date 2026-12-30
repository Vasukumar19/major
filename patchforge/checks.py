"""Run tests against a patch without ever touching the user's checkout."""
from __future__ import annotations

import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .snapshot import is_virtual_env

_PYTEST = ["-m", "pytest", "-q", "-rap", "--tb=short", "-p", "no:cacheprovider", "--continue-on-collection-errors"]
_QUIET = "--show-capture=no"  # What the tests print would drown their errors.
_ADDRESS = re.compile(r"\b0x[0-9a-f]{6,}\b")  # Differs in every run. Masked, the same question to a model stays the same.
_RUN_TIME = re.compile(r" in \d+\.\d+ ?s(econds)?\b")  # The same.


class CheckError(RuntimeError):
    """Tests could not be run at all (for example, Docker is not available)."""


@dataclass(frozen=True)
class TestRun:
    __test__ = False
    passed: frozenset[str]
    exit_code: int | None
    output: str
    timed_out: bool = False
    errors: int = 0  # Tests that broke outside their own body, e.g. a missing fixture.
    failed: frozenset[str] = frozenset()

    @property
    def all_passed(self) -> bool:
        return self.exit_code == 0 and bool(self.passed)

    @property
    def tests_ran(self) -> bool:
        """False when pytest could not run the tests properly, e.g. because of an import error."""
        return not self.timed_out and self.exit_code in (0, 1) and not self.errors

    @property
    def error_lines(self) -> frozenset[str]:
        """The errors and failed comparisons, as pytest shows them."""
        return frozenset(re.findall(r"^E {3}(\S.*)", _ADDRESS.sub("0x...", self.output), re.M))

    def failures(self, limit: int = 2500) -> str:
        """The part of the output that explains what went wrong."""
        if self.timed_out:
            return "The tests did not finish in time."
        before, _, after = self.output.rpartition("short test summary info")
        text = before if re.search(" (FAILURES|ERRORS) =", before) else after  # Old versions of pytest print the summary first.
        start = max((header.start() for header in re.finditer(r"^=+ (FAILURES|ERRORS) =", text, re.M)), default=0)
        text = re.split(r"^=+ warnings summary ", text[start:], maxsplit=1, flags=re.M)[0]
        return _RUN_TIME.sub("", _ADDRESS.sub("0x...", text.strip("= \n")))[-limit:]


class TestRunner(Protocol):
    __test__ = False

    def run(self, changes: dict[str, str], test_files: list[str]) -> TestRun:
        """Run ``test_files`` on the original code with ``changes`` (path -> text) on top."""


def parse_run(output: str, exit_code: int | None, timed_out: bool = False) -> TestRun:
    # Only the final summary counts: a test may print lines that look like results.
    summary = output.rpartition("short test summary info")[2] if "short test summary info" in output else ""
    passed = frozenset(m.strip() for m in re.findall(r"^PASSED (.+)$", summary, re.M))
    failed = frozenset(re.findall(r"^FAIL(?:ED)? (\S+?::[^\s\[]+(?:\[.*?\](?= - |$))?)", summary, re.M))  # Old versions say FAIL.
    # Before version 5.3, pytest lists a file it cannot load as "FAILED file.py".
    errors = len(re.findall(r"^(?:ERROR |FAIL(?:ED)? [^\s:]+(?: - |$))", summary, re.M))
    return TestRun(passed, exit_code, output, timed_out, errors, failed)


class DockerTestRunner:
    """Runs tests in a prepared image whose repository is at /testbed.

    Changed files are streamed in as a tar archive, so nothing is mounted from
    the host, and the container has no network and is deleted afterwards.
    """

    _SCRIPT = (
        "tar -xf - -C /testbed && cd /testbed && "
        'export PATH=/opt/miniconda3/envs/testbed/bin:$PATH && exec python "$@"'
    )

    def __init__(self, image: str, timeout_s: int = 300, pull_timeout_s: int = 1800):
        self.image = image
        self.timeout_s = timeout_s
        self.pull_timeout_s = pull_timeout_s
        command = os.getenv("PATCHFORGE_DOCKER_COMMAND", "").strip()
        self.docker = shlex.split(command, posix=os.name != "nt") if command else ["docker"]
        self._options = [*_PYTEST, _QUIET]
        self._ready = False

    @staticmethod
    def image_for(instance_id: str) -> str:
        return f"swebench/sweb.eval.x86_64.{instance_id.lower().replace('__', '_1776_')}:latest"

    def prepare(self) -> None:
        """Download the image if needed, so that a download never counts as test time."""
        if self._ready:
            return
        if not self.has_image():
            pull = self._docker(["pull", "-q", self.image], self.pull_timeout_s)
            if pull.returncode != 0:
                raise CheckError(f"Could not get the image {self.image}: {pull.stderr.decode(errors='replace').strip()[-400:]}")
        self._ready = True

    def has_image(self) -> bool:
        return self._docker(["image", "inspect", self.image], 60).returncode == 0

    def remove_image(self) -> None:
        self._docker(["rmi", self.image], 300)
        self._ready = False

    def _docker(self, args: list[str], timeout_s: int) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([*self.docker, *args], capture_output=True, timeout=timeout_s)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CheckError(f"Docker did not answer: {exc}") from exc

    def run(self, changes: dict[str, str], test_files: list[str]) -> TestRun:
        self.prepare()
        name = f"patchforge-{uuid.uuid4().hex[:12]}"
        command = [
            *self.docker, "run", "--rm", "-i", "--name", name, "--network", "none", "--pids-limit", "1024",
            self.image, "sh", "-c", self._SCRIPT, "sh", *self._options, *test_files,
        ]
        try:
            done = subprocess.run(command, input=_tar(changes), capture_output=True, timeout=self.timeout_s)
        except subprocess.TimeoutExpired as exc:
            # Killing the docker client leaves the container running.
            self._docker(["rm", "-f", name], 60)
            return parse_run(_text(exc.stdout, exc.stderr), None, timed_out=True)
        except OSError as exc:
            raise CheckError(f"Could not start Docker: {exc}") from exc
        output = _text(done.stdout, done.stderr)
        if done.returncode in (125, 126, 127):  # Docker's own failures, not pytest's.
            raise CheckError(f"The test container did not start: {output.strip()[-400:]}")
        if _QUIET in self._options and f"unrecognized arguments: {_QUIET}" in output:
            self._options.remove(_QUIET)  # The project uses a pytest from before version 3.5.
            return self.run(changes, test_files)
        return parse_run(output, done.returncode)


class LocalTestRunner:
    """Runs tests on this machine in a temporary copy. Only for code you trust."""

    def __init__(self, repo_dir: str | Path, *, allow_host_execution: bool = False, timeout_s: int = 120):
        if not allow_host_execution:
            raise PermissionError("Running a repository's code on this machine must be allowed explicitly")
        self.repo_dir = Path(repo_dir)
        self.timeout_s = timeout_s

    def run(self, changes: dict[str, str], test_files: list[str]) -> TestRun:
        folder = tempfile.mkdtemp(prefix="patchforge-")
        copy = Path(folder, "repo")
        try:
            # Links are copied as plain files, so nothing here can write through to the original.
            shutil.copytree(self.repo_dir, copy, ignore=_not_needed, ignore_dangling_symlinks=True)
            for path, text in changes.items():
                target = copy / _inside(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(text.encode("utf-8", "surrogateescape"))
            # The copy comes first: after "pip install -e" the tests would otherwise use the original code.
            path = os.pathsep.join(filter(None, [str(copy), str(copy / "src"), os.getenv("PYTHONPATH")]))
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": path}
            try:
                done = subprocess.run([sys.executable, *_PYTEST, _QUIET, *test_files], cwd=copy,
                                      env=env, capture_output=True, timeout=self.timeout_s)
            except subprocess.TimeoutExpired as exc:
                return parse_run(_text(exc.stdout, exc.stderr), None, timed_out=True)
            return parse_run(_text(done.stdout, done.stderr), done.returncode)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def _not_needed(folder: str, names: list[str]) -> list[str]:
    """The Git history and virtual environments. Both can be large."""
    return [name for name in names if name == ".git" or is_virtual_env(Path(folder, name))]


def _inside(path: str) -> str:
    if Path(path).is_absolute() or ".." in re.split(r"[/\\]", path):
        raise ValueError(f"Path leaves the repository: {path}")
    return path


def _tar(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for path, text in sorted(files.items()):
            data = text.encode("utf-8", "surrogateescape")
            info = tarfile.TarInfo(_inside(path))
            info.size, info.mode = len(data), 0o644
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _text(*parts: bytes | None) -> str:
    return "\n".join((p or b"").decode("utf-8", "replace") for p in parts)
