from pathlib import Path

from review_notifier import launchd


def test_job_polls_every_minute_with_the_tools_on_path():
    job = launchd.job(
        Path("/clone/bin/review-notifier"),
        ["/opt/homebrew/bin", "/Users/me/.local/bin", "/opt/homebrew/bin"],
        Path("/log"),
    )
    assert job["ProgramArguments"] == ["/clone/bin/review-notifier", "poll"]
    assert job["StartInterval"] == 60
    assert job["RunAtLoad"] is True
    assert job["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/Users/me/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    assert job["StandardOutPath"] == job["StandardErrorPath"] == "/log"
