"""V3 pipeline: find the code, write several patches, check each, choose one.

The engine sees only the issue text and the repository. It never receives the
benchmark's hints, test names, test patch or reference fix, and it is not told
an official result; scoring is a separate step after a report is saved.
"""
from __future__ import annotations

import json
import logging
import time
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


@dataclass(frozen=True)
class RepairTask:
    """Everything the engine is allowed to know."""

    instance_id: str
    issue: str
    repo: str = ""
    base_commit: str = ""

    @classmethod
    def from_row(cls, row: dict) -> "RepairTask":
        """Copy only the permitted fields of a benchmark record."""
        return cls(row["instance_id"], row["problem_statement"], row.get("repo", ""), row.get("base_commit", ""))


@dataclass(frozen=True)
class V3Config:
    candidates: int = 5
    files_considered: int = 8  # Shown as an outline when the model picks functions.
    files_used: int = 3  # Searched for a fix even if the model did not pick them.
    edit_retries: int = 1  # Extra calls when an edit does not apply.
    test_files: int = 4
    issue_test_tries: int = 2
    baseline_runs: int = 2  # Tests must pass every time on the original code to count.
    num_ctx: int = 8192
    max_tokens: int = 2048
    temperature: float = 0.8

    @property
    def prompt_chars(self) -> int:
        return (self.num_ctx - self.max_tokens) * _CHARS_PER_TOKEN


