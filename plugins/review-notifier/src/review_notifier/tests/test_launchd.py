import os
import plistlib
import subprocess
from pathlib import Path

from review_notifier import launchd


def test_job_polls_every_minute_with_the_tools_on_path():
    job = launchd.job(
        Path("/clone/bin/review-notifier"),
        "me",
        ["/opt/homebrew/bin", "/Users/me/.local/bin", "/opt/homebrew/bin"],
        Path("/log"),
    )
    assert job["ProgramArguments"] == ["/clone/bin/review-notifier", "poll", "--login", "me"]
    assert job["StartInterval"] == 60
    assert job["RunAtLoad"] is True
    assert job["EnvironmentVariables"]["PATH"] == "/opt/homebrew/bin:/Users/me/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    assert job["StandardOutPath"] == job["StandardErrorPath"] == "/log"


def test_install_on_a_fresh_account_creates_the_launch_agents_and_logs_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(launchd.sys, "platform", "darwin")
    monkeypatch.setattr(launchd.shutil, "which", lambda tool: f"/opt/homebrew/bin/{tool}")
    program = tmp_path / launchd.PROGRAM
    program.parent.mkdir(parents=True)
    program.touch()
    launchctl = []

    def run(argv, **kwargs):
        if argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 0, stdout="me\n")
        launchctl.append(argv)
        return subprocess.CompletedProcess(argv, 1 if argv[1] == "print" else 0)

    monkeypatch.setattr(launchd.subprocess, "run", run)
    launchd.install()
    plist = tmp_path / f"Library/LaunchAgents/{launchd.LABEL}.plist"
    job = plistlib.loads(plist.read_bytes())
    assert job["ProgramArguments"] == [str(program), "poll", "--login", "me"]
    assert job["StandardOutPath"] == str(tmp_path / "Library/Logs/review-notifier.log")
    assert (tmp_path / "Library/Logs").is_dir()
    assert launchctl[-1] == ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)]
