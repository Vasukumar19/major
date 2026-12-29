# Design

PatchForge finds the code, writes several patches, checks each and chooses one.
It replaces the V1 and V2 engines, now in `legacy/` (see [HISTORY.md](HISTORY.md)).
Some files and saved results call this engine V3.

## Why it was rebuilt

The saved V1 results show where tasks were lost:

| What was measured | Result |
|---|---|
| Final V1.9 patches in the file the real fix changed | 3 of 20 |
| Final V1.9 patches in a different file | 11 of 20 |
| Tasks with no V1.9 patch, all aimed at a different file | 6 of 20 |
| V1 finder: right file in its top 3 (9 tasks with saved issue text) | 5 of 9 |
| Plain keyword search (BM25): right file in its top 3 (same 9 tasks) | **9 of 9** |

Those nine tasks were also used to choose BM25, so it was then tried on eight
others it had never seen, from projects with 62 to 851 source files:

| Right file in the | 9 tasks used for the choice | 8 unseen tasks |
|---|---|---|
| top 1 | 5 | 4 |
| top 3 | 9 | 6 |
| top 5 | 9 | 7 |

The one clear miss is sympy-12419, where the right file came 45th. Weighting
function names or exact identifiers did not help overall. Instead the model also
sees the names of all other files and may pick one of them.

`python scripts/eval_finder.py --saved` repeats this on all 17 tasks. To check it on
all 300 Lite tasks:

```bash
python scripts/eval_finder.py --dataset SWE-bench/SWE-bench_Lite --out results/finder.json
```

Other problems the new design removes:

- **Benchmark answers reached the engine.** V1 and V2 use `hints_text`, and V1
  feeds official test results into its retries. The SWE-bench leaderboard forbids both.
- **Prompts could be cut silently.** `num_ctx` was sent to Ollama's
  OpenAI-compatible endpoint, which ignores it. The engine now uses `/api/chat`.
- **One guess per task.** One location, one patch, temperature 0.

## How it works

| Step | What happens | Code |
|---|---|---|
| Find | BM25 ranks files; the model picks functions from an outline of the top 8 files and the names of the others | `finder.py`, `prompts.py` |
| Prepare | Related tests run twice on the original code; only tests that pass both times count. The model writes a test from the issue and the code. It is kept only if it fails on the original code; otherwise the model is told why and tries once more | `checks.py`, `runner.py` |
| Write | 5 candidates with different goals and files, as SEARCH/REPLACE edits. A failed edit is explained and retried once | `prompts.py`, `edits.py` |
| Check | Each candidate runs in a fresh container with no network. Tests that seem broken run again alone, because some fail at random | `checks.py` |
| Improve | If the best candidate still fails a test, the model sees the patch and the test output and writes one more candidate. It competes with the others | `runner.py` |
| Choose | Fewest broken tests, then passes the issue test, then most votes, then smallest | `choose.py` |
| Score | Optional official harness run, after the patch is saved | `score.py`, used only by `scripts/run.py` |

The engine receives a `RepairTask`: id, issue text, repository and commit. It has
no field for hints, official test names, the test patch or the reference fix.

`confidence` in a report is `high` (breaks nothing, passes the issue test),
`medium` (breaks nothing) or `low`. It is the engine's own opinion, not an official result.

## Running it without a local model

