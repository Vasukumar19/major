"""Measure how often the file search ranks the right file near the top.

Needs no model and no Docker. "Right" means a source file that the real
upstream fix changed; that answer is used here for scoring only.

    # SWE-bench Lite (downloads the dataset and 10 repositories the first time):
    python scripts/eval_finder.py --dataset SWE-bench/SWE-bench_Lite --out results/finder.json

    # Quick test that the script works, on the 17 tasks saved in this repository (5 repositories):
    python scripts/eval_finder.py --saved

A dataset run leaves out the 20 cohort tasks (data/cohort_20.txt) and splits the
others into two halves by a checksum of the task name. The weights in
patchforge/finder.py were chosen on the choosing half, so only the confirming
half shows how well the search does on new tasks.

Do not judge the search by --saved: 17 tasks are too few, and nine of them
belong to the cohort.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from patchforge.finder import Finder  # noqa: E402
from patchforge.snapshot import RepoSnapshot, is_source_file  # noqa: E402
from patchforge.tasks import DATA, cohort, dataset_rows, ensure_history, saved_rows  # noqa: E402

CUTOFFS = (1, 3, 5, 8, 12)
HALVES = ("choosing", "confirming")


def group_of(instance_id: str) -> str:
    """Cohort, or the half a task belongs to. It never changes, whatever the dataset or its order."""
    return "cohort" if instance_id in cohort() else HALVES[zlib.crc32(instance_id.encode()) % 2]


def with_answers(rows: list[dict]) -> list[dict]:
    """Add the group, and the files changed by the real fix, from the record or from the saved list."""
    saved = json.loads((DATA / "upstream_files.json").read_text("utf-8"))["files"]
    tasks = []
    for row in rows:
        answer = saved.get(row["instance_id"], [])
        if row.get("patch"):
            changed = re.findall(r"^diff --git a/(\S+) b/", row["patch"], re.M)
            answer = [p for p in changed if is_source_file(p)] or changed
        if answer:
            keep = {k: row[k] for k in ("instance_id", "repo", "base_commit", "problem_statement")}
            tasks.append({**keep, "group": group_of(row["instance_id"]), "answer": answer})
    return tasks


def evaluate(job: tuple[dict, str]) -> dict:
    task, repo = job
    ranked = [r.path for r in Finder(RepoSnapshot.from_git(repo, task["base_commit"])).rank_files(task["problem_statement"])]
    ranks = [ranked.index(p) + 1 for p in task["answer"] if p in ranked]
    return {"instance_id": task["instance_id"], "group": task["group"], "rank": min(ranks, default=None),
            "files": len(ranked), "answer": task["answer"], "top": ranked[:5]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--saved", action="store_true", help="quick test on the issue texts saved in data/saved_tasks.jsonl")
    source.add_argument("--dataset", help="Hugging Face dataset name, or a local .jsonl file with the same fields")
    parser.add_argument("--limit", type=int, default=0, help="only the first N tasks")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--cache", type=Path, default=ROOT / "repos" / "history")
    parser.add_argument("--out", type=Path, help="write per-task results as JSON")
    args = parser.parse_args(argv)

    found = with_answers(saved_rows() if args.saved else dataset_rows(args.dataset))
    tasks = found if args.saved else [t for t in found if t["group"] != "cohort"]
    left_out = len(found) - len(tasks)
    tasks = tasks[: args.limit] if args.limit else tasks
    if not tasks:
        parser.error("no tasks found outside the cohort")
    repos = {name: ensure_history(name, args.cache) for name in sorted({t["repo"] for t in tasks})}
    with ProcessPoolExecutor(args.workers) as pool:
        rows = list(pool.map(evaluate, [(t, str(repos[t["repo"]])) for t in tasks]))

    for row in rows:
        print(f"{row['instance_id']:36} rank {row['rank'] or '-':>4} of {row['files']:<5} {row['answer'][0]}")
    parts = {"saved": rows} if args.saved else {half: [r for r in rows if r["group"] == half] for half in HALVES}
    summary = {}
    print(f"\n{'Right file in the top':24}" + "".join(f"{k:>8}" for k in CUTOFFS))
    for name, part in parts.items():
        if part:
            hits = [sum(1 for r in part if r["rank"] and r["rank"] <= k) for k in CUTOFFS]
            print(f"{f'{name} ({len(part)} tasks)':24}" + "".join(f"{h / len(part):>8.1%}" for h in hits))
            summary[name] = {"tasks": len(part), **{f"top_{k}": h for k, h in zip(CUTOFFS, hits)}}
    if left_out:
        print(f"The {left_out} cohort tasks were left out: they are only measured in the final run.")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"tasks": len(rows), "summary": summary, "rows": rows}, indent=2), "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
