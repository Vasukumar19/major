"""checking, choosing, model calls and the whole pipeline with a scripted model."""
import importlib.util
import json
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from patchforge.answers import SavedAnswers
from patchforge.checks import (
    CheckError,
    DockerTestRunner,
    LocalTestRunner,
    TestRun,
    _tar,
    parse_run,
)
from patchforge.choose import Candidate, choose
from patchforge.evidence import Evidence, undefined_names
from patchforge.finder import CodeUnit
from patchforge.models import (
    Answer,
    DailyLimit,
    HostedModel,
    ModelBusy,
    ModelError,
    ModelSlow,
    ModelTeam,
    OllamaModel,
    build_models,
)
from patchforge.prompts import judge_prompt, parse_verdict
from patchforge.runner import Config, RepairTask, Report, Runner
from patchforge.snapshot import RepoSnapshot

CART = "def discount(price, percent):\n    return price * percent / 100\n\n\ndef label(price):\n    return f'{price} EUR'\n"
TEST = "from cart import discount, label\n\n\ndef test_label():\n    assert label(3) == '3 EUR'\n\n\ndef test_zero():\n    assert discount(0, 10) == 0\n"
ISSUE = "discount() returns the discount instead of the reduced price. discount(200, 10) should be 180."
ISSUE_TEST = "```python\nfrom cart import discount\n\n\ndef test_reduced_price():\n    assert discount(200, 10) == 180\n```"
OLD = "    return price * percent / 100"
GOOD = "    return price * (100 - percent) / 100"


def patch(search, replace):
    return f"### cart.py\n<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


GOOD_PATCH = patch(OLD, GOOD)


class ScriptedModel:
    """Answers each kind of prompt from its own list; the last answer repeats."""

    def __init__(self, picks=("cart.py::discount",), tests=(ISSUE_TEST,), patches=(GOOD_PATCH,), verdicts=("BEST: 1",),
                 reviews=("The test is right. KEEP",)):
        self.answers = {"pick": list(picks), "test": list(tests), "patch": list(patches), "judge": list(verdicts),
                        "review": list(reviews)}
        self.prompts = []

    def ask(self, prompt, system="", max_tokens=2048, temperature=0.0, first=0):
        self.prompts.append(prompt)
        kind = ("pick" if "List 1 to 5" in prompt else "test" if "Write a pytest file" in prompt
                else "judge" if "Which patch is the best" in prompt
                else "review" if "Either the patches are wrong, or the test is" in prompt else "patch")
        queue = self.answers[kind]
        return Answer(queue.pop(0) if len(queue) > 1 else queue[0], "scripted")


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    (folder / "cart.py").write_text(CART)
    (folder / "test_cart.py").write_text(TEST)
    return folder


def run(repo, model, tests=True, **config):
    runner = LocalTestRunner(repo, allow_host_execution=True) if tests else None
    return Runner(model, "scripted", runner, Config(**{"candidates": 3, **config})).run(
        RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))


def test_good_patch_wins_over_one_that_breaks_tests_and_one_that_fixes_nothing(repo):
    breaks = patch("def label(price):\n    return f'{price} EUR'", "def label(price):\n    return price")
    useless = patch(OLD, "    return percent * price / 100")
    report = run(repo, ScriptedModel(patches=[breaks, useless, patch(OLD, GOOD)]))
    assert [c["broken_tests"] for c in report.candidates] == [["test_cart.py::test_label"], [], []]
    assert [c["fixes_issue"] for c in report.candidates] == [False, False, True]
    assert report.complete and report.chosen == 2 and report.confidence == "high" and GOOD in report.patch
    assert (repo / "cart.py").read_text() == CART  # The real project is never modified.
    assert sorted(p.name for p in repo.iterdir()) == ["cart.py", "test_cart.py"]


def test_failed_edit_is_explained_and_repaired(repo):
    model = ScriptedModel(patches=[patch("    return price * percentage / 100", GOOD), patch(OLD, GOOD)])
    report = run(repo, model, candidates=1)
    assert report.patch and len(report.candidates[0]["replies"]) == 2
    assert "Did you mean these actual lines?" in model.prompts[-1] and OLD in model.prompts[-1]


def test_several_models_write_at_the_same_time(repo):
    class Together(ScriptedModel):
        at_once = 3
        meeting = threading.Barrier(3, timeout=20)  # Opens only when three calls wait at once.

        def ask(self, prompt, *args, **kwargs):
            if "List 1 to 5" not in prompt and "Write a pytest file" not in prompt:
                self.meeting.wait()
            return super().ask(prompt, *args, **kwargs)

    report = run(repo, Together())
    assert [c["index"] for c in report.candidates] == [0, 1, 2] and all(c["diff"] for c in report.candidates)
    assert report.complete and report.model_calls == 5


def test_every_candidate_sees_a_likely_file():
    runner = Runner(ScriptedModel(), "scripted")
    pick = CodeUnit("b.py", "f", 1, 2, "def f():")
    shown = [files for _, files, _ in runner._plan([pick], ["a.py", "b.py", "c.py", "d.py"])]
    assert shown == [["b.py"], ["a.py", "b.py"], ["b.py"], ["b.py"], ["c.py", "b.py"]]


def test_a_model_gets_the_file_it_asks_for(repo):
    (repo / "shop.py").write_text("def total(prices):\n    return sum(prices)\n")
    model = ScriptedModel(picks=["shop.py::total"], patches=["The bug is in `cart.py`, which is not shown.", patch("no such line", "x"), GOOD_PATCH])
    report = run(repo, model, tests=False, candidates=1)
    first, second, third = [p for p in model.prompts if "SEARCH" in p]
    assert "### cart.py" not in first.split("Answer with one or more edits")[0] and "### cart.py" in second
    assert "could not be applied" not in second and "could not be applied" in third  # Asking does not use up the retry.
    assert report.patch and report.candidates[0]["files_shown"] == ["cart.py", "shop.py"]


def test_one_broken_test_file_does_not_stop_the_others(repo):
    (repo / "test_broken.py").write_text("import no_such_module\n\ndef test_x():\n    pass\n")
    tests = LocalTestRunner(repo, allow_host_execution=True)
    both = tests.run({}, ["test_broken.py", "test_cart.py"])
    assert "test_cart.py::test_label" in both.passed and not both.all_passed
    assert not tests.run({}, ["test_broken.py"]).tests_ran  # A test that cannot load shows nothing.


