"""finding code and applying model edits."""
import subprocess

import pytest

from patchforge import prompts
from patchforge.edits import Edit, apply_edits, normalized, parse_edits, unified_diff
from patchforge.finder import Finder, list_units, tokenize
from patchforge.snapshot import RepoSnapshot

CART = '''import math


class Cart:
    """Holds items."""

    def __init__(self):
        self.items = []

    @property
    def total(self):
        return sum(self.items)

    def apply_discount(self, percent):
        return self.total * percent / 100


def round_up(value):
    return math.ceil(value)
'''
FILES = {
    "shop/cart.py": CART,
    "shop/mail.py": "def send_mail(address):\n    return address\n",
    "tests/test_cart.py": "def test_discount():\n    assert True\n",
    "tests/test_mail.py": "def test_mail():\n    assert True\n",
    "setup.py": "discount = 'discount discount discount'\n",
}


def test_finder_ranks_matching_source_and_ignores_tests_and_setup():
    ranked = [r.path for r in Finder(RepoSnapshot(FILES)).rank_files("Cart discount is wrong")]
    assert ranked == ["shop/cart.py", "shop/mail.py"]


def test_each_clue_lifts_the_right_file():
    filler = "\n".join(f"def helper_{i}(value):\n    return value + {i}\n" for i in range(40))
    files = {
        "lib/loader.py": filler + "\ndef parse_header(text):\n    return text.strip()\n",
        "lib/notes.py": "# parse_header parse_header header text strip wrong\nHEADER = 1\n",
        "lib/core/query.py": "def run(value):\n    return value\n",
        "lib/query.py": "def run(value):\n    return value\n",
        "lib/zebra.py": "def stripe():\n    return 1\n",
    }
    finder = Finder(RepoSnapshot(files))

    def first(issue):
        return finder.rank_files(issue)[0].path

    assert first("`parse_header` gives the wrong text") == "lib/loader.py"  # Defines it; notes.py only mentions it.
    trace = 'File "/usr/lib/python3/site-packages/lib/zebra.py", line 1\nFile "/usr/lib/python3/site-packages/{}", line 2, in run'
    assert first(trace.format("lib/core/query.py")) == "lib/core/query.py"
    assert first(trace.format("lib/query.py")) == "lib/query.py"
    assert first("C:\\python\\lib\\core\\query.py fails") == "lib/core/query.py"


def test_an_empty_or_unrelated_issue_still_ranks_every_file():
    for issue in ("", "???", "nothing.py here"):
        assert len(Finder(RepoSnapshot(FILES)).rank_files(issue)) == len(RepoSnapshot(FILES).source_paths)
    assert Finder(RepoSnapshot({})).rank_files("cart") == []


def test_test_files_named_after_the_target_come_first():
    finder = Finder(RepoSnapshot(FILES))
    assert finder.rank_tests("discount", ["shop/mail.py"])[0] == "tests/test_mail.py"


TEST_FILES = dict.fromkeys([
    "pkg/core/tests/test_base.py", "pkg/svm/tests/test_bounds.py", "pkg/svm/tests/test_svm.py",
    "tests/test_mail.py", "tests/test_util_typing.py",
], "def test_it():\n    pass\n")


@pytest.mark.parametrize("target,best", [
    ("pkg/svm/base.py", "pkg/svm/tests/test_svm.py"),  # Not the test_base.py of another folder.
    ("pkg/svm/__init__.py", "pkg/svm/tests/test_svm.py"),
    ("src/pkg/util/typing.py", "tests/test_util_typing.py"),
    ("lib/pkg/_mail.py", "tests/test_mail.py"),
])
def test_test_files_are_found_by_folder_and_parts_of_the_name(target, best):
    assert Finder(RepoSnapshot(TEST_FILES)).rank_tests("it fails", [target])[0] == best


def test_each_target_in_turn_gives_its_best_test_file():
    finder = Finder(RepoSnapshot(TEST_FILES))
    ranked = finder.rank_tests("wrong bounds", ["pkg/svm/base.py", "pkg/mail.py", "pkg/util/typing.py"])
    assert ranked[:3] == ["pkg/svm/tests/test_bounds.py", "tests/test_mail.py", "tests/test_util_typing.py"]
    assert ranked[3] == "pkg/svm/tests/test_svm.py"  # The second best of the first target.
    assert sorted(ranked) == sorted(TEST_FILES)


def test_test_files_without_a_target_are_ranked_by_the_issue():
    assert Finder(RepoSnapshot(FILES)).rank_tests("mail", []) == ["tests/test_mail.py", "tests/test_cart.py"]
    assert Finder(RepoSnapshot({})).rank_tests("mail", ["shop/mail.py"]) == []


