"""`feature tidy` against real git repos: what it removes, and what makes it keep a checkout untouched."""

import builtins
import ctypes
import errno
import io
import json
import os
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import tracemalloc
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from ship import __main__ as cli
from ship import account, containers, feature, github, rooted, roots, t3, tidy
from ship import processes as procs
from ship.errors import Refusal
from ship.shell import CommandFailed, run
from ship.state import new_state
from ship.tests.conftest import t3_home

LOAD_STATE = feature.last_state
T3_SERVER_HOMES = t3._server_homes
CONTAINERS = containers.read


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch, fake_tracker):
    """A main checkout with what running a project leaves in it, and a merged feature `feat` in its own worktree."""
    main = tmp_path / "repo"
    main.mkdir()
    _git("init", "-q", "-b", "main", cwd=main)
    _git("config", "user.email", "t@example.com", cwd=main)
    _git("config", "user.name", "t", cwd=main)
    (main / ".gitignore").write_text(".claude/\n.env\n.venv/\nnode_modules/\nlogs/\nresults/\n")
    _git("add", ".gitignore", cwd=main)
    _git("commit", "-q", "-m", "init", cwd=main)
    origin = tmp_path / "origin.git"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _git("remote", "add", "origin", str(origin), cwd=main)
    _git("push", "-q", "origin", "main", cwd=main)
    (main / ".env").write_text("A=1\n")
    (main / "logs").mkdir()
    checkout = main / ".claude" / "worktrees" / "feat"
    _git("worktree", "add", "-q", "-b", "feat", str(checkout), cwd=main)
    _git("config", "git-town-branch.feat.parent", "main", cwd=main)
    (checkout / "app.py").write_text("print(1)\n")
    _git("add", "app.py", cwd=checkout)
    _git("commit", "-q", "-m", "feat", cwd=checkout)
    # What running the project made in the feature's checkout.
    (checkout / ".env").write_text("A=2\n")
    (checkout / "logs" / "containers").mkdir(parents=True)
    (checkout / "logs" / "containers" / "backend.log").write_text("up\n")
    (checkout / ".venv" / "lib").mkdir(parents=True)
    (checkout / "node_modules" / "x").mkdir(parents=True)

    head = _git("rev-parse", "HEAD", cwd=checkout)
    state = new_state(branch="feat", base="main", updated="2026-11-23T00:00:00Z")
    state["pr"], state["status"] = 5, "merged"
    fake_tracker.add(state=state, fid=7)
    monkeypatch.setattr(feature, "last_state", lambda branch: (7, state))
    monkeypatch.setattr(feature, "pr_merged", lambda state: True)
    monkeypatch.setattr(github, "pr_head_sha", lambda number: head)
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "main")
    monkeypatch.setattr(github, "open_pr_for_branch", lambda branch: None)
    monkeypatch.setattr(account, "use_origin", lambda: None)
    monkeypatch.chdir(main)
    return main, checkout


# A container bind-mounting a host folder writes there as its own user: root, or a uid the host has no account for.
# Only a Linux host keeps that ownership; Docker Desktop's mounts give the files to the user.
docker = pytest.mark.skipif(
    sys.platform != "linux"
    or shutil.which("docker") is None
    or subprocess.run(["docker", "info"], check=False, capture_output=True).returncode != 0,
    reason="needs docker on a Linux host",
)


@pytest.fixture
def container(repo):
    """Run a shell script as root in a container with the checkout's `logs/` at /d; give it all back to us after."""

    def as_root(script: str) -> None:
        mount = f"{repo[1] / 'logs'}:/d"
        subprocess.run(["docker", "run", "--rm", "-v", mount, "alpine", "sh", "-c", script], check=True)

    yield as_root
    as_root(f"chown -R {os.getuid()}:{os.getgid()} /d && chmod -R u+rwx /d")


def _branches(main: Path) -> list[str]:
    return _git("branch", "--format=%(refname:short)", cwd=main).split()


def _refused(*argv: str) -> str:
    with pytest.raises(SystemExit) as refused:
        cli.main(["tidy", "--branch", "feat", *argv])
    return str(refused.value.code)


def _kept(main: Path, checkout: Path) -> None:
    assert (checkout / "app.py").is_file()
    assert str(checkout) in _git("worktree", "list", cwd=main)
    assert "feat" in _branches(main)


def test_keeps_a_checkout_of_a_closed_out_features_branch_that_an_open_pr_proposes_again(repo, monkeypatch):
    """P14: a branch name cut again for new work, its PR open and not yet tracked, was judged as the closed-out
    feature's, and its checkout, at that feature's PR head, removed."""
    main, checkout = repo
    monkeypatch.setattr(github, "open_pr_for_branch", lambda branch: 90)
    assert _refused() == (
        f"Keeping {checkout} and the branch feat: F7, which had the branch, closed out, but open PR #90 proposes it "
        "again: new work under its name."
    )
    _kept(main, checkout)


def test_judges_the_newest_feature_a_branch_had_once_all_closed_out(repo, monkeypatch, fake_tracker):
    main, checkout = repo
    monkeypatch.setattr(feature, "last_state", LOAD_STATE)
    older = new_state(branch="feat", base="main", updated="t") | {"pr": 4, "status": "abandoned"}
    fake_tracker.add(state=older, fid=3)
    fake_tracker.features[7] = fake_tracker.features.pop(7)  # F7 made last, so the tracker lists it first
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists() and "feat" not in _branches(main)


def test_removes_the_checkout_and_branch_when_all_it_holds_is_what_running_the_project_made(repo, capsys):
    main, checkout = repo
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()
    assert "feat" not in _branches(main)
    pointers = subprocess.run(["git", "config", "--get-regexp", "git-town"], cwd=main, capture_output=True, text=True)
    assert pointers.returncode == 1  # no parent pointer left behind
    assert "Deleted the branch feat" in capsys.readouterr().out


def test_keeps_a_checkout_with_an_untracked_file(repo):
    main, checkout = repo
    (checkout / "notes.md").write_text("todo\n")
    assert "notes.md" in _refused()
    _kept(main, checkout)


def test_keeps_a_checkout_whose_head_the_pr_does_not_have(repo):
    main, checkout = repo
    (checkout / "app.py").write_text("print(2)\n")
    _git("commit", "-q", "-am", "unpushed", cwd=checkout)
    assert "not the PR's head" in _refused()
    _kept(main, checkout)


def _then(monkeypatch, write) -> None:
    """Have another process `write` into the checkout once tidy's check has cleared it, before the removal."""
    checked = tidy.check

    def then_written(*args):
        found = checked(*args)
        write()
        return found

    monkeypatch.setattr(tidy, "check", then_written)


def _kept_after_removal(main: Path, checkout: Path, appeared: str) -> None:
    """Kept with what appeared, and with the tracked files tidy had deleted put back."""
    listed = _refused().splitlines()
    assert f"  {appeared}" in listed
    _kept(main, checkout)
    assert _git("status", "--porcelain", "--untracked-files=no", cwd=checkout) == ""


def test_keeps_an_edit_made_after_the_check(repo, monkeypatch):
    main, checkout = repo
    _then(monkeypatch, lambda: (checkout / "app.py").write_text("edited meanwhile\n"))
    listed = _refused().splitlines()
    assert "  app.py" in listed
    assert (checkout / "app.py").read_text() == "edited meanwhile\n"
    _kept(main, checkout)


