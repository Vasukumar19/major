"""The pipeline: find the code, write several patches, check each, choose one.

The engine sees only the issue text and the repository. It never receives the
benchmark's hints, test names, test patch or reference fix, and it is not told
an official result; scoring is a separate step after a report is saved.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path

from . import prompts
from .checks import CheckError, TestRunner
from .choose import Candidate, choose
from .edits import apply_edits, normalized, parse_edits, unified_diff
from .evidence import Evidence
from .finder import CodeUnit, Finder
from .models import Answer, Model, ModelError
from .snapshot import RepoSnapshot

logger = logging.getLogger(__name__)

_CHARS_PER_TOKEN = 3  # Low on purpose for code, so prompts stay inside the model's context.
_PROMPT_OVERHEAD = 2500  # Instructions around the issue and the code.
_TEST_CONTEXT = 24000  # Enough code to write a test against, in characters.
_FEEDBACK = 9000  # Most room for a failed patch and its test output, in characters.
_CLUE = 6000  # The same for the test written from the issue and its output.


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
    files_considered: int = 8  # Shown as an outline when the model picks functions. run.py shows 15 to hosted models.
    files_used: int = 3  # Searched for a fix even if the model did not pick them.
    edit_retries: int = 1  # Extra calls when an edit does not apply.
    test_files: int = 7
    issue_test_tries: int = 2
    second_attempts: int = 1  # Extra patches written after seeing why the best one fails its tests.
    baseline_runs: int = 2  # Tests must pass every time on the original code to count.
    num_ctx: int = 8192
    max_tokens: int = 2048
    temperature: float = 0.8

    @property
    def prompt_chars(self) -> int:
        return (self.num_ctx - self.max_tokens) * _CHARS_PER_TOKEN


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
    complete: bool = False  # False when an outage or a limit cut the run short: --resume repeats it.
    engine: str = ""  # Git commit of the code that made this report.
    official: dict | None = None  # Filled in by the scoring step, after the patch is final.

    @classmethod
    def load(cls, folder: str | Path, instance_id: str) -> Report | None:
        path = Path(folder) / f"{instance_id}.json"
        return cls(**json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else None

    def save(self, folder: str | Path) -> Path:
        path = Path(folder) / f"{self.instance_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        unfinished = path.with_suffix(".tmp")
        unfinished.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        os.replace(unfinished, path)  # A full disk must not destroy a finished report.
        return path


@dataclass(frozen=True)
class _Job:
    """What every step needs to know about the task at hand."""

    issue: str  # Shortened if it is very long.
    finder: Finder
    picks: list[CodeUnit]  # The functions the model wants to change.
    report: Report
    clue: str = ""  # The test written from the issue, and how it fails on the original code.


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
        """Fill in the report. False if something is missing that a later run could add."""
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
        job = _Job(issue, finder, self._pick(issue, finder, ranked, report), report)
        report.picked = [u.id for u in job.picks]
        targets = list(dict.fromkeys([u.path for u in job.picks] + ranked[: cfg.files_used]))
        report.test_files = finder.rank_tests(task.issue, targets)[: cfg.test_files]

        # Prepare the tests on the original code first
        evidence = None
        if self.tests is None:
            report.notes.append("No test runner: patches are only checked for applying cleanly.")
        else:
            evidence = Evidence(self.tests, task.instance_id, report.test_files, report.notes)
            try:
                evidence.run_original(cfg.baseline_runs)
                self._write_issue_test(job, evidence)
                job = self._with_clue(job, evidence)
            except CheckError as exc:
                report.notes.append(f"Stopped: tests could not be run. {exc}")
                return False  # Patches written without a test could not be reused when tests work again.

        # Write, check, improve, choose
        plan = self._plan(job.picks, ranked)
        candidates = self._write_all(plan, job)
        written = len(candidates) == len(plan)
        try:
            if evidence:
                evidence.check(candidates)
                if written:
                    self._review_issue_test(job, evidence, candidates)
                    self._improve(self._with_clue(job, evidence), evidence, candidates)
            best, report.confidence, report.reason = choose(candidates, partial(self._judge, job) if written else None)
        except ModelError as exc:
            report.notes.append(f"Stopped before the last step. {exc}")
            best, report.confidence, report.reason = choose(candidates)
            written = False
        report.candidates = [c.to_dict() for c in candidates]
        if best:
            report.chosen, report.patch = best.index, best.diff
        return written and (evidence is None or evidence.complete)

    def _ask(self, prompt: str, report: Report, temperature: float = 0.0, first: int = 0) -> Answer:
        answer = self.model.ask(prompt, prompts.SYSTEM, self.config.max_tokens, temperature, first)
        with self._lock:
            report.model_calls += 1
            report.input_tokens += answer.input_tokens
            report.output_tokens += answer.output_tokens
        if answer.cut_off:
            report.notes.append(f"An answer from {answer.model} was cut off at {self.config.max_tokens} tokens.")
        return answer

    def _room(self, issue: str) -> int:
        """Characters left in a prompt for code and feedback."""
        return max(2000, self.config.prompt_chars - len(issue) - _PROMPT_OVERHEAD)

    # Find

    def _pick(self, issue: str, finder: Finder, ranked: list[str], report: Report) -> list[CodeUnit]:
        outlined, others = ranked[: self.config.files_considered], ranked[self.config.files_considered :]
        prompt = prompts.pick_prompt(issue, finder, outlined, others, self._room(issue))
        picks = prompts.parse_picks(self._ask(prompt, report).text, finder, ranked, issue)[:5]
        if not picks:
            report.notes.append("The model named no existing function; using keyword matches instead.")
            picks = finder.rank_units(issue, ranked[: self.config.files_used])[:3]
        return picks

    # A test for the issue

    def _test_context(self, job: _Job) -> str:
        """The code shown to whoever writes or reviews the test."""
        shown = list(dict.fromkeys(u.path for u in job.picks))[:2]
        budget = min(_TEST_CONTEXT, self._room(job.issue) // 2)
        return prompts.code_context(job.finder, job.issue, shown, job.picks, budget)

    def _write_issue_test(self, job: _Job, evidence: Evidence) -> None:
        """Let the model write a test from the issue. It must really fail on the original code."""
        logger.info("%s: writing a test for the issue", job.report.instance_id)
        room = self._room(job.issue)
        neighbour = job.finder.snapshot.files.get(evidence.test_files[0], "") if evidence.test_files else ""
        example = "\n".join(neighbour.split("\n")[:50])[: min(2500, room // 5)]
        prompt = prompts.reproduce_prompt(job.issue, self._test_context(job), evidence.issue_test_path, example)
        if not self._ask_for_test(prompt, job, evidence):
            job.report.notes.append("No test written from the issue fails on the original code; choosing without one.")

    def _ask_for_test(self, first_prompt: str, job: _Job, evidence: Evidence, may_decline: bool = False) -> bool:
        """Let the model try until a test shows the bug. False if none does, or if it declines to write one."""
        prompt = first_prompt
        for attempt in range(self.config.issue_test_tries):
            reply = self._ask(prompt, job.report, 0.0 if attempt == 0 else self.config.temperature, first=attempt).text
            code = prompts.parse_code_block(reply)
            if "def test" not in code:
                if may_decline:
                    return False
                continue
            problem = evidence.use_issue_test(code)
            if not problem:
                job.report.issue_test = evidence.issue_test.code
                return True
            prompt = prompts.retry_test_prompt(first_prompt, code, problem, min(5000, self._room(job.issue) // 4))
        return False

    def _with_clue(self, job: _Job, evidence: Evidence) -> _Job:
        """Show how the test for the issue fails on the original code: often that leads straight to the bug."""
        if not (test := evidence.issue_test):
            return job
        return replace(job, clue=prompts.failing_test(test.code, test.output, min(_CLUE, self._room(job.issue) // 4)))

    def _review_issue_test(self, job: _Job, evidence: Evidence, candidates: list[Candidate]) -> None:
        """When every patch fails the test for the issue, the test may be wrong: let the model look at it again."""
        best = choose(candidates)[0]
        if not best or best.fixes_issue is None or any(c.fixes_issue for c in candidates):
            return
        logger.info("%s: every patch fails the test for the issue; reviewing it", job.report.instance_id)
        try:
            output = evidence.run_issue_test(best).failures()
            prompt = prompts.review_test_prompt(job.issue, self._test_context(job), evidence.issue_test_path,
                                                evidence.issue_test.code, output, self._room(job.issue) // 4)
            corrected = self._ask_for_test(prompt, job, evidence, may_decline=True)
        except CheckError as exc:
            job.report.notes.append(f"The test for the issue could not be reviewed: {exc}")
            evidence.complete = False
            return
        if not corrected:
            job.report.notes.append("Every patch fails the test for the issue. A review of the test did not change it.")
            return
        job.report.notes.append("Every patch failed the first test for the issue. The model found it wrong and corrected it.")
        for candidate in candidates:
            candidate.fixes_issue, candidate.issue_failures, candidate.issue_output = None, [], ""
        evidence.check(candidates)

    # Write

    def _plan(self, picks: list[CodeUnit], ranked: list[str]) -> list[tuple[str, list[str], bool]]:
        """Decide how each candidate is written: its style, the files it sees, and whether it sees the test for the issue.

        Some see the files the model picked. The others see its first pick and one of
        the best keyword matches, so one wrong pick cannot sink every candidate. For the
        same reason some do not see the test: it may be wrong.
        """
        picked = list(dict.fromkeys(u.path for u in picks))[: self.config.files_used]
        others = [list(dict.fromkeys([path, picked[0]])) for path in ranked[: self.config.files_used]]
        views = [picked, others[0], picked, *others[1:]]
        styles = list(prompts.STYLES)
        return [(styles[i % len(styles)], views[i % len(views)], i % 2 == 0) for i in range(self.config.candidates)]

    def _write_all(self, plan: list[tuple[str, list[str], bool]], job: _Job) -> list[Candidate]:
        """Write the planned candidates, at the same time when several models share the work."""
        problems: list[ModelError] = []

        def write(index: int, style: str, shown: list[str], sees_test: bool) -> Candidate | None:
            if problems:
                return None
            logger.info("%s: writing candidate %d of %d (%s)", job.report.instance_id, index + 1, len(plan), style)
            try:
                return self._write(Candidate(index, style, shown, sees_test and bool(job.clue)), job)
            except ModelError as exc:  # Typically a daily limit: still use what was written.
                problems.append(exc)
                return None

        with ThreadPoolExecutor(getattr(self.model, "at_once", 1)) as pool:
            candidates = [c for c in pool.map(write, range(len(plan)), *zip(*plan, strict=True)) if c]
        for index, candidate in enumerate(candidates):
            candidate.index = index
        if problems:
            job.report.notes.append(f"Only {len(candidates)} of {len(plan)} candidates were written. {problems[0]}")
        return candidates

    def _write(self, candidate: Candidate, job: _Job, failed: Candidate | None = None) -> Candidate:
        """Fill in a patch; ``failed`` is an earlier one to improve on.

        A model that names another file instead of fixing one gets that file, once.
        """
        issue, finder, picks = job.issue, job.finder, job.picks
        shown = candidate.files_shown
        files = {p: finder.snapshot.files[p] for p in shown}
        clue = job.clue if candidate.sees_test else ""
        room = self._room(issue) - len(clue)
        temperature = 0.0 if candidate.index == 0 else self.config.temperature

        def prompt_with(budget: int) -> str:
            if failed is None:
                return prompts.write_prompt(issue, prompts.code_context(finder, issue, shown, picks, budget), candidate.style, clue)
            limit = min(_FEEDBACK, budget // 2)
            context = prompts.code_context(finder, issue, shown, picks, budget - limit)
            return prompts.revise_prompt(issue, context, clue, failed.diff, failed.feedback, limit)

        prompt = prompt_with(room)
        tries, may_ask = self.config.edit_retries + 1, True
        while tries:
            tries -= 1
            answer = self._ask(prompt, job.report, temperature, first=candidate.index)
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

    # Improve and choose

    def _improve(self, job: _Job, evidence: Evidence, candidates: list[Candidate]) -> None:
        """Show the model why the best patch so far fails, and let it try again."""
        for _ in range(self.config.second_attempts):
            best = choose(candidates)[0]
            if best is None or not best.feedback:
                break
            logger.info("%s: trying to improve candidate %d", job.report.instance_id, best.index + 1)
            again = Candidate(len(candidates), best.style, best.files_shown, bool(job.clue), revises=best.index)
            candidates.append(self._write(again, job, best))
            evidence.check(candidates)

    def _judge(self, job: _Job, rivals: list[Candidate]) -> Candidate | None:
        """Ask which of several patches does best what the issue asks, when tests alone cannot tell."""
        logger.info("%s: comparing %d patches", job.report.instance_id, len(rivals))
        reply = self._ask(prompts.judge_prompt(job.issue, rivals, self._room(job.issue)), job.report).text
        number = prompts.parse_verdict(reply)
        return rivals[number - 1] if 1 <= number <= len(rivals) else None