def test_a_helper_named_like_a_test_is_not_one():
    files = {**FILES, "shop/testutils/mail_test.py": "class MailTest:\n    def run_test(self):\n        pass\n"}
    assert "shop/testutils/mail_test.py" not in Finder(RepoSnapshot(files)).rank_tests("mail", ["shop/mail.py"])


def test_function_ranking_and_line_ranges():
    finder = Finder(RepoSnapshot(FILES))
    assert finder.rank_units("apply discount percent", ["shop/cart.py"])[0].name == "Cart.apply_discount"
    units = {u.name: u for u in list_units("shop/cart.py", CART)}
    assert finder.unit_text(units["Cart.total"]).lstrip().startswith("@property")
    assert "def " not in finder.unit_text(units["Cart"])


def test_units_inside_conditionals_are_listed_and_bad_syntax_is_harmless():
    text = "try:\n    import x\nexcept ImportError:\n    def fallback():\n        pass\n"
    assert [u.name for u in list_units("a.py", text)] == ["fallback"]
    assert list_units("a.py", "print 'python 2'\n") == []


def test_tokenize_splits_identifiers():
    assert {"httpadapter", "adapter", "max_retries", "retries"} <= set(tokenize("HTTPAdapter max_retries"))


@pytest.mark.parametrize("path,source,test", [
    ("src/pkg/core.py", True, False), ("tests/test_a.py", False, True), ("test_requests.py", False, True),
    ("testing/python/collect.py", False, False), ("docs/test_x.py", False, False), ("conftest.py", False, False),
])
def test_file_kinds(path, source, test):
    snapshot = RepoSnapshot({path: "def test_it(): pass\n"})
    assert (snapshot.source_paths == [path], snapshot.test_paths == [path]) == (source, test)


@pytest.mark.parametrize("settings", [
    "[pytest]\npython_files = test_*.py unittest_*.py testing/*/*.py\nnorecursedirs = testing/example_scripts 'build[\\/]old'\n",
    "[tool:pytest]\npython_files =\n    test_*.py\n    unittest_*.py\n    testing/*/*.py\n"
    "norecursedirs=testing/example_scripts\n    build/old\n\n[flake8]\nexclude = tests\n",
    '[tool.pytest.ini_options]\npython_files = [\n  "test_*.py", "unittest_*.py",\n  "testing/*/*.py",\n]\n'
    'norecursedirs = ["testing/example_scripts", "build/old"]\n',
])
def test_the_project_itself_says_which_files_are_tests(settings):
    tests = ["test_a.py", "tests/lint/unittest_b.py", "testing/python/collect.py"]
    others = ["testing/example_scripts/test_c.py", "build/old/test_d.py", "tests/mail_test.py"]
    assert RepoSnapshot(dict.fromkeys(tests + others, "def test_it(): pass\n"), settings).test_paths == tests


def test_git_and_folder_snapshots_agree_including_odd_bytes(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/a.py").write_bytes(b"# caf\xe9\r\nx = 1\r\n")
    (tmp_path / "pkg/empty.py").write_bytes(b"")
    (tmp_path / "tox.ini").write_bytes(b"[pytest]\r\npython_files = check_*.py\r\n")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    from_git = RepoSnapshot.from_git(tmp_path, "HEAD")
    assert from_git == RepoSnapshot.from_dir(tmp_path)
    assert set(from_git.files) == {"pkg/a.py", "pkg/empty.py"} and "check_*.py" in from_git.settings
    assert from_git.files["pkg/a.py"].encode("utf-8", "surrogateescape") == b"# caf\xe9\r\nx = 1\r\n"


def reply(search, replace, path="shop/cart.py"):
    return f"Cause.\n\n### {path}\n<<<<<<< SEARCH\n{search}\n=======\n{replace}\n>>>>>>> REPLACE\n"


def edit(search, replace, path="shop/cart.py", files=FILES):
    edits, errors = parse_edits(reply(search, replace, path))
    assert not errors
    return apply_edits(files, edits)


OLD = "        return self.total * percent / 100"
NEW = "        return self.total * (100 - percent) / 100"


def test_exact_edit_produces_a_patch_git_accepts(tmp_path):
    result = edit(OLD, NEW)
    assert result.ok
    diff = unified_diff(FILES, result.changed)
    target = tmp_path / "shop/cart.py"
    target.parent.mkdir()
    target.write_bytes(CART.encode())
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "apply", "-"], input=diff.encode(), cwd=tmp_path, check=True)
    assert target.read_bytes().decode() == result.changed["shop/cart.py"]


