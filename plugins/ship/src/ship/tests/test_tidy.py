"""`feature tidy` against real git repos: what it removes, and what makes it keep a checkout untouched."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from ship import __main__ as cli
from ship import account, feature, github, roots, tidy
from ship.errors import Refusal
from ship.issuebody import render_block
from ship.shell import run
from ship.state import new_state
from ship.tests.conftest import t3_home

LOAD_STATE = feature.load_state
T3_SERVER_HOMES = roots._t3_server_homes


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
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
    monkeypatch.setattr(feature, "load_state", lambda branch: (7, state))
    monkeypatch.setattr(feature, "pr_merged", lambda state: True)
    monkeypatch.setattr(github, "pr_head_sha", lambda number: head)
    monkeypatch.setattr(github, "pr_base_branch", lambda number: "main")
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
    return roots.t3_database(home or Path(os.environ["T3CODE_HOME"]))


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
    """A thread as T3 records it in its state database: the columns and payload fields `roots.py` reads. A thread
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
    monkeypatch.setattr(roots, "_t3_server_homes", T3_SERVER_HOMES)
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
    assert home in roots.t3_homes(roots.Processes.read())
    assert "mcp:ship-feat" in _refused()
    _kept(main, checkout)


@pytest.mark.skipif(sys.platform != "linux", reason="a process's command line is read from /proc")
def test_a_t3_servers_relative_base_dir_is_taken_from_the_servers_own_cwd(repo, monkeypatch, t3_server):
    main, checkout = repo
    home = Path(os.environ["T3CODE_HOME"])
    _t3_thread("mcp:ship-feat", checkout)
    monkeypatch.delenv("T3CODE_HOME")
    t3_server(home.name, cwd=home.parent)
    assert home in roots.t3_homes(roots.Processes.read()) and main / home.name not in roots.t3_homes(
        roots.Processes.read()
    )
    assert "mcp:ship-feat" in _refused()


@pytest.mark.skipif(sys.platform != "linux", reason="a process's environment is read from /proc")
def test_a_t3_server_without_a_base_dir_keeps_its_state_in_its_own_t3code_home(repo, monkeypatch, t3_server):
    main, checkout = repo
    home = Path(os.environ["T3CODE_HOME"])
    _t3_thread("mcp:ship-feat", checkout)
    monkeypatch.delenv("T3CODE_HOME")
    t3_server(cwd=main, env={"T3CODE_HOME": str(home), "HOME": str(main)})
    t3_server(cwd=main, env={"HOME": str(home.parent)})
    assert {home, home.parent / ".t3"} <= set(roots.t3_homes(roots.Processes.read()))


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
    homes = roots.t3_homes(roots.Processes.read())
    assert tmp_path / ".t3" in homes and main not in homes and Path.cwd() not in homes


def test_the_command_line_and_environment_macos_gives_keep_each_argument_whole():
    argv = [b"/Applications/T3 Code.app/Contents/Resources/t3", b"serve", b"--base-dir", b"/Users/v/Library/T3 Code"]
    environ = [b"HOME=/Users/v", b"T3CODE_HOME=/Users/v/t3", b"EMPTY="]
    data = (
        len(argv).to_bytes(4, sys.byteorder)
        + argv[0]
        + b"\0\0\0\0"
        + b"".join(arg + b"\0" for arg in argv)
        + b"".join(entry + b"\0" for entry in environ)
        + b"\0ptr_munge=\0"
    )
    args = roots.parse_procargs2(data)
    assert args.argv == [os.fsdecode(arg) for arg in argv]
    assert args.environ == {"HOME": "/Users/v", "T3CODE_HOME": "/Users/v/t3", "EMPTY": ""}
    assert roots._option(args.argv, "--base-dir") == "/Users/v/Library/T3 Code" and roots._serving(args.argv)


