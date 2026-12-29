"""Pick one patch from the candidates, using only evidence gathered without benchmark answers."""
from __future__ import annotations

from collections import Counter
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
    fixes_issue: bool | None = None  # Result of the issue-derived test; None: no such test.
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


def choose(candidates: list[Candidate]) -> tuple[Candidate | None, str, str]:
    """Return (best, confidence, reason).

    Fewest broken tests comes first. The issue-derived test then narrows the
    choice but never rejects every patch, because the model that wrote it may
    have misread the issue. Agreement between candidates, then size, decide the rest.
    """
    pool = [c for c in candidates if c.usable]
    if not pool:
        return None, "none", "No candidate produced a patch that applies."
    votes = Counter(c.normalized for c in pool)
    for candidate in pool:
        candidate.votes = votes[candidate.normalized]

    reasons = []
    tested = [c for c in pool if c.broken_tests is not None]
    if tested:
        fewest = min(len(c.broken_tests) for c in tested)
        pool = [c for c in tested if len(c.broken_tests) == fewest]
        reasons.append("breaks no existing test" if fewest == 0 else f"breaks the fewest existing tests ({fewest})")
    if fixing := [c for c in pool if c.fixes_issue]:
        pool = fixing
        reasons.append("passes the test written from the issue")
    best = min(pool, key=lambda c: (-c.votes, _size(c.diff), c.index))
    if best.votes > 1:
        reasons.append(f"{best.votes} candidates agree")

    clean = best.broken_tests == []
    confidence = "high" if clean and best.fixes_issue else "medium" if clean else "low"
    return best, confidence, "; ".join(reasons) or "only checked that it applies; no tests were run"


def _size(diff: str) -> int:
    return sum(1 for line in diff.split("\n") if line[:1] in "+-" and line[:3] not in ("+++", "---") and line)