@dataclass
class V3Report:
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
    official: dict | None = None  # Filled in by the scoring step, after the patch is final.

    @classmethod
    def load(cls, folder: str | Path, instance_id: str) -> "V3Report | None":
        path = Path(folder) / f"{instance_id}.json"
        return cls(**json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else None

    def save(self, folder: str | Path) -> Path:
        path = Path(folder) / f"{self.instance_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return path


class V3Runner:
    def __init__(self, model: Model, model_name: str, tests: TestRunner | None = None, config: V3Config | None = None):
        self.model = model
        self.model_name = model_name
        self.tests = tests
        self.config = config or V3Config()

    def run(self, task: RepairTask, snapshot: RepoSnapshot) -> V3Report:
        started = time.time()
        report = V3Report(task.instance_id, self.model_name, asdict(self.config))
        try:
            report.complete = self._run(task, snapshot, report)
        except ModelError as exc:
            report.notes.append(f"Stopped: the model could not be used. {exc}")
        report.seconds = round(time.time() - started, 1)
        return report

    def _run(self, task: RepairTask, snapshot: RepoSnapshot, report: V3Report) -> bool:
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
        picks = self._pick(issue, finder, ranked[: cfg.files_considered], report)
        report.picked = [u.id for u in picks]
        targets = list(dict.fromkeys([u.path for u in picks] + ranked[: cfg.files_used]))
        report.test_files = finder.rank_tests(task.issue, targets)[: cfg.test_files]

        # Prepare the checks on the original code first
        tests, baseline, issue_test = self.tests, None, None
        if tests is None:
            report.notes.append("No test runner: patches are only checked for applying cleanly.")
        else:
            try:
                logger.info("running existing tests on the original code")
                baseline = self._baseline(tests, report)
                logger.info("writing a test for the issue")
                issue_test = self._issue_test(tests, issue, snapshot, report)
            except CheckError as exc:
                report.notes.append(f"Tests could not be run: {exc}")
                tests = None

        # Write, check, choose
        candidates: list[Candidate] = []
        plan = self._plan(picks, ranked)
        try:
            for style, shown in plan:
                logger.info("writing candidate %d of %d (%s)", len(candidates) + 1, len(plan), style)
                candidates.append(self._write(len(candidates), style, shown, issue, finder, picks, report))
        except ModelError as exc:  # Typically a daily limit: still use what was written.
            report.notes.append(f"Only {len(candidates)} of {len(plan)} candidates were written. {exc}")
        if tests is not None:
            self._check(tests, candidates, baseline, issue_test, report)
        best, report.confidence, report.reason = choose(candidates)
        report.candidates = [c.to_dict() for c in candidates]
        if best:
            report.chosen, report.patch = best.index, best.diff
        return len(candidates) == len(plan)

    def _ask(self, prompt: str, report: V3Report, temperature: float = 0.0, first: int = 0) -> Answer:
        answer = self.model.ask(prompt, prompts.SYSTEM, self.config.max_tokens, temperature, first)
        report.model_calls += 1
        report.input_tokens += answer.input_tokens
        report.output_tokens += answer.output_tokens
        if answer.cut_off:
            report.notes.append(f"An answer from {answer.model} was cut off at {self.config.max_tokens} tokens.")
        return answer

    def _pick(self, issue: str, finder: Finder, paths: list[str], report: V3Report) -> list[CodeUnit]:
        budget = self.config.prompt_chars - len(issue) - _PROMPT_OVERHEAD
        reply = self._ask(prompts.pick_prompt(issue, finder, paths, budget), report).text
        picks = prompts.parse_picks(reply, finder, paths)[:5]
        if not picks:
            report.notes.append("The model named no existing function; using keyword matches instead.")
            picks = finder.rank_units(issue, paths[: self.config.files_used])[:3]
        return picks

    def _plan(self, picks: list[CodeUnit], ranked: list[str]) -> list[tuple[str, list[str]]]:
        """Decide what each candidate looks at.

        Half trust the model's picks; the rest take the best keyword matches one
        file at a time, so one wrong pick cannot sink every candidate.
        """
        picked = list(dict.fromkeys(u.path for u in picks))[: self.config.files_used]
        singles = [[p] for p in ranked[: self.config.files_used]]
        views = [picked, singles[0], picked, *singles[1:]]
        styles = list(prompts.STYLES)
        return [(styles[i % len(styles)], views[i % len(views)]) for i in range(self.config.candidates)]

    def _write(self, index: int, style: str, shown: list[str], issue: str, finder: Finder,
               picks: list[CodeUnit], report: V3Report) -> Candidate:
        candidate = Candidate(index, style, shown)
        files = {p: finder.snapshot.files[p] for p in shown}
        room = max(2000, self.config.prompt_chars - len(issue) - _PROMPT_OVERHEAD)
        temperature = 0.0 if index == 0 else self.config.temperature

        def prompt_with(budget: int) -> str:
            return prompts.write_prompt(issue, prompts.code_context(finder, issue, shown, picks, budget), style)

        prompt = prompt_with(room)
        for _ in range(self.config.edit_retries + 1):
            answer = self._ask(prompt, report, temperature, first=index)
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
            candidate.error = "\n".join(errors)
            shorter = prompt_with(max(2000, room - prompts.FIX_EDIT_CHARS))
            prompt = prompts.fix_edit_prompt(shorter, reply, errors)
        return candidate

    def _baseline(self, tests: TestRunner, report: V3Report) -> frozenset[str] | None:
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

    def _issue_test(self, tests: TestRunner, issue: str, snapshot: RepoSnapshot, report: V3Report) -> dict[str, str] | None:
        """A test written from the issue that really fails on the original code."""
        neighbour = report.test_files[0] if report.test_files else ""
        path = f"{neighbour.rpartition('/')[0]}/test_patchforge_issue.py".lstrip("/")
        example = "\n".join(snapshot.files.get(neighbour, "").split("\n")[:50])[:2500]
        for attempt in range(self.config.issue_test_tries):
            reply = self._ask(prompts.reproduce_prompt(issue, path, example), report,
                              0.0 if attempt == 0 else self.config.temperature, first=attempt).text
            code = prompts.parse_code_block(reply)
            if "def test" not in code:
                continue
            run = tests.run({path: code}, [path])
            if run.tests_ran and not run.all_passed:
                report.issue_test = code
                return {path: code}
        report.notes.append("No test written from the issue fails on the original code; choosing without one.")
        return None

    def _check(self, tests: TestRunner, candidates: list[Candidate], baseline: frozenset[str] | None,
               issue_test: dict[str, str] | None, report: V3Report) -> None:
        done: dict[str, Candidate] = {}
        for candidate in filter(lambda c: c.usable, candidates):
            if same := done.get(candidate.normalized):
                candidate.broken_tests, candidate.fixes_issue = same.broken_tests, same.fixes_issue
                continue
            logger.info("testing candidate %d", candidate.index + 1)
            try:
                if baseline is not None:
                    after = tests.run(candidate.changes, report.test_files)
                    candidate.broken_tests = sorted(baseline - after.passed)
                if issue_test:
                    run = tests.run({**candidate.changes, **issue_test}, list(issue_test))
                    candidate.fixes_issue = run.all_passed
            except CheckError as exc:
                report.notes.append(f"Candidate {candidate.index} could not be tested: {exc}")
                continue
            done[candidate.normalized] = candidate


def _tail(run: TestRun, limit: int = 300) -> str:
    return "timed out" if run.timed_out else " ".join(run.output.split())[-limit:]
