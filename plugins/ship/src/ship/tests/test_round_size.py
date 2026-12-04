import builtins
import io
import os
import re
import subprocess
from pathlib import Path

import pytest

from ship import __main__ as cli
from ship import measure
from ship.errors import Refusal
from ship.gate import Verdict
from ship.measure import Measured, RoundSize, Size, Unmeasured, round_size
from ship.shell import CommandFailed, run_bytes
from ship.tests.test_coverage import commit, git, merge


@pytest.fixture
def fork(tmp_path, monkeypatch):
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


def diff_size(old: str, new: str) -> Size:
    return round_size(old, new, None).pr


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


def _forty(prefix: str) -> str:
    return "".join(f"{prefix} {i}\n" for i in range(40))


def _set_outside_the_commits(setting: str, monkeypatch, tmp_path) -> None:
    match setting.split("=", 1):
        case ["attributes", line]:
            Path(".gitattributes").write_text(line + "\n")
        case ["info/attributes", line]:
            Path(git("rev-parse", "--git-path", "info/attributes")).write_text(line + "\n")
        case ["home", key]:
            home = tmp_path / "home"
            (home / ".config" / "git").mkdir(parents=True)
            (home / ".gitconfig").write_text(f"[{key.split('.')[0]}]\n\t{key.split('.')[1]} = 1\n")
            (home / ".config" / "git" / "attributes").write_text("* -diff -merge\n")
            monkeypatch.setenv("HOME", str(home))
        case ["env", key]:
            monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'{key}=1'")
        case ["relative", _]:
            git("config", "diff.relative", "true")
            monkeypatch.chdir("d")
        case [key, value]:
            git("config", key, value)


_DIFF_SETTINGS = [
    "diff.ignoreSubmodules=all",
    "relative=d",
    "diff.renameLimit=1",
    "diff.renames=false",
    "attributes=* -diff",
    "info/attributes=* -diff",
    "home=diff.renameLimit",
    "env=diff.renameLimit",
]


@pytest.mark.parametrize("setting", _DIFF_SETTINGS)
def test_the_diff_size_is_the_two_commits_whatever_the_clone_its_user_or_the_environment_set(
    fork, monkeypatch, tmp_path, setting
):
    start = commit("other.txt", _forty("other"), "another file")
    git("mv", "base.txt", "moved.txt")
    git("mv", "other.txt", "other2.txt")
    Path("moved.txt").write_text(Path("moved.txt").read_text() + "one more\n")
    Path("other2.txt").write_text(Path("other2.txt").read_text() + "one more\n")
    git("add", "moved.txt", "other2.txt")
    git("update-index", "--add", "--cacheinfo", f"160000,{fork},sub")
    head = commit("d/a.txt", "1\n2\n", "two renames, a submodule, and a file in d")
    _set_outside_the_commits(setting, monkeypatch, tmp_path)
    assert diff_size(start, head) == Size(files=4, additions=5, deletions=0)


@pytest.mark.parametrize("separator", ["\r", "\n"], ids=["carriage return", "newline"])
def test_a_round_is_measured_in_a_clone_whose_path_holds_a_line_separator(fork, monkeypatch, tmp_path, separator):
    head = commit("a.txt", "1\n", "add a")
    git("push", "-q", "origin", "main", "feat")
    git("clone", "-q", "--no-checkout", str(tmp_path / "origin.git"), str(tmp_path / f"a{separator}b"))
    monkeypatch.chdir(tmp_path / f"a{separator}b")
    assert diff_size(fork, head) == Size(files=1, additions=1, deletions=0)


@pytest.mark.parametrize("trusted", [True, False])
def test_a_clone_another_user_owns_is_measured_as_the_users_git_trusts_it(fork, monkeypatch, tmp_path, trusted):
    head = commit("a.txt", "1\n", "add a")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[safe]\n\tdirectory = *\n" if trusted else "")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    if trusted:
        assert diff_size(fork, head) == Size(files=1, additions=1, deletions=0)
    else:
        with pytest.raises(CommandFailed, match="dubious ownership"):
            diff_size(fork, head)


