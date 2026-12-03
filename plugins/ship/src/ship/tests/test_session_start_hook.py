from ship import account, session_start_hook
from ship.issuebody import MalformedBody


def test_an_issue_body_ship_cannot_read_goes_into_the_context_not_out_as_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr(session_start_hook, "current_branch", lambda: "add-oauth")
    monkeypatch.setattr(session_start_hook, "feature_issue", lambda branch: 7)
    monkeypatch.setattr(account, "use_origin", lambda: None)

    def status(args):
        raise MalformedBody("The SHIP-ROUNDS section is malformed: delete it.")

    monkeypatch.setattr(session_start_hook, "cmd_status", status)
    session_start_hook.main()
    assert capsys.readouterr().out == (
        "<feature-context>\nThis branch is a TRACKED FEATURE, but its issue body could not be read: The SHIP-ROUNDS "
        "section is malformed: delete it.\n</feature-context>\n"
    )
