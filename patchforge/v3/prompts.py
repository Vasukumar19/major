"""Prompts and reply parsing for the three model calls: pick, reproduce, write."""
from __future__ import annotations

import re

from .finder import CodeUnit, Finder

SYSTEM = "You are an experienced Python engineer fixing a bug in an existing library."

# Different goals give more varied patches than sampling one prompt repeatedly.
STYLES = {
    "minimal": "Make the smallest change that fixes the bug. Leave everything else as it is.",
    "standard": "Fix the root cause in the style of the surrounding code.",
    "thorough": "Fix the root cause, and handle closely related cases that fail for the same reason.",
}

_EDIT_FORMAT = """Answer with one or more edits in exactly this format:

### path/to/file.py
<<<<<<< SEARCH
lines copied exactly from the code above, including indentation
=======
the new lines
>>>>>>> REPLACE

Rules:
- SEARCH must match the code exactly and appear only once in the file. Copy a few whole lines, not the entire function.
- REPLACE must differ from SEARCH.
- Change library code only. Do not edit or add tests.
- If you use a new name, import it in a separate edit."""


_GAP = "# [... lines not shown ...]"


def clip(text: str, limit: int) -> str:
    """Shorten the middle, keeping the start and the end."""
    if len(text) <= limit:
        return text
    head = max(0, limit * 2 // 3)
    tail = max(0, limit - head)
    return f"{text[:head]}\n[... {len(text) - head - tail} characters left out ...]\n{text[len(text) - tail:]}"


def pick_prompt(issue: str, finder: Finder, paths: list[str], budget: int) -> str:
    """Ask which functions to change, given an outline of the best-matching files."""
    share = max(300, budget // max(1, len(paths)))
    outlines = []
    for path in paths:
        by_match = finder.rank_units(issue, [path])
        kept: list[CodeUnit] = []
        used = 0
        for unit in by_match:
            used += len(unit.name) + 3
            if used > share:
                break
            kept.append(unit)
        names = "\n".join(f"  {u.name}" for u in sorted(kept, key=lambda u: u.start))
        outlines.append(f"{path}\n{names}")
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

These files may be related. Each lists some of its classes and functions:

{chr(10).join(outlines)}

Which functions or classes most likely need to change to fix the issue? Think about where the wrong behaviour is produced, not only where it is noticed.
List 1 to 5, most likely first, one per line, in this form and with no other text:
path/to/file.py::Class.method"""


def parse_picks(reply: str, finder: Finder, allowed: list[str]) -> list[CodeUnit]:
    """Units named in the reply that really exist, in order, without repeats."""
    picks: list[CodeUnit] = []
    for path, name in re.findall(r"([\w./\\-]+\.py)\s*::\s*([\w.]+)", reply):
        path = path.replace("\\", "/").removeprefix("./")
        if path not in allowed:
            matches = [p for p in allowed if p.endswith("/" + path) or path.endswith("/" + p)]
            if len(matches) != 1:
                continue
            path = matches[0]
        units = finder.units(path)
        found = [u for u in units if u.name == name] or [u for u in units if u.name.split(".")[-1] == name.split(".")[-1]]
        if found and found[0] not in picks:
            picks.append(found[0])
    return picks


def code_context(finder: Finder, issue: str, paths: list[str], picks: list[CodeUnit], budget: int) -> str:
    """Verbatim code of the given files: whole when it fits, otherwise the parts that matter."""
    share = budget // max(1, len(paths))
    return "\n\n".join(_file_context(finder, issue, p, [u for u in picks if u.path == p], share) for p in paths)


def _file_context(finder: Finder, issue: str, path: str, picks: list[CodeUnit], budget: int) -> str:
    text = finder.snapshot.files[path].replace("\r\n", "\n")
    budget -= len(path) + len(_GAP) + 25  # Heading, code fence and closing gap marker.
    if len(text) <= budget:
        return f"### {path}\n```python\n{text}\n```"
    lines = text.split("\n")
    units = finder.units(path)
    imports_end = min((u.start - 1 for u in units), default=len(lines))
    keep: set[int] = set()
    used = 0

    def add(start: int, end: int) -> bool:
        nonlocal used
        new = [i for i in range(start, min(end, len(lines))) if i not in keep]
        # Every block added may need a gap marker in front of it.
        cost = sum(len(lines[i]) + 1 for i in new) + (len(_GAP) + 1 if new else 0)
        if used + cost > budget:
            return False
        keep.update(new)
        used += cost
        return True

    add(0, min(imports_end, 60))
    for unit in picks + [u for u in finder.rank_units(issue, [path]) if u not in picks]:
        if add(unit.start - 1, unit.end):
            owner = unit.name.rpartition(".")[0]
            for parent in units:  # Show which class a method belongs to.
                if parent.name == owner:
                    add(parent.start - 1, parent.start)
        elif unit in picks:  # A function longer than the whole budget: show how it starts.
            room = budget - used - len(_GAP) - 1
            end = unit.start - 1
            while end < unit.end and (room := room - len(lines[end]) - 1) >= 0:
                end += 1
            add(unit.start - 1, end)
    out: list[str] = []
    previous = -1
    for i in sorted(keep):
        if i != previous + 1:
            out.append(_GAP)
        out.append(lines[i])
        previous = i
    if previous + 1 < len(lines):
        out.append(_GAP)
    return f"### {path}\n```python\n{chr(10).join(out)}\n```"


def write_prompt(issue: str, context: str, style: str) -> str:
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

Relevant code:

{context}

First explain in one or two sentences what causes the bug. Then fix it.
{STYLES[style]}

{_EDIT_FORMAT}"""


FIX_EDIT_CHARS = 5000  # Most that fix_edit_prompt adds to the original prompt.


def fix_edit_prompt(original: str, reply: str, errors: list[str]) -> str:
    return f"""{original}

You answered:

{clip(reply, 2500)}

That could not be applied:

{clip(chr(10).join(errors), 2000)}

Send all the edits again, corrected, in the same format."""


def reproduce_prompt(issue: str, test_path: str, example: str) -> str:
    sample = f"\nAn existing test file in the same folder starts like this:\n```python\n{example}\n```\n" if example else ""
    return f"""A user reported this issue:

<issue>
{issue}
</issue>
{sample}
Write a pytest file, {test_path}, that shows the bug:
- It must fail on the current code because of the bug, and pass once the bug is fixed.
- Check the behaviour the issue asks for. Do not check internal details of one particular fix.
- Do not use the network, sleep, or files outside a temporary folder.
- Keep it to one to three short test functions.

Answer with the complete file in one ```python block and no other code."""


def parse_code_block(reply: str) -> str:
    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)```", reply.replace("\r\n", "\n"), re.S)
    return max(blocks, key=len).strip("\n") + "\n" if blocks else ""
