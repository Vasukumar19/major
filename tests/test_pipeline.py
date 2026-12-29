"""checking, choosing, model calls and the whole pipeline with a scripted model."""
import json
import subprocess
import sys
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from patchforge.checks import (
    CheckError,
    DockerTestRunner,
    LocalTestRunner,
    TestRun,
    _tar,
    parse_run,
)
from patchforge.choose import Candidate, choose
from patchforge.finder import CodeUnit
from patchforge.models import (
    Answer,
    HostedModel,
    ModelBusy,
    ModelError,
    ModelSlow,
    ModelTeam,
    OllamaModel,
    build_models,
)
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

    def __init__(self, picks=("cart.py::discount",), tests=(ISSUE_TEST,), patches=(GOOD_PATCH,)):
        self.answers = {"pick": list(picks), "test": list(tests), "patch": list(patches)}
        self.prompts = []

    def ask(self, prompt, system="", max_tokens=2048, temperature=0.0, first=0):
        self.prompts.append(prompt)
        kind = "pick" if "List 1 to 5" in prompt else "test" if "Write a pytest file" in prompt else "patch"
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
    shown = [files for _, files in runner._plan([pick], ["a.py", "b.py", "c.py", "d.py"])]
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


def test_test_writer_is_told_why_its_test_was_refused(repo):
    passes = "```python\ndef test_x():\n    assert True\n```"
    no_fixture = "```python\ndef test_x(nope):\n    assert False\n```"
    model = ScriptedModel(tests=[passes, no_fixture, ISSUE_TEST])
    report = run(repo, model, issue_test_tries=3)
    asked = [p for p in model.prompts if "Write a pytest file" in p]
    assert "def discount(price, percent)" in asked[0]
    assert "passes on the current code" in asked[1] and "fixture 'nope' not found" in asked[2]
    assert "test_reduced_price" in report.issue_test