def test_a_round_is_sized_from_where_the_commits_leave_the_base_whatever_replace_ref_the_clone_keeps(fork):
    git("checkout", "-q", "main")
    moved = commit("main.txt", "m\n", "on main")
    git("checkout", "-q", "feat")
    head = commit("a.txt", "1\n", "add a")
    git("replace", "--graft", head, moved)
    assert _round_size(head, []) == RoundSize(fork, pr=Size(files=1, additions=1, deletions=0), since_last=None)


def test_what_was_written_since_leaves_out_what_a_merge_of_the_base_brought(fork):
    first = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n" * 10, "on main")
    git("checkout", "-q", "feat")
    commit("a.txt", "1\n2\n", "fix a")
    merge("main")
    head = commit("b.txt", "b\n", "add b")
    assert _round_size(head, [_reviewed(first, fork)]).since_last == Size(files=2, additions=2, deletions=0)


def _on_main_and_feat(path: str, text: str) -> str:
    git("checkout", "-q", "main")
    both = commit(path, text, f"add {os.fsencode(path)!r}")
    git("checkout", "-q", "feat")
    git("merge", "-q", "--ff-only", "main")
    return both


@pytest.mark.parametrize("style", ["merge", "diff3", "zdiff3"])
@pytest.mark.parametrize("name", ["base.txt", os.fsdecode(b"asset-\xff.txt")])
@pytest.mark.parametrize(
    ("resolution", "written"),
    [(_forty("A"), Size(0, 0, 0)), (_forty("B"), Size(1, 40, 40)), ("by hand\n" + _forty("A"), Size(1, 1, 0))],
    ids=["keeps feat's", "takes main's", "writes a line"],
)
def test_a_merges_conflict_resolution_counts_what_it_changed_of_the_branchs_code_whatever_the_conflict_style(
    fork, name, style, resolution, written
):
    start = _on_main_and_feat(name, _forty("x")) if name != "base.txt" else fork
    previous = commit(name, _forty("A"), "feat rewrites it")
    git("checkout", "-q", "main")
    commit(name, _forty("B"), "main rewrites it")
    git("checkout", "-q", "feat")
    assert subprocess.run(["git", "merge", "-q", "--no-edit", "main"], capture_output=True).returncode == 1
    head = commit(name, resolution, "merge main")
    git("config", "merge.conflictStyle", style)
    before = [_reviewed(previous, start)]
    assert cli._round_size(7, git("rev-parse", "main"), head, before).since_last == written


def test_a_round_after_a_merge_that_left_no_line_by_line_merge_of_a_path_says_so(fork):
    previous = commit("base.txt", _forty("A"), "feat rewrites it")
    git("checkout", "-q", "main")
    git("rm", "-q", "base.txt")
    git("commit", "-q", "-m", "main deletes it")
    git("checkout", "-q", "feat")
    assert subprocess.run(["git", "merge", "-q", "--no-edit", "main"], capture_output=True).returncode == 1
    head = commit("base.txt", _forty("A"), "merge main, keeping it")
    assert _round_size(head, [_reviewed(previous, fork)]).since_last == Unmeasured.CONFLICTED


@pytest.mark.parametrize("setting", ["merge.renameLimit=1", "merge.renames=false", "attributes=* merge=binary"])
def test_what_was_written_since_is_the_commits_whatever_the_clone_sets_for_merges(fork, monkeypatch, tmp_path, setting):
    start = _on_main_and_feat("other.txt", _forty("other"))
    git("mv", "base.txt", "moved.txt")
    git("mv", "other.txt", "other2.txt")
    Path("other2.txt").write_text(Path("other2.txt").read_text() + "one more\n")
    git("add", "other2.txt")
    previous = commit("moved.txt", Path("moved.txt").read_text() + "one more\n", "feat renames both, editing each")
    git("checkout", "-q", "main")
    commit("base.txt", "edited on main\n" + _forty("line")[len("line 0\n") :], "main edits one")
    commit("other.txt", "edited on main\n" + _forty("other")[len("other 0\n") :], "and the other")
    git("checkout", "-q", "feat")
    merge("main")
    head = commit("new.txt", "new\n", "a fix")
    _set_outside_the_commits(setting, monkeypatch, tmp_path)
    before = [_reviewed(previous, start)]
    assert cli._round_size(7, git("rev-parse", "main"), head, before).since_last == Size(1, 1, 0)


