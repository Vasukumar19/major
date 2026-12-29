"""SEARCH/REPLACE edits: parse a model reply, apply it, and explain any failure.

A failed edit returns a message written for the model, so one follow-up
request can usually repair it.
"""
from __future__ import annotations

import ast
import difflib
import re
from dataclasses import dataclass, field

from .finder import parse_quietly
from .snapshot import is_source_file

_HEAD = re.compile(r"^\s*<{5,9}\s*SEARCH\s*$")
_DIVIDER = re.compile(r"^\s*={5,9}\s*$")
_TAIL = re.compile(r"^\s*>{5,9}\s*REPLACE\s*$")
_PATH_LINE = re.compile(r"^\s*(?:#+\s*)?(?:File:\s*)?[`*]*([\w./\\-]+\.py)\b[`*:]*(?:\s*::.*)?\s*$")


@dataclass(frozen=True)
class Edit:
    path: str
    search: str
    replace: str


@dataclass
class EditResult:
    changed: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.changed) and not self.errors


def parse_edits(reply: str, default_path: str = "") -> tuple[list[Edit], list[str]]:
    """Return the edits in a reply, plus problems with its format."""
    edits: list[Edit] = []
    errors: list[str] = []
    path = default_path
    state, search, replace = "text", [], []
    for line in reply.replace("\r\n", "\n").split("\n"):
        if state == "text":
            if _HEAD.match(line):
                state, search, replace = "search", [], []
            elif match := _PATH_LINE.match(line):
                path = match.group(1).replace("\\", "/").removeprefix("./")
        elif state == "search":
            if _DIVIDER.match(line):
                state = "replace"
            else:
                search.append(line)
        elif _TAIL.match(line):
            edits.append(Edit(path, "\n".join(search), "\n".join(replace)))
            state = "text"
        else:
            replace.append(line)
    if state != "text":
        errors.append("The last SEARCH/REPLACE block is not finished. End it with >>>>>>> REPLACE.")
    if not edits and not errors:
        errors.append("The reply has no SEARCH/REPLACE block.")
    return edits, errors


def apply_edits(files: dict[str, str], edits: list[Edit]) -> EditResult:
    """Apply edits to ``files`` (the files shown to the model). All must succeed."""
    result = EditResult()
    current = {p: t.replace("\r\n", "\n") for p, t in files.items()}
    for edit in edits:
        if error := _apply_one(current, edit):
            result.errors.append(error)
    for path, text in current.items():
        original = files[path].replace("\r\n", "\n")
        if text == original:
            continue
        if parse_quietly(original) is not None and (problem := _syntax_error(text)):
            result.errors.append(f"After the edit, {path} is not valid Python: {problem}")
        result.changed[path] = text.replace("\n", "\r\n") if "\r\n" in files[path] else text
    if not result.changed and not result.errors:
        result.errors.append("The edits leave the code unchanged.")
    return result


def _apply_one(current: dict[str, str], edit: Edit) -> str:
    if not edit.search.strip():
        return "A SEARCH section is empty. Copy the lines to change from the code shown."
    if edit.search == edit.replace:
        return f"SEARCH and REPLACE are identical for {edit.path}, so nothing would change:\n{_quote(edit.search)}"
    if edit.path and not is_source_file(edit.path):
        return f"{edit.path} is a test or support file. Change only the library code shown."
    # A small model often names the wrong file, so fall back to a unique match elsewhere.
    order = [edit.path] if edit.path in current else []
    order += [p for p in current if p not in order]
    for path in order:
        spans, shift = _find(current[path].split("\n"), edit.search.split("\n"))
        if len(spans) > 1:
            return (f"The SEARCH text appears {len(spans)} times in {path}. "
                    f"Include more surrounding lines so that it matches once:\n{_quote(edit.search)}")
        if spans:
            lines = current[path].split("\n")
            start, end = spans[0]
            new = _shift(edit.replace.split("\n"), shift) if edit.replace else []
            current[path] = "\n".join(lines[:start] + new + lines[end:])
            return ""
    hint = _closest(current.get(edit.path) or "\n".join(current.values()), edit.search)
    message = f"The SEARCH text does not match any lines in {edit.path or 'the files shown'}:\n{_quote(edit.search)}"
    return message + (f"\nDid you mean these actual lines?\n{_quote(hint)}" if hint else "")


