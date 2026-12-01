import time

import pytest

from review_notifier import NotifierError, command


def test_a_command_that_hangs_fails_at_the_deadline(monkeypatch):
    monkeypatch.setattr(command, "TIMEOUT", 0.5)
    started = time.monotonic()
    with pytest.raises(NotifierError, match=r"^`sleep 60` timed out after 0.5 s$"):
        command.run(["sleep", "60"])
    assert time.monotonic() - started < 5


def test_a_failed_command_carries_its_stderr():
    with pytest.raises(NotifierError, match=r"^`sh -c 'echo oops >&2; exit 3'` exited 3: oops$"):
        command.run(["sh", "-c", "echo oops >&2; exit 3"])
