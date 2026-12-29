"""Run PatchForge V3: find, write, check, choose.

    # One benchmark task with a free hosted model (needs OPENROUTER_API_KEY and Docker):
    python scripts/run_v3.py --model openrouter:MODEL:free --instance psf__requests-2148

    # Several free models, so that one busy service does not stop the run:
    python scripts/run_v3.py --model openrouter:MODEL_A:free openrouter:MODEL_B:free --instance psf__requests-2148

    # The frozen 20-task cohort, then the official score for each final patch.
    # If a daily limit stops it, run the same command again to continue:
    python scripts/run_v3.py --model ollama:qwen2.5-coder:14b --cohort --score --resume

    # Any Python project of your own; its tests run directly on this computer:
    python scripts/run_v3.py --model gemini:MODEL --repo ../my_project --issue bug.txt --run-tests-here
"""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from patchforge.v3.checks import DockerTestRunner, LocalTestRunner, TestRunner  # noqa: E402
from patchforge.v3.models import build_models, default_limits  # noqa: E402
from patchforge.v3.runner import RepairTask, V3Config, V3Report, V3Runner  # noqa: E402
from patchforge.v3.snapshot import RepoSnapshot  # noqa: E402
from patchforge.v3.tasks import LITE, dataset_rows, ensure_history, saved_rows  # noqa: E402

COHORT = ROOT / "experiments/cohort_20.txt"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", nargs="+", required=True, metavar="SERVICE:MODEL",
                        help="e.g. ollama:qwen2.5-coder:14b; several models share the work and cover for each other")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--instance", nargs="+", help="SWE-bench task ids")
    what.add_argument("--cohort", action="store_true", help="the frozen 20 tasks")
    what.add_argument("--repo", type=Path, help="your own project folder (use with --issue)")
    parser.add_argument("--issue", type=Path, help="text file describing the bug, for --repo")
    parser.add_argument("--run-tests-here", action="store_true",
                        help="with --repo: run its tests, and tests the model writes, on this computer without isolation")
    parser.add_argument("--no-tests", action="store_true", help="do not run any tests (no Docker needed)")
    parser.add_argument("--score", action="store_true", help="run the official harness once on each final patch")
    parser.add_argument("--candidates", type=int, default=V3Config.candidates)
    parser.add_argument("--num-ctx", type=int, help="context size in tokens (default: 8192 for ollama, else 32768)")
    parser.add_argument("--max-tokens", type=int, help="longest answer in tokens (default: 2048 for ollama, else 8192)")
    parser.add_argument("--resume", action="store_true",
                        help="keep finished reports in --out made with the same model and settings")
    parser.add_argument("--dataset", default=LITE, help="Hugging Face name or local .jsonl file")
    parser.add_argument("--out", type=Path, default=ROOT / "results/v3")
    args = parser.parse_args(argv)
    if args.candidates < 1:
        parser.error("--candidates must be at least 1")
    if args.repo and not args.issue:
        parser.error("--repo needs --issue")
    if args.repo and args.score:
        parser.error("--score only works for benchmark tasks")

    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("patchforge.v3").setLevel(logging.INFO)
    num_ctx, max_tokens = default_limits(args.model)
    config = V3Config(candidates=args.candidates, num_ctx=args.num_ctx or num_ctx, max_tokens=args.max_tokens or max_tokens)
    if config.num_ctx < 2 * config.max_tokens:
        parser.error(f"--num-ctx must be at least twice --max-tokens ({config.max_tokens})")
    models = build_models(args.model, config.num_ctx)
    model_name = " + ".join(args.model)

    if args.repo:
        tests = LocalTestRunner(args.repo, allow_host_execution=True) if args.run_tests_here and not args.no_tests else None
        task = RepairTask(args.repo.resolve().name, args.issue.read_text("utf-8"))
        report = V3Runner(models, model_name, tests, config).run(task, RepoSnapshot.from_dir(args.repo))
        _show(report, report.save(args.out))
        return 0 if report.patch else 1

    wanted = COHORT.read_text("utf-8").split() if args.cohort else args.instance
    rows = _rows(wanted, args.dataset)
    reports = []
    for instance_id in wanted:
        report = V3Report.load(args.out, instance_id) if args.resume else None
        if report is None or not (report.complete and report.model == model_name and report.config == asdict(config)):
            task = RepairTask.from_row(rows[instance_id])
            image_tests: TestRunner | None = None if args.no_tests else DockerTestRunner(DockerTestRunner.image_for(instance_id))
            snapshot = RepoSnapshot.from_git(ensure_history(task.repo, ROOT / "repos/history"), task.base_commit)
            report = V3Runner(models, model_name, image_tests, config).run(task, snapshot)
        path = report.save(args.out)  # Saved before scoring: the patch can no longer change.
        if args.score and report.patch and (report.official or {"infra_failure": True})["infra_failure"]:
            report.official = _official_score(report, args.dataset)
            report.save(args.out)
        _show(report, path)
        reports.append(report)
    if args.score:
        solved = sum(1 for r in reports if (r.official or {}).get("resolved"))
        unscored = sum(1 for r in reports if (r.official or {}).get("infra_failure"))
        print(f"\nOfficially solved: {solved} of {len(reports)}")
        if unscored:
            print(f"Not scored because the harness itself failed: {unscored}. Fix that before using the number above.")
    return 0 if all(r.patch for r in reports) else 1