One task uses about 7 to 15 model calls. OpenRouter's free models allow
[20 requests a minute and 50 a day, or 1,000 a day after buying $10 of credits](https://openrouter.ai/pricing),
so the 20 tasks take several days on the free limit. `--resume` continues where
the last run stopped:

```bash
python scripts/run.py --model openrouter:MODEL_A:free openrouter:MODEL_B:free --cohort --score --resume
```

Free models are often busy, and some accept a request and then go quiet. Answers
are therefore streamed, and a model that does not start within two minutes or
finish within ten is given up on. With several models the next one steps in. Each model also starts some of
the candidates, so the patches come from different models. Reports record who
wrote what.

Use the same list of models for the whole cohort; results from different lists
cannot be mixed. Some free services may train on what you send. That is fine for
these public repositories, but check before using private code.

## What real runs taught

The first runs with free models exposed problems that scripted tests could not:

| What happened | What changed |
|---|---|
| The strongest free models were usually busy ("rate-limited upstream") | Several models per run; waiting comes last |
| Nemotron 3.5 Lightning spent 16,384 tokens (201 s) thinking and gave no answer | Little thinking is asked for, and it is switched off for a model that returned nothing. The same question then took 2 s, although this small model picked the wrong file |
| Flint 1.1 tried to run shell commands, or rambled until it was cut off; 3 of its 5 patches were lost | The prompt says there are no tools; a cut-off answer is asked for again, edits only |
| Flint 1.1 twice spent about 8 minutes thinking and gave no answer, and was asked again each time | A model that was slow once is asked again only after waiting for the quicker ones |
| Candidates that saw only an unrelated file were wasted in both runs | Every candidate also sees a file that was picked or ranked first |

In pytest-5692 one of the five patches passes every official test, but the engine
chose another. Both do what the issue asks; the official test checks a detail the
issue never mentions. No rule was added for this: choosing with knowledge of the
official tests is what made the old scores worthless.

Another thing no engine can fix: these models know popular projects. In one answer
Flint tried to recall the real fix from memory. Results on SWE-bench are
therefore partly memory, for this project and for everyone else's.

## What we learned from other projects

Checked in December 2026. For Agentless, PatchPilot, Aider, mini-SWE-agent,
AutoCodeRover, CoSIL and Trae the relevant code was read; for LocAgent, SweRank
and Moatless only the documentation and structure. No code was copied from any of them.

| Project | What it does well | What PatchForge takes | Licence |
|---|---|---|---|
| [Agentless](https://github.com/OpenAutoCoder/Agentless) | Fixed steps instead of a free agent; many patches; picks by tests, then majority vote | The overall shape, votes on normalised patches, regression tests first | MIT |
| [PatchPilot](https://github.com/ucsb-mlsec/PatchPilot) | Varies the plan (minimal, normal, general); refines using test results | Three patch styles, a second attempt that sees the test output | MIT |
| [Aider](https://github.com/Aider-AI/aider) | Forgiving edit matching; tells the model exactly why an edit failed | Edit format, tolerant matching, "did you mean these lines" | Apache-2.0 |
| [mini-SWE-agent](https://github.com/SWE-agent/mini-swe-agent) | Very little code; reproduces the bug before fixing it | Small size, reproduce first | MIT |
| [AutoCodeRover](https://github.com/AutoCodeRoverSG/auto-code-rover) | A reviewer judges the patch and the test, as either may be wrong | A failing issue test never rejects every patch | Source-available: ideas only |
| [LocAgent](https://github.com/gersteinlab/LocAgent) | Code graph plus a BM25 index | BM25 as the first step | Apache-2.0 |
| [SweRank](https://github.com/SalesforceAIResearch/SweRank) | Retrieve many, then rerank | Search first, then the model picks | Non-commercial: ideas only |
| [CoSIL](https://github.com/ZhonghaoJiang/CoSIL) | Follows the call graph step by step | Not used yet | No licence file: ideas only |
| [Trae Agent](https://github.com/bytedance/trae-agent) | A separate agent selects among patches | Not used yet | MIT |
| [Moatless](https://github.com/aorwall/moatless-tools) | Tree search over many attempts | Not used: needs many more model calls | MIT |

[Co-PatcheR](https://arxiv.org/abs/2505.18955) is the closest published work to
this project's model size: it reports 46% on SWE-bench Verified with three
fine-tuned 14B models. It used trained models and 60 patches per issue, so an
untrained 14B model with 5 patches should be expected to score well below that.

## Next steps, in order

1. Run the finder on all 300 Lite tasks.
2. Run the frozen 20 tasks with one fixed list of models; publish the result whatever it is.
3. Only then try one change at a time: more candidates, more second attempts, or a
   call-graph step (CoSIL).

## Known limits

- Fixes that need a new file, or a change outside Python source, are not possible.
- Each benchmark image needs about 4 GB of disk.
- `--run-tests-here` runs a project's tests, and tests written by the model,
  directly on your computer. Use it only for code you trust.