def test_the_replay_finds_renames_with_the_largest_limit_git_takes_which_merge_ort_reads_as_none(fork, monkeypatch):
    previous = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n", "on main")
    git("checkout", "-q", "feat")
    head = merge("main")
    ran = []
    monkeypatch.setattr(measure, "run_bytes", lambda cmd, **kw: ran.append(cmd) or run_bytes(cmd, **kw))
    assert _round_size(head, [_reviewed(previous, fork)]).since_last == Size(0, 0, 0)
    limits = [cmd[cmd.index("-c") + 1] for cmd in ran if "merge-tree" in cmd]
    assert limits and set(limits) == {"merge.renameLimit=2147483647"}
    git("-c", "merge.renameLimit=2147483647", "merge-tree", "--write-tree", "main", "feat")


@pytest.mark.parametrize(
    ("takes_the_base", "entries"),
    [("merge", "start\nbranch entry\nbase entry\n"), ("rebase", "start\nbase entry\nbranch entry\n")],
    ids=["merge", "rebase"],
)
def test_the_base_taken_in_as_the_commits_own_attributes_resolve_it_counts_nothing_written(
    fork, takes_the_base, entries
):
    _on_main_and_feat(".gitattributes", "entries.txt merge=union\n")
    start = _on_main_and_feat("entries.txt", "start\n")
    previous = commit("entries.txt", "start\nbranch entry\n", "feat adds an entry")
    git("checkout", "-q", "main")
    commit("entries.txt", "start\nbase entry\n", "main adds one")
    git("checkout", "-q", "feat")
    if takes_the_base == "merge":
        merge("main")
    else:
        git("rebase", "-q", "main")
    head = git("rev-parse", "HEAD")
    assert Path("entries.txt").read_text() == entries
    assert _round_size(head, [_reviewed(previous, start)]).since_last == Size(0, 0, 0)


def test_an_edit_the_branch_wrote_after_merging_the_base_counts_though_a_rebase_would_have_made_it(fork):
    _on_main_and_feat(".gitattributes", "entries.txt merge=union\n")
    start = _on_main_and_feat("entries.txt", "start\n")
    previous = commit("entries.txt", "start\nbranch entry\n", "feat adds an entry")
    git("checkout", "-q", "main")
    commit("entries.txt", "start\nbase entry\n", "main adds one")
    git("checkout", "-q", "feat")
    merge("main")
    assert Path("entries.txt").read_text() == "start\nbranch entry\nbase entry\n"
    head = commit("entries.txt", "start\nbase entry\nbranch entry\n", "reorder the entries by hand")
    assert _round_size(head, [_reviewed(previous, start)]).since_last == Size(1, 1, 1)


def _main_cherry_picks_a_fix_and_follows_it_up() -> tuple[str, str]:
    """feat's fix and a feature on top, the round before; main cherry-picks the fix, then changes its line again."""
    start = _on_main_and_feat("conf.txt", "a\nsetting=A\nz\n")
    fix = commit("conf.txt", "a\nsetting=B\nz\n", "feat's fix")
    previous = commit("feat.txt", "feature\n", "feat's feature")
    git("checkout", "-q", "main")
    commit("other.txt", "x\n", "unrelated")
    git("cherry-pick", fix)
    commit("conf.txt", "a\nsetting=C\nz\n", "a follow-up to the fix")
    git("checkout", "-q", "feat")
    return start, previous


def test_a_rebase_that_skips_a_commit_the_base_cherry_picked_counts_nothing_written(fork):
    start, previous = _main_cherry_picks_a_fix_and_follows_it_up()
    rebased = subprocess.run(["git", "rebase", "main"], capture_output=True, text=True, check=True)
    assert "skipped previously applied commit" in rebased.stderr
    head = git("rev-parse", "HEAD")
    assert Path("conf.txt").read_text() == "a\nsetting=C\nz\n"
    assert _round_size(head, [_reviewed(previous, start)]).since_last == Size(0, 0, 0)


