from pathlib import Path


def environment(path: str) -> dict[str, str]:
    """What the job's gh calls see: its PATH and the HOME launchd gives every job, and nothing
    else, so no GH_TOKEN, GH_CONFIG_DIR, GH_HOST or XDG_CONFIG_HOME of a shell that runs `install`
    or `poll` picks the account, the config or the host."""
    return {"PATH": path, "HOME": str(Path.home())}
