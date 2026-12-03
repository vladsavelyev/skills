"""`feature tidy` against real git repos: what it removes, and what makes it keep a checkout untouched."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ship import __main__ as cli
from ship import account, feature, github, tidy
from ship.state import new_state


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
    state["pr"] = 5
    decision = cli.gate.GateDecision(verdict=cli.gate.Verdict.MERGED, reasons=[], next_step="", rounds_used=1, budget=2)
    monkeypatch.setattr(feature, "gate_for", lambda branch: (7, state, [], decision))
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
    state = new_state(branch="feat", base="main", updated="2026-11-23T00:00:00Z")
    state["pr"] = 5
    open_ = cli.gate.GateDecision(verdict=cli.gate.Verdict.OPEN, reasons=[], next_step="", rounds_used=1, budget=2)
    monkeypatch.setattr(feature, "gate_for", lambda branch: (7, state, [], open_))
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
