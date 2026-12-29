"""The official SWE-bench score for a finished patch.

Only the scripts call this, after a report is saved. The engine never does, so
hidden test results cannot influence a patch.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

_EXTRA_TIME_S = 1800  # On top of the tests: loading the dataset and downloading the image.


def official_score(instance_id: str, patch: str, dataset: str, folder: str | Path, timeout_s: int = 900) -> dict:
    """Run the harness once. ``infra_failure`` means there is no score, not that the patch is wrong."""
    run_id = f"patchforge-{uuid.uuid4().hex[:12]}"
    work = Path(folder).resolve() / run_id  # The harness writes its logs into the current folder.
    work.mkdir(parents=True)
    predictions = work / "predictions.json"
    row = {"instance_id": instance_id, "model_patch": patch, "model_name_or_path": "patchforge"}
    predictions.write_text(json.dumps([row]), encoding="utf-8", newline="\n")
    dataset = str(Path(dataset).resolve()) if Path(dataset).is_file() else dataset
    command = [
        sys.executable, "-m", "swebench.harness.run_evaluation", "--dataset_name", dataset,
        "-p", str(predictions), "-i", instance_id, "--run_id", run_id, "--max_workers", "1", "--timeout", str(timeout_s),
    ]
    try:
        done = subprocess.run(command, cwd=work, env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout_s + _EXTRA_TIME_S)
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", f"sweb.eval.{instance_id}.{run_id}"], capture_output=True)
        return _no_score("The harness did not finish in time.")
    reports = list(work.glob(f"logs/run_evaluation/{run_id}/*/{instance_id}/report.json"))
    if not reports:
        return _no_score(f"The harness wrote no report: {(done.stderr or done.stdout).strip()[-600:]}")
    return read_report(json.loads(reports[0].read_text("utf-8"))[instance_id])


def read_report(entry: dict) -> dict:
    tests = entry.get("tests_status") or {}

    def count(kind: str) -> dict:
        group = tests.get(kind) or {}
        passed, failed = group.get("success") or [], group.get("failure") or []
        return {"passed": len(passed), "total": len(passed) + len(failed), "failed": failed}

    return {
        "resolved": bool(entry.get("resolved")),
        "patch_applied": bool(entry.get("patch_successfully_applied")),
        "fail_to_pass": count("FAIL_TO_PASS"),
        "pass_to_pass": count("PASS_TO_PASS"),
        "infra_failure": False,
        "error": "",
    }


def _no_score(error: str) -> dict:
    return {**read_report({}), "infra_failure": True, "error": error}
