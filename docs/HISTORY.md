# Project history

This page is based on the code and the saved results in `legacy/`, not on the
older documents there. Several of those documents claim more than the code does.

## Results of the old engines

Counted from the result files, 20 tasks each:

| Saved run | Solved | Tasks |
|---|---|---|
| `v05_baseline` (7B model) | 2 | flask-4045, requests-863 |
| `v05_14b` (14B model) | **4** | flask-4045, requests-2674, requests-3362, pytest-7373 |
| `v17_orchestrator` | 3 | flask-4992, requests-2148, requests-2674 |
| `v18_orchestrator` | 1 | flask-4992 |
| `v19_orchestrator` | 1 | flask-4992 |

Three things to know before quoting these numbers:

- **flask-4992 does not count.** The rule for its fix is written into the engine:
  `legacy/patchforge/diagnosis/contract.py:299` and `contract_gate.py:167`. Without
  it, V1.8 and V1.9 solved nothing.
- **All of them used information that is not allowed.** They read `hints_text`,
  and failed official tests were fed back into the next attempt. The SWE-bench
  leaderboard forbids both.
- **More machinery did not help.** The simple engine with the 14B model solved 4.
  Later versions added many analysis steps and solved 3, 1 and 1.

V1.2 and V1.4 appear in the old documents, but no result files carry those names.

## What was wrong in the code

Every file was read in December 2026. These points were confirmed by running the
code or by checking the exact lines:

| Problem | Where in `legacy/patchforge/` |
|---|---|
| Fixes or hints for particular benchmark tasks in the general engine | `diagnosis/contract.py`, `diagnosis/contract_gate.py`, `verification/analyzer.py` |
| Deletes uncommitted work in the target repository (`git checkout`, `git clean -fd`) | `pipeline/v1_orchestrator.py`, `pipeline/graph_engine.py`, `pipeline/baseline.py` |
| "File named in the issue" bonus can never apply: the dot in `.py` is lost first | `retrieval/hybrid.py` |
| Caller bonus can never apply: a name is compared with graph objects | `repair/ranking.py` |
| Memory of past repairs is never saved: wrong parameter name, error hidden | `memory/store.py` |
| Without tests, any patch that applies is reported as solved | `pipeline/baseline.py`, `agent/controller.py` |
| Marking the solved V2 patch as final always raises an error | `v2/candidates.py`, `v2/runner.py` |
| An edit that matches two places silently changes the first one | `repair/generator.py` |
| Files in the wrong place: the final V1.9 patch touched the right file in 3 of 20 tasks | whole localisation step |

The old tests did not catch these: 369 pass, and 4 fail because they need
downloads that are not in the repository.

## Running the old engines

They still work from their own folder and need Ollama:

```bash
cd legacy
```

```bash
pip install -r requirements.txt
```

```bash
python -m pytest tests -q
```

Do not point them at a checkout with uncommitted changes.