def _rows(wanted: list[str], dataset: str) -> dict[str, dict]:
    """Benchmark records by id, from this repository when it has them all."""
    rows = {r["instance_id"]: r for r in saved_rows()}
    if dataset != LITE or not set(wanted) <= set(rows):
        rows = {r["instance_id"]: r for r in dataset_rows(dataset)}
    if missing := sorted(set(wanted) - set(rows)):
        raise SystemExit(f"Not in {dataset}: {', '.join(missing)}")
    return rows


def _official_score(report: V3Report, dataset: str) -> dict:
    from patchforge.core.config import PatchForgeConfig
    from patchforge.integrations.swebench import SWEBenchAdapter
    from patchforge.verification.tester import Tester

    tester = Tester(SWEBenchAdapter(PatchForgeConfig(dataset_name=dataset)), "patchforge-v3")
    result = tester.run(report.instance_id, patch_text=report.patch, timeout=900).to_dict()
    return {k: result[k] for k in ("resolved", "patch_applied", "fail_to_pass", "pass_to_pass", "infra_failure", "error")}


def _show(report: V3Report, path: Path) -> None:
    print(f"\n{report.instance_id}")
    print(f"  files found   {', '.join(report.ranked_files[:3]) or '-'}")
    print(f"  model picked  {', '.join(report.picked[:3]) or '-'}")
    for c in report.candidates:
        broken = "not tested" if c["broken_tests"] is None else f"breaks {len(c['broken_tests'])}"
        issue = {None: "-", True: "passes", False: "fails"}[c["fixes_issue"]]
        state = f"{broken}, issue test {issue}, votes {c['votes']}" if c["diff"] else "no usable patch"
        print(f"  candidate {c['index']}   {c['style']:9} {state}")
    print(f"  chosen        {report.chosen if report.patch else 'none'} ({report.confidence}): {report.reason}")
    for note in report.notes:
        print(f"  note          {note}")
    if official := report.official:
        if official["infra_failure"]:
            print(f"  official      NOT SCORED, the harness failed: {official['error'].strip().splitlines()[-1][:200]}")
        else:
            f2p, p2p = official["fail_to_pass"], official["pass_to_pass"]
            print(f"  official      {'SOLVED' if official['resolved'] else 'not solved'}, target tests "
                  f"{f2p['passed']}/{f2p['total']}, other tests {p2p['passed']}/{p2p['total']}")
    print(f"  {report.model_calls} model calls, {report.seconds:.0f}s, saved to {path}")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Error: {exc}") from exc
