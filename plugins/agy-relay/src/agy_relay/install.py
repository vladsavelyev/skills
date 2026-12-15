"""`agy-relay install`: run `agy-relay serve` at boot as the current user (a LaunchAgent on macOS, a systemd unit on Linux).

It runs from the vlad-skills marketplace clone, which the `sync` plugin keeps on origin/main; re-run
`agy-relay install` (idempotent) to restart it onto new code.
"""

import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "agy-relay"
MARKETPLACE_PLUGIN = Path.home() / ".claude/plugins/marketplaces/vlad-skills/plugins/agy-relay"
LAUNCH_AGENT = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
LAUNCHD_LOG = Path.home() / f"Library/Logs/{LABEL}.log"
UNIT_PATH = Path(f"/etc/systemd/system/{LABEL}.service")

PLIST = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key><string>{label}</string>
	<key>ProgramArguments</key>
	<array>
		<string>{plugin}/bin/agy-relay</string>
		<string>serve</string>
		<string>--upstream</string><string>{upstream}</string>
		<string>--port</string><string>{port}</string>
	</array>
	<key>EnvironmentVariables</key>
	<dict><key>PATH</key><string>{uv_dir}:/usr/local/bin:/usr/bin:/bin</string></dict>
	<key>RunAtLoad</key><true/>
	<key>KeepAlive</key><true/>
	<key>StandardErrorPath</key><string>{log}</string>
	<key>StandardOutPath</key><string>{log}</string>
</dict>
</plist>
"""

UNIT = """\
[Unit]
Description=agy-relay: Antigravity's model gateway requests to a Vertex AI express endpoint, on 127.0.0.1:{port}
After=network-online.target

[Service]
User={user}
Environment=HOME={home}
Environment=PATH={uv_dir}:/usr/local/bin:/usr/bin:/bin
ExecStart={plugin}/bin/agy-relay serve --upstream {upstream} --port {port}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def _uv_dir() -> Path:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is not on PATH; the service runs agy-relay with it")
    return Path(uv).parent


def plist_text(plugin: Path, upstream: str, port: int) -> str:
    return PLIST.format(label=LABEL, plugin=plugin, upstream=upstream, port=port, uv_dir=_uv_dir(), log=LAUNCHD_LOG)


def unit_text(plugin: Path, upstream: str, port: int) -> str:
    return UNIT.format(
        user=getpass.getuser(), home=Path.home(), uv_dir=_uv_dir(), plugin=plugin, upstream=upstream, port=port
    )


def install(plugin: Path, upstream: str, port: int) -> int:
    if not (plugin / "bin/agy-relay").is_file():
        raise RuntimeError(f"{plugin}/bin/agy-relay does not exist: pass --plugin-dir with the plugin's checkout")
    match sys.platform:
        case "darwin":
            LAUNCH_AGENT.parent.mkdir(parents=True, exist_ok=True)
            LAUNCH_AGENT.write_text(plist_text(plugin, upstream, port))
            domain = f"gui/{os.getuid()}"
            loaded = (
                subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], check=False, capture_output=True).returncode
                == 0
            )
            if loaded:
                subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], check=True)
            subprocess.run(["launchctl", "bootstrap", domain, str(LAUNCH_AGENT)], check=True)
            where = f"{LAUNCH_AGENT}, logging to {LAUNCHD_LOG}"
        case "linux":
            text = unit_text(plugin, upstream, port)
            subprocess.run(["sudo", "tee", str(UNIT_PATH)], input=text.encode(), stdout=subprocess.DEVNULL, check=True)
            subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)
            subprocess.run(["sudo", "systemctl", "enable", f"{LABEL}.service"], check=True)
            subprocess.run(["sudo", "systemctl", "restart", f"{LABEL}.service"], check=True)
            where = f"{UNIT_PATH}, logging to the journal"
        case other:
            raise RuntimeError(f"agy-relay install supports macOS and Linux, not {other}")
    print(f"agy-relay: installed {where}; http://127.0.0.1:{port} -> {upstream}, running from {plugin}")
    return 0
