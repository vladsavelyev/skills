import subprocess

from ship import account, session_start_hook, tracker
from ship.state import StaleSchema, new_state


def _on_branch(monkeypatch, branch: str = "add-oauth") -> None:
    monkeypatch.setattr(session_start_hook, "current_branch", lambda: branch)
    monkeypatch.setattr(account, "origin_repo", lambda cwd=None: "o/r")
    monkeypatch.setattr(account, "use_origin", lambda: None)


def test_an_untracked_branch_gets_no_context(monkeypatch, capsys, fake_tracker):
    _on_branch(monkeypatch)
    session_start_hook.main()
    assert capsys.readouterr().out == ""


def test_a_tracker_ship_cannot_reach_goes_into_the_context_not_out_as_a_traceback(monkeypatch, capsys):
    _on_branch(monkeypatch)

    def unreachable(*args, **kwargs):
        raise tracker.TrackerError("Can't reach the ship tracker at https://tracker.test/ship: timed out")

    monkeypatch.setattr(tracker, "_call", unreachable)
    session_start_hook.main()
    assert capsys.readouterr().out == (
        "<feature-context>\nship can't tell whether branch 'add-oauth' is a tracked feature: Can't reach the ship "
        "tracker at https://tracker.test/ship: timed out\n</feature-context>\n"
    )


def test_a_state_of_another_schema_goes_into_the_context_not_out_as_a_traceback(monkeypatch, capsys, fake_tracker):
    _on_branch(monkeypatch)
    fake_tracker.add(state=new_state(branch="add-oauth", base="main", updated="t0"))

    def status(args):
        raise StaleSchema("Feature state is schema 5, but this CLI speaks schema 4: update the ship plugin.")

    monkeypatch.setattr(session_start_hook, "cmd_status", status)
    session_start_hook.main()
    assert capsys.readouterr().out == (
        "<feature-context>\nThis branch is a TRACKED FEATURE, but its state could not be read: Feature state is schema "
        "5, but this CLI speaks schema 4: update the ship plugin.\n</feature-context>\n"
    )


def test_a_tracked_branch_gets_its_status_and_the_routing(monkeypatch, capsys, fake_tracker):
    _on_branch(monkeypatch)
    fake_tracker.add(state=new_state(branch="add-oauth", base="main", updated="t0"))
    monkeypatch.setattr(session_start_hook, "cmd_status", lambda args: print("Branch     : add-oauth"))
    session_start_hook.main()
    out = capsys.readouterr().out
    assert out.startswith("<feature-context>\nBranch     : add-oauth\n") and "MUST go through `Skill(ship:ship)`" in out


def test_a_repo_with_no_origin_gets_no_context(monkeypatch, capsys, tmp_path):
    for cmd in (
        ["init", "-q"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"],
    ):
        subprocess.run(["git", *cmd], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    session_start_hook.main()
    assert capsys.readouterr().out == ""
