"""Tests for the subprocess wrappers — a failure must say why it failed."""

import os
import subprocess

import pytest

from ship.gitwiring import probe
from ship.shell import CommandFailed, Ran, nul_fields, run, run_bytes, try_run


def test_run_returns_stripped_stdout():
    assert run(["echo", "  hi  "]) == "hi"


@pytest.mark.parametrize("read", [run, try_run, probe])
def test_output_that_isnt_utf8_reads_as_os_functions_take_a_path_back(read):
    assert os.fsencode(read(["printf", r"caf\351"])) == b"caf\xe9"


def test_failure_message_includes_stderr():
    with pytest.raises(CommandFailed) as exc:
        run(["sh", "-c", "echo 'boom: no server available' >&2; exit 1"])
    assert "boom: no server available" in str(exc.value)
    # Still a CalledProcessError, so existing handlers keep catching it.
    assert isinstance(exc.value, subprocess.CalledProcessError)
    assert exc.value.returncode == 1


def test_nul_fields_reads_each_terminated_field():
    assert nul_fields(b"a\0 b\0") == ["a", " b"]
    assert nul_fields(b"") == []


def test_nul_fields_refuses_an_unterminated_last_field():
    with pytest.raises(ValueError, match="b'b'"):
        nul_fields(b"a\0b")


def test_try_run_reports_exit_1_as_absent():
    assert try_run(["sh", "-c", "exit 1"]) is None


def test_try_run_still_raises_on_other_failures():
    with pytest.raises(CommandFailed):
        try_run(["sh", "-c", "echo bad >&2; exit 2"])


def test_run_bytes_returns_a_successful_command_s_warning():
    assert run_bytes(["sh", "-c", "printf 'a\\0'; echo careful >&2"]) == Ran(0, b"a\0", "careful\n")


def test_run_bytes_returns_an_exit_code_it_was_told_is_no_failure_and_raises_on_any_other():
    assert run_bytes(["sh", "-c", "printf a; exit 1"], ok=(0, 1)) == Ran(1, b"a", "")
    with pytest.raises(CommandFailed, match="bad"):
        run_bytes(["sh", "-c", "echo bad >&2; exit 2"], ok=(0, 1))
