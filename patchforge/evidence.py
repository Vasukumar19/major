"""What tests say about each patch: existing tests, and one that a model wrote from the issue."""
from __future__ import annotations

import ast
import builtins
import logging
import re
import symtable
import sys
from dataclasses import dataclass

from .checks import CheckError, TestRun, TestRunner
from .choose import Candidate

logger = logging.getLogger(__name__)

_MODULES = sys.stdlib_module_names | {"pytest"}
_NO_INTERNET = re.compile("name resolution|Name or service not known|No address associated with hostname|Network is unreachable")


@dataclass(frozen=True)
class IssueTest:
    """A test file a model wrote from the issue."""

    code: str
    passed: frozenset[str]  # Its tests that pass on the original code.
    failed: frozenset[str]  # Those that fail on it, and so show the bug.
    output: str  # How they fail.


class Evidence:
    """Runs the tests of one task and fills in the results of its candidates."""

    def __init__(self, tests: TestRunner, task_id: str, test_files: list[str], notes: list[str]):
        self.tests = tests
        self.task_id = task_id
        self.test_files = test_files
        self.notes = notes
        self.complete = True  # False once a check could not be run: the patches were not compared fairly.
        self.baseline: frozenset[str] | None = None  # Existing tests that pass every time on the original code.
        self.known_errors: frozenset[str] = frozenset()  # Errors of the others there. They are not the bug.
        self.issue_test: IssueTest | None = None
        folder = test_files[0].rpartition("/")[0] if test_files else ""
        self.issue_test_path = f"{folder}/test_patchforge_issue.py".lstrip("/")

    def _run(self, changes: dict[str, str], test_files: list[str]) -> TestRun:
        """Run tests, and once more if pytest did not end by itself: a killed or slow container says nothing about the code."""
        run = self.tests.run(changes, test_files)
        return run if run.exit_code in range(6) else self.tests.run(changes, test_files)

    def run_original(self, times: int) -> None:
        """Find out what existing tests do before any change."""
        logger.info("%s: running existing tests on the original code", self.task_id)
        if not self.test_files:
            self.notes.append("The repository has no test files that pytest would collect.")
            return
        runs = [self._run({}, self.test_files) for _ in range(times)]
        stable = frozenset.intersection(*(r.passed for r in runs))
        # Failed comparisons are left out: two tests can both say "assert False" for different reasons.
        self.known_errors = frozenset(e for e in runs[-1].error_lines if not e.startswith(("assert ", "AssertionError", "Failed")))
        if stable:
            self.baseline = stable
        else:
            last = "timed out" if runs[-1].timed_out else " ".join(runs[-1].output.split())[-300:]
            self.notes.append(f"No existing test passes on the original code: {last}")

    def use_issue_test(self, code: str) -> str:
        """Take this test for the issue if it shows the bug. Otherwise say what is wrong with it."""
        missing = undefined_names(code)
        if unknown := sorted(missing - _MODULES):
            return f"It uses names that it neither imports nor defines: {', '.join(unknown)}."
        code = add_imports(code, sorted(missing))
        run = self._run({self.issue_test_path: code}, [self.issue_test_path])
        if not run.tests_ran:
            return f"This could not be run properly:\n\n{run.failures()}"
        if not run.failed:
            return "No test in it fails on the current code, so it does not show the bug."
        if missing and any(re.search(r"\bmodule\b", error) for error in run.error_lines):  # "import datetime" was not enough.
            return f"It uses names that it neither imports nor defines: {', '.join(sorted(missing))}."
        if any(_NO_INTERNET.search(error) for error in run.error_lines):
            return ("It needs the internet, but tests run without it. Create the data in the test itself, "
                    f"or start a small server on localhost:\n\n{run.failures()}")
        if run.error_lines and run.error_lines <= self.known_errors:
            return ("This fails because of the computer it runs on, not because of the bug. "
                    f"Existing tests fail in the same way:\n\n{run.failures()}")
        self.issue_test = IssueTest(code, run.passed, run.failed, run.failures())
        return ""

    def run_issue_test(self, candidate: Candidate) -> TestRun:
        return self._run({**candidate.changes, self.issue_test_path: self.issue_test.code}, [self.issue_test_path])

    def check(self, candidates: list[Candidate]) -> None:
        """Fill in the results that are still missing. Equal patches are tested once."""
        usable = [c for c in candidates if c.usable]
        different: dict[str, Candidate] = {}
        for candidate in usable:
            different.setdefault(candidate.normalized, candidate)
        for candidate in different.values():
            try:
                if self.baseline and candidate.broken_tests is None:
                    logger.info("%s: running existing tests on candidate %d", self.task_id, candidate.index + 1)
                    self._check_existing(candidate)
                if self.issue_test and candidate.fixes_issue is None:
                    logger.info("%s: running the test for the issue on candidate %d", self.task_id, candidate.index + 1)
                    self._check_issue(candidate)
            except CheckError as exc:
                self.notes.append(f"Candidate {candidate.index + 1} could not be tested: {exc}")
                self.complete = False
        self._discount_impossible_tests([c for c in different.values() if c.fixes_issue is not None])
        for candidate in usable:
            same = different[candidate.normalized]
            for name in ("broken_tests", "broken_output", "fixes_issue", "issue_failures", "issue_output"):
                setattr(candidate, name, getattr(same, name))

    def _check_existing(self, candidate: Candidate) -> None:
        broken = sorted(self.baseline - self._run(candidate.changes, self.test_files).passed)
        output = f"{len(broken)} tests that passed before the patch fail with it, such as {broken[0]}." if broken else ""
        if broken and len(broken) <= 20:  # Run them again alone: some tests fail at random.
            alone = self._run(candidate.changes, broken)
            if alone.exit_code == 4:  # Pytest does not find one of these names, and then runs none of them.
                alone = self._run(candidate.changes, sorted({test.split("::")[0] for test in broken}))
            broken = [t for t in broken if t not in alone.passed]
            output = ("These tests passed before the patch and fail with it. A test that demands the very behaviour "
                      f"the issue wants changed is out of date; all others must keep passing:\n\n{alone.failures()}")
        candidate.broken_tests, candidate.broken_output = broken, output if broken else ""

    def _check_issue(self, candidate: Candidate) -> None:
        run = self.run_issue_test(candidate)
        candidate.fixes_issue = run.all_passed
        candidate.issue_failures = sorted((self.issue_test.passed | self.issue_test.failed) - run.passed)
        candidate.issue_output = "" if run.all_passed else (
            "A test written from the issue still fails. Ignore it only if it demands something "
            f"the issue does not ask for:\n\n{run.failures()}")

    def _discount_impossible_tests(self, different: list[Candidate]) -> None:
        """Do not count a test written from the issue that not one of several patches passes.

        It probably demands a detail the issue never mentions. This needs another test
        that shows the bug and that some patch does pass.
        """
        impossible = set.intersection(*(set(c.issue_failures) for c in different)) if len(different) > 1 else set()
        if self.issue_test and not self.issue_test.failed - impossible:
            impossible = set()
        for candidate in different:
            if candidate.issue_failures:
                candidate.fixes_issue = set(candidate.issue_failures) <= impossible


def undefined_names(code: str) -> set[str]:
    """Names a test uses but never defines. It would fail because of them, not because of the bug."""
    try:
        module = symtable.symtable(code, "test", "exec")
    except SyntaxError:  # The test run will report it.
        return set()
    if "import *" in code:
        return set()
    scopes = [module]
    for scope in scopes:  # Grows while it is read.
        scopes += scope.get_children()
    names = [(scope, name) for scope in scopes for name in scope.get_symbols()]
    defined = {name.get_name() for scope, name in names if (scope is module or name.is_declared_global())
               and (name.is_assigned() or name.is_imported() or name.is_namespace())}
    used = {name.get_name() for _, name in names if name.is_referenced() and name.is_global()}
    return used - defined - set(dir(builtins)) - {"__file__"}


def add_imports(code: str, modules: list[str]) -> str:
    """Models sometimes forget to import a standard module."""
    if not modules:
        return code
    future = [node.end_lineno for node in ast.parse(code).body if isinstance(node, ast.ImportFrom) and node.module == "__future__"]
    lines = code.split("\n")
    start = max(future, default=0)
    return "\n".join([*lines[:start], *(f"import {name}" for name in modules), *lines[start:]])
