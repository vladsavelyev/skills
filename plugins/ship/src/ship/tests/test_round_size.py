import os
import subprocess
from pathlib import Path

import pytest

from ship import __main__ as cli
from ship.gate import Verdict
from ship.gitwiring import Size, diff_size
from ship.measure import Measured, RoundSize, Unmeasured
from ship.tests.test_coverage import commit, git, merge


@pytest.fixture
def fork(tmp_path, monkeypatch):
    """A clone of a bare origin, on branch `feat` off `main`'s first commit."""
    git("init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git"))
    git("clone", "-q", str(tmp_path / "origin.git"), str(tmp_path / "work"))
    monkeypatch.chdir(tmp_path / "work")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    first = commit("base.txt", "".join(f"line {i}\n" for i in range(40)), "base")
    git("push", "-q", "origin", "main")
    git("checkout", "-q", "-b", "feat")
    return first


def _round_size(head: str, history: list[dict]) -> RoundSize:
    return cli._round_size(7, git("rev-parse", "main"), head, history)


def _reviewed(head: str, fork: str) -> dict:
    measured = Measured(RoundSize(fork, Size(1, 1, 0), None), Verdict.REVIEW_AGAIN)
    return {"run": 1, "sha": head, "measured": measured.stored()}


def test_the_diff_size_counts_each_file_once_and_a_binary_one_with_no_lines(fork):
    commit("a.txt", "1\n2\n3\n", "add a")
    commit("base.txt", "line 0\n", "drop lines")
    head = commit("img.bin", "\0\1\2", "a binary")
    assert diff_size(fork, head) == Size(files=3, additions=3, deletions=39)


def test_a_renamed_file_counts_once_with_only_its_edits_as_github_counts_it(fork):
    git("mv", "base.txt", "moved.txt")
    Path("moved.txt").write_text(Path("moved.txt").read_text() + "one more\n")
    head = commit("moved.txt", Path("moved.txt").read_text(), "move base")
    assert diff_size(fork, head) == Size(files=1, additions=1, deletions=0)


@pytest.mark.parametrize("name", [" ", "a b.txt", os.fsdecode(b"asset-\xff.txt")])
def test_a_path_of_any_characters_is_one_file(fork, name):
    assert diff_size(fork, commit(name, "x\n", "an odd name")) == Size(files=1, additions=1, deletions=0)


@pytest.mark.parametrize(("key", "value"), [("diff.ignoreSubmodules", "all"), ("diff.relative", "true")])
def test_the_diff_size_is_the_two_commits_whatever_the_clones_diff_config(fork, monkeypatch, key, value):
    git("update-index", "--add", "--cacheinfo", f"160000,{fork},sub")
    commit("d/a.txt", "1\n2\n", "a submodule, and a file in d")
    git("config", key, value)
    monkeypatch.chdir("d")
    assert diff_size(fork, "HEAD") == Size(files=2, additions=3, deletions=0)


def test_what_was_written_since_leaves_out_what_a_merge_of_the_base_brought(fork):
    first = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n" * 10, "on main")
    git("checkout", "-q", "feat")
    commit("a.txt", "1\n2\n", "fix a")
    merge("main")
    head = commit("b.txt", "b\n", "add b")
    assert _round_size(head, [_reviewed(first, fork)]).since_last == Size(files=2, additions=2, deletions=0)


def test_what_was_written_since_counts_a_merges_conflict_resolution(fork):
    commit("base.txt", "changed on feat\n", "feat edit")
    previous = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    commit("base.txt", "changed on main\n", "main edit")
    git("checkout", "-q", "feat")
    with pytest.raises(subprocess.CalledProcessError):
        merge("main")
    head = commit("base.txt", "resolved by hand\n", "merge main")
    assert _round_size(head, [_reviewed(previous, fork)]).since_last.files == 1


def test_what_was_written_since_a_rebased_round_is_only_what_changed(fork):
    commit("a.txt", "1\n", "add a")
    previous = commit("b.txt", "b\n", "add b")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n" * 10, "on main")
    git("checkout", "-q", "feat")
    git("rebase", "-q", "main")
    head = commit("b.txt", "b\nc\n", "fix b")
    assert _round_size(head, [_reviewed(previous, fork)]).since_last == Size(files=1, additions=1, deletions=0)


