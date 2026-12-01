import os
import re
import subprocess
import sys

import review_notifier.__main__
import review_notifier.poll

TIMESTAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} "


def poll(tmp_path, gh: str | None) -> subprocess.CompletedProcess[str]:
    bin = tmp_path / "bin"
    bin.mkdir(exist_ok=True)
    if gh is not None:
        (bin / "gh").write_text(gh)
        (bin / "gh").chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": str(bin)}
    argv = [sys.executable, "-m", "review_notifier", "poll", "--login", "me"]
    return subprocess.run(argv, env=env, check=False, capture_output=True, text=True)


def test_a_poll_logs_with_a_timestamp(tmp_path):
    gh = (
        "#!/bin/sh\n"
        'case "$2" in\n'
        "  token) echo token ;;\n"
        '  search/issues) echo \'[{"incomplete_results": false, "total_count": 0, "items": []}]\' ;;\n'
        "esac\n"
    )
    first = poll(tmp_path, gh)
    assert re.fullmatch(
        f"{TIMESTAMP}first run: recording 0 pending review requests without announcing them\n", first.stderr
    )


def test_a_failed_command_logs_one_timestamped_error_line_with_its_stderr(tmp_path):
    failed = poll(tmp_path, "#!/bin/sh\necho 'no oauth token found for github.com account me' >&2\nexit 1\n")
    assert failed.returncode == 1
    assert re.fullmatch(
        f"{TIMESTAMP}Error: `gh auth token --user me` exited 1: no oauth token found for github.com account me\n",
        failed.stderr,
    )


def test_a_command_s_multi_line_stderr_logs_on_its_one_error_line(tmp_path):
    gh = "#!/bin/sh\nprintf 'error connecting to api.github.com\\n\\ncheck your internet connection\\n' >&2\nexit 1\n"
    failed = poll(tmp_path, gh)
    assert re.fullmatch(
        f"{TIMESTAMP}Error: `gh auth token --user me` exited 1: "
        "error connecting to api.github.com; check your internet connection\n",
        failed.stderr,
    )


def test_a_missing_gh_logs_one_timestamped_error_line(tmp_path):
    failed = poll(tmp_path, gh=None)
    assert failed.returncode == 1
    assert re.fullmatch(
        f"{TIMESTAMP}Error: `gh auth token --user me` could not start: \\[Errno 2\\] No such file or directory: 'gh'\n",
        failed.stderr,
    )


def test_an_unexpected_failure_logs_an_error_line_and_its_traceback_all_timestamped(tmp_path):
    failed = poll(tmp_path, '#!/bin/sh\ncase "$2" in\n  token) echo token ;;\n  *) echo "<html>" ;;\nesac\n')
    assert failed.returncode == 1
    lines = failed.stderr.splitlines()
    assert re.fullmatch(f"{TIMESTAMP}Error: Expecting value: line 1 column 1 \\(char 0\\)", lines[0])
    assert re.fullmatch(f"{TIMESTAMP}Traceback \\(most recent call last\\):", lines[1])
    assert all(re.match(TIMESTAMP, line) for line in lines)


def test_a_runtime_error_the_code_did_not_raise_on_purpose_keeps_its_traceback(monkeypatch, caplog):
    def poll(*args, **kwargs):
        raise RuntimeError("dictionary changed size during iteration")

    monkeypatch.setattr(review_notifier.poll, "poll", poll)
    monkeypatch.setattr(sys, "argv", ["review-notifier", "poll", "--login", "me"])
    assert review_notifier.__main__.main() == 1
    [record] = caplog.records
    assert record.getMessage() == "Error: dictionary changed size during iteration"
    assert record.exc_info[0] is RuntimeError