def test_keeps_a_file_saved_into_a_marked_folder_after_the_check(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/app run-artifact\n")
    _merged(checkout, monkeypatch)
    (checkout / "results" / "app").mkdir(parents=True)
    (checkout / "results" / "app" / "generated.json").write_text("{}\n")
    _then(monkeypatch, lambda: (checkout / "results" / "notes.txt").write_text("the user's\n"))
    _kept_after_removal(main, checkout, "results/notes.txt")
    assert (checkout / "results" / "notes.txt").read_text() == "the user's\n"
    assert not (checkout / "results" / "app").exists()


def test_keeps_a_file_saved_into_a_folder_the_main_checkout_has_after_the_check(repo, monkeypatch):
    main, checkout = repo
    _then(monkeypatch, lambda: (checkout / "logs" / "containers" / "rio.log").write_text("still running\n"))
    _kept_after_removal(main, checkout, "logs/containers/rio.log")
    assert (checkout / "logs" / "containers" / "rio.log").is_file()
    assert not (checkout / "logs" / "containers" / "backend.log").exists()


def test_keeps_a_file_saved_as_the_last_of_the_checkout_goes(repo, monkeypatch):
    main, checkout = repo
    left = tidy._left

    def written_once_emptied(root):
        found = left(root)
        (root / "late.log").write_text("written as the checkout goes\n")
        return found

    monkeypatch.setattr(tidy, "_left", written_once_emptied)
    with pytest.raises(SystemExit) as refused:
        cli.main(["tidy", "--branch", "feat"])
    assert "  late.log" in str(refused.value.code).splitlines()
    _kept(main, checkout)
    assert (checkout / "late.log").is_file()


def test_keeps_a_locked_checkout(repo):
    main, checkout = repo
    _git("worktree", "lock", "--reason", "on a stick", str(checkout), cwd=main)
    assert "on a stick" in _refused()
    _kept(main, checkout)
    assert (checkout / "logs" / "containers" / "backend.log").is_file()
    _git("worktree", "unlock", str(checkout), cwd=main)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_keeps_a_checkout_whose_head_moved_while_tidy_read_who_is_rooted_there(repo, monkeypatch):
    """A shell detaches the checkout and commits there while tidy reads who is rooted where, after its slow scan:
    the removal sees no file changed, and the commit would go with the worktree."""
    main, checkout = repo
    live = roots.live

    def then_a_commit_lands_detached():
        _git("switch", "-q", "--detach", cwd=checkout)
        _git("commit", "-q", "--allow-empty", "-m", "meanwhile", cwd=checkout)
        return live()

    monkeypatch.setattr(roots, "live", then_a_commit_lands_detached)
    refused = _refused()
    assert "it has a detached HEAD checked out now, not feat" in refused and "not the PR's head" in refused
    assert _git("log", "-1", "--format=%s", cwd=checkout) == "meanwhile"


def test_keeps_an_ignored_path_nothing_explains_until_the_user_accepts_it(repo):
    main, checkout = repo
    (checkout / "results").mkdir()
    (checkout / "results" / "run1.json").write_text("{}\n")
    assert "results/" in _refused()
    _kept(main, checkout)
    cli.main(["tidy", "--branch", "feat", "--accept", "results"])
    assert not checkout.exists()


def _merged(checkout: Path, monkeypatch) -> None:
    head = _git("rev-parse", "HEAD", cwd=checkout)
    monkeypatch.setattr(github, "pr_head_sha", lambda number: head)
    _git("push", "-q", "origin", "HEAD:main", cwd=checkout)


def _commit(where: Path, name: str, text: str) -> str:
    (where / name).write_text(text)
    _git("add", name, cwd=where)
    _git("commit", "-q", "-m", name, cwd=where)
    return _git("rev-parse", "HEAD", cwd=where)


def test_removes_ignored_paths_the_repository_marks_as_made_by_running_it(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results run-artifact\n")
    _merged(checkout, monkeypatch)
    (checkout / "results" / "app").mkdir(parents=True)
    (checkout / "results" / "app" / "db.json").write_text("{}\n")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_keeps_a_folder_named_like_an_anchored_mark_elsewhere(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/** run-artifact\n")
    _merged(checkout, monkeypatch)
    _results(checkout)
    (checkout / "notebooks" / "results").mkdir(parents=True)
    (checkout / "notebooks" / "results" / "mine.json").write_text("{}\n")
    listed = _refused().splitlines()
    assert "  notebooks/" in listed
    assert "  results/" not in listed
    _kept(main, checkout)


def test_removes_ignored_paths_the_base_marks_after_the_feature_merged(repo):
    main, checkout = repo
    _commit(main, ".gitattributes", "/results/** run-artifact\n")
    _git("push", "-q", "origin", "main", cwd=main)
    (checkout / "results" / "app").mkdir(parents=True)
    (checkout / "results" / "app" / "db.json").write_text("{}\n")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_keeps_an_ignored_path_beside_one_the_repository_marks(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/app/** run-artifact\n")
    _merged(checkout, monkeypatch)
    (checkout / "results" / "app").mkdir(parents=True)
    (checkout / "results" / "run1.json").write_text("{}\n")
    assert "results/" in _refused()
    _kept(main, checkout)


def test_removes_a_marked_folder_inside_a_folder_git_reports_whole(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/app/** run-artifact\n")
    _merged(checkout, monkeypatch)
    (checkout / "results" / "app").mkdir(parents=True)
    (checkout / "results" / "app" / "db.json").write_text("{}\n")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_removes_a_marked_folder_git_reports_as_an_unmarked_parent(repo, monkeypatch):
    main, checkout = repo
    _merge_ignoring_and_marking(checkout, monkeypatch, "/local/generated/", "/local/generated/** run-artifact\n")
    (checkout / "local" / "generated").mkdir(parents=True)
    (checkout / "local" / "generated" / "db.json").write_text("{}\n")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_removes_a_marked_folder_git_reports_as_its_files(repo, monkeypatch):
    main, checkout = repo
    (checkout / "mcp" / "rio" / "data").mkdir(parents=True)
    _commit(checkout, "mcp/rio/data/.gitkeep", "")
    _merge_ignoring_and_marking(
        checkout, monkeypatch, "mcp/rio/data/*\n!mcp/rio/data/.gitkeep", "/mcp/rio/data run-artifact\n"
    )
    (checkout / "mcp" / "rio" / "data" / "db.sqlite").write_text("")
    (checkout / "mcp" / "rio" / "data" / "sub").mkdir()
    (checkout / "mcp" / "rio" / "data" / "sub" / "x").write_text("")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


@pytest.mark.parametrize("mark", ["/results run-artifact", "/results/ run-artifact", "/results/** run-artifact"])
def test_removes_a_folder_marked_on_its_own_path_or_by_what_it_holds(repo, monkeypatch, mark):
    main, checkout = repo
    _commit(checkout, ".gitattributes", f"{mark}\n")
    _merged(checkout, monkeypatch)
    (checkout / "results" / "app").mkdir(parents=True)
    (checkout / "results" / "app" / "db.json").write_text("{}\n")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


@pytest.mark.parametrize(
    "attributes",
    [
        "/results run-artifact\n/results/keep -run-artifact\n",
        "/results run-artifact\n/results/keep !run-artifact\n",
        "/results run-artifact\n/results/keep/ !run-artifact\n",
        "/results run-artifact\n/results/keep run-artifact=no\n",
        "/results/** run-artifact\n/results/keep/** -run-artifact\n",
    ],
)
def test_keeps_a_folder_a_marked_folder_holds_but_a_rule_says_otherwise_of(repo, monkeypatch, attributes):
    main, checkout = repo
    _commit(checkout, ".gitattributes", attributes)
    _merged(checkout, monkeypatch)
    (checkout / "results" / "keep").mkdir(parents=True)
    (checkout / "results" / "keep" / "run1.json").write_text("{}\n")
    assert "results/" in _refused()
    _kept(main, checkout)


def _results(checkout: Path) -> None:
    (checkout / "results").mkdir()
    (checkout / "results" / "run1.json").write_text("{}\n")


def test_keeps_an_ignored_path_only_the_main_checkout_s_working_tree_marks(repo):
    main, checkout = repo
    (main / ".gitattributes").write_text("/results/** run-artifact\n")
    _results(checkout)
    assert "results/" in _refused()
    _kept(main, checkout)


def test_keeps_an_ignored_path_only_a_commit_the_base_lacks_marks(repo):
    main, checkout = repo
    _git("switch", "-q", "-c", "other", cwd=main)
    _commit(main, ".gitattributes", "/results/** run-artifact\n")
    _results(checkout)
    assert "results/" in _refused()
    _kept(main, checkout)


@pytest.mark.parametrize(
    "where", ["info/attributes", "core.attributesFile", "XDG_CONFIG_HOME", "GIT_TEMPLATE_DIR", "init.templateDir"]
)
def test_keeps_an_ignored_path_only_an_attributes_file_outside_the_repository_marks(repo, monkeypatch, where):
    main, checkout = repo
    outside = main.parent / "outside"
    attributes = outside / ("git" if where == "XDG_CONFIG_HOME" else "info") / "attributes"
    attributes.parent.mkdir(parents=True)
    attributes.write_text("/results/** run-artifact\n")
    match where:
        case "info/attributes":
            shutil.copytree(attributes.parent, main / ".git" / "info", dirs_exist_ok=True)
        case "core.attributesFile":
            _git("config", "core.attributesFile", str(attributes), cwd=main)
        case "XDG_CONFIG_HOME" | "GIT_TEMPLATE_DIR":
            monkeypatch.setenv(where, str(outside))
        case "init.templateDir":
            (main.parent / "gitconfig").write_text(f"[init]\n\ttemplateDir = {outside}\n")
            monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(main.parent / "gitconfig"))
    _commit(main, ".gitattributes", "# no marks\n")
    _git("push", "-q", "origin", "main", cwd=main)
    _results(checkout)
    assert "results/" in _refused()
    _kept(main, checkout)


@pytest.mark.parametrize("replaced", ["commit", "blob"])
def test_keeps_an_ignored_path_only_a_local_replacement_of_the_base_marks(repo, replaced):
    main, checkout = repo
    base = _commit(main, ".gitattributes", "# no marks\n")
    _git("push", "-q", "origin", "main", cwd=main)
    mark = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=main,
        input="/results/** run-artifact\n",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if replaced == "commit":
        tree = subprocess.run(
            ["git", "mktree"],
            cwd=main,
            input=f"100644 blob {mark}\t.gitattributes\n",
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        _git("replace", base, _git("commit-tree", tree, "-m", "local", cwd=main), cwd=main)
    else:
        _git("replace", _git("rev-parse", f"{base}:.gitattributes", cwd=main), mark, cwd=main)
    _results(checkout)
    assert "results/" in _refused()
    _kept(main, checkout)


def test_removes_marked_paths_whatever_object_format_new_repositories_default_to(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/** run-artifact\n")
    _merged(checkout, monkeypatch)
    _results(checkout)
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha256")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def _as_blobless_clone(main: Path, blob: str) -> None:
    (main / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    _git("config", "remote.origin.promisor", "true", cwd=main)
    _git("config", "remote.origin.partialclonefilter", "blob:none", cwd=main)


def test_reads_a_mark_a_partial_clone_has_not_downloaded_yet(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitignore", (checkout / ".gitignore").read_text() + "/data/*\n!/data/.gitattributes\n")
    (checkout / "data").mkdir()
    _commit(checkout, "data/.gitattributes", "/db.json -run-artifact\n")
    _commit(checkout, ".gitattributes", "/data/** run-artifact\n")
    _merged(checkout, monkeypatch)
    _as_blobless_clone(main, _git("rev-parse", "HEAD:data/.gitattributes", cwd=checkout))
    (checkout / "data" / "db.json").write_text("{}\n")
    assert "data/db.json" in _refused()
    _kept(main, checkout)


def test_reads_the_base_s_marks_without_deepening_a_shallow_clone(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/** run-artifact\n")
    _merged(checkout, monkeypatch)
    (main / ".git" / "shallow").write_text(_git("rev-parse", "HEAD", cwd=main) + "\n")
    _results(checkout)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()
    assert _git("rev-parse", "--is-shallow-repository", cwd=main) == "true"


def test_tidies_once_origin_deleted_the_base_the_pr_merged_into(repo, monkeypatch):
    main, checkout = repo
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "parent")
    _results(checkout)
    listed = _refused()
    assert "origin no longer has the PR's base parent" in listed
    assert "  results/" in listed.splitlines()
    _kept(main, checkout)
    cli.main(["tidy", "--branch", "feat", "--accept", "results"])
    assert not checkout.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")
def test_says_nothing_of_a_deleted_base_when_no_file_was_to_be_judged(repo, monkeypatch):
    main, checkout = repo
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "parent")
    _results(checkout)
    (checkout / "results" / "sub").mkdir()
    (checkout / "results" / "sub").chmod(0)
    try:
        listed = _refused()
    finally:
        (checkout / "results" / "sub").chmod(0o755)
    assert "  results/" in listed.splitlines()
    assert "origin no longer has" not in listed
    _kept(main, checkout)


def test_keeps_a_marked_folder_until_accepted_while_git_drops_an_unmark_and_lists_all_else(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/** run-artifact\n!/results/keep/** run-artifact\n")
    _merged(checkout, monkeypatch)
    (checkout / "results" / "keep").mkdir(parents=True)
    (checkout / "results" / "keep" / "mine.json").write_text("{}\n")
    (checkout / "app.py").write_text("edited\n")
    listed = _refused()
    assert "Negative patterns are ignored" in listed
    assert {"  app.py", "  results/"} <= set(listed.splitlines())
    _kept(main, checkout)
    _git("checkout", "app.py", cwd=checkout)
    cli.main(["tidy", "--branch", "feat", "--accept", "results"])
    assert not checkout.exists()


def test_keeps_a_marked_folder_while_git_drops_a_rule_naming_a_macro_that_unmarks(repo, monkeypatch):
    main, checkout = repo
    attributes = "[attr]keep -run-artifact\n/results/** run-artifact\n!/results/mine/** keep\n"
    _commit(checkout, ".gitattributes", attributes)
    _merged(checkout, monkeypatch)
    (checkout / "results" / "mine").mkdir(parents=True)
    (checkout / "results" / "mine" / "notes.md").write_text("the user's\n")
    listed = _refused()
    assert "Negative patterns are ignored" in listed
    assert "  results/" in listed.splitlines()
    _kept(main, checkout)


def test_removes_marked_paths_beside_a_rule_git_drops_that_says_nothing_of_marks(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "!*.png binary\n/results/** run-artifact\n")
    _merged(checkout, monkeypatch)
    _results(checkout)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_judges_a_file_written_into_a_marked_folder_while_the_base_is_fetched(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/generated.json run-artifact\n")
    _merged(checkout, monkeypatch)
    (checkout / "results").mkdir()
    (checkout / "results" / "generated.json").write_text("{}\n")
    fetch = tidy.fetch_tip

    def written_meanwhile(*args, **kwargs):
        (checkout / "results" / "mine.json").write_text("the user's\n")
        return fetch(*args, **kwargs)

    monkeypatch.setattr(tidy, "fetch_tip", written_meanwhile)
    assert "  results/" in _refused().splitlines()
    assert (checkout / "results" / "mine.json").is_file()
    _kept(main, checkout)


def test_judges_each_of_two_folders_named_apart_only_by_case_by_its_own_rules(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitignore", (checkout / ".gitignore").read_text() + "notes/\n")
    for folder, mark in (("Data", "-run-artifact"), ("data", "run-artifact")):
        (checkout / folder).mkdir()
        _commit(checkout, f"{folder}/.gitattributes", f"/notes/** {mark}\n")
    _merged(checkout, monkeypatch)
    for folder in ("Data", "data"):
        (checkout / folder / "notes").mkdir()
        (checkout / folder / "notes" / "n.md").write_text("x\n")
    listed = _refused().splitlines()
    assert "  Data/notes/" in listed
    assert "  data/notes/" not in listed
    _kept(main, checkout)


@pytest.mark.parametrize(
    "attributes",
    [
        "/results run-artifact\n/results/run1.json !run-artifact=banana\n",
        "/results run-artifact\n/results/run1.json !run-artifact\n",
        "/results run-artifact\n/results/run1.json -run-artifact\n",
        "/results run-artifact\n*.json !run-artifact\n",
        "/results run-artifact=true\n",
        "/results/** run-artifact\n/results/run1.json -run-artifact\n",
        "/results/** run-artifact\n/results/run1.json !run-artifact\n",
        "/results/** run-artifact\n/results/run1.json !run-artifact=banana\n",
        "/results/** run-artifact=true\n",
    ],
)
def test_keeps_a_file_git_does_not_report_marked(repo, monkeypatch, attributes):
    main, checkout = repo
    _commit(checkout, ".gitattributes", attributes)
    _merged(checkout, monkeypatch)
    _results(checkout)
    assert "  results/" in _refused().splitlines()
    _kept(main, checkout)


@pytest.mark.parametrize(
    "unrelated", ['"/some !run-artifact folder" export-ignore', "\ufeff# not !run-artifact"], ids=["quoted", "bom"]
)
def test_removes_marked_paths_beside_a_line_naming_the_mark_in_a_pattern_or_comment(repo, monkeypatch, unrelated):
    main, checkout = repo
    _commit(checkout, ".gitattributes", f"{unrelated}\n/results run-artifact\n")
    _merged(checkout, monkeypatch)
    _results(checkout)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_keeps_an_ignored_path_whose_mark_the_base_revoked_after_the_feature_merged(repo, monkeypatch):
    main, checkout = repo
    _commit(checkout, ".gitattributes", "/results/** run-artifact\n")
    _merged(checkout, monkeypatch)
    _git("pull", "-q", "--ff-only", "origin", "main", cwd=main)
    _commit(main, ".gitattributes", "/results/** -run-artifact\n")
    _git("push", "-q", "origin", "main", cwd=main)
    _results(checkout)
    assert "results/" in _refused()
    _kept(main, checkout)


def _merge_ignoring_and_marking(checkout: Path, monkeypatch, pattern: str, attributes: str) -> None:
    _commit(checkout, ".gitignore", (checkout / ".gitignore").read_text() + pattern + "\n")
    _commit(checkout, ".gitattributes", attributes)
    _merged(checkout, monkeypatch)


def test_classes_a_name_starting_with_a_space_as_itself(repo, monkeypatch):
    main, checkout = repo
    _merge_ignoring_and_marking(checkout, monkeypatch, "*.log", "*.log run-artifact\n/keep.log -run-artifact\n")
    (checkout / " keep.log").write_text("made\n")
    (checkout / "keep.log").write_text("the user's\n")
    listed = _refused().splitlines()
    assert "  keep.log" in listed
    assert "   keep.log" not in listed
    _kept(main, checkout)


def test_classes_a_name_holding_a_carriage_return_as_itself(repo, monkeypatch):
    main, checkout = repo
    _merge_ignoring_and_marking(checkout, monkeypatch, "*.rep", '"/report\\n.rep" run-artifact\n')
    (checkout / "report\r.rep").write_text("the user's\n")
    assert "report\r.rep" in _refused()
    _kept(main, checkout)


def test_removes_more_marked_paths_than_one_command_line_holds(repo, monkeypatch):
    main, checkout = repo
    _merge_ignoring_and_marking(checkout, monkeypatch, "*.rep", "*.rep run-artifact\n")
    stem = "r" * 200
    for n in range(os.sysconf("SC_ARG_MAX") // len(stem) + 1):
        (checkout / f"{stem}{n}.rep").write_text("")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can empty any folder")
def test_removes_nothing_while_a_folder_cannot_be_emptied(repo):
    main, checkout = repo
    stuck = checkout / "logs" / "containers"
    stuck.chmod(0o555)  # what a root-owned folder looks like to us: we can't delete what's in it
    try:
        assert str(stuck) in _refused()
        _kept(main, checkout)
        assert (stuck / "backend.log").is_file()
    finally:
        stuck.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")
def test_removes_nothing_while_a_folder_cannot_be_read(repo):
    main, checkout = repo
    stuck = checkout / "logs" / "containers"
    stuck.chmod(0)  # what a container's 0700 folder under another uid looks like: we can't even list it
    try:
        assert str(stuck) in _refused()
        _kept(main, checkout)
    finally:
        stuck.chmod(0o755)
    assert (stuck / "backend.log").is_file()


@docker
def test_removes_nothing_while_a_sticky_folder_holds_files_someone_else_owns(repo, container):
    main, checkout = repo
    # World-writable, but sticky: only a file's owner, or the folder's, may delete the file.
    container("mkdir -m 1777 /d/shared && echo up > /d/shared/backend.log")
    assert str(checkout / "logs" / "shared" / "backend.log") in _refused()
    _kept(main, checkout)


@docker
@pytest.mark.parametrize("mode", ["755", "700"], ids=["can't empty", "can't read"])
def test_names_the_uid_of_a_folder_s_owner_the_host_has_no_account_for(repo, container, mode):
    main, checkout = repo
    container(f"mkdir -m {mode} /d/grafana && echo x > /d/grafana/db && chown -R 42424242 /d/grafana")
    assert f"{checkout / 'logs' / 'grafana'} (owned by uid 42424242)" in _refused()
    _kept(main, checkout)


def test_removes_the_checkout_of_a_branch_a_tag_shares_its_name_with(repo):
    """`git symbolic-ref --short` tells such a branch from the tag as `heads/<branch>`."""
    main, checkout = repo
    _git("tag", "feat", cwd=main)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists() and "feat" not in _branches(main)


def test_keeps_a_branch_another_is_stacked_on(repo, capsys):
    main, checkout = repo
    _git("branch", "child", "feat", cwd=main)
    _git("config", "git-town-branch.child.parent", "feat", cwd=main)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()
    assert "feat" in _branches(main)
    assert "child is stacked on it" in capsys.readouterr().out


def test_refuses_before_the_merge(repo, monkeypatch):
    main, checkout = repo
    monkeypatch.setattr(feature, "pr_merged", lambda state: False)
    assert "hasn't merged" in _refused()
    _kept(main, checkout)


def test_a_branch_in_the_main_checkout_goes_once_the_main_checkout_is_back_on_the_base(repo):
    main, checkout = repo
    _git("worktree", "remove", "--force", str(checkout), cwd=main)
    _git("checkout", "-q", "feat", cwd=main)
    assert "run `feature tidy --branch feat` again" in _refused()
    assert "feat" in _branches(main)
    _git("checkout", "-q", "main", cwd=main)
    cli.main(["tidy", "--branch", "feat"])
    assert "feat" not in _branches(main)


def test_keeps_a_checkout_holding_another_worktree(repo):
    main, checkout = repo
    nested = checkout / ".claude" / "worktrees" / "child"  # .claude/ is ignored, and the main checkout has it too
    _git("worktree", "add", "-q", "-b", "child", str(nested), cwd=main)
    (nested / "unsaved.md").write_text("important work\n")
    assert ".claude/worktrees/child" in _refused()
    _kept(main, checkout)
    assert (nested / "unsaved.md").is_file()


def test_a_registered_worktree_cannot_be_accepted(repo):
    main, checkout = repo
    nested = checkout / ".claude" / "worktrees" / "child"
    _git("worktree", "add", "-q", "-b", "child", str(nested), cwd=main)
    assert "`git worktree remove` it first" in _refused("--accept", ".claude/worktrees/child")
    _kept(main, checkout)


def test_a_worktree_another_repository_registered_cannot_be_accepted(repo, tmp_path):
    main, checkout = repo
    other = tmp_path / "other"
    other.mkdir()
    _git("init", "-q", "-b", "main", cwd=other)
    _git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "o", cwd=other)
    _git("worktree", "add", "-q", "-b", "side", str(checkout / "logs" / "other-worktree"), cwd=other)
    assert "`git worktree remove` it first" in _refused("--accept", "logs/other-worktree")
    _kept(main, checkout)
    assert str(checkout / "logs" / "other-worktree") in _git("worktree", "list", cwd=other)


def test_keeps_a_checkout_holding_a_repo_of_its_own_until_the_user_accepts_it(repo):
    main, checkout = repo
    nested = checkout / "logs" / "clone"  # logs/ is ignored, and the main checkout has it too
    nested.mkdir()
    _git("init", "-q", cwd=nested)
    assert "logs/clone" in _refused()
    _kept(main, checkout)
    cli.main(["tidy", "--branch", "feat", "--accept", "logs/clone"])
    assert not checkout.exists()


def test_keeps_a_checkout_holding_a_bare_repo(repo):
    main, checkout = repo
    backup = checkout / "logs" / "backup.git"
    _git("init", "-q", "--bare", str(backup), cwd=main)
    assert "logs/backup.git" in _refused()
    _kept(main, checkout)


def test_keeps_a_repo_in_a_cache_whatever_state_it_is_in(repo):
    main, checkout = repo
    editable = checkout / ".venv" / "src" / "editable"  # where `pip install -e git+…` clones, to be edited
    editable.mkdir(parents=True)
    _git("init", "-q", cwd=editable)
    (editable / "code.py").write_text("uncommitted edit\n")
    assert ".venv/src/editable" in _refused()
    _kept(main, checkout)
    assert (editable / "code.py").is_file()


def test_finds_a_repo_inside_a_nested_repo(repo):
    main, checkout = repo
    outer = checkout / "logs" / "clone"
    (outer / ".venv" / "inner").mkdir(parents=True)
    _git("init", "-q", cwd=outer)
    _git("init", "-q", cwd=outer / ".venv" / "inner")
    refused = _refused("--accept", "logs/clone")
    assert "logs/clone/.venv/inner" in refused
    _kept(main, checkout)


def test_a_git_dir_s_internals_are_not_taken_for_repos(repo):
    main, checkout = repo
    clone = checkout / "logs" / "clone"
    clone.mkdir()
    _git("init", "-q", cwd=clone)
    (clone / ".git" / "modules" / "sub").mkdir(parents=True)
    _git("init", "-q", "--bare", str(clone / ".git" / "modules" / "sub"), cwd=main)  # a submodule's git dir
    assert "modules" not in _refused()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can empty any folder")
def test_a_folder_that_cannot_be_emptied_inside_a_nested_repo_blocks(repo):
    main, checkout = repo
    clone = checkout / "logs" / "clone"
    clone.mkdir()
    _git("init", "-q", cwd=clone)
    stuck = clone / ".git" / "objects"
    stuck.chmod(0o555)
    try:
        assert str(stuck) in _refused("--accept", "logs/clone")
        _kept(main, checkout)
    finally:
        stuck.chmod(0o755)


@pytest.mark.parametrize(
    "pointer",
    ["gitdir: ../../../.git/modules/src/pkg/static\n", ""],
    ids=["dangling submodule pointer", "empty gitfile"],
)
def test_a_git_file_git_cannot_open_goes_with_its_cache(repo, pointer):
    main, checkout = repo
    package = checkout / ".venv" / "lib" / "site-packages" / "pkg" / "static"
    package.mkdir(parents=True)
    (package / ".git").write_text(pointer)  # what pygaljs ships: a submodule's pointer, its target never packaged
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_a_git_file_git_cannot_open_outside_a_cache_blocks(repo):
    main, checkout = repo
    leftover = checkout / ".claude" / "worktrees" / "moved"  # a worktree moved by hand, its registration pruned
    leftover.mkdir(parents=True)
    (leftover / ".git").write_text("gitdir: /nowhere/.git/worktrees/moved\n")
    (leftover / "notes.md").write_text("important work\n")
    assert ".claude/worktrees/moved" in _refused()
    _kept(main, checkout)


def test_accepts_an_ignored_folder_as_tidy_prints_it(repo):
    main, checkout = repo
    (checkout / "results").mkdir()
    (checkout / "results" / "run1.json").write_text("{}\n")
    assert "results/" in _refused()
    cli.main(["tidy", "--branch", "feat", "--accept", "results/"])
    assert not checkout.exists()


def test_a_submodule_goes_once_the_user_accepts_it(repo, tmp_path, monkeypatch):
    main, checkout = repo
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    _git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "u", cwd=upstream)
    _git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(upstream), "sub", cwd=checkout)
    _git("commit", "-q", "-m", "sub", cwd=checkout)
    head = _git("rev-parse", "HEAD", cwd=checkout)
    monkeypatch.setattr(github, "pr_head_sha", lambda number: head)
    assert "sub" in _refused()
    _kept(main, checkout)
    cli.main(["tidy", "--branch", "feat", "--accept", "sub"])
    assert not checkout.exists()


def _t3_db(home: Path | None = None) -> Path:
    return t3.database(home or Path(os.environ["T3CODE_HOME"]))


def _t3_project(project: str, root: Path | str, *, deleted: bool = False) -> None:
    with closing(sqlite3.connect(_t3_db())) as conn, conn:
        conn.execute(
            "INSERT INTO projection_projects VALUES (?, ?, ?, ?)",
            (project, project, str(root), "2026-12-03T00:00:00Z" if deleted else None),
        )


def _t3_thread(
    thread: str,
    folder: Path | None,
    *,
    parent: str | None = None,
    relationship: str | None = None,
    project: str = "elsewhere",
    archived: bool = False,
    home: Path | None = None,
) -> None:
    """A thread as T3 records it in its state database: the columns and payload fields `t3.py` reads. A thread
    with no `folder` works in its project's."""
    payload = {
        "id": thread,
        "worktreePath": str(folder) if folder else None,
        "lineage": {"parentThreadId": parent, "relationshipToParent": relationship, "rootThreadId": parent or thread},
    }
    with closing(sqlite3.connect(_t3_db(home))) as conn, conn:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, ?, ?, NULL, ?)",
            (thread, project, f"Ship {thread}", "2026-12-03T00:00:00Z" if archived else None, json.dumps(payload)),
        )


def _archive(thread: str) -> None:
    with closing(sqlite3.connect(_t3_db())) as conn, conn:
        conn.execute(
            "UPDATE orchestration_v2_projection_threads SET archived_at = 'now' WHERE thread_id = ?", (thread,)
        )


def test_keeps_the_checkout_and_branch_a_t3_thread_is_rooted_in(repo):
    main, checkout = repo
    _t3_thread("mcp:ship-feat", checkout)
    refused = _refused()
    assert 'the T3 thread "Ship mcp:ship-feat" (mcp:ship-feat)' in refused and str(checkout) in refused
    _kept(main, checkout)


def test_a_reviewers_thread_keeps_the_checkout_until_the_thread_it_is_a_subagent_of_is_archived(repo):
    main, checkout = repo
    _t3_thread("mcp:ship-feat", main)
    _t3_thread("thread:subagent:round", main, parent="mcp:ship-feat", relationship="subagent")
    _t3_thread("thread:subagent:review", checkout, parent="thread:subagent:round", relationship="subagent")
    assert 'the T3 thread "Ship mcp:ship-feat" (mcp:ship-feat)' in _refused()
    _kept(main, checkout)
    _archive("mcp:ship-feat")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists() and "feat" not in _branches(main)


def test_a_fork_keeps_its_checkout_once_the_thread_it_was_forked_from_is_archived(repo):
    main, checkout = repo
    _t3_thread("mcp:ship-feat", checkout, archived=True)
    _t3_thread("fork", checkout, parent="mcp:ship-feat", relationship="fork")
    _t3_thread("forks-reviewer", checkout, parent="fork", relationship="subagent")
    refused = _refused()
    assert 'the T3 thread "Ship fork" (fork), until it\'s archived: 2 of its threads' in refused
    assert "mcp:ship-feat" not in refused
    _kept(main, checkout)


def test_the_threads_one_thread_owns_in_one_folder_are_one_root_counting_them(repo):
    """A shipping thread starts a thread for each reviewer and round, all in its folder: thousands of them on a busy
    machine, each of which would be resolved again for every checkout a sweep asks about."""
    main, checkout = repo
    _t3_thread("mcp:ship-feat", checkout)
    for n in range(50):
        _t3_thread(f"review:{n}", checkout, parent="mcp:ship-feat", relationship="subagent")
    _t3_thread("review:main", main, parent="mcp:ship-feat", relationship="subagent")
    found = t3.threads(procs.Processes.read())
    assert sorted(found, key=lambda row: row[0]) == [
        (str(main), t3.Thread("mcp:ship-feat", "Ship mcp:ship-feat"), 1),
        (str(checkout), t3.Thread("mcp:ship-feat", "Ship mcp:ship-feat"), 51),
    ]
    assert "until it's archived: 51 of its threads (it, or its subagents) are here" in _refused()


@pytest.mark.parametrize("counts", [(1, 1), (2, 2), (1, 2)], ids=["one and one", "two and two", "one and two"])
def test_a_thread_whose_threads_are_in_two_folders_of_a_checkout_is_named_once_with_them_all(counts):
    _t3_thread("T", Path("/w"))
    for folder, n in zip(("/w", "/w/sub"), counts):
        for i in range(n - (folder == "/w")):
            _t3_thread(f"T:{folder}:{i}", Path(folder), parent="T", relationship="subagent")
    found = t3.threads(procs.Processes.read())
    everyone = roots.Everyone([roots.ThreadRoot(folder, thread, n) for folder, thread, n in found], {})
    assert [str(held) for held in rooted.rooted_in("/w", everyone)] == [
        f'the T3 thread "Ship T" (T), until it\'s archived: {sum(counts)} of its threads (it, or its subagents) are '
        "here (in /w, /w/sub)"
    ]


def test_a_subagent_whose_thread_is_gone_from_the_table_keeps_its_checkout(repo):
    main, checkout = repo
    _t3_thread("orphan", checkout, parent="gone", relationship="subagent")
    assert "the T3 thread gone, until it's archived" in _refused()
    _kept(main, checkout)


def test_a_thread_whose_subagent_lineage_loops_keeps_its_checkout(repo):
    main, checkout = repo
    _t3_thread("A", checkout, parent="B", relationship="subagent")
    _t3_thread("B", checkout, parent="A", relationship="subagent")
    refused = _refused()
    assert 'the T3 thread "Ship A" (A)' in refused and 'the T3 thread "Ship B" (B)' in refused
    _kept(main, checkout)


def test_a_thread_working_in_its_projects_own_folder_keeps_that_checkout(repo):
    main, checkout = repo
    _t3_project("feat-project", checkout)
    _t3_thread("in-the-project", None, project="feat-project")
    assert 'the T3 thread "Ship in-the-project" (in-the-project)' in _refused()
    _kept(main, checkout)


def test_a_thread_of_a_deleted_project_keeps_nothing_by_the_projects_folder(repo):
    main, checkout = repo
    _t3_project("feat-project", checkout, deleted=True)
    _t3_thread("in-the-project", None, project="feat-project")
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_a_t3_home_without_its_database_fails_naming_where_it_looked(repo):
    main, checkout = repo
    db = _t3_db()
    db.unlink()
    with pytest.raises(roots.Unknown, match=f"its state database isn't at {db}"):
        cli.main(["tidy", "--branch", "feat"])
    _kept(main, checkout)


def test_a_relative_t3_home_is_taken_from_the_cwd(repo, monkeypatch):
    main, checkout = repo
    monkeypatch.setenv("T3CODE_HOME", os.path.relpath(os.environ["T3CODE_HOME"], main))
    _t3_thread("mcp:ship-feat", checkout)
    assert "mcp:ship-feat" in _refused()


def test_a_machine_without_t3_has_no_threads(repo, monkeypatch, tmp_path):
    main, checkout = repo
    monkeypatch.delenv("T3CODE_HOME")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_inside_a_t3_thread_a_missing_database_fails(repo, monkeypatch, tmp_path):
    main, checkout = repo
    monkeypatch.delenv("T3CODE_HOME")
    monkeypatch.setenv("T3CODE_THREAD_ID", "mcp:this-one")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    with pytest.raises(roots.Unknown, match="set T3CODE_HOME"):
        cli.main(["tidy", "--branch", "feat"])
    _kept(main, checkout)


@pytest.fixture
def t3_server(tmp_path, monkeypatch):
    """Start a process whose command line is `<…>/t3 serve [--base-dir <home>]`, as T3's server's is, and named for
    its main thread, as Node names T3's. Running T3 servers are read again, this machine's own among them."""
    monkeypatch.setattr(t3, "_server_homes", T3_SERVER_HOMES)
    shell = tmp_path / "server" / "node-MainThread"
    shell.parent.mkdir()
    shutil.copy("/bin/sh", shell)
    started: list[subprocess.Popen] = []

    def start(*base_dir: str, cwd: Path, env: dict[str, str] | None = None) -> None:
        # What `sh` runs: it waits on its stdin. Written once per folder: rewriting it empties it for a moment, and a
        # server started there just before that may read it empty and end.
        script = cwd / "serve"
        if not script.exists():
            script.write_text("read _\n")
        argv = [str(shell.parent / "t3"), "serve", *(["--base-dir", *base_dir] if base_dir else [])]
        started.append(subprocess.Popen(argv, executable=shell, cwd=cwd, env=env, stdin=subprocess.PIPE))

    yield start
    for proc in started:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_the_t3_home_is_the_base_dir_of_the_running_t3_server(repo, monkeypatch, t3_server):
    main, checkout = repo
    home = Path(os.environ["T3CODE_HOME"])
    _t3_thread("mcp:ship-feat", checkout)
    monkeypatch.delenv("T3CODE_HOME")
    t3_server(str(home), cwd=home)
    assert home in t3.homes(procs.Processes.read())
    assert "mcp:ship-feat" in _refused()
    _kept(main, checkout)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_a_t3_servers_relative_base_dir_is_taken_from_the_servers_own_cwd(repo, monkeypatch, t3_server):
    main, checkout = repo
    home = Path(os.environ["T3CODE_HOME"])
    _t3_thread("mcp:ship-feat", checkout)
    monkeypatch.delenv("T3CODE_HOME")
    t3_server(home.name, cwd=home.parent)
    assert home in t3.homes(procs.Processes.read()) and main / home.name not in t3.homes(procs.Processes.read())
    assert "mcp:ship-feat" in _refused()


@pytest.mark.skipif(sys.platform != "linux", reason="a process's environment is read from /proc")
def test_a_t3_server_without_a_base_dir_keeps_its_state_in_its_own_t3code_home(repo, monkeypatch, t3_server):
    main, checkout = repo
    home = Path(os.environ["T3CODE_HOME"])
    _t3_thread("mcp:ship-feat", checkout)
    monkeypatch.delenv("T3CODE_HOME")
    t3_server(cwd=main, env={"T3CODE_HOME": str(home), "HOME": str(main)})
    t3_server(cwd=main, env={"HOME": str(home.parent)})
    assert {home, home.parent / ".t3"} <= set(t3.homes(procs.Processes.read()))


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_a_t3code_home_set_here_adds_to_the_homes_of_the_running_t3_servers(repo, t3_server, tmp_path):
    main, checkout = repo
    served = t3_home(tmp_path / "served")
    _t3_thread("mcp:ship-feat", checkout, home=served)
    t3_server(str(served), cwd=tmp_path)
    assert "mcp:ship-feat" in _refused()
    _kept(main, checkout)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's environment is read from /proc")
def test_an_empty_t3code_home_is_unset_here_and_for_a_t3_server(repo, monkeypatch, t3_server, tmp_path):
    main, _ = repo
    monkeypatch.setenv("T3CODE_HOME", "")
    t3_server(cwd=main, env={"T3CODE_HOME": "", "HOME": str(tmp_path)})
    homes = t3.homes(procs.Processes.read())
    assert tmp_path / ".t3" in homes and main not in homes and Path.cwd() not in homes


def _procargs2(executable: str, argv: list[str], environ: list[bytes]) -> bytes:
    """`KERN_PROCARGS2` as macOS gives it, padding and Apple's own strings after the environment."""
    return (
        len(argv).to_bytes(4, sys.byteorder)
        + os.fsencode(executable)
        + b"\0\0\0\0"
        + b"".join(os.fsencode(arg) + b"\0" for arg in argv)
        + b"".join(entry + b"\0" for entry in environ)
        + b"\0ptr_munge=\0executable_path=/x\0\0\0"
    )


@pytest.mark.parametrize("environ", [[b"HOME=/Users/v", b"T3CODE_HOME=/Users/v/t3", b"EMPTY="], []])
def test_the_executable_command_line_and_environment_macos_gives_keep_each_argument_whole(environ):
    executable = "/Applications/T3 Code.app/Contents/Resources/t3"
    argv = ["t3", "serve", "--base-dir", "/Users/v/Library/T3 Code"]
    args = procs.parse_procargs2(_procargs2(executable, argv, environ))
    assert args.executable == executable and args.argv == tuple(argv)
    process = procs.Process(1, frozenset({"t3"}), 1, 1, "t3", args.argv, args.environment)
    assert procs._MacOS.environ(process) == dict(entry.decode().split("=", 1) for entry in environ)
    assert procs.option(args.argv, "--base-dir") == "/Users/v/Library/T3 Code" and t3._serving(args.argv)


def test_on_macos_a_process_is_shown_by_its_executable_and_found_by_its_first_argument_too(monkeypatch):
    """Claude's native installer runs `~/.local/share/claude/versions/<version>`; a login shell's first argument is
    `-zsh`, and a program may set or rewrite its own, as npm's Claude Code, which node runs, sets it to `claude`."""
    versions = Path.home() / ".local" / "share" / "claude" / "versions"
    me = os.getuid()
    _fake_macos_ps(
        monkeypatch,
        [
            (101, me, me, 1, f"{versions}/2.1.332", ["claude"]),
            (102, me, me, 1, "/opt/homebrew/bin/codex", ["codex"]),
            (103, me, me, 1, "/Applications/T3 Code.app/Contents/Resources/t3", ["t3", "serve"]),
            (104, me, me, 103, "/bin/zsh", ["-zsh"]),
            (105, me, me, 1, "/opt/homebrew/bin/node", ["claude", "--resume"]),
        ],
    )
    assert procs._MacOS.mine() == [
        procs.Process(101, frozenset({"claude"}), 1, 101, "claude", ("claude",)),
        procs.Process(102, frozenset({"codex"}), 1, 102, "codex", ("codex",)),
        procs.Process(103, frozenset({"t3"}), 1, 103, "t3", ("t3", "serve")),
        procs.Process(104, frozenset({"zsh", "-zsh"}), 103, 104, "zsh", ("-zsh",)),
        procs.Process(105, frozenset({"node", "claude"}), 1, 105, "node", ("claude", "--resume")),
    ]


def test_on_macos_a_process_whose_executable_is_gone_is_named_by_the_path_it_ran(monkeypatch, tmp_path):
    """A Claude Code session of a version an update has since removed, and a Homebrew binary `brew cleanup` took:
    the kernel's record of what each ran stays, though the path no longer leads anywhere."""
    versions = Path.home() / ".local" / "share" / "claude" / "versions"
    me = os.getuid()
    gone = tmp_path / "Cellar" / "node" / "22.1.0" / "bin" / "node"
    _fake_macos_ps(
        monkeypatch,
        [(401, me, me, 1, f"{versions}/2.0.1-removed", ["claude"]), (402, me, me, 1, str(gone), ["node", "x.js"])],
    )
    assert not gone.exists() and [(proc.name, proc.names) for proc in procs._MacOS.mine()] == [
        ("claude", frozenset({"claude"})),
        ("node", frozenset({"node", "x"})),
    ]


def test_on_macos_a_script_an_interpreter_runs_is_found_by_its_name(monkeypatch, tmp_path):
    """npm's Codex is a script, `#!/usr/bin/env node`, that the kernel gives node by its path, and which starts the
    native `codex`, an arch-named binary behind a `codex` link. A program given the script to read (an editor, a
    pager) is no interpreter, so it doesn't run as it."""
    launcher = tmp_path / "codex"
    launcher.write_text("#!/usr/bin/env node\n")
    launcher.chmod(0o755)
    native = "/opt/homebrew/lib/node_modules/@openai/codex/vendor/aarch64-apple-darwin/codex/codex-aarch64-apple-darwin"
    me = os.getuid()
    _fake_macos_ps(
        monkeypatch,
        [
            (301, me, me, 1, "/opt/homebrew/bin/node", ["node", str(launcher), "--yolo"]),
            (302, me, me, 301, native, ["codex", "--yolo"]),
            (303, me, me, 1, "/usr/bin/vim", ["vim", str(tmp_path / "claude")]),
            (304, me, me, 1, "/usr/bin/vim", ["vim", str(launcher)]),
            (305, me, me, 1, "/usr/bin/less", ["less", str(launcher)]),
            (306, me, me, 1, "/usr/bin/python3", ["python3", str(launcher)]),
        ],
    )
    assert [proc.names for proc in procs._MacOS.mine()] == [
        frozenset({"node", "codex"}),
        frozenset({"codex-aarch64-apple-darwin", "codex"}),
        frozenset({"vim"}),
        frozenset({"vim"}),
        frozenset({"less"}),
        frozenset({"python3", "codex"}),
    ]


@pytest.mark.parametrize(
    ("name", "argv", "names"),
    [
        ("node", ("node", "/opt/homebrew/bin/codex", "--yolo"), {"node", "codex"}),
        ("bun", ("bun", "codex.js"), {"bun", "codex"}),
        ("deno", ("deno", "/usr/local/bin/claude"), {"deno", "claude"}),
        ("python", ("python", "/home/me/bin/codex.py"), {"python", "codex"}),
        ("python3", ("python3", "/home/me/bin/codex"), {"python3", "codex"}),
        ("python3.13", ("/usr/bin/python3.13", "/home/me/bin/codex"), {"python3.13", "codex"}),
        ("node", ("node",), {"node"}),
        ("node", ("claude", "--resume"), {"node", "claude"}),
        ("vim", ("vim", "/opt/homebrew/bin/codex"), {"vim"}),
        ("less", ("less", "/opt/homebrew/bin/claude"), {"less"}),
        ("nodejs-helper", ("nodejs-helper", "/opt/homebrew/bin/codex"), {"nodejs-helper"}),
    ],
)
def test_a_script_runs_as_itself_only_under_a_script_interpreter(name, argv, names):
    assert procs._names(name, argv) == names


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_a_process_waiting_on_a_fifo_its_first_argument_names_doesnt_hang_the_read(running, tmp_path):
    """`cat <fifo>` waits for a writer: opening the FIFO to read its shebang would wait with it, for good. Only a
    regular file can be a script the kernel ran by its shebang."""
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    cat = subprocess.Popen(["cat", str(fifo)], stdout=subprocess.PIPE, process_group=0)
    running.started[cat.pid] = cat
    read = "from ship import processes; print(len(processes.Processes.read().mine))"
    subprocess.run([sys.executable, "-c", read], check=True, timeout=20, stdout=subprocess.DEVNULL)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_no_path_a_process_arguments_name_is_opened_or_looked_up_nor_quoted(repo, running, tmp_path, monkeypatch):
    """A process's arguments can name a FIFO, a terminal or a path too long to open, or hold a secret: reading who
    is rooted in a checkout opens, stats and lists none of them, even under an interpreter's name, and the refusal
    quotes none of them."""
    main, checkout = repo
    sentinel = f"/s3cr3t-token-{'x' * 300}"
    node = tmp_path / "node"
    node.symlink_to(shutil.which("tail"))
    tail = subprocess.Popen(
        [node, sentinel, "-F"], cwd=checkout, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE, process_group=0
    )
    running.started[tail.pid] = tail
    touched = []
    calls = [(os, call) for call in ("open", "stat", "lstat", "access", "listdir", "scandir", "readlink")]
    for module, call in [*calls, (io, "open"), (builtins, "open")]:
        real = getattr(module, call)

        def spy(path=".", *args, real=real, **kwargs):
            if isinstance(path, (str, bytes, os.PathLike)):
                touched.append(os.fsdecode(path))
            return real(path, *args, **kwargs)

        monkeypatch.setattr(module, call, spy)
    refused = _refused()
    assert f"process {tail.pid} (`node`) (in {checkout}): `kill {tail.pid}` stops it" in refused
    assert "s3cr3t" not in refused
    assert touched and [path for path in touched if "s3cr3t" in path] == []
    _kept(main, checkout)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's program is read from /proc")
def test_a_program_whose_privileges_cant_be_read_fails_naming_the_process_not_its_path(running, tmp_path, monkeypatch):
    """The program's path is the process's first argument, which can hold a secret."""
    program = tmp_path / "s3cr3t-token" / "sleep"
    program.parent.mkdir()
    shutil.copy(shutil.which("sleep"), program)
    sleep = subprocess.Popen([str(program), "600"], stdout=subprocess.PIPE, process_group=0)
    running.started[sleep.pid] = sleep

    def unreadable(path: str) -> bool:
        raise OSError(errno.EIO, os.strerror(errno.EIO), path)

    monkeypatch.setattr(procs, "_file_capabilities", unreadable)
    with pytest.raises(OSError) as failed:
        procs._Linux._privileged(sleep.pid, "sleep")
    assert str(failed.value) == f"[Errno 5] reading the program of process {sleep.pid} (`sleep`): Input/output error"


def _fake_macos_ps(monkeypatch, table: list[tuple[int, int, int, int, str, list[str]]]) -> None:
    """`ps` and `KERN_PROCARGS2` as macOS gives them for `table`'s processes, each (pid, real uid,
    effective uid, parent pid, executable, arguments), each the leader of its own process group, and Apple's `ps -o
    comm` prints the first argument."""
    columns = {
        "pid": lambda row: row[0],
        "ruid": lambda row: row[1],
        "uid": lambda row: row[2],
        "ppid": lambda row: row[3],
        "pgid": lambda row: row[0],
        "comm": lambda row: row[5][0],
    }

    def ps(cmd: list[str]) -> str:
        fields = [cmd[i + 1].removesuffix("=") for i, arg in enumerate(cmd) if arg == "-o"]
        if "-U" in cmd:
            rows = [row for row in table if row[1] == int(cmd[cmd.index("-U") + 1])]
        else:
            assert "-A" in cmd
            rows = table
        return "\n".join(" ".join(str(columns[field](row)) for field in fields) for row in rows)

    def sysctl(mib: list[int], into: ctypes.Array, size: int) -> int:
        assert mib[:2] == [procs._CTL_KERN, procs._KERN_PROCARGS2]
        read.append(pid := mib[2])
        _, _, _, _, executable, argv = next(row for row in table if row[0] == pid)
        data = _procargs2(executable, argv, [b"PWD=/work", b"HOME=/Users/v"])
        ctypes.memmove(into, data, len(data))
        return len(data)

    monkeypatch.setattr(procs, "run", ps)
    read = []
    monkeypatch.setattr(procs, "_procargs_buffer", lambda: read.append("buffer") or ctypes.create_string_buffer(4096))
    monkeypatch.setattr(procs, "_sysctl", sysctl)
    return read


def test_on_macos_each_process_s_arguments_are_read_once_into_one_buffer(monkeypatch):
    me = os.getuid()
    read = _fake_macos_ps(
        monkeypatch, [(501, me, me, 1, "/bin/zsh", ["-zsh"]), (502, me, me, 501, "/usr/bin/vim", ["vim", "notes"])]
    )
    procs._MacOS.mine()
    assert read == ["buffer", 501, 502]


def test_on_macos_only_a_session_s_environment_is_decoded_and_none_is_read_again(monkeypatch):
    """The listing reads each process's environment with its arguments: decoding it for each process only to drop
    it, and reading it again for a session, was work for nothing, and could see another process under a reused pid."""
    me = os.getuid()
    read = _fake_macos_ps(
        monkeypatch,
        [(601, me, me, 1, "/bin/zsh", ["-zsh"]), (602, me, me, 601, "/opt/homebrew/bin/node", ["claude"])],
    )
    decoded, environ = [], procs._environ
    monkeypatch.setattr(procs, "_environ", lambda entries: decoded.append(entries) or environ(entries))
    monkeypatch.setattr(procs._MacOS, "cwds", lambda pids: dict.fromkeys(pids, "/w"))
    found = roots.agent_sessions(procs.Processes(procs._MacOS, procs._MacOS.mine()))
    assert [(root.folder, root.holder.pid) for root in found] == [("/w", 602), ("/work", 602)]
    assert read == ["buffer", 601, 602] and len(decoded) == 1


def test_on_macos_only_what_the_kernel_wrote_of_a_process_s_arguments_is_copied(monkeypatch):
    """The buffer holds `kern.argmax` bytes, 1 MiB: copying all of it for each process, to slice a few KiB of
    arguments from, copied a GiB a tidy on a busy Mac."""
    written = (1).to_bytes(4, sys.byteorder) + b"/bin/zsh\0\0\0-zsh\0HOME=/Users/v\0\0"

    def sysctl(mib: list[int], into: ctypes.Array, size: int) -> int:
        ctypes.memmove(into, written, len(written))
        return len(written)

    monkeypatch.setattr(procs, "_sysctl", sysctl)
    buffer = ctypes.create_string_buffer(1 << 20)
    tracemalloc.start()
    try:
        args = procs._MacOS.procargs(7, buffer)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert (args.executable, args.argv) == ("/bin/zsh", ("-zsh",)) and peak < 64 << 10


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS's")
def test_on_macos_a_process_s_arguments_are_the_kernels_record_none_once_it_ended():
    ended = subprocess.Popen(["true"])
    ended.wait()
    buffer = procs._procargs_buffer()
    assert procs._MacOS.procargs(os.getpid(), buffer).argv == tuple(sys.orig_argv)
    assert procs._MacOS.procargs(ended.pid, buffer) is None


def test_on_macos_a_setuid_process_the_user_started_isnt_theirs(monkeypatch):
    """Terminal's `login -pf <user>`, the parent of each tab's shell, and a waiting `sudo` run as the user's real uid
    and root's effective one: the user can't read their folders, and they can't hold one of the user's checkouts."""
    me = os.getuid()
    _fake_macos_ps(
        monkeypatch,
        [
            (201, me, me, 202, "/bin/zsh", ["-zsh"]),
            (202, me, 0, 1, "/usr/bin/login", ["login", "-pf", "v"]),
            (1, 0, 0, 0, "/sbin/launchd", ["/sbin/launchd"]),
        ],
    )
    assert procs._MacOS.mine() == [procs.Process(201, frozenset({"zsh", "-zsh"}), 202, 201, "zsh", ("-zsh",))]


@pytest.fixture
def agent_process(tmp_path):
    binaries = tmp_path / "bin"
    binaries.mkdir()
    started: list[subprocess.Popen] = []

    def start(name: str, *args: str, cwd: Path, pwd: Path | bytes) -> subprocess.Popen:
        """A process named `name`, with `args` on its command line: a shell waiting on its stdin."""
        binary = binaries / name
        if not binary.exists():
            shutil.copy("/bin/sh", binary)
        env = os.environb | {b"PWD": pwd if isinstance(pwd, bytes) else os.fsencode(pwd)}
        proc = subprocess.Popen([str(binary), "-c", "read _", name, *args], cwd=cwd, env=env, stdin=subprocess.PIPE)
        started.append(proc)
        return proc

    yield start
    for proc in started:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="a session's start folder is read from /proc")
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_keeps_a_checkout_a_live_agent_session_started_in_after_it_left(repo, agent_process, agent):
    """The close skill says to leave the checkout first, but a session whose root it is can't leave its root."""
    main, checkout = repo
    proc = agent_process(agent, cwd=main, pwd=checkout)
    assert f"the {roots.AGENTS[agent].title} session of process {proc.pid} (in {checkout})" in _refused()
    _kept(main, checkout)
    proc.kill()
    proc.wait()
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="a session's command line is read from /proc")
@pytest.mark.parametrize("flag", [["-C", "{}"], ["--cd", "{}"], ["--cd={}"]], ids=["-C", "--cd", "--cd="])
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_keeps_the_checkout_a_codex_session_was_started_on_with_its_folder_flag(repo, agent_process, flag, relative):
    """`codex -C <dir>` works in <dir> and leaves its process's cwd, and `PWD`, where it was started."""
    main, checkout = repo
    folder = os.path.relpath(checkout, main) if relative else str(checkout)
    proc = agent_process("codex", *(arg.format(folder) for arg in flag), cwd=main, pwd=main)
    assert f"the Codex session of process {proc.pid} (in {checkout})" in _refused()
    _kept(main, checkout)


def test_keeps_the_checkout_of_an_agent_that_runs_as_a_script_an_interpreter_runs(repo, running, tmp_path):
    """npm's Codex is `#!/usr/bin/env node`: the kernel names the process for the interpreter `env` runs, which it
    gives the script by its path, and the process runs in the checkout as the native `codex`'s parent."""
    main, checkout = repo
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text(f"#!/usr/bin/env {sys.executable}\nimport sys\nsys.stdin.read()\n")
    launcher.chmod(0o755)
    proc = subprocess.Popen([launcher], cwd=checkout, stdin=subprocess.PIPE, stdout=subprocess.PIPE, process_group=0)
    running.started[proc.pid] = proc
    assert f"the Codex session of process {proc.pid} (in {checkout})" in _refused()
    _kept(main, checkout)


SHELL_STARTS_A_SESSION = (
    "import subprocess, sys; inner = subprocess.Popen(['sh', '-c', sys.argv[1] + ' -c \"import sys; sys.stdin.read()\"; :'],"
    " cwd=sys.argv[2], stdin=subprocess.PIPE); print(inner.pid, flush=True); sys.stdin.read()"
)


@pytest.mark.skipif(sys.platform != "linux", reason="a shell's children are read from /proc")
def test_a_session_that_a_session_started_through_a_shell_is_its_own(repo, running, tmp_path):
    """`claude -p` run by a Claude session's Bash in the checkout ends on its own, whatever the outer one does."""
    main, checkout = repo
    claude = tmp_path / "claude"
    claude.symlink_to(sys.executable)
    outer, [shell] = running(SHELL_STARTS_A_SESSION, main, str(claude), str(checkout), prints=1, binary=str(claude))
    deadline = time.monotonic() + 10
    while not (inner := [int(pid) for pid in Path(f"/proc/{shell}/task/{shell}/children").read_text().split()]):
        assert time.monotonic() < deadline, "the shell started no session"
        time.sleep(0.01)
    refused = _refused()
    assert f"the Claude session of process {inner[0]} (in {checkout})" in refused
    assert f"session of process {outer}" not in refused


def test_npm_s_codex_its_launcher_and_the_native_codex_it_starts_are_one_session(repo, running, tmp_path):
    """The launcher stays the native `codex`'s parent: the user ran one agent, which ends as one."""
    main, checkout = repo
    native = tmp_path / "vendor" / "codex"
    native.parent.mkdir()
    native.symlink_to(shutil.which("sleep"))
    launcher = tmp_path / "bin" / "codex"
    launcher.parent.mkdir()
    launcher.write_text(
        f"#!/usr/bin/env {sys.executable}\nimport subprocess, sys\n"
        f"print(subprocess.Popen([{str(native)!r}, '600'], cwd={str(checkout / 'logs')!r}).pid, flush=True)\n"
        "sys.stdin.read()\n"
    )
    launcher.chmod(0o755)
    proc = subprocess.Popen(
        [launcher], cwd=checkout, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, process_group=0
    )
    running.started[proc.pid] = proc
    child = int(proc.stdout.readline())
    refused = _refused()
    assert f"the Codex session of process {proc.pid} (in {checkout}, {checkout / 'logs'})" in refused
    assert f"process {child}" not in refused
    _kept(main, checkout)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_each_process_s_command_line_is_read_once_and_only_a_session_s_environment(
    agent_process, tmp_path, monkeypatch
):
    """A second read is work for nothing, and may see another process under a reused pid."""
    agent_process("claude", cwd=tmp_path, pwd=tmp_path)
    read_bytes, read = Path.read_bytes, []

    def counted(path: Path) -> bytes:
        if path.name in ("cmdline", "environ"):
            read.append((int(path.parts[2]), path.name))
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", counted)
    processes = procs.Processes.read()
    roots.agent_sessions(processes)
    sessions = {proc.pid for proc in processes.mine if proc.names & roots.AGENTS.keys()}
    assert Counter(pid for pid, entry in read if entry == "cmdline") == Counter(proc.pid for proc in processes.mine)
    assert {pid for pid, entry in read if entry == "environ"} == sessions


@pytest.mark.skipif(sys.platform != "linux", reason="a session's start folder is read from /proc")
@pytest.mark.parametrize("pwd", [b"", b"relative", b"/tmp/\xff"], ids=["empty", "relative", "not UTF-8"])
def test_a_sessions_pwd_counts_only_as_an_absolute_path(repo, agent_process, pwd):
    main, _ = repo
    proc = agent_process("claude", cwd=main, pwd=pwd)
    folders = [root.folder for root in roots.agent_sessions(procs.Processes.read()) if root.holder.pid == proc.pid]
    assert folders == [str(main)] + ([os.fsdecode(pwd)] if pwd.startswith(b"/") else [])


def _fake_proc_pidinfo(monkeypatch, read) -> list[tuple[int, int]]:
    """macOS's `proc_pidinfo`, which gives `read(pid)`: a process's folder (bytes) and its link count, 2 unless
    given (`(path, links)`), or the errno it fails with."""
    asked = []

    class Libc:
        @staticmethod
        def proc_pidinfo(pid, flavor, arg, buffer, size):
            asked.append((pid, flavor))
            if isinstance(got := read(pid), int):
                ctypes.set_errno(got)
                return 0
            path, links = got if isinstance(got, tuple) else (got, 2)
            info = buffer._obj
            info.pvi_cdir.vip_path, info.pvi_rdir.vip_path = path, b"/"
            info.pvi_cdir.vip_stat.vst_nlink, info.pvi_rdir.vip_stat.vst_nlink = links, 2
            return size

    monkeypatch.setattr(procs, "_libc", Libc)
    return asked


def test_on_macos_a_processs_folder_is_the_kernels_current_folder_of_it(monkeypatch):
    """`proc_pidinfo`'s record of the folder, as the kernel holds it: lsof's `-F n` gave a line of text, which an error
    (`cwd info error: …`) or a path it escaped for the C locale read as the folder."""
    folders = {1: "/work/caf\u00e9".encode(), 2: b"/work/a\nb"}
    asked = _fake_proc_pidinfo(monkeypatch, folders.__getitem__)
    assert procs._MacOS.cwds([1, 2]) == {1: "/work/caf\u00e9", 2: "/work/a\nb"}
    assert asked == [(1, procs._PROC_PIDVNODEPATHINFO), (2, procs._PROC_PIDVNODEPATHINFO)]


def test_on_macos_a_process_that_ended_before_its_folder_is_read_has_none(monkeypatch):
    _fake_proc_pidinfo(monkeypatch, lambda pid: errno.ESRCH if pid == 2 else b"/work")
    assert procs._MacOS.cwds([1, 2]) == {1: "/work"}


def test_on_macos_a_running_process_whose_folder_cant_be_read_fails(monkeypatch):
    _fake_proc_pidinfo(monkeypatch, lambda pid: errno.EPERM)
    with pytest.raises(OSError, match="proc_pidinfo of the folder of process 7: Operation not permitted"):
        procs._MacOS.cwds([7])


def test_on_macos_a_folder_read_as_empty_fails(monkeypatch):
    _fake_proc_pidinfo(monkeypatch, lambda pid: b"")
    with pytest.raises(RuntimeError, match="proc_pidinfo gave no folder of process 7"):
        procs._MacOS.cwds([7])


def test_on_macos_a_process_in_a_removed_folder_is_in_none(monkeypatch):
    """A shell left in a worktree removed under it: XNU fills the folder's `vnode_info`, links 0, and leaves the
    path empty, as it can't build one for a folder that has no parent, which is how macOS's own `getcwd` fails there.
    It is in no checkout, as Linux's `(deleted)` folder is."""
    _fake_proc_pidinfo(monkeypatch, lambda pid: (b"", 0) if pid == 7 else b"/work")
    assert procs._MacOS.cwds([7, 8]) == {8: "/work"}


def test_on_macos_the_folder_is_read_into_xnus_proc_vnodepathinfo():
    """`sizeof(struct proc_vnodepathinfo)` on macOS: two `vnode_info_path`s, each a 152-byte `vnode_info` and a
    `MAXPATHLEN` path. `proc_pidinfo` fails on a buffer of any other size."""
    assert ctypes.sizeof(procs._VnodePathInfo) == 2352
    assert procs._VnodePathInfo.pvi_cdir.offset == 0 and procs._VnodeInfoPath.vip_path.offset == 152


@pytest.mark.skipif(sys.platform != "linux", reason="a process's name is read from /proc")
def test_a_process_whose_name_isnt_utf8_is_read_as_any_other(repo, tmp_path):
    named = "import ctypes, sys; ctypes.CDLL(None).prctl(15, b'abcdefghijklmn\\xc3\\xa9', 0, 0, 0); sys.stdin.read()"
    proc = subprocess.Popen([sys.executable, "-c", named], stdin=subprocess.PIPE)
    try:
        while Path(f"/proc/{proc.pid}/comm").read_bytes() != b"abcdefghijklmn\xc3\n":
            pass
        roots.agent_sessions(procs.Processes.read())
    finally:
        proc.kill()
        proc.wait()


def _wait_for_state(pid: int, state: str) -> None:
    """Wait for the process `pid`'s main thread to be in `state` (its letter in `/proc/<pid>/stat`), failing after 10
    seconds with the state it last saw."""
    deadline = time.monotonic() + 10
    while (seen := Path(f"/proc/{pid}/stat").read_text().rpartition(") ")[2][0]) != state:
        assert time.monotonic() < deadline, f"process {pid} stayed in state {seen}, never {state}"
        time.sleep(0.01)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's environment is read from /proc")
def test_an_agent_turned_zombie_has_no_folder_and_no_environment(agent_process, tmp_path):
    proc = agent_process("claude", cwd=tmp_path, pwd=tmp_path)
    listed = next(listed for listed in procs._Linux.mine() if listed.pid == proc.pid)
    proc.kill()
    _wait_for_state(proc.pid, "Z")
    assert procs._Linux.environ(listed) is None and procs._Linux.cwds([proc.pid]) == {}
    assert all(root.holder.pid != proc.pid for root in roots.agent_sessions(procs.Processes.read()))


MAIN_THREAD_EXITS = (
    "import ctypes, sys, threading; threading.Thread(target=sys.stdin.read).start(); print(0, flush=True); "
    "ctypes.CDLL(None).pthread_exit(None)"
)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's threads are read from /proc")
def test_a_process_whose_main_thread_exited_runs_on_in_its_folder(repo, running):
    """Linux shows the process as a zombie and gives its own entries to root, but its other threads run on, in the
    checkout."""
    main, checkout = repo
    pid, _ = running(MAIN_THREAD_EXITS, checkout, prints=1)
    _wait_for_state(pid, "Z")
    assert procs._Linux.cwds([pid]) == {pid: str(checkout)}
    assert procs._Linux.environ(next(proc for proc in procs._Linux.mine() if proc.pid == pid)) == os.environ
    assert f"process {pid} (`{PYTHON}`) (in {checkout}): `kill {pid}` stops it" in _refused()
    _kept(main, checkout)


MAIN_THREAD_EXITS_ON_A_LINE = (
    "import ctypes, sys, threading; threading.Thread(target=threading.Event().wait).start(); print(0, flush=True); "
    "sys.stdin.readline(); ctypes.CDLL(None).pthread_exit(None)"
)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's threads are read from /proc")
def test_a_process_whose_main_thread_exits_while_it_is_read_runs_on_in_its_folder(repo, running, monkeypatch):
    """Its threads are chosen while its main thread runs, which then exits before its folder is read."""
    _, checkout = repo
    pid, _ = running(MAIN_THREAD_EXITS_ON_A_LINE, checkout, prints=1)
    tasks = procs._Linux._tasks
    exited = []

    def then_its_main_thread_exits(cls, of: int) -> list[Path]:
        found = tasks(of)
        if of == pid and not exited:
            running.started[pid].stdin.write("\n")
            running.started[pid].stdin.flush()
            _wait_for_state(pid, "Z")
            exited.append(found)
        return found

    monkeypatch.setattr(procs._Linux, "_tasks", classmethod(then_its_main_thread_exits))
    assert procs._Linux.cwds([pid]) == {pid: str(checkout)}
    assert exited == [[Path(f"/proc/{pid}")]]


@pytest.mark.skipif(sys.platform != "linux", reason="a process's threads are read from /proc")
def test_on_linux_an_agent_reaped_while_its_end_is_read_has_no_folder(monkeypatch):
    """Its environment refused as a zombie's is (EACCES), then its `stat` gone as its parent reaps it (ESRCH)."""
    read = []

    def refused(task):
        read.append(task)
        raise PermissionError(13, "Permission denied", str(task / "environ"))

    read_bytes = Path.read_bytes

    def reaped(path):
        if path.name == "stat" and read:
            raise ProcessLookupError(3, "No such process", str(path))
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reaped)
    assert procs._Linux._read(os.getpid(), refused) is None
    assert read == [Path(f"/proc/{os.getpid()}")]


def test_keeps_the_checkout_this_command_runs_in(repo, monkeypatch):
    main, checkout = repo
    monkeypatch.chdir(checkout / "logs")
    assert f"this `feature` command (in {checkout / 'logs'})" in _refused()
    _kept(main, checkout)


class Running:
    """Python scripts a test started, each in a process group of its own, so that ending it ends every process it
    started too, whether the test got as far as ending them or not."""

    def __init__(self) -> None:
        self.started: dict[int, subprocess.Popen] = {}

    def __call__(
        self, script: str, cwd: Path, *args: str, prints: int = 0, binary: str = sys.executable
    ) -> tuple[int, list[int]]:
        """Start `script` in `cwd` with `args`, waiting on its stdin, and give its pid and the pids it prints."""
        proc = subprocess.Popen(
            [binary, "-c", script, *args],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            process_group=0,
        )
        self.started[proc.pid] = proc
        return proc.pid, [int(proc.stdout.readline()) for _ in range(prints)]

    def end(self, pid: int) -> None:
        """End the script `pid` and everything it started."""
        proc = self.started.pop(pid)
        os.killpg(pid, signal.SIGKILL)
        proc.wait()
        proc.stdout.close()


@pytest.fixture
def running():
    scripts = Running()
    yield scripts
    for pid in list(scripts.started):
        scripts.end(pid)


WAIT = "import sys; sys.stdin.read()"
PYTHON = os.path.basename(sys.executable)[:15]  # the kernel's name for it
START_A_CHILD = "import subprocess, sys; print(subprocess.Popen(['sleep', '600']).pid, flush=True); sys.stdin.read()"


def test_the_refusal_says_a_checkout_stays_until_a_stopped_container_holding_it_is_removed(repo, monkeypatch):
    _, checkout = repo
    stopped = containers.Container("0123456789abcdef", "db", "exited", None, LOCAL_DOCKER)
    monkeypatch.setattr(containers, "read", lambda: [(str(checkout), stopped)])
    refused = _refused()
    assert "it stays until they end or are removed, and `feature tidy --merged` removes it then" in refused
    assert (
        f"the Docker container db (stopped: exited) (in {checkout}): `docker --host {LOCAL_DOCKER} rm -f 0123456789ab` removes it"
        in refused
    )


def test_keeps_a_checkout_a_process_still_runs_from_until_it_ends(repo, running):
    """`nstack rio up` in a worktree, the PR closed out without `nstack rio down`: the server would go on serving
    from a deleted folder."""
    main, checkout = repo
    server, _ = running(WAIT, checkout / "logs", "--token", "dummy-secret")
    refused = _refused()
    assert f"process {server} (`{PYTHON}`) (in {checkout / 'logs'}): `kill {server}` stops it" in refused
    assert "dummy-secret" not in refused, "a process's arguments can hold a secret"
    _kept(main, checkout)
    running.end(server)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_names_the_processes_a_process_started_with_it(repo, running):
    """A server's reloader and its workers are one thing to stop, named once."""
    main, checkout = repo
    server, [worker] = running(START_A_CHILD, checkout, prints=1)
    refused = _refused()
    started = f"with the processes it started: process {worker} (`sleep`) (in {checkout})"
    assert f"process {server} (`{PYTHON}`), {started}" in refused
    assert f"`kill {server} {worker}` stops them" in refused and refused.count(f"process {worker} (`") == 1
    _kept(main, checkout)


@pytest.mark.parametrize("shell", [sh for sh in ("bash", "dash") if shutil.which(sh)])
def test_an_interactive_shell_in_the_checkout_is_stopped_by_a_hangup_which_it_doesnt_ignore(repo, running, shell):
    """A terminal's shell sitting in the worktree ignores the SIGTERM a plain `kill` sends, so tidy would refuse
    again with the same advice."""
    main, checkout = repo
    proc = subprocess.Popen(
        [shell, "-i"],
        cwd=checkout,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        process_group=0,
    )
    running.started[proc.pid] = proc
    refused = _refused()
    assert (
        f"process {proc.pid} (`{shell}`) (in {checkout}): `kill -HUP {proc.pid}` stops it, or `cd` out of the checkout in it"
        in refused
    )
    os.kill(proc.pid, signal.SIGTERM)
    with pytest.raises(subprocess.TimeoutExpired):
        proc.wait(timeout=1)
    os.kill(proc.pid, signal.SIGHUP)
    proc.wait(timeout=10)
    running.started.pop(proc.pid).stdout.close()
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


def test_names_the_processes_a_session_started_with_the_session(repo, running, tmp_path):
    main, checkout = repo
    claude = tmp_path / "claude"
    claude.symlink_to(sys.executable)
    session, [child] = running(START_A_CHILD, checkout, prints=1, binary=str(claude))
    refused = _refused()
    started = f"with the processes it started: process {child} (`sleep`) (in {checkout})"
    assert f"the Claude session of process {session}, {started}" in refused
    assert f"kill {child}" not in refused
    _kept(main, checkout)


def test_a_process_is_named_with_the_nearest_of_its_parents_rooted_there_and_a_session_on_its_own():
    """A shell in the checkout started a session, which started a server there with its worker, and the shell a job
    of its own: the session's are the session's, not the shell's to kill, and the shell's job is the shell's. Its
    hangup may end the session too, and its job elsewhere, which its stop says."""
    shell = roots.Running(10, "bash")
    session = roots.Session(11, roots.AGENTS["claude"])
    server = roots.Running(12, "node")
    job = roots.Running(13, "sleep")
    worker = roots.Running(14, "node")
    elsewhere = roots.Running(15, "vim")
    parents = {10: (1,), 11: (10, 1), 12: (11, 10, 1), 13: (10, 1), 14: (12, 11, 10, 1), 15: (10, 1)}
    everyone = [roots.Root("/w", holder) for holder in (shell, session, server, job, worker)]
    everyone.append(roots.Root("/elsewhere", elsewhere))
    assert [str(held) for held in rooted.rooted_in("/w", roots.Everyone(everyone, parents))] == [
        "process 10 (`bash`), with the processes it started: process 13 (`sleep`) (in /w): `kill 13` and "
        "`kill -HUP 10` stop them; the kills may end what else it started too: the Claude session of process 11 (in "
        "/w), process 15 (`vim`) (in /elsewhere)",
        "the Claude session of process 11, with the processes it started: process 12 (`node`), process 14 (`node`) "
        "(in /w)",
    ]


TMUX = (
    "import subprocess, sys; panes = [subprocess.Popen(['sleep', '600'], cwd=folder) for folder in sys.argv[1:]]; "
    "[print(pane.pid, flush=True) for pane in panes]; sys.stdin.read()"
)


def test_the_stop_of_a_server_that_started_in_the_checkout_names_what_it_ends_elsewhere(repo, running, tmp_path):
    """tmux's server keeps the folder it started in, and its panes are in any: killing it ends them all, in every
    folder."""
    main, checkout = repo
    server, [here, elsewhere] = running(TMUX, checkout, str(checkout), str(tmp_path), prints=2)
    assert (
        f"process {server} (`{PYTHON}`), with the processes it started: process {here} (`sleep`) (in {checkout}): "
        f"`kill {server} {here}` stops them; the kill may end what else it started too: process {elsewhere} "
        f"(`sleep`) (in {tmp_path})"
    ) in _refused()
    _kept(main, checkout)


def test_a_process_s_parents_are_only_this_user_s():
    """The line stops below the first parent that isn't this user's: root's `sshd`, or pid 1."""
    mine = [
        procs.Process(30, frozenset({"bash"}), 20, 30, "bash", ("bash",)),
        procs.Process(40, frozenset({"vim"}), 30, 40, "vim", ("vim",)),
    ]
    assert procs.Processes(procs._system(), mine).parents(40) == (30,)


def test_this_command_and_the_shell_that_ran_it_are_its_own_root_not_processes(repo):
    """Not the user's to kill: in this command's folder its own root stands for them."""
    processes = procs.Processes.read()
    found = roots.running_processes(processes, os.getpid(), os.getcwd())
    pids = {root.holder.pid for root in found if isinstance(root.holder, roots.Running)}
    assert os.getpid() not in pids and os.getppid() not in pids


PIPELINE = (
    "import subprocess, sys; command = subprocess.Popen(['sleep', '600'], stdout=subprocess.PIPE); "
    "tail = subprocess.Popen(['cat'], stdin=command.stdout); "
    "job = subprocess.Popen(['sleep', '600'], cwd=sys.argv[1]); "
    "[print(proc.pid, flush=True) for proc in (command, tail, job)]; sys.stdin.read()"
)


def test_the_other_commands_of_this_commands_pipeline_in_its_folder_are_this_command(repo, running):
    """An agent runs `feature tidy --branch feat | tail` in the checkout: `tail`, beside it in its command line's
    process group, is no process for it to kill. A job of that command line in another folder is named there."""
    main, checkout = repo
    shell, [command, tail, job] = running(PIPELINE, checkout, str(main / "logs"), prints=3)
    processes = procs.Processes.read()
    everyone = roots.Everyone(roots.running_processes(processes, command, str(checkout)), processes.lines)
    assert [str(held) for held in rooted.rooted_in(str(checkout), everyone)] == [
        f"this `feature` command (in {checkout})"
    ]
    assert [str(held) for held in rooted.rooted_in(str(main / "logs"), everyone)] == [
        f"process {job} (`sleep`) (in {main / 'logs'}): `kill {job}` stops it"
    ]


def test_nothing_this_command_runs_to_read_who_is_rooted_where_is_among_them(monkeypatch):
    """The processes are listed before anything that reads their folders and arguments starts, and
    what ran before the listing (Docker's commands, `ps`, which lists itself) has ended by then: none of it is a
    process for the user to kill."""
    monkeypatch.setattr(containers, "read", lambda: run([sys.executable, "-c", ""]) and [])
    read, listings = procs.Processes.read, []
    monkeypatch.setattr(procs.Processes, "read", lambda: listings.append(listed := read()) or listed)
    roots.live()
    assert len(listings) == 2
    assert [proc for listed in listings for proc in listed.mine if proc.ppid == os.getpid()] == []


START_A_SHELL = (
    "import subprocess, sys; shell = subprocess.Popen(['sh', '-c', sys.argv[1]], cwd=sys.argv[2]); "
    "print(shell.pid, flush=True); sys.stdin.read()"
)


def _child(processes: procs.Processes, pid: int) -> int:
    """The one child of the process `pid`, waiting for it to start."""
    deadline = time.monotonic() + 10
    while not (children := [proc.pid for proc in processes.mine if proc.ppid == pid]):
        assert time.monotonic() < deadline, f"process {pid} started no child"
        time.sleep(0.01)
        processes = procs.Processes.read()
    [child] = children
    return child


def test_a_parent_of_this_command_in_another_checkout_keeps_it(repo, running, tmp_path):
    """A shell in the checkout runs `(cd <main> && feature tidy --branch feat)`: removing the checkout would leave
    the shell in a deleted folder."""
    main, checkout = repo
    _, [shell] = running(
        START_A_SHELL, tmp_path, f"(cd {shlex.quote(str(main))} && exec sleep 600); :", str(checkout), prints=1
    )
    command = _child(procs.Processes.read(), shell)
    processes = procs.Processes.read()
    everyone = roots.running_processes(processes, command, str(main))
    assert [str(held) for held in rooted.rooted_in(str(checkout), roots.Everyone(everyone, processes.lines))] == [
        f"process {shell} (`sh`), which this `feature` command runs under (in {checkout})"
    ]


def test_a_server_in_a_checkout_that_this_command_runs_under_beyond_its_shell_is_left_running_there(
    repo, running, tmp_path
):
    """A tmux server started in the checkout keeps it as its folder, and its pane's shell, in the main checkout, runs
    `feature tidy --merged`: the server ran before the command and runs on after it, so it is named with its stop,
    which may end the command too, rather than passed over as ending with it."""
    main, checkout = repo
    tmux, [shell] = running(START_A_SHELL, checkout, "sleep 600; :", str(main), prints=1)
    command = _child(procs.Processes.read(), shell)
    processes = procs.Processes.read()
    everyone = roots.running_processes(processes, command, str(main))
    assert [str(held) for held in rooted.rooted_in(str(checkout), roots.Everyone(everyone, processes.lines))] == [
        f"process {tmux} (`{PYTHON}`) (in {checkout}): `kill {tmux}` stops it; the kill may end what else it started "
        f"too: this `feature` command (in {main})"
    ]


UNDUMPABLE = "import ctypes, sys; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); {}print(0, flush=True); sys.stdin.read()"


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps an undumpable process's folder from its user")
def test_a_process_that_made_itself_undumpable_fails_the_read_naming_it(repo, running):
    """A hardened server started in the checkout (KeePassXC calls `prctl` so): Linux gives its `/proc` entries to
    root, so where it runs can't be read, and it may run from the checkout."""
    main, checkout = repo
    undumpable, _ = running(UNDUMPABLE.format(""), checkout, prints=1)
    made = rf"which folder process {undumpable} \(`{PYTHON}`\) runs in, since it made itself undumpable: it holds no"
    with pytest.raises(roots.Unknown, match=made):
        cli.main(["tidy", "--branch", "feat"])
    _kept(main, checkout)


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps an undumpable process's folder from its user")
@pytest.mark.parametrize(
    "raised",
    [
        {"Uid": "1000\t0\t0\t0"},  # a setuid-root program
        {"Gid": "1000\t107\t107\t107"},  # a setgid program, as `crontab` is to its group
        {"CapPrm": "0000000000004000"},  # a file-capability program that kept `cap_ipc_lock` (gnome-keyring-daemon)
        {"CapEff": "0000000000002000"},
    ],
)
def test_an_undumpable_process_with_raised_privileges_has_no_folder(repo, running, monkeypatch, raised):
    """The kernel made it undumpable when it ran a privileged program: a system tool, not a dev server. A process can't
    raise its own privileges, so its status is faked."""
    _, checkout = repo
    undumpable, _ = running(UNDUMPABLE.format(""), checkout, prints=1)
    status = procs._Linux._status
    plain = {"Uid": "1000\t1000\t1000\t1000", "Gid": "1000\t1000\t1000\t1000", "CapPrm": "0" * 16, "CapEff": "0" * 16}
    with_raised = "".join(f"{key}:\t{value}\n" for key, value in (plain | raised).items())
    monkeypatch.setattr(procs._Linux, "_status", lambda pid: with_raised if pid == undumpable else status(pid))
    assert procs._Linux.cwds([undumpable]) == {}


@pytest.mark.skipif(
    sys.platform != "linux" or not os.path.isfile("/usr/bin/ping") or not procs._file_capabilities("/usr/bin/ping"),
    reason="needs a ping with file capabilities",
)
def test_a_file_capability_program_run_anywhere_leaves_tidy_free(repo, tmp_path):
    """`setsid ping` from `/tmp`: `ping` with `cap_net_raw=ep`, which the kernel makes undumpable at exec. Ubuntu's
    drops the capability once its socket is open, so only its program on disk says it is privileged."""
    main, checkout = repo
    ping = subprocess.Popen(["setsid", "ping", "-i", "5", "127.0.0.1"], cwd=tmp_path, stdout=subprocess.DEVNULL)
    try:
        while (
            "CapEff:\t0000000000000000" not in (status := procs._Linux._status(ping.pid)) or "Name:\tping" not in status
        ):
            pass  # until it has run `ping` and dropped its capability
        assert procs._Linux.cwds([ping.pid]) == {}
        cli.main(["tidy", "--branch", "feat"])
    finally:
        ping.kill()
        ping.wait()
    assert not checkout.exists() and "feat" not in _branches(main)


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux keeps an undumpable process's folder from its user")
@pytest.mark.parametrize("name", ["sshd", "sshd-session", "(sd-pam)", "ssh-agent"])
def test_the_undumpable_processes_that_run_from_slash_by_design_have_no_folder(repo, running, name):
    """`sshd`'s for each of the user's connections, systemd's `(sd-pam)`, a daemonized `ssh-agent`: failing on them
    would stop every tidy on a machine reached over ssh."""
    _, checkout = repo
    renamed = f"ctypes.CDLL(None).prctl(15, {name.encode()!r}, 0, 0, 0); "
    exempt, _ = running(UNDUMPABLE.format(renamed), checkout, prints=1)
    assert procs._Linux.cwds([exempt]) == {}


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


def _docker_host() -> str:
    return _docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")


@pytest.fixture
def docker_container(monkeypatch):
    """Create containers (never started) that Docker removes after the test, reading the machine's real ones: each
    created is given by its name and its short id."""
    monkeypatch.setattr(containers, "read", CONTAINERS)
    made: list[str] = []

    def create(*args: str) -> tuple[str, str]:
        made.append(_docker("create", *args, "alpine", "true"))
        return _docker("inspect", "--format", "{{.Name}}", made[-1]).removeprefix("/"), made[-1][:12]

    yield create
    if made:
        subprocess.run(["docker", "rm", "-f", *made], check=True, capture_output=True)


@docker
def test_keeps_a_checkout_a_docker_compose_project_runs_from_until_it_is_down(repo, docker_container):
    """Compose labels each container with the folder it ran from; removing that would orphan the project's
    containers, network and volumes, even stopped."""
    main, checkout = repo
    project = f"tidy-test-{os.getpid()}"
    name, _ = docker_container(
        "--label",
        f"com.docker.compose.project={project}",
        "--label",
        f"com.docker.compose.project.working_dir={checkout / 'logs'}",
    )
    refused = _refused()
    assert f"the Docker Compose project {project} ({name} (stopped: created)) (in {checkout / 'logs'})" in refused
    assert f"`docker --host {_docker_host()} compose -p {project} down` removes its containers and networks" in refused
    _kept(main, checkout)
    _docker("rm", name)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


@docker
def test_keeps_a_checkout_a_docker_container_bind_mounts(repo, docker_container):
    main, checkout = repo
    name, id = docker_container("-v", f"{checkout / 'logs'}:/d")
    assert (
        f"the Docker container {name} (stopped: created) (in {checkout / 'logs'}): "
        f"`docker --host {_docker_host()} rm -f {id}` removes it"
    ) in _refused()
    _kept(main, checkout)


@docker
def test_keeps_a_checkout_a_named_volume_of_a_container_binds(repo, docker_container):
    """Compose's `driver_opts` for a host folder (`type: none`, `o: bind`, `device: <folder>`): Docker reports the
    mount as the volume's, in its own folder under /var/lib/docker/volumes."""
    main, checkout = repo
    volume = f"tidy-test-{os.getpid()}"
    _docker("volume", "create", "--opt", "type=none", "--opt", "o=bind", "--opt", f"device={checkout / 'logs'}", volume)
    try:
        name, id = docker_container("-v", f"{volume}:/d")
        try:
            refused = _refused()
        finally:
            _docker("rm", "-f", name)
    finally:
        _docker("volume", "rm", volume)
    assert (
        f"the Docker container {name} (stopped: created) (in {checkout / 'logs'}): "
        f"`docker --host {_docker_host()} rm -f {id}` removes it"
    ) in refused
    _kept(main, checkout)
    cli.main(["tidy", "--branch", "feat"])
    assert not checkout.exists()


LOCAL_DOCKER = "unix:///var/run/docker.sock"


def _fake_docker(tmp_path, monkeypatch, script: str, host: str = LOCAL_DOCKER, then: str | None = None) -> None:
    """A `docker` whose daemon at `host` runs `script`, the current context's (`docker context inspect` names it) or
    the one `--host` names. Another daemon has nothing to say. `then` is the context another shell switches to right
    after the first `docker context inspect`."""
    binaries = tmp_path / "fake-docker"
    binaries.mkdir()
    (binaries / "context").write_text(f"{host}\n")
    switch = f"echo {then} > {binaries / 'context'}" if then else ":"
    (binaries / "docker").write_text(
        f"""#!/bin/sh
[ "$1" = context ] && {{ cat {binaries / "context"}; {switch}; exit 0; }}
if [ "$1" = --host ]; then daemon=$2; shift 2; else daemon=$(cat {binaries / "context"}); fi
[ "$daemon" = {host} ] || exit 0
{script}
"""
    )
    (binaries / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{binaries}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(containers, "read", CONTAINERS)


def test_without_docker_installed_there_are_no_containers(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(containers, "read", CONTAINERS)
    assert containers.read() == []


@pytest.mark.parametrize(
    "said",
    [
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
        "permission denied while trying to connect to the Docker daemon socket at unix:///var/run/docker.sock",
    ],
    ids=["daemon down", "user outside the docker group"],
)
def test_a_docker_that_fails_stops_tidy_rather_than_reading_as_no_containers(repo, tmp_path, monkeypatch, said):
    """Why `docker ps` failed is Docker's to say: a daemon that is up but this user may not reach isn't to start."""
    main, checkout = repo
    _fake_docker(tmp_path, monkeypatch, f"echo '{said}' >&2; exit 1")
    with pytest.raises(roots.Unknown) as failed:
        cli.main(["tidy", "--branch", "feat"])
    assert "`docker ps` failed" in str(failed.value) and said in str(failed.value)
    assert "didn't answer" not in str(failed.value) and "start it" not in str(failed.value)
    _kept(main, checkout)


def test_a_docker_daemon_that_doesnt_answer_stops_tidy_rather_than_hanging_it(repo, tmp_path, monkeypatch):
    main, checkout = repo
    _fake_docker(tmp_path, monkeypatch, "exec sleep 600")
    monkeypatch.setattr(containers, "_DOCKER_TIMEOUT", 0.5)
    with pytest.raises(roots.Unknown, match=r"daemon at unix:///var/run/docker.sock didn't answer within 0.5 seconds"):
        cli.main(["tidy", "--branch", "feat"])
    _kept(main, checkout)


@pytest.mark.parametrize("host", ["ssh://box", "tcp://10.0.0.5:2375"])
def test_a_docker_set_to_read_another_machines_daemon_stops_tidy(repo, tmp_path, monkeypatch, host):
    """Its containers' bind mounts are that machine's folders, and this machine's containers go unread."""
    main, checkout = repo
    _fake_docker(tmp_path, monkeypatch, "echo 'docker ps ran' >&2; exit 1", host=host)
    with pytest.raises(roots.Unknown, match=f"reads its containers from {host}, not this machine's daemon"):
        cli.main(["tidy", "--branch", "feat"])
    _kept(main, checkout)


def test_containers_are_read_from_the_daemon_judged_this_machines_while_another_shell_switches_context(
    tmp_path, monkeypatch
):
    """`docker context use` elsewhere between the check and the listing would have tidy read another daemon's
    containers, none of this machine's, and free the checkout a local one holds."""
    found = {"Id": "aaa", "Name": "/kept", "State": {"Status": "running"}, "Config": {"Labels": None}}
    found["Mounts"] = [{"Type": "bind", "Source": "/work"}]
    script = f"""case "$1" in
    ps) printf 'aaa\\n' ;;
    container) echo '{json.dumps([found])}' ;;
esac"""
    _fake_docker(tmp_path, monkeypatch, script, then="unix:///run/user/1000/docker.sock")
    assert containers.read() == [("/work", containers.Container("aaa", "kept", "running", None, LOCAL_DOCKER))]


def test_a_containers_stop_acts_on_the_daemon_it_was_read_from_whatever_the_context_is_then(tmp_path, monkeypatch):
    """Run where the context or `DOCKER_HOST` differs from the read's (another shell switched it since, the user's
    terminal points at a remote one), an unpinned stop would take down another daemon's container or project of the
    same name, and leave the one that holds the checkout."""
    loose = _compose_container("loose", "stack", "/elsewhere") | {"Id": "f00dfeed1234abcd", "Config": {"Labels": None}}
    loose["Mounts"] = [{"Type": "bind", "Source": "/w"}]
    found = [_compose_container("stack-app-1", "stack", "/w"), loose]
    script = f"""case "$1" in
    ps) printf 'stack-app-1\\nf00dfeed1234abcd\\n' ;;
    container) echo '{json.dumps(found)}' ;;
esac"""
    _fake_docker(tmp_path, monkeypatch, script, then="ssh://remote")
    assert [held.stop for held in rooted.rooted_in("/w", _containers())] == [
        f"`docker --host {LOCAL_DOCKER} compose -p stack down` removes its containers and networks (`--volumes` its "
        "volumes too)",
        f"`docker --host {LOCAL_DOCKER} rm -f f00dfeed1234` removes it",
    ]


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker client")
def test_docker_host_names_the_daemon_containers_are_read_from(monkeypatch):
    monkeypatch.setattr(containers, "read", CONTAINERS)
    monkeypatch.setenv("DOCKER_HOST", "ssh://nowhere.invalid")
    with pytest.raises(RuntimeError, match="reads its containers from ssh://nowhere.invalid"):
        containers.read()


def test_a_container_removed_after_docker_listed_it_is_left_out(tmp_path, monkeypatch):
    found = {"Id": "aaa", "Name": "/kept", "State": {"Status": "running"}, "Config": {"Labels": None}}
    found["Mounts"] = [
        {"Type": "bind", "Source": "/work"},
        {"Type": "volume", "Name": "v", "Source": "/var/lib/docker/volumes/v/_data", "Driver": "local"},
    ]
    _fake_docker(
        tmp_path,
        monkeypatch,
        f"""case "$1" in
    ps) printf 'aaa\\nbbb\\n' ;;
    container) echo '{json.dumps([found])}'; echo 'Error response from daemon: No such container: bbb' >&2; exit 1 ;;
    volume) echo '[{{"Name": "v", "Driver": "local", "Options": null}}]' ;;
esac""",
    )
    assert containers.read() == [("/work", containers.Container("aaa", "kept", "running", None, LOCAL_DOCKER))]


def _volume_inspect(tmp_path, monkeypatch, inspect: str) -> None:
    """A container, its bind mount and its two local volumes, of which `inspect` is `docker volume inspect`."""
    found = {"Id": "aaa", "Name": "/kept", "State": {"Status": "running"}, "Config": {"Labels": None}}
    found["Mounts"] = [{"Type": "bind", "Source": "/work"}] + [
        {"Type": "volume", "Name": name, "Source": f"/var/lib/docker/volumes/{name}/_data", "Driver": "local"}
        for name in ("v", "anon")
    ]
    _fake_docker(
        tmp_path,
        monkeypatch,
        f"""case "$1" in
    ps) printf 'aaa\\n' ;;
    container) echo '{json.dumps([found])}' ;;
    volume) {inspect} ;;
esac""",
    )


def test_a_volume_removed_after_docker_inspected_its_container_is_left_out(tmp_path, monkeypatch):
    """A `docker run --rm` container of an image that declares a `VOLUME` exits while tidy reads Docker: its
    anonymous volume goes with it."""
    _volume_inspect(
        tmp_path,
        monkeypatch,
        """echo '[{"Name": "v", "Driver": "local", "Options": null}]'
        echo 'Error response from daemon: get anon: no such volume' >&2; exit 1""",
    )
    assert containers.read() == [("/work", containers.Container("aaa", "kept", "running", None, LOCAL_DOCKER))]


@pytest.mark.parametrize(
    "inspect",
    ["kill -9 $$", "echo '[]'; exit 1", "echo 'Error response from daemon: get v: no such volume' >&2; exit 1"],
    ids=["killed, saying nothing", "failed, saying nothing", "saying one of two is gone"],
)
def test_a_volume_inspect_that_leaves_a_volume_unaccounted_for_fails_the_read(tmp_path, monkeypatch, inspect):
    """Read as binding no folder, it would free the checkout a volume binds."""
    _volume_inspect(tmp_path, monkeypatch, inspect)
    with pytest.raises(CommandFailed):
        containers.read()


@pytest.mark.parametrize(
    "inspect",
    [
        "kill -9 $$",
        "echo '[]'; exit 1",
        "echo 'Error response from daemon: No such container: aaa' >&2; exit 1",
    ],
    ids=["killed, saying nothing", "failed, saying nothing", "saying one of two is gone"],
)
def test_a_docker_inspect_that_leaves_a_container_unaccounted_for_fails_the_read(tmp_path, monkeypatch, inspect):
    """Read as no containers, it would free the checkout a container still holds."""
    _fake_docker(
        tmp_path,
        monkeypatch,
        f"""case "$1" in
    ps) printf 'aaa\\nbbb\\n' ;;
    container) {inspect} ;;
esac""",
    )
    with pytest.raises(CommandFailed):
        containers.read()


def _compose_container(name: str, project: str, folder: str, *, oneoff: bool = False) -> dict:
    labels = {"com.docker.compose.project": project, "com.docker.compose.project.working_dir": folder}
    labels["com.docker.compose.oneoff"] = str(oneoff)
    return {"Id": name, "Name": f"/{name}", "State": {"Status": "exited"}, "Config": {"Labels": labels}, "Mounts": []}


def _fake_containers(tmp_path, monkeypatch, *found: dict) -> None:
    _fake_docker(
        tmp_path,
        monkeypatch,
        f"""case "$1" in
    ps) printf '{"".join(f"{c['Id']}\\n" for c in found)}' ;;
    container) echo '{json.dumps(list(found))}' ;;
esac""",
    )


def _containers() -> roots.Everyone:
    return roots.Everyone([roots.Root(folder, container) for folder, container in containers.read()], {})


def test_names_only_the_containers_of_a_compose_project_that_are_from_the_checkout(tmp_path, monkeypatch):
    """A project whose name is pinned, as navari's stack is, has containers other worktrees made: taking it down
    from one would take theirs down too."""
    _fake_containers(
        tmp_path,
        monkeypatch,
        _compose_container("stack-rio-1", "stack", "/w"),
        _compose_container("stack-db-1", "stack", "/other"),
        _compose_container("stack-web-1", "stack", "/third"),
    )
    assert [str(held) for held in rooted.rooted_in("/w", _containers())] == [
        "the Docker Compose project stack's containers stack-rio-1 (stopped: exited), and not its others (stack-db-1, "
        "stack-web-1), which aren't from here (in /w): `docker --host unix:///var/run/docker.sock rm -f stack-rio-1` removes it"
    ]


def test_takes_down_a_compose_project_all_from_the_checkout_with_its_one_off_containers(tmp_path, monkeypatch):
    _fake_containers(
        tmp_path,
        monkeypatch,
        _compose_container("p-app-1", "p", "/w"),
        _compose_container("p-app-run-1", "p", "/w/sub", oneoff=True),
    )
    assert [str(held) for held in rooted.rooted_in("/w", _containers())] == [
        "the Docker Compose project p (p-app-1 (stopped: exited), p-app-run-1 (stopped: exited)) (in /w, /w/sub): "
        "`docker --host unix:///var/run/docker.sock compose -p p down --remove-orphans` removes its containers and "
        "networks (`--volumes` its volumes too)"
    ]


def test_the_stop_named_for_a_container_quotes_what_docker_reports_as_one_argument(tmp_path, monkeypatch):
    """A Compose project label is free text when `docker run --label` or an image sets it."""
    found = [
        _compose_container("two words", "two words; touch pwned", "/w"),
        _compose_container("other", "two words; touch pwned", "/other"),
        _compose_container("$(id)", "$(id)", "/w"),
    ]
    _fake_containers(tmp_path, monkeypatch, *(container | {"Id": f"id{i}"} for i, container in enumerate(found)))
    stops = [held.stop for held in rooted.rooted_in("/w", _containers())]
    assert stops == [
        f"`docker --host {LOCAL_DOCKER} rm -f id0` removes it",
        f"`docker --host {LOCAL_DOCKER} compose -p '$(id)' down` removes its containers and networks (`--volumes` its "
        "volumes too)",
    ]


@docker
def test_the_stop_named_for_a_compose_project_removes_its_one_off_containers_too(repo, tmp_path, monkeypatch):
    """`docker compose run` without `--rm` leaves a container that `down` alone leaves too."""
    main, checkout = repo
    monkeypatch.setattr(containers, "read", CONTAINERS)
    project, compose = f"tidy-test-{os.getpid()}", tmp_path / "compose"
    compose.mkdir()
    (compose / "compose.yaml").write_text(
        f"services:\n  app:\n    image: alpine\n    command: 'true'\n    volumes: ['{checkout / 'logs'}:/d']\n"
    )
    down = ["docker", "--host", _docker_host(), "compose", "-p", project, "down", "--remove-orphans"]
    try:
        subprocess.run(["docker", "compose", "-p", project, "run", "app"], cwd=compose, check=True, capture_output=True)
        refused = _refused()
        assert f"`{' '.join(down)}` removes its containers" in refused
        _kept(main, checkout)
        subprocess.run(down, cwd=tmp_path, check=True, capture_output=True)
        cli.main(["tidy", "--branch", "feat"])
        assert not checkout.exists()
    finally:
        subprocess.run(down, cwd=tmp_path, check=True, capture_output=True)


def test_reads_who_is_rooted_in_the_checkout_after_its_slow_scan(repo, monkeypatch):
    main, checkout = repo
    scanned = tidy.scan

    def then_a_thread_opens_there(path):
        found = scanned(path)
        _t3_thread("opened-meanwhile", checkout)
        return found

    monkeypatch.setattr(tidy, "scan", then_a_thread_opens_there)
    assert "opened-meanwhile" in _refused()
    _kept(main, checkout)


def _feature_state(branch: str, pr: int, status: str) -> dict:
    return new_state(branch=branch, base="main", updated="2026-11-23T00:00:00Z") | {"pr": pr, "status": status}


@pytest.fixture
def features(repo, monkeypatch, fake_tracker):
    """`feat` (the repo fixture's) and `free` merged and closed out, `open` not merged; each tracked, in its own
    worktree, its PR at its head."""
    main, feat = repo
    checkouts = {"feat": feat}
    for branch in ("free", "open"):
        checkouts[branch] = main / ".claude" / "worktrees" / branch
        _git("worktree", "add", "-q", "-b", branch, str(checkouts[branch]), cwd=main)
    for number, branch in enumerate(checkouts, start=7):
        if branch != "feat":
            fake_tracker.add(state=new_state(branch=branch, base="main", updated="t"), fid=number)
    heads = {branch: _git("rev-parse", "HEAD", cwd=path) for branch, path in checkouts.items()}
    prs = {"feat": 5, "free": 6, "open": 7}
    judged: list[str] = []

    def load_state(branch):
        judged.append(branch)
        return 7, _feature_state(branch, prs[branch], "in-review" if branch == "open" else "merged")

    monkeypatch.setattr(feature, "last_state", load_state)
    monkeypatch.setattr(feature, "pr_merged", lambda state: state["pr"] != prs["open"])
    monkeypatch.setattr(github, "pr_head_sha", lambda number: heads[{v: k for k, v in prs.items()}[number]])
    return main, checkouts, judged


def test_the_merged_sweep_removes_what_no_one_is_rooted_in_and_keeps_the_rest(features, capsys):
    main, checkouts, judged = features
    _t3_thread("mcp:ship-feat", checkouts["feat"])
    (checkouts["free"] / "notes.md").write_text("todo\n")
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Keeping {checkouts['free']} and the branch free:" in out and "notes.md" in out
    assert checkouts["free"].exists() and checkouts["feat"].exists() and checkouts["open"].exists()
    assert "feat" in _branches(main)
    assert "Skipped 1 checkout(s) a live session, a T3 thread or this command is rooted in" in out
    assert "Left 1 checkout(s) of features whose PRs haven't merged." in out
    assert str(checkouts["feat"]) not in out and str(checkouts["open"]) not in out
    assert sorted(judged) == ["free", "open"]

    (checkouts["free"] / "notes.md").unlink()
    _archive("mcp:ship-feat")
    cli.main(["tidy", "--merged"])
    assert not checkouts["feat"].exists() and not checkouts["free"].exists() and checkouts["open"].exists()
    assert _branches(main) == ["main", "open"]

    cli.main(["tidy", "--merged"])
    assert capsys.readouterr().out.count("Removed") == 2
    assert _branches(main) == ["main", "open"]


def test_the_merged_sweep_names_a_process_a_checkout_is_kept_for_and_how_to_end_it(features, running, capsys):
    """A closed feature's server left running is the leftover to end: a count of checkouts in use wouldn't say."""
    main, checkouts, judged = features
    server, _ = running(WAIT, checkouts["feat"])
    _t3_thread("mcp:ship-free", checkouts["free"])
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Keeping {checkouts['feat']} and the branch feat:\n" in out
    assert f"  process {server} (`{PYTHON}`) (in {checkouts['feat']}): `kill {server}` stops it\n" in out
    assert "Skipped 1 checkout(s) a live session, a T3 thread or this command is rooted in" in out
    assert "mcp:ship-free" not in out and checkouts["feat"].exists() and checkouts["free"].exists()
    assert sorted(judged) == ["feat", "open"]


def test_the_merged_sweep_gives_no_stop_for_a_process_of_a_feature_still_open(features, running, capsys):
    """Another feature's dev server is its work, not a leftover: an agent following the close skill would stop it."""
    main, checkouts, judged = features
    server, _ = running(WAIT, checkouts["open"])
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert str(server) not in out and "kill" not in out and str(checkouts["open"]) not in out
    assert "Left 1 checkout(s) of features whose PRs haven't merged." in out
    assert checkouts["open"].exists() and "open" in judged


def test_the_merged_sweep_reads_who_is_rooted_where_once_and_again_before_each_removal(features, monkeypatch):
    main, checkouts, _ = features
    reads = []
    live = roots.live
    monkeypatch.setattr(roots, "live", lambda: reads.append(1) or live())
    cli.main(["tidy", "--merged"])
    assert not checkouts["feat"].exists() and not checkouts["free"].exists()
    assert len(reads) == 3


def _worktree(main: Path, branch: str, fake, state: dict | None = None) -> Path:
    """A worktree of `branch`, a feature the tracker holds at `state` (default: a new one's)."""
    path = main / ".claude" / "worktrees" / branch
    _git("worktree", "add", "-q", "-b", branch, str(path), cwd=main)
    fake.add(state=state or new_state(branch=branch, base="main", updated="t"))
    return path


def test_the_merged_sweep_reports_each_worktree_it_cant_judge_or_remove_goes_on_and_fails_at_the_end(
    features, monkeypatch, capsys, fake_tracker
):
    main, checkouts, _ = features
    stale = _worktree(main, "stale", fake_tracker, _feature_state("stale", 30, "merged") | {"schema": 3})
    gh_down = _worktree(main, "gh-down", fake_tracker, _feature_state("gh-down", 32, "merged"))
    late = _worktree(main, "late", fake_tracker, _feature_state("late", 33, "merged"))
    heads = {5: "feat", 6: "free", 33: "late"}

    def pr_head_sha(number):
        if number == 32:
            return run(["git", "rev-parse", "--verify", "refs/heads/no-such-branch"], cwd=str(main))
        return _git("rev-parse", heads[number], cwd=main)

    fake_tracker.features[7]["state"] |= {"pr": 5, "status": "merged"}
    fake_tracker.features[7]["pr"], fake_tracker.features[7]["status"] = 5, "merged"
    fake_tracker.features[8]["state"] |= {"pr": 6, "status": "merged"}
    fake_tracker.features[8]["pr"], fake_tracker.features[8]["status"] = 6, "merged"
    fake_tracker.features[9]["state"] |= {"pr": 7, "status": "in-review"}
    fake_tracker.features[9]["pr"], fake_tracker.features[9]["status"] = 7, "in-review"
    monkeypatch.setattr(feature, "last_state", LOAD_STATE)
    monkeypatch.setattr(feature, "pr_merged", lambda state: state["status"] == "merged")
    monkeypatch.setattr(github, "pr_head_sha", pr_head_sha)
    with pytest.raises(SystemExit) as failed:
        cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Couldn't tidy {stale}, the checkout of stale: F10's state is schema 3, but this CLI speaks" in out
    assert f"Couldn't tidy {gh_down}, the checkout of gh-down:" in out and "no-such-branch" in out
    assert str(failed.value.code).startswith("Couldn't tidy 2 checkout(s)")
    assert not late.exists() and "late" not in _branches(main)
    assert not checkouts["feat"].exists() and not checkouts["free"].exists()
    assert stale.exists() and gh_down.exists()


def test_the_merged_sweep_stops_before_any_worktree_when_the_repositorys_account_cant_be_picked(features, monkeypatch):
    main, checkouts, judged = features

    def no_account():
        raise Refusal("gh: not logged in to the personal account")

    monkeypatch.setattr(account, "use_origin", no_account)
    with pytest.raises(SystemExit, match="not logged in"):
        cli.main(["tidy", "--merged"])
    assert judged == [] and all(path.exists() for path in checkouts.values())


def test_the_merged_sweep_says_what_git_lists_of_a_worktree_it_cant_remove(features, monkeypatch, capsys, fake_tracker):
    main, checkouts, _ = features
    gone, unlinked = _worktree(main, "gone", fake_tracker), _worktree(main, "unlinked", fake_tracker)
    shutil.rmtree(gone)  # deleted by hand, without `git worktree prune`
    (unlinked / ".git").unlink()
    _git("worktree", "lock", "--reason", "on a USB disk", str(checkouts["free"]), cwd=main)
    load_state = feature.last_state

    def closed_out(branch):
        return (20, _feature_state(branch, 5, "merged")) if branch in ("gone", "unlinked") else load_state(branch)

    monkeypatch.setattr(feature, "last_state", closed_out)
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Keeping {gone} and the branch gone:\ngit can't follow its registration (" in out
    assert "the folder is gone, and `git worktree prune` drops what git lists of it" in out
    assert f"though the folder is there: `git worktree repair {unlinked}` restores it" in out
    assert f"the checkout is locked (on a USB disk): `git worktree unlock {checkouts['free']}`" in out
    assert unlinked.exists() and "gone" in _branches(main)


def test_the_merged_sweep_says_nothing_of_a_locked_or_folderless_worktree_whose_pr_is_open(features, capsys):
    main, checkouts, _ = features
    _git("worktree", "lock", str(checkouts["open"]), cwd=main)
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert str(checkouts["open"]) not in out and "locked" not in out
    assert checkouts["open"].exists() and "open" in _branches(main)


def test_the_merged_sweep_leaves_a_merged_feature_not_yet_closed_out_to_the_close_skill(features, monkeypatch, capsys):
    main, checkouts, _ = features
    load_state = feature.last_state
    monkeypatch.setattr(
        feature,
        "last_state",
        lambda branch: (8, _feature_state("free", 6, "in-review")) if branch == "free" else load_state(branch),
    )
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Keeping {checkouts['free']} and the branch free: its PR merged, but the feature isn't closed out" in out
    assert "`Skill(ship:close)`" in out
    assert checkouts["free"].exists() and "free" in _branches(main)
    assert not checkouts["feat"].exists()


def test_the_merged_sweep_keeps_a_checkout_switched_to_another_branch_while_it_asked_github(
    features, monkeypatch, capsys
):
    main, checkouts, _ = features
    load_state = feature.last_state

    def then_someone_switches(branch):
        if branch == "free":
            _git("switch", "-q", "-c", "new-unmerged-branch", cwd=checkouts["free"])
        return load_state(branch)

    monkeypatch.setattr(feature, "last_state", then_someone_switches)
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert "it has the branch new-unmerged-branch checked out now, not free" in out
    assert checkouts["free"].exists() and "free" in _branches(main)


def test_the_merged_sweep_keeps_the_worktree_it_is_run_from_and_goes_on(features, monkeypatch, capsys):
    main, checkouts, _ = features
    monkeypatch.chdir(checkouts["feat"])
    cli.main(["tidy", "--merged"])
    assert "Skipped 1 checkout(s) a live session, a T3 thread or this command is rooted in" in capsys.readouterr().out
    assert checkouts["feat"].exists() and not checkouts["free"].exists()


def test_the_merged_sweep_takes_no_branch_or_accepted_path(repo):
    with pytest.raises(SystemExit, match="takes no --branch or --accept"):
        cli.main(["tidy", "--merged", "--branch", "feat"])


def test_tidy_keeps_a_merged_feature_not_yet_closed_out_for_the_close_skill(repo, monkeypatch):
    main, checkout = repo
    _, state = feature.last_state("feat")
    monkeypatch.setattr(feature, "last_state", lambda branch: (7, state | {"status": "in-review"}))
    refusal = _refused()
    assert "its PR merged, but the feature isn't closed out yet" in refusal and "`Skill(ship:close)`" in refusal
    _kept(main, checkout)


def test_who_is_rooted_where_lists_the_processes_after_reading_docker_and_t3(monkeypatch, tmp_path):
    """The listing the decision is made on comes last: one before it finds T3's servers, and none per source."""
    reads = []
    monkeypatch.setattr(procs, "_system", lambda: procs._Linux)
    this = procs.Process(os.getpid(), frozenset({"pytest"}), os.getppid(), os.getpgid(0), "pytest", ("pytest",))
    monkeypatch.setattr(procs._Linux, "mine", classmethod(lambda cls: reads.append("processes") or [this]))
    monkeypatch.setattr(containers, "read", lambda: reads.append("docker") or [])
    threads = t3.threads
    monkeypatch.setattr(t3, "threads", lambda processes: reads.append("t3") or threads(processes))
    monkeypatch.delenv("T3CODE_HOME")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    roots.live()
    assert reads == ["docker", "processes", "t3", "processes"]


@pytest.mark.parametrize("source", [(containers, "read"), (t3, "threads")], ids=["containers", "t3"])
def test_a_process_that_starts_in_a_checkout_while_docker_or_t3_is_read_keeps_it(repo, monkeypatch, running, source):
    """Docker can take up to its timeout to answer: a process started in the checkout meanwhile is listed."""
    main, checkout = repo
    read = getattr(*source)
    started = []

    def then_a_process_starts(*args):
        started.append(running(WAIT, checkout)[0])
        return read(*args)

    monkeypatch.setattr(*source, then_a_process_starts)
    refused = _refused()
    [pid] = started
    assert f"process {pid} (`{PYTHON}`) (in {checkout}): `kill {pid}` stops it" in refused
    _kept(main, checkout)


def test_the_merged_sweep_stops_before_asking_github_when_who_is_rooted_where_cant_be_read(features, capsys):
    main, checkouts, judged = features
    _t3_db().unlink()
    with pytest.raises(roots.Unknown, match="its state database isn't at"):
        cli.main(["tidy", "--merged"])
    assert judged == [] and all(path.exists() for path in checkouts.values())


def test_the_merged_sweep_stops_when_who_is_rooted_where_cant_be_read_again_before_a_removal(
    features, monkeypatch, capsys
):
    main, checkouts, _ = features
    threads = t3.threads

    def then_the_database_goes(processes):
        if not all(checkouts[b].exists() for b in ("feat", "free")):
            _t3_db().unlink()
        return threads(processes)

    monkeypatch.setattr(t3, "threads", then_the_database_goes)
    with pytest.raises(roots.Unknown):
        cli.main(["tidy", "--merged"])
    assert "Couldn't tidy" not in capsys.readouterr().out
    assert [checkouts[b].exists() for b in ("feat", "free")].count(True) == 1


def test_the_merged_sweep_names_an_error_it_didnt_word_by_its_type_and_goes_on(features, monkeypatch, capsys):
    main, checkouts, _ = features
    head_of = github.pr_head_sha

    def pr_head_sha(number):
        if number == 6:
            raise RuntimeError("gh: HTTP 502")
        return head_of(number)

    monkeypatch.setattr(github, "pr_head_sha", pr_head_sha)
    with pytest.raises(SystemExit, match=r"Couldn't tidy 1 checkout\(s\)"):
        cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Couldn't tidy {checkouts['free']}, the checkout of free: RuntimeError: gh: HTTP 502" in out
    assert not checkouts["feat"].exists() and checkouts["free"].exists()
