# PatchForge V3: find, write, check, choose

V3 is a new, small engine in `patchforge/v3/`. V1 and V2 are unchanged and stay
available for comparison.

**Status: built and tested, not benchmarked.** The pipeline has been run with
scripted model replies, never with a real model on the 20 tasks. There is no V3
solve rate yet, and none should be quoted until there is.

## Why a new design

The saved V1 results show where tasks were lost:

| What was measured | Result |
|---|---|
| Final V1.9 patches in the file the real fix changed | 3 of 20 |
| Final V1.9 patches in a different file | 11 of 20 |
| Tasks with no V1.9 patch, all aimed at a different file | 6 of 20 |
| V1 finder: right file in its top 3 (9 tasks with saved issue text) | 5 of 9 |
| Plain keyword search (BM25): right file in its top 3 (same 9 tasks) | **9 of 9** |

Nine tasks is a small sample, and the same nine were used to choose BM25. Check
it on all 300 Lite tasks before relying on it:

```bash
python scripts/eval_finder.py --dataset SWE-bench/SWE-bench_Lite --out results/v3_finder.json
```

Other problems V3 removes:

- **Benchmark answers reached the engine.** V1 and V2 use `hints_text`, and V1
  feeds official test results into its retries. The SWE-bench leaderboard forbids both.
- **Prompts could be cut silently.** `num_ctx` was sent to Ollama's
  OpenAI-compatible endpoint, which ignores it. V3 uses `/api/chat`.
- **One guess per task.** One location, one patch, temperature 0.

## How it works

| Step | What happens | Code |
|---|---|---|
| Find | BM25 ranks files; the model picks functions from an outline of the top 8 | `finder.py` |
| Prepare | Related tests run twice on the original code; only tests that pass both times count. The model writes a test from the issue, kept only if it fails on the original code | `checks.py`, `runner.py` |
| Write | 5 candidates with different goals and files, as SEARCH/REPLACE edits. A failed edit is explained and retried once | `prompts.py`, `edits.py` |
| Check | Each candidate runs in a fresh container with no network | `checks.py` |
| Choose | Fewest broken tests, then passes the issue test, then most votes, then smallest | `choose.py` |
| Score | Optional official harness run, after the patch is saved | `scripts/run_v3.py` |

The engine receives a `RepairTask`: id, issue text, repository and commit. It has
no field for hints, official test names, the test patch or the reference fix.

`confidence` in a report is `high` (breaks nothing, passes the issue test),
`medium` (breaks nothing) or `low`. It is V3's own opinion, not an official result.

## Running it without a local model

One task uses 7 to 13 model calls with the default settings (more if the service
is busy, because failed calls are retried). OpenRouter's free models allow
[20 requests a minute and 50 a day, or 1,000 a day after buying $10 of credits](https://openrouter.ai/pricing),
so the 20 tasks take several days on the free limit. `--resume` continues where
the last run stopped:

```bash
python scripts/run_v3.py --model openrouter:MODEL:free --cohort --score --resume
```

Use one model for the whole cohort; results from different models cannot be mixed.
Some free services may train on what you send. That is fine for these public
repositories, but check before using private code.

## What we learned from other projects

Checked in December 2026. For Agentless, PatchPilot, Aider, mini-SWE-agent,
AutoCodeRover, CoSIL and Trae the relevant code was read; for LocAgent, SweRank
and Moatless only the documentation and structure. V3 contains no code copied from any of them.

| Project | What it does well | What V3 takes | Licence |
|---|---|---|---|
| [Agentless](https://github.com/OpenAutoCoder/Agentless) | Fixed steps instead of a free agent; many patches; picks by tests, then majority vote | The overall shape, votes on normalised patches, regression tests first | MIT |
| [PatchPilot](https://github.com/ucsb-mlsec/PatchPilot) | Varies the plan (minimal, normal, general); refines using test results | Three patch styles | MIT |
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
2. Run V3 on the frozen 20 tasks with one fixed model; publish the result whatever it is.
3. Only then try one change at a time: more candidates, a second attempt that
   uses the failing issue test (PatchPilot), or a call-graph step (CoSIL).

## Known limits

- Fixes that need a new file, or a change outside Python source, are not possible.
- Each benchmark image needs about 4 GB of disk.
- `--run-tests-here` runs a project's tests, and tests written by the model,
  directly on your computer. Use it only for code you trust.
