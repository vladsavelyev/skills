import os
import re
import subprocess
import sys

TIMESTAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} "


def test_every_line_the_job_logs_starts_with_a_timestamp(tmp_path):
    gh = tmp_path / "bin/gh"
    gh.parent.mkdir()
    gh.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        "  token) echo token ;;\n"
        '  search/issues) echo \'[{"incomplete_results": false, "total_count": 0, "items": []}]\' ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{gh.parent}:{os.environ['PATH']}"}
    poll = [sys.executable, "-m", "review_notifier", "poll", "--login", "me"]
    first = subprocess.run(poll, env=env, check=True, capture_output=True, text=True)
    assert re.fullmatch(
        f"{TIMESTAMP}first run: recording 0 pending review requests without announcing them\n", first.stderr
    )
    gh.write_text("#!/bin/sh\nexit 1\n")
    failed = subprocess.run(poll, env=env, check=False, capture_output=True, text=True)
    assert re.fullmatch(f"{TIMESTAMP}Error: Command .* returned non-zero exit status 1.\n", failed.stderr)