def test_a_cut_off_answer_is_asked_for_again_without_explanation(repo):
    class Rambling(ScriptedModel):
        def ask(self, *args, **kwargs):
            answer = super().ask(*args, **kwargs)
            return replace(answer, cut_off=answer.text.startswith("Let me think"))

    model = Rambling(patches=["Let me think. " * 500, GOOD_PATCH])
    report = run(repo, model, tests=False, candidates=1)
    assert report.patch and "Send only the edits" in model.prompts[-1]
    assert "cut off" in report.notes[-1]


def test_issue_test_that_passes_already_or_cannot_run_is_not_used(repo):
    passes = "```python\ndef test_x():\n    assert True\n```"
    broken = "```python\nimport does_not_exist\n\ndef test_x():\n    assert False\n```"
    report = run(repo, ScriptedModel(tests=[passes, broken]))
    assert report.issue_test == "" and report.candidates[0]["fixes_issue"] is None
    assert report.patch and report.confidence == "medium"


def test_runs_without_tests_and_reports_low_confidence(repo):
    report = run(repo, ScriptedModel(), tests=False)
    assert report.patch and report.confidence == "low" and report.candidates[0]["broken_tests"] is None


def test_no_usable_patch_gives_an_empty_result_not_a_crash(repo):
    report = run(repo, ScriptedModel(picks=["no idea"], tests=["no"], patches=["Sorry."]))
    assert report.patch == "" and report.chosen is None and report.confidence == "none"


def test_a_failed_patch_gets_a_second_attempt_that_sees_why(repo):
    wrong = patch(OLD, "    return price * percent / 50")
    breaks = patch(OLD, "    return price - 20")
    model = ScriptedModel(patches=[wrong, breaks, GOOD_PATCH])
    report = run(repo, model, candidates=2)
    first, second, third = report.candidates
    assert first["fixes_issue"] is False and second["broken_tests"] == ["test_cart.py::test_zero"]
    assert third["revises"] == 0 and report.chosen == 2 and report.confidence == "high"
    assert "-    return price * percent / 100\n+    return price * percent / 50" in model.prompts[-1]
    assert "assert 40.0 == 180" in model.prompts[-1]
    assert report.complete and report.model_calls == 5


def test_some_writers_see_how_the_test_for_the_issue_fails(repo):
    wrong = patch(OLD, "    return price * 2 + 1")  # Breaks an old test and fails the new one.
    model = ScriptedModel(patches=[wrong])
    report = run(repo, model, candidates=5)
    sees = [c["sees_test"] for c in report.candidates]
    assert sees == [True, False, True, False, True, True]  # The last one is the second attempt.
    written = [p for p in model.prompts if "SEARCH" in p]
    assert sees == ["def test_reduced_price" in p and "assert 20.0 == 180" in p for p in written]
    assert "assert 1 == 0" in written[-1] and "assert 401 == 180" in written[-1]  # Everything that is still wrong.

    report = run(repo, ScriptedModel(tests=["I cannot write one."]))
    assert not any(c["sees_test"] for c in report.candidates)


def test_test_writer_is_told_why_its_test_was_refused(repo):
    passes = "```python\ndef test_x():\n    assert True\n```"
    no_fixture = "```python\ndef test_x(nope):\n    assert False\n```"
    model = ScriptedModel(tests=[passes, no_fixture, ISSUE_TEST])
    report = run(repo, model, issue_test_tries=3)
    asked = [p for p in model.prompts if "Write a pytest file" in p]
    assert "def discount(price, percent)" in asked[0]
    assert "No test in it fails on the current code" in asked[1] and "fixture 'nope' not found" in asked[2]
    assert "test_reduced_price" in report.issue_test


