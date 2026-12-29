"""Pick one patch from the candidates, using only evidence gathered without benchmark answers."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

_FEW = 3  # So many more broken tests may still be outdated ones.

@dataclass
class Candidate:
    index: int
    style: str
    files_shown: list[str]
    sees_test: bool = False  # Whether the writer saw the failing test written from the issue.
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
    broken_output: str = ""  # How the broken tests fail.
    issue_output: str = ""  # How the tests written from the issue fail.
    revises: int | None = None  # The candidate this one is a second attempt at.
    replies: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return bool(self.diff) and not self.error

    @property
    def feedback(self) -> str:
        """Test output that shows what is still wrong."""
        return "\n\n".join(filter(None, [self.broken_output, self.issue_output]))

    def to_dict(self) -> dict:
        """For the report. The new file contents are left out: the diff covers them."""
        data = asdict(self)
        del data["changes"], data["normalized"]
        return data


def choose(candidates: list[Candidate],
           judge: Callable[[list[Candidate]], Candidate | None] | None = None) -> tuple[Candidate | None, str, str]:
    """Return (best, confidence, reason).

    Fewest broken tests comes first, then the test written from the issue. That
    test never rejects every patch, because the model that wrote it may have misread
    the issue. When tests cannot tell, ``judge`` compares the patches; without its
    verdict agreement between candidates, then size, decide.

    Some old tests demand the very behaviour the issue complains about, so the right
    fix breaks them. Tests that every one of several different patches breaks while
    passing the issue test are taken for such tests and do not count. A single patch
    that passes the issue test but breaks a few more old tests is left to the judge.
    """
    pool = [c for c in candidates if c.usable]
    if not pool:
        return None, "none", "No candidate produced a patch that applies."
    votes = Counter(c.normalized for c in pool)
    for candidate in pool:
        candidate.votes = votes[candidate.normalized]

    tested = [c for c in pool if c.broken_tests is not None]
    fixing = {c.normalized: set(c.broken_tests) for c in tested if c.fixes_issue}
    outdated = set.intersection(*fixing.values()) if len(fixing) > 1 else set()

    def broken(candidate: Candidate) -> int:
        return len(set(candidate.broken_tests or ()) - outdated)

    rivals = []
    if tested:
        fewest = min(map(broken, tested))
        pool = [c for c in tested if broken(c) == fewest]
        rivals = [c for c in tested if c.fixes_issue and fewest < broken(c) <= fewest + _FEW]
    if passing := [c for c in pool if c.fixes_issue]:
        pool, rivals = passing, []

    def order(candidate: Candidate) -> tuple[int, int, int]:
        return -candidate.votes, _size(candidate.diff), candidate.index

    pool = sorted(pool, key=order) + sorted(rivals, key=order)
    different: dict[str, Candidate] = {}
    for candidate in pool:
        different.setdefault(candidate.normalized, candidate)
    verdict = judge(list(different.values())) if judge and len(different) > 1 else None
    best = verdict or pool[0]

    reasons = []
    if best.broken_tests is not None:
        count = broken(best)
        reasons.append("breaks no existing test" if count == 0 else f"breaks {count} existing tests" if best in rivals
                       else f"breaks the fewest existing tests ({count})")
        if outdated:
            reasons[-1] += f" (not counting {len(outdated)} that every patch breaks that passes the issue test)"
    if best.fixes_issue:
        reasons.append("passes the test written from the issue")
        if best.issue_failures:
            reasons[-1] += f" (not counting {len(best.issue_failures)} that no patch passes)"
    if verdict:
        reasons.append(f"a model preferred it to {len(different) - 1} other patches that tests cannot rule out")
    elif best.votes > 1:
        reasons.append(f"{best.votes} candidates agree")

    clean = best.broken_tests is not None and broken(best) == 0
    certain = best.fixes_issue and not best.issue_failures and not outdated
    confidence = "low" if not clean else "high" if certain else "medium"
    return best, confidence, "; ".join(reasons) or "only checked that it applies; no tests were run"


def _size(diff: str) -> int:
    return sum(1 for line in diff.split("\n") if line[:1] in "+-" and line[:3] not in ("+++", "---") and line)
