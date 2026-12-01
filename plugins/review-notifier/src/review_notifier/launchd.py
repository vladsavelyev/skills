"""`review-notifier install`: a launchd job that polls every minute while you're logged in.

The job runs `bin/review-notifier poll` from the marketplace clone, which the sync plugin keeps
up to date, so a merged change reaches the Mac at its next session start with nothing to reinstall.
"""

import json
import os
import plistlib
import shutil
import sys
import time
from pathlib import Path

from . import NotifierError, command

LABEL = "com.github.vladsavelyev.review-notifier"
INTERVAL = 60
MARKETPLACE = "vlad-skills"
TOOLS = ("uv", "gh", "terminal-notifier")
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
NO_SUCH_SERVICE = 113
"""What `launchctl print` exits with for a service it can't find."""
UNLOAD_TIMEOUT = 30
"""Seconds to wait for the old job to go: launchd gives a running poll 20 s to exit (ExitTimeOut)."""


def job(program: Path, login: str, environment: dict[str, str], log: Path) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(program), "poll", "--login", login],
        "StartInterval": INTERVAL,
        "RunAtLoad": True,
        "EnvironmentVariables": environment,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    }


def marketplace_program() -> Path:
    """`bin/review-notifier` in the clone sync updates: the one Claude Code's known_marketplaces.json
    records, in `$CLAUDE_CONFIG_DIR` or else `~/.claude`, as the sync plugin finds it."""
    known = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "plugins/known_marketplaces.json"
    marketplaces = json.loads(known.read_text())
    if MARKETPLACE not in marketplaces:
        raise NotifierError(f"{known} has no {MARKETPLACE} marketplace: the job runs from its clone")
    program = Path(marketplaces[MARKETPLACE]["installLocation"]) / "plugins/review-notifier/bin/review-notifier"
    if not program.exists():
        raise NotifierError(f"{program} is missing from the {MARKETPLACE} marketplace clone")
    return program


def job_environment() -> dict[str, str]:
    """launchd starts jobs with a bare PATH, so the job's carries the dirs this PATH finds the tools
    in, in this PATH's order, where each tool is the copy found here."""
    tool_dirs = set()
    for tool in TOOLS:
        found = shutil.which(tool)
        if found is None:
            raise NotifierError(f"{tool} is not on PATH (terminal-notifier: `brew install terminal-notifier`)")
        tool_dirs.add(os.path.dirname(os.path.abspath(found)))
    path = [dir for dir in map(os.path.abspath, os.environ["PATH"].split(os.pathsep)) if dir in tool_dirs]
    return {"PATH": ":".join(dict.fromkeys([*path, *SYSTEM_PATH]))}


def stored_login(environment: dict[str, str]) -> str:
    """The account gh has active as the job sees it: in the job's environment, plus the HOME launchd
    gives every job, so no GH_TOKEN, GH_CONFIG_DIR or GH_HOST of this shell picks the login."""
    return command.run(
        ["gh", "api", "user", "--jq", ".login"], env={**environment, "HOME": str(Path.home())}
    ).stdout.strip()


def unload(service: str) -> None:
    """launchd tears a service down after `bootout` returns, and a `bootstrap` that lands before it's
    gone fails (`5: Input/output error`), so wait until `print` no longer finds it. `bootout` of a
    running job can exit nonzero (`36: Operation now in progress`) while the teardown goes ahead, so
    whether it worked is what `print` finds."""
    if not _loaded(service):
        return
    bootout = command.run(["launchctl", "bootout", service], check=False)
    deadline = time.monotonic() + UNLOAD_TIMEOUT
    while _loaded(service):
        if time.monotonic() > deadline:
            what = command.failed(bootout) if bootout.returncode else "`launchctl bootout`"
            raise NotifierError(f"{service} is still loaded {UNLOAD_TIMEOUT} s after {what}")
        time.sleep(0.1)


def _loaded(service: str) -> bool:
    done = command.run(["launchctl", "print", service], check=False)
    if done.returncode not in (0, NO_SUCH_SERVICE):
        raise command.failed(done)
    return done.returncode == 0


def install() -> None:
    if sys.platform != "darwin":
        raise NotifierError("review-notifier runs on macOS only (launchd and terminal-notifier)")
    program = marketplace_program()
    environment = job_environment()
    login = stored_login(environment)
    plist = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
    log = Path.home() / "Library/Logs/review-notifier.log"
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(job(program, login, environment, log)))
    domain = f"gui/{os.getuid()}"
    unload(f"{domain}/{LABEL}")
    command.run(["launchctl", "bootstrap", domain, str(plist)])
    print(f"installed {plist}; it polls every minute for {login}'s review requests and logs to {log}")