def test_a_rebased_round_whose_round_before_merged_says_its_replay_cant_be_told(fork):
    _on_main_and_feat("a.txt", _forty("a"))
    commit("a.txt", "feat's\n" + _forty("a")[len("a 0\n") :], "feat edits a")
    git("checkout", "-q", "main")
    start = commit("main.txt", "m\n", "on main")
    git("checkout", "-q", "feat")
    previous = merge("main")
    git("checkout", "-q", "main")
    commit("main.txt", "m\nn\n", "main again")
    git("checkout", "-q", "feat")
    git("rebase", "-q", "main")
    head = git("rev-parse", "HEAD")
    assert _round_size(head, [_reviewed(previous, start)]).since_last == Unmeasured.REBASED_MERGE


def _partial_clone(tmp_path, monkeypatch, partial: str = "blob:none") -> None:
    git("push", "-q", "origin", "main", "feat")
    git("-C", str(tmp_path / "origin.git"), "config", "uploadpack.allowFilter", "true")
    git("-C", str(tmp_path / "origin.git"), "config", "uploadpack.allowAnySHA1InWant", "true")
    url = f"file://{tmp_path / 'origin.git'}"
    git("clone", "-q", "--no-checkout", f"--filter={partial}", url, str(tmp_path / "partial"))
    monkeypatch.chdir(tmp_path / "partial")
    git("fetch", "-q", "origin", "feat")


def _missing(*commits: str) -> set[str]:
    out = git("rev-list", "--objects", "--no-walk", "--missing=print", *commits)
    return {line[1:] for line in out.splitlines() if line.startswith("?")}


@pytest.mark.parametrize("partial", ["blob:none", "tree:0"])
def test_a_round_is_measured_in_a_partial_clone_as_in_a_full_one(fork, monkeypatch, tmp_path, partial):
    start = _on_main_and_feat("a.txt", _forty("x"))
    previous = commit("a.txt", "feat's\n" + _forty("x")[len("x 0\n") :], "feat edits a line")
    git("checkout", "-q", "main")
    commit("a.txt", _forty("x")[: -len("x 39\n")] + "main's\n", "main edits another")
    git("checkout", "-q", "feat")
    merge("main")
    head = commit("a.txt", "by hand\n" + Path("a.txt").read_text(), "a fix")
    history = [_reviewed(previous, start)]
    full = _round_size(head, history)
    _partial_clone(tmp_path, monkeypatch, partial)
    assert full == RoundSize(git("rev-parse", "main"), Size(1, 2, 1), Size(1, 1, 0))
    assert _round_size(head, history) == full


def _feat_renames_a_file_main_edits(fork: str) -> tuple[str, str]:
    git("mv", "base.txt", "moved.txt")
    previous = commit("moved.txt", Path("moved.txt").read_text() + "one more\n", "feat renames base, editing it")
    git("checkout", "-q", "main")
    commit("base.txt", "edited on main\n" + _forty("line")[len("line 0\n") :], "main edits it")
    return fork, previous


def _main_renames_a_directory_feat_adds_to(fork: str) -> tuple[str, str]:
    start = _on_main_and_feat("d/x.txt", _forty("x"))
    previous = commit("d/new.txt", "new\n", "feat adds to d")
    git("checkout", "-q", "main")
    git("mv", "d", "e")
    commit("e/x.txt", _forty("x") + "one more\n", "main renames d, editing what is in it")
    return start, previous


@pytest.mark.parametrize("renames", [_feat_renames_a_file_main_edits, _main_renames_a_directory_feat_adds_to])
def test_a_round_in_a_partial_clone_finds_renames_as_in_a_full_one(fork, monkeypatch, tmp_path, renames):
    start, previous = renames(fork)
    git("checkout", "-q", "feat")
    if subprocess.run(["git", "merge", "-q", "--no-edit", "main"], capture_output=True).returncode:
        git("add", "-A")
        git("commit", "-q", "--no-edit")
    head = commit("fix.txt", "fix\n", "a fix")
    history = [_reviewed(previous, start)]
    full = _round_size(head, history)
    _partial_clone(tmp_path, monkeypatch)
    assert _round_size(head, history) == full


