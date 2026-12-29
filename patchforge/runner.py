"""The pipeline: find the code, write several patches, check each, choose one.

The engine sees only the issue text and the repository. It never receives the
benchmark's hints, test names, test patch or reference fix, and it is not told
an official result; scoring is a separate step after a report is saved.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import prompts
from .checks import CheckError, TestRun, TestRunner
from .choose import Candidate, choose
from .edits import apply_edits, normalized, parse_edits, unified_diff
from .finder import CodeUnit, Finder
from .models import Answer, Model, ModelError
from .snapshot import RepoSnapshot

logger = logging.getLogger(__name__)

_CHARS_PER_TOKEN = 3  # Low on purpose for code, so prompts stay inside the model's context.
_PROMPT_OVERHEAD = 2500  # Instructions around the issue and the code.
_TEST_CONTEXT = 24000  # Enough code to write a test against, in characters.
_FEEDBACK = 9000  # Most room for a failed patch and its test output, in characters.


@dataclass(frozen=True)
class RepairTask:
    """Everything the engine is allowed to know."""

    instance_id: str
    issue: str
    repo: str = ""
    base_commit: str = ""

    @classmethod
    def from_row(cls, row: dict) -> RepairTask:
        """Copy only the permitted fields of a benchmark record."""
        return cls(row["instance_id"], row["problem_statement"], row.get("repo", ""), row.get("base_commit", ""))


@dataclass(frozen=True)
class Config:
    candidates: int = 5
    files_considered: int = 8  # Shown as an outline when the model picks functions.
    files_used: int = 3  # Searched for a fix even if the model did not pick them.
    edit_retries: int = 1  # Extra calls when an edit does not apply.
    test_files: int = 4
    issue_test_tries: int = 2
    second_attempts: int = 1  # Extra patches written after seeing why the best one fails its tests.
    baseline_runs: int = 2  # Tests must pass every time on the original code to count.
    num_ctx: int = 8192
    max_tokens: int = 2048
    temperature: float = 0.8

    @property
    def prompt_chars(self) -> int:
        return (self.num_ctx - self.max_tokens) * _CHARS_PER_TOKEN


@dataclass(frozen=True)
class IssueTest:
    """A test file a model wrote from the issue."""
    path: str
    code: str
    passed: frozenset[str]  # Its tests that pass on the original code.
    failed: frozenset[str]  # Those that fail on it, and so show the bug.


@dataclass
class Report:
    instance_id: str
    model: str
    config: dict
    ranked_files: list[str] = field(default_factory=list)
    picked: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    issue_test: str = ""
    candidates: list[dict] = field(default_factory=list)
    chosen: int | None = None
    confidence: str = "none"
    reason: str = ""
    patch: str = ""
    notes: list[str] = field(default_factory=list)
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    complete: bool = False  # False when a model outage or limit cut the run short.
    engine: str = ""  # Git commit of the code that made this report.
    official: dict | None = None  # Filled in by the scoring step, after the patch is final.

    @classmethod
    def load(cls, folder: str | Path, instance_id: str) -> Report | None:
        path = Path(folder) / f"{instance_id}.json"
        return cls(**json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else None

    def save(self, folder: str | Path) -> Path:
        path = Path(folder) / f"{self.instance_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path


class Runner:
    def __init__(self, model: Model, model_name: str, tests: TestRunner | None = None, config: Config | None = None):
        self.model = model
        self.model_name = model_name
        self.tests = tests
        self.config = config or Config()
        self._lock = threading.Lock()

    def run(self, task: RepairTask, snapshot: RepoSnapshot) -> Report:
        started = time.time()
        report = Report(task.instance_id, self.model_name, asdict(self.config))
        try:
            report.complete = self._run(task, snapshot, report)
        except ModelError as exc:
            report.notes.append(f"Stopped: the model could not be used. {exc}")
        report.seconds = round(time.time() - started, 1)
        return report

    def _run(self, task: RepairTask, snapshot: RepoSnapshot, report: Report) -> bool:
        cfg = self.config
        finder = Finder(snapshot)
        issue = prompts.clip(task.issue.strip(), cfg.prompt_chars // 3)

        # Find
        ranked = [r.path for r in finder.rank_files(task.issue)]
        if not ranked:
            report.notes.append("Stopped: the repository has no Python source files.")
            return True
        report.ranked_files = ranked[:10]
        logger.info("%s: choosing functions in %s", task.instance_id, ", ".join(ranked[:3]))
        picks = self._pick(issue, finder, ranked, report)
        report.picked = [u.id for u in picks]
        targets = list(dict.fromkeys([u.path for u in picks] + ranked[: cfg.files_used]))
        report.test_files = finder.rank_tests(task.issue, targets)[: cfg.test_files]

        # Prepare the checks on the original code first
        tests, baseline, issue_test = self.tests, None, None
        if tests is None:
            report.notes.append("No test runner: patches are only checked for applying cleanly.")
        else:
            try:
                logger.info("%s: running existing tests on the original code", task.instance_id)
                baseline = self._baseline(tests, report)
                logger.info("%s: writing a test for the issue", task.instance_id)
                issue_test = self._issue_test(tests, issue, finder, picks, report)
            except CheckError as exc:
                report.notes.append(f"Tests could not be run: {exc}")
                tests = None

        # Write, check, choose
        plan = self._plan(picks, ranked)
        candidates = self._write_all(plan, issue, finder, picks, report)
        finished = len(candidates) == len(plan)
        if tests is not None:
            self._check(tests, candidates, baseline, issue_test, report)
            if finished:
                finished = self._improve(tests, candidates, baseline, issue_test, issue, finder, picks, report)
        try:
            best, report.confidence, report.reason = choose(candidates, lambda equal: self._judge(issue, equal, report))
        except ModelError as exc:
            report.notes.append(f"Equally good patches could not be compared. {exc}")
            best, report.confidence, report.reason = choose(candidates)
            finished = False
        report.candidates = [c.to_dict() for c in candidates]
        if best:
            report.chosen, report.patch = best.index, best.diff
        return finished

    def _write_all(self, plan: list[tuple[str, list[str]]], issue: str, finder: Finder, picks: list[CodeUnit],
                   report: Report) -> list[Candidate]:
        """Write the planned candidates, at the same time when several models share the work."""
        problems: list[ModelError] = []

        def write(index: int, style: str, shown: list[str]) -> Candidate | None:
            if problems:
                return None
            logger.info("%s: writing candidate %d of %d (%s)", report.instance_id, index + 1, len(plan), style)
            try:
                return self._write(Candidate(index, style, shown), issue, finder, picks, report)
            except ModelError as exc:  # Typically a daily limit: still use what was written.
                problems.append(exc)
                return None

        with ThreadPoolExecutor(getattr(self.model, "at_once", 1)) as pool:
            candidates = [c for c in pool.map(write, range(len(plan)), *zip(*plan, strict=True)) if c]
        for index, candidate in enumerate(candidates):
            candidate.index = index
        if problems:
            report.notes.append(f"Only {len(candidates)} of {len(plan)} candidates were written. {problems[0]}")
        return candidates

    def _improve(self, tests: TestRunner, candidates: list[Candidate], baseline: frozenset[str] | None,
                 issue_test: IssueTest | None, issue: str, finder: Finder, picks: list[CodeUnit], report: Report) -> bool:
        """Show the model why the best patch so far fails, and let it try again."""
        for _ in range(self.config.second_attempts):
            best = choose(candidates)[0]
            if best is None or not best.feedback:
                break
            logger.info("%s: trying to improve candidate %d", report.instance_id, best.index + 1)
            again = Candidate(len(candidates), best.style, best.files_shown, revises=best.index)
            try:
                candidates.append(self._write(again, issue, finder, picks, report, best))
            except ModelError as exc:
                report.notes.append(f"No second attempt was made. {exc}")
                return False
            self._check(tests, candidates, baseline, issue_test, report)
        return True

    def _judge(self, issue: str, equal: list[Candidate], report: Report) -> Candidate | None:
        """Ask which of several patches with the same test results does best what the issue asks."""
        logger.info("%s: comparing %d patches", report.instance_id, len(equal))
        reply = self._ask(prompts.judge_prompt(issue, [c.diff for c in equal], self._room(issue)), report).text
        number = prompts.parse_verdict(reply)
        return equal[number - 1] if 1 <= number <= len(equal) else None

    def _ask(self, prompt: str, report: Report, temperature: float = 0.0, first: int = 0) -> Answer:
        answer = self.model.ask(prompt, prompts.SYSTEM, self.config.max_tokens, temperature, first)
        with self._lock:
            report.model_calls += 1
            report.input_tokens += answer.input_tokens
            report.output_tokens += answer.output_tokens
        if answer.cut_off:
            report.notes.append(f"An answer from {answer.model} was cut off at {self.config.max_tokens} tokens.")
        return answer

    def _pick(self, issue: str, finder: Finder, ranked: list[str], report: Report) -> list[CodeUnit]:
        outlined, others = ranked[: self.config.files_considered], ranked[self.config.files_considered :]
        prompt = prompts.pick_prompt(issue, finder, outlined, others, self._room(issue))
        picks = prompts.parse_picks(self._ask(prompt, report).text, finder, ranked, issue)[:5]
        if not picks:
            report.notes.append("The model named no existing function; using keyword matches instead.")
            picks = finder.rank_units(issue, ranked[: self.config.files_used])[:3]
        return picks

    def _plan(self, picks: list[CodeUnit], ranked: list[str]) -> list[tuple[str, list[str]]]:
        """Decide what each candidate looks at.

        Some see the files the model picked. The others see its first pick and one of
        the best keyword matches, so one wrong pick cannot sink every candidate.
        """
        picked = list(dict.fromkeys(u.path for u in picks))[: self.config.files_used]
        others = [list(dict.fromkeys([path, picked[0]])) for path in ranked[: self.config.files_used]]
        views = [picked, others[0], picked, *others[1:]]
        styles = list(prompts.STYLES)
        return [(styles[i % len(styles)], views[i % len(views)]) for i in range(self.config.candidates)]

    def _room(self, issue: str) -> int:
        """Characters left in a prompt for code and feedback."""
        return max(2000, self.config.prompt_chars - len(issue) - _PROMPT_OVERHEAD)

    def _write(self, candidate: Candidate, issue: str, finder: Finder, picks: list[CodeUnit], report: Report,
               failed: Candidate | None = None) -> Candidate:
        """Fill in a patch; ``failed`` is an earlier one to improve on.

        A model that names another file instead of fixing one gets that file, once.
        """
        shown = candidate.files_shown
        files = {p: finder.snapshot.files[p] for p in shown}
        room = self._room(issue)
        temperature = 0.0 if candidate.index == 0 else self.config.temperature

        def prompt_with(budget: int) -> str:
            if failed is None:
                return prompts.write_prompt(issue, prompts.code_context(finder, issue, shown, picks, budget), candidate.style)
            limit = min(_FEEDBACK, budget // 2)
            context = prompts.code_context(finder, issue, shown, picks, budget - limit)
            return prompts.revise_prompt(issue, context, failed.diff, failed.feedback, limit)

        prompt = prompt_with(room)
        tries, may_ask = self.config.edit_retries + 1, True
        while tries:
            tries -= 1
            answer = self._ask(prompt, report, temperature, first=candidate.index)
            reply = answer.text
            candidate.model = answer.model
            candidate.replies.append(reply)
            edits, errors = parse_edits(reply, shown[0] if len(shown) == 1 else "")
            if not errors:
                result = apply_edits(files, edits)
                errors = result.errors
                if result.ok:
                    candidate.error = ""
                    candidate.changes = result.changed
                    candidate.changed_files = sorted(result.changed)
                    candidate.diff = unified_diff(files, result.changed)
                    candidate.normalized = normalized(result.changed)
                    return candidate
            if answer.cut_off:
                errors = [prompts.TOO_LONG]
            candidate.error = "\n".join(errors)
            named = prompts.parse_paths("\n".join(e.path for e in edits) or reply, finder.snapshot.source_paths)
            wanted = [p for p in named if p not in shown][:2]
            if wanted and may_ask and not answer.cut_off:
                tries, may_ask = tries + 1, False
                shown = candidate.files_shown = [*wanted, *shown]
                files = {p: finder.snapshot.files[p] for p in shown}
                prompt = prompt_with(room)
                continue
            shorter = prompt_with(max(2000, room - prompts.FIX_EDIT_CHARS))
            prompt = prompts.fix_edit_prompt(shorter, reply, errors)
        return candidate

    def _baseline(self, tests: TestRunner, report: Report) -> frozenset[str] | None:
        """Tests that pass every time before any change; None when there are none to compare with."""
        if not report.test_files:
            report.notes.append("The repository has no test files that pytest would collect.")
            return None
        runs = [tests.run({}, report.test_files) for _ in range(self.config.baseline_runs)]
        stable = frozenset.intersection(*(r.passed for r in runs))
        if not stable:
            report.notes.append(f"No existing test passes on the original code: {_tail(runs[-1])}")
            return None
        return stable

    def _issue_test(self, tests: TestRunner, issue: str, finder: Finder, picks: list[CodeUnit],
                    report: Report) -> IssueTest | None:
        """A test written from the issue that really fails on the original code."""
        neighbour = report.test_files[0] if report.test_files else ""
        path = f"{neighbour.rpartition('/')[0]}/test_patchforge_issue.py".lstrip("/")
        room = self._room(issue)
        example = "\n".join(finder.snapshot.files.get(neighbour, "").split("\n")[:50])[: min(2500, room // 5)]
        shown = list(dict.fromkeys(u.path for u in picks))[:2]
        context = prompts.code_context(finder, issue, shown, picks, min(_TEST_CONTEXT, room // 2))
        first_prompt = prompt = prompts.reproduce_prompt(issue, context, path, example)
        for attempt in range(self.config.issue_test_tries):
            reply = self._ask(prompt, report, 0.0 if attempt == 0 else self.config.temperature, first=attempt).text
            code = prompts.parse_code_block(reply)
            if "def test" not in code:
                continue
            run = tests.run({path: code}, [path])
            if run.tests_ran and not run.all_passed:
                report.issue_test = code
                return IssueTest(path, code, run.passed, run.failed)
            problem = ("This passes on the current code, so it does not show the bug." if run.all_passed
                       else f"This could not be run properly:\n\n{run.failures()}")
            prompt = prompts.retry_test_prompt(first_prompt, code, problem, min(5000, room // 4))
        report.notes.append("No test written from the issue fails on the original code; choosing without one.")
        return None

    def _check(self, tests: TestRunner, candidates: list[Candidate], baseline: frozenset[str] | None,
               issue_test: IssueTest | None, report: Report) -> None:
        done: dict[str, Candidate] = {}
        for candidate in filter(lambda c: c.usable, candidates):
            if same := done.get(candidate.normalized):
                candidate.broken_tests, candidate.fixes_issue = same.broken_tests, same.fixes_issue
                candidate.feedback = same.feedback
                continue
            done[candidate.normalized] = candidate
            if candidate.broken_tests is not None or candidate.fixes_issue is not None:
                continue  # Checked in an earlier round.
            logger.info("%s: testing candidate %d", report.instance_id, candidate.index + 1)
            try:
                if baseline is not None:
                    broken = sorted(baseline - tests.run(candidate.changes, report.test_files).passed)
                    if broken and len(broken) <= 20:  # Run them again alone: some tests fail at random.
                        alone = tests.run(candidate.changes, broken)
                        broken = [t for t in broken if t not in alone.passed]
                        candidate.feedback = (
                            "These tests passed before the patch and fail with it. A test that demands the very behaviour "
                            f"the issue wants changed is out of date; all others must keep passing:\n\n{alone.failures()}")
                    candidate.broken_tests = broken
                    if not broken:
                        candidate.feedback = ""
                    elif not candidate.feedback:
                        candidate.feedback = f"{len(broken)} tests that passed before the patch fail with it, such as {broken[0]}."
                if issue_test:
                    run = tests.run({**candidate.changes, issue_test.path: issue_test.code}, [issue_test.path])
                    candidate.fixes_issue = run.all_passed
                    candidate.issue_failures = sorted((issue_test.passed | issue_test.failed) - run.passed)
                    if not run.all_passed and not candidate.feedback:
                        candidate.feedback = (
                            "A test written from the issue still fails. Ignore it only if it demands something "
                            f"the issue does not ask for:\n\n{run.failures()}")
            except CheckError as exc:
                report.notes.append(f"Candidate {candidate.index} could not be tested: {exc}")
                del done[candidate.normalized]
        if issue_test:
            _discount_impossible_tests([c for c in done.values() if c.fixes_issue is not None], issue_test)
            for candidate in filter(lambda c: c.usable, candidates):
                if same := done.get(candidate.normalized):
                    candidate.fixes_issue, candidate.issue_failures = same.fixes_issue, same.issue_failures


def _discount_impossible_tests(different: list[Candidate], issue_test: IssueTest) -> None:
    """Do not count a test written from the issue that not one of several patches passes.

    It probably demands a detail the issue never mentions. This needs another test
    that shows the bug and that some patch does pass.
    """
    impossible = set.intersection(*(set(c.issue_failures) for c in different)) if len(different) > 1 else set()
    if not issue_test.failed - impossible:
        impossible = set()
    for candidate in different:
        if candidate.issue_failures:
            candidate.fixes_issue = set(candidate.issue_failures) <= impossible


def _tail(run: TestRun, limit: int = 300) -> str:
    return "timed out" if run.timed_out else " ".join(run.output.split())[-limit:]