def test_on_macos_a_claude_session_of_the_native_installer_is_found_by_its_executable(monkeypatch):
    versions = Path.home() / ".local" / "share" / "claude" / "versions"
    ps = f"  101 {versions}/2.1.332\n  102 /opt/homebrew/bin/codex\n  103 /Applications/T3 Code.app/Contents/Resources/t3\n"
    ps += "  104 /bin/zsh\n"
    monkeypatch.setattr(roots, "run", lambda cmd: ps)
    assert roots._MacOS.mine() == [
        roots.Process(101, frozenset({"claude"})),
        roots.Process(102, frozenset({"codex"})),
        roots.Process(103, frozenset({"t3"})),
        roots.Process(104, frozenset({"zsh"})),
    ]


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


@pytest.mark.skipif(sys.platform != "linux", reason="a session's start folder is read from /proc")
@pytest.mark.parametrize("pwd", [b"", b"relative", b"/tmp/\xff"], ids=["empty", "relative", "not UTF-8"])
def test_a_sessions_pwd_counts_only_as_an_absolute_path(repo, agent_process, pwd):
    main, _ = repo
    proc = agent_process("claude", cwd=main, pwd=pwd)
    folders = [
        root.folder for root in roots.agent_sessions(roots.Processes.read()) if root.who.endswith(f" {proc.pid}")
    ]
    assert folders == [str(main)] + ([os.fsdecode(pwd)] if pwd.startswith(b"/") else [])


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof")
def test_on_macos_a_session_that_ends_before_lsof_reads_it_is_left_out(repo, agent_process):
    """macOS reads sessions' folders with `lsof`, which exits 1 when one of the processes has ended since."""
    main, checkout = repo
    proc = agent_process("claude", cwd=checkout, pwd=checkout)
    ended = subprocess.Popen(["true"])
    ended.wait()
    assert roots._MacOS.cwds([proc.pid, ended.pid]) == {proc.pid: str(checkout)}


def _fake_lsof(monkeypatch, status: int, out: str, err: str = "") -> None:
    real = subprocess.run

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, status, out, err) if cmd[0] == "lsof" else real(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


def test_on_macos_a_running_session_lsof_reads_no_folder_for_fails(monkeypatch):
    _fake_lsof(monkeypatch, 1, "", "lsof: WARNING: can't stat() of process\n")
    with pytest.raises(RuntimeError, match=rf"lsof read no folder for the running processes \[{os.getpid()}\]"):
        roots._MacOS.cwds([os.getpid()])


def test_on_macos_lsof_naming_a_process_another_way_still_gives_its_folder(monkeypatch):
    """A version binary of Claude's native installer runs as its version, and a pid can be reused since `ps`."""
    _fake_lsof(monkeypatch, 0, f"p{os.getpid()}\nc2.1.332\nfcwd\nn/work\n")
    assert roots._MacOS.cwds([os.getpid()]) == {os.getpid(): "/work"}


@pytest.mark.skipif(sys.platform != "linux", reason="a process's name is read from /proc")
def test_a_process_whose_name_isnt_utf8_is_read_as_any_other(repo, tmp_path):
    named = "import ctypes, sys; ctypes.CDLL(None).prctl(15, b'abcdefghijklmn\\xc3\\xa9', 0, 0, 0); sys.stdin.read()"
    proc = subprocess.Popen([sys.executable, "-c", named], stdin=subprocess.PIPE)
    try:
        while Path(f"/proc/{proc.pid}/comm").read_bytes() != b"abcdefghijklmn\xc3\n":
            pass
        roots.agent_sessions(roots.Processes.read())
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="a process's environment is read from /proc")
def test_an_agent_turned_zombie_has_no_folder_and_no_environment(agent_process, tmp_path):
    proc = agent_process("claude", cwd=tmp_path, pwd=tmp_path)
    proc.kill()
    while Path(f"/proc/{proc.pid}/stat").read_text().split(") ")[1][0] != "Z":
        pass
    assert roots._Linux.args(proc.pid) is None and roots._Linux.cwds([proc.pid]) == {}
    assert all(not root.who.endswith(f" {proc.pid}") for root in roots.agent_sessions(roots.Processes.read()))


def test_on_linux_an_agent_reaped_while_its_end_is_read_has_no_folder(monkeypatch):
    """Its environment refused as a zombie's is (EACCES), then its `stat` gone as its parent reaps it (ESRCH)."""

    def refused(proc):
        raise PermissionError(13, "Permission denied", str(proc / "environ"))

    read_bytes = Path.read_bytes

    def reaped(path):
        if path.name == "stat":
            raise ProcessLookupError(3, "No such process", str(path))
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reaped)
    assert roots._Linux._read(os.getpid(), refused) is None


