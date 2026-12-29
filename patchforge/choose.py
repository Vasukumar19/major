"""Pick one patch from the candidates, using only evidence gathered without benchmark answers."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field


@dataclass
class Candidate:
    index: int
    style: str
    files_shown: list[str]
    model: str = ""  # Who wrote it.
    diff: str = ""
    changed_files: list[str] = field(default_factory=list)
    changes: dict[str, str] = field(default_factory=dict)  # Path -> new text.
    normalized: str = ""
    error: str = ""  # Why there is no usable patch.
    broken_tests: list[str] | None = None  # None: existing tests were not run.
    fixes_issue: bool | None = None  # Passes the tests written from the issue; None: there are none.
    issue_failures: list[str] = field(default_factory=list)  # Those it fails, counted or not.
    votes: int = 0
    feedback: str = ""  # Test output that shows what is still wrong.
    revises: int | None = None  # The candidate this one is a second attempt at.
    replies: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return bool(self.diff) and not self.error

    def to_dict(self) -> dict:
        """For the report. The new file contents are left out: the diff covers them."""
        data = asdict(self)
        del data["changes"], data["normalized"]
        return data


def choose(candidates: list[Candidate],
           judge: Callable[[list[Candidate]], Candidate | None] | None = None) -> tuple[Candidate | None, str, str]:
    """Return (best, confidence, reason).

    Fewest broken tests comes first. The issue-derived test then narrows the
    choice but never rejects every patch, because the model that wrote it may
    have misread the issue. If different patches are still equal, ``judge`` compares
    them; without its verdict agreement between candidates, then size, decide.

    Some tests demand the very behaviour the issue complains about, so the right
    fix breaks them. Tests that every one of several different patches breaks while
    passing the issue test are taken for such tests and do not count.
    """
    pool = [c for c in candidates if c.usable]
    if not pool:
        return None, "none", "No candidate produced a patch that applies."
    votes = Counter(c.normalized for c in pool)
    for candidate in pool:
        candidate.votes = votes[candidate.normalized]

    reasons = []
    tested = [c for c in pool if c.broken_tests is not None]
    fixing = {c.normalized: set(c.broken_tests) for c in tested if c.fixes_issue}
    outdated = set.intersection(*fixing.values()) if len(fixing) > 1 else set()

    def broken(candidate: Candidate) -> int:
        return len(set(candidate.broken_tests) - outdated)

    if tested:
        fewest = min(map(broken, tested))
        pool = [c for c in tested if broken(c) == fewest]
        reasons.append("breaks no existing test" if fewest == 0 else f"breaks the fewest existing tests ({fewest})")
        if outdated:
            reasons[-1] += f" (not counting {len(outdated)} that every patch breaks that passes the issue test)"
    if fixing := [c for c in pool if c.fixes_issue]:
        pool = fixing
        failures = len(fixing[0].issue_failures)
        reasons.append("passes the test written from the issue" + (f" (not counting {failures} that no patch passes)" if failures else ""))
    pool.sort(key=lambda c: (-c.votes, _size(c.diff), c.index))
    different = [c for i, c in enumerate(pool) if c.normalized not in {other.normalized for other in pool[:i]}]
    best = pool[0]
    if judge and len(different) > 1 and (verdict := judge(different)):
        best = verdict
        reasons.append(f"a model preferred it to {len(different) - 1} other patches that do equally well")
    elif best.votes > 1:
        reasons.append(f"{best.votes} candidates agree")

    clean = best.broken_tests is not None and not broken(best)
    certain = best.fixes_issue and not best.issue_failures and not outdated
    confidence = "low" if not clean else "high" if certain else "medium"
    return best, confidence, "; ".join(reasons) or "only checked that it applies; no tests were run"


def _size(diff: str) -> int:
    return sum(1 for line in diff.split("\n") if line[:1] in "+-" and line[:3] not in ("+++", "---") and line)