def _find(lines: list[str], wanted: list[str]) -> tuple[list[tuple[int, int]], int]:
    """Locate ``wanted``: exactly, then ignoring trailing spaces, then ignoring a uniform indent."""
    size = len(wanted)
    windows = range(len(lines) - size + 1)
    if exact := [(i, i + size) for i in windows if lines[i : i + size] == wanted]:
        return exact, 0
    stripped, target = [x.rstrip() for x in lines], [x.rstrip() for x in wanted]
    if loose := [(i, i + size) for i in windows if stripped[i : i + size] == target]:
        return loose, 0
    # Blank first/last lines are formatting noise in a reply.
    if not target[0] or not target[-1]:
        while target and not target[0]:
            target.pop(0)
        while target and not target[-1]:
            target.pop()
        return _find(lines, target)
    found: list[tuple[int, int]] = []
    shift = 0
    for i in windows:
        shifts = {_indent(a) - _indent(b) for a, b in zip(stripped[i : i + size], target) if a or b}
        if len(shifts) == 1 and all(a.lstrip() == b.lstrip() for a, b in zip(stripped[i : i + size], target)):
            found.append((i, i + size))
            shift = shifts.pop()
    return found, shift


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _shift(lines: list[str], amount: int) -> list[str]:
    if amount >= 0:
        return [" " * amount + x if x.strip() else x for x in lines]
    return [x[min(-amount, _indent(x)):] for x in lines]


def _closest(text: str, search: str, cutoff: float = 0.6) -> str:
    lines, wanted = text.split("\n"), search.strip("\n").split("\n")
    size, best, where = len(wanted), cutoff, -1
    target = [x.strip() for x in wanted]
    known = set(target) - {""}
    for i in range(max(1, len(lines) - size + 1)):
        window = [x.strip() for x in lines[i : i + size]]
        # Cheap filter first: comparing every window in full is slow on large files.
        if size > 2 and not known.intersection(window):
            continue
        ratio = difflib.SequenceMatcher(None, "\n".join(window), "\n".join(target)).ratio()
        if ratio > best:
            best, where = ratio, i
    return "\n".join(lines[where : where + size]) if where >= 0 else ""


def _quote(text: str, limit: int = 40) -> str:
    lines = text.strip("\n").split("\n")
    shown = lines[:limit] + (["..."] if len(lines) > limit else [])
    return "```\n" + "\n".join(shown) + "\n```"


def _syntax_error(text: str) -> str:
    if parse_quietly(text) is not None:
        return ""
    try:
        ast.parse(text)
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}: {(exc.text or '').strip()}"
    except (ValueError, RecursionError) as exc:
        return str(exc)
    return ""


def unified_diff(files: dict[str, str], changed: dict[str, str]) -> str:
    """A patch that ``git apply`` accepts."""
    out: list[str] = []
    for path in sorted(changed):
        before, after = _keep_ends(files.get(path, "")), _keep_ends(changed[path])
        body = list(difflib.unified_diff(before, after, f"a/{path}", f"b/{path}"))
        if body:
            out.append(f"diff --git a/{path} b/{path}\n")
            out += [x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in body]
    return "".join(out)


def _keep_ends(text: str) -> list[str]:
    # str.splitlines would also split on form feeds, which old Python files contain.
    lines = text.split("\n")
    return [x + "\n" for x in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def normalized(changed: dict[str, str]) -> str:
    """Same text for patches that differ only in comments or layout, for counting votes."""
    parts = []
    for path in sorted(changed):
        tree = parse_quietly(changed[path])
        parts.append(f"{path}\n{ast.unparse(tree) if tree else changed[path]}")
    return "\n".join(parts)