def test_random_test_failures_are_not_blamed_on_the_patch(repo):
    class Flaky:
        calls = 0

        def run(self, changes, test_files):
            self.calls += 1
            alone = "::" in test_files[0]
            return TestRun(frozenset({"a::t", "a::u"} if alone or not changes else {"a::u"}), 0, "")

    class OldPytest(Flaky):
        def run(self, changes, test_files):
            if "::" in test_files[0]:  # It cannot find names like test_a[b.py::c], and then runs nothing at all.
                return TestRun(frozenset(), 4, "ERROR: not found")
            self.calls += 1
            return TestRun(frozenset({"a::t", "a::u"} if self.calls != 3 else {"a::u"}), 0, "")

    for tests in (Flaky(), OldPytest()):
        report = Runner(ScriptedModel(tests=["no test"]), "scripted", tests, Config(candidates=1)).run(
            RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
        assert report.candidates[0]["broken_tests"] == [] and report.confidence == "medium"


def test_missing_docker_costs_no_questions_about_patches(repo):
    class NoDocker:
        def run(self, changes, test_files):
            raise CheckError("Docker did not answer")

    model = ScriptedModel()
    report = Runner(model, "scripted", NoDocker(), Config(candidates=1)).run(RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert not report.patch and len(model.prompts) == 1 and "Docker did not answer" in report.notes[0]
    assert not report.complete  # So --resume repeats it when Docker is back.


def test_a_killed_container_is_not_blamed_on_the_patch(repo):
    class Killed(LocalTestRunner):
        seen = set()

        def run(self, changes, test_files):
            kind = (bool(changes), *test_files)
            if kind not in self.seen:  # Every kind of run dies the first time.
                self.seen.add(kind)
                return TestRun(frozenset(), 137, "Killed")
            return super().run(changes, test_files)

    report = Runner(ScriptedModel(), "scripted", Killed(repo, allow_host_execution=True), Config(candidates=1)).run(
        RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert report.candidates[0]["broken_tests"] == [] and report.confidence == "high"


def test_a_project_with_a_src_folder_is_tested_with_the_patch(repo, tmp_path, monkeypatch):
    (repo / "src").mkdir()
    (repo / "cart.py").rename(repo / "src/cart.py")
    monkeypatch.setenv("PYTHONPATH", str(repo / "src"))  # Like after "pip install -e".
    (repo / "my_env").mkdir()
    (repo / "my_env/pyvenv.cfg").write_text("")
    (repo / "my_env/numpy.py").write_text("x = 1\n")
    assert set(RepoSnapshot.from_dir(repo).files) == {"src/cart.py", "test_cart.py"}
    run = LocalTestRunner(repo, allow_host_execution=True).run({"src/cart.py": CART.replace("EUR", "USD")}, ["test_cart.py"])
    assert run.failed == {"test_cart.py::test_label"}


def test_a_task_is_repeated_when_docker_failed_for_one_patch(repo):
    class Hiccup(LocalTestRunner):
        def run(self, changes, test_files):
            if "cart.py" in changes and "100 - percent" in changes["cart.py"]:
                raise CheckError("container did not start")
            return super().run(changes, test_files)

    wrong = patch(OLD, "    return price - percent")
    report = Runner(ScriptedModel(patches=[GOOD_PATCH, wrong]), "scripted", Hiccup(repo, allow_host_execution=True),
                    Config(candidates=2)).run(RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert "container did not start" in " ".join(report.notes) and not report.complete


def test_model_outage_is_reported(repo, tmp_path):
    class Down:
        def ask(self, *args, **kwargs):
            raise ModelError("HTTP 401")

    report = Runner(Down(), "down").run(RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert "HTTP 401" in report.notes[0]
    assert json.loads(report.save(tmp_path / "out").read_text())["patch"] == ""


def test_a_limit_in_the_middle_keeps_the_patches_already_written(repo, tmp_path):
    class Limited(ScriptedModel):
        def ask(self, *args, **kwargs):
            if len(self.prompts) == 3:  # One pick, one issue test, one patch.
                raise ModelError("HTTP 429: daily limit")
            return super().ask(*args, **kwargs)

    report = run(repo, Limited())
    assert report.confidence == "high" and len(report.candidates) == 1 and not report.complete
    assert "Only 1 of 3" in report.notes[0]
    report.save(tmp_path / "out")
    assert Report.load(tmp_path / "out", "toy") == report and Report.load(tmp_path, "toy") is None


def test_engine_never_sees_benchmark_answers(repo):
    row = {"instance_id": "toy", "problem_statement": ISSUE, "repo": "a/b", "base_commit": "c", "hints_text": "SECRET",
           "FAIL_TO_PASS": '["SECRET"]', "PASS_TO_PASS": '["SECRET"]', "patch": "SECRET", "test_patch": "SECRET"}
    model = ScriptedModel()
    report = Runner(model, "scripted").run(RepairTask.from_row(row), RepoSnapshot.from_dir(repo))
    assert report.patch
    assert "SECRET" not in "".join(model.prompts) + json.dumps(report.candidates)


def test_prompts_fit_the_context_window(tmp_path):
    class AlwaysFailing:
        def run(self, changes, test_files):
            log = "= FAILURES =\n" + "E  boom\n" * 5000
            return TestRun(frozenset() if changes else frozenset({"a::t"}), 1, log, errors=self.errors, failed=frozenset({"b::t"}))

    folder = tmp_path / "big"
    folder.mkdir()
    for n in range(8):
        body = "\n\n".join(f"def discount_{i}(price):\n    return price * {i}" for i in range(900))
        (folder / f"cart{n}.py").write_text(body + "\n")
    (folder / "test_cart0.py").write_text("# discount\n" + "x = 1  # a long line of filler text\n" * 400)
    long_edit = "### cart0.py\n<<<<<<< SEARCH\n    return price * 7\n=======\n" + "    price += 1\n" * 2000 + ">>>>>>> REPLACE"
    long_test = "```python\ndef test_x():\n" + "    assert 1\n" * 3000 + "```"
    config = Config()
    unusable = "x" * 20000
    # First the test is accepted and the second attempt fails too; then the test is refused and asked for again.
    for errors, patches in [(0, [long_edit] * 5 + [unusable]), (1, [unusable])]:
        model, tests = ScriptedModel(patches=patches, tests=[long_test]), AlwaysFailing()
        tests.errors = errors
        report = Runner(model, "scripted", tests, config).run(
            RepairTask("big", "discount price " * 5000), RepoSnapshot.from_dir(folder))
        assert report.model_calls == (10 if errors == 0 else 13)
        assert any("Every one of them fails this test" in p for p in model.prompts) == (errors == 0)
        assert max(map(len, model.prompts)) <= config.prompt_chars


def test_a_stopped_run_goes_on_without_asking_the_same_again(repo, tmp_path):
    class Limited(ScriptedModel):
        left = 3

        def ask(self, *args):
            if not self.left:
                raise ModelError("daily limit")
            self.left -= 1
            return super().ask(*args)

    model = Limited(patches=[patch(OLD, "    return price - percent"), GOOD_PATCH])
    first = run(repo, SavedAnswers(model, "team", tmp_path / "answers"))
    assert not first.complete and len(model.prompts) == 3
    model.left = 99
    second = run(repo, SavedAnswers(model, "team", tmp_path / "answers"))
    assert second.complete and GOOD in second.patch and second.candidates[0]["diff"] == first.candidates[0]["diff"]
    assert second.model_calls == len(model.prompts) == len(set(model.prompts))  # Nothing was asked twice.
    run(repo, SavedAnswers(model, "another team", tmp_path / "answers"))
    assert len(model.prompts) == 2 * second.model_calls
    assert all(f.suffix == ".json" for f in (tmp_path / "answers").iterdir())


def test_a_self_written_test_that_no_patch_passes_does_not_count(repo):
    strict = ISSUE_TEST.replace("\n```", "\n\n\ndef test_type():\n    assert isinstance(discount(200, 10), int)\n```")
    halved = patch(OLD, "    return price - percent / 2")
    other = patch(OLD, "    return price - price * percent / 100")
    model = ScriptedModel(tests=[strict], patches=[halved, GOOD_PATCH, other, other])
    report = run(repo, model)
    assert [c["fixes_issue"] for c in report.candidates] == [False, True, True, True]
    assert report.chosen == 2 and report.confidence == "medium" and "not counting 1 that no patch passes" in report.reason
    assert "Ignore it only if" in model.prompts[-2]  # The model still saw it and could react.

    whole = patch(OLD, "    return int(price - price * percent / 100)")
    report = run(repo, ScriptedModel(tests=[strict], patches=[halved, GOOD_PATCH, other, whole]))
    assert [c["fixes_issue"] for c in report.candidates] == [False, False, False, True]  # So it was possible.
    assert report.chosen == 3 and report.confidence == "high"


def test_a_test_that_every_patch_fails_is_reviewed(repo):
    crashes = ISSUE_TEST.replace("discount(200, 10) == 180", "discount(200) == 180")  # An argument is missing.
    wrong = patch(OLD, "    return price - percent")
    model = ScriptedModel(tests=[crashes], patches=[wrong, wrong, GOOD_PATCH], reviews=[f"It calls it wrongly.\n{ISSUE_TEST}"])
    report = run(repo, model)
    question = model.prompts[-1]
    assert "discount(200) == 180" in question and "missing 1 required positional argument" in question
    assert [c["fixes_issue"] for c in report.candidates] == [False, False, True]  # No second attempt was needed.
    assert report.chosen == 2 and report.confidence == "high" and "discount(200, 10)" in report.issue_test
    assert "corrected it" in report.notes[-1]

    shows_nothing = "```python\ndef test_nothing():\n    pass\n```"
    for review in ("KEEP", shows_nothing):
        model = ScriptedModel(tests=[crashes], patches=[wrong, GOOD_PATCH], reviews=[review])
        report = run(repo, model)
        assert "did not change it" in report.notes[-1] and "discount(200) == 180" in report.issue_test
        assert len(report.candidates) == 4 and report.candidates[3]["revises"] is not None  # The usual second attempt.

    model = ScriptedModel(tests=[crashes], patches=[wrong, wrong, GOOD_PATCH], reviews=[shows_nothing, ISSUE_TEST])
    report = run(repo, model)
    assert "corrected it" in report.notes[-1] and "No test in it fails on the current code" in model.prompts[-1]


def test_equally_good_patches_are_compared_by_a_model(repo):
    other = patch(OLD, "    return price - price * percent / 100")
    model = ScriptedModel(patches=[GOOD_PATCH, GOOD_PATCH, other], verdicts=["Patch 2 reads better.\nBEST: 2"])
    report = run(repo, model)
    assert report.complete and report.chosen == 2 and "price - price" in report.patch
    question = model.prompts[-1]
    assert ISSUE in question and question.count("```diff") == 2  # Equal patches are shown once.

    class Limited(ScriptedModel):
        def ask(self, prompt, *args):
            if "Which patch is the best" in prompt:
                raise ModelError("daily limit")
            return super().ask(prompt, *args)

    report = run(repo, Limited(patches=[GOOD_PATCH, GOOD_PATCH, other]))
    assert not report.complete and report.chosen == 0 and "daily limit" in report.notes[-1]


def candidate(index, normalized="a", diff="+x", **values):
    return Candidate(index, "minimal", ["a.py"], diff=diff, normalized=normalized, **values)


def test_choice_order():
    broken = candidate(0, "a", broken_tests=["t"], fixes_issue=True)
    clean = candidate(1, "b", broken_tests=[], fixes_issue=False)
    assert choose([broken, clean])[0] is clean  # Breaking tests outweighs the issue test.
    fixing = candidate(2, "c", broken_tests=[], fixes_issue=True)
    assert choose([broken, clean, fixing])[0] is fixing
    votes = [candidate(0, "a"), candidate(1, "b", diff="+x\n+y"), candidate(2, "b", diff="+x\n+y")]
    assert choose(votes)[0].index == 1  # Agreement outweighs a smaller diff.
    assert choose([candidate(0, "a", diff="+x\n+y"), candidate(1, "b")])[0].index == 1
    assert choose([Candidate(0, "minimal", [], error="no")])[0] is None


def test_tests_that_demand_the_old_behaviour_do_not_count():
    lazy = candidate(0, "a", broken_tests=[], fixes_issue=False)
    fixes = [candidate(1, "b", broken_tests=["old"], fixes_issue=True), candidate(2, "c", broken_tests=["old", "x"], fixes_issue=True)]
    best, confidence, reason = choose([lazy, *fixes])
    assert best is fixes[0] and confidence == "medium" and "not counting 1 that every patch breaks" in reason


def test_a_single_patch_that_breaks_old_tests_is_left_to_the_judge():
    lazy = candidate(0, "a", broken_tests=[], fixes_issue=False)
    same = [candidate(n, "b", broken_tests=["old"], fixes_issue=True) for n in (1, 2)]
    asked = []

    def judge(rivals):
        asked.append([c.index for c in rivals])
        return rivals[-1]

    best, confidence, reason = choose([lazy, *same], judge)
    assert best is same[0] and asked == [[0, 1]] and confidence == "low" and reason.startswith("breaks 1 existing tests; passes")
    assert choose([lazy, *same])[0] is lazy  # The same patch twice proves nothing about the test.
    careless = candidate(3, "c", broken_tests=list("abcd"), fixes_issue=True)
    assert choose([lazy, careless], judge)[0] is lazy and len(asked) == 1  # Too many to be outdated.
    fixing = candidate(4, "d", broken_tests=[], fixes_issue=True)
    assert choose([lazy, same[0], fixing], judge)[0] is fixing and len(asked) == 1  # Better on every test.


def test_a_judge_decides_only_between_different_patches_with_equal_tests():
    asked = []

    def last(equal):
        asked.append([c.index for c in equal])
        return equal[-1]

    twice = [candidate(0, "a"), candidate(1, "a"), candidate(2, "b")]
    best, _, reason = choose(twice, last)
    assert best.index == 2 and asked == [[0, 2]] and "preferred it to 1 other" in reason
    assert choose(twice, lambda equal: None)[0].index == 0  # Without a verdict the votes count.
    assert choose([candidate(0, "a", broken_tests=["t"]), candidate(1, "b", broken_tests=[])], last)[0].index == 1
    assert choose(twice[:2], last)[0].index == 0 and len(asked) == 1


@pytest.mark.parametrize(("reply", "number"), [("Patch 2 is best.\nBEST: 2", 2), ("**BEST: 1**\nno,\nBEST: **3**", 3), ("Patch 2", 0)])
def test_the_verdict_is_read_from_the_last_line(reply, number):
    assert parse_verdict(reply) == number


@pytest.fixture
def script():
    """scripts/run.py as a module."""
    spec = importlib.util.spec_from_file_location("run_script", Path(__file__).parents[1] / "scripts/run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_issue_files_from_windows(script, tmp_path):
    path = tmp_path / "bug.txt"
    for data in ("a\r\nb".encode("utf-16"), "a\r\nb".encode("utf-8-sig"), b"a\nb"):
        path.write_bytes(data)
        assert script._read_issue(path) == "a\nb"
    for data, problem in ((b"caf\xe9", "not UTF-8"), (b" \n", "empty")):
        path.write_bytes(data)
        with pytest.raises(ValueError, match=problem):
            script._read_issue(path)


def test_a_patch_for_your_own_project_is_shown_and_saved(script, repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(script, "build_models", lambda *_: ScriptedModel())
    (tmp_path / "bug.txt").write_text(ISSUE)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)  # The project is only a part of this repository.
    out = tmp_path / "out"
    assert script.main(["--model", "x:y", "--repo", str(repo), "--issue", str(tmp_path / "bug.txt"), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    command = shlex.split(printed.strip().splitlines()[-1])
    assert GOOD in printed and command[-1] == str(out / "repo-bug.patch")
    subprocess.run(command, cwd=repo, check=True)
    assert GOOD in (repo / "cart.py").read_text()


def test_only_the_code_changes_the_engine_version(script, tmp_path, monkeypatch):
    def commit(name: str) -> str:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(name)
        for command in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", "commit", "-qm", name]):
            subprocess.run(["git", "-C", str(tmp_path), *command], check=True)
        return script._engine_version()

    monkeypatch.setattr(script, "ROOT", tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    first = commit("patchforge/a.py")
    assert len(first) >= 7 and commit("docs/result.json") == first != commit("scripts/run.py")
    (tmp_path / "patchforge/a.py").write_text("changed")
    assert script._engine_version().endswith(" with changes")


def test_results_table_tells_unscored_from_unsolved(script):
    def report(name, complete=True, **official):
        groups = {"fail_to_pass": {"passed": 1, "total": 2}, "pass_to_pass": None}
        return Report(name, "m", {}, patch="+x", complete=complete, engine="abc", official={**groups, **official} if official else None)

    table = script._summary([report("a", resolved=True, infra_failure=False), report("b", resolved=False, infra_failure=False),
                             report("c", resolved=False, infra_failure=True), report("d", complete=False)], 5, True)
    assert [row.split(" | ")[1] for row in table.split("\n") if row[:3] in ("| a", "| b", "| c", "| d")] == [
        "solved", "not solved", "cannot be scored here", "unfinished"]
    assert "Officially solved: 1 of 4" in table and "Without a result yet: 2" in table and "still to run: 1" in table
    assert "Engine version: abc\n" in table and "| 1/2 | - |" in table


def test_only_the_reason_of_a_failure_is_shown():
    nested = "E   ==== ERRORS ====\nE   short test summary info of another run\n"
    output = ("=== FAILURES ===\n___ test_x ___\nt.py:3: in test_x\nE   TypeError: no name\nE   assert 1 == 2\n" + nested
              + "=== warnings summary ===\n" + "a.py:1: old\n" * 500 + "=== short test summary info ===\nFAILED t.py::test_x - T\n")
    run = parse_run(output, 1)
    assert run.failures().endswith(nested.strip()) and "TypeError: no name" in run.failures() and "a.py:1" not in run.failures()
    assert run.error_lines == {"TypeError: no name", "assert 1 == 2", "short test summary info of another run", "==== ERRORS ===="}
    old = parse_run("F.\n== short test summary info ==\nFAIL t.py::test_x\n== FAILURES ==\n__ test_x __\nE   assert 0\n== 1 failed ==\n", 1)
    assert old.failures().startswith("FAILURES") and "assert 0" in old.failures() and old.failed == {"t.py::test_x"}
    assert "no tests ran" in parse_run("no tests ran in 0.01s", 5).failures()
    twice = [parse_run(f"= FAILURES =\nE   assert <A object at {address}>\n", 1) for address in ("0x7f2c29782df0", "0x7f36f63c1190")]
    assert twice[0].failures() == twice[1].failures() and twice[0].error_lines == twice[1].error_lines == {"assert <A object at 0x...>"}


@pytest.mark.parametrize(("body", "problem"), [
    ("    assert discount(200, 10) == 180", ""),
    ("    pytest.skip('later')", "No test in it fails"),
    ("    open('/no/such/file')", "because of the computer"),  # Just like an existing test.
    ("    open('/no/such/file')\n\n\ndef test_b():\n    assert discount(200, 10) == 180", ""),
    ("    assert Cart(200).total(10) == 180", "neither imports nor defines: Cart"),
    ("    raise OSError(-3, 'Temporary failure in name resolution')", "needs the internet"),
    ("    assert datetime.now() == discount(200, 10)", "neither imports nor defines: datetime"),  # Not repaired by "import datetime".
])
def test_a_test_for_the_issue_must_fail_because_of_the_bug(repo, body, problem):
    (repo / "test_cart.py").write_text(TEST + "\n\ndef test_file():\n    open('/no/such/file')\n")
    evidence = Evidence(LocalTestRunner(repo, allow_host_execution=True), "toy", ["test_cart.py"], [])
    evidence.run_original(1)
    answer = evidence.use_issue_test(f"import pytest\n\nfrom cart import discount\n\n\ndef test_a():\n{body}\n")
    assert problem in answer and bool(answer) == bool(problem) == (evidence.issue_test is None)


def test_a_forgotten_import_is_added(repo):
    evidence = Evidence(LocalTestRunner(repo, allow_host_execution=True), "toy", ["test_cart.py"], [])
    code = "from __future__ import annotations\nfrom cart import discount\n\ndef test_a():\n    assert math.isclose(discount(200, 10), 180)\n"
    assert not evidence.use_issue_test(code) and "annotations\nimport math\nfrom cart" in evidence.issue_test.code
    assert evidence.known_errors == frozenset() and "NameError" not in evidence.run_issue_test(candidate(0)).output


def test_names_a_test_does_not_define():
    code = """
import os
from a import b as c

LIMIT = 1

class TestIt:
    size = LIMIT

    def test_a(self, tmp_path):
        global made
        made = [n for n in range(3) if n]
        try:
            os.remove(tmp_path)
        except OSError as error:
            print(error, __file__, c)
        with open(tmp_path) as file:
            Path(file).touch(self.size)

def test_b():
    def inner():
        return later
    later = 1
    return inner(), made, tmp_path
"""
    assert undefined_names(code) == {"Path", "tmp_path"}
    assert undefined_names(code + "from b import *\n") == undefined_names("def broken(:") == set()


def test_the_judge_sees_test_results_only_if_they_differ():
    clean = candidate(0, "a", diff="+x\n" * 9000, broken_tests=[], fixes_issue=False, issue_output="E   still wrong\n" * 900)
    other = candidate(1, "b", broken_tests=["old"], fixes_issue=True, broken_output="E   old behaviour")
    prompt = judge_prompt(ISSUE, [clean, other], 20000)
    assert "fails the test written from the issue. It breaks no old test." in prompt and len(prompt) < 20000 + 2500
    assert "passes the test written from the issue. It breaks 1 old tests.\nE   old behaviour" in prompt
    same = candidate(2, "c", broken_tests=[], fixes_issue=False, issue_output="E   also wrong")
    assert "Test results" not in judge_prompt(ISSUE, [clean, same], 20000)


def test_only_the_summary_counts_as_results():
    output = ("PASSED fake.py::printed_by_a_test\n=== short test summary info ===\nPASSED a.py::t[x y]\n"
              "FAILED a.py::u - no\nFAILED a.py::T::v[a - b] - assert x[0] - 1\nFAILED a.py::old_pytest\n")
    result = parse_run(output, 1)
    assert result.passed == {"a.py::t[x y]"} and result.tests_ran and not result.all_passed
    assert result.failed == {"a.py::u", "a.py::T::v[a - b]", "a.py::old_pytest"}
    assert not TestRun(frozenset(), 2, "").tests_ran
    for not_loaded in ("ERROR a.py - ImportError: no", "FAILED a.py", "FAILED a.py - no", "FAIL a.py"):  # New and old versions.
        assert not parse_run(f"=== short test summary info ===\nFAILED b.py::t - no\n{not_loaded}\n", 1).tests_ran


def test_local_runner_needs_permission_and_paths_cannot_escape(repo):
    with pytest.raises(PermissionError):
        LocalTestRunner(repo)
    with pytest.raises(ValueError):
        _tar({"../evil.py": "x"})


def test_missing_docker_program_is_a_check_error(monkeypatch):
    monkeypatch.setenv("PATCHFORGE_DOCKER_COMMAND", "patchforge-no-such-docker")
    with pytest.raises(CheckError):
        DockerTestRunner("image").run({}, ["t.py"])


def test_an_old_pytest_without_the_newest_option_still_runs(tmp_path, monkeypatch):
    fake = tmp_path / "docker.py"
    fake.write_text("""import sys
if "run" in sys.argv:
    if "--show-capture=no" in sys.argv:
        print("pytest.py: error: unrecognized arguments: --show-capture=no", file=sys.stderr)
        sys.exit(4)
    print("=== short test summary info ===\\nPASSED t.py::test_a\\nFAIL t.py::test_b")
    sys.exit(1)
""")
    monkeypatch.setenv("PATCHFORGE_DOCKER_COMMAND", f"{sys.executable} {fake}")
    run = DockerTestRunner("image").run({}, ["t.py"])
    assert run.passed == {"t.py::test_a"} and run.failed == {"t.py::test_b"} and run.tests_ran


def test_image_name():
    assert DockerTestRunner.image_for("pytest-dev__pytest-5692") == "swebench/sweb.eval.x86_64.pytest-dev_1776_pytest-5692:latest"


@pytest.fixture
def server():
    """A local model service; each request takes the next (status, pieces) reply. A number is a pause."""
    replies, requests = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append({"path": self.path, **json.loads(self.rfile.read(int(self.headers["Content-Length"])))})
            status, pieces = replies.pop(0)
            self.send_response(status)
            self.end_headers()
            for piece in pieces:
                if isinstance(piece, (int, float)):
                    time.sleep(piece)
                    continue
                try:
                    self.wfile.write(piece.encode())
                    self.wfile.flush()
                except OSError:  # The client gave up, as it should.
                    return

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{http.server_port}", replies=replies, requests=requests)
    http.shutdown()
    http.server_close()


def event(content="", **more):
    choice = {"index": 0, "delta": {"content": content}, "finish_reason": more.pop("finish", None)}
    return f"data: {json.dumps({'choices': [choice], **more})}\n\n"


def test_ollama_receives_the_context_size(server):
    server.replies.append((200, [
        json.dumps({"message": {"content": "h"}}) + "\n",
        json.dumps({"message": {"content": "i"}, "done_reason": "length", "prompt_eval_count": 7, "eval_count": 2}) + "\n",
    ]))
    answer = OllamaModel("local", "m", 8192, server.url.removeprefix("http://")).ask("p", max_tokens=5)
    assert answer == Answer("hi", "local", 7, 2, cut_off=True)
    sent = server.requests[0]
    assert sent["path"] == "/api/chat" and sent["options"] == {"num_ctx": 8192, "num_predict": 5, "temperature": 0.0}


def test_hosted_answer_is_put_together_from_the_stream(server):
    usage = {"prompt_tokens": 9, "completion_tokens": 3}
    halves = [event("fixed \ud83d"), event("\ude00")]  # One character in two parts.
    server.replies.append((200, [": keep-alive\n\n", *halves, event("\ud83d."), event(finish="stop", usage=usage), "data: [DONE]\n\n"]))
    answer = HostedModel("x", "m", server.url, "k").ask("caf\udce9", system="s")
    assert answer == Answer("fixed \U0001f600\ufffd.", "x", 9, 3)
    assert server.requests[0]["path"] == "/chat/completions"
    assert [m["content"] for m in server.requests[0]["messages"]] == ["s", "caf?"]


def test_a_stuck_model_is_given_up_on(server):
    model = HostedModel("x", "m", server.url, "k", start_s=0.3, limit_s=0.6)
    server.replies.append((200, [": keep-alive\n\n", 0.1] * 10))  # Alive but never answering.
    with pytest.raises(ModelSlow, match="no answer in time"):
        model.ask("p")
    server.replies.append((200, [event("a"), 0.1] * 10))  # Answering without end.
    with pytest.raises(ModelSlow, match="no complete answer in time"):
        model.ask("p")
    server.replies.append((200, [1]))  # Nothing at all.
    with pytest.raises(ModelSlow):
        model.ask("p")


def test_an_answer_that_is_all_thinking_counts_as_no_answer(server):
    little, off = {"effort": "low"}, {"enabled": False}
    server.replies += [
        (200, [event(finish="length")]),
        (200, [event("half"), event(finish="length")]),
        (400, ["Reasoning is mandatory for this endpoint"]),
        (200, [event("ok"), event(finish="stop")]),
    ]
    model = HostedModel("x", "m", server.url, "k", options={"reasoning": little})
    with pytest.raises(ModelSlow, match="for thinking"):
        model.ask("p")
    assert model.ask("p") == Answer("half", "x", cut_off=True)
    with pytest.raises(ModelSlow, match="mandatory"):  # It stays in the team, thinking a little again.
        model.ask("p")
    assert model.ask("p").text == "ok"
    server.replies.append((200, [event(finish="length")]))
    with pytest.raises(ModelSlow, match="for thinking"):
        model.ask("p")
    server.replies.append((200, [event("ok"), event(finish="stop")]))
    model.ask("p")
    assert [r["reasoning"] for r in server.requests] == [little, off, off, little, little, little]


def test_thinking_written_into_the_answer_is_removed(server):
    server.replies += [
        (200, [event("<thought>maybe\n<<<<<<< SEARCH"), event("</thought>\nok <think>"), event(finish="stop")]),
        (200, [event("<think>still going"), event(finish="length")]),
    ]
    model = HostedModel("x", "m", server.url, "k")
    assert model.ask("p").text == "ok <think>"
    with pytest.raises(ModelSlow, match="for thinking"):
        model.ask("p")


def test_errors_are_sorted_into_temporary_and_final(server):
    model = HostedModel("x", "m", server.url, "k")
    for status, body, kind in [
        (429, "rate-limited upstream", ModelBusy),
        (429, '{"error": {"message": "Provider error", "code": 429, "metadata": {"raw": "m is busy"}}}', ModelBusy),
        (429, '{"error": {"message": "Rate limit exceeded: free-models-per-day"}}', DailyLimit),
        (503, "overloaded", ModelBusy),
        (429, "limit: free-models-per-day", DailyLimit),
        (401, "bad key", ModelError),
        (400, '[{"error": {"code": 400, "message": "Please pass a valid API key"}}]', ModelError),
        (400, "Unknown setting in the question 'Why is the daily report empty?'", ModelError),
        (200, 'data: {"error": {"code": 502, "message": "upstream"}}\n', ModelBusy),
        (200, event("It broke off in the mid"), ModelBusy),
        (200, 'data: {"error": {"code": 400, "message": "too long"}}\n', ModelError),
        (200, "", ModelBusy),
    ]:
        server.replies.append((status, [body]))
        with pytest.raises(ModelError) as error:
            model.ask("p")
        assert type(error.value) is kind, body
        if "m is busy" in body:
            assert str(error.value) == "x: HTTP 429: m is busy"
        if "valid API key" in body:
            assert str(error.value) == "x: HTTP 400: Please pass a valid API key"


def test_the_message_says_which_limit_was_reached(server):
    text = ("You exceeded your current quota, please check your plan and billing details. For more information on this error, "
            "head to: https://aistudio.google.com/docs/rate-limits. To monitor your current usage, head to: "
            "https://aistudio.google.com/rate-limit. \n* Quota exceeded for metric: "
            "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 20, model: gemini-3.6-flash, "
            "description: Generate content requests per day limit exceeded on Free Tier. See "
            "https://aistudio.google.com/docs/rate-limits.\nPlease retry in 19h35m30.618699565s.")
    details = [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]
    server.replies.append((429, [json.dumps([{"error": {"code": 429, "message": text, "details": details}}])]))
    with pytest.raises(DailyLimit) as error:
        HostedModel("x", "m", server.url, "k").ask("p")
    message = str(error.value)
    assert message.startswith("x: HTTP 429: Quota exceeded for metric: generativelanguage") and len(message) <= 220
    assert "limit: 20, model: gemini-3.6-flash" in message and "requests per day" in message


def test_official_report_is_summarised():
    from patchforge.score import read_report

    entry = {"patch_successfully_applied": True, "resolved": False, "tests_status": {
        "FAIL_TO_PASS": {"success": ["a"], "failure": ["b"]}, "PASS_TO_PASS": {"success": ["c"], "failure": []}}}
    result = read_report(entry)
    assert result["fail_to_pass"] == {"passed": 1, "total": 2, "failed": ["b"]}
    assert result["pass_to_pass"]["total"] == 1 and not result["resolved"] and not result["infra_failure"]


def test_not_solved_is_only_believed_where_the_reference_fix_passes(monkeypatch):
    from patchforge import score

    def entry(resolved, failed=()):
        return {**score.read_report({"resolved": resolved}), "fail_to_pass": {"passed": 0, "total": 1, "failed": list(failed)}}

    def result(patch, reference):
        monkeypatch.setattr(score, "_run_harness", lambda i, p, *rest: reference if p is None else patch)
        return score.official_score("task", "diff", "data", "folder")

    assert result(entry(True), None)["resolved"]
    assert not result(entry(False, ["t"]), entry(True))["infra_failure"]
    offline = result(entry(False, ["t"]), entry(False, ["needs_internet"]))
    assert offline["infra_failure"] and "needs_internet" in offline["error"]


def test_engine_does_not_import_the_scorer_or_the_old_engines():
    code = "import sys, patchforge.runner; print([m for m in sys.modules if m.startswith('patchforge.')])"
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert "patchforge.runner" in loaded and "score" not in loaded and "tasks" not in loaded


class Clock:
    """Time that passes only when somebody waits."""

    def __init__(self):
        self.now, self.slept = 1000.0, 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.slept += seconds


class Fake:
    """Raises its errors one after another, then answers. ``during`` is called once, while it is being asked."""

    def __init__(self, name, *errors, took=0.0):
        self.name, self.errors, self.took, self.calls = name, list(errors), took, 0
        self.clock = self.during = None

    def ask(self, *args):
        self.calls += 1
        self.clock.now += self.took
        during, self.during = self.during, None
        if during:
            during()
        if self.errors:
            raise self.errors.pop(0)
        return Answer("ok", self.name)


def team_of(*models):
    clock = Clock()
    for model in models:
        model.clock = clock
    return ModelTeam(list(models), clock.sleep, clock), clock


def test_a_lost_connection_is_not_the_end_of_a_hosted_model():
    nowhere = "http://127.0.0.1:9"  # Nothing listens there.
    with pytest.raises(ModelBusy):
        HostedModel("gemini:m", "m", nowhere, "k").ask("p")
    with pytest.raises(ModelError) as error:
        OllamaModel("ollama:m", "m", 8192, nowhere).ask("p")
    assert not isinstance(error.value, ModelBusy)  # A local service will not start by itself.


def reply(team, first=0):
    """Who answers a question, or why nobody does."""
    try:
        return team.ask("p", first=first).model
    except ModelError as exc:
        return str(exc)


def test_team_uses_another_model_before_it_waits():
    team, clock = team_of(Fake("a", ModelBusy("429")), Fake("b"))
    assert reply(team) == "b" and clock.slept == 0
    clock.now += 60
    assert [reply(team, first=n) for n in range(3)] == ["a", "b", "a"]


def test_a_model_gets_one_question_at_a_time(caplog):
    caplog.set_level("INFO")
    heard = []
    a = Fake("a")
    team, clock = team_of(a, Fake("b", ModelBusy("503")))
    a.during = lambda: heard.append(reply(team))
    assert reply(team) == "a" and heard == ["b"] and clock.slept == 30 and a.calls == 1

    alone = Fake("alone")
    team, clock = team_of(alone)
    alone.during = lambda: heard.append(reply(team))
    assert reply(team) == "alone" and alone.calls == 1
    assert heard == ["b", "No model was available."] and clock.slept == 1800  # It could have become free any moment.
    assert "every model is busy" not in caplog.text
    assert reply(team) == "alone"


def test_a_busy_model_rests_longer_each_time_and_all_questions_know(caplog):
    caplog.set_level("INFO")
    team, clock = team_of(Fake("only", *[ModelBusy("429")] * 4))
    assert reply(team) == "only" and clock.slept == 30 + 60 + 120 + 240
    assert caplog.text.count("every model is busy; waiting") == 1

    busy = Fake("busy", *[ModelBusy("503")] * 9)
    team, clock = team_of(busy, Fake("other"))
    for calls, rest in enumerate([30, 60, 120, 240, 480, 960, 1920, 3600, 3600], 1):
        assert reply(team) == "other" and busy.calls == calls
        clock.now += rest - 1
        assert reply(team) == "other" and busy.calls == calls
        clock.now += 1
    assert reply(team) == "busy"
    busy.errors = [ModelBusy("503")]
    assert reply(team) == "other"
    clock.now += 30  # Its answer made it start again with a short rest.
    assert reply(team) == "busy"


def test_a_model_rests_three_times_as_long_as_it_wasted():
    slow = Fake("slow", ModelSlow("late"), took=120)
    team, clock = team_of(slow, Fake("good"))
    assert reply(team) == "good" and slow.calls == 1
    clock.now += 350
    assert reply(team) == "good" and slow.calls == 1
    clock.now += 20
    assert reply(team) == "slow"

    team, clock = team_of(Fake("slow", ModelSlow("late"), took=11))
    assert reply(team) == "slow" and clock.slept == 34  # It looks for a free model every 2 seconds.


def test_team_gives_up_in_the_end():
    bad, good = Fake("bad", ModelError("401")), Fake("good")
    team, clock = team_of(bad, good)
    assert [reply(team) for _ in range(2)] == ["good"] * 2 and bad.calls == 1 and team.models == [good]
    for errors, calls, slept in [
        ([ModelError("401")], 1, 0),
        ([ModelSlow("late")] * 9, 2, 30),  # Every slow answer uses up quota.
        ([ModelBusy("503")] * 99, 6, 930),  # The next rest would end after more than 1800 seconds.
    ]:
        model = Fake("a", *errors)
        team, clock = team_of(model)
        assert reply(team) == str(errors[0]) and (model.calls, clock.slept) == (calls, slept)


def test_a_daily_limit_is_a_long_rest():
    # Google had passed the question on to a model that had reached its limit.
    limit = DailyLimit("limit: 20, model: gemini-3.6-flash")
    passed_on = Fake("gemini-3.5-flash", limit)
    team, clock = team_of(passed_on, Fake("other", ModelBusy("503")))
    assert reply(team) == "other" and clock.slept == 30  # One of them may still answer, so waiting makes sense.
    clock.now += 3569
    assert reply(team) == "other" and passed_on.calls == 1
    clock.now += 1
    assert reply(team) == "gemini-3.5-flash"


def test_team_stops_when_every_model_has_reached_its_daily_limit():
    a, b = Fake("a", DailyLimit("20 per day")), Fake("b", DailyLimit("50 per day"))
    team, clock = team_of(a, Fake("bad", ModelError("401")), b)
    assert [reply(team) for _ in range(2)] == ["Every model has reached its daily limit. 50 per day"] * 2
    assert a.calls == b.calls == 1 and clock.slept == 0  # Waiting minutes cannot help.

    clock.now += 3600  # Perhaps it is a new day now.
    heard, b.errors = [], [DailyLimit("50 per day")]
    a.during = lambda: heard.append(reply(team))
    assert reply(team) == "a" and heard == ["50 per day"] and clock.slept == 1800  # It waited for a, which was answering.
    a.errors = [ModelBusy("503")]
    assert reply(team) == "a" and clock.slept == 1800 + 30


def test_a_model_is_free_again_after_an_unexpected_error():
    team, clock = team_of(Fake("a", KeyError("a bug")))
    with pytest.raises(KeyError):
        team.ask("p")
    assert reply(team) == "a" and clock.slept == 0


def test_threads_never_ask_a_model_two_questions_at_once():
    class Strict(Fake):
        def ask(self, *args):
            assert self.turn.acquire(blocking=False), "asked while it was answering"
            time.sleep(0.001)
            self.turn.release()
            return super().ask(*args)

    def fast_clock():
        time.sleep(0.0001)  # Lets another thread in while the team is choosing a model.
        return time.monotonic() * 100

    good, busy, wrong = Strict("good"), Strict("busy", *[ModelBusy("503")] * 99), Strict("wrong", ModelError("401"))
    team, _ = team_of(busy, wrong, good)
    for model in team.models:
        model.turn = threading.Lock()
    team.sleep, team.clock = lambda s: time.sleep(s / 100), fast_clock
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda n: reply(team, first=n), range(100))) == ["good"] * 100
    assert team.models == [busy, good] and wrong.calls == 1


def test_a_local_model_is_asked_one_question_at_a_time():
    assert ModelTeam([Fake("a"), Fake("b")]).at_once == 2
    assert build_models(["ollama:m", "ollama:n"], 8192).at_once == 1


def test_unknown_model_names_are_rejected():
    for name in ("qwen", "ollama:", "nope:model"):
        with pytest.raises(ValueError):
            build_models([name], 8192)
