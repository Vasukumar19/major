"""Find the files and functions an issue is about, using keyword search (BM25).

Scores depend only on how well the code matches the issue text. Popularity,
churn and call-graph size are deliberately not used: they made V1 favour busy
files over relevant ones (see docs/V3_DESIGN.md).
"""
from __future__ import annotations

import ast
import math
import re
import warnings
from collections import Counter
from dataclasses import dataclass
from functools import cached_property

from .snapshot import RepoSnapshot

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PART = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_K1, _B = 1.2, 0.75
_PATH_REPEAT = 3  # A word in the path counts as three mentions in the file.


def tokenize(text: str) -> list[str]:
    """Whole identifiers plus their snake_case / CamelCase parts, lower-cased."""
    tokens: list[str] = []
    for word in _WORD.findall(text):
        tokens.append(word.lower())
        parts = _PART.findall(word)
        if len(parts) > 1:
            tokens.extend(part.lower() for part in parts)
    return [t for t in tokens if len(t) > 2]


def bm25(query: list[str], documents: list[list[str]]) -> list[float]:
    """Okapi BM25 score of every document for the query's distinct terms."""
    if not documents:
        return []
    counts = [Counter(doc) for doc in documents]
    average = sum(map(len, documents)) / len(documents) or 1.0
    terms = sorted(set(query))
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

    @staticmethod
    def _rank(paths: list[str], docs: list[list[str]], query: str) -> list[Ranked]:
        scores = bm25(tokenize(query), docs)
        ranked = [Ranked(p, round(s, 4)) for p, s in zip(paths, scores)]
        return sorted(ranked, key=lambda r: (-r.score, r.path))

    def rank_files(self, issue: str) -> list[Ranked]:
        """All source files, best match first."""
        return self._rank(*self._source_docs, issue)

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
        """Existing test files, those named after a target module first."""
        ranked = [r.path for r in self._rank(*self._documents(self.snapshot.test_paths), issue)]
        stems = {p.rsplit("/", 1)[-1][:-3].strip("_") for p in targets} - {"init", "main"}

        def named_after_target(path: str) -> bool:
            words = path.rsplit("/", 1)[-1][:-3]
            return any(words in (f"test_{s}", f"{s}_test") for s in stems)

        return sorted(ranked, key=lambda p: not named_after_target(p))
