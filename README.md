# PatchForge AI

PatchForge reads a bug report, finds the code behind it in a Python project,
writes several possible fixes, tests each one, and hands you the best.

It works with free hosted models, so you do not need a GPU or a local model.

## Status

The engine is new. It is tested, and it has been run with real models on a real
SWE-bench task (see [Results](#results)), but it has **not** been run on the full
20-task cohort yet. There is no solve rate to quote until that is done.

## Try it

You need Python 3.10+, Git, and Docker for running tests.

```bash
pip install -r requirements.txt
```

```bash
cp .env.example .env
```

Put a free key in `.env` (from [OpenRouter](https://openrouter.ai/keys) or
[Google AI Studio](https://aistudio.google.com/apikey)), then fix one benchmark task:

```bash
python scripts/run.py --model openrouter:MODEL:free --instance psf__requests-2148
```

Or fix a bug in your own project. `--run-tests-here` runs its tests, and a test
the model writes, directly on your computer, so use it only for code you trust:

```bash
python scripts/run.py --model openrouter:MODEL:free --repo ../my_project --issue bug.txt --run-tests-here
```

- Replace `MODEL` with a name from [openrouter.ai/models](https://openrouter.ai/models). Free models are often busy; give two or three names after `--model` and they cover for each other.
- `--no-tests` works without Docker, but the choice between patches is then much weaker.
- The patch and everything that led to it are saved in `results/`.

## How it works

| Step | What happens |
|---|---|
| **Find** | Keyword search ranks the files; the model picks the functions to change |
| **Prepare** | Existing tests run on the original code, and the model writes a test that shows the bug |
| **Write** | Five patches, with different goals and different files in view |
| **Check** | Each patch runs against the tests in its own container without network |
| **Improve** | If the best patch still fails, the model sees the test output and tries again |
| **Choose** | Fewest broken tests, then passes the bug test, then most agreement, then smallest |

The engine only ever receives the issue text and the code. Benchmark hints,
official tests and official results never reach it. More in [docs/DESIGN.md](docs/DESIGN.md).

## Results

No real result has been recorded yet.

The older engines (V1 and V2) are kept in [`legacy/`](legacy/) for comparison.
Their best saved result is 4 of 20, with help the benchmark does not allow. The
last version solved 1 of 20, and the answer to that one was written into its code.
[docs/HISTORY.md](docs/HISTORY.md) has the details.

## What is where

| Folder | Contents |
|---|---|
| `patchforge/` | The engine, about 1,600 lines |
| `scripts/` | `run.py` fixes bugs, `eval_finder.py` measures the file search |
| `data/` | The 20 task names and 17 saved issue texts |
| `tests/` | Tests of the engine; no model or Docker needed |
| `docs/` | Design and project history |
| `legacy/` | V1 and V2 with their own tests, documents and saved results |

Run the tests with:

```bash
python -m pytest tests -q
```

## Licence

Apache 2.0, see [LICENSE](LICENSE).
