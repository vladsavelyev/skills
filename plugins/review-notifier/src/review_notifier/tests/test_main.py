import os
import re
import subprocess
import sys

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


def test_an_unexpected_failure_logs_an_error_line_and_its_traceback_all_timestamped(tmp_path):
    failed = poll(tmp_path, gh=None)
    assert failed.returncode == 1
    lines = failed.stderr.splitlines()
    assert re.fullmatch(f"{TIMESTAMP}Error: \\[Errno 2\\] No such file or directory: 'gh'", lines[0])
    assert re.fullmatch(f"{TIMESTAMP}Traceback \\(most recent call last\\):", lines[1])
    assert all(re.match(TIMESTAMP, line) for line in lines)
