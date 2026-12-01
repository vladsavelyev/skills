import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

from review_notifier import NotifierError, launchd


def test_job_polls_every_minute_in_its_environment():
    job = launchd.job(Path("/clone/bin/review-notifier"), "me", {"PATH": "/opt/homebrew/bin:/usr/bin"}, Path("/log"))
    assert job["ProgramArguments"] == ["/clone/bin/review-notifier", "poll", "--login", "me"]
    assert job["StartInterval"] == 60
    assert job["RunAtLoad"] is True
    assert job["EnvironmentVariables"] == {"PATH": "/opt/homebrew/bin:/usr/bin"}
    assert job["StandardOutPath"] == job["StandardErrorPath"] == "/log"


def executables(bin: Path, *tools: str) -> Path:
    bin.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        (bin / tool).write_text("#!/bin/sh\n")
        (bin / tool).chmod(0o755)
    return bin


def register_marketplace_clone(tmp_path: Path, claude_home: Path) -> Path:
    location = tmp_path / "clones/vlad-skills"
    program = location / "plugins/review-notifier/bin/review-notifier"
    program.parent.mkdir(parents=True)
    program.touch()
    (claude_home / "plugins").mkdir(parents=True)
    known = {"vlad-skills": {"installLocation": str(location)}}
    (claude_home / "plugins/known_marketplaces.json").write_text(json.dumps(known))
    return program


class Launchd:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.loaded = False
        self.prints_after_bootout = 0
        self.print_failure: tuple[int, str] | None = None
        self.bootout_result = (0, "")
        self.gh_environments: list[dict[str, str]] = []

    def run(self, argv: list[str]) -> tuple[int, str]:
        self.calls.append(argv)
        match argv[1]:
            case "print" if self.print_failure:
                return self.print_failure
            case "print" if self.loaded:
                return 0, ""
            case "print" if self.prints_after_bootout:
                self.prints_after_bootout -= 1
                return 0, ""
            case "print":
                return 113, f'Bad request.\nCould not find service "{argv[2]}" in domain for user gui: 501'
            case "bootout":
                self.loaded = False
                return self.bootout_result
            case "bootstrap":
                if self.loaded or self.prints_after_bootout:
                    return 5, "Bootstrap failed: 5: Input/output error"
                self.loaded = True
        return 0, ""


GH_VARIABLES = {
    "GH_TOKEN": "a-token-of-token-user",
    "GITHUB_TOKEN": "a-token-of-token-user",
    "GH_CONFIG_DIR": "/Users/me/.config/gh-other",
    "XDG_CONFIG_HOME": "/Users/me/.xdg",
    "GH_HOST": "github.example.com",
}


def gh_login(environ: dict[str, str]) -> str:
    if {"GH_TOKEN", "GITHUB_TOKEN"} & environ.keys():
        return "token-user"
    config = environ.get("GH_CONFIG_DIR") or f"{environ.get('XDG_CONFIG_HOME') or environ['HOME'] + '/.config'}/gh"
    return {(f"{environ['HOME']}/.config/gh", "github.com"): "me"}.get(
        (config, environ.get("GH_HOST", "github.com")), "other-user"
    )


@pytest.fixture
def mac(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for variable in ("CLAUDE_CONFIG_DIR", *GH_VARIABLES):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(launchd.sys, "platform", "darwin")
    monkeypatch.setenv("PATH", str(executables(tmp_path / "opt/homebrew/bin", *launchd.TOOLS)))
    launchctl = Launchd()

    def run(argv, **kwargs):
        if argv[0] == "gh":
            environ = os.environ if kwargs.get("env") is None else kwargs["env"]
            launchctl.gh_environments.append(dict(environ))
            return subprocess.CompletedProcess(argv, 0, stdout=f"{gh_login(environ)}\n", stderr="")
        code, stderr = launchctl.run(argv)
        return subprocess.CompletedProcess(argv, code, stdout="", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", run)
    return launchctl


def test_install_on_a_fresh_account_creates_the_launch_agents_and_logs_dirs(tmp_path, mac):
    program = register_marketplace_clone(tmp_path, tmp_path / ".claude")
    launchd.install()
    plist = tmp_path / f"Library/LaunchAgents/{launchd.LABEL}.plist"
    job = plistlib.loads(plist.read_bytes())
    assert job["ProgramArguments"] == [str(program), "poll", "--login", "me"]
    assert job["StandardOutPath"] == str(tmp_path / "Library/Logs/review-notifier.log")
    assert (tmp_path / "Library/Logs").is_dir()
    assert mac.calls[-1] == ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)]


