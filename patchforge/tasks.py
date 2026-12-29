"""Load benchmark records and repository history. Used by the scripts, not by the engine."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

DATA = Path(__file__).resolve().parents[1] / "data"
LITE = "SWE-bench/SWE-bench_Lite"


def cohort() -> list[str]:
    """The frozen 20 benchmark tasks used to compare versions."""
    return (DATA / "cohort_20.txt").read_text("utf-8").split()


def saved_rows() -> list[dict]:
    """Issue texts stored in this repository: 17 tasks, 9 of them in the cohort. No answers."""
    return dataset_rows(DATA / "saved_tasks.jsonl")


def dataset_rows(name: str | Path = LITE) -> list[dict]:
    """All records of a Hugging Face dataset, or of a local .jsonl file with the same fields."""
    if Path(name).is_file():
        return [json.loads(line) for line in Path(name).read_text("utf-8").splitlines() if line.strip()]
    from datasets import load_dataset

    return [dict(row) for row in load_dataset(str(name), split="test")]


def ensure_history(repo: str, cache: Path) -> Path:
    """Bare clone of a GitHub repository with every commit; reused on later runs."""
    dest = cache / (repo.replace("/", "__") + ".git")
    if not (dest / "HEAD").is_file():
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", f"https://github.com/{repo}.git", str(dest)], check=True)
    return dest