def test_patch_for_a_file_without_final_newline_or_with_form_feeds(tmp_path):
    files = {"a.py": "x = 1\n\x0c\ny = 2"}
    changed = apply_edits(files, [Edit("a.py", "y = 2", "y = 3")]).changed
    (tmp_path / "a.py").write_bytes(files["a.py"].encode())
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "apply", "-"], input=unified_diff(files, changed).encode(), cwd=tmp_path, check=True)
    assert (tmp_path / "a.py").read_bytes() == b"x = 1\n\x0c\ny = 3"


def test_wrong_indent_and_wrong_file_name_are_tolerated():
    result = edit(OLD.strip(), NEW.strip(), path="shop/mail.py")
    assert NEW in result.changed["shop/cart.py"]


def test_blank_lines_around_search_do_not_eat_code():
    result = edit("\n" + OLD + "\n", NEW)
    assert result.ok and NEW in result.changed["shop/cart.py"]


def test_windows_line_endings_are_kept():
    files = {"shop/cart.py": CART.replace("\n", "\r\n")}
    text = edit(OLD, NEW, files=files).changed["shop/cart.py"]
    assert NEW in text and "\n" not in text.replace("\r\n", "")


@pytest.mark.parametrize("search,replace,path,expected", [
    (OLD, OLD, "shop/cart.py", "identical"),
    ("    return self.totl * percent / 100", NEW, "shop/cart.py", "Did you mean"),
    (OLD, "        return (", "shop/cart.py", "not valid Python"),
    ("def test_discount():", "def test_x():", "tests/test_cart.py", "test or support file"),
    ("", NEW, "shop/cart.py", "empty"),
])
def test_bad_edits_explain_themselves(search, replace, path, expected):
    result = edit(search, replace, path)
    assert not result.ok and expected in result.errors[0]


def test_ambiguous_search_is_rejected():
    result = apply_edits({"a.py": "x = 1\ny = 2\nx = 1\n"}, [Edit("a.py", "x = 1", "x = 3")])
    assert "appears 2 times" in result.errors[0]


def test_unfinished_and_missing_blocks_are_reported():
    assert "not finished" in parse_edits("<<<<<<< SEARCH\nx\n=======\ny")[1][0]
    assert "no SEARCH/REPLACE" in parse_edits("I would change the function.")[1][0]


def test_votes_ignore_comments_and_layout():
    assert normalized({"a.py": "x = 1  # one\n"}) == normalized({"a.py": "x  =  1\n"})
    assert normalized({"a.py": "x = 1\n"}) != normalized({"a.py": "x = 2\n"})


def test_picks_are_matched_to_real_code():
    finder = Finder(RepoSnapshot(FILES))
    ranked = ["shop/cart.py", "shop/mail.py"]

    def names(reply):
        return [u.name for u in prompts.parse_picks(reply, finder, ranked, "discount percent")]

    assert names("1. `shop/cart.py::Cart.apply_discount`\nother.py::x\ncart.py::round_up") == ["Cart.apply_discount", "round_up"]
    assert names("./src/shop/mail.py::mailer.send_mail") == ["send_mail"]
    assert names("shop/cart.py::Cart.nope") == ["Cart.apply_discount"]  # Right file, wrong name: its best match.
    assert names("shop/mail.py\nshop/cart.py") == ["send_mail", "Cart.apply_discount"]  # The same without a name.


def test_model_sees_the_names_of_files_the_search_ranked_low():
    finder = Finder(RepoSnapshot(FILES))
    prompt = prompts.pick_prompt("issue", finder, ["shop/cart.py"], ["shop/mail.py", "a.py", "shop/b.py"], 3000)
    assert "./: a.py\nshop/: b.py mail.py" in prompt
    assert "Other files" not in prompts.pick_prompt("issue", finder, ["shop/cart.py"], [], 3000)
    many = [f"pkg{n // 9}/module{n}.py" for n in range(5000)]
    assert 800 < len(prompts.file_list(many, 1000)) <= 1000 and "module0.py" in prompts.file_list(many, 1000)


def test_long_files_are_cut_to_the_functions_that_matter():
    filler = "\n\n".join(f"def helper_{i}(a):\n    return a + {i}" for i in range(400))
    finder = Finder(RepoSnapshot({"shop/cart.py": CART + "\n\n" + filler + "\n"}))
    pick = next(u for u in finder.units("shop/cart.py") if u.name == "Cart.apply_discount")
    context = prompts.code_context(finder, "discount", ["shop/cart.py"], [pick], 1500)
    assert OLD in context and "class Cart:" in context and "lines not shown" in context
    assert len(context) <= 1500
