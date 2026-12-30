# Design

PatchForge finds the code, writes several patches, checks each and chooses one.
It replaces the V1 and V2 engines, now in `legacy/` (see [HISTORY.md](HISTORY.md)).

## Why it was rebuilt

The saved V1 results show where tasks were lost:

| What was measured | Result |
|---|---|
| Final V1.9 patches in the file the real fix changed | 3 of 20 |
| Final V1.9 patches in a different file | 11 of 20 |
| Tasks with no V1.9 patch, all aimed at a different file | 6 of 20 |
| V1 finder: right file in its top 3 (9 tasks with saved issue text) | 5 of 9 |
| Plain keyword search (BM25): right file in its top 3 (same 9 tasks) | **9 of 9** |

So the file search was replaced first. The next section describes it.

Other problems the new design removes:

- **Benchmark answers reached the engine.** V1 and V2 use `hints_text`, and V1
  feeds official test results into its retries. The SWE-bench leaderboard forbids both.
- **Prompts could be cut silently.** `num_ctx` was sent to Ollama's
  OpenAI-compatible endpoint, which ignores it. The engine now uses `/api/chat`.
- **One guess at a time.** Up to three attempts, each with one location and one patch, temperature 0.

## The file search

This step uses no model. Every source file gets points from four clues:

| Clue | Which files get points | Weight |
|---|---|---|
| Words of the file | Files that use the same words as the issue (BM25 keyword search) | 0.75 |
| Best functions | The same, but for single functions. The three best functions of a file count, so a long file with one fitting function is not overlooked | 0.5 |
| Last file named | The last file the issue mentions. In a traceback, that is where the error came up | 0.35 |
| Defined names | Files that define a function or class the issue names. A name that few files define counts more | 0.25 |

For each clue the best file gets 1 point and the others a share of it. The points
are multiplied by the weight and added up. The model then sees an outline of the
top 15 files (8 for a local model with a small context). The top 3 are also shown
when patches are written, even if the model did not pick them.

The search was measured on SWE-bench Lite. The right file is the one the real fix
changed. The 20 cohort tasks (`data/cohort_20.txt`) were left out, because the whole
engine will be judged on them. (Nine of them had been used earlier to choose keyword
search, as the first table on this page shows.) The other 280 tasks were split into
two halves. The weights were chosen on the first one (143 tasks) and confirmed on the
second one (137 tasks). "Before" is plain keyword search, now the first clue.

| Right file in the | Choosing half, before | Choosing half, now | Confirming half, before | Confirming half, now |
|---|---|---|---|---|
| top 1 | 37.8% | 55.9% | 48.2% | **52.6%** |
| top 3 | 59.4% | 70.6% | 65.0% | **77.4%** |
| top 5 | 67.8% | 78.3% | 72.3% | **81.8%** |
| top 8 | 76.2% | 81.8% | 77.4% | **84.7%** |

Only the confirming half shows what to expect on new tasks. There the right file
came into the top 3 for 19 tasks and dropped out for 2. For the top 1 the gain is much
smaller than on the choosing half. Defined names help most: without them the right
file is in the top 3 for 99 of the 137 tasks instead of 106, and without one of the
other clues for 103 or 104. All 280 tasks come from 10 projects, two thirds of them
from Django and SymPy. Other projects may give other numbers.

**17 tasks were too few.** Keyword search was first judged on the 17 tasks saved in
this repository: those nine cohort tasks and eight others. It had the right file in
the top 3 for 15 of them (88%). Over all 300 tasks, this one time with the cohort, it
was only 63%. The new search also gets 15 of the 17, and an early test of the defined
names clue had shown no clear gain on them. A check this small shows neither how good
a search is nor which change helps.

To repeat the measurement (no model, no Docker; 10 to 20 minutes, and the first time
a download of 10 repositories, 1.7 GB):

```bash
python scripts/eval_finder.py --dataset SWE-bench/SWE-bench_Lite --out results/finder.json
```

The "before" numbers come from the same script with `patchforge/finder.py` from
commit a800901. `--saved` runs only the 17 saved tasks, to test that the script works.

