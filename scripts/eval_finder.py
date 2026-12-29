"""Measure how often V3's file finder ranks the right file near the top.

Needs no model and no Docker. "Right" means a source file that the real
upstream fix changed; that answer is used here for scoring only.

    # The benchmark tasks whose issue text is saved in this repository (about a minute):
    python scripts/eval_finder.py --saved

    # All 300 SWE-bench Lite tasks (downloads the dataset and 12 repositories):
    python scripts/eval_finder.py --dataset SWE-bench/SWE-bench_Lite --out results/v3_finder.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from patchforge.v3.finder import Finder  # noqa: E402
from patchforge.v3.snapshot import RepoSnapshot, is_source_file  # noqa: E402
from patchforge.v3.tasks import dataset_rows, ensure_history, saved_rows  # noqa: E402

CUTOFFS = (1, 3, 5, 10)


def with_answers(rows: list[dict]) -> list[dict]:
    """Add the files changed by the real fix, from the record or from the saved list."""
    saved = json.loads((ROOT / "experiments/v3_finder/upstream_files.json").read_text("utf-8"))["files"]
    tasks = []
    for row in rows:
        answer = saved.get(row["instance_id"], [])
        if row.get("patch"):
            changed = re.findall(r"^diff --git a/(\S+) b/", row["patch"], re.M)
            answer = [p for p in changed if is_source_file(p)] or changed
        if answer:
            keep = {k: row[k] for k in ("instance_id", "repo", "base_commit", "problem_statement")}
            tasks.append({**keep, "answer": answer})
    return tasks


def evaluate(job: tuple[dict, str]) -> dict:
    task, repo = job
    ranked = [r.path for r in Finder(RepoSnapshot.from_git(repo, task["base_commit"])).rank_files(task["problem_statement"])]
    ranks = [ranked.index(p) + 1 for p in task["answer"] if p in ranked]
    return {"instance_id": task["instance_id"], "rank": min(ranks, default=None),
            "files": len(ranked), "answer": task["answer"], "top": ranked[:5]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--saved", action="store_true", help="use the issue texts saved in experiments/phase_c")
    source.add_argument("--dataset", help="Hugging Face dataset name, or a local .jsonl file with the same fields")
    parser.add_argument("--limit", type=int, default=0, help="only the first N tasks")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--cache", type=Path, default=ROOT / "repos" / "history")
    parser.add_argument("--out", type=Path, help="write per-task results as JSON")
    args = parser.parse_args(argv)

    tasks = with_answers(saved_rows() if args.saved else dataset_rows(args.dataset))
    tasks = tasks[: args.limit] if args.limit else tasks
    if not tasks:
        parser.error("no tasks found")
    repos = {name: ensure_history(name, args.cache) for name in sorted({t["repo"] for t in tasks})}
    with ProcessPoolExecutor(args.workers) as pool:
        rows = list(pool.map(evaluate, [(t, str(repos[t["repo"]])) for t in tasks]))

    for row in rows:
        print(f"{row['instance_id']:36} rank {row['rank'] or '-':>4} of {row['files']:<5} {row['answer'][0]}")
    summary = {f"top_{k}": sum(1 for r in rows if r["rank"] and r["rank"] <= k) for k in CUTOFFS}
    print(f"\nRight file found, out of {len(rows)} tasks:")
    for key, hits in summary.items():
        print(f"  {key.replace('_', ' '):7} {hits:4}  ({hits / len(rows):.0%})")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"tasks": len(rows), "summary": summary, "rows": rows}, indent=2), "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
