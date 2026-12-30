# The 20-task run

This page was written before the run, so that nothing can be adjusted to its result.
The results are added below as they come in, whatever they are.

**Status: not started.**

## Rules

- **Tasks:** the 20 in `data/cohort_20.txt`: 8 from pytest, 6 from requests, 3 from
  Flask, 3 from Pylint. The list is older than this engine and was not changed.
- **One engine:** version `e37571c`. It stays the same until every task has a result, and each report names it.
- **One team of free models** for all tasks, in this order: Gemini 4 Helium, 4 Hydrogen,
  3.8 Flash, 3.7 Flash, 3.6 Flash, 3.5 Flash and 3 Flash Preview from Google, Particle-1 from OpenRouter.
- **One attempt.** When the daily limits of the free services stop the run, it goes on the
  next day with its saved answers (`answers/`). A finished patch is never written again.
- **The engine sees only the issue and the code.** Each patch is saved first and scored
  afterwards with the official tests. No result goes back to the engine.
- **"Solved"** means that the official SWE-bench test program says so. A task that this
  computer cannot score, because even the benchmark's own fix fails, is not counted as solved.

The commands. The second one is repeated every day until all tasks are done:

```bash
bash scripts/offline_scoring/setup.sh FOLDER
```

```bash
python scripts/run.py --dataset FOLDER/cohort.jsonl --model gemini:gemini-4-helium gemini:gemini-4-hydrogen gemini:gemini-3.8-flash gemini:gemini-3.7-flash gemini:gemini-3.6-flash gemini:gemini-3.5-flash gemini:gemini-3-flash-preview openrouter:particle-ai/particle-1:free --cohort --score --resume --at-once 3 --out docs/runs/cohort
```

## What to keep in mind

- **These tasks were not all new to us.** Early versions of this engine were run on two
  of them, `requests-2148` and `pytest-5692`, and were improved with what that showed.
  Nine of the 20 were also used to pick keyword search as the first clue. All other
  choices were made on bugs outside this list. The result will be given for all 20 and
  for the 18 that no version of this engine has worked on.
- **The models may know the answers.** These projects are popular, and the fixes are
  public. That is true for every result on this benchmark.
- **Some tasks may be impossible.** In other bugs of the benchmark, the official test
  sometimes demands a detail that the issue never mentions.
- **No internet.** The six `requests` tasks are scored with a local copy of httpbin.org
  (`scripts/offline_scoring/`). With it, the benchmark's own fixes pass on 20 of 20 tasks.