def test_keeps_the_checkout_this_command_runs_in(repo, monkeypatch):
    main, checkout = repo
    monkeypatch.chdir(checkout / "logs")
    assert f"this `feature` command (in {checkout / 'logs'})" in _refused()
    _kept(main, checkout)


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
def features(repo, monkeypatch):
    """`feat` (the repo fixture's) and `free` merged and closed out, `open` not merged; each tracked, in its own
    worktree, its PR at its head."""
    main, feat = repo
    checkouts = {"feat": feat}
    for branch in ("free", "open"):
        checkouts[branch] = main / ".claude" / "worktrees" / branch
        _git("worktree", "add", "-q", "-b", branch, str(checkouts[branch]), cwd=main)
    for number, branch in enumerate(checkouts, start=7):
        _git("config", f"branch.{branch}.feature-issue", str(number), cwd=main)
    heads = {branch: _git("rev-parse", "HEAD", cwd=path) for branch, path in checkouts.items()}
    prs = {"feat": 5, "free": 6, "open": 7}
    judged: list[str] = []

    def load_state(branch):
        judged.append(branch)
        return 7, _feature_state(branch, prs[branch], "in-review" if branch == "open" else "merged")

    monkeypatch.setattr(feature, "load_state", load_state)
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


def test_the_merged_sweep_reads_who_is_rooted_where_once_and_again_before_each_removal(features, monkeypatch):
    main, checkouts, _ = features
    reads = []
    live = roots.live
    monkeypatch.setattr(roots, "live", lambda: reads.append(1) or live())
    cli.main(["tidy", "--merged"])
    assert not checkouts["feat"].exists() and not checkouts["free"].exists()
    assert len(reads) == 3


def _worktree(main: Path, branch: str, issue: int) -> Path:
    path = main / ".claude" / "worktrees" / branch
    _git("worktree", "add", "-q", "-b", branch, str(path), cwd=main)
    _git("config", f"branch.{branch}.feature-issue", str(issue), cwd=main)
    return path


def test_the_merged_sweep_reports_each_worktree_it_cant_judge_or_remove_goes_on_and_fails_at_the_end(
    features, monkeypatch, capsys
):
    main, checkouts, _ = features
    stale, blockless, gh_down, late = (
        _worktree(main, b, n) for b, n in (("stale", 20), ("blockless", 21), ("gh-down", 22), ("late", 23))
    )
    bodies = {
        7: render_block(_feature_state("feat", 5, "merged")),
        8: render_block(_feature_state("free", 6, "merged")),
        9: render_block(_feature_state("open", 7, "in-review")),
        20: render_block(_feature_state("stale", 30, "merged") | {"schema": 1}),
        21: "A feature issue whose state block someone deleted.",
        22: render_block(_feature_state("gh-down", 32, "merged")),
        23: render_block(_feature_state("late", 33, "merged")),
    }
    heads = {5: "feat", 6: "free", 33: "late"}

    def pr_head_sha(number):
        if number == 32:
            return run(["git", "rev-parse", "--verify", "refs/heads/no-such-branch"], cwd=str(main))
        return _git("rev-parse", heads[number], cwd=main)

    monkeypatch.setattr(feature, "load_state", LOAD_STATE)
    monkeypatch.setattr(github, "get_issue_body", lambda number: bodies[number])
    monkeypatch.setattr(github, "pr_head_sha", pr_head_sha)
    with pytest.raises(SystemExit) as failed:
        cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Couldn't tidy {stale}, the checkout of stale: StaleSchema: Feature state is schema 1" in out
    assert f"Couldn't tidy {blockless}, the checkout of blockless:" in out
    assert f"Couldn't tidy {gh_down}, the checkout of gh-down:" in out and "no-such-branch" in out
    assert str(failed.value.code).startswith("Couldn't tidy 3 checkout(s)")
    assert not late.exists() and "late" not in _branches(main)
    assert not checkouts["feat"].exists() and not checkouts["free"].exists()
    assert stale.exists() and blockless.exists() and gh_down.exists()