def test_install_runs_the_clone_claude_code_registered_under_claude_config_dir(tmp_path, mac, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    program = register_marketplace_clone(tmp_path, tmp_path / "config")
    launchd.install()
    job = plistlib.loads((tmp_path / f"Library/LaunchAgents/{launchd.LABEL}.plist").read_bytes())
    assert job["ProgramArguments"][0] == str(program)


def test_install_without_the_marketplace_registered_fails(tmp_path, mac):
    (tmp_path / ".claude/plugins").mkdir(parents=True)
    (tmp_path / ".claude/plugins/known_marketplaces.json").write_text("{}")
    with pytest.raises(NotifierError, match="has no vlad-skills marketplace"):
        launchd.install()


@pytest.mark.parametrize("variable", GH_VARIABLES)
def test_install_watches_the_account_gh_finds_in_the_job_s_environment(tmp_path, mac, monkeypatch, variable):
    monkeypatch.setenv(variable, GH_VARIABLES[variable])
    register_marketplace_clone(tmp_path, tmp_path / ".claude")
    launchd.install()
    job = plistlib.loads((tmp_path / f"Library/LaunchAgents/{launchd.LABEL}.plist").read_bytes())
    assert job["ProgramArguments"][-1] == "me"
    assert mac.gh_environments == [{**job["EnvironmentVariables"], "HOME": str(tmp_path)}]


def test_reinstalling_waits_for_the_old_job_to_go_before_loading_the_new_one(tmp_path, mac):
    register_marketplace_clone(tmp_path, tmp_path / ".claude")
    mac.loaded = True
    mac.prints_after_bootout = 3
    launchd.install()
    assert mac.loaded
    assert [argv[1] for argv in mac.calls] == ["print", "bootout", "print", "print", "print", "print", "bootstrap"]


def test_reinstalling_fails_when_the_old_job_never_goes(tmp_path, mac, monkeypatch):
    register_marketplace_clone(tmp_path, tmp_path / ".claude")
    monkeypatch.setattr(launchd, "UNLOAD_TIMEOUT", 0.3)
    mac.loaded = True
    mac.prints_after_bootout = 10**6
    mac.bootout_result = (36, "Boot-out failed: 36: Operation now in progress")
    plist = tmp_path / f"Library/LaunchAgents/{launchd.LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(b"the loaded job's plist")
    with pytest.raises(
        NotifierError, match=r"still loaded 0.3 s after `launchctl bootout \S+` exited 36: Boot-out failed"
    ):
        launchd.install()
    assert "bootstrap" not in [argv[1] for argv in mac.calls]
    assert plist.read_bytes() == b"the loaded job's plist"


def test_install_fails_when_launchctl_print_fails_for_any_reason_but_a_missing_service(tmp_path, mac):
    register_marketplace_clone(tmp_path, tmp_path / ".claude")
    mac.print_failure = (64, "Usage: launchctl print <service-target>")
    with pytest.raises(NotifierError, match=r"^`launchctl print gui/\d+/\S+` exited 64: Usage: launchctl print"):
        launchd.install()
    assert [argv[1] for argv in mac.calls] == ["print"]


def test_reinstalling_over_a_running_poll_whose_bootout_exits_36_loads_the_new_job(tmp_path, mac):
    register_marketplace_clone(tmp_path, tmp_path / ".claude")
    mac.loaded = True
    mac.prints_after_bootout = 2
    mac.bootout_result = (36, "Boot-out failed: 36: Operation now in progress")
    launchd.install()
    assert mac.loaded
    assert [argv[1] for argv in mac.calls] == ["print", "bootout", "print", "print", "print", "bootstrap"]


def test_the_job_runs_the_tools_install_finds_first_on_path(tmp_path, mac, monkeypatch):
    intel = executables(tmp_path / "usr/local/bin", "gh")
    arm = tmp_path / "opt/homebrew/bin"
    monkeypatch.setenv("PATH", f"{tmp_path / 'nothing'}:{intel}/:{arm}:/usr/bin")
    register_marketplace_clone(tmp_path, tmp_path / ".claude")
    launchd.install()
    job = plistlib.loads((tmp_path / f"Library/LaunchAgents/{launchd.LABEL}.plist").read_bytes())
    path = job["EnvironmentVariables"]["PATH"]
    assert path == f"{intel}:{arm}:/usr/bin:/bin:/usr/sbin:/sbin"
    assert [shutil.which(tool, path=path) for tool in launchd.TOOLS] == [shutil.which(tool) for tool in launchd.TOOLS]


SYNC_LIB = Path(__file__).parents[4] / "sync/scripts/lib.sh"


@pytest.mark.parametrize("claude_config_dir", [None, "config"])
def test_install_finds_the_clone_the_sync_plugin_updates(tmp_path, monkeypatch, claude_config_dir):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    if claude_config_dir:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / claude_config_dir))
    register_marketplace_clone(tmp_path, tmp_path / (claude_config_dir or ".claude"))
    sync_lookup = '. "$0"; marketplace_root "$MARKETPLACE"'
    sync = subprocess.run(["sh", "-c", sync_lookup, SYNC_LIB], check=True, capture_output=True, text=True)
    assert launchd.marketplace_clone() == Path(sync.stdout.strip())
