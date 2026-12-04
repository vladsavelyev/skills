"""Sort processes two ways: by kind (what the process is) and by owner (whose it is).

Kind comes from the process's own command line. A generic one (a shell, python, node) that runs under a
process of a specific workload kind takes that kind, so the bash, python and node children of a pytest run
all count as pytest, and a uvicorn's spawned workers count as a dev server. Agents (claude, codex) and T3 are
not inherited: everything an agent runs would otherwise count as the agent.

Owner comes from the cgroup: T3 starts every agent in a scope of its own, Docker every container, systemd
every service.
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath

from .procs import Proc


class Kind(StrEnum):
    T3 = "t3"
    CLAUDE = "claude"
    CODEX = "codex"
    OPENCODE = "opencode"
    PYTEST = "pytest"
    NODE_TESTS = "node tests"
    BROWSER = "browser"
    DEV_SERVER = "dev server"
    DOCKER = "docker"
    PYTHON = "python"
    NODE = "node"
    SHELL = "shell"
    GIT = "git"
    SYSTEM = "system"
    KERNEL = "kernel"
    OTHER = "other"


class OwnerType(StrEnum):
    AGENT = "agent"
    DOCKER = "docker"
    USER = "user"
    SYSTEM = "system"
    KERNEL = "kernel"


# Kinds a generic child takes over from its nearest ancestor of that kind.
INHERITED = frozenset({Kind.PYTEST, Kind.NODE_TESTS, Kind.BROWSER, Kind.DEV_SERVER})
GENERIC = frozenset({Kind.PYTHON, Kind.NODE, Kind.SHELL, Kind.OTHER})

SHELLS = frozenset({"bash", "sh", "dash", "zsh", "fish", "timeout", "sleep", "env", "xargs"})
BROWSERS = frozenset({"chrome", "chromium", "chromium-browser", "chrome_crashpad_handler", "headless_shell"})
DOCKER_DAEMONS = frozenset({"dockerd", "containerd", "containerd-shim", "containerd-shim-runc-v2", "docker-proxy"})
TEST_FILE = re.compile(r"\.(test|spec)\.[cm]?[jt]sx?$")
DOCKER_SCOPE = re.compile(r"/docker-([0-9a-f]{64})\.scope(/|$)")
# T3 serve and its helpers (process launcher, resource monitor, cloudflared tunnel) all run from its install
T3_INSTALL = re.compile(r"/\.t3/(runtime|tools)/")
AGENT_SCOPE = re.compile(r"/t3code-([a-z]+)-([0-9a-f]+)\.scope(/|$)")
SYSTEM_UNIT = re.compile(r"^/system\.slice/(?:.*/)?([^/]+\.(?:service|scope|socket|mount))(/|$)")
USER_UNIT = re.compile(r"/user@\d+\.service/(?:.*/)?([^/]+\.(?:service|scope))(/|$)")
LOGIN_SESSION = re.compile(r"/session-\d+\.scope(/|$)")


def _base(arg: str) -> str:
    return PurePosixPath(arg).name


def own_kind(proc: Proc) -> Kind:
    """The kind a process's own command line says, ignoring its ancestors."""
    if proc.kthread:
        return Kind.KERNEL
    if DOCKER_SCOPE.search(proc.cgroup) or proc.comm in DOCKER_DAEMONS:
        return Kind.DOCKER
    argv = proc.argv or (proc.comm,)
    exe = _base(argv[0])
    head = [_base(a) for a in argv[:4]]
    if exe in ("claude", "codex", "opencode"):
        return Kind(exe)
    if T3_INSTALL.search(argv[0]):
        return Kind.T3
    if "pytest" in head or "py.test" in head:
        return Kind.PYTEST
    if exe in ("node", "npm", "npx") and ("--test" in argv or any(TEST_FILE.search(a) for a in argv)):
        return Kind.NODE_TESTS
    if "vitest" in head or "jest" in head or ("playwright" in head and "test" in argv):
        return Kind.NODE_TESTS
    if (
        exe in BROWSERS
        or proc.comm in BROWSERS
        or any("chrome-devtools-mcp" in a or "@playwright/mcp" in a for a in argv)
    ):
        return Kind.BROWSER
    if "uvicorn" in head or "vite" in head:
        return Kind.DEV_SERVER
    if exe.startswith("python") or exe == "uv":
        return Kind.PYTHON
    if exe in ("node", "npm", "npx", "bun", "deno"):
        return Kind.NODE
    if exe in SHELLS:
        return Kind.SHELL
    if exe == "git" or proc.comm.startswith("git"):
        return Kind.GIT
    if proc.uid == 0 or proc.cgroup.startswith("/system.slice/") or proc.cgroup == "/init.scope":
        return Kind.SYSTEM
    return Kind.OTHER


def kinds(procs: dict[int, Proc]) -> dict[int, Kind]:
    """Every process's kind, generic ones taking a workload kind from their nearest such ancestor."""
    own = {pid: own_kind(p) for pid, p in procs.items()}
    result = {}
    for pid, kind in own.items():
        if kind in GENERIC:
            seen = {pid}
            ancestor = procs[pid].ppid
            while ancestor in procs and ancestor not in seen:
                seen.add(ancestor)
                if own[ancestor] in INHERITED:
                    kind = own[ancestor]
                    break
                ancestor = procs[ancestor].ppid
        result[pid] = kind
    return result


@dataclass(frozen=True, slots=True)
class OwnerKey:
    """Where a process runs. For an agent, `name` is the T3 scope id until `owners.label` names it."""

    type: OwnerType
    name: str

    def __str__(self) -> str:
        return f"{self.type}: {self.name}"


def owner_key(proc: Proc) -> OwnerKey:
    if proc.kthread:
        return OwnerKey(OwnerType.KERNEL, "kernel")
    cgroup = proc.cgroup
    if m := DOCKER_SCOPE.search(cgroup):
        return OwnerKey(OwnerType.DOCKER, m.group(1))
    if m := AGENT_SCOPE.search(cgroup):
        return OwnerKey(OwnerType.AGENT, f"{m.group(1)}-{m.group(2)}")
    if LOGIN_SESSION.search(cgroup):
        return OwnerKey(OwnerType.USER, "login sessions")
    if m := USER_UNIT.search(cgroup):
        return OwnerKey(OwnerType.USER, m.group(1))
    if m := SYSTEM_UNIT.search(cgroup):
        return OwnerKey(OwnerType.SYSTEM, m.group(1))
    return OwnerKey(OwnerType.SYSTEM, cgroup.strip("/") or "root")
