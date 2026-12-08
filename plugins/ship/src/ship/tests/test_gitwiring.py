"""Tests for git wiring helpers with branching logic worth pinning."""

import os
import subprocess
from pathlib import Path

from ship import gitwiring


def _fake_git(local_exists: bool, ahead: str):
    def fake_run(cmd, cwd=None):
        if "for-each-ref" in cmd:
            return "refs/heads/main" if local_exists else ""
        if "rev-list" in cmd:
            assert "origin/main..main" in cmd  # against the remote ref, never the upstream config
            return ahead
        raise AssertionError(f"unexpected cmd: {cmd}")

    return fake_run


def test_local_only_commits_empty_without_a_local_base(monkeypatch):
    monkeypatch.setattr(gitwiring, "run", _fake_git(local_exists=False, ahead="x"))
    assert gitwiring.local_only_commits("main", "origin/main") == []


def test_local_only_commits_empty_when_in_sync(monkeypatch):
    monkeypatch.setattr(gitwiring, "run", _fake_git(local_exists=True, ahead=""))
    assert gitwiring.local_only_commits("main", "origin/main") == []


def test_local_only_commits_lists_unpushed_even_without_upstream(monkeypatch):
    monkeypatch.setattr(gitwiring, "run", _fake_git(local_exists=True, ahead="abc1234\ndef5678"))
    assert gitwiring.local_only_commits("main", "origin/main") == ["abc1234", "def5678"]


_TEAM_TIP = "1" * 40 + "\trefs/heads/team/add-oauth"


def test_remote_tip_is_none_when_origin_has_only_a_branch_whose_name_ends_in_it(monkeypatch):
    monkeypatch.setattr(gitwiring, "run", lambda cmd, cwd=None: _TEAM_TIP)
    assert gitwiring.remote_tip("add-oauth") is None


def test_remote_tip_is_origins_exact_branch(monkeypatch):
    monkeypatch.setattr(gitwiring, "run", lambda cmd, cwd=None: f"{_TEAM_TIP}\n{'2' * 40}\trefs/heads/add-oauth")
    assert gitwiring.remote_tip("add-oauth") == "2" * 40


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_sync_brings_in_origins_base_that_another_worktree_holds(tmp_path, monkeypatch):
    """`main` is checked out in the main checkout and `feat` in a worktree of it, as `feature start` lays them out.
    git-town can't check out `main` to pull it, so it merges the stale local copy (git-town/git-town#6084)."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin, main, other = tmp_path / "origin.git", tmp_path / "main", tmp_path / "other"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    for clone in (main, other):
        _git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
        _git("config", "user.email", "t@example.com", cwd=clone)
        _git("config", "user.name", "t", cwd=clone)
    _git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
    _git("push", "-q", "origin", "main", cwd=main)
    _git("config", "git-town.main-branch", "main", cwd=main)
    feat = tmp_path / "feat"
    _git("worktree", "add", "-q", "-b", "feat", str(feat), "main", cwd=main)
    _git("config", "git-town-branch.feat.parent", "main", cwd=main)
    _git("commit", "-q", "--allow-empty", "-m", "feature", cwd=feat)
    _git("push", "-q", "-u", "origin", "feat", cwd=feat)
    _git("pull", "-q", "origin", "main", cwd=other)
    _git("commit", "-q", "--allow-empty", "-m", "main moves on", cwd=other)
    _git("push", "-q", "origin", "main", cwd=other)
    moved, stale = _git("rev-parse", "HEAD", cwd=other), _git("rev-parse", "main", cwd=main)

    gitwiring.sync_with_base(cwd=str(feat))

    assert gitwiring.is_ancestor(moved, "HEAD", cwd=str(feat))
    assert _git("rev-parse", "origin/feat", cwd=feat) == _git("rev-parse", "HEAD", cwd=feat)
    assert _git("rev-parse", "main", cwd=main) == stale  # the main checkout is left as it was