For comparison: the [SweRank paper](https://github.com/SalesforceAIResearch/SweRank/blob/main/SWERank_public.pdf)
(Table 1) reports 38.7 / 51.8 / 61.7% in the top 1 / 3 / 5 for BM25 on SWE-bench Lite.
Its test is not the same as ours: it uses the 274 tasks whose fix changes an existing
function, and it ranks functions and takes the files from that list.

## How it works

| Step | What happens | Code |
|---|---|---|
| Find | Four clues rank the files (see above); the model picks functions from an outline of the top 15 files and the names of the others | `finder.py`, `prompts.py` |
| Prepare | The 7 most related test files run twice on the original code. The project's own pytest settings say which files are tests; only tests that pass both times count. The model writes a test from the issue and the code. It is kept only if it fails on the original code, and not with an error that existing tests show there too; otherwise the model is told why and tries once more | `checks.py`, `evidence.py`, `runner.py` |
| Write | 5 candidates with different goals and files, as SEARCH/REPLACE edits, written at the same time by different models. Three of them also see the test for the issue and how it fails; the other two do not, because that test may be wrong. A failed edit is explained and retried once; a model that names a file it was not shown gets that file | `prompts.py`, `edits.py` |
| Check | Each candidate runs in a fresh container with no network. Tests that seem broken run again alone, because some fail at random | `checks.py`, `evidence.py` |
| Review | Only if every candidate fails the test for the issue: the model sees how the best one fails and decides whether the test is wrong. A corrected test must fail on the original code too, with one more try if it does not, and all candidates run against it | `runner.py` |
| Improve | If the best candidate still fails a test, the model sees the patch, the test for the issue and all test output, and writes one more candidate. It competes with the others | `runner.py` |
| Choose | Fewest broken tests, then passes the issue test. If tests cannot tell, a model compares the patches with the issue; without its verdict most votes, then smallest | `choose.py`, `prompts.py` |
| Score | Optional official harness run, after the patch is saved. If it fails, the benchmark's own fix is run the same way; when that fails too, the computer is at fault and the task is reported as not scored | `score.py`, used only by `scripts/run.py` |

The engine receives a `RepairTask`: id, issue text, repository and commit. It has
no field for hints, official test names, the test patch or the reference fix.

`confidence` in a report is `high` (breaks nothing, passes the issue test),
`medium` (breaks nothing, or only tests that seem to demand the old behaviour),
`low`, or `none` if there is no patch. It is the engine's own opinion, not an official result.

## Running it without a local model

One task uses about 7 to 15 model calls, and free services allow few:

- OpenRouter's free models allow
  [20 requests a minute and 50 a day, or 1,000 a day after buying $10 of credits](https://openrouter.ai/pricing).
- Google's free tier allowed 20 requests a day for each of the strong Gemini models and 500 for
  the two small Flash-Lite models on 29 December 2026. Its error messages say so.
- On both services, a refused call ("high demand", "rate-limited") counts as well.

So calls are the scarce thing, not time, and the engine is careful with them:

- Every model gets one question at a time. The next question goes to another free model.
- A model that fails is left alone for 30 seconds, then 60, then 120, up to an hour,
  and always at least three times as long as the failed call took.
- With `--resume`, every answer is saved in `answers/`, next to the reports. When the daily limit is
  reached, run the same command again the next day: `--resume` keeps finished tasks,
  and a task that was stopped in the middle goes on with its saved answers.

```bash
python scripts/run.py --model gemini:MODEL_A gemini:MODEL_B openrouter:MODEL_C:free --cohort --score --resume --at-once 3
```

Some models accept a request and then go quiet. Answers are therefore streamed, and a
model that does not start within two minutes or finish within ten is given up on.

Each model starts some of the candidates, so the patches come from different models.
Reports record who wrote what.

Use the same list of models for the whole cohort; results from different lists
cannot be mixed. Some free services may train on what you send. That is fine for
these public repositories, but check before using private code.

## Rehearsal on other bugs

Before the 20 tasks, the engine was tried on 24 other bugs of the same benchmark
(`data/rehearsal_24.txt`): 9 from pytest and Pylint, 15 from six other projects. The two
smallest free Gemini models did all the work, because they allow more calls a day than
the strong ones. The official tests were run on every patch, but only afterwards.

| | Bugs |
|---|---|
| Some patch was right | 13 of 24 |
| The chosen patch was right | 11 of 24 |
| The same, when the engine said "high" / "medium" / "low" confidence | 6 of 8 / 4 of 12 / 1 of 4 |

The engine was changed during the rehearsal, whenever a bug showed a fault. Nine bugs were
run again after changes, and the newest run counts (first runs: 10 of 24). A daily limit cut
two of the newest runs short: pytest-7432, which was solved, and pytest-8365. So the numbers
belong to several versions, and they are no forecast for the 20 tasks. All 24 reports are in
[runs/rehearsal/](runs/rehearsal/README.md).

At least six of the 24 can only be solved by luck, because the official test demands
something the issue never mentions:

| Bug | What only the official test knows |
|---|---|
| matplotlib-22711 | The handles of the slider must move too. The issue only names a line to remove |
| pytest-5413 | `str()` must give the same text as `repr()` |
| pytest-8365 | The folder must be called `pytest-of-unknown` |
| pytest-8906 | The exact words of a new error message |
| sphinx-8506 | Where `[enable=]PATTERN` is split into a name and a value |
| xarray-4248 | The method must be called `_repr_inline_` |

OpenAI [reports](https://openai.com/index/why-we-no-longer-evaluate-swe-bench-verified/)
the same about a cleaned version of this benchmark: of the hard tasks they checked, at
least 59% had tests that reject correct patches.

One question was tested separately: should those who write patches see the failing test
that a model wrote from the issue? The same small Gemini model wrote five patches with
this test in view and five without it, everything else being equal. The official tests
then judged every patch:

| Bug | Right patches with the test | Without |
|---|---|---|
| pytest-7168 | 5 of 5 | 0 of 5 |
| sphinx-8506 | 1 of 5 | 0 of 5 |
| scikit-learn-12471 | 5 of 5 | 5 of 5 |
| astropy-6938 | 5 of 5 | 5 of 5 |
| pylint-7080 | 0 of 5 | 0 of 5 |

It never did harm, not even in astropy-6938, where the test itself was wrong. But one bug
makes nearly the whole difference, so this is a hint and no proof. Two of the five writers
therefore still work without the test. The five bugs are those that were finished when the
daily limit of the free service was reached.

## What real runs taught

The first runs with free models and the rehearsal exposed problems that scripted tests could not:

| What happened | What changed |
|---|---|
| The strongest free models were usually busy ("rate-limited upstream", "high demand"), and refused calls used up the daily limit | Several models per run; waiting comes last, and a busy model is asked less and less often |
| Five questions went to the same silent model at once and cost 5 of its 20 calls | One question at a time per model |
| A model was dropped for the day although Google had only sent the question on to another, used-up model | A model that reports a daily limit is tried again later; the run stops when all of them report one |
| Nemotron 3.5 Lightning spent 16,384 tokens (201 s) thinking and gave no answer | Little thinking is asked for, and it is switched off for a model that returned nothing. The same question then took 2 s, although this small model picked the wrong file |
| Flint 1.1 tried to run shell commands, or rambled until it was cut off; 3 of its 5 patches were lost | The prompt says there are no tools; a cut-off answer is asked for again, edits only |
| Flint 1.1 twice spent about 8 minutes thinking and gave no answer, and was asked again each time | A model rests three times as long as the failed call took |
| Candidates that saw only an unrelated file were wasted | Every candidate also sees the file the model picked first |
| In pytest-6116 Gemini 4 Hydrogen answered that the right file, `main.py`, was not in its view | It now gets the file it names, once, and may then write the patch |
| In pytest-6116 one test file could not be loaded (a package is missing in the image), and pytest then ran no test at all | The other test files still run |
| The official solutions of 6 `requests` tasks "failed" on a computer without internet | A failed score is checked against the benchmark's own fix before it counts |
| In pylint-6506 every patch "broke" the same two old tests, because these tests demand the crash the issue is about. The real fix breaks tests that pass before it in 3 of 11 tasks looked at | Tests that several different patches break while passing the issue test do not count. One such patch alone is compared with the others by a model |
| In pylint-6506 two of the six patches removed the crash but left out the usage text the issue asks for | The prompt says to cover everything the issue asks for |
| The test written from the issue was wrong in 3 of the first 5 tasks: twice it crashed on its own mistake, once it demanded an unrelated detail. All patches seemed to fail | Its tests count one by one, and a model reviews the test when every patch fails it |
| In 2 of 12 tasks this test only failed because it lacked an import | A standard module is imported without asking the model. A test with other unknown names goes back to it |
| In pytest-7168 the model's own test led straight to the line that crashed, but whoever wrote a patch never saw it. All six patches were wrong | Three of the five writers and the second attempt see the test and how it fails |
| In seaborn-2848 this test wanted to download data. Tests run without internet, so it failed for right patches too | Such a test goes back to the model |
| In pylint a helper named `lint_module_test.py` was taken for a test file. The model saw it as an example, and its own test was stored next to it | Only files with a test function count as test files |
| The error a model should learn from was cut off behind printed output and warnings | Only errors are shown |
| In astropy-6938 no test ran at all. The project uses a pytest from 2017, which does not know one of our options | The option is left out for old versions |
| Pylint calls many test files `unittest_*.py`, and pytest keeps some in `testing/python/`. The engine never saw them, so in pylint-7993 a patch that broke one looked clean | The project's own pytest settings are read. On 326 real commits of the two projects, the right test file was run for 215 before and 270 now |
| A test container that was killed made every test look broken, and a right patch lost | Such a run is repeated once |
| Asked to compare patches, two strong Gemini models preferred one with cleaner code, although it left out the usage text the issue asks for | They first say what the issue asks for, and check each patch against that. Design only decides between patches that behave the same |

Two tasks were lost on a detail the issue never mentions. In pytest-5692 the official
test wants fractions of a second in a time; one of the five patches has them, but the
engine chose another. In pylint-6506 the chosen patch prints the usage text to the
normal output, and the official test wants it on the error output. No rule was added
for this: choosing with knowledge of the official tests is what made the old scores
worthless.

Another thing no engine can fix: these models know popular projects. In one answer
Flint tried to recall the real fix from memory. For pytest-6116 a Gemini model chose
the option name `--co` because the maintainers did, "as seen in the real-world
implementation of this request". Results on SWE-bench are therefore partly memory,
for this project and for everyone else's.

## What we learned from other projects

Checked in December 2026. For Agentless, PatchPilot, Aider, mini-SWE-agent,
AutoCodeRover, CoSIL, Trae and Graphify the relevant code was read; for LocAgent,
SweRank and Moatless only the documentation and structure. No code was copied from
any of them.

| Project | What it does well | What PatchForge takes | Licence |
|---|---|---|---|
| [Agentless](https://github.com/OpenAutoCoder/Agentless) | Fixed steps instead of a free agent; many patches; picks by tests, then majority vote | The overall shape, votes on normalised patches, regression tests first | MIT |
| [PatchPilot](https://github.com/ucsb-mlsec/PatchPilot) | Varies the plan (minimal, normal, general); refines using test results | Three patch styles, a second attempt that sees the test output | MIT |
| [Aider](https://github.com/Aider-AI/aider) | Forgiving edit matching; tells the model exactly why an edit failed | Edit format, tolerant matching, "did you mean these lines" | Apache-2.0 |
| [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) | Very little code; reproduces the bug before fixing it | Small size, reproduce first | MIT |
| [AutoCodeRover](https://github.com/AutoCodeRoverSG/auto-code-rover) | A reviewer judges the patch and the test, as either may be wrong | A test that every patch fails is reviewed, and never rejects them all | Source-available: ideas only |
| [LocAgent](https://github.com/gersteinlab/LocAgent) | Code graph plus a BM25 index | BM25 as the first step | Apache-2.0 |
| [SweRank](https://github.com/SalesforceAIResearch/SweRank) | Retrieve many, then rerank | Search first, then the model picks | Non-commercial: ideas only |
| [Graphify](https://github.com/Graphify-Labs/graphify) | Turns code into a graph of files, classes and functions without a model; finds code by the names in a question, then follows the links | Points for files that define a name from the issue | Apache-2.0 |
| [CoSIL](https://github.com/ZhonghaoJiang/CoSIL) | Follows the call graph step by step | Not used: a simple step along the graph did not reliably help (see below) | No licence file: ideas only |
| [Trae Agent](https://github.com/bytedance/trae-agent) | A separate agent selects among patches | One question to a model when tests cannot tell which patch is best | MIT |
| [Moatless](https://github.com/aorwall/moatless-tools) | Tree search over many attempts | Not used: needs many more model calls | MIT |

Three ideas from Graphify (commit 1ecd1cd, mainly `graphify/serve.py`) were tested in
the [file search](#the-file-search), on the same two halves of tasks. Points for
defined names were kept. Two others brought no reliable gain on the 137 confirming
tasks and were not kept:

- **Joined words:** "selection report" in the issue also finds `SelectionReport`. The
  right file was in the top 3 for 3 fewer tasks and in the top 8 for 1 more.
- **One step along the graph:** the best files also give points to files whose code
  they use. The right file was in the top 3 for 2 fewer tasks and in the top 8 for 3 more.

The code of these two tests is not in this repository. Graphify's own benchmarks cover
conversation memory and questions about one codebase, not finding bugs.

[Co-PatcheR](https://arxiv.org/abs/2505.18955) is the closest published work to
this project's model size: it reports 46% on SWE-bench Verified with three
fine-tuned 14B models. It used trained models and 60 patches per issue, so an
untrained 14B model with 5 patches should be expected to score well below that.

## Next steps, in order

1. Run the frozen 20 tasks with one fixed list of models; publish the result whatever it is.
2. Only then try one change at a time: more candidates or more second attempts.

A step along the code graph (CoSIL, Graphify) is no longer on this list. A simple
version was tested in the file search and brought no reliable gain.

## Known limits

- Fixes that need a new file, or a change outside Python source, are not possible.
- The first benchmark image needs about 4 GB of disk, each further one about 1 GB more.
- `--run-tests-here` runs a project's tests, and tests written by the model,
  directly on your computer. Use it only for code you trust.
