"""Find the files and functions an issue is about.

Four clues are added up: words of the whole file (BM25), words of its best
functions, names from the issue that the file defines, and the last file the
issue mentions. All compare the code with the issue text. Popularity, churn and
call-graph size are deliberately not used: they made V1 favour busy files over
relevant ones (see docs/HISTORY.md).
"""
from __future__ import annotations

import ast
import math
import re
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property

from .snapshot import RepoSnapshot

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PART = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_K1, _B = 1.2, 0.75
_PATH_REPEAT = 3  # A word in the path counts as three mentions in the file.

# Chosen on 143 SWE-bench Lite tasks and confirmed on 137 others, all outside the cohort.
_WHOLE_FILE, _BEST_FUNCTIONS, _DEFINES, _LAST_NAMED = 0.75, 0.5, 0.25, 0.35
_FUNCTIONS_PER_FILE = 3

# For test files: a path like the target's counts twice as much as the best match with the issue.
# Chosen on 79 SWE-bench Lite tasks and checked on 85 others, all outside the cohort.
_SAME_PATH = 2.0
_LAYOUT_WORDS = {"src", "lib", "test", "tests", "testing", "init", "py"}  # Where a file is kept, not what it is about.

_FILE_NAME = re.compile(r"[\w./\\-]{1,200}\.py\b")
# Names in backticks, before "(", after ".", or written like code: snake_case, camelCase.
_CODE_NAME = re.compile(
    r"`([^`\n]+)`|([A-Za-z_]\w*)\s*\(|\.([A-Za-z_]\w*)|\b([A-Za-z]+_\w+|_\w+|[a-z]+[A-Z]\w*|[A-Z]\w*[a-z]\w*[A-Z]\w*)\b"
)


def tokenize(text: str) -> list[str]:
    """Whole identifiers plus their snake_case / CamelCase parts, lower-cased."""
    tokens: list[str] = []
    for word in _WORD.findall(text):
        tokens.append(word.lower())
        parts = _PART.findall(word)
        if len(parts) > 1:
            tokens.extend(part.lower() for part in parts)
    return [t for t in tokens if len(t) > 2]


def path_words(path: str) -> set[str]:
    """What a file is about: the same for pkg/core/_axes.py and pkg/core/tests/test_axes.py."""
    return {part.lower() for part in _PART.findall(path)} - _LAYOUT_WORDS


def bm25(query: list[str], documents: list[list[str]]) -> list[float]:
    """Okapi BM25 score of every document for the query's distinct terms."""
    if not documents:
        return []
    terms = sorted(set(query))
    wanted = set(terms)
    counts = [Counter(filter(wanted.__contains__, doc)) for doc in documents]
    average = sum(map(len, documents)) / len(documents) or 1.0
    scores = [0.0] * len(documents)
    for term in terms:
        df = sum(1 for c in counts if term in c)
        if not df:
            continue
        idf = math.log(1 + (len(documents) - df + 0.5) / (df + 0.5))
        for i, c in enumerate(counts):
            if tf := c.get(term, 0):
                norm = _K1 * (1 - _B + _B * len(documents[i]) / average)
                scores[i] += idf * tf * (_K1 + 1) / (tf + norm)
    return scores


@dataclass(frozen=True)
class CodeUnit:
    """A function, a method, or a class header (the class body before its first method)."""

    path: str
    name: str  # Dotted inside the file, e.g. "Session.send".
    start: int  # 1-based, includes decorators.
    end: int  # 1-based, inclusive.
    signature: str

    @property
    def id(self) -> str:
        return f"{self.path}::{self.name}"