@pytest.mark.parametrize("partial", ["blob:none", "tree:0"])
def test_a_rebased_round_in_a_partial_clone_skips_what_the_base_cherry_picked_as_in_a_full_one(
    fork, monkeypatch, tmp_path, partial
):
    start, previous = _main_cherry_picks_a_fix_and_follows_it_up()
    git("push", "-q", "origin", f"{previous}:refs/heads/reviewed")
    git("rebase", "-q", "main")
    head = commit("feat.txt", "feature\nmore\n", "a fix")
    history = [_reviewed(previous, start)]
    full = _round_size(head, history)
    _partial_clone(tmp_path, monkeypatch, partial)
    assert full.since_last == Size(1, 1, 0)
    assert _round_size(head, history) == full


def test_a_round_in_a_partial_clone_fetches_only_the_blobs_its_measure_reads(fork, monkeypatch, tmp_path):
    start = _on_main_and_feat("other.txt", "other\n")
    previous = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("other.txt", "other, edited on main\n", "main edits other")
    git("checkout", "-q", "feat")
    merge("main")
    head = commit("a.txt", "1\n2\n", "fix a")
    history = [_reviewed(previous, start)]
    full = _round_size(head, history)
    _partial_clone(tmp_path, monkeypatch)
    edited = git("rev-parse", "main:other.txt")
    assert edited in _missing(head)
    assert _round_size(head, history) == full == RoundSize(git("rev-parse", "main"), Size(1, 2, 0), Size(1, 1, 0))
    assert edited in _missing(head) and git("rev-parse", f"{head}:a.txt") not in _missing(head)


def test_a_round_in_a_partial_clone_replays_by_the_attributes_committed_in_the_round_before(
    fork, monkeypatch, tmp_path
):
    _on_main_and_feat(".gitattributes", "entries.txt merge=union\n")
    start = _on_main_and_feat("entries.txt", "start\n")
    previous = commit("entries.txt", "start\nbranch entry\n", "feat adds an entry")
    git("checkout", "-q", "main")
    commit("entries.txt", "start\nbase entry\n", "main adds one")
    git("checkout", "-q", "feat")
    head = merge("main")
    _partial_clone(tmp_path, monkeypatch)
    assert _round_size(head, [_reviewed(previous, start)]).since_last == Size(0, 0, 0)


def test_a_round_in_a_partial_clone_is_measured_whatever_replace_ref_the_clone_keeps(fork, monkeypatch, tmp_path):
    head = commit("a.txt", "1\n", "add a")
    _partial_clone(tmp_path, monkeypatch)
    git("replace", head, git("rev-parse", "origin/main"))
    assert _round_size(head, []) == RoundSize(fork, pr=Size(files=1, additions=1, deletions=0), since_last=None)


def _shallow_clone(tmp_path, monkeypatch, depth: int) -> None:
    git("push", "-q", "origin", "main", "feat")
    url = f"file://{tmp_path / 'origin.git'}"
    git("clone", "-q", "--no-checkout", f"--depth={depth}", "--no-single-branch", url, str(tmp_path / "shallow"))
    monkeypatch.chdir(tmp_path / "shallow")


def test_a_round_is_measured_in_a_shallow_clone_as_in_a_full_one(fork, monkeypatch, tmp_path):
    git("checkout", "-q", "main")
    for i in range(3):
        commit("main.txt", f"{i}\n", f"main {i}")
    git("checkout", "-q", "-B", "feat")
    head = commit("a.txt", "1\n", "add a")
    full = _round_size(head, [])
    _shallow_clone(tmp_path, monkeypatch, depth=2)
    assert full == RoundSize(git("rev-parse", "main"), Size(1, 1, 0), None)
    assert _round_size(head, []) == full


def test_a_round_in_a_shallow_clone_another_session_unshallows_meanwhile_is_measured(fork, monkeypatch, tmp_path):
    git("checkout", "-q", "main")
    for i in range(3):
        commit("main.txt", f"{i}\n", f"main {i}")
    git("checkout", "-q", "-B", "feat")
    head = commit("a.txt", "1\n", "add a")
    _shallow_clone(tmp_path, monkeypatch, depth=2)
    shallow = Path(git("rev-parse", "--path-format=absolute", "--git-path", "shallow"))
    opened = io.open

    def unshallowed_once_read(file, *args, **kwargs):
        handle = opened(file, *args, **kwargs)
        if not isinstance(file, int) and Path(os.fsdecode(file)) == shallow and shallow.exists():
            git("fetch", "-q", "--unshallow")
        return handle

    monkeypatch.setattr(io, "open", unshallowed_once_read)
    monkeypatch.setattr(builtins, "open", unshallowed_once_read)
    assert _round_size(head, []) == RoundSize(git("rev-parse", "main"), Size(1, 1, 0), None)
    assert not shallow.exists()


