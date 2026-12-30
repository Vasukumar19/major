# PatchForge AI

PatchForge reads a bug report, finds the code behind it in a Python project,
writes several possible fixes, tests each one, and hands you the best.

It works with free hosted models, so you do not need a GPU or a local model.

## Status

The engine is new. In a [rehearsal](docs/DESIGN.md#rehearsal-on-other-bugs) on 24
bugs from SWE-bench, it solved 11 with the two smallest free Gemini models. It was
still being changed at that time, so this is no solve rate to quote.

The real test is a fixed list of 20 other tasks. It has **not** been run yet. Its
[rules](docs/runs/cohort/README.md) were written down in advance, and the result will
be published here, whatever it is.

## Try it

You need Python 3.10+, Git, and Docker for running tests.

```bash
python3 -m venv .venv
```

```bash
source .venv/bin/activate
```

(On Windows: `.venv\Scripts\activate`.)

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
the model writes, directly on your computer, so use it only for code you trust.
First install your project's own requirements in the same environment:

```bash
python scripts/run.py --model openrouter:MODEL:free --repo ../my_project --issue bug.txt --run-tests-here
```

- Replace `MODEL` with a name from [openrouter.ai/models](https://openrouter.ai/models). Free models are often busy; give two or three names after `--model` and they cover for each other.
- With a Google key, the name is `gemini:MODEL`, for example `gemini:gemini-3.5-flash-lite`. Models from both services can share a run.
- `--cohort --score --resume` runs all 20 benchmark tasks, grades them with the official tests and writes a table to `results/summary.md`. When the free limit is reached, run the same command again the next day: it goes on where it stopped.
- `--at-once 3` works on three tasks side by side, which saves time when hosted models answer slowly.
- `--no-tests` works without Docker, but the choice between patches is then much weaker.
- The patch and everything that led to it are saved in `results/`. For your own project, the patch is also shown, with the command that applies it. Your files are never changed.

## How it works

| Step | What happens |
|---|---|
| **Find** | Words, names and file paths in the issue point to the likely files; the model picks the functions to change |
| **Prepare** | Existing tests run on the original code, and the model writes a test that shows the bug |
| **Write** | Five patches at the same time, from different models, with different goals and files in view. Three of the writers also see how the bug test fails |
| **Check** | Each patch runs against the tests in its own container without network |
| **Review** | If every patch fails the bug test, the model checks whether the test itself is wrong, and corrects it |
| **Improve** | If the best patch still fails, the model sees the test output and tries again |
| **Choose** | Fewest broken tests, then passes the bug test. If tests cannot tell which patch is best, a model compares them |

The engine only ever receives the issue text and the code. Benchmark hints,
official tests and official results never reach it. More in [docs/DESIGN.md](docs/DESIGN.md).

## Results

| Task | Result | Model | Calls | Time |
|---|---|---|---|---|
| psf__requests-2148 | **Fixed** | Particle-1 (free) | 8 | 17 min, mostly waiting for busy models |
| pytest-dev__pytest-5692 | Not fixed: 1 of 2 target tests pass | Particle-1 and Flint 1.1 (free) | 7 | 25 min, 16 of them lost on a model that gave no answer |

Both patches were graded afterwards with the official tests, in the official
Docker images. Neither broke another test. The full reports are in
[docs/runs/](docs/runs/). An early version of the engine wrote them. They do not contain the official result.

- **requests-2148:** the official test for this bug fails before the patch and passes after it. The benchmark lists nine more target tests for this task, but they need the internet and could not be run. An earlier version with a weaker model (Flint 1.1) did not fix this task.
- **pytest-5692:** the chosen patch writes the time exactly like the example in the issue (`2019-04-22T10:32:27`), but the official test also wants fractions of a second. Another of the five patches has them and passes every official test. The issue does not say which is right, so the engine could not know.

Two tasks show that the engine works, not how often.

The older engines (V1 and V2) are kept in [`legacy/`](legacy/) for comparison.
Their best saved result is 4 of 20, with help the benchmark does not allow. The
last version solved 1 of 20, and the answer to that one was written into its code.
[docs/HISTORY.md](docs/HISTORY.md) has the details.

## What is where

| Folder | Contents |
|---|---|
| `patchforge/` | The engine, about 2,300 lines (the old engines have 23,700) |
| `scripts/` | `run.py` fixes bugs, `eval_finder.py` measures the file search, `offline_scoring/` makes official scoring fair on a computer without internet |
| `data/` | The names of the 20 tasks and of the 24 rehearsal bugs, and 17 saved issue texts |
| `tests/` | Tests of the engine; no model or Docker needed |
| `docs/` | Design, project history and reports of real runs |
| `legacy/` | V1 and V2 with their own tests, documents and saved results |

Run the tests with:

```bash
python -m pytest tests -q
```

## Licence

Apache 2.0, see [LICENSE](LICENSE).
