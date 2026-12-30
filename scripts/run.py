"""Run PatchForge: find, write, check, choose.

    # One benchmark task with a free hosted model (needs OPENROUTER_API_KEY and Docker):
    python scripts/run.py --model openrouter:MODEL:free --instance psf__requests-2148

    # Several free models, so that one busy service does not stop the run:
    python scripts/run.py --model openrouter:MODEL_A:free openrouter:MODEL_B:free --instance psf__requests-2148

    # The frozen 20-task cohort, then the official score for each final patch.
    # If a daily limit stops it, run the same command again to continue:
    python scripts/run.py --model ollama:qwen2.5-coder:14b --cohort --score --resume

    # Any Python project of your own; its tests run directly on this computer:
    python scripts/run.py --model gemini:MODEL --repo ../my_project --issue bug.txt --run-tests-here
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from patchforge.answers import SavedAnswers  # noqa: E402
from patchforge.checks import CheckError, DockerTestRunner, LocalTestRunner  # noqa: E402
from patchforge.models import build_models, default_limits  # noqa: E402
from patchforge.runner import Config, RepairTask, Report, Runner  # noqa: E402
from patchforge.score import official_score  # noqa: E402
from patchforge.snapshot import RepoSnapshot  # noqa: E402
from patchforge.tasks import LITE, cohort, dataset_rows, ensure_history, saved_rows  # noqa: E402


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
    parser.add_argument("--remove-images", action="store_true",
                        help="delete each task's Docker image afterwards (about 2.5 GB each) if this run downloaded it")
    parser.add_argument("--at-once", type=int, default=1, metavar="TASKS",
                        help="work on several tasks at the same time (default: 1; useful when hosted models answer slowly)")
    parser.add_argument("--candidates", type=int, default=Config.candidates)
    parser.add_argument("--num-ctx", type=int, help="context size in tokens (default: 8192 for ollama, else 65536)")
    parser.add_argument("--max-tokens", type=int, help="longest answer in tokens (default: 2048 for ollama, else 16384)")
    parser.add_argument("--resume", action="store_true",
                        help="keep finished reports and model answers in --out made with the same models and settings")
    parser.add_argument("--dataset", default=LITE, help="Hugging Face name or local .jsonl file")
    parser.add_argument("--out", type=Path, default=ROOT / "results")
    args = parser.parse_args(argv)
    if min(args.candidates, args.at_once) < 1:
        parser.error("--candidates and --at-once must be at least 1")
    if args.repo and not args.issue:
        parser.error("--repo needs --issue")
    if args.repo and args.score:
        parser.error("--score only works for benchmark tasks")

    load_dotenv()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")  # Not every Windows console can show every letter.
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("patchforge").setLevel(logging.INFO)
    num_ctx, max_tokens = default_limits(args.model)
    config = Config(candidates=args.candidates, num_ctx=args.num_ctx or num_ctx, max_tokens=args.max_tokens or max_tokens)
    if config.num_ctx >= 32768:  # Room for more files. Beyond 15 a small Gemini model picked no better.
        config = replace(config, files_considered=15)
    if config.num_ctx < 2 * config.max_tokens:
        parser.error(f"--num-ctx must be at least twice --max-tokens ({config.max_tokens})")
    models = build_models(args.model, config.num_ctx)
    model_name = " + ".join(args.model)
    if args.resume:
        models = SavedAnswers(models, model_name, args.out / "answers")

    if args.repo:
        tests = LocalTestRunner(args.repo, allow_host_execution=True) if args.run_tests_here and not args.no_tests else None
        task = RepairTask(f"{args.repo.resolve().name}-{args.issue.stem}", _read_issue(args.issue))
        report = Runner(models, model_name, tests, config).run(task, RepoSnapshot.from_dir(args.repo))
        path = report.save(args.out)
        _show(report, path)
        if report.patch:
            patch = path.with_suffix(".patch").resolve()
            patch.write_bytes(report.patch.encode("utf-8", "surrogateescape"))
            print(f'\n{report.patch}\nYour files were not changed. To use this patch:\n\n  cd "{args.repo}"\n  {_apply_command(args.repo, patch)}')
        return 0 if report.patch else 1

    wanted = cohort() if args.cohort else args.instance
    rows = _rows(wanted, args.dataset)
    engine = _engine_version()
    one_clone = threading.Lock()

    def work(instance_id: str) -> Report:
        docker = DockerTestRunner(DockerTestRunner.image_for(instance_id))
        remove = args.remove_images and not docker.has_image()
        report = Report.load(args.out, instance_id) if args.resume else None
        if report is None or not (report.complete and report.model == model_name and report.config == asdict(config)):
            if not args.no_tests:
                docker.prepare()  # Before any question: without tests the answers would be wasted.
            task = RepairTask.from_row(rows[instance_id])
            with one_clone:
                history = ensure_history(task.repo, ROOT / "repos/history")
            snapshot = RepoSnapshot.from_git(history, task.base_commit)
            report = Runner(models, model_name, None if args.no_tests else docker, config).run(task, snapshot)
            report.engine = engine
        report.save(args.out)  # Saved before scoring: the patch can no longer change.
        # Only a finished run is scored: one that is repeated later must not get a second chance.
        if args.score and report.complete and report.patch and (report.official or {"infra_failure": True})["infra_failure"]:
            report.official = official_score(instance_id, report.patch, args.dataset, args.out / "harness")
            report.save(args.out)
        if remove:
            docker.remove_image()
        return report

    reports: dict[str, Report] = {}
    failed = 0
    summary = args.out / "summary.md"
    with ThreadPoolExecutor(args.at_once) as pool:
        jobs = {pool.submit(work, i): i for i in wanted}
        for job in as_completed(jobs):
            try:
                report = reports[jobs[job]] = job.result()
            except Exception as exc:  # Whatever it was, the other tasks go on.
                failed += 1
                print(f"\n{jobs[job]}\n  could not be run: {type(exc).__name__}: {exc}")
                continue
            _show(report, args.out / f"{report.instance_id}.json")
            summary.write_text(_summary([reports[i] for i in wanted if i in reports], len(wanted), args.score), encoding="utf-8")
    if reports:
        print(f"\n{summary.read_text('utf-8')}\nSaved to {summary}")
    return 0 if not failed and all(r.complete and r.patch for r in reports.values()) else 1


def _apply_command(repo: Path, patch: Path) -> str:
    """In a part of a larger Git repository, git would silently skip the patch without the name of that part."""
    part = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-prefix"], capture_output=True, text=True).stdout.strip()
    return f'git apply --directory="{part}" "{patch}"' if part else f'git apply "{patch}"'


def _read_issue(path: Path) -> str:
    """The bug report. Windows PowerShell 5 writes UTF-16, and some editors put an invisible mark at the start."""
    data = path.read_bytes()
    try:
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8 text. Open it in an editor and save it with the encoding UTF-8.") from None
    if not text.strip():
        raise ValueError(f"{path} is empty. Describe the bug in it.")
    return text.replace("\r\n", "\n")


def _rows(wanted: list[str], dataset: str) -> dict[str, dict]:
    """Benchmark records by id, from this repository when it has them all."""
    rows = {r["instance_id"]: r for r in saved_rows()}
    if dataset != LITE or not set(wanted) <= set(rows):
        rows = {r["instance_id"]: r for r in dataset_rows(dataset)}
    if missing := sorted(set(wanted) - set(rows)):
        raise SystemExit(f"Not in {dataset}: {', '.join(missing)}")
    return rows


def _engine_version() -> str:
    """The last commit that changed the engine, with a mark if files were changed since.

    Commits of results or documents in the middle of a long run do not change it.
    """
    def git(*command: str) -> str:
        code = ["--", "patchforge", "scripts"]
        return subprocess.run(["git", "-C", str(ROOT), *command, *code], capture_output=True, text=True).stdout.strip()

    return git("log", "-1", "--format=%h") + (" with changes" if git("status", "--porcelain") else "")


def _outcome(report: Report) -> str:
    if not report.complete:
        return "unfinished"
    if not report.patch:
        return "no patch"
    if report.official is None:
        return "not scored"
    if report.official["infra_failure"]:
        return "cannot be scored here"
    return "solved" if report.official["resolved"] else "not solved"


def _summary(reports: list[Report], planned: int, scored: bool) -> str:
    """The results so far as a table, ready for a report."""
    lines = [f"Models: {reports[0].model}", "", f"Engine version: {', '.join(sorted({r.engine or 'unknown' for r in reports}))}", "",
             "| Task | Result | Target tests | Other tests | Confidence | Model calls | Minutes |",
             "|---|---|---|---|---|---|---|"]
    for r in reports:
        groups = [r.official[k] if r.official else None for k in ("fail_to_pass", "pass_to_pass")]
        target, other = (f"{g['passed']}/{g['total']}" if g else "-" for g in groups)
        lines.append(f"| {r.instance_id} | {_outcome(r)} | {target} | {other} | {r.confidence} | {r.model_calls} | {r.seconds / 60:.0f} |")
    outcomes = [_outcome(r) for r in reports]
    if scored:
        lines += ["", f"Officially solved: {outcomes.count('solved')} of {len(reports)}"]
        if unknown := outcomes.count("unfinished") + outcomes.count("cannot be scored here"):
            lines.append(f"Without a result yet: {unknown}. Run the same command again with --resume.")
    if len(reports) < planned:
        lines.append(f"Tasks still to run: {planned - len(reports)}")
    return "\n".join(lines) + "\n"


def _show(report: Report, path: Path) -> None:
    print(f"\n{report.instance_id}")
    print(f"  files found   {', '.join(report.ranked_files[:3]) or '-'}")
    print(f"  model picked  {', '.join(report.picked[:3]) or '-'}")
    for c in report.candidates:
        broken = "not tested" if c["broken_tests"] is None else f"breaks {len(c['broken_tests'])}"
        issue = {None: "-", True: "passes", False: "fails"}[c["fixes_issue"]]
        state = f"{broken}, issue test {issue}, votes {c['votes']}" if c["diff"] else "no usable patch"
        print(f"  candidate {c['index'] + 1}   {c['style']:9} {state}")
    print(f"  chosen        {report.chosen + 1 if report.patch else 'none'} ({report.confidence}): {report.reason}")
    for note in report.notes:
        print(f"  note          {note}")
    if official := report.official:
        if official["infra_failure"]:
            print(f"  official      NOT SCORED: {official['error'].strip().splitlines()[-1][:300]}")
        else:
            f2p, p2p = official["fail_to_pass"], official["pass_to_pass"]
            print(f"  official      {'SOLVED' if official['resolved'] else 'not solved'}, target tests "
                  f"{f2p['passed']}/{f2p['total']}, other tests {p2p['passed']}/{p2p['total']}")
    print(f"  {report.model_calls} model calls, {report.seconds:.0f}s, saved to {path}")


def _stop(*_) -> None:
    """Ctrl+C. Without this the program would first finish everything it has started."""
    print("\nStopped. If this run had --resume, the same command goes on from here.", flush=True)
    os._exit(130)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _stop)
    try:
        raise SystemExit(main())
    except (OSError, ValueError, CheckError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Error: {exc}") from exc