def parse_quietly(text: str) -> ast.Module | None:
    """Parse Python, or None. Old repositories may not parse on a new Python."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return None


def list_units(path: str, text: str) -> list[CodeUnit]:
    tree = parse_quietly(text)
    if tree is None:
        return []
    lines = text.split("\n")
    units: list[CodeUnit] = []
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if not isinstance(node, (*functions, ast.ClassDef)):
                # Definitions under a module- or class-level if/try/with still count.
                for field in ("body", "orelse", "finalbody"):
                    if isinstance(inner := getattr(node, field, None), list):
                        visit(inner, prefix)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body, prefix)
                continue
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = node.end_lineno or node.lineno
            name = prefix + node.name
            if isinstance(node, ast.ClassDef):
                inner = [min([n.lineno, *(d.lineno for d in n.decorator_list)])
                         for n in node.body if isinstance(n, (*functions, ast.ClassDef))]
                if inner:
                    end = max(node.lineno, min(inner) - 1)
            units.append(CodeUnit(path, name, start, end, lines[node.lineno - 1].strip()))
            if isinstance(node, ast.ClassDef):
                visit(node.body, name + ".")

    visit(tree.body, "")
    return units


@dataclass(frozen=True)
class Ranked:
    path: str
    score: float


class Finder:
    def __init__(self, snapshot: RepoSnapshot):
        self.snapshot = snapshot
        self._units: dict[str, list[CodeUnit]] = {}

    @cached_property
    def _source_docs(self) -> tuple[list[str], list[list[str]]]:
        return self._documents(self.snapshot.source_paths)

    def _documents(self, paths: list[str]) -> tuple[list[str], list[list[str]]]:
        return paths, [tokenize(p) * _PATH_REPEAT + tokenize(self.snapshot.files[p]) for p in paths]

    def rank_files(self, issue: str) -> list[Ranked]:
        """All source files, best match first."""
        paths, docs = self._source_docs
        totals = [0.0] * len(paths)
        for weight, scores in (
            (_WHOLE_FILE, bm25(tokenize(issue), docs)),
            (_BEST_FUNCTIONS, self._best_functions(issue, paths)),
            (_DEFINES, self._defined_names(issue, paths)),
            (_LAST_NAMED, self._last_named(issue, paths)),
        ):
            best = max(scores, default=0.0) or 1.0
            totals = [total + weight * score / best for total, score in zip(totals, scores)]
        ranked = [Ranked(path, round(total, 4)) for path, total in zip(paths, totals)]
        return sorted(ranked, key=lambda r: (-r.score, r.path))

    def _best_functions(self, issue: str, paths: list[str]) -> list[float]:
        """Sum of each file's best function scores, so one relevant function in a long file still counts."""
        owners, docs = [], []
        for index, path in enumerate(paths):
            lines = self.snapshot.files[path].split("\n")
            for unit in self.units(path):
                owners.append(index)
                docs.append(tokenize(unit.name) + tokenize("\n".join(lines[unit.start - 1 : unit.end])))
        by_file: dict[int, list[float]] = defaultdict(list)
        for owner, score in zip(owners, bm25(tokenize(issue), docs)):
            by_file[owner].append(score)
        return [sum(sorted(by_file[index], reverse=True)[:_FUNCTIONS_PER_FILE]) for index in range(len(paths))]

    def _defined_names(self, issue: str, paths: list[str]) -> list[float]:
        """Points for defining a function or class the issue names. Rare names count more."""
        definers: dict[str, set[int]] = defaultdict(set)
        for index, path in enumerate(paths):
            for unit in self.units(path):
                definers[unit.name.rsplit(".", 1)[-1]].add(index)
        names = {name for match in _CODE_NAME.finditer(issue) for group in match.groups() if group
                 for name in _WORD.findall(group) if len(name) > 2}
        scores = [0.0] * len(paths)
        for name in sorted(names & definers.keys()):
            for index in definers[name]:
                scores[index] += math.log(1 + len(paths) / len(definers[name])) / len(definers[name])
        return scores

    @staticmethod
    def _last_named(issue: str, paths: list[str]) -> list[float]:
        """The last file the issue mentions; in a traceback that is where the error came up."""
        for mention in reversed(_FILE_NAME.findall(issue)):
            parts = mention.replace("\\", "/").strip("./").split("/")
            for start in range(len(parts)):  # The installed path differs from the repository's at the front.
                tail = "/" + "/".join(parts[start:])
                hits = [f"/{path}".endswith(tail) for path in paths]
                if any(hits):
                    share = sum(hits) if start == len(parts) - 1 else 1  # A bare file name can fit several files.
                    return [hit / share for hit in hits]
        return [0.0] * len(paths)

    def units(self, path: str) -> list[CodeUnit]:
        if path not in self._units:
            self._units[path] = list_units(path, self.snapshot.files.get(path, ""))
        return self._units[path]

    def unit_text(self, unit: CodeUnit) -> str:
        lines = self.snapshot.files[unit.path].split("\n")
        return "\n".join(lines[unit.start - 1 : unit.end])

    def rank_units(self, issue: str, paths: list[str]) -> list[CodeUnit]:
        """Functions and classes of the given files, best match first."""
        units = [u for p in paths for u in self.units(p)]
        docs = [tokenize(u.id) + tokenize(self.unit_text(u)) for u in units]
        scores = bm25(tokenize(issue), docs)
        order = sorted(range(len(units)), key=lambda i: (-scores[i], units[i].id, units[i].start))
        return [units[i] for i in order]

    def rank_tests(self, issue: str, targets: list[str]) -> list[str]:
        """Existing test files. The targets take turns: the best test file of each, then the second best, and so on.

        A test file fits a target when their paths share words, and better still when it also matches the issue.
        """
        paths, docs = self._documents(self.snapshot.test_paths)
        matches = bm25(tokenize(issue), docs)
        best = max(matches, default=0.0) or 1.0

        def best_first(target: str) -> list[str]:
            wanted = path_words(target)
            folders = [name for name in target.split("/")[:-1] if name not in _LAYOUT_WORDS]
            needed = wanted - path_words("".join(folders[:1]))  # A flat tests/ folder does not repeat the package's name.
            scores = {}
            for path, match in zip(paths, matches):
                words = path_words(path)
                scores[path] = match / best + _SAME_PATH * len(wanted & words) / (len(needed | words) or 1)
            return sorted(paths, key=lambda path: (-scores[path], path))

        turns = zip(*map(best_first, targets or [""]))
        return list(dict.fromkeys(path for turn in turns for path in turn))
