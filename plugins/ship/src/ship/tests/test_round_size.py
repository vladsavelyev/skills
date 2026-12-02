"""A review round's size, on real git repositories: the PR's diff against its base, and what was written since the
round before."""

import pytest

from ship import __main__ as cli
from ship.gitwiring import Size, commits_size, diff_size
from ship.tests.test_coverage import commit, git, merge


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A clone of a bare origin, on branch `feat` off `main`, and the fork point's sha."""
    git("init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git"))
    git("clone", "-q", str(tmp_path / "origin.git"), str(tmp_path / "work"))
    monkeypatch.chdir(tmp_path / "work")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    fork = commit("base.txt", "one\ntwo\n", "base")
    git("push", "-q", "origin", "main")
    git("checkout", "-q", "-b", "feat")
    return fork


def test_the_diff_size_counts_each_file_once_and_a_binary_one_with_no_lines(repo):
    commit("a.txt", "1\n2\n3\n", "add a")
    commit("base.txt", "one\n", "drop a line")
    head = commit("img.bin", "\0\1\2", "a binary")
    assert diff_size(repo, head) == Size(files=3, additions=3, deletions=1)


def test_what_was_written_since_leaves_out_what_a_merge_of_the_base_brought(repo):
    first = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n" * 10, "on main")
    git("checkout", "-q", "feat")
    commit("a.txt", "1\n2\n", "fix a")
    merge("main")
    head = commit("b.txt", "b\n", "add b")
    assert commits_size(first, head, base="main") == Size(files=2, additions=2, deletions=0, commits=2)


def test_a_round_is_sized_against_where_the_branch_left_its_base_however_far_the_base_moved(repo):
    first = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n", "on main")
    git("push", "-q", "origin", "main")
    git("checkout", "-q", "feat")
    head = commit("a.txt", "1\n2\n", "fix a")
    history = [{"run": 1, "sha": first}, {"event": "base-advanced", "sha": "x"}]
    assert cli._round_size(7, "main", head, history) == (
        Size(files=1, additions=2, deletions=0),
        Size(files=1, additions=1, deletions=0, commits=1),
    )


def test_the_first_round_has_nothing_before_it(repo):
    head = commit("a.txt", "1\n", "add a")
    assert cli._round_size(7, "main", head, [{"run": 1, "placeholder": True}])[1] is None


def test_a_round_whose_head_shares_nothing_with_its_base_is_refused(repo):
    git("checkout", "-q", "--orphan", "alone")
    git("rm", "-rqf", ".")
    head = commit("x.txt", "x\n", "unrelated")
    with pytest.raises(SystemExit, match="has no commit in common with origin's 'main'"):
        cli._round_size(7, "main", head, [])
