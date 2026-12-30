"""Prompts and reply parsing for the model calls: pick, reproduce, write, revise, judge."""
from __future__ import annotations

import re

from .choose import Candidate
from .finder import CodeUnit, Finder

SYSTEM = """You are an experienced Python engineer fixing a bug in an existing library.
You have no tools: you cannot run commands or open files. Work only with what the message shows.
Decide quickly and answer in the format asked for."""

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


TOO_LONG = "The answer was cut off because it was too long. Send only the edits, without any explanation."

_GAP = "# [... lines not shown ...]"


def clip(text: str, limit: int) -> str:
    """Shorten the middle, keeping the start and the end."""
    if len(text) <= limit:
        return text
    head = max(0, limit * 2 // 3)
    tail = max(0, limit - head)
    return f"{text[:head]}\n[... {len(text) - head - tail} characters left out ...]\n{text[len(text) - tail:]}"


def file_list(paths: list[str], budget: int) -> str:
    """File names grouped by folder. The first paths are kept when not all fit."""
    folders: dict[str, list[str]] = {}
    for path in paths:
        folder, _, name = path.rpartition("/")
        budget -= len(name) + 1 + (0 if folder in folders else len(folder) + 3)
        if budget < 0:
            break
        folders.setdefault(folder, []).append(name)
    return "\n".join(f"{folder or '.'}/: {' '.join(sorted(names))}" for folder, names in sorted(folders.items()))


def pick_prompt(issue: str, finder: Finder, paths: list[str], others: list[str], budget: int) -> str:
    """Ask which functions to change, given an outline of the best-matching files.

    The other files are listed by name, because keyword search can miss the
    right one while the model often recognises it.
    """
    listed = file_list(others, budget // 3)
    share = max(300, (budget - len(listed)) // max(1, len(paths)))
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
    more = f"\nOther files in the repository, by folder:\n\n{listed}\n" if listed else ""
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

These files may be related. Each lists some of its classes and functions:

{chr(10).join(outlines)}
{more}
Which functions or classes most likely need to change to fix the issue? Think about where the wrong behaviour is produced, not only where it is noticed.
Prefer the files outlined above, but name another file if it is clearly the right place.
List 1 to 5, most likely first, one per line, in this form and with no other text:
path/to/file.py::Class.method"""


def parse_picks(reply: str, finder: Finder, ranked: list[str], issue: str) -> list[CodeUnit]:
    """Units named in the reply, in order, without repeats.

    A file without a name, or with one that does not exist, stands for that file's best match.
    """
    picks: list[CodeUnit] = []
    for path, name in re.findall(r"([\w./\\-]{1,200}\.py)\b(?:\s*::\s*([\w.]+))?", reply):
        path = path.replace("\\", "/").removeprefix("./")
        if path not in ranked:  # A shortened or lengthened path means the best match with that ending.
            matches = [p for p in ranked if p.endswith("/" + path) or path.endswith("/" + p)]
            if not matches:
                continue
            path = matches[0]
        units = finder.units(path)
        found = [u for u in units if u.name == name] or [u for u in units if u.name.split(".")[-1] == name.split(".")[-1]]
        found = found or finder.rank_units(issue, [path])[:1]
        if found and found[0] not in picks:
            picks.append(found[0])
    return picks


def parse_paths(text: str, known: list[str]) -> list[str]:
    """The ``known`` files that a text names. A shortened path counts when only one file ends with it."""
    found: dict[str, None] = {}
    for name in re.findall(r"[\w./\\-]{1,200}\.py\b", text):
        name = name.replace("\\", "/").removeprefix("./")
        matches = [name] if name in known else [p for p in known if p.endswith("/" + name)]
        if len(matches) == 1:
            found[matches[0]] = None
    return list(found)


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


def failing_test(code: str, output: str, limit: int) -> str:
    """Show a test for the issue to those who write patches. ``limit`` caps the characters of the test and its output."""
    return f"""This test was written from the issue. It fails on the current code, which may show where the bug is:

```python
{clip(code, limit // 2)}
```

{clip(output, limit // 2)}

The test may be wrong. Fix what the issue describes, in general, and not just this test.

"""


def write_prompt(issue: str, context: str, style: str, clue: str = "") -> str:
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

Relevant code:

{context}

{clue}First explain in one or two sentences what causes the bug and what the issue wants to happen instead. Then fix it.
{STYLES[style]}
Cover everything the issue asks for. If it suggests an output, a message or a name, follow that.
If the code to change is in a file that is not shown, answer only with the path of that file. You will then get it.

{_EDIT_FORMAT}"""


FIX_EDIT_CHARS = 5000  # Most that fix_edit_prompt adds to the original prompt.


def fix_edit_prompt(original: str, reply: str, errors: list[str]) -> str:
    return f"""{original}

You answered:

{clip(reply, 2500)}

That could not be applied:

{clip(chr(10).join(errors), 2000)}

Send all the edits again, corrected, in the same format."""


def revise_prompt(issue: str, context: str, clue: str, diff: str, problem: str, limit: int) -> str:
    """Ask for a better patch. ``limit`` caps the characters used by the diff and the problem."""
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

Relevant code, before any change:

{context}

{clue}This patch was tried:

```diff
{clip(diff, limit * 2 // 5)}
```

It is not good enough yet. {clip(problem, limit * 3 // 5)}

First explain in one or two sentences what is still wrong. Then write the complete fix again, as edits to the code before any change.

{_EDIT_FORMAT}"""


def judge_prompt(issue: str, rivals: list[Candidate], budget: int) -> str:
    """Ask for the best of several patches. ``budget`` caps the characters used by all of them."""
    share = budget // len(rivals)
    equal = len({(c.fixes_issue, tuple(c.issue_failures), tuple(c.broken_tests or ())) for c in rivals}) == 1
    patches = "\n\n".join(f"Patch {n}:\n```diff\n{clip(c.diff, share // 2)}\n```" + ("" if equal else f"\n{_test_results(c, share // 4)}")
                          for n, c in enumerate(rivals, 1))
    evidence = ("They do equally well on the tests that could be run." if equal else
                "The test results are clues, not proof. An old test may demand the very behaviour the issue wants changed. "
                "The test written from the issue may demand something the issue does not ask for.")
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

Several patches were written for it. {evidence}

{patches}

Which patch is the best complete fix?
First say in one sentence what the issue asks for: the behaviour, output or message it expects.
Then check each patch against that, in one sentence each. What users see and get counts most: a patch that leaves out something the issue asks for loses to one that does it, even if its code is cleaner. Code design only decides between patches that behave the same. A patch that only hides the problem is worse than one that solves it.
Write the number of the best patch on the last line, in this form:
BEST: 1"""


def _test_results(candidate: Candidate, limit: int) -> str:
    """One patch's test results in words."""
    issue_test = {None: "", True: "It passes the test written from the issue. ", False: "It fails the test written from the issue. "}
    broken = candidate.broken_tests
    old_tests = "" if broken is None else "It breaks no old test." if not broken else f"It breaks {len(broken)} old tests."
    output = f"\n{clip(candidate.feedback, limit)}" if candidate.feedback else ""
    return f"Test results: {issue_test[candidate.fixes_issue]}{old_tests}{output}"


def parse_verdict(reply: str) -> int:
    """The number of the preferred patch, or 0."""
    numbers = re.findall(r"BEST:[\s*]*(\d+)", reply)
    return int(numbers[-1]) if numbers else 0


def reproduce_prompt(issue: str, context: str, test_path: str, example: str) -> str:
    sample = f"\nAn existing test file in the same folder starts like this:\n```python\n{example}\n```\n" if example else ""
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

The code it is probably about:

{context}
{sample}
Write a pytest file, {test_path}, that shows the bug:
- It must fail on the current code because of the bug, and pass once the bug is fixed.
- Trigger the bug the way the issue does. Do not build internal objects by hand if a public function or command does the same.
- Check the behaviour the issue asks for. Do not check internal details of one particular fix. In printed output, check only the part the issue is about.
- If the issue asks for something new, import it inside the test function, so that the file can be loaded before it exists.
- Do not use the internet, sleep, or files outside a temporary folder. Create data in the test itself. Where something real would need the internet, use a small stand-in object or a small server on localhost.
- It must run with the Python and pytest version of this repository, which may be old.
- Keep it to one to three short test functions.

Answer with the complete file in one ```python block and no other code."""


def retry_test_prompt(original: str, code: str, problem: str, limit: int) -> str:
    return f"""{original}

You answered:

```python
{clip(code, limit // 2)}
```

{clip(problem, limit // 2)}

Send the complete corrected file."""


def review_test_prompt(issue: str, context: str, test_path: str, code: str, output: str, limit: int) -> str:
    """Ask whether a test is wrong that no patch passes. ``limit`` caps the characters of the test and its output."""
    return f"""A user reported this issue:

<issue>
{issue}
</issue>

The code it is probably about, before any change:

{context}

This test, {test_path}, was written to show the bug:

```python
{clip(code, limit // 2)}
```

Several patches were written for the issue. Every one of them fails this test, the best one like this:

{clip(output, limit // 2)}

Either the patches are wrong, or the test is. A test is wrong if it uses the code incorrectly, so that no patch could ever pass, or if it demands something the issue does not ask for.

First explain in one or two sentences which it is. If the test is right, write only KEEP after that. If it is wrong, write the complete corrected file in one ```python block. It must still fail on the code before any change, because of the bug."""


def parse_code_block(reply: str) -> str:
    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)```", reply.replace("\r\n", "\n"), re.S)
    return max(blocks, key=len).strip("\n") + "\n" if blocks else ""