@pytest.mark.parametrize("takes_the_base", ["rebase", "merge"])
def test_what_was_written_since_leaves_out_a_parent_squash_merged_into_the_base(fork, takes_the_base):
    git("checkout", "-q", "-b", "parent", "main")
    parent = commit("p.txt", "".join(f"p{i}\n" for i in range(5)), "parent")
    git("checkout", "-q", "-b", "child")
    previous = commit("c.txt", "c\n", "child")
    git("checkout", "-q", "parent")
    commit("p.txt", "p0\n", "parent, edited again")
    git("checkout", "-q", "main")
    git("merge", "-q", "--squash", "parent")
    git("commit", "-q", "-m", "parent, squash-merged")
    git("checkout", "-q", "child")
    if takes_the_base == "rebase":
        git("rebase", "-q", "--onto", "main", parent)
    else:
        with pytest.raises(subprocess.CalledProcessError):
            merge("main")
        commit("p.txt", "p0\n", "merge main")
    head = git("rev-parse", "HEAD")
    assert _round_size(head, [_reviewed(previous, parent)]) == RoundSize(
        git("rev-parse", "main"), pr=Size(files=1, additions=1, deletions=0), since_last=Size(0, 0, 0)
    )


def test_what_was_written_since_a_round_before_on_a_history_unrelated_to_the_heads_is_measured(fork):
    previous = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "--orphan", "rewritten")
    git("rm", "-q", "--cached", "a.txt")
    Path("a.txt").unlink()
    base = commit("base.txt", Path("base.txt").read_text(), "a new root")
    commit("a.txt", "1\n", "add a again")
    head = commit("b.txt", "b\n", "add b")
    since = cli._round_size(7, base, head, [_reviewed(previous, fork)]).since_last
    assert since == Size(files=1, additions=1, deletions=0)


@pytest.mark.parametrize("lacks", ["head", "fork"])
def test_a_round_whose_round_before_this_clone_lacks_says_so_instead_of_failing(fork, lacks):
    head = commit("a.txt", "1\n", "add a")
    gone = "0123456789abcdef0123456789abcdef01234567"
    before = _reviewed(gone, fork) if lacks == "head" else _reviewed(head, gone)
    assert _round_size(head, [before]).since_last == Unmeasured.GONE


def test_a_round_is_sized_against_the_base_its_reviewers_read_however_far_the_base_moved_since(fork):
    first = commit("a.txt", "1\n", "add a")
    head = commit("a.txt", "1\n2\n", "fix a")
    base = git("rev-parse", "main")
    git("checkout", "-q", "main")
    git("merge", "-q", "--ff-only", first)
    git("checkout", "-q", "feat")
    history = [_reviewed(first, fork), {"event": "base-advanced", "sha": "x"}]
    assert cli._round_size(7, base, head, history) == RoundSize(
        fork, pr=Size(files=1, additions=2, deletions=0), since_last=Size(files=1, additions=1, deletions=0)
    )


@pytest.mark.parametrize("history", [[], [{"event": "base-advanced-before-upgrade"}]])
def test_the_first_round_has_nothing_before_it(fork, history):
    head = commit("a.txt", "1\n", "add a")
    assert _round_size(head, history).since_last is None


@pytest.mark.parametrize(
    "before",
    [
        {"run": 1, "placeholder": True, "summary": "(reviewed before the schema-2 upgrade)"},
        {"run": 1, "sha": "0123abc", "summary": "recorded before ship measured its rounds"},
    ],
)
def test_a_round_after_one_that_kept_nothing_to_measure_from_says_so_and_isnt_a_first_round(fork, before):
    head = commit("a.txt", "1\n", "add a")
    history = [before, {"event": "base-advanced-before-upgrade"}]
    assert _round_size(head, history).since_last == Unmeasured.UNRECORDED


def _recorded(sha: str, base: str):
    return cli.build_parser().parse_args(
        ["review", "record", "--sha", sha, "--base", base, "--found", "--summary", "s", "--risk", "low"]
        + ["--door", "two-way", "--blast-radius", "b", "--complexity", "low", "--why", "w"]
        + ["--reviewer", "sol", "--code-review", "opus"]
    )


def test_a_round_keeps_the_full_shas_of_the_head_and_base_it_was_given_by_any_name(fork):
    head = commit("a.txt", "1\n", "add a")
    args = _recorded("HEAD", head[:7] + "~1")
    assert (args.sha, args.base) == (head, fork)


@pytest.mark.parametrize("flag", ["--sha", "--base"])
def test_a_round_at_a_commit_this_clone_lacks_is_refused_by_its_flag_with_gits_reason(fork, capsys, flag):
    with pytest.raises(SystemExit):
        _recorded(**{"sha": "HEAD", "base": "main", flag.removeprefix("--"): "f00"})
    assert f"argument {flag}: f00 is no single commit of this clone: fatal: Needed a single revision" in (
        capsys.readouterr().err
    )


def test_a_round_whose_head_shares_nothing_with_its_base_is_refused(fork):
    git("checkout", "-q", "--orphan", "alone")
    git("rm", "-rqf", ".")
    head = commit("x.txt", "x\n", "unrelated")
    with pytest.raises(SystemExit, match="has no commit in common with its base"):
        _round_size(head, [])
