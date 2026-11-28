"""Tests for git wiring helpers with branching logic worth pinning."""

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


def test_origin_head_names_the_branch_or_none(tmp_path):
    repo = str(tmp_path)
    gitwiring.run(["git", "init", "--quiet", repo])
    assert gitwiring.origin_head(repo) is None  # `git remote add` leaves origin/HEAD unset
    gitwiring.run(["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"], cwd=repo)
    assert gitwiring.origin_head(repo) == "trunk"