def test_the_merged_sweep_reports_a_worktree_whose_feature_wiring_it_cant_read_and_goes_on(
    features, monkeypatch, capsys
):
    main, checkouts, _ = features
    _git("config", "branch.free.feature-issue", "broken", cwd=main)
    with pytest.raises(SystemExit, match=r"Couldn't tidy 1 checkout\(s\)"):
        cli.main(["tidy", "--merged"])
    assert f"Couldn't tidy {checkouts['free']}, the checkout of free: ValueError:" in capsys.readouterr().out
    assert not checkouts["feat"].exists() and checkouts["free"].exists()


def test_the_merged_sweep_stops_before_any_worktree_when_the_repositorys_account_cant_be_picked(features, monkeypatch):
    main, checkouts, judged = features

    def no_account():
        raise Refusal("gh: not logged in to the personal account")

    monkeypatch.setattr(account, "use_origin", no_account)
    with pytest.raises(SystemExit, match="not logged in"):
        cli.main(["tidy", "--merged"])
    assert judged == [] and all(path.exists() for path in checkouts.values())


def test_the_merged_sweep_says_what_git_lists_of_a_worktree_it_cant_remove(features, monkeypatch, capsys):
    main, checkouts, _ = features
    gone, unlinked = _worktree(main, "gone", 20), _worktree(main, "unlinked", 21)
    shutil.rmtree(gone)  # deleted by hand, without `git worktree prune`
    (unlinked / ".git").unlink()
    _git("worktree", "lock", "--reason", "on a USB disk", str(checkouts["free"]), cwd=main)
    load_state = feature.load_state

    def closed_out(branch):
        return (20, _feature_state(branch, 5, "merged")) if branch in ("gone", "unlinked") else load_state(branch)

    monkeypatch.setattr(feature, "load_state", closed_out)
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
    load_state = feature.load_state
    monkeypatch.setattr(
        feature,
        "load_state",
        lambda branch: (8, _feature_state("free", 6, "in-review")) if branch == "free" else load_state(branch),
    )
    cli.main(["tidy", "--merged"])
    out = capsys.readouterr().out
    assert f"Keeping {checkouts['free']} and the branch free: its PR merged, but the feature isn't closed out" in out
    assert "`Skill(ship:close)`" in out
    assert checkouts["free"].exists() and "free" in _branches(main)
    assert _git("config", "branch.free.feature-issue", cwd=main) == "8"
    assert not checkouts["feat"].exists()


def test_the_merged_sweep_keeps_a_checkout_switched_to_another_branch_while_it_asked_github(
    features, monkeypatch, capsys
):
    main, checkouts, _ = features
    load_state = feature.load_state

    def then_someone_switches(branch):
        if branch == "free":
            _git("switch", "-q", "-c", "new-unmerged-branch", cwd=checkouts["free"])
        return load_state(branch)

    monkeypatch.setattr(feature, "load_state", then_someone_switches)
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
    _, state = feature.load_state("feat")
    monkeypatch.setattr(feature, "load_state", lambda branch: (7, state | {"status": "in-review"}))
    refusal = _refused()
    assert "its PR merged, but the feature isn't closed out yet" in refusal and "`Skill(ship:close)`" in refusal
    _kept(main, checkout)


def test_the_merged_sweep_reads_the_processes_once_for_each_read_of_who_is_rooted_where(monkeypatch, tmp_path):
    listings = []
    monkeypatch.setattr(roots, "_system", lambda: roots._Linux)
    monkeypatch.setattr(roots._Linux, "mine", classmethod(lambda cls: listings.append(1) or []))
    monkeypatch.delenv("T3CODE_HOME")
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    roots.live()
    assert listings == [1]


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
    threads = roots.t3_threads

    def then_the_database_goes(processes):
        if not all(checkouts[b].exists() for b in ("feat", "free")):
            _t3_db().unlink()
        return threads(processes)

    monkeypatch.setattr(roots, "t3_threads", then_the_database_goes)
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
