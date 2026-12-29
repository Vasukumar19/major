"""Load benchmark records and repository history. Used by the scripts, not by the engine."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LITE = "SWE-bench/SWE-bench_Lite"


def saved_rows() -> list[dict]:
    """The benchmark records stored in this repository (9 of the 20 cohort tasks)."""
    files = sorted((ROOT / "experiments/phase_c").glob("*/problem.json"))
    return [json.loads(f.read_text("utf-8")) for f in files]


def dataset_rows(name: str = LITE) -> list[dict]:
    """All records of a Hugging Face dataset, or of a local .jsonl file with the same fields."""
    if Path(name).is_file():
        return [json.loads(line) for line in Path(name).read_text("utf-8").splitlines() if line.strip()]
    from datasets import load_dataset

    return [dict(row) for row in load_dataset(name, split="test")]


def ensure_history(repo: str, cache: Path) -> Path:
    """Bare clone of a GitHub repository with every commit; reused on later runs."""
    dest = cache / (repo.replace("/", "__") + ".git")
    if not (dest / "HEAD").is_file():
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--bare", f"https://github.com/{repo}.git", str(dest)], check=True)
    return dest