def test_random_test_failures_are_not_blamed_on_the_patch(repo):
    class Flaky:
        calls = 0

        def run(self, changes, test_files):
            self.calls += 1
            alone = "::" in test_files[0]
            return TestRun(frozenset({"a::t", "a::u"} if alone or not changes else {"a::u"}), 0, "")

    report = Runner(ScriptedModel(), "scripted", Flaky(), Config(candidates=1)).run(
        RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert report.candidates[0]["broken_tests"] == [] and report.confidence == "medium"


def test_missing_docker_still_yields_a_patch(repo):
    class NoDocker:
        def run(self, changes, test_files):
            raise CheckError("Docker did not answer")

    report = Runner(ScriptedModel(), "scripted", NoDocker(), Config(candidates=1)).run(
        RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert report.patch and report.confidence == "low" and "Docker did not answer" in report.notes[0]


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
            return TestRun(frozenset() if changes else frozenset({"a::t"}), 1, log, errors=self.errors)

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
        assert report.model_calls == (9 if errors == 0 else 13)
        assert max(map(len, model.prompts)) <= config.prompt_chars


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


def test_only_the_summary_counts_as_results():
    output = "PASSED fake.py::printed_by_a_test\n=== short test summary info ===\nPASSED a.py::t[x y]\nFAILED a.py::u - no\n"
    result = parse_run(output, 1)
    assert result.passed == {"a.py::t[x y]"} and result.tests_ran and not result.all_passed
    assert not TestRun(frozenset(), 2, "").tests_ran


def test_local_runner_needs_permission_and_paths_cannot_escape(repo):
    with pytest.raises(PermissionError):
        LocalTestRunner(repo)
    with pytest.raises(ValueError):
        _tar({"../evil.py": "x"})


def test_missing_docker_program_is_a_check_error(monkeypatch):
    monkeypatch.setenv("PATCHFORGE_DOCKER_COMMAND", "patchforge-no-such-docker")
    with pytest.raises(CheckError):
        DockerTestRunner("image").run({}, ["t.py"])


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
    server.replies.append((200, [": keep-alive\n\n", event("fi"), event("xed"), event(finish="stop", usage=usage), "data: [DONE]\n\n"]))
    answer = HostedModel("x", "m", server.url, "k").ask("caf\udce9", system="s")
    assert answer == Answer("fixed", "x", 9, 3)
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
    for status, body, busy in [
        (429, "rate-limited upstream", True),
        (429, '{"error": {"message": "Provider error", "code": 429, "metadata": {"raw": "m is busy"}}}', True),
        (429, '{"error": {"message": "Rate limit exceeded: free-models-per-day"}}', False),
        (503, "overloaded", True),
        (429, "limit: free-models-per-day", False),
        (401, "bad key", False),
        (400, '[{"error": {"code": 400, "message": "Please pass a valid API key"}}]', False),
        (200, 'data: {"error": {"code": 502, "message": "upstream"}}\n', True),
        (200, 'data: {"error": {"code": 400, "message": "too long"}}\n', False),
        (200, "", True),
    ]:
        server.replies.append((status, [body]))
        with pytest.raises(ModelError) as error:
            model.ask("p")
        assert isinstance(error.value, ModelBusy) is busy, body
        if "m is busy" in body:
            assert str(error.value) == "x: HTTP 429: m is busy"
        if "valid API key" in body:
            assert str(error.value) == "x: HTTP 400: Please pass a valid API key"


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


class Fake:
    def __init__(self, name, *errors):
        self.name, self.errors, self.calls = name, list(errors), 0

    def ask(self, *args):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return Answer("ok", self.name)


def test_team_uses_another_model_before_it_waits():
    waits = []
    a, b = Fake("a", ModelBusy("429"), ModelBusy("429")), Fake("b", ModelBusy("503"))
    team = ModelTeam([a, b], sleep=waits.append)
    assert team.ask("p").model == "b" and waits == [10]  # Both busy once; then b was free first.
    assert [team.ask("p", first=n).model for n in range(3)] == ["a", "b", "a"]


def test_team_drops_a_model_that_cannot_work_and_stops_asking_a_slow_one():
    waits = []
    bad, slow, good = Fake("bad", ModelError("401")), Fake("slow", *[ModelSlow("late")] * 9), Fake("good", *[ModelBusy("429")] * 3)
    assert ModelTeam([bad, slow, good], sleep=waits.append).ask("p").model == "good"
    assert (bad.calls, slow.calls, len(waits)) == (1, 1, 3)

    waits.clear()
    with pytest.raises(ModelError, match="per-day"):
        ModelTeam([Fake("a", ModelError("free-models-per-day"))], sleep=waits.append).ask("p")
    with pytest.raises(ModelError, match="late"):
        ModelTeam([Fake("a", *[ModelSlow("late")] * 9)], sleep=waits.append).ask("p")
    assert waits == [10]


def test_team_remembers_a_slow_model_and_asks_it_only_after_waiting():
    waits = []
    slow, quick = Fake("slow", ModelSlow("late")), Fake("quick", ModelBusy("429"))
    team = ModelTeam([slow, quick], sleep=waits.append)
    assert team.ask("p").model == "quick" and (slow.calls, waits) == (1, [10])
    quick.errors = [ModelBusy("429")] * 2
    assert team.ask("p", first=1).model == "quick" and (slow.calls, waits) == (1, [10, 10, 30])
    waits.clear()
    quick.errors = [ModelBusy("429")] * 9
    assert team.ask("p").model == "slow" and waits == [10, 30, 60]

    waits.clear()
    team._rests_until.clear()  # Fifteen minutes later it is asked in its normal turn.
    quick.errors, slow.errors = [], [ModelBusy("503"), ModelBusy("503")]
    team._LATE_S = -1  # A refusal that took long also means rest.
    assert team.ask("p").model == "quick" and slow.calls == 3
    assert team.ask("p").model == "quick" and slow.calls == 3


def test_a_local_model_is_asked_one_question_at_a_time():
    assert ModelTeam([Fake("a"), Fake("b")]).at_once == 2
    assert build_models(["ollama:m", "ollama:n"], 8192).at_once == 1


def test_unknown_model_names_are_rejected():
    for name in ("qwen", "ollama:", "nope:model"):
        with pytest.raises(ValueError):
            build_models([name], 8192)