def test_a_shallow_clone_cut_above_where_the_round_left_its_base_is_refused_as_shallow(fork, monkeypatch, tmp_path):
    head = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    for i in range(3):
        commit("main.txt", f"{i}\n", f"main {i}")
    _shallow_clone(tmp_path, monkeypatch, depth=1)
    with pytest.raises(Refusal, match=r"shallow clone.*git fetch --unshallow"):
        _round_size(head, [])


def test_a_shallow_clone_cut_above_the_round_before_is_refused_as_shallow_not_stored_as_force_pushed(
    fork, monkeypatch, tmp_path
):
    previous = commit("a.txt", "1\n", "add a")
    commit("b.txt", "b\n", "add b")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n", "on main")
    git("checkout", "-q", "feat")
    head = merge("main")
    history = [_reviewed(previous, fork)]
    assert _round_size(head, history).since_last == Size(1, 1, 0)
    _shallow_clone(tmp_path, monkeypatch, depth=2)
    assert subprocess.run(["git", "cat-file", "-e", previous], capture_output=True).returncode != 0
    with pytest.raises(
        Refusal, match=rf"shallow clone lacks the round before's head {previous}.*git fetch --unshallow"
    ):
        _round_size(head, history)


def test_a_shallow_clone_cut_between_the_head_and_the_round_before_is_refused_as_shallow(fork, monkeypatch, tmp_path):
    previous = commit("a.txt", "1\n", "add a")
    git("branch", "reviewed")
    commit("b.txt", "b\n", "add b")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n", "on main")
    git("checkout", "-q", "feat")
    head = merge("main")
    history = [_reviewed(previous, fork)]
    assert _round_size(head, history).since_last == Size(1, 1, 0)
    git("push", "-q", "origin", "reviewed")
    _shallow_clone(tmp_path, monkeypatch, depth=2)
    assert git("cat-file", "-t", previous) == "commit"
    with pytest.raises(Refusal, match=rf"history is cut within the history of {head} back to {previous}.*unshallow"):
        _round_size(head, history)


def test_measuring_a_round_writes_nothing_into_the_clone(fork):
    previous = commit("a.txt", "1\n", "add a")
    git("checkout", "-q", "main")
    commit("main.txt", "m\n", "on main")
    git("checkout", "-q", "feat")
    head = merge("main")
    objects = git("count-objects", "-v")
    assert _round_size(head, [_reviewed(previous, fork)]).since_last == Size(0, 0, 0)
    assert git("count-objects", "-v") == objects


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


_OLD_GITS = ["git version 2.39.5 (Apple Git-154)", "git version 2.42.1", "something else"]


@pytest.mark.parametrize("version", _OLD_GITS)
def test_a_round_isnt_pinned_on_a_git_too_old_to_measure_it(monkeypatch, version):
    monkeypatch.setattr(measure, "run", lambda cmd: version)
    monkeypatch.setattr(cli, "_pin_round", lambda branch: pytest.fail("pinned the round"))
    with pytest.raises(SystemExit, match=f"ship needs git 2.43 or later.*says '{re.escape(version)}'.*brew install"):
        cli.main(["reviewer", "--branch", "feat"])


@pytest.mark.parametrize("version", _OLD_GITS)
def test_a_round_isnt_recorded_on_a_git_too_old_to_measure_it(fork, monkeypatch, version):
    monkeypatch.setattr(measure, "run", lambda cmd: version)
    with pytest.raises(Refusal, match="ship needs git 2.43 or later"):
        cli._record_review(_recorded("HEAD", "HEAD"), "feat", None)


@pytest.mark.parametrize("version", ["git version 2.43.0", "git version 2.45.1.windows.1", "git version 3.0.0"])
def test_ship_runs_on_a_git_new_enough_to_measure_a_round(monkeypatch, version):
    monkeypatch.setattr(measure, "run", lambda cmd: version)
    measure.require_git()
