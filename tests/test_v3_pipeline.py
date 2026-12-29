"""V3: checking, choosing, model calls and the whole pipeline with a scripted model."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from patchforge.v3.checks import (
    CheckError,
    DockerTestRunner,
    LocalTestRunner,
    TestRun,
    _tar,
    parse_run,
)
from patchforge.v3.choose import Candidate, choose
from patchforge.v3.models import (
    Answer,
    HostedModel,
    ModelBusy,
    ModelError,
    ModelSlow,
    ModelTeam,
    OllamaModel,
    build_models,
)
from patchforge.v3.runner import RepairTask, V3Config, V3Report, V3Runner
from patchforge.v3.snapshot import RepoSnapshot

CART = "def discount(price, percent):\n    return price * percent / 100\n\n\ndef label(price):\n    return f'{price} EUR'\n"
TEST = "from cart import discount, label\n\n\ndef test_label():\n    assert label(3) == '3 EUR'\n\n\ndef test_zero():\n    assert discount(0, 10) == 0\n"
ISSUE = "discount() returns the discount instead of the reduced price. discount(200, 10) should be 180."
ISSUE_TEST = "```python\nfrom cart import discount\n\n\ndef test_reduced_price():\n    assert discount(200, 10) == 180\n```"
OLD = "    return price * percent / 100"
GOOD = "    return price * (100 - percent) / 100"


def patch(search, replace):
    return f"### cart.py\n<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE"


class ScriptedModel:
    """Answers each kind of prompt from its own list; the last answer repeats."""

    def __init__(self, picks=("cart.py::discount",), tests=(ISSUE_TEST,), patches=(patch(OLD, GOOD),)):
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
    return V3Runner(model, "scripted", runner, V3Config(**{"candidates": 3, **config})).run(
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


def test_missing_docker_still_yields_a_patch(repo):
    class NoDocker:
        def run(self, changes, test_files):
            raise CheckError("Docker did not answer")

    report = V3Runner(ScriptedModel(), "scripted", NoDocker(), V3Config(candidates=1)).run(
        RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
    assert report.patch and report.confidence == "low" and "Docker did not answer" in report.notes[0]


def test_model_outage_is_reported(repo, tmp_path):
    class Down:
        def ask(self, *args, **kwargs):
            raise ModelError("HTTP 401")

    report = V3Runner(Down(), "down").run(RepairTask("toy", ISSUE), RepoSnapshot.from_dir(repo))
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
    assert V3Report.load(tmp_path / "out", "toy") == report and V3Report.load(tmp_path, "toy") is None


def test_engine_never_sees_benchmark_answers(repo):
    row = {"instance_id": "toy", "problem_statement": ISSUE, "repo": "a/b", "base_commit": "c", "hints_text": "SECRET",
           "FAIL_TO_PASS": '["SECRET"]', "PASS_TO_PASS": '["SECRET"]', "patch": "SECRET", "test_patch": "SECRET"}
    model = ScriptedModel()
    report = V3Runner(model, "scripted").run(RepairTask.from_row(row), RepoSnapshot.from_dir(repo))
    assert report.patch
    assert "SECRET" not in "".join(model.prompts) + json.dumps(report.candidates)


def test_prompts_fit_the_context_window(tmp_path):
    folder = tmp_path / "big"
    folder.mkdir()
    for n in range(8):
        body = "\n\n".join(f"def discount_{i}(price):\n    return price * {i}" for i in range(900))
        (folder / f"cart{n}.py").write_text(body + "\n")
    model = ScriptedModel(patches=["x" * 20000])
    config = V3Config()
    V3Runner(model, "scripted", None, config).run(RepairTask("big", "discount price " * 5000), RepoSnapshot.from_dir(folder))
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
    model = HostedModel("x", "m", server.url, "k", limit_s=0.3)
    server.replies.append((200, [": keep-alive\n\n", 0.1] * 10))  # Alive but never answering.
    with pytest.raises(ModelSlow, match="no complete answer"):
        model.ask("p")
    server.replies.append((200, [1]))  # Nothing at all.
    with pytest.raises(ModelSlow):
        model.ask("p")


def test_errors_are_sorted_into_temporary_and_final(server):
    model = HostedModel("x", "m", server.url, "k")
    for status, body, busy in [
        (429, "rate-limited upstream", True),
        (503, "overloaded", True),
        (429, "limit: free-models-per-day", False),
        (401, "bad key", False),
        (200, 'data: {"error": {"code": 502, "message": "upstream"}}\n', True),
        (200, 'data: {"error": {"code": 400, "message": "too long"}}\n', False),
        (200, "", True),
    ]:
        server.replies.append((status, [body]))
        with pytest.raises(ModelError) as error:
            model.ask("p")
        assert isinstance(error.value, ModelBusy) is busy, body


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
    assert (bad.calls, slow.calls, len(waits)) == (1, 2, 3)

    waits.clear()
    with pytest.raises(ModelError, match="per-day"):
        ModelTeam([Fake("a", ModelError("free-models-per-day"))], sleep=waits.append).ask("p")
    with pytest.raises(ModelError, match="late"):
        ModelTeam([Fake("a", *[ModelSlow("late")] * 9)], sleep=waits.append).ask("p")
    assert waits == [10]


def test_unknown_model_names_are_rejected():
    for name in ("qwen", "ollama:", "nope:model"):
        with pytest.raises(ValueError):
            build_models([name], 8192)
