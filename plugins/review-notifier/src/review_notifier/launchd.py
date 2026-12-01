"""`review-notifier install`: a launchd job that polls every minute while you're logged in.

The job runs `bin/review-notifier poll` from the marketplace clone, which the sync plugin keeps
up to date, so a merged change reaches the Mac at its next session start with nothing to reinstall.
"""

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "com.github.vladsavelyev.review-notifier"
PROGRAM = Path(".claude/plugins/marketplaces/vlad-skills/plugins/review-notifier/bin/review-notifier")
TOOLS = ("uv", "gh", "terminal-notifier")
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")


def job(program: Path, login: str, tool_dirs: list[str], log: Path) -> dict:
    """The launchd job. launchd starts jobs with a bare PATH, so it carries the dirs the tools are in."""
    path = list(dict.fromkeys([*tool_dirs, *SYSTEM_PATH]))
    return {
        "Label": LABEL,
        "ProgramArguments": [str(program), "poll", "--login", login],
        "StartInterval": 60,
        "RunAtLoad": True,
        "EnvironmentVariables": {"PATH": ":".join(path)},
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def install() -> None:
    if sys.platform != "darwin":
        raise RuntimeError("review-notifier runs on macOS only (launchd and terminal-notifier)")
    program = Path.home() / PROGRAM
    if not program.exists():
        raise RuntimeError(f"{program} is missing: the job runs from the vlad-skills marketplace clone")
    tool_dirs = []
    for tool in TOOLS:
        found = shutil.which(tool)
        if found is None:
            raise RuntimeError(f"{tool} is not on PATH (terminal-notifier: `brew install terminal-notifier`)")
        tool_dirs.append(str(Path(found).parent))
    gh_user = ["gh", "api", "user", "--jq", ".login"]
    login = subprocess.run(gh_user, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()
    plist = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
    log = Path.home() / "Library/Logs/review-notifier.log"
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(job(program, login, tool_dirs, log)))
    domain = f"gui/{os.getuid()}"
    # A nonzero exit means the job isn't loaded yet.
    probe = subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], check=False, capture_output=True)
    loaded = probe.returncode == 0
    if loaded:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], check=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    print(f"installed {plist}; it polls every minute for {login}'s review requests and logs to {log}")
