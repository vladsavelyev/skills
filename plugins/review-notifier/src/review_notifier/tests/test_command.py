import time

import pytest

from review_notifier import NotifierError, command, launchd


def test_a_command_that_hangs_fails_at_the_deadline(monkeypatch):
    monkeypatch.setattr(command, "TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(NotifierError, match=r"^`sleep 60` timed out after 0.5 s$"):
        command.run(["sleep", "60"])
    assert time.monotonic() - started < 5


def test_a_command_times_out_within_the_job_s_interval():
    assert command.TIMEOUT < launchd.INTERVAL


def test_a_failed_command_carries_its_stderr():
    with pytest.raises(NotifierError, match=r"^`sh -c 'echo oops >&2; exit 3'` exited 3: oops$"):
        command.run(["sh", "-c", "echo oops >&2; exit 3"])


def test_a_command_that_cannot_start_fails_with_its_argv():
    with pytest.raises(NotifierError, match=r"^`no-such-command -x` could not start: .*No such file or directory"):
        command.run(["no-such-command", "-x"])
