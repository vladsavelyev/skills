import subprocess

from ship import account, session_start_hook, tracker
from ship.shell import CommandFailed
from ship.state import SCHEMA, new_state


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
    fake_tracker.add(state=new_state(branch="add-oauth", base="main", updated="t0") | {"schema": SCHEMA + 1})
    session_start_hook.main()
    assert capsys.readouterr().out == (
        "<feature-context>\nThis branch is a TRACKED FEATURE, but its state could not be read: F1's state is schema "
        f"{SCHEMA + 1}, but this CLI speaks schema {SCHEMA}: update the ship plugin to the one that wrote it.\n"
        "</feature-context>\n"
    )


def test_a_tracked_branch_gets_its_status_and_the_routing(monkeypatch, capsys, fake_tracker):
    _on_branch(monkeypatch)
    fake_tracker.add(state=new_state(branch="add-oauth", base="main", updated="t0"))
    rendered = []

    def print_status(branch, tracked, *, as_json):
        rendered.append((branch, tracked.id, as_json))
        print("Branch     : add-oauth")

    monkeypatch.setattr(session_start_hook, "print_status", print_status)
    session_start_hook.main()
    out = capsys.readouterr().out
    assert out.startswith("<feature-context>\nBranch     : add-oauth\n") and "MUST go through `Skill(ship:ship)`" in out
    assert rendered == [("add-oauth", 1, False)]
    assert [path for method, path, _ in fake_tracker.calls if method == "GET"] == ["/features"]


def test_a_session_start_gives_the_tracker_seconds_not_the_clis_minute(monkeypatch, capsys, fake_tracker):
    """P42: the hook's read waited the CLI's 60 s on a tracker that didn't answer, at every session start."""
    _on_branch(monkeypatch)
    session_start_hook.main()
    (waited,) = fake_tracker.timeouts
    assert waited[:2] == ("GET", "/features") and waited[2] <= 5


def test_a_status_ship_cannot_render_goes_into_the_context_not_out_as_a_traceback(monkeypatch, capsys, fake_tracker):
    _on_branch(monkeypatch)
    fake_tracker.add(state=new_state(branch="add-oauth", base="main", updated="t0"))

    def github_down(branch, tracked, *, as_json):
        print("Branch     : add-oauth")
        raise CommandFailed(1, ["gh", "pr", "view"], "", "HTTP 503")

    monkeypatch.setattr(session_start_hook, "print_status", github_down)
    session_start_hook.main()
    out = capsys.readouterr().out
    assert out.startswith(
        "<feature-context>\nThis branch is a TRACKED FEATURE, F1 https://tracker.test/ship/features/1, but ship can't "
        "read its status: "
    )
    assert out.endswith("</feature-context>\n") and "Branch     :" not in out


def test_a_repo_with_no_origin_gets_no_context(monkeypatch, capsys, tmp_path):
    for cmd in (
        ["init", "-q"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"],
    ):
        subprocess.run(["git", *cmd], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    session_start_hook.main()
    assert capsys.readouterr().out == ""
